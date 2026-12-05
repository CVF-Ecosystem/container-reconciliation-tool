"""Resolve ownership once before any carrier workbook is prepared."""
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import re

import pandas as pd

import config
from config import Col
from core.rc_events import GATE_DIRECTIONS, LEGACY_GATE_KEYS, MOVEMENT_LABELS

HOLD_REASON = 'CarrierHoldReason'
STOCK_KEYS = ('ton_cu', 'ton_moi')
EVIDENCE_COLUMNS = [Col.CONTAINER, Col.OPERATOR, Col.SOURCE_KEY, Col.TRANSACTION_TIME,
                    Col.SOURCE_FILE, 'OriginalSourceFile', 'SourceSheet', 'SourceRow',
                    'SourceSHA256', HOLD_REASON]


def carrier_token(value):
    return '' if pd.isna(value) else str(value).strip().casefold()


@dataclass(frozen=True)
class CarrierProfile:
    name: str
    aliases: tuple[str, ...]

    @property
    def stock_filename(self):
        return f"TON_{self.name.replace(' ', '_')}.xlsx"

    @property
    def external_recipient(self):
        return carrier_token(self.name) in {"vimc lines", "vimc", "vosco"}

    def time_policy(self):
        from utils.time_slot_filter import HANG_TAU_TIME_CONFIG, get_operator_time_config

        policies = {carrier_token(code): value for code, value in HANG_TAU_TIME_CONFIG.items()}
        for code in (self.name, *self.aliases):
            if carrier_token(code) in policies:
                return policies[carrier_token(code)]
        return config.CARRIER_TIME_POLICY_DEFAULTS.get(self.name, get_operator_time_config('DEFAULT'))


class CarrierRegistry:
    def __init__(self, mapping=None):
        self.profiles = {}
        self._claims = defaultdict(set)
        filenames = set()
        for name, aliases in (config.OPERATOR_MAPPING if mapping is None else mapping).items():
            if not isinstance(name, str) or not name.strip() or name != name.strip() or re.search(r'[<>:"/\\|?*\x00-\x1f]', name):
                raise ValueError(f'Invalid carrier name for workbook: {name!r}')
            if not isinstance(aliases, (list, tuple)) or not all(isinstance(alias, str) for alias in aliases):
                raise ValueError(f'Invalid carrier aliases for {name!r}')
            profile = CarrierProfile(name, tuple(aliases))
            filename = profile.stock_filename.casefold()
            if filename in filenames:
                raise ValueError(f'Carrier workbook names collide: {name!r}')
            filenames.add(filename)
            self.profiles[name] = profile
            for alias in (name, *aliases):
                if token := carrier_token(alias):
                    self._claims[token].add(name)
        self.profiles = {
            name: CarrierProfile(name, tuple(alias for alias in profile.aliases if self.resolve(alias) == name))
            for name, profile in self.profiles.items()
        }

    def resolve(self, value):
        claims = self._claims.get(carrier_token(value), ())
        return next(iter(claims)) if len(claims) == 1 else None

    @property
    def recipients(self):
        return {name: profile for name, profile in self.profiles.items()
                if profile.external_recipient}

    def hold_reason(self, value):
        return 'AMBIGUOUS_CARRIER' if self._claims.get(carrier_token(value)) else 'UNKNOWN_CARRIER'

    def claims(self, value):
        return self._claims.get(carrier_token(value), set())


@dataclass(frozen=True)
class ScopedCarrierData:
    profile: CarrierProfile
    source_frames: dict[str, pd.DataFrame]
    gate_movements: pd.DataFrame

    @property
    def opening(self):
        return self.source_frames['ton_cu']

    @property
    def closing(self):
        return self.source_frames['ton_moi']

    @property
    def gate_in(self):
        return self.source_frames['gate_in']

    @property
    def gate_out(self):
        return self.source_frames['gate_out']

    def stock_changes(self):
        leaving = self.opening.loc[~self.opening[Col.CONTAINER].isin(self.closing[Col.CONTAINER])]
        arriving = self.closing.loc[~self.closing[Col.CONTAINER].isin(self.opening[Col.CONTAINER])]
        return leaving, arriving


