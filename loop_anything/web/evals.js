'use strict';
// Read-only review & field-level diff board for Loop optimization (diagnostic review + offline regression evals).
// Authoring, draft iteration, assertion editing, and batch replay are driven by the user's Agent
// via check_loop(mode="eval_cases" | "replay"); the web UI focuses on clear inspection and quick
// bookmarking ("存为回归用例") from historical Run pages.
let evalState = {
  cases: [], totalCases: 0, hasMoreCases: false, loadingMoreCases: false,
  tags: [], evalRuns: [], loops: [], drafts: [],
  reviewItems: [], activeRunId: '', activeResult: null, loadingRun: false,
  compareBaselineId: 'historical', baselineRunCache: {}, loadingBaseline: false,
  loopId: '', editorId: '', lastReviewFetch: 0,
};
let evalLoadSerial = 0;
let evalRunReadSerial = 0;
let evalBaselineReadSerial = 0;
let evalBadgeSerial = 0;

function isPlainObj(v) {
  return Boolean(v && typeof v === 'object' && !Array.isArray(v));
}

function deepEqual(a, b) {
  if (a === b) return true;
  if (a === undefined || b === undefined || a === null || b === null) return false;
  if (typeof a !== typeof b) return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i++) {
      if (!deepEqual(a[i], b[i])) return false;
    }
    return true;
  }
  if (isPlainObj(a) && isPlainObj(b)) {
    const ka = Object.keys(a), kb = Object.keys(b);
    if (ka.length !== kb.length) return false;
    for (const k of ka) {
      if (!Object.hasOwn(b, k) || !deepEqual(a[k], b[k])) return false;
    }
    return true;
  }
  return false;
}

function canonicalJSON(v) {
  if (Array.isArray(v)) return '[' + v.map(canonicalJSON).join(',') + ']';
  if (isPlainObj(v)) return '{' + Object.keys(v).sort().map(k => JSON.stringify(k) + ':' + canonicalJSON(v[k])).join(',') + '}';
  return JSON.stringify(v);
}

function evalFormatInline(val) {
  if (val === undefined) return '—';
  if (val === null) return 'null';
  if (typeof val === 'string') return val.length > 120 ? val.slice(0, 117) + '…' : val;
  if (typeof val === 'number' || typeof val === 'boolean') return String(val);
  const raw = JSON.stringify(val);
  return raw.length > 120 ? raw.slice(0, 117) + '…' : raw;
}

function evalTargetLabel(target, fallbackLoopId) {
  if (!target) return fallbackLoopId || '未知目标';
  const name = target.name || target.loop_id || fallbackLoopId || 'Loop';
  const ver = target.version ? ` v${target.version}` : '';
  if (target.kind === 'draft') {
    const rev = target.revision != null ? ` · rev ${target.revision}` : '';
    return `草稿 · ${name}${ver}${rev}`;
  }
  return `已发布 · ${name}${ver}`;
}

function computeDecisionDiffs(baseline, candidate) {
  if (!candidate) return [];
  const changes = [];
  const base = baseline || {};
  const cand = candidate;

  // 1. Outputs (field-level for plain object ports, key-order-insensitive, distinguishing undefined vs null)
  const bOut = base.outputs || {};
  const cOut = cand.outputs || {};
  for (const port of [...new Set([...Object.keys(bOut), ...Object.keys(cOut)])].sort()) {
    const hasB = Object.hasOwn(bOut, port), hasC = Object.hasOwn(cOut, port);
    const bv = bOut[port], cv = cOut[port];
    if (hasB && hasC && deepEqual(bv, cv)) continue;
    if (hasB && hasC && isPlainObj(bv) && isPlainObj(cv)) {
      for (const field of [...new Set([...Object.keys(bv), ...Object.keys(cv)])].sort()) {
        const hb = Object.hasOwn(bv, field), hc = Object.hasOwn(cv, field);
        if (hb && hc && deepEqual(bv[field], cv[field])) continue;
        const kind = !hb ? 'added' : !hc ? 'removed' : 'changed';
        changes.push({scope: 'outputs', path: `outputs.${port}.${field}`, kind, before: bv[field], after: cv[field]});
      }
    } else {
      const kind = !hasB ? 'added' : !hasC ? 'removed' : 'changed';
      changes.push({scope: 'outputs', path: `outputs.${port}`, kind, before: bv, after: cv});
    }
  }

  // 2. State updates (grouped by type.id; preserves multi-revision sequences when repeated)
  const groupState = list => {
    const map = new Map();
    for (const item of (list || [])) {
      const k = `${item.type || 'state'}.${item.id || ''}`;
      if (!map.has(k)) map.set(k, []);
      map.get(k).push(item.value);
    }
    return map;
  };
  const bState = groupState(base.state_updates);
  const cState = groupState(cand.state_updates);
  for (const key of [...new Set([...bState.keys(), ...cState.keys()])].sort()) {
    const bList = bState.get(key) || [];
    const cList = cState.get(key) || [];
    if (deepEqual(bList, cList)) continue;
    if (bList.length === 1 && cList.length === 1 && isPlainObj(bList[0]) && isPlainObj(cList[0])) {
      const bv = bList[0], cv = cList[0];
      for (const field of [...new Set([...Object.keys(bv), ...Object.keys(cv)])].sort()) {
        const hb = Object.hasOwn(bv, field), hc = Object.hasOwn(cv, field);
        if (hb && hc && deepEqual(bv[field], cv[field])) continue;
        const kind = !hb ? 'added' : !hc ? 'removed' : 'changed';
        changes.push({scope: 'state', path: `state.${key}.${field}`, kind, before: bv[field], after: cv[field]});
      }
    } else {
      const bv = bList.length === 1 ? bList[0] : (bList.length ? bList : undefined);
      const cv = cList.length === 1 ? cList[0] : (cList.length ? cList : undefined);
      const kind = !bList.length ? 'added' : !cList.length ? 'removed' : 'changed';
      changes.push({scope: 'state', path: `state.${key}`, kind, before: bv, after: cv});
    }
  }

  // 3. Planned downstream tasks (multiset count comparison with order-independent sibling-ID normalization)
  const normalizePlannedTasks = list => {
    const items = Array.isArray(list) ? list : [];
    const siblingIds = new Set(items.map(t => (typeof t?.id === 'string' && t.id) ? t.id : '').filter(Boolean));
    const refsSibling = src => {
      if (!isPlainObj(src)) return false;
      const ids = [...(Object.hasOwn(src, 'record') ? [src.record] : []), ...(Array.isArray(src.records) ? src.records : [])];
      return ids.some(r => typeof r === 'string' && [...siblingIds].some(sid => r === sid || r.startsWith(sid + '.')));
    };
    const ownSortKey = t => {
      const staticInputs = {};
      if (isPlainObj(t?.inputs)) {
        for (const [p, s] of Object.entries(t.inputs)) {
          if (!refsSibling(s)) staticInputs[p] = s;
        }
      }
      return canonicalJSON({
        ref: t?.ref || '',
        node: t?.node || '',
        round: t?.round || '',
        implementation: t?.implementation || '',
        parameters: t?.parameters || {},
        inputs: staticInputs,
        sibling_after_count: (Array.isArray(t?.after) ? t.after : []).filter(a => siblingIds.has(a)).length,
      });
    };
    const orderedItems = [...items].sort((a, b) => ownSortKey(a).localeCompare(ownSortKey(b)));
    const idToAlias = new Map();
    orderedItems.forEach((t, idx) => {
      if (typeof t?.id === 'string' && t.id) {
        idToAlias.set(t.id, t.ref ? `@planned:${t.ref}` : `@planned#${idx}(${t.node || ''})`);
      }
    });
    const orderedIds = [...idToAlias.keys()].sort((a, b) => b.length - a.length);
    const rewriteRec = recId => {
      if (typeof recId !== 'string') return recId;
      for (const tid of orderedIds) {
        if (recId === tid) return idToAlias.get(tid);
        if (recId.startsWith(tid + '.')) return idToAlias.get(tid) + recId.slice(tid.length);
      }
      return recId;
    };
    return items.map(t => {
      const norm = {...t};
      if (isPlainObj(t.inputs)) {
        const nextInputs = {};
        for (const [port, src] of Object.entries(t.inputs)) {
          if (isPlainObj(src)) {
            const c = {...src};
            if (Object.hasOwn(c, 'record')) c.record = rewriteRec(c.record);
            if (Array.isArray(c.records)) c.records = c.records.map(rewriteRec);
            nextInputs[port] = c;
          } else {
            nextInputs[port] = src;
          }
        }
        norm.inputs = nextInputs;
      }
      if (Array.isArray(t.after)) {
        norm.after = t.after.map(a => idToAlias.get(a) || a).sort();
      }
      return norm;
    });
  };
  const formatInputVal = v => {
    if (isPlainObj(v) && Object.keys(v).length === 1) {
      if (Object.hasOwn(v, 'literal')) return evalFormatInline(v.literal, 40);
      if (Object.hasOwn(v, 'record')) return `record:${v.record}`;
      if (Object.hasOwn(v, 'records')) return `records:${evalFormatInline(v.records, 40)}`;
    }
    return evalFormatInline(v, 40);
  };
  const taskLabel = t => {
    const head = [t.node, t.ref || t.round].filter(Boolean).join(' · ') || 'task';
    const extras = [];
    if (t.implementation) extras.push(`impl=${t.implementation}`);
    if (isPlainObj(t.inputs) && Object.keys(t.inputs).length) {
      const pairs = Object.keys(t.inputs).sort().map(k => `${k}=${formatInputVal(t.inputs[k])}`);
      extras.push(`inputs: ${pairs.join(', ')}`);
    }
    if (isPlainObj(t.parameters) && Object.keys(t.parameters).length) {
      const pairs = Object.keys(t.parameters).sort().map(k => `${k}=${evalFormatInline(t.parameters[k], 40)}`);
      extras.push(`params: ${pairs.join(', ')}`);
    }
    if (Array.isArray(t.after) && t.after.length) extras.push(`after: ${t.after.join(',')}`);
    return extras.length ? `${head} (${extras.join('; ')})` : head;
  };
  const taskSig = t => canonicalJSON({
    node: t.node,
    ref: t.ref,
    round: t.round,
    implementation: t.implementation,
    parameters: isPlainObj(t.parameters) && Object.keys(t.parameters).length ? t.parameters : undefined,
    inputs: isPlainObj(t.inputs) && Object.keys(t.inputs).length ? t.inputs : undefined,
    after: Array.isArray(t.after) && t.after.length ? t.after : undefined,
  });
  const countTasks = list => {
    const map = new Map();
    for (const t of normalizePlannedTasks(list)) {
      const sig = taskSig(t);
      const entry = map.get(sig) || {label: taskLabel(t), count: 0};
      entry.count += 1;
      map.set(sig, entry);
    }
    return map;
  };
  const bTasks = countTasks(base.planned_tasks);
  const cTasks = countTasks(cand.planned_tasks);
  for (const [sig, entry] of cTasks.entries()) {
    const diff = entry.count - (bTasks.get(sig)?.count || 0);
    for (let i = 0; i < diff; i++) {
      changes.push({scope: 'planned_tasks', path: 'planned_tasks', kind: 'added', before: undefined, after: entry.label});
    }
  }
  for (const [sig, entry] of bTasks.entries()) {
    const diff = entry.count - (cTasks.get(sig)?.count || 0);
    for (let i = 0; i < diff; i++) {
      changes.push({scope: 'planned_tasks', path: 'planned_tasks', kind: 'removed', before: entry.label, after: undefined});
    }
  }

  // 4. Local file changes (only when baseline explicitly tracks file_changes, e.g. A/B replay or snapshotted Run)
  if (isPlainObj(base) && Object.hasOwn(base, 'file_changes')) {
    const indexFiles = list => {
      const map = new Map();
      for (const f of (Array.isArray(list) ? list : [])) {
        if (isPlainObj(f) && typeof f.path === 'string' && f.path) map.set(f.path, f);
      }
      return map;
    };
    const fileLabel = f => `${f.kind || 'modified'}${f.after_sha256 ? ' (' + String(f.after_sha256).slice(0, 8) + ')' : ''}`;
    const bFiles = indexFiles(base.file_changes);
    const cFiles = indexFiles(cand.file_changes);
    for (const fpath of [...new Set([...bFiles.keys(), ...cFiles.keys()])].sort()) {
      const bf = bFiles.get(fpath);
      const cf = cFiles.get(fpath);
      if (bf && cf && (bf.kind || '') === (cf.kind || '') && (bf.after_sha256 || '') === (cf.after_sha256 || '')) continue;
      const kind = !bf ? 'added' : !cf ? 'removed' : 'changed';
      changes.push({
        scope: 'files',
        path: `file:${fpath}`,
        kind,
        before: bf ? fileLabel(bf) : undefined,
        after: cf ? fileLabel(cf) : undefined,
      });
    }
  }
  return changes;
}

