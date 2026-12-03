"""
SQLite History Database for storing reconciliation results.
Enables historical analysis and comparison between runs.
"""
import sqlite3
import json
import logging
import re
from contextlib import closing
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, Optional, List
import pandas as pd


_SNAPSHOT_TABLE_SCHEMA = """(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_date DATE NOT NULL,
    time_slot TEXT,
    container_id TEXT NOT NULL,
    fe TEXT,
    iso TEXT,
    operator TEXT,
    location TEXT,
    job_order TEXT,
    ngay_nhap_bai DATE,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(snapshot_date, time_slot, container_id)
)"""
_LEGACY_SNAPSHOT_COLUMNS = {
    "id": ("INTEGER", 0, None, 1, 0),
    "snapshot_date": ("DATE", 1, None, 0, 0),
    "container_id": ("TEXT", 1, None, 0, 0),
    "fe": ("TEXT", 0, None, 0, 0),
    "iso": ("TEXT", 0, None, 0, 0),
    "operator": ("TEXT", 0, None, 0, 0),
    "location": ("TEXT", 0, None, 0, 0),
    "job_order": ("TEXT", 0, None, 0, 0),
    "ngay_nhap_bai": ("DATE", 0, None, 0, 0),
    "created_at": ("DATETIME", 0, "CURRENT_TIMESTAMP", 0, 0),
}
_SNAPSHOT_INDEX_COLUMNS = {
    "idx_snapshot_date": ("snapshot_date",),
    "idx_container_id": ("container_id",),
    "idx_snapshot_slot": ("snapshot_date", "time_slot"),
}


