'use strict';

const GOAL_STATUS_META = {
  blocked: { label: '卡住', chipLabel: '卡住', order: 0, cls: 'is-blocked' },
  running: { label: '进行中', chipLabel: '进行中', order: 1, cls: 'is-running' },
  ready:   { label: '有成果 · 待合入', chipLabel: '有成果', order: 2, cls: 'is-ready' },
  merged:  { label: '已合入候选', chipLabel: '已合入', order: 3, cls: 'is-merged' },
  todo:    { label: '未开始', chipLabel: '未开始', order: 4, cls: 'is-todo' },
};

const GOAL_SEGMENT_ORDER = ['merged', 'ready', 'running', 'blocked', 'todo'];

const goalsTabState = {
  space: null,
  goalCount: null,
  openNeedsCount: 0,
};

const goalUiState = {
  statusFilter: 'all',
  expandedItemId: null,
  activeRootId: null,
  savedActor: '',
};

const selectedResultIdsByGoal = new Map();
let goalView = null, needBoardData = null;
let goalReadSerial = 0, needBoardSerial = 0;
let lastGoalRefresh = 0, lastNeedRefresh = 0;

let goalKeySeq = 0;
function nextGoalKey(prefix = 'goal') {
  const seq = (++goalKeySeq).toString(36);
  const base = typeof randomKey === 'function'
    ? randomKey()
    : Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
  return `${prefix}-${base}-${seq}`;
}

function formatGoalTime(ts) {
  if (!ts) return '';
  if (typeof runDate === 'function') return runDate(ts);
  return String(ts);
}

function goalLink(route, label, cls = '') {
  const href = typeof routeHash === 'function' ? routeHash(route) : '#' + route.type;
  return `<a${cls ? ` class="${esc(cls)}"` : ''} href="${esc(href)}" data-route-link>${esc(label)}</a>`;
}

let goalsOutletsCache = null;

function collectGoalUnifiedOutlets(payload) {
  if (typeof unifiedNotificationOutlets === 'function' && payload) {
    return unifiedNotificationOutlets(payload);
  }
  const list = [];
  const seen = new Set();
  const isBlankCc = c => Boolean(
    (c?.cc_connect || c?.kind === 'cc_connect' || c?.adapter_kind === 'cc_connect')
    && !String(c?.destination ?? '').trim()
  );
  const push = item => {
    if (!item?.id || seen.has(item.id) || isBlankCc(item)) return;
    seen.add(item.id);
    list.push({
      id: String(item.id),
      label: String(item.label || item.id),
      is_group: Boolean(item.is_group || item.chat_type === 'group'),
      kind: item.kind || (String(item.id).startsWith('conversation:') ? 'conversation' : 'channel'),
    });
  };
  if (Array.isArray(payload?.outlets)) {
    for (const o of payload.outlets) push(o);
    return list;
  }
  const ch = payload?.channel_configs && typeof payload.channel_configs === 'object'
    ? payload.channel_configs
    : payload?.channels;
  if (Array.isArray(ch)) {
    for (const c of ch) {
      if (!isBlankCc(c)) push(c);
    }
  } else if (ch && typeof ch === 'object') {
    for (const [id, c] of Object.entries(ch)) {
      if (!isBlankCc(c)) push({ id, label: c?.label || id, is_group: Boolean(c?.is_group) });
    }
  }
  return list;
}

function goalChannelLabel(routeId) {
  if (!routeId || routeId === 'workspace') return '仅在平台提醒';
  if (goalsOutletsCache) {
    const hit = collectGoalUnifiedOutlets(goalsOutletsCache).find(o => o.id === routeId);
    if (hit) return hit.label;
  }
  if (typeof outletLabel === 'function') return outletLabel(routeId);
  return routeId;
}

function getSavedActor(view = goalView, item = null) {
  const itemOwner = item?.members?.[0]?.name;
  if (itemOwner) return itemOwner;
  try {
    if (typeof localStorage !== 'undefined') {
      const stored = localStorage.getItem('goal-author');
      if (stored) return stored;
    }
  } catch {}
  if (goalUiState.savedActor) return goalUiState.savedActor;
  const rootOwner = view?.goal?.members?.[0]?.name || view?.ancestors?.[0]?.members?.[0]?.name;
  return rootOwner || '';
}

function saveActorName(name) {
  const trimmed = String(name || '').trim();
  if (!trimmed) return '';
  goalUiState.savedActor = trimmed;
  try {
    if (typeof localStorage !== 'undefined') localStorage.setItem('goal-author', trimmed);
  } catch {}
  return trimmed;
}

function isNeedOpen(n) {
  return Boolean(n && n.status !== 'resolved' && n.status !== 'withdrawn');
}

function isNeedBlocking(n) {
  return Boolean(isNeedOpen(n) && n.status !== 'reported' && !n.report);
}

function needStatus(n) {
  if (!n) return '公开求助';
  if (n.status === 'resolved') return '已解决';
  if (n.status === 'withdrawn') return '已撤回';
  if (n.status === 'reported' || n.report) return '上游已回报';
  if (n.producer_stopped) return '上游已结束 · 未产出';
  if (n.target) return '等待上游产物';
  return '公开求助';
}

function artifactHTML(value) {
  if (!value) return '';
  const text = String(value).trim();
  if (!text) return '';
  if (text.startsWith('#')) {
    return `<a class="goal-artifact-link" href="${esc(text)}" data-route-link>${esc(text)}</a>`;
  }
  try {
    const url = new URL(text);
    if (['http:', 'https:'].includes(url.protocol)) {
      return `<a class="goal-artifact-link" href="${esc(url.href)}" target="_blank" rel="noopener noreferrer">${esc(text)}</a>`;
    }
  } catch {}
  return `<code class="goal-artifact-code">${esc(text)}</code>`;
}

function needReportHTML(need) {
  const report = need?.report;
  if (!report) return '';
  const statusMap = { completed: '已完成', skipped: '已跳过' };
  const conclusion = Object.hasOwn(statusMap, report.status) ? statusMap[report.status] : report.status;
  const locations = Array.isArray(report.locations) ? report.locations : null;
  return `<div class="goal-need-report">
    ${conclusion ? `<span class="goal-report-tag">上游回报：${esc(conclusion)}</span>` : ''}
    ${report.summary ? `<span>${esc(report.summary)}</span>` : ''}
    ${locations?.length ? `<span class="goal-report-locs">${locations.map(artifactHTML).join(' ')}</span>` : ''}
  </div>`;
}

function updateGoalsTabState(payload = {}) {
  if (!payload || typeof payload !== 'object') return;
  if (payload.space === 'local' || payload.space === 'team') {
    goalsTabState.space = payload.space;
  }
  if (typeof payload.goal_count === 'number') {
    goalsTabState.goalCount = payload.goal_count;
  } else if (Array.isArray(payload.goals)) {
    const roots = payload.goals.filter(g => !g.parent_goal_id);
    goalsTabState.goalCount = roots.length || payload.goals.length;
  }
  if (Array.isArray(payload.goals) && payload.goals.some(g => g.counts)) {
    goalsTabState.openNeedsCount = payload.goals
      .filter(g => !g.parent_goal_id)
      .reduce((sum, g) => sum + Number(g.counts?.blocked || 0), 0);
  } else if (payload.goal?.counts && !payload.goal.parent_goal_id) {
    goalsTabState.openNeedsCount = Number(payload.goal.counts.blocked || 0);
  } else if (Array.isArray(payload.goal_needs)) {
    goalsTabState.openNeedsCount = payload.goal_needs.filter(isNeedBlocking).length;
  }
  syncGoalsWorkTab();
}

function currentEffectiveSpace() {
  if (goalsTabState.space) return goalsTabState.space;
  const label = typeof $ === 'function' ? $('space-current')?.textContent : '';
  if (label === '团队平台') return 'team';
  if (label === '本地平台') return 'local';
  return null;
}

function syncGoalsWorkTab() {
  const tab = typeof $ === 'function' ? $('work-tab-goals') : null;
  if (!tab) return;
  const currentPage = typeof page === 'string' ? page : '';
  const routeType = typeof activeRoute === 'object' && activeRoute ? activeRoute.type : '';
  const inGoalsRoute = currentPage === 'goals' || currentPage === 'needs' || routeType === 'goals' || routeType === 'needs';
  const space = currentEffectiveSpace();
  const goalCount = goalsTabState.goalCount ?? 0;
  tab.hidden = space === 'local' && goalCount === 0 && !inGoalsRoute;
  const badgeCount = goalsTabState.openNeedsCount || 0;
  const html = badgeCount > 0
    ? `目标 <span class="goals-tab-badge" aria-label="${badgeCount} 项未解决卡点">${badgeCount}</span>`
    : '目标';
  if (tab.innerHTML !== html) tab.innerHTML = html;
}

