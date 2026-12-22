"""Conversation provenance and explicitly mapped Agent notification identities."""
import copy
import json
import time
from contextlib import nullcontext
from loop_anything.runtime.model import Invalid, Conflict, digest
from loop_anything.runtime.store import uid


def infer_chat_type(source):
    """Classify a Feishu/Lark session as 'p2p' or 'group' without external API calls."""
    if isinstance(source, dict):
        explicit = source.get('chat_type', '')
        if explicit in ('p2p', 'group'):
            return explicit
        if source.get('thread_root') or source.get('thread_id'):
            return 'group'
        session_key = str(source.get('session_key') or '')
        chat_id = str(source.get('chat_id') or '')
    else:
        session_key = str(source or '')
        chat_id = ''
    parts = [p.strip() for p in session_key.split(':') if p.strip()]
    tail = parts[1:] if len(parts) > 1 and parts[0] in ('feishu', 'lark') else parts
    if any(seg in ('p2p', 'dm', 'private') for seg in tail):
        return 'p2p'
    if any(seg in ('root', 'thread', 'group') for seg in tail):
        return 'group'
    if any(seg.startswith(('oc_', 'om_', 'omt_')) for seg in tail):
        return 'group'
    if chat_id.startswith('oc_'):
        return 'group'
    return 'p2p'


def entry_sender(comm,context):
    """Resolve the configured bridge independently of the chat destination."""
    from loop_anything.runtime.cc_connect import sender as bridge_sender
    return bridge_sender({'project':context['entry_project'],'platform':context['platform']},context['session_key'])


def _save_owner_chat_binding(db, binding_id, conversation, owner=''):
    has_work = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_objects'").fetchone()
    if not has_work:
        return None
    row = db.execute("SELECT document FROM work_objects WHERE kind='owner_chat_binding' AND id=?", (binding_id,)).fetchone()
    prior = json.loads(row[0]) if row else {}
    clean_owner = str(owner or '').strip()
    effective_owner = clean_owner or str(prior.get('owner') or '').strip()
    owners = list(dict.fromkeys(x for x in [*(prior.get('owners') or []), effective_owner, clean_owner] if isinstance(x, str) and x.strip()))
    chat_type = infer_chat_type(conversation)
    record = {
        'id': binding_id,
        'binding_id': binding_id,
        'route': f'conversation:{binding_id}',
        'owner': effective_owner,
        'owners': owners,
        'project': conversation['entry_project'],
        'platform': conversation['platform'],
        'session_key': conversation['session_key'],
        'chat_id': conversation.get('chat_id', ''),
        'thread_root': conversation.get('thread_root'),
        'thread_id': conversation.get('thread_id'),
        'chat_type': chat_type,
        'updated_at': time.time(),
    }
    db.execute(
        'INSERT INTO work_objects VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET document=excluded.document',
        ('owner_chat_binding', binding_id, json.dumps(record, ensure_ascii=False)),
    )
    return record


def from_source(comm, source, *, owner='', _db=None):
    """Persist bridge metadata and a local adapter, without probing the channel."""
    if not isinstance(source,dict) or set(source)-{'platform','entry_project','session_key','chat_type','chat_id','thread_id','thread_root'}:
        raise Invalid('Chat context accepts platform, entry_project, session_key and optional chat_type, chat_id, thread_id, thread_root')
    if source.get('platform') not in ('feishu','lark') or not all(isinstance(source.get(k),str) and source[k] for k in ('entry_project','session_key')):
        raise Invalid('Chat context requires platform, entry project and session key')
    parts=source['session_key'].split(':',3)
    root=parts[3] if len(parts)==4 and parts[2]=='root' else None
    thread=parts[3] if len(parts)==4 and parts[2]=='thread' else None
    context=dict(source,chat_id=source.get('chat_id') or (parts[1] if len(parts)>1 else ''),
                 chat_type=source.get('chat_type','unknown'),thread_root=root or source.get('thread_root'))
    if thread and context['thread_root']==thread:context['thread_root']=None
    if thread:context.setdefault('thread_id',thread)
    if context['chat_type'] not in ('p2p','group','unknown'):raise Invalid('Invalid chat type')
    instance_id = comm.settings(_db)['instance_id'] if _db is not None else comm.settings()['instance_id']
    sender=entry_sender(comm,context)
    binding={'id':'conversation-'+digest([instance_id,source,sender])[:40],
             'group_id':None,'enabled':True,'sender_instance':instance_id,
             'level':'key','conversation':context}
    clean_owner = str(owner or '').strip()
    if _db is None:
        with comm.store.connection() as rdb:
            existing_b = rdb.execute('SELECT 1 FROM communication_notification_bindings WHERE id=?', (binding['id'],)).fetchone()
            has_work = rdb.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_objects'").fetchone()
            existing_o = rdb.execute("SELECT document FROM work_objects WHERE kind='owner_chat_binding' AND id=?", (binding['id'],)).fetchone() if has_work else True
            if existing_b and existing_o:
                saved_owner = json.loads(existing_o[0]).get('owner', '') if isinstance(existing_o, tuple) or hasattr(existing_o, '__getitem__') else ''
                if not clean_owner or saved_owner == clean_owner:
                    return resolve(comm, binding['id'])
    with (nullcontext(_db) if _db is not None else comm.transaction()) as db:
        db.execute('INSERT OR IGNORE INTO communication_notification_bindings VALUES (?,?)',(binding['id'],json.dumps(dict(binding,sender=sender))))
        _save_owner_chat_binding(db, binding['id'], context, owner=owner)
    return resolve(comm, binding['id'], _db=_db)


