"""Independent-review counterexamples converted to regression tests (no SMTP/data production)."""
from datetime import date, datetime
import json
import sqlite3
from types import SimpleNamespace
from pathlib import Path
import pandas as pd
import pytest
from openpyxl import Workbook, load_workbook
from config import Col
from data.data_loader import load_and_transform_one_file
from data.data_transformer import apply_business_rules, standardize_datetime_columns, assign_transaction_time
from core.rc_integrity import validate_and_scope, stock_attribute_issues, snapshot_digest, movement_sequence
from core.rc_manifest import REQUIRED_REPORTS, inspect_reports, verify_saved_snapshot, data_status
from core.rc_events import persist_events, gate_only, link_inventory_change, enrich_gate_evidence
from core.rc_publish import prepare_state, publish_state, current_state, publication_lock
from utils.exceptions import ValidationError
from utils.rc_excel import write_text_excel

START, END = datetime(2026,1,8,8), datetime(2026,1,8,15)


def stock(ids=('A',)):
    return pd.DataFrame({Col.CONTAINER:list(ids),Col.OPERATOR:['VMC']*len(ids),Col.FE:['E']*len(ids),Col.ISO:['22G1']*len(ids),Col.LOCATION:['A01']*len(ids)})


def move(cid='B', key='gate_in', direction='IN', ts='2026-01-08 09:00', row=2):
    return stock((cid,)).assign(**{Col.SOURCE_KEY:key,Col.MOVE_TYPE:direction,Col.TRANSACTION_TIME:pd.Timestamp(ts),Col.PHUONG_AN:'LUU RONG',Col.VAO_RA:'VAO' if direction=='IN' else 'RA',Col.SOURCE_FILE:'gate.xlsx','SourceRow':row,'SourceSheet':'Sheet1','SourceSHA256':'a'*64})


def scope(path, **sources):
    return validate_and_scope({'ton_cu':stock(),'ton_moi':stock(('A','B')),**sources},path,START,END)


def test_conflicting_explicit_direction_rejected(tmp_path):
    frame = move().assign(**{Col.VAO_RA:'RA'})
    frame = apply_business_rules(frame)
    with pytest.raises(ValidationError): scope(tmp_path,gate_in=frame)
    assert (tmp_path/'rejected_movements.xlsx').exists()


def test_repeated_in_not_silent(tmp_path):
    with pytest.raises(ValidationError, match='Chuỗi'):
        scope(tmp_path,gate_in=pd.concat([move(),move(ts='2026-01-08 10:00',row=3)]))
    rejected=pd.read_excel(tmp_path/'rejected_sequence.xlsx')
    assert rejected['SourceRow'].tolist()==[3]
    assert rejected['RejectReason'].tolist()==['IN_WHILE_PRESENT']


def test_out_while_absent(tmp_path):
    with pytest.raises(ValidationError, match='Chuỗi'):
        scope(tmp_path,gate_out=move(key='gate_out',direction='OUT'))


def test_valid_in_out_in_replay(tmp_path):
    data=scope(tmp_path,gate_in=pd.concat([move(),move(ts='2026-01-08 11:00',row=4)]),gate_out=move(key='gate_out',direction='OUT',ts='2026-01-08 10:00',row=3))
    r=movement_sequence(data)
    assert r['issues'].empty and r['expected']=={'A','B'} and r['balance']==2


def test_blank_operator_blocks_and_other_attributes_warn(tmp_path):
    bad=stock().assign(**{Col.OPERATOR:'  '})
    with pytest.raises(ValidationError): validate_and_scope({'ton_cu':bad,'ton_moi':bad},tmp_path)
    data={'ton_cu':stock(),'ton_moi':stock().assign(**{Col.FE:None})}
    checked=validate_and_scope(data,tmp_path)
    assert stock_attribute_issues(checked)
    ctx=SimpleNamespace(period_start=START,period_end=END,file_dfs=checked,quality_warnings=[],main_results={})
    assert data_status(ctx)=='REVIEW_REQUIRED'


