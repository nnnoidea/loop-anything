"""Named local notification outlets, unified conversation pool, and durable outbox."""
import copy
import json
import re
import time
from contextlib import nullcontext
from loop_anything.runtime.model import Invalid, Conflict, digest, check_schema
from loop_anything.runtime.store import Store, uid

RETRY_BACKOFF_SECONDS = (60, 300, 1800)
BIND_CHAT_HINT = '在飞书对机器人发一句「绑定」或「绑定 你的署名」，即可自动记住你的私聊出口'
_RESERVED_CHANNEL_IDS = frozenset({'workspace', 'default', 'user', 'external', 'cc_connect'})


class NotificationConfigurationError(Invalid):
    """Delivery must wait for an explicitly configured outlet."""


class NotificationNotSent(Invalid):
    """The adapter confirms no delivery: not attempted or explicitly rejected."""


def deliver_command(adapter, payload, runner):
    """Shared receipt contract for Timeline and standalone request notifications."""
    if adapter.get('configuration_error'):
        raise NotificationConfigurationError(adapter['configuration_error'])
    if not adapter.get('command'):
        raise NotificationConfigurationError('No notification transport configured')
    result=runner(adapter['command'],json.dumps(payload),adapter.get('timeout',30),adapter.get('cwd'))
    try:receipt=json.loads(result.stdout)
    except (ValueError,TypeError):receipt=None
    if isinstance(receipt,dict) and receipt.get('delivered') is False and receipt.get('not_sent') is True:
        raise NotificationNotSent(str(receipt.get('error') or 'Unavailable before sending'))
    if result.returncode:
        try:detail=json.loads(result.stdout).get('error')
        except (ValueError,AttributeError):detail=None
        raise Invalid('Notification transport failed: '+str(detail or result.stderr or result.returncode)[-1500:])
    receipt=json.loads(result.stdout)
    if not isinstance(receipt,dict) or receipt.get('delivered') is not True:
        raise Invalid('Transport did not confirm delivery')
    return receipt


def waiting_configuration(notice):
    return notice['status'] == 'waiting_configuration'


def validate_notice(value):
    allowed = {'message', 'route', 'reply', 'format', 'lockscreen_text'}
    if not isinstance(value, dict) or set(value) - allowed or not isinstance(value.get('message'), str) or not value['message'].strip():
        raise Invalid('Notification needs message and optional route/reply')
    if not isinstance(value.get('route', 'default'), str) or not value.get('route', 'default'):
        raise Invalid('Notification route must be nonempty')
    if 'format' in value and value['format'] not in ('standard', 'lockscreen'):
        raise Invalid('Notification format must be standard or lockscreen')
    if 'lockscreen_text' in value and type(value['lockscreen_text']) is not bool:
        raise Invalid('lockscreen_text must be a boolean')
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
    for key, value in channels.items():
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', key) or key in ('workspace', 'default', 'user', 'external'):
            raise Invalid('Use a non-reserved channel ID')
        if not isinstance(value, dict) or set(value) - {'label', 'channel', 'identity', 'destination', 'command', 'cwd', 'timeout', 'cc_connect', 'is_group'}:
            raise Invalid('Channel supports label/channel/identity/destination, command/cwd/timeout or cc_connect={project,platform}')
        for field in ('label', 'channel', 'identity', 'destination'):
            if not isinstance(value.get(field, ''), str):raise Invalid('Channel metadata must be text')
        if 'is_group' in value and type(value['is_group']) is not bool:
            raise Invalid('Channel is_group must be a boolean')
        if 'cc_connect' in value:
            if any(k in value for k in ('command','cwd','identity','channel','timeout')):raise Invalid('cc_connect selects the Bot; omit command/cwd/identity/channel/timeout')
            from loop_anything.runtime.cc_connect import validate_bot
            validate_bot(value['cc_connect'])
        else:validate_implementation(dict(value, kind='command'))


def resolve_outlet(config):
    if 'cc_connect' not in config:return copy.deepcopy(config)
    from loop_anything.runtime.cc_connect import sender
    result=sender(config['cc_connect'],config.get('destination',''))
    if config.get('label'):result['label']=config['label']
    return result


def _canonical_conversation_route(route):
    if not isinstance(route, str):
        return None
    clean = route.strip()
    if clean.startswith('conversation:'):
        bid = clean.split(':', 1)[1].strip()
        return (f'conversation:{bid}', bid) if bid else (None, None)
    if clean.startswith('conversation-'):
        return (f'conversation:{clean}', clean)
    return (None, None)


def _read_channels_doc(store, _db=None):
    if _db is not None:
        row = _db.execute("SELECT value FROM platform_settings WHERE key='notification_channels'").fetchone()
        return json.loads(row[0]) if row else {'revision': 0, 'channels': {}}
    return store.notification_channels()


def _read_outlet_meta_map(store, _db=None):
    with (nullcontext(_db) if _db is not None else store.connection()) as db:
        has_work = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_objects'").fetchone()
        if not has_work:
            return {}
        out = {}
        for r in db.execute("SELECT id, document FROM work_objects WHERE kind='outlet_meta'"):
            try:
                doc = json.loads(r[1])
            except (ValueError, TypeError):
                continue
            if isinstance(doc, dict):
                out[r[0]] = doc
        return out


