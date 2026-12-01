"""One public request API for local named Agents and NAS group members."""
from loop_anything.interfaces.agent_tasks import object_schema
from loop_anything.runtime.communication import service, clean, request_summary
from loop_anything.runtime.model import Invalid

T, O, B = {'type': 'string'}, {'type': 'object'}, {'type': 'boolean'}


CHAT_CONTEXT=object_schema({'platform':{'type':'string','enum':['feishu','lark']},'entry_project':T,'session_key':T,'chat_type':{'type':'string','enum':['p2p','group']},'chat_id':T,'thread_id':T,'thread_root':{'type':'string','description':'Actual root message ID from the entrance event; never substitute a thread ID. If absent, the original session is passed to cc-connect; no history lookup or credential preflight.'}},['platform','entry_project','session_key'])
CALLER=object_schema({'implementation':O,
    'native_session':object_schema({'provider':{'type':'string','enum':['codex','claude','custom']},'id':T,'cwd':T},['provider','id']),
    'process_id':{'type':'integer','minimum':2}})

def definitions():
    common = {'request_id': T}
    rows = [
        ('start_collaboration', 'Start a standalone collaboration Run with a named coordinator or adopt the caller’s current session. The returned Run and Task IDs can be reused for follow-up assistance.', {'message':T,'title':T,'created_by':T,'agent_id':T,'caller':{**CALLER,'description':'Adopt the current Agent process PID, implementation and exact resumable native session. Waiting resumes this session after the original process exits.'},'group_id':T,'context_id':T,'chat_context':CHAT_CONTEXT,'notification_route':T}, ['message'], False),
        ('communication_workspace', 'Read configuration, request history and transport diagnostics in the trusted platform. registered_agents=true returns only this machine known Agent registrations across platforms, including disabled Agents, owning database, task description, executable/cwd and joined teams; no network calls, request history or full command arguments. Unreadable platforms are reported, not treated as empty. discover=true lists groups in configured shared spaces without joining or exposing Agents. group_id returns transferable join instructions without CLI commands or credentials. No extra edit unlock or request token is required.', {'discover':B,'group_id':T,'registered_agents':B}, [], True),
        ('communication_status', 'List discoverable local Agents, joined groups and host identity. With run_id, discovery uses the Run’s group. instance_id and agent_id identify the target.', {'group_id': T, 'run_id': T}, [], True),
        ('communication_config', 'Configure this machine’s named Agents, teams, bindings and identity. Before registering an Agent, check communication_workspace(registered_agents=true) for reusable profiles.', {'operation': {**T,'enum':['team','space','group','leave','group_notifications','probe','identity','agent','context','bind_loop']},
          'link':{**T,'description':'NAS root or Feishu Base URL for team. Enabled Base takes precedence for new unbound work.'}, 'lark_cli':T, 'identity':{'type':'string','enum':['user','bot']}, 'task_confirmed':{**B,'description':'Set only after the user confirms the exact main task and target groups for exposure or task changes.'},
          'regenerate':{**B,'description':'identity only: resolve a detected copied identity. Copied Runs and requests become inspect-only.'}, 'revision': {'type':'integer'}, 'name': T, 'description':T, 'space_id':T, 'relative_path':{**T,'description':'Group path within the mounted space. Join by discovered group_id; create=true creates a group.'}, 'agent_id':{**T,'description':'Existing local registration to edit; omit to create.'},
          'agent':{**O,'description':'Named Agent profile: name, main task description, implementation, local visibility, groups and optional notification_bot {project,platform}.'}, 'path': T, 'create': B, 'group_id': T, 'context_id': T, 'loop_key': T, 'run_id': T,'notification_route':T,'notification_level':{'type':'string','enum':['attention','key','detailed']},'binding_id':{**T,'description':'Current group notification binding of this machine (empty on first creation).'},'enabled':B}, ['operation'], False),
        ('request_assistance', 'Ask a local named Agent or a member of a selected group for help. Requests from a dispatched task use its Run and task identity by default. Standalone requests can create or reuse a collaboration Run. Returns request.id immediately. Pending or offered requests are still waiting for acceptance.', {'request_id':T, 'location': {'type':'string','enum':['local','group']}, 'agent_id': T, 'instance_id':T, 'agent_name':{**T,'description':'Unambiguous directory name, or supply the directory agent_id and instance_id.'}, 'group_id': T, 'capability': T, 'context_id': T, 'collaboration_id':{**T,'description':'Reuse a standalone collaboration Run for this request.'}, 'chat_context': CHAT_CONTEXT, 'message': T, 'context': {**O,'description':'Caller-supplied JSON business context.'},
          'source': {**O,'description':'Run and Task identity {run_id,task_id}. Linking to a Run requires its current operation token. The managed client supplies both on its bound connection.'}, 'token': T, 'result_schema': O, 'session': {**O,'description':'New or resumed worker session, independent of the Agent ID.'},
          'wait_seconds': {'type':'number','description':'Acceptance deadline in seconds, default 300. The submission returns immediately.'},
          'notification_route': {**T,'description':'Override the group or Run notification outlet for this request.'}, 'notification_level': {'type':'string','enum':['attention','key','detailed']}}, ['message','location'], False),
        ('read_assistance', 'Read request status and results. Optional details and paged logs are fetched from the executor. logs_pending means the page is still in transit; native sessions retain their transcript.', dict(common, after={'type':'integer','minimum':0}, offset={'type':'integer','minimum':0}, max_chars={'type':'integer','minimum':1,'maximum':16000}, include_logs={**B,'description':'Page with after=log_cursor and offset=log_offset while log_more is true.'}, include_details=B), ['request_id'], True),
        ('control_assistance', 'Control an existing assistance request. Cancellation is for withdrawn work. Pending requests may still be accepted.',
         dict(common, action={'type':'string','enum':['cancel','input','followup','confirm_stopped','retry_notification']},
              reason={**T,'description':'Optional cancellation reason.'},
              message={**T,'description':'Required for input to a running interactive request and for followup on an ended request.'},
              resume={**B,'description':'followup resumes the recorded session by default. Set false for a new session.'},
              confirmed_stopped={**B,'description':'confirm_stopped requires true after verifying that the unknown execution stopped.'},
              notification_id={**T,'description':'retry_notification requires the ID of a failed or unconfigured notification.'}),
         ['request_id','action'], False),
        ('wait_assistance', 'Defer this platform-managed Agent task until its assistance requests end or the deadline expires. Requires a captured or manually registered session and an exact resume command. After acceptance call finish; remote nodes also complete their execution request. The platform resumes the SAME CLI session and Task with assistance results and fresh credentials, on the original executor. Missing/unavailable sessions never fall back to a new conversation.', {'run_id':T,'token':T,'task_id':T,'request_ids':{'type':'array','items':T},'seconds':{'type':'number'}}, ['run_id','task_id','request_ids'], False),
        ('communication_execute', 'Forward an execution operation using the request’s worker token. Supports progress, complete, native_session, read_context, local/group assistance, source_call and source_result. read_context grants no Run writes.', dict(common, token=T, tool=T, arguments=O), ['request_id','token','tool','arguments'], False),
    ]
    return [{'name': n, 'description': d, 'inputSchema': object_schema(p, required), 'annotations': {'readOnlyHint': ro}}
            for n, d, p, required, ro in rows]


