'use strict';
// Routes identify assets, draft editors and individual Runs; never mutate runtime state.
let activeRoute={type:'home'}, navigationSerial=0;
let pendingRunNavigation=null;
const editorSessions=new Map(),runReturns=new Map(),routeScroll=new Map();
function routeHash(route){
  if(route.type==='settings')return '#settings/'+(route.tab||'general');
  if(route.type==='communication')return '#communication/'+(route.tab||'agents');
  if(route.type==='overview'||route.type==='home')return '#work/overview';
  if(route.type==='needs')return routeHash({type:'goals',id:route.id})+'/needs';
  if(route.type==='goals')return '#work/goals'+[route.id,route.need].filter(Boolean).map(v=>'/'+encodeURIComponent(v)).join('');
  if(route.type==='timelines')return '#work/timelines';
  if(route.type==='timeline')return '#work/timelines/'+encodeURIComponent(route.id);
  if(route.type==='run-list')return '#work/runs'+(route.loopId?'/'+encodeURIComponent(route.loopId):'');
  if(route.type==='monitors')return '#work/monitors'+(route.group==='finished'?'/finished':'');
  if(route.type==='schedules')return '#work/schedules';
  if(route.type==='plans')return '#plans'+(route.id?'/'+encodeURIComponent(route.id):'');
  if(route.type==='rsi')return '#rsi';
  if(route.type==='resources')return '#resources'+(route.id?'/'+encodeURIComponent(route.id):'');
  if(route.type==='catalog')return '#loop_definitions';
  if(route.type==='loop')return '#loop/'+encodeURIComponent(route.key)+'/'+(route.tab || 'overview');
  if(route.type==='editor')return '#edit/'+encodeURIComponent(route.id)+(route.node?'/node/'+encodeURIComponent(route.node)+(route.implementation?'/implementation/'+encodeURIComponent(route.implementation):''):'');
  if(route.type==='run')return '#run/'+encodeURIComponent(route.id)+(route.task?'/task/'+encodeURIComponent(route.task):'');
  return '#';
}
function parseRoute(hash){
  const parts=hash.replace(/^#/,'').split('/');
  if(parts[0]==='settings')return {type:'settings',tab:Object.hasOwn(settingsLabels,parts[1])?parts[1]:'general'};
  if(parts[0]==='communication')return {type:'communication',tab:['agents','requests'].includes(parts[1])?parts[1]:'agents'};
  if(parts[0]==='work'){
    if(parts[1]==='goals'){
      if(parts[2]==='needs')return {type:'needs'};
      if(parts[3]==='needs')return {type:'needs',id:decodeURIComponent(parts[2])};
      return {type:'goals',id:decodeURIComponent(parts[2]||''),need:decodeURIComponent(parts[3]||'')};
    }
    if(parts[1]==='timelines'&&parts[2])return {type:'timeline',id:decodeURIComponent(parts[2])};
    if(parts[1]==='runs'&&parts[2])return {type:'run-list',loopId:decodeURIComponent(parts[2])};
    if(parts[1]==='monitors'&&parts[2]==='finished')return {type:'monitors',group:'finished'};
    const type={overview:'overview',timelines:'timelines',runs:'run-list',monitors:'monitors',schedules:'schedules'}[parts[1]];
    if(type)return {type};
  }
  if(!parts[0])return {type:'home'};
  if(parts[0]==='plans')return {type:'plans',id:decodeURIComponent(parts[1]||'')};
  if(parts[0]==='rsi')return {type:'rsi'};
  if(parts[0]==='resources')return {type:'resources',...(parts[1]?{id:decodeURIComponent(parts[1])}:{})};
  if(parts[0]==='loop_definitions'||parts[0]==='prepare')return {type:'catalog'};
  if(parts[0]==='loop')return {type:'loop',key:decodeURIComponent(parts[1] || ''),tab:['overview','flow','prepare'].includes(parts[2])?parts[2]:'overview'};
  if(parts[0]==='edit')return {type:'editor',id:decodeURIComponent(parts[1] || ''),...(parts[2]==='node'&&parts[3]?{node:decodeURIComponent(parts[3]),...(parts[4]==='implementation'&&parts[5]?{implementation:decodeURIComponent(parts[5])}:{})}:{})};
  if(parts[0]==='run'&&parts[1])return {type:'run',id:decodeURIComponent(parts[1]),...(parts[2]==='task'&&parts[3]?{task:decodeURIComponent(parts[3])}:{})};
  return {type:'home'};
}
function rememberEditor(){
  if(page!=='editor' || !editor)return;
  editor.routeId ||= editor.id || 'session-'+randomKey();
  editorSessions.set(editor.routeId,{editor,selection:editSelection});
}
function registerEditor(){
  editor.routeId ||= editor.id || 'session-'+randomKey();
  editor.returnTo ||= activeRoute.type==='editor'?{type:'catalog'}:structuredClone(activeRoute.type==='home'?{type:'catalog'}:activeRoute);
  editorSessions.set(editor.routeId,{editor,selection:null});
  return editor.routeId;
}
async function openRun(route){
  const request={target:routeHash(route),controller:new AbortController()};
  pendingRunNavigation=request;
  const notice=toast('正在打开运行详情…',0);
  try{
    return await fetchRunView(runWorkspacePath(route.id,{task:route.task}),request.controller);
  }finally{
    if(pendingRunNavigation===request)pendingRunNavigation=null;
    dismissToast(notice);
  }
}
async function navigateTo(route,{replace=false,external=false,capture=true}={}){
  if(route.type==='loop')route={type:'editor',id:route.key};
  if(pendingRunNavigation?.target===routeHash(route))return false;
  pendingRunNavigation?.controller.abort();
  pendingRunNavigation=null;
  const previous=activeRoute,serial=++navigationSerial;
  runViewRequest?.controller.abort();
  const fullscreenEditor=previous.type==='editor'&&$('reader-flow-dialog').open;
  const fullscreenRun=previous.type==='run'&&$('run-graph-dialog').open;
  const previousTop=fullscreenEditor?readerFlowPageTop:fullscreenRun?runGraphPageTop:window.scrollY;
  routeScroll.set(routeHash(previous),previousTop);
  if(page==='communication'&&route.type==='communication'){
    if(!external)history[replace?'replaceState':'pushState'](null,'',routeHash(route));
    activeRoute=structuredClone(route);showCommunicationTab(route.tab||'agents');updateNavigationUI();window.scrollTo(0,routeScroll.get(routeHash(route))||0);return true;
  }
  // Reading another node preserves the authored iframe and never writes the definition.
  if(capture&&page==='editor'&&route.type==='editor'&&route.id===previous.id&&route.id===editor?.routeId){
    if(route.node&&!Object.hasOwn(editor.loop_definition.nodes,route.node)){toast('节点已不存在，请重新选择。');if(external)history.replaceState(null,'',routeHash(previous));return false;}
    if(!external)history[replace?'replaceState':'pushState'](null,'',routeHash(route));
    activeRoute=structuredClone(route);editSelection=route.node?{node:route.node}:null;
    renderProperties();updateNavigationUI();
    const pane=editorPage.querySelector('.editor-right');pane.scrollTop=0;
    if(route.node&&window.matchMedia('(max-width: 1100px)').matches)pane.focus({preventScroll:true});
    return true;
  }
  if(capture&&page==='editor')rememberEditor();
  try{
    let session;
    if(route.type==='editor'){
      session=editorSessions.get(route.id);
      if(!session){session={editor:await loadReader(route.id),selection:null};editorSessions.set(route.id,session);}
    }
    if(route.type==='loop' && !catalog.some(c=>c.key===route.key))await loadCatalog();
    if(route.type==='loop' && !catalog.some(c=>c.key===route.key))throw new Error('找不到这个 Loop 版本，请返回 Loop 库。');
    const nextRun=route.type==='run'?await openRun(route):null;
    if(serial!==navigationSerial)return false;
    if(fullscreenEditor&&(route.type!=='editor'||previous.id!==route.id))setReaderFlowFullscreen(false,false);
    if($('run-graph-dialog').open&&(route.type!=='run'||route.id!==previous.id))setRunGraphExpanded(false,false);
    if(!external)history[replace?'replaceState':'pushState'](null,'',routeHash(route));
    activeRoute=structuredClone(route);
    if(route.type==='settings'){page='settings';await renderSettings(route.tab||'general');}
    else if(route.type==='communication'){page='communication';await renderCommunication();}
    else if(route.type==='overview'||route.type==='home'){page='overview';refreshWorkOverview(true);}
    else if(route.type==='needs'){page='needs';await showNeedsBoard(route);}
    else if(route.type==='goals'){page='goals';await showGoals(route);}
    else if(route.type==='timelines'){page='timelines';await showWorkLibrary();}
    else if(route.type==='timeline'){page='timeline';await showWorkTimeline(route.id);}
    else if(route.type==='plans'||route.type==='rsi'){page=route.type;await refreshAssignments(true);}
    else if(route.type==='run-list'){page='run-list';
      if(route.loopId){
        document.querySelectorAll('#runs-page input').forEach(el=>el.value='');
        document.querySelectorAll('#runs-page select').forEach(el=>el.selectedIndex=0);
        const el=$('runs-loop');if(![...el.options].some(o=>o.value===route.loopId))el.add(new Option(route.loopId,route.loopId));
        el.value=route.loopId;$('runs-archived').value='include';runOffset=0;
      }
      await refreshRunLibrary();}
    else if(route.type==='monitors'){page='monitors';selectMetricGroup(route.group||'active');refreshMonitoring(true);}
    else if(route.type==='schedules'){page='schedules';refreshSchedules();}
    else if(route.type==='resources'){page='resources';await openSharedResources(route,serial);}
    else if(route.type==='catalog'){page='catalog';await loadCatalog();}
    else if(route.type==='loop'){await openLoop(route.key);}
    else if(route.type==='editor'){
      editor=session.editor;if(route.node&&!Object.hasOwn(editor.loop_definition.nodes,route.node))throw new Error('节点已不存在，请返回草稿总览。');editSelection=route.node?{node:route.node}:null;page='editor';
      populateMeta();renderEditor();renderProperties();
    }else if(route.type==='run'){
      if(previous.type!=='run')runReturns.set(route.id,structuredClone(previous));
      if(previous.type!=='run'||previous.id!==route.id){document.querySelector('.run-menu').open=false;taskOrder='graph';taskRound='';restoreRounds(route.id);}
      if(previous.type!=='run'||previous.id!==route.id||previous.task!==route.task||route.task){
        if(route.task){taskOrder=nextRun.tasks[route.task]?.origin?.flow_agent?'time':'graph';taskRound='';}
        selectedTask=route.task || null;activeTab='task-history';taskStatus='';taskSearch='';inspectSignature='';
      }
      selected=route.id;run=nextRun;settingsBase=null;filterNode=null;page='runs';renderRun();
    }else{page='overview';refreshWorkOverview(true);}
    if(serial!==navigationSerial)return false;
    showPage();
    updateNavigationUI();
    window.scrollTo(0,routeScroll.get(routeHash(route))||0);
    if(page==='runs')requestAnimationFrame(()=>{
      if(serial!==navigationSerial)return;
      sizeTaskGraph();
      if(route.task&&nextRun.tasks[route.task])revealRunTask(route.task);
    });
    return true;
  }catch(error){
    if(serial!==navigationSerial)return false;
    if(external){activeRoute={type:'catalog'};history.replaceState(null,'','#loop_definitions');page='catalog';showPage();updateNavigationUI();}
    toast(route.type==='run'?'无法打开运行详情 · '+error.message:error.message);return false;
  }
}
function navLink(route,label){return `<a href="${esc(routeHash(route))}" data-route-link>${esc(label)}</a>`;}

function updateNavigationUI(){
  $('run-list').querySelectorAll('[data-run]').forEach(b=>b.classList.toggle('chosen',page==='runs'&&b.dataset.run===selected));
  $('settings-nav').classList.toggle('active',page==='settings');
  $('resources-nav').classList.toggle('active',page==='resources');
  $('communication-nav').classList.toggle('active',page==='communication');
  const inGoals=page==='goals'||page==='needs';
  $('goals-nav').classList.toggle('active',inGoals);
  if(inGoals){
    for(const link of document.querySelectorAll('[data-goal-tab]')){
      const type=link.dataset.goalTab;
      link.href=routeHash({type,id:activeRoute.id});
      link.classList.toggle('active',type===page);
      if(type===page)link.setAttribute('aria-current','page');else link.removeAttribute('aria-current');
    }
  }
  const workPage=['overview','timelines','timeline','run-list','runs','monitors','schedules'].includes(page);
  const crumbs=workPage?[navLink({type:'overview'},'工作台')]:page==='settings'?['设置']:page==='communication'?['Agent 通信']:page==='resources'?(activeRoute.id?[navLink({type:'resources'},'共享资源'),esc($('shared-resource-title')?.textContent||activeRoute.id)]:['共享资源']):[navLink({type:'catalog'},'Loop 库')];
  if(page==='plans')crumbs.splice(0,crumbs.length,'规划托管');
  else if(page==='rsi')crumbs.splice(0,crumbs.length,navLink({type:'catalog'},'Loop'),'RSI for loop');
  else if(page==='settings')crumbs.push(settingsLabels[activeRoute.tab||'general']);
  else if(page==='communication'){crumbs.push({agents:'Agent',requests:'协作请求'}[activeRoute.tab||'agents']);}
  else if(page==='needs'){
    crumbs.splice(0,crumbs.length,navLink({type:'goals'},'协作目标'));
    if(activeRoute.id)crumbs.push(navLink({type:'goals',id:activeRoute.id},$('board-goal').selectedOptions[0]?.text||activeRoute.id));
    crumbs.push('需求看板');
  }
  else if(page==='goals'){crumbs.splice(0,crumbs.length,activeRoute.id?navLink({type:'goals'},'协作目标'):'协作目标');if(activeRoute.id)crumbs.push(esc($('goals-title').textContent));}
  else if(page==='timelines'){crumbs.push('Timeline');}
  else if(page==='overview'){crumbs.push('总览');}
  else if(page==='timeline'){crumbs.push(navLink({type:'timelines'},'Timeline'));crumbs.push(esc($('timeline-title').textContent));}
  else if(page==='run-list'){crumbs.push('运行');}
  else if(page==='monitors'){crumbs.push('监控');}
  else if(page==='schedules'){crumbs.push('定时任务');}
  else if(page==='editor' && editor){
    if(editor.returnTo?.type==='loop')crumbs.push(navLink(editor.returnTo,'来源 Loop'));
    const title=editor.loop_definition.name||'草稿';
    crumbs.push(activeRoute.node?navLink({type:'editor',id:editor.routeId},title):esc(title));
    if(activeRoute.node)crumbs.push(navLink({type:'editor',id:editor.routeId,node:activeRoute.node},editor.loop_definition.nodes[activeRoute.node]?.label||activeRoute.node));
    if(activeRoute.implementation)crumbs.push(esc(activeRoute.implementation));
  }else if(page==='runs' && run){
    const asset={type:'loop',key:run.loop_key,tab:'overview'};
    const origin=runReturns.get(run.id);
    const fromTimeline=origin?.type==='timeline'&&origin.id===run.timeline_id;
    const latest=run.timeline?.active_run_id;
    crumbs.push(navLink({type:'run-list'},'运行'));
    updateMarkup($('run-navigation'),
      (origin&&!fromTimeline&&routeHash(origin)!==routeHash({type:'run-list'})?navLink(origin,'← 返回来源页面'):'')+
      (run.timeline_id?navLink({type:'timeline',id:run.timeline_id},fromTimeline?'← 返回 Timeline':'Timeline'):'')+
      navLink(asset,'Loop 定义')+
      (run.superseded_by&&latest&&latest!==run.id?navLink({type:'run',id:latest},'查看接续 Run'):''));
  }
  updateMarkup($('breadcrumbs'),crumbs.join('<span> / </span>'));
}
document.addEventListener('click',event=>{
  const link=event.target.closest('[data-route-link]');
  if(link && !event.ctrlKey && !event.metaKey && !event.shiftKey && event.button===0){event.preventDefault();safely(()=>navigateTo(parseRoute(link.hash)));}
});
window.addEventListener('hashchange',()=>safely(()=>navigateTo(parseRoute(location.hash),{external:true})));