def _read_owner_bindings(store, _db=None):
    with (nullcontext(_db) if _db is not None else store.connection()) as db:
        has_work = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_objects'").fetchone()
        rows = [json.loads(r[0]) for r in db.execute("SELECT document FROM work_objects WHERE kind='owner_chat_binding'")] if has_work else []
        has_comm = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='communication_notification_bindings'").fetchone()
        if has_comm:
            seen = {r.get('binding_id') for r in rows}
            from loop_anything.runtime.communication_conversations import infer_chat_type
            for r in db.execute("SELECT id, document FROM communication_notification_bindings WHERE id LIKE 'conversation-%'"):
                if r[0] in seen:
                    continue
                doc = json.loads(r[1])
                conv = doc.get('conversation')
                if not isinstance(conv, dict) or not conv.get('session_key'):
                    continue
                rows.append({
                    'id': r[0],
                    'binding_id': r[0],
                    'route': f"conversation:{r[0]}",
                    'owner': '',
                    'owners': [],
                    'project': conv.get('entry_project', ''),
                    'platform': conv.get('platform', 'feishu'),
                    'session_key': conv.get('session_key', ''),
                    'chat_type': infer_chat_type(conv),
                    'thread_root': conv.get('thread_root'),
                    'updated_at': 0.0,
                })
    rows.sort(key=lambda item: (float(item.get('updated_at') or 0.0), item.get('binding_id', '')), reverse=True)
    return rows


def _channel_is_group(cid, cfg):
    if type(cfg.get('is_group')) is bool:
        return cfg['is_group']
    from loop_anything.runtime.communication_conversations import infer_chat_type
    dest = str(cfg.get('destination') or '').strip()
    if dest and infer_chat_type({'session_key': dest}) == 'group':
        return True
    label = f"{cid} {cfg.get('label') or ''}"
    return any(tok in label for tok in ('群', '团队', 'group', 'Group', '话题', 'topic'))


def _conversation_label(owner, project, chat_type):
    proj_bit = f' ({project})' if project else ''
    if chat_type == 'group':
        return f'💬 飞书原话题{proj_bit}'
    if owner:
        return f'👤 {owner} 飞书私聊{proj_bit}'
    return f'👤 飞书私聊{proj_bit}'


def available_outlets(store, *, _db=None):
    """Unified outlet pool combining named channels and captured Feishu/Lark conversations."""
    from loop_anything.runtime import cc_connect
    from loop_anything.runtime.communication_conversations import infer_chat_type
    ch_doc = _read_channels_doc(store, _db=_db)
    channels_map = ch_doc.get('channels', {})
    meta_map = _read_outlet_meta_map(store, _db=_db)
    cc = cc_connect.read()
    channels_list = []
    outlets = []
    owner_candidates = []
    for cid, cfg in sorted(channels_map.items()):
        meta = meta_map.get(cid) or {}
        label = cfg.get('label') or cid
        adapter_kind = 'cc_connect' if 'cc_connect' in cfg else 'command'
        is_group = meta['is_group'] if type(meta.get('is_group')) is bool else _channel_is_group(cid, cfg)
        dest = str(cfg.get('destination') or '')
        owner_val = str(meta.get('owner') or '').strip()
        cc_bot = cfg.get('cc_connect') if isinstance(cfg.get('cc_connect'), dict) else {}
        project_val = str(cc_bot.get('project') or cfg.get('identity') or '').strip()
        platform_val = str(cc_bot.get('platform') or '').strip()
        updated_at = float(meta.get('updated_at') or meta.get('created_at') or 0.0)
        channels_list.append({
            'id': cid,
            'label': label,
            'kind': adapter_kind,
            'is_group': is_group,
            'destination': dest,
            'owner': owner_val,
            'project': project_val,
        })
        if adapter_kind == 'cc_connect' and not dest.strip():
            continue
        outlet_entry = {
            'id': cid,
            'kind': 'channel',
            'adapter_kind': adapter_kind,
            'label': label,
            'is_group': is_group,
            'destination': dest,
            'owner': owner_val,
            'project': project_val,
        }
        if platform_val:
            outlet_entry['platform'] = platform_val
        if updated_at:
            outlet_entry['updated_at'] = updated_at
        outlets.append(outlet_entry)
        if owner_val and not is_group:
            owner_candidates.append((updated_at, 1, owner_val, {
                'route': cid,
                'preset': 'core',
                'label': label,
                'project': project_val,
                'updated_at': updated_at,
            }))

    bindings = _read_owner_bindings(store, _db=_db)
    for item in bindings:
        bid = item['binding_id']
        route_id = f'conversation:{bid}'
        chat_type = item.get('chat_type') if item.get('chat_type') in ('p2p', 'group') else infer_chat_type(item)
        is_group = chat_type == 'group'
        owner = str(item.get('owner') or '').strip()
        project = str(item.get('project') or '').strip()
        label = _conversation_label(owner, project, chat_type)
        up_at = float(item.get('updated_at') or 0.0)
        outlets.append({
            'id': route_id,
            'binding_id': bid,
            'kind': 'conversation',
            'label': label,
            'owner': owner,
            'chat_type': chat_type,
            'project': project,
            'platform': item.get('platform', 'feishu'),
            'destination': str(item.get('session_key') or ''),
            'is_group': is_group,
            'updated_at': up_at,
        })
        if not is_group:
            candidate_owners = list(dict.fromkeys(x for x in [owner, *(item.get('owners') or [])] if isinstance(x, str) and x.strip()))
            for ow in candidate_owners:
                owner_candidates.append((up_at, 0, ow, {
                    'route': route_id,
                    'preset': 'core',
                    'label': _conversation_label(ow, project, 'p2p'),
                    'project': project,
                    'updated_at': up_at,
                }))

    owner_candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
    owner_defaults = {}
    for _, _, ow, entry in owner_candidates:
        owner_defaults.setdefault(ow, entry)

    return {
        'revision': ch_doc.get('revision', 0),
        'outlets': outlets,
        'owner_defaults': owner_defaults,
        'channels': channels_list,
        'channel_configs': copy.deepcopy(channels_map),
        'cc_connect': {
            'configured': cc.get('configured', False),
            'bots': cc.get('bots', []),
            'error': cc.get('error'),
            'connection': cc.get('connection'),
            'revision': cc.get('revision', 0),
            'bind_hint': BIND_CHAT_HINT,
        },
    }