def test_duplicate_header_before_pandas(tmp_path):
    p=tmp_path/'dupe.xlsx'; w=Workbook();w.active.append([Col.CONTAINER,Col.CONTAINER,Col.OPERATOR]);w.active.append(['A','B','VMC']);w.save(p)
    with pytest.raises(ValidationError,match='trùng'): load_and_transform_one_file(p,p.name,'ton_moi',tmp_path,1)


def test_two_data_sheets_require_profile_and_keep_rows(tmp_path):
    p=tmp_path/'two.xlsx';w=Workbook();w.active.append([Col.CONTAINER,Col.OPERATOR]);w.active.append(['A','VMC']);s=w.create_sheet('More');s.append([Col.CONTAINER,Col.OPERATOR]);s.append(['B','VMC']);w.save(p)
    with pytest.raises(ValidationError,match='sheet'): load_and_transform_one_file(p,p.name,'ton_moi',tmp_path,1)
    frame=load_and_transform_one_file(p,p.name,'ton_moi',tmp_path,1,sheet_names=['Sheet','More'])
    assert frame[Col.CONTAINER].tolist()==['A','B']
    assert frame['SourceSheet'].tolist()==['Sheet','More'] and frame['SourceRow'].tolist()==[2,2]


def test_precise_timestamp_preferred_over_date_only():
    frame=pd.DataFrame({Col.MOVE_TYPE:['OUT'],Col.NGAY_RA_BAI:['08/01/2026'],Col.XE_RA_CONG:['08/01/2026 13:00']})
    parsed=assign_transaction_time(standardize_datetime_columns(frame))
    assert parsed[Col.TRANSACTION_TIME].iloc[0]==pd.Timestamp('2026-01-08 13:00')
    assert parsed['TransactionTimeField'].iloc[0]==Col.XE_RA_CONG
    frame=pd.DataFrame({Col.MOVE_TYPE:['OUT'],Col.NGAY_RA_BAI:['08/01/2026']})
    assert pd.isna(assign_transaction_time(standardize_datetime_columns(frame))[Col.TRANSACTION_TIME].iloc[0])


def test_excel_cell_precision(tmp_path):
    p=tmp_path/'time.xlsx';w=Workbook();ws=w.active;ws.append([Col.CONTAINER,Col.NGAY_RA_BAI,Col.XE_RA_CONG]);ws.append(['B',datetime(2026,1,8),datetime(2026,1,8,13)]);ws['B2'].number_format='dd/mm/yyyy';ws['C2'].number_format='dd/mm/yyyy hh:mm';w.save(p)
    data=load_and_transform_one_file(p,p.name,'gate_out',tmp_path,1)
    assert data[Col.TRANSACTION_TIME].iloc[0]==pd.Timestamp('2026-01-08 13:00')


def test_formula_like_text_literal(tmp_path):
    p=tmp_path/'source.xlsx';w=Workbook();w.active.append([Col.CONTAINER,Col.OPERATOR,'Remark']);w.active.append(['A','VMC','=1+1']);w.active['C2'].data_type='s';w.save(p)
    load_and_transform_one_file(p,p.name,'ton_moi',tmp_path,1)
    book=load_workbook(tmp_path/'cleaned_ton_moi.xlsx'); row=list(book.active[1]); idx=[c.value for c in row].index('Remark')+1
    assert book.active.cell(2,idx).data_type=='s' and book.active.cell(2,idx).value=='=1+1';book.close()
    p2=tmp_path/'openpyxl.xlsx'
    with pd.ExcelWriter(p2,engine='openpyxl') as writer: write_text_excel(pd.DataFrame({'Remark':['=1+1']}),writer)
    book=load_workbook(p2);assert book.active['A2'].data_type=='s';book.close()


def test_formula_without_cached_data_rejected(tmp_path):
    p=tmp_path/'formula.xlsx';w=Workbook();w.active.append([Col.CONTAINER,Col.OPERATOR,'Remark']);w.active.append(['A','VMC','=1+1']);w.save(p)
    with pytest.raises(ValidationError,match='cached'): load_and_transform_one_file(p,p.name,'ton_moi',tmp_path,1)