async function initGoalsTabState() {
  if (typeof api !== 'function') return;
  const [spaceRes, wbRes] = await Promise.all([
    api('spaces').catch(() => null),
    api('workbench').catch(() => null),
  ]);
  if (spaceRes?.space) goalsTabState.space = spaceRes.space;
  if (wbRes) updateGoalsTabState(wbRes);
  else syncGoalsWorkTab();
}

function normalizeGoalCounts(counts, fallbackTotal = 0) {
  const c = counts || {};
  const blocked = Number(c.blocked || 0);
  const running = Number(c.running || 0);
  const ready = Number(c.ready || 0);
  const merged = Number(c.merged || 0);
  const todo = Number(c.todo || 0);
  const sum = blocked + running + ready + merged + todo;
  const total = c.total != null ? Number(c.total) : (sum || Number(fallbackTotal || 0));
  return { blocked, running, ready, merged, todo, total };
}

function goalStatusPillHTML(status, customLabel = '') {
  const meta = GOAL_STATUS_META[status] || GOAL_STATUS_META.todo;
  return `<span class="goal-status-pill ${meta.cls}"><span class="goal-dot"></span>${esc(customLabel || meta.label)}</span>`;
}

function goalProgressBarHTML(counts) {
  const c = normalizeGoalCounts(counts);
  if (!c.total) {
    return `<div class="goal-progress-track" role="progressbar" aria-label="暂无分项状态"></div>`;
  }
  const segs = GOAL_SEGMENT_ORDER
    .filter(k => c[k] > 0)
    .map(k => {
      const pct = ((c[k] / c.total) * 100).toFixed(2);
      const meta = GOAL_STATUS_META[k];
      return `<div class="goal-progress-seg ${meta.cls}" style="width:${pct}%" title="${esc(meta.chipLabel)}: ${c[k]}"></div>`;
    })
    .join('');
  return `<div class="goal-progress-track" role="progressbar" aria-label="分项状态进度">${segs}</div>`;
}

function rootGoalIdOf(view) {
  if (!view?.goal) return '';
  return view.goal.root_id || view.ancestors?.[0]?.id || view.goal.id;
}

function buildGoalTitleMap(view) {
  const map = new Map();
  if (!view) return map;
  for (const g of [...(view.ancestors || []), ...(view.tree_goals || []), ...(view.goals || []), view.goal].filter(Boolean)) {
    if (g.id && g.title) map.set(g.id, g.title);
  }
  return map;
}

function isCandidateResult(r, rootId) {
  return Boolean(r && r.kind === 'result' && r.goal_id === rootId && Array.isArray(r.source_result_ids) && r.source_result_ids.length > 0);
}

function parseCandidateVersionNum(title) {
  const text = String(title || '');
  let maxInTitle = 0;
  for (const m of text.matchAll(/(?:^|[^a-zA-Z0-9])v(\d+)(?!\.\d)/gi)) {
    const n = Number(m[1]);
    if (Number.isFinite(n) && n > maxInTitle) maxInTitle = n;
  }
  return maxInTitle;
}

function extractGoalResults(view) {
  const rootId = rootGoalIdOf(view);
  const all = Array.isArray(view?.results) ? view.results : [];
  let maxVersionNum = 0;
  const chronCandidates = all
    .map((r, idx) => ({ r, idx }))
    .filter(({ r }) => isCandidateResult(r, rootId))
    .sort((a, b) => ((a.r.at || 0) - (b.r.at || 0)) || (a.idx - b.idx))
    .map(({ r }, i) => {
      const parsed = parseCandidateVersionNum(r.title);
      const versionNum = parsed > 0 ? parsed : (maxVersionNum + 1 || i + 1);
      if (versionNum > maxVersionNum) maxVersionNum = versionNum;
      const versionTag = `候选 v${versionNum}`;
      const displayVersion = r.title && /(?:^|[^a-zA-Z0-9])v\d+(?!\.\d)/i.test(r.title)
        ? r.title
        : (r.title ? `${versionTag} · ${r.title}` : versionTag);
      return { ...r, versionNum, versionTag, displayVersion };
    });
  const nextVersionNum = maxVersionNum + 1;
  const candidates = [...chronCandidates].reverse();
  const selectableResults = all.filter(r => r.kind === 'result' && !isCandidateResult(r, rootId));
  const resultById = new Map(all.map(r => [r.id, r]));
  return { rootId, candidates, latestCand: candidates[0] || null, nextVersionNum, selectableResults, resultById };
}

function itemDerivedStatus(item, view, extracted = null) {
  if (item?.derived_status && Object.hasOwn(GOAL_STATUS_META, item.derived_status)) {
    return item.derived_status;
  }
  const blockingNeeds = (view?.needs || []).filter(n => n.goal_id === item.id && isNeedBlocking(n));
  if (blockingNeeds.length > 0) return 'blocked';
  const { latestCand } = extracted || extractGoalResults(view);
  const mergedSet = new Set(latestCand?.source_result_ids || []);
  const ownResults = (view?.results || []).filter(r => r.goal_id === item.id && r.kind === 'result' && !isCandidateResult(r, rootGoalIdOf(view)));
  if (ownResults.some(r => mergedSet.has(r.id))) return 'merged';
  if (ownResults.length > 0) return 'ready';
  const timelines = item.timelines || [];
  const running = timelines.some(t => ['running', 'executing', 'waiting', 'decision', 'approval', 'retrying'].includes(t.activity?.run_status));
  if (running) return 'running';
  return 'todo';
}

function computeDetailCounts(view, extracted = null) {
  const items = view?.goals || [];
  const counts = { blocked: 0, running: 0, ready: 0, merged: 0, todo: 0, total: items.length };
  for (const it of items) {
    const st = itemDerivedStatus(it, view, extracted);
    counts[st] = (counts[st] || 0) + 1;
  }
  return counts;
}

function ensureSelectedResults(rootId, selectableResults, latestCand) {
  const validIds = new Set(selectableResults.map(r => r.id));
  if (!selectedResultIdsByGoal.has(rootId)) {
    const initial = latestCand
      ? (latestCand.source_result_ids || []).filter(id => validIds.has(id))
      : selectableResults.map(r => r.id);
    selectedResultIdsByGoal.set(rootId, new Set(initial));
  } else {
    const cur = selectedResultIdsByGoal.get(rootId);
    for (const id of [...cur]) {
      if (!validIds.has(id)) cur.delete(id);
    }
  }
  return selectedResultIdsByGoal.get(rootId);
}

function computeCandidateDiff(selectedIds, baseIds, resultById, titleMap) {
  const curSet = new Set(selectedIds || []);
  const prevSet = new Set(baseIds || []);
  const describe = id => {
    const r = resultById.get(id);
    if (!r) return { id, itemTitle: '', title: id, label: id };
    const itemTitle = titleMap.get(r.goal_id) || '';
    const label = itemTitle ? `${itemTitle} · ${r.title}` : r.title;
    return { id, itemTitle, title: r.title, label };
  };
  const added = [...curSet].filter(id => !prevSet.has(id)).map(describe);
  const removed = [...prevSet].filter(id => !curSet.has(id)).map(describe);
  return { added, removed };
}

function summarizeItemLatest(item, view) {
  const entries = (view?.results || [])
    .filter(r => r.goal_id === item.id && !isCandidateResult(r, rootGoalIdOf(view)))
    .sort((a, b) => (b.at || 0) - (a.at || 0));
  const latestPost = entries[0] || null;

  const timelines = item.timelines || [];
  let latestTlProg = null;
  for (const t of timelines) {
    const p = t.activity?.progress;
    if (p && (!latestTlProg || (p.at || 0) > (latestTlProg.at || 0))) {
      latestTlProg = { text: p.text, at: p.at, timeline: t };
    }
  }

  let latestText = '';
  let latestAt = 0;
  if (latestPost && (!latestTlProg || (latestPost.at || 0) >= (latestTlProg.at || 0))) {
    latestText = latestPost.kind === 'result'
      ? `已交成果：${latestPost.title}${latestPost.summary ? ' — ' + latestPost.summary : ''}`
      : (latestPost.summary || latestPost.title || '');
    latestAt = latestPost.at || 0;
  } else if (latestTlProg) {
    latestText = latestTlProg.text || '';
    latestAt = latestTlProg.at || 0;
  }
  if (!latestText) latestText = item.objective || '尚未提交进展记录';

  let runSummary = '尚未关联任务';
  if (timelines.length > 0) {
    const primary = timelines.find(t => t.active_run_id) || timelines[0];
    const st = primary.activity?.run_status;
    const stLabel = st ? ((typeof labels === 'object' && labels[st]) || st) : '';
    const extra = timelines.length > 1 ? ` 等 ${timelines.length} 条任务` : '';
    runSummary = `${primary.title || primary.id}${extra}${stLabel ? ' · ' + stLabel : ''}`;
  }
  return { latestText, latestAt, runSummary };
}

