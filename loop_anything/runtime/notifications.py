"""Unified generic notification outlets (webhook or command transport) and durable outbox."""
import copy
import ipaddress
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

from loop_anything.runtime.model import Invalid, Conflict, digest, check_schema
from loop_anything.runtime.store import Store, uid

RETRY_BACKOFF_SECONDS = (60, 300, 1800)
EVENT_KINDS = frozenset({'fault', 'stall', 'waiting_user', 'completed', 'highlight', 'test'})
_RESERVED_CHANNEL_IDS = frozenset({'workspace', 'default', 'user', 'external'})
_HEADER_CTL_RE = re.compile(r'[\r\n\x00]')


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise NotificationNotSent(f'Webhook redirect (HTTP {code}) rejected for safety')


def _validate_webhook_target(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise NotificationConfigurationError('Webhook outlet requires an http:// or https:// webhook_url')
    if os.environ.get('LOOP_WEBHOOK_ALLOW_METADATA') == '1':
        return
    host = parsed.hostname.strip().lower()
    if host in ('169.254.169.254', 'metadata.google.internal', 'metadata'):
        raise NotificationConfigurationError('Webhook target cannot point to cloud metadata endpoints')
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local:
            raise NotificationConfigurationError('Webhook target cannot point to link-local metadata addresses')
    except ValueError:
        pass


class NotificationConfigurationError(Invalid):
    """Delivery must wait for an explicitly configured outlet."""


class NotificationNotSent(Invalid):
    """The adapter confirms no delivery: not attempted or explicitly rejected."""


def deliver_webhook(adapter, payload):
    """Built-in generic JSON HTTP POST webhook transport (no redirect following, CRLF-safe headers)."""
    url = str(adapter.get('webhook_url') or '').strip()
    _validate_webhook_target(url)
    headers = {'Content-Type': 'application/json; charset=utf-8'}
    if isinstance(adapter.get('headers'), dict):
        for k, v in adapter['headers'].items():
            if isinstance(k, str) and isinstance(v, str):
                if _HEADER_CTL_RE.search(k) or _HEADER_CTL_RE.search(v):
                    raise NotificationConfigurationError('Webhook headers must not contain CR/LF/NUL characters')
                headers[k] = v
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    timeout = float(adapter.get('timeout') or 15)
    req = urllib.request.Request(url, data=body, headers=headers, method='POST')
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, 'status', 200)
            raw = resp.read(4096).decode('utf-8', errors='replace')
            if status >= 400:
                raise NotificationNotSent(f'Webhook returned HTTP {status}: {raw[:300]}')
            return {'delivered': True, 'http_status': status, 'body': raw[:500]}
    except urllib.error.HTTPError as exc:
        detail = ''
        try:
            detail = exc.read(512).decode('utf-8', errors='replace')
        except Exception:
            pass
        raise NotificationNotSent(f'Webhook returned HTTP {exc.code}: {detail[:300]}') from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise NotificationNotSent(f'Webhook unreachable: {exc}') from exc


def deliver_command(adapter, payload, runner):
    """Shared receipt contract for webhook or command-based notification outlets."""
    if adapter.get('configuration_error'):
        raise NotificationConfigurationError(adapter['configuration_error'])
    if adapter.get('webhook_url') and not adapter.get('command'):
        return deliver_webhook(adapter, payload)
    if not adapter.get('command'):
        raise NotificationConfigurationError('No notification transport configured')
    result = runner(adapter['command'], json.dumps(payload, ensure_ascii=False), adapter.get('timeout', 30), adapter.get('cwd'))
    try:
        receipt = json.loads(result.stdout)
    except (ValueError, TypeError):
        receipt = None
    if isinstance(receipt, dict) and receipt.get('delivered') is False and receipt.get('not_sent') is True:
        raise NotificationNotSent(str(receipt.get('error') or 'Unavailable before sending'))
    if result.returncode:
        detail = receipt.get('error') if isinstance(receipt, dict) else None
        raise Invalid('Notification transport failed: ' + str(detail or result.stderr or result.returncode)[-1500:])
    if not isinstance(receipt, dict) or receipt.get('delivered') is not True:
        raise Invalid('Transport did not confirm delivery')
    return receipt


def waiting_configuration(notice):
    return notice['status'] == 'waiting_configuration'


