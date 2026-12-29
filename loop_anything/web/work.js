'use strict';

let workOverviewBusy=false,workOverviewLast=0,workOverviewSignature='',workOverviewPromise=null,workOverviewQueuedForce=false;
function resetWorkOverviewCache(){workOverviewSignature='';workOverviewLast=0;}

/* ---------- Helpers for Sanitized Human Summaries & 30s Urgency Triage ---------- */

function formatVersionLabel(value){
  const ver=String(value??'').trim();
  return ver?(/^v/i.test(ver)?ver:'v'+ver):'';
}

function isDuplicateMetricSummary(text,primaryMetric){
  const line=String(text||'').trim();
  if(!line||!primaryMetric||primaryMetric.name==null||primaryMetric.value==null)return false;
  const name=String(primaryMetric.name).trim();
  if(!name)return false;
  const escRe=s=>s.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
  const m=line.match(new RegExp(`^${escRe(name)}\\s*(?:=|:|\\s)\\s*([^\\s]+)$`,'i'));
  if(!m)return false;
  const rawVal=String(primaryMetric.value).trim();
  if(m[1]===rawVal)return true;
  const a=Number(m[1]),b=Number(rawVal);
  return Number.isFinite(a)&&Number.isFinite(b)&&Math.abs(a-b)<1e-12;
}

function isBareMachineKvText(text){
  const s=String(text||'').trim();
  if(!s)return false;
  return /^(?:mode|overall_status|structure_fingerprint)\s*·\s*\w+\s*·\s*(?:overall_status|mode|headline|path)\s*·/i.test(s);
}

function cleanHumanSummaryText(text,fallback=''){
  const s=String(text||'').trim();
  if(!s)return fallback;
  if(/^Traceback\s*\(most recent call last\)/i.test(s)){
    const lines=s.split(/\r?\n/).map(l=>l.trim()).filter(Boolean);
    return lines[lines.length-1]||'进程异常退出（点击进入查看详情）';
  }
  if(isBareMachineKvText(s)){
    const hl=s.match(/headline\s*·\s*([^·]+(?:\s*·\s*(?!path\b|overall_status\b|mode\b)[^·]+)*)/i);
    if(hl&&hl[1])return hl[1].trim();
    return fallback||'状态已同步';
  }
  return s;
}