function renderGoalsListHTML(data) {
  const allGoals = Array.isArray(data?.goals) ? data.goals : [];
  const roots = allGoals.filter(g => !g.parent_goal_id);
  const openGlobalNeeds = Array.isArray(data?.needs) ? data.needs.filter(isNeedOpen).length : goalsTabState.openNeedsCount;

  const cards = roots.map(g => {
    const childCount = g.child_count != null ? Number(g.child_count) : allGoals.filter(c => c.parent_goal_id === g.id).length;
    const c = normalizeGoalCounts(g.counts, childCount);
    const related = allGoals.filter(x => x.id === g.id || x.root_id === g.id || x.parent_goal_id === g.id);
    const members = [...new Set(related.flatMap(x => (x.members || []).map(m => m?.name || m)).filter(Boolean))];
    const href = typeof routeHash === 'function' ? routeHash({ type: 'goals', id: g.id }) : `#work/goals/${encodeURIComponent(g.id)}`;
    return `<article class="goal-card" data-goal-card="${esc(g.id)}">
      <a class="goal-card-link" href="${esc(href)}" data-route-link>
        <div class="goal-card-top">
          <div class="goal-card-heading">
            <div class="goal-card-title-row">
              <h3>${esc(g.title)}</h3>
              ${c.blocked > 0 ? `<span class="goal-status-pill is-blocked"><span class="goal-dot"></span>卡住 ${c.blocked}</span>` : ''}
            </div>
            <p class="goal-card-objective">${esc(g.objective || '尚未填写目标摘要')}</p>
          </div>
          <span class="goal-card-open">打开看板 →</span>
        </div>
        ${goalProgressBarHTML(c)}
        <div class="goal-card-meta">
          <div class="goal-card-stats">
            <span>共 <b>${childCount}</b> 个分项</span>
            <span>已合入 <b>${c.merged}</b></span>
            <span>有成果 <b>${c.ready}</b></span>
            <span>进行中 <b>${c.running}</b></span>
          </div>
          <span class="goal-card-members">${members.length ? '参与：' + esc(members.join('、')) : '尚未添加成员署名'}</span>
        </div>
      </a>
    </article>`;
  }).join('');

  return `<div class="page-heading goal-page-heading">
    <div>
      <h2>协作目标</h2>
      <p class="muted">将多人或多条 Loop Run 置于同一目标与约束下推进，自动汇总分项状态、卡点与合版候选。</p>
    </div>
    <div class="toolbar">
      ${roots.length ? `<a class="button btn-ghost" href="${esc(typeof routeHash === 'function' ? routeHash({ type: 'needs' }) : '#work/goals/needs')}" data-route-link>需求看板${openGlobalNeeds ? ` (${openGlobalNeeds})` : ''}</a>` : ''}
      <button type="button" class="primary" data-goal-modal="new-goal">+ 新建目标</button>
    </div>
  </div>
  ${roots.length
    ? `<div class="goal-list-grid">${cards}</div>`
    : `<div class="work-empty"><span aria-hidden="true">◎</span><h3>还没有协作目标</h3><p>为多人合版或跨任务专题新建一个协作目标，集中追踪各分项进展、卡点求助与候选版本组装。</p><div style="margin-top:16px"><button type="button" class="primary" data-goal-modal="new-goal">+ 新建目标</button></div></div>`}`;
}

function formatNeedTargetLabel(need, view, titleMap) {
  const ref = need?.target;
  if (!ref) return '';
  let ownerTitle = '';
  for (const it of view?.goals || []) {
    if ((it.timelines || []).some(t => t.id === ref.timeline_id) || (it.timeline_ids || []).includes(ref.timeline_id)) {
      ownerTitle = it.title;
      break;
    }
  }
  if (!ownerTitle && need.goal_id && titleMap?.get(need.goal_id)) {
    ownerTitle = '';
  }
  const tlTitle = [...(view?.timelines || []), ...(view?.goals || []).flatMap(g => g.timelines || [])]
    .find(t => t.id === ref.timeline_id)?.title || ref.timeline_id;
  return [ownerTitle || tlTitle, ref.id].filter(Boolean).join(' · ');
}

function renderNeedCardHTML(need, view, titleMap, showItemOrigin = false) {
  const open = isNeedOpen(need);
  const isReported = open && (need.status === 'reported' || Boolean(need.report));
  const pillCls = !open ? 'is-todo' : (isReported ? 'is-merged' : 'is-blocked');
  const targetLabel = formatNeedTargetLabel(need, view, titleMap);
  const failedNotices = (view?.notices || []).filter(
    nt => nt.need_id === need.id && ['failed', 'unknown'].includes(nt.status) && (nt.revision == null || need.revision == null || nt.revision === need.revision)
  );
  const rootId = rootGoalIdOf(view) || need.goal_id;
  const itemTitle = need.goal_title || titleMap?.get(need.goal_id) || need.goal_id;

  return `<div class="goal-need-box ${isReported ? 'is-reported' : ''}" id="${esc(need.id)}" tabindex="-1">
    <div class="goal-need-main">
      <div class="goal-need-head">
        <span class="goal-status-pill ${pillCls}"><span class="goal-dot"></span>${esc(needStatus(need))}</span>
        <strong class="goal-need-text">${esc(need.text)}</strong>
      </div>
      <div class="goal-need-meta">
        ${showItemOrigin && itemTitle ? `<span>所属分项：${goalLink({ type: 'goals', id: rootId, need: need.id }, itemTitle, 'goal-inline-link')}</span> · ` : ''}
        <span>发起人：${esc(need.requester || '未署名')}</span>
        ${need.target ? ` · <span>等待产物：${goalLink({ type: 'timeline', id: need.target.timeline_id }, targetLabel, 'goal-inline-link')}</span>` : ''}
        ${need.consumer_timeline_id ? ` · ${goalLink({ type: 'timeline', id: need.consumer_timeline_id }, '下游 Timeline', 'goal-inline-link')}` : ''}
        ${need.updated_at ? ` · <time>${esc(formatGoalTime(need.updated_at))}</time>` : ''}
      </div>
      ${needReportHTML(need)}
    </div>
    <div class="goal-need-actions">
      ${failedNotices.map(nt => `<button type="button" class="text-button danger-quiet" data-retry-notice="${esc(nt.id)}" title="${esc(nt.error || '发送失败')}">重试通知</button>`).join('')}
      ${isNeedOpen(need) ? `<button type="button" class="goal-resolve-btn" data-resolve-need="${esc(need.id)}">标为已解决 ✓</button>` : `<span class="muted small">已解决</span>`}
    </div>
  </div>`;
}

function renderItemResultsHTML(ownResults, latestCand) {
  if (!ownResults.length) return '';
  const mergedSet = new Set(latestCand?.source_result_ids || []);
  return `<div class="goal-drawer-results">
    <div class="goal-drawer-section-label">已提交成果 (${ownResults.length})</div>
    ${ownResults.map(r => {
      const srcTimeline = r.timeline_id || r.record?.timeline_id;
      const inCand = mergedSet.has(r.id);
      return `<div class="goal-result-box" id="${esc(r.id)}">
        <div class="goal-result-main">
          <div class="goal-result-title-line">
            <strong>${esc(r.title)}</strong>
            ${inCand ? `<span class="goal-status-pill is-merged">已在 ${esc(latestCand.versionTag)}</span>` : ''}
            <span class="goal-result-meta">${esc(r.author)} · ${esc(formatGoalTime(r.at))}</span>
          </div>
          ${r.summary ? `<p class="goal-result-summary">${esc(r.summary)}</p>` : ''}
          <div class="goal-result-refs">
            ${artifactHTML(r.artifact)}
            ${r.record ? `<code class="goal-artifact-code">${esc(r.record.id)}</code>` : ''}
            ${srcTimeline ? goalLink({ type: 'timeline', id: srcTimeline }, '查看 Timeline ↗', 'goal-inline-link') : ''}
          </div>
        </div>
      </div>`;
    }).join('')}
  </div>`;
}

