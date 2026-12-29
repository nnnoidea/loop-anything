'use strict';
// Loop Review & Evolution (#rsi): Version macro efficiency, Agent->Rule graduation hints,
// published read-only review reports, and Agent-native Handoff prompts.
const assignmentStates={completed:'已发布',failed:'待完善'};
let assignmentSerial=0,assignmentSignature='',assignmentLastRead=0;

function assignmentStatus(state){
  return `<span class="assignment-state" data-state="${esc(state)}">${esc(assignmentStates[state]||state)}</span>`;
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
        <div class="evolution-head-right">${deltaPill}<button type="button" class="btn-ghost" data-review-loop="${esc(group.loop_id)}">✦ 复制复盘指令</button>${navLink({type:'evals',loopId:group.loop_id},'离线 A/B 评测 →')}</div>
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
    <header><h3>Agent 决策 → 确定性规则固化建议 <span>${cands.length}</span></h3><span class="small muted">将稳定重复的 Agent 路由交给你的本地 Agent 固化为声明式 <code>routes</code>，降低延迟与 Token 成本</span></header>
    <div class="graduation-grid">${cands.map(c=>{
      const pct=Math.round((c.consistency_ratio||0)*100);
      const target=c.action_kind==='plan'?`plan: ${c.next_action}`:(c.planned_nodes?.length?`nodes: ${c.planned_nodes.join(', ')}`:c.next_action);
      return `<article class="graduation-card">
        <div class="graduation-top">
          <div>
            <strong>${esc(c.loop_name||c.loop_id)}</strong>
            <span class="graduation-route-pill"><code>${esc(c.source_node)}</code> · ${esc(c.event)} → <strong>${esc(target)}</strong></span>
          </div>
          <div class="evolution-head-right">
            <span class="graduation-ratio">${esc(c.consistent_count)}/${esc(c.decision_count)} 一致 (${pct}%)</span>
            <button type="button" class="primary l1-upgrade-btn" data-graduate-loop="${esc(c.loop_id||'')}" data-graduate-node="${esc(c.source_node||'')}" data-graduate-event="${esc(c.event||'')}">✦ 复制固化指令给 Agent</button>
          </div>
        </div>
        <div class="evo-bar-track" style="margin:8px 0"><i class="evo-bar-fill is-grad" style="width:${pct}%"></i></div>
        <p class="small muted">跨 ${esc(c.run_count)} 次 Run，${c.trailing_consecutive>0?`连续 ${esc(c.trailing_consecutive)} 次`:`最高连续 ${esc(c.max_consecutive)} 次`}由 Agent 决策走向同一分支，建议在草稿中替换为确定性声明式路由。</p>
        <details class="graduation-json" data-preserve-key="${esc(c.loop_id||'')}:${esc(c.source_node||'')}:${esc(c.event||'')}"><summary>查看建议声明式 Route 片段</summary><pre>${esc(pretty(c.suggested_route))}</pre></details>
      </article>`;
    }).join('')}</div>
  </section>`;
}

function reviewMarkup(items){
  const header='<header><h3>已沉淀的复盘报告</h3></header>';
  if(!items.length)return `<section class="overview-panel">${header}<div class="assignment-empty"><p>还没有已发布的复盘报告。点击右上角「✦ 复制复盘指令给 Agent」，让你的本地 Agent（Claude Code / Codex / Gemini / Cursor）结合真实轨迹与本地代码库做复盘并发布到工作台。</p></div></section>`;
  return `<section class="overview-panel">${header}${items.map(item=>{
    const id=item.scope?.loop_id||'';
    const reportLink=item.report_url
      ?`<a href="${esc(item.report_url)}" target="_blank" rel="noopener noreferrer">查看报告 →</a>`
      :navLink({type:'timeline',id:item.timeline_id},'查看复盘记录 →');
    return `<article class="review-row"><div><header><h3>${esc(item.title)}</h3>${assignmentStatus(item.state)}</header>
      <small class="muted">${esc(runDate(item.reported_at??item.at))}${item.count==null?'':' · '+esc(item.count)+' 个 Run'}</small></div>
      <footer>${reportLink}<button type="button" class="btn-ghost" data-review-loop="${esc(id)}">✦ 复制复盘指令给 Agent</button></footer></article>`;
  }).join('')}</section>`;
}

async function openLoopOptimizationHandoff({loopId='',mode='review',sourceNode='',event=''}={}){
  const isGrad=mode==='graduate';
  const title=isGrad?'向外部 Agent 移交 · 固化为确定性路由规则':'向外部 Agent 移交 · Loop 轨迹复盘与 A/B 优化';
  const intro=isGrad
    ?'复制下方规则固化指令给你的本地 Coding Agent，核查边界条件后在草稿中将高频重复决策固化为声明式 routes，并用离线 A/B 回放验证无回归。'
    :'复制下方复盘指令给你的本地 Coding Agent（Claude Code / Codex / Gemini / Cursor），结合团队真实轨迹与本地代码库定位瓶颈、沉淀回归用例并做离线 A/B 验证。';
  if(typeof openAgentHandoffDialog==='function'){
    await openAgentHandoffDialog({title,intro,pillsHtml:'<span class="handoff-pill">正在汇总版本效率与轨迹上下文…</span>',prompt:'正在生成复盘指令…',copyLabel:'复制指令'});
  }
  const params=new URLSearchParams({mode:isGrad?'graduate':'review'});
  if(loopId)params.set('loop_id',loopId);
  if(sourceNode)params.set('source_node',sourceNode);
  if(event)params.set('event',event);
  const res=await api('loop-optimization/handoff?'+params.toString());
  const ctx=res.context||{};
  const pills=[
    ctx.loop_id?`<span class="handoff-pill">Loop: <code>${esc(ctx.loop_id)}</code></span>`:'',
    ctx.version_count?`<span class="handoff-pill">统计版本: ${esc(ctx.version_count)}</span>`:'',
    ctx.recent_run_ids?.length?`<span class="handoff-pill">近期 Run: ${esc(ctx.recent_run_ids.length)} 条</span>`:'',
    ctx.graduation_candidates?`<span class="handoff-pill">固化候选: ${esc(ctx.graduation_candidates)} 条</span>`:'',
  ].filter(Boolean).join('');
  if(typeof openAgentHandoffDialog==='function'){
    await openAgentHandoffDialog({title,intro,pillsHtml:pills,prompt:res.prompt||'',copyLabel:isGrad?'复制固化指令':'复制复盘指令'});
  }
}

async function refreshAssignments(force=false){
  if(page==='editor'&&activeRoute.tab==='review'&&typeof refreshLoopReviewStatus==='function'){
    await refreshLoopReviewStatus(true);
    return;
  }
  if(page!=='rsi')return;
  if(!force&&Date.now()-assignmentLastRead<30000)return;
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
    const evoEl=$('loop-evolution-content'),revEl=$('review-items');
    if(evoEl){
      if(typeof patchPreservingState==='function')patchPreservingState(evoEl,evoHtml,{preserveSelection:!force,force});
      else{evoEl.innerHTML=evoHtml;evoEl.lastMarkup=evoHtml;}
    }
    if(revEl){
      if(typeof patchPreservingState==='function')patchPreservingState(revEl,revHtml,{preserveSelection:!force,force});
      else{revEl.innerHTML=revHtml;revEl.lastMarkup=revHtml;}
    }
    if((!evoEl||evoEl.lastMarkup===evoHtml)&&(!revEl||revEl.lastMarkup===revHtml))assignmentSignature=sig;
  }
}

if($('new-review'))$('new-review').onclick=()=>safely(()=>openLoopOptimizationHandoff({loopId:activeRoute.loopId||'',mode:'review'}));

document.addEventListener('click',event=>{
  const b=event.target.closest('button');if(!b)return;
  if(b.dataset.reviewLoop!==undefined){
    safely(()=>openLoopOptimizationHandoff({loopId:b.dataset.reviewLoop||'',mode:'review'}));
    return;
  }
  if(b.dataset.graduateLoop!==undefined){
    safely(()=>openLoopOptimizationHandoff({
      loopId:b.dataset.graduateLoop||'',
      mode:'graduate',
      sourceNode:b.dataset.graduateNode||'',
      event:b.dataset.graduateEvent||'',
    }));
  }
});
