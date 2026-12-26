'use strict';

let workOverviewBusy=false,workOverviewLast=0,workOverviewSignature='';
function resetWorkOverviewCache(){workOverviewSignature='';workOverviewLast=0;}

/* ---------- Helpers for Sanitized Human Summaries & 30s Urgency Triage ---------- */

function isBareMachineKvText(text){
  const s=String(text||'').trim();
  if(!s)return false;
  return /^(?:mode|overall_status|companion_id|structure_fingerprint)\s*·\s*\w+\s*·\s*(?:overall_status|mode|headline|path)\s*·/i.test(s);
}

function cleanHumanSummaryText(text,fallback=''){
  const s=String(text||'').trim();
  if(!s)return fallback;
  if(/^Traceback\s*\(most recent call last\)/i.test(s)){
    return typeof extractBottomRootCause==='function'?extractBottomRootCause(s):'进程异常退出（点击进入查看栈底根因）';
  }
  if(isBareMachineKvText(s)){
    const hl=s.match(/headline\s*·\s*([^·]+(?:\s*·\s*(?!path\b|overall_status\b|mode\b)[^·]+)*)/i);
    if(hl&&hl[1])return hl[1].trim();
    return fallback||'实验状态已同步';
  }
  return s;
}

function triageTopicHref(item,focus=''){
  if(item.sourceKind==='companion'&&item.companion_id)return routeHash({type:'companion',id:item.companion_id,...(focus?{focus}:{})});
  if(item.run_id)return routeHash({type:'run',id:item.run_id});
  const tlId=item.timeline_id||item.timeline?.id||'';
  if(tlId)return routeHash({type:'timeline',id:tlId,...(focus?{focus}:{})});
  if(item.companion_id)return routeHash({type:'companion',id:item.companion_id,...(focus?{focus}:{})});
  if(item.id)return routeHash({type:'run',id:item.id});
  return '#work/timelines';
}

