'use strict';
// Clean streamlined routing across the 3 core sections: Work, Loop, Settings.
let activeRoute={type:'home'}, navigationSerial=0;
let pendingRunNavigation=null;
const editorSessions=new Map(),runReturns=new Map(),historyScroll=new Map(),routeLastScroll=new Map();
let navKeySeq=0,activeNavKey='',displayedNavKey='',displayedHash='',lastKnownScrollY=0,pendingPreserveY=null,isApplyingRoute=false,targetRouteHash='';

if(typeof history!=='undefined'&&'scrollRestoration' in history){
  try{history.scrollRestoration='manual';}catch{}
}
function currentScrollY(){
  return typeof window!=='undefined'&&typeof window.scrollY==='number'&&Number.isFinite(window.scrollY)?window.scrollY:0;
}
function nextNavKey(){
  return 'nav-'+(++navKeySeq)+'-'+(typeof randomKey==='function'?randomKey().slice(0,8):Date.now().toString(36));
}
function currentNavKey(){
  const st=typeof history!=='undefined'?history.state:null;
  return st&&typeof st==='object'&&typeof st.navKey==='string'?st.navKey:'';
}
function stateWithNavKey(navKey){
  const base=typeof history!=='undefined'&&history.state&&typeof history.state==='object'?history.state:{};
  return {...base,navKey:navKey||base.navKey||nextNavKey()};
}
function scheduleAfterPaint(fn){
  if(typeof requestAnimationFrame==='function')requestAnimationFrame(fn);
  else fn();
}
function isSameViewContext(prev,next){
  if(!prev||!next)return false;
  const norm=r=>r.type==='home'?'overview':r.type;
  const pt=norm(prev),nt=norm(next);
  if(pt!==nt)return false;
  if(['overview','timelines','compare','evals','settings','rsi','run-list','catalog'].includes(nt))return true;
  if(['run','editor','timeline','resources'].includes(nt))return (prev.id||'')===(next.id||'');
  return false;
}
function classifyScrollMode({previous,next,fromPopstate=false,restoreScroll=false,initial=false}={}){
  const sameHash=Boolean(previous&&next&&routeHash(previous)===routeHash(next));
  if(fromPopstate)return 'restore';
  if(next?.focus&&(!sameHash||initial))return 'focus';
  if(initial)return 'none';
  if(restoreScroll)return 'restore';
  if(sameHash||isSameViewContext(previous,next))return 'preserve';
  return 'top';
}
function commitHistory(nextHash,{replace=false,external=false,sameHash=false,navKey=''}={}){
  if(typeof history==='undefined')return;
  if(external){
    if(navKey){activeNavKey=navKey;return;}
    const existing=currentNavKey();
    if(existing){activeNavKey=existing;return;}
    activeNavKey=nextNavKey();
    history.replaceState(stateWithNavKey(activeNavKey),'',nextHash);
    return;
  }
  if(replace||sameHash){
    activeNavKey=currentNavKey()||activeNavKey||nextNavKey();
    history.replaceState(stateWithNavKey(activeNavKey),'',nextHash);
    return;
  }
  activeNavKey=nextNavKey();
  history.pushState(stateWithNavKey(activeNavKey),'',nextHash);
}
if(typeof window!=='undefined'&&typeof window.addEventListener==='function'){
  window.addEventListener('scroll',()=>{
    if(isApplyingRoute)return;
    const y=currentScrollY();
    lastKnownScrollY=y;
    if(displayedNavKey)historyScroll.set(displayedNavKey,y);
    if(displayedHash)routeLastScroll.set(displayedHash,y);
  },{passive:true});
}

