const {chromium}=require('playwright'),{spawn,execFileSync}=require('node:child_process'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),os=require('node:os'),net=require('node:net');
(async()=>{const root=fs.mkdtempSync(path.join(os.tmpdir(),'loop-notify-wait-ui-')),db=path.join(root,'runs.db');
const seed=`import sys,json
sys.path.insert(0,'tests')
from test_timeline_runtime import RuntimeTests,task_spec
from loop_anything.runtime.store import Store
from loop_anything.runtime.engine import Engine
from loop_anything.interfaces.agent_tasks import RunTools
result=[]
for ident,title,kind in [('research','研究 · 等待确认','event'),('trip','出行 · 等待时间','timer')]:
 b=RuntimeTests();b.setUp();b.engine.close();b.store=Store(sys.argv[1]);b.engine=Engine(b.store)
 try:
  b.bp['id']=ident;b.bp['name']=title;b.bp['nodes']['produce']['label']='等待确认' if kind=='event' else '稍后继续'
  b.bp['nodes']['produce']['outputs']={'answer':{'record_type':'text'}} if kind=='event' else {}
  b.implementations['produce']={'options':{'default':({'kind':'event','event':'reply','wait':{'key':'request-1','timeout':3600}} if kind=='event' else {'kind':'timer','wait':{'seconds':3600}})},'default':'default'}
  b.initialize([task_spec('waiting','produce',{'source':{'record':'a'}},{'answer':'answer'} if kind=='event' else {})])
  result.append({'id':b.id,'key':b.read()['loop_key']})
 finally:b.tearDown()
print(json.dumps(result))`;
const runs=JSON.parse(execFileSync('/opt/homebrew/bin/python3.10',['-c',seed,db],{encoding:'utf8'}));const probe=net.createServer();await new Promise(r=>probe.listen(0,'127.0.0.1',r));const port=probe.address().port;await new Promise(r=>probe.close(r));const base='http://127.0.0.1:'+port;
const server=spawn('/opt/homebrew/bin/python3.10',['-m','loop_anything','--db',db,'serve','--port',String(port),'--allow-sleep'],{env:{...process.env,PYTHONUNBUFFERED:'1'},stdio:['ignore','pipe','pipe']});let browser;
try{await new Promise((r,j)=>{const t=setTimeout(()=>j(new Error('startup')),10000);server.stdout.on('data',d=>{if(String(d).includes('Loop Anything platform:')){clearTimeout(t);r();}});});browser=await chromium.launch({channel:'chrome',headless:true});const page=await browser.newPage({viewport:{width:1560,height:1080}}),errors=[];page.on('pageerror',e=>errors.push(e.message));page.setDefaultTimeout(15000);
await page.goto(base+'/#run/'+runs[0].id);await page.locator('[data-task-row="waiting"]').click();await page.locator('.wait-description').scrollIntoViewIfNeeded();await page.locator('#task-detail').screenshot({path:path.join(root,'event-wait.png')});
await page.locator('#settings-nav').click();await page.locator('[data-settings-tab=notifications]').click();await page.locator('#notification-outlets').click();await page.locator('#add-outlet').click();await page.locator('[data-outlet-id]').fill('demo');await page.locator('[data-outlet-label]').fill('验收通知');await page.locator('[data-outlet-identity]').fill('demo-bot');await page.locator('[data-outlet-destination]').fill('demo-room');await page.locator('[data-outlet-command]').fill('/opt/homebrew/bin/python3.10\n-c\nimport json,sys; d=json.load(sys.stdin); print(json.dumps({"delivered":True,"reference":d["id"],"channel":d["outlet"]["destination"]}))');await page.locator('#save-outlets').click();await page.locator('#outlet-dialog').waitFor({state:'hidden'});
await page.reload();await page.locator('#settings-nav').click();await page.locator('[data-settings-tab=notifications]').click();await page.locator('#notification-outlets').click();assert.equal(await page.locator('[data-outlet-destination]').inputValue(),'demo-room');await page.screenshot({path:path.join(root,'outlets.png')});await page.locator('#outlet-dialog .close-dialog').click();
await page.goto(base+'/#run/'+runs[0].id);await page.locator('[data-tab="hooks"]').click();await page.locator('#send-run-notice').click();await page.locator('#notice-dialog [data-notice-message]').fill('可以按当前预算继续吗？');await page.locator('#notice-dialog [data-notice-route]').selectOption('demo');await page.locator('#notice-dialog [data-notice-question]').check();await page.locator('#notice-dialog [data-reply-key]').fill('request-1');await page.screenshot({path:path.join(root,'question.png')});await page.locator('#send-notice-form [type=submit],#send-notice-form > button.primary').click();await page.locator('#notice-dialog').waitFor({state:'hidden'});
let recorded;for(let i=0;i<80;i++){recorded=await (await page.request.get(base+'/api/runs/'+runs[0].id)).json();if(recorded.notifications[0]?.status==='delivered')break;await page.waitForTimeout(100);}assert.equal(recorded.notifications[0].receipt.channel,'demo-room');assert.equal(recorded.tasks.waiting.status,'waiting');
await page.locator('[data-tab="decisions"]').click();await page.locator('#inspect [data-complete-wait="waiting"]').click();await page.locator('#event-reply-value input[type=text],#event-reply-value textarea').first().fill('同意，继续');await page.locator('#reply-notice-form > button.primary').click();await page.locator('#notice-dialog').waitFor({state:'hidden'});
for(let i=0;i<80;i++){recorded=await (await page.request.get(base+'/api/runs/'+runs[0].id)).json();if(recorded.tasks.waiting.status==='completed')break;await page.waitForTimeout(100);}assert.equal(recorded.records.answer[0].value,'同意，继续');assert.equal(recorded.events.length,1);await page.screenshot({path:path.join(root,'delivered.png'),fullPage:true});
await page.goto(base+'/#run/'+runs[1].id);await page.locator('[data-tab="task-history"]').click();await page.locator('[data-task-row="waiting"]').click();assert(await page.locator('.wait-description').isVisible());await page.locator('[data-task-cancel="waiting"]').click();await page.locator('#task-edit-reason').fill('取消等待验收');await page.locator('#task-edit-submit').click();await page.locator('#task-edit-submit').filter({hasText:'应用修改'}).click();await page.locator('#task-edit-dialog').waitFor({state:'hidden'});assert.equal((await (await page.request.get(base+'/api/runs/'+runs[1].id)).json()).tasks.waiting.status,'cancelled');
// Agent tools author the wait rules; the browser reads their exact matrix.
const rpc=async(tool,args)=>{const result=await (await page.request.post(base+'/api/tools',{headers:{'X-Loop-Anything':'workspace'},data:{tool,arguments:args}})).json();assert(result.ok,JSON.stringify(result));return result;};
let edit=await rpc('edit_loop',{action:'copy',key:runs[0].key,new_version:true});
edit=await rpc('edit_loop',{action:'put_node',draft_id:edit.draft_id,revision:edit.revision,node_id:'wait_1',label:'等待时间',inputs:[],outputs:[]});
edit=await rpc('edit_loop',{action:'set_implementation',draft_id:edit.draft_id,revision:edit.revision,node_id:'wait_1',kind:'timer',wait:{seconds:120}});
let draft=(await rpc('read_loop',{draft_id:edit.draft_id})).loop;
const lifecycle=structuredClone(draft.implementations.wait_1.options.default.lifecycle);
lifecycle.transitions[1].notify=[{message:'等待结束，可以继续',route:'demo'}];
edit=await rpc('edit_loop',{action:'set_implementation',draft_id:edit.draft_id,revision:edit.revision,node_id:'wait_1',lifecycle});
draft=(await rpc('read_loop',{draft_id:edit.draft_id})).loop;
await page.goto(base+'/#edit/'+draft.id+'/node/wait_1/implementation/default');
assert((await page.locator('.reader-candidate').innerText()).includes('120'));
assert((await page.locator('.reader-candidate .lifecycle-matrix').innerText()).includes('等待结束，可以继续'));
assert.equal(await page.locator('[data-transition-to],[data-wait-seconds]').count(),0);
await page.screenshot({path:path.join(root,'reader-wait.png'),fullPage:true});
// Node details retain wait metadata; the separate state view shows the chosen implementation rules.
await page.locator('#editor-detail-path a').first().click();
await page.locator('[data-editor-layer="nodes"]').click();await page.locator('[data-editor-card="wait_1"] .node-wait').waitFor();
assert((await page.locator('[data-editor-card="wait_1"] .node-wait').innerText()).includes('120'));
await page.locator('[data-editor-layer="states"]').click();
await page.locator('#editor-state-overview').waitFor({state:'visible'});
await page.locator('#editor-state-node').selectOption('wait_1');
assert.equal(await page.locator('#editor-canvas').isVisible(),false);
assert(await page.locator('#editor-state-overview .node-notifies').isVisible());
assert((await page.locator('#editor-state-overview .lifecycle-matrix').innerText()).includes('等待结束，可以继续'));
assert(await page.locator('#editor-state-overview .lifecycle-matrix').getAttribute('open')!==null);
await page.waitForTimeout(200);await page.screenshot({path:path.join(root,'editor-states.png'),fullPage:true});
await page.locator('[data-editor-layer="nodes"]').click();
assert.equal(await page.locator('#editor-state-overview').isVisible(),false);
await page.waitForTimeout(200);await page.screenshot({path:path.join(root,'editor-relations.png'),fullPage:true});
await page.locator('#editor-save').click();await page.locator('#editor-save-status a').waitFor();
  assert(await page.locator('#loop_definition-editor').isVisible());
  await page.locator('#editor-save-status a').click();await page.locator('#loop-detail [data-create]').click();await page.locator('#launch-page').waitFor({state:'visible'});
await page.locator('[data-focus-outlet="launch"]').click();
await page.locator('#launch-notification-route').selectOption('demo');
await page.locator('#preparation-saved').filter({hasText:'已保存'}).waitFor();
await page.reload();await page.locator('#preparation-flow .preparation-outlet').waitFor();
assert.equal(await page.locator('#launch-notification-route').inputValue(),'demo');
assert((await page.locator('#preparation-flow .preparation-outlet').innerText()).includes('验收通知'));
await page.locator('#preparation-flow [data-graph-layer="states"]').click();
assert.equal(await page.locator('#preparation-flow .map-body').isVisible(),false);
const shown=page.locator('#preparation-flow .execution-overview');assert(await shown.isVisible());
assert.equal(await shown.locator('.execution-overview-node').count(),Object.keys(draft.loop_definition.nodes).length);
await page.waitForTimeout(200);await page.screenshot({path:path.join(root,'prepare-states.png'),fullPage:true});
await page.setViewportSize({width:390,height:844});await page.screenshot({path:path.join(root,'mobile.png'),fullPage:true});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));assert.deepEqual(errors,[]);console.log(JSON.stringify({passed:true,screenshots:root}));
}catch(e){if(browser){const p=browser.contexts()[0].pages()[0];console.error('PAGE',p.url(),(await p.locator('body').innerText()).slice(-3000));await p.screenshot({path:path.join(root,'failure.png'),fullPage:true});}throw e;}finally{if(browser)await browser.close();server.kill('SIGTERM');await new Promise(r=>server.exitCode!==null?r():server.once('exit',r));}
})().catch(e=>{console.error(e);process.exitCode=1});
