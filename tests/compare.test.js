'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');

function createContext(extra = {}) {
  const fields = new Map();
  const field = id => {
    if (!fields.has(id)) fields.set(id, {innerHTML: '', textContent: '', value: ''});
    return fields.get(id);
  };
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const ctx = vm.createContext({
    document: {addEventListener() {}},
    $: field,
    Intl,
    page: 'compare',
    activeRoute: {type: 'compare', tag: '基线对比'},
    workEntryLabels: {decision: '决定', progress: '进展', note: '记录'},
    esc,
    runDate: v => String(v),
    routeHash: r => '#' + r.type + (r.id ? '/' + r.id : '') + (r.tag ? '?tag=' + encodeURIComponent(r.tag) : ''),
    navLink: (r, label) => `<a href="#${r.type}/${r.id || ''}">${esc(label)}</a>`,
    badge: s => `<span class="badge">${s}</span>`,
    chartPoint: (x, y, r, label, pos, val) => `<circle cx="${x}" cy="${y}" r="${r}" data-chart-point data-chart-label="${label}" data-chart-position="${pos}" data-chart-value="${val}"/>`,
    chartTooltip: () => '<output class="chart-tooltip" hidden></output>',
    ...extra,
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/compare.js', 'utf8'), ctx);
  return {ctx, field};
}

test('lower-is-better auto-detection distinguishes error/loss metrics from higher-is-better scores', () => {
  const {ctx} = createContext();
  assert.equal(vm.runInContext("isLowerBetter('loss')", ctx), true);
  assert.equal(vm.runInContext("isLowerBetter('val.fpr')", ctx), true);
  assert.equal(vm.runInContext("isLowerBetter('p99_latency_ms')", ctx), true);
  assert.equal(vm.runInContext("isLowerBetter('f1')", ctx), false);
  assert.equal(vm.runInContext("isLowerBetter('precision')", ctx), false);
  assert.equal(vm.runInContext("isLowerBetter('recall')", ctx), false);
});

test('leaderboard sorts by metric, highlights SOTA, and displays latest when regressed', () => {
  const {ctx} = createContext();
  const data = {
    scope: {tag: '基线对比'},
    metric_keys: ['f1', 'fpr'],
    timelines: [
      {
        timeline_id: 't1', title: '<Plan A>', loop_name: '自动研究', tags: ['基线对比'],
        active_run: {id: 'r1', status: 'completed', created_by: 'alice'},
        metrics: {
          f1: {count: 2, latest: 0.79, max: {value: 0.81, x: 1, label: 'round-1'}, min: {value: 0.79, x: 2, label: 'round-2'}, points: [[1, 0.81, 'round-1'], [2, 0.79, 'round-2']]},
          fpr: {count: 2, latest: 0.05, max: {value: 0.05, x: 2}, min: {value: 0.04, x: 1}, points: [[1, 0.04], [2, 0.05]]},
        },
        decisions: [{kind: 'decision', text: '第 2 轮过拟合'}],
        highlights: [{type: 'judgment', text: '结论 A'}],
        artifacts: [{label: 'ckpt', ref: 's3://m/a'}],
      },
      {
        timeline_id: 't2', title: 'Plan B', loop_name: '自动研究', tags: ['基线对比'],
        active_run: {id: 'r2', status: 'running', created_by: 'bob'},
        metrics: {
          f1: {count: 2, latest: 0.91, max: {value: 0.91, x: 2, label: 'distill-2'}, min: {value: 0.86, x: 1, label: 'distill-1'}, points: [[1, 0.86, 'distill-1'], [2, 0.91, 'distill-2']]},
          fpr: {count: 2, latest: 0.02, max: {value: 0.03, x: 1}, min: {value: 0.02, x: 2}, points: [[1, 0.03], [2, 0.02]]},
        },
        decisions: [], highlights: [], artifacts: [],
      },
    ],
  };
  ctx.data = data;
  vm.runInContext("compareSortMetric = 'f1'", ctx);
  const ordered = vm.runInContext('sortedCompareTimelines(data)', ctx);
  assert.equal(ordered[0].timeline_id, 't2');
  assert.equal(ordered[1].timeline_id, 't1');

  ctx.ordered = ordered;
  const hero = vm.runInContext('compareHeroHTML(data, ordered)', ctx);
  assert.match(hero, /data-compare-focus="f1"/);
  assert.match(hero, /0\.91/);
  assert.match(hero, /\+0\.1/);
  assert.match(hero, /-0\.02/);
  assert.match(hero, /Plan B/);

  const table = vm.runInContext('compareLeaderboardHTML(data, ordered)', ctx);
  assert.match(table, /0\.91<span class="sota-pill">最优<\/span>/);
  assert.match(table, /0\.02<span class="sota-pill">最优<\/span>/);
  assert.match(table, /最新 0\.79/);
  assert.match(table, /&lt;Plan A&gt;/);
  assert.doesNotMatch(table, /<Plan A>/);

  const svg = vm.runInContext("compareOverlaySVG(ordered, 'f1')", ctx);
  assert.match(svg, /data-interactive-chart/);
  assert.match(svg, /data-chart-series="0"/);
  assert.match(svg, /data-chart-series="1"/);
  assert.match(svg, /第 2 步 · distill-2/);

  const cards = vm.runInContext('compareCardsHTML(ordered)', ctx);
  assert.match(cards, /第 2 轮过拟合/);
  assert.match(cards, /s3:\/\/m\/a/);
});