class HistoryDatabase:
    """
    SQLite database for storing reconciliation run history.
    
    Features:
    - Store summary statistics for each run
    - Track discrepancy counts over time
    - Query historical trends
    """
    
    DB_FILENAME = "reconciliation_history.db"
    
    def __init__(
        self,
        output_dir: Path,
        *,
        read_only: bool = False,
        migrate_legacy: bool = False,
        resolve_publication: bool = True,
    ):
        """
        Initialize the history database.
        
        Args:
            output_dir: Directory where the database file will be stored.
            read_only: Open the current state without creating or migrating it.
            migrate_legacy: Allow schema conversion on a separate staged copy.
            resolve_publication: Disable when the caller already selected a state directory.
        """
        from core.rc_publish import current_state
        self.output_dir = Path(output_dir)
        state_dir = current_state(self.output_dir) if resolve_publication else self.output_dir
        self.db_path = state_dir / self.DB_FILENAME
        self._read_only = read_only
        if not read_only:
            self._init_database(migrate_legacy=migrate_legacy)

    def connect(self) -> sqlite3.Connection:
        if self._read_only:
            return sqlite3.connect(f"{self.db_path.resolve().as_uri()}?mode=ro", uri=True)
        return sqlite3.connect(self.db_path)

    def supports_snapshot_recovery(self) -> bool:
        """Whether this existing database can identify exact, published snapshots."""
        try:
            self.db_path.stat()
        except FileNotFoundError:
            return False
        with closing(self.connect()) as conn:
            snapshots = {row[1] for row in conn.execute("PRAGMA table_info(container_snapshots)")}
            runs = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        return {
            "snapshot_date", "time_slot", "container_id", "fe", "iso",
            "operator", "location", "job_order", "ngay_nhap_bai",
        } <= snapshots and {"id", "run_timestamp", "report_folder", "time_slot"} <= runs
    
    def _init_database(self, *, migrate_legacy: bool = False) -> None:
        """Create tables if they don't exist."""
        with closing(self.connect()) as conn, conn:
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            
            # Main runs table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_timestamp DATETIME NOT NULL,
                    report_folder TEXT,
                    ton_ly_thuyet INTEGER,
                    ton_thuc_te INTEGER,
                    khop_chuan INTEGER,
                    khop_sai INTEGER,
                    thieu INTEGER,
                    thua INTEGER,
                    van_ton INTEGER,
                    future_moves INTEGER,
                    suspicious_dates INTEGER,
                    time_slot TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            
            # Detailed discrepancy table for trend analysis
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS discrepancies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER,
                    container_id TEXT,
                    discrepancy_type TEXT,
                    details TEXT,
                    FOREIGN KEY (run_id) REFERENCES runs (id)
                )
            """)
            
            # V5.1: Daily container snapshots with time_slot support
            # time_slot = '8H', '15H', hoặc NULL (full-day)
            cursor.execute(f"CREATE TABLE IF NOT EXISTS container_snapshots {_SNAPSHOT_TABLE_SCHEMA}")
            self._ensure_snapshot_schema(cursor, migrate_legacy=migrate_legacy)
            
            # V4.7.2: Container transactions - Lịch sử giao dịch IN/OUT
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS container_transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    transaction_date DATE NOT NULL,
                    container_id TEXT NOT NULL,
                    move_type TEXT,
                    source_key TEXT,
                    phuong_an TEXT,
                    fe TEXT,
                    iso TEXT,
                    operator TEXT,
                    location TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            
            tx_columns = {row[1] for row in cursor.execute('PRAGMA table_info(container_transactions)')}
            if 'transaction_timestamp' not in tx_columns:
                cursor.execute('ALTER TABLE container_transactions ADD COLUMN transaction_timestamp TEXT')
            if 'event_key' not in tx_columns:
                cursor.execute('ALTER TABLE container_transactions ADD COLUMN event_key TEXT')
            for col, typ in [('source_hash','TEXT'), ('source_file','TEXT'), ('source_sheet','TEXT'), ('source_row','TEXT')]:
                if col not in tx_columns:
                    cursor.execute(f'ALTER TABLE container_transactions ADD COLUMN {col} {typ}')
            cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_trans_event_key ON container_transactions(event_key)')
            run_columns = {row[1] for row in cursor.execute("PRAGMA table_info(runs)")}
            if "time_slot" not in run_columns:
                cursor.execute("ALTER TABLE runs ADD COLUMN time_slot TEXT")
            
            # Index for faster queries
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_snapshot_date 
                ON container_snapshots(snapshot_date)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_container_id 
                ON container_snapshots(container_id)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_snapshot_slot 
                ON container_snapshots(snapshot_date, time_slot)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_trans_date 
                ON container_transactions(transaction_date)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_trans_container 
                ON container_transactions(container_id)
            """)
            
            conn.commit()
            logging.info(f"History database initialized at {self.db_path}")

    def _ensure_snapshot_schema(self, cursor: sqlite3.Cursor, *, migrate_legacy: bool) -> None:
        indexes = []
        for _, name, unique, origin, partial in cursor.execute("PRAGMA index_list(container_snapshots)").fetchall():
            index_keys = cursor.execute(
                "SELECT name, [desc], coll FROM pragma_index_xinfo(?) WHERE [key] = 1 ORDER BY seqno",
                (name,),
            ).fetchall()
            keys = tuple(col for col, _, _ in index_keys)
            ordinary = not partial and all(not descending and collation == "BINARY" for _, descending, collation in index_keys)
            indexes.append((name, unique, origin, keys, ordinary))
        unique_indexes = [(origin, keys, ordinary) for _, unique, origin, keys, ordinary in indexes if unique]
        if unique_indexes == [("u", ("snapshot_date", "time_slot", "container_id"), True)]:
            return
        if unique_indexes != [("u", ("snapshot_date", "container_id"), True)]:
            raise sqlite3.DatabaseError("Unrecognized snapshot uniqueness; history was left unchanged.")
        if not migrate_legacy:
            raise sqlite3.DatabaseError("Legacy snapshot history requires migration on a staged database copy.")

        columns = {
            row[1]: (row[2].upper(), row[3], row[4], row[5], row[6])
            for row in cursor.execute("PRAGMA table_xinfo(container_snapshots)")
        }
        had_slot = "time_slot" in columns
        slot = columns.pop("time_slot", None)
        schema_sql = cursor.execute(
            "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = 'container_snapshots'"
        ).fetchone()[0]
        sql_extensions = r"\b(CHECK|COLLATE|REFERENCES|FOREIGN|STRICT|WITHOUT|GENERATED|CONFLICT)\b"
        related_schema = cursor.execute(
            """SELECT 1 FROM sqlite_schema
               WHERE (type = 'trigger' AND tbl_name = 'container_snapshots')
                  OR (type = 'view' AND sql LIKE '%container_snapshots%')
                  OR (type = 'table' AND sql LIKE '%REFERENCES%container_snapshots%')
               LIMIT 1"""
        ).fetchone()
        if (
            columns != _LEGACY_SNAPSHOT_COLUMNS
            or (had_slot and slot != ("TEXT", 0, None, 0, 0))
            or not re.search(r"\bAUTOINCREMENT\b", schema_sql, re.IGNORECASE)
            or re.search(sql_extensions, schema_sql, re.IGNORECASE)
            or related_schema
            or any(
                not unique and (origin != "c" or not ordinary or keys != _SNAPSHOT_INDEX_COLUMNS.get(name))
                for name, unique, origin, keys, ordinary in indexes
            )
        ):
            raise sqlite3.DatabaseError("Unrecognized legacy snapshot schema; history was left unchanged.")

        old_sequence = cursor.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'container_snapshots'"
        ).fetchone()
        cursor.execute(f"CREATE TABLE rc2_snapshot_migration {_SNAPSHOT_TABLE_SCHEMA}")
        slot_value = "time_slot" if had_slot else "NULL"
        cursor.execute(f"""
            INSERT INTO rc2_snapshot_migration (
                id, snapshot_date, time_slot, container_id, fe, iso, operator,
                location, job_order, ngay_nhap_bai, created_at
            )
            SELECT id, snapshot_date, {slot_value}, container_id, fe, iso, operator,
                   location, job_order, ngay_nhap_bai, created_at
            FROM container_snapshots
        """)
        cursor.execute("DROP TABLE container_snapshots")
        cursor.execute("ALTER TABLE rc2_snapshot_migration RENAME TO container_snapshots")
        if old_sequence:
            cursor.execute(
                """INSERT INTO sqlite_sequence(name, seq)
                   SELECT 'container_snapshots', ? WHERE NOT EXISTS
                     (SELECT 1 FROM sqlite_sequence WHERE name = 'container_snapshots')""",
                (old_sequence[0],),
            )
            cursor.execute(
                "UPDATE sqlite_sequence SET seq = max(seq, ?) WHERE name = 'container_snapshots'",
                (old_sequence[0],),
            )
    
    def save_run(self, results: Dict[str, Any]) -> int:
        """
        Save a reconciliation run to the database.
        
        Args:
            results: The final_results dictionary from run_full_reconciliation_process.
        
        Returns:
            The ID of the inserted run record.
        """
        main_results = results.get("main_results", {})
        counts = main_results.get("counts", {})
        run_timestamp = results.get("run_timestamp", datetime.now())
        report_folder = str(results.get("report_folder", ""))
        
        with closing(self.connect()) as conn, conn:
            cursor = conn.cursor()
            
            cursor.execute("""
                INSERT INTO runs (
                    run_timestamp, report_folder,
                    ton_ly_thuyet, ton_thuc_te,
                    khop_chuan, khop_sai, thieu, thua, van_ton,
                    future_moves, suspicious_dates, time_slot
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                run_timestamp.isoformat(),
                report_folder,
                counts.get("ton_ly_thuyet", 0),
                counts.get("ton_moi", 0),
                counts.get("khop_chuan", 0),
                counts.get("sai_thong_tin", 0),
                counts.get("chenh_lech_am", 0),
                counts.get("chenh_lech_duong", 0),
                counts.get("xuat_tau_van_ton", 0),
                counts.get("future_moves", 0),
                counts.get("suspicious_dates", 0),
                results.get("time_slot")
            ))
            
            run_id = cursor.lastrowid
            conn.commit()
            
            logging.info(f"Saved run #{run_id} to history database.")
            return run_id
    
    def get_recent_runs(self, limit: int = 10) -> pd.DataFrame:
        """
        Get the most recent reconciliation runs.
        
        Args:
            limit: Maximum number of runs to return.
        
        Returns:
            DataFrame with run history.
        """
        with closing(self.connect()) as conn, conn:
            query = """
                SELECT 
                    id, run_timestamp, 
                    khop_chuan, khop_sai, thieu, thua, van_ton
                FROM runs
                ORDER BY run_timestamp DESC
                LIMIT ?
            """
            return pd.read_sql_query(query, conn, params=(limit,))
    
    def get_discrepancy_trend(self, days: int = 30) -> pd.DataFrame:
        """
        Get discrepancy counts over time for trend analysis.
        
        Args:
            days: Number of days to look back.
        
        Returns:
            DataFrame with date and discrepancy counts.
        """
        with closing(self.connect()) as conn, conn:
            query = """
                SELECT 
                    DATE(run_timestamp) as date,
                    SUM(thieu) as total_thieu,
                    SUM(thua) as total_thua,
                    SUM(khop_sai) as total_sai_info
                FROM runs
                WHERE run_timestamp >= date('now', ?)
                GROUP BY DATE(run_timestamp)
                ORDER BY date
            """
            return pd.read_sql_query(query, conn, params=(f"-{days} days",))
    
    # ========== V4.7.2: DAILY CONTAINER SNAPSHOT METHODS ==========
    
    def save_daily_snapshot(self, df_ton_moi: pd.DataFrame, snapshot_date: Optional[datetime] = None) -> int:
        """
        Lưu snapshot tồn bãi theo ngày.
        TON MOI hôm nay sẽ là TON CU ngày mai.
        
        Args:
            df_ton_moi: DataFrame chứa danh sách container tồn bãi
            snapshot_date: Ngày lưu snapshot (mặc định = hôm nay)
        
        Returns:
            Số container đã lưu
        """
        from config import Col
        
        if df_ton_moi.empty:
            logging.warning("DataFrame tồn bãi rỗng, không lưu snapshot.")
            return 0
        
        if snapshot_date is None:
            snapshot_date = datetime.now()
        
        date_str = snapshot_date.strftime('%Y-%m-%d')
        
        with closing(self.connect()) as conn, conn:
            cursor = conn.cursor()
            
            # Xóa snapshot cũ của ngày này (nếu có) để cập nhật mới
            cursor.execute("DELETE FROM container_snapshots WHERE snapshot_date = ? AND time_slot IS NULL", (date_str,))
            
            # Chuẩn bị dữ liệu dùng vectorized pandas thay vì iterrows() (nhanh hơn nhiều)
            # Dùng reindex để đảm bảo tất cả cột có cùng độ dài, tránh lỗi zip với Series rỗng
            n = len(df_ton_moi)
            
            def _get_col_str(col_name: str) -> pd.Series:
                """Lấy cột dưới dạng string, trả về Series rỗng nếu không có cột."""
                if col_name in df_ton_moi.columns:
                    return df_ton_moi[col_name].astype(str).fillna('')
                return pd.Series([''] * n, index=df_ton_moi.index)
            
            containers = _get_col_str(Col.CONTAINER)
            fes = _get_col_str(Col.FE)
            isos = _get_col_str(Col.ISO)
            operators = _get_col_str(Col.OPERATOR)
            locations = _get_col_str(Col.LOCATION)
            job_orders = _get_col_str(Col.JOB_ORDER)
            ngay_nhaps = _get_col_str(Col.NGAY_NHAP_BAI)
            
            rows = [
                (date_str, cid, fe, iso, op, loc, jo, nn)
                for cid, fe, iso, op, loc, jo, nn in zip(
                    containers, fes, isos, operators, locations, job_orders, ngay_nhaps
                )
                if cid and cid != 'nan' and cid != ''
            ]
            
            # Dùng executemany() thay vì loop execute() — nhanh hơn ~10-50x
            cursor.executemany("""
                INSERT OR REPLACE INTO container_snapshots
                (snapshot_date, container_id, fe, iso, operator, location, job_order, ngay_nhap_bai)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, rows)
            
            count = len(rows)
            conn.commit()
            logging.info(f"Đã lưu snapshot {count} container cho ngày {date_str}")
            return count
    
    def get_snapshot_for_date(self, target_date: datetime) -> pd.DataFrame:
        """
        Lấy snapshot tồn bãi của một ngày cụ thể.
        
        Args:
            target_date: Ngày cần lấy snapshot
            
        Returns:
            DataFrame chứa danh sách container
        """
        date_str = target_date.strftime('%Y-%m-%d')
        
        with closing(self.connect()) as conn, conn:
            query = """
                SELECT 
                    container_id as 'Số Container',
                    fe as 'Trạng thái',
                    iso as 'Kích cỡ',
                    operator as 'Hãng khai thác',
                    location as 'Vị trí bãi',
                    job_order as 'Số lệnh',
                    ngay_nhap_bai as 'Ngày nhập bãi'
                FROM container_snapshots
                WHERE snapshot_date = ? AND time_slot IS NULL
            """
            return pd.read_sql_query(query, conn, params=(date_str,))
    
    # ========== V5.1: TIME SLOT METHODS ==========
    
    def save_daily_snapshot_with_slot(
        self, 
        df_ton_moi: pd.DataFrame, 
        snapshot_date: Optional[datetime] = None,
        time_slot: Optional[str] = None
    ) -> int:
        """
        Lưu snapshot tồn bãi theo ngày VÀ time slot.
        
        Args:
            df_ton_moi: DataFrame chứa danh sách container tồn bãi
            snapshot_date: Ngày lưu snapshot (mặc định = hôm nay)
            time_slot: Time slot ('8H', '15H', hoặc None cho full-day)
        
        Returns:
            Số container đã lưu
        """
        from config import Col
        
        if df_ton_moi.empty:
            logging.warning("DataFrame tồn bãi rỗng, không lưu snapshot.")
            return 0
        
        if snapshot_date is None:
            snapshot_date = datetime.now()
        
        date_str = snapshot_date.strftime('%Y-%m-%d')
        
        with closing(self.connect()) as conn, conn:
            cursor = conn.cursor()
            
            # Xóa snapshot cũ của ngày + slot này (nếu có)
            if time_slot:
                cursor.execute(
                    "DELETE FROM container_snapshots WHERE snapshot_date = ? AND time_slot = ?", 
                    (date_str, time_slot)
                )
            else:
                cursor.execute(
                    "DELETE FROM container_snapshots WHERE snapshot_date = ? AND time_slot IS NULL", 
                    (date_str,)
                )
            
            # Chuẩn bị dữ liệu dùng vectorized pandas thay vì iterrows()
            n = len(df_ton_moi)
            
            def _get_col_str_slot(col_name: str) -> pd.Series:
                """Lấy cột dưới dạng string, trả về Series rỗng nếu không có cột."""
                if col_name in df_ton_moi.columns:
                    return df_ton_moi[col_name].astype(str).fillna('')
                return pd.Series([''] * n, index=df_ton_moi.index)
            
            containers = _get_col_str_slot(Col.CONTAINER)
            fes = _get_col_str_slot(Col.FE)
            isos = _get_col_str_slot(Col.ISO)
            operators = _get_col_str_slot(Col.OPERATOR)
            locations = _get_col_str_slot(Col.LOCATION)
            job_orders = _get_col_str_slot(Col.JOB_ORDER)
            ngay_nhaps = _get_col_str_slot(Col.NGAY_NHAP_BAI)
            
            rows = [
                (date_str, time_slot, cid, fe, iso, op, loc, jo, nn)
                for cid, fe, iso, op, loc, jo, nn in zip(
                    containers, fes, isos, operators, locations, job_orders, ngay_nhaps
                )
                if cid and cid != 'nan' and cid != ''
            ]
            
            # Dùng executemany() thay vì loop execute()
            cursor.executemany("""
                INSERT OR REPLACE INTO container_snapshots
                (snapshot_date, time_slot, container_id, fe, iso, operator, location, job_order, ngay_nhap_bai)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, rows)
            
            count = len(rows)
            conn.commit()
            slot_label = f" ({time_slot})" if time_slot else ""
            logging.info(f"Đã lưu snapshot {count} container cho ngày {date_str}{slot_label}")
            return count
    
    def get_snapshot_for_date_slot(
        self, 
        target_date: datetime, 
        time_slot: Optional[str] = None
    ) -> pd.DataFrame:
        """
        Lấy snapshot tồn bãi của một ngày + slot cụ thể.
        
        Args:
            target_date: Ngày cần lấy snapshot
            time_slot: Time slot ('8H', '15H', hoặc None)
            
        Returns:
            DataFrame chứa danh sách container
        """
        date_str = target_date.strftime('%Y-%m-%d')
        
        with closing(self.connect()) as conn, conn:
            if time_slot:
                query = """
                    SELECT 
                        container_id as 'Số Container',
                        fe as 'Trạng thái',
                        iso as 'Kích cỡ',
                        operator as 'Hãng khai thác',
                        location as 'Vị trí bãi',
                        job_order as 'Số lệnh',
                        ngay_nhap_bai as 'Ngày nhập bãi'
                    FROM container_snapshots
                    WHERE snapshot_date = ? AND time_slot = ?
                """
                return pd.read_sql_query(query, conn, params=(date_str, time_slot))
            else:
                query = """
                    SELECT 
                        container_id as 'Số Container',
                        fe as 'Trạng thái',
                        iso as 'Kích cỡ',
                        operator as 'Hãng khai thác',
                        location as 'Vị trí bãi',
                        job_order as 'Số lệnh',
                        ngay_nhap_bai as 'Ngày nhập bãi'
                    FROM container_snapshots
                    WHERE snapshot_date = ? AND time_slot IS NULL
                """
                return pd.read_sql_query(query, conn, params=(date_str,))
    
    def get_previous_slot_as_ton_cu(self, current_date: datetime, current_slot: Optional[str] = None) -> pd.DataFrame:
        from core.rc_integrity import exact_previous_snapshot
        return exact_previous_snapshot(self, current_date, current_slot)
    
    def get_yesterday_as_ton_cu(self) -> pd.DataFrame:
        """
        Lấy snapshot ngày hôm qua làm TON CU cho hôm nay.
        Đây là function chính để sử dụng trong workflow hàng ngày.
        
        Returns:
            DataFrame tồn bãi ngày hôm qua (sẵn sàng làm TON CU)
        """
        from datetime import timedelta
        yesterday = datetime.now() - timedelta(days=1)
        df = self.get_snapshot_for_date(yesterday)
        
        if df.empty:
            logging.warning(f"Không tìm thấy snapshot ngày {yesterday.strftime('%Y-%m-%d')}. "
                          "Có thể chưa chạy đối soát ngày hôm qua.")
        else:
            logging.info(f"Đã tải {len(df)} container từ snapshot ngày hôm qua làm TON CU.")
        
        return df
    
    def get_available_dates(self, limit: int = 30) -> List[str]:
        """
        Lấy danh sách các ngày có snapshot.
        
        Returns:
            List các ngày (format: YYYY-MM-DD)
        """
        with closing(self.connect()) as conn, conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT DISTINCT snapshot_date 
                FROM container_snapshots 
                ORDER BY snapshot_date DESC
                LIMIT ?
            """, (limit,))
            return [row[0] for row in cursor.fetchall()]
    
    def get_container_history(self, container_id: str, days: int = 30) -> pd.DataFrame:
        """
        Xem lịch sử của một container trong N ngày gần đây.
        
        Args:
            container_id: Số container cần tra cứu
            days: Số ngày nhìn lại
            
        Returns:
            DataFrame lịch sử container
        """
        with closing(self.connect()) as conn, conn:
            query = """
                SELECT 
                    snapshot_date as 'Ngày',
                    container_id as 'Số Container',
                    fe as 'Trạng thái',
                    location as 'Vị trí bãi'
                FROM container_snapshots
                WHERE container_id = ? 
                AND snapshot_date >= date('now', ?)
                ORDER BY snapshot_date DESC
            """
            return pd.read_sql_query(query, conn, params=(container_id, f"-{days} days"))
    
    # ========== V4.7.2: TRANSACTION LOGGING ==========
    
    def save_transactions(self, df_all_moves: pd.DataFrame, transaction_date: Optional[datetime] = None) -> int:
        from core.rc_events import persist_events
        with closing(self.connect()) as conn, conn:
            return persist_events(conn, df_all_moves, transaction_date)
    
    # ========== V4.7.2: EXPORT FUNCTIONS ==========
    
    def export_snapshot_range(self, start_date: datetime, end_date: datetime, output_path: Optional[Path] = None) -> Path:
        """
        Xuất snapshot tồn bãi theo khoảng thời gian ra file Excel.
        
        Args:
            start_date: Ngày bắt đầu
            end_date: Ngày kết thúc
            output_path: Đường dẫn file output (mặc định = data_output/export_xxx.xlsx)
        
        Returns:
            Path đến file đã xuất
        """
        start_str = start_date.strftime('%Y-%m-%d')
        end_str = end_date.strftime('%Y-%m-%d')
        
        with closing(self.connect()) as conn, conn:
            query = """
                SELECT 
                    snapshot_date as 'Ngày kiểm tra',
                    container_id as 'Số Container',
                    fe as 'Trạng thái',
                    iso as 'Kích cỡ',
                    operator as 'Hãng khai thác',
                    location as 'Vị trí bãi'
                FROM container_snapshots
                WHERE snapshot_date BETWEEN ? AND ?
                ORDER BY snapshot_date, container_id
            """
            df = pd.read_sql_query(query, conn, params=(start_str, end_str))
        
        # Thêm cột STT (số thứ tự)
        if not df.empty:
            df.insert(0, 'STT', range(1, len(df) + 1))
        
        if output_path is None:
            output_path = self.output_dir / f"Danh_sach_ton_bai_{start_str}_to_{end_str}.xlsx"
        
        from utils.rc_excel import write_text_excel
        write_text_excel(df, output_path)
        logging.info(f"Đã xuất {len(df)} records ra {output_path}")
        return output_path
    
    def compare_two_dates(self, date1: datetime, date2: datetime) -> Dict[str, pd.DataFrame]:
        """
        So sánh tồn bãi giữa 2 ngày bất kỳ.
        
        Args:
            date1: Ngày thứ nhất (cũ hơn)
            date2: Ngày thứ hai (mới hơn)
        
        Returns:
            Dict với keys: 'moi_vao' (chỉ có ở date2), 'da_roi' (chỉ có ở date1), 'van_ton' (có ở cả 2)
        """
        df1 = self.get_snapshot_for_date(date1)
        df2 = self.get_snapshot_for_date(date2)
        
        if df1.empty or df2.empty:
            logging.warning("Một trong hai ngày không có snapshot")
            return {'moi_vao': pd.DataFrame(), 'da_roi': pd.DataFrame(), 'van_ton': pd.DataFrame()}
        
        set1 = set(df1['Số Container'])
        set2 = set(df2['Số Container'])
        
        moi_vao = list(set2 - set1)
        da_roi = list(set1 - set2)
        van_ton = list(set1 & set2)
        
        return {
            'moi_vao': df2[df2['Số Container'].isin(moi_vao)],
            'da_roi': df1[df1['Số Container'].isin(da_roi)],
            'van_ton': df2[df2['Số Container'].isin(van_ton)],
            'summary': {
                'date1': date1.strftime('%Y-%m-%d'),
                'date2': date2.strftime('%Y-%m-%d'),
                'ton_1': len(df1),
                'ton_2': len(df2),
                'moi_vao': len(moi_vao),
                'da_roi': len(da_roi),
                'van_ton': len(van_ton)
            }
        }
    
    def get_inventory_trend(self, days: int = 30) -> pd.DataFrame:
        """
        Lấy xu hướng tồn bãi theo ngày (số lượng container mỗi ngày).
        
        Args:
            days: Số ngày nhìn lại
        
        Returns:
            DataFrame với cột Ngày và Số lượng
        """
        with closing(self.connect()) as conn, conn:
            query = """
                SELECT 
                    snapshot_date as 'Ngày',
                    COUNT(*) as 'Số lượng container'
                FROM container_snapshots
                WHERE snapshot_date >= date('now', ?)
                GROUP BY snapshot_date
                ORDER BY snapshot_date
            """
            return pd.read_sql_query(query, conn, params=(f"-{days} days",))
    
    def get_container_timeline(self, container_id: str) -> pd.DataFrame:
        """
        Lấy toàn bộ lịch sử vào/ra của một container từ bảng transactions.
        
        Args:
            container_id: Số container
        
        Returns:
            DataFrame lịch sử giao dịch
        """
        with closing(self.connect()) as conn, conn:
            query = """
                SELECT 
                    transaction_date as 'Ngày giao dịch',
                    transaction_timestamp as 'Thời điểm giao dịch',
                    source_file as 'File nguồn', source_sheet as 'Sheet nguồn', source_row as 'Dòng nguồn', source_hash as 'SHA256 nguồn',
                    move_type as 'Loại di chuyển',
                    source_key as 'Nguồn chứng từ',
                    phuong_an as 'Phương án',
                    fe as 'Trạng thái',
                    location as 'Vị trí bãi'
                FROM container_transactions
                WHERE container_id = ?
                ORDER BY COALESCE(transaction_timestamp, transaction_date) DESC, id DESC
            """
            return pd.read_sql_query(query, conn, params=(container_id,))
    
    def export_container_history(self, container_id: str, output_path: Optional[Path] = None) -> Path:
        """
        Xuất lịch sử một container ra file Excel.
        """
        df_snapshots = self.get_container_history(container_id, days=365)
        df_transactions = self.get_container_timeline(container_id)
        
        # Thêm STT cho cả 2 DataFrame
        if not df_snapshots.empty:
            df_snapshots.insert(0, 'STT', range(1, len(df_snapshots) + 1))
        if not df_transactions.empty:
            df_transactions.insert(0, 'STT', range(1, len(df_transactions) + 1))
        
        if output_path is None:
            output_path = self.output_dir / f"Lich_su_container_{container_id}.xlsx"
        
        with pd.ExcelWriter(output_path, engine='xlsxwriter', engine_kwargs={'options': {'strings_to_formulas': False, 'strings_to_urls': False}}) as writer:
            df_snapshots.to_excel(writer, sheet_name='Tồn bãi theo ngày', index=False)
            df_transactions.to_excel(writer, sheet_name='Lịch sử giao dịch', index=False)
        
        logging.info(f"Đã xuất lịch sử container {container_id} ra {output_path}")
        return output_path
    
    # ========== V4.7.2: DUPLICATE TON CU DETECTION ==========
    
    def check_ton_cu_duplicate(self, df_ton_cu: pd.DataFrame) -> Dict[str, Any]:
        """
        Kiểm tra xem file TON CU có bị dùng lại từ ngày trước không.
        So sánh với các snapshot trong database.
        
        Args:
            df_ton_cu: DataFrame tồn cũ từ file
        
        Returns:
            Dict với keys:
                - 'is_duplicate': True nếu phát hiện trùng
                - 'matched_date': Ngày snapshot trùng khớp (nếu có)
                - 'match_percentage': % container trùng khớp
                - 'warning_level': 'none', 'warning', 'error'
                - 'message': Thông báo cho user
        """
        from config import Col
        
        result = {
            'is_duplicate': False,
            'matched_date': None,
            'match_percentage': 0,
            'warning_level': 'none',
            'message': ''
        }
        
        if df_ton_cu.empty:
            return result
        
        # Lấy danh sách container từ TON CU
        ton_cu_containers = set(df_ton_cu[Col.CONTAINER].astype(str).tolist())
        if not ton_cu_containers:
            return result
        
        # Lấy các snapshot gần đây để so sánh
        available_dates = self.get_available_dates(limit=7)
        
        for date_str in available_dates:
            from datetime import datetime as dt
            snapshot_date = dt.strptime(date_str, '%Y-%m-%d')
            df_snapshot = self.get_snapshot_for_date(snapshot_date)
            
            if df_snapshot.empty:
                continue
            
            snapshot_containers = set(df_snapshot['Số Container'].astype(str).tolist())
            
            # Tính % trùng khớp
            common = ton_cu_containers & snapshot_containers
            if len(ton_cu_containers) == 0:
                match_pct = 0
            else:
                match_pct = len(common) / len(ton_cu_containers) * 100
            
            # Nếu trùng >= 98% → Có thể dùng nhầm file
            if match_pct >= 98:
                result['is_duplicate'] = True
                result['matched_date'] = date_str
                result['match_percentage'] = round(match_pct, 1)
                
                # Kiểm tra ngày - nếu trùng với hôm qua thì OK, xa hơn thì cảnh báo
                from datetime import datetime, timedelta
                yesterday = (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d')
                
                if date_str == yesterday:
                    result['warning_level'] = 'info'
                    result['message'] = f"✓ TON CU khớp {match_pct:.0f}% với snapshot ngày {date_str} (hôm qua) - Bình thường"
                else:
                    result['warning_level'] = 'warning'
                    result['message'] = f"⚠️ CẢNH BÁO: TON CU trùng {match_pct:.0f}% với snapshot ngày {date_str}. Có thể bạn đang dùng nhầm file cũ!"
                
                return result
        
        result['message'] = "✓ TON CU không trùng với snapshot cũ nào"
        return result
    
    def check_transactions_duplicate(self, df_transactions: pd.DataFrame, source_key: str) -> Dict[str, Any]:
        """
        Kiểm tra xem file giao dịch (GATE, NHAPXUAT, SHIFTING) có bị dùng lại không.
        So sánh với các transactions trong database.
        
        Args:
            df_transactions: DataFrame giao dịch từ file
            source_key: Loại file ('gate_in', 'gate_out', 'nhap_tau', 'xuat_tau', etc.)
        
        Returns:
            Dict with duplicate detection results
        """
        from config import Col
        
        result = {
            'is_duplicate': False,
            'matched_date': None,
            'match_percentage': 0,
            'warning_level': 'none',
            'message': '',
            'source_key': source_key
        }
        
        if df_transactions.empty:
            return result
        
        # Lấy danh sách container từ file input
        if Col.CONTAINER not in df_transactions.columns:
            return result
            
        input_containers = set(df_transactions[Col.CONTAINER].astype(str).tolist())
        if not input_containers or len(input_containers) < 10:  # Quá ít để so sánh
            return result
        
        # So sánh với transactions đã lưu trong 7 ngày gần đây
        with closing(self.connect()) as conn, conn:
            query = """
                SELECT DISTINCT transaction_date, container_id
                FROM container_transactions
                WHERE source_key LIKE ?
                AND transaction_date >= date('now', '-7 days')
                ORDER BY transaction_date DESC
            """
            df_saved = pd.read_sql_query(query, conn, params=(f"%{source_key.split('_')[0]}%",))
        
        if df_saved.empty:
            result['message'] = f"✓ {source_key}: Không có dữ liệu cũ để so sánh"
            return result
        
        # Group by date và so sánh
        for date_str in df_saved['transaction_date'].unique():
            saved_containers = set(df_saved[df_saved['transaction_date'] == date_str]['container_id'].tolist())
            
            if len(saved_containers) < 10:
                continue
            
            common = input_containers & saved_containers
            match_pct = len(common) / len(input_containers) * 100
            
            # Nếu trùng >= 90% → Cảnh báo dùng nhầm file
            if match_pct >= 90:
                result['is_duplicate'] = True
                result['matched_date'] = date_str
                result['match_percentage'] = round(match_pct, 1)
                
                from datetime import datetime, timedelta
                today = datetime.now().strftime('%Y-%m-%d')
                
                if date_str == today:
                    result['warning_level'] = 'info'
                    result['message'] = f"✓ {source_key}: Khớp {match_pct:.0f}% với giao dịch hôm nay - Bình thường"
                else:
                    result['warning_level'] = 'warning'
                    result['message'] = f"⚠️ {source_key}: Trùng {match_pct:.0f}% với giao dịch ngày {date_str}. Có thể dùng nhầm file cũ!"
                
                return result
        
        result['message'] = f"✓ {source_key}: Không phát hiện trùng lặp"
        return result
    
    def check_all_files_duplicate(self, file_dfs: Dict[str, pd.DataFrame]) -> List[Dict[str, Any]]:
        """
        Kiểm tra tất cả các file đầu vào xem có bị dùng lại không.
        
        Args:
            file_dfs: Dictionary chứa tất cả DataFrames
        
        Returns:
            List các kết quả kiểm tra
        """
        results = []
        
        # Kiểm tra TON CU
        if 'ton_cu' in file_dfs and not file_dfs['ton_cu'].empty:
            results.append(self.check_ton_cu_duplicate(file_dfs['ton_cu']))
        
        # Kiểm tra các file giao dịch
        transaction_keys = ['gate_in', 'gate_out', 'nhap_tau', 'xuat_tau', 'nhap_shifting', 'xuat_shifting']
        for key in transaction_keys:
            if key in file_dfs and not file_dfs[key].empty:
                results.append(self.check_transactions_duplicate(file_dfs[key], key))
        
        return results