function compareEvalRuns(candidateRun, baselineRun = null) {
  const results = Array.isArray(candidateRun?.results) ? candidateRun.results : [];
  const isAB = Boolean(baselineRun && baselineRun.id && baselineRun.id !== (candidateRun?.eval_run_id || candidateRun?.id));
  const baseMap = new Map();
  if (isAB) {
    for (const r of (baselineRun.results || [])) {
      if (r?.case_id) baseMap.set(r.case_id, r);
    }
  }
  const leftLabel = isAB ? evalTargetLabel(baselineRun.target, baselineRun.loop_id) : '历史线上参考';
  const items = results.map(item => {
    const historical = item.historical_baseline || (item.comparison_mode === 'eval_run' ? null : (item.baseline || null));
    if (isAB) {
      const baseItem = baseMap.get(item.case_id) || null;
      const matched = Boolean(baseItem && baseItem.candidate);
      const left = matched ? baseItem.candidate : null;
      const changes = (matched && item.candidate) ? computeDecisionDiffs(left, item.candidate) : [];
      const isChanged = matched && Boolean(item.candidate) && changes.length > 0;
      const isPairedWithBaseline = candidateRun?.baseline_run?.eval_run_id === baselineRun.id;
      let regression = 'new_case';
      let baselinePassed = null;
      let assertionsChanged = false;
      let inputsChanged = false;
      if (baseItem) {
        const baseDigest = baseItem.sandbox?.input_digest || '';
        const currDigest = item.sandbox?.input_digest || '';
        inputsChanged = Boolean((isPairedWithBaseline && item.inputs_changed) || (baseDigest && currDigest && baseDigest !== currDigest));
        if (isPairedWithBaseline && typeof item.regression === 'string') {
          baselinePassed = typeof item.baseline_passed === 'boolean' ? item.baseline_passed : Boolean(baseItem.passed);
          regression = item.regression;
          assertionsChanged = Boolean(item.assertions_changed);
        } else {
          const specChanged = Array.isArray(item.assertions_spec) && Array.isArray(baseItem.assertions_spec) && !deepEqual(item.assertions_spec, baseItem.assertions_spec);
          assertionsChanged = specChanged;
          if (!isChanged && Boolean(baseItem.passed) !== Boolean(item.passed)) {
            // Identical candidate decision with different pass verdict means assertion criteria changed between runs
            assertionsChanged = true;
            baselinePassed = Boolean(item.passed);
          } else {
            baselinePassed = Boolean(baseItem.passed);
          }
          regression = baselinePassed ? (item.passed ? 'still_pass' : 'regressed') : (item.passed ? 'fixed' : 'still_fail');
        }
      }
      return {
        item, left, leftLabel, matched, changes,
        changed: isChanged,
        regression, baselinePassed, assertionsChanged, inputsChanged, historical,
      };
    }
    const left = historical || item.baseline || {};
    const changes = item.candidate ? computeDecisionDiffs(left, item.candidate) : [];
    return {
      item, left, leftLabel, matched: true, changes,
      changed: Boolean(item.candidate) && changes.length > 0,
      regression: null, baselinePassed: null, historical,
    };
  });
  const passed = items.filter(x => x.item.passed).length;
  const changed = items.filter(x => x.changed).length;
  const summary = {
    total: items.length,
    passed,
    failed: items.length - passed,
    changed,
    ...(isAB ? {
      fixed: items.filter(x => x.regression === 'fixed').length,
      regressed: items.filter(x => x.regression === 'regressed').length,
      still_pass: items.filter(x => x.regression === 'still_pass').length,
      still_fail: items.filter(x => x.regression === 'still_fail').length,
      unmatched: items.filter(x => x.regression === 'new_case').length,
      assertions_changed: items.filter(x => x.assertionsChanged).length,
      inputs_changed: items.filter(x => x.inputsChanged).length,
    } : {}),
  };
  return {mode: isAB ? 'eval_run' : 'historical', baselineLabel: leftLabel, summary, items};
}

