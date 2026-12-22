'use strict';
// Unified Topic 3-Layer Canonical View (Managed Loop Run + External Read-Only Directory) & Minimalist Subscription UI.

let companionCache = {
  items: [],
  outlets: {outlets: [], owner_defaults: {}, channels: [], cc_connect: {configured: false, bots: []}},
  dialogMeta: {
    'companion-sub': {originRoute: '', originLabel: '', originIsGroup: false},
    'companion-add': {originRoute: '', originLabel: '', originIsGroup: false},
  },
  activeDetail: null,
  activeTopicPayload: null,
  activeTab: 'graph',
  uiState: {query: '', filter: 'all', selectedNames: new Set(), showSummaryBox: false, allTasksOpen: false},
  graphState: {expanded: false, issuesOnly: false, selectedLaneId: '', selectedExpName: '', zoom: 'auto', track: ''},
};
let companionReadSerial = 0, companionPollAt = 0, companionPolling = false, companionPollSignature = '';

/* ---------- Formatting & Root-Cause Extraction ---------- */

function formatDurationCompact(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (!s) return '';
  if (s < 60) return '<1m';
  const totalMin = Math.floor(s / 60);
  if (totalMin < 60) return `${totalMin}m`;
  const totalHours = Math.floor(totalMin / 60);
  const remMin = totalMin % 60;
  if (totalHours < 72) return remMin ? `${totalHours}h${remMin}m` : `${totalHours}h`;
  const days = Math.floor(totalHours / 24);
  const remHours = totalHours % 24;
  return remHours ? `${days}d${remHours}h` : `${days}d`;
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

function isUselessTracebackHeader(line) {
  const t = String(line || '').trim();
  if (!t) return true;
  if (/^Traceback\s*\(most recent call last\)\s*:?$/i.test(t)) return true;
  if (/^During handling of the above exception/i.test(t)) return true;
  if (/^The above exception was the direct cause/i.test(t)) return true;
  if (/^File\s+"[^"]+",\s*line\s+\d+/i.test(t)) return true;
  if (/^[-=~_*]{4,}$/.test(t)) return true;
  return false;
}

function normalizeLogTailText(val) {
  if (Array.isArray(val)) return val.map(l => String(l ?? '')).filter(Boolean).join('\n').trim();
  return String(val || '').trim();
}

function extractBottomRootCause(rawText, logTail = '') {
  const combined = [normalizeLogTailText(logTail), normalizeLogTailText(rawText)].filter(Boolean).join('\n');
  if (!combined.trim()) return '';
  const lines = combined
    .split(/\r?\n/)
    .map(l => l.trim())
    .filter(l => l && !isUselessTracebackHeader(l));

  if (!lines.length) {
    return '进程异常中断（展开日志尾部查看具体报错行）';
  }

  // Reverse-scan from bottom of stack for concrete exception / OOM / NCCL / fatal lines
  for (let i = lines.length - 1; i >= 0; i--) {
    const ln = lines[i];
    if (/CUDA out of memory|OutOfMemoryError|^\[CUDA OOM\]/i.test(ln)) {
      const clean = ln.replace(/^(?:\[CUDA OOM\]\s*)+/i, '').replace(/^.*?OutOfMemoryError:\s*/i, '').slice(0, 120);
      return `[CUDA OOM] ${clean || '显存溢出'}`;
    }
    if (/NCCL|DistBackendError|collective operation timeout/i.test(ln)) {
      const clean = ln.replace(/^(?:\[NCCL[^\]]*\]\s*)+/i, '').slice(0, 110);
      return `[NCCL 通信异常] ${clean}`;
    }
    const pyExc = ln.match(/^(?:[a-zA-Z0-9_.]+\.)?([A-Z][A-Za-z0-9_]*(?:Error|Exception|Interrupt|Fault)):\s*(.+)$/);
    if (pyExc) {
      return `[${pyExc[1]}] ${pyExc[2].slice(0, 120)}`;
    }
    if (/No such file or directory|FileNotFoundError|Missing checkpoint/i.test(ln)) {
      return ln.startsWith('[') ? ln.slice(0, 130) : `[FileNotFoundError] ${ln.slice(0, 120)}`;
    }
    if (/No space left on device/i.test(ln)) {
      const clean = ln.replace(/^(?:\[DiskFull\]\s*)+/i, '').slice(0, 120);
      return `[DiskFull] ${clean}`;
    }
  }

  // Fallback to bottom-most non-frame line (excluding bare caret pointers like ^^^^)
  for (let i = lines.length - 1; i >= 0; i--) {
    if (!/^[\^~]+$/.test(lines[i])) {
      const clean = lines[i].replace(/^Traceback\s*\(most recent call last\)\s*:?\s*/i, '').trim();
      if (clean) return clean.slice(0, 140);
    }
  }
  return '进程异常中断（展开日志尾部查看具体报错行）';
}

function inferFiveState(status, opts = {}) {
  const validRate = opts.validRate;
  const minValid = opts.minValidRate || 0.80;
  if (validRate != null && Number(validRate) < minValid) return 'degraded';
  if (status === 'completed' && opts.fiveState !== 'degraded') return 'completed';
  if (['prepared', 'waiting_primary', 'configured', 'held'].includes(status)) return 'prepared';
  const explicit = opts.fiveState || '';
  if (['queued', 'healthy', 'degraded', 'slow', 'stopped', 'completed', 'prepared'].includes(explicit)) {
    return explicit;
  }
  if (status === 'regressed' || status === 'degraded') return 'degraded';
  if (['failed', 'incomplete', 'fault', 'terminated'].includes(status)) return 'stopped';
  if (status === 'stalled') {
    const sec = Number(opts.stoppedSeconds || 0);
    return (sec > 0 && sec < 7200) ? 'slow' : 'stopped';
  }
  if (['queued', 'ready', 'pending'].includes(status)) return 'queued';
  if (['prepared', 'waiting_primary', 'configured'].includes(status)) return 'prepared';
  if (['running', 'executing', 'waiting', 'decision', 'retrying'].includes(status)) return 'healthy';
  if (status === 'completed') return 'completed';
  return 'queued';
}

function fiveStateCapsuleHTML(fiveState, opts = {}) {
  const st = fiveState || 'healthy';
  const stoppedSec = Number(opts.stoppedSeconds || 0);
  const dur = stoppedSec > 0 ? formatDurationCompact(stoppedSec) : '';
  const rawLbl = String(opts.stateLabel || '').trim();
  const cleanLbl = rawLbl.replace(/^(?:⏳|🟢|🟠|🟡|🔴|✅)\s*/, '');
  if (cleanLbl.startsWith('🏆')) {
    return `<span class="five-state-pill is-completed">${esc(cleanLbl)}</span>`;
  }
  if (cleanLbl.startsWith('×')) {
    return `<span class="five-state-pill is-queued">${esc(cleanLbl)}</span>`;
  }

  const defaults = {
    queued: {icon: '⏳', cls: 'is-queued', text: cleanLbl || '排队/拉起中'},
    healthy: {icon: '🟢', cls: 'is-healthy', text: cleanLbl || '健康推进'},
    degraded: {icon: '🟠', cls: 'is-degraded', text: cleanLbl || '静默退化'},
    slow: {icon: '🟡', cls: 'is-slow', text: cleanLbl || (dur ? `短时卡顿 ${dur}` : '短时卡顿')},
    stopped: {
      icon: '🔴',
      cls: 'is-stopped',
      text: (cleanLbl && !cleanLbl.includes('疑似停滞')) ? cleanLbl : (dur ? `已停摆 ${dur}` : '已停摆'),
    },
    prepared: {icon: '⏳', cls: 'is-prepared', text: cleanLbl || '待上卡'},
    completed: {icon: '✅', cls: 'is-completed', text: cleanLbl || '已完成'},
  };
  const m = defaults[st] || defaults.healthy;
  return `<span class="five-state-pill ${m.cls}">${m.icon} ${esc(m.text)}</span>`;
}

function companionStatusBadge(status, opts = {}) {
  if (status === 'completed') return `<span class="badge completed">已完成</span>`;
  if (status === 'paused') return `<span class="badge paused">已暂停</span>`;
  const fs = inferFiveState(status, opts);
  return fiveStateCapsuleHTML(fs, opts);
}

/* ---------- Routing & Focus Anchors ---------- */

function companionRouteHash(id, opts = {}) {
  const {tab = '', round = '', track = '', lane = '', q = '', f = '', focus = ''} = opts;
  const route = {
    type: 'companion',
    id,
    ...(tab === 'tasks' ? {tab: 'tasks'} : {}),
    ...(round ? {round} : {}),
    ...(track ? {track} : {}),
    ...(lane ? {lane} : {}),
    ...(q ? {q} : {}),
    ...(f && f !== 'all' ? {f} : {}),
    ...(focus ? {focus} : {}),
  };
  if (typeof routeHash === 'function') {
    const h = routeHash(route);
    if (typeof h === 'string' && h.startsWith('#work/companions/')) return h;
  }
  const base = '#work/companions/' + encodeURIComponent(id) + (tab === 'tasks' ? '/tasks' : '');
  const pairs = [];
  for (const [k, v] of [['round', round], ['track', track], ['lane', lane], ['q', q], ['f', f !== 'all' ? f : ''], ['focus', focus]]) {
    if (v) pairs.push(k + '=' + encodeURIComponent(v));
  }
  return base + (pairs.length ? '?' + pairs.join('&') : '');
}

function canonicalTopicHref(item, focus = '') {
  const tlId = item?.timeline_id || item?.timeline?.id || '';
  const compId = item?.companion_id || item?.companion?.id || (String(item?.id || '').startsWith('companion-') ? item.id : '');
  if (tlId) {
    if (typeof routeHash === 'function') {
      const h = routeHash({type: 'timeline', id: tlId, ...(focus ? {focus} : {})});
      if (typeof h === 'string' && h.includes(encodeURIComponent(tlId))) {
        return focus && !h.includes('focus=') ? `${h}?focus=${encodeURIComponent(focus)}` : h;
      }
    }
    return `#work/timelines/${encodeURIComponent(tlId)}${focus ? '?focus=' + encodeURIComponent(focus) : ''}`;
  }
  if (compId) {
    return companionRouteHash(compId, focus ? {focus} : {});
  }
  const runId = item?.active_run_id || item?.run_id || item?.id || '';
  if (runId && typeof routeHash === 'function') return routeHash({type: 'run', id: runId});
  return '#work/timelines';
}

function applyTopicFocus(focusKey) {
  if (!focusKey || typeof document === 'undefined') return false;
  const selectorMap = {
    diagnosis: '#topic-l1-vitals, #topic-north-star',
    'next-move': '#topic-l2-up-next, #topic-l2-section',
    champion: '#topic-north-star, #topic-l3-section',
    subscribe: '[data-topic-subscribe]',
  };
  const sel = selectorMap[focusKey];
  if (!sel || typeof document.querySelector !== 'function') return false;
  for (const prev of document.querySelectorAll?.('.is-focus-target') || []) {
    prev.classList?.remove?.('is-focus-target');
  }
  const target = document.querySelector(sel);
  if (!target) return false;
  target.classList?.add?.('is-focus-target');
  target.scrollIntoView?.({behavior: 'smooth', block: 'center'});
  if (focusKey === 'subscribe') target.focus?.({preventScroll: true});
  return true;
}

