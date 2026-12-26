'use strict';
// Loop Review & Evolution (#rsi): Version macro efficiency comparison, Agent->Rule graduation hints, & AI review reports.
const assignmentStates={queued:'待启动',running:'复盘中',idle:'待继续',needs_input:'等你确认',completed:'已完成',failed:'需要处理',unknown:'状态待确认'};
let assignmentSerial=0,assignmentSignature='',assignmentLastRead=0,assignmentRequest='',reviewScope=null,previewSerial=0;

function assignmentStatus(state){
  return `<span class="assignment-state" data-state="${esc(state)}">${esc(assignmentStates[state]||state)}</span>`;
}

function replyButton(item){
  if(item.state==='unknown')return item.can_recover?`<button data-recover-assignment="${esc(item.id)}">确认已停止并继续</button>`:'<span class="muted small">原进程仍在运行</span>';
  return ['failed','needs_input'].includes(item.state)?`<button data-assignment-reply="${esc(item.id)}">${item.state==='needs_input'?'补充说明':'重新交给 Agent'}</button>`:'';
}

function fmtDuration(sec){
  if(sec==null||!Number.isFinite(Number(sec)))return '—';
  const s=Math.round(Number(sec));
  if(s<60)return s+'s';
  if(s<3600)return Math.floor(s/60)+'m '+(s%60)+'s';
  return (s/3600).toFixed(1)+'h';
}

function renderVersionEfficiencyHTML(versions){
  if(!versions||!versions.length){
    return `<section class="overview-panel evolution-panel">
      <header><h3>Loop 版本宏效率演进（v1 → v2）</h3></header>
      <p class="empty-inline">运行多个版本的 Loop 后，这里会自动聚合各版本的成功率、中位轮数、重试次数与端到端耗时对比。</p>
    </section>`;
  }
  const byLoop=new Map();
  for(const v of versions){
    const lid=v.loop_id||'loop';
    if(!byLoop.has(lid))byLoop.set(lid,{loop_id:lid,loop_name:v.loop_name||lid,items:[]});
    byLoop.get(lid).items.push(v);
  }
  const cards=[...byLoop.values()].map(group=>{
    const maxWall=Math.max(1,...group.items.map(x=>Number(x.median_wall_seconds||0)));
    const first=group.items[0],last=group.items[group.items.length-1];
    let deltaPill='';
    if(group.items.length>=2){
      const rateDiff=Math.round(((last.completion_rate||0)-(first.completion_rate||0))*100);
      const roundDiff=(first.median_rounds!=null&&last.median_rounds!=null)?(first.median_rounds-last.median_rounds):null;
      const parts=[];
      if(rateDiff!==0)parts.push(`成功率 ${rateDiff>0?'+':''}${rateDiff}%`);
      if(roundDiff&&Math.abs(roundDiff)>=0.1)parts.push(`轮次 ${roundDiff>0?'-':'+'}${Math.abs(roundDiff).toFixed(1)}`);
      if(parts.length)deltaPill=`<span class="evolution-delta-pill">${esc(parts.join(' · '))}</span>`;
    }
    return `<article class="evolution-loop-card">
      <header class="evolution-loop-head">
        <div><strong>${esc(group.loop_name)}</strong> <small class="muted mono">${esc(group.loop_id)}</small></div>
        <div class="evolution-head-right">${deltaPill}${navLink({type:'evals',loopId:group.loop_id},'离线 A/B 评测 →')}</div>
      </header>
      <div class="metric-matrix"><table class="evolution-table">
        <thead><tr><th>版本</th><th>Run 数</th><th>完成率</th><th>中位轮数</th><th>重试 / 失败</th><th>中位耗时</th></tr></thead>
        <tbody>${group.items.map(v=>{
          const pct=Math.round((v.completion_rate||0)*100);
          const wallPct=v.median_wall_seconds?Math.max(8,Math.round((v.median_wall_seconds/maxWall)*100)):0;
          return `<tr>
            <td><strong>v${esc(v.version)}</strong></td>
            <td>${esc(v.run_count)}</td>
            <td><div class="evo-bar-cell"><div class="evo-bar-track"><i class="evo-bar-fill is-rate" style="width:${pct}%"></i></div><span>${pct}%</span></div></td>
            <td>${v.median_rounds!=null?esc(v.median_rounds):'—'}</td>
            <td><span class="${(v.total_retries+v.failure_count)===0?'evo-good':'evo-warn'}">${esc(v.total_retries||0)} / ${esc(v.failure_count||0)}</span></td>
            <td><div class="evo-bar-cell"><div class="evo-bar-track"><i class="evo-bar-fill is-wall" style="width:${wallPct}%"></i></div><span>${esc(fmtDuration(v.median_wall_seconds))}</span></div></td>
          </tr>`;
        }).join('')}</tbody>
      </table></div>
    </article>`;
  }).join('');
  return `<section class="overview-panel evolution-panel">
    <header><h3>Loop 版本宏效率演进（v1 → v2）</h3><span class="small muted">基于历史 Run 自动聚合，验证每次迭代的净收益</span></header>
    <div class="evolution-grid">${cards}</div>
  </section>`;
}