def call(store, name, a):
    comm = service(store)
    if name == 'start_collaboration':
        from loop_anything.runtime.collaboration import start
        return start(comm,a)
    if name == 'communication_workspace':
        if a.get('registered_agents'):
            return comm.machine_identity.agent_registrations(comm.settings()['instance_id'])
        from loop_anything.runtime.communication_spaces import discover,join_instructions
        if a.get('group_id'):return join_instructions(comm,a['group_id'])
        import json
        with store.connection() as db:deliveries=[clean(json.loads(r[0])) for r in db.execute('SELECT document FROM communication_deliveries ORDER BY rowid DESC')]
        return {'self':comm.self_info(),'configuration':comm.settings(),'directory':comm.directory(),'requests':[request_summary(r) for r in comm.requests()],'notification_deliveries':deliveries, 'transport_error':getattr(comm,'transport_error',None),'identity_conflict':comm.identity_conflict,'identity_error':comm.identity_error,**({'shared_spaces':discover(comm)} if a.get('discover') else {})}
    if name == 'communication_status':
        if a.get('run_id'):
            a['group_id'] = comm.run_group(store.get(a['run_id']))
        result = comm.directory(a.get('group_id'))
        if a.get('run_id'):
            result['agents'] = [x for x in result['agents'] if x['location']=='local' or x.get('group_id')==a.get('group_id')]
            result['groups'] = [x for x in result['groups'] if x['id']==a.get('group_id')]
            result['loops'] = [x for x in result['loops'] if x['group_id']==a.get('group_id')]
        return result
    if name == 'communication_config':
        return comm.config(**a)
    if name == 'request_assistance':
        return comm.request(a)
    if name == 'read_assistance':
        return comm.read(a['request_id'], **{k:a[k] for k in ('after','include_logs','include_details','offset','max_chars') if k in a})
    if name == 'control_assistance':
        return comm.control(a['request_id'], a['action'], **{k:v for k,v in a.items() if k not in ('request_id','action','token')})
    if name == 'wait_assistance':
        return comm.wait_assistance(**a)
    if name == 'communication_execute':
        return comm.worker_call(a['request_id'], a['token'], a['tool'], a['arguments'])
    raise Invalid('Unknown communication tool')
