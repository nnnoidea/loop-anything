"""Independent local SQLite writer-availability probe and restricted repair worker."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
import traceback
from urllib.request import Request

from loop_anything.runtime import recovery
from loop_anything.runtime.store import Store


class RecoveryStore(Store):
    def __init__(self, filename):
        self.filename = str(Path(filename).resolve())

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(Path(self.filename).as_uri() + '?mode=rw', uri=True, timeout=.25)) as db:
            db.row_factory = sqlite3.Row
            yield db


def journal(filename):
    return Path(str(Path(filename).resolve()) + '.guardian.sqlite3')


def status(filename):
    path = journal(filename)
    if not path.is_file():
        return {'active': False, 'agent': False}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=.2)) as db:
            row = db.execute('SELECT at,agent FROM heartbeat WHERE id=1').fetchone()
    except sqlite3.Error:
        row = None
    return {'active': bool(row and row[0] >= time.time() - 45), 'agent': bool(row and row[1]), 'at': row[0] if row else None}


def record(filename, problem, *, probe=False, receipt=None):
    now = time.time()
    with closing(sqlite3.connect(journal(filename), timeout=5)) as db:
        db.executescript("""CREATE TABLE IF NOT EXISTS heartbeat(id INTEGER PRIMARY KEY,at REAL,agent INTEGER);
            CREATE TABLE IF NOT EXISTS platform_incidents(id INTEGER PRIMARY KEY,kind TEXT,first_seen REAL,last_seen REAL,
                samples INTEGER,resolved REAL);
            CREATE TABLE IF NOT EXISTS alerts(incident INTEGER PRIMARY KEY,state TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS lost_receipts(kind TEXT,resource TEXT,call TEXT,generation TEXT,
                PRIMARY KEY(kind,resource,call,generation));
            CREATE UNIQUE INDEX IF NOT EXISTS current_issue ON platform_incidents(kind) WHERE resolved IS NULL;""")
        db.execute('BEGIN IMMEDIATE')
        if receipt is not None:
            db.execute('INSERT OR IGNORE INTO lost_receipts VALUES(?,?,?,?)', receipt)
        if probe:
            agent = bool(os.environ.get('LOOP_REPAIR_AGENT_URL') and os.environ.get('LOOP_REPAIR_AGENT_MODEL'))
            db.execute('INSERT OR REPLACE INTO heartbeat VALUES(1,?,?)', (now, agent))
        if problem:
            db.execute("""INSERT INTO platform_incidents(kind,first_seen,last_seen,samples) VALUES(?,?,?,1)
                ON CONFLICT(kind) WHERE resolved IS NULL DO UPDATE SET last_seen=excluded.last_seen,samples=samples+1""",
                (problem, now, now))
            db.execute("""INSERT OR IGNORE INTO alerts SELECT id,'pending' FROM platform_incidents
                WHERE kind=? AND resolved IS NULL AND (samples>=3 OR ?=0)""", (problem, int(probe)))
        else:
            db.execute('UPDATE platform_incidents SET resolved=? WHERE resolved IS NULL', (now,))
        db.commit()


@contextmanager
def persist_outcome(store, kind, resource, call, generation=''):
    try:
        yield
    except sqlite3.OperationalError as exc:
        if not recovery.sqlite_busy(exc):
            raise
        record(store.filename, 'sqlite_writer_busy', receipt=(kind, resource, str(call), generation))


def reconcile_receipts(store, *, drain=False):
    from types import SimpleNamespace
    from loop_anything.runtime import executors, work
    from loop_anything.runtime.engine import Engine, wake_engines
    from loop_anything.runtime.model import Invalid
    from loop_anything.runtime.timeline_runtime import TimelineRuntime

    path = journal(store.filename)
    if not path.exists():
        return
    with closing(sqlite3.connect(path, timeout=5)) as ledger:
        if not ledger.execute("SELECT 1 FROM sqlite_master WHERE name='lost_receipts'").fetchone():
            return
        runtime = None
        while True:
            pending = ledger.execute('SELECT kind,resource,call,generation FROM lost_receipts LIMIT 32').fetchall()
            if not pending:
                return
            for kind, resource, call, generation in pending:
                message = '本机 SQLite 写锁超时，原结果未保存；未重放业务动作'
                should_wake = False
                try:
                    if kind == 'observation':
                        try:
                            job_id = int(call)
                        except (TypeError, ValueError):
                            job_id = call
                        with work.transaction(store) as db:
                            db.execute("""UPDATE observation_jobs SET status='failed',error=? WHERE run_id=? AND id=?
                                AND generation=? AND status IN ('running','claimed','preparing')""",
                                (message, resource, job_id, generation))
                    elif kind == 'executor_ack':
                        try:
                            executors.service(store).applied(call)
                        except Invalid:
                            pass
                    elif kind == 'execution':
                        meta = json.loads(generation)
                        if not isinstance(meta, dict):
                            raise ValueError('Execution receipt metadata must be an object')
                        execution_id = meta['execution_id']
                        if not isinstance(execution_id, str) or not execution_id:
                            raise ValueError('Execution receipt requires execution_id string')
                        if runtime is None:
                            runtime = TimelineRuntime(SimpleNamespace(store=store, execution=Engine.execution))
                        now = time.time()
                        with store.edit(resource) as run:
                            runtime.reconcile_execution_in_run(
                                run,
                                execution_id=execution_id,
                                invocation=call,
                                observe=meta.get('observe') is True,
                                token_digest=meta.get('token_digest') if isinstance(meta.get('token_digest'), str) else '',
                                stopped=meta.get('stopped') is True,
                                had_owner=meta.get('had_owner') is True,
                                scope_task=meta.get('scope_task') if isinstance(meta.get('scope_task'), str) else None,
                                had_error=meta.get('had_error') is True,
                                now=now,
                            )
                        should_wake = True
                except sqlite3.OperationalError as exc:
                    if recovery.sqlite_busy(exc):
                        return
                    raise
                except (Invalid, ValueError, KeyError, TypeError, OverflowError):
                    pass
                ledger.execute('DELETE FROM lost_receipts WHERE kind=? AND resource=? AND call=? AND generation=?',
                               (kind, resource, call, generation))
                ledger.commit()
                if should_wake:
                    wake_engines(store, resource)
            if not drain or len(pending) < 32:
                return


def check(store):
    try:
        with store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.rollback()
        problem = None
    except sqlite3.Error as exc:
        problem = 'sqlite_writer_busy' if recovery.sqlite_busy(exc) else 'sqlite_unavailable'
    record(store.filename, problem, probe=True)
    return {'at': time.time(), 'database': problem or 'writable'}


def deliver_alarm(filename):
    url = os.environ.get('LOOP_RECOVERY_OPERATIONS_WEBHOOK')
    if not url:
        return
    with closing(sqlite3.connect(journal(filename), timeout=1)) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("""SELECT p.id,p.kind,p.first_seen FROM platform_incidents p JOIN alerts a ON a.incident=p.id
            WHERE a.state='pending' ORDER BY p.id LIMIT 1""").fetchone()
        if not row:
            return
        db.execute("UPDATE alerts SET state='attempted' WHERE incident=?", (row[0],))
        db.commit()
        request = Request(url, data=json.dumps({
            'incident_id': row[0],
            'kind': row[1],
            'first_seen': row[2],
            'scope': 'platform',
            'action': 'inspect_local_sqlite_writer',
        }).encode(), headers={'Content-Type': 'application/json'})
        try:
            with recovery.post(request, timeout=5) as response:
                state = 'accepted' if 200 <= response.status < 300 else 'unknown'
        except (OSError, ValueError):
            state = 'unknown'
        db.execute('UPDATE alerts SET state=? WHERE incident=?', (state, row[0]))
        db.commit()


def run_guarded(function, *arguments, **kwargs):
    try:
        function(*arguments, **kwargs)
    except Exception:
        traceback.print_exc()


def run(filename, once=False):
    store = RecoveryStore(filename)
    worker = None
    alarm = None

    def process():
        recovery.advance(store)
        recovery.review_tasks(store)

    while True:
        report = check(store)
        print(json.dumps(report), flush=True)
        if once:
            deliver_alarm(filename)
            if report['database'] == 'writable':
                recovery.expire_claims(store)
                recovery.advance(store)
                recovery.review_tasks(store)
            return
        if os.environ.get('LOOP_RECOVERY_OPERATIONS_WEBHOOK') and (alarm is None or not alarm.is_alive()):
            alarm = threading.Thread(target=run_guarded, args=(deliver_alarm, filename), daemon=True)
            alarm.start()
        if report['database'] == 'writable' and (worker is None or not worker.is_alive()):
            worker = threading.Thread(target=run_guarded, args=(process,), daemon=True)
            worker.start()
        if report['database'] == 'writable':
            run_guarded(recovery.expire_claims, store)
        time.sleep(5)