@dataclass(frozen=True)
class CarrierScope:
    carriers: dict[str, ScopedCarrierData]
    exceptions: pd.DataFrame
    held_opening: pd.DataFrame
    held_closing: pd.DataFrame


CARRIER_REPORT_COLUMNS = [
    Col.CONTAINER, Col.OPERATOR, Col.MOVE_TYPE, Col.TRANSACTION_TIME, "TransactionTimeField",
    Col.SOURCE_FILE, "SourceSheet", "SourceRow", "SourceSHA256", Col.FE, Col.ISO, Col.LOCATION,
]


def _report_schedule(profile, closing):
    from utils.time_slot_filter import HANG_TAU_TIME_CONFIG, parse_time, resolve_carrier_report_window
    if not profile.external_recipient:
        return None, "INTERNAL_ONLY"
    shift = "morning" if closing.hour == 8 else "afternoon"
    window = resolve_carrier_report_window(profile.name, closing.date(), shift)
    custom = {carrier_token(key) for key in HANG_TAU_TIME_CONFIG}
    if not (custom & {carrier_token(key) for key in (profile.name, *profile.aliases)}):
        return window, "CONFIRMED_CARRIER_SCHEDULE" if window else "CARRIER_SCHEDULE_UNVERIFIED"
    policy = profile.time_policy()
    rule = policy.get("ca_sang" if shift == "morning" else "ca_chieu") if policy.get("mode") == "split" else policy.get("time_range")
    try:
        cross_day = rule.get("cross_day", shift == "morning")
        from_time, to_time = parse_time(rule["from"]), parse_time(rule["to"])
        if window and (from_time, to_time, cross_day) == (window[0].time(), window[1].time(), shift == "morning"):
            return window, "OPERATOR_CONFIGURED"
        lookback = 1 if cross_day else 0
        if cross_day and closing.weekday() == 0 and rule.get("previous_business_day") is True:
            lookback = 3
        start = datetime.combine(closing.date() - timedelta(days=lookback), from_time)
        end = datetime.combine(closing.date(), to_time)
        if start >= end:
            raise ValueError("Khoảng giờ không tăng dần")
        return (start, end), "OPERATOR_CONFIGURED"
    except (AttributeError, KeyError, TypeError, ValueError):
        return None, "CARRIER_SCHEDULE_INVALID"
    return window


def earliest_carrier_movement_start(closing):
    schedules = (_report_schedule(profile, closing)[0] for profile in CarrierRegistry().profiles.values())
    return min((window[0] for window in schedules if window is not None), default=closing)


def declared_gate_coverage(input_dir, period, explicit=None):
    """A Gate export declaration and a physical stock period carry separate times."""
    from core.vtos_period import parse_local_timestamp
    from utils.exceptions import ValidationError
    from utils.time_slot_filter import resolve_carrier_report_window

    sidecar = input_dir / "vtos_gate_coverage.json"
    declared = None
    if sidecar.is_file():
        try:
            record = json.loads(sidecar.read_text(encoding="utf-8-sig"))
            if not isinstance(record, dict):
                raise ValueError("cần một khai báo dạng đối tượng")
            coverage_keys = set(record) - {"gate_source"}
            if coverage_keys == {"opening", "closing", "complete_gate_export"} and record["complete_gate_export"] is True:
                declared = (parse_local_timestamp(record["opening"]), parse_local_timestamp(record["closing"]))
            elif set(record) != {"gate_source"}:
                raise ValueError("cần opening, closing, complete_gate_export=true")
        except (OSError, ValueError) as error:
            raise ValidationError(f"vtos_gate_coverage.json không hợp lệ: {error}.") from error
    if explicit is not None and declared is not None and explicit != declared:
        raise ValidationError("Mốc xuất GATE đã nhập khác với vtos_gate_coverage.json.")
    if explicit is None and declared is None:
        shift = "morning" if period.slot == "8H" else "afternoon"
        nominal_start, nominal_end = resolve_carrier_report_window("VIMC Lines", period.closing.date(), shift)
        return max(nominal_start, period.opening or nominal_start), nominal_end, "UNCONFIRMED_NOMINAL_VTOS_EXPORT"
    start, end = explicit or declared
    if (any(not isinstance(value, datetime) or value.tzinfo is not None for value in (start, end))
            or start >= end or end > period.closing):
        raise ValidationError("Khoảng xuất GATE phải tăng dần và kết thúc trước hoặc đúng mốc tồn cuối.")
    return start, end, "EXPLICIT" if explicit is not None else sidecar.name