def validate_notice(value):
    allowed = {'message', 'route', 'reply', 'format', 'lockscreen_text', 'event_kind'}
    if not isinstance(value, dict) or set(value) - allowed or not isinstance(value.get('message'), str) or not value['message'].strip():
        raise Invalid('Notification needs message and optional route/reply')
    if not isinstance(value.get('route', 'default'), str) or not value.get('route', 'default'):
        raise Invalid('Notification route must be nonempty')
    if 'format' in value and value['format'] not in ('standard', 'lockscreen'):
        raise Invalid('Notification format must be standard or lockscreen')
    if 'lockscreen_text' in value and type(value['lockscreen_text']) is not bool:
        raise Invalid('lockscreen_text must be a boolean')
    if 'event_kind' in value and value['event_kind'] not in EVENT_KINDS:
        raise Invalid('event_kind must be one of: ' + ', '.join(sorted(EVENT_KINDS)))
    reply = value.get('reply')
    if reply is not None:
        if not isinstance(reply, dict) or set(reply) != {'event', 'key', 'schema'} or not all(isinstance(reply[k], str) and reply[k] for k in ('event', 'key')):
            raise Invalid('A question needs reply event, key and object schema')
        check_schema(reply['schema'])
        if reply['schema']['type'] != 'object':
            raise Invalid('Reply schema must describe an object of outputs')


def validate_channels(channels):
    if not isinstance(channels, dict):
        raise Invalid('channels must be an object')
    from loop_anything.runtime.implementations import validate_implementation
    allowed_fields = {'label', 'channel', 'identity', 'destination', 'webhook_url', 'headers', 'command', 'cwd', 'timeout', 'is_group', 'owner'}
    for key, value in channels.items():
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', key) or key in _RESERVED_CHANNEL_IDS:
            raise Invalid('Use a non-reserved channel ID (letters, digits, - or _)')
        if not isinstance(value, dict) or set(value) - allowed_fields:
            raise Invalid('Channel supports label/channel/identity/destination/owner/is_group plus webhook_url or command')
        for field in ('label', 'channel', 'identity', 'destination', 'owner'):
            if not isinstance(value.get(field, ''), str):
                raise Invalid('Channel metadata must be text')
        if 'is_group' in value and type(value['is_group']) is not bool:
            raise Invalid('Channel is_group must be a boolean')
        has_webhook = bool(value.get('webhook_url'))
        has_command = bool(value.get('command'))
        if has_webhook == has_command:
            raise Invalid('Channel must declare exactly one of webhook_url or command')
        if has_webhook:
            url = value['webhook_url']
            if not isinstance(url, str) or not url.strip().startswith(('http://', 'https://')):
                raise Invalid('webhook_url must start with http:// or https://')
            _validate_webhook_target(url.strip())
            if 'headers' in value:
                hdrs = value['headers']
                if not isinstance(hdrs, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in hdrs.items()):
                    raise Invalid('headers must be a string-to-string object')
                if any(_HEADER_CTL_RE.search(k) or _HEADER_CTL_RE.search(v) for k, v in hdrs.items()):
                    raise Invalid('headers must not contain CR/LF/NUL characters')
            if 'timeout' in value and (type(value['timeout']) not in (int, float) or value['timeout'] <= 0):
                raise Invalid('timeout must be a positive number')
        else:
            validate_implementation(dict(kind='command', **{k: v for k, v in value.items() if k in ('command', 'cwd', 'timeout')}))


def resolve_outlet(config):
    return copy.deepcopy(config)


def _read_channels_doc(store, _db=None):
    if _db is not None:
        row = _db.execute("SELECT value FROM platform_settings WHERE key='notification_channels'").fetchone()
        return json.loads(row[0]) if row else {'revision': 0, 'channels': {}}
    return store.notification_channels()


def available_outlets(store, _db=None):
    """Return all configured generic notification outlets plus owner defaults."""
    ch_doc = _read_channels_doc(store, _db=_db)
    channels = ch_doc.get('channels') or {}
    outlets = [{
        'route': 'workspace',
        'kind': 'workspace',
        'label': '仅平台站内记录',
        'channel': 'workspace',
        'is_group': False,
        'owner': '',
    }]
    owner_defaults = {}
    for cid, cfg in sorted(channels.items()):
        if not isinstance(cfg, dict):
            continue
        is_group = bool(cfg.get('is_group', False))
        owner = str(cfg.get('owner') or '').strip()
        kind = 'webhook' if cfg.get('webhook_url') else 'command'
        label = str(cfg.get('label') or cid).strip()
        outlets.append({
            'route': cid,
            'kind': kind,
            'label': label,
            'channel': str(cfg.get('channel') or kind),
            'destination': str(cfg.get('destination') or cfg.get('webhook_url') or ''),
            'is_group': is_group,
            'owner': owner,
        })
        if owner and not is_group and owner.lower() not in owner_defaults:
            owner_defaults[owner.lower()] = cid
    return {'outlets': outlets, 'owner_defaults': owner_defaults, 'revision': ch_doc.get('revision', 0)}


