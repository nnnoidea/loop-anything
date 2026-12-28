#!/usr/bin/env python3
"""Zero-code-edit client-side wrapper for external scripts & black-box CLIs.

Runs on the user's own devbox or compute host (NEVER server-side polling).
Pushes start, periodic heartbeats, optional client-side --metrics-file updates,
and completion/failure (with stderr tail) to Loop Anything over HTTP or nas:///.
Fail-safe: reporting errors never interrupt or fail the wrapped command.
"""
import argparse
from collections import deque
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import urllib.request


def _default_url():
    env_url = os.environ.get('LOOP_ANYTHING_URL', '').strip()
    if env_url:
        return env_url
    try:
        import importlib.util
        spaces_path = Path(__file__).resolve().with_name('spaces.py')
        if spaces_path.is_file():
            spec = importlib.util.spec_from_file_location('_wrap_spaces', spaces_path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod.resolve()
    except Exception:
        pass
    return ''


def _default_owner():
    env_name = os.environ.get('LOOP_ANYTHING_USER_NAME', '').strip()
    if env_name:
        return env_name
    try:
        profile = Path(os.environ.get('LOOP_ANYTHING_PROFILE') or (Path.home() / '.config/loop-anything/profile.json')).expanduser()
        if profile.is_file():
            name = str(json.loads(profile.read_text(encoding='utf-8')).get('user_name') or '').strip()
            if name:
                return name
    except Exception:
        pass
    return os.environ.get('USER') or os.environ.get('USERNAME') or ''


def _parse_config_items(items):
    out = {}
    for raw in items or []:
        if '=' not in raw:
            continue
        k, v = raw.split('=', 1)
        k, v = k.strip(), v.strip()
        if not k:
            continue
        try:
            out[k] = json.loads(v)
        except Exception:
            out[k] = v
    return out


def _parse_steps(raw):
    if not raw:
        return []
    out = []
    seen = set()
    for part in str(raw).split(','):
        step = part.strip()
        if step and step not in seen:
            seen.add(step)
            out.append(step[:80])
            if len(out) >= 30:
                break
    return out


def _read_metrics_file(path_str):
    if not path_str:
        return {}
    p = Path(path_str)
    if not p.is_file() or p.stat().st_size > 2 * 1024 * 1024:
        return {}
    try:
        data = json.loads(p.read_text(encoding='utf-8', errors='replace'))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        k: float(v)
        for k, v in data.items()
        if isinstance(k, str) and not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v))
    }