function renderGoalHeaderCardHTML(view, subView = 'panorama', extracted = null) {
  const goal = view.goal;
  const isChild = Boolean(goal.parent_goal_id || view.ancestors?.length);
  const rootGoal = isChild ? (view.ancestors?.[0] || { id: goal.parent_goal_id, title: '上级目标' }) : goal;
  const ext = extracted || extractGoalResults(view);
  const counts = computeDetailCounts(view, ext);
  const openNeeds = (view.needs || []).filter(isNeedOpen);
  const allConstraints = [...(view.ancestors || []), goal].filter(g => g?.constraints);

  const filterChips = !isChild && subView === 'panorama' && (view.goals || []).length > 0
    ? `<div class="goal-filter-chips" role="group" aria-label="按分项状态筛选">
        ${[
          ['all', `全部 ${counts.total}`],
          ['blocked', `卡住 ${counts.blocked}`],
          ['running', `进行中 ${counts.running}`],
          ['ready', `有成果 ${counts.ready}`],
          ['merged', `已合入 ${counts.merged}`],
        ].map(([key, label]) => `<button type="button" data-goal-filter="${key}" class="goal-filter-chip ${goalUiState.statusFilter === key ? 'active' : ''}">${esc(label)}</button>`).join('')}
      </div>`
    : '';

  return `<section class="goal-header-card">
    <div class="goal-header-top">
      <div class="goal-header-body">
        <div class="goal-header-crumbs">
          ${goalLink({ type: 'goals' }, '← 全部目标', 'goal-back-link')}
          ${isChild
            ? `<span>/</span>${goalLink({ type: 'goals', id: rootGoal.id }, '返回根目标：' + rootGoal.title, 'goal-root-back')}`
            : `<span>·</span><span class="goal-outlet-note">通知渠道：${esc(goalChannelLabel(goal.group_route))}</span>`}
        </div>
        <div class="goal-header-title-row">
          <h2>${esc(goal.title)}</h2>
          ${isChild ? goalStatusPillHTML(itemDerivedStatus(goal, view, ext)) : ''}
        </div>
        ${goal.objective ? `<p class="goal-header-objective">${esc(goal.objective)}</p>` : ''}
        ${allConstraints.length ? `<details class="goal-constraints-fold">
          <summary>适用限制与准入标准</summary>
          <div class="goal-constraints-body">
            ${allConstraints.map(g => `<p>${allConstraints.length > 1 ? `<b>${esc(g.title)}</b> · ` : ''}${esc(g.constraints)}</p>`).join('')}
          </div>
        </details>` : ''}
      </div>
      <div class="toolbar goal-header-actions">
        ${isChild
          ? `<button type="button" data-item-action="edit" data-item-id="${esc(goal.id)}">编辑分项</button>`
          : `<button type="button" data-goal-modal="edit-goal">编辑目标</button><button type="button" class="primary" data-goal-modal="add-item">+ 添加分项</button>`}
      </div>
    </div>
    ${!isChild && counts.total > 0 ? goalProgressBarHTML(counts) : ''}
    <div class="goal-header-subbar">
      <nav class="goal-subtabs" aria-label="目标视图切换">
        <a href="${esc(routeHash({ type: 'goals', id: goal.id }))}" data-route-link class="goal-subtab ${subView === 'panorama' ? 'active' : ''}" ${subView === 'panorama' ? 'aria-current="page"' : ''}>${isChild ? '分项详情' : `分项全景 (${counts.total})`}</a>
        <a href="${esc(routeHash({ type: 'needs', id: goal.id }))}" data-route-link class="goal-subtab ${subView === 'needs' ? 'active' : ''}" ${subView === 'needs' ? 'aria-current="page"' : ''}>需求看板 (${openNeeds.length})</a>
      </nav>
      ${filterChips}
    </div>
  </section>`;
}

function renderPanoramaRowsHTML(view, extracted, titleMap) {
  const items = view.goals || [];
  const enriched = items.map((item, index) => ({
    item,
    index,
    status: itemDerivedStatus(item, view, extracted),
  }));

  const filtered = enriched
    .filter(x => goalUiState.statusFilter === 'all' || x.status === goalUiState.statusFilter)
    .sort((a, b) => (GOAL_STATUS_META[a.status].order - GOAL_STATUS_META[b.status].order) || (a.index - b.index));

  if (!filtered.length) {
    return `<div class="goal-empty-filter">当前筛选条件下没有分项。</div>`;
  }

  return filtered.map(({ item, status }) => {
    const expanded = goalUiState.expandedItemId === item.id;
    const owner = (item.members || []).map(m => m?.name || m).filter(Boolean).join('、') || '未指派负责人';
    const { latestText, latestAt, runSummary } = summarizeItemLatest(item, view);
    const openItemNeeds = (view.needs || []).filter(n => n.goal_id === item.id && isNeedOpen(n));
    const ownResults = [...(view.results || [])]
      .filter(r => r.goal_id === item.id && r.kind === 'result' && !isCandidateResult(r, extracted.rootId))
      .sort((a, b) => (b.at || 0) - (a.at || 0));
    const timelines = item.timelines || [];

    return `<div class="goal-item-wrap ${status === 'blocked' ? 'is-blocked-row' : ''} ${expanded ? 'is-expanded' : ''}" data-goal-item-row="${esc(item.id)}">
      <div class="goal-item-row" data-toggle-goal-item="${esc(item.id)}" role="button" tabindex="0" aria-expanded="${expanded}">
        <div class="goal-col-name">
          <span class="goal-expand-caret" aria-hidden="true">${expanded ? '▾' : '▸'}</span>
          <div class="goal-item-title-box">
            <strong class="goal-item-title">${esc(item.title)}</strong>
            <small class="goal-item-owner">${esc(owner)}</small>
          </div>
        </div>
        <div class="goal-col-status">
          ${goalStatusPillHTML(status)}
        </div>
        <div class="goal-col-latest">
          <div class="goal-latest-text">${esc(latestText)}</div>
          <small class="goal-latest-sub">${esc(runSummary)}${latestAt ? ' · ' + esc(formatGoalTime(latestAt)) : ''}</small>
        </div>
        <div class="goal-col-counts">
          ${openItemNeeds.length ? `<span class="goal-count-chip is-blocked">卡点 ${openItemNeeds.length}</span>` : ''}
          ${ownResults.length ? `<span class="goal-count-chip is-ready">成果 ${ownResults.length}</span>` : (!openItemNeeds.length ? `<span class="muted small">暂无成果</span>` : '')}
        </div>
      </div>
      ${expanded ? `<div class="goal-item-drawer">
        <div class="goal-drawer-toolbar">
          <div class="goal-drawer-links">
            <span class="muted">关联 Timeline：</span>
            ${timelines.length
              ? timelines.map(t => `<span class="goal-tl-pill">${goalLink({ type: 'timeline', id: t.id }, t.title || t.objective || t.id, 'goal-inline-link')}${t.activity?.run_id && t.activity?.run_status ? ' ' + `<a href="${esc(routeHash({ type: 'run', id: t.activity.run_id }))}" data-route-link>${typeof badge === 'function' ? badge(t.activity.run_status) : esc(t.activity.run_status)}</a>` : ''}</span>`).join(' ')
              : `<span class="muted">暂未关联</span>`}
            <button type="button" class="text-button" data-item-action="edit" data-item-id="${esc(item.id)}">编辑分项</button>
          </div>
          <div class="goal-drawer-actions">
            <button type="button" data-item-action="progress" data-item-id="${esc(item.id)}">更新进展</button>
            <button type="button" class="goal-btn-accent" data-item-action="result" data-item-id="${esc(item.id)}">提交成果</button>
            <button type="button" class="danger-quiet" data-item-action="need" data-item-id="${esc(item.id)}">卡住了 / 求助</button>
          </div>
        </div>
        ${item.constraints ? `<p class="goal-item-constraints">专项限制：${esc(item.constraints)}</p>` : ''}
        ${openItemNeeds.length ? `<div class="goal-drawer-needs">${openItemNeeds.map(n => renderNeedCardHTML(n, view, titleMap, false)).join('')}</div>` : ''}
        ${renderItemResultsHTML(ownResults, extracted.latestCand)}
      </div>` : ''}
    </div>`;
  }).join('');
}

function renderDirectGoalBodyHTML(view, extracted, titleMap) {
  const goal = view.goal;
  const timelines = view.timelines || [];
  const openOwnNeeds = (view.needs || []).filter(n => n.goal_id === goal.id && isNeedOpen(n));
  const ownResults = [...(view.results || [])]
    .filter(r => r.goal_id === goal.id && r.kind === 'result' && !isCandidateResult(r, extracted.rootId))
    .sort((a, b) => (b.at || 0) - (a.at || 0));
  const ownProgress = [...(view.results || [])]
    .filter(r => r.goal_id === goal.id && r.kind !== 'result')
    .sort((a, b) => (b.at || 0) - (a.at || 0))
    .slice(0, 5);
  const owner = (goal.members || []).map(m => m?.name || m).filter(Boolean).join('、');

  return `<section class="goal-panorama-card goal-direct-card">
    <div class="goal-drawer-toolbar">
      <div class="goal-drawer-links">
        ${owner ? `<span>负责人：<b>${esc(owner)}</b></span> · ` : ''}
        <span class="muted">关联 Timeline：</span>
        ${timelines.length
          ? timelines.map(t => `<span class="goal-tl-pill">${goalLink({ type: 'timeline', id: t.id }, t.title || t.objective || t.id, 'goal-inline-link')}${t.activity?.run_id && t.activity?.run_status ? ' ' + `<a href="${esc(routeHash({ type: 'run', id: t.activity.run_id }))}" data-route-link>${typeof badge === 'function' ? badge(t.activity.run_status) : esc(t.activity.run_status)}</a>` : ''}</span>`).join(' ')
          : `<span class="muted">暂未关联 Timeline</span>`}
      </div>
      <div class="goal-drawer-actions">
        <button type="button" data-item-action="progress" data-item-id="${esc(goal.id)}">更新进展</button>
        <button type="button" class="goal-btn-accent" data-item-action="result" data-item-id="${esc(goal.id)}">提交成果</button>
        <button type="button" class="danger-quiet" data-item-action="need" data-item-id="${esc(goal.id)}">卡住了 / 求助</button>
      </div>
    </div>
    ${!goal.parent_goal_id && !timelines.length && !openOwnNeeds.length && !ownResults.length && !ownProgress.length
      ? `<p class="muted small" style="margin:8px 0 0">尚未拆分子分项。可点击右上角「+ 添加分项」将目标拆解给多人或多条 Loop 并行推进，或直接在此提交进展与成果。</p>`
      : ''}
    ${openOwnNeeds.length ? `<div class="goal-drawer-needs">${openOwnNeeds.map(n => renderNeedCardHTML(n, view, titleMap, false)).join('')}</div>` : ''}
    ${renderItemResultsHTML(ownResults, extracted.latestCand)}
    ${ownProgress.length ? `<div class="goal-drawer-results">
      <div class="goal-drawer-section-label">近期进展</div>
      ${ownProgress.map(p => `<div class="goal-result-box"><div class="goal-result-title-line"><strong>${esc(p.summary || p.title)}</strong><span class="goal-result-meta">${esc(p.author)} · ${esc(formatGoalTime(p.at))}</span></div></div>`).join('')}
    </div>` : ''}
  </section>`;
}

