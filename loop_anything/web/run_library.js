'use strict';
let runOffset=0,runNext=null,runTotal=0,runQuerySerial=0,runLibraryLastRead=0;
const RUN_LIBRARY_POLL_MS=8000;
const knownPeople=new Set(), knownRunLoops=new Map(), selectedCompareRuns=new Map();
function syncRunCompareBar(){
  const bar=typeof $==='function'?$('run-compare-bar'):null;
  if(!bar)return;
  const timelines=[...new Set(selectedCompareRuns.values())];
  bar.hidden=!timelines.length;
  bar.innerHTML=timelines.length?`<span>已选 <strong>${timelines.length}</strong> 条任务</span><div><button type="button" class="primary" id="run-compare-go">横向对比 →</button><button type="button" id="run-compare-clear">清空</button></div>`:'';
}
const runDate=value=>value?new Date(value*1000).toLocaleString('zh-CN',{hour12:false}):'—';
function dateBound(value,end=false){
  if(!value)return null;
  const date=new Date(value+'T00:00:00');if(end)date.setDate(date.getDate()+1);
  return date.getTime()/1000;
}
function runFilters(){
  const args={limit:30,offset:runOffset,sort:$('runs-sort').value,order:$('runs-order').value,archived:$('runs-archived').value};
  for(const [id,key] of [['query','query'],['status','status'],['loop','loop_id']])if($('runs-'+id).value)args[key]=$('runs-'+id).value;
  if($('runs-person').value!=='*')args.created_by=$('runs-person').value;
  for(const [id,key,end] of [['created-from','created_from',false],['created-to','created_to',true],['active-from','active_from',false],['active-to','active_to',true]]){
    const value=dateBound($('runs-'+id).value,end);if(value!==null)args[key]=value;
  }
  // Hierarchy is for ordinary browsing; an exact filter must not hide matching children or older cycles.
  args.root_only=args.archived==='exclude'&&!['query','status','loop_id','created_by','created_from','created_to','active_from','active_to'].some(key=>Object.hasOwn(args,key));
  const foldEl=typeof $==='function'?$('runs-fold'):null;
  if(args.root_only && (!foldEl || foldEl.value!=='flat'))args.latest_per_timeline=true;
  return args;
}
function timelineRunLabel(status,isCurrent=true){
  if(!isCurrent)return '历史 Run';
  return ['completed','terminated'].includes(status)?'最近一次 Run':'当前 Run';
}
function runSummaryHTML(row,opts={}){
  const counts=row.task_counts || {};
  const countText=Object.entries(counts).map(([status,n])=>n+' '+(labels[status]||status)).join(' · ');
  const check=row.timeline_id?`<input type="checkbox" class="compare-check" data-select-run="${esc(row.id)}" data-select-run-timeline="${esc(row.timeline_id)}" aria-label="选择对比 ${esc(row.title)}" ${selectedCompareRuns.has(row.id)?'checked':''}>`:'';
  const verRaw=String(row.loop_version??'').trim();
  const verBit=verRaw?` ${/^v/i.test(verRaw)?verRaw:'v'+verRaw}`:'';
  const extraRuns=!opts.nested && row.timeline_id && (row.timeline_run_count||0)>1 ? row.timeline_run_count-1 : 0;
  return `<div class="run-item-wrap">${check}<button class="run-item" data-run="${esc(row.id)}"><span class="run-row-main"><strong>${esc(row.title)}</strong><small>${esc((row.loop_name||'Loop')+verBit)}${row.timeline_id?' · 所属 Timeline：'+esc(row.timeline_title||row.objective||row.timeline_id):''}${row.parent_run_id?' · 子 Run':''}${row.archived_at?' · 已归档':''}</small>${row.user_action?`<span class="work-action-note">等待你处理 · ${esc(row.user_action.label)}</span>`:''}${countText?`<span class="run-count-summary">${esc(countText)}</span>`:''}</span><span class="run-row-status">${row.timeline_id?esc(timelineRunLabel(row.status,row.active_run_id===row.id)):''} ${badge(row.status)}</span><span class="run-row-time"><small>最近活跃</small>${esc(runDate(row.last_activity_at))}</span><span class="row-arrow" aria-hidden="true">›</span></button></div>${row.child_count?`<details class="run-children" data-run-children="${esc(row.id)}"><summary>子 Run · ${row.child_count}</summary><div class="run-child-list"></div></details>`:''}${extraRuns?`<details class="loop-run-history" data-timeline-runs="${esc(row.timeline_id)}" data-lead-run="${esc(row.id)}"><summary>该课题其余 ${extraRuns} 次历史 Run</summary><div class="timeline-run-list"></div></details>`:''}`;
}
function groupedRunsHTML(rows,groups=[]){
  const people=new Map();for(const row of rows){const name=row.created_by||'';if(!people.has(name))people.set(name,[]);people.get(name).push(row);}
  return [...people].map(([name,items])=>`<details class="run-person" data-run-person="${esc(name)}" open><summary>${esc(name||'未署名')} <span>本页 ${items.length} / 共 ${groups.find(g=>g.created_by===name)?.count??items.length}</span></summary>${items.map(r=>runSummaryHTML(r)).join('')}</details>`).join('')||'<p class="small muted">没有符合条件的 Run。</p>';
}
async function refreshRunLibrary({preserveSelection=false,scrollAfter=false,background=false}={}){
  if(background&&Date.now()-runLibraryLastRead<RUN_LIBRARY_POLL_MS)return;
  runLibraryLastRead=Date.now();
  const serial=++runQuerySerial,args=runFilters(),key=JSON.stringify(args);
  const result=await api('runs?'+new URLSearchParams(args));
  if(serial!==runQuerySerial||key!==JSON.stringify(runFilters()))return;
  if(runOffset&&runOffset>=result.total){runOffset=result.total?Math.floor((result.total-1)/args.limit)*args.limit:0;return refreshRunLibrary({preserveSelection,scrollAfter});}
  runs=result.runs;runNext=result.next_offset;runTotal=result.total;
  const activeEl=typeof document!=='undefined'?document.activeElement:null;
  for(const group of result.groups)knownPeople.add(group.created_by);
  const person=$('runs-person'),chosen=person.value;
  const peopleHTML='<option value="*">全部人</option>'+[...knownPeople].sort().map(n=>`<option value="${esc(n)}">${esc(n||'未署名')}</option>`).join('');
  if(person.innerHTML!==peopleHTML&&activeEl!==person){person.innerHTML=peopleHTML;person.value=chosen;}
  for(const item of catalog)knownRunLoops.set(item.loop_definition.id,item.loop_definition.name||item.loop_definition.id);
  for(const item of result.loops||[])if(item.loop_id)knownRunLoops.set(item.loop_id,item.name||item.loop_id);
  const selector=$('runs-loop'),loop=selector.value;
  if(loop&&!knownRunLoops.has(loop))knownRunLoops.set(loop,loop);
  const loopHTML='<option value="">全部 Loop</option>'+[...knownRunLoops].map(([id,name])=>`<option value="${esc(id)}">${esc(name)}</option>`).join('');
  if(selector.innerHTML!==loopHTML&&activeEl!==selector){selector.innerHTML=loopHTML;selector.value=loop;}
  const html=groupedRunsHTML(runs,result.groups);
  const runList=$('run-list');
  const blocked=preserveSelection&&((typeof hasTextSelection==='function'&&hasTextSelection(runList))||(typeof hasFocusedFormControl==='function'&&hasFocusedFormControl(runList)));
  if(html!==listSignature&&!blocked){
    let savedFocus=null;
    if(activeEl&&typeof runList.contains==='function'&&runList.contains(activeEl)){
      if(activeEl.dataset?.run)savedFocus={attr:'data-run',val:activeEl.dataset.run};
      else if(activeEl.tagName==='SUMMARY'){
        const p=activeEl.parentElement;
        if(p?.dataset?.runPerson!==undefined)savedFocus={summaryAttr:'data-run-person',val:p.dataset.runPerson};
        else if(p?.dataset?.runChildren)savedFocus={summaryAttr:'data-run-children',val:p.dataset.runChildren};
        else if(p?.dataset?.timelineRuns)savedFocus={summaryAttr:'data-timeline-runs',val:p.dataset.timelineRuns};
      }
    }
    const tlExpanded=new Map([...runList.querySelectorAll('[data-timeline-runs][open]')].map(el=>{
      const body=el.querySelector?.('.timeline-run-list');
      return [el.dataset.timelineRuns,{offset:el.dataset.tlOffset||'0',html:body?.innerHTML||'',sig:body?.dataset?.signature}];
    }));
    const closed=new Set([...runList.querySelectorAll('.run-person:not([open])')].map(el=>el.dataset.runPerson));
    const children=new Map([...runList.querySelectorAll('.run-children[open]')].map(el=>{
      const body=el.querySelector?.('.run-child-list');
      return [el.dataset.runChildren,{offset:el.dataset.childOffset||'0',html:body?.innerHTML||'',sig:body?.dataset?.signature}];
    }));
    runList.innerHTML=html;listSignature=html;
    for(const el of runList.querySelectorAll('[data-timeline-runs]'))if(tlExpanded.has(el.dataset.timelineRuns)){
      const saved=tlExpanded.get(el.dataset.timelineRuns);
      el.dataset.tlOffset=saved.offset;el.open=true;
      const body=el.querySelector?.('.timeline-run-list');
      if(body&&saved.html){body.innerHTML=saved.html;if(saved.sig!==undefined&&body.dataset)body.dataset.signature=saved.sig;}
    }
    for(const el of runList.querySelectorAll('.run-person'))if(closed.has(el.dataset.runPerson))el.open=false;
    for(const el of runList.querySelectorAll('.run-children'))if(children.has(el.dataset.runChildren)){
      const saved=children.get(el.dataset.runChildren);
      el.dataset.childOffset=saved.offset;el.open=true;
      const body=el.querySelector?.('.run-child-list');
      if(body&&saved.html){body.innerHTML=saved.html;if(saved.sig!==undefined&&body.dataset)body.dataset.signature=saved.sig;}
    }
    if(savedFocus&&typeof runList.querySelector==='function'){
      const escAttr=v=>String(v).replace(/\\/g,'\\\\').replace(/"/g,'\\"');
      const target=savedFocus.attr
        ?runList.querySelector(`[${savedFocus.attr}="${escAttr(savedFocus.val)}"]`)
        :runList.querySelector(`[${savedFocus.summaryAttr}="${escAttr(savedFocus.val)}"] > summary`);
      if(target&&typeof target.focus==='function'){
        try{target.focus({preventScroll:true});}catch{target.focus();}
      }
    }
  }
  $('runs-page-number').textContent=result.total?`${runOffset+1}–${runOffset+runs.length} / ${result.total}`:'0 条';
  $('runs-prev').disabled=runOffset===0;$('runs-next').disabled=runNext===null;
  await Promise.all([
    ...[...runList.querySelectorAll('.run-children[open]')].map(element=>showRunChildren(element)),
    ...[...runList.querySelectorAll('[data-timeline-runs][open]')].map(element=>showTimelineRuns(element)),
  ]);
  if(scrollAfter&&typeof scrollListTopIfAbove==='function')scrollListTopIfAbove(runList);
}
async function showTimelineRuns(element,offset){
  if(offset===undefined&&element.dataset.tlLoading==='true')return;
  offset??=Number(element.dataset.tlOffset||0);
  const tid=element.dataset.timelineRuns,leadId=element.dataset.leadRun||'';
  const serial=Number(element.dataset.tlRequest||0)+1;element.dataset.tlRequest=String(serial);
  element.dataset.tlOffset=String(offset);element.dataset.tlLoading='true';
  try{
    const data=await api('runs?'+new URLSearchParams({timeline_id:tid,archived:$('runs-archived')?.value||'exclude',limit:20,offset}));
    if(!element.isConnected||element.dataset.tlRequest!==String(serial))return;
    const items=(data.runs||[]).filter(r=>r.id!==leadId);
    const container=element.querySelector('.timeline-run-list');
    const html=(items.length?items.map(r=>runSummaryHTML(r,{nested:true})).join(''):'<p class="small muted">本页无其他历史 Run。</p>')+
      `<div class="run-pagination">${offset?`<button type="button" data-timeline-run-page="${Math.max(0,offset-20)}">上一页</button>`:''}<small>共 ${Math.max(0,(data.total||0)-(leadId?1:0))} 条历史</small>${data.next_offset!==null?`<button type="button" data-timeline-run-page="${data.next_offset}">下一页</button>`:''}</div>`;
    if(container.dataset.signature!==html&&!(typeof hasTextSelection==='function'&&hasTextSelection(container))){container.innerHTML=html;container.dataset.signature=html;}
  }finally{if(element.dataset.tlRequest===String(serial))element.dataset.tlLoading='false';}
}
async function showRunChildren(element,offset){
  if(offset===undefined&&element.dataset.childLoading==='true')return;
  offset??=Number(element.dataset.childOffset||0);
  const id=element.dataset.runChildren;
  const serial=Number(element.dataset.childRequest||0)+1;element.dataset.childRequest=String(serial);
  element.dataset.childOffset=String(offset);element.dataset.childLoading='true';
  try{
    const data=await api('runs?'+new URLSearchParams({parent_run_id:id,archived:'include',limit:20,offset}));
    if(!element.isConnected||element.dataset.childRequest!==String(serial))return;
    if(offset&&offset>=data.total)return showRunChildren(element,data.total?Math.floor((data.total-1)/20)*20:0);
    const container=element.querySelector('.run-child-list');
    const html=data.runs.map(runSummaryHTML).join('')+`<div class="run-pagination">${offset?`<button data-child-page="${Math.max(0,offset-20)}">上一页</button>`:''}<small>${data.total} 条</small>${data.next_offset!==null?`<button data-child-page="${data.next_offset}">下一页</button>`:''}</div>`;
    if(container.dataset.signature!==html&&!(typeof hasTextSelection==='function'&&hasTextSelection(container))){
      const expanded=new Map([...container.querySelectorAll('.run-children[open]')].map(el=>[el.dataset.runChildren,el.dataset.childOffset||'0']));
      container.innerHTML=html;container.dataset.signature=html;
      for(const child of container.querySelectorAll('.run-children'))if(expanded.has(child.dataset.runChildren)){child.dataset.childOffset=expanded.get(child.dataset.runChildren);child.open=true;}
    }
  }finally{if(element.dataset.childRequest===String(serial))element.dataset.childLoading='false';}
}
let runFilterTimer;
document.addEventListener('input',event=>{
  if(!event.target.closest('.run-filters'))return;
  clearTimeout(runFilterTimer);runOffset=0;++runQuerySerial;
  runFilterTimer=setTimeout(()=>safely(refreshRunLibrary),event.target.id==='runs-query'?250:0);
});
document.addEventListener('toggle',event=>{
  if(event.target.matches?.('[data-run-children]')&&event.target.open)safely(()=>showRunChildren(event.target));
  if(event.target.matches?.('[data-timeline-runs]')&&event.target.open)safely(()=>showTimelineRuns(event.target));
},true);
document.addEventListener('change',event=>{
  if(event.target.id==='show-archived-loops')safely(loadCatalog);
  if(event.target.dataset?.selectRun){
    const id=event.target.dataset.selectRun,tid=event.target.dataset.selectRunTimeline;
    if(event.target.checked&&tid)selectedCompareRuns.set(id,tid);else selectedCompareRuns.delete(id);
    syncRunCompareBar();
  }
});
document.addEventListener('click',event=>safely(async()=>{
  const target=event.target.closest('button');if(!target)return;
  if(target.id==='run-compare-go'&&selectedCompareRuns.size){
    const ids=[...new Set(selectedCompareRuns.values())].slice(0,12);
    await navigateTo({type:'compare',timelines:ids});return;
  }
  if(target.id==='run-compare-clear'){
    selectedCompareRuns.clear();
    document.querySelectorAll('[data-select-run]').forEach(el=>el.checked=false);
    syncRunCompareBar();return;
  }
  if(target.id==='runs-prev'||target.id==='runs-next'){runOffset=target.id==='runs-prev'?Math.max(0,runOffset-30):runNext??runOffset;await refreshRunLibrary({scrollAfter:true});}
  if(target.dataset.childPage!==undefined)await showRunChildren(target.closest('[data-run-children]'),Number(target.dataset.childPage));
  if(target.dataset.timelineRunPage!==undefined)await showTimelineRuns(target.closest('[data-timeline-runs]'),Number(target.dataset.timelineRunPage));
  if(target.id==='archive-run'&&run){await withButtonBusy(target,async()=>{await platformCall('control_run',{action:'submit_request',request_id:randomKey(),run_id:run.id,operation:'update_run',arguments:{metadata_revision:run.metadata_revision||0,archived:!run.archived_at}});runOffset=0;await refresh();});}
  if(target.id==='delete-run'&&run&&confirm('确定删除这次 Run 的执行记录吗？所属 Timeline 的目标、进展和正式结果都会保留，正在跑的外部任务不受影响。')){
    await withButtonBusy(target,async()=>{await platformCall('control_run',{action:'submit_request',request_id:randomKey(),run_id:run.id,operation:'delete_run',arguments:{metadata_revision:run.metadata_revision||0}});run=null;selected=null;runOffset=0;await navigateTo({type:'run-list'});await refresh();});
  }
  if(target.dataset.loopArchive){await withButtonBusy(target,async()=>{await platformCall('manage_loop',{action:'archive',key:target.dataset.loopArchive,archived:target.dataset.archived!=='true'});await loadCatalog();});}
  if(target.dataset.loopDelete&&confirm('确定删除这个 Loop 版本吗？如果还有历史 Run 依赖它，建议先“归档”。')){await withButtonBusy(target,async()=>{await platformCall('manage_loop',{action:'delete',key:target.dataset.loopDelete});await loadCatalog();});}
}));