def outlet_info(store, route, *, _db=None):
    clean = str(route or '').strip()
    if not clean or clean == 'workspace':
        return {'route': 'workspace', 'subscribed': False, 'is_group': False, 'label': '仅平台站内记录', 'kind': 'workspace'}
    pool = available_outlets(store, _db=_db)
    for item in pool['outlets']:
        if item['route'] == clean:
            return {
                'route': clean,
                'subscribed': True,
                'is_group': bool(item.get('is_group')),
                'label': item.get('label') or clean,
                'kind': item.get('kind', 'webhook'),
            }
    return {'route': clean, 'subscribed': False, 'is_group': False, 'label': clean, 'kind': 'unknown'}


def upsert_named_outlet(store, body):
    """Create, update, or delete a named generic notification outlet (webhook or command)."""
    if not isinstance(body, dict):
        raise Invalid('Outlet payload must be an object')
    ch_doc = store.notification_channels()
    channels = copy.deepcopy(ch_doc.get('channels') or {})
    if body.get('delete') is True:
        cid = str(body.get('id') or body.get('route') or '').strip()
        if not cid or cid not in channels:
            raise Invalid('Unknown outlet id: ' + cid)
        channels.pop(cid)
        saved = store.notification_channels(channels, ch_doc.get('revision'))
        return {'deleted': cid, 'revision': saved['revision'], **available_outlets(store)}

    raw_id = str(body.get('id') or body.get('route') or '').strip()
    label = str(body.get('label') or '').strip()
    if not raw_id:
        slug = re.sub(r'[^a-zA-Z0-9_-]+', '-', label).strip('-').lower()[:24] or 'outlet'
        raw_id = f'{slug}-{uid("out")[-6:]}'
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', raw_id) or raw_id in _RESERVED_CHANNEL_IDS:
        raise Invalid('Outlet id must contain letters, digits, - or _ and not be reserved')

    entry = {
        'label': label or raw_id,
        'channel': str(body.get('channel') or ('webhook' if body.get('webhook_url') else 'command')).strip() or 'webhook',
        'destination': str(body.get('destination') or '').strip(),
        'is_group': bool(body.get('is_group', False)),
        'owner': str(body.get('owner') or '').strip(),
    }
    if body.get('webhook_url') and body.get('command'):
        raise Invalid('Provide either webhook_url or command, not both')
    if body.get('webhook_url'):
        entry['webhook_url'] = str(body['webhook_url']).strip()
        if isinstance(body.get('headers'), dict) and body['headers']:
            entry['headers'] = dict(body['headers'])
    elif body.get('command') is not None:
        if not isinstance(body['command'], list) or not body['command']:
            raise Invalid('command must be a non-empty argv list')
        entry['command'] = list(body['command'])
        if body.get('cwd'):
            entry['cwd'] = str(body['cwd'])
    else:
        raise Invalid('Provide either webhook_url or command')
    if body.get('timeout') is not None:
        entry['timeout'] = body['timeout']

    channels[raw_id] = entry
    saved = store.notification_channels(channels, ch_doc.get('revision'))
    return {'id': raw_id, 'route': raw_id, 'outlet': entry, 'revision': saved['revision'], **available_outlets(store)}


def normalize_topic_subscription(store, raw=None, *, owner='', _db=None):
    raw = raw if isinstance(raw, dict) else {}
    route = str(raw.get('route') or '').strip()
    if not route and owner:
        pool = available_outlets(store, _db=_db)
        route = pool['owner_defaults'].get(str(owner).strip().lower(), '')
    info = outlet_info(store, route, _db=_db)
    preset = 'stop_loss' if (info['is_group'] or raw.get('preset') == 'stop_loss') else 'core'
    highlight = bool(raw.get('highlight', False))
    return {
        'route': info['route'],
        'preset': preset,
        'highlight': highlight,
        'subscribed': info['subscribed'],
        'label': info['label'],
        'is_group': info['is_group'],
    }


def resolve_route_sender(store, route):
    clean = str(route or '').strip()
    if not clean or clean == 'workspace':
        return 'workspace', {'channel': 'workspace'}, {}
    channels = store.notification_channels().get('channels') or {}
    if clean not in channels:
        raise NotificationConfigurationError(f'Unknown notification outlet: {clean}')
    return clean, resolve_outlet(channels[clean]), {}