function inlineSparklineSVG(spark){
  const vals=(spark?.values||[]).map(Number).filter(Number.isFinite);
  if(vals.length<2)return '';
  const w=72,h=22,pad=3;
  const lo=Math.min(...vals),hi=Math.max(...vals),span=hi===lo?1:(hi-lo);
  const pts=vals.map((v,i)=>{
    const x=pad+(i/(vals.length-1))*(w-pad*2);
    const y=h-pad-((v-lo)/span)*(h-pad*2);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  const last=pts[pts.length-1].split(',');
  return `<svg class="inline-sparkline" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-label="${esc(spark.label||'指标趋势')}"><polyline fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" points="${pts.join(' ')}"/><circle cx="${last[0]}" cy="${last[1]}" r="2.2" fill="currentColor"/></svg>`;
}

const STEP_STATUS_META={
  completed:{icon:'✓',label:'已完成',cls:'is-completed'},
  running:{icon:'●',label:'进行中',cls:'is-running'},
  failed:{icon:'✕',label:'失败',cls:'is-failed'},
  skipped:{icon:'–',label:'已跳过',cls:'is-skipped'},
  pending:{icon:'○',label:'待执行',cls:'is-pending'},
};

function normalizeStepStatus(raw){
  const key=String(raw||'pending').trim().toLowerCase();
  return Object.hasOwn(STEP_STATUS_META,key)?key:'pending';
}

function computeStepProgress(stepProgress,steps){
  const list=Array.isArray(steps)?steps:[];
  if(stepProgress&&Number(stepProgress.total_count)>0){
    return {
      completed_count:Number(stepProgress.completed_count||0),
      total_count:Number(stepProgress.total_count||0),
      running_count:Number(stepProgress.running_count||0),
      failed_count:Number(stepProgress.failed_count||0),
      skipped_count:Number(stepProgress.skipped_count||0),
      pending_count:Number(stepProgress.pending_count||0),
      active_step:stepProgress.active_step||null,
      active_step_label:stepProgress.active_step_label||stepProgress.active_step||'',
      active_step_status:stepProgress.active_step_status?normalizeStepStatus(stepProgress.active_step_status):null,
    };
  }
  if(!list.length)return null;
  let completed=0,running=0,failed=0,skipped=0,pending=0,firstRunning=null,firstFailed=null;
  for(const s of list){
    if(!s||typeof s!=='object')continue;
    const st=normalizeStepStatus(s.status);
    if(st==='completed')completed++;
    else if(st==='running'){running++;if(!firstRunning)firstRunning=s;}
    else if(st==='failed'){failed++;if(!firstFailed)firstFailed=s;}
    else if(st==='skipped')skipped++;
    else pending++;
  }
  const total=completed+running+failed+skipped+pending;
  if(!total)return null;
  const active=firstRunning||firstFailed;
  return {
    completed_count:completed,
    total_count:total,
    running_count:running,
    failed_count:failed,
    skipped_count:skipped,
    pending_count:pending,
    active_step:active?String(active.id||''):null,
    active_step_label:active?String(active.label||active.id||''):'',
    active_step_status:active?normalizeStepStatus(active.status):null,
  };
}

function stepProgressPillHTML(stepProgress,steps){
  const prog=computeStepProgress(stepProgress,steps);
  if(!prog||!prog.total_count)return '';
  const countText=`${prog.completed_count}/${prog.total_count}`;
  const activeLabel=prog.active_step_label||prog.active_step||'';
  const text=activeLabel?`${countText} · ${activeLabel}`:countText;
  let cls='is-pending';
  if(prog.failed_count>0)cls='is-failed';
  else if(prog.running_count>0)cls='is-running';
  else if(prog.completed_count+prog.skipped_count>=prog.total_count)cls='is-completed';
  const list=Array.isArray(steps)?steps:[];
  const tipParts=list.slice(0,12).map(s=>{
    const st=normalizeStepStatus(s.status);
    const meta=STEP_STATUS_META[st];
    return `${s.label||s.id}: ${meta.label}${s.summary?' — '+s.summary:''}`;
  });
  const tooltip=tipParts.length
    ?tipParts.join(' → ')+(list.length>12?` (+${list.length-12})`:'')
    :`步骤进度 ${text}`;
  return `<span class="step-progress-pill ${cls}" title="${esc(tooltip)}"><span class="step-pill-dot" aria-hidden="true"></span><span class="step-pill-text">${esc(text)}</span></span>`;
}

function renderExternalStepRailHTML(steps,stepProgress){
  const list=Array.isArray(steps)?steps.filter(s=>s&&typeof s==='object'&&(s.id||s.label)):[];
  if(!list.length)return '';
  const prog=computeStepProgress(stepProgress,list);
  if(!prog||!prog.total_count)return '';
  const total=prog.total_count;
  const done=prog.completed_count;
  const activeLabel=prog.active_step_label||prog.active_step||'';
  const activeCls=prog.failed_count>0?'is-failed':(prog.running_count>0?'is-running':(done+prog.skipped_count>=total?'is-completed':'is-pending'));
  const segPct=n=>total>0?((n/total)*100).toFixed(2):'0';

  const itemsHTML=list.map((step,idx)=>{
    const st=normalizeStepStatus(step.status);
    const meta=STEP_STATUS_META[st];
    const label=String(step.label||step.id||'');
    const stepId=String(step.id||'');
    const summary=String(step.summary||'');
    const tooltip=`${label} · ${meta.label}`+(summary?` — ${summary}`:'');
    const showId=Boolean(stepId&&label&&stepId!==label);
    return `<li class="ext-step-node ${meta.cls}" title="${esc(tooltip)}">
      <div class="ext-step-node-top">
        <span class="ext-step-icon" aria-hidden="true">${meta.icon}</span>
        <span class="ext-step-index">${idx+1}</span>
        <span class="ext-step-state">${esc(meta.label)}</span>
      </div>
      <div class="ext-step-label">${esc(label)}</div>
      ${showId?`<code class="ext-step-id">${esc(stepId)}</code>`:''}
      ${summary?`<p class="ext-step-summary">${esc(summary)}</p>`:''}
    </li>`;
  }).join('');

  return `<section class="ext-push-card ext-step-rail-card" aria-label="步骤进度轨道">
    <div class="ext-step-rail-head">
      <div class="ext-step-rail-title">
        <h3>步骤进度</h3>
        <span class="step-progress-pill ${activeCls}"><span class="step-pill-dot" aria-hidden="true"></span><span class="step-pill-text">${done}/${total}${activeLabel?' · '+esc(activeLabel):''}</span></span>
        ${prog.skipped_count?`<small class="muted">跳过 ${prog.skipped_count}</small>`:''}
        ${prog.failed_count?`<small class="ext-step-fail-note">失败 ${prog.failed_count}</small>`:''}
      </div>
      <div class="ext-step-rail-track" aria-hidden="true">
        ${prog.completed_count?`<span class="ext-step-seg is-completed" style="width:${segPct(prog.completed_count)}%"></span>`:''}
        ${prog.running_count?`<span class="ext-step-seg is-running" style="width:${segPct(prog.running_count)}%"></span>`:''}
        ${prog.failed_count?`<span class="ext-step-seg is-failed" style="width:${segPct(prog.failed_count)}%"></span>`:''}
        ${prog.skipped_count?`<span class="ext-step-seg is-skipped" style="width:${segPct(prog.skipped_count)}%"></span>`:''}
      </div>
    </div>
    <ol class="ext-step-rail">${itemsHTML}</ol>
  </section>`;
}

let externalSnippetsCache=null,externalConnectActiveTab='agent';
const EXTERNAL_CONNECT_META={
  agent:{field:'agent_prompt',hint:'直接粘贴给 Claude Code / Codex / OpenCode / Cursor 等外部 Agent，让它在跑实验或写脚本回调时自动向看板上报。'},
  python:{field:'python_snippet',hint:'纯标准库、单主进程上报、异常静默降级，绝不阻塞或影响外部主任务。'},
  cli:{field:'cli_wrapper',hint:'零改代码包装任意黑盒命令；无 HTTP 权限的内网容器支持 --url nas:///挂载目录/team 走 ToolMailbox 异步投递。'},
};

function renderExternalConnectTab(tab){
  externalConnectActiveTab=EXTERNAL_CONNECT_META[tab]?tab:'agent';
  document.querySelectorAll('[data-ext-connect-tab]').forEach(btn=>{
    const active=btn.dataset.extConnectTab===externalConnectActiveTab;
    btn.classList.toggle('active',active);
    btn.setAttribute('aria-selected',String(active));
  });
  const meta=EXTERNAL_CONNECT_META[externalConnectActiveTab];
  if($('external-connect-hint'))$('external-connect-hint').textContent=meta.hint;
  if($('external-connect-code')){
    $('external-connect-code').textContent=externalSnippetsCache?(externalSnippetsCache[meta.field]||''):'正在生成接入代码…';
  }
}

async function openExternalConnectDialog(tab='agent'){
  const dlg=$('external-connect-dialog');
  if(!dlg)return;
  renderExternalConnectTab(tab);
  if(!dlg.open)dlg.showModal();
  if(!externalSnippetsCache){
    try{
      externalSnippetsCache=await api('external/snippets');
      renderExternalConnectTab(externalConnectActiveTab);
    }catch(err){
      if($('external-connect-code'))$('external-connect-code').textContent='加载接入代码失败：'+err.message;
    }
  }
}

async function openAgentHandoffDialog({title,intro,pillsHtml,prompt,copyLabel='复制指令'}){
  const dlg=$('handoff-dialog');
  if(!dlg)return;
  if($('handoff-heading'))$('handoff-heading').textContent=title||'向外部 Agent 移交指令';
  if($('handoff-intro'))$('handoff-intro').textContent=intro||'复制下方指令发给你的本地 Coding Agent（Claude Code / Codex / Gemini / OpenCode / Cursor）。';
  if($('handoff-context-pills'))$('handoff-context-pills').innerHTML=pillsHtml||'';
  if($('handoff-prompt-text'))$('handoff-prompt-text').value=prompt||'';
  if($('handoff-copy-btn')){
    if(typeof resetCopyButton==='function')resetCopyButton($('handoff-copy-btn'));
    $('handoff-copy-btn').textContent=copyLabel;
  }
  if(!dlg.open)dlg.showModal();
  if(prompt&&typeof copyTextReliable==='function'){
    const copied=await copyTextReliable(prompt);
    toast(copied?'指令已复制到剪贴板，可直接粘贴给你的外部 Agent':'已生成指令，请点击下方按钮复制');
  }
}

async function openMigrationHandoffDialog(timelineId){
  await openAgentHandoffDialog({
    title:'向外部 Agent 移交 · 迁移为原生 Loop',
    intro:'复制下方自举迁移指令发给你的本地 Coding Agent（Claude Code / Codex / Gemini / OpenCode / Cursor）。Agent 将结合本地源码与下方已沉淀轨迹拆解出可编辑节点与确定性重试规则，并在原 Timeline 无缝接续。',
    pillsHtml:'<span class="handoff-pill">正在汇总该 Timeline 轨迹上下文…</span>',
    prompt:'正在生成自举迁移指令…',
    copyLabel:'复制迁移指令',
  });
  try{
    const res=await api('topics/'+encodeURIComponent(timelineId)+'/handoff');
    const ctx=res.context||{};
    const pills=[
      `<span class="handoff-pill">Timeline: <code>${esc(ctx.timeline_id||timelineId)}</code></span>`,
      ctx.round_count?`<span class="handoff-pill">已沉淀 ${esc(ctx.round_count)} 轮</span>`:'',
      ctx.steps?.length?`<span class="handoff-pill">步骤骨架: ${esc(ctx.steps.map(s=>s.label||s.id).join(' → '))}</span>`:'',
      !ctx.steps?.length&&ctx.observed_stages?.length?`<span class="handoff-pill">已观测阶段: ${esc(ctx.observed_stages.join(' → '))}</span>`:'',
      ctx.observed_metrics?.length?`<span class="handoff-pill">指标: ${esc(ctx.observed_metrics.slice(0,4).join(', '))}</span>`:'',
      ctx.observed_failure_modes?.length?`<span class="handoff-pill is-warn">历史故障 ${ctx.observed_failure_modes.length} 类</span>`:'',
    ].filter(Boolean).join('');
    await openAgentHandoffDialog({
      title:'向外部 Agent 移交 · 迁移为原生 Loop',
      intro:'复制下方自举迁移指令发给你的本地 Coding Agent（Claude Code / Codex / Gemini / OpenCode / Cursor）。Agent 将结合本地源码与下方已沉淀轨迹拆解出可编辑节点与确定性重试规则，并在原 Timeline 无缝接续。',
      pillsHtml:pills,
      prompt:res.prompt||'',
      copyLabel:'复制迁移指令',
    });
  }catch(err){
    if($('handoff-prompt-text'))$('handoff-prompt-text').value='生成迁移指令失败：'+err.message;
  }
}

async function openTopicSubDialog(topicId){
  const dlg=$('topic-sub-dialog');
  if(!dlg)return;
  $('topic-sub-id').value=topicId;
  $('topic-sub-error').hidden=true;
  $('topic-sub-test-status').hidden=true;
  if(!dlg.open)dlg.showModal();
  try{
    const topic=await api('topics/'+encodeURIComponent(topicId)+'?meta_only=1');
    const rawOutlets=Array.isArray(topic.outlets)?topic.outlets:(topic.outlets?.outlets||[]);
    const outlets=rawOutlets.filter(o=>o&&o.route&&o.route!=='workspace');
    const sel=$('topic-sub-outlet');
    const currentRoute=topic.subscription?.route||'';
    sel.innerHTML=['<option value="">不开启外部通知（仅工作台展示）</option>']
      .concat(outlets.map(o=>`<option value="${esc(o.route)}">${esc(o.label||o.route)}${o.is_group?' (团队群)':''}</option>`))
      .join('');
    if(currentRoute&&![...sel.options].some(o=>o.value===currentRoute)){
      sel.add(new Option(topic.subscription?.label||currentRoute,currentRoute));
    }
    sel.value=currentRoute==='workspace'?'':currentRoute;
    $('topic-sub-preset').value=topic.subscription?.preset==='stop_loss'?'stop_loss':'core';
    $('topic-sub-highlight').checked=Boolean(topic.subscription?.highlight);
    const stallMin=topic.heartbeat_ttl_seconds?Math.max(1,Math.round(Number(topic.heartbeat_ttl_seconds)/60)):30;
    $('topic-sub-stall').value=String(stallMin);
    $('topic-sub-stall').disabled=topic.source_kind!=='external_push';
  }catch(err){
    $('topic-sub-error').textContent='读取通知配置失败：'+err.message;
    $('topic-sub-error').hidden=false;
  }
}

async function closeExternalTopic(timelineId,button){
  if(!confirm('确定将该外部上报课题标记为「已结束」吗？这会清除当前运行/停滞告警状态，保留全部历史曲线与记录。'))return;
  const run=async()=>{
    await api('topics/'+encodeURIComponent(timelineId)+'/external-control',{operation:'close'});
    toast('已标记结束');
    resetWorkOverviewCache();
    if(page==='timeline'&&activeRoute.id===timelineId)await refreshObservations(true);
    else if(page==='overview')await refreshWorkOverview(true);
    else if(page==='timelines')await showWorkLibrary(false);
  };
  if(typeof withButtonBusy==='function')await withButtonBusy(button,run);
  else{
    if(button)button.disabled=true;
    try{await run();}finally{if(button)button.disabled=false;}
  }
}

function triageTopicHref(item,focus=''){
  if(item.run_id)return routeHash({type:'run',id:item.run_id});
  const tlId=item.timeline_id||item.timeline?.id||item.id||'';
  if(tlId)return routeHash({type:'timeline',id:tlId,...(focus?{focus}:{})});
  return '#work/timelines';
}

function normalizeOverviewTriageData(runs){
  const rawTriage=runs?.topics_triage;
  const attention=[],active=[],completed=[],completedGroups=[];
  const seenKeys=new Set();

  const markKey=item=>{
    const keys=[item.timeline_id,item.active_run_id,item.run_id,item.id].filter(Boolean);
    if(keys.some(k=>seenKeys.has(k)))return false;
    for(const k of keys)seenKeys.add(k);
    return true;
  };

  const classifyItem=raw=>{
    const sourceKind=raw.source_kind||raw.topic_kind||(raw.run_id||raw.active_run_id?'native_run':'external_push');
    const sourceBadge=raw.source_badge||(sourceKind==='external_push'?'外部上报':'托管 Loop');
    const owner=raw.owner||raw.created_by||'';
    const tags=Array.isArray(raw.tags)?raw.tags:[];
    let topAnomaly=cleanHumanSummaryText(raw.top_anomaly||'');
    if(!topAnomaly&&raw.attention_count)topAnomaly=`${raw.attention_count} 项待你确认或排障`;

    const st=raw.overall_status||raw.status||'';
    const band=['failed','incomplete','fault','stalled'].includes(st)?'stopped':(['waiting_user','approval','unresolved'].includes(st)?'slow':(['completed','terminated','continued'].includes(st)?'completed':'healthy'));
    let bucket=raw.urgency_bucket||'';
    if(!['attention','active','completed'].includes(bucket)){
      const hasIssue=Boolean(topAnomaly||['failed','incomplete','stalled','fault','stale','waiting_user','approval','unresolved'].includes(st));
      if(hasIssue)bucket='attention';
      else if(['completed','terminated','continued'].includes(st))bucket='completed';
      else bucket='active';
    }

    const progressLine=cleanHumanSummaryText(raw.progress_text||raw.latest_progress||raw.headline||'');
    const subscribed=typeof raw.subscribed==='boolean'?raw.subscribed:(typeof raw.subscription?.subscribed==='boolean'?raw.subscription.subscribed:Boolean(raw.subscription?.route&&raw.subscription.route!=='workspace'));
    const subLabel=raw.subscription_label||raw.subscription?.label||'';
    const skipTags=new Set(['外部上报','外部伴随','external',String(owner||'').trim().toLowerCase()]);
    const meaningfulTag=tags.find(t=>typeof t==='string'&&t.trim()&&!skipTags.has(t.trim().toLowerCase()))||'';
    const primaryTag=raw.primary_tag||meaningfulTag||'';
    const groupKey=raw.topic_group_key!==undefined?raw.topic_group_key:(primaryTag?`${(owner||'_unsigned_').toLowerCase()}::${primaryTag.toLowerCase()}`:'');

    return {
      id:raw.timeline_id||raw.id,
      timeline_id:raw.timeline_id||(sourceKind==='external_push'?raw.id:''),
      run_id:raw.active_run_id||raw.run_id||(sourceKind==='native_run'&&String(raw.id||'').startsWith('r')?raw.id:''),
      external_key:raw.external_key||'',
      title:raw.title||raw.id||'未命名课题',
      loop_name:raw.loop_name||'',
      sourceKind,
      sourceBadge,
      owner,
      tags,
      primaryTag,
      groupKey,
      bucket,
      stateBand:band,
      stateLabel:raw.state_label||'',
      status:st,
      topAnomaly,
      progressLine,
      subscribed,
      subLabel,
      sparkline:raw.sparkline||null,
      primary_metric:raw.primary_metric||null,
      steps:Array.isArray(raw.steps)?raw.steps:[],
      step_progress:raw.step_progress||null,
      failure_count:Number(raw.failure_count||0),
      run_count:Number(raw.run_count||1),
      external_ref:raw.external_ref||null,
      can_migrate_to_loop:Boolean(raw.can_migrate_to_loop||sourceKind==='external_push'),
      lastActivityAt:raw.last_activity_at||0,
    };
  };

  if(Array.isArray(rawTriage)){
    for(const item of rawTriage){
      if(!markKey(item))continue;
      const norm=classifyItem(item);
      if(norm.bucket==='attention')attention.push(norm);
      else if(norm.bucket==='completed')completed.push(norm);
      else active.push(norm);
    }
  }

  const attnById=new Map((runs?.attention||[]).map(a=>[a.id,a]));
  for(const r of (runs?.active||[])){
    const att=attnById.get(r.id);
    const merged=att?{...r,attention_count:att.attention_count||r.attention_count||1}:r;
    if(!markKey({...merged,run_id:r.id}))continue;
    const norm=classifyItem({...merged,run_id:r.id,source_kind:'native_run'});
    if(norm.bucket==='attention')attention.push(norm);
    else active.push(norm);
  }
  for(const a of (runs?.attention||[])){
    if(!markKey({...a,run_id:a.id}))continue;
    attention.push(classifyItem({...a,run_id:a.id,source_kind:'native_run',urgency_bucket:'attention'}));
  }
  for(const r of (runs?.recent||[])){
    if(!markKey({...r,run_id:r.id}))continue;
    completed.push(classifyItem({...r,run_id:r.id,source_kind:'native_run',urgency_bucket:'completed'}));
  }

  const standaloneCompleted=[];
  if(completed.length){
    const byGroup=new Map();
    for(const item of completed){
      if(!item.groupKey){standaloneCompleted.push(item);continue;}
      if(!byGroup.has(item.groupKey))byGroup.set(item.groupKey,[]);
      byGroup.get(item.groupKey).push(item);
    }
    for(const [gKey,items] of byGroup){
      if(items.length>=2){
        const best=items[0];
        completedGroups.push({
          groupKey:gKey,
          owner:best.owner,
          tag:best.primaryTag,
          title:`#${best.primaryTag} 专题演进`,
          conclusion:best.progressLine||`最近完成：${best.title}`,
          topics:items,
        });
      }else{
        standaloneCompleted.push(items[0]);
      }
    }
  }

  return {attention,active,completedGroups,standaloneCompleted,totalCompleted:completedGroups.reduce((s,g)=>s+g.topics.length,0)+standaloneCompleted.length};
}

function triageStatePillHTML(item,isAttention=false){
  const st=item.status||'';
  const inAttention=Boolean(isAttention||item.bucket==='attention');
  if(['failed','fault','incomplete'].includes(st))return `<span class="five-state-pill is-stopped">🔴 ${esc(item.stateLabel||'执行失败')}</span>`;
  if(st==='stalled')return `<span class="five-state-pill is-stopped">🔴 ${esc(item.stateLabel||'心跳停滞')}</span>`;
  if(st==='waiting_user'||st==='approval'||st==='unresolved'||item.stateBand==='slow')return `<span class="five-state-pill is-slow">🟡 ${esc(item.stateLabel||'待处理')}</span>`;
  if(inAttention){
    const isHardErr=/失败|异常|故障|停滞|超时|error|fail|fault|oom/i.test(item.topAnomaly||'');
    return isHardErr
      ?`<span class="five-state-pill is-stopped">🔴 ${esc(item.stateLabel||'待处理')}</span>`
      :`<span class="five-state-pill is-slow">🟡 ${esc(item.stateLabel||'待处理')}</span>`;
  }
  if(st==='paused')return `<span class="five-state-pill is-prepared">⏸ ${esc(item.stateLabel||'已暂停')}</span>`;
  if(['completed','terminated','continued'].includes(st)||item.stateBand==='completed')return `<span class="five-state-pill is-completed">✅ ${esc(item.stateLabel||'已完成')}</span>`;
  return `<span class="five-state-pill is-healthy">🟢 ${esc(item.stateLabel||'运行中')}</span>`;
}

function renderTriageItemHTML(item,isAttention=false){
  const href=triageTopicHref(item,isAttention?'diagnosis':'');
  const metaParts=[item.loop_name,item.owner,item.run_count>1?`${item.run_count} 次运行`:''].filter(Boolean).join(' · ');
  const subTarget=item.timeline_id||item.id;
  const subBadge=subTarget?(item.subscribed
    ?`<button type="button" class="triage-sub-pill is-on" data-topic-subscribe="${esc(subTarget)}">🔔 ${esc(item.subLabel||'已订阅')}</button>`
    :(isAttention||item.bucket==='active'
      ?`<button type="button" class="triage-sub-pill" data-topic-subscribe="${esc(subTarget)}">🔕 订阅告警</button>`
      :'')):'';
  const sparkHtml=item.sparkline?inlineSparklineSVG(item.sparkline):'';
  const stepPill=stepProgressPillHTML(item.step_progress,item.steps);
  const metricPill=item.primary_metric?`<span class="sparkline-metric-pill">${esc(item.primary_metric.name)} <strong>${esc(item.primary_metric.value)}</strong></span>`:'';
  const extLink=item.external_ref?.url?`<a class="tag-chip tag-chip-sm" href="${esc(item.external_ref.url)}" target="_blank" rel="noopener noreferrer">↗ ${esc(item.external_ref.label||item.external_ref.system||'外部链接')}</a>`:'';
  const handoffBtn=item.can_migrate_to_loop&&item.timeline_id
    ?`<button type="button" class="btn-ghost companion-mini-btn l1-upgrade-btn" data-handoff-timeline="${esc(item.timeline_id)}">${item.failure_count>=1||isAttention?`✦ 已异常 ${Math.max(1,item.failure_count||1)} 次 · 迁移为原生 Loop`:'✦ 迁移为原生 Loop'}</button>`
    :'';
  const showProgressLine=Boolean(
    item.progressLine
    &&(!isAttention||item.progressLine!==item.topAnomaly)
    &&!(item.sourceKind==='external_push'&&isDuplicateMetricSummary(item.progressLine,item.primary_metric))
  );

  return `<li class="triage-card ${isAttention?'is-attention':''}">
    <div class="triage-card-top">
      <div class="triage-card-title-group">
        ${triageStatePillHTML(item,isAttention)}
        <a class="triage-title-link" href="${esc(href)}" data-route-link>${esc(item.title)}</a>
        <span class="topic-source-badge ${item.sourceKind==='external_push'?'is-readonly':'is-managed'}">${esc(item.sourceBadge)}</span>
        ${metaParts?`<small class="overview-run-meta">${esc(metaParts)}</small>`:''}
        ${extLink}
      </div>
      <div class="triage-card-right">
        ${stepPill}${metricPill}${sparkHtml}
        ${handoffBtn}
        ${subBadge}
        ${item.lastActivityAt?`<small class="muted mono">${esc(runDate(item.lastActivityAt))}</small>`:''}
      </div>
    </div>
    ${isAttention&&item.topAnomaly?`<div class="triage-diagnosis-line">🔴 ${esc(item.topAnomaly)}</div>`:''}
    ${showProgressLine?`<p class="triage-summary-line">${esc(item.progressLine)}</p>`:''}
  </li>`;
}

function renderTriageCompletedGroupHTML(group){
  const compareHref=routeHash({type:'compare',tag:group.tag});
  return `<li class="triage-series-item">
    <details class="triage-series-fold" data-preserve-key="${esc(group.groupKey||group.tag||group.title)}">
      <summary>
        <div class="triage-series-head-left">
          <span class="five-state-pill is-completed">✅ 完结专题组</span>
          <strong>${esc(group.title)}</strong>
          ${group.owner?`<small class="overview-run-meta">负责人 · ${esc(group.owner)}</small>`:''}
          ${group.conclusion?`<span class="triage-series-conclusion">${esc(group.conclusion)}</span>`:''}
        </div>
        <div class="triage-series-head-right">
          <span class="triage-expand-hint">展开 ${group.topics.length} 轮课题 ▾</span>
          <a class="button btn-ghost companion-mini-btn" href="${esc(compareHref)}" data-route-link>横向对比 →</a>
        </div>
      </summary>
      <ul class="triage-series-children">
        ${group.topics.map(t=>`<li class="triage-child-row">
          <a href="${esc(triageTopicHref(t))}" data-route-link>${esc(t.title)}</a>
          <span class="muted small">${esc(t.northStarLine||t.progressLine||'已完成')}</span>
          ${t.lastActivityAt?`<time class="muted mono small">${esc(runDate(t.lastActivityAt))}</time>`:''}
        </li>`).join('')}
      </ul>
    </details>
  </li>`;
}

function overviewChartsHTML(charts){
  if(!charts?.length)return '';
  return `<section class="overview-panel overview-charts">
    <header><h2>实时观测走势</h2>${navLink({type:'compare'},'进入横向对比 →')}</header>
    <div class="overview-chart-grid">${charts.map(chart=>`<article class="overview-chart-card">
      <div class="overview-chart-head"><div><strong>${esc(chart.run_title)}</strong><small>${esc(chart.name)}</small></div>
      <a href="${esc(routeHash({type:'run',id:chart.run_id}))}" data-route-link>查看 Run →</a></div>
      ${chart.summary?`<p class="small muted">${esc(chart.summary)}</p>`:''}
      ${observationFigure(chart.series)}
    </article>`).join('')}</div>
  </section>`;
}

const OVERVIEW_TAG_VISIBLE_LIMIT=10,OVERVIEW_COMPLETED_VISIBLE_LIMIT=12;
function tagPulseCardHTML(g){
  const ext=g.external_refs?.[0];
  return `<article class="tag-pulse-card ${g.attention_count?'has-attention':''}">
    <div class="tag-pulse-head">
      <a href="${esc(routeHash({type:'timelines',tag:g.tag}))}" data-route-link><strong>${esc(g.display_name||g.tag)}</strong></a>
      <span class="tag-pulse-counts">
        ${g.attention_count?`<span class="tp-dot is-attn">🔴 ${g.attention_count}</span>`:''}
        ${g.active_count?`<span class="tp-dot is-act">🟢 ${g.active_count}</span>`:''}
        ${g.completed_count?`<span class="tp-dot is-done">✅ ${g.completed_count}</span>`:''}
      </span>
    </div>
    <p class="small muted tag-pulse-sub">${esc(g.latest_title||'')} ${g.latest_progress?'· '+esc(g.latest_progress):''}</p>
    <div class="tag-pulse-foot">
      <small class="muted">托管 ${g.native_count} · 外部上报 ${g.external_count??g.l0_count??0}</small>
      <div style="display:flex;gap:6px;align-items:center">
        ${ext?.url?`<a class="small" href="${esc(ext.url)}" target="_blank" rel="noopener noreferrer">↗ 外部 Issue</a>`:''}
        <a class="small" href="${esc(routeHash({type:'compare',tag:g.tag}))}" data-route-link>横向对比 →</a>
      </div>
    </div>
  </article>`;
}
function tagGroupsPulseHTML(groups){
  if(!groups||!groups.length)return '';
  const visible=groups.slice(0,OVERVIEW_TAG_VISIBLE_LIMIT);
  const rest=groups.slice(OVERVIEW_TAG_VISIBLE_LIMIT);
  const moreHTML=rest.length
    ?`<details class="overview-more-fold" data-preserve-key="overview:more-tags"><summary>展开其余 ${rest.length} 个专题</summary><div class="tag-pulse-grid">${rest.map(tagPulseCardHTML).join('')}</div></details>`
    :'';
  return `<section class="overview-panel tag-pulse-panel" aria-label="按专题自动聚合">
    <header><h2>专题 / 团队全局态势（零录入自动聚合）</h2><span class="small muted">按 Timeline 标签自动归组，无需维护手工项目管理表</span></header>
    <div class="tag-pulse-grid">${visible.map(tagPulseCardHTML).join('')}</div>
    ${moreHTML}
  </section>`;
}

function workOverviewHTML(runs){
  const triage=normalizeOverviewTriageData(runs||{});
  const onlyAttention=typeof activeRoute==='object'&&activeRoute?.filter==='attention';

  const toolbarHTML=`<section class="triage-console-bar" aria-label="团队态势控制台">
    <div class="triage-kpi-pills">
      <span class="triage-kpi-pill ${triage.attention.length?'is-danger':''}">🔴 需介入排障 <strong>${triage.attention.length}</strong></span>
      <span class="triage-kpi-pill ${triage.active.length?'is-active':''}">🟢 运行中 <strong>${triage.active.length}</strong></span>
      <span class="triage-kpi-pill">✅ 近期完成 <strong>${triage.totalCompleted}</strong></span>
      ${onlyAttention?`<a class="tag-chip" href="#work/overview" data-route-link>显示全部 ×</a>`:''}
    </div>
    <div class="triage-toolbar-actions">
      ${navLink({type:'rsi'},'Loop 演进与规则固化 →')}
      ${navLink({type:'compare'},'横向对比 →')}
      <button type="button" class="primary" data-external-connect>+ 接入外部工作流</button>
    </div>
  </section>`;

  const pulseHTML=!onlyAttention?tagGroupsPulseHTML(runs?.tag_groups):'';

  const bucket1HTML=triage.attention.length
    ?`<section class="overview-panel triage-bucket is-bucket-attention" aria-label="需介入排障">
        <header><h2>🔴 需介入排障 <span>${triage.attention.length}</span></h2></header>
        <ul class="triage-list">${triage.attention.map(it=>renderTriageItemHTML(it,true)).join('')}</ul>
      </section>`
    :'';

  const bucket2HTML=!onlyAttention
    ?`<section class="overview-panel triage-bucket is-bucket-active" aria-label="运行中的课题">
        <header><h2>🟢 运行中的课题 <span>${triage.active.length}</span></h2>${navLink({type:'timelines'},'全部课题与任务 →')}</header>
        ${triage.active.length
          ?`<ul class="triage-list">${triage.active.map(it=>renderTriageItemHTML(it,false)).join('')}</ul>`
          :'<p class="muted">当前没有运行中的课题。可启动一个托管 Loop，或点击右上角「+ 接入外部工作流」。</p>'}
      </section>`
    :'';

  const completedItems=[
    ...triage.completedGroups.map(renderTriageCompletedGroupHTML),
    ...triage.standaloneCompleted.map(it=>renderTriageItemHTML(it,false)),
  ];
  const hasCompleted=completedItems.length>0;
  const completedMore=completedItems.length>OVERVIEW_COMPLETED_VISIBLE_LIMIT
    ?`<details class="overview-more-fold" data-preserve-key="overview:more-completed"><summary>展开其余 ${completedItems.length-OVERVIEW_COMPLETED_VISIBLE_LIMIT} 项近期完成</summary><ul class="triage-list">${completedItems.slice(OVERVIEW_COMPLETED_VISIBLE_LIMIT).join('')}</ul></details>`
    :'';
  const bucket3HTML=(!onlyAttention&&hasCompleted)
    ?`<section class="overview-panel triage-bucket is-bucket-completed" aria-label="近期完成">
        <header><h2>✅ 近期完成 <span>${triage.totalCompleted}</span></h2>${navLink({type:'compare'},'跨实验对比 →')}</header>
        <ul class="triage-list">
          ${completedItems.slice(0,OVERVIEW_COMPLETED_VISIBLE_LIMIT).join('')}
        </ul>
        ${completedMore}
      </section>`
    :'';

  return `${toolbarHTML}<div class="triage-overview-stack">
    ${pulseHTML}
    ${bucket1HTML}
    ${bucket2HTML}
    ${!onlyAttention?overviewChartsHTML(runs?.active_charts):''}
    ${bucket3HTML}
  </div>`;
}

async function refreshWorkOverview(force=false){
  if(page!=='overview')return;
  if(workOverviewBusy){
    if(!force)return workOverviewPromise;
    workOverviewQueuedForce=true;
    await workOverviewPromise;
    if(page!=='overview')return;
    return workOverviewBusy?workOverviewPromise:refreshWorkOverview(true);
  }
  if(!force&&Date.now()-workOverviewLast<6000)return;
  workOverviewBusy=true;workOverviewLast=Date.now();
  workOverviewPromise=(async()=>{
    try{
      const sig=typeof globalThis.AbortSignal?.timeout==='function'?globalThis.AbortSignal.timeout(runViewTimeout):undefined;
      const runs=await api('workbench',undefined,{signal:sig});
      if(page!=='overview')return;
      const html=workOverviewHTML(runs);
      const box=$('work-overview-content');
      if(html!==workOverviewSignature&&box){
        if(typeof patchPreservingState==='function')patchPreservingState(box,html,{preserveSelection:!force});
        else{box.innerHTML=html;box.lastMarkup=html;}
        if(box.lastMarkup===html)workOverviewSignature=html;
      }
    }catch(error){
      if(page==='overview'&&!workOverviewSignature){
        const box=$('work-overview-content');
        if(box){box.innerHTML=`<p class="notice">读取工作台失败 · ${esc(error.message)}</p>`;box.lastMarkup='';}
      }
    }finally{workOverviewBusy=false;workOverviewPromise=null;}
  })();
  await workOverviewPromise;
  if(workOverviewQueuedForce&&page==='overview'){
    workOverviewQueuedForce=false;
    return refreshWorkOverview(true);
  }
}

/* ---------- Tasks Library (#work/timelines) ---------- */

let workLibrarySerial=0,workTimelineSerial=0;
const workEntryLabels={note:'记录',progress:'进展',decision:'决定',action:'执行',change:'目标 / 限制变更',view:'工作概览',state:'业务状态',result:'已保存结果',alert:'异常诊断',milestone:'里程碑'};
const timelineGroupPages=new Map(),openTimelineGroups=new Set(),selectedCompareTimelines=new Set();
let currentTimelineTags=[];

function timelineCompareBarHTML(){
  const n=selectedCompareTimelines.size;
  return `<div id="timeline-compare-bar" class="compare-select-bar" ${n?'':'hidden'}><span>已选 <strong>${n}</strong> 条任务</span><div><button type="button" class="primary" id="timeline-compare-go">横向对比 →</button><button type="button" id="timeline-compare-clear">清空</button></div></div>`;
}
function syncTimelineCompareBar(){
  const bar=$('timeline-compare-bar');
  if(!bar)return;
  const n=selectedCompareTimelines.size;
  bar.hidden=!n;
  const count=bar.querySelector('strong');
  if(count)count.textContent=String(n);
}

function timelineCards(items){
  return `<div class="progress-list">${items.map(t=>{
    const progress=t.progress,run=t.active_run;
    const isExternal=Boolean(t.source_kind==='external_push'||(t.external&&!run&&!t.active_run_id));
    const isManaged=Boolean(!isExternal&&(run||t.active_run_id||t.loop_id||t.loop_name));
    const timelineUrl=esc(routeHash({type:'timeline',id:t.id}));
    const sourceBadge=isExternal
      ?`<span class="topic-source-badge is-readonly">外部上报</span>`
      :(isManaged?`<span class="topic-source-badge is-managed">托管 Loop</span>`:`<span class="topic-source-badge is-pending">临时工作</span>`);

    const summaryText=cleanHumanSummaryText(
      t.top_anomaly||t.external?.headline||progress?.text,
      t.objective?'目标 · '+t.objective:'尚无进展记录'
    );
    const st=t.external?.status||run?.status||'';
    const isLiveOrBroken=Boolean(t.top_anomaly||['running','executing','waiting','stalled','failed','fault','paused','waiting_user'].includes(st));
    const isSubscribed=typeof t.subscribed==='boolean'?t.subscribed:(typeof t.subscription?.subscribed==='boolean'?t.subscription.subscribed:Boolean(t.subscription?.route&&t.subscription.route!=='workspace'));
    const unsubWarn=(!isSubscribed&&isLiveOrBroken&&(isExternal||run||t.active_run_id))
      ?`<span class="topic-unsub-warn" title="当前在途或存在异常，尚未订阅外部通知出口">🔕 未订阅告警</span>`
      :(isSubscribed?`<span class="topic-sub-ok">🔔 ${esc(t.subscription_label||t.subscription?.label||'已订阅')}</span>`:'');

    const runLink=run
      ?`<a class="work-run-link" href="${esc(routeHash({type:'run',id:run.id}))}" data-route-link>${typeof timelineRunLabel==='function'?timelineRunLabel(run.status):'当前 Run'} · ${esc(run.title||run.id)} ${badge(run.status)}</a>`
      :(isExternal?`<span class="muted small">${esc([t.external?.stage,t.external?.status].filter(Boolean).join(' · ')||'外部上报')}</span>`:'');
    const tags=(t.tags||[]).map(tag=>`<a class="tag-chip tag-chip-sm" href="${esc(routeHash({type:'compare',tag}))}" data-route-link>#${esc(tag)}</a>`).join('');
    const stepPill=isExternal?stepProgressPillHTML(t.step_progress,t.steps||t.external?.steps):'';

    return `<article class="progress-list-row progress-list-selectable">
      <input type="checkbox" class="compare-check" data-select-timeline="${esc(t.id)}" aria-label="选择对比 ${esc(t.title||t.objective||t.id)}" ${selectedCompareTimelines.has(t.id)?'checked':''}>
      <a class="work-title-link" href="${timelineUrl}" data-route-link>
        <div class="task-row-badges">${sourceBadge}${stepPill}${t.loop_name&&!isExternal?`<small>${esc(t.loop_name)}</small>`:''}${t.owner?`<small>👤 ${esc(t.owner)}</small>`:''}${unsubWarn}</div>
        <h3>${esc(t.title||t.objective||t.id)}</h3>
        <p>${esc(summaryText)}</p>
        ${t.user_action?`<strong class="work-action-note">等待你处理 · ${esc(t.user_action.label)}</strong>`:''}
      </a>
      <div class="list-meta">${tags?`<div class="tag-list tag-list-right">${tags}</div>`:''}${runLink}<time>${esc(runDate(progress?.at||t.external?.last_report_at||t.created_at))}</time></div>
    </article>`;
  }).join('')}</div>`;
}

async function workbenchPage(args){
  const data=await platformCall('list_timelines',args);
  const list=Array.isArray(data?.timelines)?data.timelines:[];
  const missingIds=[];
  for(const item of list){
    if(item.active_run){
      if(!item.user_action&&item.active_run.user_action)item.user_action=item.active_run.user_action;
    }else if(item.active_run_id){
      missingIds.push(item.active_run_id);
    }
  }
  if(missingIds.length){
    const {runs}=await platformCall('list_runs',{run_ids:missingIds,archived:'include',limit:missingIds.length});
    const byId=new Map(runs.map(r=>[r.id,r]));
    for(const item of list){
      if(item.active_run||!item.active_run_id)continue;
      const run=byId.get(item.active_run_id);
      if(!item.user_action&&run?.user_action)item.user_action=run.user_action;
      item.active_run=run;
    }
  }
  return data;
}

let libraryReadAt=0,libraryMarkup='',timelineQueryTimer;
async function showWorkLibrary(background=false){
  if(background && Date.now()-libraryReadAt<10000)return;
  libraryReadAt=Date.now();
  const serial=++workLibrarySerial;
  const activeTag=activeRoute.tag||'';
  const query=($('timelines-query')?.value||'').trim();
  const listEl=$('timelines-list');
  const hasContent=typeof hasRenderedContent==='function'?hasRenderedContent(listEl):Boolean(listEl?.innerHTML?.trim());
  let loadToken=0;
  if(!background){
    if(hasContent&&typeof beginLoading==='function')loadToken=beginLoading(listEl);
    else if(hasContent&&typeof setLoadingState==='function')setLoadingState(listEl,true);
    else if(listEl)listEl.innerHTML='<p class="empty-inline">正在读取任务…</p>';
  }
  try{
    const args={...(activeTag?{tag:activeTag}:{}),...(query?{query}:{}),limit:(activeTag||query)?30:6};
    const data=await workbenchPage(args);
    if(serial!==workLibrarySerial||page!=='timelines')return;
    const tags=data.tags||[];
    const tagBar=(tags.length||activeTag)?`<div class="timeline-filter-bar"><div class="tag-list"><a class="tag-chip ${activeTag?'':'active'}" href="#work/timelines" data-route-link>全部</a>${tags.map(t=>`<a class="tag-chip ${activeTag===t.tag?'active':''}" href="${esc(routeHash({type:'timelines',tag:t.tag}))}" data-route-link>#${esc(t.tag)} <span>${t.count}</span></a>`).join('')}</div>${activeTag?`<a class="button primary" href="${esc(routeHash({type:'compare',tag:activeTag}))}" data-route-link>对比 #${esc(activeTag)} →</a>`:''}</div>`:'';
    let bodyHTML;
    if(activeTag||query){
      bodyHTML=data.timelines.length?timelineCards(data.timelines):`<div class="work-empty"><span aria-hidden="true">◎</span><h3>没有匹配的任务</h3><p>${activeTag?`标签 #${esc(activeTag)} 下暂无符合条件的任务。`:'换个关键词试试，或清空搜索条件。'}</p></div>`;
    }else{
      bodyHTML=data.groups.length?(data.timelines.length?timelineCards(data.timelines):'')+'<h3 class="work-section-title">按 Loop 浏览</h3>'+data.groups.map(g=>{
        const key=JSON.stringify(g.loop_id);
        return `<details class="timeline-group" data-timeline-group="${esc(key)}" ${openTimelineGroups.has(key)?'open':''}><summary><span class="timeline-group-icon" aria-hidden="true">${g.loop_id===null?'◎':'◇'}</span><span class="timeline-group-name"><strong>${esc(g.name)}</strong><small>${g.loop_id===null?'外部上报工作流或未绑定 Loop 的课题':esc(g.loop_id)}</small></span><span class="timeline-group-count">${g.count} 条 Timeline</span><span class="timeline-group-chevron" aria-hidden="true">›</span></summary><div class="timeline-group-body"></div></details>`;
      }).join(''):'<div class="work-empty"><span aria-hidden="true">◎</span><h3>从一件想做的事开始</h3><p>与 Agent 讨论目标，或点击右上角「+ 接入外部工作流」让外部 Agent 主动上报，统一追踪课题结论与异常止损。</p></div>';
    }
    const html=tagBar+timelineCompareBarHTML()+bodyHTML;
    if(background && html===libraryMarkup)return;
    if(background && ((typeof hasTextSelection==='function'&&hasTextSelection(listEl))||(typeof hasFocusedFormControl==='function'&&hasFocusedFormControl(listEl))))return;
    const savedBodies=new Map();
    for(const group of (listEl?.querySelectorAll?.('[data-timeline-group][open]')||[])){
      const gb=group.querySelector?.('.timeline-group-body');
      if(gb?.innerHTML)savedBodies.set(group.dataset.timelineGroup,{html:gb.innerHTML,lastMarkup:gb.lastMarkup,loaded:group.dataset.loaded});
    }
    listEl.innerHTML=html;libraryMarkup=html;
    const openGroups=[...(listEl?.querySelectorAll?.('[data-timeline-group][open]')||[])];
    for(const group of openGroups){
      const saved=savedBodies.get(group.dataset.timelineGroup);
      if(saved){
        const gb=group.querySelector?.('.timeline-group-body');
        if(gb){gb.innerHTML=saved.html;gb.lastMarkup=saved.lastMarkup;}
        if(saved.loaded)group.dataset.loaded=saved.loaded;
      }
    }
    await Promise.all(openGroups.map(group=>loadTimelineGroup(group,undefined,{background:background||savedBodies.has(group.dataset.timelineGroup)})));
  }finally{
    if(loadToken){
      if(typeof endLoading==='function')endLoading(listEl,loadToken);
      else if(serial===workLibrarySerial&&typeof setLoadingState==='function')setLoadingState(listEl,false);
    }
  }
}

async function loadTimelineGroup(element,offset,{background=false}={}){
  if(offset===undefined&&element.dataset.loading==='true')return;
  element.dataset.loading='true';
  const key=element.dataset.timelineGroup,loopId=JSON.parse(key);
  const previous=timelineGroupPages.get(key);
  offset??=previous?.offset||0;
  const request=Symbol('timeline-group');
  timelineGroupPages.set(key,{offset,request});
  const body=element.querySelector('.timeline-group-body');
  const hasBody=typeof hasRenderedContent==='function'?hasRenderedContent(body):Boolean(body?.innerHTML?.trim());
  let loadToken=0;
  if(!background){
    if(hasBody&&typeof beginLoading==='function')loadToken=beginLoading(body);
    else if(hasBody&&typeof setLoadingState==='function')setLoadingState(body,true);
    else body.innerHTML='<p class="small muted">正在读取…</p>';
  }
  try{
    const data=await workbenchPage({...(loopId===null?{unbound:true}:{loop_id:loopId}),offset,limit:12});
    if(!element.isConnected||timelineGroupPages.get(key)?.request!==request)return;
    if(offset&&offset>=data.total)return loadTimelineGroup(element,data.total?Math.floor((data.total-1)/12)*12:0,{background});
    element.dataset.loaded='true';
    const nextHtml=timelineCards(data.timelines)+`<div class="timeline-group-pagination"><span>${data.total?`${offset+1}–${offset+data.timelines.length} / ${data.total}`:'暂无 Timeline'}</span><div><button data-timeline-page="${Math.max(0,offset-12)}" ${offset?'':'disabled'}>上一页</button><button data-timeline-page="${data.next_offset??offset}" ${data.next_offset===null?'disabled':''}>下一页</button></div></div>`;
    if(background&&typeof hasTextSelection==='function'&&hasTextSelection(body))return;
    if(body.lastMarkup!==nextHtml){body.innerHTML=nextHtml;body.lastMarkup=nextHtml;}
  }catch(error){
    if(element.isConnected&&timelineGroupPages.get(key)?.request===request&&!background){
      body.innerHTML=`<p class="small monitor-warning">读取失败：${esc(error.message)}</p><button data-timeline-page="${offset}">重试</button>`;
      body.lastMarkup='';
    }
  }finally{
    if(timelineGroupPages.get(key)?.request===request)element.dataset.loading='false';
    if(loadToken){
      if(typeof endLoading==='function')endLoading(body,loadToken);
      else if(timelineGroupPages.get(key)?.request===request&&typeof setLoadingState==='function')setLoadingState(body,false);
    }
  }
}
document.addEventListener('toggle',event=>{
  const group=event.target;
  if(!group.matches?.('[data-timeline-group]'))return;
  if(group.open){openTimelineGroups.add(group.dataset.timelineGroup);if(group.dataset.loaded!=='true')loadTimelineGroup(group);}
  else openTimelineGroups.delete(group.dataset.timelineGroup);
},true);

/* ---------- Interactive Charts & Evidence Links ---------- */

function sourceTaskLink(data,runId,taskId){
  if(!runId || !taskId || !data.runs?.some(r=>r.id===runId))return '';
  return `<a class="progress-link" href="${esc(routeHash({type:'run',id:runId,task:taskId}))}" data-route-link>查看来源节点 ↗</a>`;
}
function evidenceHTML(refs,id,data,sourceTimeline){
  if(!Array.isArray(refs)||!refs.length)return '';
  return refs.map(r=>{
    if(r.run_id && !r.deleted && sourceTimeline===id && !r.record && !r.type)
      return `<a class="progress-link" href="${esc(routeHash({type:'run',id:r.run_id,task:r.task_id}))}" data-route-link>${r.task_id?'查看来源节点':'查看来源 Run'} ↗</a>`;
    if(r.record && r.revision)return `<button class="progress-link" data-work-result="${esc(r.record)}" data-result-revision="${esc(r.revision)}" data-result-timeline="${esc(id)}">${refs.length===1?'查看结果':'结果 · '+esc(r.record)}</button>`;
    if(r.type && r.id && r.revision)return `<button class="progress-link" data-business-timeline="${esc(id)}" data-business-type="${esc(r.type)}" data-business-id="${esc(r.id)}" data-business-revision="${esc(r.revision)}">${esc(r.type)} · ${esc(r.id)}</button>`;
    if(data && r.run_id && r.task_id){
      const link=sourceTaskLink(data,r.run_id,r.task_id);if(link)return link;
    }
    return readerJSON('来源',r);
  }).join('')+'<div class="business-record-detail"></div>';
}

function stateSummaryText(record){
  const summary=record.summary||{};
  const value=Object.keys(summary).length===1 && Object.hasOwn(summary,'value')?summary.value:summary;
  if(value!==null && typeof value!=='object')return cleanHumanSummaryText(String(value));
  if(value&&typeof value==='object'&&(value.headline||value.summary)){
    const parts=[value.headline,value.summary].filter(Boolean);
    if(parts.length)return cleanHumanSummaryText(parts.join(' · '));
  }
  const fields=Object.entries(value||{}).filter(([k,v])=>v!==null && typeof v!=='object' && !['mode','path','structure_fingerprint'].includes(k));
  return cleanHumanSummaryText(fields.map(([k,v])=>k+' · '+v).join(' · ')) || record.type+' · '+record.id;
}

function recentRecords(rows){
  const rest=rows.slice(3);
  return rows.slice(0,3).join('')+(rest.length?`<details class="work-archive"><summary>展开其余 ${rest.length} 条记录</summary>${rest.join('')}</details>`:'');
}
function businessStateCards(state,id,data){
  if(!state?.total)return '';
  const filtered=(state.records||[]).filter(r=>r.type!=='external_round');
  if(!filtered.length)return '';
  const cards=filtered.map(r=>`<article class="work-entry"><strong>${esc(r.type)} · ${esc(r.id)}</strong><p>${esc(stateSummaryText(r))}</p><button data-business-timeline="${esc(id)}" data-business-type="${esc(r.type)}" data-business-id="${esc(r.id)}" data-business-revision="${esc(r.revision)}">查看记录</button> ${sourceTaskLink(data,r.run_id,r.task_id)}<div class="business-record-detail"></div></article>`);
  return `<section class="work-history"><h3>业务状态 <span>${filtered.length}</span></h3>${recentRecords(cards)}${state.complete?'':'<p class="small muted">当前显示前 '+filtered.length+' 条，完整记录可通过读取工具分页查询。</p>'}</section>`;
}
function savedResultsHTML(data,id){
  const featured=data.progress?.kind==='result'?data.progress.refs?.[0]:null;
  const records=(data.results?.records||[]).filter(r=>r.id!==featured?.record||r.revision!==featured?.revision);
  if(!records.length)return '';
  return `<section class="work-history"><h3>${featured?'此前结果':'已保存结果'}</h3>${recentRecords(records.map(r=>`<article class="work-entry"><div class="work-entry-meta"><strong>${esc(r.summary||r.type||'节点结果')}</strong><time>${esc(runDate(r.at))}</time></div><button data-work-result="${esc(r.id)}" data-result-timeline="${esc(id)}" data-result-revision="${r.revision}">查看结果</button> ${sourceTaskLink(data,r.source_run_id,r.task_id)}<div class="business-record-detail"></div></article>`))}${data.results.complete?'':'<p class="small muted">这里显示最近 50 份结果，下载文件包含全部记录。</p>'}</section>`;
}
function importSourceHTML(data){
  const source=data.timeline?.import_source;
  if(!source)return '';
  return `<section class="timeline-portable"><div class="timeline-portable-heading"><span class="timeline-mark" aria-hidden="true">◎</span><div><strong>从已有进度继续</strong><p>让 Agent 读取这条 Timeline，选择本平台的相关 Loop 推进任务。</p></div></div><details><summary>导入来源</summary><p class="small muted">${esc(source.exported_at?'导出于 '+runDate(source.exported_at):'来自另一份 Timeline')}。已导入任务进度，外部文件仍保留为引用。</p></details></section>`;
}

function chartPoint(x,y,r,label,position,value,className=''){
  return `<circle class="${className}" cx="${x}" cy="${y}" r="${r}" data-chart-point data-chart-label="${esc(label)}" data-chart-position="${esc(position)}" data-chart-value="${esc(value)}"/>`;
}
function chartTooltip(showTime=false){
  return `<output class="chart-tooltip" aria-live="polite" hidden><span class="sr-only" data-chart-description></span><span data-chart-reading></span>${showTime?'<small data-chart-time aria-hidden="true"></small>':''}</output>`;
}
const chartSelections=new WeakMap();
let selectedChart=null;
function chartSelection(svg){
  if(!chartSelections.has(svg)){
    const legends=new Map([...svg.parentElement.querySelectorAll('[data-chart-legend]')].map(el=>[el.dataset.chartLegend,el]));
    const points=[...svg.querySelectorAll('[data-chart-point]')].map(element=>({element,
      x:element.cx.baseVal.value,y:element.cy.baseVal.value,legend:legends.get(element.parentElement.dataset.chartSeries)
    })).sort((a,b)=>a.x-b.x||a.y-b.y);
    chartSelections.set(svg,{points,index:-1});
  }
  return chartSelections.get(svg);
}
function chartSelect(svg,index){
  const figure=svg.parentElement,state=chartSelection(svg),tooltip=figure.querySelector('.chart-tooltip');
  if(index===state.index)return;
  const previous=state.points[state.index];
  previous?.element.classList.remove('active');previous?.legend?.classList.remove('active');
  state.index=index;
  if(index<0){
    if(selectedChart===svg)selectedChart=null;
    tooltip.hidden=true;return;
  }
  if(selectedChart&&selectedChart!==svg)chartSelect(selectedChart,-1);
  selectedChart=svg;
  const {x,y,element,legend}=state.points[index];
  element.classList.add('active');legend?.classList.add('active');
  const {chartLabel,chartPosition,chartValue}=element.dataset;
  tooltip.querySelector('[data-chart-description]').textContent=`${chartLabel}，${chartPosition}，`;
  tooltip.querySelector('[data-chart-reading]').textContent=chartValue;
  const time=tooltip.querySelector('[data-chart-time]');
  if(time)time.textContent=chartPosition;
  tooltip.hidden=false;
  const screen=new DOMPoint(x,y).matrixTransform(svg.getScreenCTM());
  const frame=figure.getBoundingClientRect(),width=tooltip.offsetWidth,height=tooltip.offsetHeight;
  const left=screen.x-frame.left-width/2,above=screen.y-frame.top-height-7;
  tooltip.style.left=Math.max(2,Math.min(left,frame.width-width-2))+'px';
  tooltip.style.top=(above>=0?above:screen.y-frame.top+7)+'px';
}
function chartPointer(event){
  if(event.type==='pointermove'&&event.pointerType==='touch')return;
  const svg=event.target.closest('svg[data-interactive-chart]');
  const matrix=svg?.getScreenCTM();
  if(!matrix)return;
  const {points,index}=chartSelection(svg);
  let nearest=-1,distance=(event.pointerType==='touch'?22:11)**2;
  for(const [i,{x,y}] of points.entries()){
    const dx=matrix.a*x+matrix.c*y+matrix.e-event.clientX;
    const dy=matrix.b*x+matrix.d*y+matrix.f-event.clientY;
    const squared=dx*dx+dy*dy;
    if(squared<distance||(squared===distance&&i===index)){nearest=i;distance=squared;}
  }
  if(event.type==='pointerdown'&&nearest>=0&&nearest===index){
    const {x,y}=points[index],samePoint=p=>p.x===x&&p.y===y;
    const next=points.findIndex((point,i)=>i>index&&samePoint(point));
    nearest=next<0?points.findIndex(samePoint):next;
  }
  chartSelect(svg,nearest);
}
document.addEventListener('pointermove',chartPointer);
document.addEventListener('pointerdown',event=>{
  if(selectedChart&&!selectedChart.contains(event.target))chartSelect(selectedChart,-1);
  chartPointer(event);
});
document.addEventListener('pointerout',event=>{
  const svg=event.target.closest('svg[data-interactive-chart]');
  if(svg&&!svg.contains(event.relatedTarget)&&!svg.matches(':focus-visible')&&event.pointerType!=='touch')chartSelect(svg,-1);
});
document.addEventListener('focusout',event=>{
  if(event.target.matches('svg[data-interactive-chart]'))chartSelect(event.target,-1);
});
document.addEventListener('keydown',event=>{
  const svg=event.target;
  if(!svg.matches('svg[data-interactive-chart]'))return;
  const {points,index}=chartSelection(svg),last=points.length-1;
  const next={ArrowLeft:Math.max(0,index-1),ArrowRight:Math.min(last,index+1),Home:0,End:last,Escape:-1};
  if(!Object.hasOwn(next,event.key))return;
  event.preventDefault();chartSelect(svg,next[event.key]);
});
function obsChartGradId(lines){
  const key=lines.map(s=>`${s.label}:${s.points.length}:${s.points[0]?.join(',')}:${s.points.at(-1)?.join(',')}`).join('|');
  let h=0;for(let i=0;i<key.length;i++)h=((h<<5)-h+key.charCodeAt(i))|0;
  return 'obs-area-'+((h>>>0).toString(36));
}
function observationFigure(series){
  const lines=series.filter(s=>s.points.length);
  if(!lines.length)return '';
  let x0=Infinity,x1=-Infinity,y0=Infinity,y1=-Infinity;
  for(const line of lines)for(const [x,y] of line.points){
    x0=Math.min(x0,x);x1=Math.max(x1,x);y0=Math.min(y0,y);y1=Math.max(y1,y);
  }
  const padY=y1===y0?Math.abs(y0||1)*0.1:(y1-y0)*0.08;
  const loY=y0-padY,hiY=y1+padY;
  const x=v=>46+(x1===x0?.5:(v-x0)/(x1-x0))*490;
  const y=v=>108-(hiY===loY?.5:(v-loY)/(hiY-loY))*90;
  const colors=['var(--chart-1)','var(--chart-2)','var(--chart-3)','var(--chart-4)','var(--chart-6)'];
  const gradId=obsChartGradId(lines);
  const marks=lines.map((line,i)=>{
    const color=colors[i%colors.length];
    const coords=line.points.map(([a,b])=>[x(a),y(b)]);
    const points=coords.map(([cx,cy])=>cx.toFixed(1)+','+cy.toFixed(1)).join(' ');
    const area=i===0&&coords.length>1
      ?'<path class="chart-area" d="M'+coords[0][0].toFixed(1)+',108 L'+coords.map(([cx,cy])=>cx.toFixed(1)+','+cy.toFixed(1)).join(' L')+' L'+coords[coords.length-1][0].toFixed(1)+',108 Z" fill="url(#'+gradId+')"/>'
      :'';
    return '<g fill="'+color+'" data-chart-series="'+i+'">'+area+'<polyline fill="none" stroke="'+color+'" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" points="'+points+'"/>'+
      line.points.map(([a,b])=>chartPoint(x(a).toFixed(1),y(b).toFixed(1),3.5,line.label,a,b)).join('')+'</g>';
  }).join('');
  const number=n=>esc(new Intl.NumberFormat('zh-CN',{maximumFractionDigits:3}).format(n));
  return '<figure class="observation-chart interactive-chart"><svg viewBox="0 0 560 135" data-interactive-chart tabindex="0" role="group" aria-label="'+esc(lines.map(s=>s.label).join('、'))+'，使用方向键查看数据点"><defs><linearGradient id="'+gradId+'" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="'+colors[0]+'" stop-opacity="0.14"/><stop offset="100%" stop-color="'+colors[0]+'" stop-opacity="0"/></linearGradient></defs><line x1="46" y1="18" x2="536" y2="18" stroke="var(--chart-grid)"/><line x1="46" y1="63" x2="536" y2="63" stroke="var(--chart-grid)"/><line x1="46" y1="108" x2="536" y2="108" stroke="var(--chart-axis)"/><g fill="currentColor" font-size="10"><text x="40" y="22" text-anchor="end">'+number(y1)+'</text><text x="40" y="111" text-anchor="end">'+number(y0)+'</text><text x="46" y="126">'+number(x0)+'</text><text text-anchor="end" x="536" y="126">'+number(x1)+'</text></g>'+marks+'</svg>'+chartTooltip()+'<figcaption>'+
    lines.map((s,i)=>'<span data-chart-legend="'+i+'" style="color:'+colors[i%colors.length]+'">● '+esc(s.label)+'</span>').join(' · ')+'</figcaption></figure>';
}

/* ---------- Unified Topic Detail on #work/timelines/<id> ---------- */

function observationHTML(data,featured,opts={}){
  if(!data||(!data.views?.length&&!data.arrangements?.length))return '';
  const suppressSeries=Boolean(opts.suppressSeries);
  const views=new Map((data.views||[]).map(v=>[v.name,v])),plans=new Map((data.arrangements||[]).map(a=>[a.name,a]));
  const names=Array.from(new Set([...(featured?[featured]:[]),...plans.keys(),...views.keys()])).filter(name=>{
    if(!suppressSeries)return true;
    const view=views.get(name),plan=plans.get(name);
    return Boolean(plan||view?.view?.image_png);
  });
  if(!names.length)return '';
  const triggerLabels={result:'结果提交',state:'业务状态更新',task:'任务状态变化',run:'运行状态变化',current_run:'接续运行变化',run_deleted:'运行删除',signal:'指定事件发生'};
  const showLead=Boolean(featured&&names.includes(featured));
  return '<section class="work-history">'+(showLead?'':'<h3>工作概览</h3>')+names.map(name=>{
    const view=views.get(name),plan=plans.get(name);
    const status={pending:'等待生成',claimed:'等待生成',preparing:'正在生成',running:'正在生成',remote:'等待执行端',failed:'生成失败',unknown:'上次状态待确认'}[plan?.status];
    const lead=showLead&&name===featured;
    const chartFig=suppressSeries?'':observationFigure(view?.view?.series||[]);
    return (lead?'<article class="progress-focus"><div class="focus-label">'+esc(name)+'<time>'+esc(runDate(view.at))+'</time></div>':'<article class="work-entry"><strong>'+esc(name)+'</strong>')+
      (status?'<p class="small">'+esc(status)+(plan.error?' · '+esc(plan.error):'')+'</p>':'')+
      (view?(view.view.summary?(lead?'<h3>':'<p>')+esc(view.view.summary)+(lead?'</h3>':'</p>'):'')+chartFig+(view.view.image_png?'<img class="observation-image" alt="'+esc(name)+'" src="data:image/png;base64,'+esc(view.view.image_png)+'">':'')+(lead?'':'<small class="muted">'+esc(runDate(view.at))+'</small>'):'')+
      (plan?'<details><summary>当前安排</summary><p>'+esc(plan.description||'')+'</p><p class="small muted">'+esc(plan.on?(triggerLabels[plan.on.kind]||plan.on.kind)+'时更新':plan.next_at?'定时生成':'手动生成')+
        (plan.next_at?' · 下次 '+esc(runDate(plan.next_at)):'')+'</p><button data-refresh-observation="'+esc(name)+'" data-observation-run="'+esc(plan.run_id)+'">立即生成</button></details>':'')+'</article>';
  }).join('')+'</section>';
}

let timelineActiveLens='cockpit',timelineSelectedStep='',timelineCockpitMetric='',timelineFocusedRound='',currentTimelineTopicData=null;
const timelinePolarityOverrides=new Map();

function timelineCockpitSource(data){
  if(!data)return null;
  if(data.source_kind==='external_push')return data;
  if(data.workspace_run)return data.workspace_run;
  return null;
}

function renderExternalTopicPanelHTML(data,id){
  const source=timelineCockpitSource(data);
  if(!source)return '';
  if(typeof RunCockpit!=='undefined'&&typeof RunCockpit.renderTopicWorkspace==='function'){
    const lens=source.source_kind==='external_push'||timelineActiveLens!=='topology'?timelineActiveLens:'cockpit';
    return RunCockpit.renderTopicWorkspace(source,{
      lens,
      selectedStepId:timelineSelectedStep,
      selectedMetric:timelineCockpitMetric,
      focusedRound:timelineFocusedRound,
      polarityOverrides:timelinePolarityOverrides,
      showSubscription:false,
      showExternalRef:false,
    });
  }
  if(data?.source_kind!=='external_push')return '';
  const st=data.status||'running';
  const stepRailHTML=renderExternalStepRailHTML(data.steps,data.step_progress);
  const incidents=Array.isArray(data.incidents)?data.incidents:[];
  const hasIncident=incidents.length>0||st==='failed'||st==='stalled';
  const incidentHTML=hasIncident?`<section class="ext-push-incident ${st==='stalled'?'is-stalled':''}" id="topic-diagnosis">
    <div class="ext-push-incident-head"><strong>${st==='stalled'?'⚠️ 外部上报心跳超时停滞':'🔴 外部工作流异常诊断'}</strong></div>
    ${(incidents.length?incidents:[{summary:data.headline||'外部进程异常或中断',excerpt:''}]).map(inc=>`<div><p>${esc(inc.summary||inc.message||'')}</p>${inc.excerpt?`<pre class="companion-log-pre">${esc(inc.excerpt)}</pre>`:''}</div>`).join('')}
  </section>`:'';
  return `<div class="ext-push-stack">${stepRailHTML}${incidentHTML}</div>`;
}

function bindTimelineCockpit(layersEl,id){
  if(!layersEl||typeof RunCockpit==='undefined'||typeof RunCockpit.bindCockpit!=='function')return;
  const repatch=()=>{
    const nextHtml=renderExternalTopicPanelHTML(currentTimelineTopicData,id);
    if(typeof RunCockpit.patchDOM==='function')RunCockpit.patchDOM(layersEl,nextHtml,{preserveSelection:false});
    else {layersEl.innerHTML=nextHtml;layersEl.lastMarkup=nextHtml;}
  };
  RunCockpit.bindCockpit(layersEl,{
    getRunId:()=>currentTimelineTopicData?.workspace_run?.id||'',
    onLensChange:lens=>{
      const src=timelineCockpitSource(currentTimelineTopicData);
      if(src&&src.source_kind!=='external_push'&&lens==='topology'&&src.id&&typeof navigateTo==='function'){
        navigateTo({type:'run',id:src.id,lens:'topology'});
        return;
      }
      timelineActiveLens=['cockpit','topology','journal'].includes(lens)?lens:'cockpit';
      if(activeRoute?.type==='timeline'&&activeRoute.id===id&&typeof history!=='undefined'){
        const nextRoute={type:'timeline',id,...(timelineActiveLens!=='cockpit'?{lens:timelineActiveLens}:{})};
        activeRoute=nextRoute;
        history.replaceState(history.state??null,'',routeHash(nextRoute));
      }
      repatch();
    },
    onMetricChange:key=>{timelineCockpitMetric=key;repatch();},
    onFlipPolarity:(key,curLower,scopeId)=>{
      const sKey=scopeId?`${scopeId}::${key}`:key;
      timelinePolarityOverrides.set(sKey,!curLower);
      repatch();
    },
    onSelectStep:stepId=>{timelineSelectedStep=stepId;repatch();},
    onFocusTask:(taskId,runId)=>{
      const targetRun=runId||currentTimelineTopicData?.workspace_run?.id;
      if(targetRun&&typeof navigateTo==='function'){
        navigateTo({type:'run',id:targetRun,task:taskId});
      }
    },
    onFocusRound:roundKey=>{
      timelineFocusedRound=roundKey;
      repatch();
      requestAnimationFrame(()=>{
        const target=layersEl.querySelector(`[data-cockpit-round="${CSS.escape(roundKey)}"]`);
        if(target){
          if(target.tagName==='DETAILS')target.open=true;
          target.scrollIntoView({block:'center',behavior:typeof scrollBehavior==='function'?scrollBehavior():'smooth'});
        }
      });
    },
    onRetryTask:(taskId,runId)=>{
      const targetRun=currentTimelineTopicData?.workspace_run;
      if(targetRun&&targetRun.tasks?.[taskId]&&typeof openTaskEdit==='function'){
        openTaskEdit('retry',taskId,targetRun,()=>refreshObservations(true));
      }else if(runId&&typeof navigateTo==='function'){
        navigateTo({type:'run',id:runId,task:taskId});
      }
    },
    onMutated:()=>refreshObservations(true),
  });
}

function workEntryHTML(e,id,data){
  return `<article class="work-entry"><div class="work-entry-meta"><strong>${esc(workEntryLabels[e.kind]||e.kind)}</strong><time>${esc(runDate(e.at))}</time></div><p>${esc(cleanHumanSummaryText(e.text))}</p>${evidenceHTML(e.refs,id,data,e.source_timeline_id)}</article>`;
}

const timelineHistoryPages=new Map();
const TIMELINE_HISTORY_PAGE_SIZE=10;

function renderTimelineHistoryRunsHTML(others,id,duplicates){
  if(!others.length)return '';
  const totalPages=Math.max(1,Math.ceil(others.length/TIMELINE_HISTORY_PAGE_SIZE));
  const cur=Math.min(totalPages-1,Math.max(0,timelineHistoryPages.get(id)||0));
  const slice=others.slice(cur*TIMELINE_HISTORY_PAGE_SIZE,(cur+1)*TIMELINE_HISTORY_PAGE_SIZE);
  const rowHTML=r=>{
    const ver=r.loop_version?`<span class="tag-chip tag-chip-sm">${esc(formatVersionLabel(r.loop_version))}</span>`:'';
    const ts=r.last_activity_at||r.created_at;
    return `<a class="timeline-run-link" href="${esc(routeHash({type:'run',id:r.id}))}" data-route-link>
      <span>${esc(r.title||r.id)}${r.title&&duplicates.has(r.title)?` <code>${esc(r.id)}</code>`:''}</span>
      ${ver}
      ${ts?`<time class="small muted mono">${esc(runDate(ts))}</time>`:''}
      ${badge(r.status)} <span aria-hidden="true">›</span>
    </a>`;
  };
  const pager=totalPages>1
    ?`<div class="run-pagination">${cur>0?`<button type="button" data-tl-history-page="${cur-1}" data-tl-history-id="${esc(id)}">上一页</button>`:''}<small>第 ${cur+1} / ${totalPages} 页 · 共 ${others.length} 次历史 Run</small>${cur<totalPages-1?`<button type="button" data-tl-history-page="${cur+1}" data-tl-history-id="${esc(id)}">下一页</button>`:''}</div>`
    :'';
  return `<section class="timeline-linked"><h3>历史 Run（${others.length}）</h3><details class="loop-run-history" data-preserve-key="history-runs:${esc(id)}" ${others.length<=5?'open':''}><summary>查看历史执行记录 · ${others.length} 次</summary>${slice.map(rowHTML).join('')}${pager}</details></section>`;
}

function timelineSections(data,id){
  const runs=data.runs||[];
  const active=runs.find(r=>r.id===data.timeline?.active_run_id)||runs[0]||null;
  const titles=new Set(),duplicates=new Set();
  for(const r of runs){if(titles.has(r.title))duplicates.add(r.title);titles.add(r.title);}
  const runLink=r=>{
    const ver=r.loop_version?` <span class="tag-chip tag-chip-sm">${esc(formatVersionLabel(r.loop_version))}</span>`:'';
    return `<a class="timeline-run-link" href="${esc(routeHash({type:'run',id:r.id}))}" data-route-link><span>${esc(r.title||r.id)}${r.title&&duplicates.has(r.title)?` <code>${esc(r.id)}</code>`:''}</span>${ver}${badge(r.status)} <span aria-hidden="true">›</span></a>`;
  };
  const others=runs.filter(r=>r!==active);
  const p=data.progress;
  const featured=p?.kind==='view' && data.observations?.views?.some(v=>v.name===p.name)?p.name:null;
  const isExternalPush=data?.source_kind==='external_push';
  const suppressFocus=Boolean(featured||isExternalPush);

  const nonRoundState=(data.business_state?.records||[]).filter(r=>r.type!=='external_round');
  const trail=nonRoundState.map(r=>({
    at:r.at,kind:'state',text:stateSummaryText(r),refs:[{type:r.type,id:r.id,revision:r.revision},...(r.refs||[])]
  })).concat((data.recent_entries||data.entries||[]).filter(e=>['note','progress','decision','alert','milestone'].includes(e.kind)&&!isBareMachineKvText(e.text)))
    .sort((a,b)=>b.at-a.at).filter(e=>suppressFocus || e.at!==p?.at || e.kind!==p?.kind).slice(0,4);

  const runLabelText=active?(typeof timelineRunLabel==='function'?timelineRunLabel(active.status):'当前执行 Run'):'';
  return {
    'work-intent':(data.timeline?.objective||data.timeline?.constraints)?`<div class="timeline-intent progress-intent"><p>${esc(data.timeline.objective||'尚未记录目标')}</p>${data.timeline.constraints?`<details><summary>约束条件</summary><p>${esc(data.timeline.constraints)}</p></details>`:''}</div>`:'',
    'work-run-relation':active?`<div class="run-relation"><strong>${esc(runLabelText)}</strong>${runLink(active)}</div>`:'',
    'work-focus':suppressFocus?'':`<section class="progress-focus"><div class="focus-label">${esc(p?workEntryLabels[p.kind]:'当前进展')}${p?.at?`<time>${esc(runDate(p.at))}</time>`:''}</div>
      <h3>${esc(cleanHumanSummaryText(p?.text,'尚未提交业务进展'))}</h3>${evidenceHTML(p?.refs,id,data,p?.source_timeline_id)}${p?.evidence?.length?`<details class="focus-evidence"><summary>判断依据 · ${p.evidence.length}</summary>${evidenceHTML(p.evidence,id,data)}</details>`:''}${sourceTaskLink(data,p?.run_id,p?.task_id)}
      </section>`,
    'work-dependencies':'',
    'timeline-observations':isExternalPush?'':observationHTML(data.observations,featured),
    'work-trail':trail.length?`<section class="work-history progress-trail"><h3>近期工作脉络</h3>${trail.map(e=>workEntryHTML(e,id,data)).join('')}</section>`:'',
    'work-state':businessStateCards(data.business_state,id,data),
    'work-results':savedResultsHTML(data,id),
    'work-runs':renderTimelineHistoryRunsHTML(others,id,duplicates),
    'work-source':importSourceHTML(data)
  };
}

function olderEntriesButton(data,id){
  return data.has_more?`<button id="work-more" data-work-timeline="${esc(id)}" data-after="${data.cursor}">查看更早记录</button>`:'';
}

function renderTimelineModeSwitch(data,id){
  const el=$('timeline-mode-switch');
  if(!el)return;
  // Unified Cockpit eliminates the split-brain "进展与结论 | 执行过程 (Run)" toggle bar.
  el.innerHTML='';
  el.hidden=true;
}

function renderTimelineTagsBar(id,tags,editing=false){
  const el=$('timeline-tags');
  if(!el)return;
  currentTimelineTags=Array.isArray(tags)?[...tags]:[];
  if(editing){
    el.innerHTML=`<form id="timeline-tags-form" class="timeline-tags-form" data-timeline-id="${esc(id)}"><input name="tags" value="${esc(currentTimelineTags.join(', '))}" placeholder="输入标签，逗号或空格分隔（如：基线对比, 消融实验）" autofocus><button type="submit" class="primary">保存</button><button type="button" data-cancel-timeline-tags="${esc(id)}">取消</button></form>`;
    return;
  }
  const chips=currentTimelineTags.map(tag=>`<a class="tag-chip" href="${esc(routeHash({type:'compare',tag}))}" data-route-link title="对比同标签任务">#${esc(tag)}</a>`).join('');
  el.innerHTML=`<div class="tag-list">${chips}<button type="button" class="tag-edit-btn" data-edit-timeline-tags="${esc(id)}">${currentTimelineTags.length?'编辑标签':'+ 添加标签'}</button></div>`;
}

