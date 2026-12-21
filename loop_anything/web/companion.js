'use strict';
// Read-only companion watcher UI for external/NAS Auto Research & training directories.

let companionCache = {
  items: [],
  outlets: {channels: [], cc_connect: {configured: false, bots: []}},
  activeDetail: null,
  activeTab: 'graph',
  uiState: {query: '', filter: 'all', selectedNames: new Set(), showSummaryBox: false},
  graphState: {expanded: false, issuesOnly: false, selectedLaneId: '', selectedExpName: '', zoom: 'auto', track: ''},
};
let companionReadSerial = 0, companionPollAt = 0, companionPolling = false, companionPollSignature = '';

function companionRouteHash(id, opts = {}) {
  const {tab = '', round = '', track = '', lane = '', q = '', f = ''} = opts;
  const route = {
    type: 'companion',
    id,
    ...(tab === 'tasks' ? {tab: 'tasks'} : {}),
    ...(round ? {round} : {}),
    ...(track ? {track} : {}),
    ...(lane ? {lane} : {}),
    ...(q ? {q} : {}),
    ...(f && f !== 'all' ? {f} : {}),
  };
  if (typeof routeHash === 'function') {
    const h = routeHash(route);
    if (typeof h === 'string' && h.startsWith('#work/companions/')) return h;
  }
  const base = '#work/companions/' + encodeURIComponent(id) + (tab === 'tasks' ? '/tasks' : '');
  const pairs = [];
  for (const [k, v] of [['round', round], ['track', track], ['lane', lane], ['q', q], ['f', f !== 'all' ? f : '']]) {
    if (v) pairs.push(k + '=' + encodeURIComponent(v));
  }
  return base + (pairs.length ? '?' + pairs.join('&') : '');
}

function syncCompanionUrlState() {
  if (typeof page === 'undefined' || page !== 'companion' || !companionCache.activeDetail) return;
  const cid = companionCache.activeDetail.id;
  const isTasks = companionCache.activeTab === 'tasks';
  const nextRoute = isTasks
    ? {
        type: 'companion',
        id: cid,
        tab: 'tasks',
        ...(companionCache.uiState.query.trim() ? {q: companionCache.uiState.query.trim()} : {}),
        ...(companionCache.uiState.filter && companionCache.uiState.filter !== 'all' ? {f: companionCache.uiState.filter} : {}),
      }
    : {
        type: 'companion',
        id: cid,
        ...(companionCache.graphState.track ? {track: companionCache.graphState.track} : {}),
        ...(companionCache.graphState.selectedLaneId ? {lane: companionCache.graphState.selectedLaneId} : {}),
      };
  const h = companionRouteHash(cid, nextRoute);
  if (typeof activeRoute === 'object' && activeRoute) {
    for (const k of Object.keys(activeRoute)) delete activeRoute[k];
    Object.assign(activeRoute, nextRoute);
  }
  if (typeof history !== 'undefined' && typeof history.replaceState === 'function' && typeof location !== 'undefined' && location.hash !== h) {
    history.replaceState(null, '', h);
  }
}

function companionStatusBadge(status) {
  const map = {
    running: {cls: 'running', text: '运行中'},
    stalled: {cls: 'waiting', text: '疑似停滞'},
    incomplete: {cls: 'fault', text: '启动异常'},
    failed: {cls: 'fault', text: '执行失败'},
    regressed: {cls: 'waiting', text: '指标回退'},
    waiting_primary: {cls: 'waiting', text: '待起全量'},
    prepared: {cls: 'running', text: '待启动'},
    configured: {cls: '', text: '已配置'},
    completed: {cls: 'completed', text: '已完成'},
    pending: {cls: '', text: '待开始'},
    paused: {cls: '', text: '已暂停观察'},
  };
  const m = map[status] || {cls: '', text: status || '未知'};
  return `<span class="badge ${m.cls}">${esc(m.text)}</span>`;
}

async function copyCompanionText(text, successMsg = '已复制到剪贴板') {
  if (!text) return;
  let copied = false;
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      copied = true;
    } catch {}
  }
  if (!copied && typeof document !== 'undefined' && document.createElement) {
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      copied = document.execCommand('copy');
      document.body.removeChild(ta);
    } catch {}
  }
  toast(copied ? successMsg : '浏览器限制自动复制，已展开文本供直接复制');
  return copied;
}

function formatCompactCount(num) {
  const n = Number(num);
  if (!Number.isFinite(n)) return '';
  if (n >= 10000) {
    const wan = n / 10000;
    const str = wan >= 100 ? Math.round(wan).toString() : (Math.round(wan * 10) / 10).toString();
    return `${str}万`;
  }
  return n.toLocaleString();
}

function compactMetricText(raw) {
  if (!raw) return '—';
  let s = String(raw)
    .replace(/([\d,]{5,})\s*(条|行)/g, (_, digits, unit) => {
      const n = Number(digits.replace(/,/g, ''));
      return Number.isFinite(n) ? `${formatCompactCount(n)}${unit}` : `${digits}${unit}`;
    })
    .replace(/\s*完成/g, '')
    .replace(/\s*张表/g, '表')
    .replace(/\s*表\s*·\s*/g, '表 · ');
  if (s.length > 24) s = s.slice(0, 23) + '…';
  return s;
}

function compactNodeTag(nd) {
  const lbl = String(nd.status_label || '');
  if (!lbl) return '';
  if (lbl.startsWith('checkpoint-')) return 'ckpt-' + lbl.slice(11);
  if (lbl === '待上 GPU 启动') return '待启动';
  if (lbl === '含启动异常' || lbl === '缺 state.sqlite') return '异常';
  if (lbl === '仅完冒烟' || lbl === '断链未起') return '未起全量';
  if (lbl === '疑似跳号') return '跳号';
  if (lbl === '超时停滞') return '停滞';
  return lbl.length > 8 ? lbl.slice(0, 8) : lbl;
}

function shortenNodeTitle(title) {
  if (!title) return '';
  const s = String(title);
  if (s.length <= 22) return s;
  return s.slice(0, 12) + '…' + s.slice(-9);
}

function conciseReasonText(raw, status = '') {
  if (!raw) return '';
  let s = String(raw).trim();
  const ckMatch = s.match(/checkpoint-\d+/);
  if (status === 'prepared' || s.includes('尚未启动训练')) {
    const paren = s.match(/（[^）]*?(\d+\s*张表[^）]*)）/);
    return paren ? `配置已就绪，待上 GPU 启动（${paren[1]}）` : '配置与脚本已就绪，尚未启动训练';
  }
  if (status === 'completed' && ckMatch && s.includes('下游实验引用')) {
    return `已完成（产出权重 ${ckMatch[0]}）`;
  }
  // Strip verbose leading H1 prefix if followed by parenthetical specs
  const specParen = s.match(/（(\d+\s*张表[^）]+)）$/);
  if (specParen && status === 'configured') {
    return `配方就绪（${specParen[1]}）`;
  }
  if (s.length > 72) s = s.slice(0, 71) + '…';
  return s;
}

function companionStageBarsHTML(c) {
  const summary = c.stage_summary || c.snapshot?.stage_summary;
  if (!summary || typeof summary !== 'object') return '';
  const stages = Object.keys(summary);
  if (!stages.length) return '';
  return `<div class="companion-stage-bars">${stages.map(fam => {
    const s = summary[fam] || {};
    const inc = s.incomplete || 0;
    const stall = s.stalled || 0;
    const run = s.running || 0;
    const done = s.completed || 0;
    const pend = s.pending || 0;
    const total = done + run + stall + inc + pend;
    if (!total) return '';
    const donePct = (done / total * 100).toFixed(1);
    const runPct = (run / total * 100).toFixed(1);
    const warnPct = ((stall + inc) / total * 100).toFixed(1);
    const extraBits = [];
    if (inc) extraBits.push(`${inc} 启动异常`);
    if (stall) extraBits.push(`${stall} 停滞`);
    if (!inc && !stall && run) extraBits.push(`${run} 进行中`);
    const rightText = `${done}/${total}` + (extraBits.length ? ` (${extraBits.join(' · ')})` : '');
    return `<div class="companion-stage-bar-row">
      <strong>${esc(fam)}</strong>
      <div class="companion-stage-track" aria-hidden="true">
        <span class="companion-stage-fill-done" style="width:${donePct}%"></span>
        <span class="companion-stage-fill-run" style="width:${runPct}%"></span>
        <span class="companion-stage-fill-stall" style="width:${warnPct}%"></span>
      </div>
      <span class="mono muted">${esc(rightText)}</span>
    </div>`;
  }).join('')}</div>`;
}

function companionLatestBannerHTML(latest, compact = false) {
  if (!latest || !latest.name) return '';
  const rowsBit = latest.row_count != null ? ` · <strong>${Number(latest.row_count).toLocaleString()}</strong> 条` : '';
  const timeBit = latest.completed_at ? ` · ${esc(runDate(latest.completed_at))}` : (latest.completed_at_text ? ` · ${esc(latest.completed_at_text)}` : '');
  const pathHTML = latest.output_path
    ? `<div class="companion-latest-path">
        <code title="${esc(latest.output_path)}">${esc(latest.output_path)}</code>
        <button type="button" class="btn-ghost companion-mini-btn" data-companion-copy="${esc(latest.output_path)}" data-companion-copy-label="已复制 ${esc(latest.name)} 结果路径">复制结果路径</button>
      </div>`
    : '';
  return `<div class="companion-latest-box ${compact ? 'is-compact' : ''}">
    <div class="companion-latest-head">
      <span><span class="companion-latest-pill">最新完成</span> <code>${esc(latest.name)}</code>${rowsBit}<span class="muted">${timeBit}</span></span>
    </div>
    ${pathHTML}
  </div>`;
}

function companionRoundStripHTML(c) {
  const ro = c.rounds_overview || (c.snapshot?.research_graph ? {
    kind: c.snapshot.research_graph.kind,
    rounds: (c.snapshot.research_graph.rounds || []).map(r => ({
      id: r.id, title: r.title, status: r.status, badge_text: r.badge_text, has_issue: r.has_issue,
    })),
  } : null);
  const rounds = ro?.rounds || [];
  if (!rounds.length) return '';
  const stripLabel = ro?.kind === 'topic_pipeline' ? '研究阶段脉络：' : '轮次推进：';
  return `<div class="companion-round-strip" aria-label="研究轮次与阶段推进关系">
    <span class="companion-round-strip-label">${esc(stripLabel)}</span>
    ${rounds.map((r, idx) => `${idx > 0 ? '<span class="companion-round-arrow" aria-hidden="true">──▶</span>' : ''}
      <a class="companion-round-pill ${r.has_issue ? 'has-issue' : ('is-' + esc(r.status || 'healthy'))}" href="${esc(companionRouteHash(c.id, {round: r.id}))}" data-route-link title="点击打开关系图定位到 ${esc(r.title)}">
        <strong>${esc(r.title)}</strong>
        <span>${esc(r.badge_text || '')}</span>
      </a>`).join('')}
  </div>`;
}

