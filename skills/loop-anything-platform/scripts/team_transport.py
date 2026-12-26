"""Portable, stdlib-only NAS file transport. No platform service or database imports."""
import json
import os
from pathlib import Path
import secrets

MAX_BYTES = 32 * 1024 * 1024


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name('.' + path.name + '.' + secrets.token_hex(8))
    try:
        with temp.open('x', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def publish_message(path, message):
    if path.exists():
        return
    data = json.dumps(message, ensure_ascii=False, allow_nan=False).encode('utf-8')
    if len(data) > MAX_BYTES:
        raise ValueError('Transport message exceeds 32 MiB; use artifact references')
    atomic_json(path, message)


def read_message(path):
    if path.stat().st_size > MAX_BYTES:
        raise ValueError('Invalid transport envelope size')
    return json.loads(path.read_text(encoding='utf-8'))


class Nas:
    interval = 1
    heartbeat_seconds = 5
    offline_seconds = 30

    def __init__(self, config):
        self.root = Path(config['path']).expanduser().resolve()
        self.team_id = config.get('id')

    def path(self, key):
        if not isinstance(key, str) or '\\' in key or Path(key).is_absolute() or '..' in key.split('/'):
            raise ValueError('Invalid team object path')
        path = self.root / key
        if path.resolve() != self.root and self.root not in path.resolve().parents:
            raise ValueError('Team object escaped its directory')
        return path

    def check_identity(self):
        if self.team_id and read_message(self.path('group.json')).get('id') != self.team_id:
            raise ValueError('Team mount identity changed; reconnect the intended team')

    def get(self, key):
        return read_message(self.path(key))

    def put(self, key, value, immutable=False, fresh=False):
        path = self.path(key)
        if immutable:
            publish_message(path, value)
        else:
            if len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')) > MAX_BYTES:
                raise ValueError('Transport message exceeds 32 MiB; use artifact references')
            atomic_json(path, value)

    def list(self, bucket):
        for path in sorted(self.path(bucket).glob('*.json')):
            try:
                yield path.name, read_message(self.path(bucket + '/' + path.name))
            except (OSError, ValueError):
                continue

    def delete(self, key):
        self.path(key).unlink(missing_ok=True)


def connect(config):
    return Nas(config)


def address(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 100 or any(not (c.isascii() and (c.isalnum() or c in '_-')) for c in value):
        raise ValueError('Executor and machine addresses must be stable directory IDs')
    return value