function renderTimelineUnifiedChrome(data,id){
  const badgesEl=$('timeline-header-badges');
  const barEl=$('timeline-toolbar');
  const isExt=data.source_kind==='external_push';
  const hasRun=Boolean(data.runs?.length||data.timeline?.active_run_id);
  const owner=data.owner||data.timeline?.owner||'';
  const extRef=data.external_ref||data.timeline?.external_ref;
  let deferred=false;
  if(badgesEl){
    const extBadge=extRef?.url&&/^https?:\/\//i.test(String(extRef.url).trim())?`<a class="tag-chip tag-chip-sm" href="${esc(String(extRef.url).trim())}" target="_blank" rel="noopener noreferrer">↗ ${esc(extRef.label||extRef.system||'外部链接')}</a>`:'';
    const badgesHtml=`<span class="topic-source-badge ${isExt?'is-readonly':(hasRun?'is-managed':'is-pending')}">${isExt?'外部上报':(hasRun?'托管 Loop':'课题')}</span>${owner?`<span class="topic-owner-chip">👤 ${esc(owner)}</span>`:''}${extBadge}`;
    if(typeof updateMarkup==='function')updateMarkup(badgesEl,badgesHtml,true);
    else if(badgesEl.lastMarkup!==badgesHtml){badgesEl.innerHTML=badgesHtml;badgesEl.lastMarkup=badgesHtml;}
    if(badgesEl.lastMarkup!==badgesHtml)deferred=true;
  }
  if(barEl){
    const active=(data.runs||[]).find(r=>r.id===data.timeline?.active_run_id)||data.runs?.[0];
    const sub=data.subscription||{};
    const subOn=typeof sub.subscribed==='boolean'?sub.subscribed:Boolean(sub.route&&sub.route!=='workspace');
    const canClose=isExt&&['running','stalled','waiting_user','failed'].includes(data.status||'');
    const barHtml=`<button id="timeline-refresh" class="btn-ghost">刷新</button>
      ${active?`<a class="button btn-ghost" href="${esc(routeHash({type:'run',id:active.id,lens:'topology'}))}" data-route-link>拓扑与执行过程 (Run) →</a>`:''}
      ${data.can_migrate_to_loop?`<button type="button" class="primary l1-upgrade-btn" data-handoff-timeline="${esc(id)}">✦ 复制迁移指令给 Agent</button>`:''}
      ${canClose?`<button type="button" class="btn-ghost" data-external-close="${esc(id)}">标记结束</button>`:''}
      <button type="button" class="topic-subscribe-capsule ${subOn?'is-subscribed':'is-neutral'}" data-topic-subscribe="${esc(id)}">${subOn?`🔔 ${esc(sub.label||'已订阅')}`:'🔕 通知订阅'}</button>
      <button id="timeline-download" class="btn-ghost">下载 Timeline</button>`;
    if(typeof updateMarkup==='function')updateMarkup(barEl,barHtml,true);
    else if(barEl.lastMarkup!==barHtml){barEl.innerHTML=barHtml;barEl.lastMarkup=barHtml;}
    if(barEl.lastMarkup!==barHtml)deferred=true;
  }
  return deferred;
}

