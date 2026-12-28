"""Call an installed Loop using ordinary Runs and the existing report/wait lifecycle."""
import json
from loop_anything.packaging.packages import resolve_key
from loop_anything.runtime.model import Invalid,digest
from loop_anything.runtime.store import Store,uid
from loop_anything.runtime.timeline_model import expand


def header(db, ident):
    row=db.execute('SELECT document FROM runs WHERE id=?',(ident,)).fetchone()
    if row is None:raise Invalid('Called Run is missing: '+ident)
    return json.loads(row[0])


def seed_child(child, config):
    if child['tasks']:
        return
    from loop_anything.runtime.timeline_plan import add_task
    if 'seed' not in config:
        raise Invalid('子 Loop 没有入口任务，请在父 Loop 的调用节点用 loop.seed 指定第一步。')
    try:
        add_task(child, config['seed'], {'entry': True})
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise Invalid('无效的子 Loop 启动任务 loop.seed：' + str(exc)) from exc


def advance(runtime, run_id):
    store=runtime.store
    # One transaction links the new Run and its caller, including across crashes/concurrent ticks.
    with store.connection() as db:
        if not db.execute("SELECT 1 FROM timeline_parts WHERE run_id=? AND section='attempts' AND json_extract(document,'$.implementation.kind')='loop' AND json_extract(document,'$.status')='waiting' LIMIT 1",(run_id,)).fetchone():return
        db.execute('BEGIN IMMEDIATE')
        with store.edit(run_id,_db=db) as run:
            from loop_anything.runtime.timeline_runtime import end_condition
            if run['status']!='running' or end_condition(run)[0]:return
            for attempt in run['executions']:
                if attempt['implementation']['kind']!='loop' or attempt['status']!='waiting' or attempt.get('observation_error'):
                    continue
                task=run['tasks'][attempt['task_id']]
                if task.get('execution_id')!=attempt['id']:continue
                if end_condition(run)[0]:break
                config=attempt['implementation']['loop']
                try:
                    # Expand once per attempt; later settings edits cannot change an in-flight call.
                    if not attempt.get('child_run_id'):
                        values=expand(config.get('inputs',{'$':'inputs'}),{'inputs':attempt['inputs'],
                            'parameters':attempt['parameters'],'settings':run['settings']})
                        if not isinstance(values,dict):raise Invalid('Called Loop inputs must resolve to an object')
                    binding=task.get('child_call')
                    reuse=bool(binding and (attempt.get('child_run_id') or (binding.get('configured_key',binding['key'])==config['key'] and binding['inputs']==digest(values))))
                    if reuse:
                        from loop_anything.runtime.timelines import current_run_id
                        child_id=current_run_id(db,header(db,binding['run_id']))
                        if not db.execute("SELECT 1 FROM timeline_parts WHERE run_id=? AND section='tasks' LIMIT 1",(child_id,)).fetchone():
                            child=store._load(db,child_id)
                            seed_child(child,config)
                            store._save(db,child)
                        else:
                            child=header(db,child_id)
                    else:
                        if run.get('superseded_by'):continue
                        resolved=resolve_key(db,config['key'])
                        resolved_key=resolved['key']
                        resolved_alias=resolved.get('alias')
                        ancestor=run
                        while True:
                            if ancestor['loop_key']==resolved_key:
                                raise Invalid('Recursive Loop calls are not supported; use Tasks/plans for iteration')
                            parent=ancestor.get('parent_call')
                            if not parent:break
                            ancestor=header(db,parent['run_id'])
                        db.execute('SAVEPOINT create_child')
                        try:
                            child=store.create(config['key'],run['title']+' / '+task['id'],values,
                                authorization=run['settings'].get('constraints',''),acquire=False,_db=db,created_by=run.get('created_by',''),
                                notification_command=run['settings'].get('notification_command'),
                                notification_route=run['settings'].get('notification_route'),
                                agent_executor=(run.get('run_overlay') or {}).get('agent_executor'),
                                draft_only=True if run.get('draft_only') else None)
                            seed_child(child,config)
                            child['parent_call']={'run_id':run_id,'task_id':task['id'],'execution_id':attempt['id']}
                            if run.get('notification_conversation_id'):child['notification_conversation_id']=run['notification_conversation_id']
                            Store.log(child,'called_by','Run created by a Loop node',detail=child['parent_call'])
                            store._save(db,child)
                            db.execute('RELEASE create_child')
                        except Exception:
                            db.execute('ROLLBACK TO create_child')
                            db.execute('RELEASE create_child')
                            raise
                        task['child_call']={'run_id':child['id'],'key':child['loop_key'],'configured_key':config['key'],
                            **({'resolved_from_alias':resolved_alias} if resolved_alias else {}),'inputs':digest(values)}
                        Store.log(run,'loop_called','Created called Run',attempt['id'],
                            {'run_id':child['id'],'key':child['loop_key'],**({'resolved_from_alias':resolved_alias} if resolved_alias else {})})
                    attempt['child_run_id']=child['id'];attempt['child_status']=child['status']
                    if not attempt.get('external_id'):
                        runtime.report_in_run(run,attempt,{'event':'submitted','report_id':'loop:'+child['id']+':submitted',
                            'external_id':child['id']},'engine')
                    if attempt['status']!='waiting':continue
                    if child['status']=='completed':
                        child=store._load(db,child['id'])
                        attempt['child_revision']=child['revision']
                        context={'records':{key:versions[-1]['value'] for key,versions in child['records'].items() if versions},
                                 'settings':child['settings'],'inputs':child['inputs'],'run_id':child['id']}
                        result=expand(config.get('result',{'outputs':{}}),context)
                        runtime.report_in_run(run,attempt,{'event':'completed','report_id':'loop:'+child['id']+':completed',
                            'envelope':result,'detail':{'child_run_id':child['id'],'child_revision':child['revision']}},'engine')
                    elif child['status']=='terminated':
                        runtime.report_in_run(run,attempt,{'event':'failed','report_id':'loop:'+child['id']+':terminated',
                            'detail':{'message':'Called Run was terminated','child_run_id':child['id']}},'engine')
                except (KeyError,IndexError,TypeError,ValueError) as exc:
                    runtime.report_in_run(run,attempt,{'event':'process_error','report_id':uid('loop-error'),
                        'detail':{'message':str(exc),'child_run_id':attempt.get('child_run_id')}},'engine')
        db.commit()
