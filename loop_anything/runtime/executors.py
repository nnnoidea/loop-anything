"""Service-owned remote process calls. Workflow decisions stay in Timeline."""
import copy
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
import time
import traceback
import threading
from types import SimpleNamespace
from loop_anything.runtime.model import Invalid, Conflict
from loop_anything.runtime.host_runtime import CommandNotStopped
from loop_anything.runtime.team_transport import core

FINAL={'completed','failed','unknown'}
MIN_RECEIVER_REVISION = 2
ACCEPTABLE_KINDS = {'agent', 'command', 'external'}


class RemotePending(Exception):
    """The durable call continues; release the Python worker, not its Task/session claim."""


class Executors:
    def __init__(self, store, engine=None):
        self.store,self.engine=store,engine
        with store.connection() as db:
            db.executescript('CREATE TABLE IF NOT EXISTS executors (id TEXT PRIMARY KEY, document TEXT NOT NULL);'
                'CREATE TABLE IF NOT EXISTS executor_calls (id TEXT PRIMARY KEY, document TEXT NOT NULL);'
                "CREATE INDEX IF NOT EXISTS executor_pending ON executor_calls(id) WHERE json_extract(document,'$.applied') IS NOT 1;"
                "CREATE INDEX IF NOT EXISTS executor_dispatch ON executor_calls(json_extract(document,'$.executor')) WHERE json_extract(document,'$.state') NOT IN ('completed','failed','unknown');")
        self.root=None
        self.waiting={};self.completing=set();self.lock=threading.RLock();self._synced_controls={}

    def list(self):
        with self.store.connection() as db:
            db.execute('BEGIN')
            rows = [json.loads(r[0]) for r in db.execute('SELECT document FROM executors')]
            active_counts = {
                r[0]: int(r[1])
                for r in db.execute(
                    "SELECT json_extract(document,'$.executor'), count(*) FROM executor_calls "
                    "WHERE json_extract(document,'$.state') NOT IN ('completed','failed','unknown') GROUP BY 1"
                )
                if r[0]
            }
        now = time.time()
        return [
            dict(
                row,
                online=now - (row.get('heartbeat') or 0) < 30,
                active=active_counts.get(row['id'], 0),
                upgrade_required=bool(row.get('upgrade_required', False)),
            )
            for row in rows
        ]

    def register(self, worker):
        ident=core.address(worker['id'])
        if not isinstance(worker.get('name'),str) or not worker.get('owner'):raise Invalid('Executor needs name and process owner')
        capacity=worker.get('capacity',1)
        if type(capacity) is not int or not 1<=capacity<=8:raise Invalid('Executor capacity must be 1–8')
        rev=worker.get('receiver_revision')
        if rev is None:
            rev=0
        elif type(rev) is not int or rev<0:
            raise Invalid('Executor receiver_revision must be a non-negative integer')
        accept_kinds=None
        if 'accept_kinds' in worker and worker['accept_kinds'] is not None:
            kinds=worker['accept_kinds']
            if not isinstance(kinds,list) or not kinds or any(not isinstance(k,str) or k not in ACCEPTABLE_KINDS for k in kinds):
                raise Invalid('Executor accept_kinds must be a nonempty list of agent, command or external')
            accept_kinds=list(dict.fromkeys(kinds))
        upgrade_required=rev<MIN_RECEIVER_REVISION
        value={k:worker.get(k) for k in ('id','name','owner','machine')}
        value.update(capacity=capacity,heartbeat=min(time.time(),worker.get('heartbeat',time.time())),
                     receiver_revision=rev,upgrade_required=upgrade_required)
        if accept_kinds is not None:
            value['accept_kinds']=accept_kinds
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT document FROM executors WHERE id=?',(ident,)).fetchone()
            if old and json.loads(old[0])==value:return {'registered':True,'executor_id':ident,'upgrade_required':upgrade_required}
            db.execute('INSERT OR REPLACE INTO executors VALUES (?,?)',(ident,json.dumps(value)));db.commit()
        return {'registered':True,'executor_id':ident,'upgrade_required':upgrade_required}

    def calls(self):
        with self.store.connection() as db:return [json.loads(r[0]) for r in db.execute('SELECT document FROM executor_calls')]

    def get(self, ident, db=None):
        if db is None:
            with self.store.connection() as conn:return self.get(ident,conn)
        row=db.execute('SELECT document FROM executor_calls WHERE id=?',(ident,)).fetchone()
        if not row:raise Invalid('Unknown executor call')
        return json.loads(row[0])

    def save(self, db, job):db.execute('INSERT OR REPLACE INTO executor_calls VALUES (?,?)',(job['id'],json.dumps(job,ensure_ascii=False)))

    def result(self, job):
        return job.get('result')

    def poll(self, worker):
        reg=self.register(worker)
        if reg.get('upgrade_required'):
            return {'jobs':[],'controls':{},'upgrade_required':True,'min_receiver_revision':MIN_RECEIVER_REVISION}
        with self.store.connection() as db:
            jobs=[json.loads(r[0]) for r in db.execute("SELECT document FROM executor_calls WHERE json_extract(document,'$.executor')=? AND json_extract(document,'$.state') NOT IN ('completed','failed','unknown')",(worker['id'],))]
        return {'jobs':[self.packet(j) for j in jobs],'controls':{j['id']:j.get('controls',[]) for j in jobs}}

    @staticmethod
    def packet(job):return {k:copy.deepcopy(job[k]) for k in ('id','executor','token','payload')}

    def report(self, ident, token, update):
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE');job=self.get(ident,db)
            if not secrets.compare_digest(token,job['token']):raise Conflict('Wrong execution receipt identity')
            if update.get('state') not in {'starting','running',*FINAL}:raise Invalid('Invalid execution state')
            if job['state'] in ('completed','failed'):return {'accepted':True,'terminal':True}
            if int(update.get('sequence',0))>job.get('sequence',-1):
                job.update({k:copy.deepcopy(update[k]) for k in ('state','sequence','result','error','session','events','control_cursor','execution_state','delivery_error') if k in update})
            job['seen_at']=time.time();self.save(db,job);db.commit()
        self.advance()
        return {'accepted':True,'terminal':job['state'] in FINAL}

    def control(self, ident, *, data=None, cols=None, rows=None, reason=None):
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE');job=self.get(ident,db)
            controls=job.setdefault('controls',[])
            if reason and any(c.get('reason')==reason for c in controls):return
            number=job.get('control_sequence',0)+1;job['control_sequence']=number
            controls[:]=[c for c in controls if c['id']>job.get('control_cursor',0)]
            controls.append({'id':number,'data':data,'cols':cols,'rows':rows,'reason':reason})
            self.save(db,job);db.commit()

    def pending(self):
        with self.store.connection() as db:
            return [json.loads(r[0]) for r in db.execute("SELECT document FROM executor_calls WHERE json_extract(document,'$.applied') IS NOT 1")]

    def applied(self, ident):
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE');job=self.get(ident,db);job['applied']=True
            if job['state'] not in ('completed','failed'):return
            # Complete answers are already in Timeline; retain process outcome and native identity.
            job['payload'].pop('prompt',None)
            job['payload'].pop('prompt_context',None)
            job['payload'].pop('resources',None)
            recorded=db.execute('SELECT document FROM execution_sessions WHERE id=?',(ident,)).fetchone()
            native=(job.get('session') or {}).get('native_session') or (json.loads(recorded[0]).get('native_session') if recorded else None)
            if native:
                job.pop('events',None)
                if job.get('result'):job['result'].update(stdout='',stderr='')
            self.save(db,job);db.commit()

    def confirm_stopped(self, ident):
        """Explicit operator confirmation releases an unknown process claim, without retrying work."""
        from loop_anything.interfaces.agent_tasks import recover_owner
        if not self.engine:raise Conflict('Execution service is not running')
        if ident in self.engine.terminals.live:raise Conflict('Wait for the active process connection to finish')
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE');job=self.get(ident,db)
            if job['state'] not in FINAL or job.get('applied'):raise Conflict('Only an unresolved execution receipt needs stop confirmation')
            meta=job['metadata']
            if meta.get('kind') in ('task','resume'):
                run=self.store._load(db,meta['run_id'],include_history=False,include_arrangements=False,include_business_state=False,include_records=False);attempt=self.engine.execution(run,meta['execution_id'])
                if attempt.get('worker_active')==ident:
                    owners=[o for o in run.get('agent_sessions',[]) if o.get('resume_session')==ident or not o.get('resume_session') and o.get('execution_id')==attempt['id']]
                    for owner in owners:recover_owner(self.store,run['id'],owner['token'],confirmed_stopped=True,_db=db)
                    with self.store.edit(run['id'],_db=db) as current:
                        self.engine.execution(current,attempt['id']).pop('worker_active',None)
                        from loop_anything.runtime.store import Store
                        Store.log(current,'stop_confirmed','Remote process explicitly confirmed stopped',attempt['id'])
            row=db.execute('SELECT document FROM execution_sessions WHERE id=?',(ident,)).fetchone()
            if row:
                doc=json.loads(row[0]);doc.update(state='released',stop_confirmed_at=time.time())
                db.execute('UPDATE execution_sessions SET document=? WHERE id=?',(json.dumps(doc),ident))
            if job['state']=='unknown':job.update(state='failed',error='Operator confirmed the old process stopped')
            job.update(applied=True,stop_confirmed_at=time.time())
            self.save(db,job);db.commit()
        if self.root:self.sync_job(Path(self.root)/'executors',job)
        return {'confirmed':True,'retried':False}

    def sync(self):
        if self.root:
            root=Path(self.root)/'executors'
            for path in root.glob('*/worker.json'):
                try:self.register(core.read_message(path))
                except Exception:traceback.print_exc()
            for job in self.pending():
                try:self.sync_job(root,job)
                except Exception:traceback.print_exc()
        self.advance()

    def advance(self):
        if not self.engine or self.engine.stopping.is_set():return
        with self.lock:
            for ident,session in list(self.waiting.items()):
                if ident in self.completing:continue
                job=self.get(ident)
                self.refresh(job,session)
                if job['state'] in FINAL and job['metadata'].get('kind') in ('task', 'resume'):
                    self.completing.add(ident);self.waiting.pop(ident,None)
                    self.engine.spawn(self.complete, job, session)

    def complete(self, job, session=None):
        requeue = False
        try:
            self.engine.resume_remote(job)
        except sqlite3.OperationalError as exc:
            from loop_anything.runtime import recovery, recovery_guardian
            if not recovery.sqlite_busy(exc):
                raise
            recovery_guardian.run_guarded(recovery_guardian.record, self.store.filename, 'sqlite_writer_busy')
            requeue = True
        finally:
            with self.lock:
                if requeue and self.engine and not self.engine.stopping.is_set():
                    self.waiting[job['id']] = session
                self.completing.discard(job['id'])

    def refresh(self, job, session):
        ident=job['id'];remote=job.get('session') or {}
        if session:
            cursor=session.doc.get('remote_cursor',0)
            if remote.get('pid') and session.process is None:
                session.process=SimpleNamespace(pid=remote['pid'],poll=lambda:None if self.get(ident)['state'] not in FINAL else (self.get(ident).get('result') or {}).get('returncode',1))
                if session.on_started:session.on_started()
            for event in job.get('events',[]):
                if event['id']>cursor:
                    session.append(event['stream'],event['text']);cursor=event['id']
            native=remote.get('native_session')
            if native and session.capture and not session.capture.found:
                session.capture.callback(native['provider'],native['id']);session.capture.found=True
            changed={k:v for k,v in remote.items() if k in ('state','pid','native_session','native_session_error','returncode','ended_at') and session.doc.get(k)!=v}
            if session.doc.get('remote_cursor')!=cursor:changed['remote_cursor']=cursor
            if changed:session.doc.update(changed);session.save()
        if job['state'] in FINAL:return
        if session and session.check:
            reason=session.check()
            if reason:self.control(ident,reason=reason)
        elif job['metadata'].get('kind')=='task':
            meta=job['metadata'];st=self.store.execution_status(meta['run_id'],meta['execution_id'])
            if st['status']=='terminated' or st['execution']['status'] in ('cancelled','stale'):
                self.control(ident,reason='revoked')

    def sync_job(self, root, job):
        folder=root/job['executor'];folder.mkdir(parents=True,exist_ok=True)
        files=core.Nas({'path':str(folder)})
        report=folder/'reports'/(job['id']+'.json')
        if report.exists():
            value=core.read_message(report)
            self.report(job['id'],value['token'],value['update'])
            job=self.get(job['id'])
        if job['state'] not in FINAL:
            with self.store.connection() as db:
                exec_row=db.execute('SELECT document FROM executors WHERE id=?',(job['executor'],)).fetchone()
            if exec_row and json.loads(exec_row[0]).get('upgrade_required'):
                return
            if not (folder/'inbox'/(job['id']+'.json')).exists():
                files.put('inbox/'+job['id']+'.json',self.packet(job),immutable=True)
            seq=job.get('control_sequence',0)
            if seq and self._synced_controls.get(job['id'])!=seq:
                files.put('controls/'+job['id']+'.json',job.get('controls',[]))
                self._synced_controls[job['id']]=seq
        else:
            files.put('acks/'+job['id']+'.json',{'accepted':True},immutable=True)
            files.delete('inbox/'+job['id']+'.json')
            self._synced_controls.pop(job['id'],None)

    def run(self, config, command, prompt, timeout, cwd, stop, session, ident, metadata):
        executor=core.address(config['executor'])
        persisted=False
        job=None
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE');row=db.execute('SELECT document FROM executor_calls WHERE id=?',(ident,)).fetchone()
            if not row:
                exec_row=db.execute('SELECT document FROM executors WHERE id=?',(executor,)).fetchone()
                if not exec_row:raise Invalid('Select an executor from executors(action=list) before dispatch')
                exec_doc=json.loads(exec_row[0])
                accept_kinds=exec_doc.get('accept_kinds')
                if accept_kinds and config.get('kind') not in accept_kinds:
                    raise Invalid(f"Executor {executor} only accepts {', '.join(accept_kinds)} tasks (got {config.get('kind')})")
                payload={'command':command,'prompt':prompt,'timeout':timeout,'cwd':cwd,
                    'terminal':session.doc['interactive'] if session else bool(config.get('terminal')),'agent_cli':config.get('agent_cli'),
                    'kind':config['kind'],'skill_root':str(__import__('loop_anything.paths',fromlist=['platform_skill_directory']).platform_skill_directory())}
                if self.root:payload['team_root']=str(self.root)
                if '_prompt_context' in config:
                    payload['prompt_context']=config['_prompt_context']
                    payload['prompt_template']=config.get('_prompt_template')
                    payload['prompt_indent']=config.get('_prompt_indent')
                    payload['prompt']=''  # Render once on the receiver, with its explicit platform paths.
                if session:
                    payload['native_session']=session.doc.get('native_session')
                    payload['native_id']=session.native_id
                    payload['native_history']=session.doc.get('native_history',False)
                from loop_anything.runtime.executor_resources import snapshot, platform_skill_bundle
                resources=snapshot(self.store,metadata,command=command,cwd=cwd,asset_manifest=config.get('asset_manifest',()))
                if resources is None and '_prompt_context' in config:
                    resources={'platform_skill':platform_skill_bundle()}
                if resources is not None:payload['resources']=resources
                job={'id':ident,'executor':executor,'token':secrets.token_urlsafe(32),'payload':payload,
                    'state':'queued','created_at':time.time(),'metadata':metadata}
                if len(json.dumps(job,ensure_ascii=False).encode())>core.MAX_BYTES:raise Invalid('Execution context exceeds 32 MiB; use artifact references')
                self.save(db,job);db.commit()
                persisted=True
            else:
                job=json.loads(row[0])
                if job['executor']!=executor or job['metadata']!=metadata:
                    raise Conflict('Execution ID already belongs to another task or executor')
                persisted=True
        deferred=False
        try:
            if session:
                session.doc['executor_id']=executor
                session.remote_control=lambda **kw:self.control(ident,**kw)
                with session.manager.lock:session.manager.live[session.doc['id']]=session
                session.save()
            with self.lock:
                job=self.get(ident);self.refresh(job,session)
                if job['state'] not in FINAL:
                    self.waiting[ident]=session;deferred=True
                    raise RemotePending(ident)
            if session:
                if job['state']=='completed':session.doc.update(state='exited',returncode=self.result(job)['returncode'])
                else:session.doc.update(state='interrupted' if job['state']=='unknown' else 'error',error=job.get('error'))
            if job['state']=='unknown':raise CommandNotStopped(job.get('error','Remote process state is unknown'))
            if job['state']=='failed':raise Invalid(job.get('error','Remote process failed'))
            result=self.result(job);return subprocess.CompletedProcess(command,result['returncode'],result.get('stdout',''),result.get('stderr',''))
        except sqlite3.OperationalError as exc:
            from loop_anything.runtime import recovery, recovery_guardian
            if persisted and recovery.sqlite_busy(exc) and job is not None and job.get('state') not in FINAL:
                recovery_guardian.run_guarded(recovery_guardian.record, self.store.filename, 'sqlite_writer_busy')
                with self.lock:
                    self.waiting[ident]=session
                deferred=True
                raise RemotePending(ident) from exc
            raise
        finally:
            if not deferred:
                with self.lock:self.waiting.pop(ident,None)
            if session and not deferred:
                with session.manager.lock:session.manager.live.pop(session.doc['id'],None)
                try:
                    if self.get(ident)['state'] in FINAL:
                        session.doc['ended_at']=time.time();session.finish_recording();session.save()
                except sqlite3.OperationalError as busy:
                    from loop_anything.runtime import recovery
                    if not (job is not None and job.get('state') == 'unknown' and recovery.sqlite_busy(busy)):
                        raise