def _send_report(url, payload, token=''):
    if not url:
        return
    try:
        if url.startswith('nas://'):
            call_py = Path(__file__).resolve().parent / 'call.py'
            if call_py.is_file():
                subprocess.run(
                    [sys.executable, str(call_py), 'report_external', '--url', url, '--wait', '0',
                     '--arguments', json.dumps(payload, ensure_ascii=False)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8, check=False,
                )
            return
        endpoint = url.rstrip('/')
        if not endpoint.endswith('/api/external/report'):
            endpoint += '/api/external/report'
        headers = {'Content-Type': 'application/json; charset=utf-8'}
        if token:
            headers['Authorization'] = f'Bearer {token}'
        req = urllib.request.Request(endpoint, data=json.dumps(payload, ensure_ascii=False).encode('utf-8'), headers=headers, method='POST')
        with urllib.request.urlopen(req, timeout=5) as _:
            pass
    except Exception:
        pass  # Fail-safe: never disrupt the wrapped process


def main(argv=None):
    parser = argparse.ArgumentParser(description='Wrap any external command and push live status/metrics to Loop Anything.')
    parser.add_argument('--url', default=_default_url(), help='Platform HTTP(S) or nas:/// URL (defaults to LOOP_ANYTHING_URL or configured spaces.json)')
    parser.add_argument('--token', default=os.environ.get('LOOP_EXTERNAL_REPORT_TOKEN', ''), help='Optional bearer token')
    parser.add_argument('--key', required=True, help='Stable external_key (upserts onto the same Timeline)')
    parser.add_argument('--title', default='', help='Display title')
    parser.add_argument('--owner', default=_default_owner(), help='Owner attribution')
    parser.add_argument('--tag', action='append', default=[], help='Tag (repeatable, e.g. --tag project:my-proj)')
    parser.add_argument('--steps', default='', help='Optional comma-separated ordered pipeline step names (e.g. prepare,run,evaluate; max 30)')
    parser.add_argument('--external-ref', default='', help='Optional Jira/GitHub issue URL')
    parser.add_argument('--config', action='append', default=[], help='Config k=v pair for compare diff (repeatable)')
    parser.add_argument('--metrics-file', default='', help='Optional local JSON metrics file to read periodically')
    parser.add_argument('--heartbeat-interval', type=int, default=300, help='Heartbeat interval in seconds (default 300)')
    parser.add_argument('--heartbeat-ttl', type=int, default=1800, help='Server watchdog stall threshold in seconds (default 1800)')
    parser.add_argument('command', nargs=argparse.REMAINDER, help='Command to run (prefix with --)')
    args = parser.parse_args(argv)

    cmd = list(args.command)
    if cmd and cmd[0] == '--':
        cmd = cmd[1:]
    if not cmd:
        parser.error('Provide a command after --')
    if not args.url:
        sys.stderr.write('[wrap_external] warning: no --url, LOOP_ANYTHING_URL, or spaces.json configured; running command without reporting.\n')
        sys.stderr.flush()

    cfg = _parse_config_items(args.config)
    steps = _parse_steps(args.steps)
    base_payload = {
        'external_key': args.key,
        'title': args.title or args.key,
        'owner': args.owner,
        'tags': args.tag,
        'heartbeat_ttl_seconds': args.heartbeat_ttl,
        'source_hint': {'cwd': os.getcwd(), 'command': cmd},
    }
    if steps:
        base_payload['steps'] = steps
    if args.external_ref:
        base_payload['external_ref'] = args.external_ref
    if cfg:
        base_payload['config'] = cfg

    _send_report(args.url, {**base_payload, 'status': 'running', 'summary': f"启动命令：{' '.join(cmd[:6])}"}, args.token)

    stop_evt = threading.Event()
    tail_lines = deque(maxlen=40)

    def _heartbeat_loop():
        interval = max(15, args.heartbeat_interval)
        while not stop_evt.wait(interval):
            m = _read_metrics_file(args.metrics_file)
            hb = {'external_key': args.key, 'status': 'running', 'heartbeat': not bool(m)}
            if m:
                hb['metrics'] = m
            _send_report(args.url, hb, args.token)

    hb_thread = threading.Thread(target=_heartbeat_loop, daemon=True)
    hb_thread.start()

    rc = 1
    proc = None
    try:
        proc = subprocess.Popen(cmd, stdout=None, stderr=subprocess.PIPE, text=True, errors='replace')
        if proc.stderr is not None:
            for line in proc.stderr:
                sys.stderr.write(line)
                sys.stderr.flush()
                tail_lines.append(line.rstrip('\r\n'))
        rc = proc.wait()
    except KeyboardInterrupt:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        rc = 130
    finally:
        stop_evt.set()
        hb_thread.join(timeout=1.0)
        if proc is not None and proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception:
                pass

    final_metrics = _read_metrics_file(args.metrics_file)
    if rc == 0:
        done = {'external_key': args.key, 'status': 'completed', 'summary': '外部命令执行完成 (exit 0)'}
        if final_metrics:
            done['metrics'] = final_metrics
        _send_report(args.url, done, args.token)
    else:
        excerpt = '\n'.join(tail_lines)
        summary = f'外部命令异常退出 (exit {rc})'
        for ln in reversed(tail_lines):
            if ln.strip():
                summary = f'exit {rc}: {ln.strip()[:240]}'
                break
        fail = {
            'external_key': args.key, 'status': 'failed',
            'error': {'key': f'exit-{rc}', 'summary': summary, 'excerpt': excerpt},
        }
        if final_metrics:
            fail['metrics'] = final_metrics
        _send_report(args.url, fail, args.token)
    return rc


if __name__ == '__main__':
    raise SystemExit(main())