function companionCardHTML(c) {
  const anomalies = c.anomalies || [];
  const health = c.health || c.snapshot?.health;
  const latest = c.latest_completion || c.snapshot?.latest_completion;
  const hasAnom = anomalies.length > 0 || c.overall_status === 'stalled' || (health && !health.normal);
  const ownerBit = c.owner ? `<span>负责人：<strong>${esc(c.owner)}</strong></span>` : '';
  const subChip = c.subscribed
    ? `<span class="companion-sub-chip">已订阅 · ${esc(c.subscription_label || '通知')}</span>`
    : '<span class="companion-readonly-chip">未订阅推送</span>';
  const tlHref = typeof routeHash === 'function' ? routeHash({type: 'timeline', id: c.timeline_id}) : `#work/timelines/${encodeURIComponent(c.timeline_id)}`;
  const roundStrip = companionRoundStripHTML(c);
  const stageBars = companionStageBarsHTML(c);
  // Avoid repeating giant prose + yellow warning walls when the visual round strip or stage bars already summarize status
  const fallbackHeadline = (!roundStrip && !stageBars && (health?.summary || c.headline))
    ? `<p class="companion-headline">${esc(health?.summary || c.headline)}</p>`
    : '';
  const urgentAnom = (!roundStrip && anomalies.length)
    ? `<div class="companion-anomalies"><div>⚠ ${esc(anomalies[0].message)}</div></div>`
    : '';

  const graphHref = companionRouteHash(c.id);
  const tasksHref = companionRouteHash(c.id, {tab: 'tasks'});

  return `<li class="companion-card ${hasAnom ? 'has-anomaly' : ''}">
    <div class="companion-card-top">
      <div>
        <a class="companion-title-link" href="${esc(graphHref)}" data-route-link>${esc(c.title)}</a>
        <div class="companion-meta-line">
          <span class="companion-readonly-chip">外部伴随 · 只读</span>
          <span class="companion-mode-chip">${esc(c.mode_label || '外部目录')}</span>
          ${subChip}
          ${ownerBit}
        </div>
      </div>
      <div class="overview-run-state">
        ${companionStatusBadge(c.overall_status)}
        ${c.last_activity_at ? `<small>最近活跃 ${esc(runDate(c.last_activity_at))}</small>` : ''}
      </div>
    </div>
    ${fallbackHeadline}
    ${roundStrip}
    ${companionLatestBannerHTML(latest, true)}
    ${stageBars}
    ${urgentAnom}
    <div class="companion-card-actions">
      <div class="toolbar">
        <a class="button" href="${esc(graphHref)}" data-route-link>查看关系图</a>
        <a class="button btn-ghost" href="${esc(tasksHref)}" data-route-link>查任务与路径</a>
        <button type="button" class="btn-ghost" data-companion-subscribe="${esc(c.id)}">${c.subscribed ? '通知设置' : '订阅通知'}</button>
        <button type="button" class="btn-ghost" data-companion-sync="${esc(c.id)}">同步</button>
      </div>
      <a class="button btn-ghost" href="${esc(tlHref)}" data-route-link>Timeline →</a>
    </div>
  </li>`;
}

function companionOverviewPanelHTML(companions) {
  const list = Array.isArray(companions) ? companions : [];
  companionCache.items = list;
  const body = list.length
    ? `<ul class="companion-card-list">${list.map(companionCardHTML).join('')}</ul>`
    : `<p class="muted">将共用 NAS 或本机的实验目录挂上来，零侵入查看阶段关系图、新完成结果路径与卡点提醒，并支持 cc-connect 关键节点推送。</p>`;
  return `<section class="overview-panel companion-overview-panel">
    <header>
      <h2>外部实验伴随 <span>${list.length}</span></h2>
      <div class="companion-panel-head-actions">
        <span class="companion-readonly-chip">NAS / 本地只读观察</span>
        <button type="button" class="primary" data-companion-new>+ 接入实验目录</button>
      </div>
    </header>
    ${body}
  </section>`;
}

function normalizeCompanionTasks(c) {
  const snap = c.snapshot || {};
  if (snap.mode === 'batch_shards') {
    const prim = snap.primary_stage || 'full';
    return (snap.shards || []).map(sh => {
      const pst = (sh.stages || {})[prim] || {};
      const smokeSt = (sh.stages || {}).smoke || {};
      const rowCount = sh.row_count != null ? sh.row_count : (pst.status === 'completed' ? pst.row_count : null);
      const smokeRows = sh.smoke_row_count != null ? sh.smoke_row_count : (smokeSt.status === 'completed' ? smokeSt.row_count : null);
      const outPath = sh.output_path || (pst.status === 'completed' ? (pst.output_path || '') : '');
      const compAt = sh.completed_at || (pst.status === 'completed' ? pst.completed_at : null);
      return {
        name: sh.name,
        status: sh.status || 'pending',
        status_detail: sh.status_detail || '',
        is_latest_completion: Boolean(sh.is_latest_completion),
        is_skipped_hint: Boolean(sh.is_skipped_hint),
        row_count: rowCount,
        smoke_row_count: smokeRows,
        output_path: outPath,
        completed_at: compAt,
        updated_at: sh.updated_at,
        stages: sh.stages || {},
      };
    });
  }
  const baseRounds = (snap.rounds || []).map(r => ({
    name: r.name,
    short_shard_name: r.name,
    parent_experiment: '',
    is_batch_parent: Boolean(r.is_batch_parent),
    launcher_script: r.launcher_script || '',
    status: r.status || 'completed',
    status_detail: r.status_detail || Object.entries(r.metrics || {}).map(([k, v]) => `${k}=${v}`).join(' · '),
    is_latest_completion: Boolean(r.is_latest_completion),
    is_skipped_hint: false,
    is_nested_shard: false,
    row_count: r.row_count != null ? r.row_count : null,
    smoke_row_count: null,
    output_path: r.output_path || '',
    input_path: r.input_path || '',
    completed_at: r.completed_at || null,
    updated_at: r.updated_at,
    stages: {},
  }));
  const nestedShards = (snap.nested_shards || []).map(sh => ({
    name: sh.qualified_name || sh.name,
    short_shard_name: sh.name,
    parent_experiment: sh.parent_experiment || (sh.qualified_name ? sh.qualified_name.split('/')[0] : ''),
    wrapper: sh.wrapper || '',
    is_batch_parent: false,
    launcher_script: '',
    status: sh.status || 'pending',
    status_detail: sh.status_detail || '',
    is_latest_completion: Boolean(sh.is_latest_completion),
    is_skipped_hint: Boolean(sh.is_skipped_hint),
    is_nested_shard: true,
    row_count: sh.row_count != null ? sh.row_count : null,
    smoke_row_count: sh.smoke_row_count != null ? sh.smoke_row_count : null,
    output_path: sh.output_path || '',
    input_path: sh.input_path || '',
    completed_at: sh.completed_at || null,
    updated_at: sh.updated_at,
    stages: {},
  }));
  return [...baseRounds, ...nestedShards];
}

function dedupCompanionRowStats(tasks) {
  const parentNames = new Set(tasks.filter(t => !t.is_nested_shard).map(t => t.name));
  let totalRows = 0;
  let completedCount = 0;
  let parentCount = 0;
  let nestedCount = 0;
  for (const t of tasks) {
    if (t.is_nested_shard) nestedCount += 1;
    else parentCount += 1;
    const coveredByParent = Boolean(t.is_nested_shard && t.parent_experiment && parentNames.has(t.parent_experiment));
    if (coveredByParent) continue;
    if (t.status === 'completed') {
      completedCount += 1;
    } else if (t.is_batch_parent) {
      completedCount += tasks.filter(ch => ch.is_nested_shard && ch.parent_experiment === t.name && ch.status === 'completed').length;
    }
    if (typeof t.row_count === 'number') totalRows += t.row_count;
  }
  const countLabel = (parentCount && nestedCount)
    ? `${parentCount} 实验 + ${nestedCount} 子分片`
    : `${tasks.length} 项`;
  return {totalRows, completedCount, parentCount, nestedCount, countLabel, parentNames};
}

function filterCompanionTasks(tasks, uiState) {
  const q = (uiState?.query || '').trim().toLowerCase();
  const tokens = q ? q.split(/[\s,，;；]+/).filter(Boolean) : [];
  const f = uiState?.filter || 'all';
  const filtered = tasks.filter(t => {
    if (!tokens.length && f === 'all' && t.is_nested_shard && !t.is_latest_completion && t.status === 'completed') {
      return false;
    }
    if (tokens.length) {
      const leaf = (t.short_shard_name || t.name || '').toLowerCase();
      const parent = (t.parent_experiment || '').toLowerCase();
      const hit = tokens.some(tok => leaf.includes(tok) || (tok.length >= 4 && parent.includes(tok)));
      if (!hit) return false;
    }
    if (f === 'latest') return t.is_latest_completion;
    if (f === 'prepared') return t.status === 'prepared';
    if (f === 'completed') return t.status === 'completed';
    if (f === 'running') return t.status === 'running';
    if (f === 'attention') return ['incomplete', 'failed', 'stalled', 'waiting_primary'].includes(t.status);
    return true;
  });
  if (tokens.length) {
    filtered.sort((a, b) => {
      const leafA = (a.short_shard_name || a.name || '').toLowerCase();
      const leafB = (b.short_shard_name || b.name || '').toLowerCase();
      const hasBoundaryMatch = leaf => tokens.some(tok => {
        const escTok = tok.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        const pref = /^\d/.test(tok) ? '(?:^|[_-]|[a-z])' : '(?:^|[_-])';
        return new RegExp(`${pref}${escTok}(?:$|[_-])`).test(leaf);
      });
      const exactTokA = hasBoundaryMatch(leafA) ? 0 : 1;
      const exactTokB = hasBoundaryMatch(leafB) ? 0 : 1;
      if (exactTokA !== exactTokB) return exactTokA - exactTokB;
      if (Boolean(a.is_nested_shard) !== Boolean(b.is_nested_shard) && tokens.every(tok => tok.length <= 3)) {
        return a.is_nested_shard ? -1 : 1;
      }
      return 0;
    });
  }
  return filtered;
}

function buildCompanionTasksSummaryText(c, tasks, selectedNames) {
  const chosen = selectedNames && selectedNames.size
    ? tasks.filter(t => selectedNames.has(t.name))
    : tasks;
  if (!chosen.length) return '当前筛选条件下没有匹配的任务。';
  const stats = dedupCompanionRowStats(chosen);
  const lines = [`【${c.title}】任务路径与数据量汇总（${stats.countLabel}）`];
  for (const t of chosen) {
    const coveredByParent = Boolean(t.is_nested_shard && t.parent_experiment && stats.parentNames.has(t.parent_experiment));
    const latestTag = t.is_latest_completion ? ' [最新完成]' : '';
    const rowsTag = typeof t.row_count === 'number'
      ? `${Number(t.row_count).toLocaleString()} 条${coveredByParent ? '（子分片，已含于父批次汇总）' : ''}`
      : (typeof t.smoke_row_count === 'number' ? `全量未产出（冒烟 ${t.smoke_row_count} 条）` : '暂无数据量');
    const timeTag = (t.completed_at || t.updated_at) ? ` · ${runDate(t.completed_at || t.updated_at)}` : '';
    const shortReason = conciseReasonText(t.status_detail, t.status);
    const detailTag = shortReason ? `（${shortReason}）` : '';
    lines.push(`- ${t.name}${latestTag}：${rowsTag}${timeTag}${detailTag}`);
    if (t.output_path) {
      lines.push(`  结果路径：${t.output_path}`);
    }
  }
  lines.push(`合计：${stats.countLabel}（去重后已完成 ${stats.completedCount} 项，累计有效数据量 ${Number(stats.totalRows).toLocaleString()} 条）`);
  return lines.join('\n');
}

