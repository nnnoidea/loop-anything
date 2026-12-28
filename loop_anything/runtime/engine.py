"""Thin host for the Timeline scheduler; declared report routes use the Timeline writer."""
from pathlib import Path
from threading import Event, Lock
from concurrent.futures import ThreadPoolExecutor
from weakref import WeakSet
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.machine_identity import workspace_info
from loop_anything.runtime.timeline_runtime import TimelineRuntime

_ENGINES_LOCK = Lock()
_ENGINES = {}


def _store_key(store):
    filename = getattr(store, 'filename', None)
    if not filename:
        return None
    return str(Path(filename).resolve())


def wake_engines(store, run_id=None):
    """Signal any live Engine instances bound to the same store without blocking."""
    key = _store_key(store)
    if key is None:
        return
    with _ENGINES_LOCK:
        engines = list(_ENGINES.get(key, ()))
    for engine in engines:
        if not engine.stopping.is_set():
            engine.wake(run_id)


class Engine:
    def __init__(self, store):
        self.store = store
        self.pool = ThreadPoolExecutor(max_workers=8)
        self._futures_lock = Lock()
        self.futures = set()
        self.stopping = Event()
        self.wakeup = Event()
        self._store_key = _store_key(store)
        if self._store_key is not None:
            with _ENGINES_LOCK:
                _ENGINES.setdefault(self._store_key, WeakSet()).add(self)
        self.identity = workspace_info(store)
        self.workspace_id = self.identity['workspace_id']
        self.timeline_runtime = TimelineRuntime(self)
        from loop_anything.runtime.terminal import TerminalSessions
        self.terminals = TerminalSessions(store)
        from loop_anything.runtime.executors import service as executors
        self.executors = executors(store)
        self.executors.engine = self
        self.executors.waiting.clear()
        self.executors.completing.clear()
        from loop_anything.runtime.work import WorkRuntime
        self.work = WorkRuntime(self)

    def spawn(self, fn, *args, **kwargs):
        """Thread-safe pool submission with automatic done-callback cleanup (prevents set-mutation races & leaks)."""
        fut = self.pool.submit(fn, *args, **kwargs)
        with self._futures_lock:
            self.futures.add(fut)
        def _discard(done_fut):
            with self._futures_lock:
                self.futures.discard(done_fut)
        fut.add_done_callback(_discard)
        return fut

    def prune_futures(self):
        with self._futures_lock:
            self.futures = {f for f in self.futures if not f.done()}

    def wake(self, run_id=None):
        """Wake a waiting scheduler event/condition promptly without blocking the caller."""
        event = getattr(self, 'wakeup', None)
        if event is not None:
            if hasattr(event, 'set'):
                event.set()
            elif hasattr(event, 'notify_all'):
                with event:
                    event.notify_all()
        hook = getattr(self, 'on_wake', None)
        if callable(hook):
            try:
                hook(run_id)
            except Exception:
                pass

    def wait_for_wake(self, timeout=None):
        """Wait until wake() is signaled or timeout expires, clearing the event if set."""
        event = getattr(self, 'wakeup', None)
        if event is None or not hasattr(event, 'wait'):
            return False
        signaled = event.wait(timeout)
        if signaled and hasattr(event, 'clear'):
            event.clear()
        return signaled

    def close(self):
        if self._store_key is not None:
            with _ENGINES_LOCK:
                group = _ENGINES.get(self._store_key)
                if group is not None:
                    group.discard(self)
                    if not group:
                        _ENGINES.pop(self._store_key, None)
        self.stopping.set()
        self.wake()
        self.pool.shutdown(wait=True)

    def mounted_path(self, value):
        if not getattr(self, 'team_root', None):
            return value
        from loop_anything.runtime.tool_client import module
        return module('platform_transport').mount_path(value, self.team_roots, self.team_root)

    def implementation(self, value):
        value = dict(value)
        if 'cwd' in value:
            value['cwd'] = self.mounted_path(value['cwd'])
        # Authors explicitly mark team-relative argv; ordinary arguments stay verbatim.
        for key in ('command', 'observe', 'resume_command'):
            if key in value and getattr(self, 'team_root', None):
                value[key] = [s.replace('{{team_root}}', self.team_root) for s in value[key]] if not value.get('executor') else value[key]
        if value.get('kind') == 'agent' and value.get('agent_model') and value.get('command'):
            from loop_anything.runtime.agent_models import launch_command
            value['command'] = launch_command(value['command'], value['agent_model'], config=value)
        return value

    @staticmethod
    def execution(run, execution_id):
        try:
            return next(e for e in run['executions'] if e['id'] == execution_id)
        except StopIteration:
            raise Invalid('Unknown execution')

    def current(self, run_id):
        return self.store.get(run_id)

    def tick(self, run_id):
        self.executors.advance()
        if self.store.get(run_id).get('identity_read_only'):
            return
        self.current(run_id)
        return self.timeline_runtime.tick(run_id)

    def change_settings(self, run_id, revision, change, operator_token=None):
        self.current(run_id)
        return self.timeline_runtime.change_settings(run_id, revision, change, operator_token)

    def command(self, run_id, action, execution_id=None, **options):
        self.current(run_id)
        self.timeline_runtime.command(run_id, action, execution_id, **options)
        return self.store.get(run_id)

    def submit(self, run_id, execution_id, token, envelope):
        self.current(run_id)
        result = self.timeline_runtime.submit(run_id, execution_id, token, envelope)
        self.wake(run_id)
        return result

    def event(self, run_id, event_id, name, payload, key=None):
        self.current(run_id)
        from loop_anything.runtime.notifications import receive_event
        with self.store.edit(run_id) as run:
            receive_event(run, event_id, name, payload, key)
        self.wake(run_id)

    def recover(self):
        claims = [j for j in self.executors.pending() if j['metadata'].get('kind') in ('task', 'resume')]
        self.remote_claims = {j['id']: j for j in claims}
        pending = [j for j in claims if j['state'] != 'unknown']
        self.remote_recovery = {j['id']: j for j in pending}
        self.terminals.recover(self.remote_recovery)
        for summary in self.store.list():
            if summary.get('identity_read_only'):
                continue
            with self.store.edit(summary['id']) as run:
                self.timeline_runtime.recover(run)
        for job in pending:
            self.futures.add(self.pool.submit(self.resume_remote, job))

    def resume_remote(self, job):
        metadata = job['metadata']
        if metadata['kind'] == 'task':
            run = self.store.get(metadata['run_id'])
            execution = self.execution(run, metadata['execution_id'])
            self.timeline_runtime.execute(run['id'], execution, run, metadata.get('observe', False), job['id'], True)
        else:
            from loop_anything.runtime.executors import reattach_resume
            reattach_resume(self, job)