function hydrateTopicWorkspaceRun(merged,rawWorkspace){
  if(!rawWorkspace)return null;
  let workspaceRun={...rawWorkspace};
  // Merge non-colliding pre-migration external charts & artifacts read-only onto migrated native Runs
  const runCharts=Array.isArray(workspaceRun.charts)?workspaceRun.charts:[];
  const seenChartNames=new Set(runCharts.map(c=>c?.name));
  const extraCharts=(merged.charts||[]).filter(c=>c&&!seenChartNames.has(c.name));
  if(extraCharts.length)workspaceRun={...workspaceRun,charts:[...runCharts,...extraCharts]};
  if(Array.isArray(merged.artifacts)&&merged.artifacts.length){
    workspaceRun={...workspaceRun,_migrated_artifacts:merged.artifacts};
  }
  return workspaceRun;
}

async function fetchMergedTimelineTopic(id,after=0){
  let tlData=null,topicData=null,workspaceRun=null;
  if(!after&&typeof api==='function'){
    topicData=await api('topics/'+encodeURIComponent(id)).catch(()=>null);
  }
  const needTimeline=!topicData||after>0||!Array.isArray(topicData.entries);
  const embeddedWorkspace=!after&&topicData&&topicData.source_kind!=='external_push'&&topicData.workspace_run?topicData.workspace_run:null;
  const knownRunId=!after&&!embeddedWorkspace&&topicData&&topicData.source_kind!=='external_push'
    ?(topicData.timeline?.active_run_id||topicData.run_id||topicData.runs?.[0]?.id||''):'';

  const timelinePromise=(needTimeline&&typeof platformCall==='function')
    ?platformCall('read_timeline',{timeline_id:id,after,newest_first:true,limit:15}).catch(err=>{
      if(topicData)return null;
      throw err;
    })
    :Promise.resolve(null);
  const workspacePromise=(knownRunId&&typeof api==='function')
    ?api('runs/'+encodeURIComponent(knownRunId)+'?view=workspace&tab=task-history').catch(()=>null)
    :Promise.resolve(null);

  [tlData,workspaceRun]=await Promise.all([timelinePromise,workspacePromise]);

  const merged=(topicData&&tlData)?{
    ...tlData,
    ...topicData,
    timeline:{...(tlData.timeline||{}),...(topicData.timeline||{})},
    runs:topicData.runs?.length?topicData.runs:(tlData.runs||[]),
    entries:tlData.entries||topicData.entries||[],
    has_more:tlData.has_more??topicData.has_more??false,
    cursor:tlData.cursor??topicData.cursor,
  }:(topicData?{...topicData}:(tlData?{...tlData}:null));

  if(!merged)return null;
  merged._rawTopicRef=topicData||null;
  if(!after&&merged.source_kind!=='external_push'){
    const resolvedRunId=merged.timeline?.active_run_id||merged.run_id||merged.runs?.[0]?.id||'';
    if(embeddedWorkspace){
      workspaceRun=embeddedWorkspace;
    }else if(!workspaceRun&&resolvedRunId&&resolvedRunId!==knownRunId&&typeof api==='function'){
      workspaceRun=await api('runs/'+encodeURIComponent(resolvedRunId)+'?view=workspace&tab=task-history').catch(()=>null);
    }
    if(workspaceRun){
      merged.workspace_run=hydrateTopicWorkspaceRun(merged,workspaceRun);
    }
  }
  return merged;
}