function syncCompanionUrlState() {
  if (typeof page === 'undefined' || page !== 'companion' || !companionCache.activeDetail) return;
  const cid = companionCache.activeDetail.id;
  const hasTaskFilter = Boolean(companionCache.uiState.query.trim() || (companionCache.uiState.filter && companionCache.uiState.filter !== 'all'));
  const nextRoute = {
    type: 'companion',
    id: cid,
    ...(hasTaskFilter || companionCache.activeTab === 'tasks' ? {tab: 'tasks'} : {}),
    ...(companionCache.uiState.query.trim() ? {q: companionCache.uiState.query.trim()} : {}),
    ...(companionCache.uiState.filter && companionCache.uiState.filter !== 'all' ? {f: companionCache.uiState.filter} : {}),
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

/* ---------- Clipboard & Compact Text Helpers ---------- */

async function copyCompanionText(text, successMsg = '已复制到剪贴板') {
  if (!text) return false;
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
  if (typeof toast === 'function') {
    toast(copied ? successMsg : '浏览器限制自动复制，请手动复制文本');
  }
  return copied;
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
  if (s.length > 26) s = s.slice(0, 25) + '…';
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
  if (/^Traceback\s*\(most recent call last\)/i.test(s)) {
    return extractBottomRootCause(s);
  }
  const ckMatch = s.match(/checkpoint-\d+/);
  if (status === 'prepared' || s.includes('尚未启动训练')) {
    const paren = s.match(/（[^）]*?(\d+\s*张表[^）]*)）/);
    return paren ? `配置已就绪，待上 GPU 启动（${paren[1]}）` : '配置与脚本已就绪，尚未启动训练';
  }
  if (status === 'completed' && ckMatch && s.includes('下游实验引用')) {
    return `已完成（产出权重 ${ckMatch[0]}）`;
  }
  const specParen = s.match(/（(\d+\s*张表[^）]+)）$/);
  if (specParen && status === 'configured') {
    return `配方就绪（${specParen[1]}）`;
  }
  if (s.length > 82) s = s.slice(0, 81) + '…';
  return s;
}

/* ---------- Global Unified Outlets Pool & Smart 2-Preset Subscription ---------- */

function buildUnifiedOutletsPool(outletsPayload) {
  const src = outletsPayload || companionCache.outlets || {};
  const list = [];
  const seen = new Set();
  const push = item => {
    if (!item || !item.id) return;
    const id = String(item.id).trim();
    if (!id || id === 'workspace' || seen.has(id)) return;
    seen.add(id);
    const isGroup = Boolean(item.is_group || item.chat_type === 'group');
    const kind = item.kind || (id.startsWith('conversation:') ? 'conversation' : 'channel');
    let label = String(item.label || id).trim();
    if (kind === 'conversation' && !/^(?:👤|💬|📢)/u.test(label)) {
      label = isGroup ? `💬 ${label}` : `👤 ${label}`;
    } else if (isGroup && !/^(?:👤|💬|📢)/u.test(label)) {
      label = `📢 ${label}`;
    } else if (!isGroup && !/^(?:👤|💬|📢)/u.test(label)) {
      label = `👤 ${label}`;
    }
    list.push({
      id,
      kind,
      label,
      is_group: isGroup,
      owner: String(item.owner || ''),
      destination: String(item.destination || ''),
      chat_type: item.chat_type || (isGroup ? 'group' : 'p2p'),
      project: item.project || '',
    });
  };

  const isBlankCc = item => Boolean(
    (item?.cc_connect || item?.kind === 'cc_connect' || item?.adapter_kind === 'cc_connect')
    && !String(item?.destination ?? '').trim()
  );

  if (Array.isArray(src.outlets)) {
    for (const o of src.outlets) {
      if (!isBlankCc(o)) push(o);
    }
    return list;
  }
  if (Array.isArray(src.channels)) {
    for (const ch of src.channels) {
      if (!isBlankCc(ch)) push({...ch, kind: ch?.kind || 'channel'});
    }
  } else if (src.channels && typeof src.channels === 'object') {
    for (const [id, ch] of Object.entries(src.channels)) {
      if (!isBlankCc(ch)) push({id, label: ch?.label || id, kind: 'channel', is_group: Boolean(ch?.is_group)});
    }
  }
  if (src.channel_configs && typeof src.channel_configs === 'object') {
    for (const [id, ch] of Object.entries(src.channel_configs)) {
      if (!isBlankCc(ch)) push({id, label: ch?.label || id, kind: 'channel', is_group: Boolean(ch?.is_group)});
    }
  }
  return list;
}

function extractOriginRouteInfo(rawPayload) {
  const p = normalizePayloadShape(rawPayload);
  const rawOrigin = String(
    p.origin_route
    || p.timeline?.origin_route
    || p.companion?.origin_route
    || (p.active_run?.notification_conversation_id ? `conversation:${p.active_run.notification_conversation_id}` : '')
    || ''
  ).trim();
  const originRoute = rawOrigin === 'workspace' ? '' : rawOrigin;
  const originLabel = String(
    p.origin_outlet_label
    || p.timeline?.origin_outlet_label
    || p.companion?.origin_outlet_label
    || ''
  ).trim();
  const originIsGroup = Boolean(/:oc_|^oc_|:root:|:thread:/.test(originRoute));
  return {originRoute, originLabel, originIsGroup};
}

function resolveOutletLabel(routeId, outletsPayload = null, fallbackLabel = '') {
  if (routeId === 'workspace') return '';
  const cleanFallback = String(fallbackLabel || '')
    .replace(/^(?:核心看护|仅止损与里程碑|个人全程看护|仅重大异常与最优捷报)\s*·\s*/, '')
    .trim();
  if (!routeId) return cleanFallback;
  const pool = buildUnifiedOutletsPool(outletsPayload || companionCache.outlets);
  const hit = pool.find(o => o.id === routeId);
  if (hit) return hit.label;
  const subMeta = companionCache.dialogMeta?.['companion-sub'];
  if (subMeta?.originRoute && subMeta.originRoute === routeId && subMeta.originLabel) {
    return subMeta.originLabel;
  }
  if (cleanFallback) return cleanFallback;
  if (typeof outletLabel === 'function') {
    const lbl = outletLabel(routeId);
    if (lbl && lbl !== '平台通知区') return lbl;
  }
  return routeId;
}

function pickSmartSubscriptionDefault(outletsPayload, owner = '', existingSub = null, opts = {}) {
  const src = outletsPayload || companionCache.outlets || {};
  const pool = buildUnifiedOutletsPool(src);
  const ownerClean = String(owner || '').trim();
  const ownerDefaults = src.owner_defaults && typeof src.owner_defaults === 'object' ? src.owner_defaults : {};
  const originRoute = opts.originRoute && opts.originRoute !== 'workspace' ? String(opts.originRoute).trim() : '';
  const hasAnyOutlets = pool.length > 0 || Boolean(originRoute);

  // 1. Respect explicit existing active subscription
  if (existingSub && existingSub.route && existingSub.route !== 'workspace') {
    const matched = pool.find(o => o.id === existingSub.route);
    const isGroup = Boolean(matched ? matched.is_group : (existingSub.is_group || (originRoute === existingSub.route && opts.originIsGroup) || /:oc_|^oc_|:root:|:thread:/.test(existingSub.route)));
    return {
      route: existingSub.route,
      preset: isGroup ? 'stop_loss' : (existingSub.preset === 'stop_loss' ? 'stop_loss' : 'core'),
      morning_digest: existingSub.morning_digest !== false,
      isGroup,
      hasOutlets: true,
    };
  }

  // 2. Owner default p2p DM from backend owner_defaults
  const ownerDef = (ownerClean && ownerDefaults[ownerClean])
    || (ownerClean && Object.entries(ownerDefaults).find(([k]) => k.toLowerCase() === ownerClean.toLowerCase())?.[1]);
  if (ownerDef && ownerDef.route) {
    const defHit = pool.find(o => o.id === ownerDef.route);
    const isGroup = Boolean(defHit?.is_group);
    return {
      route: ownerDef.route,
      preset: isGroup ? 'stop_loss' : 'core',
      morning_digest: existingSub?.morning_digest !== false,
      isGroup,
      hasOutlets: true,
    };
  }

  // 3. Match owner's p2p conversation/channel in unified outlets pool
  const ownerDm = ownerClean
    ? pool.find(o => !o.is_group && o.owner && o.owner.toLowerCase() === ownerClean.toLowerCase())
    : null;
  if (ownerDm) {
    return {
      route: ownerDm.id,
      preset: 'core',
      morning_digest: existingSub?.morning_digest !== false,
      isGroup: false,
      hasOutlets: true,
    };
  }

  // 4. If topic carries an origin_route (the Feishu chat where it was initiated), default to it
  if (originRoute) {
    const origHit = pool.find(o => o.id === originRoute);
    const isGroup = Boolean(origHit ? origHit.is_group : (opts.originIsGroup || /:oc_|^oc_|:root:|:thread:/.test(originRoute)));
    return {
      route: originRoute,
      preset: isGroup ? 'stop_loss' : 'core',
      morning_digest: existingSub?.morning_digest !== false,
      isGroup,
      hasOutlets: true,
    };
  }

  // 5. Any available p2p DM in unified outlets pool
  const firstDm = pool.find(o => !o.is_group);
  if (firstDm) {
    return {
      route: firstDm.id,
      preset: 'core',
      morning_digest: existingSub?.morning_digest !== false,
      isGroup: false,
      hasOutlets: true,
    };
  }

  // 6. First available group/channel outlet (auto-locked to stop_loss!)
  if (pool.length > 0) {
    return {
      route: pool[0].id,
      preset: pool[0].is_group ? 'stop_loss' : 'core',
      morning_digest: existingSub?.morning_digest !== false,
      isGroup: pool[0].is_group,
      hasOutlets: true,
    };
  }

  // 7. No captured Feishu session or configured channel yet — NEVER invent blank destination=""!
  return {
    route: '',
    preset: 'core',
    morning_digest: true,
    isGroup: false,
    hasOutlets: hasAnyOutlets,
  };
}

function renderUnifiedOutletOptionsHTML(outletsPayload, selectedRoute = '', allowMuteOption = true, opts = {}) {
  const pool = buildUnifiedOutletsPool(outletsPayload);
  const originRoute = opts.originRoute && opts.originRoute !== 'workspace' ? String(opts.originRoute).trim() : '';
  const options = [];

  if (originRoute) {
    const originHit = pool.find(o => o.id === originRoute);
    const originIsGroup = Boolean(originHit ? originHit.is_group : (opts.originIsGroup || /:oc_|^oc_|:root:|:thread:/.test(originRoute)));
    const rawDesc = String(opts.originLabel || originHit?.label || '')
      .replace(/^(?:💬|👤|📢)\s*/u, '')
      .replace(/^原发起会话(?:（.*?）)?\s*(?:·\s*)?/, '')
      .trim();
    const originText = (rawDesc && rawDesc !== originRoute)
      ? `💬 原发起会话（原出口 · ${rawDesc}）`
      : '💬 原发起会话（原出口）';
    const sel = selectedRoute === originRoute ? ' selected' : '';
    options.push(`<option value="${esc(originRoute)}" data-is-group="${originIsGroup ? 'true' : 'false'}"${sel}>${esc(originText)}</option>`);
  }

  if (!pool.length && !originRoute) {
    const emptySel = selectedRoute === '__mute__' ? '' : ' selected';
    options.push(`<option value=""${emptySel} disabled>暂无可用飞书出口（请点击右侧配置新出口或发「绑定」）</option>`);
    if (allowMuteOption) {
      const muteSel = selectedRoute === '__mute__' ? ' selected' : '';
      options.push(`<option value="__mute__"${muteSel}>关闭飞书推送（仅在网页看板查看）</option>`);
    }
    return options.join('');
  }

  const hasSelected = selectedRoute === originRoute || pool.some(o => o.id === selectedRoute);
  for (const o of pool) {
    if (o.id === originRoute) continue;
    const sel = o.id === selectedRoute ? ' selected' : '';
    options.push(`<option value="${esc(o.id)}" data-is-group="${o.is_group ? 'true' : 'false'}"${sel}>${esc(o.label)}</option>`);
  }
  if (selectedRoute && selectedRoute !== '__mute__' && selectedRoute !== 'workspace' && !hasSelected) {
    const savedIsGroup = /:oc_|^oc_|:root:|:thread:/.test(selectedRoute);
    options.push(`<option value="${esc(selectedRoute)}" data-is-group="${savedIsGroup ? 'true' : 'false'}" selected>${esc(selectedRoute)}（已保存出口）</option>`);
  }
  if (allowMuteOption) {
    const muteSel = selectedRoute === '__mute__' ? ' selected' : '';
    options.push(`<option value="__mute__"${muteSel}>关闭飞书推送（仅在网页看板查看）</option>`);
  }
  return options.join('');
}

function renderOutletBuilderBots(prefix, outletsPayload = null) {
  const src = outletsPayload || companionCache.outlets || {};
  const bots = Array.isArray(src.cc_connect?.bots) ? src.cc_connect.bots : [];
  const feishuFirst = [...bots].sort((a, b) => {
    const aFeishu = ['feishu', 'lark'].includes(String(a?.platform || '').toLowerCase()) ? 0 : 1;
    const bFeishu = ['feishu', 'lark'].includes(String(b?.platform || '').toLowerCase()) ? 0 : 1;
    if (aFeishu !== bFeishu) return aFeishu - bFeishu;
    return (a?.selectable === false ? 1 : 0) - (b?.selectable === false ? 1 : 0);
  });
  const primaryBot = feishuFirst.find(b => b && b.selectable !== false) || feishuFirst[0] || null;
  const botHintEl = $(`${prefix}-bot-hint`);
  if (botHintEl) {
    botHintEl.textContent = primaryBot ? (primaryBot.project || primaryBot.label || 'research-bot') : '本机飞书机器人';
  }
  const noCcEl = $(`${prefix}-no-cc-hint`);
  const botSelect = $(`${prefix}-new-bot`);
  const hasSelectableBot = feishuFirst.some(b => b && b.selectable !== false);
  if (noCcEl) {
    noCcEl.hidden = hasSelectableBot || Boolean(src.cc_connect?.configured && bots.length > 0);
  }
  if (botSelect) {
    if (!feishuFirst.length) {
      botSelect.innerHTML = `<option value="">未检测到已接入的 cc-connect 机器人</option>`;
    } else {
      const primaryKey = primaryBot && primaryBot.selectable !== false
        ? JSON.stringify({project: primaryBot.project, platform: primaryBot.platform})
        : '';
      botSelect.innerHTML = feishuFirst.map(b => {
        const key = JSON.stringify({project: b.project, platform: b.platform});
        const sel = key === primaryKey ? ' selected' : '';
        const dis = b.selectable === false ? ' disabled' : '';
        const lbl = b.label || `${b.project} (${b.platform})`;
        return `<option value="${esc(key)}"${sel}${dis}>${esc(lbl)}${b.selectable === false ? '（重复歧义）' : ''}</option>`;
      }).join('');
    }
  }
}

function setDialogStatusBanner(prefix, kind, message = '') {
  const el = prefix === 'companion-sub' ? $('companion-sub-test-status') : $(`${prefix}-outlet-status`);
  if (!el) return;
  if (!message) {
    el.hidden = true;
    el.textContent = '';
    el.className = 'topic-test-status';
    return;
  }
  el.className = `topic-test-status ${kind === 'success' ? 'is-success' : 'is-error'}`;
  el.textContent = message;
  el.hidden = false;
}

function syncSubscriptionDialogState(prefix, outletsPayload = null) {
  const selectEl = $(`${prefix}-outlet`);
  const coreRadio = $(`${prefix}-preset-core`);
  const stopRadio = $(`${prefix}-preset-stoploss`);
  const groupHint = $(`${prefix}-group-hint`);
  const bindGuide = $(`${prefix}-bind-guide`);
  const presetsBox = $(`${prefix}-presets`);
  const pool = buildUnifiedOutletsPool(outletsPayload || companionCache.outlets);
  const meta = companionCache.dialogMeta?.[prefix] || {};
  const hasAnyOutlets = pool.length > 0 || Boolean(meta.originRoute);
  if (bindGuide) bindGuide.hidden = hasAnyOutlets;
  if (!selectEl) return;

  const val = selectEl.value;
  const matched = pool.find(o => o.id === val);
  const selectedOpt = selectEl.selectedOptions?.[0];
  const isOriginGroup = Boolean(meta.originRoute && val === meta.originRoute && meta.originIsGroup);
  const isGroup = Boolean(
    matched
      ? matched.is_group
      : (selectedOpt?.dataset?.isGroup === 'true' || isOriginGroup || /:oc_|^oc_|:root:|:thread:/.test(val))
  );
  const isMuted = !val || val === '__mute__';

  if (isGroup) {
    if (stopRadio) { stopRadio.disabled = false; stopRadio.checked = true; }
    if (coreRadio) { coreRadio.checked = false; coreRadio.disabled = true; }
    if (groupHint) groupHint.hidden = false;
  } else {
    if (coreRadio) coreRadio.disabled = isMuted;
    if (stopRadio) stopRadio.disabled = isMuted;
    if (!isMuted && !coreRadio?.checked && !stopRadio?.checked && coreRadio) {
      coreRadio.checked = true;
    }
    if (groupHint) groupHint.hidden = true;
  }

  if (presetsBox?.querySelectorAll) {
    for (const card of presetsBox.querySelectorAll('[data-preset-card]')) {
      const k = card.dataset.presetCard;
      const checked = k === 'core' ? Boolean(coreRadio?.checked) : Boolean(stopRadio?.checked);
      card.classList?.toggle?.('is-selected', checked && !isMuted);
      card.classList?.toggle?.('is-disabled', isMuted || (k === 'core' && isGroup));
    }
  }
}

/* ---------- Companion Tasks, Dedup & Rerun Checklist Helpers ---------- */

function normalizeCompanionTasks(c) {
  if (!c) return [];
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
        short_shard_name: sh.name,
        status: sh.status || 'pending',
        five_state: sh.five_state || '',
        state_label: sh.state_label || '',
        stopped_seconds: sh.stopped_seconds || 0,
        status_detail: sh.status_detail || '',
        root_cause: sh.root_cause || '',
        log_tail: normalizeLogTailText(sh.log_tail),
        rerun_hint: sh.rerun_hint || '',
        recipe_diff: Array.isArray(sh.recipe_diff) ? sh.recipe_diff : [],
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
    five_state: r.five_state || '',
    state_label: r.state_label || '',
    stopped_seconds: r.stopped_seconds || 0,
    status_detail: r.status_detail || Object.entries(r.metrics || {}).map(([k, v]) => `${k}=${v}`).join(' · '),
    metrics: r.metrics || null,
    metric_text: r.metric_text || '',
    delta_vs_baseline: r.delta_vs_baseline || r.metric_delta_text || '',
    recipe_diff: Array.isArray(r.recipe_diff) ? r.recipe_diff : [],
    root_cause: r.root_cause || '',
    log_tail: normalizeLogTailText(r.log_tail),
    rerun_hint: r.rerun_hint || '',
    is_champion: Boolean(r.is_champion),
    is_regressed: Boolean(r.is_regressed),
    is_latest_completion: Boolean(r.is_latest_completion),
    is_skipped_hint: false,
    is_nested_shard: false,
    row_count: r.row_count != null ? r.row_count : null,
    smoke_row_count: null,
    output_path: r.output_path || '',
    input_path: r.input_path || '',
    idle_seconds: r.idle_seconds || 0,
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
    five_state: sh.five_state || '',
    state_label: sh.state_label || '',
    stopped_seconds: sh.stopped_seconds || 0,
    status_detail: sh.status_detail || '',
    recipe_diff: Array.isArray(sh.recipe_diff) ? sh.recipe_diff : [],
    root_cause: sh.root_cause || '',
    log_tail: normalizeLogTailText(sh.log_tail),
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
  if (!baseRounds.length && !nestedShards.length && snap.mode === 'training_dir') {
    const rootPath = c.path || snap.root_path || '';
    const delivPath = snap.deliverables?.[0]?.path || rootPath;
    return [{
      name: snap.leaf_name || (rootPath ? rootPath.split('/').filter(Boolean).pop() : c.title || 'training_job'),
      short_shard_name: snap.leaf_name || c.title || 'training_job',
      status: c.overall_status || snap.overall_status || 'running',
      five_state: snap.five_state || '',
      state_label: snap.state_label || '',
      stopped_seconds: snap.stopped_seconds || 0,
      status_detail: snap.summary_line || c.headline || '',
      metrics: snap.metrics || null,
      recipe_diff: Array.isArray(snap.recipe_diff) ? snap.recipe_diff : [],
      root_cause: snap.root_cause || '',
      log_tail: normalizeLogTailText(snap.log_tail),
      is_latest_completion: (c.overall_status || snap.overall_status) === 'completed',
      is_nested_shard: false,
      row_count: snap.metrics?.processed_rows ?? null,
      output_path: delivPath,
      updated_at: c.last_activity_at || null,
      stages: {},
    }];
  }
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
    if (f === 'attention') return ['incomplete', 'failed', 'stalled', 'waiting_primary', 'degraded'].includes(t.status);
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
  if (!c) return '';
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
        ['超时无更新（已停摆，建议先核对进程与日志）', shards.filter(s => s.status === 'stalled')],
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
      return `# 需排查项：${scopeLane.label}（${extractBottomRootCause(scopeLane.diagnosis || scopeLane.status)}）\n# 目录：${dirPath}`;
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
  const snap = c?.snapshot || {};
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
      : (typeof t.smoke_row_count === 'number' ? `<span class="muted">冒烟 ${Number(t.smoke_row_count).toLocaleString()} 条</span>` : (t.metric_text ? `<strong>${esc(t.metric_text)}</strong>` : '<span class="muted">—</span>'));

    const pathCell = t.output_path
      ? `<div class="companion-table-path-cell">
          <code title="${esc(t.output_path)}">${esc(t.output_path)}</code>
          <button type="button" class="btn-ghost companion-mini-btn" data-companion-copy="${esc(t.output_path)}" data-companion-copy-label="已复制 ${esc(t.name)} 结果路径">复制路径</button>
        </div>`
      : `<span class="muted">${t.status === 'running' ? '运行中' : '暂无产物'}</span>`;

    const shortDetail = conciseReasonText(t.root_cause || t.status_detail, t.status);
    const timeVal = t.completed_at || t.updated_at;
    return `<tr class="${t.is_champion ? 'is-champion-row' : (t.is_latest_completion && !t.is_regressed ? 'is-latest-row' : '')}">
      <td style="width:28px"><input type="checkbox" data-companion-task-check="${esc(t.name)}" aria-label="选择 ${esc(t.name)}"${checked}></td>
      <td>
        <div class="companion-task-name-cell">
          <code>${esc(t.name)}</code>
          ${t.is_champion ? '<span class="companion-latest-pill">🏆 最优</span>' : ''}
          ${t.is_nested_shard ? '<span class="companion-readonly-chip">子分片</span>' : ''}
          ${t.is_latest_completion && !t.is_champion ? `<span class="${t.is_regressed ? 'companion-warn-chip' : 'companion-latest-pill'}">${t.is_regressed ? '最新掉点' : '最新完成'}</span>` : ''}
          ${t.is_skipped_hint ? '<span class="companion-warn-chip">疑似跳号</span>' : ''}
        </div>
      </td>
      <td>
        <div class="companion-status-cell">
          ${companionStatusBadge(t.status, {fiveState: t.five_state, stateLabel: t.state_label, stoppedSeconds: t.stopped_seconds})}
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
            <th>指标 / 数据量</th>
            <th>结果路径</th>
            <th>时间</th>
          </tr>
        </thead>
        <tbody>${rowsHTML}</tbody>
      </table>
    </div>`;

  return {isBatch, totalCount: counts.all, query: ui.query, actionsHTML, chipsHTML, resultsHTML};
}

function companionTaskMatrixSectionHTML(c) {
  const parts = companionTaskMatrixPartsHTML(c);
  if (!parts) return '';
  return `<section id="companion-task-matrix-section" class="companion-tasks-tab-wrap">
    <div class="companion-filter-bar">
      <input type="search" id="companion-task-search" value="${esc(parts.query)}" placeholder="搜任务名（支持空格多词筛选与勾选批量复制路径）" aria-label="筛选任务">
      <div class="companion-summary-actions" id="companion-summary-actions">${parts.actionsHTML}</div>
    </div>
    <div class="companion-filter-chips" id="companion-filter-chips" style="margin-bottom:8px">${parts.chipsHTML}</div>
    <div id="companion-matrix-results">${parts.resultsHTML}</div>
  </section>`;
}

/* ---------- Stage / Pipeline Interactive SVG Graph (Expandable in L3) ---------- */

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
        ${filterQuery ? `<button type="button" class="btn-ghost companion-mini-btn" data-companion-filter-lane="${esc(filterQuery)}">在全部任务中筛选 →</button>` : ''}
      </div>
    </div>
    ${innerPills}
    ${refLine}
  </div>`;
}

function companionResearchGraphSectionHTML(c) {
  const rawRG = c?.snapshot?.research_graph;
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
  const ROUND_PAD_X = 12, ROUND_HEAD_H = 38, ROUND_PAD_BOTTOM = 12;
  const LANE_LABEL_W = isCompactSingleNode ? 0 : 172;
  const LANE_LABEL_GAP = isCompactSingleNode ? 0 : 10;
  const NODE_W = isCompactSingleNode ? 206 : 144, NODE_H = 52, COL_GAP = 42;
  const LANE_GAP = isTopic ? 14 : 10, ROUND_GAP = isTopic ? 54 : 68, MARGIN = 14;

  const hasMultiStageSkip = (rg.cross_edges || []).some(ce => {
    const i1 = visRounds.findIndex(r => r.id === ce.from_round);
    const i2 = visRounds.findIndex(r => r.id === ce.to_round);
    return i1 >= 0 && i2 >= 0 && (i2 - i1) > 1;
  });
  const TOP_OFFSET = hasMultiStageSkip ? 36 : MARGIN;

  let curX = MARGIN, maxCanvasH = 150;
  const roundBoxes = new Map(), laneBoxes = new Map(), nodeBoxes = new Map();
  const htmlParts = [], intraEdges = [];

  for (const r of visRounds) {
    const maxCols = Math.max(1, ...r.visLanes.map(ln => Math.max(1, ...(ln.nodes || []).map((nd, idx) => (nd.col ?? idx) + 1))));
    const nodesW = maxCols * NODE_W + Math.max(0, maxCols - 1) * COL_GAP;
    const roundW = ROUND_PAD_X * 2 + (LANE_LABEL_W ? LANE_LABEL_W + LANE_LABEL_GAP : 0) + nodesW;
    const lanesH = r.visLanes.length * NODE_H + Math.max(0, r.visLanes.length - 1) * LANE_GAP;
    const roundH = ROUND_HEAD_H + 10 + lanesH + ROUND_PAD_BOTTOM;
    const rx = curX, ry = TOP_OFFSET;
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
        const nx = nodeBaseX + col * (NODE_W + COL_GAP), ny = ly;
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
  const selId = selectedInfo?.lane?.id || '', refId = refInfo?.lane?.id || '';

  for (const e of intraEdges) {
    const a = nodeBoxes.get(e.from), b = nodeBoxes.get(e.to);
    if (!a || !b) continue;
    const x1 = a.x + a.w, y1 = a.y + a.h / 2, x2 = b.x - 3, y2 = b.y + b.h / 2, mx = (x1 + x2) / 2;
    const active = e.laneId === selId || e.laneId === refId;
    const kind = e.kind || 'normal';
    svgPaths.push(`<path class="cgraph-edge is-${esc(kind)} ${active ? 'is-active' : ''}" d="M${x1} ${y1} C${mx} ${y1},${mx} ${y2},${x2} ${y2}" marker-end="url(#cgraph-arrow-${esc(kind)})"/>`);
  }

  for (const ce of (rg.cross_edges || [])) {
    const rFrom = roundBoxes.get(ce.from_round), rTo = roundBoxes.get(ce.to_round);
    if (!rFrom || !rTo) continue;
    const lFrom = laneBoxes.get(ce.from_lane), lTo = laneBoxes.get(ce.to_lane);
    if (!lFrom || !lTo) continue;
    const kind = ce.kind || 'progression';
    const active = ce.from_lane === selId || ce.to_lane === selId;
    const dimCls = selId && !active ? 'is-dim' : '';

    if (ce.from_round === ce.to_round && lFrom.lastNodeId && lTo.firstNodeId && nodeBoxes.has(lFrom.lastNodeId) && nodeBoxes.has(lTo.firstNodeId)) {
      const nb1 = nodeBoxes.get(lFrom.lastNodeId), nb2 = nodeBoxes.get(lTo.firstNodeId);
      const goingDown = nb2.y > nb1.y;
      const adjacent = goingDown && (nb2.y - (nb1.y + nb1.h)) <= (LANE_GAP + 8);
      if (adjacent) {
        const cx = nb1.x + nb1.w / 2, y1 = nb1.y + nb1.h, y2 = nb2.y - 3;
        svgPaths.push(`<path class="cgraph-edge is-${esc(kind)} ${active ? 'is-active' : dimCls}" d="M${cx} ${y1} L${cx} ${y2}" marker-end="url(#cgraph-arrow-${esc(kind)})"/>`);
      } else {
        const xR = nb1.x + nb1.w, y1 = nb1.y + nb1.h / 2, y2 = nb2.y + nb2.h / 2, arcX = xR + 18;
        svgPaths.push(`<path class="cgraph-edge is-${esc(kind)} ${active ? 'is-active' : dimCls}" d="M${xR} ${y1} C${arcX} ${y1},${arcX} ${y2},${xR + 3} ${y2}" marker-end="url(#cgraph-arrow-${esc(kind)})"/>`);
      }
      continue;
    }

    let x1, y1, x2, y2;
    if (isCompactSingleNode && lFrom?.lastNodeId && lTo?.firstNodeId && nodeBoxes.has(lFrom.lastNodeId) && nodeBoxes.has(lTo.firstNodeId)) {
      const nb1 = nodeBoxes.get(lFrom.lastNodeId), nb2 = nodeBoxes.get(lTo.firstNodeId);
      x1 = nb1.x + nb1.w; y1 = nb1.y + nb1.h / 2; x2 = nb2.x - 3; y2 = nb2.y + nb2.h / 2;
    } else {
      x1 = rFrom.x + rFrom.w; y1 = lFrom ? (lFrom.y + lFrom.h / 2) : (rFrom.y + 70);
      x2 = rTo.x - 3; y2 = lTo ? (lTo.y + lTo.h / 2) : (rTo.y + 70);
    }
    const mx = (x1 + x2) / 2;
    const isMultiStageSkip = (x2 - x1) > (ROUND_GAP + NODE_W * 0.8);
    if (isMultiStageSkip) {
      svgPaths.push(`<path class="cgraph-edge is-${esc(kind)} ${active ? 'is-active' : dimCls}" d="M${x1} ${y1} C${x1 + 36} 4,${x2 - 36} 4,${x2} ${y2}" marker-end="url(#cgraph-arrow-${esc(kind)})"/>`);
    } else {
      svgPaths.push(`<path class="cgraph-edge is-${esc(kind)} ${active ? 'is-active' : dimCls}" d="M${x1} ${y1} C${mx} ${y1},${mx} ${y2},${x2} ${y2}" marker-end="url(#cgraph-arrow-${esc(kind)})"/>`);
    }
  }

  const totalTasks = rg.rounds.reduce((acc, r) => acc + (r.task_names?.length || 0), 0);
  const groupedCount = rg.rounds.reduce((acc, r) => acc + (r.lanes?.length || 0), 0);
  const canExpand = totalTasks > groupedCount;
  const contentEl = typeof $ === 'function' ? ($('companion-detail-content') || $('timeline-content')) : null;
  const measuredW = contentEl?.clientWidth ? (contentEl.clientWidth - 92) : 0;
  const availViewportW = measuredW > 360
    ? measuredW
    : ((typeof window !== 'undefined' && window.innerWidth)
        ? Math.min(1600, window.innerWidth - (window.innerWidth > 900 ? 224 : 0)) - 92
        : 1320);
  const autoZoom = totalCanvasW > availViewportW
    ? Math.max(0.88, Math.round((availViewportW / totalCanvasW) * 100) / 100)
    : 1;
  const zoom = gs.zoom === 'auto' ? autoZoom : Math.max(0.65, Math.min(1.25, Number(gs.zoom) || 1));
  const scaledW = Math.round(totalCanvasW * zoom), scaledH = Math.round(maxCanvasH * zoom);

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
          <button type="button" class="btn-ghost companion-mini-btn" data-companion-graph-zoom="auto" title="适应窗口宽度">${gs.zoom === 'auto' ? '适应' : `${Math.round(zoom * 100)}%`}</button>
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

/* ---------- Canonical 3-Layer Unified Topic View Model & Renderers ---------- */

function normalizePayloadShape(raw) {
  if (!raw || typeof raw !== 'object') return {companion: null, timeline: null, canonical_view: {}};
  // If raw is directly a companion item (e.g. unit test calling companionDetailHTML(item))
  if (raw.snapshot || raw.overall_status || String(raw.id || '').startsWith('companion-')) {
    if (!raw.companion && !raw.canonical_view && !raw.topic_kind) {
      return {
        topic_kind: 'companion',
        companion_id: raw.id,
        timeline_id: raw.timeline_id || '',
        companion: raw,
        timeline: null,
        runs: [],
        goals: raw.goals || [],
        outlets: companionCache.outlets,
        subscription: raw.subscription || null,
        canonical_view: raw.canonical_view || raw.snapshot?.canonical_view || {},
        topic_group: raw.topic_group || null,
        series_peers: raw.series_peers || raw.sibling_topics || [],
      };
    }
  }
  return raw;
}

function normalizeSpineChartSeries(rawSeries) {
  if (!Array.isArray(rawSeries)) return [];
  return rawSeries
    .map((s, sIdx) => {
      if (!s || !Array.isArray(s.points)) return null;
      const label = String(s.label || s.name || `metric_${sIdx + 1}`);
      const pts = [];
      s.points.forEach((pt, idx) => {
        if (Array.isArray(pt) && pt.length >= 2) {
          const px = Number(pt[0]);
          const py = Number(pt[1]);
          if (Number.isFinite(px) && Number.isFinite(py)) pts.push([px, py]);
        } else if (pt && typeof pt === 'object') {
          const rawX = pt.x ?? pt.step ?? pt.round ?? idx;
          const numX = Number(rawX);
          const px = Number.isFinite(numX) ? numX : idx;
          const py = Number(pt.y ?? pt.value);
          if (Number.isFinite(py)) pts.push([px, py]);
        }
      });
      return pts.length ? {label, name: label, points: pts} : null;
    })
    .filter(Boolean);
}

function buildUnifiedTopicModel(rawInput) {
  const p = normalizePayloadShape(rawInput);
  const c = p.companion || null;
  const snap = c?.snapshot || {};
  const tl = p.timeline || null;
  const cv = p.canonical_view || snap.canonical_view || {};
  const runs = Array.isArray(p.runs) ? p.runs : [];
  const activeRun = p.active_run || runs.find(r => r.id === tl?.active_run_id) || runs[0] || null;

  const companionId = p.companion_id || c?.id || tl?.companion_id || '';
  const timelineId = p.timeline_id || tl?.id || c?.timeline_id || '';
  const topicId = timelineId || companionId || activeRun?.id || p.topic_id || '';
  const sourceKind = companionId ? 'companion' : ((activeRun || runs.length || p.topic_kind === 'native_run') ? 'native_run' : 'timeline');
  const sourceBadge = p.source_badge || cv.source_badge || (sourceKind === 'companion' ? '外部目录 · 只读' : (sourceKind === 'native_run' ? '托管 Loop Run' : '待启动课题'));
  const title = tl?.title || c?.title || activeRun?.title || '课题详情';
  const owner = cv.owner || c?.owner || tl?.owner || activeRun?.created_by || runs[0]?.created_by || '';
  const goals = Array.isArray(p.goals) ? p.goals : [];
  const tags = Array.isArray(tl?.tags) ? tl.tags : (Array.isArray(c?.tags) ? c.tags : []);

  // Series / Evolution group pill
  let seriesInfo = null;
  const tg = p.topic_group || cv.topic_group || c?.topic_group;
  const peers = p.series_peers || p.sibling_topics || [];
  if (tg && (tg.total > 1 || tg.count > 1) && tg.tag) {
    seriesInfo = {tag: tg.tag, index: tg.index || 0, total: tg.total || tg.count};
  } else if (Array.isArray(peers) && peers.length > 1) {
    const skipSeriesTags = new Set(['外部伴随', 'companion', 'external', String(owner || '').trim().toLowerCase()]);
    const topicTag = tags.find(t => typeof t === 'string' && t.trim() && !skipSeriesTags.has(t.trim().toLowerCase())) || '';
    const tag = tg?.tag || peers[0]?.tag || topicTag || '';
    if (tag) seriesInfo = {tag, index: 0, total: peers.length};
  }

  // Single-leaf directory reroot self-healing prompt
  const spw = cv.suggested_parent_workspace || c?.suggested_parent_workspace || snap.suggested_parent_workspace || null;
  const suggestedParent = (spw && spw.path)
    ? {path: spw.path, siblingCount: Number(spw.sibling_count || spw.count || 2), label: spw.label || ''}
    : null;

  const allTasks = c ? normalizeCompanionTasks(c) : [];

  // 1. L1 Vitals & Anomalies (0-row collapse when completely healthy & finished!)
  const rawVitals = Array.isArray(cv.vitals)
    ? cv.vitals
    : (Array.isArray(cv.vitals?.units) ? cv.vitals.units : (Array.isArray(snap.vitals) ? snap.vitals : null));

  const vitals = [];
  const seenVitals = new Set();
  const pushVital = v => {
    if (!v) return;
    const key = `${v.name || 'topic'}::${v.five_state || ''}::${v.root_cause || ''}`;
    if (seenVitals.has(key)) return;
    seenVitals.add(key);
    const fs = inferFiveState(v.status || v.five_state, {
      fiveState: v.five_state,
      stoppedSeconds: v.stopped_seconds,
      validRate: v.valid_rate,
    });
    if (fs === 'completed') return;
    const prog = v.progress || {};
    const stepPct = v.progress_pct != null
      ? Number(v.progress_pct)
      : (prog.pct != null ? Number(prog.pct) : (prog.step && prog.max_steps ? Math.min(100, (prog.step / prog.max_steps) * 100) : null));
    let progTxt = v.progress_text || prog.throughput_text || '';
    if (!progTxt && prog.step != null) {
      progTxt = `step ${prog.step}${prog.max_steps ? '/' + prog.max_steps : ''}${prog.loss != null ? ' · loss ' + prog.loss : ''}`;
    }
    const etaTxt = v.eta_text || prog.eta_text || (prog.eta_seconds ? `ETA ${formatDurationCompact(prog.eta_seconds)}` : '');
    const normTail = normalizeLogTailText(v.log_tail);
    const rawCause = v.root_cause || v.diagnosis || v.message || '';
    const rootCause = rawCause ? extractBottomRootCause(rawCause, normTail) : '';
    const blockedCount = Number(v.blast_radius?.blocked_downstream_count ?? v.blocked_downstream_count ?? 0);
    const retryObj = v.auto_retry || v.retry_state;
    const retryLabel = typeof retryObj === 'string'
      ? retryObj
      : (retryObj?.label || (retryObj?.attempt ? `第 ${retryObj.attempt}/${retryObj.max_attempts || '?'} 次自动重试中` : ''));

    vitals.push({
      name: v.name || title,
      fiveState: fs,
      stateLabel: v.state_label || v.stopped_text || '',
      stoppedSeconds: Number(v.stopped_seconds || 0),
      progressPct: Number.isFinite(stepPct) ? Math.max(0, Math.min(100, stepPct)) : null,
      progressText: progTxt,
      etaText: etaTxt,
      rootCause,
      blockedCount,
      retryLabel,
      logTail: normTail,
      rerunHint: v.rerun_hint || '',
    });
  };

  if (rawVitals) {
    for (const v of rawVitals) pushVital(v);
  } else if (c) {
    const validRate = snap.valid_rate;
    const minValid = c.min_valid_rate || snap.min_valid_rate || 0.80;
    const anoms = [...(c.anomalies || []), ...(snap.anomalies || [])];
    if (validRate != null && Number(validRate) < minValid) {
      const pct = (Number(validRate) * 100).toFixed(1);
      const fbPct = (100 - Number(validRate) * 100).toFixed(1);
      pushVital({
        name: c.title || '质量护栏监控',
        five_state: 'degraded',
        state_label: `静默退化 (valid ${pct}%)`,
        root_cause: anoms[0]?.message || `有效率 ${pct}%（格式回退 ${fbPct}%），跌穿 ${Math.round(minValid * 100)}% 质量护栏`,
      });
    } else if (anoms.length) {
      const seenMsg = new Set();
      for (const a of anoms.slice(0, 3)) {
        if (!a?.message || seenMsg.has(a.message)) continue;
        seenMsg.add(a.message);
        const isDeg = /fallback|回退|valid|NaN|退化/i.test(a.kind || a.message);
        pushVital({
          name: a.target || c.title || '异常诊断',
          five_state: isDeg ? 'degraded' : (c.overall_status === 'running' ? 'slow' : 'stopped'),
          stopped_seconds: c.stopped_seconds || snap.stopped_seconds || 0,
          root_cause: a.message,
          log_tail: a.log_tail || snap.log_tail || '',
        });
      }
    }
    const hasPreparedDownstream = allTasks.filter(t => ['prepared', 'waiting_primary'].includes(t.status)).length;
    for (const t of allTasks) {
      if (t.is_batch_parent && allTasks.some(ch => ch.is_nested_shard && ch.parent_experiment === t.name)) continue;
      if (['running', 'incomplete', 'failed', 'stalled', 'degraded'].includes(t.status)) {
        const step = snap.metrics?.global_step, maxSteps = snap.metrics?.max_steps;
        const pct = (t.status === 'running' && step && maxSteps) ? (step / maxSteps) * 100 : null;
        const pText = (t.status === 'running' && step)
          ? `step ${step}${maxSteps ? '/' + maxSteps : ''}${snap.metrics?.latest_loss != null ? ' · loss ' + snap.metrics.latest_loss : ''}`
          : '';
        const isFault = ['incomplete', 'failed', 'stalled'].includes(t.status);
        const rerun = isFault ? buildCompanionRerunChecklist(c, null) : '';
        pushVital({
          name: t.short_shard_name || t.name,
          status: t.status,
          five_state: t.five_state,
          state_label: t.state_label,
          stopped_seconds: t.stopped_seconds,
          progress_pct: pct,
          progress_text: pText,
          root_cause: isFault ? (t.root_cause || conciseReasonText(t.status_detail, t.status)) : '',
          blocked_downstream_count: isFault ? hasPreparedDownstream : 0,
          log_tail: t.log_tail || '',
          rerun_hint: t.rerun_hint || (vitals.length === 0 ? rerun : ''),
        });
      }
      if (vitals.length >= 6) break;
    }
  } else if (activeRun) {
    if (['running', 'executing', 'waiting', 'decision', 'retrying'].includes(activeRun.status)) {
      pushVital({
        name: activeRun.title || activeRun.id,
        five_state: 'healthy',
        progress_text: p.progress?.text || activeRun.latest_progress || '平台托管推进中',
      });
    } else if (['fault', 'stale', 'waiting_user', 'approval', 'held'].includes(activeRun.status)) {
      pushVital({
        name: activeRun.title || activeRun.id,
        five_state: activeRun.status === 'fault' ? 'stopped' : 'slow',
        state_label: activeRun.status === 'fault' ? '节点执行失败' : '等待人工确认',
        root_cause: activeRun.user_action?.label || p.progress?.text || '',
      });
    }
  }

  // 2. North Star Bar (36px)
  const rawNS = cv.north_star || snap.north_star || null;
  let northStar = null;
  const validPathsText = c ? buildCompanionPathsOnlyText(filterCompanionTasks(allTasks, {query: '', filter: 'completed'}), null, allTasks) : '';

  if (rawNS && rawNS.mode !== 'empty') {
    const champ = rawNS.champion;
    const bp = rawNS.batch_output || rawNS.batch_progress;
    if (champ && champ.name) {
      const mName = champ.metric_name || champ.metric || '';
      const mVal = champ.metric_value ?? champ.value ?? '';
      const guardOk = champ.guardrail_ok ?? rawNS.guardrail?.ok ?? true;
      const rawGuardText = champ.guardrail_text || rawNS.guardrail?.label || (guardOk ? '✓ 达标' : '⚠ 越界');
      const guardText = String(rawGuardText).replace(/^(?:🟠\s*|🔴\s*)?护栏:\s*/, '').trim() || (guardOk ? '✓ 达标' : '⚠ 越界');
      const latest = rawNS.latest_completion || snap.latest_completion || c?.latest_completion;
      const regressed = Boolean((rawNS.latest_is_regressed || latest?.latest_is_regressed) && latest?.name && latest.name !== champ.name);
      northStar = {
        mode: 'research',
        championName: champ.name,
        metricDisplay: [mName, mVal].filter(x => x !== '' && x != null).join(' '),
        deltaDisplay: champ.delta_vs_baseline || '',
        guardrailOk: guardOk,
        guardrailText: guardText,
        copyPath: champ.output_path || rawNS.primary_copy_path || '',
        regressedLatestName: regressed ? latest.name : '',
      };
    } else if (bp) {
      const done = bp.done_shards ?? bp.completed_shards ?? 0;
      const total = bp.total_shards ?? allTasks.length;
      const rows = bp.processed_rows ?? 0;
      const rawVr = bp.valid_rate;
      const vrPct = rawVr != null ? (Number(rawVr) <= 1 ? Number(rawVr) * 100 : Number(rawVr)) : null;
      const minVrPct = bp.min_valid_rate != null ? (Number(bp.min_valid_rate) <= 1 ? Number(bp.min_valid_rate) * 100 : Number(bp.min_valid_rate)) : 80;
      const degraded = Boolean(bp.degraded || (vrPct != null && vrPct < minVrPct));
      const pathsJoin = Array.isArray(bp.copy_paths) && bp.copy_paths.length ? bp.copy_paths.join('\n') : (rawNS.primary_copy_path || validPathsText);
      northStar = {
        mode: 'batch',
        rowsDisplay: rows ? `${formatCompactCount(rows)}条` : `${done} 项已完成`,
        shardsDisplay: total ? `${done}/${total} 分片` : '',
        validRatePct: vrPct != null ? vrPct.toFixed(1) : null,
        degraded,
        copyPaths: pathsJoin,
      };
    } else if (rawNS.summary_text) {
      northStar = {mode: 'summary', text: rawNS.summary_text, copyPath: rawNS.primary_copy_path || ''};
    }
  } else if (c) {
    if (snap.mode === 'batch_shards' || (allTasks.length > 0 && allTasks.some(t => t.row_count != null) && !snap.champion)) {
      const stats = dedupCompanionRowStats(allTasks.filter(t => !t.is_nested_shard));
      const primStage = snap.primary_stage || 'full';
      const stg = (c.stage_summary || snap.stage_summary || {})[primStage];
      const total = stg
        ? ((stg.completed || 0) + (stg.running || 0) + (stg.stalled || 0) + (stg.incomplete || 0) + (stg.pending || 0))
        : (allTasks.filter(t => !t.is_nested_shard).length);
      const done = stg ? (stg.completed || 0) : stats.completedCount;
      const rows = snap.metrics?.processed_rows ?? stats.totalRows;
      const rawVr = snap.valid_rate;
      const vrPct = rawVr != null ? (Number(rawVr) <= 1 ? Number(rawVr) * 100 : Number(rawVr)) : null;
      const minVrPct = (c.min_valid_rate || snap.min_valid_rate || 0.80) * 100;
      if (total > 0 || rows > 0) {
        northStar = {
          mode: 'batch',
          rowsDisplay: rows ? `${formatCompactCount(rows)}条` : `${done} 项产出`,
          shardsDisplay: total ? `${done}/${total} ${snap.mode === 'batch_shards' ? '分片' : '任务'}` : '',
          validRatePct: vrPct != null ? vrPct.toFixed(1) : null,
          degraded: vrPct != null && vrPct < minVrPct,
          copyPaths: validPathsText || c.latest_completion?.output_path || snap.latest_completion?.output_path || '',
        };
      }
    } else if (snap.champion || c.latest_completion || snap.latest_completion || snap.deliverables?.length) {
      const champ = snap.champion || c.latest_completion || snap.latest_completion || {
        name: snap.deliverables[0].label,
        output_path: snap.deliverables[0].path,
      };
      if (champ?.name) {
        northStar = {
          mode: 'research',
          championName: champ.name,
          metricDisplay: champ.metric_text || (champ.row_count ? `${formatCompactCount(champ.row_count)}条` : (snap.summary_line || '')),
          deltaDisplay: champ.delta_vs_baseline || '',
          guardrailOk: vitals.every(v => v.fiveState !== 'degraded'),
          guardrailText: vitals.every(v => v.fiveState !== 'degraded') ? '✓ 达标' : '🟠 需复核',
          copyPath: champ.output_path || '',
          regressedLatestName: '',
        };
      }
    }
  } else if (p.progress?.text && (activeRun || runs.length)) {
    northStar = {mode: 'summary', text: p.progress.text, copyPath: ''};
  }

  // 3. L2 Up Next + Top-5 Recent Task Wave
  const rawNext = cv.up_next || snap.up_next || null;
  let upNext = null;
  if (rawNext && (rawNext.title || rawNext.script_path || rawNext.gate)) {
    const gate = rawNext.gate || null;
    const isGate = Boolean(gate || rawNext.kind === 'native_gate' || rawNext.kind === 'pre_burn_gate');
    const idleSec = Number(rawNext.idle_seconds || 0);
    const launcherScript = String(rawNext.launcher_script || '').trim();
    const scriptPath = rawNext.launcher_path || rawNext.script_path || launcherScript || '';
    let derivedCopyCmd = rawNext.rerun_hint || '';
    if (!derivedCopyCmd && scriptPath) {
      if (launcherScript) {
        const suffix = '/' + launcherScript;
        const unitDir = scriptPath.endsWith(suffix) ? scriptPath.slice(0, -suffix.length) : (c?.path || '');
        derivedCopyCmd = unitDir ? `cd ${shellQuoteSingle(unitDir)} && bash ${shellQuoteSingle(launcherScript)}` : `bash ${shellQuoteSingle(launcherScript)}`;
      } else if (/\.(?:sh|bash)$/i.test(scriptPath)) {
        const slashIdx = scriptPath.lastIndexOf('/');
        const unitDir = slashIdx > 0 ? scriptPath.slice(0, slashIdx) : (c?.path || '');
        const baseScr = slashIdx >= 0 ? scriptPath.slice(slashIdx + 1) : scriptPath;
        derivedCopyCmd = unitDir ? `cd ${shellQuoteSingle(unitDir)} && bash ${shellQuoteSingle(baseScr)}` : `bash ${shellQuoteSingle(scriptPath)}`;
      }
    }
    const isGatePaused = Boolean(gate && (gate.paused || gate.can_pause === false || activeRun?.status === 'paused'));
    upNext = {
      kind: isGate ? 'native_gate' : (idleSec >= 7200 || rawNext.kind === 'prepared_idle' || rawNext.kind === 'prepared_script' ? 'prepared_idle' : 'planned'),
      title: rawNext.title || scriptPath || '待启动实验',
      rationale: rawNext.rationale || rawNext.why_pivoted || '',
      recipeDiff: Array.isArray(rawNext.recipe_diff) ? rawNext.recipe_diff : [],
      scriptPath,
      idleText: rawNext.idle_text || (idleSec >= 7200 ? `已就绪静置 ${formatDurationCompact(idleSec)}` : ''),
      gate: gate ? {
        runId: gate.run_id || activeRun?.id || '',
        hookFiring: gate.hook_firing || '',
        paused: isGatePaused,
        canPause: !isGatePaused && gate.can_pause !== false,
        remainingText: isGatePaused
          ? '⏸ 已暂停拦截（待手动放行）'
          : (gate.remaining_seconds != null ? `${Math.max(1, Math.ceil(gate.remaining_seconds / 60))}m 软闸门倒计时` : '15m 软闸门待放行'),
      } : null,
      copyCmd: derivedCopyCmd,
    };
  } else if (c) {
    const prepTask = allTasks.find(t => t.status === 'prepared');
    if (prepTask) {
      const rootPath = (c.path || snap.root_path || '').replace(/\/$/, '');
      const dirPath = prepTask.output_path || (rootPath ? `${rootPath}/${prepTask.name}` : prepTask.name);
      const script = prepTask.launcher_script || 'run_8gpu.sh';
      const idleSec = Number(prepTask.idle_seconds || 0);
      upNext = {
        kind: 'prepared_idle',
        title: prepTask.name,
        rationale: c.agent_analysis?.next_action || conciseReasonText(prepTask.status_detail, 'prepared'),
        recipeDiff: prepTask.recipe_diff || [],
        scriptPath: `${dirPath}/${script}`,
        idleText: idleSec >= 7200 ? `已就绪静置 ${formatDurationCompact(idleSec)}` : '待上卡就绪',
        gate: null,
        copyCmd: `cd ${shellQuoteSingle(dirPath)} && bash ${shellQuoteSingle(script)}`,
      };
    }
  }

  const rawWave = cv.recent_wave?.items || cv.recent_tasks || null;
  let waveItems = [];
  let totalTaskCount = Number(cv.recent_wave?.total_count ?? cv.total_task_count ?? allTasks.length);
  if (Array.isArray(rawWave) && rawWave.length) {
    waveItems = rawWave.map(it => ({
      name: it.name,
      fiveState: inferFiveState(it.status || it.five_state, {fiveState: it.five_state, stoppedSeconds: it.stopped_seconds, validRate: it.valid_rate}),
      stateLabel: it.state_label || '',
      stoppedSeconds: Number(it.stopped_seconds || 0),
      retryText: it.attempts > 1 ? `重试×${it.attempts}` : '',
      metricOrRows: it.metric_text
        || ([it.primary_metric, it.metric_value].filter(x => x != null && x !== '').join(' ') + (it.metric_delta_text ? ` (${it.metric_delta_text})` : '')).trim()
        || (typeof it.row_count === 'number' ? `${formatCompactCount(it.row_count)}条` : '—'),
      recipeDiff: Array.isArray(it.recipe_diff) ? it.recipe_diff : [],
      outputPath: it.output_path || '',
      isChampion: Boolean(it.is_champion),
      isRegressed: Boolean(it.is_regressed),
    }));
  } else if (allTasks.length) {
    const primaryFirst = allTasks.filter(t => !t.is_nested_shard || t.is_latest_completion || ['incomplete', 'failed', 'stalled', 'running'].includes(t.status));
    const sorted = [...(primaryFirst.length ? primaryFirst : allTasks)].sort((a, b) => {
      const rank = t => (['running', 'incomplete', 'failed', 'stalled'].includes(t.status) ? 2 : (t.is_latest_completion || t.status === 'prepared' ? 1 : 0));
      if (rank(b) !== rank(a)) return rank(b) - rank(a);
      const ta = Number(a.updated_at || a.completed_at || 0), tb = Number(b.updated_at || b.completed_at || 0);
      return tb - ta;
    });
    totalTaskCount = allTasks.filter(t => !t.is_nested_shard).length || allTasks.length;
    waveItems = sorted.map(t => {
      const retries = Object.values(t.stages || {}).some(s => (s.attempts || 0) > 1) ? '重试修复' : '';
      const metricStr = t.metric_text
        ? `${t.metric_text}${t.delta_vs_baseline ? ` (${t.delta_vs_baseline})` : ''}`
        : (typeof t.row_count === 'number'
            ? `${Number(t.row_count).toLocaleString()} 条`
            : (typeof t.smoke_row_count === 'number' ? `冒烟 ${t.smoke_row_count} 条` : (t.metrics ? Object.entries(t.metrics).slice(0, 2).map(([k, v]) => `${k}=${v}`).join(' · ') : '—')));
      return {
        name: t.short_shard_name || t.name,
        fiveState: inferFiveState(t.status, {fiveState: t.five_state, stoppedSeconds: t.stopped_seconds}),
        stateLabel: t.state_label || '',
        stoppedSeconds: Number(t.stopped_seconds || 0),
        retryText: retries,
        metricOrRows: metricStr,
        recipeDiff: Array.isArray(t.recipe_diff) ? t.recipe_diff : [],
        outputPath: t.output_path || '',
        isChampion: Boolean(t.is_champion),
        isRegressed: Boolean(t.is_regressed),
      };
    });
  } else if (runs.length) {
    totalTaskCount = runs.length;
    waveItems = runs.map(r => ({
      name: r.title || r.id,
      fiveState: inferFiveState(r.status),
      stateLabel: (typeof labels === 'object' && labels[r.status]) || r.status || '',
      stoppedSeconds: 0,
      retryText: '',
      metricOrRows: r.loop_name || r.loop_id || '托管运行',
      recipeDiff: [],
      outputPath: '',
      runId: r.id,
    }));
  }

  // 4. L3 Adaptive Spine (research_spine vs throughput_funnel)
  const rawSpine = cv.spine || snap.spine || null;
  let spine = null;
  if (rawSpine && (rawSpine.kind === 'throughput_funnel' || rawSpine.kind === 'research_spine')) {
    if (rawSpine.kind === 'throughput_funnel') {
      const stages = (rawSpine.stages || []).map(s => ({
        label: s.label || s.stage || s.name,
        completed: Number(s.completed || 0),
        running: Number(s.running || 0),
        attention: Number((s.stalled || 0) + (s.failed || 0) + (s.incomplete || 0) + (s.attention || 0)),
        total: Number(s.total || 0),
        rowsText: s.rows ? `${formatCompactCount(s.rows)}条` : '',
      })).filter(s => s.total > 0);
      spine = stages.length ? {kind: 'throughput_funnel', stages} : null;
    } else {
      spine = {
        kind: 'research_spine',
        mainline: Array.isArray(rawSpine.mainline) ? rawSpine.mainline : [],
        falsified: Array.isArray(rawSpine.falsified_hypotheses) ? rawSpine.falsified_hypotheses : [],
        faults: (Array.isArray(rawSpine.engineering_faults) ? rawSpine.engineering_faults : []).map(f => ({
          ...f,
          root_cause: extractBottomRootCause(f.root_cause || ''),
        })),
        series: normalizeSpineChartSeries(rawSpine.series),
      };
    }
  } else if (c) {
    const stgSummary = c.stage_summary || snap.stage_summary;
    if (snap.mode === 'batch_shards' && stgSummary && typeof stgSummary === 'object') {
      const stages = Object.entries(stgSummary).map(([fam, s]) => {
        const done = Number(s.completed || 0), runCnt = Number(s.running || 0);
        const attn = Number((s.stalled || 0) + (s.incomplete || 0) + (s.failed || 0));
        const pend = Number(s.pending || 0);
        const total = done + runCnt + attn + pend;
        return {label: fam, completed: done, running: runCnt, attention: attn, total, rowsText: ''};
      }).filter(s => s.total > 0);
      if (stages.length) {
        const last = stages[stages.length - 1];
        stages.push({
          label: '下游就绪',
          completed: last.completed,
          running: 0,
          attention: 0,
          total: last.total,
          rowsText: northStar?.rowsDisplay || '',
          isDownstreamReady: true,
        });
        spine = {kind: 'throughput_funnel', stages};
      }
    } else if (Array.isArray(snap.rounds) && snap.rounds.length > 0 && !snap.research_graph) {
      const mainline = [];
      const falsified = [];
      const faults = [];
      snap.rounds.forEach((r, idx) => {
        if (['failed', 'incomplete'].includes(r.status)) {
          faults.push({name: r.name, root_cause: extractBottomRootCause(r.root_cause || r.status_detail || '执行中断', r.log_tail || '')});
        } else if (r.status === 'regressed' || r.is_regressed) {
          falsified.push({name: r.name, metric_text: r.metric_text || r.status_detail || '', delta_text: r.delta_vs_baseline || '掉点已归档'});
        } else {
          const role = r.is_champion ? 'champion' : (idx === 0 ? 'baseline' : (['running', 'prepared'].includes(r.status) ? 'in_flight' : 'promoted'));
          mainline.push({
            name: r.name,
            role,
            metric_text: r.metric_text || (r.row_count ? `${formatCompactCount(r.row_count)}条` : ''),
            delta_vs_baseline: r.delta_vs_baseline || '',
            status: r.status,
          });
        }
      });
      if (mainline.length || falsified.length || faults.length) {
        spine = {kind: 'research_spine', mainline, falsified, faults, series: []};
      }
    }
  } else if (runs.length > 0) {
    const obsSeries = normalizeSpineChartSeries((p.observations?.views || []).flatMap(v => v.view?.series || []));
    const mainline = [...runs].reverse().map((r, idx, arr) => ({
      name: r.title || r.id,
      role: idx === 0 && arr.length > 1 ? 'baseline' : (r.id === activeRun?.id && ['running', 'executing', 'waiting', 'paused'].includes(r.status) ? 'in_flight' : (idx === arr.length - 1 ? 'champion' : 'promoted')),
      metric_text: r.loop_name || (typeof labels === 'object' && labels[r.status]) || r.status || '',
      delta_vs_baseline: '',
      status: r.status,
    }));
    spine = {kind: 'research_spine', mainline, falsified: [], faults: [], series: obsSeries};
  }

  // Subscription state & right-side capsule
  const rawSub = p.subscription || tl?.subscription || c?.subscription || {};
  const route = rawSub.route || '';
  const isSubscribed = Boolean(rawSub.subscribed || c?.subscribed || (route && route !== 'workspace'));
  const preset = rawSub.preset === 'stop_loss' ? 'stop_loss' : 'core';
  const presetLabel = preset === 'stop_loss' ? '仅止损与里程碑' : '核心看护';
  const subLabel = resolveOutletLabel(route, p.outlets || companionCache.outlets, rawSub.label || c?.subscription_label || '');
  const isActiveOrAnomaly = vitals.length > 0
    || ['running', 'stalled', 'failed', 'incomplete', 'regressed', 'prepared', 'waiting_primary'].includes(c?.overall_status)
    || ['running', 'executing', 'waiting', 'paused', 'fault', 'held', 'approval', 'waiting_user'].includes(activeRun?.status);

  const subButtonState = isSubscribed ? 'subscribed' : (isActiveOrAnomaly ? 'amber' : 'neutral');
  const subButtonText = isSubscribed
    ? `🔔 ${subLabel ? `${presetLabel} · ${subLabel}` : presetLabel}`
    : (isActiveOrAnomaly ? '🔕 裸跑无飞书告警 · 开启止损' : '🔔 订阅');

  return {
    topicId,
    companionId,
    timelineId,
    sourceKind,
    sourceBadge,
    title,
    owner,
    goals,
    tags,
    seriesInfo,
    suggestedParent,
    companion: c,
    timeline: tl,
    activeRun,
    runs,
    subscription: {
      subscribed: isSubscribed,
      route,
      preset,
      morning_digest: rawSub.morning_digest !== false,
      label: subLabel,
      buttonState: subButtonState,
      buttonText: subButtonText,
      stallMinutes: Number(rawSub.stall_minutes || c?.stall_minutes || 30),
      minValidRatePct: Math.round(Number(rawSub.min_valid_rate || c?.min_valid_rate || 0.80) * (Number(rawSub.min_valid_rate || c?.min_valid_rate || 0.80) <= 1 ? 100 : 1)),
    },
    northStar,
    vitals,
    upNext,
    wave: {
      topItems: waveItems.slice(0, 5),
      allItems: waveItems,
      totalCount: totalTaskCount,
      hasRecipeDiff: waveItems.slice(0, 5).some(x => x.recipeDiff && x.recipeDiff.length > 0),
    },
    spine,
    hasInteractiveGraph: Boolean(c?.snapshot?.research_graph?.rounds?.length),
  };
}

function renderTopicRerootBannerHTML(model) {
  const sp = model.suggestedParent;
  if (!sp || !sp.path || !model.companionId) return '';
  return `<div class="topic-reroot-banner" role="region" aria-label="挂载目录自愈建议">
    <span>🧭 当前仅挂载单子目录，发现上级工作区含 <strong>${sp.siblingCount}</strong> 项同组实验</span>
    <button type="button" class="topic-reroot-btn" data-companion-reroot="${esc(model.companionId)}" data-reroot-path="${esc(sp.path)}">一键切换至上级工作区</button>
  </div>`;
}

function renderNorthStarBarHTML(model) {
  const ns = model.northStar;
  if (!ns) return '';
  if (ns.mode === 'research') {
    const metricBit = ns.metricDisplay
      ? ` (${esc(ns.metricDisplay)}${ns.deltaDisplay ? `, <em class="ns-delta">${esc(ns.deltaDisplay)}</em>` : ''})`
      : (ns.deltaDisplay ? ` (<em class="ns-delta">${esc(ns.deltaDisplay)}</em>)` : '');
    const guardCls = ns.guardrailOk ? 'ns-guard-ok' : 'ns-guard-warn';
    return `<section id="topic-north-star" class="north-star-bar is-research" aria-label="北极星结论带">
      <div class="ns-main">
        <span class="ns-lead">🏆 当前最优: <code>${esc(ns.championName)}</code>${metricBit}</span>
        <span class="ns-sep">·</span>
        <span class="${guardCls}">护栏: ${esc(ns.guardrailText)}</span>
        ${ns.regressedLatestName ? `<span class="ns-regressed-hint">最新轮 ${esc(ns.regressedLatestName)} 掉点已归档</span>` : ''}
      </div>
      <div class="ns-actions">
        ${ns.copyPath ? `<button type="button" class="ns-copy-btn" data-companion-copy="${esc(ns.copyPath)}" data-companion-copy-label="已复制最佳达标产物路径">复制 🏆 最佳达标产物</button>` : ''}
      </div>
    </section>`;
  }
  if (ns.mode === 'batch') {
    const guardHTML = ns.validRatePct != null
      ? `<span class="ns-sep">·</span><span class="${ns.degraded ? 'ns-guard-warn' : 'ns-guard-ok'}">${ns.degraded ? '🟠 ' : ''}质量护栏: valid ${esc(ns.validRatePct)}%</span>`
      : '';
    return `<section id="topic-north-star" class="north-star-bar ${ns.degraded ? 'is-degraded' : 'is-batch'}" aria-label="北极星结论带">
      <div class="ns-main">
        <span class="ns-lead">📦 有效产出: <strong>${esc(ns.rowsDisplay)}</strong>${ns.shardsDisplay ? ` (${esc(ns.shardsDisplay)})` : ''}</span>
        ${guardHTML}
      </div>
      <div class="ns-actions">
        ${ns.copyPaths ? `<button type="button" class="ns-copy-btn" data-companion-copy="${esc(ns.copyPaths)}" data-companion-copy-label="已复制可用分片结果路径">复制可用分片路径</button>` : ''}
      </div>
    </section>`;
  }
  return `<section id="topic-north-star" class="north-star-bar is-summary" aria-label="北极星结论带">
    <div class="ns-main"><span class="ns-lead">${esc(ns.text)}</span></div>
    ${ns.copyPath ? `<div class="ns-actions"><button type="button" class="ns-copy-btn" data-companion-copy="${esc(ns.copyPath)}">复制结果路径</button></div>` : ''}
  </section>`;
}

function renderTopicL1VitalsHTML(model) {
  // Strictly Exception-Driven: 0 rows when healthy & finished!
  if (!model.vitals || !model.vitals.length) return '';
  const hasFault = model.vitals.some(v => ['stopped', 'degraded', 'slow'].includes(v.fiveState));
  return `<section id="topic-l1-vitals" class="topic-layer topic-l1-vitals ${hasFault ? 'has-fault' : ''}" aria-label="GPU 实时生命体征与异常诊断舱">
    <header class="topic-layer-head">
      <h3>实时生命体征与异常诊断</h3>
      <span class="topic-layer-count">${model.vitals.length} 项在途/待排查</span>
    </header>
    <div class="vital-unit-list">
      ${model.vitals.map(v => {
        const hasDrawer = Boolean(v.logTail || v.rerunHint);
        return `<article class="vital-unit-row is-${esc(v.fiveState)}">
          <div class="vital-unit-main">
            <div class="vital-unit-left">
              ${fiveStateCapsuleHTML(v.fiveState, {stateLabel: v.stateLabel, stoppedSeconds: v.stoppedSeconds})}
              <code class="vital-unit-name">${esc(v.name)}</code>
              ${v.blockedCount > 0 ? `<span class="vital-blast-badge">💥 阻塞下游 ${v.blockedCount} 项</span>` : ''}
              ${v.retryLabel ? `<span class="vital-retry-badge">🔄 ${esc(v.retryLabel)}</span>` : ''}
            </div>
            ${(v.progressPct != null || v.progressText || v.etaText) ? `<div class="vital-progress-box">
              ${v.progressPct != null ? `<div class="vital-progress-bar" role="progressbar" aria-valuenow="${Math.round(v.progressPct)}"><span style="width:${v.progressPct.toFixed(1)}%"></span></div>` : ''}
              ${v.progressText ? `<span class="mono small">${esc(v.progressText)}</span>` : ''}
              ${v.etaText ? `<span class="muted mono small">${esc(v.etaText)}</span>` : ''}
            </div>` : ''}
            ${v.rootCause ? `<div class="vital-root-cause" title="${esc(v.rootCause)}">${esc(v.rootCause)}</div>` : ''}
          </div>
          ${hasDrawer ? `<details class="vital-drawer">
            <summary>展开日志尾部 / 补跑命令 ▾</summary>
            <div class="vital-drawer-body">
              ${v.logTail ? `<pre class="vital-log-pre">${esc(v.logTail)}</pre>` : ''}
              ${v.rerunHint ? `<div class="vital-rerun-row"><code>${esc(v.rerunHint)}</code><button type="button" class="btn-ghost companion-mini-btn" data-companion-copy="${esc(v.rerunHint)}" data-companion-copy-label="已复制补跑命令">复制命令</button></div>` : ''}
            </div>
          </details>` : ''}
        </article>`;
      }).join('')}
    </div>
  </section>`;
}

function renderTopicL2WaveHTML(model) {
  const un = model.upNext;
  const wave = model.wave;
  const hasFilterQuery = Boolean(companionCache.uiState.query.trim() || (companionCache.uiState.filter && companionCache.uiState.filter !== 'all') || companionCache.activeTab === 'tasks');
  if (!un && !wave.topItems.length && !model.companion) return '';

  const upNextHTML = un ? `<div id="topic-l2-up-next" class="topic-up-next-bar is-${esc(un.kind)}">
    <div class="up-next-main">
      <span class="up-next-badge">⏭ 下一步待跑</span>
      <strong>${esc(un.title)}</strong>
      ${un.idleText ? `<span class="up-next-idle">${esc(un.idleText)}</span>` : ''}
      ${un.gate ? `<span class="up-next-gate-pill">${esc(un.gate.remainingText)}</span>` : ''}
      ${un.rationale ? `<span class="up-next-rationale">转向依据：${esc(un.rationale)}</span>` : ''}
      ${un.recipeDiff.length ? `<span class="up-next-diff">配方 Δ：<code>${esc(un.recipeDiff.join(', '))}</code></span>` : ''}
      ${un.kind === 'prepared_idle' && un.scriptPath ? `<span class="up-next-script muted mono">待启动脚本：<code>${esc(un.scriptPath)}</code></span>` : ''}
    </div>
    <div class="up-next-actions">
      ${un.gate?.runId ? `<button type="button" class="primary companion-mini-btn" data-topic-gate-release="${esc(un.gate.runId)}" data-hook-firing="${esc(un.gate.hookFiring)}">立即放行</button>
        ${un.gate.canPause !== false ? `<button type="button" class="danger-quiet companion-mini-btn" data-topic-gate-pause="${esc(un.gate.runId)}">暂停拦截</button>` : ''}` : ''}
      ${!un.gate && un.copyCmd ? `<button type="button" class="btn-ghost companion-mini-btn" data-companion-copy="${esc(un.copyCmd)}" data-companion-copy-label="已复制启动命令">复制启动命令</button>` : ''}
    </div>
  </div>` : '';

  const waveRowsHTML = wave.topItems.length ? `<div class="topic-wave-table-wrap">
    <table class="topic-wave-table">
      <thead>
        <tr>
          <th>任务名</th>
          <th>状态</th>
          <th>主指标 / 产出规模</th>
          ${wave.hasRecipeDiff ? '<th>配方差异 Δ</th>' : ''}
          <th style="text-align:right">产物 / 操作</th>
        </tr>
      </thead>
      <tbody>
        ${wave.topItems.map(it => `<tr class="${it.isChampion ? 'is-champion-row' : ''}">
          <td>
            <div class="companion-task-name-cell">
              <code>${esc(it.name)}</code>
              ${it.isChampion ? '<span class="companion-latest-pill">🏆 擂主</span>' : ''}
              ${it.isRegressed ? '<span class="companion-warn-chip">掉点归档</span>' : ''}
            </div>
          </td>
          <td>
            <div class="companion-status-cell">
              ${fiveStateCapsuleHTML(it.fiveState, {stateLabel: it.stateLabel, stoppedSeconds: it.stoppedSeconds})}
              ${it.retryText ? `<span class="vital-retry-badge">${esc(it.retryText)}</span>` : ''}
            </div>
          </td>
          <td class="mono">${esc(it.metricOrRows)}</td>
          ${wave.hasRecipeDiff ? `<td>${it.recipeDiff.length ? it.recipeDiff.map(d => `<code class="recipe-diff-chip">${esc(d)}</code>`).join(' ') : '<span class="muted">—</span>'}</td>` : ''}
          <td style="text-align:right">
            ${it.outputPath ? `<button type="button" class="btn-ghost companion-mini-btn" data-companion-copy="${esc(it.outputPath)}" data-companion-copy-label="已复制 ${esc(it.name)} 路径">复制路径</button>`
              : (it.runId && typeof routeHash === 'function' ? `<a class="button btn-ghost companion-mini-btn" href="${esc(routeHash({type: 'run', id: it.runId}))}" data-route-link>查看节点图 →</a>` : '<span class="muted small">—</span>')}
          </td>
        </tr>`).join('')}
      </tbody>
    </table>
  </div>` : '';

  const isSingleLeafTraining = model.companion?.snapshot?.mode === 'training_dir' && !model.companion?.snapshot?.nested_shards?.length && wave.totalCount <= 1;
  const matrixHTML = (model.companion && !isSingleLeafTraining) ? companionTaskMatrixSectionHTML(model.companion) : '';
  const showFullDrawer = Boolean(matrixHTML && (wave.totalCount > 5 || hasFilterQuery || model.companion?.snapshot?.nested_shards?.length));

  return `<section id="topic-l2-section" class="topic-layer topic-l2-wave" aria-label="下一步意图与近期任务流">
    <header class="topic-layer-head">
      <h3>近期任务推进${wave.topItems.length ? ` <span>最新 Top ${wave.topItems.length}${wave.totalCount > wave.topItems.length ? ` / 共 ${wave.totalCount}` : ''}</span>` : ''}</h3>
      ${model.activeRun && typeof routeHash === 'function' ? `<a class="button btn-ghost companion-mini-btn" href="${esc(routeHash({type: 'run', id: model.activeRun.id}))}" data-route-link>进入执行节点图与会话控制 →</a>` : ''}
    </header>
    ${upNextHTML}
    ${waveRowsHTML}
    ${showFullDrawer ? `<details class="topic-all-tasks-fold" ${hasFilterQuery || companionCache.uiState.allTasksOpen ? 'open' : ''}>
      <summary>展开全部 ${wave.totalCount} 项任务与筛选复制 ▾</summary>
      <div class="topic-all-tasks-body">${matrixHTML}</div>
    </details>` : ''}
  </section>`;
}

function renderTopicL3SpineHTML(model) {
  const sp = model.spine;
  const graphHTML = (model.hasInteractiveGraph && model.companion) ? companionResearchGraphSectionHTML(model.companion) : '';
  if (!sp && !graphHTML) return '';

  if (sp?.kind === 'throughput_funnel') {
    return `<section id="topic-l3-section" class="topic-layer topic-l3-spine" aria-label="阶段吞吐漏斗">
      <header class="topic-layer-head">
        <h3>阶段吞吐漏斗</h3>
      </header>
      <div class="throughput-funnel">
        ${sp.stages.map((s, idx) => {
          const pct = s.total ? Math.round((s.completed / s.total) * 100) : 0;
          return `${idx > 0 ? '<span class="funnel-arrow" aria-hidden="true">──▶</span>' : ''}
          <div class="funnel-stage-card ${s.attention > 0 ? 'has-attention' : (pct === 100 ? 'is-done' : '')}">
            <div class="funnel-stage-top">
              <strong>${esc(s.label)}</strong>
              <span class="mono">${s.completed}/${s.total}</span>
            </div>
            <div class="funnel-stage-track"><span style="width:${pct}%"></span></div>
            <div class="funnel-stage-meta">
              ${s.rowsText ? `<span>${esc(s.rowsText)}</span>` : `<span>完成 ${pct}%</span>`}
              ${s.running > 0 ? `<span class="is-run">${s.running} 进行中</span>` : ''}
              ${s.attention > 0 ? `<span class="is-attn">${s.attention} 待排查</span>` : ''}
            </div>
          </div>`;
        }).join('')}
      </div>
      ${graphHTML ? `<details class="spine-graph-fold" open><summary>批次分片流转图（框内左右滑动查看） ▾</summary>${graphHTML}</details>` : ''}
    </section>`;
  }

  // Research Spine (or multi-stage pipeline graph)
  const mainlineHTML = sp?.mainline?.length ? `<div class="research-spine-mainline">
    ${sp.mainline.map((node, idx) => {
      const roleLabels = {baseline: '⚓ 基线 Baseline', promoted: '晋升锚点', champion: '🏆 当前擂主', in_flight: '⏳ 在途推进', active: '⏳ 在途推进'};
      const cleanCustomLabel = String(node.label || '').replace(/^(?:🏆|⚓|⏳|🟢)\s*/, '').trim();
      const labelJustRepeatsName = !cleanCustomLabel || cleanCustomLabel === String(node.name || '').trim();
      const roleLbl = (!labelJustRepeatsName && node.label) ? node.label : (roleLabels[node.role] || node.label || '主线节点');
      return `${idx > 0 ? '<span class="spine-arrow" aria-hidden="true">──▶</span>' : ''}
      <div class="spine-node-card is-role-${esc(node.role || 'promoted')}">
        <span class="spine-role-tag">${esc(roleLbl)}</span>
        <code class="spine-node-name">${esc(node.name)}</code>
        ${(node.metric_text || node.delta_vs_baseline) ? `<div class="spine-node-metric">
          ${node.metric_text ? `<strong>${esc(node.metric_text)}</strong>` : ''}
          ${node.delta_vs_baseline ? `<em class="ns-delta">${esc(node.delta_vs_baseline)}</em>` : ''}
        </div>` : ''}
      </div>`;
    }).join('')}
  </div>` : '';

  const falsifiedHTML = sp?.falsified?.length ? `<div class="spine-branch-row is-falsified-group">
    <span class="spine-branch-label">× 假设已证伪（已归档免重踩）</span>
    <div class="spine-capsule-list">
      ${sp.falsified.map(f => `<span class="spine-falsified-pill" title="${esc(f.hypothesis || f.reason || '')}">
        <strong>× ${esc(f.name)}</strong>
        ${f.metric_text ? `<span>${esc(f.metric_text)}</span>` : ''}
        ${f.delta_text ? `<small>${esc(f.delta_text)}</small>` : ''}
      </span>`).join('')}
    </div>
  </div>` : '';

  const faultsHTML = sp?.faults?.length ? `<div class="spine-branch-row is-fault-group">
    <span class="spine-branch-label">🔧 工程故障未测出（待修复，不计入假设证伪）</span>
    <div class="spine-fault-list">
      ${sp.faults.map(f => `<div class="spine-fault-card">
        <strong>🔧 ${esc(f.name)}</strong>
        <span>${esc(f.root_cause || '执行报错未产出有效评测')}</span>
        ${f.stopped_text ? `<small>${esc(f.stopped_text)}</small>` : ''}
      </div>`).join('')}
    </div>
  </div>` : '';

  const chartHTML = (sp?.series?.length && typeof observationFigure === 'function')
    ? `<details class="spine-trend-fold"><summary>展开实验指标趋势折线图 ▾</summary>${observationFigure(sp.series)}</details>`
    : '';

  return `<section id="topic-l3-section" class="topic-layer topic-l3-spine" aria-label="研究主线脊梁">
    <header class="topic-layer-head">
      <h3>研究主线脉络</h3>
    </header>
    ${mainlineHTML}
    ${falsifiedHTML}
    ${faultsHTML}
    ${chartHTML}
    ${graphHTML ? `<details class="spine-graph-fold" open><summary>阶段依赖流转图（框内左右滑动查看） ▾</summary>${graphHTML}</details>` : ''}
  </section>`;
}

function unifiedTopicBodyHTML(rawInput) {
  const model = buildUnifiedTopicModel(rawInput);
  return `<div class="unified-topic-layers">
    ${renderNorthStarBarHTML(model)}
    ${renderTopicL1VitalsHTML(model)}
    ${renderTopicL2WaveHTML(model)}
    ${renderTopicL3SpineHTML(model)}
  </div>`;
}

// Entry point for companion.js detail rendering
function companionDetailHTML(cOrTopic) {
  return unifiedTopicBodyHTML(cOrTopic);
}

function renderTopicSubscribeButtonHTML(model) {
  const sub = model.subscription;
  const targetId = model.timelineId || model.companionId || model.topicId;
  return `<button type="button" class="topic-subscribe-capsule is-${esc(sub.buttonState)}" data-topic-subscribe="${esc(targetId)}" data-companion-subscribe="${esc(model.companionId || targetId)}">${esc(sub.buttonText)}</button>`;
}

function renderTopicHeaderBadgesHTML(model) {
  const badgeCls = model.sourceKind === 'companion' ? 'is-readonly' : (model.sourceKind === 'native_run' ? 'is-managed' : 'is-pending');
  const ownerBit = model.owner ? `<span class="topic-owner-chip">👤 ${esc(model.owner)}</span>` : '';
  const seriesBit = model.seriesInfo && model.seriesInfo.tag
    ? `<a class="tag-chip topic-series-chip" href="${esc(typeof routeHash === 'function' ? routeHash({type: 'compare', tag: model.seriesInfo.tag}) : `#work/compare?tag=${encodeURIComponent(model.seriesInfo.tag)}`)}" data-route-link>同专题演进 (${model.seriesInfo.index ? `第 ${model.seriesInfo.index}/${model.seriesInfo.total} 轮 · ` : `${model.seriesInfo.total} 轮 · `}横向对比 →)</a>`
    : '';
  const goalsBit = model.goals.map(g => {
    const path = [...(g.ancestors || []), g].map(x => x?.title).filter(Boolean).join(' / ') || g.title || g.id;
    const href = typeof routeHash === 'function' ? routeHash({type: 'goals', id: g.id}) : `#work/goals/${encodeURIComponent(g.id)}`;
    return `<a class="tag-chip timeline-goal-chip" href="${esc(href)}" data-route-link>所属目标：${esc(path)}</a>`;
  }).join('');
  return `<span class="topic-source-badge ${badgeCls}">${esc(model.sourceBadge)}</span>${ownerBit}${goalsBit}${seriesBit}`;
}