def test_wrong_manifest_date_slot_review_denied(tmp_path):
    db_path=tmp_path/'db.sqlite'; folder=tmp_path/'report';folder.mkdir()
    with sqlite3.connect(db_path) as conn:
        conn.execute('CREATE TABLE runs (id INTEGER PRIMARY KEY, report_folder TEXT, run_timestamp TEXT, time_slot TEXT)')
        conn.execute('INSERT INTO runs VALUES (1,?,?,?)',(str(folder),'2026-01-07T15:00:00','15H'))
    manifest={'status':'SUCCESS','data_status':'NO_KNOWN_EXCEPTION','time_slot':'15H','period_start':'2026-01-07T08:00:00','period_end':'2026-01-07T15:00:00','business_timestamp':'2026-01-07T15:00:00','snapshot_digest':snapshot_digest(stock())}
    db=SimpleNamespace(db_path=db_path)
    for changes in ({'time_slot':'8H'},{'period_start':'2025-05-01T08:00:00'},{'data_status':'REVIEW_REQUIRED'},{'period_end':None}):
        (folder/'run_manifest.json').write_text(json.dumps(dict(manifest,**changes)))
        assert not verify_saved_snapshot(db,date(2026,1,8),'8H',stock())
    (folder/'run_manifest.json').write_text(json.dumps(manifest));assert verify_saved_snapshot(db,date(2026,1,8),'8H',stock())


def test_failed_staging_leaves_previous_pointer_and_db(tmp_path):
    with sqlite3.connect(tmp_path/'history.db') as db:
        db.execute('CREATE TABLE x (n INTEGER)');db.execute('INSERT INTO x VALUES(1)')
    run1='1'*32; run2='2'*32
    first=prepare_state(tmp_path,run1,'history.db');folder=tmp_path/'r1';folder.mkdir();(folder/'run_manifest.json').write_text(json.dumps({'status':'SUCCESS','run_id':run1}));publish_state(tmp_path,run1,folder)
    assert current_state(tmp_path)==first
    staged=prepare_state(tmp_path,run2,'history.db')
    with sqlite3.connect(staged/'history.db') as db: db.execute('UPDATE x SET n=2')
    with sqlite3.connect(current_state(tmp_path)/'history.db') as db: assert db.execute('SELECT n FROM x').fetchone()[0]==1
    folder2=tmp_path/'r2';folder2.mkdir();(folder2/'run_manifest.json').write_text(json.dumps({'status':'PARTIAL','run_id':run2}))
    with pytest.raises(RuntimeError): publish_state(tmp_path,run2,folder2)
    assert current_state(tmp_path)==first
    (folder2/'run_manifest.json').write_text(json.dumps({'status':'SUCCESS','run_id':run2}));publish_state(tmp_path,run2,folder2)
    assert current_state(tmp_path)==staged
    with sqlite3.connect(first/'history.db') as db: assert db.execute('SELECT n FROM x').fetchone()[0]==1


def test_concurrent_writer_refused(tmp_path):
    with publication_lock(tmp_path):
        with pytest.raises(FileExistsError):
            with publication_lock(tmp_path): pass
    assert not (tmp_path/'.rc2_publish.lock').exists()


def test_same_business_values_different_physical_rows_retained():
    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE container_transactions (transaction_date TEXT,container_id TEXT,move_type TEXT,source_key TEXT,phuong_an TEXT,fe TEXT,iso TEXT,operator TEXT,location TEXT,transaction_timestamp TEXT,event_key TEXT UNIQUE,source_hash TEXT,source_file TEXT,source_sheet TEXT,source_row TEXT)')
        frames=pd.concat([move(row=2),move(row=3)])
        assert persist_events(db,frames)==2
        assert persist_events(db,frames)==0
        assert db.execute('SELECT source_row FROM container_transactions ORDER BY source_row').fetchall()==[('2',),('3',)]


def test_gate_filter_excludes_ship_and_unknown():
    frame=pd.concat([move(key='nhap_tau'),move(key='gate_in')],ignore_index=True)
    assert gate_only(frame)[Col.SOURCE_KEY].tolist()==['gate_in']
    assert gate_only(frame.iloc[:1]).empty
    assert gate_only(stock()).empty