def upsert_named_outlet(store, body):
    """Create or update a named user/group outlet backed by this machine's shared cc-connect Bot."""
    from loop_anything.runtime import cc_connect
    if not isinstance(body, dict):
        raise Invalid('请求参数须为 JSON 对象')
    allowed = {'label', 'destination', 'bot', 'cc_connect', 'is_group', 'owner', 'channel_id', 'expected_workspace'}
    extra = set(body) - allowed
    if extra:
        raise Invalid('不支持的通知出口字段：' + ', '.join(sorted(extra)))

    label_clean = str(body.get('label') or '').strip()
    if not label_clean:
        raise Invalid('请填写出口显示名称')
    raw_dest = str(body.get('destination') or '').strip()
    if not raw_dest:
        raise Invalid('请填写飞书接收目标（如用户 open_id ou_xxx、群 chat_id oc_xxx 或 cc-connect session）')
    if 'is_group' in body and body['is_group'] is not None and type(body['is_group']) is not bool:
        raise Invalid('is_group 须为布尔值')
    owner_clean = str(body.get('owner') or '').strip().lstrip('@').strip()

    raw_bot = body.get('bot') if body.get('bot') is not None else body.get('cc_connect')
    has_explicit_bot = isinstance(raw_bot, dict) and bool(
        str(raw_bot.get('project') or '').strip() or str(raw_bot.get('platform') or '').strip()
    )
    if raw_bot is not None and not isinstance(raw_bot, dict):
        raise Invalid('请选择有效的共用飞书机器人（需包含 project 与 platform）')

    if has_explicit_bot:
        proj = str(raw_bot.get('project') or '').strip()
        plat = str(raw_bot.get('platform') or '').strip()
        if not proj or not plat:
            raise Invalid('请选择有效的共用飞书机器人（需同时包含 project 与 platform）')
        bot = {'project': proj, 'platform': plat}
        cc_connect.validate_bot(bot)
    else:
        cc_info = cc_connect.read()
        all_bots = cc_info.get('bots') or []
        selectable_feishu = [
            b for b in all_bots
            if b.get('selectable') and b.get('platform') in ('feishu', 'lark')
        ]
        if len(selectable_feishu) == 1:
            bot = {'project': selectable_feishu[0]['project'], 'platform': selectable_feishu[0]['platform']}
        elif len(selectable_feishu) > 1:
            raise Invalid('本机配置了多个飞书/Lark 机器人，请明确选择要使用的机器人')
        else:
            if not cc_info.get('configured'):
                raise Invalid('本机尚未接入 cc-connect 飞书机器人，请先在「设置 → 通知」中配置 cc-connect')
            if any(b.get('platform') in ('feishu', 'lark') and not b.get('selectable') for b in all_bots):
                raise Invalid('本机 cc-connect 存在同名同平台的多机器人歧义配置，请明确指定机器人或修正配置')
            if cc_info.get('error'):
                raise Invalid('无法读取本机 cc-connect 机器人配置：' + str(cc_info['error']))
            raise Invalid('本机 cc-connect 配置中未发现可用的飞书/Lark 机器人')

    if bot['platform'] in ('feishu', 'lark') and not raw_dest.startswith(('feishu:', 'lark:')):
        if raw_dest.startswith(('ou_', 'oc_')):
            norm_dest = f"{bot['platform']}:{raw_dest}"
        else:
            norm_dest = raw_dest
    else:
        norm_dest = raw_dest

    is_group = (
        bool(body.get('is_group'))
        or ':oc_' in norm_dest
        or norm_dest.startswith('oc_')
        or ':root:' in norm_dest
        or ':thread:' in norm_dest
    )

    raw_cid = str(body.get('channel_id') or '').strip()
    if raw_cid:
        if (
            not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', raw_cid)
            or raw_cid in _RESERVED_CHANNEL_IDS
            or raw_cid.startswith('conversation-')
        ):
            raise Invalid('通知出口标识 channel_id 仅允许字母、数字、下划线与连字符，且不可使用系统保留词')

    now_ts = time.time()
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        ch_row = db.execute("SELECT value FROM platform_settings WHERE key='notification_channels'").fetchone()
        cur_doc = json.loads(ch_row[0]) if ch_row else {'revision': 0, 'channels': {}}
        channels_map = copy.deepcopy(cur_doc.get('channels') or {})
        meta_map = _read_outlet_meta_map(store, _db=db)

        if raw_cid:
            cid = raw_cid
        else:
            reused_cid = None
            for ex_cid, ex_cfg in channels_map.items():
                ex_meta = meta_map.get(ex_cid) or {}
                ex_group = ex_meta['is_group'] if type(ex_meta.get('is_group')) is bool else _channel_is_group(ex_cid, ex_cfg)
                if (
                    ex_cfg.get('cc_connect') == bot
                    and ex_cfg.get('destination') == norm_dest
                    and ex_cfg.get('label') == label_clean
                    and str(ex_meta.get('owner') or '').strip() == owner_clean
                    and ex_group == is_group
                ):
                    reused_cid = ex_cid
                    break
            if reused_cid:
                cid = reused_cid
            else:
                slug_src = f'{owner_clean}-{label_clean}' if owner_clean else label_clean
                ascii_slug = re.sub(r'[^a-zA-Z0-9_-]+', '-', slug_src).strip('-_').lower()[:28]
                short_h = digest([bot['project'], bot['platform'], norm_dest, owner_clean, label_clean])[:8]
                kind_tag = 'grp' if is_group else 'dm'
                base_cid = f'outlet-{ascii_slug}-{short_h}' if ascii_slug else f'outlet-{kind_tag}-{short_h}'
                if base_cid in _RESERVED_CHANNEL_IDS or base_cid.startswith('conversation-'):
                    base_cid = f'outlet-{base_cid}'
                cid = base_cid
                suffix = 2
                while cid in channels_map:
                    cid = f'{base_cid}-{suffix}'
                    suffix += 1

        channels_map[cid] = {
            'label': label_clean,
            'destination': norm_dest,
            'cc_connect': {'project': bot['project'], 'platform': bot['platform']},
            'is_group': is_group,
        }
        validate_channels(channels_map)
        next_doc = {'revision': int(cur_doc.get('revision') or 0) + 1, 'channels': channels_map}
        db.execute(
            "INSERT INTO platform_settings VALUES ('notification_channels', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(next_doc, ensure_ascii=False),),
        )
        db.execute(
            'CREATE TABLE IF NOT EXISTS work_objects(kind TEXT NOT NULL,id TEXT NOT NULL,document TEXT NOT NULL,PRIMARY KEY(kind,id))'
        )
        prior_meta = meta_map.get(cid) or {}
        meta_doc = {
            'id': cid,
            'owner': owner_clean,
            'is_group': is_group,
            'created_at': float(prior_meta.get('created_at') or now_ts),
            'updated_at': now_ts,
        }
        db.execute(
            "INSERT INTO work_objects VALUES ('outlet_meta', ?, ?) ON CONFLICT(kind,id) DO UPDATE SET document=excluded.document",
            (cid, json.dumps(meta_doc, ensure_ascii=False)),
        )
        db.commit()

    pool = available_outlets(store)
    outlet_obj = next((o for o in pool['outlets'] if o['id'] == cid), {
        'id': cid,
        'kind': 'channel',
        'adapter_kind': 'cc_connect',
        'label': label_clean,
        'is_group': is_group,
        'destination': norm_dest,
        'owner': owner_clean,
        'project': bot['project'],
        'platform': bot['platform'],
    })
    return {
        'ok': True,
        'outlet_id': cid,
        'outlet': outlet_obj,
        'outlets': pool,
    }