function routeHash(route){
  if(route.type==='settings')return '#settings/'+(route.tab||'general');
  if(route.type==='overview'||route.type==='home')return '#work/overview'+(route.filter?'?filter='+encodeURIComponent(route.filter):'');
  if(route.type==='timelines')return '#work/timelines'+(route.tag?'?tag='+encodeURIComponent(route.tag):'');
  if(route.type==='timeline'){
    const pairs=[];
    if(route.focus)pairs.push('focus='+encodeURIComponent(route.focus));
    if(route.lens&&route.lens!=='cockpit')pairs.push('lens='+encodeURIComponent(route.lens));
    return '#work/timelines/'+encodeURIComponent(route.id)+(pairs.length?'?'+pairs.join('&'):'');
  }
  if(route.type==='compare'){
    const pairs=[];
    if(route.tag)pairs.push('tag='+encodeURIComponent(route.tag));
    if(route.loopId)pairs.push('loop='+encodeURIComponent(route.loopId));
    if(route.timelines?.length)pairs.push('timelines='+route.timelines.map(encodeURIComponent).join(','));
    if(route.focus)pairs.push('focus='+encodeURIComponent(route.focus));
    return '#work/compare'+(pairs.length?'?'+pairs.join('&'):'');
  }
  if(route.type==='run-list')return '#work/runs'+(route.loopId?'/'+encodeURIComponent(route.loopId):'');
  if(route.type==='rsi')return '#rsi'+(route.loopId?'?loop='+encodeURIComponent(route.loopId):'');
  if(route.type==='evals'){
    const pairs=[];
    if(route.loopId)pairs.push('loop='+encodeURIComponent(route.loopId));
    if(route.tag)pairs.push('tag='+encodeURIComponent(route.tag));
    return '#evals'+(pairs.length?'?'+pairs.join('&'):'');
  }
  if(route.type==='resources')return '#resources'+(route.id?'/'+encodeURIComponent(route.id):'');
  if(route.type==='catalog')return '#loop_definitions';
  if(route.type==='loop')return '#loop/'+encodeURIComponent(route.key)+'/'+(route.tab || 'overview');
  if(route.type==='editor'){
    if(route.tab==='review')return '#edit/'+encodeURIComponent(route.id)+'/review'+(route.tag?'?tag='+encodeURIComponent(route.tag):'');
    return '#edit/'+encodeURIComponent(route.id)+(route.node?'/node/'+encodeURIComponent(route.node)+(route.implementation?'/implementation/'+encodeURIComponent(route.implementation):''):'');
  }
  if(route.type==='run'){
    const base='#run/'+encodeURIComponent(route.id)+(route.task?'/task/'+encodeURIComponent(route.task):'');
    const lens=route.lens&&['cockpit','topology','journal'].includes(route.lens)?route.lens:'';
    const wantLens=lens&&(route.task?lens!=='topology':lens!=='cockpit');
    const pairs=[];
    if(wantLens)pairs.push('lens='+encodeURIComponent(lens));
    if(route.focus)pairs.push('focus='+encodeURIComponent(route.focus));
    return base+(pairs.length?'?'+pairs.join('&'):'');
  }
  return '#work/overview';
}

function parseHashQuery(qs){
  const map={};
  if(!qs)return map;
  for(const part of qs.split('&')){
    if(!part)continue;
    const eq=part.indexOf('=');
    const key=decodeURIComponent((eq>=0?part.slice(0,eq):part).replace(/\+/g,' '));
    const val=decodeURIComponent((eq>=0?part.slice(eq+1):'').replace(/\+/g,' '));
    map[key]=val;
  }
  return map;
}

const validLens=v=>['cockpit','topology','journal'].includes(v)?v:'';

