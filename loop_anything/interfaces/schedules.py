"""Workspace web controls for registrations executed on the server host."""
import json
from pathlib import Path
import socket
import threading
import traceback

from loop_anything.runtime.local_tasks import LocalRuntime, TaskRegistry, registry_directory, schedule_summary
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.team_transport import core


ACTIVE_STATES = ('waiting', 'checking', 'running')
TERMINAL_SINGLE_STATES = ('completed', 'failed', 'expired')


class ScheduleControls:
    def __init__(self, database, local=True, observed_directory=None):
        self.database = Path(database).resolve()
        self.local = local
        self.observed_directory = observed_directory
        self.active = {}
        self.lock = threading.Lock()
        self.closed = False
        if not self.local:
            self._recover_team_schedules()

    def _team_marker_path(self, registry, ident):
        return registry.path(ident) / 'team_enabled.json'

    def _set_team_enabled(self, registry, ident, revision):
        if not self.local:
            core.atomic_json(self._team_marker_path(registry, ident), {'enabled': True, 'revision': revision})

    def _clear_team_enabled(self, registry, ident):
        if not self.local:
            self._team_marker_path(registry, ident).unlink(missing_ok=True)

    def _recover_team_schedules(self):
        registry = self.registry
        if not registry.root.is_dir():
            return
        for item in registry.list():
            ident = item['id']
            marker_path = self._team_marker_path(registry, ident)
            if not marker_path.is_file():
                continue
            try:
                marker = json.loads(marker_path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not isinstance(marker, dict) or not marker.get('enabled'):
                continue
            definition = item['definition']
            if definition.get('receiver'):
                marker_path.unlink(missing_ok=True)
                continue
            state = item['runtime']
            if state.get('status') in TERMINAL_SINGLE_STATES:
                marker_path.unlink(missing_ok=True)
                continue
            execution = item.get('execution')
            if execution and execution.get('state') not in ('exited', 'error', 'stopped'):
                # Never auto-confirm an interrupted execution; leave offline until an operator confirms it stopped.
                continue
            with self.lock:
                if self.closed:
                    return
                key = (registry.root, ident)
                if key in self.active:
                    continue
                try:
                    runtime = LocalRuntime(registry, [ident], jobs=1)
                except Exception:
                    traceback.print_exc()
                    continue
                thread = threading.Thread(target=self.run, args=(key, runtime), name='web-schedule-' + ident, daemon=True)
                self.active[key] = (runtime, thread)
                try:
                    thread.start()
                except BaseException:
                    self.active.pop(key, None)
                    runtime.close()
                    raise

    @property
    def registry(self):
        directory = registry_directory(self.database,local=self.local)
        return TaskRegistry(directory)

    def list(self):
        registry = self.registry
        observed=[]
        if self.observed_directory:
            source=TaskRegistry(self.observed_directory)
            if source.root!=registry.root:
                for item in source.list():
                    state=item['runtime']
                    definition=item['definition']
                    if state['status'] in ACTIVE_STATES:
                        definition=state.get('schedule') or definition
                    if definition.get('receiver'):
                        continue
                    result=state.get('last_result')
                    # Host jobs are exposed as read-only summaries.
                    runtime={k:state[k] for k in ('status','next_at') if k in state}
                    if result:
                        runtime['last_result']={k:result[k] for k in ('at','returncode') if k in result}
                    observed.append({'id':item['id'],'definition':schedule_summary(definition),
                                     'runtime':runtime,'read_only':True})
        return {'directory':str(registry.root),'machine':socket.gethostname(),
                'tasks':self.read_tasks(registry),'observed':observed}

    def read_tasks(self, registry):
        tasks = []
        for item in registry.list():
            definition = item['definition']
            state = item['runtime']
            active_schedule = state.get('schedule') if state['status'] in ACTIVE_STATES else None
            if (active_schedule or definition).get('receiver'):
                continue
            runtime = {key: state[key] for key in ('status', 'owner', 'next_at', 'last_result', 'error', 'definition_revision')
                       if key in state}
            if active_schedule and state['definition_revision'] != item['revision']:
                runtime['schedule'] = active_schedule
            execution = item['execution']
            tasks.append({'id': item['id'], 'revision': item['revision'], 'definition': schedule_summary(definition),
                          'runtime': runtime, 'execution': {'state': execution['state']} if execution else None})
        tasks.sort(key=lambda item: (item['definition']['name'].casefold(), item['id']))
        return tasks

    def control(self, ident, action, body):
        if action not in ('start', 'stop'):
            raise Invalid('Unknown schedule action')
        with self.lock:
            if self.closed:
                raise Conflict('Platform is stopping')
            registry = self.registry
            item = registry.show(ident)
            state = item['runtime']
            definition = (state.get('schedule') or item['definition']) if action == 'stop' and state['status'] in ACTIVE_STATES else item['definition']
            if definition.get('receiver'):
                raise Invalid('Use the client CLI to control a receiver registration')
            owner = state.get('owner')
            if 'owner' not in body or body['owner'] != owner:
                raise Conflict('Schedule execution changed; refresh the page')
            if action == 'stop':
                if not owner or state['status'] not in ACTIVE_STATES:
                    raise Conflict('This schedule has no active execution to stop')
                result = registry.stop(ident, expected_owner=owner)
                self._clear_team_enabled(registry, ident)
                return result
            if type(body.get('revision')) is not int or body['revision'] != item['revision']:
                raise Conflict('Schedule definition changed; refresh the page')
            key = (registry.root, ident)
            if key in self.active:
                raise Conflict('This schedule is still active')
            runtime = LocalRuntime(registry, [ident], jobs=1, expected={ident: (item['revision'], owner)})
            thread = threading.Thread(target=self.run, args=(key, runtime), name='web-schedule-' + ident, daemon=True)
            self.active[key] = (runtime, thread)
            try:
                thread.start()
            except BaseException:
                self.active.pop(key)
                runtime.close()
                raise
            self._set_team_enabled(registry, ident, item['revision'])
        return {'id': ident, 'started': True}

    def run(self, key, runtime):
        try:
            runtime.run()
        except Exception:
            traceback.print_exc()
        finally:
            if not self.local:
                try:
                    reg = TaskRegistry(key[0])
                    status = reg.show(key[1])['runtime'].get('status')
                    if status in TERMINAL_SINGLE_STATES or (status == 'stopped' and not self.closed):
                        (reg.path(key[1]) / 'team_enabled.json').unlink(missing_ok=True)
                except Exception:
                    traceback.print_exc()
            with self.lock:
                self.active.pop(key, None)

    def close(self):
        with self.lock:
            self.closed = True
            active = list(self.active.values())
            for runtime, _ in active:
                runtime.stop.set()
        for _, thread in active:
            thread.join()
