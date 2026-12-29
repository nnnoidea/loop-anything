'use strict';
// Cross-Timeline comparison view: leaderboard, multi-task overlay curve, and side-by-side conclusions.
const COMPARE_COLORS = ['var(--chart-1)', 'var(--chart-2)', 'var(--chart-3)', 'var(--chart-4)', 'var(--chart-5)', 'var(--chart-6)', 'var(--chart-7)', 'var(--chart-8)'];
let compareData = null, compareSerial = 0, compareSortMetric = '', compareChartMetric = '', compareShowAllMetrics = false, compareLastRead = 0, compareSignature = '';
const compareLowerBetter = new Map();
let comparePickerItems = [];
let comparePickerSelected = new Set();

function isLowerBetter(metricKey) {
  if (compareLowerBetter.has(metricKey)) return compareLowerBetter.get(metricKey);
  return /(^|[._\-\s])(loss|err|error|fpr|fnr|false|latency|cost|time|ms|sec|duration|ppl|perplexity)($|[._\-\s])/i.test(metricKey);
}

function formatMetricNumber(value) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
  return new Intl.NumberFormat('zh-CN', {maximumSignificantDigits: 5}).format(value);
}

function bestMetricPoint(metric, lowerBetter) {
  if (!metric) return null;
  return lowerBetter ? metric.min : metric.max;
}

function sortedCompareTimelines(data) {
  const list = [...(data.timelines || [])];
  const key = compareSortMetric && data.metric_keys.includes(compareSortMetric) ? compareSortMetric : '';
  if (!key) return list;
  const lower = isLowerBetter(key);
  return list.sort((a, b) => {
    const av = bestMetricPoint(a.metrics?.[key], lower)?.value;
    const bv = bestMetricPoint(b.metrics?.[key], lower)?.value;
    if (av == null && bv == null) return 0;
    if (av == null) return 1;
    if (bv == null) return -1;
    return lower ? av - bv : bv - av;
  });
}

function compareMetricWinners(timelines, metricKeys) {
  const winners = new Map();
  for (const key of metricKeys) {
    const lower = isLowerBetter(key);
    let best = null;
    for (const item of timelines) {
      const val = bestMetricPoint(item.metrics?.[key], lower)?.value;
      if (val == null) continue;
      if (best === null || (lower ? val < best : val > best)) best = val;
    }
    if (best !== null) winners.set(key, best);
  }
  return winners;
}

function compareHeroHTML(data, ordered) {
  const keys = (data.metric_keys || []).slice(0, 4);
  if (!ordered.length || !keys.length) return '';
  const activeKey = compareSortMetric || compareChartMetric || keys[0];
  const cards = keys.map(key => {
    const lower = isLowerBetter(key);
    let bestItem = null, bestPt = null, bestColor = COMPARE_COLORS[0], worstVal = null;
    ordered.forEach((item, idx) => {
      const pt = bestMetricPoint(item.metrics?.[key], lower);
      if (!pt || pt.value == null) return;
      if (bestPt === null || (lower ? pt.value < bestPt.value : pt.value > bestPt.value)) {
        bestPt = pt; bestItem = item; bestColor = COMPARE_COLORS[idx % COMPARE_COLORS.length];
      }
      if (worstVal === null || (lower ? pt.value > worstVal : pt.value < worstVal)) {
        worstVal = pt.value;
      }
    });
    if (!bestPt || !bestItem) return '';
    let deltaHTML = '';
    if (ordered.length > 1 && worstVal !== null && worstVal !== bestPt.value) {
      const diff = bestPt.value - worstVal;
      const sign = diff > 0 ? '+' : '';
      deltaHTML = `<span class="compare-hero-delta">${esc(sign + formatMetricNumber(diff))} <small>较最差</small></span>`;
    }
    const stepText = bestPt.label || `#${bestPt.x}`;
    const isSelected = key === activeKey;
    return `<button type="button" class="compare-hero-card ${isSelected ? 'active' : ''}" data-compare-focus="${esc(key)}">
      <div class="compare-hero-top"><span class="compare-hero-key">${esc(key)}</span><span class="compare-hero-dir">${lower ? '↓ 低优' : '↑ 高优'}</span></div>
      <div class="compare-hero-val"><strong>${esc(formatMetricNumber(bestPt.value))}</strong>${deltaHTML}</div>
      <div class="compare-hero-winner"><i style="background:${bestColor}"></i><span>${esc(bestItem.title)}</span><small>${esc(stepText)}</small></div>
    </button>`;
  }).filter(Boolean).join('');
  return cards ? `<section class="compare-hero-grid" aria-label="核心指标最优摘要">${cards}</section>` : '';
}

