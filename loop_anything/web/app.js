'use strict';
const $ = id => document.getElementById(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const pretty = value => JSON.stringify(value, null, 2);

function hasTextSelection(element){
  const selection=document.getSelection();
  return Boolean(selection?.rangeCount&&!selection.isCollapsed&&selection.getRangeAt(0).intersectsNode(element));
}
function updateMarkup(element,markup,preserveSelection=false){
  if(element.lastMarkup===markup||preserveSelection&&hasTextSelection(element))return;
  element.innerHTML=markup;
  element.lastMarkup=markup;
}

function nodePurposeHTML(node){
  const description=typeof node?.description==='string'?node.description.trim():'';
  if(!description)return '';
  return `<section class="node-purpose"><h3>职责与目的</h3><p>${esc(description)}</p></section>`;
}
// getRandomValues also works on ordinary HTTP inside the team network.
const randomKey = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('');
const labels = {planned:'已安排',waiting_user:'等你处理',stale:'状态待确认',continued:'已接续',waiting_configuration:'待配置',skipped:'已跳过',running:'运行中',ready:'待执行',executing:'执行中',waiting:'等待中',completed:'已完成',paused:'已暂停',terminated:'已终止',cancelled:'已取消',fault:'执行失败',retrying:'等待重试',blocked:'等待前置',decision:'等待 Agent',approval:'等你确认',unresolved:'路由待决策'};
const badge = status => `<span class="badge ${esc(status)}">${esc(labels[status] || status)}</span>`;
let catalog = [], runs = [], run = null, selected = null, filterNode = null, activeTab = 'task-history', page = 'runs', loading = false;
let powerPending=false,lastPower=null;
function renderPower(power){
  lastPower=power;
  $('platform-power').className='platform-power '+(power.active?'protected':'unprotected');
  $('platform-power-status').textContent=power.updating?(power.requested?'正在启用防休眠保护…':'正在关闭防休眠保护…'):power.error?'防休眠设置未生效 · '+power.error:power.active?'平台运行中 · 已启用防休眠保护':'平台运行中 · 当前允许系统休眠';
  $('platform-power-switch').checked=power.requested;
  $('platform-power-switch').disabled=powerPending||power.updating||!power.controllable;
  $('platform-power-switch').title='作用于平台所在机器；选择会保留，重启后仍有效';
}
$('platform-power-switch').onchange=()=>safely(async()=>{
  const enabled=$('platform-power-switch').checked;powerPending=true;$('platform-power-switch').disabled=true;
  try{renderPower(await api('platform/keep-awake',{enabled}));}
  finally{powerPending=false;await refresh();}
});
let promptDefaults={};
let progressSignature = '', listSignature = '', inspectSignature = '';
let runViewRequest=null, runViewFailure=null;
const runViewTimeout=25000;
const time = t => new Date(t * 1000).toLocaleTimeString('zh-CN', {hour12:false});
const nodeLabel = id => run?.loop_definition.nodes[id]?.label || id;
async function api(url, data, {signal, timeout} = {}) {
  const timer = timeout && typeof AbortSignal?.timeout === 'function' ? AbortSignal.timeout(timeout) : null;
  const effective = signal && timer && typeof AbortSignal?.any === 'function' ? AbortSignal.any([signal, timer]) : (signal || timer || undefined);
  const request = data === undefined ? {signal: effective} : {signal: effective,method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)};
  const response = await fetch('/api/' + url, request);
  if (!response.ok){
    const result=await response.json().catch(()=>null);
    const error=new Error(result?.error?.message || result?.error || `请求失败（HTTP ${response.status}）`);
    error.status=response.status;
    throw error;
  }
  return response.json();
}
function dismissToast(message){
  if(toast.current!==message)return;
  $('toast').style.display='none';
  toast.current=null;
}
function toast(message,timeout=5500){
  const notice=Symbol();
  toast.current=notice;
  $('toast').textContent=message;
  $('toast').style.display='block';
  clearTimeout(toast.timer);
  if(timeout)toast.timer=setTimeout(()=>dismissToast(notice),timeout);
  return notice;
}
async function safely(fn) { try { await fn(); } catch (error) { toast(error.message); } }
function runWorkspacePath(id,{tab='task-history',task=''}={}){
  const query=new URLSearchParams({view:'workspace',tab});
  if(task)query.set('task',task);
  return 'runs/'+encodeURIComponent(id)+'?'+query;
}
function visibleRunView(){
  return {tab:activeTab,task:activeTab==='task-history'&&taskNeedsDetail(selectedTask)?selectedTask:''};
}
async function fetchRunView(path,controller){
  return api(path,undefined,{signal:controller.signal,timeout:runViewTimeout});
}
function refreshRunWorkspace(){
  if(page!=='runs'||!selected||pendingRunNavigation)return;
  const id=selected,serial=navigationSerial,path=runWorkspacePath(id,visibleRunView());
  if(runViewRequest?.path===path&&runViewRequest.serial===serial&&!runViewRequest.controller.signal.aborted)return runViewRequest.promise;
  runViewRequest?.controller.abort();
  const controller=new AbortController();
  const request={path,serial,controller};
  const current=()=>runViewRequest===request&&serial===navigationSerial&&page==='runs'&&selected===id&&path===runWorkspacePath(id,visibleRunView());
  request.promise=fetchRunView(path,controller).then(value=>{
    if(!current())return;
    runViewFailure=null;
    run=value;renderRun({preserveSelection:true});
  }).catch(async error=>{
    if(!current()||controller.signal.aborted&&error.name!=='TimeoutError')return;
    if(error.status===404){
      run=null;selected=null;await navigateTo({type:'run-list'});return;
    }
    runViewFailure={path,serial,message:error.message};
    renderInspect({preserveSelection:true});
  })
    .finally(()=>{if(runViewRequest===request)runViewRequest=null;});
  runViewRequest=request;
  return request.promise;
}
function showPage() {
  if(page!=='runs')runMetricsRequest?.abort();
  if(page!=='monitors')metricRequest?.abort();
  $('settings-page').hidden=!['settings','schedules'].includes(page);
  if($('settings-body'))$('settings-body').hidden=page!=='settings';
  const settingsTab=page==='schedules'?'schedules':activeRoute.tab||'general';
  document.querySelectorAll('[data-settings-tab]').forEach(el=>{
    const active=['settings','schedules'].includes(page)&&el.dataset.settingsTab===settingsTab;
    el.classList.toggle('active',active);
    if(active)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current');
  });
  $('monitoring-page').hidden=page!=='monitors';
  $('schedules-page').hidden=page!=='schedules';
  $('resources-page').hidden=page!=='resources';
  if($('communication-page'))$('communication-page').hidden=page!=='communication';
  $('workspace').hidden = page !== 'runs' || !run;
  $('runs-page').hidden=page!=='run-list';
  $('work-overview-page').hidden=page!=='overview';
  if($('goals-section'))$('goals-section').hidden=page!=='goals'&&page!=='needs';
  if($('goals-page'))$('goals-page').hidden=page!=='goals';
  if($('needs-page'))$('needs-page').hidden=page!=='needs';
  $('timelines-page').hidden=page!=='timelines';
  $('timeline-page').hidden=page!=='timeline';
  if($('companion-page'))$('companion-page').hidden=page!=='companion';
  if($('compare-page'))$('compare-page').hidden=page!=='compare';
  const inWork=['overview','companion','timelines','timeline','compare','run-list','runs','monitors','goals','needs'].includes(page);
  $('workbench-header').hidden=!inWork;
  $('workbench-header').classList.toggle('workbench-detail',page==='timeline'||page==='companion'||page==='runs'||((page==='goals'||page==='needs')&&Boolean(activeRoute.id)));
  $('workbench-nav').classList.toggle('active',inWork);
  const tab=['companion','timelines','timeline','runs','run-list'].includes(page)?'tasks':page==='needs'?'goals':page;
  document.querySelectorAll('[data-work-tab]').forEach(el=>{el.classList.toggle('active',el.dataset.workTab===tab);if(el.dataset.workTab===tab)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current');});
  if(typeof syncGoalsWorkTab==='function')syncGoalsWorkTab();
  $('plans-page').hidden=page!=='plans';$('plans-nav')?.classList.toggle('active',page==='plans');
  $('rsi-page').hidden=page!=='rsi';
  if($('evals-page'))$('evals-page').hidden=page!=='evals';
  $('loop-parent').hidden=!['catalog','resources'].includes(page);
  document.querySelectorAll('[data-loop-tab]').forEach(el=>{
    const active=el.dataset.loopTab===page;
    el.classList.toggle('active',active);
    if(active)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current');
  });
  $('catalog-page').hidden = page !== 'catalog';
  if($('loop_definition-editor'))$('loop_definition-editor').hidden=page!=='editor';
  $('loop_definitions-nav').classList.toggle('active', ['catalog','editor','rsi','evals','resources'].includes(page));
  if(typeof updateNavigationUI==='function')updateNavigationUI();

}
async function refresh({initialBoot=false}={}) {
  if(!initialBoot){
    if(page==='plans'||page==='rsi')safely(()=>refreshAssignments());
    if(page==='editor'&&activeRoute.tab==='review'&&typeof refreshLoopReviewStatus==='function')safely(()=>refreshLoopReviewStatus(false));
    if(page==='timeline')safely(refreshObservations);
    if(page==='companion'&&typeof refreshCompanionPage==='function')safely(refreshCompanionPage);
    if(page==='timelines')safely(()=>showWorkLibrary(true));
    if(page==='compare')safely(()=>showComparePage(activeRoute,true));
    if(page==='overview')refreshWorkOverview();
    if(page==='goals'&&typeof refreshGoals==='function')safely(refreshGoals);
    if(page==='needs'&&typeof refreshNeedsBoard==='function')safely(refreshNeedsBoard);
    if(page==='monitors')refreshMonitoring();
    if(page==='schedules')refreshSchedules();
    if(page==='runs'&&selected)refreshRunMetrics(selected);
  }
  if (loading) return;
  loading = true;
  try {
    if(!initialBoot&&(page==='run-list'||page==='communication'))await refreshRunLibrary();
    $('engine-status').textContent = '服务在线';
    if(!initialBoot&&selected&&page==='runs')await refreshRunWorkspace();
    const platform=await api('platform'),power=platform.keep_awake;
    if(!$('platform-version'))document.querySelector('.topbar').insertAdjacentHTML('beforeend','<small id="platform-version" class="muted"></small>');
    document.querySelector('.brand .version').textContent=platform.service?platform.service.version:'';
    const verEl = $('platform-version');
    verEl.textContent = platform.service ? `v${platform.service.version}${platform.service.restart_required ? ' · 需重启' : ''}` : '';
    verEl.title = platform.service ? `v${platform.service.version} · build ${platform.service.build}${platform.service.restart_required ? '（源码已更新，服务需重启）' : ''}` : '';
    renderPower(power);
    showPage();
  } catch (error) { $('engine-status').textContent = '连接断开，重连中…';$('platform-power').className='platform-power unprotected';$('platform-power-status').textContent='暂时连不上后台服务，正在重连…';$('platform-power-switch').disabled=true; }
  finally { loading = false; }
}
async function selectRun(id) {
  await navigateTo({type:'run',id});
}
function renderRun({preserveSelection=false}={}) {
  updateNavigationUI();
  refreshRunMetrics(run.id);
  const loopName=run.loop_definition.name||run.loop_definition.id;
  const metadata={
    'run-title':run.title??'',
    'run-key':'v'+run.loop_definition.version,
    'run-id':run.id+' · '+(run.created_by||'未署名')+(run.archived_at?' · 已归档':''),
  };
  for(const [id,text] of Object.entries(metadata)){
    const field=$(id);
    if(field.textContent!==text&&(!preserveSelection||!hasTextSelection(field)))field.textContent=text;
  }
  $('run-key').title=loopName;
  updateMarkup($('run-status'),badge(run.status)+(run.identity_read_only?' · 只读历史副本，不接管原执行':''),preserveSelection);
  if($('archive-run'))$('archive-run').textContent=run.archived_at?'取消归档':'归档';
  const simulation = run.simulation ?? Object.values(run.implementations).some(entry => Object.values(implementationOptions(entry)).some(b => b.kind === 'mock' || b.simulation));
  $('simulation-label').hidden = !simulation;
  const ended = run.identity_read_only || ['completed','terminated','continued'].includes(run.status);
  $('pause-run').textContent = run.status === 'paused' ? '▷ 恢复' : 'Ⅱ 暂停';
  $('pause-run').hidden = $('stop-run').hidden = Boolean(run.superseded_by);
  $('pause-run').disabled = $('stop-run').disabled = ended;
  const progress=runningNodesHTML(run);
  if(progressSignature!==progress&&(!preserveSelection||!hasTextSelection($('run-progress')))){
    $('run-progress').innerHTML=progress;
    $('run-progress').hidden=!progress;
    progressSignature=progress;
  }
  renderTimelineSettings(preserveSelection);
  if (!['TEXTAREA','INPUT','SELECT'].includes(document.activeElement?.tagName) || !document.activeElement.closest('#inspect')) renderInspect({preserveSelection});
  loadSettings(preserveSelection);
}
function loadSettings(preserveSelection){
  const markup=`${['running','paused'].includes(run.status)&&!run.superseded_by?'<label><input type="checkbox" id="follow-loop-updates" '+(run.follow_loop_updates?'checked':'')+'> 自动应用此 Loop 的新版本</label>':''}<p>目标和约束保存在所属 Timeline 中，可在对话中让 Agent 调整。</p>${run.timeline_id?'<button data-work-timeline="'+esc(run.timeline_id)+'">查看所属 Timeline</button>':''}${run.settings.objective?`<h3>目标</h3><p>${esc(run.settings.objective)}</p>`:''}${run.settings.constraints?`<h3>约束</h3><p>${esc(run.settings.constraints)}</p>`:''}`;
  updateMarkup($('run-settings-readonly'),markup,preserveSelection);
}
function runViewErrorHTML(message){
  return `<div class="notice run-view-error" role="alert"><span>${esc(message)}</span><button data-retry-run-view>重试</button></div>`;
}
function renderInspect({preserveSelection=false}={}) {
  const wanted=visibleRunView();
  const path=runWorkspacePath(run.id,wanted);
  if(runViewRequest&&(runViewRequest.path!==path||runViewRequest.serial!==navigationSerial))runViewRequest.controller.abort();
  if(preserveSelection&&hasTextSelection($('inspect')))return;
  const error=runViewFailure?.path===path&&runViewFailure.serial===navigationSerial?runViewFailure.message:'';
  const ready=!run.workspace_view||Object.keys(wanted).every(key=>run.workspace_view[key]===wanted[key]);
  const signature = pretty([run.id,filterNode,wanted,ready,error,run.executions,run.changed_tasks,run.settings.revision,run.tasks,run.agent_sessions,run.task_dependencies,run.agent_tasks,run.task_dispositions,run.notifications,run.events,run.hook_firings,run.controls_available]);
  if(inspectSignature===signature)return;inspectSignature=signature;
  const issues=runAttentionItems(run);
  $('run-task-count').textContent=issues.length||'';
  document.querySelectorAll('.run-tabs [data-tab]').forEach(el=>{
    const selected=el.dataset.tab===activeTab;
    el.classList.toggle('selected',selected);
    el.setAttribute('aria-pressed',String(selected));
    if(el.dataset.tab==='tasks')el.hidden=!selected&&!issues.length;
    if(el.dataset.tab==='hooks')el.hidden=!selected&&!run.controls_available;
  });
  const detailError=!ready&&wanted.task?error:'';
  const content=!ready&&activeTab!=='task-history'
    ?(error?'':'<p class="empty-inline" role="status">正在读取…</p>')
    :renderRunPanel(activeTab,issues,detailError);
  $('inspect').innerHTML=(error&&!detailError?runViewErrorHTML(error):'')+content;
  if(!ready&&!error)safely(refreshRunWorkspace);
}

document.addEventListener('click',event=>safely(async()=>{
  const button=event.target.closest('button'); if(!button)return;
  if(button.classList.contains('close-dialog')){button.closest('dialog').close();return;}
  const d=button.dataset;
  if(d.run){await selectRun(d.run);return;}
  if(d.node){filterNode=d.node;activeTab='task-history';inspectSignature='';renderInspect();return;}
  if(d.tab){
    activeTab=d.tab;renderInspect();
    const menu=button.closest('.run-menu');
    if(menu)menu.open=false;
    if(menu||button.closest('#attention'))document.querySelector('.run-tabs').scrollIntoView({block:'start'});
    return;
  }
  if(d.retryRunView!==undefined){runViewFailure=null;renderInspect();await refreshRunWorkspace();return;}
  const runId=run?.id;
  switch(button.id){
    case 'loop_definitions-nav':await navigateTo({type:'catalog'});break;
    case 'clear-filter':filterNode=null;renderInspect();break;
    case 'node-contract':$('detail-title').textContent=nodeLabel(filterNode)+' · Contract';$('detail-content').innerHTML=`<pre>${esc(pretty(run.loop_definition.nodes[filterNode]))}</pre>`;$('detail-dialog').showModal();break;
    case 'pause-run':await api(`runs/${runId}/command`,{action:run.status==='paused'?'resume':'pause'});await refresh();break;
    case 'stop-run':if(confirm('确定要终止这次 Run 吗？终止后将停止后续推进，但已触发的外部任务不会被撤销。')){await api(`runs/${runId}/command`,{action:'terminate'});await refresh();}break;

  }
}));

let catalogLoadedWithEvals=false,catalogLoadSerial=0,catalogEvalStats=new Map();
async function loadCatalog({includeEvals=true}={}){
  const withEvals=includeEvals!==false,serial=++catalogLoadSerial;
  const [cat,prompts,lifecycles,evalCases,evalRuns]=await Promise.all([
    api('catalog?include_archived='+String(!!$('show-archived-loops')?.checked)),
    api('agent-prompts'),
    api('lifecycles'),
    withEvals&&typeof platformCall==='function'?platformCall('check_loop',{mode:'eval_cases',operation:'list',limit:200}).catch(()=>null):null,
    withEvals&&typeof platformCall==='function'?platformCall('check_loop',{mode:'eval_cases',operation:'list_runs',limit:50}).catch(()=>null):null,
    typeof loadDraftCards==='function'?loadDraftCards():null,
  ]);
  if(serial<catalogLoadSerial&&catalogLoadedWithEvals&&!withEvals)return;
  catalog=cat;promptDefaults=prompts;lifecycleTemplates=lifecycles;
  if(withEvals){
    const statsByLoop=new Map();
    for(const c of (evalCases?.cases||[])){
      const s=statsByLoop.get(c.loop_id)||{caseCount:0,lastRun:null};
      s.caseCount+=1;statsByLoop.set(c.loop_id,s);
    }
    for(const r of (evalRuns?.eval_runs||[])){
      const s=statsByLoop.get(r.loop_id)||{caseCount:0,lastRun:null};
      if(!s.lastRun)s.lastRun=r;
      statsByLoop.set(r.loop_id,s);
    }
    catalogEvalStats=statsByLoop;
    catalogLoadedWithEvals=true;
  }
  $('catalog-cards').innerHTML=catalog.map(item=>libraryCard(item,catalogEvalStats.get(item.loop_definition.id))).join('') || '<p class="empty-inline">还没有安装任何 Loop。可以导入 .loop.zip 包，或直接在对话中让 Agent 为你创建。</p>';
}
window.addEventListener('DOMContentLoaded',()=>safely(async()=>{
  const initialRoute=parseRoute(location.hash);
  if(['catalog','loop','editor','evals'].includes(initialRoute.type)){
    await loadCatalog({includeEvals:true});
    await navigateTo(initialRoute,{replace:true,skipCatalogReload:true});
  }else{
    const navDone=navigateTo(initialRoute,{replace:true});
    loadCatalog({includeEvals:false}).catch(()=>{});
    await navDone;
  }
  await refresh({initialBoot:true});
  setInterval(()=>{if(!document.hidden)refresh();},1500);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh();});
}));

document.addEventListener('change',event=>{
  if(event.target.id!=='follow-loop-updates'||!run)return;
  const checkbox=event.target,follow=checkbox.checked,id=run.id;
  checkbox.disabled=true;
  safely(async()=>{
    try{await platformCall('control_run',{action:'submit_request',operation:'follow_loop_updates',request_id:randomKey(),run_id:id,arguments:{follow}});}
    catch(error){checkbox.checked=!follow;throw error;}
    finally{checkbox.disabled=false;await refresh();}
  });
});