def service(store):
    if not hasattr(store,'_executors'):store._executors=Executors(store)
    return store._executors


def run(engine, config, command, prompt, timeout=None, cwd=None, stop=None, session=None, ident=None, metadata=None):
    if not config.get('executor'):
        from loop_anything.runtime.host_runtime import run_command
        return run_command(command,prompt,timeout,cwd,stop,session)
    return service(engine.store).run(config,command,prompt,timeout,cwd,stop,session,ident or session.doc['id'],metadata or {})


def reattach_resume(engine, job):
    """Reattach the existing process receipt; never launch another CLI on recovery."""
    from loop_anything.interfaces.agent_tasks import owner_for,release_in_run
    metadata=job['metadata'];run_id=metadata['run_id'];execution_id=metadata['execution_id']
    current=engine.store.execution_status(run_id)
    owner=next((o for o in current.get('agent_sessions',[]) if o.get('resume_session')==job['id']),None)
    token=owner['token'] if owner else None
    session=engine.terminals.attach(job['id'],[token] if token else [])
    def check():
        latest=engine.store.execution_status(run_id)
        if not token or not owner_for(latest,token):return 'finished'
        if latest['status'] in ('completed','terminated'):return 'revoked'
    session.check=check
    uncertain=False
    try:
        spec=job['payload'];config=dict(spec,executor=job['executor'])
        service(engine.store).run(config,spec['command'],spec['prompt'],spec.get('timeout'),spec.get('cwd'),engine.stopping,session,job['id'],metadata)
    except (CommandNotStopped,RemotePending):uncertain=True
    except sqlite3.OperationalError as exc:
        from loop_anything.runtime import recovery
        if recovery.sqlite_busy(exc):
            uncertain=True
        raise
    finally:
        if not uncertain:
            with engine.store.edit(run_id) as latest:
                attempt=engine.execution(latest,execution_id)
                if attempt.get('worker_active')==job['id']:attempt.pop('worker_active')
                if token and owner_for(latest,token):release_in_run(latest,token)
            service(engine.store).applied(job['id'])