function compareLeaderboardHTML(data, ordered) {
  if (!ordered.length) {
    return '<div class="work-empty"><span aria-hidden="true">⇄</span><h3>还没有可对比的任务</h3><p>点击上方“选择任务”勾选 2 条及以上 Timeline，或先给相关任务打上相同标签后按标签对比。</p></div>';
  }
  const allKeys = data.metric_keys || [];
  const visibleKeys = compareShowAllMetrics ? allKeys : allKeys.slice(0, 6);
  const winners = compareMetricWinners(ordered, visibleKeys);
  const customMode = Boolean(activeRoute.timelines?.length);

  if (!allKeys.length) {
    return `<section class="compare-section">
      <div class="compare-section-head"><h3>任务概览</h3><span class="small muted">当前选中任务尚未记录数值指标，下方已并排展示目标、约束与关键结论。</span></div>
      <div class="compare-scroll-hint" aria-hidden="true">左右滑动查看更多 →</div>
      <div class="compare-table-wrap"><table class="compare-table">
        <thead><tr><th>任务</th><th>Loop</th><th>状态</th><th>最新进展</th></tr></thead>
        <tbody>${ordered.map((item, idx) => {
          const color = COMPARE_COLORS[idx % COMPARE_COLORS.length];
          const status = item.active_run?.status;
          return `<tr>
            <td class="compare-task-cell"><div class="compare-task-inner"><span class="compare-color-dot" style="background:${color}"></span><div class="compare-task-text">
              ${navLink({type: 'timeline', id: item.timeline_id}, item.title)}
              <small>${esc([item.active_run?.created_by, item.tags?.join(' · ')].filter(Boolean).join(' · ') || item.timeline_id)}</small>
            </div>${customMode ? `<button type="button" class="compare-remove" data-compare-remove="${esc(item.timeline_id)}" title="移出对比">×</button>` : ''}</div></td>
            <td>${esc(item.loop_name)}</td>
            <td>${status ? badge(status) : '<span class="muted">无 Run</span>'}</td>
            <td class="compare-progress-cell">${esc(item.latest_progress?.text || '尚无进展记录')}</td>
          </tr>`;
        }).join('')}</tbody>
      </table></div></section>`;
  }

  return `<section class="compare-section">
    <div class="compare-section-head">
      <div><h3>指标成绩单</h3><small class="muted">默认展示历史最优值；点击指标名排序，点击方向切换高优 / 低优。</small></div>
      ${allKeys.length > 6 ? `<button type="button" data-compare-toggle-metrics>${compareShowAllMetrics ? '收起多余指标' : `展开全部 ${allKeys.length} 个指标`}</button>` : ''}
    </div>
    <div class="compare-scroll-hint" aria-hidden="true">左右滑动查看更多指标 →</div>
    <div class="compare-table-wrap"><table class="compare-table">
      <thead><tr>
        <th class="compare-rank-col">#</th>
        <th>任务</th>
        <th>状态</th>
        <th>轮次</th>
        ${visibleKeys.map(key => {
          const lower = isLowerBetter(key), active = compareSortMetric === key;
          return `<th class="compare-metric-th ${active ? 'sorted' : ''}">
            <button type="button" class="compare-sort-btn" data-compare-sort="${esc(key)}" title="按此指标排序">${esc(key)}${active ? ' ★' : ''}</button>
            <button type="button" class="compare-dir-btn" data-compare-dir="${esc(key)}" title="切换最优方向">${lower ? '↓ 低优' : '↑ 高优'}</button>
          </th>`;
        }).join('')}
      </tr></thead>
      <tbody>${ordered.map((item, idx) => {
        const color = COMPARE_COLORS[idx % COMPARE_COLORS.length];
        const status = item.active_run?.status;
        const maxPoints = Math.max(0, ...Object.values(item.metrics || {}).map(m => m.count || 0));
        return `<tr>
          <td class="compare-rank-col">${idx + 1}</td>
          <td class="compare-task-cell"><div class="compare-task-inner"><span class="compare-color-dot" style="background:${color}"></span><div class="compare-task-text">
            ${navLink({type: 'timeline', id: item.timeline_id}, item.title)}
            <small>${esc([item.loop_name, item.active_run?.created_by].filter(Boolean).join(' · '))}</small>
          </div>${customMode ? `<button type="button" class="compare-remove" data-compare-remove="${esc(item.timeline_id)}" title="移出对比">×</button>` : ''}</div></td>
          <td>${status ? badge(status) : '<span class="muted">无 Run</span>'}</td>
          <td class="compare-num">${maxPoints || item.run_count || 0}</td>
          ${visibleKeys.map(key => {
            const m = item.metrics?.[key];
            if (!m) return '<td class="compare-metric-cell muted">—</td>';
            const lower = isLowerBetter(key), best = bestMetricPoint(m, lower);
            const isBest = ordered.length > 1 && winners.get(key) === best.value;
            const latestDiffers = m.latest !== best.value;
            const sub = [
              best.label ? best.label : `#${best.x}`,
              latestDiffers ? `最新 ${formatMetricNumber(m.latest)}` : ''
            ].filter(Boolean).join(' · ');
            return `<td class="compare-metric-cell ${isBest ? 'is-best' : ''}">
              <strong>${esc(formatMetricNumber(best.value))}${isBest ? '<span class="best-pill">最优</span>' : ''}</strong>
              ${sub ? `<small>${esc(sub)}</small>` : ''}
            </td>`;
          }).join('')}
        </tr>`;
      }).join('')}</tbody>
    </table></div>
  </section>`;
}

