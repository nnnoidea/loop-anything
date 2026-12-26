#!/usr/bin/env python3
"""Optional Feishu / Lark webhook transport adapter for Loop Anything notifications.

Usage as a command outlet in Settings -> Notification Outlets:
  command: ["python3", "contrib/transports/feishu.py", "https://open.feishu.cn/open-apis/bot/v2/hook/<TOKEN>"]
Reads Loop Anything notification JSON on stdin and prints {"delivered": true} on stdout.
"""
import json
import sys
import urllib.error
import urllib.request


def main():
    if len(sys.argv) < 2 or not sys.argv[1].startswith(('http://', 'https://')):
        print(json.dumps({'delivered': False, 'not_sent': True, 'error': 'Pass webhook URL as argv[1]'}))
        return 1
    webhook_url = sys.argv[1]
    payload = json.loads(sys.stdin.read() or '{}')
    lines = []
    if payload.get('title'):
        lines.append(f"[{payload.get('event_kind', 'notice').upper()}] {payload['title']}")
    if payload.get('message'):
        lines.append(str(payload['message']))
    if payload.get('excerpt'):
        lines.append('---\n' + str(payload['excerpt'])[:600])
    if payload.get('resume_hint'):
        lines.append('Resume: ' + str(payload['resume_hint']))
    if payload.get('web_url'):
        lines.append('Open: ' + str(payload['web_url']))
    body = json.dumps({'msg_type': 'text', 'content': {'text': '\n'.join(lines)}}, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(webhook_url, data=body, headers={'Content-Type': 'application/json; charset=utf-8'}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read(2048).decode('utf-8', errors='replace')
            data = json.loads(raw) if raw.strip().startswith('{') else {}
            if resp.status >= 400 or (isinstance(data, dict) and data.get('code') not in (None, 0)):
                print(json.dumps({'delivered': False, 'not_sent': True, 'error': raw[:300]}))
                return 1
            print(json.dumps({'delivered': True, 'response': data}))
            return 0
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        print(json.dumps({'delivered': False, 'not_sent': True, 'error': str(exc)}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