def select_gate_sources(files, input_dir, explicit=None):
    """Use one declared export family and preserve the roles of both split inputs."""
    from utils.exceptions import ValidationError

    sidecar = input_dir / "vtos_gate_coverage.json"
    declared = json.loads(sidecar.read_text(encoding="utf-8-sig")).get("gate_source") if sidecar.is_file() else None
    if explicit is not None and declared is not None and explicit != declared:
        raise ValidationError("Cách chọn nguồn GATE khác với vtos_gate_coverage.json.")
    chosen = explicit if explicit is not None else declared
    combined = ("gate_combined",)
    split = ("gate_in", "gate_out")
    has_combined = "gate_combined" in files
    has_split = any(role in files for role in split)
    if chosen is None and has_combined and has_split:
        raise ValidationError(
            "Có cả GATE chung và GATE tách. Chọn combined/split qua --vtos-gate-source hoặc gate_source "
            "trong vtos_gate_coverage.json.",
            {"source_reason": "AMBIGUOUS_GATE_SOURCE", "candidates": ["combined", "split"]},
        )
    if chosen not in (None, "combined", "split"):
        raise ValidationError("Chọn nguồn GATE bằng combined hoặc split.")
    roles = combined if chosen == "combined" or (chosen is None and has_combined) else split
    missing = [role for role in roles if role not in files]
    if missing:
        raise ValidationError(f"Thiếu nguồn GATE: {', '.join(missing)}. GATE tách cần cả IN và OUT.",
                              {"source_reason": "INCOMPLETE_GATE_SOURCE", "missing": missing})
    return roles


def gate_export_inputs(inputs):
    """Maintain the combined manifest representation and keep each split input separately."""
    if "gate_combined" in inputs:
        return inputs["gate_combined"]
    return {role: inputs[role] for role in GATE_DIRECTIONS}


def matching_stock_source(stock, closing):
    """A physical stock source explicitly named for another cutoff is ineligible."""
    if not stock:
        return None
    named_hours = re.findall(r"(?<!\d)(8|15)\s*H\b", stock["file"], re.IGNORECASE)
    return stock if not named_hours or {str(closing.hour)} == set(named_hours) else None


def carrier_gate_time_issues(file_dfs, closing, *, include_invalid=False):
    """Find relevant unresolved endpoints and invalid Gate times without assigning ownership."""
    registry = CarrierRegistry()
    boundaries = {}
    for name, profile in registry.profiles.items():
        window, _ = _report_schedule(profile, closing)
        if window is None:
            continue
        for key in GATE_DIRECTIONS:
            frame = file_dfs.get(key)
            if frame is None or frame.empty:
                continue
            operator = frame[Col.OPERATOR] if Col.OPERATOR in frame else frame.get("Hãng KT")
            if operator is None:
                continue
            stamp = pd.to_datetime(frame[Col.TRANSACTION_TIME], errors="coerce")
            at_endpoint = stamp.isin(window)
            claims_carrier = operator.map(lambda code: name in registry.claims(code) or not carrier_token(code))
            masks = [("UNRESOLVED_REPORT_BOUNDARY", at_endpoint)]
            if include_invalid:
                masks.append(("INVALID_GATE_TIME", stamp.isna()))
            for reason, mask in masks:
                detail = frame.loc[mask & claims_carrier].reindex(columns=CARRIER_REPORT_COLUMNS)
                if not detail.empty:
                    rows = detail.astype(object).where(detail.notna(), None).to_dict("records")
                    boundaries.setdefault(name, {}).setdefault(reason, []).extend(rows)
    return boundaries


def _report_missing_intervals(window, covered):
    """Subtract the proven export ranges from the requested recipient range."""
    start, end = window
    missing = []
    for covered_start, covered_end in sorted(covered):
        if covered_end <= start or covered_start >= end:
            continue
        if covered_start > start:
            missing.append((start, covered_start))
        start = max(start, covered_end)
        if start >= end:
            break
    if start < end:
        missing.append((start, end))
    return missing