function renderGraduationHintsHTML(graduation){
  const cands=graduation?.candidates||[];
  if(!cands.length){
    return `<section class="overview-panel evolution-panel">
      <header><h3>Agent 决策 → 确定性规则固化建议</h3></header>
      <p class="empty-inline">暂未检测到高频重复走向同一分支的 <code>flow_agent</code> 决策；随着团队轨迹积累，连续 3 次以上一致的路由将自动浮现在这里。</p>
    </section>`;
  }
  return `<section class="overview-panel evolution-panel">
    <header><h3>Agent 决策 → 确定性规则固化建议 <span>${cands.length}</span></h3><span class="small muted">将稳定重复的 Agent 路由固化为声明式 <code>routes</code>，降低延迟与 Token 成本</span></header>
    <div class="graduation-grid">${cands.map(c=>{
      const pct=Math.round((c.consistency_ratio||0)*100);
      const target=c.action_kind==='plan'?`plan: ${c.next_action}`:(c.planned_nodes?.length?`nodes: ${c.planned_nodes.join(', ')}`:c.next_action);
      return `<article class="graduation-card">
        <div class="graduation-top">
          <div>
            <strong>${esc(c.loop_name||c.loop_id)}</strong>
            <span class="graduation-route-pill"><code>${esc(c.source_node)}</code> · ${esc(c.event)} → <strong>${esc(target)}</strong></span>
          </div>
          <span class="graduation-ratio">${esc(c.consistent_count)}/${esc(c.decision_count)} 一致 (${pct}%)</span>
        </div>
        <div class="evo-bar-track" style="margin:8px 0"><i class="evo-bar-fill is-grad" style="width:${pct}%"></i></div>
        <p class="small muted">跨 ${esc(c.run_count)} 次 Run，${c.trailing_consecutive>0?`连续 ${esc(c.trailing_consecutive)} 次`:`最高连续 ${esc(c.max_consecutive)} 次`}由 Agent 决策走向同一分支，建议在草稿中替换为确定性声明式路由。</p>
        <details class="graduation-json"><summary>查看建议声明式 Route 片段</summary><pre>${esc(pretty(c.suggested_route))}</pre></details>
      </article>`;
    }).join('')}</div>
  </section>`;
}