function shellQuoteSingle(val) {
  const s = String(val ?? '');
  return "'" + s.replace(/'/g, "'\\''") + "'";
}

function buildCompanionPathsOnlyText(tasks, selectedNames, allTasks = null) {
  const universe = Array.isArray(allTasks) && allTasks.length ? allTasks : tasks;
  const hasExplicitSel = Boolean(selectedNames && selectedNames.size);
  const chosen = hasExplicitSel
    ? universe.filter(t => selectedNames.has(t.name))
    : tasks;
  const paths = [];
  const seen = new Set();
  const pushPath = p => {
    if (p && !seen.has(p)) {
      seen.add(p);
      paths.push(p);
    }
  };
  for (const t of chosen) {
    if (t.is_batch_parent) {
      const explicitChildren = hasExplicitSel
        ? chosen.filter(ch => ch.is_nested_shard && ch.parent_experiment === t.name)
        : [];
      if (hasExplicitSel && explicitChildren.length > 0) {
        pushPath(t.output_path);
        continue;
      }
      const allDoneChildren = universe.filter(ch => ch.is_nested_shard && ch.parent_experiment === t.name && ch.output_path);
      if (allDoneChildren.length > 0) {
        for (const ch of allDoneChildren) pushPath(ch.output_path);
        continue;
      }
    }
    pushPath(t.output_path);
  }
  return paths.join('\n');
}

function buildCompanionRerunChecklist(c, scopeLane = null) {
  const rootPath = (c.path || c.snapshot?.root_path || '').replace(/\/$/, '');
  const batchWrapPref = (c.snapshot?.mode === 'batch_shards' && c.snapshot?.wrapper_prefix)
    ? `${c.snapshot.wrapper_prefix.replace(/\/$/, '')}/`
    : '';
  const lines = [];
  if (scopeLane) {
    if (scopeLane.status === 'completed') return '';
    const shards = (scopeLane.inner_shards_digest || []).filter(s => s.status !== 'completed');
    if (scopeLane.status === 'prepared' || scopeLane.is_prepared) {
      const dirPath = scopeLane.output_path || (rootPath ? `${rootPath}/${scopeLane.label}` : scopeLane.label);
      const script = scopeLane.launcher_script || 'run_8gpu.sh';
      lines.push(`# 待启动实验：${scopeLane.label}`);
      lines.push(`cd ${shellQuoteSingle(dirPath)} && bash ${shellQuoteSingle(script)}`);
      return lines.join('\n');
    }
    if (shards.length) {
      lines.push(`# 【${scopeLane.label}】未完成分片补跑清单（共 ${shards.length} 项）`);
      const groups = [
        ['启动/执行异常（缺 state.sqlite 或报错，需清理重拉）', shards.filter(s => s.status === 'incomplete' || s.status === 'failed')],
        ['仅完前置冒烟（尚未启动全量）', shards.filter(s => s.status === 'waiting_primary')],
        ['超时无更新（疑似停滞，建议先核对进程与日志）', shards.filter(s => s.status === 'stalled')],
        ['运行中 / 待开始', shards.filter(s => s.status === 'running' || s.status === 'pending')],
      ];
      for (const [gTitle, items] of groups) {
        if (!items.length) continue;
        lines.push(`\n## ${gTitle} (${items.length})`);
        for (const sh of items) {
          const rel = sh.qualified_name || `${batchWrapPref}${scopeLane.label}/${sh.name}`;
          const fullDir = rootPath ? `${rootPath}/${rel}` : rel;
          lines.push(`- ${sh.name}  # 目录: ${fullDir}${sh.input_path ? ' | 输入: ' + sh.input_path : ''}`);
        }
      }
      return lines.join('\n');
    }
    if (scopeLane.has_issue) {
      const rel = `${batchWrapPref}${scopeLane.label}`;
      const dirPath = rootPath ? `${rootPath}/${rel}` : (scopeLane.output_path || rel);
      return `# 需排查项：${scopeLane.label}（${scopeLane.diagnosis || scopeLane.status}）\n# 目录：${dirPath}`;
    }
    return '';
  }

  const allTasks = normalizeCompanionTasks(c);
  const broken = allTasks.filter(t => ['incomplete', 'failed', 'stalled', 'waiting_primary'].includes(t.status) && !(t.is_batch_parent && allTasks.some(ch => ch.is_nested_shard && ch.parent_experiment === t.name)));
  const prepared = allTasks.filter(t => t.status === 'prepared');
  if (!broken.length && !prepared.length) return '';
  lines.push(`# 【${c.title}】待补跑与待启动清单`);
  if (broken.length) {
    lines.push(`\n## 待补跑 / 排查分片 (${broken.length})`);
    for (const t of broken) {
      const rel = t.is_nested_shard ? t.name : `${batchWrapPref}${t.name}`;
      const dirPath = rootPath ? `${rootPath}/${rel}` : rel;
      lines.push(`- [${t.status}] ${t.name}  # ${conciseReasonText(t.status_detail, t.status)} | ${dirPath}`);
    }
  }
  if (prepared.length) {
    lines.push(`\n## 待启动实验 (${prepared.length})`);
    for (const p of prepared) {
      const dirPath = p.output_path || (rootPath ? `${rootPath}/${p.name}` : p.name);
      const script = p.launcher_script || 'run_8gpu.sh';
      lines.push(`cd ${shellQuoteSingle(dirPath)} && bash ${shellQuoteSingle(script)}`);
    }
  }
  return lines.join('\n');
}

function companionTaskMatrixPartsHTML(c) {
  const snap = c.snapshot || {};
  const isBatch = snap.mode === 'batch_shards';
  const allTasks = normalizeCompanionTasks(c);
  if (!allTasks.length) return null;

  const ui = companionCache.uiState;
  const filtered = filterCompanionTasks(allTasks, ui);
  const stages = isBatch ? (snap.stages || []) : [];

  const primaryTasks = allTasks.filter(t => !t.is_nested_shard);
  const nestedCountTotal = allTasks.length - primaryTasks.length;
  const countForFilter = fid => filterCompanionTasks(allTasks, {query: ui.query, filter: fid}).length;
  const counts = {
    all: ui.query.trim() ? countForFilter('all') : (primaryTasks.length || allTasks.length),
    latest: countForFilter('latest'),
    prepared: countForFilter('prepared'),
    attention: countForFilter('attention'),
    running: countForFilter('running'),
    completed: countForFilter('completed'),
  };

  const activeSelection = [...(ui.selectedNames || [])].filter(n => allTasks.some(t => t.name === n));
  const summaryTargetTasks = activeSelection.length
    ? allTasks.filter(t => ui.selectedNames.has(t.name))
    : filtered;
  const rowStats = dedupCompanionRowStats(summaryTargetTasks);
  const sumRows = rowStats.totalRows;
  const allFilteredChecked = filtered.length > 0 && filtered.every(t => ui.selectedNames.has(t.name));
  const summaryText = buildCompanionTasksSummaryText(c, activeSelection.length ? allTasks : filtered, activeSelection.length ? ui.selectedNames : null);
  const hasRerunTargets = Boolean(buildCompanionRerunChecklist(c, null));

  const allLabel = (!ui.query.trim() && nestedCountTotal) ? `全部 (${counts.all} 实验)` : `全部 (${counts.all})`;
  const chipsHTML = [
    {id: 'all', label: allLabel},
    ...(counts.latest ? [{id: 'latest', label: `最新完成 (${counts.latest})`}] : []),
    ...(counts.attention ? [{id: 'attention', label: `需关注 (${counts.attention})`}] : []),
    ...(counts.prepared ? [{id: 'prepared', label: `待启动 (${counts.prepared})`}] : []),
    ...(counts.running ? [{id: 'running', label: `进行中 (${counts.running})`}] : []),
    {id: 'completed', label: `已完成 (${counts.completed})`},
  ].map(b => `<button type="button" class="companion-filter-chip ${ui.filter === b.id ? 'is-active' : ''}" data-companion-filter="${esc(b.id)}">${esc(b.label)}</button>`).join('');

  const rowsHTML = filtered.length ? filtered.map(t => {
    const checked = ui.selectedNames.has(t.name) ? ' checked' : '';
    const stageNotes = stages.map(fam => {
      const st = (t.stages || {})[fam] || {status: 'pending'};
      const retry = st.attempts > 1 ? ` · 重试修复` : '';
      return `<span class="companion-stage-inline-pill is-${esc(st.status || 'pending')}">${esc(fam)}: ${esc(st.status === 'completed' ? '完' : st.status === 'running' ? '跑' : st.status === 'incomplete' ? '异常' : st.status === 'stalled' ? '停滞' : '待')}${retry}</span>`;
    }).join(' ');

    const volumeCell = typeof t.row_count === 'number'
      ? `<strong>${Number(t.row_count).toLocaleString()}</strong> 条`
      : (typeof t.smoke_row_count === 'number' ? `<span class="muted">冒烟 ${Number(t.smoke_row_count).toLocaleString()} 条</span>` : '<span class="muted">—</span>');

    const pathCell = t.output_path
      ? `<div class="companion-table-path-cell">
          <code title="${esc(t.output_path)}">${esc(t.output_path)}</code>
          <button type="button" class="btn-ghost companion-mini-btn" data-companion-copy="${esc(t.output_path)}" data-companion-copy-label="已复制 ${esc(t.name)} 结果路径">复制路径</button>
        </div>`
      : `<span class="muted">${t.status === 'running' ? '运行中' : '暂无产物'}</span>`;

    const shortDetail = conciseReasonText(t.status_detail, t.status);
    const timeVal = t.completed_at || t.updated_at;
    return `<tr class="${t.is_latest_completion ? 'is-latest-row' : ''}">
      <td style="width:28px"><input type="checkbox" data-companion-task-check="${esc(t.name)}" aria-label="选择 ${esc(t.name)}"${checked}></td>
      <td>
        <div class="companion-task-name-cell">
          <code>${esc(t.name)}</code>
          ${t.is_nested_shard ? '<span class="companion-readonly-chip">子分片</span>' : ''}
          ${t.is_latest_completion ? '<span class="companion-latest-pill">最新完成</span>' : ''}
          ${t.is_skipped_hint ? '<span class="companion-warn-chip">疑似跳号</span>' : ''}
        </div>
      </td>
      <td>
        <div class="companion-status-cell">
          ${companionStatusBadge(t.status)}
          ${shortDetail ? `<span class="small muted">${esc(shortDetail)}</span>` : ''}
        </div>
        ${stageNotes ? `<div class="companion-stage-inline-wrap">${stageNotes}</div>` : ''}
      </td>
      <td class="mono">${volumeCell}</td>
      <td>${pathCell}</td>
      <td class="muted mono">${timeVal ? esc(runDate(timeVal)) : '—'}</td>
    </tr>`;
  }).join('') : `<tr><td colspan="6" class="muted" style="text-align:center;padding:18px">没有匹配「${esc(ui.query)}」的任务，请调整关键词或筛选标签。</td></tr>`;

  const selHint = activeSelection.length
    ? `已选 ${rowStats.countLabel} · ${Number(sumRows).toLocaleString()} 条`
    : `${rowStats.countLabel} · ${Number(sumRows).toLocaleString()} 条`;

  const actionsHTML = `<span class="small muted">${esc(selHint)}</span>
    ${activeSelection.length ? `<button type="button" class="btn-ghost companion-mini-btn" data-companion-clear-check>清空勾选</button>` : ''}
    ${hasRerunTargets ? `<button type="button" class="btn-ghost companion-mini-btn" data-companion-copy-rerun="all">复制补跑清单</button>` : ''}
    <button type="button" class="btn-ghost companion-mini-btn" data-companion-copy-paths-only>仅复制路径</button>
    <button type="button" class="btn-ghost companion-mini-btn" data-companion-toggle-summary>${ui.showSummaryBox ? '收起预览' : '预览汇总'}</button>
    <button type="button" class="primary companion-mini-btn" data-companion-copy-summary>复制${activeSelection.length ? '所选' : '当前'}路径与数据量</button>`;

  const resultsHTML = `${ui.showSummaryBox ? `<pre class="companion-summary-preview" id="companion-summary-preview">${esc(summaryText)}</pre>` : ''}
    <div class="companion-shard-table-wrap">
      <table class="companion-shard-table">
        <thead>
          <tr>
            <th style="width:28px"><input type="checkbox" data-companion-check-all aria-label="全选当前筛选任务"${allFilteredChecked ? ' checked' : ''}></th>
            <th>任务 / 目录</th>
            <th>状态</th>
            <th>数据量</th>
            <th>结果路径</th>
            <th>时间</th>
          </tr>
        </thead>
        <tbody>${rowsHTML}</tbody>
      </table>
    </div>`;

  return {isBatch, totalCount: counts.all, query: ui.query, actionsHTML, chipsHTML, resultsHTML};
}

function companionSingleJobSectionHTML(c) {
  const snap = c.snapshot || {};
  const metrics = Object.entries(snap.metrics || {});
  const anoms = snap.anomalies || c.anomalies || [];
  const rootPath = c.path || snap.root_path || '';
  const summaryLine = snap.health?.summary || c.headline || snap.headline || '已接入单实验/训练目录，正在只读观察训练状态与日志。';
  return `<section class="overview-panel" style="padding:16px">
    <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:10px">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        ${companionStatusBadge(c.overall_status || snap.overall_status)}
        <strong>${esc(summaryLine)}</strong>
      </div>
      ${rootPath ? `<button type="button" class="btn-ghost companion-mini-btn" data-companion-copy="${esc(rootPath)}" data-companion-copy-label="已复制实验目录路径">复制实验路径</button>` : ''}
    </div>
    ${metrics.length ? `<div class="companion-inspector-shards" style="margin-bottom:10px">${metrics.map(([k, v]) => `<span class="companion-shard-chip"><code>${esc(k)}</code> <strong>${esc(String(v))}</strong></span>`).join('')}</div>` : ''}
    ${anoms.length ? `<div class="companion-anomalies">${anoms.map(a => `<div>⚠ ${esc(a.message)}</div>`).join('')}</div>` : '<p class="muted small" style="margin:0">当前未检测到异常日志或停滞告警；训练曲线已自动同步至关联 Timeline。</p>'}
  </section>`;
}

function companionTaskMatrixSectionHTML(c) {
  const parts = companionTaskMatrixPartsHTML(c);
  if (!parts) return companionSingleJobSectionHTML(c);
  const latest = c.snapshot?.latest_completion || c.latest_completion;
  return `<section id="companion-task-matrix-section" class="companion-tasks-tab-wrap">
    ${companionLatestBannerHTML(latest, true)}
    <div class="companion-filter-bar">
      <input type="search" id="companion-task-search" value="${esc(parts.query)}" placeholder="搜任务名（支持空格多词，如 20261101 20261109、1m、sft）" aria-label="筛选伴随任务">
      <div class="companion-summary-actions" id="companion-summary-actions">${parts.actionsHTML}</div>
    </div>
    <div class="companion-filter-chips" id="companion-filter-chips" style="margin-bottom:8px">${parts.chipsHTML}</div>
    <div id="companion-matrix-results">${parts.resultsHTML}</div>
  </section>`;
}

function resolveActiveGraphView(rg, gs) {
  if (!rg) return null;
  if (rg.track_views && typeof rg.track_views === 'object') {
    const tid = (gs.track && rg.track_views[gs.track]) ? gs.track : (rg.default_track || Object.keys(rg.track_views)[0]);
    gs.track = tid;
    const tv = rg.track_views[tid];
    if (tv) return {...rg, ...tv};
  }
  return rg;
}

function resolveActiveGraphLanes(rg, gs) {
  if (!rg || !Array.isArray(rg.rounds)) return [];
  const rounds = [];
  for (const r of rg.rounds) {
    const rawLanes = gs.expanded && Array.isArray(r.expanded_lanes) && r.expanded_lanes.length
      ? r.expanded_lanes
      : (r.lanes || []);
    const visLanes = gs.issuesOnly
      ? rawLanes.filter(ln => ln.has_issue || ln.is_prepared || ln.id === rg.reference_lane_id || ln.is_sota)
      : rawLanes;
    if (visLanes.length) {
      rounds.push({...r, visLanes});
    }
  }
  return rounds;
}

function pickDefaultGraphLaneId(rg, visRounds) {
  const allLanes = visRounds.flatMap(r => r.visLanes);
  if (!allLanes.length) return '';
  const urgent = allLanes.find(l => l.status === 'incomplete' || l.status === 'failed')
    || allLanes.find(l => l.status === 'stalled' || l.status === 'regressed')
    || allLanes.find(l => l.has_issue)
    || allLanes.find(l => l.is_prepared);
  return (urgent || allLanes.find(l => l.id === rg?.reference_lane_id) || allLanes[0]).id;
}

function findLaneWithRound(rg, visRounds, laneId) {
  for (const r of visRounds) {
    for (const ln of r.visLanes) {
      if (ln.id === laneId) return {round: r, lane: ln};
    }
  }
  if (rg?.rounds) {
    for (const r of rg.rounds) {
      for (const ln of [...(r.lanes || []), ...(r.expanded_lanes || [])]) {
        if (ln.id === laneId) return {round: r, lane: ln};
      }
    }
  }
  return null;
}

function findReferenceLane(rg, visRounds, selectedInfo) {
  if (!selectedInfo) return null;
  const {lane} = selectedInfo;
  if (lane.parent_name && rg?.rounds) {
    for (const r of rg.rounds) {
      for (const ln of (r.lanes || [])) {
        if (ln.label === lane.parent_name) return {round: r, lane: ln, relation: '基线'};
      }
    }
  }
  if (rg?.reference_lane_id && rg.reference_lane_id !== lane.id) {
    const hit = findLaneWithRound(rg, visRounds, rg.reference_lane_id);
    if (hit) return {...hit, relation: rg.kind === 'iterative_rounds' ? '最优参照' : '正常参照'};
  }
  for (const r of visRounds) {
    for (const ln of r.visLanes) {
      if (ln.id !== lane.id && ln.status === 'completed' && !ln.has_issue) {
        return {round: r, lane: ln, relation: '正常参照'};
      }
    }
  }
  return null;
}

function companionSelectedNodeBarHTML(c, selectedInfo, refInfo) {
  if (!selectedInfo) return '';
  const {round, lane} = selectedInfo;
  const toneCls = lane.has_issue ? 'is-problem' : (lane.is_prepared ? 'is-prepared-col' : 'is-normal');
  const shortDiag = conciseReasonText(lane.diagnosis || lane.sublabel || '', lane.status);
  const filterQuery = (lane.task_names || []).join(' ');

  const sortedShards = Array.isArray(lane.inner_shards_digest)
    ? [...lane.inner_shards_digest].sort((a, b) => {
        const rank = s => (s.status === 'incomplete' || s.status === 'failed') ? 0 : (s.status === 'stalled' ? 1 : (s.status === 'waiting_primary' ? 2 : (s.is_latest ? 3 : 4)));
        return rank(a) - rank(b);
      })
    : [];
  const innerPills = sortedShards.length
    ? `<div class="companion-inspector-shards" aria-label="全部分片状态（共 ${sortedShards.length} 项）">
        ${sortedShards.map(sh => {
          const tag = sh.is_latest ? '最新' : (sh.status === 'incomplete' ? '缺 sqlite' : (sh.status === 'waiting_primary' ? '仅冒烟' : (sh.status === 'stalled' ? '停滞' : (sh.status === 'completed' ? '完' : sh.status_label))));
          const tip = `${sh.name} · ${sh.detail || sh.status_label || sh.status}${sh.output_path ? '（点击复制路径）' : ''}`;
          if (sh.output_path) {
            return `<button type="button" class="companion-shard-chip is-clickable is-${esc(sh.status)}" data-companion-copy="${esc(sh.output_path)}" data-companion-copy-label="已复制 ${esc(sh.name)} 结果路径" title="${esc(tip)}"><code>${esc(sh.name)}</code> <em>${esc(tag)}</em></button>`;
          }
          return `<span class="companion-shard-chip is-${esc(sh.status)}" title="${esc(tip)}"><code>${esc(sh.name)}</code> <em>${esc(tag)}</em></span>`;
        }).join('')}
      </div>`
    : '';

  const rerunText = c ? buildCompanionRerunChecklist(c, lane) : '';
  const rerunLabel = (lane.status === 'prepared' || lane.is_prepared) ? '复制启动命令' : '复制补跑清单';

  const refLine = (lane.has_issue && refInfo)
    ? `<div class="companion-inspector-ref">对比${esc(refInfo.relation)}：<code>${esc(refInfo.lane.label)}</code>（${esc(conciseReasonText(refInfo.lane.diagnosis, refInfo.lane.status))}）</div>`
    : '';

  return `<div class="companion-inspector-bar ${toneCls}">
    <div class="companion-inspector-main">
      <div class="companion-inspector-title">
        ${companionStatusBadge(lane.status)}
        <code>${esc(lane.label)}</code>
        <span class="companion-inspector-stage">${esc(round.title)}</span>
        ${shortDiag ? `<span class="companion-inspector-reason">${esc(shortDiag)}</span>` : ''}
      </div>
      <div class="companion-inspector-actions">
        ${rerunText ? `<button type="button" class="primary companion-mini-btn" data-companion-copy-rerun="lane">${esc(rerunLabel)}</button>` : ''}
        ${lane.output_path ? `<button type="button" class="btn-ghost companion-mini-btn" data-companion-copy="${esc(lane.output_path)}" data-companion-copy-label="已复制 ${esc(lane.label)} 路径">复制路径</button>` : ''}
        ${filterQuery ? `<button type="button" class="btn-ghost companion-mini-btn" data-companion-filter-lane="${esc(filterQuery)}">在清单中查看 →</button>` : ''}
      </div>
    </div>
    ${innerPills}
    ${refLine}
  </div>`;
}

function companionResearchGraphSectionHTML(c) {
  const rawRG = c.snapshot?.research_graph;
  if (!rawRG || !Array.isArray(rawRG.rounds) || !rawRG.rounds.length) return '';

  const gs = companionCache.graphState;
  const rg = resolveActiveGraphView(rawRG, gs);
  const isTopic = rg.kind === 'topic_pipeline';
  const tracks = Array.isArray(rawRG.tracks) && rawRG.tracks.length > 1 ? rawRG.tracks : [];

  const leftToolbarHTML = tracks.length
    ? `<div class="companion-track-pills" role="tablist" aria-label="切换研究主线">
        ${tracks.map(tr => `<button type="button" class="companion-filter-chip ${gs.track === tr.id ? 'is-active' : ''}" data-companion-graph-track="${esc(tr.id)}">${esc(tr.label)}</button>`).join('')}
      </div>`
    : `<div class="companion-inline-legend">
        <span><i class="leg-line is-normal"></i>正常</span>
        <span><i class="leg-line is-blocked"></i>断链 / 异常</span>
        <span><i class="leg-line is-progression"></i>跨轮演进</span>
      </div>`;

  const visRounds = resolveActiveGraphLanes(rg, gs);
  if (!visRounds.length) {
    return `<section class="companion-graph-section" id="companion-research-graph-section">
      <div class="companion-graph-toolbar-row">
        ${leftToolbarHTML}
        <button type="button" class="btn-ghost companion-mini-btn" data-companion-graph-issues-only>显示全部节点</button>
      </div>
      <p class="muted small" style="padding:18px;margin:0;text-align:center">当前主线没有异常或待启动节点。</p>
    </section>`;
  }

  let selectedInfo = null;
  if (gs.selectedExpName) {
    for (const r of visRounds) {
      for (const ln of r.visLanes) {
        if (ln.label === gs.selectedExpName || (ln.task_names || []).includes(gs.selectedExpName)) {
          selectedInfo = {round: r, lane: ln};
          gs.selectedLaneId = ln.id;
          break;
        }
      }
      if (selectedInfo) break;
    }
  }
  if (!selectedInfo && gs.selectedLaneId) {
    selectedInfo = findLaneWithRound(rg, visRounds, gs.selectedLaneId);
  }
  if (!selectedInfo) {
    const defId = pickDefaultGraphLaneId(rg, visRounds);
    gs.selectedLaneId = defId;
    selectedInfo = defId ? findLaneWithRound(rg, visRounds, defId) : null;
  }
  if (selectedInfo?.lane) {
    gs.selectedExpName = selectedInfo.lane.label;
  }
  const refInfo = findReferenceLane(rg, visRounds, selectedInfo);

  const isCompactSingleNode = (rg.kind === 'iterative_rounds' || isTopic) && visRounds.every(r => r.visLanes.every(ln => (ln.nodes || []).length <= 1));
  const ROUND_PAD_X = 12;
  const ROUND_HEAD_H = 38;
  const ROUND_PAD_BOTTOM = 12;
  const LANE_LABEL_W = isCompactSingleNode ? 0 : 172;
  const LANE_LABEL_GAP = isCompactSingleNode ? 0 : 10;
  const NODE_W = isCompactSingleNode ? 206 : 144;
  const NODE_H = 52;
  const COL_GAP = 42;
  const LANE_GAP = isTopic ? 14 : 10;
  const ROUND_GAP = isTopic ? 54 : 68;
  const MARGIN = 14;

  const hasMultiStageSkip = (rg.cross_edges || []).some(ce => {
    const i1 = visRounds.findIndex(r => r.id === ce.from_round);
    const i2 = visRounds.findIndex(r => r.id === ce.to_round);
    return i1 >= 0 && i2 >= 0 && (i2 - i1) > 1;
  });
  const TOP_OFFSET = hasMultiStageSkip ? 36 : MARGIN;

  let curX = MARGIN;
  let maxCanvasH = 150;
  const roundBoxes = new Map();
  const laneBoxes = new Map();
  const nodeBoxes = new Map();
  const htmlParts = [];
  const intraEdges = [];

  for (const r of visRounds) {
    const maxCols = Math.max(1, ...r.visLanes.map(ln => Math.max(1, ...(ln.nodes || []).map((nd, idx) => (nd.col ?? idx) + 1))));
    const nodesW = maxCols * NODE_W + Math.max(0, maxCols - 1) * COL_GAP;
    const roundW = ROUND_PAD_X * 2 + (LANE_LABEL_W ? LANE_LABEL_W + LANE_LABEL_GAP : 0) + nodesW;
    const lanesH = r.visLanes.length * NODE_H + Math.max(0, r.visLanes.length - 1) * LANE_GAP;
    const roundH = ROUND_HEAD_H + 10 + lanesH + ROUND_PAD_BOTTOM;
    const rx = curX;
    const ry = TOP_OFFSET;
    roundBoxes.set(r.id, {x: rx, y: ry, w: roundW, h: roundH});
    if (ry + roundH + MARGIN > maxCanvasH) maxCanvasH = ry + roundH + MARGIN;

    const compactFrameTitle = String(r.title || '').replace(/^第\s*(\d+)\s*阶段\s*·\s*/, '$1 · ');
    const compactBadge = String(r.badge_text || '')
      .replace(/启动异常/g, '异常')
      .replace(/项未完/g, '未完')
      .replace(/项待启动\s*\d+万行/g, '待启动')
      .replace(/表已入库/g, '表');

    htmlParts.push(`<div class="companion-round-frame ${r.has_issue ? 'has-issue' : ('is-' + esc(r.status || 'healthy'))}" style="left:${rx}px;top:${ry}px;width:${roundW}px;height:${roundH}px">
      <div class="companion-round-frame-head">
        <strong title="${esc(r.title)}">${esc(compactFrameTitle)}</strong>
        <span class="companion-round-frame-badge ${r.has_issue ? 'is-issue' : ''}">${esc(compactBadge)}</span>
      </div>
    </div>`);

    r.visLanes.forEach((ln, li) => {
      const ly = ry + ROUND_HEAD_H + 10 + li * (NODE_H + LANE_GAP);
      const isSelected = selectedInfo?.lane?.id === ln.id;
      const isPairedRef = Boolean(selectedInfo?.lane?.has_issue && refInfo?.lane?.id === ln.id);

      if (LANE_LABEL_W > 0) {
        const lx = rx + ROUND_PAD_X;
        htmlParts.push(`<button type="button" class="companion-lane-head ${ln.has_issue ? 'has-issue' : ''} ${isSelected ? 'is-selected' : ''} ${isPairedRef ? 'is-ref' : ''}" style="left:${lx}px;top:${ly}px;width:${LANE_LABEL_W}px;height:${NODE_H}px" data-companion-graph-lane="${esc(ln.id)}" title="${esc(ln.label)}">
          <span class="companion-lane-title">${esc(ln.label)}</span>
        </button>`);
      }

      const nodeBaseX = rx + ROUND_PAD_X + (LANE_LABEL_W ? LANE_LABEL_W + LANE_LABEL_GAP : 0);
      const nodes = ln.nodes || [];
      nodes.forEach((nd, ni) => {
        const col = nd.col ?? ni;
        const nx = nodeBaseX + col * (NODE_W + COL_GAP);
        const ny = ly;
        nodeBoxes.set(nd.id, {x: nx, y: ny, w: NODE_W, h: NODE_H, laneId: ln.id, roundId: r.id});

        const stCls = nd.is_issue
          ? `is-issue status-${nd.status}`
          : (nd.is_prepared ? 'is-prepared status-prepared' : (nd.is_latest || ln.is_sota ? 'is-highlight' : `status-${nd.status}`));
        const dispTitle = shortenNodeTitle(nd.title);
        const tagTxt = compactNodeTag(nd);
        const metricTxt = compactMetricText(nd.metric_text);

        htmlParts.push(`<button type="button" class="companion-graph-node ${esc(stCls)} ${isSelected ? 'is-selected' : ''} ${isPairedRef ? 'is-ref' : ''}" style="left:${nx}px;top:${ny}px;width:${NODE_W}px;height:${NODE_H}px" data-companion-graph-lane="${esc(ln.id)}" aria-pressed="${isSelected ? 'true' : 'false'}" title="${esc(ln.label)}">
          <div class="companion-graph-node-top">
            <span class="companion-graph-node-title">${esc(dispTitle)}</span>
            ${tagTxt ? `<span class="companion-graph-node-tag">${esc(tagTxt)}</span>` : ''}
          </div>
          <div class="companion-graph-node-bottom">
            <strong>${esc(metricTxt)}</strong>
          </div>
        </button>`);
      });

      laneBoxes.set(ln.id, {
        firstNodeId: nodes[0]?.id,
        lastNodeId: nodes[nodes.length - 1]?.id,
        y: ly,
        h: NODE_H,
        roundId: r.id,
      });

      for (const e of (ln.edges || [])) {
        intraEdges.push({...e, laneId: ln.id});
      }
    });

    curX += roundW + ROUND_GAP;
  }

  const totalCanvasW = Math.max(480, curX - ROUND_GAP + MARGIN);
  const svgPaths = [];
  const selId = selectedInfo?.lane?.id || '';
  const refId = refInfo?.lane?.id || '';

  // 1. Intra-lane stage transitions (clean lines, no floating text pills)
  for (const e of intraEdges) {
    const a = nodeBoxes.get(e.from);
    const b = nodeBoxes.get(e.to);
    if (!a || !b) continue;
    const x1 = a.x + a.w;
    const y1 = a.y + a.h / 2;
    const x2 = b.x - 3;
    const y2 = b.y + b.h / 2;
    const mx = (x1 + x2) / 2;
    const active = e.laneId === selId || e.laneId === refId;
    const kind = e.kind || 'normal';
    svgPaths.push(`<path class="cgraph-edge is-${esc(kind)} ${active ? 'is-active' : ''}" d="M${x1} ${y1} C${mx} ${y1},${mx} ${y2},${x2} ${y2}" marker-end="url(#cgraph-arrow-${esc(kind)})"/>`);
  }

  // 2. Cross-round & intra-stage derivation edges (clean lines, no floating text pills)
  for (const ce of (rg.cross_edges || [])) {
    const rFrom = roundBoxes.get(ce.from_round);
    const rTo = roundBoxes.get(ce.to_round);
    if (!rFrom || !rTo) continue;
    const lFrom = laneBoxes.get(ce.from_lane);
    const lTo = laneBoxes.get(ce.to_lane);
    if (!lFrom || !lTo) continue;
    const kind = ce.kind || 'progression';
    const active = ce.from_lane === selId || ce.to_lane === selId;
    const dimCls = selId && !active ? 'is-dim' : '';

    if (ce.from_round === ce.to_round && lFrom.lastNodeId && lTo.firstNodeId && nodeBoxes.has(lFrom.lastNodeId) && nodeBoxes.has(lTo.firstNodeId)) {
      const nb1 = nodeBoxes.get(lFrom.lastNodeId);
      const nb2 = nodeBoxes.get(lTo.firstNodeId);
      const goingDown = nb2.y > nb1.y;
      const adjacent = goingDown && (nb2.y - (nb1.y + nb1.h)) <= (LANE_GAP + 8);
      if (adjacent) {
        const cx = nb1.x + nb1.w / 2;
        const y1 = nb1.y + nb1.h;
        const y2 = nb2.y - 3;
        svgPaths.push(`<path class="cgraph-edge is-${esc(kind)} ${active ? 'is-active' : dimCls}" d="M${cx} ${y1} L${cx} ${y2}" marker-end="url(#cgraph-arrow-${esc(kind)})"/>`);
      } else {
        const xR = nb1.x + nb1.w;
        const y1 = nb1.y + nb1.h / 2;
        const y2 = nb2.y + nb2.h / 2;
        const arcX = xR + 18;
        svgPaths.push(`<path class="cgraph-edge is-${esc(kind)} ${active ? 'is-active' : dimCls}" d="M${xR} ${y1} C${arcX} ${y1},${arcX} ${y2},${xR + 3} ${y2}" marker-end="url(#cgraph-arrow-${esc(kind)})"/>`);
      }
      continue;
    }

    let x1, y1, x2, y2;
    if (isCompactSingleNode && lFrom?.lastNodeId && lTo?.firstNodeId && nodeBoxes.has(lFrom.lastNodeId) && nodeBoxes.has(lTo.firstNodeId)) {
      const nb1 = nodeBoxes.get(lFrom.lastNodeId);
      const nb2 = nodeBoxes.get(lTo.firstNodeId);
      x1 = nb1.x + nb1.w;
      y1 = nb1.y + nb1.h / 2;
      x2 = nb2.x - 3;
      y2 = nb2.y + nb2.h / 2;
    } else {
      x1 = rFrom.x + rFrom.w;
      y1 = lFrom ? (lFrom.y + lFrom.h / 2) : (rFrom.y + 70);
      x2 = rTo.x - 3;
      y2 = lTo ? (lTo.y + lTo.h / 2) : (rTo.y + 70);
    }
    const mx = (x1 + x2) / 2;
    const isMultiStageSkip = (x2 - x1) > (ROUND_GAP + NODE_W * 0.8);
    if (isMultiStageSkip) {
      const arcY = 4;
      svgPaths.push(`<path class="cgraph-edge is-${esc(kind)} ${active ? 'is-active' : dimCls}" d="M${x1} ${y1} C${x1 + 36} ${arcY},${x2 - 36} ${arcY},${x2} ${y2}" marker-end="url(#cgraph-arrow-${esc(kind)})"/>`);
    } else {
      svgPaths.push(`<path class="cgraph-edge is-${esc(kind)} ${active ? 'is-active' : dimCls}" d="M${x1} ${y1} C${mx} ${y1},${mx} ${y2},${x2} ${y2}" marker-end="url(#cgraph-arrow-${esc(kind)})"/>`);
    }
  }

  const totalTasks = rg.rounds.reduce((acc, r) => acc + (r.task_names?.length || 0), 0);
  const groupedCount = rg.rounds.reduce((acc, r) => acc + (r.lanes?.length || 0), 0);
  const canExpand = totalTasks > groupedCount;
  const contentEl = typeof $ === 'function' ? $('companion-detail-content') : null;
  const measuredW = contentEl?.clientWidth ? (contentEl.clientWidth - 92) : 0;
  const availViewportW = measuredW > 360
    ? measuredW
    : ((typeof window !== 'undefined' && window.innerWidth)
        ? Math.min(1600, window.innerWidth - (window.innerWidth > 900 ? 224 : 0)) - 92
        : 1320);
  const autoZoom = totalCanvasW > availViewportW
    ? Math.max(0.72, Math.round((availViewportW / totalCanvasW) * 100) / 100)
    : 1;
  const zoom = gs.zoom === 'auto'
    ? autoZoom
    : Math.max(0.65, Math.min(1.25, Number(gs.zoom) || 1));
  const scaledW = Math.round(totalCanvasW * zoom);
  const scaledH = Math.round(maxCanvasH * zoom);

  return `<section class="companion-graph-section" id="companion-research-graph-section">
    <div class="companion-graph-toolbar-row">
      ${leftToolbarHTML}
      <div class="companion-graph-controls">
        ${tracks.length ? `<div class="companion-inline-legend">
          <span><i class="leg-line is-normal"></i>供给</span>
          <span><i class="leg-line is-progression"></i>扩量</span>
          <span><i class="leg-line is-fault"></i>未完/异常</span>
          <span><i class="leg-dot is-prepared"></i>待启动</span>
        </div>` : ''}
        <button type="button" class="companion-filter-chip ${gs.issuesOnly ? 'is-active' : ''}" data-companion-graph-issues-only>${gs.issuesOnly ? '✓ 仅看卡点' : '仅看卡点'}</button>
        ${canExpand ? `<button type="button" class="companion-filter-chip ${gs.expanded ? 'is-active' : ''}" data-companion-graph-expand>${gs.expanded ? '收起同构组' : `展开全部 (${totalTasks})`}</button>` : ''}
        <div class="companion-zoom-group" role="group" aria-label="缩放关系图">
          <button type="button" class="btn-ghost companion-mini-btn" data-companion-graph-zoom="-0.1" aria-label="缩小">−</button>
          <button type="button" class="btn-ghost companion-mini-btn" data-companion-graph-zoom="auto" title="适应窗口宽度">${gs.zoom === 'auto' ? `适应` : `${Math.round(zoom * 100)}%`}</button>
          <button type="button" class="btn-ghost companion-mini-btn" data-companion-graph-zoom="+0.1" aria-label="放大">+</button>
        </div>
      </div>
    </div>
    <div class="companion-graph-scroll">
      <div class="companion-graph-extent" style="width:${scaledW}px;height:${scaledH}px">
        <div class="companion-graph-canvas" style="width:${totalCanvasW}px;height:${maxCanvasH}px;transform:scale(${zoom})">
          <svg width="${totalCanvasW}" height="${maxCanvasH}" aria-hidden="true">
            <defs>
              <marker id="cgraph-arrow-normal" markerWidth="7" markerHeight="7" refX="6" refY="3.5" orient="auto"><path d="M0 0 L7 3.5 L0 7" fill="#64748b"/></marker>
              <marker id="cgraph-arrow-retry" markerWidth="7" markerHeight="7" refX="6" refY="3.5" orient="auto"><path d="M0 0 L7 3.5 L0 7" fill="#d97706"/></marker>
              <marker id="cgraph-arrow-blocked" markerWidth="7" markerHeight="7" refX="6" refY="3.5" orient="auto"><path d="M0 0 L7 3.5 L0 7" fill="#d97706"/></marker>
              <marker id="cgraph-arrow-fault" markerWidth="7" markerHeight="7" refX="6" refY="3.5" orient="auto"><path d="M0 0 L7 3.5 L0 7" fill="#dc2626"/></marker>
              <marker id="cgraph-arrow-progression" markerWidth="7" markerHeight="7" refX="6" refY="3.5" orient="auto"><path d="M0 0 L7 3.5 L0 7" fill="#7c3aed"/></marker>
            </defs>
            <g>${svgPaths.join('')}</g>
          </svg>
          ${htmlParts.join('')}
        </div>
      </div>
    </div>
    ${companionSelectedNodeBarHTML(c, selectedInfo, refInfo)}
  </section>`;
}

function rerenderActiveCompanionGraph() {
  const c = companionCache.activeDetail;
  const sec = $('companion-research-graph-section');
  if (!c || !sec) return;
  sec.outerHTML = companionResearchGraphSectionHTML(c);
}

function rerenderActiveCompanionDetail() {
  const c = companionCache.activeDetail;
  const content = $('companion-detail-content');
  if (!c || !content) return;
  const prevGraphScroll = content.querySelector?.('.companion-graph-scroll');
  const prevTableScroll = content.querySelector?.('.companion-shard-table-wrap');
  const prevPreview = content.querySelector?.('#companion-summary-preview');
  const gLeft = prevGraphScroll?.scrollLeft || 0, gTop = prevGraphScroll?.scrollTop || 0;
  const tLeft = prevTableScroll?.scrollLeft || 0, tTop = prevTableScroll?.scrollTop || 0;
  const pTop = prevPreview?.scrollTop || 0;
  content.innerHTML = companionDetailHTML(c);
  const nextGraphScroll = content.querySelector?.('.companion-graph-scroll');
  const nextTableScroll = content.querySelector?.('.companion-shard-table-wrap');
  const nextPreview = content.querySelector?.('#companion-summary-preview');
  if (nextGraphScroll && (gLeft || gTop)) { nextGraphScroll.scrollLeft = gLeft; nextGraphScroll.scrollTop = gTop; }
  if (nextTableScroll && (tLeft || tTop)) { nextTableScroll.scrollLeft = tLeft; nextTableScroll.scrollTop = tTop; }
  if (nextPreview && pTop) nextPreview.scrollTop = pTop;
}

function renderCompanionPageChrome(c) {
  const titleEl = $('companion-page-title');
  if (titleEl) titleEl.textContent = c.title || '外部实验伴随';
  const metaEl = $('companion-page-meta');
  if (metaEl) {
    const subChip = c.subscribed
      ? `<span class="companion-sub-chip">已订阅 · ${esc(c.subscription_label || '通知')}</span>`
      : '<span class="companion-readonly-chip">未订阅推送</span>';
    const ownerBit = c.owner ? `<span>负责人：<strong>${esc(c.owner)}</strong></span>` : '';
    const pathBit = c.path
      ? `<code class="companion-root-inline" title="${esc(c.path)}">${esc(c.path)}</code><button type="button" class="btn-ghost companion-mini-btn" data-companion-copy="${esc(c.path)}" data-companion-copy-label="已复制实验目录路径">复制目录</button>`
      : '';
    metaEl.innerHTML = `${companionStatusBadge(c.overall_status)}
      <span class="companion-readonly-chip">外部伴随 · 只读</span>
      <span class="companion-mode-chip">${esc(c.mode_label || '外部目录')}</span>
      ${subChip}
      ${ownerBit}
      ${pathBit}`;
  }
  const barEl = $('companion-page-toolbar');
  if (barEl) {
    const tlHref = typeof routeHash === 'function' ? routeHash({type: 'timeline', id: c.timeline_id}) : `#work/timelines/${encodeURIComponent(c.timeline_id)}`;
    barEl.innerHTML = `<button type="button" class="btn-ghost" data-companion-sync="${esc(c.id)}">同步</button>
      <button type="button" class="btn-ghost" data-companion-subscribe="${esc(c.id)}">${c.subscribed ? '通知设置' : '订阅通知'}</button>
      ${c.subscribed ? `<button type="button" class="btn-ghost" data-companion-test="${esc(c.id)}">发战报</button>` : ''}
      <a class="button btn-ghost" href="${esc(tlHref)}" data-route-link>Timeline →</a>
      <button type="button" class="danger-quiet" data-companion-delete="${esc(c.id)}">解除伴随</button>`;
  }
}

function companionDetailHTML(c) {
  const snap = c.snapshot || {};
  const hasGraph = Boolean(snap.research_graph && Array.isArray(snap.research_graph.rounds) && snap.research_graph.rounds.length);
  const allTasks = normalizeCompanionTasks(c);
  const primaryCount = allTasks.filter(t => !t.is_nested_shard).length || allTasks.length;
  const tab = hasGraph ? (companionCache.activeTab || 'graph') : 'tasks';
  if (!hasGraph) companionCache.activeTab = 'tasks';
  const graphHref = companionRouteHash(c.id);
  const tasksHref = companionRouteHash(c.id, {tab: 'tasks'});

  const tabBodyHTML = tab === 'graph'
    ? companionResearchGraphSectionHTML(c)
    : companionTaskMatrixSectionHTML(c);

  return `<div class="companion-detail-body">
    <div class="companion-page-subbar">
      <nav class="companion-tabs" role="tablist" aria-label="视图切换">
        ${hasGraph ? `<a role="tab" aria-selected="${tab === 'graph' ? 'true' : 'false'}" class="companion-tab-btn ${tab === 'graph' ? 'is-active' : ''}" href="${esc(graphHref)}" data-route-link data-companion-tab="graph">关系图</a>` : ''}
        <a role="tab" aria-selected="${tab === 'tasks' ? 'true' : 'false'}" class="companion-tab-btn ${tab === 'tasks' ? 'is-active' : ''}" href="${esc(tasksHref)}" data-route-link data-companion-tab="tasks">任务与路径清单 <span>${primaryCount}</span></a>
      </nav>
      ${c.last_activity_at ? `<span class="small muted">最近活跃 ${esc(runDate(c.last_activity_at))}</span>` : ''}
    </div>
    ${tabBodyHTML}
  </div>`;
}

function rerenderActiveCompanionMatrix(preserveInput = false) {
  const c = companionCache.activeDetail;
  const sec = $('companion-task-matrix-section');
  if (!c || !sec) return;
  if (preserveInput) {
    const parts = companionTaskMatrixPartsHTML(c);
    const actEl = $('companion-summary-actions');
    const chipEl = $('companion-filter-chips');
    const resEl = $('companion-matrix-results');
    if (parts && actEl && chipEl && resEl) {
      actEl.innerHTML = parts.actionsHTML;
      chipEl.innerHTML = parts.chipsHTML;
      resEl.innerHTML = parts.resultsHTML;
      return;
    }
  }
  sec.outerHTML = companionTaskMatrixSectionHTML(c);
}

function companionOutletOptionsHTML(outlets, selectedValue = '') {
  const opts = [`<option value=""${!selectedValue ? ' selected' : ''}>暂不主动推送（仅静默同步到网页看板）</option>`];
  const bots = outlets?.cc_connect?.bots || [];
  for (const b of bots) {
    const val = `cc:${b.project}:::${b.platform}`;
    opts.push(`<option value="${esc(val)}"${selectedValue === val ? ' selected' : ''}>cc-connect · ${esc(b.project)} (${esc(b.platform)})</option>`);
  }
  for (const ch of (outlets?.channels || [])) {
    const val = `ch:${ch.id}`;
    opts.push(`<option value="${esc(val)}"${selectedValue === val ? ' selected' : ''}>已配置通知渠道 · ${esc(ch.label)} (${esc(ch.id)})</option>`);
  }
  opts.push(`<option value="workspace"${selectedValue === 'workspace' ? ' selected' : ''}>平台站内通知记录（适合本地预览验证）</option>`);
  return opts.join('');
}

function encodeOutletValue(notify) {
  if (!notify?.route) return '';
  if (notify.route === 'cc_connect' && notify.cc_connect) {
    return `cc:${notify.cc_connect.project}:::${notify.cc_connect.platform}`;
  }
  if (notify.route === 'workspace') return 'workspace';
  return `ch:${notify.route}`;
}

function decodeOutletValue(raw, destination = '') {
  if (!raw) return {route: '', cc_connect: null, destination: ''};
  if (raw === 'workspace') return {route: 'workspace', cc_connect: null, destination: ''};
  if (raw.startsWith('cc:')) {
    const [project, platform] = raw.slice(3).split(':::');
    return {route: 'cc_connect', cc_connect: {project, platform}, destination: destination.trim()};
  }
  if (raw.startsWith('ch:')) {
    return {route: raw.slice(3), cc_connect: null, destination: destination.trim()};
  }
  return {route: raw, cc_connect: null, destination: destination.trim()};
}

function companionDataSignature(c) {
  if (!c) return '';
  return JSON.stringify([
    c.id,
    c.title,
    c.owner,
    c.overall_status,
    c.last_activity_at,
    c.subscribed,
    c.subscription_label,
    c.headline,
    c.snapshot?.structure_fingerprint || '',
  ]);
}

function focusCompanionRound(c, focusRoundId) {
  const rawRG = c?.snapshot?.research_graph;
  if (!focusRoundId || !rawRG) return;
  const rg = resolveActiveGraphView(rawRG, companionCache.graphState);
  const targetRound = (rg?.rounds || []).find(r => r.id === focusRoundId);
  if (targetRound && (targetRound.lanes || []).length) {
    const focusLane = targetRound.lanes.find(l => l.has_issue)
      || targetRound.lanes.find(l => l.is_prepared)
      || targetRound.lanes[0];
    companionCache.graphState.selectedLaneId = focusLane.id;
  }
}

function applyCompanionRouteParams(c, route) {
  route = route || {};
  companionCache.activeTab = route.tab === 'tasks' ? 'tasks' : 'graph';
  if (companionCache.pendingTaskQuery !== undefined) {
    companionCache.uiState.query = companionCache.pendingTaskQuery;
    companionCache.uiState.filter = 'all';
    delete companionCache.pendingTaskQuery;
  } else {
    companionCache.uiState.query = route.q !== undefined ? route.q : '';
    companionCache.uiState.filter = route.f || 'all';
  }
  companionCache.graphState.track = route.track || '';
  if (route.lane) {
    companionCache.graphState.selectedLaneId = route.lane;
    companionCache.graphState.selectedExpName = '';
  } else if (route.round) {
    companionCache.graphState.selectedExpName = '';
    focusCompanionRound(c, route.round);
  } else if (companionCache.activeTab === 'graph') {
    companionCache.graphState.selectedLaneId = '';
    companionCache.graphState.selectedExpName = '';
  }
}

function applyCompanionRoute(route) {
  const c = companionCache.activeDetail;
  const content = $('companion-detail-content');
  if (!c || c.id !== route.id || !content) return false;
  applyCompanionRouteParams(c, route);
  renderCompanionPageChrome(c);
  content.innerHTML = companionDetailHTML(c);
  return true;
}

async function loadCompanionPageData(route) {
  const serial = ++companionReadSerial;
  companionPollAt = Date.now();
  const data = await api(`companions/${encodeURIComponent(route.id)}`);
  if (serial !== companionReadSerial) return null;
  return data;
}

function renderLoadedCompanionPage(route, data) {
  const pendingQ = companionCache.pendingTaskQuery;
  delete companionCache.pendingTaskQuery;
  companionCache.activeTab = route.tab === 'tasks' ? 'tasks' : 'graph';
  companionCache.uiState = {
    query: route.q !== undefined ? route.q : (pendingQ || ''),
    filter: route.f || 'all',
    selectedNames: new Set(),
    showSummaryBox: false,
  };
  companionCache.graphState = {
    expanded: false,
    issuesOnly: false,
    selectedLaneId: route.lane || '',
    selectedExpName: '',
    zoom: 'auto',
    track: route.track || '',
  };
  companionCache.activeDetail = data.companion;
  companionCache.outlets = data.outlets || companionCache.outlets;
  if (route.round) focusCompanionRound(data.companion, route.round);
  companionPollAt = Date.now();
  companionPollSignature = companionDataSignature(data.companion);
  renderCompanionPageChrome(data.companion);
  if ($('companion-detail-content')) $('companion-detail-content').innerHTML = companionDetailHTML(data.companion);
}

async function showCompanionPage(route) {
  const data = await loadCompanionPageData(route);
  if (!data) return;
  renderLoadedCompanionPage(route, data);
}

async function refreshCompanionPage(force = false) {
  if (page !== 'companion' || companionPolling || (!force && Date.now() - companionPollAt < 15000)) return;
  const id = (typeof activeRoute === 'object' && activeRoute?.type === 'companion') ? activeRoute.id : companionCache.activeDetail?.id;
  if (!id || companionCache.activeDetail?.id !== id) return;
  if (typeof document !== 'undefined' && document.activeElement?.id === 'companion-task-search') return;
  companionPolling = true;
  companionPollAt = Date.now();
  const serial = companionReadSerial;
  try {
    const data = await api(`companions/${encodeURIComponent(id)}`);
    if (serial !== companionReadSerial || page !== 'companion') return;
    if (!force && typeof document !== 'undefined' && document.activeElement?.id === 'companion-task-search') return;
    companionCache.outlets = data.outlets || companionCache.outlets;
    const sig = companionDataSignature(data.companion);
    if (force || sig !== companionPollSignature) {
      companionCache.activeDetail = data.companion;
      companionPollSignature = sig;
      renderCompanionPageChrome(data.companion);
      rerenderActiveCompanionDetail();
      if (typeof updateNavigationUI === 'function') updateNavigationUI();
    }
  } finally {
    companionPolling = false;
  }
}

async function openCompanionDetail(id, focusRoundId = '', initialTab = 'graph') {
  const route = {type: 'companion', id, ...(initialTab === 'tasks' ? {tab: 'tasks'} : {}), ...(focusRoundId ? {round: focusRoundId} : {})};
  if (typeof navigateTo === 'function') {
    await navigateTo(route);
    return;
  }
  await showCompanionPage(route);
}

async function openNewCompanionDialog() {
  const dlg = $('companion-add-dialog');
  if (!dlg) return;
  try {
    const data = await api('companions');
    companionCache.outlets = data.outlets || companionCache.outlets;
  } catch {}
  $('companion-add-path').value = '';
  $('companion-add-title').value = '';
  $('companion-add-owner').value = '';
  $('companion-add-stall').value = '30';
  $('companion-add-outlet').innerHTML = companionOutletOptionsHTML(companionCache.outlets, '');
  $('companion-add-dest').value = '';
  $('companion-add-preview').hidden = true;
  $('companion-add-preview').innerHTML = '';
  const err = $('companion-add-error');
  if (err) { err.hidden = true; err.textContent = ''; }
  dlg.showModal();
  $('companion-add-path').focus();
}

async function openSubscribeCompanionDialog(id) {
  const dlg = $('companion-sub-dialog');
  if (!dlg) return;
  const data = await api(`companions/${encodeURIComponent(id)}`);
  const c = data.companion;
  companionCache.outlets = data.outlets || companionCache.outlets;
  $('companion-sub-id').value = c.id;
  $('companion-sub-heading').textContent = `通知与伴随设置 · ${c.title}`;
  $('companion-sub-owner').value = c.owner || '';
  $('companion-sub-stall').value = String(c.stall_minutes || 30);
  $('companion-sub-outlet').innerHTML = companionOutletOptionsHTML(companionCache.outlets, encodeOutletValue(c.notify));
  $('companion-sub-dest').value = c.notify?.destination || '';
  $('companion-sub-milestone').checked = c.notify?.on_milestone !== false;
  $('companion-sub-anomaly').checked = c.notify?.on_anomaly !== false;
  $('companion-sub-stall-chk').checked = c.notify?.on_stall !== false;
  $('companion-sub-complete').checked = c.notify?.on_complete !== false;
  const err = $('companion-sub-error');
  if (err) { err.hidden = true; err.textContent = ''; }
  dlg.showModal();
}

async function refreshCompanionViews() {
  if (typeof refreshWorkOverview === 'function' && page === 'overview') {
    workOverviewSignature = '';
    await refreshWorkOverview(true);
  }
  if (typeof showWorkLibrary === 'function' && page === 'timelines') {
    await showWorkLibrary(false);
  }
}

document.addEventListener('input', event => {
  if (event.target?.id === 'companion-task-search') {
    companionCache.uiState.query = event.target.value;
    rerenderActiveCompanionMatrix(true);
    syncCompanionUrlState();
  }
});

document.addEventListener('change', event => {
  const t = event.target;
  if (!t) return;
  if (t.dataset?.companionTaskCheck) {
    const name = t.dataset.companionTaskCheck;
    if (t.checked) companionCache.uiState.selectedNames.add(name);
    else companionCache.uiState.selectedNames.delete(name);
    rerenderActiveCompanionMatrix(false);
    return;
  }
  if (t.dataset?.companionCheckAll !== undefined && companionCache.activeDetail) {
    const allTasks = normalizeCompanionTasks(companionCache.activeDetail);
    const filtered = filterCompanionTasks(allTasks, companionCache.uiState);
    for (const item of filtered) {
      if (t.checked) companionCache.uiState.selectedNames.add(item.name);
      else companionCache.uiState.selectedNames.delete(item.name);
    }
    rerenderActiveCompanionMatrix(false);
  }
});

document.addEventListener('click', event => {
  const tabLink = event.target.closest('a[data-companion-tab]');
  if (tabLink && !tabLink.hasAttribute('data-route-link')) {
    event.preventDefault();
    companionCache.activeTab = tabLink.dataset.companionTab;
    rerenderActiveCompanionDetail();
    return;
  }
  const btn = event.target.closest('button');
  if (!btn) return;
  const d = btn.dataset;

  if (d.companionTab) {
    companionCache.activeTab = d.companionTab;
    rerenderActiveCompanionDetail();
    return;
  }
  if (d.companionOpenRound) {
    const [cid, rid] = d.companionOpenRound.split(':::');
    safely(() => openCompanionDetail(cid, rid, 'graph'));
    return;
  }
  if (d.companionOpenTasks) {
    safely(() => openCompanionDetail(d.companionOpenTasks, '', 'tasks'));
    return;
  }
  if (d.companionGraphTrack) {
    companionCache.graphState.track = d.companionGraphTrack;
    companionCache.graphState.selectedLaneId = '';
    companionCache.graphState.expanded = false;
    rerenderActiveCompanionGraph();
    syncCompanionUrlState();
    return;
  }
  if (d.companionGraphLane) {
    companionCache.graphState.selectedLaneId = d.companionGraphLane;
    companionCache.graphState.selectedExpName = '';
    rerenderActiveCompanionGraph();
    syncCompanionUrlState();
    return;
  }
  if (d.companionGraphIssuesOnly !== undefined) {
    companionCache.graphState.issuesOnly = !companionCache.graphState.issuesOnly;
    companionCache.graphState.selectedLaneId = '';
    rerenderActiveCompanionGraph();
    return;
  }
  if (d.companionGraphExpand !== undefined) {
    companionCache.graphState.expanded = !companionCache.graphState.expanded;
    companionCache.graphState.selectedLaneId = '';
    rerenderActiveCompanionGraph();
    return;
  }
  if (d.companionGraphZoom) {
    if (d.companionGraphZoom === 'auto' || d.companionGraphZoom === 'reset') {
      companionCache.graphState.zoom = d.companionGraphZoom === 'auto'
        ? (companionCache.graphState.zoom === 'auto' ? 1 : 'auto')
        : 1;
    } else {
      const curEl = document.querySelector('.companion-graph-canvas');
      const curMatch = curEl?.style?.transform?.match(/scale\(([\d.]+)\)/);
      const baseZ = companionCache.graphState.zoom === 'auto'
        ? (curMatch ? Number(curMatch[1]) : 1)
        : (Number(companionCache.graphState.zoom) || 1);
      const nextZ = baseZ + Number(d.companionGraphZoom);
      companionCache.graphState.zoom = Math.max(0.65, Math.min(1.25, Math.round(nextZ * 100) / 100));
    }
    rerenderActiveCompanionGraph();
    return;
  }
  if (d.companionFilterLane !== undefined) {
    const cid = companionCache.activeDetail?.id;
    if (cid && typeof navigateTo === 'function' && page === 'companion') {
      safely(() => navigateTo({type: 'companion', id: cid, tab: 'tasks', q: d.companionFilterLane}));
    } else {
      companionCache.activeTab = 'tasks';
      companionCache.uiState.query = d.companionFilterLane;
      companionCache.uiState.filter = 'all';
      rerenderActiveCompanionDetail();
    }
    return;
  }
  if (d.companionCopyRerun !== undefined && companionCache.activeDetail) {
    const c = companionCache.activeDetail;
    let targetLane = null;
    if (d.companionCopyRerun === 'lane') {
      const rg = resolveActiveGraphView(c.snapshot?.research_graph, companionCache.graphState);
      const visRounds = resolveActiveGraphLanes(rg, companionCache.graphState);
      targetLane = findLaneWithRound(rg, visRounds, companionCache.graphState.selectedLaneId)?.lane || null;
    }
    const text = buildCompanionRerunChecklist(c, targetLane);
    safely(() => copyCompanionText(text, targetLane?.is_prepared ? '已复制启动命令' : '已复制待补跑清单'));
    return;
  }
  if (d.companionCopyPathsOnly !== undefined && companionCache.activeDetail) {
    const c = companionCache.activeDetail;
    const allTasks = normalizeCompanionTasks(c);
    const filtered = filterCompanionTasks(allTasks, companionCache.uiState);
    const activeSel = [...companionCache.uiState.selectedNames].filter(n => allTasks.some(t => t.name === n));
    const pathsTxt = buildCompanionPathsOnlyText(activeSel.length ? allTasks : filtered, activeSel.length ? companionCache.uiState.selectedNames : null, allTasks);
    safely(() => copyCompanionText(pathsTxt || '当前筛选任务暂无已落盘结果路径', pathsTxt ? '已复制纯路径列表（一行一个）' : '暂无可复制路径'));
    return;
  }
  if (d.companionCopy !== undefined) {
    safely(() => copyCompanionText(d.companionCopy, d.companionCopyLabel || '已复制路径'));
    return;
  }
  if (d.companionFilter) {
    companionCache.uiState.filter = d.companionFilter;
    rerenderActiveCompanionMatrix(false);
    syncCompanionUrlState();
    return;
  }
  if (d.companionClearCheck !== undefined) {
    companionCache.uiState.selectedNames.clear();
    rerenderActiveCompanionMatrix(false);
    return;
  }
  if (d.companionToggleSummary !== undefined) {
    companionCache.uiState.showSummaryBox = !companionCache.uiState.showSummaryBox;
    rerenderActiveCompanionMatrix(false);
    return;
  }
  if (d.companionCopySummary !== undefined && companionCache.activeDetail) {
    const c = companionCache.activeDetail;
    const allTasks = normalizeCompanionTasks(c);
    const filtered = filterCompanionTasks(allTasks, companionCache.uiState);
    const activeSel = [...companionCache.uiState.selectedNames].filter(n => allTasks.some(t => t.name === n));
    const txt = buildCompanionTasksSummaryText(c, activeSel.length ? allTasks : filtered, activeSel.length ? companionCache.uiState.selectedNames : null);
    companionCache.uiState.showSummaryBox = true;
    rerenderActiveCompanionMatrix(false);
    safely(() => copyCompanionText(txt, `已复制 ${activeSel.length || filtered.length} 项任务路径与数据量汇总`));
    return;
  }
  if (d.companionNew !== undefined || btn.id === 'companion-add-from-tasks') {
    safely(() => openNewCompanionDialog());
    return;
  }
  if (d.companionOpen) {
    safely(() => openCompanionDetail(d.companionOpen, '', 'graph'));
    return;
  }
  if (d.companionSubscribe) {
    safely(() => openSubscribeCompanionDialog(d.companionSubscribe));
    return;
  }
  if (d.companionSync) {
    const id = d.companionSync;
    btn.disabled = true;
    safely(async () => {
      try {
        const {companion} = await api(`companions/${encodeURIComponent(id)}/sync`, {});
        toast('已同步最新进度');
        if (page === 'companion' && companionCache.activeDetail?.id === id) {
          companionCache.activeDetail = companion;
          companionPollSignature = companionDataSignature(companion);
          renderCompanionPageChrome(companion);
          rerenderActiveCompanionDetail();
          if (typeof updateNavigationUI === 'function') updateNavigationUI();
        }
        await refreshCompanionViews();
      } finally {
        btn.disabled = false;
      }
    });
    return;
  }
  if (d.companionTest) {
    const id = d.companionTest;
    btn.disabled = true;
    safely(async () => {
      try {
        const {receipt, companion} = await api(`companions/${encodeURIComponent(id)}/notify-test`, {});
        toast(receipt?.status === 'sent' ? '已发送当前进度战报' : '通知发送失败，请检查渠道配置');
        if (page === 'companion' && companionCache.activeDetail?.id === id) {
          companionCache.activeDetail = companion;
          companionPollSignature = companionDataSignature(companion);
          renderCompanionPageChrome(companion);
          rerenderActiveCompanionDetail();
        }
      } finally {
        btn.disabled = false;
      }
    });
    return;
  }
  if (d.companionDelete) {
    const id = d.companionDelete;
    safely(async () => {
      await api(`companions/${encodeURIComponent(id)}/delete`, {});
      if (companionCache.activeDetail?.id === id) companionCache.activeDetail = null;
      toast('已解除伴随观察（原目录与 Timeline 均完整保留）');
      if (page === 'companion' && typeof navigateTo === 'function') {
        await navigateTo({type: 'overview'});
      } else {
        await refreshCompanionViews();
      }
    });
    return;
  }
  if (btn.id === 'companion-preview-btn') {
    const pathVal = $('companion-add-path').value.trim();
    const err = $('companion-add-error');
    const box = $('companion-add-preview');
    if (err) { err.hidden = true; err.textContent = ''; }
    btn.disabled = true;
    safely(async () => {
      try {
        const stall = Number($('companion-add-stall').value) || 30;
        const {preview} = await api('companions', {path: pathVal, stall_minutes: stall, preview_only: true});
        if (!$('companion-add-title').value.trim() && preview.inferred_title) {
          $('companion-add-title').value = preview.inferred_title;
        }
        if (!$('companion-add-owner').value.trim() && preview.inferred_owner) {
          $('companion-add-owner').value = preview.inferred_owner;
        }
        const latestNote = preview.latest_completion
          ? `<br><span class="muted">最新完成：<code>${esc(preview.latest_completion.name)}</code> (${Number(preview.latest_completion.row_count || 0).toLocaleString()} 条)</span>`
          : '';
        box.innerHTML = `<strong>已识别为：${esc(preview.mode_label)}</strong>${preview.inferred_owner ? ` · 负责人 <code>${esc(preview.inferred_owner)}</code>` : ''}${latestNote}`;
        box.hidden = false;
      } catch (e) {
        if (err) { err.textContent = e.message; err.hidden = false; }
      } finally {
        btn.disabled = false;
      }
    });
  }
});

document.addEventListener('submit', event => {
  if (event.target.id === 'companion-add-form') {
    event.preventDefault();
    const btn = event.target.querySelector('[type=submit]');
    const err = $('companion-add-error');
    if (err) { err.hidden = true; err.textContent = ''; }
    if (btn) btn.disabled = true;
    safely(async () => {
      try {
        const outlet = decodeOutletValue($('companion-add-outlet').value, $('companion-add-dest').value);
        const body = {
          path: $('companion-add-path').value.trim(),
          title: $('companion-add-title').value.trim(),
          owner: $('companion-add-owner').value.trim(),
          stall_minutes: Number($('companion-add-stall').value) || 30,
          notify: {...outlet, on_milestone: true, on_complete: true, on_anomaly: true, on_stall: true},
        };
        const {companion} = await api('companions', body);
        $('companion-add-dialog').close();
        toast(`已接入外部实验「${companion.title}」`);
        if (typeof navigateTo === 'function') {
          await navigateTo({type: 'companion', id: companion.id});
        } else {
          await refreshCompanionViews();
        }
      } catch (e) {
        if (err) { err.textContent = e.message; err.hidden = false; }
      } finally {
        if (btn) btn.disabled = false;
      }
    });
    return;
  }
  if (event.target.id === 'companion-sub-form') {
    event.preventDefault();
    const id = $('companion-sub-id').value;
    const btn = event.target.querySelector('[type=submit]');
    const err = $('companion-sub-error');
    if (err) { err.hidden = true; err.textContent = ''; }
    if (btn) btn.disabled = true;
    safely(async () => {
      try {
        const outlet = decodeOutletValue($('companion-sub-outlet').value, $('companion-sub-dest').value);
        const {companion} = await api(`companions/${encodeURIComponent(id)}/subscribe`, {
          owner: $('companion-sub-owner').value.trim(),
          stall_minutes: Number($('companion-sub-stall').value) || 30,
          notify: {
            ...outlet,
            on_milestone: $('companion-sub-milestone').checked,
            on_anomaly: $('companion-sub-anomaly').checked,
            on_stall: $('companion-sub-stall-chk').checked,
            on_complete: $('companion-sub-complete').checked,
          },
        });
        $('companion-sub-dialog').close();
        toast('已保存通知订阅与伴随配置');
        if (page === 'companion' && companionCache.activeDetail?.id === id) {
          companionCache.activeDetail = companion;
          companionPollSignature = companionDataSignature(companion);
          renderCompanionPageChrome(companion);
          rerenderActiveCompanionDetail();
        }
        await refreshCompanionViews();
      } catch (e) {
        if (err) { err.textContent = e.message; err.hidden = false; }
      } finally {
        if (btn) btn.disabled = false;
      }
    });
  }
});
