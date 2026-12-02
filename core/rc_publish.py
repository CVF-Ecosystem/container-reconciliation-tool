"""Local single-writer publication: stage a complete state then atomically swap a pointer.

Reports remain in unique run directories. Legacy state is left untouched. No cross-file
atomicity claim: the pointer alone determines which prepared state is visible.
"""
import json
import os
import re
import sqlite3
from contextlib import contextmanager, closing
from pathlib import Path
from tempfile import NamedTemporaryFile

POINTER = 'rc2_current.json'
STATES = '.rc2_state'
LOCK = '.rc2_publish.lock'


def current_state(output_dir):
    root = Path(output_dir)
    pointer = root / POINTER
    if not pointer.exists():
        return root
    info = json.loads(pointer.read_text(encoding='utf-8'))
    run_id = info['run_id']
    if not re.fullmatch(r'[a-f0-9]{32}', run_id):
        raise RuntimeError('Invalid publication pointer')
    state = root / STATES / run_id
    manifest = Path(info['report_folder']) / 'run_manifest.json'
    report_root = Path(info['report_folder']).resolve()
    if not report_root.is_relative_to(root.resolve()):
        raise RuntimeError('Publication points outside output root')
    data = json.loads(manifest.read_text(encoding='utf-8'))
    if data.get('status') != 'SUCCESS' or data.get('run_id') != run_id or not state.is_dir():
        raise RuntimeError('Published state incomplete; restore previous pointer from backup')
    return state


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
    target.mkdir(parents=True, exist_ok=False)
    source = prior / db_filename
    if source.exists():
        with closing(sqlite3.connect(source)) as old, closing(sqlite3.connect(target / db_filename)) as new:
            old.backup(new)
    return target


def publish_state(root, run_id, report_folder):
    root = Path(root)
    target = root / STATES / run_id
    manifest = json.loads((Path(report_folder) / 'run_manifest.json').read_text(encoding='utf-8'))
    if not target.is_dir() or manifest.get('run_id') != run_id or manifest.get('status') != 'SUCCESS':
        raise RuntimeError('Cannot publish incomplete run')
    temp = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=root, delete=False) as stream:
            temp = Path(stream.name)
            json.dump({'run_id':run_id, 'report_folder':str(Path(report_folder).resolve())}, stream)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(temp, root / POINTER)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