function renderCandidateSideHTML(view, extracted, titleMap) {
  const { rootId, candidates, latestCand, selectableResults, resultById } = extracted;
  if (!selectableResults.length && !candidates.length) return '';

  const selectedSet = ensureSelectedResults(rootId, selectableResults, latestCand);
  const prevIds = latestCand ? (latestCand.source_result_ids || []) : [];
  const prevSet = new Set(prevIds);
  const liveDiff = latestCand
    ? computeCandidateDiff(selectedSet, prevIds, resultById, titleMap)
    : { added: [], removed: [] };
  const nextVersionNum = extracted.nextVersionNum;
  const defaultActor = getSavedActor(view);

  return `<aside class="goal-candidate-side" aria-label="合版候选组装与版本血缘">
    <section class="goal-candidate-panel">
      <div class="goal-candidate-head">
        <h3>合版候选组装</h3>
        <span class="muted small">已选 <b>${selectedSet.size}</b> / ${selectableResults.length} 项</span>
      </div>
      <p class="muted small">勾选各分项合格成果组装候选输入，支持随时剔除跷跷板冲突项并生成新版本。</p>
      ${selectableResults.length ? `<div class="goal-candidate-checklist">
        ${selectableResults.map(r => {
          const checked = selectedSet.has(r.id);
          const inLatest = prevSet.has(r.id);
          const itemTitle = titleMap.get(r.goal_id) || '根目标';
          return `<label class="goal-candidate-option ${checked ? 'is-checked' : ''}">
            <input type="checkbox" data-toggle-candidate-result="${esc(r.id)}" ${checked ? 'checked' : ''}>
            <div class="goal-candidate-opt-body">
              <div class="goal-candidate-opt-top">
                <span class="goal-candidate-opt-title">[${esc(itemTitle)}] ${esc(r.title)}</span>
                ${inLatest ? `<span class="goal-in-latest-tag">已在 ${esc(latestCand.versionTag)}</span>` : ''}
              </div>
              <small class="muted">${esc(r.author)}${r.artifact ? ' · ' + esc(r.artifact) : (r.record ? ' · ' + esc(r.record.id) : '')}</small>
            </div>
          </label>`;
        }).join('')}
      </div>` : `<p class="muted small">暂无可勾选的单分项成果。</p>`}

      ${latestCand && (liveDiff.added.length || liveDiff.removed.length) ? `<div class="goal-diff-preview">
        <div class="goal-diff-preview-title">相对 ${esc(latestCand.versionTag)} 的变更预览：</div>
        ${liveDiff.added.map(x => `<div class="goal-diff-plus">+ 纳入：${esc(x.label)}</div>`).join('')}
        ${liveDiff.removed.map(x => `<div class="goal-diff-minus">− 剔除：${esc(x.label)}</div>`).join('')}
      </div>` : ''}

      <div class="goal-candidate-inputs">
        <input id="candidate-note-input" placeholder="候选验证备注（可选，留空自动汇总变更）">
        <input id="candidate-author-input" placeholder="署名" value="${esc(defaultActor)}">
      </div>
      <button type="button" id="btn-build-candidate" class="primary wide" ${selectedSet.size === 0 ? 'disabled' : ''}>生成合版候选 (v${nextVersionNum})</button>
    </section>

    ${candidates.length ? `<section class="goal-candidate-panel">
      <div class="goal-candidate-head">
        <h3>历次合版候选</h3>
        <span class="muted small">共 ${candidates.length} 版</span>
      </div>
      <div class="goal-candidate-history">
        ${candidates.map((cand, idx) => {
          const older = candidates[idx + 1];
          const diff = older
            ? computeCandidateDiff(cand.source_result_ids || [], older.source_result_ids || [], resultById, titleMap)
            : { added: [], removed: [] };
          return `<article class="goal-candidate-history-card" data-candidate-card="v${cand.versionNum}">
            <div class="goal-cand-card-top">
              <strong>${esc(cand.displayVersion)} <span class="muted">(${(cand.source_result_ids || []).length} 项)</span></strong>
              <time class="muted small">${esc(formatGoalTime(cand.at))}</time>
            </div>
            ${older && (diff.added.length || diff.removed.length) ? `<div class="goal-cand-diff-lines">
              ${diff.added.map(x => `<span class="goal-diff-plus">+ 纳入：${esc(x.label)}</span>`).join('')}
              ${diff.removed.map(x => `<span class="goal-diff-minus">− 剔除：${esc(x.label)}</span>`).join('')}
            </div>` : ''}
            ${cand.summary ? `<p class="goal-cand-summary">${esc(cand.summary)}</p>` : ''}
            <small class="muted">署名：${esc(cand.author || '未署名')}</small>
          </article>`;
        }).join('')}
      </div>
    </section>` : ''}
  </aside>`;
}

function renderGoalDetailHTML(view) {
  const extracted = extractGoalResults(view);
  const titleMap = buildGoalTitleMap(view);
  const isChild = Boolean(view.goal.parent_goal_id || view.ancestors?.length);
  const hasChildren = !isChild && Array.isArray(view.goals) && view.goals.length > 0;
  const candidateSide = renderCandidateSideHTML(view, extracted, titleMap);

  const mainColumn = hasChildren
    ? `<section class="goal-panorama-card">
        <div class="goal-panorama-head">
          <div>分项 / 负责人</div>
          <div>推导状态</div>
          <div>最新进展与任务动态</div>
          <div class="goal-col-right">卡点 / 成果</div>
        </div>
        <div class="goal-panorama-body">${renderPanoramaRowsHTML(view, extracted, titleMap)}</div>
      </section>`
    : renderDirectGoalBodyHTML(view, extracted, titleMap);

  return `${renderGoalHeaderCardHTML(view, 'panorama', extracted)}
  <div class="goal-detail-grid ${candidateSide ? 'has-side' : ''}">
    <div class="goal-main-col">${mainColumn}</div>
    ${candidateSide}
  </div>`;
}

function renderNeedsListSectionHTML(needs, view, titleMap) {
  const all = Array.isArray(needs) ? needs : [];
  const openNeeds = all.filter(isNeedOpen);
  const resolvedNeeds = all.filter(n => !isNeedOpen(n));

  return `<section class="goal-needs-panel">
    ${openNeeds.length
      ? `<div class="goal-needs-list">${openNeeds.map(n => renderNeedCardHTML(n, view, titleMap, true)).join('')}</div>`
      : `<div class="work-empty goal-needs-empty"><span aria-hidden="true">✓</span><h3>当前没有未解决的卡点需求</h3><p>各分项遇到阻塞或等待上游产物时，可在分项行内点击「卡住了 / 求助」发布。</p></div>`}
    ${resolvedNeeds.length ? `<details class="goal-resolved-fold">
      <summary>已解决 / 已关闭记录 (${resolvedNeeds.length})</summary>
      <div class="goal-needs-list">${resolvedNeeds.map(n => renderNeedCardHTML(n, view, titleMap, true)).join('')}</div>
    </details>` : ''}
  </section>`;
}