const TERMINAL_TOPIC_POLL_MS=30000;
let timelinePollAt=0,timelinePolling=false,timelinePollPromise=null,timelineQueuedForce=false,lastRenderedTopicRef=null,topicDomDeferred=false;
function isTerminalTopicData(data){
  if(!data)return false;
  const st=data.status||data.workspace_run?.status||'';
  if(['completed','terminated','continued'].includes(st))return true;
  return Boolean(data.source_kind!=='external_push'&&data.workspace_run?.superseded_by);
}
async function refreshObservations(force=false){
  const id=activeRoute.id,root=$('timeline-content'),serial=workTimelineSerial;
  if(!root||page!=='timeline'||!id)return;
  if(timelinePolling){
    if(!force)return timelinePollPromise;
    timelineQueuedForce=true;
    await timelinePollPromise;
    if(page!=='timeline'||activeRoute.id!==id||serial!==workTimelineSerial)return;
    return timelinePolling?timelinePollPromise:refreshObservations(true);
  }
  const pollInterval=isTerminalTopicData(currentTimelineTopicData)?TERMINAL_TOPIC_POLL_MS:5000;
  if(!force&&Date.now()-timelinePollAt<pollInterval)return;
  timelinePolling=true;timelinePollAt=Date.now();
  timelinePollPromise=(async()=>{
    try{
      const data=await fetchMergedTimelineTopic(id,0);
      if(!data||page!=='timeline'||activeRoute.id!==id||serial!==workTimelineSerial)return;
      if(!force&&!topicDomDeferred&&data._rawTopicRef&&data._rawTopicRef===lastRenderedTopicRef&&(data.source_kind==='external_push'||data._rawTopicRef.workspace_run)){
        const layersEl=$('timeline-topic-layers');
        if(layersEl&&typeof RunCockpit!=='undefined'&&typeof RunCockpit.refreshLiveTimers==='function'){
          RunCockpit.refreshLiveTimers(layersEl);
        }
        return;
      }
      currentTimelineTopicData=data;
      let deferred=false;
      $('timeline-title').textContent=data.title||data.timeline?.title||'任务详情';
      if(!$('timeline-tags-form'))renderTimelineTagsBar(id,data.tags||data.timeline?.tags||[],false);
      renderTimelineModeSwitch(data,id);
      if(renderTimelineUnifiedChrome(data,id))deferred=true;
      const layersEl=$('timeline-topic-layers');
      if(layersEl){
        const nextLayers=renderExternalTopicPanelHTML(data,id);
        layersEl.hidden=!nextLayers;
        if(typeof RunCockpit!=='undefined'&&typeof RunCockpit.patchDOM==='function'){
          RunCockpit.patchDOM(layersEl,nextLayers,{preserveSelection:!force});
        }else if(layersEl.lastMarkup!==nextLayers){
          layersEl.innerHTML=nextLayers;layersEl.lastMarkup=nextLayers;
        }
        if(layersEl.lastMarkup!==nextLayers)deferred=true;
        if(nextLayers)bindTimelineCockpit(layersEl,id);
      }
      const archive=$('work-entries');
      if(archive && data.entries?.length){
        const first=archive.latestSequence||0;
        const recent=data.entries.filter(e=>e.sequence>first);
        if(recent.length){
          if(!first || (data.has_more && recent.length===data.entries.length)){
            archive.innerHTML=data.entries.map(e=>workEntryHTML(e,id,data)).join('')+olderEntriesButton(data,id);
          }else archive.insertAdjacentHTML('afterbegin',recent.map(e=>workEntryHTML(e,id,data)).join(''));
          archive.latestSequence=data.entries[0].sequence;
        }
      }
      for(const [key,html] of Object.entries(timelineSections(data,id))){
        const section=$(key);
        if(!section||section.lastMarkup===html)continue;
        const hasOpenDetail=[...(section.querySelectorAll?.('.business-record-detail')||[])].some(el=>el.innerHTML&&el.innerHTML.trim());
        if(!force&&hasOpenDetail){deferred=true;continue;}
        if(typeof patchPreservingState==='function'){
          patchPreservingState(section,html,{preserveSelection:!force});
          if(section.lastMarkup!==html)deferred=true;
        }else{
          const opened=[...(section.querySelectorAll?.('details[open]')||[])].map(el=>el.querySelector?.('summary')?.textContent);
          section.innerHTML=html;section.lastMarkup=html;
          for(const el of (section.querySelectorAll?.('details')||[]))if(opened.includes(el.querySelector?.('summary')?.textContent))el.open=true;
        }
      }
      topicDomDeferred=deferred;
      lastRenderedTopicRef=deferred?null:(data._rawTopicRef||null);
    }finally{timelinePolling=false;timelinePollPromise=null;}
  })();
  await timelinePollPromise;
  if(timelineQueuedForce&&page==='timeline'&&activeRoute.id===id&&serial===workTimelineSerial){
    timelineQueuedForce=false;
    return refreshObservations(true);
  }
}