def outlet_info(store, route, *, _db=None):
    """Non-throwing metadata lookup for a subscription route."""
    clean = str(route or '').strip()
    if not clean:
        return {'route': '', 'subscribed': False, 'label': '未绑定飞书告警', 'is_group': False, 'kind': 'none', 'exists': True}
    if clean == 'workspace':
        return {'route': 'workspace', 'subscribed': False, 'label': '平台站内通知', 'is_group': False, 'kind': 'workspace', 'exists': True}
    conv_route, bid = _canonical_conversation_route(clean)
    if conv_route:
        bindings = _read_owner_bindings(store, _db=_db)
        found = next((b for b in bindings if b.get('binding_id') == bid), None)
        if found:
            from loop_anything.runtime.communication_conversations import infer_chat_type
            chat_type = found.get('chat_type') if found.get('chat_type') in ('p2p', 'group') else infer_chat_type(found)
            owner = str(found.get('owner') or '').strip()
            project = str(found.get('project') or '').strip()
            return {
                'route': conv_route,
                'subscribed': True,
                'label': _conversation_label(owner, project, chat_type),
                'is_group': chat_type == 'group',
                'kind': 'conversation',
                'owner': owner,
                'chat_type': chat_type,
                'project': project,
                'exists': True,
            }
        return {'route': conv_route, 'subscribed': False, 'label': conv_route, 'is_group': False, 'kind': 'conversation', 'exists': False}
    channels_map = _read_channels_doc(store, _db=_db).get('channels', {})
    cfg = channels_map.get(clean)
    if cfg is None:
        return {'route': clean, 'subscribed': False, 'label': clean, 'is_group': False, 'kind': 'channel', 'exists': False}
    meta = (_read_outlet_meta_map(store, _db=_db).get(clean)) or {}
    is_group = meta['is_group'] if type(meta.get('is_group')) is bool else _channel_is_group(clean, cfg)
    owner_val = str(meta.get('owner') or '').strip()
    cc_bot = cfg.get('cc_connect') if isinstance(cfg.get('cc_connect'), dict) else {}
    proj_val = str(cc_bot.get('project') or cfg.get('identity') or '').strip()
    if 'cc_connect' in cfg and not str(cfg.get('destination') or '').strip():
        return {'route': clean, 'subscribed': False, 'label': cfg.get('label') or clean, 'is_group': is_group, 'kind': 'channel', 'owner': owner_val, 'project': proj_val, 'exists': False, 'empty_destination': True}
    return {
        'route': clean,
        'subscribed': True,
        'label': cfg.get('label') or clean,
        'is_group': is_group,
        'kind': 'channel',
        'owner': owner_val,
        'project': proj_val,
        'exists': True,
    }