function renderCompanionPageChrome(rawPayload) {
  const model = buildUnifiedTopicModel(rawPayload);
  const c = model.companion || rawPayload;
  const titleEl = $('companion-page-title');
  if (titleEl) titleEl.textContent = model.title;

  const rerootEl = $('companion-reroot-slot');
  if (rerootEl) rerootEl.innerHTML = renderTopicRerootBannerHTML(model);

  const metaEl = $('companion-page-meta');
  if (metaEl) {
    const pathBit = c?.path
      ? `<code class="companion-root-inline" title="${esc(c.path)}">${esc(c.path)}</code><button type="button" class="btn-ghost companion-mini-btn" data-companion-copy="${esc(c.path)}" data-companion-copy-label="已复制实验目录路径">复制目录</button>`
      : '';
    metaEl.innerHTML = `${renderTopicHeaderBadgesHTML(model)}${pathBit}`;
  }

  const barEl = $('companion-page-toolbar');
  if (barEl) {
    // Strictly NO split "Timeline →" button; unique primary 🔔 订阅 capsule on the right!
    barEl.innerHTML = `${c?.id ? `<button type="button" class="btn-ghost" data-companion-sync="${esc(c.id)}">同步</button>` : ''}
      ${model.activeRun && typeof routeHash === 'function' ? `<a class="button btn-ghost" href="${esc(routeHash({type: 'run', id: model.activeRun.id}))}" data-route-link>节点图与会话 →</a>` : ''}
      ${renderTopicSubscribeButtonHTML(model)}
      ${c?.id ? `<details class="run-menu"><summary>更多</summary><div>
        ${model.subscription.subscribed ? `<button type="button" data-companion-test="${esc(c.id)}">发送测试快照</button>` : ''}
        ${model.timelineId ? `<button type="button" data-download-topic-timeline="${esc(model.timelineId)}">下载 Timeline</button>` : ''}
        <button type="button" class="danger-quiet" data-companion-delete="${esc(c.id)}">解除目录挂载</button>
      </div></details>` : ''}`;
  }
}