function reviewMarkup(items){
  const header='<header><h3>AI 深度复盘报告</h3></header>';
  if(!items.length)return `<section class="overview-panel">${header}<div class="assignment-empty"><p>还没有深度复盘报告。点击右上角「发起深度复盘」，让 Agent 汇总多次 Run 的瓶颈与改进建议。</p></div></section>`;
  const latest=new Map(),sessions=new Map(),reports=new Map();
  for(const item of items){
    const key=item.scope.loop_id;
    if(!latest.has(key))latest.set(key,item);
    if(item.id&&!sessions.has(key))sessions.set(key,item);
    if(item.reported_at!=null&&(!reports.has(key)||item.reported_at>reports.get(key).reported_at))reports.set(key,item);
  }
  return `<section class="overview-panel">${header}${[...latest].map(([id,recent])=>{
    const session=sessions.get(id);
    const item=session&&['queued','running','needs_input','unknown'].includes(session.state)?session:recent;
    const report=reports.get(id);
    const reportLink=report?.report_url
      ?`<a href="${esc(report.report_url)}" target="_blank" rel="noopener noreferrer">查看报告 →</a>`
      :report?navLink({type:'timeline',id:report.timeline_id},'查看复盘记录 →'):'';
    return `<article class="review-row"><div><header><h3>${esc(item.title)}</h3>${assignmentStatus(item.state)}</header>
      <small class="muted">${esc(runDate(item.reported_at??item.at))}${item.count==null?'':' · '+esc(item.count)+' 个 Run'}</small>
      ${item.error?`<p class="assignment-error">${esc(item.error)}</p>`:''}</div>
      <footer>${reportLink}${replyButton(item)}<button data-review-loop="${esc(id)}">发起复盘</button></footer></article>`;
  }).join('')}</section>`;
}

async function refreshAssignments(force=false){
  if(page==='editor'&&activeRoute.tab==='review'&&typeof refreshLoopReviewStatus==='function'){
    await refreshLoopReviewStatus(true);
    return;
  }
  if(page!=='rsi')return;
  if(!force&&Date.now()-assignmentLastRead<3000)return;
  assignmentLastRead=Date.now();
  const serial=++assignmentSerial;
  const loopFilter=activeRoute.loopId?'?loop_id='+encodeURIComponent(activeRoute.loopId):'';
  const [data,opt]=await Promise.all([
    api('assignments/review'),
    api('loop-optimization'+loopFilter).catch(()=>({versions:[],route_graduation:{candidates:[]}})),
  ]);
  if(serial!==assignmentSerial||page!=='rsi')return;
  const evoHtml=renderVersionEfficiencyHTML(opt.versions)+renderGraduationHintsHTML(opt.route_graduation);
  const revHtml=reviewMarkup(data.items||[]);
  const sig=evoHtml+'||'+revHtml;
  if(force||sig!==assignmentSignature){
    if($('loop-evolution-content'))$('loop-evolution-content').innerHTML=evoHtml;
    if($('review-items'))$('review-items').innerHTML=revHtml;
    assignmentSignature=sig;
  }
}

function formError(text){
  const error=$('assignment-form').querySelector('[role=alert]');
  error.textContent=text;error.hidden=!text;
}

function openAssignment(kind,preselect='',sendInstruction=false,preselectKey=''){
  const form=$('assignment-form'),dialog=$('assignment-dialog');
  assignmentRequest=randomKey();reviewScope=null;previewSerial++;form.dataset.kind=kind;formError('');
  const submit=form.querySelector('[type=submit]');
  if(kind==='reply'){
    form.dataset.session=preselect;
    form.dataset.replyAction=sendInstruction?'instruct':'reply';
    $('assignment-heading').textContent='补充说明并继续复盘';
    submit.textContent='提交';submit.disabled=false;
    $('assignment-fields').innerHTML='<label>补充说明<textarea name="text" rows="4" required autofocus></textarea></label>';
  }else{
    const versions=catalog.filter(item=>item.key&&!item.archived_at);
    if(preselectKey&&!versions.some(item=>item.key===preselectKey)&&typeof editor!=='undefined'&&editor?.installedKey===preselectKey){
      versions.unshift({key:editor.installedKey,loop_definition:editor.loop_definition});
    }
    $('assignment-heading').textContent='发起 Loop 深度复盘';submit.textContent='开始复盘';submit.disabled=true;
    $('assignment-fields').innerHTML=`<label>Loop<select name="key" required>${versions.map(item=>`<option value="${esc(item.key)}" data-loop-id="${esc(item.loop_definition.id)}">${esc(item.loop_definition.name||item.loop_definition.id)} · v${esc(item.loop_definition.version)}</option>`).join('')}</select></label>
      <div class="assignment-pair"><label>复盘版本<select name="version"><option value="one">所选版本</option><option value="all">所有版本</option></select></label>
      <label>Run 时间范围<select name="days"><option value="7">最近 7 天</option><option value="30">最近 30 天</option><option value="0">全部时间</option><option value="custom">自选日期</option></select></label></div>
      <div id="review-dates" hidden><div class="assignment-pair"><label>起始日期<input name="begin" type="date"></label><label>结束日期<input name="end" type="date"></label></div></div>
      <p class="muted" id="review-count" role="status"></p>`;
    const options=[...form.elements.key.options];
    const option=(preselectKey&&options.find(o=>o.value===preselectKey))||options.find(o=>o.dataset.loopId===preselect);
    if(option)form.elements.key.value=option.value;
    previewReview();
  }
  dialog.showModal();
}