async function showWorkTimeline(id,after=0){
  const serial=++workTimelineSerial;
  const root=$('timeline-content');
  const sameTimeline=!after&&root?.dataset?.timelineId===id&&(typeof hasRenderedContent==='function'?hasRenderedContent(root):Boolean(root?.innerHTML?.trim()));
  if(sameTimeline){
    const nextLens=['cockpit','topology','journal'].includes(activeRoute?.lens)?activeRoute.lens:'cockpit';
    timelineActiveLens=activeRoute?.focus==='diagnosis'?'cockpit':nextLens;
    const activeRunId=currentTimelineTopicData?.workspace_run?.id||currentTimelineTopicData?.timeline?.active_run_id||currentTimelineTopicData?.run_id||currentTimelineTopicData?.runs?.[0]?.id;
    if(timelineActiveLens==='topology'&&currentTimelineTopicData?.source_kind!=='external_push'&&activeRunId&&typeof navigateTo==='function'){
      await navigateTo({type:'run',id:activeRunId,lens:'topology'},{replace:true});
      return;
    }
    const loadToken=typeof beginLoading==='function'?beginLoading(root):0;
    try{await refreshObservations(true);}
    finally{if(loadToken&&typeof endLoading==='function')endLoading(root,loadToken);}
    return;
  }
  if(!after){
    const nextLens=['cockpit','topology','journal'].includes(activeRoute?.lens)?activeRoute.lens:'cockpit';
    timelineActiveLens=activeRoute?.focus==='diagnosis'?'cockpit':nextLens;
    timelineSelectedStep='';timelineCockpitMetric='';timelineFocusedRound='';
    currentTimelineTopicData=null;lastRenderedTopicRef=null;topicDomDeferred=false;
    if(root?.dataset)root.dataset.timelineId='';
    $('timeline-title').textContent='任务详情';
    if($('timeline-header-badges')){$('timeline-header-badges').innerHTML='';$('timeline-header-badges').lastMarkup='';}
    if($('timeline-toolbar')){$('timeline-toolbar').innerHTML='';$('timeline-toolbar').lastMarkup='';}
    if($('timeline-tags'))$('timeline-tags').innerHTML='';
    if($('timeline-mode-switch')){$('timeline-mode-switch').innerHTML='';$('timeline-mode-switch').hidden=true;}
    root.innerHTML='<p class="empty-inline">正在读取课题进度…</p>';
    root.lastMarkup='';
  }
  try{
    const data=await fetchMergedTimelineTopic(id,after);
    if(!data||serial!==workTimelineSerial||page!=='timeline'||activeRoute.id!==id)return;
    if(!after){currentTimelineTopicData=data;lastRenderedTopicRef=data._rawTopicRef||null;topicDomDeferred=false;}
    $('timeline-title').textContent=data.title||data.timeline?.title||'任务详情';
    if(!after){
      renderTimelineTagsBar(id,data.tags||data.timeline?.tags||[]);
      renderTimelineModeSwitch(data,id);
      renderTimelineUnifiedChrome(data,id);
    }
    const entries=(data.entries||[]).map(e=>workEntryHTML(e,id,data)).join('');
    if(!after){
      const activeRunId=data.workspace_run?.id||data.timeline?.active_run_id||data.run_id||data.runs?.[0]?.id;
      if(timelineActiveLens==='topology'&&data.source_kind!=='external_push'&&activeRunId&&typeof navigateTo==='function'){
        await navigateTo({type:'run',id:activeRunId,lens:'topology'},{replace:true});
        return;
      }
      const innerLayersHTML=renderExternalTopicPanelHTML(data,id);
      const topicLayersHTML=`<div id="timeline-topic-layers"${innerLayersHTML?'':' hidden'}>${innerLayersHTML}</div>`;
      const sections=timelineSections(data,id);
      const sectionsHTML=Object.entries(sections).map(([key,html])=>`<div id="${key}">${html}</div>`).join('')+
        `<details class="work-archive"><summary>全部工作记录</summary><div id="work-entries">${entries||'<p class="muted">还没有记录。</p>'}</div></details>`;
      const foldContext=Boolean(innerLayersHTML);
      const foldLabel=data.source_kind==='external_push'?'目标、限制与工作记录':'目标、限制、历史 Run 与全部工作记录';
      root.innerHTML=topicLayersHTML+(foldContext
        ?`<details class="topic-context-fold"><summary>${foldLabel}</summary><div class="topic-context-body">${sectionsHTML}</div></details>`
        :sectionsHTML);
      if(root.dataset)root.dataset.timelineId=id;
      const layersEl=$('timeline-topic-layers');
      if(layersEl){
        layersEl.lastMarkup=innerLayersHTML;
        if(innerLayersHTML){
          if(typeof RunCockpit!=='undefined'&&typeof RunCockpit.refreshLiveTimers==='function')RunCockpit.refreshLiveTimers(layersEl);
          bindTimelineCockpit(layersEl,id);
        }
      }
      for(const [key,html] of Object.entries(sections)){const el=$(key);if(el)el.lastMarkup=html;}
      if($('work-entries'))$('work-entries').latestSequence=data.entries?.[0]?.sequence||0;
      timelinePollAt=Date.now();
    }else{
      $('work-more')?.remove();
      $('work-entries')?.insertAdjacentHTML('beforeend',entries);
    }
    if(data.has_more)$('work-entries')?.insertAdjacentHTML('beforeend',olderEntriesButton(data,id));
  }catch(error){
    if(serial===workTimelineSerial&&page==='timeline'&&activeRoute.id===id&&!after){
      root.innerHTML=`<p class="notice" role="alert">读取课题失败 · ${esc(error.message)}</p>`;
      root.lastMarkup='';
    }else{
      throw error;
    }
  }
}