CARRIER_AUDIT_WORKBOOK = "6_Ton_Theo_Hang/0_TONG_HOP_TAT_CA.xlsx"
VERIFIED_GATE_SHEET = "Nguon_Gate_Da_Doc"


def prior_report_sources(output_dir, reference, earliest):
    """Reuse only manifest-checked successful prior export rows and their declaration."""
    from core.rc_manifest import sha256
    from utils.exceptions import ValidationError
    from utils.rc_excel import report_io_path

    root = Path(output_dir).resolve()
    sources = []
    visited = set()
    while reference:
        name = reference["folder"]
        folder = (root / name).resolve()
        if folder.parent != root or name in visited:
            raise ValidationError("Đường dẫn bằng chứng GATE kỳ trước bị lặp hoặc nằm ngoài kết quả.")
        visited.add(name)
        manifest_path = report_io_path(folder / "run_manifest.json")
        if not manifest_path.is_file() or sha256(manifest_path) != reference["sha256"]:
            raise ValidationError("Bản ghi nguồn GATE kỳ trước không khớp mã băm.")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        previous = manifest["vtos_period"]
        if datetime.fromisoformat(previous["closing_snapshot"]) < earliest:
            break
        declaration = previous.get("carrier_gate_export")
        artifact = report_io_path(folder / CARRIER_AUDIT_WORKBOOK)
        if (manifest.get("status") == "SUCCESS" and previous.get("carrier_gate_audit") and declaration
                and declaration["declaration"] != "UNCONFIRMED_NOMINAL_VTOS_EXPORT"):
            expected = manifest.get("reports", {}).get(CARRIER_AUDIT_WORKBOOK)
            if not expected or not artifact.is_file() or sha256(artifact) != expected:
                raise ValidationError("Bảng nguồn GATE kỳ trước đã thay đổi.")
            exports = pd.read_excel(artifact, sheet_name=None, dtype={Col.CONTAINER: str}, keep_default_na=False)
            start, end = map(datetime.fromisoformat, declaration["window"])
            sources.append({
                "opening": start, "closing": end, "source": gate_export_inputs(manifest["inputs"]),
                "declaration": declaration["declaration"], "history_run_id": manifest["run_id"],
                "rows": exports[VERIFIED_GATE_SHEET],
                "exceptions": exports.get("Hang_Can_Xac_Minh", pd.DataFrame()),
            })
        reference = previous.get("predecessor")
    return sources


def gate_audit_rows(scope):
    return pd.concat((carrier.gate_movements for carrier in scope.carriers.values()), ignore_index=True) if scope.carriers else pd.DataFrame()