function compareOverlaySVG(ordered, metricKey) {
  const lines = ordered.map((item, idx) => {
    const m = item.metrics?.[metricKey];
    if (!m?.points?.length) return null;
    return {
      title: item.title,
      color: COMPARE_COLORS[idx % COMPARE_COLORS.length],
      metric: m,
      points: m.points.filter(pt => Array.isArray(pt) && pt.length >= 2 && Number.isFinite(pt[0]) && Number.isFinite(pt[1])),
    };
  }).filter(l => l && l.points.length);
  if (!lines.length) return '<p class="muted small">所选指标暂无趋势数据点。</p>';

  let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity;
  for (const line of lines) for (const [px, py] of line.points) {
    x0 = Math.min(x0, px); x1 = Math.max(x1, px); y0 = Math.min(y0, py); y1 = Math.max(y1, py);
  }
  const padY = y1 === y0 ? Math.abs(y0 || 1) * 0.1 : (y1 - y0) * 0.08;
  const loY = y0 - padY, hiY = y1 + padY;
  const x = v => 54 + (x1 === x0 ? 0.5 : (v - x0) / (x1 - x0)) * 560;
  const y = v => 168 - (hiY === loY ? 0.5 : (v - loY) / (hiY - loY)) * 144;
  const num = n => esc(formatMetricNumber(n));

  const marks = lines.map((line, i) => {
    const coords = line.points.map(([px, py]) => [x(px), y(py)]);
    const poly = coords.map(([cx, cy]) => `${cx.toFixed(1)},${cy.toFixed(1)}`).join(' ');
    const areaPath = i === 0 && coords.length > 1
      ? `<path class="chart-area" d="M${coords[0][0].toFixed(1)},168 L${coords.map(([cx, cy]) => `${cx.toFixed(1)},${cy.toFixed(1)}`).join(' L')} L${coords[coords.length - 1][0].toFixed(1)},168 Z" fill="url(#compare-area-grad)"/>`
      : '';
    const dots = line.points.map(([px, py, label]) => {
      const pos = label ? `第 ${px} 步 · ${label}` : `第 ${px} 步`;
      return chartPoint(x(px).toFixed(1), y(py).toFixed(1), 4, line.title, pos, formatMetricNumber(py));
    }).join('');
    return `<g fill="${line.color}" data-chart-series="${i}">
      ${areaPath}
      ${line.points.length > 1 ? `<polyline fill="none" stroke="${line.color}" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" points="${poly}"/>` : ''}
      ${dots}</g>`;
  }).join('');

  const lower = isLowerBetter(metricKey);
  const legend = lines.map((line, i) => {
    const best = bestMetricPoint(line.metric, lower);
    return `<span class="compare-legend-item" data-chart-legend="${i}"><i style="background:${line.color}"></i>${esc(line.title)} <small>最优 ${esc(formatMetricNumber(best?.value))}</small></span>`;
  }).join('');

  const leadColor = lines[0]?.color || 'var(--chart-1)';
  return `<figure class="compare-chart interactive-chart">
    <svg viewBox="0 0 640 198" data-interactive-chart tabindex="0" role="group" aria-label="${esc(metricKey)} 多任务迭代趋势，使用方向键查看数据点">
      <defs><linearGradient id="compare-area-grad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="${leadColor}" stop-opacity="0.14"/><stop offset="100%" stop-color="${leadColor}" stop-opacity="0"/></linearGradient></defs>
      <line x1="54" y1="24" x2="614" y2="24" stroke="var(--chart-grid)"/>
      <line x1="54" y1="96" x2="614" y2="96" stroke="var(--chart-grid)"/>
      <line x1="54" y1="168" x2="614" y2="168" stroke="var(--chart-axis)"/>
      <g fill="currentColor" font-size="10">
        <text x="46" y="28" text-anchor="end">${num(y1)}</text>
        <text x="46" y="100" text-anchor="end">${num((y0 + y1) / 2)}</text>
        <text x="46" y="171" text-anchor="end">${num(y0)}</text>
        <text x="54" y="187">${num(x0)}</text>
        <text x="614" y="187" text-anchor="end">${num(x1)}</text>
      </g>
      ${marks}
    </svg>${chartTooltip()}<figcaption class="compare-legend">${legend}</figcaption></figure>`;
}

function compareOverlaySectionHTML(data, ordered) {
  const keys = data.metric_keys || [];
  if (!keys.length || !ordered.length) return '';
  if (!compareChartMetric || !keys.includes(compareChartMetric)) compareChartMetric = keys[0];
  const pills = keys.slice(0, 6).map(k =>
    `<button type="button" class="${k === compareChartMetric ? 'active' : ''}" data-compare-metric="${esc(k)}">${esc(k)}</button>`
  ).join('');
  const extraSelect = keys.length > 6
    ? `<select id="compare-metric-select" aria-label="选择指标">${keys.map(k => `<option value="${esc(k)}" ${k === compareChartMetric ? 'selected' : ''}>${esc(k)}</option>`).join('')}</select>`
    : '';
  return `<section class="compare-section">
    <div class="compare-section-head">
      <div><h3>迭代趋势叠加</h3><small class="muted">同图对比不同方法随轮次的变化走势，悬停或用方向键查看具体数据点。</small></div>
      <div class="compare-metric-pills">${pills}${extraSelect}</div>
    </div>
    ${compareOverlaySVG(ordered, compareChartMetric)}
  </section>`;
}

function compareCardsHTML(ordered) {
  if (!ordered.length) return '';
  return `<section class="compare-section">
    <div class="compare-section-head"><div><h3>目标、约束与结论并排对照</h3><small class="muted">核对各方预算/条件是否一致，快速对比关键判断与阶段成果。</small></div></div>
    <div class="compare-cards">${ordered.map((item, idx) => {
      const color = COMPARE_COLORS[idx % COMPARE_COLORS.length];
      const run = item.active_run;
      const tags = (item.tags || []).map(tag => `<a class="tag-chip" href="${esc(routeHash({type: 'compare', tag}))}" data-route-link>#${esc(tag)}</a>`).join('');
      const decisions = (item.decisions || []).length
        ? `<ul class="compare-notes">${item.decisions.map(d => `<li><span class="note-kind">${esc(workEntryLabels[d.kind] || d.kind)}</span><p>${esc(d.text)}</p>${d.at ? `<time>${esc(runDate(d.at))}</time>` : ''}</li>`).join('')}</ul>`
        : '<p class="small muted">尚无记录的判断或结论。</p>';
      const highlights = (item.highlights || []).length
        ? `<details class="compare-subfold" data-preserve-key="${esc(item.timeline_id)}:highlights" ${item.decisions?.length ? '' : 'open'}><summary>核心状态摘要（${item.highlights.length}）</summary><ul class="compare-state-list">${item.highlights.map(h => `<li><span class="state-type-pill">${esc(h.type)}</span><span>${esc(h.text)}</span>${h.run_id && h.task_id ? navLink({type: 'run', id: h.run_id, task: h.task_id}, '节点 ↗') : ''}</li>`).join('')}</ul></details>`
        : '';
      const artifacts = (item.artifacts || []).length
        ? `<details class="compare-subfold" data-preserve-key="${esc(item.timeline_id)}:artifacts"><summary>产出与引用（${item.artifacts.length}）</summary><ul class="compare-artifact-list">${item.artifacts.map(a => {
            const isUrl = /^https?:\/\//i.test(a.ref);
            return `<li><strong>${esc(a.label)}</strong>${isUrl ? `<a href="${esc(a.ref)}" target="_blank" rel="noopener noreferrer">${esc(a.ref)} ↗</a>` : `<code>${esc(a.ref)}</code>`}${a.run_id && a.task_id ? ' ' + navLink({type: 'run', id: a.run_id, task: a.task_id}, '来源节点 ↗') : ''}</li>`;
          }).join('')}</ul></details>`
        : '';
      return `<article class="compare-card" style="--compare-accent:${color}">
        <header class="compare-card-head">
          <div><h4>${navLink({type: 'timeline', id: item.timeline_id}, item.title)}</h4>
            <small>${esc([item.loop_name, run?.created_by].filter(Boolean).join(' · '))}</small></div>
          ${run ? `<a class="compare-run-pill" href="${esc(routeHash({type: 'run', id: run.id}))}" data-route-link>${badge(run.status)}</a>` : ''}
        </header>
        ${tags ? `<div class="tag-list">${tags}</div>` : ''}
        <div class="compare-block"><h5>目标</h5><p>${esc(item.objective || '尚未填写目标')}</p></div>
        ${item.constraints ? `<div class="compare-block"><h5>约束</h5><p>${esc(item.constraints)}</p></div>` : ''}
        <div class="compare-block"><h5>关键判断与进展</h5>${decisions}</div>
        ${highlights}${artifacts}
      </article>`;
    }).join('')}</div>
  </section>`;
}

function renderCompareView({background = false} = {}) {
  if (!compareData) return false;
  const data = compareData;
  const ordered = sortedCompareTimelines(data);
  const scope = data.scope || {};
  $('compare-title').textContent = scope.tag ? `专题对比 · #${scope.tag}` : scope.loop_id ? `方法对比 · ${ordered[0]?.loop_name || scope.loop_id}` : '横向对比';
  $('compare-subtitle').textContent = ordered.length
    ? `当前共对比 ${ordered.length} 条任务${data.metric_keys.length ? ` · 已自动提取 ${data.metric_keys.length} 项数值指标` : ''}`
    : '按标签一键对比同专题任务，或手动勾选多条任务并排对照指标与结论。';

  const tagPills = [
    `<a class="tag-chip ${!scope.tag && !scope.loop_id && !activeRoute.timelines?.length ? 'active' : ''}" href="#work/compare" data-route-link>最近任务</a>`,
    ...(data.tags || []).map(t => `<a class="tag-chip ${scope.tag === t.tag ? 'active' : ''}" href="${esc(routeHash({type: 'compare', tag: t.tag}))}" data-route-link>#${esc(t.tag)} <span>${t.count}</span></a>`)
  ].join('');
  const loopOptions = '<option value="">按 Loop 筛选…</option>' + (typeof catalog !== 'undefined' ? catalog : []).reduce((acc, item) => {
    const id = item.loop_definition?.id;
    if (id && !acc.some(x => x.id === id)) acc.push({id, name: item.loop_definition.name || id});
    return acc;
  }, []).map(l => `<option value="${esc(l.id)}" ${scope.loop_id === l.id ? 'selected' : ''}>${esc(l.name)}</option>`).join('');

  const scopeHtml = `<div class="compare-tag-bar">${tagPills}</div>
    <label class="compare-loop-filter"><span class="sr-only">按 Loop 对比</span><select id="compare-loop-select">${loopOptions}</select></label>`;
  const scopeEl = $('compare-scope-bar');
  if (typeof patchPreservingState === 'function') patchPreservingState(scopeEl, scopeHtml, {preserveSelection: background});
  else if (scopeEl) { scopeEl.innerHTML = scopeHtml; scopeEl.lastMarkup = scopeHtml; }

  const configDiffHTML = (() => {
    const diffs = data.config_diffs || [];
    if (!diffs.length || ordered.length < 2) return '';
    const idxMap = new Map(data.timelines.map((t, i) => [t.timeline_id, i]));
    return `<section class="compare-section compare-config-diff">
      <div class="compare-section-head"><div><h3>差异配置高亮</h3><small class="muted">自动标出本次对比中不同的 Loop 版本、输入参数、执行端或外部上报来源，建立改动与指标变化的因果联系。</small></div></div>
      <div class="compare-table-wrap"><table class="compare-table config-diff-table">
        <thead><tr><th>差异项</th>${ordered.map((t, i) => `<th><span class="compare-color-dot" style="background:${COMPARE_COLORS[i % COMPARE_COLORS.length]}"></span> ${esc(t.title)}</th>`).join('')}</tr></thead>
        <tbody>${diffs.map(d => `<tr><th scope="row"><code>${esc(d.key)}</code></th>${ordered.map(t => {
          const origIdx = idxMap.get(t.timeline_id);
          const val = origIdx != null ? d.values[origIdx] : '—';
          return `<td class="config-diff-val">${esc(val)}</td>`;
        }).join('')}</tr>`).join('')}</tbody>
      </table></div>
    </section>`;
  })();

  const contentHtml = compareHeroHTML(data, ordered) + compareLeaderboardHTML(data, ordered) + configDiffHTML + compareOverlaySectionHTML(data, ordered) + compareCardsHTML(ordered);
  const contentEl = $('compare-content');
  if (typeof patchPreservingState === 'function') {
    patchPreservingState(contentEl, contentHtml, {preserveSelection: background, scrollSelector: '.compare-table-wrap', force: !background});
  } else if (contentEl) {
    contentEl.innerHTML = contentHtml;
    contentEl.lastMarkup = contentHtml;
  }
  return Boolean((!scopeEl || scopeEl.lastMarkup === scopeHtml) && (!contentEl || contentEl.lastMarkup === contentHtml));
}

async function showComparePage(route, background = false) {
  if (background && Date.now() - compareLastRead < 10000) return;
  compareLastRead = Date.now();
  const serial = ++compareSerial;
  const args = {};
  if (route.timelines?.length) args.timeline_ids = route.timelines;
  else {
    if (route.tag) args.tag = route.tag;
    if (route.loopId) args.loop_id = route.loopId;
    args.limit = 8;
  }
  const root = $('compare-content');
  let loadToken = 0;
  if (!background) {
    compareSignature = '';
    const hasContent = typeof hasRenderedContent === 'function' ? hasRenderedContent(root) : Boolean(root?.innerHTML?.trim());
    if (hasContent && typeof beginLoading === 'function') loadToken = beginLoading(root);
    else if (hasContent && typeof setLoadingState === 'function') setLoadingState(root, true);
    else if (root) { root.innerHTML = '<p class="empty-inline">正在汇总任务指标与结论…</p>'; root.lastMarkup = ''; }
  }
  try {
    const needCat = typeof ensureCatalogSummary === 'function' && (!Array.isArray(catalog) || !catalog.length);
    const [data] = await Promise.all([
      platformCall('compare_timelines', args),
      needCat ? ensureCatalogSummary().catch(() => null) : null,
    ]);
    if (serial !== compareSerial || page !== 'compare') return;
    const sig = JSON.stringify(data);
    if (background && sig === compareSignature) return;
    compareData = data;
    if (compareSortMetric && !data.metric_keys.includes(compareSortMetric)) compareSortMetric = '';
    if (!compareSortMetric && data.metric_keys.length) compareSortMetric = data.metric_keys[0];
    const synced = renderCompareView({background});
    if (synced) compareSignature = sig;
  } catch (error) {
    if (serial === compareSerial && page === 'compare' && !background) {
      root.innerHTML = `<p class="notice">加载对比数据失败 · ${esc(error.message)}</p>`;
      root.lastMarkup = '';
    }
  } finally {
    if (loadToken) {
      if (typeof endLoading === 'function') endLoading(root, loadToken);
      else if (serial === compareSerial && typeof setLoadingState === 'function') setLoadingState(root, false);
    }
  }
}

async function openComparePicker() {
  const dialog = $('compare-picker-dialog');
  $('compare-picker-list').innerHTML = '<p class="small muted">正在加载最近任务…</p>';
  $('compare-picker-search').value = '';
  comparePickerSelected = new Set(activeRoute.timelines?.length ? activeRoute.timelines : (compareData?.timelines || []).map(t => t.timeline_id));
  dialog.showModal();
  const data = await platformCall('list_timelines', {limit: 50});
  comparePickerItems = data.timelines || [];
  renderComparePicker();
}

function renderComparePicker() {
  const query = ($('compare-picker-search')?.value || '').trim().toLowerCase();
  const filtered = comparePickerItems.filter(t => !query || [t.title, t.objective, t.loop_name, ...(t.tags || [])].join(' ').toLowerCase().includes(query));
  $('compare-picker-list').innerHTML = filtered.length ? filtered.map(t => `
    <label class="compare-picker-row">
      <input type="checkbox" name="pick" value="${esc(t.id)}" ${comparePickerSelected.has(t.id) ? 'checked' : ''}>
      <div><strong>${esc(t.title || t.objective || t.id)}</strong>
      <small>${esc([t.loop_name || '临时工作', ...(t.tags || []).map(tag => '#' + tag)].join(' · '))}</small></div>
    </label>`).join('') : '<p class="small muted">没有匹配的任务。</p>';
}

document.addEventListener('input', event => {
  if (event.target.id === 'compare-picker-search') renderComparePicker();
});

document.addEventListener('change', event => {
  if (event.target.matches('#compare-picker-form input[name=pick]')) {
    if (event.target.checked) comparePickerSelected.add(event.target.value);
    else comparePickerSelected.delete(event.target.value);
  }
  if (event.target.id === 'compare-loop-select') {
    const loopId = event.target.value;
    safely(() => navigateTo(loopId ? {type: 'compare', loopId} : {type: 'compare'}));
  }
  if (event.target.id === 'compare-metric-select') {
    compareChartMetric = event.target.value;
    renderCompareView();
  }
});

document.addEventListener('submit', event => {
  if (event.target.id !== 'compare-picker-form') return;
  event.preventDefault();
  const ids = [...comparePickerSelected].slice(0, 12);
  if (!ids.length) { toast('请至少选择 1 条任务'); return; }
  $('compare-picker-dialog').close();
  safely(() => navigateTo({type: 'compare', timelines: ids}));
});

document.addEventListener('click', event => {
  const btn = event.target.closest('button');
  if (!btn) return;
  const d = btn.dataset;
  if (btn.id === 'compare-pick-btn') { safely(openComparePicker); return; }
  if (btn.id === 'compare-refresh') {
    safely(() => typeof withButtonBusy === 'function' ? withButtonBusy(btn, () => showComparePage(activeRoute, false)) : showComparePage(activeRoute, false));
    return;
  }
  if (btn.id === 'compare-copy-link') {
    safely(() => copyWithFeedback(btn, location.href, '对比链接已复制，可直接分享给队友'));
    return;
  }
  if (d.compareFocus) { compareSortMetric = d.compareFocus; compareChartMetric = d.compareFocus; renderCompareView(); return; }
  if (d.compareSort) { compareSortMetric = d.compareSort; renderCompareView(); return; }
  if (d.compareDir) { compareLowerBetter.set(d.compareDir, !isLowerBetter(d.compareDir)); renderCompareView(); return; }
  if (d.compareMetric) { compareChartMetric = d.compareMetric; renderCompareView(); return; }
  if (d.compareToggleMetrics !== undefined) { compareShowAllMetrics = !compareShowAllMetrics; renderCompareView(); return; }
  if (d.compareRemove) {
    const next = (activeRoute.timelines || []).filter(id => id !== d.compareRemove);
    safely(() => navigateTo(next.length ? {type: 'compare', timelines: next} : {type: 'compare'}));
  }
});