document.addEventListener('click',event=>safely(async()=>{
  const button=event.target.closest('button');if(!button)return;
  if(button.dataset.externalConnect!==undefined||button.id==='external-connect-from-tasks'){await openExternalConnectDialog('agent');return;}
  if(button.dataset.extConnectTab){renderExternalConnectTab(button.dataset.extConnectTab);return;}
  if(button.id==='external-connect-copy'){
    const text=$('external-connect-code')?.textContent||'';
    if(typeof copyWithFeedback==='function')await copyWithFeedback(button,text,'已复制到剪贴板','复制失败，请手动选中代码复制');
    return;
  }
  if(button.dataset.handoffTimeline){await openMigrationHandoffDialog(button.dataset.handoffTimeline);return;}
  if(button.id==='handoff-copy-btn'){
    const text=$('handoff-prompt-text')?.value||'';
    if(typeof copyWithFeedback==='function')await copyWithFeedback(button,text,'指令已复制到剪贴板','复制失败，请手动全选复制');
    return;
  }
  if(button.dataset.externalClose){await closeExternalTopic(button.dataset.externalClose,button);return;}
  if(button.dataset.topicSubscribe){await openTopicSubDialog(button.dataset.topicSubscribe);return;}
  if(button.id==='topic-sub-test-btn'){
    const runTest=async()=>{
      const tid=$('topic-sub-id').value;
      const statusEl=$('topic-sub-test-status');
      statusEl.hidden=false;statusEl.className='topic-test-status';statusEl.textContent='正在发送测试通知…';
      try{
        const res=await api('topics/'+encodeURIComponent(tid)+'/notify-test',{route:$('topic-sub-outlet').value||'workspace'});
        const delivered=Boolean(res.ok??res.delivered);
        statusEl.className='topic-test-status '+(delivered?'is-ok':'is-err');
        statusEl.textContent=delivered?`测试通知已送达（${res.delivery?.route||res.route||'默认'}）`:(res.error||res.delivery?.error||'发送失败');
      }catch(err){
        statusEl.className='topic-test-status is-err';statusEl.textContent='发送失败：'+err.message;
      }
    };
    if(typeof withButtonBusy==='function')await withButtonBusy(button,runTest);
    else await runTest();
    return;
  }
  if(button.dataset.refreshObservation){
    const runObs=async()=>{
      await platformCall('control_run',{action:'submit_request',run_id:button.dataset.observationRun,request_id:randomKey(),
        operation:'refresh_observation',arguments:{name:button.dataset.refreshObservation}});
      await refreshObservations(true);
    };
    if(typeof withButtonBusy==='function')await withButtonBusy(button,runObs);
    else await runObs();
    return;
  }
  if(button.dataset.workResult){
    const data=await platformCall('read_timeline_data',{collection:'results',timeline_id:button.dataset.resultTimeline,id:button.dataset.workResult,revision:Number(button.dataset.resultRevision)});
    button.parentElement.querySelector('.business-record-detail').innerHTML=resultView(data.record.value)+readerJSON('结果与来源',data.record);
  }
  if(button.dataset.businessTimeline){
    const data=await platformCall('read_timeline_data',{collection:'state',timeline_id:button.dataset.businessTimeline,type:button.dataset.businessType,id:button.dataset.businessId,...(button.dataset.businessRevision?{revision:Number(button.dataset.businessRevision)}:{})});
    button.parentElement.querySelector('.business-record-detail').innerHTML=resultView(data.records[0]?.value)+readerJSON('记录与来源',data.records[0]||{})+evidenceHTML(data.records[0]?.refs,button.dataset.businessTimeline);
  }
  if(button.dataset.timelinePage!==undefined){
    const group=button.closest('[data-timeline-group]');
    await loadTimelineGroup(group,Number(button.dataset.timelinePage));
    if(typeof scrollListTopIfAbove==='function')scrollListTopIfAbove(group);
  }
  if(button.dataset.tlHistoryPage!==undefined){
    const tid=button.dataset.tlHistoryId||activeRoute.id;
    timelineHistoryPages.set(tid,Number(button.dataset.tlHistoryPage)||0);
    const box=$('work-runs');
    if(box&&currentTimelineTopicData){
      const html=timelineSections(currentTimelineTopicData,tid)['work-runs'];
      box.innerHTML=html;box.lastMarkup=html;
      const det=box.querySelector?.('details.loop-run-history');
      if(det)det.open=true;
      if(typeof scrollListTopIfAbove==='function')scrollListTopIfAbove(box);
    }else{
      await refreshObservations(true);
    }
    return;
  }
  if(button.id==='timeline-import')openTimelineImport();
  if(button.id==='timeline-download')await downloadTimeline(button);
  if(button.id==='timeline-import-confirm')await importSelectedTimeline();
  if(button.id==='timelines-refresh')await (typeof withButtonBusy==='function'?withButtonBusy(button,()=>showWorkLibrary(false)):showWorkLibrary(false));
  if(button.id==='timeline-refresh')await (typeof withButtonBusy==='function'?withButtonBusy(button,()=>refreshObservations(true)):refreshObservations(true));
  if(button.id==='timeline-compare-go'&&selectedCompareTimelines.size){
    await navigateTo({type:'compare',timelines:[...selectedCompareTimelines].slice(0,12)});return;
  }
  if(button.id==='timeline-compare-clear'){
    selectedCompareTimelines.clear();
    document.querySelectorAll('[data-select-timeline]').forEach(el=>el.checked=false);
    syncTimelineCompareBar();return;
  }
  if(button.dataset.editTimelineTags){renderTimelineTagsBar(button.dataset.editTimelineTags,currentTimelineTags,true);return;}
  if(button.dataset.cancelTimelineTags){renderTimelineTagsBar(button.dataset.cancelTimelineTags,currentTimelineTags,false);return;}
  if(button.dataset.workTimeline){
    if(button.id==='work-more')await showWorkTimeline(button.dataset.workTimeline,Number(button.dataset.after));
    else {if($('detail-dialog')?.open)$('detail-dialog').close();await navigateTo({type:'timeline',id:button.dataset.workTimeline});}
  }
}));