function renderGlobalNeedsBoardHTML(data) {
  const goals = (data?.goals || []).filter(g => !g.parent_goal_id);
  const titleMap = new Map((data?.goals || []).map(g => [g.id, g.title]));
  const needs = Array.isArray(data?.needs) ? data.needs : [];
  const openNeeds = needs.filter(isNeedOpen);

  return `<div class="page-heading goal-page-heading">
    <div>
      ${goalLink({ type: 'goals' }, '← 全部目标', 'back-link')}
      <h2>全局需求看板 <span class="muted small">(${openNeeds.length} 项待解决)</span></h2>
      <p class="muted">汇总所有协作目标下正在等待上游产物、已回报待确认或公开求助的卡点。</p>
    </div>
    ${goals.length ? `<div class="toolbar">
      <label class="goal-scope-picker"><span class="sr-only">按目标查看</span>
        <select id="global-needs-goal-select" aria-label="按目标筛选需求">
          <option value="">全部目标</option>
          ${goals.map(g => `<option value="${esc(g.id)}">${esc(g.title)}</option>`).join('')}
        </select>
      </label>
    </div>` : ''}
  </div>
  ${renderNeedsListSectionHTML(needs, { goals: data?.goals || [], notices: [] }, titleMap)}`;
}

async function showGoals(route, background = false) {
  const serial = ++goalReadSerial;
  if (!route.id) {
    const data = await platformCall('goals', { action: 'list', include_needs: true });
    if (serial !== goalReadSerial || page !== 'goals' || routeHash(activeRoute) !== routeHash(route)) return;
    goalView = null;
    updateGoalsTabState(data);
    if ($('goals-title')) $('goals-title').textContent = '协作目标';
    updateMarkup($('goals-page'), renderGoalsListHTML(data), background);
    if (typeof updateNavigationUI === 'function') updateNavigationUI();
    lastGoalRefresh = Date.now();
    return;
  }

  const data = await platformCall('goals', { action: 'read', goal_id: route.id });
  if (serial !== goalReadSerial || page !== 'goals' || routeHash(activeRoute) !== routeHash(route)) return;
  goalView = data;
  const rootId = rootGoalIdOf(data);
  if (goalUiState.activeRootId !== rootId) {
    goalUiState.activeRootId = rootId;
    goalUiState.statusFilter = 'all';
    const firstBlocked = (data.goals || []).find(it => itemDerivedStatus(it, data) === 'blocked');
    goalUiState.expandedItemId = firstBlocked?.id || data.goals?.[0]?.id || null;
  }
  if (route.need) {
    const targetNeed = (data.needs || []).find(n => n.id === route.need);
    if (targetNeed && (data.goals || []).some(g => g.id === targetNeed.goal_id)) {
      goalUiState.statusFilter = 'all';
      goalUiState.expandedItemId = targetNeed.goal_id;
    }
  }
  goalsTabState.goalCount = Math.max(1, goalsTabState.goalCount || 1);
  syncGoalsWorkTab();

  if ($('goals-title')) $('goals-title').textContent = data.goal?.title || '协作目标';
  updateMarkup($('goals-page'), renderGoalDetailHTML(data), background);
  if (typeof updateNavigationUI === 'function') updateNavigationUI();
  if (route.need && !background && typeof requestAnimationFrame === 'function') {
    requestAnimationFrame(() => document.getElementById(route.need)?.focus());
  }
  lastGoalRefresh = Date.now();
}

async function showNeedsBoard(route, background = false) {
  const serial = ++needBoardSerial;
  if (route.id) {
    const data = await platformCall('goals', { action: 'read', goal_id: route.id });
    if (serial !== needBoardSerial || page !== 'needs' || routeHash(activeRoute) !== routeHash(route)) return;
    goalView = data;
    needBoardData = null;
    goalsTabState.goalCount = Math.max(1, goalsTabState.goalCount || 1);
    syncGoalsWorkTab();
    if ($('goals-title')) $('goals-title').textContent = data.goal?.title || '协作目标';
    const extracted = extractGoalResults(data);
    const titleMap = buildGoalTitleMap(data);
    updateMarkup(
      $('needs-page'),
      renderGoalHeaderCardHTML(data, 'needs', extracted) + renderNeedsListSectionHTML(data.needs, data, titleMap),
      background
    );
    if (typeof updateNavigationUI === 'function') updateNavigationUI();
    lastNeedRefresh = Date.now();
    return;
  }

  const data = await platformCall('goals', { action: 'list', include_needs: true });
  if (serial !== needBoardSerial || page !== 'needs' || routeHash(activeRoute) !== routeHash(route)) return;
  needBoardData = data;
  updateGoalsTabState(data);
  if ($('goals-title')) $('goals-title').textContent = '需求看板';
  updateMarkup($('needs-page'), renderGlobalNeedsBoardHTML(data), background);
  if (typeof updateNavigationUI === 'function') updateNavigationUI();
  lastNeedRefresh = Date.now();
}

function rerenderCurrentGoalLocal() {
  if (!goalView || page !== 'goals') return;
  updateMarkup($('goals-page'), renderGoalDetailHTML(goalView));
}

async function refreshActiveGoalViews(force = false) {
  // Also refresh global tab badge count quietly
  platformCall('goals', { action: 'list', include_needs: true })
    .then(data => updateGoalsTabState(data))
    .catch(() => {});
  if (page === 'goals') await showGoals(activeRoute, !force);
  else if (page === 'needs') await showNeedsBoard(activeRoute, !force);
}

async function refreshGoals() {
  if ($('goal-dialog')?.open || Date.now() - lastGoalRefresh < 6000) return;
  const activeTag = document.activeElement?.tagName;
  if (['INPUT', 'TEXTAREA', 'SELECT'].includes(activeTag) && document.activeElement?.closest('#goals-section')) return;
  lastGoalRefresh = Date.now();
  await showGoals(activeRoute, true);
}

async function refreshNeedsBoard() {
  if ($('goal-dialog')?.open || Date.now() - lastNeedRefresh < 6000) return;
  lastNeedRefresh = Date.now();
  await showNeedsBoard(activeRoute, true);
}

function openGoalDialog(title, fieldsHTML, onSubmit, submitLabel = '保存') {
  const dialog = $('goal-dialog');
  if (!dialog) return null;
  if (dialog.open) dialog.close();
  dialog.innerHTML = `<form class="goal-modal-form">
    <div class="dialog-heading"><h2>${esc(title)}</h2><button type="button" class="close-dialog" aria-label="关闭">×</button></div>
    <div class="goal-fields">${fieldsHTML}</div>
    <p role="alert" class="goal-error" hidden></p>
    <div class="timeline-transfer-actions">
      <button type="button" class="close-dialog">取消</button>
      <button type="submit" class="primary">${esc(submitLabel)}</button>
    </div>
  </form>`;
  const form = dialog.querySelector('form');
  dialog.querySelectorAll('.close-dialog').forEach(btn => {
    btn.onclick = () => dialog.close();
  });
  form.onsubmit = async event => {
    event.preventDefault();
    const submitBtn = form.querySelector('button[type="submit"]');
    const errEl = form.querySelector('[role="alert"]');
    submitBtn.disabled = true;
    errEl.hidden = true;
    errEl.textContent = '';
    try {
      const nextRoute = await onSubmit(new FormData(form), form);
      dialog.close();
      if (nextRoute) await navigateTo(nextRoute);
      else await refreshActiveGoalViews(true);
    } catch (err) {
      errEl.textContent = err.message || String(err);
      errEl.hidden = false;
    } finally {
      submitBtn.disabled = false;
    }
  };
  dialog.showModal();
  return form;
}

async function populateTimelinePicker(form, selectedIds = []) {
  const box = form?.querySelector?.('[data-timeline-picker]');
  if (!box || typeof box.querySelector !== 'function') return;
  const select = box.querySelector('select');
  if (!select) return;
  const moreBtn = box.querySelector('[data-load-more-timelines]');
  let offset = 0;
  const loadBatch = async () => {
    if (moreBtn) moreBtn.disabled = true;
    try {
      const data = await platformCall('list_timelines', { offset, limit: 50 });
      for (const t of data.timelines || []) {
        const label = t.duplicate_title
          ? [t.title, (t.objective || '').trim().slice(0, 40), t.id.replace(/^timeline-/, '')].filter(Boolean).join(' · ')
          : (t.title || t.objective || t.id);
        const existing = [...select.options].find(o => o.value === t.id);
        if (existing) existing.textContent = label;
        else select.add(new Option(label, t.id, false, selectedIds.includes(t.id)));
      }
      offset = data.next_offset;
      if (moreBtn) moreBtn.hidden = offset == null;
    } finally {
      if (moreBtn) moreBtn.disabled = false;
    }
  };
  if (moreBtn) moreBtn.onclick = () => safely(loadBatch);
  await loadBatch().catch(() => {});
}