def sender_for(store, run, requested_route='default'):
    settings = (run or {}).get('settings') or {}
    route = settings.get('notification_route', 'user') if requested_route == 'default' else requested_route
    if route == 'workspace':
        return 'workspace', {'channel': 'workspace'}
    cmd = settings.get('notification_command')
    if route in ('user', 'default'):
        if cmd:
            return route, {'command': list(cmd), 'channel': 'command'}
        if requested_route == 'default':
            # New installations work out of the box inside the platform.
            return 'workspace', {'channel': 'workspace'}
        raise NotificationConfigurationError('Configure a notification outlet or notification_command for this Run')
    resolved, sender, _ = resolve_route_sender(store, route)
    return resolved, sender


def send_topic_notice(store, topic_meta, notice_spec, *, engine=None, base_url='', runner=None):
    """Single unified delivery pipeline for event-level notices (fault/stall/waiting_user/completed/highlight/test)."""
    from loop_anything.runtime.host_runtime import run_command
    from loop_anything.runtime import work

    now = time.time()
    notice_id = str(notice_spec.get('id') or notice_spec.get('key') or uid('tnotice'))
    timeline_id = str(topic_meta.get('timeline_id') or '').strip()
    title = str(topic_meta.get('title') or timeline_id or 'Loop Topic').strip()
    owner = str(topic_meta.get('owner') or '').strip()
    raw_sub = topic_meta.get('subscription') if isinstance(topic_meta.get('subscription'), dict) else {}
    own_info = outlet_info(store, raw_sub.get('route') or '')
    own_route = own_info['route']
    own_preset = 'stop_loss' if (own_info['is_group'] or raw_sub.get('preset') == 'stop_loss') else 'core'
    highlight_enabled = bool(raw_sub.get('highlight', False))

    event_kind = str(notice_spec.get('event_kind') or notice_spec.get('kind') or 'fault').strip().lower()
    if event_kind not in EVENT_KINDS:
        event_kind = 'fault'
    force = bool(notice_spec.get('force')) or event_kind == 'test'

    # Apply simple subscription filtering
    if not own_route or own_route == 'workspace':
        if not force:
            return {'id': notice_id, 'key': notice_spec.get('key', notice_id), 'status': 'skipped', 'delivered': False, 'retryable_not_sent': False, 'notified_routes': [], 'deliveries': [], 'at': now}
    if not force:
        if event_kind == 'highlight' and not highlight_enabled:
            return {'id': notice_id, 'key': notice_spec.get('key', notice_id), 'status': 'skipped', 'delivered': False, 'retryable_not_sent': False, 'notified_routes': [], 'deliveries': [], 'at': now}
        if event_kind == 'completed' and own_preset == 'stop_loss':
            return {'id': notice_id, 'key': notice_spec.get('key', notice_id), 'status': 'skipped', 'delivered': False, 'retryable_not_sent': False, 'notified_routes': [], 'deliveries': [], 'at': now}

    message = str(notice_spec.get('message') or '').strip()
    if not message:
        raise Invalid('notice_spec.message must be nonempty')

    focus = str(notice_spec.get('focus') or ('diagnosis' if event_kind in ('fault', 'stall') else '')).strip()
    link = work.topic_deep_link(store, timeline_id, focus=focus, engine=engine, request_base=base_url, shareable_only=True) if timeline_id else ''

    if own_route == 'workspace':
        return {
            'id': notice_id, 'key': notice_spec.get('key', notice_id), 'event_kind': event_kind,
            'route': 'workspace', 'message': message, 'status': 'sent', 'delivered': True,
            'retryable_not_sent': False, 'attempt': 1, 'notified_routes': [],
            'deliveries': [{'route': 'workspace', 'status': 'sent', 'channel': 'workspace', 'message': message}], 'at': now,
        }

    attempt = int(notice_spec.get('attempt') or 0)
    exec_runner = runner or run_command
    try:
        resolved_route, sender, _ = resolve_route_sender(store, own_route)
        payload = {
            'id': notice_id,
            'notification_id': notice_id,
            'event_kind': event_kind,
            'timeline_id': timeline_id,
            'run_id': topic_meta.get('run_id'),
            'title': title,
            'owner': owner,
            'message': message,
            'route': resolved_route,
            'outlet': {k: sender[k] for k in ('channel', 'identity', 'destination', 'label') if k in sender},
            **({'web_url': link} if link else {}),
            **({'excerpt': notice_spec['excerpt']} if notice_spec.get('excerpt') else {}),
            **({'resume_hint': notice_spec['resume_hint']} if notice_spec.get('resume_hint') else {}),
        }
        receipt = deliver_command(sender, payload, exec_runner)
        return {
            'id': notice_id, 'key': notice_spec.get('key', notice_id), 'event_kind': event_kind,
            'route': resolved_route, 'message': message, 'status': 'sent', 'delivered': True,
            'retryable_not_sent': False, 'attempt': attempt + 1, 'notified_routes': [resolved_route],
            'deliveries': [{'route': resolved_route, 'status': 'sent', 'receipt': receipt, 'message': message}], 'at': now,
        }
    except (NotificationNotSent, NotificationConfigurationError) as exc:
        can_retry = attempt < len(RETRY_BACKOFF_SECONDS)
        out = {
            'id': notice_id, 'key': notice_spec.get('key', notice_id), 'event_kind': event_kind,
            'route': own_route, 'message': message, 'status': 'failed', 'delivered': False,
            'retryable_not_sent': can_retry, 'attempt': attempt + 1, 'notified_routes': [],
            'deliveries': [{'route': own_route, 'status': 'failed', 'error': str(exc)[:500], 'message': message}],
            'error': str(exc)[:500], 'at': now,
        }
        if can_retry:
            out['next_retry_at'] = now + RETRY_BACKOFF_SECONDS[attempt]
        return out
    except Exception as exc:
        return {
            'id': notice_id, 'key': notice_spec.get('key', notice_id), 'event_kind': event_kind,
            'route': own_route, 'message': message, 'status': 'delivery_unknown', 'delivered': False,
            'retryable_not_sent': False, 'attempt': attempt + 1, 'notified_routes': [],
            'deliveries': [{'route': own_route, 'status': 'delivery_unknown', 'error': str(exc)[:500], 'message': message}],
            'error': str(exc)[:500], 'at': now,
        }