function evalFieldChangesHTML(changes, hasCandidate, matched = true, isAB = false) {
  if (!hasCandidate) {
    return `<div class="eval-diff-summary is-unchanged"><span class="muted">本次回放未产出候选结果，无法与${isAB ? '对比基线' : '历史参考'}做字段对比。</span></div>`;
  }
  if (!matched) {
    return '<div class="eval-diff-summary is-unchanged"><span class="muted">所选对比基线中没有这条用例的候选结果，暂无法计算 A/B 差异。</span></div>';
  }
  if (!changes.length) {
    return `<div class="eval-diff-summary is-unchanged"><span class="muted">输出、业务状态、下游任务编排与文件变更均与${isAB ? '基线 A ' : '历史参考'}一致。</span></div>`;
  }
  const kindMeta = {
    added: {cls: 'is-added', label: '新增'},
    removed: {cls: 'is-removed', label: '移除'},
    changed: {cls: 'is-changed', label: '变更'},
  };
  return `<div class="eval-diff-summary">
    <div class="eval-diff-summary-head"><strong>字段级差异（${changes.length} 处）</strong></div>
    <ul class="eval-field-diff-list">${changes.map(ch => {
      const m = kindMeta[ch.kind] || kindMeta.changed;
      const body = ch.kind === 'added'
        ? `<span class="diff-val-after">${esc(evalFormatInline(ch.after))}</span>`
        : ch.kind === 'removed'
          ? `<span class="diff-val-before">${esc(evalFormatInline(ch.before))}</span>`
          : `<span class="diff-val-before">${esc(evalFormatInline(ch.before))}</span><span class="diff-arrow" aria-hidden="true">→</span><span class="diff-val-after">${esc(evalFormatInline(ch.after))}</span>`;
      return `<li class="eval-field-diff-row">
        <span class="diff-kind-pill ${m.cls}">${m.label}</span>
        <code class="diff-path">${esc(ch.path)}</code>
        <div class="diff-values">${body}</div>
      </li>`;
    }).join('')}</ul>
  </div>`;
}

function evalFileChangesBlockHTML(fileChanges) {
  if (!Array.isArray(fileChanges) || !fileChanges.length) return '';
  const labels = {added: {cls: 'is-added', text: '新增'}, modified: {cls: 'is-changed', text: '修改'}, deleted: {cls: 'is-removed', text: '删除'}};
  return `<details class="eval-raw-compare eval-file-changes">
    <summary>本地文件变更（沙盒捕获 ${fileChanges.length} 项）</summary>
    <ul class="eval-file-change-list">${fileChanges.map(f => {
      const m = labels[f.kind] || labels.modified;
      const sizeInfo = f.after_size != null ? ` · ${f.after_size} B` : (f.before_size != null ? ` · 原 ${f.before_size} B` : '');
      return `<li class="eval-file-change-item">
        <div class="eval-file-change-head">
          <span class="diff-kind-pill ${m.cls}">${m.text}</span>
          <code class="diff-path">${esc(f.path)}</code>
          <small class="muted">${esc(sizeInfo)}${f.note ? ` · ${esc(f.note)}` : ''}</small>
        </div>
        ${f.diff ? `<pre class="eval-file-diff-pre">${esc(f.diff)}</pre>` : ''}
      </li>`;
    }).join('')}</ul>
  </details>`;
}

function evalJSONBlock(label, value) {
  if (value == null || (Array.isArray(value) && !value.length) || (typeof value === 'object' && !Array.isArray(value) && !Object.keys(value).length)) {
    return `<div class="eval-subblock"><h5>${esc(label)}</h5><p class="small muted">无</p></div>`;
  }
  return `<div class="eval-subblock"><h5>${esc(label)}</h5><pre>${esc(JSON.stringify(value, null, 2))}</pre></div>`;
}

function evalResultCardHTML(entry, isAB = false, rightLabel = '本次离线回放') {
  const {item, left, leftLabel, matched, changes, changed, regression, assertionsChanged, inputsChanged, historical} = entry;
  const statusPill = item.passed
    ? '<span class="badge completed">通过</span>'
    : '<span class="badge fault">未通过</span>';
  const regPills = {
    fixed: '<span class="badge completed">✓ 已修复</span>',
    regressed: '<span class="badge fault">✕ 退化</span>',
    new_case: '<span class="badge">基线无此用例</span>',
  };
  const regPill = isAB && regression && regPills[regression] ? regPills[regression] : '';
  const criteriaPill = isAB && assertionsChanged ? '<span class="badge waiting">验收标准已变</span>' : '';
  const inputDriftPill = isAB && inputsChanged ? '<span class="badge waiting">输入文件已变</span>' : '';
  const hasCandidate = Boolean(item.candidate);
  const changePill = !hasCandidate
    ? '<span class="badge fault">未完成回放</span>'
    : !matched
      ? ''
      : changed
        ? '<span class="badge waiting">决策有变化</span>'
        : `<span class="badge">${isAB ? '与基线 A 一致' : '与参考一致'}</span>`;
  const assertions = (item.assertions || []).length
    ? `<ul class="eval-assert-list">${item.assertions.map(a => `<li class="${a.passed ? 'is-pass' : 'is-fail'}"><strong>${a.passed ? '✓' : '✕'}</strong><span>${esc(a.message)}${a.detail ? ` <small>(${esc(a.detail)})</small>` : ''}</span></li>`).join('')}</ul>`
    : '';
  const base = left || {};
  const cand = item.candidate || {};
  const openRaw = hasCandidate && (changed || !item.passed) ? ' open' : '';
  const sb = item.sandbox;
  const sbLabel = sb?.source === 'live_fallback'
    ? '实时沙盒隔离'
    : (sb?.source === 'paired_baseline' ? '复用基线沙盒' : '沙盒还原');
  const sbText = sb && (sb.file_count || sb.root_count)
    ? ` · ${sbLabel} ${sb.file_count || 0} 文件`
    : '';
  const leftHead = isAB
    ? `基线 A · ${esc(leftLabel)} <span>${esc(matched ? (base.status || '—') : '无匹配')}</span>`
    : `历史线上参考 ${base.loop_version ? `<span>v${esc(base.loop_version)}</span>` : ''}`;
  const histRefHTML = isAB && historical
    ? `<details class="eval-raw-compare"><summary>查看当时历史线上参考${historical.loop_version ? ` (v${esc(historical.loop_version)})` : ''}</summary>
        <div class="eval-diff-col" style="margin-top:8px">
          ${evalJSONBlock('输出 (outputs)', historical.outputs)}
          ${evalJSONBlock('状态变更 (state)', historical.state_updates)}
          ${evalJSONBlock('编排的下游任务 (planned_tasks)', historical.planned_tasks)}
          ${historical.file_changes?.length ? evalJSONBlock('文件变更 (file_changes)', historical.file_changes.map(f => ({path: f.path, kind: f.kind, after_size: f.after_size}))) : ''}
        </div>
      </details>`
    : '';
  return `<article class="eval-result-card ${!item.passed || regression === 'regressed' ? 'is-failed' : ''}">
    <header class="eval-result-head">
      <div>
        <h4>${esc(item.case_name || item.case_id)}</h4>
        <small class="muted">节点 <code>${esc(item.node_id)}</code> · 耗时 ${esc(String(item.elapsed_seconds ?? 0))}s${esc(sbText)} · 用例 <code>${esc(item.case_id)}</code></small>
      </div>
      <div class="eval-pills">
        ${statusPill}${regPill}${criteriaPill}${inputDriftPill}${changePill}
        <button type="button" class="btn-ghost eval-copy-btn" data-eval-copy-id="${esc(item.case_id)}" data-eval-copy-name="${esc(item.case_name || '')}">复制引用</button>
      </div>
    </header>
    ${item.error ? `<p class="notice">${esc(item.error)}${cand.stderr_tail ? '\n' + esc(cand.stderr_tail.slice(-400)) : ''}</p>` : ''}
    ${assertions}
    ${evalFieldChangesHTML(changes, hasCandidate, matched, isAB)}
    ${evalFileChangesBlockHTML(cand.file_changes)}
    <details class="eval-raw-compare"${openRaw}>
      <summary>${isAB ? '完整基线 A vs 本次 B 原文' : '完整历史参考 vs 本次离线回放原文'}</summary>
      <div class="eval-diff-grid">
        <section class="eval-diff-col">
          <div class="eval-diff-label">${leftHead}</div>
          ${matched ? evalJSONBlock('输出 (outputs)', base.outputs) + evalJSONBlock('状态变更 (state)', base.state_updates) + evalJSONBlock('编排的下游任务 (planned_tasks)', base.planned_tasks) + (base.file_changes?.length ? evalJSONBlock('文件变更 (file_changes)', base.file_changes.map(f => ({path: f.path, kind: f.kind, after_size: f.after_size}))) : '') : '<p class="small muted">对比基线无此用例</p>'}
        </section>
        <section class="eval-diff-col eval-diff-candidate">
          <div class="eval-diff-label">${esc(rightLabel)} <span>${esc(hasCandidate ? (cand.status || '—') : '未执行')}</span></div>
          ${hasCandidate ? evalJSONBlock('输出 (outputs)', cand.outputs) + evalJSONBlock('状态变更 (state)', cand.state_updates) + evalJSONBlock('编排的下游任务 (planned_tasks)', cand.planned_tasks) + (cand.file_changes?.length ? evalJSONBlock('文件变更 (file_changes)', cand.file_changes.map(f => ({path: f.path, kind: f.kind, after_size: f.after_size}))) : '') : '<p class="small muted">无候选输出</p>'}
        </section>
      </div>
    </details>
    ${histRefHTML}
  </article>`;
}

