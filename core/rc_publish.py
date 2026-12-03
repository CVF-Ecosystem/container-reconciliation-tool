"""Local single-writer publication: stage a complete state then atomically swap a pointer.

Reports remain in unique run directories. Legacy state is left untouched. No cross-file
atomicity claim: the pointer alone determines which prepared state is visible.
"""
import json
import os
import re
import sqlite3
from contextlib import contextmanager, closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from utils.rc_excel import report_io_path

POINTER = 'rc2_current.json'
STATES = '.rc2_state'
LOCK = '.rc2_publish.lock'


@dataclass(frozen=True)
class PublishedRun:
    run_id: str
    state_dir: Path
    report_folder: Path
    manifest: dict
    published_at: str | None


def _require_inside(root, *paths):
    resolved_root = report_io_path(root).resolve()
    for path in paths:
        resolved = report_io_path(path).resolve()
        if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
            raise RuntimeError('Publication points outside output root')


def _validated_run(output_dir, info):
    root = Path(output_dir)
    run_id = info['run_id']
    if not isinstance(run_id, str) or not re.fullmatch(r'[a-f0-9]{32}', run_id):
        raise RuntimeError('Invalid publication pointer')
    state = root / STATES / run_id
    folder = Path(info['report_folder'])
    _require_inside(root, folder, state, folder / 'run_manifest.json')
    data = json.loads(report_io_path(folder / 'run_manifest.json').read_text(encoding='utf-8'))
    if data.get('status') != 'SUCCESS' or data.get('run_id') != run_id or not report_io_path(state).is_dir():
        raise RuntimeError('Published state incomplete; restore previous pointer from backup')
    return PublishedRun(run_id, state, folder, data, info.get('published_at'))


def current_publication(output_dir):
    """Read the pointer once so callers can pin identity, metadata and data to one run."""
    pointer_path = Path(output_dir) / POINTER
    _require_inside(output_dir, pointer_path)
    pointer = report_io_path(pointer_path)
    try:
        contents = pointer.read_text(encoding='utf-8')
    except FileNotFoundError:
        return None
    return _validated_run(output_dir, json.loads(contents))


def current_state(output_dir):
    generation = current_publication(output_dir)
    return generation.state_dir if generation else Path(output_dir)


@contextmanager
def publication_lock(root):
    root = Path(root); root.mkdir(parents=True, exist_ok=True)
    path = root / LOCK
    # Crash leaves a lock: intentionally fail closed. Operator clears after checking no run is active.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(str(os.getpid()))
        yield
    finally:
        path.unlink(missing_ok=True)


def prepare_state(root, run_id, db_filename):
    root = Path(root)
    if not re.fullmatch(r'[a-f0-9]{32}', run_id):
        raise ValueError('Invalid run ID')
    prior = current_state(root)
    target = root / STATES / run_id
    source = prior / db_filename
    _require_inside(root, target, target / db_filename, source)
    target.mkdir(parents=True, exist_ok=False)
    if source.exists():
        with closing(sqlite3.connect(source)) as old, closing(sqlite3.connect(target / db_filename)) as new:
            old.backup(new)
    return target


def publish_state(root, run_id, report_folder):
    root = Path(root)
    info = {'run_id': run_id, 'report_folder': str(Path(report_folder).resolve()),
            'published_at': datetime.now(timezone.utc).isoformat()}
    _validated_run(root, info)
    temp = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=root, delete=False) as stream:
            temp = Path(stream.name)
            json.dump(info, stream)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(temp, root / POINTER)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