def resolve_route_sender(store, route, *, _db=None):
    """Resolve 'workspace', 'conversation:<binding_id>' or a named channel into (route, sender, meta)."""
    clean = str(route or '').strip()
    if not clean:
        raise NotificationConfigurationError('Notification outlet is not configured')
    if clean == 'workspace':
        return 'workspace', {}, {'kind': 'workspace', 'label': '平台站内通知', 'is_group': False, 'conversation': None, 'binding_id': None}
    conv_route, bid = _canonical_conversation_route(clean)
    if conv_route:
        from loop_anything.runtime.communication import service
        from loop_anything.runtime.communication_conversations import resolve, entry_sender, infer_chat_type
        comm = service(store)
        try:
            binding = resolve(comm, bid, include_sender=True, refresh_sender=True, _db=_db)
        except Invalid as exc:
            raise NotificationConfigurationError('Notification conversation is not configured: ' + conv_route) from exc
        sender = copy.deepcopy(binding.get('sender') or {})
        if sender.get('configuration_error'):
            sender = entry_sender(comm, binding['conversation'])
        if sender.get('configuration_error'):
            raise NotificationConfigurationError(sender['configuration_error'])
        if not sender.get('command'):
            raise NotificationConfigurationError('No notification transport configured')
        info = outlet_info(store, conv_route, _db=_db)
        chat_type = info.get('chat_type') or infer_chat_type(binding['conversation'])
        label = info['label'] if info.get('exists') else _conversation_label('', binding['conversation'].get('entry_project', ''), chat_type)
        sender['label'] = label
        return conv_route, sender, {
            'kind': 'conversation',
            'label': label,
            'is_group': chat_type == 'group',
            'conversation': copy.deepcopy(binding['conversation']),
            'binding_id': bid,
        }
    channels_map = _read_channels_doc(store, _db=_db).get('channels', {})
    config = channels_map.get(clean)
    if config is None:
        raise NotificationConfigurationError('Notification outlet is not configured: ' + clean)
    if 'cc_connect' in config and not str(config.get('destination') or '').strip():
        raise NotificationNotSent('Notification outlet destination is empty: ' + clean)
    sender = resolve_outlet(config)
    if sender.get('configuration_error'):
        raise NotificationConfigurationError(sender['configuration_error'])
    if not sender.get('command'):
        raise NotificationConfigurationError('No notification transport configured')
    meta = (_read_outlet_meta_map(store, _db=_db).get(clean)) or {}
    is_group = meta['is_group'] if type(meta.get('is_group')) is bool else _channel_is_group(clean, config)
    label = config.get('label') or clean
    sender.setdefault('label', label)
    return clean, sender, {'kind': 'channel', 'label': label, 'is_group': is_group, 'conversation': None, 'binding_id': None}


def sender_for(store, run, route):
    requested = route
    settings = (run or {}).get('settings', {})
    route = settings.get('notification_route', 'user') if route == 'default' else route
    if route == 'workspace':
        return route, {}
    if route == 'user':
        command = settings.get('notification_command')
        sender = {'command': command} if command else {}
        if (run or {}).get('notification_conversation_id'):
            from loop_anything.runtime.communication import service
            from loop_anything.runtime.communication_conversations import resolve
            binding=resolve(service(store),run['notification_conversation_id'],include_sender=True)
            sender=copy.deepcopy(binding['sender'])
            if sender.get('configuration_error'):
                from loop_anything.runtime.communication_conversations import entry_sender
                sender=entry_sender(service(store),binding['conversation'])
            if sender.get('configuration_error'):raise NotificationConfigurationError(sender['configuration_error'])
        if not sender.get('command') and requested=='default':
            # New installations work out of the box inside the platform.
            return 'workspace', {}
        if not sender.get('command'):
            raise NotificationConfigurationError('No notification transport configured')
        return route, copy.deepcopy(sender)
    resolved_route, sender, meta = resolve_route_sender(store, route)
    if meta.get('conversation'):
        sender = dict(sender, _conversation=meta['conversation'], _conversation_id=meta['binding_id'])
    return resolved_route, sender