async function openRootGoalModal(isNew) {
  const goal = isNew ? {} : (goalView?.goal || {});
  const outlets = typeof loadNotificationChannels === 'function'
    ? await loadNotificationChannels().catch(() => ({ channels: {}, outlets: [] }))
    : (typeof api === 'function'
        ? await api('notification-channels').catch(() => ({ channels: {}, outlets: [] }))
        : { channels: {}, outlets: [] });
  goalsOutletsCache = outlets;
  const unifiedList = collectGoalUnifiedOutlets(outlets);
  // Sort group/topic outlets first for collaborative goals while keeping captured sessions accessible
  const sortedOutlets = [...unifiedList].sort((a, b) => Number(b.is_group) - Number(a.is_group));
  const hasSavedMissing = Boolean(goal.group_route && goal.group_route !== 'workspace' && !sortedOutlets.some(o => o.id === goal.group_route));
  const routeOptions = [
    `<option value="" ${!goal.group_route || goal.group_route === 'workspace' ? 'selected' : ''}>仅在平台提醒</option>`,
    ...sortedOutlets.map(o => `<option value="${esc(o.id)}" ${o.id === goal.group_route ? 'selected' : ''}>${esc(o.label)}</option>`),
    ...(hasSavedMissing ? [`<option value="${esc(goal.group_route)}" selected>${esc(goal.group_route)}（已保存）</option>`] : []),
  ].join('');
  const bindHintHTML = sortedOutlets.length === 0
    ? `<p class="field-note">💡 在飞书对机器人发一句「绑定」，即自动记住会话出口并可在此直接绑定目标通知渠道。</p>`
    : '';
  const existingMembers = (goal.members || []).map(m => m?.name || m).filter(Boolean).join('、');
  const key = nextGoalKey();

  openGoalDialog(
    isNew ? '新建协作目标' : '编辑协作目标',
    `<label>目标名称<input name="title" required value="${esc(goal.title || '')}" placeholder="例如：2026-12 检索模型月度合版"></label>
     <label>目标说明<textarea name="objective" rows="3" required placeholder="一句话说明核心交付指标与收敛方向…">${esc(goal.objective || '')}</textarea></label>
     <label>适用限制与准入标准（可选）<textarea name="constraints" rows="2" placeholder="例如：截止时间、单垂类回退红线、共享产物目录…">${esc(goal.constraints || '')}</textarea></label>
     <label>群通知渠道<select name="group_route">${routeOptions}</select>${bindHintHTML}</label>
     <label>参与者署名（可选，逗号或顿号分隔）<input name="members" value="${esc(existingMembers)}" placeholder="例如：陈铭、张伟、李娜"></label>`,
    async fd => {
      const names = String(fd.get('members') || '').split(/[,，、]+/).map(s => s.trim()).filter(Boolean);
      const members = names.map(name => ({ name }));
      const payload = {
        title: String(fd.get('title') || '').trim(),
        objective: String(fd.get('objective') || '').trim(),
        constraints: String(fd.get('constraints') || '').trim(),
        group_route: String(fd.get('group_route') || ''),
        members,
      };
      if (isNew) {
        const res = await platformCall('goals', { action: 'save', key, ...payload });
        goalsTabState.goalCount = (goalsTabState.goalCount || 0) + 1;
        syncGoalsWorkTab();
        return { type: 'goals', id: res.goal.id };
      }
      await platformCall('goals', {
        action: 'save',
        goal_id: goal.id,
        revision: goal.revision,
        change: payload,
      });
      return null;
    },
    isNew ? '创建目标' : '保存修改'
  );
}

async function openSubItemModal(isNew, itemId = '') {
  if (!goalView?.goal) return;
  const isChildView = Boolean(goalView.goal.parent_goal_id || goalView.ancestors?.length);
  if (isNew && isChildView) return; // Strictly max 2 levels: root -> sub-item
  const rootId = rootGoalIdOf(goalView);
  const item = isNew
    ? {}
    : (goalView.goal.id === itemId ? goalView.goal : (goalView.goals || []).find(g => g.id === itemId));
  if (!isNew && !item) return;

  const owner = (item.members || [])[0]?.name || '';
  const selectedTimelines = item.timeline_ids || (item.timelines || []).map(t => t.id);
  const key = nextGoalKey();

  const form = openGoalDialog(
    isNew ? '添加分项' : `编辑分项 · ${item.title}`,
    `<label>分项名称<input name="title" required value="${esc(item.title || '')}" placeholder="例如：长尾查询误召回优化"></label>
     <label>负责人署名<input name="owner" value="${esc(owner)}" placeholder="例如：张伟 或 自主迭代子 Loop"></label>
     <label>分项说明（可选）<textarea name="objective" rows="2" placeholder="该分项的具体优化切片或验收目标…">${esc(item.objective || '')}</textarea></label>
     <label>专项限制（可选）<input name="constraints" value="${esc(item.constraints || '')}" placeholder="留空则沿用根目标准入标准"></label>
     <div data-timeline-picker>
       <label>关联已有 Timeline（可选，按住 Cmd/Ctrl 可多选）
         <select name="timeline" multiple size="4" aria-label="关联已有 Timeline">
           ${selectedTimelines.map(id => `<option value="${esc(id)}" selected>${esc(id)}</option>`).join('')}
         </select>
       </label>
       <button type="button" class="text-button" data-load-more-timelines hidden>加载更多 Timeline</button>
     </div>`,
    async fd => {
      const ownerName = String(fd.get('owner') || '').trim();
      if (ownerName) saveActorName(ownerName);
      const fields = {
        title: String(fd.get('title') || '').trim(),
        objective: String(fd.get('objective') || '').trim(),
        constraints: String(fd.get('constraints') || '').trim(),
        timeline_ids: fd.getAll('timeline').filter(Boolean),
        members: ownerName ? [{ name: ownerName }] : [],
      };
      if (isNew) {
        const res = await platformCall('goals', {
          action: 'save',
          key,
          parent_goal_id: rootId,
          ...fields,
        });
        if (res?.goal?.id) goalUiState.expandedItemId = res.goal.id;
        return null;
      }
      await platformCall('goals', {
        action: 'save',
        goal_id: item.id,
        revision: item.revision,
        change: fields,
      });
      return null;
    },
    isNew ? '添加分项' : '保存分项'
  );
  await populateTimelinePicker(form, selectedTimelines);
}

function findTargetItem(itemId) {
  if (!goalView) return null;
  if (goalView.goal?.id === itemId) return { ...goalView.goal, timelines: goalView.timelines || [] };
  return (goalView.goals || []).find(g => g.id === itemId) || null;
}

function openProgressModal(itemId) {
  const item = findTargetItem(itemId);
  if (!item) return;
  const actor = getSavedActor(goalView, item);
  const key = nextGoalKey();
  const defaultTlId = item.timelines?.[0]?.id || item.timeline_ids?.[0] || '';

  openGoalDialog(
    `更新进展 · ${item.title}`,
    `<label>最新进展摘要<textarea name="summary" rows="3" required placeholder="例如：补充 12k 难负例样本，正在跑第 5 轮评估…"></textarea></label>
     <label>署名<input name="author" required value="${esc(actor)}" placeholder="你的名字"></label>`,
    async fd => {
      const summary = String(fd.get('summary') || '').trim();
      const author = saveActorName(fd.get('author'));
      const title = summary.replace(/\s+/g, ' ').slice(0, 42) || '进展更新';
      await platformCall('goals', {
        action: 'publish',
        goal_id: item.id,
        key,
        kind: 'progress',
        title,
        author,
        summary,
        ...(defaultTlId ? { timeline_id: defaultTlId } : {}),
      });
    },
    '保存进展'
  );
}

async function openResultModal(itemId) {
  const item = findTargetItem(itemId);
  if (!item) return;
  const actor = getSavedActor(goalView, item);
  const key = nextGoalKey();
  const rootId = rootGoalIdOf(goalView);

  const outputChoices = [];
  for (const t of item.timelines || []) {
    for (const out of t.outputs || []) {
      const label = `${t.title || t.id} · ${out.node ? out.node + ' / ' : ''}${out.id}${out.ready === false ? '（运行中）' : '（最新产出）'}`;
      const val = JSON.stringify({ timeline_id: t.id, id: out.id, revision: out.revision });
      outputChoices.push({ label, val, ready: out.ready !== false });
    }
  }
  outputChoices.sort((a, b) => Number(b.ready) - Number(a.ready));

  openGoalDialog(
    `提交成果 · ${item.title}`,
    `${outputChoices.length ? `<label>关联 Timeline 产出结果（默认最新，免填版本号）
      <select name="record_choice">
        ${outputChoices.map((o, i) => `<option value="${esc(o.val)}" ${i === 0 ? 'selected' : ''}>${esc(o.label)}</option>`).join('')}
        <option value="">不绑定 Timeline 记录（仅填外部产物路径）</option>
      </select>
    </label>` : ''}
    <label>成果简称与指标收益<input name="title" required placeholder="例如：难负例重加权配方 12k (+1.6pt)"></label>
    <label>验证结论摘要<textarea name="summary" rows="2" required placeholder="例如：单项 F1 +1.6pt，通用集无回退"></textarea></label>
    <label>外部产物路径或链接（可选）<input name="artifact" placeholder="例如：/mnt/nas/retrieval/202612/deliverable.parquet"></label>
    <label>署名<input name="author" required value="${esc(actor)}" placeholder="你的名字"></label>`,
    async fd => {
      const title = String(fd.get('title') || '').trim();
      const summary = String(fd.get('summary') || '').trim();
      const artifact = String(fd.get('artifact') || '').trim();
      const author = saveActorName(fd.get('author'));
      const choice = String(fd.get('record_choice') || '');
      const args = {
        action: 'publish',
        goal_id: item.id,
        key,
        kind: 'result',
        title,
        author,
        summary,
      };
      if (choice) {
        const rec = JSON.parse(choice);
        args.timeline_id = rec.timeline_id;
        args.record = rec;
      } else if (item.timelines?.[0]?.id) {
        args.timeline_id = item.timelines[0].id;
      }
      if (artifact) args.artifact = artifact;
      const res = await platformCall('goals', args);
      if (res?.result?.id && selectedResultIdsByGoal.has(rootId)) {
        selectedResultIdsByGoal.get(rootId).add(res.result.id);
      }
    },
    '提交成果'
  );
}