function normalizeOverviewTriageData(runs){
  const rawTriage=runs?.topics_triage;
  const attention=[],active=[],completed=[],completedGroups=[];
  const seenKeys=new Set();

  const markKey=item=>{
    const keys=[item.timeline_id,item.companion_id,item.active_run_id,item.run_id,item.id].filter(Boolean);
    if(keys.some(k=>seenKeys.has(k)))return false;
    for(const k of keys)seenKeys.add(k);
    return true;
  };

  const classifyItem=raw=>{
    const c=raw.companion||raw;
    const snap=c.snapshot||{};
    const sourceKind=raw.source_kind||raw.topic_kind||(raw.companion_id||String(raw.id||'').startsWith('companion-')||raw.snapshot?'companion':'native_run');
    const sourceBadge=raw.source_badge||(sourceKind==='companion'?'外部目录 · 只读':'托管 Loop');
    const owner=raw.owner||raw.created_by||'';
    const tags=Array.isArray(raw.tags)?raw.tags:[];
    const validRate=raw.valid_rate??snap.valid_rate??raw.north_star?.batch_output?.valid_rate??raw.north_star?.batch_progress?.valid_rate;
    const minValid=raw.min_valid_rate??snap.min_valid_rate??0.80;
    const isDegraded=Boolean(validRate!=null&&Number(validRate)<minValid);
    const anoms=[...(raw.anomalies||[]),...(snap.anomalies||[])];

    let topAnomaly=raw.top_anomaly||'';
    if(!topAnomaly){
      if(isDegraded){
        const pct=(Number(validRate)<=1?Number(validRate)*100:Number(validRate)).toFixed(1);
        topAnomaly=`质量护栏越界: valid ${pct}%`+(anoms[0]?.message?` · ${anoms[0].message}`:'');
      }else if(anoms.length){
        topAnomaly=cleanHumanSummaryText(anoms[0].message);
      }else if(raw.attention_count){
        topAnomaly=`${raw.attention_count} 项待你确认或排障`;
      }
    }else{
      topAnomaly=cleanHumanSummaryText(topAnomaly);
    }

    const st=raw.overall_status||raw.status||'';
    const fs=raw.five_state||(isDegraded?'degraded':(['failed','incomplete','fault'].includes(st)?'stopped':(st==='stalled'?'stopped':(['prepared','waiting_primary'].includes(st)?'prepared':(st==='completed'?'completed':'healthy')))));
    const stoppedSec=Number(raw.stopped_seconds||snap.stopped_seconds||0);
    const blastCount=Number(raw.blast_radius?.blocked_downstream_count??raw.blast_radius??0);

    let bucket=raw.urgency_bucket||'';
    if(!['attention','active','completed'].includes(bucket)){
      const hasIssue=Boolean(topAnomaly||isDegraded||['stopped','degraded','slow'].includes(fs)||['failed','incomplete','stalled','regressed','fault','stale','waiting_user','approval','held','unresolved'].includes(st)||(c.health&&c.health.normal===false));
      if(hasIssue)bucket='attention';
      else if(['completed','terminated','continued'].includes(st))bucket='completed';
      else bucket='active';
    }

    // North Star or progress line
    let northStarLine='';
    const ns=raw.north_star||snap.north_star;
    if(typeof ns==='string')northStarLine=ns;
    else if(ns?.summary_text)northStarLine=ns.summary_text;
    else if(ns?.champion?.name){
      const m=[ns.champion.metric_name||ns.champion.metric,ns.champion.metric_value??ns.champion.value].filter(x=>x!=null&&x!=='').join(' ');
      northStarLine=`🏆 当前最优: ${ns.champion.name}${m?` (${m}${ns.champion.delta_vs_baseline?', '+ns.champion.delta_vs_baseline:''})`:''}`;
    }else if(ns?.batch_output||ns?.batch_progress){
      const bp=ns.batch_output||ns.batch_progress;
      const done=bp.done_shards??bp.completed_shards??0,tot=bp.total_shards??0;
      const rows=bp.processed_rows?`${typeof formatCompactCount==='function'?formatCompactCount(bp.processed_rows):bp.processed_rows}条`:'';
      northStarLine=`📦 有效产出: ${[rows,tot?`${done}/${tot} 分片`:''].filter(Boolean).join(' · ')}`;
    }else if(raw.latest_completion?.name||snap.latest_completion?.name){
      const lc=raw.latest_completion||snap.latest_completion;
      northStarLine=`最新产出: ${lc.name}${lc.row_count?` (${Number(lc.row_count).toLocaleString()} 条)`:''}`;
    }
    const progressLine=cleanHumanSummaryText(raw.progress_text||raw.latest_progress||raw.headline||c.health?.summary||'');

    const subscribed=Boolean(raw.subscribed||(raw.subscription?.route&&raw.subscription.route!=='workspace'));
    const subLabel=raw.subscription_label||raw.subscription?.label||'';
    const skipTags=new Set(['外部伴随','companion','external',String(owner||'').trim().toLowerCase()]);
    const meaningfulTag=tags.find(t=>typeof t==='string'&&t.trim()&&!skipTags.has(t.trim().toLowerCase()))||'';
    const primaryTag=raw.primary_tag||meaningfulTag||'';
    const groupKey=raw.topic_group_key!==undefined?raw.topic_group_key:(primaryTag?`${(owner||'_unsigned_').toLowerCase()}::${primaryTag.toLowerCase()}`:'');

    return {
      id:raw.timeline_id||raw.companion_id||raw.id,
      timeline_id:raw.timeline_id||'',
      companion_id:raw.companion_id||(String(raw.id||'').startsWith('companion-')?raw.id:''),
      run_id:raw.active_run_id||raw.run_id||(sourceKind==='native_run'&&String(raw.id||'').startsWith('r')?raw.id:''),
      title:raw.title||raw.id||'未命名课题',
      loop_name:raw.loop_name||'',
      sourceKind,
      sourceBadge,
      owner,
      tags,
      primaryTag,
      groupKey,
      bucket,
      fiveState:fs,
      stateLabel:raw.state_label||'',
      status:st,
      stoppedSeconds:stoppedSec,
      isDegraded,
      topAnomaly,
      blastCount,
      northStarLine,
      progressLine,
      subscribed,
      subLabel,
      sparkline:raw.sparkline||null,
      primary_metric:raw.primary_metric||null,
      failure_count:Number(raw.failure_count||0),
      external_ref:raw.external_ref||null,
      copyPath:ns?.champion?.output_path||ns?.primary_copy_path||raw.latest_completion?.output_path||'',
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
  }else if(rawTriage&&typeof rawTriage==='object'){
    for(const item of (rawTriage.attention||[])){if(markKey(item))attention.push(classifyItem({...item,urgency_bucket:'attention'}));}
    for(const item of (rawTriage.active||[])){if(markKey(item))active.push(classifyItem({...item,urgency_bucket:'active'}));}
    if(Array.isArray(rawTriage.completed_groups)&&rawTriage.completed_groups.length){
      for(const g of rawTriage.completed_groups){
        const gTopics=(g.topics||[]).map(t=>{markKey(t);return classifyItem({...t,urgency_bucket:'completed'});});
        completedGroups.push({
          groupKey:g.group_key||`${g.owner||''}::${g.tag||''}`,
          owner:g.owner||'',
          tag:g.compare_tag||g.tag||'',
          title:g.title||(g.tag?`#${g.tag}`:'专题演进组'),
          conclusion:g.champion||g.latest||gTopics[0]?.northStarLine||gTopics[0]?.progressLine||'',
          topics:gTopics,
        });
      }
    }
    for(const item of (rawTriage.completed||[])){if(markKey(item))completed.push(classifyItem({...item,urgency_bucket:'completed'}));}
  }

  // Merge any remaining items from legacy runs.attention, runs.companions, runs.active, runs.recent
  const attnById=new Map((runs?.attention||[]).map(a=>[a.id,a]));
  for(const c of (runs?.companions||[])){
    if(!markKey({...c,companion_id:c.id}))continue;
    const norm=classifyItem({...c,companion_id:c.id,source_kind:'companion'});
    if(norm.bucket==='attention')attention.push(norm);
    else if(norm.bucket==='completed')completed.push(norm);
    else active.push(norm);
  }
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
    const norm=classifyItem({...r,run_id:r.id,source_kind:'native_run',urgency_bucket:'completed'});
    completed.push(norm);
  }

  // Group completed items by Same Owner + Same Primary Tag (when count >= 2)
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
        const best=items.find(x=>x.northStarLine?.includes('🏆'))||items[0];
        completedGroups.push({
          groupKey:gKey,
          owner:best.owner,
          tag:best.primaryTag,
          title:`#${best.primaryTag} 专题演进`,
          conclusion:best.northStarLine||best.progressLine||`最近完成：${best.title}`,
          topics:items,
        });
      }else{
        standaloneCompleted.push(items[0]);
      }
    }
  }

  return {attention,active,completedGroups,standaloneCompleted,totalCompleted:completedGroups.reduce((s,g)=>s+g.topics.length,0)+standaloneCompleted.length};
}

function triageStatePillHTML(item){
  if(typeof fiveStateCapsuleHTML==='function'){
    return fiveStateCapsuleHTML(item.fiveState,{stateLabel:item.stateLabel,stoppedSeconds:item.stoppedSeconds});
  }
  if(item.fiveState==='degraded')return `<span class="five-state-pill is-degraded">🟠 ${esc(item.stateLabel||'静默退化')}</span>`;
  if(item.fiveState==='stopped'){
    const hrs=item.stoppedSeconds>=3600?` ${Math.floor(item.stoppedSeconds/3600)}h${Math.floor((item.stoppedSeconds%3600)/60)}m`:'';
    return `<span class="five-state-pill is-stopped">🔴 ${esc(item.stateLabel||('已停摆'+hrs))}</span>`;
  }
  if(item.fiveState==='slow')return `<span class="five-state-pill is-slow">🟡 ${esc(item.stateLabel||'短时卡顿')}</span>`;
  if(item.fiveState==='prepared')return `<span class="five-state-pill is-prepared">⏳ ${esc(item.stateLabel||'待上卡')}</span>`;
  if(item.fiveState==='completed')return `<span class="five-state-pill is-completed">✅ 已完成</span>`;
  return `<span class="five-state-pill is-healthy">🟢 ${esc(item.stateLabel||'健康推进')}</span>`;
}