def test_gate_enrichment_uses_exact_event_not_last_row():
    first=move(row=2).assign(**{'Số xe / Sà lan':'OLD'})
    second=move(ts='2026-01-08 11:00',row=3).assign(**{'Số xe / Sà lan':'NEW'})
    gates=pd.concat([second,first],ignore_index=True)
    linked=link_inventory_change(stock(('B',)),{'gate_in':gates},'IN')
    result=enrich_gate_evidence(linked,gates,None)
    assert result['Số xe / Sà lan'].tolist()==['NEW']
    assert result['MovementSourceRow'].tolist()==[3]
    with pytest.raises(ValueError,match='ambiguous'): enrich_gate_evidence(linked,pd.concat([gates,second]),None)


def test_reports_must_contain_real_required_summary(tmp_path):
    for name,sheets in REQUIRED_REPORTS.items():
        path=tmp_path/name;path.parent.mkdir(exist_ok=True,parents=True);w=Workbook();w.remove(w.active)
        for sheet in sheets:
            ws=w.create_sheet(sheet);ws.append(['Status'])
        w.save(path)
    with pytest.raises(RuntimeError,match='summary is empty'): inspect_reports(tmp_path)


def test_preview_is_not_published():
    ctx=SimpleNamespace(period_start=None,period_end=None,file_dfs={'ton_cu':stock(),'ton_moi':stock()},quality_warnings=[],main_results={})
    assert data_status(ctx)=='PREVIEW_ONLY'


def test_report_content_gate_positive_and_wrong_container(tmp_path, monkeypatch):
    # This fixture isolates the mandatory non-carrier detail workbooks.
    monkeypatch.setattr("reports.report_generator.inspect_carrier_reports", lambda *_: [])
    detail = stock(('A',))
    summary = pd.DataFrame({'Hang muc':['TONG TON BAI'],'So luong':[1]})
    data = {'ton_cu': detail, 'ton_moi': detail}
    main = {'raw_data':data,'ton_chuan':detail, 'master_log':detail,'timeline':detail}
    result = {'summary_df':summary,'main_results':main,'inventory_change_results':{}}
    detail_sheets={'Ton_Chuan','All_Moves','Timeline'}
    for filename,sheets in REQUIRED_REPORTS.items():
        path=tmp_path/filename;path.parent.mkdir(exist_ok=True,parents=True);book=Workbook();book.remove(book.active)
        for sheet in sheets:
            ws=book.create_sheet(sheet)
            if sheet=='1_Tong_Hop_Chinh': ws.append(list(summary.columns));ws.append(['TONG TON BAI',1])
            elif sheet=='Can_Doi':
                ws.append(['Hạng mục','Giá trị'])
                for row in [('Tồn cũ',1),('Nhập (Gate In + Nhập tàu)',0),('Xuất (Gate Out + Xuất tàu)',0),('Tồn mới dự kiến',1),('Tồn mới thực tế',1),('Chênh lệch',0),('Trạng thái','✅ CÂN ĐỐI')]:ws.append(row)
            elif sheet in detail_sheets: ws.append(list(detail.columns));ws.append(detail.iloc[0].tolist())
            else: ws.append(['Status'])
        book.save(path)
    assert len(inspect_reports(tmp_path,result))==len(REQUIRED_REPORTS)
    path=tmp_path/'2. TON_BAI_CHUAN.xlsx';book=load_workbook(path);book['Ton_Chuan']['A2']='B';book.save(path);book.close()
    with pytest.raises(RuntimeError,match='container IDs'):inspect_reports(tmp_path,result)


def test_gate_enrichment_cross_operator_is_blocked():
    gates=move().assign(**{Col.OPERATOR:'VFC','Số xe / Sà lan':'OTHER'})
    linked=link_inventory_change(stock(('B',)),{'gate_in':gates},'IN')
    with pytest.raises(ValueError,match='operator'):enrich_gate_evidence(linked,gates,None)