def remember_owner_session(store, chat_context, owner='', *, _db=None):
    """Capture/reuse a Feishu/Lark conversation binding and remember owner session metadata."""
    if not chat_context:
        return None
    from loop_anything.runtime.communication import service
    comm = service(store)
    binding = from_source(comm, chat_context, owner=owner, _db=_db)
    with (nullcontext(_db) if _db is not None else store.connection()) as db:
        row = db.execute("SELECT document FROM work_objects WHERE kind='owner_chat_binding' AND id=?", (binding['id'],)).fetchone()
    if row:
        return json.loads(row[0])
    conv = binding['conversation']
    return {
        'id': binding['id'],
        'binding_id': binding['id'],
        'route': f"conversation:{binding['id']}",
        'owner': str(owner or '').strip(),
        'project': conv['entry_project'],
        'platform': conv['platform'],
        'session_key': conv['session_key'],
        'chat_type': infer_chat_type(conv),
        'thread_root': conv.get('thread_root'),
        'updated_at': time.time(),
    }


def resolve(comm, ident, include_sender=False, refresh_sender=False, *, _db=None):
    with (nullcontext(_db) if _db is not None else comm.store.connection()) as db:
        row=db.execute('SELECT document FROM communication_notification_bindings WHERE id=?',(ident,)).fetchone()
    binding=json.loads(row[0]) if row else {}
    instance_id = comm.settings(_db)['instance_id'] if _db is not None else comm.settings()['instance_id']
    if 'conversation' not in binding or binding.get('sender_instance')!=instance_id:
        raise Invalid('Unknown conversation on this platform')
    # Resolve an unselected transport after configuration is fixed; freeze it once chosen.
    if refresh_sender and binding.get('sender',{}).get('configuration_error'):
        sender=entry_sender(comm,binding['conversation'])
        if not sender.get('configuration_error'):
            binding['sender']=sender
            with (nullcontext(_db) if _db is not None else comm.transaction()) as db:
                db.execute("UPDATE communication_notification_bindings SET document=? WHERE id=? AND json_extract(document,'$.sender.configuration_error') IS NOT NULL",(json.dumps(binding),ident))
                binding=json.loads(db.execute('SELECT document FROM communication_notification_bindings WHERE id=?',(ident,)).fetchone()[0])
    return {k:copy.deepcopy(v) for k,v in binding.items() if include_sender or k!='sender'}


def bot_binding(comm,agent,group_id=None,freeze=False):
    bot=agent.get('notification_bot')
    if not bot:return None
    from loop_anything.runtime.cc_connect import sender as bridge_sender
    sender=bridge_sender(bot)
    if not sender or not sender.get('command'):return None
    sender=dict(sender,timeout=max(60,sender.get('timeout',30)))
    binding={'group_id':group_id,'enabled':True,'sender_instance':comm.settings()['instance_id'],
             'agent_id':agent['id'],'level':'key',
             **{k:sender.get(k,'') for k in ('channel','identity','label')}}
    binding['id']='bot-'+digest([binding,sender])[:40]
    if freeze:
        with comm.transaction() as db:
            db.execute('INSERT OR IGNORE INTO communication_notification_bindings VALUES (?,?)',(binding['id'],json.dumps(dict(binding,sender=sender))))
    return binding


def select(comm,request,state):
    entry=copy.deepcopy(request['notification_conversation'])
    # Refresh cached channel facts learned by the sending adapter.
    if entry.get('sender_instance')==comm.settings()['instance_id']:
        entry=resolve(comm,entry['id'],refresh_sender=True)
    context=entry['conversation']
    route={'policy':'conversation','reason':'entry_bot','sender_instance':entry['sender_instance'],
           'chat_id':context['chat_id'],'thread_root':context.get('thread_root'),'binding_id':entry['id']}
    if context['chat_type']!='p2p' and state in ('running','completed','failed'):
        gid=request.get('scope_group_id') or request.get('group_id')
        for agent in comm.directory(gid)['agents']:
            if agent['id']!=request.get('agent_id') or agent['instance_id']!=request.get('executor'):continue
            if agent['location']=='group' and agent.get('group_id')!=gid:continue
            if agent['location']=='local' and request.get('executor')!=comm.settings()['instance_id']:continue
            if not agent.get('online') or not agent.get('enabled'):continue
            binding=agent.get('notification_binding')
            if binding:
                if agent['location']=='local':binding=bot_binding(comm,comm.settings()['agents'][agent['id']],freeze=True)
                route.update(reason='agent_bot',sender_instance=binding['sender_instance'],binding_id=binding['id'])
                return copy.deepcopy(binding),route,entry
    return entry,route,None
