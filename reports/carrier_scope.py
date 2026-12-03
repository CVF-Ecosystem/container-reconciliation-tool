"""Resolve ownership once before any carrier workbook is prepared."""
from collections import defaultdict
from dataclasses import dataclass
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

    def hold_reason(self, value):
        return 'AMBIGUOUS_CARRIER' if self._claims.get(carrier_token(value)) else 'UNKNOWN_CARRIER'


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