function evalRunsListHTML(runs, activeRunId) {
  if (!runs.length) {
    return `<div class="eval-empty-card">
      <div class="eval-empty-body">
        <h3>还没有回归评测记录</h3>
        <p class="muted">先对已发布版本跑一次离线回放建基线 A，改完草稿后再跑 B 对比净差异；结果会自动沉淀在这里。</p>
      </div>
      <button type="button" class="btn-ghost" id="eval-copy-agent-hint">复制给 Agent 的示例指令</button>
    </div>`;
  }
  return `<div class="eval-run-list" role="list">${runs.map(r => {
    const s = r.summary || {};
    const total = s.total || 0;
    const passed = s.passed || 0;
    const failed = s.failed || 0;
    const changed = s.changed || 0;
    const isActive = r.id === activeRunId;
    const targetKind = r.target?.kind === 'draft' ? '草稿' : '已发布';
    const targetTitle = [r.target?.name || r.loop_id, r.target?.version ? 'v' + r.target.version : '', r.target?.kind === 'draft' && r.target?.revision != null ? 'rev ' + r.target.revision : ''].filter(Boolean).join(' · ');
    const abPill = r.baseline_run ? `<span class="eval-kind-chip">A/B</span>` : '';
    const regPill = s.regressed ? `<span class="badge fault">${s.regressed} 退化</span>` : (s.fixed ? `<span class="badge completed">+${s.fixed} 修复</span>` : '');
    return `<button type="button" class="eval-run-row ${isActive ? 'is-active' : ''}" data-eval-select-run="${esc(r.id)}" aria-pressed="${isActive}">
      <div class="eval-run-main">
        <div class="eval-run-title-line">
          <span class="eval-kind-chip ${r.target?.kind === 'draft' ? 'is-draft' : ''}">${targetKind}</span>
          ${abPill}
          <strong>${esc(targetTitle)}</strong>
          <small class="muted">${esc(runDate(r.created_at))}</small>
        </div>
        ${r.notes ? `<p class="eval-run-notes">${esc(r.notes)}</p>` : ''}
      </div>
      <div class="eval-run-metrics">
        <span class="badge ${failed ? 'fault' : 'completed'}">${passed}/${total} 通过</span>
        ${regPill}
        <span class="badge ${changed ? 'waiting' : ''}">${changed ? `${changed} 处变化` : '无变化'}</span>
      </div>
    </button>`;
  }).join('')}</div>`;
}

function evalBaselinePickerHTML(result) {
  if (!result) return '';
  const curId = result.eval_run_id || result.id;
  const sameLoopRuns = (evalState.evalRuns || []).filter(r => r.id !== curId && (!result.loop_id || r.loop_id === result.loop_id));
  const pinnedBase = result.baseline_run;
  const options = ['<option value="historical"' + (evalState.compareBaselineId === 'historical' ? ' selected' : '') + '>历史线上参考</option>'];
  const seen = new Set();
  if (pinnedBase?.eval_run_id && pinnedBase.eval_run_id !== curId) {
    seen.add(pinnedBase.eval_run_id);
    const lbl = evalTargetLabel(pinnedBase.target, pinnedBase.loop_id || result.loop_id);
    const dt = pinnedBase.created_at ? ` · ${runDate(pinnedBase.created_at)}` : '';
    options.push(`<option value="${esc(pinnedBase.eval_run_id)}"${evalState.compareBaselineId === pinnedBase.eval_run_id ? ' selected' : ''}>默认配对基线：${esc(lbl)}${esc(dt)}</option>`);
  }
  for (const r of sameLoopRuns) {
    if (seen.has(r.id)) continue;
    seen.add(r.id);
    const lbl = evalTargetLabel(r.target, r.loop_id);
    const dt = r.created_at ? ` · ${runDate(r.created_at)}` : '';
    options.push(`<option value="${esc(r.id)}"${evalState.compareBaselineId === r.id ? ' selected' : ''}>${esc(lbl)}${esc(dt)}</option>`);
  }
  if (options.length <= 1) return '';
  return `<label class="eval-baseline-picker">
    <span class="small muted">对比基线</span>
    <select id="eval-baseline-select">${options.join('')}</select>
  </label>`;
}

function evalResultsHTML(result, loading = false) {
  if (loading && !result) {
    return '<section class="compare-section eval-results-section"><p class="empty-inline">正在读取该次评测对比详情…</p></section>';
  }
  if (!result) return '';
  const targetLabel = evalTargetLabel(result.target, result.loop_id);
  const when = result.created_at ? ` · ${runDate(result.created_at)}` : '';
  const activeBaseId = evalState.compareBaselineId;
  const baselineRun = (activeBaseId && activeBaseId !== 'historical') ? (evalState.baselineRunCache[activeBaseId] || null) : null;
  const compared = compareEvalRuns(result, baselineRun);
  const s = compared.summary;
  const isAB = compared.mode === 'eval_run';
  const pickerHTML = evalBaselinePickerHTML(result);
  const loadingBaseNote = evalState.loadingBaseline ? '<p class="small muted" style="margin:0 0 10px">正在读取所选对比基线…</p>' : '';
  const kpiPassSub = isAB
    ? `${s.fixed ? `+${s.fixed} 修复` : '0 修复'} · ${s.still_pass || 0} 保持通过`
    : '契约与断言通过';
  const kpiFailSub = isAB
    ? (s.regressed ? `${s.regressed} 处相对基线退化` : (s.failed ? '0 退化（原有失败）' : '0 退化 · 全部通过'))
    : (s.failed ? '请重点复核下方用例' : '全部通过');
  return `<section class="compare-section eval-results-section${loading ? ' is-loading' : ''}"${loading ? ' aria-busy="true"' : ''}>
    <div class="compare-section-head">
      <div>
        <h3>评测对比详情</h3>
        <small class="muted">${esc(targetLabel)}${esc(when)} · 隔离平台状态与沙盒小文件，不派发下游任务与外部通知</small>
      </div>
      <div class="eval-detail-controls">
        ${pickerHTML}
        <span class="mono small muted">${esc(result.eval_run_id || result.id || '')}</span>
      </div>
    </div>
    ${loadingBaseNote}
    ${result.notes ? `<p class="eval-detail-notes">${esc(result.notes)}</p>` : ''}
    <div class="overview-kpi-strip eval-kpi-strip">
      <div class="overview-kpi"><span class="overview-kpi-label">回放用例</span><strong class="overview-kpi-value">${s.total || 0}</strong><small>${isAB ? 'A/B 同场对比' : '沙盒回放'}</small></div>
      <div class="overview-kpi"><span class="overview-kpi-label">通过</span><strong class="overview-kpi-value">${s.passed || 0}</strong><small>${esc(kpiPassSub)}</small></div>
      <div class="overview-kpi ${s.failed || s.regressed ? 'is-alert' : ''}"><span class="overview-kpi-label">未通过</span><strong class="overview-kpi-value">${s.failed || 0}</strong><small>${esc(kpiFailSub)}</small></div>
      <div class="overview-kpi"><span class="overview-kpi-label">${isAB ? '相对基线 A 有变化' : '相对历史有变化'}</span><strong class="overview-kpi-value">${s.changed || 0}</strong><small>输出、状态、计划或文件变更</small></div>
    </div>
    <div class="eval-result-list">${compared.items.map(entry => evalResultCardHTML(entry, isAB, `本次 B · ${targetLabel}`)).join('')}</div>
  </section>`;
}