function renderTriageItemHTML(item,isAttention=false){
  const href=triageTopicHref(item,isAttention?'diagnosis':'');
  const metaParts=[item.loop_name,item.owner].filter(Boolean).join(' · ');
  const subTarget=item.timeline_id||item.companion_id||item.id;
  const subBadge=item.subscribed
    ?`<button type="button" class="triage-sub-pill is-on" data-topic-subscribe="${esc(subTarget)}">🔔 ${esc(item.subLabel||'已订阅')}</button>`
    :(isAttention||item.bucket==='active'
      ?`<button type="button" class="triage-sub-pill" data-topic-subscribe="${esc(subTarget)}">🔕 订阅告警</button>`
      :'');
  const sparkHtml=(typeof inlineSparklineSVG==='function'&&item.sparkline)?inlineSparklineSVG(item.sparkline):'';
  const metricPill=item.primary_metric?`<span class="sparkline-metric-pill">${esc(item.primary_metric.name)} <strong>${esc(item.primary_metric.value)}</strong></span>`:'';
  const extLink=item.external_ref?.url?`<a class="tag-chip tag-chip-sm" href="${esc(item.external_ref.url)}" target="_blank" rel="noopener noreferrer">↗ ${esc(item.external_ref.label||item.external_ref.system||'Issue')}</a>`:'';
  const l1Btn=item.sourceKind==='companion'
    ?`<button type="button" class="btn-ghost companion-mini-btn l1-upgrade-btn" data-draft-l1-loop="${esc(item.companion_id||item.id)}">${item.failure_count>=1||isAttention?`✦ 已异常 ${Math.max(1,item.failure_count||1)} 次 · 转 L1 自动重试`:'✦ 转为 L1 Loop'}</button>`
    :'';

  return `<li class="triage-card ${isAttention?'is-attention':''}">
    <div class="triage-card-top">
      <div class="triage-card-title-group">
        ${triageStatePillHTML(item)}
        <a class="triage-title-link" href="${esc(href)}" data-route-link>${esc(item.title)}</a>
        <span class="topic-source-badge ${item.sourceKind==='companion'?'is-readonly':'is-managed'}">${esc(item.sourceBadge)}</span>
        ${metaParts?`<small class="overview-run-meta">${esc(metaParts)}</small>`:''}
        ${extLink}
      </div>
      <div class="triage-card-right">
        ${metricPill}${sparkHtml}
        ${l1Btn}
        ${subBadge}
        ${item.lastActivityAt?`<small class="muted mono">${esc(runDate(item.lastActivityAt))}</small>`:''}
      </div>
    </div>
    ${isAttention&&item.topAnomaly?`<div class="triage-diagnosis-line">🔴 ${esc(item.topAnomaly)}</div>`:''}
    ${(item.northStarLine||item.progressLine)?`<p class="triage-summary-line">${esc(item.northStarLine||item.progressLine)}</p>`:''}
  </li>`;
}