def normalize_topic_subscription(store, raw=None, *, owner='', chat_context=None, _db=None):
    """Normalize a topic's notification subscription with DM-first defaults and group stop_loss cap."""
    if raw is not None and not isinstance(raw, dict):
        raise Invalid('subscription must be an object')
    raw_dict = dict(raw) if isinstance(raw, dict) else {}
    clean_owner = str(owner or raw_dict.get('owner') or '').strip()

    if 'morning_digest' in raw_dict and type(raw_dict['morning_digest']) is not bool:
        raise Invalid('morning_digest must be a boolean')
    morning_digest = bool(raw_dict.get('morning_digest', True))

    if 'preset' in raw_dict and raw_dict['preset'] is not None and raw_dict['preset'] not in ('core', 'stop_loss'):
        raise Invalid("preset must be 'core' or 'stop_loss'")

    # Reject fake empty-destination cc_connect bindings; upgrade explicit non-empty session bindings cleanly.
    if raw_dict.get('route') == 'cc_connect':
        dest = str(raw_dict.get('destination') or '').strip()
        bot = raw_dict.get('cc_connect') if isinstance(raw_dict.get('cc_connect'), dict) else {}
        if not dest:
            raise Invalid('飞书会话 destination 不能为空；' + BIND_CHAT_HINT)
        if not bot.get('project') or not bot.get('platform'):
            raise Invalid('请选择有效的 cc-connect Bot')
        from loop_anything.runtime.communication_conversations import remember_owner_session
        converted = remember_owner_session(
            store,
            {'platform': bot['platform'], 'entry_project': bot['project'], 'session_key': dest},
            owner=clean_owner,
            _db=_db,
        )
        raw_dict = dict(raw_dict, route=converted['route'])
    elif 'destination' in raw_dict and str(raw_dict.get('destination') or '').strip() == '' and raw_dict.get('route') not in ('', None, 'workspace'):
        raise Invalid('通知出口 destination 不能为空；' + BIND_CHAT_HINT)

    remembered = None
    if chat_context:
        from loop_anything.runtime.communication_conversations import remember_owner_session
        remembered = remember_owner_session(store, chat_context, owner=clean_owner, _db=_db)

    has_explicit_route = 'route' in raw_dict and raw_dict['route'] is not None
    raw_route = str(raw_dict.get('route') or '').strip() if has_explicit_route else ''
    default_preset = 'core'

    if has_explicit_route and (raw_route or remembered is None):
        route = raw_route
        if route and route != 'workspace':
            info = outlet_info(store, route, _db=_db)
            if info.get('empty_destination'):
                raise Invalid('所选通知渠道未配置有效 destination；' + BIND_CHAT_HINT)
            if not info.get('exists'):
                raise Invalid('通知出口不存在或尚未捕获：' + route)
            route = info['route']
            if info.get('is_group'):
                default_preset = 'stop_loss'
    elif remembered is not None:
        route = remembered['route']
        default_preset = 'stop_loss' if remembered.get('chat_type') == 'group' else 'core'
    else:
        pool = available_outlets(store, _db=_db)
        owner_def = pool['owner_defaults'].get(clean_owner) if clean_owner else None
        if owner_def:
            route = owner_def['route']
            default_preset = 'core'
        else:
            route = ''
            default_preset = 'core'

    info = outlet_info(store, route, _db=_db)
    preset = raw_dict.get('preset')
    if preset is None:
        if any(k in raw_dict for k in ('on_milestone', 'on_complete')) and raw_dict.get('on_complete') is False:
            preset = 'stop_loss'
        else:
            preset = default_preset
    if info['is_group']:
        preset = 'stop_loss'

    return {
        'route': info['route'],
        'preset': preset,
        'morning_digest': morning_digest,
        'subscribed': info['subscribed'],
        'label': info['label'],
        'is_group': info['is_group'],
    }


def _linked_goal_group_routes(store, timeline_id):
    if not isinstance(timeline_id, str) or not timeline_id.strip():
        return []
    from loop_anything.runtime.work_goals import lineage
    routes = []
    with store.connection() as db:
        has_work = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_objects'").fetchone()
        if not has_work:
            return []
        linked = db.execute(
            """SELECT document FROM work_objects WHERE kind='goal'
               AND EXISTS (SELECT 1 FROM json_each(document,'$.timeline_ids') WHERE value=?)
               ORDER BY rowid""",
            (timeline_id,),
        ).fetchall()
        for row in linked:
            goal = json.loads(row[0])
            group = ''
            for level in lineage(db, goal):
                if level.get('group_route'):
                    group = str(level['group_route']).strip()
            if group and group != 'workspace' and group not in routes:
                routes.append(group)
    return routes


def _strip_control_commands(text):
    lines = []
    for raw in str(text or '').splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith('💬'):
            continue
        cleaned = re.sub(r'\s*\[ref:[^\]]+\]\s*', '', stripped).strip()
        if cleaned:
            lines.append(cleaned)
    return '\n'.join(lines)


def _ensure_owner_mention(text, owner):
    clean_owner = str(owner or '').strip().lstrip('@')
    if not clean_owner:
        return text
    lines = [ln for ln in str(text or '').splitlines() if ln.strip()]
    if not lines:
        return f'@{clean_owner}'
    if f'@{clean_owner}' not in lines[0]:
        lines[0] = f'{lines[0]} (@{clean_owner})'
    return '\n'.join(lines)


def _build_group_degradation_card(text, topic_meta, link):
    stripped = [ln for ln in _strip_control_commands(text).splitlines() if ln.strip()]
    owner = str(topic_meta.get('owner') or '').strip().lstrip('@')
    head = stripped[0] if stripped else f"🟠 [公共上游预警] {topic_meta.get('title') or '研究课题'}"
    if owner and f'@{owner}' not in head:
        head = f'{head} (@{owner})'
    body = next(
        (ln for ln in stripped[1:] if 'http://' not in ln and 'https://' not in ln),
        '下游提示：当前上游存在未解除退化或停摆，请暂缓拉取最新未验产物。',
    )
    link_line = next((ln for ln in stripped[1:] if 'http://' in ln or 'https://' in ln), '')
    if not link_line and link:
        link_line = f'直达诊断：{link}'
    out = [head, body]
    if link_line:
        out.append(link_line)
    return '\n'.join(out[:3])


