'use strict';
const $ = id => document.getElementById(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const formatVersion = value => { const ver = String(value ?? '').trim(); return ver ? (/^v/i.test(ver) ? ver : 'v' + ver) : ''; };
const pretty = value => JSON.stringify(value, null, 2);

function hasTextSelection(element){
  if(!element||typeof document==='undefined'||typeof document.getSelection!=='function')return false;
  const selection=document.getSelection();
  return Boolean(selection?.rangeCount&&!selection.isCollapsed&&selection.getRangeAt(0).intersectsNode(element));
}
function hasFocusedFormControl(element){
  if(!element||typeof document==='undefined')return false;
  const active=document.activeElement;
  if(!active||typeof element.contains!=='function'||!element.contains(active))return false;
  return ['INPUT','TEXTAREA','SELECT'].includes(active.tagName);
}
function updateMarkup(element,markup,preserveSelection=false){
  if(!element||element.lastMarkup===markup)return false;
  if(preserveSelection&&(hasTextSelection(element)||hasFocusedFormControl(element)))return false;
  element.innerHTML=markup;
  element.lastMarkup=markup;
  return true;
}
function scrollBehavior(){
  return typeof window!=='undefined'&&typeof window.matchMedia==='function'&&window.matchMedia('(prefers-reduced-motion: reduce)').matches?'auto':'smooth';
}
function scrollIntoViewIfNeeded(element,{block='nearest',smooth=false}={}){
  if(!element||typeof element.getBoundingClientRect!=='function'||typeof element.scrollIntoView!=='function')return;
  const topbarH=document.querySelector?.('.topbar')?.offsetHeight||0;
  const vh=(typeof window!=='undefined'&&window.innerHeight)||0;
  const rect=element.getBoundingClientRect();
  if(rect.top<topbarH||(vh&&rect.bottom>vh)){
    element.scrollIntoView({block,behavior:smooth?scrollBehavior():'auto'});
  }
}
function scrollListTopIfAbove(element){
  if(!element||typeof element.getBoundingClientRect!=='function')return;
  const topbarH=document.querySelector?.('.topbar')?.offsetHeight||0;
  if(element.getBoundingClientRect().top>=topbarH)return;
  const anchor=element.querySelector?.(':scope > summary, :scope > details > summary, :scope > section > h3, :scope > h3, :scope > :first-child')||element;
  if(typeof anchor.scrollIntoView==='function'){
    anchor.scrollIntoView({block:'nearest',behavior:scrollBehavior()});
  }
}
function hasRenderedContent(element){
  if(!element||!element.innerHTML||!element.innerHTML.trim())return false;
  if(typeof element.querySelector==='function'&&element.children?.length===1&&element.querySelector('.empty-inline'))return false;
  return true;
}
function setLoadingState(element,active){
  if(!element)return;
  if(element.classList&&typeof element.classList.toggle==='function')element.classList.toggle('is-loading',Boolean(active));
  if(active)element.setAttribute?.('aria-busy','true');
  else element.removeAttribute?.('aria-busy');
}
function beginLoading(element){
  if(!element)return 0;
  const token=(element._loadToken||0)+1;
  element._loadToken=token;
  setLoadingState(element,true);
  return token;
}
function endLoading(element,token){
  if(!element||!token||element._loadToken!==token)return;
  setLoadingState(element,false);
}
function detailStateKeys(container){
  const entries=[];
  if(!container||typeof container.querySelectorAll!=='function')return entries;
  const seen=new Map();
  [...container.querySelectorAll('details')].forEach((det,idx)=>{
    const d=det.dataset||{};
    let key='';
    for(const prop of ['preserveKey','cockpitFold','nodeSection','timelineGroup','runPerson','runChildren','timelineRuns']){
      if(d[prop]){key=prop+':'+d[prop];break;}
    }
    if(!key){
      const sum=det.querySelector?.(':scope > summary')?.textContent?.trim()||det.querySelector?.('summary')?.textContent?.trim()||'';
      key=sum?'summary:'+sum:'idx:'+idx;
    }
    const n=(seen.get(key)||0)+1;
    seen.set(key,n);
    entries.push({det,key:n>1?`${key}#${n}`:key});
  });
  return entries;
}
function focusControlDescriptor(el,container){
  if(!el)return null;
  if(el.id)return {id:el.id};
  const d=el.dataset||{};
  for(const [prop,attr] of [
    ['compareSort','data-compare-sort'],
    ['compareDir','data-compare-dir'],
    ['compareMetric','data-compare-metric'],
    ['compareFocus','data-compare-focus'],
    ['compareToggleMetrics','data-compare-toggle-metrics'],
    ['evalSelectRun','data-eval-select-run'],
    ['timelinePage','data-timeline-page'],
    ['tlHistoryPage','data-tl-history-page'],
  ]){
    if(d[prop]!==undefined)return {attr,val:d[prop]};
  }
  if(el.tagName==='SUMMARY'&&el.parentElement?.tagName==='DETAILS'){
    const hit=detailStateKeys(container).find(entry=>entry.det===el.parentElement);
    if(hit)return {detailKey:hit.key};
  }
  return null;
}
function patchPreservingState(element,markup,{preserveSelection=true,scrollSelector='',preserveFocus=true,force=false}={}){
  if(!element)return false;
  if(!force&&element.lastMarkup===markup)return false;
  if(preserveSelection&&(hasTextSelection(element)||hasFocusedFormControl(element)))return false;
  const detailStates=new Map(detailStateKeys(element).map(({det,key})=>[key,Boolean(det.open)]));
  const scrollStates=[];
  if(scrollSelector&&typeof element.querySelectorAll==='function'){
    for(const sc of element.querySelectorAll(scrollSelector)){
      scrollStates.push({left:sc.scrollLeft||0,top:sc.scrollTop||0});
    }
  }
  const active=preserveFocus&&typeof document!=='undefined'?document.activeElement:null;
  const savedFocus=(active&&typeof element.contains==='function'&&element.contains(active))?focusControlDescriptor(active,element):null;
  element.innerHTML=markup;
  element.lastMarkup=markup;
  if(detailStates.size){
    for(const {det,key} of detailStateKeys(element)){
      if(detailStates.has(key))det.open=detailStates.get(key);
    }
  }
  if(scrollStates.length&&typeof element.querySelectorAll==='function'){
    const nextScrollers=[...element.querySelectorAll(scrollSelector)];
    scrollStates.forEach((st,i)=>{
      if(nextScrollers[i]){
        if(st.left)nextScrollers[i].scrollLeft=st.left;
        if(st.top)nextScrollers[i].scrollTop=st.top;
      }
    });
  }
  if(savedFocus&&typeof element.querySelector==='function'){
    let target=null;
    const escAttr=v=>String(v).replace(/\\/g,'\\\\').replace(/"/g,'\\"');
    if(savedFocus.id)target=element.querySelector('#'+(typeof CSS!=='undefined'&&CSS.escape?CSS.escape(savedFocus.id):savedFocus.id));
    else if(savedFocus.attr)target=element.querySelector(savedFocus.val?`[${savedFocus.attr}="${escAttr(savedFocus.val)}"]`:`[${savedFocus.attr}]`);
    else if(savedFocus.detailKey){
      const hit=detailStateKeys(element).find(entry=>entry.key===savedFocus.detailKey);
      target=hit?.det?.querySelector?.(':scope > summary')||hit?.det?.querySelector?.('summary')||null;
    }
    if(target&&typeof target.focus==='function'){
      try{target.focus({preventScroll:true});}catch{target.focus();}
    }
  }
  return true;
}
async function copyTextReliable(text){
  const str=String(text??'');
  if(!str)return false;
  if(typeof navigator!=='undefined'&&navigator.clipboard&&typeof navigator.clipboard.writeText==='function'){
    try{await navigator.clipboard.writeText(str);return true;}catch{}
  }
  if(typeof document==='undefined'||!document.body)return false;
  let ok=false;
  const ta=document.createElement('textarea');
  ta.value=str;ta.style.cssText='position:fixed;left:-9999px;top:0;opacity:0';
  document.body.appendChild(ta);
  try{ta.focus?.();ta.select?.();ok=Boolean(document.execCommand?.('copy'));}catch{ok=false;}finally{ta.remove?.();}
  return ok;
}
function resetCopyButton(button){
  if(!button)return;
  if(button._copyTimer){clearTimeout(button._copyTimer);delete button._copyTimer;}
  delete button._copyOrigText;
  button.classList?.remove('is-copied');
}
async function copyWithFeedback(button,text,toastMsg='已复制到剪贴板',failMsg='复制失败，请手动复制'){
  const str=String(text??'');
  const ok=await copyTextReliable(str);
  if(ok){
    if(button){
      if(button._copyTimer)clearTimeout(button._copyTimer);
      if(button._copyOrigText===undefined)button._copyOrigText=button.textContent;
      button.textContent='✓ 已复制';
      button.classList?.add('is-copied');
      button._copyTimer=setTimeout(()=>{
        if(button.textContent==='✓ 已复制'&&button._copyOrigText!==undefined)button.textContent=button._copyOrigText;
        delete button._copyOrigText;
        delete button._copyTimer;
        button.classList?.remove('is-copied');
      },1600);
    }
    if(toastMsg)toast(toastMsg);
  }else if(str.length<=240&&!str.includes('\n')&&typeof window!=='undefined'&&typeof window.prompt==='function'){
    window.prompt('请手动复制：',str);
  }else if(failMsg){
    toast(failMsg);
  }
  return ok;
}
async function withButtonBusy(button,fn,{syncDisabled}={}){
  if(!button)return fn();
  if(button.disabled||button.dataset?.busy==='true')return;
  button.disabled=true;
  if(button.dataset)button.dataset.busy='true';
  button.setAttribute?.('aria-busy','true');
  try{
    return await fn();
  }finally{
    if(button.dataset)delete button.dataset.busy;
    button.removeAttribute?.('aria-busy');
    button.disabled=typeof syncDisabled==='function'?Boolean(syncDisabled()):false;
  }
}

function nodePurposeHTML(node){
  const description=typeof node?.description==='string'?node.description.trim():'';
  if(!description)return '';
  return `<section class="node-purpose"><h3>职责与目的</h3><p>${esc(description)}</p></section>`;
}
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
let activeLens = 'cockpit', cockpitMetric = '', cockpitFocusedRound = '', listSignature = '', inspectSignature = '';
const cockpitPolarityOverrides = new Map();
let cockpitPrefRev = 0, lastCockpitRunRef = null, lastCockpitStateKey = '', runDomDeferred = false;
let runViewRequest=null, runViewFailure=null;
const runViewTimeout=25000;
const PLATFORM_POLL_MS = 30000, TERMINAL_RUN_POLL_MS = 30000;
let lastPlatformReadAt = 0, lastRunWorkspacePollAt = 0, platformOffline = false;
const API_ETAG_MAX = 64;
const apiEtagCache = new Map();
const API_ETAG_SKIP = new Set(['spaces']);
function apiEtagEligible(url, data, noCache) {
  if (data !== undefined || noCache) return false;
  const base = String(url || '').split('?')[0];
  return !API_ETAG_SKIP.has(base);
}
function apiEtagStore(key, etag, value) {
  if (apiEtagCache.has(key)) apiEtagCache.delete(key);
  apiEtagCache.set(key, {etag, data: value});
  if (apiEtagCache.size > API_ETAG_MAX) {
    const oldest = apiEtagCache.keys().next().value;
    apiEtagCache.delete(oldest);
  }
}
function clearApiEtagCache() { apiEtagCache.clear(); }
const time = t => new Date(t * 1000).toLocaleTimeString('zh-CN', {hour12:false});
const nodeLabel = id => run?.loop_definition.nodes[id]?.label || id;
const taskNode = (t, r=run) => (t?.contract_id && r?.historical_contracts?.[t.contract_id]) || r?.loop_definition?.nodes?.[t?.spec?.node] || null;
const attemptNode = (a, r=run) => (a?.contract_id && r?.historical_contracts?.[a.contract_id]) || r?.loop_definition?.nodes?.[a?.node] || null;
const attemptRecords = (a, r=run) => (a?.contract_id && r?.historical_contracts?.[a.contract_id]?.records) || r?.loop_definition?.records || {};
async function api(url, data, {signal, timeout, noCache} = {}) {
  const timer = timeout && typeof AbortSignal?.timeout === 'function' ? AbortSignal.timeout(timeout) : null;
  const effective = signal && timer && typeof AbortSignal?.any === 'function' ? AbortSignal.any([signal, timer]) : (signal || timer || undefined);
  const useEtag = apiEtagEligible(url, data, noCache);
  const cacheKey = useEtag ? String(url || '') : '';
  const cached = useEtag ? apiEtagCache.get(cacheKey) : null;
  const request = data === undefined
    ? {signal: effective, ...(cached?.etag ? {headers: {'If-None-Match': cached.etag}} : {})}
    : {signal: effective, method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)};
  const response = await fetch('/api/' + url, request);
  if (response.status === 304 && cached) {
    apiEtagStore(cacheKey, response.headers?.get?.('etag') || cached.etag, cached.data);
    return cached.data;
  }
  if (!response.ok){
    if (useEtag && response.status === 404) apiEtagCache.delete(cacheKey);
    const result=await response.json().catch(()=>null);
    const error=new Error(result?.error?.message || result?.error || `请求失败（HTTP ${response.status}）`);
    error.status=response.status;
    throw error;
  }
  const parsed = await response.json();
  const etag = response.headers?.get?.('etag');
  if (useEtag && etag) apiEtagStore(cacheKey, etag, parsed);
  return parsed;
}
function dismissToast(message){
  if(toast.current!==message)return;
  const el=$('toast');
  if(el){
    if(typeof el.hidePopover==='function'){try{el.hidePopover();}catch{}}
    if(el.style)el.style.display='none';
  }
  toast.current=null;
}
function toast(message,timeout=5500){
  const notice=Symbol();
  toast.current=notice;
  const el=$('toast');
  if(el){
    el.textContent=message;
    if(typeof el.showPopover==='function'){
      try{
        if(typeof el.hidePopover==='function'){try{el.hidePopover();}catch{}}
        if(el.style)el.style.display='';
        el.showPopover();
      }catch{
        if(el.style)el.style.display='block';
      }
    }else if(el.style){
      el.style.display='block';
    }
  }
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
  return {tab:activeTab,task:activeTab==='task-history'&&activeLens==='topology'&&taskNeedsDetail(selectedTask)?selectedTask:''};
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
  const prevRun=run;
  request.promise=fetchRunView(path,controller).then(value=>{
    if(!current())return;
    lastRunWorkspacePollAt=Date.now();
    const hadError=Boolean(runViewFailure);
    runViewFailure=null;
    if(value===prevRun&&!hadError&&!runDomDeferred){
      if(typeof RunCockpit!=='undefined'&&typeof RunCockpit.refreshLiveTimers==='function'){
        RunCockpit.refreshLiveTimers($('workspace'));
      }
      return;
    }
    run=value;renderRun({preserveSelection:true});
  }).catch(async error=>{
    if(!current()||controller.signal.aborted&&error.name!=='TimeoutError')return;
    if(error.status===404){
      run=null;selected=null;lastCockpitRunRef=null;runDomDeferred=false;await navigateTo({type:'run-list'});return;
    }
    runViewFailure={path,serial,message:error.message};
    renderInspect({preserveSelection:true});
  })
    .finally(()=>{if(runViewRequest===request)runViewRequest=null;});
  runViewRequest=request;
  return request.promise;
}
function showPage() {
  $('settings-page').hidden=page!=='settings';
  if($('settings-body'))$('settings-body').hidden=page!=='settings';
  const settingsTab=activeRoute.tab||'general';
  document.querySelectorAll('[data-settings-tab]').forEach(el=>{
    const active=page==='settings'&&el.dataset.settingsTab===settingsTab;
    el.classList.toggle('active',active);
    if(active)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current');
  });
  $('resources-page').hidden=page!=='resources';
  $('workspace').hidden = page !== 'runs' || !run;
  $('runs-page').hidden=page!=='run-list';
  $('work-overview-page').hidden=page!=='overview';
  $('timelines-page').hidden=page!=='timelines';
  $('timeline-page').hidden=page!=='timeline';
  if($('compare-page'))$('compare-page').hidden=page!=='compare';
  const inWork=['overview','timelines','timeline','compare','run-list','runs'].includes(page);
  $('workbench-header').hidden=!inWork;
  $('workbench-header').classList.toggle('workbench-detail',page==='timeline'||page==='runs');
  $('workbench-nav').classList.toggle('active',inWork);
  const tab=['timelines','timeline','runs','run-list'].includes(page)?'tasks':page;
  document.querySelectorAll('[data-work-tab]').forEach(el=>{
    el.classList.toggle('active',el.dataset.workTab===tab);
    if(el.dataset.workTab===tab)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current');
  });
  $('rsi-page').hidden=page!=='rsi';
  if($('evals-page'))$('evals-page').hidden=page!=='evals';
  $('loop-parent').hidden=!['catalog','rsi','evals','resources'].includes(page);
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
async function refresh({initialBoot=false,background=false,forcePlatform=false}={}) {
  if(!initialBoot){
    if(page==='rsi')safely(()=>refreshAssignments(!background));
    if(page==='editor'&&activeRoute.tab==='review'&&typeof refreshLoopReviewStatus==='function')safely(()=>refreshLoopReviewStatus(!background));
    if(page==='timeline')safely(()=>refreshObservations(!background));
    if(page==='timelines')safely(()=>showWorkLibrary(background));
    if(page==='compare')safely(()=>showComparePage(activeRoute,background));
    if(page==='overview')refreshWorkOverview(!background);
  }
  if (loading) return;
  loading = true;
  try {
    if(!initialBoot&&page==='run-list')await refreshRunLibrary({preserveSelection:true,background});
    if(!initialBoot&&selected&&page==='runs'){
      const isTerminalRun=Boolean(run&&(run.superseded_by||['completed','terminated','continued'].includes(run.status)));
      if(!background||!isTerminalRun||Date.now()-lastRunWorkspacePollAt>=TERMINAL_RUN_POLL_MS){
        await refreshRunWorkspace();
      }
    }
    const needPlatform=initialBoot||forcePlatform||!background||platformOffline
      ||(page==='settings'&&(activeRoute.tab||'general')==='general')
      ||(Date.now()-lastPlatformReadAt>=PLATFORM_POLL_MS);
    if(needPlatform){
      const platform=await api('platform'),power=platform.keep_awake;
      lastPlatformReadAt=Date.now();
      platformOffline=false;
      if(platform.space&&$('space-current'))$('space-current').textContent=platform.space==='team'?'团队平台':'本地平台';
      if(!$('platform-version'))document.querySelector('.topbar').insertAdjacentHTML('beforeend','<small id="platform-version" class="muted"></small>');
      document.querySelector('.brand .version').textContent=platform.service?platform.service.version:'';
      const verEl = $('platform-version');
      verEl.textContent = platform.service ? `${formatVersion(platform.service.version)}${platform.service.restart_required ? ' · 需重启' : ''}` : '';
      verEl.title = platform.service ? `${formatVersion(platform.service.version)} · build ${platform.service.build}${platform.service.restart_required ? '（源码已更新，服务需重启）' : ''}` : '';
      renderPower(power);
    }
    $('engine-status').textContent = '服务在线';
    if(!initialBoot)showPage();
  } catch (error) { platformOffline = true; $('engine-status').textContent = '连接断开，重连中…';$('platform-power').className='platform-power unprotected';$('platform-power-status').textContent='暂时连不上后台服务，正在重连…';$('platform-power-switch').disabled=true; }
  finally { loading = false; }
}
async function selectRun(id) {
  await navigateTo({type:'run',id});
}
function pickPriorityTaskForTopology(value){
  const tasks=Object.values(value?.tasks||{});
  if(!tasks.length)return null;
  const attempts=new Map((value.executions||[]).map(e=>[e.id,e]));
  const heldTask=(value.hook_firings||[]).find(f=>f.status==='held'&&f.tasks&&value.tasks[f.tasks])?.tasks;
  if(heldTask)return heldTask;
  const prio=[
    t=>['fault','stale','approval','waiting_user','unresolved'].includes(t.status)||attempts.get(t.execution_id)?.observation_error,
    t=>t.status==='waiting'&&Number(attempts.get(t.execution_id)?.check_error_count)>0,
    t=>['executing','waiting','decision'].includes(t.status),
    t=>t.status==='completed'&&t.spec?.node!=='$flow_agent',
  ];
  for(const match of prio){
    const hit=tasks.find(match);
    if(hit)return hit.id;
  }
  return tasks[0]?.id||null;
}

function setRunLens(lens,{syncRoute=true,focusTask=false}={}){
  const next=['cockpit','topology','journal'].includes(lens)?lens:'cockpit';
  activeLens=next;
  activeTab='task-history';
  const focusedGraphNode=typeof selectedGraphNode==='string'?selectedGraphNode:null;
  if(next==='topology'&&!selectedTask&&!focusedGraphNode&&run){
    selectedTask=pickPriorityTaskForTopology(run);
  }
  inspectSignature='';
  if(syncRoute&&page==='runs'&&run){
    const route={type:'run',id:run.id,...(next==='topology'&&selectedTask?{task:selectedTask}:{}),...(next!=='cockpit'?{lens:next}:{})};
    activeRoute=route;
    history.replaceState(history.state??null,'',routeHash(route));
  }
  if(run){
    renderRun({preserveSelection:true});
    if(next==='topology')requestAnimationFrame(()=>{
      if(typeof sizeTaskGraph==='function')sizeTaskGraph();
      if(selectedTask&&run?.tasks?.[selectedTask]&&typeof revealRunTask==='function')revealRunTask(selectedTask,true,{scrollDetail:focusTask});
    });
  }
}

function syncRunWorkspaceLayout(){
  const main=document.querySelector('#workspace .tasks-main');
  const viewEl=$('run-cockpit-view');
  const utilityOpen=activeTab!=='task-history';
  if(main)main.hidden=!utilityOpen&&activeLens!=='topology';
  if(viewEl)viewEl.hidden=utilityOpen;
}

function renderRunCockpit(preserveSelection=false){
  const barEl=$('run-cockpit-bar'), viewEl=$('run-cockpit-view');
  if(!barEl||!viewEl||!run||typeof RunCockpit==='undefined')return false;
  const utilityTabActive=activeTab!=='task-history';
  const currentTaskOrder=typeof taskOrder==='string'?taskOrder:'graph';
  const focusedGraphNode=currentTaskOrder==='graph'&&typeof selectedGraphNode==='string'?selectedGraphNode:null;
  const openRoundsKey=typeof expandedRounds!=='undefined'&&expandedRounds instanceof Set?[...expandedRounds].sort().join(','):'';
  const showOriginsFlag=typeof showTaskOrigins==='boolean'?showTaskOrigins:false;
  const isGraphFiltered=Boolean((typeof filterNode!=='undefined'&&filterNode)||(typeof taskStatus==='string'&&taskStatus)||(typeof taskSearch==='string'&&taskSearch.trim()));
  const stateKey=`${activeLens}|${currentTaskOrder}|${selectedTask||''}|${focusedGraphNode||''}|${openRoundsKey}|${showOriginsFlag}|${isGraphFiltered}|${cockpitFocusedRound}|${cockpitMetric}|${utilityTabActive}|${cockpitPrefRev}`;
  if(run===lastCockpitRunRef&&stateKey===lastCockpitStateKey){
    if(typeof RunCockpit.refreshLiveTimers==='function')RunCockpit.refreshLiveTimers($('workspace'));
    syncRunWorkspaceLayout();
    return false;
  }
  const model=RunCockpit.adaptRunToCockpit(run,{
    selectedMetric:cockpitMetric,
    polarityOverrides:cockpitPolarityOverrides,
  });
  const state={
    lens:activeLens,
    selectedTask,
    selectedGraphNode:focusedGraphNode,
    expandedRounds:typeof expandedRounds!=='undefined'&&expandedRounds instanceof Set?expandedRounds:new Set(),
    showTaskOrigins:showOriginsFlag,
    filtered:isGraphFiltered,
    focusedRound:cockpitFocusedRound,
    showSubscription:true,
    utilityTabActive,
  };
  const barHtml=RunCockpit.renderCockpitBar(model,state);
  const viewHtml=RunCockpit.renderCockpitView(model,state);
  RunCockpit.patchDOM(barEl,barHtml,{preserveSelection});
  if(!utilityTabActive)RunCockpit.patchDOM(viewEl,viewHtml,{preserveSelection});
  const deferred=barEl.lastMarkup!==barHtml||(!utilityTabActive&&viewEl.lastMarkup!==viewHtml);
  if(!deferred){
    lastCockpitRunRef=run;
    lastCockpitStateKey=stateKey;
  }
  RunCockpit.bindCockpit($('workspace'),{
    getRunId:()=>run?.id||'',
    onLensChange:lens=>setRunLens(lens),
    onMetricChange:key=>{cockpitMetric=key;cockpitPrefRev++;renderRunCockpit(false);},
    onFlipPolarity:(key,curLower,scopeId)=>{
      const sKey=scopeId?`${scopeId}::${key}`:key;
      cockpitPolarityOverrides.set(sKey,!curLower);
      cockpitPrefRev++;
      renderRunCockpit(false);
    },
    onFocusTask:taskId=>{
      if(!run?.tasks?.[taskId])return;
      const fromOtherLens=activeLens!=='topology';
      if(typeof selectedGraphNode!=='undefined')selectedGraphNode=null;
      selectedTask=taskId;
      setRunLens('topology',{focusTask:fromOtherLens});
    },
    onFocusGraphNode:nodeId=>{
      if(typeof taskOrder!=='undefined')taskOrder='graph';
      filterNode=null;
      if(typeof taskRound!=='undefined')taskRound='';
      if(typeof taskSearch!=='undefined')taskSearch='';
      if(typeof taskStatus!=='undefined')taskStatus='';
      if(typeof selectedGraphNode!=='undefined')selectedGraphNode=nodeId||null;
      selectedTask=null;
      if(typeof syncRunTaskRoute==='function')syncRunTaskRoute();
      inspectSignature='';renderInspect();renderRunCockpit(true);
      if(nodeId&&typeof graphElement==='function'&&typeof positionGraph==='function'){
        requestAnimationFrame(()=>positionGraph(graphElement('data-round-node',nodeId),null,false,{nearestVertical:true}));
      }
    },
    onExpandRound:roundKey=>{
      if(!roundKey||typeof expandedRounds==='undefined')return;
      if(typeof taskOrder!=='undefined')taskOrder='graph';
      expandedRounds.add(roundKey);
      if(typeof rememberRounds==='function')rememberRounds();
      inspectSignature='';renderInspect();renderRunCockpit(true);
    },
    onClearTopologyFocus:()=>{
      if(typeof selectedGraphNode!=='undefined')selectedGraphNode=null;
      selectedTask=null;
      if(typeof syncRunTaskRoute==='function')syncRunTaskRoute();
      inspectSignature='';renderInspect();renderRunCockpit(true);
    },
    onFocusRound:roundKey=>{
      cockpitFocusedRound=roundKey;
      cockpitPrefRev++;
      renderRunCockpit(false);
      requestAnimationFrame(()=>{
        const target=viewEl.querySelector(`[data-cockpit-round="${CSS.escape(roundKey)}"]`);
        if(target){
          if(target.tagName==='DETAILS')target.open=true;
          target.scrollIntoView({block:'center',behavior:scrollBehavior()});
        }
      });
    },
    onMutated:()=>refresh(),
  });
  syncRunWorkspaceLayout();
  return deferred;
}

function renderRun({preserveSelection=false}={}) {
  updateNavigationUI();
  const loopName=run.loop_definition.name||run.loop_definition.id;
  const metadata={
    'run-title':run.title??'',
    'run-key':formatVersion(run.loop_definition.version),
    'run-id':run.id+' · '+(run.created_by||'未署名')+(run.archived_at?' · 已归档':''),
  };
  let deferred=false;
  for(const [id,text] of Object.entries(metadata)){
    const field=$(id);
    if(field&&field.textContent!==text){
      if(preserveSelection&&hasTextSelection(field))deferred=true;
      else field.textContent=text;
    }
  }
  $('run-key').title=loopName;
  const statusEl=$('run-status'),statusHtml=badge(run.status);
  updateMarkup(statusEl,statusHtml,preserveSelection);
  if(statusEl&&statusEl.lastMarkup!==statusHtml)deferred=true;
  if($('archive-run'))$('archive-run').textContent=run.archived_at?'取消归档':'归档';
  const simulation = run.simulation ?? Object.values(run.implementations).some(entry => Object.values(implementationOptions(entry)).some(b => b.kind === 'mock' || b.simulation));
  $('simulation-label').hidden = !simulation;
  const ended = ['completed','terminated','continued'].includes(run.status);
  $('pause-run').textContent = run.status === 'paused' ? '▷ 恢复' : 'Ⅱ 暂停';
  $('pause-run').hidden = $('stop-run').hidden = Boolean(run.superseded_by);
  $('pause-run').disabled = $('stop-run').disabled = ended;
  if(renderRunCockpit(preserveSelection))deferred=true;
  if(renderTimelineSettings(preserveSelection))deferred=true;
  const inspectInputFocused=['TEXTAREA','INPUT','SELECT'].includes(document.activeElement?.tagName)&&Boolean(document.activeElement.closest?.('#inspect'));
  if(inspectInputFocused){
    if(preserveSelection)deferred=true;
  }else if(renderInspect({preserveSelection})===false){
    deferred=true;
  }
  if(loadSettings(preserveSelection))deferred=true;
  runDomDeferred=deferred;
  return !deferred;
}
function loadSettings(preserveSelection){
  const markup=`${['running','paused'].includes(run.status)&&!run.superseded_by?'<label><input type="checkbox" id="follow-loop-updates" '+(run.follow_loop_updates?'checked':'')+'> 自动应用此 Loop 的新版本</label>':''}<p>目标和约束保存在所属 Timeline 中，可在对话中让 Agent 调整。</p>${run.timeline_id?'<button data-work-timeline="'+esc(run.timeline_id)+'">查看所属 Timeline</button>':''}${run.settings.objective?`<h3>目标</h3><p>${esc(run.settings.objective)}</p>`:''}${run.settings.constraints?`<h3>约束</h3><p>${esc(run.settings.constraints)}</p>`:''}`;
  const policy=run.recovery;
  const repair=policy&&!run.superseded_by?`<fieldset><legend>故障处理 · 本 Run</legend>
    <label><input id="run-view-repair" type="checkbox" ${['agent_view','agent_view_and_tasks'].includes(policy.mode)?'checked':''} ${policy.loop_owned?'disabled':''}> 观测视图写入失败时，让 Agent 尝试恢复</label>
    <label><input id="run-task-review" type="checkbox" ${['agent_tasks','agent_view_and_tasks'].includes(policy.mode)?'checked':''} ${policy.loop_owned?'disabled':''}> 业务节点失败时，让 Agent 只读诊断，不重新提交</label>
    <p class="small muted">${policy.loop_owned?'此 Run 已由 Loop 自行恢复。':'只重新发布已验证的计算结果，不重跑节点或脚本。'}</p>
    ${!policy.guardian?.active||!policy.guardian?.agent?'<p class="small recovery-warning">独立监护未在线或未配置 Agent，不能保证自动处理。</p>':''}
    <label>故障通知 <select id="run-view-notify"><option value="existing">沿用现有订阅</option><option value="immediate" ${policy.notify==='immediate'?'selected':''}>立即通知</option><option value="unverified" ${policy.mode==='off'?'disabled':''} ${policy.notify==='unverified'?'selected':''}>未恢复或需人工时通知</option></select></label>
    ${policy.latest?`<p>最近事件：${esc(policy.latest.name)} · ${esc(policy.latest.detail)}</p>`:''}</fieldset>`:'';
  const settingsEl=$('run-settings-readonly'),fullMarkup=markup+repair;
  updateMarkup(settingsEl,fullMarkup,preserveSelection);
  return Boolean(settingsEl&&settingsEl.lastMarkup!==fullMarkup);
}
function runViewErrorHTML(message){
  return `<div class="notice run-view-error" role="alert"><span>${esc(message)}</span><button data-retry-run-view>重试</button></div>`;
}
function renderInspect({preserveSelection=false}={}) {
  const wanted=visibleRunView();
  const path=runWorkspacePath(run.id,wanted);
  if(runViewRequest&&(runViewRequest.path!==path||runViewRequest.serial!==navigationSerial))runViewRequest.controller.abort();
  if(preserveSelection&&hasTextSelection($('inspect')))return false;
  const error=runViewFailure?.path===path&&runViewFailure.serial===navigationSerial?runViewFailure.message:'';
  const ready=!run.workspace_view||Object.keys(wanted).every(key=>run.workspace_view[key]===wanted[key]);
  const issues=runAttentionItems(run);
  $('run-task-count').textContent=issues.length||'';
  document.querySelectorAll('.run-tabs [data-tab]').forEach(el=>{
    const selected=el.dataset.tab===activeTab;
    el.classList.toggle('selected',selected);
    el.setAttribute('aria-pressed',String(selected));
    if(el.dataset.tab==='tasks')el.hidden=!selected&&!issues.length;
    if(el.dataset.tab==='hooks')el.hidden=!selected&&!run.controls_available;
    if(el.dataset.tab==='activity')el.hidden=!selected;
  });
  syncRunWorkspaceLayout();
  const inspectEl=$('inspect');
  if(activeTab==='task-history'&&activeLens!=='topology'){
    setLoadingState(inspectEl,false);
    inspectSignature='';
    return;
  }
  if(activeTab==='hooks'&&typeof ensureNotificationChannelsLoaded==='function'&&typeof notificationChannelsLoaded!=='undefined'&&!notificationChannelsLoaded){
    ensureNotificationChannelsLoaded().then(()=>{
      if(page==='runs'&&activeTab==='hooks'){inspectSignature='';renderInspect({preserveSelection:true});}
    }).catch(()=>{});
  }
  const signature = JSON.stringify([run.id,filterNode,wanted,ready,error,run.executions,run.changed_tasks,run.settings.revision,run.tasks,run.agent_sessions,run.task_dependencies,run.agent_tasks,run.task_dispositions,run.notifications,run.events,run.hook_firings,run.controls_available,run.history,run.history_total]);
  if(inspectSignature===signature)return;inspectSignature=signature;
  const detailError=!ready&&wanted.task?error:'';
  const nextViewKey=`${run.id}::${activeTab}`;
  if(!ready&&activeTab!=='task-history'){
    if(error){
      setLoadingState(inspectEl,false);
      if(inspectEl.dataset)inspectEl.dataset.viewKey='';
      inspectEl.innerHTML=runViewErrorHTML(error);
    }else if(inspectEl.dataset?.viewKey===nextViewKey&&hasRenderedContent(inspectEl)){
      setLoadingState(inspectEl,true);
    }else{
      setLoadingState(inspectEl,false);
      if(inspectEl.dataset)inspectEl.dataset.viewKey='';
      inspectEl.innerHTML='<p class="empty-inline" role="status">正在读取…</p>';
    }
    if(!error)safely(refreshRunWorkspace);
    return;
  }
  setLoadingState(inspectEl,false);
  const content=renderRunPanel(activeTab,issues,detailError);
  if(inspectEl.dataset)inspectEl.dataset.viewKey=nextViewKey;
  inspectEl.innerHTML=(error&&!detailError?runViewErrorHTML(error):'')+content;
  if(!ready&&!error)safely(refreshRunWorkspace);
}

document.addEventListener('click',event=>safely(async()=>{
  const button=event.target.closest('button'); if(!button)return;
  if(button.classList.contains('close-dialog')){button.closest('dialog').close();return;}
  const d=button.dataset;
  if(d.run){await selectRun(d.run);return;}
  if(d.node){filterNode=d.node;activeLens='topology';activeTab='task-history';inspectSignature='';renderRun();return;}
  if(d.tab){
    const menu=button.closest('.run-menu');
    if(menu)menu.open=false;
    if(d.tab==='task-history'){setRunLens('topology');return;}
    activeTab=d.tab;
    renderRunCockpit(true);renderInspect();
    if(menu||button.closest('#attention')||button.closest('#run-cockpit-view')){
      scrollIntoViewIfNeeded(document.querySelector('.run-tabs'),{block:'nearest',smooth:true});
    }
    return;
  }
  if(d.retryRunView!==undefined){runViewFailure=null;renderInspect();await refreshRunWorkspace();return;}
  const runId=run?.id;
  switch(button.id){
    case 'loop_definitions-nav':await navigateTo({type:'catalog'});break;
    case 'clear-filter':filterNode=null;renderInspect();break;
    case 'node-contract':$('detail-title').textContent=nodeLabel(filterNode)+' · Contract';$('detail-content').innerHTML=`<pre>${esc(pretty(run.loop_definition.nodes[filterNode]))}</pre>`;$('detail-dialog').showModal();break;
    case 'pause-run':await withButtonBusy(button,async()=>{await api(`runs/${runId}/command`,{action:run.status==='paused'?'resume':'pause'});await refresh();},{syncDisabled:()=>['completed','terminated','continued'].includes(run?.status)});break;
    case 'stop-run':if(confirm('确定要终止这次 Run 吗？终止后将停止后续推进，但已触发的外部任务不会被撤销。'))await withButtonBusy(button,async()=>{await api(`runs/${runId}/command`,{action:'terminate'});await refresh();},{syncDisabled:()=>['completed','terminated','continued'].includes(run?.status)});break;
  }
}));

const NON_BACKDROP_DISMISS_DIALOGS=new Set(['run-graph-dialog','reader-flow-dialog','terminal-dialog']);
function isDialogBackdropHit(dialog,event){
  if(!dialog||dialog.tagName!=='DIALOG'||!dialog.open)return false;
  if(NON_BACKDROP_DISMISS_DIALOGS.has(dialog.id))return false;
  if(event.target!==dialog)return false;
  const rect=dialog.getBoundingClientRect?.();
  if(!rect||(!rect.width&&!rect.height))return false;
  return event.clientX<rect.left||event.clientX>rect.right||event.clientY<rect.top||event.clientY>rect.bottom;
}
let dialogBackdropDown=null;
document.addEventListener('pointerdown',event=>{
  const dlg=event.target?.tagName==='DIALOG'?event.target:null;
  dialogBackdropDown=event.button===0&&isDialogBackdropHit(dlg,event)?dlg:null;
});
document.addEventListener('click',event=>{
  const downDlg=dialogBackdropDown;
  dialogBackdropDown=null;
  if(downDlg&&event.target===downDlg&&isDialogBackdropHit(downDlg,event)){downDlg.close();return;}
  const menu=document.querySelector?.('details.run-menu[open]');
  if(menu&&!menu.contains(event.target))menu.open=false;
});
document.addEventListener('keydown',event=>{
  if(event.key!=='Escape'||document.querySelector?.('dialog[open]'))return;
  const menu=document.querySelector?.('details.run-menu[open]');
  if(menu){
    menu.open=false;
    menu.querySelector?.('summary')?.focus({preventScroll:true});
  }
});

let catalogLoadedWithEvals=false,catalogLoadSerial=0,catalogEvalStats=new Map();
let editorMetaLoaded=false,editorMetaPromise=null,catalogSummaryPromise=null;
async function ensureEditorMeta(){
  if(editorMetaLoaded)return;
  if(editorMetaPromise)return editorMetaPromise;
  editorMetaPromise=Promise.all([api('agent-prompts'),api('lifecycles')]).then(([prompts,lifecycles])=>{
    promptDefaults=prompts;
    lifecycleTemplates=lifecycles;
    editorMetaLoaded=true;
  }).catch(error=>{
    editorMetaPromise=null;
    throw error;
  });
  return editorMetaPromise;
}
async function ensureCatalogSummary(){
  if(catalog.length)return catalog;
  if(catalogSummaryPromise)return catalogSummaryPromise;
  catalogSummaryPromise=api('catalog?include_archived=false&summary=true').then(cat=>{
    if(!catalog.length)catalog=cat;
    return catalog;
  }).finally(()=>{catalogSummaryPromise=null;});
  return catalogSummaryPromise;
}
let lastCatalogQuery='';
function renderCatalogCards({preserveSelection=false}={}){
  const box=$('catalog-cards');
  if(!box)return;
  const query=$('catalog-query')?.value||'';
  const html=typeof renderCatalogCardsHTML==='function'
    ?renderCatalogCardsHTML(catalog,catalogEvalStats,query)
    :(catalog.map(item=>libraryCard(item,catalogEvalStats.get(item.loop_definition.id))).join('') || '<p class="empty-inline">还没有安装任何 Loop。可以导入 .loop.zip 包，或直接在对话中让 Agent 为你创建。</p>');
  const queryChanged=query!==lastCatalogQuery;
  lastCatalogQuery=query;
  if(queryChanged){
    box.innerHTML=html;box.lastMarkup=html;
  }else{
    patchPreservingState(box,html,{preserveSelection});
  }
}
async function loadCatalog({includeEvals=true}={}){
  const withEvals=includeEvals!==false,serial=++catalogLoadSerial;
  const includeArchived=String(!!$('show-archived-loops')?.checked);
  const [cat,evalCases,evalRuns]=await Promise.all([
    api('catalog?include_archived='+includeArchived+'&summary=true'),
    withEvals&&typeof platformCall==='function'?platformCall('check_loop',{mode:'eval_cases',operation:'list',limit:200}).catch(()=>null):null,
    withEvals&&typeof platformCall==='function'?platformCall('check_loop',{mode:'eval_cases',operation:'list_runs',limit:50}).catch(()=>null):null,
    typeof loadDraftCards==='function'?loadDraftCards():null,
  ]);
  if(serial<catalogLoadSerial&&catalogLoadedWithEvals&&!withEvals)return;
  catalog=cat;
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
  renderCatalogCards();
}
document.addEventListener('input',event=>{
  if(event.target.id==='catalog-query')renderCatalogCards();
});
window.addEventListener('DOMContentLoaded',()=>safely(async()=>{
  const initialRoute=parseRoute(location.hash);
  await Promise.all([
    navigateTo(initialRoute,{replace:true,initial:true}),
    refresh({initialBoot:true,forcePlatform:true}),
  ]);
  setInterval(()=>{if(!document.hidden)refresh({background:true});},2500);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh({background:true});});
}));

document.addEventListener('change',event=>{
  if(['run-view-repair','run-task-review','run-view-notify'].includes(event.target.id)&&run){
    const id=run.id, view=$('run-view-repair').checked, tasks=$('run-task-review').checked;
    const mode=view?(tasks?'agent_view_and_tasks':'agent_view'):(tasks?'agent_tasks':'off');
    const notify=$('run-view-notify').value;
    $('run-view-repair').disabled=$('run-task-review').disabled=$('run-view-notify').disabled=true;
    safely(async()=>{try{await platformCall('control_run',{action:'submit_request',operation:'set_recovery',run_id:id,request_id:randomKey(),
      arguments:{mode,notify:mode==='off'&&notify==='unverified'?'existing':notify}});}finally{await refresh();}});
    return;
  }
  if(event.target.id!=='follow-loop-updates'||!run)return;
  const checkbox=event.target,follow=checkbox.checked,id=run.id;
  checkbox.disabled=true;
  safely(async()=>{
    try{await platformCall('control_run',{action:'submit_request',operation:'follow_loop_updates',request_id:randomKey(),run_id:id,arguments:{follow}});}
    catch(error){checkbox.checked=!follow;throw error;}
    finally{checkbox.disabled=false;await refresh();}
  });
});
