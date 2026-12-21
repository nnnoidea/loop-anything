"""Verify explicit web controls use the CLI registry and execution guards."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from loop_anything.runtime.local_tasks import LocalRuntime, TaskRegistry


class WebSchedulesTests(unittest.TestCase):
    def test_stop_accepted_between_control_polls_prevents_due_job_from_launching(self):
        with tempfile.TemporaryDirectory() as folder:
            registry = TaskRegistry(folder)
            ident = registry.register({'name': 'Waiting job', 'every': 60, 'command': [sys.executable, '-c', 'print("ran")']})['id']
            runtime = LocalRuntime(registry, [ident])
            try:
                runtime.tick()
                self.assertTrue(registry.stop(ident)['stop_requested'])
                runtime.items[ident]['state']['next_at'] = time.time() - 1
                runtime.last_control = time.monotonic()
                runtime.tick()
                job = registry.show(ident)
                self.assertEqual(job['runtime']['status'], 'stopped')
                self.assertIsNone(job['execution'])
            finally:
                runtime.close()

    def test_stop_during_condition_check_prevents_the_following_command(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / 'ran'
            registry = TaskRegistry(folder)
            check = [sys.executable, '-m', 'loop_anything', 'client', 'local', '--root', folder, 'stop', 'conditional']
            command = [sys.executable, '-c', 'from pathlib import Path; Path(%r).touch()' % str(marker)]
            registry.register({'name': 'Conditional job', 'every': 60, 'check': check, 'command': command}, 'conditional')
            runtime = LocalRuntime(registry, ['conditional'])
            try:
                runtime.tick()
                runtime.items['conditional']['future'].result(timeout=5)
                self.assertFalse(marker.exists())
                self.assertEqual(registry.show('conditional')['runtime']['status'], 'stopped')
            finally:
                runtime.close()

    def until(self, read):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            value = read()
            if value:
                return value
            time.sleep(.05)
        self.fail('Timed out waiting for the test scheduler')

    def test_registered_tasks_require_explicit_start_and_current_owner(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            database = root / 'workspace.sqlite3'
            registry = TaskRegistry(str(database) + '.schedules')
            marker = root / 'ran'
            command = [sys.executable, '-c', 'from pathlib import Path; Path(%r).touch(); print("done")' % str(marker)]
            job = registry.register({'name': 'One shot', 'every': .1, 'repeat': False, 'command': command}, 'once')
            registry.register({'name': 'Waiting job', 'every': 60, 'command': command}, 'waiting')
            registry.register({'name': 'Receiver', 'every': 1, 'receiver': {'server': 'nas:///unused'}}, 'receiver')
            external = TaskRegistry(root / 'host-jobs')
            external.register({'name': 'Database backup', 'every': 600, 'command': command}, 'backup')
            now = time.time()
            (external.path('backup') / 'state.json').write_text(json.dumps({
                'status': 'waiting', 'heartbeat': now, 'next_at': now + 600, 'owner': 'host-only',
                'last_result': {'at': now, 'returncode': 0, 'stdout': 'private result'},
            }))
            log = root / 'server.log'
            with log.open('w') as output:
                process = subprocess.Popen([sys.executable, '-m', 'loop_anything', '--db', str(database),
                                            'serve', '--port', '0', '--allow-sleep',
                                            '--observed-schedules', str(external.root)], stdout=output, stderr=output,
                                           env=dict(os.environ, LOOP_ANYTHING_IDENTITY_DIR=str(root / 'identity')))
                try:
                    def startup():
                        output = log.read_text()
                        self.assertIsNone(process.poll(), output)
                        return re.search(r'Loop Anything platform: (http://127\.0\.0\.1:\d+)', output)

                    match = self.until(startup)
                    base = match.group(1) + '/api/schedules'

                    def api(path='', body=None):
                        data = None if body is None else json.dumps(body).encode()
                        headers = {'Content-Type': 'application/json'} if data is not None else {}
                        request = Request(base + path, data, headers=headers)
                        with urlopen(request, timeout=5) as response:
                            return json.load(response)

                    def task(ident):
                        return next(item for item in api()['tasks'] if item['id'] == ident)

                    listed = api()
                    self.assertEqual(Path(listed['directory']), registry.root)
                    self.assertEqual([item['id'] for item in listed['tasks']], ['once', 'waiting'])
                    observed, = listed['observed']
                    self.assertTrue(observed['read_only'])
                    self.assertEqual(observed['definition']['name'], 'Database backup')
                    self.assertEqual(observed['definition']['every'], 600)
                    self.assertNotIn('command', observed['definition'])
                    self.assertEqual(observed['runtime'], {
                        'status': 'waiting', 'next_at': now + 600, 'last_result': {'at': now, 'returncode': 0},
                    })
                    with self.assertRaises(HTTPError) as external_control:
                        api('/backup/stop', {'owner': 'host-only'})
                    self.assertEqual(external_control.exception.code, 400)
                    self.assertFalse((external.path('backup') / 'stop.json').exists())
                    self.assertNotIn('command', task('once')['definition'])
                    self.assertEqual(task('once')['runtime']['status'], 'registered')
                    self.assertFalse(marker.exists())

                    initial = {'directory': listed['directory'], 'revision': job['revision'], 'owner': None}
                    self.assertTrue(api('/once/start', initial)['started'])
                    with self.assertRaises(HTTPError) as duplicate:
                        api('/once/start', initial)
                    self.assertEqual(duplicate.exception.code, 409)
                    self.until(lambda: task('once')['runtime']['status'] == 'completed')
                    self.assertTrue(marker.exists())
                    self.assertEqual(task('once')['runtime']['last_result']['stdout'].strip(), 'done')

                    api('/waiting/start', {'directory': listed['directory'], 'revision': 1, 'owner': None})
                    before = task('waiting')
                    owner = before['runtime']['owner']
                    registry.register({'name': 'Updated waiting job', 'every': 3600, 'command': command}, 'waiting')
                    updated = task('waiting')
                    self.assertEqual((updated['revision'], updated['definition']['every']), (2, 3600))
                    self.assertEqual((updated['runtime']['definition_revision'], updated['runtime']['schedule']['every']), (1, 60))
                    self.assertEqual(updated['runtime']['next_at'], before['runtime']['next_at'])
                    self.assertNotIn('command', updated['runtime']['schedule'])
                    with self.assertRaises(HTTPError) as stale:
                        api('/waiting/stop', {'directory': listed['directory'], 'owner': 'earlier-execution'})
                    self.assertEqual(stale.exception.code, 409)
                    self.assertTrue(api('/waiting/stop', {'directory': listed['directory'], 'owner': owner})['stop_requested'])
                    self.until(lambda: task('waiting')['runtime']['status'] == 'stopped')
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)

    def test_team_space_auto_recovers_enabled_schedules_while_local_never_autostarts(self):
        import socket
        from loop_anything.interfaces.schedules import ScheduleControls
        from loop_anything.runtime.team_transport import core

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            # 1. Local space never creates team_enabled.json or auto-recovers on startup.
            local_db = root / 'local.sqlite3'
            local_reg = TaskRegistry(str(local_db) + '.schedules')
            local_marker = root / 'local-ran'
            local_cmd = [sys.executable, '-c', f'from pathlib import Path; Path({str(local_marker)!r}).write_text("ran")']
            local_job = local_reg.register({'name': 'Local job', 'every': 60, 'command': local_cmd}, 'local-job')
            local_controls = ScheduleControls(local_db, local=True)
            try:
                with unittest.mock.patch('loop_anything.interfaces.schedules.registry_directory', return_value=str(local_reg.root)):
                    local_controls.control('local-job', 'start', {'revision': local_job['revision'], 'owner': None})
                    self.assertFalse((local_reg.path('local-job') / 'team_enabled.json').exists())
            finally:
                local_controls.close()
            with unittest.mock.patch('loop_anything.interfaces.schedules.registry_directory', return_value=str(local_reg.root)):
                local_restarted = ScheduleControls(local_db, local=True)
                try:
                    self.assertEqual(local_reg.show('local-job')['runtime']['status'], 'stopped')
                    self.assertEqual(local_restarted.active, {})
                finally:
                    local_restarted.close()

            # 2. Team space persists team_enabled.json, recovers after shutdown & dead-PID crash, and clears on stop/terminal states.
            team_db = root / 'team.sqlite3'
            team_reg = TaskRegistry(str(team_db) + '.schedules')
            periodic_log = root / 'periodic.log'
            periodic_cmd = [
                sys.executable, '-c',
                f'from pathlib import Path; p = Path({str(periodic_log)!r}); p.write_text((p.read_text() if p.exists() else "") + "tick\\n")',
            ]
            periodic = team_reg.register({'name': 'Team periodic', 'every': 0.05, 'repeat': True, 'command': periodic_cmd,
                                          'check': [sys.executable, '-c', 'import sys; sys.exit(0)']}, 'periodic')
            team_reg.register({'name': 'Team receiver', 'every': 1, 'receiver': {'server': 'nas:///unused'}}, 'receiver')

            controls = ScheduleControls(team_db, local=False)
            try:
                self.assertEqual(controls.active, {})
                controls.control('periodic', 'start', {'revision': periodic['revision'], 'owner': None})
                self.assertTrue((team_reg.path('periodic') / 'team_enabled.json').is_file())
                self.until(lambda: periodic_log.is_file() and 'tick' in periodic_log.read_text())
            finally:
                controls.close()

            # Marker survives graceful service shutdown (no in-flight execution) and triggers auto-recovery on next startup.
            self.assertTrue((team_reg.path('periodic') / 'team_enabled.json').is_file())
            periodic_log.unlink()
            # Receiver marker (even if left behind) must never be auto-started by ScheduleControls.
            core.atomic_json(team_reg.path('receiver') / 'team_enabled.json', {'enabled': True, 'revision': 1})

            # An interrupted in-flight task (execution state still running) must NEVER be auto-confirmed or re-triggered on restart.
            interrupted_marker = root / 'interrupted-ran'
            team_reg.register({
                'name': 'Interrupted one-shot', 'every': 0.05, 'repeat': False,
                'command': [sys.executable, '-c', f'from pathlib import Path; Path({str(interrupted_marker)!r}).touch()'],
            }, 'interrupted')
            core.atomic_json(team_reg.path('interrupted') / 'team_enabled.json', {'enabled': True, 'revision': 1})
            core.atomic_json(team_reg.path('interrupted') / 'execution.json', {
                'id': 'action-crashed',
                'owner': 'crashed-owner',
                'machine': 'other-host',
                'state': 'running',
                'phase': 'action',
                'pid': 999999,
                'started_at': time.time() - 100,
            })

            recovered = ScheduleControls(team_db, local=False)
            try:
                self.assertFalse((team_reg.path('receiver') / 'team_enabled.json').exists())
                # Interrupted task stays untouched and unstarted until operator explicitly confirm-stopped.
                self.assertNotIn((team_reg.root, 'interrupted'), recovered.active)
                self.assertEqual(team_reg.show('interrupted')['execution']['state'], 'running')
                self.assertFalse(interrupted_marker.exists())

                self.until(lambda: periodic_log.is_file() and 'tick' in periodic_log.read_text())
                owner = team_reg.show('periodic')['runtime']['owner']
                self.assertTrue(recovered.control('periodic', 'stop', {'owner': owner})['stop_requested'])
                self.assertFalse((team_reg.path('periodic') / 'team_enabled.json').exists())
                self.until(lambda: team_reg.show('periodic')['runtime']['status'] == 'stopped')

                # Single-shot completed and failed tasks clear team_enabled.json automatically.
                once_marker = root / 'once-team'
                once_job = team_reg.register({
                    'name': 'Team once', 'every': 0.05, 'repeat': False,
                    'command': [sys.executable, '-c', f'from pathlib import Path; Path({str(once_marker)!r}).touch()'],
                }, 'team-once')
                fail_job = team_reg.register({
                    'name': 'Team fail', 'every': 0.05, 'repeat': False,
                    'command': [sys.executable, '-c', 'import sys; sys.exit(2)'],
                }, 'team-fail')
                recovered.control('team-once', 'start', {'revision': once_job['revision'], 'owner': None})
                recovered.control('team-fail', 'start', {'revision': fail_job['revision'], 'owner': None})
                self.until(lambda: team_reg.show('team-once')['runtime']['status'] == 'completed' and not recovered.active.get((team_reg.root, 'team-once')))
                self.until(lambda: team_reg.show('team-fail')['runtime']['status'] == 'failed' and not recovered.active.get((team_reg.root, 'team-fail')))
                self.assertFalse((team_reg.path('team-once') / 'team_enabled.json').exists())
                self.assertFalse((team_reg.path('team-fail') / 'team_enabled.json').exists())
            finally:
                recovered.close()

            # After explicit stop and single-shot terminal states, a subsequent restart starts nothing.
            periodic_log.unlink(missing_ok=True)
            once_marker.unlink(missing_ok=True)
            after_stop = ScheduleControls(team_db, local=False)
            try:
                self.assertEqual(after_stop.active, {})
                time.sleep(0.15)
                self.assertFalse(periodic_log.exists())
                self.assertFalse(once_marker.exists())
            finally:
                after_stop.close()