/* ---------- Overview Card Helper (Unified Triage Compatible, Zero Swallowed Anomalies) ---------- */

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
  const targetBase = c.timeline_id ? canonicalTopicHref(c) : companionRouteHash(c.id);
  return `<div class="companion-round-strip" aria-label="研究轮次与阶段推进关系">
    <span class="companion-round-strip-label">${esc(stripLabel)}</span>
    ${rounds.map((r, idx) => `${idx > 0 ? '<span class="companion-round-arrow" aria-hidden="true">──▶</span>' : ''}
      <a class="companion-round-pill ${r.has_issue ? 'has-issue' : ('is-' + esc(r.status || 'healthy'))}" href="${esc(c.timeline_id ? targetBase : companionRouteHash(c.id, {round: r.id}))}" data-route-link>
        <strong>${esc(r.title)}</strong>
        <span>${esc(r.badge_text || '')}</span>
      </a>`).join('')}
  </div>`;
}

function companionStageBarsHTML(c) {
  const summary = c.stage_summary || c.snapshot?.stage_summary;
  if (!summary || typeof summary !== 'object') return '';
  const stages = Object.keys(summary);
  if (!stages.length) return '';
  return `<div class="companion-stage-bars">${stages.map(fam => {
    const s = summary[fam] || {};
    const inc = s.incomplete || 0, stall = s.stalled || 0, run = s.running || 0, done = s.completed || 0, pend = s.pending || 0;
    const total = done + run + stall + inc + pend;
    if (!total) return '';
    const donePct = (done / total * 100).toFixed(1), runPct = (run / total * 100).toFixed(1), warnPct = ((stall + inc) / total * 100).toFixed(1);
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

function companionCardHTML(c) {
  const model = buildUnifiedTopicModel(c);
  const anomalies = [...(c.anomalies || []), ...(c.snapshot?.anomalies || [])];
  const validRate = c.snapshot?.valid_rate;
  const minValid = c.min_valid_rate || c.snapshot?.min_valid_rate || 0.80;
  const isDegraded = validRate != null && Number(validRate) < minValid;
  const hasAnom = model.vitals.some(v => ['stopped', 'degraded', 'slow'].includes(v.fiveState)) || anomalies.length > 0 || isDegraded;
  const href = canonicalTopicHref(c, hasAnom ? 'diagnosis' : '');
  const roundStrip = companionRoundStripHTML(c);
  const stageBars = companionStageBarsHTML(c);

  // FIXED: Never suppress anomalies when roundStrip is present!
  const diagLines = [];
  if (isDegraded) {
    const pct = (Number(validRate) * 100).toFixed(1);
    diagLines.push(`🟠 质量护栏越界: valid ${pct}%` + (anomalies[0]?.message ? ` · ${anomalies[0].message}` : ''));
  } else if (anomalies.length) {
    diagLines.push(`⚠ ${extractBottomRootCause(anomalies[0].message)}`);
  } else if (model.vitals[0]?.rootCause) {
    diagLines.push(`🔴 ${model.vitals[0].rootCause}`);
  }

  const subId = c.timeline_id || c.id;
  const subChip = model.subscription.subscribed
    ? `<button type="button" class="companion-sub-chip" data-topic-subscribe="${esc(subId)}" data-companion-subscribe="${esc(c.id)}">🔔 ${esc(model.subscription.label || '核心看护')}</button>`
    : (model.subscription.buttonState === 'amber'
        ? `<button type="button" class="companion-warn-chip" data-topic-subscribe="${esc(subId)}" data-companion-subscribe="${esc(c.id)}">🔕 裸跑无飞书告警 · 开启止损</button>`
        : `<button type="button" class="companion-readonly-chip" data-topic-subscribe="${esc(subId)}" data-companion-subscribe="${esc(c.id)}">🔔 订阅</button>`);

  return `<li class="companion-card ${hasAnom ? 'has-anomaly' : ''}">
    <div class="companion-card-top">
      <div>
        <a class="companion-title-link" href="${esc(href)}" data-route-link>${esc(c.title)}</a>
        <div class="companion-meta-line">
          <span class="topic-source-badge is-readonly">外部目录 · 只读</span>
          ${c.owner ? `<span>👤 <strong>${esc(c.owner)}</strong></span>` : ''}
          ${subChip}
        </div>
      </div>
      <div class="overview-run-state">
        ${companionStatusBadge(c.overall_status, {stoppedSeconds: c.stopped_seconds, validRate})}
        ${c.last_activity_at ? `<small>最近活跃 ${esc(runDate(c.last_activity_at))}</small>` : ''}
      </div>
    </div>
    ${diagLines.length ? `<div class="companion-anomalies">${diagLines.map(l => `<div>${esc(l)}</div>`).join('')}</div>` : ''}
    ${renderNorthStarBarHTML(model)}
    ${roundStrip}
    ${stageBars}
  </li>`;
}

function companionOverviewPanelHTML(companions) {
  const list = Array.isArray(companions) ? companions : [];
  companionCache.items = list;
  const body = list.length
    ? `<ul class="companion-card-list">${list.map(companionCardHTML).join('')}</ul>`
    : `<p class="muted">接入共享 NAS 或本机实验目录，只读观察生命体征、北极星产物与异常栈底，并融合飞书防轰炸订阅。</p>`;
  return `<section class="overview-panel companion-overview-panel">
    <header>
      <h2>外部目录课题 <span>${list.length}</span></h2>
      <div class="companion-panel-head-actions">
        <button type="button" class="primary" data-companion-new>+ 接入实验目录</button>
      </div>
    </header>
    ${body}
  </section>`;
}

/* ---------- Data Loading, Refresh & Route Sync ---------- */

function companionDataSignature(payload) {
  if (!payload) return '';
  const c = payload.companion || payload;
  return JSON.stringify([
    c?.id,
    payload.timeline_id || c?.timeline_id,
    c?.title || payload.timeline?.title,
    c?.owner,
    c?.overall_status,
    c?.last_activity_at,
    payload.subscription || c?.subscribed,
    c?.subscription_label,
    c?.headline,
    c?.snapshot?.structure_fingerprint || '',
    payload.active_run?.status || '',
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
    companionCache.uiState.allTasksOpen = true;
    delete companionCache.pendingTaskQuery;
  } else {
    companionCache.uiState.query = route.q !== undefined ? route.q : '';
    companionCache.uiState.filter = route.f || 'all';
    companionCache.uiState.allTasksOpen = Boolean(route.tab === 'tasks' || route.q || route.f);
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
  const payload = companionCache.activeTopicPayload || companionCache.activeDetail;
  const c = companionCache.activeDetail;
  const content = $('companion-detail-content');
  if (!payload || (c?.id !== route.id && payload.topic_id !== route.id && payload.timeline_id !== route.id) || !content) return false;
  applyCompanionRouteParams(c, route);
  renderCompanionPageChrome(payload);
  content.innerHTML = unifiedTopicBodyHTML(payload);
  if (route.focus) applyTopicFocus(route.focus);
  return true;
}

async function fetchUnifiedTopicPayload(id) {
  try {
    return await api(`topics/${encodeURIComponent(id)}`);
  } catch (err) {
    if (String(id).startsWith('companion-') || err?.status === 404 || /Unknown|Not found|404/i.test(err?.message || '')) {
      return await api(`companions/${encodeURIComponent(id)}`);
    }
    throw err;
  }
}

async function loadCompanionPageData(route) {
  const serial = ++companionReadSerial;
  companionPollAt = Date.now();
  const data = await fetchUnifiedTopicPayload(route.id);
  if (serial !== companionReadSerial) return null;
  return data;
}

function renderLoadedCompanionPage(route, data) {
  const pendingQ = companionCache.pendingTaskQuery;
  delete companionCache.pendingTaskQuery;
  const comp = data.companion || (data.snapshot ? data : null);
  companionCache.activeTab = route.tab === 'tasks' ? 'tasks' : 'graph';
  companionCache.uiState = {
    query: route.q !== undefined ? route.q : (pendingQ || ''),
    filter: route.f || 'all',
    selectedNames: new Set(),
    showSummaryBox: false,
    allTasksOpen: Boolean(route.tab === 'tasks' || route.q || route.f || pendingQ),
  };
  companionCache.graphState = {
    expanded: false,
    issuesOnly: false,
    selectedLaneId: route.lane || '',
    selectedExpName: '',
    zoom: 'auto',
    track: route.track || '',
  };
  companionCache.activeDetail = comp;
  companionCache.activeTopicPayload = data;
  if (data.outlets) companionCache.outlets = data.outlets;
  if (route.round && comp) focusCompanionRound(comp, route.round);
  companionPollAt = Date.now();
  companionPollSignature = companionDataSignature(data);
  renderCompanionPageChrome(data);
  if ($('companion-detail-content')) $('companion-detail-content').innerHTML = unifiedTopicBodyHTML(data);
  if (route.focus) applyTopicFocus(route.focus);
}

async function showCompanionPage(route) {
  const data = await loadCompanionPageData(route);
  if (!data) return;
  renderLoadedCompanionPage(route, data);
}

function rerenderActiveCompanionGraph() {
  const c = companionCache.activeDetail;
  const sec = $('companion-research-graph-section');
  if (!c || !sec) return;
  sec.outerHTML = companionResearchGraphSectionHTML(c);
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

function rerenderActiveCompanionDetail() {
  const payload = companionCache.activeTopicPayload || companionCache.activeDetail;
  const content = (typeof page !== 'undefined' && page === 'timeline') ? $('timeline-topic-layers') : $('companion-detail-content');
  if (!payload || !content) return;
  content.innerHTML = unifiedTopicBodyHTML(payload);
}

async function refreshCompanionPage(force = false) {
  if (page !== 'companion' || companionPolling || (!force && Date.now() - companionPollAt < 15000)) return;
  const id = (typeof activeRoute === 'object' && activeRoute?.type === 'companion') ? activeRoute.id : companionCache.activeDetail?.id;
  if (!id) return;
  if (typeof document !== 'undefined' && document.activeElement?.id === 'companion-task-search') return;
  companionPolling = true;
  companionPollAt = Date.now();
  const serial = companionReadSerial;
  try {
    const data = await fetchUnifiedTopicPayload(id);
    if (serial !== companionReadSerial || page !== 'companion') return;
    if (!force && typeof document !== 'undefined' && document.activeElement?.id === 'companion-task-search') return;
    if (data.outlets) companionCache.outlets = data.outlets;
    const sig = companionDataSignature(data);
    if (force || sig !== companionPollSignature) {
      companionCache.activeDetail = data.companion || companionCache.activeDetail;
      companionCache.activeTopicPayload = data;
      companionPollSignature = sig;
      renderCompanionPageChrome(data);
      rerenderActiveCompanionDetail();
      if (typeof updateNavigationUI === 'function') updateNavigationUI();
    }
  } finally {
    companionPolling = false;
  }
}

async function refreshCompanionViews() {
  if (typeof refreshWorkOverview === 'function' && page === 'overview') {
    if (typeof resetWorkOverviewCache === 'function') resetWorkOverviewCache();
    await refreshWorkOverview(true);
  }
  if (typeof showWorkLibrary === 'function' && page === 'timelines') {
    await showWorkLibrary(false);
  }
  if (typeof showWorkTimeline === 'function' && page === 'timeline' && activeRoute?.id) {
    await showWorkTimeline(activeRoute.id);
  }
}

/* ---------- Dialogs: New Directory, Custom Shared-Bot Outlets & Test Notice ---------- */

function resetOutletBuilderFields(prefix, defaultOwner = '', autoOpen = false) {
  const builder = $(`${prefix}-outlet-builder`);
  if ($(`${prefix}-new-label`)) $(`${prefix}-new-label`).value = '';
  if ($(`${prefix}-new-dest`)) $(`${prefix}-new-dest`).value = '';
  if ($(`${prefix}-new-owner`)) $(`${prefix}-new-owner`).value = defaultOwner || '';
  if ($(`${prefix}-new-type`)) $(`${prefix}-new-type`).value = 'p2p';
  renderOutletBuilderBots(prefix, companionCache.outlets);
  if (builder) builder.hidden = !autoOpen;
}

async function saveNewNamedOutlet(prefix, {silentIfEmpty = false} = {}) {
  const builder = $(`${prefix}-outlet-builder`);
  const labelEl = $(`${prefix}-new-label`);
  const destEl = $(`${prefix}-new-dest`);
  const ownerEl = $(`${prefix}-new-owner`);
  const typeEl = $(`${prefix}-new-type`);
  const botEl = $(`${prefix}-new-bot`);

  const dest = String(destEl?.value || '').trim();
  let label = String(labelEl?.value || '').trim();
  const owner = String(ownerEl?.value || '').trim();
  const isGroup = (typeEl?.value === 'group') || /:oc_|^oc_|:root:|:thread:/.test(dest);

  if (silentIfEmpty && (builder?.hidden || (!dest && !label))) {
    return null;
  }
  if (!dest) {
    throw new Error('请填写飞书接收目标（如用户 open_id ou_xxx、群 chat_id oc_xxx 或 cc-connect session）');
  }
  if (!label) {
    if (owner) {
      label = isGroup ? `${owner} 飞书群` : `${owner} 飞书私聊`;
    } else {
      throw new Error('请填写出口显示名称（例如：张三 飞书私聊 或 模型训练群）');
    }
  }

  let bot = null;
  const rawBot = String(botEl?.value || '').trim();
  if (rawBot) {
    try { bot = JSON.parse(rawBot); } catch {}
  }

  const res = await api('notification-outlets', {
    label,
    destination: dest,
    ...(bot ? {bot} : {}),
    is_group: isGroup,
    ...(owner ? {owner} : {}),
  });

  if (res?.outlets && typeof res.outlets === 'object') {
    companionCache.outlets = {
      ...companionCache.outlets,
      ...res.outlets,
      cc_connect: res.outlets.cc_connect || companionCache.outlets?.cc_connect || {configured: false, bots: []},
    };
  } else if (res?.outlet || res?.outlet_id) {
    const newItem = res.outlet || {id: res.outlet_id, label, destination: dest, is_group: isGroup, owner, kind: 'channel'};
    const prev = Array.isArray(companionCache.outlets?.outlets) ? companionCache.outlets.outlets : buildUnifiedOutletsPool(companionCache.outlets);
    companionCache.outlets = {
      ...companionCache.outlets,
      outlets: [newItem, ...prev.filter(x => x.id !== newItem.id)],
    };
  }

  const newId = String(res?.outlet_id || res?.outlet?.id || '').trim();
  const meta = companionCache.dialogMeta?.[prefix] || {};
  const selectEl = $(`${prefix}-outlet`);
  if (selectEl) {
    selectEl.innerHTML = renderUnifiedOutletOptionsHTML(companionCache.outlets, newId, true, meta);
    if (newId) selectEl.value = newId;
  }
  if (!isGroup && $(`${prefix}-preset-core`) && !$(`${prefix}-preset-stoploss`)?.checked) {
    $(`${prefix}-preset-core`).checked = true;
  }
  syncSubscriptionDialogState(prefix, companionCache.outlets);

  if (labelEl) labelEl.value = '';
  if (destEl) destEl.value = '';
  if (builder) builder.hidden = true;
  if (owner && !$(`${prefix}-owner`)?.value?.trim() && $(`${prefix}-owner`)) {
    $(`${prefix}-owner`).value = owner;
  }

  const resolvedLabel = resolveOutletLabel(newId, companionCache.outlets, res?.outlet?.label || label);
  return {outletId: newId, label: resolvedLabel, isGroup};
}

async function refreshDialogOutletsList(prefix) {
  let freshOutlets = null;
  const meta = companionCache.dialogMeta?.[prefix] || {};
  if (prefix === 'companion-sub' && $('companion-sub-id')?.value) {
    const topicData = await fetchUnifiedTopicPayload($('companion-sub-id').value).catch(() => null);
    if (topicData) {
      const orig = extractOriginRouteInfo(topicData);
      if (orig.originRoute) Object.assign(meta, orig);
      if (topicData.outlets) freshOutlets = topicData.outlets;
    }
  }
  const chData = await api('notification-channels').catch(() => null);
  if (chData && typeof chData === 'object') {
    freshOutlets = freshOutlets
      ? {...chData, ...freshOutlets, cc_connect: freshOutlets.cc_connect?.bots?.length ? freshOutlets.cc_connect : (chData.cc_connect || freshOutlets.cc_connect)}
      : (chData.outlets ? chData : {...companionCache.outlets, ...chData});
  }
  if (freshOutlets) companionCache.outlets = freshOutlets;

  const selectEl = $(`${prefix}-outlet`);
  const prevRoute = selectEl?.value || '';
  const pool = buildUnifiedOutletsPool(companionCache.outlets);
  const ownerVal = ($(`${prefix}-owner`)?.value || '').trim();
  const stillValid = prevRoute && prevRoute !== '__mute__' && (prevRoute === meta.originRoute || pool.some(o => o.id === prevRoute));
  const smart = pickSmartSubscriptionDefault(companionCache.outlets, ownerVal, null, meta);
  const nextRoute = stillValid ? prevRoute : (smart.route || (prevRoute === '__mute__' ? '__mute__' : ''));

  if (selectEl) {
    selectEl.innerHTML = renderUnifiedOutletOptionsHTML(companionCache.outlets, nextRoute, true, meta);
    if (nextRoute) selectEl.value = nextRoute;
  }
  renderOutletBuilderBots(prefix, companionCache.outlets);
  syncSubscriptionDialogState(prefix, companionCache.outlets);

  const totalAvail = pool.length + (meta.originRoute && !pool.some(o => o.id === meta.originRoute) ? 1 : 0);
  if (totalAvail > 0) {
    setDialogStatusBanner(prefix, 'success', `✓ 已刷新出口列表（共 ${totalAvail} 个可用飞书出口）`);
  } else {
    setDialogStatusBanner(prefix, 'error', '暂未发现已绑定飞书会话，请按下方方式一发送「绑定 署名」或直接填写目标保存。');
  }
}

async function openNewCompanionDialog() {
  const dlg = $('companion-add-dialog');
  if (!dlg) return;
  companionCache.dialogMeta['companion-add'] = {originRoute: '', originLabel: '', originIsGroup: false};
  try {
    const data = await api('notification-channels').catch(() => api('companions'));
    companionCache.outlets = data?.outlets ? data : (data?.outlets || data || companionCache.outlets);
  } catch {}
  $('companion-add-path').value = '';
  $('companion-add-title').value = '';
  $('companion-add-owner').value = '';
  $('companion-add-stall').value = '30';
  const smart = pickSmartSubscriptionDefault(companionCache.outlets, '', null);
  $('companion-add-outlet').innerHTML = renderUnifiedOutletOptionsHTML(companionCache.outlets, smart.route, true);
  if (smart.route) $('companion-add-outlet').value = smart.route;
  if ($('companion-add-preset-core')) $('companion-add-preset-core').checked = smart.preset === 'core';
  if ($('companion-add-preset-stoploss')) $('companion-add-preset-stoploss').checked = smart.preset === 'stop_loss';
  if ($('companion-add-digest')) $('companion-add-digest').checked = true;
  resetOutletBuilderFields('companion-add', '', !smart.hasOutlets);
  setDialogStatusBanner('companion-add', '', '');
  syncSubscriptionDialogState('companion-add', companionCache.outlets);
  $('companion-add-preview').hidden = true;
  $('companion-add-preview').innerHTML = '';
  const err = $('companion-add-error');
  if (err) { err.hidden = true; err.textContent = ''; }
  dlg.showModal();
  $('companion-add-path').focus();
}

async function openTopicSubscribeDialog(topicOrCompanionId, fallbackCompanionId = '') {
  const dlg = $('companion-sub-dialog');
  if (!dlg) return;
  const targetId = topicOrCompanionId || fallbackCompanionId;
  if (!targetId) return;

  const data = await fetchUnifiedTopicPayload(targetId);
  if (data.outlets) companionCache.outlets = data.outlets;
  if (!companionCache.outlets?.cc_connect?.bots?.length) {
    try {
      const ch = await api('notification-channels');
      if (ch && typeof ch === 'object') {
        companionCache.outlets = data.outlets
          ? {...ch, ...data.outlets, cc_connect: data.outlets.cc_connect?.bots?.length ? data.outlets.cc_connect : (ch.cc_connect || data.outlets.cc_connect)}
          : ch;
      }
    } catch {}
  }

  const orig = extractOriginRouteInfo(data);
  companionCache.dialogMeta['companion-sub'] = orig;

  const model = buildUnifiedTopicModel(data);
  const canonicalId = model.timelineId || model.companionId || targetId;
  $('companion-sub-id').value = canonicalId;
  if ($('companion-sub-companion-id')) $('companion-sub-companion-id').value = model.companionId || '';
  $('companion-sub-heading').textContent = `课题通知订阅 · ${model.title}`;
  if ($('companion-sub-owner')) $('companion-sub-owner').value = model.owner || '';
  if ($('companion-sub-stall')) $('companion-sub-stall').value = String(model.subscription.stallMinutes || 30);
  if ($('companion-sub-valid-rate')) $('companion-sub-valid-rate').value = String(model.subscription.minValidRatePct || 80);

  const smart = pickSmartSubscriptionDefault(
    companionCache.outlets,
    model.owner,
    model.subscription.subscribed ? model.subscription : null,
    orig
  );
  $('companion-sub-outlet').innerHTML = renderUnifiedOutletOptionsHTML(companionCache.outlets, smart.route, true, orig);
  $('companion-sub-outlet').value = smart.route || '';
  if ($('companion-sub-preset-core')) $('companion-sub-preset-core').checked = smart.preset === 'core';
  if ($('companion-sub-preset-stoploss')) $('companion-sub-preset-stoploss').checked = smart.preset === 'stop_loss';
  if ($('companion-sub-digest')) $('companion-sub-digest').checked = smart.morning_digest !== false;
  resetOutletBuilderFields('companion-sub', model.owner || '', !smart.hasOutlets);
  setDialogStatusBanner('companion-sub', '', '');
  syncSubscriptionDialogState('companion-sub', companionCache.outlets);

  const err = $('companion-sub-error');
  if (err) { err.hidden = true; err.textContent = ''; }
  dlg.showModal();
}

const openSubscribeCompanionDialog = openTopicSubscribeDialog;

async function submitTopicSubscription(topicId, companionId, payload) {
  try {
    return await api(`topics/${encodeURIComponent(topicId)}/subscribe`, payload);
  } catch (err) {
    if (companionId && (err?.status === 404 || /Unknown|Not found|404/i.test(err?.message || ''))) {
      return await api(`companions/${encodeURIComponent(companionId)}/subscribe`, payload);
    }
    throw err;
  }
}

async function sendTopicTestNotification(topicId, companionId, payload = {}) {
  try {
    return await api(`topics/${encodeURIComponent(topicId)}/notify-test`, payload);
  } catch (err) {
    if (companionId && (err?.status === 404 || /Unknown|Not found|404/i.test(err?.message || ''))) {
      return await api(`companions/${encodeURIComponent(companionId)}/notify-test`, payload);
    }
    throw err;
  }
}

function evaluateNotifyTestResponse(res) {
  const receiptOk = res?.receipt
    ? Boolean(res.receipt.delivered || res.receipt.status === 'sent' || res.receipt.ok)
    : false;
  const delivered = res?.delivered === true
    || (res?.delivered !== false && res?.ok === true && (!res?.receipt || res.receipt.delivered !== false))
    || (res?.delivered === undefined && res?.ok === undefined && receiptOk);
  const error = delivered
    ? ''
    : String(res?.error || res?.receipt?.error || res?.receipt?.stderr || '通知未送达，请检查飞书机器人连接或接收目标 ID');
  return {delivered, error};
}

/* ---------- Event Listeners ---------- */

document.addEventListener('input', event => {
  if (event.target?.id === 'companion-task-search') {
    companionCache.uiState.query = event.target.value;
    rerenderActiveCompanionMatrix(true);
    syncCompanionUrlState();
  }
  if (event.target?.id === 'companion-add-owner') {
    const owner = event.target.value.trim();
    const smart = pickSmartSubscriptionDefault(companionCache.outlets, owner, null);
    if (smart.route && $('companion-add-outlet')) {
      $('companion-add-outlet').value = smart.route;
      if ($('companion-add-preset-core')) $('companion-add-preset-core').checked = smart.preset === 'core';
      if ($('companion-add-preset-stoploss')) $('companion-add-preset-stoploss').checked = smart.preset === 'stop_loss';
      syncSubscriptionDialogState('companion-add', companionCache.outlets);
    }
  }
  if (event.target?.id === 'companion-sub-new-dest' || event.target?.id === 'companion-add-new-dest') {
    const pref = event.target.id.startsWith('companion-sub') ? 'companion-sub' : 'companion-add';
    const val = event.target.value.trim();
    if ((/:oc_|^oc_|:root:|:thread:/.test(val)) && $(`${pref}-new-type`)) {
      $(`${pref}-new-type`).value = 'group';
    }
  }
});

document.addEventListener('keydown', event => {
  if (event.key !== 'Enter') return;
  const id = String(event.target?.id || '');
  if (/^companion-(?:sub|add)-new-(?:label|owner|dest)$/.test(id)) {
    event.preventDefault();
    const pref = id.startsWith('companion-sub') ? 'companion-sub' : 'companion-add';
    $(`${pref}-save-outlet-btn`)?.click?.();
  }
});

document.addEventListener('change', event => {
  const t = event.target;
  if (!t) return;
  if (t.id === 'companion-sub-outlet' || t.name === 'companion-sub-preset') {
    syncSubscriptionDialogState('companion-sub', companionCache.outlets);
    return;
  }
  if (t.id === 'companion-add-outlet' || t.name === 'companion-add-preset') {
    syncSubscriptionDialogState('companion-add', companionCache.outlets);
    return;
  }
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
  const link = event.target?.closest?.('[data-goto-cc-settings]');
  if (link) {
    $('companion-sub-dialog')?.close?.();
    $('companion-add-dialog')?.close?.();
    if (typeof navigateTo === 'function') {
      event.preventDefault();
      safely(() => navigateTo({type: 'settings', tab: 'notifications'}));
    }
    return;
  }

  const btn = event.target?.closest?.('button');
  if (!btn) return;
  const d = btn.dataset || {};

  if (d.toggleOutletBuilder) {
    const pref = d.toggleOutletBuilder;
    const builder = $(`${pref}-outlet-builder`);
    if (builder) {
      builder.hidden = !builder.hidden;
      if (!builder.hidden) {
        renderOutletBuilderBots(pref, companionCache.outlets);
        $(`${pref}-new-label`)?.focus?.();
      }
    }
    return;
  }

  if (d.closeOutletBuilder) {
    const builder = $(`${d.closeOutletBuilder}-outlet-builder`);
    if (builder) builder.hidden = true;
    return;
  }

  if (d.refreshOutlets) {
    const pref = d.refreshOutlets;
    btn.disabled = true;
    safely(async () => {
      try {
        await refreshDialogOutletsList(pref);
      } finally {
        btn.disabled = false;
      }
    });
    return;
  }

  if (d.saveNewOutlet) {
    const pref = d.saveNewOutlet;
    const errEl = $(`${pref}-error`);
    if (errEl) { errEl.hidden = true; errEl.textContent = ''; }
    btn.disabled = true;
    safely(async () => {
      try {
        const saved = await saveNewNamedOutlet(pref, {silentIfEmpty: false});
        if (saved) {
          setDialogStatusBanner(pref, 'success', `✓ 已保存并自动选用出口「${saved.label}」`);
        }
      } catch (e) {
        setDialogStatusBanner(pref, 'error', `✕ 保存出口失败：${e.message}`);
      } finally {
        btn.disabled = false;
      }
    });
    return;
  }

  if (btn.id === 'companion-sub-test-btn') {
    const topicId = $('companion-sub-id')?.value || '';
    const companionId = $('companion-sub-companion-id')?.value || '';
    const errEl = $('companion-sub-error');
    if (errEl) { errEl.hidden = true; errEl.textContent = ''; }
    setDialogStatusBanner('companion-sub', '', '');
    const origText = btn.textContent;
    btn.disabled = true;
    btn.textContent = '正在发送测试…';
    safely(async () => {
      try {
        await saveNewNamedOutlet('companion-sub', {silentIfEmpty: true});
        const rawRoute = $('companion-sub-outlet')?.value || '';
        const route = (rawRoute === '__mute__' || rawRoute === 'workspace') ? '' : rawRoute.trim();
        if (!route) {
          setDialogStatusBanner('companion-sub', 'error', '✕ 测试发送失败：请先选择或配置一个飞书通知出口');
          return;
        }
        const pool = buildUnifiedOutletsPool(companionCache.outlets);
        const matched = pool.find(o => o.id === route);
        const isGroup = Boolean(matched ? matched.is_group : /:oc_|^oc_|:root:|:thread:/.test(route));
        const preset = (isGroup || $('companion-sub-preset-stoploss')?.checked) ? 'stop_loss' : 'core';
        const res = await sendTopicTestNotification(topicId, companionId, {route, preset});
        const verdict = evaluateNotifyTestResponse(res);
        if (verdict.delivered) {
          const lbl = res?.outlet_label || resolveOutletLabel(route, companionCache.outlets, '') || route;
          setDialogStatusBanner('companion-sub', 'success', `✓ 测试消息已发送至「${lbl}」，请前往飞书确认`);
        } else {
          setDialogStatusBanner('companion-sub', 'error', `✕ 测试发送失败：${verdict.error}`);
        }
      } catch (e) {
        setDialogStatusBanner('companion-sub', 'error', `✕ 测试发送失败：${e.message}`);
      } finally {
        btn.disabled = false;
        btn.textContent = origText || '📨 发送测试通知';
      }
    });
    return;
  }

  if (d.companionReroot) {
    const cid = d.companionReroot;
    const nextPath = d.rerootPath || '';
    btn.disabled = true;
    safely(async () => {
      try {
        const res = await api(`companions/${encodeURIComponent(cid)}/reroot`, {new_path: nextPath, path: nextPath});
        toast('已切换至上级实验工作区');
        const nextPayload = res.topic || res;
        if (nextPayload?.companion) {
          companionCache.activeDetail = nextPayload.companion;
          companionCache.activeTopicPayload = nextPayload;
        }
        if (page === 'companion') await refreshCompanionPage(true);
        await refreshCompanionViews();
      } finally {
        btn.disabled = false;
      }
    });
    return;
  }

  if (d.topicGateRelease) {
    const runId = d.topicGateRelease;
    const hookFiring = d.hookFiring || '';
    btn.disabled = true;
    safely(async () => {
      try {
        await api(`runs/${encodeURIComponent(runId)}/command`, {
          action: 'release_gate',
          ...(hookFiring ? {hook_firing: hookFiring} : {}),
        });
        toast('已立即放行下一轮实验');
        if (page === 'companion') await refreshCompanionPage(true);
        await refreshCompanionViews();
      } finally {
        btn.disabled = false;
      }
    });
    return;
  }

  if (d.topicGatePause) {
    const runId = d.topicGatePause;
    btn.disabled = true;
    safely(async () => {
      try {
        await api(`runs/${encodeURIComponent(runId)}/command`, {action: 'pause'});
        toast('已暂停拦截 Run 后续派发');
        if (page === 'companion') await refreshCompanionPage(true);
        await refreshCompanionViews();
      } finally {
        btn.disabled = false;
      }
    });
    return;
  }

  if (d.topicSubscribe || d.companionSubscribe) {
    safely(() => openTopicSubscribeDialog(d.topicSubscribe || d.companionSubscribe, d.companionSubscribe || ''));
    return;
  }

  if (d.downloadTopicTimeline && typeof fetch === 'function') {
    const tlId = d.downloadTopicTimeline;
    safely(async () => {
      const response = await fetch('/api/timelines/' + encodeURIComponent(tlId) + '/file');
      if (!response.ok) throw new Error((await response.json()).error || '下载失败');
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement('a');
      link.href = url; link.download = tlId + '.timeline.json'; link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      toast('Timeline 已下载');
    });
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
      const curEl = document.querySelector?.('.companion-graph-canvas');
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
    companionCache.uiState.query = d.companionFilterLane;
    companionCache.uiState.filter = 'all';
    companionCache.uiState.allTasksOpen = true;
    rerenderActiveCompanionDetail();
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
  if (d.companionSync) {
    const id = d.companionSync;
    btn.disabled = true;
    safely(async () => {
      try {
        const res = await api(`companions/${encodeURIComponent(id)}/sync`, {});
        toast('已同步最新进度');
        if (page === 'companion' && companionCache.activeDetail?.id === id) {
          await refreshCompanionPage(true);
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
        const res = await sendTopicTestNotification(id, id, {});
        const verdict = evaluateNotifyTestResponse(res);
        toast(verdict.delivered ? '已发送当前进度快照' : `通知发送失败：${verdict.error}`);
        if (page === 'companion') await refreshCompanionPage(true);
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
      if (companionCache.activeDetail?.id === id) {
        companionCache.activeDetail = null;
        companionCache.activeTopicPayload = null;
      }
      toast('已解除外部目录挂载（原目录文件与 Timeline 记录均保留）');
      if ((page === 'companion' || page === 'timeline') && typeof navigateTo === 'function') {
        await navigateTo({type: 'timelines'});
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
          const smart = pickSmartSubscriptionDefault(companionCache.outlets, preview.inferred_owner, null);
          if (smart.route) {
            $('companion-add-outlet').value = smart.route;
            syncSubscriptionDialogState('companion-add', companionCache.outlets);
          }
        }
        const parentNote = preview.suggested_parent_workspace?.path
          ? `<br><span class="companion-warn-chip" style="margin-top:4px">🧭 发现上级工作区含 ${preview.suggested_parent_workspace.sibling_count || '多'} 项同组实验：${esc(preview.suggested_parent_workspace.path)}</span>`
          : '';
        box.innerHTML = `<strong>已识别为：${esc(preview.mode_label || '实验目录')}</strong>${preview.inferred_owner ? ` · 负责人 <code>${esc(preview.inferred_owner)}</code>` : ''}${parentNote}`;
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
  if (event.target?.id === 'companion-add-form') {
    event.preventDefault();
    const btn = event.target.querySelector?.('[type=submit]');
    const err = $('companion-add-error');
    if (err) { err.hidden = true; err.textContent = ''; }
    if (btn) btn.disabled = true;
    safely(async () => {
      try {
        await saveNewNamedOutlet('companion-add', {silentIfEmpty: true});
        const rawRoute = $('companion-add-outlet')?.value || '';
        const route = rawRoute === '__mute__' ? '' : rawRoute.trim();
        const preset = $('companion-add-preset-stoploss')?.checked ? 'stop_loss' : 'core';
        const morningDigest = $('companion-add-digest') ? Boolean($('companion-add-digest').checked) : true;
        const body = {
          path: $('companion-add-path').value.trim(),
          title: $('companion-add-title').value.trim(),
          owner: $('companion-add-owner').value.trim(),
          stall_minutes: Number($('companion-add-stall').value) || 30,
          subscription: {route, preset, morning_digest: morningDigest},
        };
        const {companion} = await api('companions', body);
        $('companion-add-dialog').close();
        toast(`已接入课题「${companion.title}」`);
        if (typeof navigateTo === 'function') {
          await navigateTo(companion.timeline_id ? {type: 'timeline', id: companion.timeline_id} : {type: 'companion', id: companion.id});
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

  if (event.target?.id === 'companion-sub-form') {
    event.preventDefault();
    const topicId = $('companion-sub-id').value;
    const companionId = $('companion-sub-companion-id')?.value || '';
    const btn = event.target.querySelector?.('[type=submit]');
    const err = $('companion-sub-error');
    if (err) { err.hidden = true; err.textContent = ''; }
    if (btn) btn.disabled = true;
    safely(async () => {
      try {
        await saveNewNamedOutlet('companion-sub', {silentIfEmpty: true});
        const pool = buildUnifiedOutletsPool(companionCache.outlets);
        const meta = companionCache.dialogMeta?.['companion-sub'] || {};
        const hasAnyOutlets = pool.length > 0 || Boolean(meta.originRoute);
        const rawRoute = $('companion-sub-outlet')?.value || '';
        if ((!hasAnyOutlets || !rawRoute) && rawRoute !== '__mute__') {
          throw new Error('尚未选择可用飞书出口：请让接收人对机器人发「绑定 署名」后刷新，或点击「+ 配置新用户 / 群出口」填写接收目标。');
        }
        const route = rawRoute === '__mute__' ? '' : rawRoute.trim();
        const selectedOutlet = pool.find(o => o.id === route);
        const isGroup = Boolean(selectedOutlet ? selectedOutlet.is_group : ((meta.originRoute === route && meta.originIsGroup) || /:oc_|^oc_|:root:|:thread:/.test(route)));
        const preset = (isGroup || $('companion-sub-preset-stoploss')?.checked) ? 'stop_loss' : 'core';
        const morningDigest = $('companion-sub-digest') ? Boolean($('companion-sub-digest').checked) : true;
        const owner = ($('companion-sub-owner')?.value || '').trim();
        const stallMinutes = Number($('companion-sub-stall')?.value) || 30;
        const validPct = Number($('companion-sub-valid-rate')?.value) || 80;
        const minValidRate = Math.max(0.01, Math.min(1, validPct / 100));

        await submitTopicSubscription(topicId, companionId, {
          route,
          preset,
          morning_digest: morningDigest,
          ...(owner ? {owner} : {}),
          stall_minutes: stallMinutes,
          min_valid_rate: minValidRate,
        });
        $('companion-sub-dialog').close();
        toast(route ? '已开启飞书通知看护' : '已关闭飞书主动推送');
        if (page === 'companion') await refreshCompanionPage(true);
        await refreshCompanionViews();
      } catch (e) {
        if (err) { err.textContent = e.message; err.hidden = false; }
      } finally {
        if (btn) btn.disabled = false;
      }
    });
  }
});
