"""Headless receiver host (`loop-anything client local`): registers and runs executor receivers explicitly."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import signal
import socket
import threading
import time
import uuid

from loop_anything.runtime.host_runtime import lock_database
from loop_anything.runtime.model import Conflict
from loop_anything.runtime.scheduling import Scheduler
from loop_anything.runtime.team_transport import core


def read(path, default=None):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return default


def schedule_summary(definition):
    summary = {key: definition[key] for key in ('name', 'description', 'every') if key in definition}
    return dict(summary, receiver=True)


class TaskRegistry:
    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()

    def path(self, ident):
        return self.root / core.address(ident)

    def register(self, definition, ident=None):
        if not isinstance(definition, dict) or not isinstance(definition.get('name'), str) or not definition['name'].strip():
            raise ValueError('A receiver registration needs a name')
        if set(definition) - {'name', 'description', 'every', 'receiver'}:
            raise ValueError('Receiver registration supports name, description, every, and receiver')
        every = definition.get('every', 2)
        if type(every) not in (int, float) or not math.isfinite(every) or every <= 0:
            raise ValueError('every must be positive seconds')
        receiver = definition.get('receiver')
        if not isinstance(receiver, dict) or set(receiver) - {'server', 'name', 'capacity', 'accept_kinds'} or not receiver.get('server'):
            raise ValueError('receiver needs server, optional name, capacity and accept_kinds')
        if not isinstance(receiver['server'], str) or not receiver['server'].startswith(('nas://', 'http://', 'https://')):
            raise ValueError('receiver.server must be a NAS or HTTP endpoint')
        if type(receiver.get('capacity', 1)) is not int or not 1 <= receiver.get('capacity', 1) <= 8:
            raise ValueError('receiver capacity must be 1–8')
        clean_def = dict(definition, every=every, receiver=dict(receiver))
        if 'accept_kinds' in receiver:
            kinds = receiver['accept_kinds']
            if not isinstance(kinds, list) or not kinds or any(not isinstance(k, str) or k not in {'agent', 'command', 'external'} for k in kinds):
                raise ValueError('receiver accept_kinds must be a nonempty list of agent, command or external')
            clean_def['receiver']['accept_kinds'] = list(dict.fromkeys(kinds))
        ident = ident or 'receiver-' + uuid.uuid4().hex[:12]
        folder = self.path(ident)
        folder.mkdir(parents=True, exist_ok=True)
        with lock_database(folder / 'definition'):
            previous = read(folder / 'definition.json', {})
            value = {'id': ident, 'definition': clean_def, 'revision': previous.get('revision', 0) + 1}
            core.atomic_json(folder / 'definition.json', value)
        return value

    def show(self, ident):
        folder = self.path(ident)
        item = read(folder / 'definition.json')
        if item is None:
            raise ValueError('Unknown registered receiver: ' + ident)
        state = read(folder / 'state.json', {'status': 'registered'})
        if state.get('status') in ('waiting', 'running') and time.time() - state.get('heartbeat', 0) > 30:
            state = dict(state, status='offline', notice='Last owner is offline; registration does not restart it.')
        return dict(item, runtime=state, execution=read(folder / 'execution.json'))

    def list(self):
        return [self.show(p.parent.name) for p in sorted(self.root.glob('*/definition.json'))]

    def stop(self, ident, *, expected_owner=None):
        item = self.show(ident)
        owner = item['runtime'].get('owner')
        if expected_owner is not None and owner != expected_owner:
            raise Conflict('Receiver state changed; refresh before stopping it')
        if owner:
            core.atomic_json(self.path(ident) / 'stop.json', {'owner': owner})
        return {'id': ident, 'stop_requested': bool(owner)}


class LocalRuntime:
    def __init__(self, registry, ids, jobs=4):
        self.registry = registry
        self.stop = threading.Event()
        self.items = {}
        self.locks = []
        self.pool = ThreadPoolExecutor(max_workers=jobs)
        self.scheduler = Scheduler(self.stop)
        try:
            for ident in dict.fromkeys(ids):
                item = registry.show(ident)
                folder = registry.path(ident)
                self.locks.append(lock_database(folder / 'execution'))
                definition = item['definition']
                now = time.time()
                state = {
                    'id': ident, 'owner': uuid.uuid4().hex, 'machine': socket.gethostname(),
                    'status': 'waiting', 'started_at': now, 'heartbeat': now,
                    'definition_revision': item['revision'], 'schedule': schedule_summary(definition),
                    'next_at': now,
                }
                self.items[ident] = {'definition': definition, 'state': state, 'future': None, 'stop': threading.Event()}
                self.save(ident)
            self.scheduler.add(self.tick, .2, immediate=True)
            self.scheduler.add(self.heartbeat, 5)
        except BaseException:
            self.close()
            raise

    def save(self, ident):
        core.atomic_json(self.registry.path(ident) / 'state.json', self.items[ident]['state'])

    def heartbeat(self):
        for ident, item in self.items.items():
            if item['state']['status'] in ('waiting', 'running'):
                item['state']['heartbeat'] = time.time()
                self.save(ident)

    def stop_requested(self, ident, item):
        event = item['stop']
        if not event.is_set():
            request = read(self.registry.path(ident) / 'stop.json', {})
            if request.get('owner') == item['state']['owner']:
                event.set()
        return event.is_set()

    def tick(self):
        active = False
        for ident, item in self.items.items():
            state = item['state']
            idle = not item['future'] or item['future'].done()
            self.stop_requested(ident, item)
            if item['stop'].is_set() and state['status'] != 'stopped' and idle:
                if item.get('receiver'):
                    item['receiver'].close()
                state.update(status='stopped', next_at=None)
                self.save(ident)
            if state['status'] not in ('waiting', 'running'):
                continue
            active = True
            if idle and time.time() >= (state.get('next_at') or 0):
                state['status'] = 'running'
                self.save(ident)
                item['future'] = self.pool.submit(self.execute, ident)
        if not active:
            self.stop.set()

    def execute(self, ident):
        item = self.items[ident]
        definition = item['definition']
        state = item['state']
        try:
            if self.stop_requested(ident, item):
                return
            from loop_anything.runtime.executor_client import Receiver
            if 'receiver' not in item:
                item['receiver'] = Receiver(definition['receiver'], self.registry.path(ident))
            state['executor_id'] = item['receiver'].ident
            item['receiver'].tick()
            if getattr(item['receiver'], 'upgrade_required', False):
                state['upgrade_required'] = True
            else:
                state.pop('upgrade_required', None)
            state.pop('error', None)
        except Exception as exc:
            state['error'] = str(exc)
        finally:
            if item['stop'].is_set():
                if item.get('receiver'):
                    item['receiver'].close()
                state['status'] = 'stopped'
                state['next_at'] = None
            else:
                state['status'] = 'waiting'
                state['next_at'] = time.time() + float(definition.get('every') or 2)
            state['heartbeat'] = time.time()
            self.save(ident)

    def run(self):
        try:
            self.scheduler.run()
        finally:
            self.close()

    def close(self):
        self.stop.set()
        for item in self.items.values():
            item['stop'].set()
        self.pool.shutdown(wait=True)
        for item in self.items.values():
            if item.get('receiver'):
                item['receiver'].close()
        for ident, item in self.items.items():
            if item['state']['status'] in ('waiting', 'running'):
                item['state'].update(status='stopped', next_at=None)
                self.save(ident)
        for lock in self.locks:
            lock.close()
        self.locks = []


def registry_directory(database, *, local=True):
    from loop_anything.runtime.tool_client import module
    personal = module('spaces').read()['local_registry'] if local else None
    return personal or str(Path(database).resolve()) + '.receivers'


def _build_inline_definition(args, parser):
    if not args.server:
        parser.error('Provide either a definition JSON file or --server <HTTP_OR_NAS_URL>')
    name = (args.name or socket.gethostname() or 'local-receiver').strip()
    receiver = {'server': args.server.strip(), 'name': name, 'capacity': int(args.capacity)}
    if args.accept_kinds:
        kinds = [k.strip() for k in args.accept_kinds.split(',') if k.strip()]
        if kinds:
            receiver['accept_kinds'] = kinds
    return {'name': name, 'every': float(args.every), 'receiver': receiver}


def main(argv):
    parser = argparse.ArgumentParser(description='Headless receiver manager (`loop-anything client local`).')
    parser.add_argument('--root', help='Explicit receiver registry directory')
    sub = parser.add_subparsers(dest='action', required=True)

    def _add_inline_flags(cmd):
        cmd.add_argument('--id', help='Stable registration ID (updates existing definition if reused)')
        cmd.add_argument('--server', help='Central server HTTP(S) or nas:/// URL (omit definition file when set)')
        cmd.add_argument('--name', help='Display name for this executor')
        cmd.add_argument('--capacity', type=int, default=2, help='Max concurrent jobs (1-8, default 2)')
        cmd.add_argument('--accept-kinds', help='Comma-separated node kinds: agent,command,external (e.g. agent)')
        cmd.add_argument('--every', type=float, default=2.0, help='Poll interval in seconds (default 2)')

    register = sub.add_parser('register', help='Register a receiver from a JSON file or inline --server flags')
    register.add_argument('definition', nargs='?', help='Optional JSON definition file path')
    _add_inline_flags(register)

    run_cmd = sub.add_parser('run', help='Register (or update) and immediately start a headless receiver in one step')
    run_cmd.add_argument('definition', nargs='?', help='Optional JSON definition file path')
    _add_inline_flags(run_cmd)
    run_cmd.add_argument('--jobs', type=int, default=4)

    sub.add_parser('list')
    for name in ('show', 'stop'):
        sub.add_parser(name).add_argument('id')
    start = sub.add_parser('start')
    start.add_argument('ids', nargs='+')
    start.add_argument('--jobs', type=int, default=4)
    args = parser.parse_args(argv)
    if not args.root:
        from loop_anything.paths import default_database
        args.root = registry_directory(default_database())
    registry = TaskRegistry(args.root)
    if args.action == 'register':
        defn = read(Path(args.definition)) if args.definition else _build_inline_definition(args, parser)
        result = registry.register(defn, args.id)
    elif args.action == 'run':
        if not 1 <= args.jobs <= 32:
            parser.error('--jobs must be 1–32')
        defn = read(Path(args.definition)) if args.definition else _build_inline_definition(args, parser)
        reg = registry.register(defn, args.id)
        from loop_anything.runtime.executor_client import Receiver
        rec = Receiver(reg['definition']['receiver'], registry.path(reg['id']))
        print(json.dumps({'registered_id': reg['id'], 'executor_id': rec.ident, 'server': reg['definition']['receiver']['server']}, ensure_ascii=False), flush=True)
        runtime = LocalRuntime(registry, [reg['id']], args.jobs)
        previous = signal.signal(signal.SIGTERM, lambda *_: runtime.stop.set())
        try:
            runtime.run()
        except KeyboardInterrupt:
            runtime.close()
        finally:
            signal.signal(signal.SIGTERM, previous)
        result = registry.show(reg['id'])
    elif args.action == 'list':
        result = registry.list()
    elif args.action == 'show':
        result = registry.show(args.id)
    elif args.action == 'stop':
        result = registry.stop(args.id)
    else:
        if not 1 <= args.jobs <= 32:
            parser.error('--jobs must be 1–32')
        runtime = LocalRuntime(registry, args.ids, args.jobs)
        previous = signal.signal(signal.SIGTERM, lambda *_: runtime.stop.set())
        try:
            runtime.run()
        except KeyboardInterrupt:
            runtime.close()
        finally:
            signal.signal(signal.SIGTERM, previous)
        result = registry.list()
    print(json.dumps(result, ensure_ascii=False, indent=2))
