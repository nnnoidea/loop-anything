"""One service applies NAS tool requests; clients never open its SQLite database."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import platform
import sqlite3
import threading
import time
import traceback
import uuid
from loop_anything.runtime.team_transport import core
from loop_anything.capabilities import service_info
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.recovery import sqlite_busy
from loop_anything.runtime.store import emit_slow_lock, slow_lock_threshold_ms

# Pure read-only tools that never write SQLite or spawn external side effects.
_READ_ONLY_TOOLS = frozenset({
    '_platform',
    '_list',
    '_skills',
    '_package',
    'read_capabilities',
    'list_loops',
    'read_loop',
    'list_runs',
    'list_timelines',
    'compare_timelines',
    'read_timeline',
    'read_timeline_data',
    'read_run',
    'read_task',
})

# Multi-action tools whose specific read-only actions never write SQLite or spawn side effects.
_READ_ONLY_ACTIONS = {
    'notifications_config': frozenset({'read_channels'}),
    'loop_config': frozenset({'read_models', 'read_config'}),
    'manage_loop': frozenset({'list_aliases', 'export'}),
    'executors': frozenset({'list', 'read_call', 'read_session'}),
    'observations': frozenset({'read'}),
    'control_run': frozenset({'read_request'}),
    'manage_timeline': frozenset({'export'}),
}
_CHECK_LOOP_READ_MODES = frozenset({'validate', 'preview_plan', 'validate_parameters'})
_EVAL_CASES_READ_OPS = frozenset({'list', 'read', 'list_runs', 'read_run'})

_READ_POOL_WORKERS = 4
_READ_BACKLOG_LIMIT = 16
_BATCH_LIMIT = 32
_UPDATE_BUSY_RETRIES = 4


def _is_read_only_packet(packet):
    """Return True only when the packet is guaranteed not to write SQLite or trigger side effects."""
    if not isinstance(packet, dict):
        return False
    tool = packet.get('tool')
    args = packet.get('arguments')
    if not isinstance(tool, str) or not isinstance(args, dict):
        return False
    if tool in _READ_ONLY_TOOLS:
        return True
    if tool == 'resources':
        action = args.get('action')
        return action is None or action == 'read'
    actions = _READ_ONLY_ACTIONS.get(tool)
    if actions is not None:
        action = args.get('action')
        return isinstance(action, str) and action in actions
    if tool == 'check_loop':
        mode = args.get('mode')
        if not isinstance(mode, str):
            return False
        if mode in _CHECK_LOOP_READ_MODES:
            return True
        if mode == 'eval_cases':
            op = args.get('operation')
            return isinstance(op, str) and op in _EVAL_CASES_READ_OPS
    return False


def _maybe_emit_slow_lock(op, *, run_id, outcome, t0, t_begin, t_save, t_end, written_parts=0, serialized_bytes=0):
    threshold = slow_lock_threshold_ms()
    total_ms = (t_end - t0) * 1000.0
    if outcome != 'busy' and (threshold <= 0.0 or total_ms < threshold):
        return
    if t_begin is None:
        wait_ms = total_ms
        hold_ms = 0.0
        save_ms = 0.0
        commit_ms = 0.0
    else:
        wait_ms = (t_begin - t0) * 1000.0
        hold_ms = (t_end - t_begin) * 1000.0
        if t_save is None:
            save_ms = hold_ms
            commit_ms = 0.0
        else:
            save_ms = (t_save - t_begin) * 1000.0
            commit_ms = (t_end - t_save) * 1000.0
    emit_slow_lock(
        op,
        run_id=run_id,
        outcome=outcome,
        wait_ms=wait_ms,
        save_ms=save_ms,
        commit_ms=commit_ms,
        hold_ms=hold_ms,
        total_ms=total_ms,
        written_parts=written_parts,
        serialized_bytes=serialized_bytes,
        nested=False,
    )


class ToolMailbox:
    _is_read_only_packet = staticmethod(_is_read_only_packet)

    def __init__(self, store, root, engine):
        self.store,self.root,self.engine=store,Path(root).resolve(),engine
        self.protection=None
        self._inflight_lock = threading.Lock()
        self._inflight = set()
        self._write_files = set()
        self._pending_responses = {}
        self._read_pool = None
        self._read_futures = set()
        self._closed = False
        self.root.mkdir(parents=True,exist_ok=True)
        path=self.root/'team.json'
        workspace=engine.workspace_id
        if not path.exists():core.atomic_json(path,{'version':1,'id':'service-'+uuid.uuid4().hex,'workspace_id':workspace})
        manifest=json.loads(path.read_text());self.ident=manifest['id']
        if manifest.get('workspace_id')!=workspace:
            raise Invalid('This NAS mailbox belongs to another workspace; restore its server data or choose a different mailbox directory')
        manifest['workspace_id']=workspace
        manifest['roots']=list(dict.fromkeys([*manifest.get('roots',[]),str(Path(root).absolute()),str(self.root)]))
        core.atomic_json(path,manifest)
        engine.team_roots=manifest['roots'];engine.team_root=str(self.root)
        for part in ('requests','replies','history','rejected'):(self.root/'api'/part).mkdir(parents=True,exist_ok=True)
        with store.connection() as db:
            db.execute('CREATE TABLE IF NOT EXISTS tool_requests (id TEXT PRIMARY KEY, request TEXT NOT NULL, response TEXT)')
            # A process can stop after a tool commits but before its receipt is saved.
            # Never replay such a mutation automatically.
            unknown=json.dumps({'ok':False,'outcome_unknown':True,'error':{'code':'interrupted_request',
                'message':'Service stopped during this request. Inspect the target before deciding whether to issue another operation.'}})
            db.execute('UPDATE tool_requests SET response=? WHERE response IS NULL',(unknown,));db.commit()

    def close(self):
        with self._inflight_lock:
            self._closed = True
            pool = self._read_pool
            self._read_pool = None
        if pool is not None:
            pool.shutdown(wait=True)

    def dispatch(self, packet):
        from loop_anything.interfaces.platform_tools import PlatformTools
        name,args=packet['tool'],packet['arguments']
        if packet.get('client_root') and name=='edit_loop' and args.get('action')=='set_implementation' and 'cwd' in args:
            from loop_anything.runtime.tool_client import module
            args=dict(args,cwd=module('platform_transport').mount_path(args['cwd'],[packet['client_root']],str(self.root)))
        tools=PlatformTools(self.store, engine=self.engine)
        if name=='_platform':
            power=self.protection.status() if self.protection else {'requested':False,'active':False}
            return {'workspace_id':self.engine.workspace_id,'service':service_info(),'system':platform.system(),
                    'database':str(Path(self.store.filename).resolve()),'database_location':'server',
                    'mailbox':str(packet.get('client_root') or self.root),'keep_awake':power}
        if name=='_list':return {'ok':True,'service':service_info(),'instructions':tools.instructions,'tools':tools.definitions()}
        if name=='_skills':
            import base64
            from loop_anything.packaging.skill_bundle import bundle
            data=bundle(None)
            return {'ok':True,'workspace_id':self.engine.workspace_id,
                    'service':service_info(),'base64':base64.b64encode(data).decode('ascii'),'bytes':len(data)}
        if name=='_package':
            import base64
            from loop_anything.packaging.skill_bundle import build_wheel
            filename,data=build_wheel()
            return {'ok':True,'workspace_id':self.engine.workspace_id,
                    'service':service_info(),'filename':filename,'base64':base64.b64encode(data).decode('ascii'),'bytes':len(data)}
        from loop_anything.capabilities import LOADED_BUILD
        from loop_anything.runtime import work as work_runtime
        base=work_runtime.preferred_http_base(getattr(self.engine,'platform_url',''),getattr(self.engine,'web_url',''))
        result=tools.respond(name,args,base_url=base)
        if isinstance(result,dict):
            result.setdefault('service_build',LOADED_BUILD)
        if name=='start_run' and result.get('ok'):
            work_runtime.attach_run_urls(self.store,result,base)
        return result

    def _list_request_paths(self):
        return sorted((self.root / 'api/requests').glob('*.json'))

    def _claim(self, name):
        with self._inflight_lock:
            if name in self._inflight:
                return False
            self._inflight.add(name)
            return True

    def _release(self, name, *, drop_write_cache=False):
        with self._inflight_lock:
            self._inflight.discard(name)
            if drop_write_cache:
                self._write_files.discard(name)

    def _parse_packet(self, path):
        packet = core.read_message(path)
        ident = core.address(path.stem)
        if not isinstance(packet, dict) or packet.get('id') != ident or packet.get('team_id') != self.ident:
            raise ValueError('Request does not belong to this service and request ID')
        if not isinstance(packet.get('tool'), str) or not isinstance(packet.get('arguments'), dict):
            raise ValueError('A request needs a tool name and arguments object')
        return ident, packet

    def _check_history(self, path, packet):
        history_path = self.root / 'api/history' / path.name
        if history_path.exists():
            try:
                prior = core.read_message(history_path)
            except (OSError, ValueError):
                prior = None
            if prior is not None and prior != packet:
                self.reject(path, 'Request ID already belongs to another operation')
                return 'rejected'
            if prior == packet and (self.root / 'api/replies' / path.name).exists():
                path.unlink(missing_ok=True)
                return 'replied'
        return 'ok'

    def _process_read_only(self, path, ident, packet):
        if self._check_history(path, packet) != 'ok':
            return
        encoded = json.dumps(packet, sort_keys=True, ensure_ascii=False)
        try:
            with self.store.connection() as db:
                row = db.execute('SELECT request,response FROM tool_requests WHERE id=?', (ident,)).fetchone()
        except sqlite3.OperationalError as exc:
            if sqlite_busy(exc):
                return
            raise
        if row:
            if row[0] != encoded:
                self.reject(path, 'Request ID already belongs to another operation')
                return
            if not row[1]:
                return
            answer = json.loads(row[1])
        else:
            try:
                answer = self.dispatch(packet)
            except sqlite3.OperationalError as exc:
                if sqlite_busy(exc):
                    return
                answer = {'ok': False, 'error': {'code': 'tool_error', 'message': str(exc)}}
            except Exception as exc:
                answer = {'ok': False, 'error': {'code': 'tool_error', 'message': str(exc)}}
        core.publish_message(self.root / 'api/history' / path.name, packet)
        core.publish_message(self.root / 'api/replies' / path.name, answer)
        path.unlink(missing_ok=True)

    def _persist_mutating_response(self, ident, run_id, serialized):
        serialized_bytes = len(serialized.encode('utf-8'))
        for attempt_no in range(_UPDATE_BUSY_RETRIES):
            u0 = time.monotonic()
            u_begin = None
            u_save = None
            u_outcome = 'commit'
            should_retry = False
            try:
                with self.store.connection() as db:
                    db.execute('BEGIN IMMEDIATE')
                    u_begin = time.monotonic()
                    db.execute('UPDATE tool_requests SET response=? WHERE id=?', (serialized, ident))
                    u_save = time.monotonic()
                    db.commit()
                return
            except sqlite3.OperationalError as exc:
                u_outcome = 'busy' if sqlite_busy(exc) else 'error'
                if not sqlite_busy(exc) or attempt_no == _UPDATE_BUSY_RETRIES - 1:
                    raise
                should_retry = True
            except Exception:
                u_outcome = 'error'
                raise
            finally:
                _maybe_emit_slow_lock(
                    'tool_mailbox.update',
                    run_id=run_id,
                    outcome=u_outcome,
                    t0=u0,
                    t_begin=u_begin,
                    t_save=u_save,
                    t_end=time.monotonic(),
                    written_parts=1 if u_outcome == 'commit' else 0,
                    serialized_bytes=serialized_bytes if u_outcome == 'commit' else 0,
                )
            if should_retry:
                time.sleep(0.05 * (attempt_no + 1))

    def _process_mutating(self, path, ident, packet):
        if self._check_history(path, packet) != 'ok':
            return True
        encoded = json.dumps(packet, sort_keys=True, ensure_ascii=False)
        raw_run_id = packet.get('arguments', {}).get('run_id')
        run_id = raw_run_id if isinstance(raw_run_id, str) and raw_run_id else None
        dispatched = False
        rejected_reason = None
        in_flight = False
        answer = None

        t0 = time.monotonic()
        t_begin = None
        t_save = None
        outcome = 'commit'
        try:
            with self.store.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                t_begin = time.monotonic()
                row = db.execute('SELECT request,response FROM tool_requests WHERE id=?', (ident,)).fetchone()
                if row and row[0] != encoded:
                    t_save = time.monotonic()
                    db.rollback()
                    outcome = 'rollback'
                    rejected_reason = 'Request ID already belongs to another operation'
                elif row:
                    t_save = time.monotonic()
                    db.rollback()
                    outcome = 'rollback'
                    if not row[1]:
                        in_flight = True
                    else:
                        answer = json.loads(row[1])
                else:
                    db.execute('INSERT INTO tool_requests VALUES (?,?,NULL)', (ident, encoded))
                    t_save = time.monotonic()
                    db.commit()
                    dispatched = True
        except sqlite3.OperationalError as exc:
            outcome = 'busy' if sqlite_busy(exc) else 'error'
            raise
        except Exception:
            outcome = 'error'
            raise
        finally:
            _maybe_emit_slow_lock(
                'tool_mailbox.insert',
                run_id=run_id,
                outcome=outcome,
                t0=t0,
                t_begin=t_begin,
                t_save=t_save,
                t_end=time.monotonic(),
                written_parts=1 if dispatched else 0,
                serialized_bytes=len(encoded.encode('utf-8')) if dispatched else 0,
            )

        if rejected_reason is not None:
            self.reject(path, rejected_reason)
            return True
        if in_flight:
            with self._inflight_lock:
                pending = self._pending_responses.get(ident)
            if pending is not None and pending[0] == encoded:
                # Prior dispatch succeeded, only receipt persistence hit sqlite_busy: retry UPDATE only, never re-dispatch.
                answer, serialized = pending[1], pending[2]
                self._persist_mutating_response(ident, run_id, serialized)
                with self._inflight_lock:
                    self._pending_responses.pop(ident, None)
                core.publish_message(self.root / 'api/history' / path.name, packet)
                core.publish_message(self.root / 'api/replies' / path.name, answer)
                path.unlink(missing_ok=True)
                return True
            # Never publish pending into write-once api/replies or unlink an in-flight request.
            return False

        if dispatched:
            try:
                answer = self.dispatch(packet)
            except Exception as exc:
                answer = {'ok': False, 'error': {'code': 'tool_error', 'message': str(exc)}}
            serialized = json.dumps(answer, ensure_ascii=False)
            with self._inflight_lock:
                self._pending_responses[ident] = (encoded, answer, serialized)
            self._persist_mutating_response(ident, run_id, serialized)
            with self._inflight_lock:
                self._pending_responses.pop(ident, None)

        core.publish_message(self.root / 'api/history' / path.name, packet)
        core.publish_message(self.root / 'api/replies' / path.name, answer)
        path.unlink(missing_ok=True)
        return True

    def tick(self):
        """Synchronous single-pass drain for direct callers/tests: read-only requests first, then writes."""
        paths = self._list_request_paths()
        writes = []
        reads_done = 0
        for path in paths:
            if not self._claim(path.name):
                continue
            try:
                try:
                    ident, packet = self._parse_packet(path)
                except FileNotFoundError:
                    continue
                except ValueError as exc:
                    self.reject(path, str(exc))
                    continue
                if _is_read_only_packet(packet):
                    if reads_done < _BATCH_LIMIT:
                        self._process_read_only(path, ident, packet)
                        reads_done += 1
                elif len(writes) < _BATCH_LIMIT:
                    writes.append((path, ident, packet))
            except Exception:
                traceback.print_exc()  # One unavailable file must not stop unrelated requests.
            finally:
                self._release(path.name)
        for path, ident, packet in writes:
            if not self._claim(path.name):
                continue
            try:
                self._process_mutating(path, ident, packet)
            except Exception:
                traceback.print_exc()
            finally:
                self._release(path.name, drop_write_cache=True)

    def _run_read_task(self, path, ident, packet):
        try:
            self._process_read_only(path, ident, packet)
        except Exception:
            traceback.print_exc()
        finally:
            self._release(path.name)

    def tick_reads(self):
        """Non-blocking read lane: skips queued writes and dispatches read-only packets on a bounded pool."""
        paths = self._list_request_paths()
        present = {p.name for p in paths}
        with self._inflight_lock:
            self._write_files.intersection_update(present)
            if self._closed:
                return
        submitted = 0
        for path in paths:
            if submitted >= _BATCH_LIMIT:
                break
            with self._inflight_lock:
                if self._closed or len(self._read_futures) >= _READ_BACKLOG_LIMIT:
                    break
                if path.name in self._inflight or path.name in self._write_files:
                    continue
                self._inflight.add(path.name)
            try:
                ident, packet = self._parse_packet(path)
                is_ro = _is_read_only_packet(packet)
            except FileNotFoundError:
                self._release(path.name)
                continue
            except ValueError as exc:
                try:
                    self.reject(path, str(exc))
                except Exception:
                    traceback.print_exc()
                finally:
                    self._release(path.name)
                continue
            except Exception:
                traceback.print_exc()
                self._release(path.name)
                continue
            if not is_ro:
                with self._inflight_lock:
                    self._write_files.add(path.name)
                    self._inflight.discard(path.name)
                continue
            future = None
            with self._inflight_lock:
                if self._closed:
                    self._inflight.discard(path.name)
                    return
                if self._read_pool is None:
                    self._read_pool = ThreadPoolExecutor(
                        max_workers=_READ_POOL_WORKERS,
                        thread_name_prefix='loop-mailbox-read',
                    )
                future = self._read_pool.submit(self._run_read_task, path, ident, packet)
                self._read_futures.add(future)

            def _cleanup(done_future):
                with self._inflight_lock:
                    self._read_futures.discard(done_future)

            future.add_done_callback(_cleanup)
            submitted += 1

    def tick_writes(self):
        """Dedicated write lane: applies mutating packets through tool_requests without blocking reads."""
        paths = self._list_request_paths()
        present = {p.name for p in paths}
        with self._inflight_lock:
            self._write_files.intersection_update(present)
            if self._closed:
                return
        processed = 0
        for path in paths:
            if processed >= _BATCH_LIMIT:
                break
            if not self._claim(path.name):
                continue
            drop_cache = False
            try:
                try:
                    ident, packet = self._parse_packet(path)
                except FileNotFoundError:
                    drop_cache = True
                    continue
                except ValueError as exc:
                    self.reject(path, str(exc))
                    drop_cache = True
                    continue
                if _is_read_only_packet(packet):
                    drop_cache = True
                    continue
                if self._process_mutating(path, ident, packet):
                    processed += 1
                drop_cache = not path.exists()
            except sqlite3.OperationalError as exc:
                if sqlite_busy(exc):
                    raise
                traceback.print_exc()
            except Exception:
                traceback.print_exc()
            finally:
                self._release(path.name, drop_write_cache=drop_cache)

    def process(self, path):
        path = Path(path)
        try:
            ident, packet = self._parse_packet(path)
        except ValueError as exc:
            self.reject(path, str(exc))
            return
        if _is_read_only_packet(packet):
            self._process_read_only(path, ident, packet)
        else:
            self._process_mutating(path, ident, packet)

    def reject(self, path, reason):
        # Keep the original receipt authoritative; malformed/conflicting input is inspectable separately.
        path.replace(self.root/'api/rejected'/path.name)
        core.atomic_json(self.root/'api/rejected'/(path.stem+'.error.json'),{'ok':False,'error':reason})