async function previewReview(){
  const serial=++previewSerial,form=$('assignment-form'),option=form.elements.key.selectedOptions[0];
  const submit=form.querySelector('[type=submit]');submit.disabled=true;reviewScope=null;formError('');
  if(!option){$('review-count').textContent='请先安装要复盘的 Loop。';return;}
  const custom=form.elements.days.value==='custom',days=Number(form.elements.days.value);
  $('review-dates').hidden=!custom;
  let end=Date.now()/1000,start=days?end-days*86400:null;
  if(custom){
    start=dateBound(form.elements.begin.value);end=dateBound(form.elements.end.value,true);
    if(end===null||start===null||start>=end){$('review-count').textContent='请选择完整的起止日期。';return;}
    end=Math.min(end,Date.now()/1000);
  }
  const args={loop_id:option.dataset.loopId,archived:'include',created_to:end,...(start===null?{}:{created_from:start}),
    ...(form.elements.version.value==='one'?{loop_key:option.value}:{})};
  $('review-count').textContent='正在计算范围…';
  try{
    const data=await platformCall('list_runs',{...args,view:'revisions',limit:1});
    if(serial!==previewSerial)return;
    $('review-count').textContent=`本次将检查 ${data.total} 个 Run`;submit.disabled=data.total===0;
    reviewScope={loop_key:option.value,this_version:Boolean(args.loop_key),created_to:end,...(start===null?{}:{created_from:start})};
  }catch(error){if(serial===previewSerial)formError(error.message);}
}

if($('new-review'))$('new-review').onclick=()=>openAssignment('review');
$('assignment-form').onchange=e=>{if(['key','days','version','begin','end'].includes(e.target.name))previewReview();};
$('assignment-form').onsubmit=async event=>{
  event.preventDefault();
  const form=event.currentTarget,kind=form.dataset.kind,submit=form.querySelector('[type=submit]');
  submit.disabled=true;formError('');
  try{
    if(kind==='reply')await api('assignments/'+encodeURIComponent(form.dataset.session)+'/'+form.dataset.replyAction,{text:form.elements.text.value});
    else await api('assignments',{kind:'review',request_id:assignmentRequest,...reviewScope});
    $('assignment-dialog').close();
    await refreshAssignments(true);
  }catch(error){formError(error.message);}
  finally{submit.disabled=false;}
};

document.addEventListener('click',event=>{
  const b=event.target.closest('button');if(!b)return;
  if(b.dataset.recoverAssignment&&confirm('确认原 Agent 进程已经停止吗？确认后会基于已有进度继续完成复盘。')){
    b.disabled=true;
    safely(async()=>{try{await api('assignments/'+encodeURIComponent(b.dataset.recoverAssignment)+'/reply',{confirmed_stopped:true,text:''});await refreshAssignments(true);}finally{b.disabled=false;}});
  }
  if(b.dataset.reviewLoop)openAssignment('review',b.dataset.reviewLoop,false,b.dataset.reviewKey||'');
  if(b.dataset.assignmentReply)openAssignment('reply',b.dataset.assignmentReply,false);
  if(b.matches('#assignment-dialog .close-dialog'))$('assignment-dialog').close();
});