def deliver_topic_notice(store, topic_meta, notice_spec, *, engine=None, base_url='', runner=None):
    """Unified public/private dual-routing topic notifier with receipt-safe retry/circuit-breaker."""
    from loop_anything.runtime import work
    from loop_anything.runtime.host_runtime import run_command

    if not isinstance(topic_meta, dict) or not isinstance(notice_spec, dict):
        raise Invalid('topic_meta and notice_spec must be objects')

    now = time.time()
    notice_id = str(notice_spec.get('id') or notice_spec.get('key') or uid('tnotice'))
    timeline_id = str(topic_meta.get('timeline_id') or '').strip()
    title = str(topic_meta.get('title') or timeline_id or '研究课题').strip()
    owner = str(topic_meta.get('owner') or '').strip()
    raw_sub = topic_meta.get('subscription') if isinstance(topic_meta.get('subscription'), dict) else {}
    own_route = str(raw_sub.get('route') or '').strip()
    own_info = outlet_info(store, own_route)
    own_route = own_info['route']
    own_preset = 'stop_loss' if own_info['is_group'] else (raw_sub.get('preset') if raw_sub.get('preset') in ('core', 'stop_loss') else 'core')

    raw_kind = str(notice_spec.get('kind') or notice_spec.get('event_type') or '').strip().lower()
    level = str(notice_spec.get('level') or notice_spec.get('severity') or '').strip().upper()
    blast = notice_spec.get('blast_radius', 0)
    blast_count = (
        int(blast.get('blocked_downstream_count') or 0)
        if isinstance(blast, dict)
        else (int(blast) if isinstance(blast, (int, float)) else 0)
    )

    is_champion = raw_kind in ('champion', 'new_champion')
    is_public_p0 = (
        raw_kind in ('public_degradation', 'cluster_jitter')
        or bool(notice_spec.get('is_public_upstream'))
        or (blast_count > 0 and (level == 'P0' or raw_kind in ('p0', 'p0_stop_loss', 'anomaly', 'stall', 'degraded', 'incident_summary', 'snapshot', '')))
    )
    is_test = raw_kind in ('test_digest', 'test') or bool(notice_spec.get('force'))
    is_personal_p1 = (
        not is_champion
        and not is_public_p0
        and not is_test
        and (
            raw_kind in ('pre_burn_gate', 'complete', 'completed', 'prepared_idle', 'p1')
            or level == 'P1'
        )
    )

    default_focus = (
        'champion' if is_champion
        else 'next-move' if raw_kind in ('pre_burn_gate', 'prepared_idle')
        else 'diagnosis' if (is_public_p0 or level == 'P0' or raw_kind in ('p0', 'p0_stop_loss', 'anomaly', 'stall', 'incident_summary', 'snapshot'))
        else ''
    )
    focus = str(notice_spec.get('focus') if 'focus' in notice_spec else default_focus).strip()
    link = work.topic_deep_link(store, timeline_id, focus=focus, engine=engine, request_base=base_url, shareable_only=True) if timeline_id else ''

    goal_groups = _linked_goal_group_routes(store, timeline_id)
    group_route = goal_groups[0] if goal_groups else ''
    primary_msg = str(notice_spec.get('message') or '').strip()
    if not primary_msg:
        raise Invalid('notice_spec.message must be nonempty')

    # Build target list: [(target_route, formatted_message, role)]
    targets = []
    if is_champion:
        if group_route:
            pub_msg = str(notice_spec.get('group_message') or primary_msg).strip()
            pub_msg = _ensure_owner_mention(_strip_control_commands(pub_msg), owner)
            targets.append((group_route, pub_msg, 'goal_group_champion'))
        elif own_route:
            msg = _ensure_owner_mention(_strip_control_commands(primary_msg), owner) if own_info['is_group'] else primary_msg
            targets.append((own_route, msg, 'owner_champion'))
    elif is_public_p0:
        if own_route and own_route != group_route:
            msg = _build_group_degradation_card(primary_msg, topic_meta, link) if own_info['is_group'] else primary_msg
            targets.append((own_route, msg, 'owner_p0'))
        if group_route:
            grp_msg = (
                _strip_control_commands(notice_spec['group_message'])
                if isinstance(notice_spec.get('group_message'), str) and notice_spec['group_message'].strip()
                else _build_group_degradation_card(primary_msg, topic_meta, link)
            )
            targets.append((group_route, grp_msg, 'goal_group_warning'))
        elif own_route and own_route == group_route:
            targets.append((own_route, _build_group_degradation_card(primary_msg, topic_meta, link), 'owner_group_warning'))
    elif is_personal_p1:
        if not own_route or own_preset == 'stop_loss' or own_info['is_group']:
            return {
                'id': notice_id,
                'key': notice_spec.get('key', notice_id),
                'status': 'skipped',
                'delivered': False,
                'retryable_not_sent': False,
                'notified_routes': [],
                'deliveries': [],
                'at': now,
            }
        targets.append((own_route, primary_msg, 'owner_p1'))
    else:
        if own_route:
            msg = _strip_control_commands(primary_msg) if (own_info['is_group'] and raw_kind == 'public_only') else primary_msg
            targets.append((own_route, msg, 'owner_p0'))

    if not targets:
        return {
            'id': notice_id,
            'key': notice_spec.get('key', notice_id),
            'status': 'skipped',
            'delivered': False,
            'retryable_not_sent': False,
            'notified_routes': [],
            'deliveries': [],
            'at': now,
        }

    attempt = int(notice_spec.get('attempt') or 0)
    exec_runner = runner or run_command
    deliveries = []
    notified_routes = []
    any_unknown = False
    any_retryable = False
    first_error = ''

    for idx, (target_route, msg_text, role) in enumerate(targets):
        item_id = notice_id if idx == 0 else f'{notice_id}:{role}'
        if target_route == 'workspace':
            deliveries.append({'route': 'workspace', 'role': role, 'status': 'sent', 'channel': 'workspace', 'message': msg_text})
            continue
        try:
            resolved_route, sender, meta = resolve_route_sender(store, target_route)
            has_url = ('http://' in msg_text or 'https://' in msg_text
                       or '/#work/' in msg_text or '/#run/' in msg_text)
            payload = {
                'id': item_id,
                'notification_id': item_id,
                'timeline_id': timeline_id,
                'companion_id': topic_meta.get('companion_id'),
                'run_id': topic_meta.get('run_id'),
                'title': title,
                'owner': owner,
                'message': msg_text,
                'route': resolved_route,
                'format': 'lockscreen',
                'lockscreen_text': True,
                'outlet': {k: sender[k] for k in ('channel', 'identity', 'destination') if k in sender},
                **({'conversation': meta['conversation']} if meta.get('conversation') else {}),
                **({'web_url': link} if link and not has_url else {}),
            }
            receipt = deliver_command(sender, payload, exec_runner)
            notified_routes.append(resolved_route)
            deliveries.append({'route': resolved_route, 'role': role, 'status': 'sent', 'receipt': receipt, 'message': msg_text})
        except (NotificationNotSent, NotificationConfigurationError) as exc:
            can_retry = attempt < len(RETRY_BACKOFF_SECONDS)
            any_retryable = any_retryable or can_retry
            if not first_error:
                first_error = str(exc)
            deliveries.append({
                'route': target_route,
                'role': role,
                'status': 'failed',
                'retryable_not_sent': can_retry,
                'waiting_configuration': isinstance(exc, NotificationConfigurationError),
                'error': str(exc)[:500],
                'message': msg_text,
            })
        except Exception as exc:
            any_unknown = True
            if not first_error:
                first_error = str(exc)
            deliveries.append({
                'route': target_route,
                'role': role,
                'status': 'delivery_unknown',
                'retryable_not_sent': False,
                'error': str(exc)[:500],
                'message': msg_text,
            })

    all_workspace = all(d['route'] == 'workspace' for d in deliveries)
    if notified_routes or all_workspace:
        overall_status = 'sent'
        delivered = True
        retryable = False
    elif any_unknown:
        overall_status = 'delivery_unknown'
        delivered = False
        retryable = False
    else:
        overall_status = 'failed'
        delivered = False
        retryable = any_retryable

    out = {
        'id': notice_id,
        'key': notice_spec.get('key', notice_id),
        'kind': raw_kind or 'notice',
        'route': targets[0][0],
        'message': targets[0][1],
        'status': overall_status,
        'delivered': delivered,
        'retryable_not_sent': retryable,
        'attempt': attempt + 1,
        'notified_routes': notified_routes,
        'deliveries': deliveries,
        'at': now,
    }
    if retryable and attempt < len(RETRY_BACKOFF_SECONDS):
        out['next_retry_at'] = now + RETRY_BACKOFF_SECONDS[attempt]
    if first_error and not delivered:
        out['error'] = first_error[:500]
    return out