function evalCasesHTML(cases, tagHref) {
  if (!cases.length) {
    return `<div class="work-empty"><span aria-hidden="true">↺</span><h3>还没有回归评测用例</h3><p>在任意历史 Run 的运行过程中，点击已完成 Agent 决策节点上的「存为回归用例」，或直接让 Agent 从历史 Run 批量沉淀回归用例。</p></div>`;
  }
  const buildTagHref = tagHref || ((c, t) => routeHash({type: 'evals', loopId: c.loop_id, tag: t}));
  return `<div class="progress-list">${cases.map(c => {
    const b = c.baseline_summary || {};
    const tags = (c.tags || []).map(t => `<a class="tag-chip tag-chip-sm" href="${esc(buildTagHref(c, t))}" data-route-link>#${esc(t)}</a>`).join('');
    const last = c.last_eval
      ? `<span class="badge ${c.last_eval.passed ? 'completed' : 'fault'}">${c.last_eval.passed ? '上次通过' : '上次未通过'}</span>${c.last_eval.changed ? '<span class="badge waiting">有变化</span>' : ''}`
      : '<span class="badge">待评测</span>';
    const lockPill = c.locked
      ? '<span class="badge" title="已锁定：防止自动优化修改或删除，需显式 unlock 才能变更">🔒 已锁定</span>'
      : '';
    return `<article class="progress-list-row eval-case-row">
      <div class="eval-case-main">
        <small>${esc([c.loop_name, c.node_label, b.loop_version ? '基线 v' + b.loop_version : ''].filter(Boolean).join(' · '))}</small>
        <h3>${esc(c.name)}</h3>
        ${c.notes ? `<p>${esc(c.notes)}</p>` : ''}
        <div class="eval-case-meta">
          ${tags ? `<span class="tag-list">${tags}</span>` : ''}
          <small class="muted">基线：${(b.output_keys || []).length} 项输出 · ${b.state_update_count || 0} 项状态 · ${b.planned_task_count || 0} 个下游计划${c.file_snapshot?.file_count ? ` · ${c.file_snapshot.file_count} 文件快照` : ''}${c.assertion_count ? ` · ${c.assertion_count} 条断言` : ''}</small>
        </div>
      </div>
      <div class="eval-case-actions">
        <div class="eval-pills">${lockPill}${last}</div>
        <div class="toolbar">
          <button type="button" class="btn-ghost" data-eval-inspect-case="${esc(c.id)}">查看快照</button>
          <button type="button" class="btn-ghost" data-eval-copy-id="${esc(c.id)}" data-eval-copy-name="${esc(c.name)}">复制 ID</button>
        </div>
      </div>
    </article>`;
  }).join('')}</div>`;
}

function loopDiagnosticReviewHTML(loopId, items, canStartReview, reviewKey = '') {
  const matched = (items || []).filter(i => i.scope?.loop_id === loopId);
  if (!matched.length) {
    return `<div class="eval-empty-card loop-diag-empty">
      <div class="eval-empty-body">
        <h4>还没有已发布的运行复盘报告</h4>
        <p class="muted">复制复盘指令交给你的本地 Agent，结合真实 Run 轨迹定位耗时、重复读取与弱决策点，并沉淀下方离线回归用例。</p>
      </div>
      ${canStartReview ? `<button type="button" class="btn-ghost" data-review-loop="${esc(loopId)}">✦ 复制复盘指令给 Agent</button>` : ''}
    </div>`;
  }
  const item = matched[0];
  const reportLink = item.report_url
    ? `<a class="button" href="${esc(item.report_url)}" target="_blank" rel="noopener noreferrer">查看报告 →</a>`
    : typeof navLink === 'function' ? navLink({type: 'timeline', id: item.timeline_id}, '查看复盘记录 →') : '';
  const stateChip = typeof assignmentStatus === 'function' ? assignmentStatus(item.state) : `<span class="badge">${esc(item.state || '')}</span>`;
  return `<article class="review-row loop-diag-row">
    <div>
      <header><h4>${esc(item.title || loopId)} · 最近诊断复盘</h4>${stateChip}</header>
      <small class="muted">${esc(runDate(item.reported_at ?? item.at))}${item.count == null ? '' : ' · 覆盖 ' + esc(item.count) + ' 个 Run'}</small>
    </div>
    <footer>
      ${reportLink}
      ${canStartReview ? `<button type="button" class="btn-ghost" data-review-loop="${esc(loopId)}">✦ 复制复盘指令给 Agent</button>` : ''}
    </footer>
  </article>`;
}

function updateLoopReviewTabBadge(caseCount, evalRunCount) {
  const el = $('loop-tab-review-count');
  if (!el) return;
  const total = caseCount || evalRunCount || 0;
  el.textContent = total ? String(total) : '';
  el.hidden = !total;
}

function canStartLoopReview(loopItem) {
  if (!loopItem?.loop_definition?.id) return false;
  if (loopItem.installedKey) return true;
  const loopId = loopItem.loop_definition.id;
  return typeof catalog !== 'undefined' && catalog.some(c => c.loop_definition?.id === loopId && !c.archived_at);
}

function renderLoopReviewPanelView() {
  const root = $('loop-review-panel');
  if (!root || !editor) return;
  const bp = editor.loop_definition;
  const loopId = bp.id;
  const tagFilter = activeRoute.tag || '';
  const tagHref = (_, t) => routeHash({type: 'editor', id: editor.routeId, tab: 'review', ...(t ? {tag: t} : {})});
  const tagPills = evalState.tags.length
    ? `<div class="tag-list"><a class="tag-chip ${tagFilter ? '' : 'active'}" href="${esc(tagHref(null, ''))}" data-route-link>全部标签</a>${evalState.tags.map(t =>
        `<a class="tag-chip ${tagFilter === t.tag ? 'active' : ''}" href="${esc(tagHref(null, t.tag))}" data-route-link>#${esc(t.tag)} <span>${t.count}</span></a>`
      ).join('')}</div>`
    : '';
  const canStart = canStartLoopReview(editor);
  const reviewKey = editor.installedKey || '';

  root.innerHTML = `
    <div class="loop-review-head">
      <div>
        <h2>${esc(bp.name || loopId)} · 复盘与评测</h2>
        <p class="muted">汇总历史 Run 诊断复盘，并对照已沉淀用例审阅 Agent 调优草稿后的离线回归差异（隔离平台状态，不派发下游任务与外部通知）。</p>
      </div>
      <div class="toolbar">
        ${editor.installedKey ? `<a class="button btn-ghost" href="${esc(routeHash({type: 'run-list', loopId}))}" data-route-link>查看此 Loop 的 Run</a>` : ''}
        <button type="button" class="btn-ghost" id="loop-review-refresh">刷新</button>
      </div>
    </div>

    <section class="loop-diag-section">
      <div class="compare-section-head">
        <div><h3>运行复盘（诊断报告）</h3><small class="muted">发现历史运行中的耗时、重复读取与待改进决策点，顺手把踩坑节点存为下方回归用例。</small></div>
      </div>
      <div id="loop-diag-content">${loopDiagnosticReviewHTML(loopId, evalState.reviewItems, canStart, reviewKey)}</div>
    </section>

    <div class="eval-filter-bar">
      <div class="eval-selectors">
        ${tagPills || '<span class="small muted">用例与评测记录均按当前 Loop 自动归集</span>'}
      </div>
      <div class="eval-agent-note">
        <span class="small muted">用例维护、断言编写与离线回放均通过 Agent 执行，本页用于审阅评测趋势与差异。</span>
      </div>
    </div>

    <section class="eval-history-section">
      <div class="compare-section-head">
        <div><h3>历次回归评测记录（${evalState.evalRuns.length}）</h3><small class="muted">点击任意一次评测记录，在下方展开字段级基线对比。</small></div>
      </div>
      ${evalRunsListHTML(evalState.evalRuns, evalState.activeRunId)}
    </section>

    ${evalResultsHTML(evalState.activeResult, evalState.loadingRun)}

    <section class="eval-cases-section">
      <div class="compare-section-head">
        <div><h3>已沉淀回归用例集（${evalState.totalCases || evalState.cases.length}）</h3><small class="muted">保存在本地平台数据库中，不随 .loop.zip 导出泄漏真实业务数据。</small></div>
      </div>
      ${evalCasesHTML(evalState.cases, tagHref)}
      ${evalState.hasMoreCases ? `<div class="toolbar" style="margin-top:12px"><button type="button" class="btn-ghost" data-eval-load-more ${evalState.loadingMoreCases ? 'disabled' : ''}>${evalState.loadingMoreCases ? '正在加载…' : `加载更多用例（已显示 ${evalState.cases.length} / ${evalState.totalCases}）`}</button></div>` : ''}
    </section>
  `;
}

async function loadLoopReviewBadge(loopItem) {
  if (!loopItem?.loop_definition?.id) return;
  const loopId = loopItem.loop_definition.id;
  const serial = ++evalBadgeSerial;
  try {
    const listed = await platformCall('check_loop', {mode: 'eval_cases', operation: 'list', loop_id: loopId, limit: 1});
    if (serial !== evalBadgeSerial || editor?.loop_definition?.id !== loopId) return;
    updateLoopReviewTabBadge(listed.total ?? (listed.cases || []).length, 0);
  } catch {
    if (serial !== evalBadgeSerial || editor?.loop_definition?.id !== loopId) return;
    updateLoopReviewTabBadge(0, 0);
  }
}

async function refreshLoopReviewStatus(force = false) {
  if (page !== 'editor' || activeRoute.tab !== 'review' || !editor) return;
  const now = Date.now();
  if (!force && now - evalState.lastReviewFetch < 3000) return;
  evalState.lastReviewFetch = now;
  const loopId = editor.loop_definition.id;
  const data = await api('assignments/review');
  if (page !== 'editor' || activeRoute.tab !== 'review' || editor?.loop_definition?.id !== loopId) return;
  evalState.reviewItems = data.items || [];
  const box = $('loop-diag-content');
  if (box) {
    const nextHtml = loopDiagnosticReviewHTML(loopId, evalState.reviewItems, canStartLoopReview(editor), editor.installedKey || '');
    if (typeof updateMarkup === 'function') updateMarkup(box, nextHtml, !force);
    else if (box.lastMarkup !== nextHtml) { box.innerHTML = nextHtml; box.lastMarkup = nextHtml; }
  }
}

async function ensureEvalBaselineLoaded(baselineId) {
  if (!baselineId || baselineId === 'historical') {
    evalState.compareBaselineId = 'historical';
    evalState.loadingBaseline = false;
    renderEvalsView();
    return;
  }
  evalState.compareBaselineId = baselineId;
  if (evalState.baselineRunCache[baselineId]) {
    evalState.loadingBaseline = false;
    renderEvalsView();
    return;
  }
  const serial = ++evalBaselineReadSerial;
  evalState.loadingBaseline = true;
  renderEvalsView();
  try {
    const {eval_run} = await platformCall('check_loop', {mode: 'eval_cases', operation: 'read_run', eval_run_id: baselineId});
    evalState.baselineRunCache[eval_run.id] = eval_run;
    if (serial !== evalBaselineReadSerial || evalState.compareBaselineId !== baselineId || (page !== 'evals' && !(page === 'editor' && activeRoute.tab === 'review'))) return;
    evalState.loadingBaseline = false;
    renderEvalsView();
  } catch (error) {
    if (serial !== evalBaselineReadSerial) return;
    evalState.compareBaselineId = 'historical';
    evalState.loadingBaseline = false;
    if (page === 'evals' || (page === 'editor' && activeRoute.tab === 'review')) renderEvalsView();
    toast('读取对比基线失败：' + error.message);
  }
}

function defaultBaselineForResult(evalRun) {
  const pinned = evalRun?.baseline_run?.eval_run_id;
  if (pinned && pinned !== evalRun.id) return pinned;
  return 'historical';
}

async function showLoopReviewPanel(loopItem, route = activeRoute) {
  const root = $('loop-review-panel');
  if (!root || !loopItem) return;
  const loopId = loopItem.loop_definition.id;
  const serial = ++evalLoadSerial;
  const switchedLoop = evalState.loopId !== loopId;
  evalState.loopId = loopId;
  evalState.editorId = loopItem.routeId;
  if (switchedLoop) {
    evalState.activeRunId = '';
    evalState.activeResult = null;
    evalState.compareBaselineId = 'historical';
    evalState.loadingBaseline = false;
  }
  evalState.loadingRun = false;
  const hasContent = typeof hasRenderedContent === 'function' ? hasRenderedContent(root) : Boolean(root?.innerHTML?.trim());
  let loadToken = 0;
  if (!switchedLoop && hasContent && typeof beginLoading === 'function') loadToken = beginLoading(root);
  else if (!switchedLoop && hasContent && typeof setLoadingState === 'function') setLoadingState(root, true);
  else root.innerHTML = '<p class="empty-inline">正在读取复盘报告与回归评测记录…</p>';
  try {
    const needCat = !loopItem.installedKey && typeof ensureCatalogSummary === 'function' && (!Array.isArray(catalog) || !catalog.length);
    const [reviewsData, listed, runsData] = await Promise.all([
      api('assignments/review').catch(() => ({items: []})),
      platformCall('check_loop', {
        mode: 'eval_cases', operation: 'list', loop_id: loopId,
        ...(route.tag ? {tag: route.tag} : {}),
      }),
      platformCall('check_loop', {mode: 'eval_cases', operation: 'list_runs', loop_id: loopId}),
      needCat ? ensureCatalogSummary().catch(() => null) : null,
    ]);
    if (serial !== evalLoadSerial || page !== 'editor' || activeRoute.tab !== 'review' || editor?.loop_definition?.id !== loopId) return;
    evalState.lastReviewFetch = Date.now();
    evalState.reviewItems = reviewsData.items || [];
    evalState.cases = listed.cases || [];
    evalState.totalCases = listed.total ?? evalState.cases.length;
    evalState.hasMoreCases = Boolean(listed.has_more);
    evalState.loadingMoreCases = false;
    evalState.tags = listed.tags || [];
    evalState.evalRuns = runsData.eval_runs || [];
    if (!route.tag) updateLoopReviewTabBadge(evalState.totalCases, evalState.evalRuns.length);

    const keepCurrent = evalState.activeRunId && evalState.evalRuns.some(r => r.id === evalState.activeRunId);
    const nextRunId = keepCurrent ? evalState.activeRunId : (evalState.evalRuns[0]?.id || '');
    evalState.activeRunId = nextRunId;
    if (!nextRunId) {
      evalState.activeResult = null;
      evalState.loadingRun = false;
      renderLoopReviewPanelView();
      return;
    }
    evalState.loadingRun = !(evalState.activeResult && evalState.activeResult.eval_run_id === nextRunId);
    renderLoopReviewPanelView();
    const nextRunMeta = evalState.evalRuns.find(r => r.id === nextRunId);
    const preBaseId = defaultBaselineForResult(nextRunMeta);
    const fetchBase = preBaseId !== 'historical' && !evalState.baselineRunCache[preBaseId];
    const [{eval_run}, baseRes] = await Promise.all([
      platformCall('check_loop', {mode: 'eval_cases', operation: 'read_run', eval_run_id: nextRunId}),
      fetchBase ? platformCall('check_loop', {mode: 'eval_cases', operation: 'read_run', eval_run_id: preBaseId}).catch(() => null) : Promise.resolve(null),
    ]);
    if (baseRes?.eval_run?.id) evalState.baselineRunCache[baseRes.eval_run.id] = baseRes.eval_run;
    if (serial !== evalLoadSerial || page !== 'editor' || activeRoute.tab !== 'review' || evalState.activeRunId !== nextRunId) return;
    evalState.activeResult = {...eval_run, eval_run_id: eval_run.id};
    evalState.baselineRunCache[eval_run.id] = eval_run;
    evalState.loadingRun = false;
    const defBase = defaultBaselineForResult(eval_run);
    evalState.compareBaselineId = defBase;
    if (defBase === 'historical' || evalState.baselineRunCache[defBase]) {
      evalState.loadingBaseline = false;
      renderLoopReviewPanelView();
    } else {
      renderLoopReviewPanelView();
      await ensureEvalBaselineLoaded(defBase);
    }
  } catch (error) {
    if (serial !== evalLoadSerial) return;
    evalState.loadingRun = false;
    root.innerHTML = `<p class="notice" role="alert">读取复盘与评测失败：${esc(error.message)}</p>`;
  } finally {
    if (loadToken) {
      if (typeof endLoading === 'function') endLoading(root, loadToken);
      else if (serial === evalLoadSerial && typeof setLoadingState === 'function') setLoadingState(root, false);
    }
  }
}

function renderEvalsView() {
  if (page === 'editor' && activeRoute.tab === 'review') {
    renderLoopReviewPanelView();
    return;
  }
  const root = $('evals-content');
  if (!root) return;
  const loopFilter = activeRoute.loopId || '';
  const tagFilter = activeRoute.tag || '';
  const loopMap = new Map();
  for (const item of [...evalState.drafts, ...evalState.loops]) {
    const id = item.loop_id;
    if (id && !loopMap.has(id)) loopMap.set(id, item.name || id);
  }
  for (const c of evalState.cases) {
    if (c.loop_id && !loopMap.has(c.loop_id)) loopMap.set(c.loop_id, c.loop_name || c.loop_id);
  }
  const loopOptions = '<option value="">全部 Loop</option>' + [...loopMap.entries()].map(([id, name]) =>
    `<option value="${esc(id)}" ${loopFilter === id ? 'selected' : ''}>${esc(name)} (${esc(id)})</option>`
  ).join('');

  const tagPills = evalState.tags.length
    ? `<div class="tag-list"><a class="tag-chip ${tagFilter ? '' : 'active'}" href="${esc(routeHash({type: 'evals', ...(loopFilter ? {loopId: loopFilter} : {})}))}" data-route-link>全部标签</a>${evalState.tags.map(t =>
        `<a class="tag-chip ${tagFilter === t.tag ? 'active' : ''}" href="${esc(routeHash({type: 'evals', ...(loopFilter ? {loopId: loopFilter} : {}), tag: t.tag}))}" data-route-link>#${esc(t.tag)} <span>${t.count}</span></a>`
      ).join('')}</div>`
    : '';

  root.innerHTML = `
    <div class="eval-filter-bar">
      <div class="eval-selectors">
        <label><span class="sr-only">按 Loop 筛选</span><select id="eval-loop-select">${loopOptions}</select></label>
        ${tagPills}
      </div>
      <div class="eval-agent-note">
        <span class="small muted">用例维护、断言编写与离线回放均通过 Agent 执行，本页用于审阅评测趋势与差异。</span>
      </div>
    </div>
    <section class="eval-history-section">
      <div class="compare-section-head">
        <div><h3>历次回归评测记录（${evalState.evalRuns.length}）</h3><small class="muted">点击任意一次评测记录，在下方展开字段级基线对比。</small></div>
      </div>
      ${evalRunsListHTML(evalState.evalRuns, evalState.activeRunId)}
    </section>
    ${evalResultsHTML(evalState.activeResult, evalState.loadingRun)}
    <section class="eval-cases-section">
      <div class="compare-section-head">
        <div><h3>已沉淀回归用例集（${evalState.totalCases || evalState.cases.length}）</h3><small class="muted">保存在本地平台数据库中，不随 .loop.zip 导出泄漏真实业务数据。</small></div>
      </div>
      ${evalCasesHTML(evalState.cases)}
      ${evalState.hasMoreCases ? `<div class="toolbar" style="margin-top:12px"><button type="button" class="btn-ghost" data-eval-load-more ${evalState.loadingMoreCases ? 'disabled' : ''}>${evalState.loadingMoreCases ? '正在加载…' : `加载更多用例（已显示 ${evalState.cases.length} / ${evalState.totalCases}）`}</button></div>` : ''}
    </section>
  `;
}

async function selectEvalRun(runId) {
  if (!runId) return;
  const serial = ++evalRunReadSerial;
  const prevRunId = evalState.activeRunId;
  evalState.activeRunId = runId;
  evalState.loadingRun = true;
  renderEvalsView();
  try {
    const meta = evalState.evalRuns.find(r => r.id === runId);
    const preBaseId = defaultBaselineForResult(meta);
    const fetchBase = preBaseId !== 'historical' && !evalState.baselineRunCache[preBaseId];
    const [{eval_run}, baseRes] = await Promise.all([
      platformCall('check_loop', {mode: 'eval_cases', operation: 'read_run', eval_run_id: runId}),
      fetchBase ? platformCall('check_loop', {mode: 'eval_cases', operation: 'read_run', eval_run_id: preBaseId}).catch(() => null) : Promise.resolve(null),
    ]);
    if (baseRes?.eval_run?.id) evalState.baselineRunCache[baseRes.eval_run.id] = baseRes.eval_run;
    if (serial !== evalRunReadSerial || (page !== 'evals' && !(page === 'editor' && activeRoute.tab === 'review')) || evalState.activeRunId !== runId) return;
    evalState.activeResult = {...eval_run, eval_run_id: eval_run.id};
    evalState.baselineRunCache[eval_run.id] = eval_run;
    evalState.loadingRun = false;
    const defBase = defaultBaselineForResult(eval_run);
    evalState.compareBaselineId = defBase;
    if (defBase === 'historical' || evalState.baselineRunCache[defBase]) {
      evalState.loadingBaseline = false;
      renderEvalsView();
    } else {
      renderEvalsView();
      await ensureEvalBaselineLoaded(defBase);
    }
  } catch (error) {
    if (serial !== evalRunReadSerial) return;
    evalState.activeRunId = prevRunId;
    evalState.loadingRun = false;
    renderEvalsView();
    toast('读取评测记录失败：' + error.message);
  }
}

async function showEvalsPage(route = activeRoute) {
  const root = $('evals-content');
  if (!root) return;
  const serial = ++evalLoadSerial;
  evalState.loadingRun = false;
  const sameScope = evalState.loopId === (route.loopId || '');
  const hasContent = typeof hasRenderedContent === 'function' ? hasRenderedContent(root) : Boolean(root?.innerHTML?.trim());
  let loadToken = 0;
  if (sameScope && hasContent && typeof beginLoading === 'function') loadToken = beginLoading(root);
  else if (sameScope && hasContent && typeof setLoadingState === 'function') setLoadingState(root, true);
  else root.innerHTML = '<p class="empty-inline">正在读取回归评测记录与用例集…</p>';
  try {
    const [listed, loopsData, runsData] = await Promise.all([
      platformCall('check_loop', {
        mode: 'eval_cases', operation: 'list',
        ...(route.loopId ? {loop_id: route.loopId} : {}),
        ...(route.tag ? {tag: route.tag} : {}),
      }),
      platformCall('list_loops', {include_archived: false}),
      platformCall('check_loop', {mode: 'eval_cases', operation: 'list_runs', ...(route.loopId ? {loop_id: route.loopId} : {})}),
    ]);
    if (serial !== evalLoadSerial || page !== 'evals') return;
    evalState.loopId = route.loopId || '';
    evalState.cases = listed.cases || [];
    evalState.totalCases = listed.total ?? evalState.cases.length;
    evalState.hasMoreCases = Boolean(listed.has_more);
    evalState.loadingMoreCases = false;
    evalState.tags = listed.tags || [];
    evalState.loops = loopsData.loops || [];
    evalState.drafts = loopsData.drafts || [];
    evalState.evalRuns = runsData.eval_runs || [];
    const keepCurrent = evalState.activeRunId && evalState.evalRuns.some(r => r.id === evalState.activeRunId);
    const nextRunId = keepCurrent ? evalState.activeRunId : (evalState.evalRuns[0]?.id || '');
    evalState.activeRunId = nextRunId;
    if (!nextRunId) {
      evalState.activeResult = null;
      evalState.loadingRun = false;
      renderEvalsView();
      return;
    }
    evalState.loadingRun = !(evalState.activeResult && evalState.activeResult.eval_run_id === nextRunId);
    renderEvalsView();
    const nextRunMeta = evalState.evalRuns.find(r => r.id === nextRunId);
    const preBaseId = defaultBaselineForResult(nextRunMeta);
    const fetchBase = preBaseId !== 'historical' && !evalState.baselineRunCache[preBaseId];
    const [{eval_run}, baseRes] = await Promise.all([
      platformCall('check_loop', {mode: 'eval_cases', operation: 'read_run', eval_run_id: nextRunId}),
      fetchBase ? platformCall('check_loop', {mode: 'eval_cases', operation: 'read_run', eval_run_id: preBaseId}).catch(() => null) : Promise.resolve(null),
    ]);
    if (baseRes?.eval_run?.id) evalState.baselineRunCache[baseRes.eval_run.id] = baseRes.eval_run;
    if (serial !== evalLoadSerial || page !== 'evals' || evalState.activeRunId !== nextRunId) return;
    evalState.activeResult = {...eval_run, eval_run_id: eval_run.id};
    evalState.baselineRunCache[eval_run.id] = eval_run;
    evalState.loadingRun = false;
    const defBase = defaultBaselineForResult(eval_run);
    evalState.compareBaselineId = defBase;
    if (defBase === 'historical' || evalState.baselineRunCache[defBase]) {
      evalState.loadingBaseline = false;
      renderEvalsView();
    } else {
      renderEvalsView();
      await ensureEvalBaselineLoaded(defBase);
    }
  } catch (error) {
    if (serial !== evalLoadSerial) return;
    evalState.loadingRun = false;
    root.innerHTML = `<p class="notice" role="alert">读取回归评测失败：${esc(error.message)}</p>`;
  } finally {
    if (loadToken) {
      if (typeof endLoading === 'function') endLoading(root, loadToken);
      else if (serial === evalLoadSerial && typeof setLoadingState === 'function') setLoadingState(root, false);
    }
  }
}

function openCaptureEvalDialog(runId, taskId, label) {
  const dlg = $('eval-capture-dialog');
  if (!dlg) return;
  $('eval-capture-run').value = runId;
  $('eval-capture-task').value = taskId;
  $('eval-capture-name').value = label ? `${run?.title || ''} · ${label}`.replace(/^ · /, '') : '';
  $('eval-capture-notes').value = '';
  $('eval-capture-tags').value = '';
  if ($('eval-capture-locked')) $('eval-capture-locked').checked = false;
  const errEl = $('eval-capture-error');
  if (errEl) { errEl.textContent = ''; errEl.hidden = true; }
  dlg.showModal();
  $('eval-capture-name').focus();
}

document.addEventListener('change', event => {
  if (event.target.id === 'eval-loop-select') {
    const loopId = event.target.value;
    evalState.activeRunId = '';
    evalState.activeResult = null;
    evalState.compareBaselineId = 'historical';
    safely(() => navigateTo({type: 'evals', ...(loopId ? {loopId} : {})}));
    return;
  }
  if (event.target.id === 'eval-baseline-select') {
    safely(() => ensureEvalBaselineLoaded(event.target.value || 'historical'));
  }
});

document.addEventListener('submit', event => {
  if (event.target.id !== 'eval-capture-form') return;
  event.preventDefault();
  const form = event.target;
  const submitBtn = form.querySelector('[type=submit]');
  const errEl = $('eval-capture-error');
  const submitCapture = async () => {
    if (errEl) { errEl.textContent = ''; errEl.hidden = true; }
    try {
      const rawTags = $('eval-capture-tags').value.split(/[,，\s]+/).map(s => s.trim()).filter(Boolean);
      const locked = Boolean($('eval-capture-locked')?.checked);
      const args = {
        mode: 'eval_cases', operation: 'capture',
        run_id: $('eval-capture-run').value,
        task_id: $('eval-capture-task').value,
        name: $('eval-capture-name').value.trim(),
        notes: $('eval-capture-notes').value.trim(),
        ...(rawTags.length ? {tags: rawTags} : {}),
        ...(locked ? {locked: true} : {}),
      };
      const res = await platformCall('check_loop', args);
      $('eval-capture-dialog').close();
      toast(`已存为回归用例「${res.case.name}」`);
    } catch (error) {
      if (errEl) {
        errEl.textContent = error.message || '保存失败';
        errEl.hidden = false;
      } else {
        toast(error.message || '保存失败');
      }
    }
  };
  if (typeof withButtonBusy === 'function') withButtonBusy(submitBtn, submitCapture);
  else submitCapture();
});

document.addEventListener('click', event => {
  const btn = event.target.closest('button');
  if (!btn) return;
  const d = btn.dataset;
  if (d.captureEvalRun && d.captureEvalTask) {
    openCaptureEvalDialog(d.captureEvalRun, d.captureEvalTask, d.captureEvalLabel || '');
    return;
  }
  if (btn.id === 'evals-refresh') {
    safely(() => typeof withButtonBusy === 'function' ? withButtonBusy(btn, () => showEvalsPage(activeRoute)) : showEvalsPage(activeRoute));
    return;
  }
  if (btn.id === 'loop-review-refresh' && editor) {
    safely(() => typeof withButtonBusy === 'function' ? withButtonBusy(btn, () => showLoopReviewPanel(editor, activeRoute)) : showLoopReviewPanel(editor, activeRoute));
    return;
  }
  if (d.evalLoadMore !== undefined) {
    if (evalState.loadingMoreCases || !evalState.hasMoreCases) return;
    evalState.loadingMoreCases = true;
    renderEvalsView();
    const serial = evalLoadSerial;
    const loopId = (page === 'editor' && editor?.loop_definition?.id) || activeRoute.loopId || '';
    const tag = activeRoute.tag || '';
    safely(async () => {
      try {
        const more = await platformCall('check_loop', {
          mode: 'eval_cases', operation: 'list',
          ...(loopId ? {loop_id: loopId} : {}),
          ...(tag ? {tag} : {}),
          offset: evalState.cases.length,
        });
        if (serial !== evalLoadSerial) return;
        const seen = new Set(evalState.cases.map(c => c.id));
        for (const item of (more.cases || [])) {
          if (!seen.has(item.id)) evalState.cases.push(item);
        }
        evalState.totalCases = more.total ?? evalState.cases.length;
        evalState.hasMoreCases = Boolean(more.has_more);
      } finally {
        if (serial === evalLoadSerial) {
          evalState.loadingMoreCases = false;
          renderEvalsView();
        }
      }
    });
    return;
  }
  if (btn.id === 'eval-copy-agent-hint') {
    const lid = (page === 'editor' && editor?.loop_definition?.id) || activeRoute.loopId;
    const loopPart = lid ? `针对 ${lid}` : '针对当前 Loop';
    safely(() => copyWithFeedback(btn, `请先用 check_loop(mode="replay") ${loopPart}的当前已发布版本跑一次离线回归建立基线 A，再用 baseline_eval_run_id=A 对最新草稿跑一遍 B（附上改动说明 notes），总结每条用例的修复/退化与净差异。`, '已复制 Agent 示例指令'));
    return;
  }
  if (d.evalSelectRun) {
    safely(() => selectEvalRun(d.evalSelectRun));
    return;
  }
  if (d.evalCopyId) {
    const text = d.evalCopyName ? `${d.evalCopyId}（${d.evalCopyName}）` : d.evalCopyId;
    safely(() => copyWithFeedback(btn, text, `已复制用例引用：${d.evalCopyId}`));
    return;
  }
  if (d.evalInspectCase) {
    safely(async () => {
      const {case: c} = await platformCall('check_loop', {mode: 'eval_cases', operation: 'read', case_id: d.evalInspectCase});
      $('detail-title').textContent = `回归用例快照 · ${c.name}`;
      $('detail-content').innerHTML = `
        <p class="small muted">用例 ID <code>${esc(c.id)}</code>${c.locked ? ' · <span class="badge">🔒 已锁定</span>' : ''} · 来源 Run <code>${esc(c.source?.run_id || '—')}</code> · Task <code>${esc(c.source?.task_id || '—')}</code> · 节点 <code>${esc(c.node_label || c.node_id)}</code></p>
        ${c.notes ? `<p>${esc(c.notes)}</p>` : ''}
        ${(c.assertions || []).length ? evalJSONBlock(`已配置断言 (${c.assertions.length})`, c.assertions) : ''}
        ${evalJSONBlock('历史参考 (baseline)', c.baseline)}
        ${c.snapshot?.files ? evalJSONBlock('本地小文件快照 (snapshot.files)', {source: c.snapshot.files.source, summary: c.snapshot.files.summary, roots: (c.snapshot.files.roots || []).map(r => ({role: r.role, path: r.path, files: Object.keys(r.files || {}).length})), standalone_files: (c.snapshot.files.files || []).map(f => f.path)}) : ''}
        ${evalJSONBlock('冻结上下文摘要 (timeline & task inputs)', {timeline: c.snapshot?.timeline, resolved_inputs: c.snapshot?.task?.resolved_inputs, state_count: (c.snapshot?.work_state || []).length, result_count: (c.snapshot?.work_results || []).length, entry_count: (c.snapshot?.entries || []).length})}
      `;
      if (!$('detail-dialog').open) $('detail-dialog').showModal();
    });
  }
});
