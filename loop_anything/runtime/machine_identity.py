"""Local platform and workspace identity, independent of business workflow state."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import sqlite3
import uuid

from loop_anything.paths import data_directory
from loop_anything.runtime.model import Invalid


def workspace_id():
    return 'workspace-' + uuid.uuid4().hex


class MachineIdentity:
    def __init__(self, root=None):
        root = Path(root if root is not None else (os.environ.get('LOOP_ANYTHING_IDENTITY_DIR') or data_directory())).expanduser()
        if not root.is_absolute():
            raise Invalid('LOOP_ANYTHING_IDENTITY_DIR must be an absolute local directory')
        root.mkdir(parents=True, exist_ok=True)
        self.filename = root / 'identity.sqlite3'
        with self.transaction() as db:
            db.execute('CREATE TABLE IF NOT EXISTS machine (singleton INTEGER PRIMARY KEY, id TEXT NOT NULL, name TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS workspaces (id TEXT PRIMARY KEY, path TEXT NOT NULL)')
            db.execute('INSERT OR IGNORE INTO machine VALUES (1,?,?)', ('machine-' + uuid.uuid4().hex, socket.gethostname()))

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.filename, timeout=15)
        try:
            with db:
                db.execute('BEGIN IMMEDIATE')
                yield db
        finally:
            db.close()

    def read(self):
        db = sqlite3.connect(self.filename, timeout=15)
        try:
            ident, name = db.execute('SELECT id,name FROM machine WHERE singleton=1').fetchone()
        finally:
            db.close()
        return {'machine_id': ident, 'machine_name': name}

    def rename(self, name):
        if not isinstance(name, str) or not name.strip():
            raise Invalid('Machine name must be nonempty text')
        with self.transaction() as db:
            db.execute('UPDATE machine SET name=? WHERE singleton=1', (name,))

    def claim(self, ident, database, owner=None):
        """Record workspace ownership on this host."""
        path = Path(database).resolve()
        with self.transaction() as db:
            machine = db.execute('SELECT id FROM machine WHERE singleton=1').fetchone()[0]
            if owner and owner != machine:
                return 'This workspace belongs to another machine; create a new workspace identity for this copy'
            row = db.execute('SELECT path FROM workspaces WHERE id=?', (ident,)).fetchone()
            previous = row[0] if row else None
            if previous and Path(previous).exists() and not Path(previous).samefile(path):
                return 'Another local database already uses this workspace identity; create a new identity for the copy'
            db.execute('INSERT INTO workspaces VALUES (?,?) ON CONFLICT(id) DO UPDATE SET path=excluded.path', (ident, str(path)))
        return None


def workspace_info(store):
    """Return stable workspace/machine metadata stored in the platform SQLite database."""
    cached = getattr(store, '_workspace_info_cache', None)
    if isinstance(cached, dict) and cached.get('workspace_id'):
        return dict(cached)
    machine = MachineIdentity(getattr(store, 'identity_dir', None)).read()
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS work_objects(kind TEXT NOT NULL,id TEXT NOT NULL,document TEXT NOT NULL,PRIMARY KEY(kind,id))')
        row = db.execute("SELECT document FROM work_objects WHERE kind='platform_meta' AND id='workspace_identity'").fetchone()
        doc = json.loads(row[0]) if row else None
        if not isinstance(doc, dict) or not doc.get('workspace_id'):
            wid = workspace_id()
            doc = {
                'id': 'workspace_identity',
                'workspace_id': wid,
                'instance_id': wid,
                'machine_id': machine['machine_id'],
                'machine_name': machine['machine_name'],
            }
            db.execute(
                'INSERT INTO work_objects VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET document=excluded.document',
                ('platform_meta', 'workspace_identity', json.dumps(doc, ensure_ascii=False)),
            )
            db.commit()
        else:
            db.commit()
    info = {
        'workspace_id': doc['workspace_id'],
        'instance_id': doc.get('instance_id') or doc['workspace_id'],
        'machine_id': doc.get('machine_id') or machine['machine_id'],
        'machine_name': doc.get('machine_name') or machine['machine_name'],
    }
    store._workspace_info_cache = dict(info)
    return info