function parseRoute(hash){
  const raw=hash.replace(/^#/,'');
  const qIndex=raw.indexOf('?');
  const pathPart=qIndex>=0?raw.slice(0,qIndex):raw;
  const query=parseHashQuery(qIndex>=0?raw.slice(qIndex+1):'');
  const parts=pathPart.split('/');
  if(parts[0]==='settings')return {type:'settings',tab:Object.hasOwn(settingsLabels,parts[1])?parts[1]:'general'};
  if(parts[0]==='work'){
    if(parts[1]==='timelines'&&parts[2]){
      const lens=validLens(query.lens);
      return {type:'timeline',id:decodeURIComponent(parts[2]),...(query.focus?{focus:query.focus}:{}),...(lens?{lens}:{})};
    }
    if(parts[1]==='timelines')return query.tag?{type:'timelines',tag:query.tag}:{type:'timelines'};
    if(parts[1]==='compare'){
      const tag=query.tag||'',loopId=query.loop||'',timelines=(query.timelines||'').split(',').filter(Boolean),focus=query.focus||'';
      return {type:'compare',...(tag?{tag}:{}),...(loopId?{loopId}:{}),...(timelines.length?{timelines}:{}),...(focus?{focus}:{})};
    }
    if(parts[1]==='runs'&&parts[2])return {type:'run-list',loopId:decodeURIComponent(parts[2])};
    if(parts[1]==='runs')return {type:'run-list'};
    if(parts[1]==='overview')return query.filter?{type:'overview',filter:query.filter}:{type:'overview'};
  }
  if(!parts[0])return {type:'home'};
  if(parts[0]==='rsi')return query.loop?{type:'rsi',loopId:query.loop}:{type:'rsi'};
  if(parts[0]==='evals'){const loopId=query.loop||'',tag=query.tag||'';return {type:'evals',...(loopId?{loopId}:{}),...(tag?{tag}:{})};}
  if(parts[0]==='resources')return {type:'resources',...(parts[1]?{id:decodeURIComponent(parts[1])}:{})};
  if(parts[0]==='loop_definitions')return {type:'catalog'};
  if(parts[0]==='loop')return {type:'loop',key:decodeURIComponent(parts[1] || ''),tab:['overview','flow','prepare'].includes(parts[2])?parts[2]:'overview'};
  if(parts[0]==='edit'){
    const id=decodeURIComponent(parts[1] || '');
    if(parts[2]==='review')return {type:'editor',id,tab:'review',...(query.tag?{tag:query.tag}:{})};
    return {type:'editor',id,...(parts[2]==='node'&&parts[3]?{node:decodeURIComponent(parts[3]),...(parts[4]==='implementation'&&parts[5]?{implementation:decodeURIComponent(parts[5])}:{})}:{})};
  }
  if(parts[0]==='run'&&parts[1]){
    const lens=validLens(query.lens);
    return {type:'run',id:decodeURIComponent(parts[1]),...(parts[2]==='task'&&parts[3]?{task:decodeURIComponent(parts[3])}:{}),...(lens?{lens}:{}),...(query.focus?{focus:query.focus}:{})};
  }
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

async function navigateTo(route,{replace=false,external=false,capture=true,skipCatalogReload=false,fromPopstate=false,restoreScroll=false,initial=false,navKey=''}={}){
  if(route.type==='loop')route={type:'editor',id:route.key};
  const nextHash=routeHash(route);
  if(!external&&!fromPopstate&&pendingRunNavigation?.target===nextHash)return false;
  pendingRunNavigation?.controller.abort();
  pendingRunNavigation=null;
  if(typeof cancelTaskSearchTimer==='function')cancelTaskSearchTimer();
  const previous=activeRoute,prevHash=routeHash(previous),serial=++navigationSerial;
  const sameHash=prevHash===nextHash;
  const scrollMode=classifyScrollMode({previous,next:route,fromPopstate,restoreScroll,initial});
  runViewRequest?.controller.abort();
  const fullscreenEditor=previous.type==='editor'&&$('reader-flow-dialog')?.open;
  const fullscreenRun=previous.type==='run'&&$('run-graph-dialog')?.open;
  const liveY=currentScrollY();
  const previousTop=fullscreenEditor?(typeof readerFlowPageTop==='number'?readerFlowPageTop:0)
    :fullscreenRun?(typeof runGraphPageTop==='number'?runGraphPageTop:0)
    :(fromPopstate&&!liveY&&lastKnownScrollY?lastKnownScrollY:liveY);
  if(!initial&&!isApplyingRoute){
    const saveHash=displayedHash||prevHash;
    const saveKey=displayedNavKey||activeNavKey;
    routeLastScroll.set(saveHash,previousTop);
    if(saveKey)historyScroll.set(saveKey,previousTop);
  }
  const preserveTop=scrollMode==='preserve'?(isApplyingRoute&&pendingPreserveY!==null?pendingPreserveY:previousTop):0;
  pendingPreserveY=scrollMode==='preserve'?preserveTop:null;
  targetRouteHash=nextHash;
  isApplyingRoute=true;

  if(capture&&page==='editor'&&route.type==='editor'&&route.id===previous.id&&route.id===editor?.routeId){
    if(route.node&&!Object.hasOwn(editor.loop_definition.nodes,route.node)){
      toast('节点已不存在，请重新选择。');
      if(external)history.replaceState(stateWithNavKey(activeNavKey),'',prevHash);
      pendingPreserveY=null;isApplyingRoute=false;targetRouteHash=prevHash;
      return false;
    }
    if(fullscreenEditor&&route.tab==='review')setReaderFlowFullscreen(false,false);
    commitHistory(nextHash,{replace,external,sameHash,navKey});
    activeRoute=structuredClone(route);editSelection=route.node?{node:route.node}:null;
    try{
      const tabReady=typeof renderEditorTabs==='function'?renderEditorTabs():null;
      if(tabReady&&typeof tabReady.then==='function')await tabReady;
      if(serial!==navigationSerial)return false;
      if(route.tab!=='review'){
        renderProperties();
        const pane=editorPage.querySelector('.editor-right');if(pane)pane.scrollTop=0;
      }
      updateNavigationUI();
      if(scrollMode==='restore'){
        const saved=(fromPopstate&&navKey&&historyScroll.has(navKey))?historyScroll.get(navKey):(routeLastScroll.get(nextHash)??0);
        window.scrollTo(0,saved);
        scheduleAfterPaint(()=>{
          if(serial!==navigationSerial)return;
          window.scrollTo(0,saved);
          lastKnownScrollY=currentScrollY();
          displayedNavKey=activeNavKey;displayedHash=nextHash;
          pendingPreserveY=null;isApplyingRoute=false;
        });
      }else{
        scheduleAfterPaint(()=>{
          if(serial!==navigationSerial)return;
          if(scrollMode==='preserve'&&currentScrollY()!==preserveTop)window.scrollTo(0,preserveTop);
          lastKnownScrollY=currentScrollY();
          displayedNavKey=activeNavKey;displayedHash=nextHash;
          pendingPreserveY=null;isApplyingRoute=false;
        });
      }
      return true;
    }catch(error){
      if(serial===navigationSerial){pendingPreserveY=null;isApplyingRoute=false;targetRouteHash=routeHash(activeRoute);}
      throw error;
    }
  }
  if(capture&&page==='editor')rememberEditor();
  try{
    let session;
    if(route.type==='editor'){
      session=editorSessions.get(route.id);
      const metaTask=typeof ensureEditorMeta==='function'?ensureEditorMeta().catch(()=>{}):null;
      if(!session){
        const [loaded]=await Promise.all([loadReader(route.id),metaTask]);
        session={editor:loaded,selection:null};editorSessions.set(route.id,session);
      }else if(metaTask){
        await metaTask;
      }
    }
    const nextRun=route.type==='run'?await openRun(route):null;
    if(serial!==navigationSerial)return false;
    if(fullscreenEditor&&(route.type!=='editor'||previous.id!==route.id||route.tab==='review'))setReaderFlowFullscreen(false,false);
    if($('run-graph-dialog')?.open&&(route.type!=='run'||route.id!==previous.id))setRunGraphExpanded(false,false);
    commitHistory(nextHash,{replace,external,sameHash,navKey});
    activeRoute=structuredClone(route);
    if(route.type==='settings'){page='settings';await renderSettings(route.tab||'general');}
    else if(route.type==='overview'||route.type==='home'){page='overview';await refreshWorkOverview(true);}
    else if(route.type==='timelines'){page='timelines';await showWorkLibrary();}
    else if(route.type==='timeline'){page='timeline';await showWorkTimeline(route.id);}
    else if(route.type==='compare'){page='compare';await showComparePage(route);}
    else if(route.type==='rsi'){page='rsi';await refreshAssignments(true);}
    else if(route.type==='evals'){page='evals';await showEvalsPage(route);}
    else if(route.type==='run-list'){
      page='run-list';
      if(route.loopId){
        document.querySelectorAll('#runs-page input').forEach(el=>el.value='');
        document.querySelectorAll('#runs-page select').forEach(el=>el.selectedIndex=0);
        const el=$('runs-loop');if(![...el.options].some(o=>o.value===route.loopId))el.add(new Option(route.loopId,route.loopId));
        el.value=route.loopId;$('runs-archived').value='include';runOffset=0;
      }
      await refreshRunLibrary();
    }
    else if(route.type==='resources'){page='resources';await openSharedResources(route,serial);}
    else if(route.type==='catalog'){page='catalog';if(!skipCatalogReload||typeof catalogLoadedWithEvals==='undefined'||!catalogLoadedWithEvals)await loadCatalog();}
    else if(route.type==='editor'){
      editor=session.editor;if(route.node&&!Object.hasOwn(editor.loop_definition.nodes,route.node))throw new Error('节点已不存在，请返回草稿总览。');
      editSelection=route.node?{node:route.node}:null;page='editor';
      populateMeta();renderEditor();renderProperties();
      if(typeof renderEditorTabs==='function')await renderEditorTabs();
    }else if(route.type==='run'){
      if(previous.type!=='run')runReturns.set(route.id,structuredClone(previous));
      const runChanged=previous.type!=='run'||previous.id!==route.id;
      if(runChanged){document.querySelector('.run-menu').open=false;taskOrder='graph';taskRound='';cockpitMetric='';cockpitFocusedRound='';if(typeof selectedGraphNode!=='undefined')selectedGraphNode=null;restoreRounds(route.id);}
      if(runChanged||previous.task!==route.task||route.task){
        if(route.task){taskOrder=nextRun.tasks[route.task]?.origin?.flow_agent?'time':'graph';taskRound='';}
        selectedTask=route.task || null;if(typeof selectedGraphNode!=='undefined')selectedGraphNode=null;activeTab='task-history';taskStatus='';taskSearch='';inspectSignature='';
      }
      activeLens=route.lens?route.lens:(route.task?'topology':'cockpit');
      selected=route.id;run=nextRun;filterNode=null;page='runs';
      if(typeof lastRunWorkspacePollAt==='number')lastRunWorkspacePollAt=Date.now();
      renderRun();
    }else{page='overview';await refreshWorkOverview(true);}
    if(serial!==navigationSerial)return false;
    showPage();
    updateNavigationUI();
    if(scrollMode==='focus'){
      scheduleAfterPaint(()=>{
        if(serial!==navigationSerial)return;
        const target=$(route.focus==='diagnosis'?'topic-diagnosis':'topic-'+route.focus);
        if(target){
          target.classList.add('is-focus-target');
          target.scrollIntoView({block:'center',behavior:typeof scrollBehavior==='function'?scrollBehavior():'smooth'});
        }
        lastKnownScrollY=currentScrollY();
        displayedNavKey=activeNavKey;displayedHash=nextHash;
        pendingPreserveY=null;isApplyingRoute=false;
      });
    }else if(scrollMode==='restore'){
      const saved=(fromPopstate&&navKey&&historyScroll.has(navKey))
        ?historyScroll.get(navKey)
        :(routeLastScroll.get(nextHash)??0);
      window.scrollTo(0,saved);
      scheduleAfterPaint(()=>{
        if(serial!==navigationSerial)return;
        window.scrollTo(0,saved);
        lastKnownScrollY=currentScrollY();
        displayedNavKey=activeNavKey;displayedHash=nextHash;
        pendingPreserveY=null;isApplyingRoute=false;
      });
    }else if(scrollMode==='top'){
      window.scrollTo(0,0);
      lastKnownScrollY=0;
      scheduleAfterPaint(()=>{
        if(serial!==navigationSerial)return;
        displayedNavKey=activeNavKey;displayedHash=nextHash;
        pendingPreserveY=null;isApplyingRoute=false;
      });
    }else{
      scheduleAfterPaint(()=>{
        if(serial!==navigationSerial)return;
        if(scrollMode==='preserve'&&currentScrollY()!==preserveTop)window.scrollTo(0,preserveTop);
        lastKnownScrollY=currentScrollY();
        displayedNavKey=activeNavKey;displayedHash=nextHash;
        pendingPreserveY=null;isApplyingRoute=false;
      });
    }
    if(page==='runs')scheduleAfterPaint(()=>{
      if(serial!==navigationSerial)return;
      if(activeLens==='topology'&&typeof sizeTaskGraph==='function')sizeTaskGraph();
      if(scrollMode!=='restore'&&route.task&&nextRun.tasks[route.task])revealRunTask(route.task);
    });
    return true;
  }catch(error){
    if(serial!==navigationSerial)return false;
    pendingPreserveY=null;isApplyingRoute=false;
    if(external){
      activeRoute={type:'overview'};targetRouteHash='#work/overview';
      commitHistory('#work/overview',{replace:true});
      displayedNavKey=activeNavKey;displayedHash='#work/overview';
      page='overview';showPage();updateNavigationUI();
    }else{
      targetRouteHash=routeHash(activeRoute);
    }
    toast(route.type==='run'?'无法打开运行详情 · '+error.message:error.message);return false;
  }
}

function navLink(route,label){return `<a href="${esc(routeHash(route))}" data-route-link>${esc(label)}</a>`;}

function updateNavigationUI(){
  $('run-list')?.querySelectorAll('[data-run]').forEach(b=>b.classList.toggle('chosen',page==='runs'&&b.dataset.run===selected));
  $('settings-nav')?.classList.toggle('active',page==='settings');
  const workPage=['overview','timelines','timeline','compare','run-list','runs'].includes(page);
  const crumbs=workPage?[navLink({type:'overview'},'工作台')]:page==='settings'?[navLink({type:'settings',tab:'general'},'设置')]:[navLink({type:'catalog'},'Loop')];
  if(page==='rsi')crumbs.push('复盘与演进');
  else if(page==='evals')crumbs.push('离线 A/B 评测');
  else if(page==='resources'){
    if(activeRoute.id){crumbs.push(navLink({type:'resources'},'共享资源'));crumbs.push(esc($('shared-resource-title')?.textContent||activeRoute.id));}
    else crumbs.push('共享资源');
  }
  else if(page==='settings')crumbs.push(settingsLabels[activeRoute.tab||'general']||'常规与空间');
  else if(page==='timelines'){crumbs.push(activeRoute.tag?'课题与任务 · #'+esc(activeRoute.tag):'课题与任务');}
  else if(page==='compare'){crumbs.push(activeRoute.tag?'横向对比 · #'+esc(activeRoute.tag):'横向对比');}
  else if(page==='overview'){crumbs.push('总览');}
  else if(page==='timeline'){crumbs.push(navLink({type:'timelines'},'课题与任务'));crumbs.push(esc($('timeline-title').textContent));}
  else if(page==='run-list'){crumbs.push(navLink({type:'timelines'},'课题与任务'));crumbs.push('执行记录 (Run)');}
  else if(page==='editor' && editor){
    const title=editor.loop_definition.name||'草稿';
    crumbs.push(activeRoute.node||activeRoute.tab==='review'?navLink({type:'editor',id:editor.routeId},title):esc(title));
    if(activeRoute.tab==='review')crumbs.push('复盘与评测');
    else if(activeRoute.node)crumbs.push(esc(editor.loop_definition.nodes[activeRoute.node]?.label||activeRoute.node));
  }else if(page==='runs' && run){
    const asset={type:'loop',key:run.loop_key,tab:'overview'};
    const origin=runReturns.get(run.id);
    const fromTimeline=origin?.type==='timeline'&&origin.id===run.timeline_id;
    const latest=run.timeline?.active_run_id;
    crumbs.push(navLink({type:'timelines'},'课题与任务'));
    if(run.title)crumbs.push(esc(run.title));
    const backLink=origin&&!fromTimeline&&routeHash(origin)!==routeHash({type:'timelines'})
      ?navLink(origin,'← 返回来源页面'):navLink({type:'timelines'},'← 全部课题');
    updateMarkup($('run-navigation'),
      `<div class="run-nav-left">${backLink}</div><div class="run-nav-right">${run.timeline_id?navLink({type:'timeline',id:run.timeline_id},'所属 Timeline 档案'):''}${navLink(asset,'Loop 定义')}${run.superseded_by&&latest&&latest!==run.id?navLink({type:'run',id:latest},'查看接续 Run'):''}</div>`);
  }
  updateMarkup($('breadcrumbs'),crumbs.join('<span> / </span>'));
}

document.addEventListener('click',event=>{
  const link=event.target.closest('[data-route-link]');
  if(link && !event.ctrlKey && !event.metaKey && !event.shiftKey && event.button===0){
    event.preventDefault();
    const dlg=link.closest?.('dialog[open]');
    if(dlg&&dlg.id!=='run-graph-dialog'&&dlg.id!=='reader-flow-dialog')dlg.close();
    const restoreScroll=Boolean(link.matches?.('.back-link,[data-back-link]')||link.closest?.('#run-navigation .run-nav-left,#breadcrumbs'));
    safely(()=>navigateTo(parseRoute(link.hash),{restoreScroll}));
  }
});
window.addEventListener('popstate',()=>{
  const poppedKey=currentNavKey();
  const h=typeof location!=='undefined'?location.hash||'':'';
  safely(()=>navigateTo(parseRoute(h),{external:true,fromPopstate:Boolean(poppedKey),navKey:poppedKey}));
});
window.addEventListener('hashchange',()=>{
  const h=typeof location!=='undefined'?location.hash||'':'';
  const parsedHash=routeHash(parseRoute(h));
  if(parsedHash===routeHash(activeRoute)||parsedHash===targetRouteHash)return;
  safely(()=>navigateTo(parseRoute(h),{external:true}));
});