function openNeedModal(itemId) {
  const item = findTargetItem(itemId);
  if (!item || !goalView) return;
  const actor = getSavedActor(goalView, item);
  const key = nextGoalKey();
  const consumerTlId = item.timelines?.[0]?.id || item.timeline_ids?.[0] || '';

  const upstreamOptions = [];
  for (const sib of goalView.goals || []) {
    if (sib.id === item.id) continue;
    for (const t of sib.timelines || []) {
      for (const out of t.outputs || []) {
        const val = JSON.stringify({ timeline_id: t.id, id: out.id, revision: out.revision });
        const label = `${sib.title} · ${out.node ? out.node + '/' : ''}${out.id}（${out.ready ? '已产出' : '待产出'}）`;
        upstreamOptions.push({ val, label });
      }
    }
  }

  openGoalDialog(
    `卡住了 / 求助 · ${item.title}`,
    `<label>卡在哪里 / 需要团队什么帮助？<textarea name="text" rows="3" required placeholder="例如：需要上游新版多语种清洗词表，或征集难负例重加权方案…"></textarea></label>
     <label>（可选）正在等待哪个上游分项的产物？
       <select name="target_output">
         <option value="">不绑定特定产物（作为公开求助提醒团队）</option>
         ${upstreamOptions.map(o => `<option value="${esc(o.val)}">${esc(o.label)}</option>`).join('')}
       </select>
     </label>
     <label>发起人署名<input name="requester" required value="${esc(actor)}" placeholder="你的名字"></label>`,
    async fd => {
      const text = String(fd.get('text') || '').trim();
      const requester = saveActorName(fd.get('requester'));
      const targetRaw = String(fd.get('target_output') || '');
      const args = {
        action: 'need',
        op: 'open',
        goal_id: item.id,
        key,
        requester,
        text,
      };
      if (targetRaw) {
        args.target = JSON.parse(targetRaw);
        if (consumerTlId) args.consumer_timeline_id = consumerTlId;
      }
      await platformCall('goals', args);
    },
    '发布并提醒'
  );
}

async function resolveGoalNeed(needId) {
  await platformCall('goals', {
    action: 'need',
    op: 'close',
    need_id: needId,
    status: 'resolved',
  });
  if (typeof toast === 'function') toast('已标为已解决');
  await refreshActiveGoalViews(true);
}

async function retryFailedGoalNotice(noticeId) {
  await platformCall('goals', {
    action: 'need',
    op: 'retry_notice',
    notice_id: noticeId,
  });
  if (typeof toast === 'function') toast('已重新触发通知');
  await refreshActiveGoalViews(true);
}

async function buildReleaseCandidate() {
  if (!goalView) return;
  const extracted = extractGoalResults(goalView);
  const { rootId, selectableResults } = extracted;
  const selectedSnapshot = [...ensureSelectedResults(rootId, selectableResults, extracted.latestCand)];
  if (!selectedSnapshot.length) return;

  const rawAuthor = ($('candidate-author-input')?.value || '').trim();
  const author = saveActorName(rawAuthor || getSavedActor(goalView) || '版本负责人');
  const noteInput = ($('candidate-note-input')?.value || '').trim();

  const btn = $('btn-build-candidate');
  if (btn) btn.disabled = true;
  try {
    const freshView = await platformCall('goals', { action: 'read', goal_id: rootId }).catch(() => null);
    const activeView = freshView?.goal ? freshView : goalView;
    const freshExtracted = extractGoalResults(activeView);
    const titleMap = buildGoalTitleMap(activeView);
    const nextNum = Math.max(extracted.nextVersionNum, freshExtracted.nextVersionNum);
    const title = `合版候选 v${nextNum}`;

    let summary = noteInput;
    if (!summary) {
      const parts = [`归集 ${selectedSnapshot.length} 项分项成果`];
      if (freshExtracted.latestCand) {
        const diff = computeCandidateDiff(selectedSnapshot, freshExtracted.latestCand.source_result_ids || [], freshExtracted.resultById, titleMap);
        if (diff.added.length) parts.push(`+纳入：${diff.added.map(x => x.itemTitle || x.title).join('、')}`);
        if (diff.removed.length) parts.push(`−剔除：${diff.removed.map(x => x.itemTitle || x.title).join('、')}`);
      }
      summary = parts.join('；');
    }

    await platformCall('goals', {
      action: 'publish',
      goal_id: rootId,
      key: nextGoalKey('candidate'),
      kind: 'result',
      title,
      author,
      summary,
      source_result_ids: selectedSnapshot,
    });
    if (typeof toast === 'function') toast(`已生成 ${title}`);
    await refreshActiveGoalViews(true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

document.addEventListener('click', event => {
  const target = event.target;
  if (!target?.closest) return;

  const modalBtn = target.closest('[data-goal-modal]');
  if (modalBtn) {
    const kind = modalBtn.dataset.goalModal;
    safely(async () => {
      if (kind === 'new-goal') await openRootGoalModal(true);
      else if (kind === 'edit-goal') await openRootGoalModal(false);
      else if (kind === 'add-item') await openSubItemModal(true);
    });
    return;
  }

  const filterBtn = target.closest('[data-goal-filter]');
  if (filterBtn) {
    goalUiState.statusFilter = filterBtn.dataset.goalFilter || 'all';
    rerenderCurrentGoalLocal();
    return;
  }

  const itemActionBtn = target.closest('[data-item-action]');
  if (itemActionBtn) {
    event.stopPropagation();
    const action = itemActionBtn.dataset.itemAction;
    const itemId = itemActionBtn.dataset.itemId;
    safely(async () => {
      if (action === 'edit') await openSubItemModal(false, itemId);
      else if (action === 'progress') openProgressModal(itemId);
      else if (action === 'result') await openResultModal(itemId);
      else if (action === 'need') openNeedModal(itemId);
    });
    return;
  }

  const resolveBtn = target.closest('[data-resolve-need]');
  if (resolveBtn) {
    event.stopPropagation();
    safely(() => resolveGoalNeed(resolveBtn.dataset.resolveNeed));
    return;
  }

  const retryBtn = target.closest('[data-retry-notice]');
  if (retryBtn) {
    event.stopPropagation();
    safely(() => retryFailedGoalNotice(retryBtn.dataset.retryNotice));
    return;
  }

  if (target.closest('#btn-build-candidate')) {
    safely(buildReleaseCandidate);
    return;
  }

  const rowToggle = target.closest('[data-toggle-goal-item]');
  if (rowToggle && !target.closest('a, button, input, select, label')) {
    const id = rowToggle.dataset.toggleGoalItem;
    goalUiState.expandedItemId = goalUiState.expandedItemId === id ? null : id;
    rerenderCurrentGoalLocal();
  }
});

document.addEventListener('keydown', event => {
  if (event.key !== 'Enter' && event.key !== ' ') return;
  const rowToggle = event.target?.closest?.('[data-toggle-goal-item]');
  if (rowToggle && event.target === rowToggle) {
    event.preventDefault();
    const id = rowToggle.dataset.toggleGoalItem;
    goalUiState.expandedItemId = goalUiState.expandedItemId === id ? null : id;
    rerenderCurrentGoalLocal();
  }
});

document.addEventListener('change', event => {
  const target = event.target;
  if (!target) return;
  if (target.dataset?.toggleCandidateResult && goalView) {
    const rootId = rootGoalIdOf(goalView);
    const extracted = extractGoalResults(goalView);
    const selectedSet = ensureSelectedResults(rootId, extracted.selectableResults, extracted.latestCand);
    const rid = target.dataset.toggleCandidateResult;
    if (target.checked) selectedSet.add(rid);
    else selectedSet.delete(rid);
    rerenderCurrentGoalLocal();
    return;
  }
  if (target.id === 'global-needs-goal-select') {
    const gid = target.value;
    safely(() => navigateTo(gid ? { type: 'needs', id: gid } : { type: 'needs' }));
  }
});

if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener('DOMContentLoaded', () => {
    if (typeof safely === 'function') safely(initGoalsTabState);
    else initGoalsTabState();
  });
}