function renderTriageCompletedGroupHTML(group){
  const compareHref=routeHash({type:'compare',tag:group.tag});
  return `<li class="triage-series-item">
    <details class="triage-series-fold">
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

function tagGroupsPulseHTML(groups){
  if(!groups||!groups.length)return '';
  return `<section class="overview-panel tag-pulse-panel" aria-label="按专题自动聚合">
    <header><h2>专题 / 团队全局态势（零录入自动聚合）</h2><span class="small muted">按 Timeline 标签自动归组，无需维护手工项目管理表</span></header>
    <div class="tag-pulse-grid">${groups.map(g=>{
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
          <small class="muted">托管 ${g.native_count} · L0 伴随 ${g.l0_count}</small>
          <div style="display:flex;gap:6px;align-items:center">
            ${ext?.url?`<a class="small" href="${esc(ext.url)}" target="_blank" rel="noopener noreferrer">↗ 外部 Issue</a>`:''}
            <a class="small" href="${esc(routeHash({type:'compare',tag:g.tag}))}" data-route-link>横向对比 →</a>
          </div>
        </div>
      </article>`;
    }).join('')}</div>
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
      <button type="button" class="primary" data-companion-new>+ 接入外部目录 (L0)</button>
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
          :'<p class="muted">当前没有运行中的课题。可启动一个托管 Loop，或点击右上角「+ 接入外部目录 (L0)」。</p>'}
      </section>`
    :'';

  const hasCompleted=triage.completedGroups.length>0||triage.standaloneCompleted.length>0;
  const bucket3HTML=(!onlyAttention&&hasCompleted)
    ?`<section class="overview-panel triage-bucket is-bucket-completed" aria-label="近期完成">
        <header><h2>✅ 近期完成 <span>${triage.totalCompleted}</span></h2>${navLink({type:'compare'},'跨实验对比 →')}</header>
        <ul class="triage-list">
          ${triage.completedGroups.map(renderTriageCompletedGroupHTML).join('')}
          ${triage.standaloneCompleted.map(it=>renderTriageItemHTML(it,false)).join('')}
        </ul>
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
  if(page!=='overview'||workOverviewBusy||(!force&&Date.now()-workOverviewLast<6000))return;
  workOverviewBusy=true;workOverviewLast=Date.now();
  try{
    const runs=await api('workbench',undefined,{signal:AbortSignal.timeout(runViewTimeout)});
    if(runs?.outlets&&typeof companionCache==='object')companionCache.outlets=runs.outlets;
    if(page!=='overview')return;
    const html=workOverviewHTML(runs);
    if(html!==workOverviewSignature){
      $('work-overview-content').innerHTML=html;
      workOverviewSignature=html;
    }
  }catch(error){
    if(page==='overview'&&!workOverviewSignature)$('work-overview-content').innerHTML=`<p class="notice">读取工作台失败 · ${esc(error.message)}</p>`;
  }finally{workOverviewBusy=false;}
}

/* ---------- Tasks Library (#work/timelines) ---------- */

let workReadSerial=0;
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
    const isCompanion=Boolean(t.companion_id||t.source_kind==='companion');
    const isManaged=Boolean(!isCompanion&&(run||t.active_run_id||t.loop_id||t.loop_name));
    const timelineUrl=esc(routeHash(isCompanion&&!run&&!t.active_run_id?{type:'companion',id:t.companion_id}:{type:'timeline',id:t.id}));
    const sourceBadge=isCompanion
      ?`<span class="topic-source-badge is-readonly">L0 外部伴随</span>`
      :(isManaged?`<span class="topic-source-badge is-managed">托管 Loop</span>`:`<span class="topic-source-badge is-pending">临时工作</span>`);

    const summaryText=cleanHumanSummaryText(
      t.top_anomaly||t.north_star_summary||t.north_star?.summary_text||progress?.text,
      t.objective?'目标 · '+t.objective:'尚无进展记录'
    );
    const st=t.overall_status||run?.status||'';
    const isLiveOrBroken=Boolean(t.top_anomaly||['running','executing','waiting','stalled','failed','incomplete','regressed','fault','paused','prepared'].includes(st));
    const isSubscribed=Boolean(t.subscribed||(t.subscription?.route&&t.subscription.route!=='workspace'));
    const unsubWarn=(!isSubscribed&&isLiveOrBroken&&(isCompanion||run||t.active_run_id))
      ?`<span class="topic-unsub-warn" title="当前在途或存在异常，尚未订阅外部通知出口">🔕 未订阅告警</span>`
      :(isSubscribed?`<span class="topic-sub-ok">🔔 ${esc(t.subscription_label||t.subscription?.label||'已订阅')}</span>`:'');

    const runLink=run
      ?`<a class="work-run-link" href="${esc(routeHash({type:'run',id:run.id}))}" data-route-link>${typeof timelineRunLabel==='function'?timelineRunLabel(run.status):'当前 Run'} · ${esc(run.title||run.id)} ${badge(run.status)}</a>`
      :(isCompanion&&t.overall_status?`<span class="muted small">${esc(t.mode_label||'只读目录')}</span>`:'');
    const tags=(t.tags||[]).map(tag=>`<a class="tag-chip tag-chip-sm" href="${esc(routeHash({type:'compare',tag}))}" data-route-link>#${esc(tag)}</a>`).join('');

    return `<article class="progress-list-row progress-list-selectable">
      <input type="checkbox" class="compare-check" data-select-timeline="${esc(t.id)}" aria-label="选择对比 ${esc(t.title||t.objective||t.id)}" ${selectedCompareTimelines.has(t.id)?'checked':''}>
      <a class="work-title-link" href="${timelineUrl}" data-route-link>
        <div class="task-row-badges">${sourceBadge}${t.loop_name&&!isCompanion?`<small>${esc(t.loop_name)}</small>`:''}${t.owner?`<small>👤 ${esc(t.owner)}</small>`:''}${unsubWarn}</div>
        <h3>${esc(t.title||t.objective||t.id)}</h3>
        <p>${esc(summaryText)}</p>
        ${t.user_action?`<strong class="work-action-note">等待你处理 · ${esc(t.user_action.label)}</strong>`:''}
      </a>
      <div class="list-meta">${tags?`<div class="tag-list tag-list-right">${tags}</div>`:''}${runLink}<time>${esc(runDate(progress?.at||t.last_activity_at||t.created_at))}</time></div>
    </article>`;
  }).join('')}</div>`;
}

async function workbenchPage(args){
  const data=await platformCall('list_timelines',args);
  const ids=data.timelines?.map(t=>t.active_run_id).filter(Boolean)||[];
  if(ids.length){
    const {runs}=await platformCall('list_runs',{run_ids:ids,archived:'include',limit:ids.length});
    const byId=new Map(runs.map(r=>[r.id,r]));
    for(const item of data.timelines){
      const run=byId.get(item.active_run_id);
      item.user_action=run?.user_action;
      item.active_run=run;
    }
  }
  return data;
}

let libraryReadAt=0,libraryMarkup='',timelineQueryTimer;
async function showWorkLibrary(background=false){
  if(background && Date.now()-libraryReadAt<10000)return;
  libraryReadAt=Date.now();
  const serial=++workReadSerial;
  const activeTag=activeRoute.tag||'';
  const query=($('timelines-query')?.value||'').trim();
  if(!background)$('timelines-list').innerHTML='<p class="empty-inline">正在读取任务…</p>';
  const args={...(activeTag?{tag:activeTag}:{}),...(query?{query}:{}),limit:(activeTag||query)?30:6};
  const data=await workbenchPage(args);
  if(serial!==workReadSerial||page!=='timelines')return;
  const tags=data.tags||[];
  const tagBar=(tags.length||activeTag)?`<div class="timeline-filter-bar"><div class="tag-list"><a class="tag-chip ${activeTag?'':'active'}" href="#work/timelines" data-route-link>全部</a>${tags.map(t=>`<a class="tag-chip ${activeTag===t.tag?'active':''}" href="${esc(routeHash({type:'timelines',tag:t.tag}))}" data-route-link>#${esc(t.tag)} <span>${t.count}</span></a>`).join('')}</div>${activeTag?`<a class="button primary" href="${esc(routeHash({type:'compare',tag:activeTag}))}" data-route-link>对比 #${esc(activeTag)} →</a>`:''}</div>`:'';
  let bodyHTML;
  if(activeTag||query){
    bodyHTML=data.timelines.length?timelineCards(data.timelines):`<div class="work-empty"><span aria-hidden="true">◎</span><h3>没有匹配的任务</h3><p>${activeTag?`标签 #${esc(activeTag)} 下暂无符合条件的任务。`:'换个关键词试试，或清空搜索条件。'}</p></div>`;
  }else{
    bodyHTML=data.groups.length?(data.timelines.length?timelineCards(data.timelines):'')+'<h3 class="work-section-title">按 Loop 浏览</h3>'+data.groups.map(g=>{
      const key=JSON.stringify(g.loop_id);
      return `<details class="timeline-group" data-timeline-group="${esc(key)}" ${openTimelineGroups.has(key)?'open':''}><summary><span class="timeline-group-icon" aria-hidden="true">${g.loop_id===null?'◎':'◇'}</span><span class="timeline-group-name"><strong>${esc(g.name)}</strong><small>${g.loop_id===null?'没有关联 Loop 或外部目录课题':esc(g.loop_id)}</small></span><span class="timeline-group-count">${g.count} 条 Timeline</span><span class="timeline-group-chevron" aria-hidden="true">›</span></summary><div class="timeline-group-body"></div></details>`;
    }).join(''):'<div class="work-empty"><span aria-hidden="true">◎</span><h3>从一件想做的事开始</h3><p>与 Agent 讨论目标，或接入外部实验目录，统一追踪课题结论与异常止损。</p></div>';
  }
  const html=tagBar+timelineCompareBarHTML()+bodyHTML;
  if(background && html===libraryMarkup)return;
  $('timelines-list').innerHTML=html;libraryMarkup=html;
  await Promise.all([...$('timelines-list').querySelectorAll('[data-timeline-group][open]')].map(group=>loadTimelineGroup(group)));
}

async function loadTimelineGroup(element,offset){
  if(offset===undefined&&element.dataset.loading==='true')return;
  element.dataset.loading='true';
  const key=element.dataset.timelineGroup,loopId=JSON.parse(key);
  const previous=timelineGroupPages.get(key);
  offset??=previous?.offset||0;
  const request=Symbol('timeline-group');
  timelineGroupPages.set(key,{offset,request});
  const body=element.querySelector('.timeline-group-body');
  body.innerHTML='<p class="small muted">正在读取…</p>';
  try{
    const data=await workbenchPage({...(loopId===null?{unbound:true}:{loop_id:loopId}),offset,limit:12});
    if(!element.isConnected||timelineGroupPages.get(key)?.request!==request)return;
    if(offset&&offset>=data.total)return loadTimelineGroup(element,data.total?Math.floor((data.total-1)/12)*12:0);
    element.dataset.loaded='true';
    body.innerHTML=timelineCards(data.timelines)+`<div class="timeline-group-pagination"><span>${data.total?`${offset+1}–${offset+data.timelines.length} / ${data.total}`:'暂无 Timeline'}</span><div><button data-timeline-page="${Math.max(0,offset-12)}" ${offset?'':'disabled'}>上一页</button><button data-timeline-page="${data.next_offset??offset}" ${data.next_offset===null?'disabled':''}>下一页</button></div></div>`;
  }catch(error){
    if(element.isConnected&&timelineGroupPages.get(key)?.request===request)body.innerHTML=`<p class="small monitor-warning">读取失败：${esc(error.message)}</p><button data-timeline-page="${offset}">重试</button>`;
  }finally{if(timelineGroupPages.get(key)?.request===request)element.dataset.loading='false';}
}
document.addEventListener('toggle',event=>{
  const group=event.target;
  if(!group.matches?.('[data-timeline-group]'))return;
  if(group.open){openTimelineGroups.add(group.dataset.timelineGroup);if(group.dataset.loaded!=='true')loadTimelineGroup(group);}
  else openTimelineGroups.delete(group.dataset.timelineGroup);
},true);

/* ---------- Interactive Charts (Shared with monitoring.js) ---------- */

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
  // Avoid flattening raw companion_status dictionaries into "mode · training_dir · overall_status..."
  if(record.type==='companion_status'||(value&&typeof value==='object'&&(value.headline||value.overall_status))){
    const parts=[value.headline,value.summary,value.champion?`最优 ${value.champion}`:''].filter(Boolean);
    if(parts.length)return cleanHumanSummaryText(parts.join(' · '));
  }
  const fields=Object.entries(value||{}).filter(([k,v])=>v!==null && typeof v!=='object' && !['mode','path','structure_fingerprint','companion_id'].includes(k));
  return cleanHumanSummaryText(fields.map(([k,v])=>k+' · '+v).join(' · ')) || record.type+' · '+record.id;
}

function recentRecords(rows){
  const rest=rows.slice(3);
  return rows.slice(0,3).join('')+(rest.length?`<details class="work-archive"><summary>展开其余 ${rest.length} 条记录</summary>${rest.join('')}</details>`:'');
}
function businessStateCards(state,id,data){
  if(!state?.total)return '';
  const filtered=(state.records||[]).filter(r=>r.type!=='companion_status');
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
  const triggerLabels={result:'结果提交',state:'业务状态更新',task:'任务状态变化',run:'运行状态变化',current_run:'接续运行变化',run_deleted:'运行删除',monitor:'监控更新',signal:'指定事件发生'};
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

function hasTimelineRichLayers(data){
  return Boolean(typeof unifiedTopicBodyHTML==='function'&&(data?.companion||data?.canonical_view||data?.runs?.length));
}

function workEntryHTML(e,id,data){
  return `<article class="work-entry"><div class="work-entry-meta"><strong>${esc(workEntryLabels[e.kind]||e.kind)}</strong><time>${esc(runDate(e.at))}</time></div><p>${esc(cleanHumanSummaryText(e.text))}</p>${evidenceHTML(e.refs,id,data,e.source_timeline_id)}</article>`;
}

function timelineSections(data,id){
  const runs=data.runs||[];
  const active=runs.find(r=>r.id===data.timeline?.active_run_id)||runs[0]||null;
  const titles=new Set(),duplicates=new Set();
  for(const r of runs){if(titles.has(r.title))duplicates.add(r.title);titles.add(r.title);}
  const runLink=r=>`<a class="timeline-run-link" href="${esc(routeHash({type:'run',id:r.id}))}" data-route-link><span>${esc(r.title||r.id)}${r.title&&duplicates.has(r.title)?` <code>${esc(r.id)}</code>`:''}</span>${badge(r.status)} <span aria-hidden="true">›</span></a>`;
  const others=runs.filter(r=>r!==active);
  const loopHistory=new Map();
  for(const r of others){
    if(!loopHistory.has(r.loop_id))loopHistory.set(r.loop_id,[]);
    loopHistory.get(r.loop_id).push(r);
  }
  const p=data.progress;
  const featured=p?.kind==='view' && data.observations?.views?.some(v=>v.name===p.name)?p.name:null;
  const hasRichLayers=hasTimelineRichLayers(data);
  const hasCompanion=Boolean(data.companion||data.timeline?.companion_id||data.canonical_view);
  const suppressFocus=Boolean(featured||hasRichLayers||hasCompanion);
  const richModel=(hasRichLayers&&typeof buildUnifiedTopicModel==='function')?buildUnifiedTopicModel(data):null;
  const hasL3Series=Boolean(hasRichLayers&&richModel?.spine?.series?.length);

  // FIXED: Do NOT filter out e.actor === 'platform' — companion & platform diagnostics belong in the live trail!
  const nonCompanionState=(data.business_state?.records||[]).filter(r=>r.type!=='companion_status');
  const trail=nonCompanionState.map(r=>({
    at:r.at,kind:'state',text:stateSummaryText(r),refs:[{type:r.type,id:r.id,revision:r.revision},...(r.refs||[])]
  })).concat((data.recent_entries||data.entries||[]).filter(e=>['note','progress','decision','alert','milestone'].includes(e.kind)&&!isBareMachineKvText(e.text)))
    .sort((a,b)=>b.at-a.at).filter(e=>suppressFocus || e.at!==p?.at || e.kind!==p?.kind).slice(0,4);

  const runLabelText=active?(typeof timelineRunLabel==='function'?timelineRunLabel(active.status):'当前执行 Run'):'';
  return {
    'work-intent':(data.timeline?.objective||data.timeline?.constraints)?`<div class="timeline-intent progress-intent"><p>${esc(data.timeline.objective||'尚未记录目标')}</p>${data.timeline.constraints?`<details><summary>约束条件</summary><p>${esc(data.timeline.constraints)}</p></details>`:''}</div>`:'',
    'work-goals':'',
    'work-run-relation':active?`<div class="run-relation"><strong>${esc(runLabelText)}</strong>${runLink(active)}</div>`:'',
    'work-focus':suppressFocus?'':`<section class="progress-focus"><div class="focus-label">${esc(p?workEntryLabels[p.kind]:'当前进展')}${p?.at?`<time>${esc(runDate(p.at))}</time>`:''}</div>
      <h3>${esc(cleanHumanSummaryText(p?.text,'尚未提交业务进展'))}</h3>${evidenceHTML(p?.refs,id,data,p?.source_timeline_id)}${p?.evidence?.length?`<details class="focus-evidence"><summary>判断依据 · ${p.evidence.length}</summary>${evidenceHTML(p.evidence,id,data)}</details>`:''}${sourceTaskLink(data,p?.run_id,p?.task_id)}
      </section>`,
    'work-dependencies':'',
    'timeline-observations':observationHTML(data.observations,featured,{suppressSeries:hasL3Series}),
    'work-trail':trail.length?`<section class="work-history progress-trail"><h3>近期工作脉络</h3>${trail.map(e=>workEntryHTML(e,id,data)).join('')}</section>`:'',
    'work-state':businessStateCards(data.business_state,id,data),
    'work-results':savedResultsHTML(data,id),
    'work-runs':others.length?`<section class="timeline-linked"><h3>历史 Run</h3>${[...loopHistory.values()].map(group=>`<details class="loop-run-history"><summary>${esc(group[0].loop_name||group[0].loop_id||'关联运行')} · ${group.length} 次运行</summary>${group.map(runLink).join('')}</details>`).join('')}</section>`:'',
    'work-source':importSourceHTML(data)
  };
}

function olderEntriesButton(data,id){
  return data.has_more?`<button id="work-more" data-work-timeline="${esc(id)}" data-after="${data.cursor}">查看更早记录</button>`:'';
}

function renderTimelineModeSwitch(data,id){
  const el=$('timeline-mode-switch');
  if(!el)return;
  const active=(data.runs||[]).find(r=>r.id===data.timeline?.active_run_id)||data.runs?.[0];
  // Never display a grayed-out misleading "执行过程（尚未启动 Run）" shell!
  if(!active){
    el.innerHTML='';
    el.hidden=true;
    return;
  }
  el.hidden=false;
  el.innerHTML=`<nav class="task-view-tabs" aria-label="任务视图"><a class="active" aria-current="page" href="${esc(routeHash({type:'timeline',id}))}" data-route-link>进展与结论</a><a href="${esc(routeHash({type:'run',id:active.id}))}" data-route-link>执行过程 (Run) ${badge(active.status)}</a></nav>`;
}

function timelineGoalsHTML(goals){
  if(!Array.isArray(goals)||!goals.length)return '';
  return goals.map(g=>{
    const path=[...(g.ancestors||[]),g].map(x=>x?.title).filter(Boolean).join(' / ')||g.title||g.id;
    return `<a class="tag-chip timeline-goal-chip" href="${esc(routeHash({type:'goals',id:g.id}))}" data-route-link>所属目标：${esc(path)}</a>`;
  }).join('');
}
function renderTimelineGoals(goals){
  const el=$('timeline-goals');
  if(!el)return;
  const html=timelineGoalsHTML(goals);
  el.innerHTML=html;
  el.hidden=!html;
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
  const rerootEl=$('timeline-reroot-slot');
  const barEl=$('timeline-toolbar');
  if(typeof buildUnifiedTopicModel==='function'){
    const model=buildUnifiedTopicModel(data);
    if(data.companion&&typeof companionCache==='object'){
      companionCache.activeDetail=data.companion;
      companionCache.activeTopicPayload=data;
      if(data.outlets)companionCache.outlets=data.outlets;
    }
    if(badgesEl){
      const badgeCls=model.sourceKind==='companion'?'is-readonly':(model.sourceKind==='native_run'?'is-managed':'is-pending');
      const seriesBit=model.seriesInfo?.tag
        ?`<a class="tag-chip topic-series-chip" href="${esc(routeHash({type:'compare',tag:model.seriesInfo.tag}))}" data-route-link>同专题演进 (${model.seriesInfo.index?`第 ${model.seriesInfo.index}/${model.seriesInfo.total} 轮 · `:`${model.seriesInfo.total} 轮 · `}横向对比 →)</a>`
        :'';
      badgesEl.innerHTML=`<span class="topic-source-badge ${badgeCls}">${esc(model.sourceBadge)}</span>${model.owner?`<span class="topic-owner-chip">👤 ${esc(model.owner)}</span>`:''}${seriesBit}`;
    }
    if(rerootEl&&typeof renderTopicRerootBannerHTML==='function'){
      rerootEl.innerHTML=renderTopicRerootBannerHTML(model);
    }
    if(barEl&&typeof renderTopicSubscribeButtonHTML==='function'){
      const active=(data.runs||[]).find(r=>r.id===data.timeline?.active_run_id)||data.runs?.[0];
      barEl.innerHTML=`${data.companion?.id?`<button type="button" class="btn-ghost" data-companion-sync="${esc(data.companion.id)}">同步</button>`:`<button id="timeline-refresh" class="btn-ghost">刷新</button>`}
        ${active?`<a class="button btn-ghost" href="${esc(routeHash({type:'run',id:active.id}))}" data-route-link>节点图与会话 (Run) →</a>`:''}
        ${renderTopicSubscribeButtonHTML(model)}
        <button id="timeline-download" class="btn-ghost">下载 Timeline</button>`;
    }
    return;
  }
  if(badgesEl){
    const hasComp=Boolean(data.companion||data.timeline?.companion_id);
    const hasRun=Boolean(data.runs?.length||data.timeline?.active_run_id);
    const ext=data.timeline?.external_ref||data.external_ref;
    const extBadge=ext?.url?`<a class="tag-chip tag-chip-sm" href="${esc(ext.url)}" target="_blank" rel="noopener noreferrer">↗ ${esc(ext.label||ext.system||'外部链接')}</a>`:'';
    badgesEl.innerHTML=`<span class="topic-source-badge ${hasComp&&!hasRun?'is-readonly':(hasRun?'is-managed':'is-pending')}">${hasComp&&!hasRun?'L0 外部伴随':(hasRun?'托管 Loop':'课题')}</span>${extBadge}`;
  }
  if(barEl){
    const active=(data.runs||[]).find(r=>r.id===data.timeline?.active_run_id)||data.runs?.[0];
    const compId=data.companion?.id||data.timeline?.companion_id;
    barEl.innerHTML=`<button id="timeline-refresh" class="btn-ghost">刷新</button>
      ${active?`<a class="button btn-ghost" href="${esc(routeHash({type:'run',id:active.id}))}" data-route-link>活状态机与执行过程 (Run) →</a>`:''}
      ${compId&&!active?`<button type="button" class="primary l1-upgrade-btn" data-draft-l1-loop="${esc(compId)}">✦ 一键转为 L1 Loop</button>`:''}
      <button type="button" class="btn-ghost" data-topic-subscribe="${esc(id)}">通知设置</button>
      <button id="timeline-download" class="btn-ghost">下载 Timeline</button>`;
  }
}

async function fetchMergedTimelineTopic(id,after=0){
  let tlData=null,topicData=null;
  if(!after&&typeof api==='function'){
    topicData=await api('topics/'+encodeURIComponent(id)).catch(()=>null);
  }
  if(!topicData||after>0||!Array.isArray(topicData.entries)){
    if(typeof platformCall==='function'){
      tlData=await platformCall('read_timeline',{timeline_id:id,after,newest_first:true,limit:15}).catch(err=>{
        if(topicData)return null;
        throw err;
      });
    }
  }
  if(topicData&&tlData){
    return {
      ...tlData,
      ...topicData,
      timeline:{...(tlData.timeline||{}),...(topicData.timeline||{})},
      runs:topicData.runs?.length?topicData.runs:(tlData.runs||[]),
      goals:topicData.goals?.length?topicData.goals:(tlData.goals||[]),
      entries:tlData.entries||topicData.entries||[],
      has_more:tlData.has_more??topicData.has_more??false,
      cursor:tlData.cursor??topicData.cursor,
    };
  }
  const merged=topicData||tlData;
  if(merged&&!merged.companion&&merged.timeline?.companion_id&&typeof api==='function'){
    const compRes=await api('companions/'+encodeURIComponent(merged.timeline.companion_id)).catch(()=>null);
    if(compRes?.companion){
      merged.companion=compRes.companion;
      merged.outlets=merged.outlets||compRes.outlets;
    }
  }
  return merged;
}

let timelinePollAt=0,timelinePolling=false;
async function refreshObservations(force=false){
  const id=activeRoute.id,root=$('timeline-content'),serial=workReadSerial;
  if(!root||timelinePolling||(!force&&Date.now()-timelinePollAt<5000))return;
  timelinePolling=true;timelinePollAt=Date.now();
  try{
    const data=await fetchMergedTimelineTopic(id,0);
    if(!data||page!=='timeline'||activeRoute.id!==id||serial!==workReadSerial)return;
    $('timeline-title').textContent=data.timeline?.title||data.companion?.title||'任务详情';
    renderTimelineGoals(data.goals);
    renderTimelineModeSwitch(data,id);
    renderTimelineUnifiedChrome(data,id);
    const layersEl=$('timeline-topic-layers');
    if(layersEl&&typeof unifiedTopicBodyHTML==='function'){
      const nextLayers=unifiedTopicBodyHTML(data);
      if(layersEl.lastMarkup!==nextLayers){layersEl.innerHTML=nextLayers;layersEl.lastMarkup=nextLayers;}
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
      if(section&&section.lastMarkup!==html){
        const opened=[...(section.querySelectorAll?.('details[open]')||[])].map(el=>el.querySelector?.('summary')?.textContent);
        section.innerHTML=html;section.lastMarkup=html;
        for(const el of (section.querySelectorAll?.('details')||[]))if(opened.includes(el.querySelector?.('summary')?.textContent))el.open=true;
      }
    }
  }finally{timelinePolling=false;}
}

async function showWorkTimeline(id,after=0){
  const serial=++workReadSerial;
  if(!after){
    $('timeline-title').textContent='任务详情';
    if($('timeline-header-badges'))$('timeline-header-badges').innerHTML='';
    if($('timeline-reroot-slot'))$('timeline-reroot-slot').innerHTML='';
    if($('timeline-goals')){$('timeline-goals').innerHTML='';$('timeline-goals').hidden=true;}
    if($('timeline-tags'))$('timeline-tags').innerHTML='';
    if($('timeline-mode-switch')){$('timeline-mode-switch').innerHTML='';$('timeline-mode-switch').hidden=true;}
    $('timeline-content').innerHTML='<p class="empty-inline">正在读取课题进度…</p>';
  }
  const data=await fetchMergedTimelineTopic(id,after);
  if(!data||serial!==workReadSerial||page!=='timeline'||activeRoute.id!==id)return;
  $('timeline-title').textContent=data.timeline?.title||data.companion?.title||'任务详情';
  if(!after){
    renderTimelineGoals(data.goals);
    renderTimelineTagsBar(id,data.timeline?.tags||[]);
    renderTimelineModeSwitch(data,id);
    renderTimelineUnifiedChrome(data,id);
  }
  const entries=(data.entries||[]).map(e=>workEntryHTML(e,id,data)).join('');
  if(!after){
    const hasRichLayers=hasTimelineRichLayers(data);
    const innerLayersHTML=hasRichLayers?unifiedTopicBodyHTML(data):'';
    const topicLayersHTML=hasRichLayers?`<div id="timeline-topic-layers">${innerLayersHTML}</div>`:'';
    const sections=timelineSections(data,id);
    const sectionsHTML=Object.entries(sections).map(([key,html])=>`<div id="${key}">${html}</div>`).join('')+
      `<details class="work-archive"><summary>全部工作记录</summary><div id="work-entries">${entries||'<p class="muted">还没有记录。</p>'}</div></details>`;
    const foldContext=Boolean(data.companion||data.timeline?.companion_id);
    $('timeline-content').innerHTML=topicLayersHTML+(foldContext
      ?`<details class="topic-context-fold"><summary>目标、限制与工作记录 ▾</summary><div class="topic-context-body">${sectionsHTML}</div></details>`
      :sectionsHTML);
    if(hasRichLayers&&$('timeline-topic-layers'))$('timeline-topic-layers').lastMarkup=innerLayersHTML;
    for(const [key,html] of Object.entries(sections)){const el=$(key);if(el)el.lastMarkup=html;}
    if($('work-entries'))$('work-entries').latestSequence=data.entries?.[0]?.sequence||0;
    timelinePollAt=Date.now();
    if(activeRoute.focus&&typeof applyTopicFocus==='function')applyTopicFocus(activeRoute.focus);
  }else{
    $('work-more')?.remove();
    $('work-entries')?.insertAdjacentHTML('beforeend',entries);
  }
  if(data.has_more)$('work-entries')?.insertAdjacentHTML('beforeend',olderEntriesButton(data,id));
}

document.addEventListener('click',event=>safely(async()=>{
  const button=event.target.closest('button');if(!button)return;
  if(button.dataset.refreshObservation){
    await platformCall('control_run',{action:'submit_request',run_id:button.dataset.observationRun,request_id:randomKey(),
      operation:'refresh_observation',arguments:{name:button.dataset.refreshObservation}});
    await refreshObservations(true);return;
  }
  if(button.dataset.workResult){
    const data=await platformCall('read_timeline_data',{collection:'results',timeline_id:button.dataset.resultTimeline,id:button.dataset.workResult,revision:Number(button.dataset.resultRevision)});
    button.parentElement.querySelector('.business-record-detail').innerHTML=resultView(data.record.value)+readerJSON('结果与来源',data.record);
  }
  if(button.dataset.businessTimeline){
    const data=await platformCall('read_timeline_data',{collection:'state',timeline_id:button.dataset.businessTimeline,type:button.dataset.businessType,id:button.dataset.businessId,...(button.dataset.businessRevision?{revision:Number(button.dataset.businessRevision)}:{})});
    button.parentElement.querySelector('.business-record-detail').innerHTML=resultView(data.records[0]?.value)+readerJSON('记录与来源',data.records[0]||{})+evidenceHTML(data.records[0]?.refs,button.dataset.businessTimeline);
  }
  if(button.dataset.timelinePage!==undefined)await loadTimelineGroup(button.closest('[data-timeline-group]'),Number(button.dataset.timelinePage));
  if(button.id==='timeline-import')openTimelineImport();
  if(button.id==='timeline-download')await downloadTimeline(button);
  if(button.id==='timeline-import-confirm')await importSelectedTimeline();
  if(button.id==='timelines-refresh')await showWorkLibrary();
  if(button.id==='timeline-refresh')await showWorkTimeline(activeRoute.id);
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
  timelineQueryTimer=setTimeout(()=>safely(()=>showWorkLibrary(false)),200);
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
  if(event.target.id!=='timeline-tags-form')return;
  event.preventDefault();
  const id=event.target.dataset.timelineId;
  const tags=event.target.elements.tags.value.split(/[,，\s]+/).map(s=>s.trim()).filter(Boolean);
  safely(async()=>{
    const result=await platformCall('manage_timeline',{action:'set_tags',timeline_id:id,tags});
    renderTimelineTagsBar(id,result.timeline.tags||[],false);
    libraryMarkup='';
    toast('标签已更新');
  });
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