def assess_carrier_reports(scope, file_dfs, context):
    """Join each carrier schedule to ownership, verified coverage and actual closing stock."""
    closing = context["closing"]
    ledger = context["sources"]
    coverage = [(source["opening"], source["closing"]) for source in ledger
                if source["declaration"] != "UNCONFIRMED_NOMINAL_VTOS_EXPORT"]
    prior_boundaries_frames = {key: [file_dfs.get(key, pd.DataFrame())] for key in GATE_DIRECTIONS}
    for source in ledger[1:]:
        rows = source["rows"]
        for key in GATE_DIRECTIONS:
            if Col.SOURCE_KEY in rows:
                prior_boundaries_frames[key].append(rows.loc[rows[Col.SOURCE_KEY].eq(key)])
    time_issues = carrier_gate_time_issues(
        {key: pd.concat(frames, ignore_index=True) for key, frames in prior_boundaries_frames.items()},
        closing,
    )
    all_exceptions = pd.concat([scope.exceptions, *(source["exceptions"] for source in ledger[1:])], ignore_index=True)
    registry = CarrierRegistry()
    assessments = {}
    for name, carrier in scope.carriers.items():
        if not carrier.profile.external_recipient:
            continue
        window, schedule = _report_schedule(carrier.profile, closing)
        assessment = {
            "carrier": name, "status": "BLOCKED", "reasons": [], "stock_as_of": closing.isoformat(),
            "window": None, "missing_intervals": [], "movement_rows": None,
            "source_exports": [],
            "schedule_basis": schedule,
        }
        assessments[name] = (assessment, None)
        approved = context.get("approved_stock")
        if approved is None or not context.get("approval_digest"):
            assessment["reasons"].append("MANUAL_STOCK_PENDING")
        if window is None:
            assessment["reasons"].append(schedule)
            continue
        start, end = window
        assessment["window"] = [start.isoformat(), end.isoformat()]
        missing = _report_missing_intervals(window, coverage)
        assessment["missing_intervals"] = [[a.isoformat(), b.isoformat()] for a, b in missing]
        for source in ledger:
            if source["opening"] < end and source["closing"] > start:
                export = {
                    "window": [source["opening"].isoformat(), source["closing"].isoformat()],
                    "input": source["source"],
                    "declaration": source["declaration"],
                }
                if "history_run_id" in source:
                    export["history_run_id"] = source["history_run_id"]
                assessment["source_exports"].append(export)
        if missing:
            assessment["reasons"].append("INCOMPLETE_GATE_COVERAGE")
        if missing and ledger[0]["declaration"] == "UNCONFIRMED_NOMINAL_VTOS_EXPORT":
            assessment["reasons"].append("GATE_COVERAGE_UNCONFIRMED")
        covering = sorted((max(start, a), min(end, b)) for a, b in coverage if a < end and b > start)
        if any(a < prior_end for (_, prior_end), (a, _) in zip(covering, covering[1:])):
            assessment["reasons"].append("AMBIGUOUS_GATE_COVERAGE")
        if name in time_issues:
            assessment["reasons"].append("UNRESOLVED_REPORT_BOUNDARY")
            assessment["boundary_rows"] = time_issues[name]["UNRESOLVED_REPORT_BOUNDARY"]
        if not context["stock_source"] or closing != end:
            assessment["reasons"].append("MATCHING_STOCK_MISSING")
        exceptions = all_exceptions
        if not exceptions.empty:
            possibly_carrier = exceptions[Col.OPERATOR].map(
                lambda code: name in registry.claims(code) or not carrier_token(code)
            )
            stamp = pd.to_datetime(exceptions[Col.TRANSACTION_TIME], errors="coerce")
            gate = exceptions[Col.SOURCE_KEY].isin(GATE_DIRECTIONS)
            relevant = exceptions.loc[possibly_carrier & (
                (gate & (stamp.isna() | stamp.between(start, end))) | exceptions[Col.SOURCE_KEY].eq("ton_moi")
            )]
            if not relevant.empty:
                assessment["reasons"].append("UNRESOLVED_CARRIER_ROWS")
                assessment["held_rows"] = len(relevant)
        if assessment["reasons"]:
            continue
        frames = dict(carrier.source_frames)
        gate_frames = [carrier.gate_movements]
        for source in ledger[1:]:
            rows = source["rows"]
            gate_frames.append(rows.loc[rows["Lines"].eq(name)] if "Lines" in rows else carrier.gate_movements.iloc[:0])
        eligible = []
        for source, rows in zip(ledger, gate_frames):
            if rows.empty:
                continue
            times = pd.to_datetime(rows[Col.TRANSACTION_TIME], errors="coerce")
            in_report = times.gt(start) & times.lt(end)
            in_source = times.between(source["opening"], source["closing"])
            if (in_report & ~in_source).any():
                assessment["reasons"].append("AMBIGUOUS_GATE_COVERAGE")
                break
            eligible.append(rows.loc[in_report])
        if assessment["reasons"]:
            continue
        gates = pd.concat(eligible, ignore_index=True) if eligible else carrier.gate_movements.iloc[:0]
        if not gates.empty:
            gates = gates.sort_values(Col.TRANSACTION_TIME, kind="stable")
            identity = [Col.CONTAINER, Col.SOURCE_KEY, Col.TRANSACTION_TIME]
            if gates.duplicated(identity).any():
                assessment["reasons"].append("AMBIGUOUS_GATE_COVERAGE")
                continue
        for key in GATE_DIRECTIONS:
            frames[key] = gates.loc[gates[Col.SOURCE_KEY].eq(key)] if not gates.empty else frames[key].iloc[:0]
        held = set(scope.exceptions.get(Col.CONTAINER, []))
        owners = approved[Col.OPERATOR].map(registry.resolve)
        frames["ton_moi"] = approved.loc[owners.eq(name) & ~approved[Col.CONTAINER].isin(held)].copy()
        assessment.update(status="COMPLETE", movement_rows=len(gates), stock_rows=len(frames["ton_moi"]),
                          stock_source=context["stock_source"], stock_basis="B14_APPROVED", approval_digest=context["approval_digest"])
        assessments[name] = (assessment, replace(carrier, source_frames=frames, gate_movements=gates))
    return assessments