def delivery_context(run, context):
    if not context or not any(k in context for k in ('notification_route', 'notification_command', 'conversation_id')):
        return run
    target = dict(run, settings=dict(run['settings']))
    target.pop('notification_conversation_id', None)
    target['settings'].pop('notification_command', None)
    target['settings']['notification_route'] = context.get('notification_route', 'user')
    if 'notification_command' in context:
        target['settings']['notification_command'] = context['notification_command']
    if context.get('conversation_id') and not any(k in context for k in ('notification_route', 'notification_command')):
        target['notification_conversation_id'] = context['conversation_id']
    return target


def enqueue(store, run, key, notice, task_id=None, execution_id=None, context=None):
    validate_notice(notice)
    if not isinstance(key, str) or not key:raise Invalid('Notification key is required')
    fingerprint = digest([notice, task_id, context]) if context else digest([notice, task_id])
    old = next((n for n in run['notifications'] if n['id'] == key), None)
    if old:
        if old.get('fingerprint') != fingerprint:raise Conflict('Notification key already used for different content')
        return old
    row = dict(id=key, tasks=task_id, execution=execution_id, message=notice['message'], requested_route=notice.get('route','default'),
               status='pending', attempt=0, at=time.time(), fingerprint=fingerprint)
    if notice.get('format') == 'lockscreen' or notice.get('lockscreen_text'):
        row['format'] = 'lockscreen'
        row['lockscreen_text'] = True
    if notice.get('reply'):row['reply'] = copy.deepcopy(notice['reply'])
    target = delivery_context(run, context)
    if context:row['context'] = copy.deepcopy(context)
    try:row['route'], row['sender'] = sender_for(store, target, row['requested_route'])
    except (NotificationConfigurationError, NotificationNotSent) as exc:
        route=target['settings'].get('notification_route','user') if row['requested_route']=='default' else row['requested_route']
        row.update(route=route, status='waiting_configuration', error=str(exc))
    if isinstance(row.get('sender'), dict) and row['sender'].get('_conversation'):
        row['conversation'] = row['sender'].pop('_conversation')
        row['conversation_id'] = row['sender'].pop('_conversation_id', None)
    elif target.get('notification_conversation_id') and row.get('route') == 'user':
        from loop_anything.runtime.communication import service
        from loop_anything.runtime.communication_conversations import resolve
        row['conversation_id'] = target['notification_conversation_id']
        row['conversation']=resolve(service(store),row['conversation_id'])['conversation']
    run['notifications'].append(row)
    Store.log(run, 'notification', 'Notification queued', execution_id, {'notification_id':key, 'task_id':task_id})
    return row


def receive_event(run, event_id, name, payload, key=None, task_id=None):
    if run['status'] in ('terminated', 'completed'):raise Conflict('Run has ended')
    if not all(isinstance(v,str) and v for v in (event_id,name)) or not isinstance(payload,dict) or key is not None and not isinstance(key,str):
        raise Invalid('Event needs nonempty id/name, object payload and optional string key')
    old = next((x for x in run['events'] if x['id']==event_id), None)
    if old:
        if (old['name'],old['payload'],old.get('key'),old.get('task_id')) != (name,payload,key,task_id):raise Conflict('Event id already used for different data')
        return old
    row={'id':event_id,'name':name,'key':key,'payload':copy.deepcopy(payload),'at':time.time(),**({'task_id':task_id} if task_id else {})}
    run['events'].append(row);Store.log(run,'event','External event received: '+name)
    return row