let selectedTimelineImport=null,timelineImportSerial=0;
function openTimelineImport(){
  timelineImportSerial++;selectedTimelineImport=null;
  $('timeline-file').value='';$('timeline-file').disabled=false;$('timeline-import-preview').hidden=true;
  $('timeline-import-confirm').textContent='导入并打开';
  $('timeline-import-error').hidden=true;$('timeline-import-confirm').disabled=true;
  $('timeline-import-dialog').showModal();
}
async function selectTimelineFile(file){
  const serial=++timelineImportSerial;
  selectedTimelineImport=null;$('timeline-import-confirm').disabled=true;
  $('timeline-import-preview').hidden=true;$('timeline-import-error').hidden=true;
  if(!file)return;
  try{
    if(file.size>20*1024*1024)throw new Error('文件超过 20 MiB，请选择 Timeline 进度文件。');
    const document=JSON.parse(await file.text());
    if(serial!==timelineImportSerial)return;
    if(document.format!=='loop-anything-timeline'||!document.timeline||!Array.isArray(document.state)||!Array.isArray(document.results)||!Array.isArray(document.entries))throw new Error('请选择下载的 .timeline.json 进度文件。');
    const stateCount=new Set(document.state.map(r=>JSON.stringify([r.type,r.id]))).size;
    $('timeline-import-preview').innerHTML=`<strong>${esc(document.timeline.title||'未命名 Timeline')}</strong><p>${esc(document.timeline.objective||'尚未记录目标')}</p><div class="timeline-import-counts"><span>${stateCount} 条业务状态</span><span>${document.results.length} 份结果</span><span>${document.entries.length} 条工作经过</span></div>`;
    $('timeline-import-preview').hidden=false;
    selectedTimelineImport={file,request_id:randomKey()};
    $('timeline-import-confirm').disabled=false;
  }catch(error){
    if(serial!==timelineImportSerial)return;
    $('timeline-import-error').textContent=error instanceof SyntaxError?'文件不是有效的 JSON，请重新选择 Timeline 文件。':error.message;
    $('timeline-import-error').hidden=false;
  }
}
document.addEventListener('input',event=>{
  if(event.target.id!=='timelines-query')return;
  clearTimeout(timelineQueryTimer);
  timelineQueryTimer=setTimeout(()=>{if(page!=='timelines')return;safely(()=>showWorkLibrary(false));},200);
});
document.addEventListener('change',event=>{
  if(event.target.id==='timeline-file')selectTimelineFile(event.target.files[0]);
  if(event.target.dataset?.selectTimeline){
    const id=event.target.dataset.selectTimeline;
    if(event.target.checked)selectedCompareTimelines.add(id);else selectedCompareTimelines.delete(id);
    syncTimelineCompareBar();
  }
});
document.addEventListener('submit',event=>{
  if(event.target.id==='topic-sub-form'){
    event.preventDefault();
    const submitBtn=event.target.querySelector('[type=submit]');
    const tid=$('topic-sub-id').value;
    const stallMin=Number($('topic-sub-stall').value);
    const payload={
      route:$('topic-sub-outlet').value||'workspace',
      preset:$('topic-sub-preset').value||'core',
      highlight:$('topic-sub-highlight').checked,
      ...(!$('topic-sub-stall').disabled&&Number.isFinite(stallMin)&&stallMin>0?{stall_minutes:stallMin}:{}),
    };
    const saveSub=async()=>{
      $('topic-sub-error').hidden=true;
      try{
        await api('topics/'+encodeURIComponent(tid)+'/subscribe',payload);
        $('topic-sub-dialog').close();
        resetWorkOverviewCache();
        if(page==='timeline'&&activeRoute.id===tid)await refreshObservations(true);
        else if(page==='runs'&&typeof refreshRunWorkspace==='function')await refreshRunWorkspace();
        else if(page==='overview')await refreshWorkOverview(true);
        else if(page==='timelines')await showWorkLibrary(false);
        toast('通知订阅已保存');
      }catch(err){
        $('topic-sub-error').textContent=err.message;$('topic-sub-error').hidden=false;
      }
    };
    safely(()=>typeof withButtonBusy==='function'?withButtonBusy(submitBtn,saveSub):saveSub());
    return;
  }
  if(event.target.id!=='timeline-tags-form')return;
  event.preventDefault();
  const submitBtn=event.target.querySelector('[type=submit]');
  const id=event.target.dataset.timelineId;
  const tags=event.target.elements.tags.value.split(/[,，\s]+/).map(s=>s.trim()).filter(Boolean);
  const saveTags=async()=>{
    const result=await platformCall('manage_timeline',{action:'set_tags',timeline_id:id,tags});
    renderTimelineTagsBar(id,result.timeline.tags||[],false);
    libraryMarkup='';
    toast('标签已更新');
  };
  safely(()=>typeof withButtonBusy==='function'?withButtonBusy(submitBtn,saveTags):saveTags());
});
async function importSelectedTimeline(){
  if(!selectedTimelineImport)return;
  const button=$('timeline-import-confirm'),file=$('timeline-file'),serial=timelineImportSerial;
  const selection=selectedTimelineImport;
  button.disabled=true;file.disabled=true;button.textContent='正在导入…';$('timeline-import-error').hidden=true;
  try{
    const response=await fetch('/api/timelines/import',{method:'POST',
      headers:{'Content-Type':'application/json','X-Request-Id':selection.request_id},
      body:selection.file});
    if(!response.ok)throw new Error((await response.json()).error||'导入失败');
    const result=await response.json();
    if(serial!==timelineImportSerial)return;
    $('timeline-import-dialog').close();selectedTimelineImport=null;timelineGroupPages.clear();
    await navigateTo({type:'timeline',id:result.timeline_id});
    toast('进度已导入，可以交给 Agent 继续');
  }catch(error){
    if(serial!==timelineImportSerial)return;
    $('timeline-import-error').textContent=error.message;$('timeline-import-error').hidden=false;
  }finally{if(serial===timelineImportSerial){file.disabled=false;button.disabled=!selectedTimelineImport;button.textContent='导入并打开';}}
}
async function downloadTimeline(button){
  const id=activeRoute.id;button.disabled=true;button.textContent='正在准备…';
  try{
    const response=await fetch('/api/timelines/'+encodeURIComponent(id)+'/file');
    if(!response.ok)throw new Error((await response.json()).error||'下载失败');
    const url=URL.createObjectURL(await response.blob());
    const link=document.createElement('a');link.href=url;link.download=id+'.timeline.json';link.click();
    setTimeout(()=>URL.revokeObjectURL(url),1000);
    toast('Timeline 已下载，外部文件保留为引用');
  }finally{button.disabled=false;button.textContent='下载 Timeline';}
}