def _transfer_proven(rows):
    """A new owner may enter only after the prior owner's verified departure."""
    opening, closing, events = rows
    if len(opening) > 1 or len(closing) > 1 or not events:
        return False
    if any(pd.isna(event[0]) for event in events) or len({event[0] for event in events}) != len(events):
        return False
    current = opening[0] if opening else None
    for _, direction, owner in sorted(events):
        if direction == 'IN' and current is None:
            current = owner
        elif direction == 'OUT' and current == owner:
            current = None
        else:
            return False
    return current == (closing[0] if closing else None)


def build_carrier_scope(all_dfs, *, registry=None, operator_mismatch=None,
                        legacy_claims=None, allow_incomplete_movements=False):
    registry = CarrierRegistry() if registry is None else registry
    frames, owners = {}, {}
    evidence = []
    held = set()
    empty = pd.DataFrame(columns=[Col.CONTAINER, Col.OPERATOR])
    ownership = defaultdict(lambda: ([], [], []))
    supplemental = defaultdict(set)
    unsequenced = set()
    gate_evidence = defaultdict(set)
    complete_gates = []

    def hold(key, rows, reason):
        if rows.empty:
            return
        held.update(rows[Col.CONTAINER].dropna())
        detail = rows.reindex(columns=EVIDENCE_COLUMNS).copy()
        detail[Col.SOURCE_KEY] = key
        detail[HOLD_REASON] = reason
        evidence.append(detail)

    for key in (*STOCK_KEYS, *MOVEMENT_LABELS):
        frame = all_dfs.get(key, empty)
        if not frame.empty and Col.CONTAINER not in frame:
            raise ValueError(f'{key}: carrier scope requires container IDs')
        frame = frame.reindex(columns=frame.columns.union(empty.columns, sort=False)).reset_index(drop=True)
        frames[key] = frame
        codes = frame[Col.OPERATOR]
        labels = codes.map(registry.resolve)
        owners[key] = labels
        unresolved = labels.isna()
        if unresolved.any():
            reasons = codes.loc[unresolved].map(registry.hold_reason)
            for reason in reasons.unique():
                hold(key, frame.loc[reasons.index[reasons.eq(reason)]], reason)
        known = labels.notna()
        if key in STOCK_KEYS:
            for cid, owner in zip(frame.loc[known, Col.CONTAINER], labels.loc[known]):
                ownership[cid][STOCK_KEYS.index(key)].append(owner)
            hold(key, frame.loc[frame[Col.CONTAINER].duplicated(keep=False)], 'CARRIER_CONFLICT')
        elif not frame.empty:
            time = pd.to_datetime(frame.get(Col.TRANSACTION_TIME, pd.Series(None, index=frame.index, dtype='object')), errors='coerce')
            expected = 'IN' if key in config.INBOUND_KEYS else 'OUT'
            direction = frame.get(Col.MOVE_TYPE, pd.Series(None, index=frame.index, dtype='object'))
            source = frame.get(Col.SOURCE_KEY, pd.Series(None, index=frame.index, dtype='object'))
            valid = time.notna() & direction.eq(expected) & source.eq(key)
            if allow_incomplete_movements:
                conflicting = (direction.notna() & direction.ne(expected)) | (source.notna() & source.ne(key))
                hold(key, frame.loc[conflicting], 'AMBIGUOUS_MOVEMENT')
                sparse = known & ~valid & ~conflicting
                for cid, owner in zip(frame.loc[sparse, Col.CONTAINER], labels.loc[sparse]):
                    supplemental[cid].add(owner)
                    unsequenced.add(cid)
            else:
                hold(key, frame.loc[~valid], 'AMBIGUOUS_MOVEMENT')
            accepted = known & valid
            if key in GATE_DIRECTIONS:
                complete_gates.append(frame.loc[accepted])
            for cid, timestamp, owner in zip(frame.loc[accepted, Col.CONTAINER], time.loc[accepted], labels.loc[accepted]):
                ownership[cid][2].append((timestamp, expected, owner))
                if key in GATE_DIRECTIONS:
                    gate_evidence[cid].add((timestamp, key, owner))

    if legacy_claims is not None:
        for row in legacy_claims.to_dict('records'):
            cid = row[Col.CONTAINER]
            operator = row.get(Col.OPERATOR)
            owner = registry.resolve(operator)
            if owner is None:
                hold('legacy_movements', pd.DataFrame([row]), registry.hold_reason(operator))
                continue
            supplemental[cid].add(owner)
            if row.get('MovementSourceKey') in GATE_DIRECTIONS:
                key = row['MovementSourceKey']
                stamp = row.get('MovementTime')
            else:
                key = row.get(Col.SOURCE_KEY)
                stamp = row.get(Col.TRANSACTION_TIME)
            if key not in GATE_DIRECTIONS:
                key = LEGACY_GATE_KEYS.get(str(row.get('NguonGoc')).strip().upper())
            direction = row.get(Col.MOVE_TYPE)
            if key and pd.notna(direction) and direction != GATE_DIRECTIONS[key]:
                hold('legacy_movements', pd.DataFrame([row]), 'AMBIGUOUS_MOVEMENT')
                continue
            evidence_key = (pd.to_datetime(stamp, errors='coerce'), key, owner)
            if evidence_key not in gate_evidence[cid]:
                unsequenced.add(cid)

    conflicts, ambiguous = set(), set()
    for cid in ownership.keys() | supplemental.keys():
        rows = ownership[cid]
        opening, closing, events = rows
        if cid in held:
            continue
        if len({event[0] for event in events}) != len(events):
            ambiguous.add(cid)
        else:
            observed = set(opening + closing + [event[2] for event in events]) | supplemental[cid]
            if len(observed) > 1 and (cid in unsequenced or not _transfer_proven(rows)):
                conflicts.add(cid)
    if operator_mismatch is not None and not operator_mismatch.empty:
        conflicts.update(operator_mismatch[Col.CONTAINER])
    for key, frame in frames.items():
        hold(key, frame.loc[frame[Col.CONTAINER].isin(conflicts)], 'CARRIER_CONFLICT')
        hold(key, frame.loc[frame[Col.CONTAINER].isin(ambiguous)], 'AMBIGUOUS_MOVEMENT')
    if legacy_claims is not None:
        hold('legacy_movements', legacy_claims.loc[legacy_claims[Col.CONTAINER].isin(conflicts)], 'CARRIER_CONFLICT')

    gates = pd.concat(complete_gates, ignore_index=True) if complete_gates else empty
    gate_owners = gates[Col.OPERATOR].map(registry.resolve)

    def for_carrier(frame, labels, name):
        return frame.loc[labels.eq(name) & ~frame[Col.CONTAINER].isin(held)].assign(Lines=name)

    def gate_movements(name):
        scoped = for_carrier(gates, gate_owners, name)
        return scoped if scoped.empty else scoped.sort_values(Col.TRANSACTION_TIME, kind='stable')

    carriers = {
        name: ScopedCarrierData(
            profile,
            {key: for_carrier(frame, owners[key], name) for key, frame in frames.items()},
            gate_movements(name),
        )
        for name, profile in registry.profiles.items()
    }
    return CarrierScope(
        carriers,
        pd.concat(evidence, ignore_index=True) if evidence else pd.DataFrame(columns=EVIDENCE_COLUMNS),
        frames['ton_cu'].loc[frames['ton_cu'][Col.CONTAINER].isin(held)],
        frames['ton_moi'].loc[frames['ton_moi'][Col.CONTAINER].isin(held)],
    )