def delivery_context(run, context):
    if not context or not any(k in context for k in ('notification_route', 'notification_command')):
        return run
    target = dict(run, settings=dict(run['settings']))
    target['settings'].pop('notification_command', None)
    target['settings']['notification_route'] = context.get('notification_route', 'user')
    if 'notification_command' in context:
        target['settings']['notification_command'] = context['notification_command']
    return target


def enqueue(store, run, key, notice, task_id=None, execution_id=None, context=None):
    validate_notice(notice)
    if not isinstance(key, str) or not key:
        raise Invalid('Notification key is required')
    fingerprint = digest([notice, task_id, context]) if context else digest([notice, task_id])
    old = next((n for n in run['notifications'] if n['id'] == key), None)
    if old:
        if old.get('fingerprint') != fingerprint:
            raise Conflict('Notification key already used for different content')
        return old
    row = dict(id=key, tasks=task_id, execution=execution_id, message=notice['message'], requested_route=notice.get('route', 'default'),
               status='pending', attempt=0, at=time.time(), fingerprint=fingerprint)
    if notice.get('event_kind'):
        row['event_kind'] = notice['event_kind']
    if notice.get('format') == 'lockscreen' or notice.get('lockscreen_text'):
        row['format'] = 'lockscreen'
        row['lockscreen_text'] = True
    if notice.get('reply'):
        row['reply'] = copy.deepcopy(notice['reply'])
    target = delivery_context(run, context)
    if context:
        row['context'] = copy.deepcopy(context)
    try:
        row['route'], row['sender'] = sender_for(store, target, row['requested_route'])
    except (NotificationConfigurationError, NotificationNotSent) as exc:
        route = target['settings'].get('notification_route', 'user') if row['requested_route'] == 'default' else row['requested_route']
        row.update(route=route, status='waiting_configuration', error=str(exc))
    run['notifications'].append(row)
    Store.log(run, 'notification', 'Notification queued', execution_id, {'notification_id': key, 'task_id': task_id})
    return row


def receive_event(run, event_id, name, payload, key=None, task_id=None):
    if run['status'] in ('terminated', 'completed'):
        raise Conflict('Run has ended')
    if not all(isinstance(v, str) and v for v in (event_id, name)) or not isinstance(payload, dict) or key is not None and not isinstance(key, str):
        raise Invalid('Event needs nonempty id/name, object payload and optional string key')
    old = next((x for x in run['events'] if x['id'] == event_id), None)
    if old:
        if (old['name'], old['payload'], old.get('key'), old.get('task_id')) != (name, payload, key, task_id):
            raise Conflict('Event id already used for different data')
        return old
    row = {'id': event_id, 'name': name, 'key': key, 'payload': copy.deepcopy(payload), 'at': time.time(), **({'task_id': task_id} if task_id else {})}
    run['events'].append(row)
    Store.log(run, 'event', 'External event received: ' + name)
    return row
