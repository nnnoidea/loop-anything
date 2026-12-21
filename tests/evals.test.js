'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');

function createContext() {
  const fields = new Map();
  const field = id => {
    if (!fields.has(id)) fields.set(id, {innerHTML: '', textContent: '', value: '', options: []});
    return fields.get(id);
  };
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const ctx = vm.createContext({
    document: {addEventListener() {}},
    $: field,
    page: 'evals',
    activeRoute: {type: 'evals'},
    esc,
    runDate: v => String(v),
    routeHash: r => '#' + r.type + (r.loopId ? '?loop=' + encodeURIComponent(r.loopId) : ''),
    toast() {},
    dismissToast() {},
    safely: fn => fn(),
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/evals.js', 'utf8'), ctx);
  return {ctx, field};
}

test('computeDecisionDiffs detects added, removed, and changed fields across outputs, state, and planned tasks', () => {
  const {ctx} = createContext();
  ctx.base = {
    outputs: {report: {decision: 'continue', old_key: 1, same: true}},
    state_updates: [{type: 'judgment', id: 'j1', value: {effect: 'continue'}}],
    planned_tasks: [{node: 'train', ref: 'r1'}],
  };
  ctx.cand = {
    outputs: {report: {decision: 'resolve', rollback_to: 'r3', same: true}},
    state_updates: [{type: 'judgment', id: 'j1', value: {effect: 'resolve'}}],
    planned_tasks: [{node: 'verify', ref: 'v1'}],
  };
  const diffs = vm.runInContext('computeDecisionDiffs(base, cand)', ctx);
  const byPath = Object.fromEntries(diffs.map(d => [`${d.path}:${d.kind}`, d]));
  assert.equal(byPath['outputs.report.decision:changed'].before, 'continue');
  assert.equal(byPath['outputs.report.decision:changed'].after, 'resolve');
  assert.equal(byPath['outputs.report.rollback_to:added'].after, 'r3');
  assert.equal(byPath['outputs.report.old_key:removed'].before, 1);
  assert.equal(byPath['state.judgment.j1.effect:changed'].after, 'resolve');
  assert.equal(byPath['planned_tasks:added'].after, 'verify · v1');
  assert.equal(byPath['planned_tasks:removed'].before, 'train · r1');
  assert.equal(diffs.some(d => d.path === 'outputs.report.same'), false);
});

test('evalRunsListHTML renders selectable history rows with notes and empty Agent hint without run triggers', () => {
  const {ctx} = createContext();
  ctx.runs = [{
    id: 'evalrun-2', loop_id: 'iter-opt', created_at: '2026-12-08',
    notes: '收紧 <FPR> 红线并增加早停规则',
    target: {kind: 'draft', name: '迭代寻优', version: '1.2', revision: 2},
    summary: {total: 2, passed: 2, failed: 0, changed: 1},
  }];
  const html = vm.runInContext('evalRunsListHTML(runs, "evalrun-2")', ctx);
  assert.match(html, /is-active/);
  assert.match(html, /收紧 &lt;FPR&gt; 红线并增加早停规则/);
  assert.match(html, /2\/2 通过/);
  assert.match(html, /1 处变化/);
  assert.match(html, /data-eval-select-run="evalrun-2"/);

  const emptyHtml = vm.runInContext('evalRunsListHTML([], "")', ctx);
  assert.match(emptyHtml, /eval-copy-agent-hint/);
});

test('evalResultsHTML renders field-level diff chips, assertions, and escapes HTML', () => {
  const {ctx} = createContext();
  ctx.res = {
    eval_run_id: 'evalrun-1',
    notes: '测试 <draft> 改动',
    target: {kind: 'draft', name: '<Draft A>', version: '2', revision: 4, loop_id: 'iter-opt'},
    summary: {total: 1, passed: 1, failed: 0, changed: 1, dry_run: false},
    results: [{
      case_id: 'eval-1', case_name: '<Case 1>', node_id: 'decide', passed: true, elapsed_seconds: 1.2,
      baseline: {loop_version: '1', outputs: {report: {strategy: 'old'}}, state_updates: [], planned_tasks: []},
      candidate: {status: 'completed', outputs: {report: {strategy: 'new'}}, state_updates: [], planned_tasks: [{node: 'train'}]},
      diff: {changed: true},
      assertions: [{message: 'Must pick new', passed: true}],
    }],
  };
  const html = vm.runInContext('evalResultsHTML(res)', ctx);
  assert.match(html, /&lt;Draft A&gt;/);
  assert.match(html, /&lt;Case 1&gt;/);
  assert.doesNotMatch(html, /<Case 1>/);
  assert.match(html, /测试 &lt;draft&gt; 改动/);
  assert.match(html, /字段级差异/);
  assert.match(html, /outputs\.report\.strategy/);
  assert.match(html, /历史线上参考/);
  assert.match(html, /本次 B ·/);
  assert.match(html, /Must pick new/);
});

test('evalCasesHTML stays read-only with snapshot inspection and copy-ID handoff (no web replay or delete buttons)', () => {
  const {ctx} = createContext();
  ctx.cases = [{
    id: 'eval-1', loop_id: 'iter-opt', loop_name: '迭代寻优', node_label: '决策节点',
    name: '第3轮收敛决策', notes: '避免继续降阈值', tags: ['benchmark'],
    assertion_count: 2,
    baseline_summary: {loop_version: '1', output_keys: ['decision'], state_update_count: 1, planned_task_count: 1},
    last_eval: {passed: true, changed: true},
  }];
  const html = vm.runInContext('evalCasesHTML(cases)', ctx);
  assert.match(html, /第3轮收敛决策/);
  assert.match(html, /避免继续降阈值/);
  assert.match(html, /上次通过/);
  assert.match(html, /2 条断言/);
  assert.match(html, /data-eval-inspect-case="eval-1"/);
  assert.match(html, /data-eval-copy-id="eval-1"/);
  assert.doesNotMatch(html, /data-eval-run-case/);
  assert.doesNotMatch(html, /data-eval-delete-case/);
});

test('loopDiagnosticReviewHTML renders Loop-scoped diagnostic report or empty prompt with escaped content', () => {
  const {ctx} = createContext();
  ctx.items = [{
    id: 's1', title: '<Iter> Loop', state: 'completed', count: 4, reported_at: 1000,
    scope: {loop_id: 'iter-opt'}, report_url: '/api/assignments/review/report?k=1',
  }];
  const html = vm.runInContext('loopDiagnosticReviewHTML("iter-opt", items, true)', ctx);
  assert.match(html, /&lt;Iter&gt; Loop/);
  assert.match(html, /覆盖 4 个 Run/);
  assert.match(html, /查看报告/);
  assert.match(html, /data-review-loop="iter-opt"/);

  const empty = vm.runInContext('loopDiagnosticReviewHTML("other-loop", items, true, "pkg-2")', ctx);
  assert.match(empty, /还没有运行复盘报告/);
  assert.match(empty, /data-review-loop="other-loop"/);
  assert.match(empty, /data-review-key="pkg-2"/);
});

test('computeDecisionDiffs handles key order, null vs undefined, duplicate planned tasks, and multi-revision state', () => {
  const {ctx} = createContext();
  ctx.base = {
    outputs: {a: {x: 1, y: 2}, b: {v: null}},
    state_updates: [
      {type: 'judgment', id: 'j1', value: {step: 1}},
      {type: 'judgment', id: 'j1', value: {step: 2}},
    ],
    planned_tasks: [{node: 'train', ref: 'r1'}],
  };
  ctx.cand = {
    outputs: {a: {y: 2, x: 1}, b: {}},
    state_updates: [
      {type: 'judgment', id: 'j1', value: {step: 1}},
      {type: 'judgment', id: 'j1', value: {step: 3}},
    ],
    planned_tasks: [{node: 'train', ref: 'r1'}, {node: 'train', ref: 'r1'}],
  };
  const diffs = vm.runInContext('computeDecisionDiffs(base, cand)', ctx);
  assert.equal(diffs.some(d => d.path.startsWith('outputs.a')), false);
  const byPath = Object.fromEntries(diffs.map(d => [`${d.path}:${d.kind}`, d]));
  assert.equal(byPath['outputs.b.v:removed'].before, null);
  assert.deepEqual(JSON.parse(JSON.stringify(byPath['state.judgment.j1:changed'].before)), [{step: 1}, {step: 2}]);
  assert.deepEqual(JSON.parse(JSON.stringify(byPath['state.judgment.j1:changed'].after)), [{step: 1}, {step: 3}]);
  assert.equal(byPath['planned_tasks:added'].after, 'train · r1');
  assert.equal(diffs.filter(d => d.path === 'planned_tasks').length, 1);
});

test('evalResultsHTML handles errored replay with missing candidate without bogus removals', () => {
  const {ctx} = createContext();
  ctx.res = {
    eval_run_id: 'evalrun-err',
    target: {kind: 'draft', name: 'Draft', version: '1', revision: 1, loop_id: 'iter-opt'},
    summary: {total: 1, passed: 0, failed: 1, changed: 0, dry_run: false},
    results: [{
      case_id: 'eval-err', case_name: 'Broken Case', node_id: 'decide', passed: false,
      error: 'Execution timed out',
      baseline: {loop_version: '1', outputs: {report: {strategy: 'old'}}, state_updates: [], planned_tasks: []},
      candidate: null,
      diff: {changed: false},
      assertions: [],
    }],
  };
  const html = vm.runInContext('evalResultsHTML(res)', ctx);
  assert.match(html, /Execution timed out/);
  assert.match(html, /未完成回放/);
  assert.doesNotMatch(html, /is-removed/);
});

test('computeDecisionDiffs detects planned task input changes even when node and ref match', () => {
  const {ctx} = createContext();
  ctx.base = {
    outputs: {decision: {ok: true}},
    state_updates: [],
    planned_tasks: [{node: 'train', ref: 'r1', inputs: {dataset: {literal: 'ds-v1'}, ckpt: {record: 'm1'}}}],
  };
  ctx.cand = {
    outputs: {decision: {ok: true}},
    state_updates: [],
    planned_tasks: [{node: 'train', ref: 'r1', inputs: {dataset: {literal: 'ds-v2'}, ckpt: {record: 'm1'}}}],
  };
  const diffs = vm.runInContext('computeDecisionDiffs(base, cand)', ctx);
  const byKind = Object.fromEntries(diffs.map(d => [d.kind, d]));
  assert.equal(diffs.length, 2);
  assert.match(byKind.removed.before, /ds-v1/);
  assert.match(byKind.added.after, /ds-v2/);
});

test('computeDecisionDiffs ignores Run-scoped sibling task IDs in identical chained plans', () => {
  const {ctx} = createContext();
  ctx.base = {
    outputs: {decision: {ok: true}},
    state_updates: [],
    planned_tasks: [
      {id: 'task-run1-train', node: 'train', inputs: {dataset: {literal: 'ds-v1'}}},
      {id: 'task-run1-eval', node: 'eval', after: ['task-run1-train'], inputs: {ckpt: {record: 'task-run1-train.model'}, split: {literal: 'val'}}},
    ],
  };
  ctx.cand = {
    outputs: {decision: {ok: true}},
    state_updates: [],
    planned_tasks: [
      {id: 'task-run2-train', node: 'train', inputs: {dataset: {literal: 'ds-v1'}}},
      {id: 'task-run2-eval', node: 'eval', after: ['task-run2-train'], inputs: {ckpt: {record: 'task-run2-train.model'}, split: {literal: 'val'}}},
    ],
  };
  assert.equal(vm.runInContext('computeDecisionDiffs(base, cand)', ctx).length, 0);

  // Changing a real input on step 2 still registers as a diff
  ctx.cand.planned_tasks[1].inputs.split = {literal: 'test'};
  const diffs = vm.runInContext('computeDecisionDiffs(base, cand)', ctx);
  assert.equal(diffs.length, 2);

  // Swapping two independent parallel tasks (even without refs) registers 0 diffs
  ctx.base.planned_tasks = [
    {id: 'a1', node: 'train', inputs: {dataset: {literal: 'ds-A'}}},
    {id: 'a2', node: 'train', inputs: {dataset: {literal: 'ds-B'}}},
  ];
  ctx.cand.planned_tasks = [
    {id: 'b2', node: 'train', inputs: {dataset: {literal: 'ds-B'}}},
    {id: 'b1', node: 'train', inputs: {dataset: {literal: 'ds-A'}}},
  ];
  assert.equal(vm.runInContext('computeDecisionDiffs(base, cand)', ctx).length, 0);
});

test('computeDecisionDiffs tracks local file_changes when baseline records them and compareEvalRuns computes A/B fixes and regressions', () => {
  const {ctx} = createContext();
  ctx.base = {
    outputs: {decision: {ok: true}},
    state_updates: [],
    planned_tasks: [],
    file_changes: [{path: '/ws/config.yaml', kind: 'modified', after_sha256: 'aaaa1111'}],
  };
  ctx.cand = {
    outputs: {decision: {ok: true}},
    state_updates: [],
    planned_tasks: [],
    file_changes: [
      {path: '/ws/config.yaml', kind: 'modified', after_sha256: 'bbbb2222'},
      {path: '/ws/note.md', kind: 'added', after_sha256: 'cccc3333'},
    ],
  };
  const fdiffs = vm.runInContext('computeDecisionDiffs(base, cand)', ctx);
  const byPath = Object.fromEntries(fdiffs.map(d => [`${d.path}:${d.kind}`, d]));
  assert.ok(byPath['file:/ws/config.yaml:changed']);
  assert.ok(byPath['file:/ws/note.md:added']);

  // Legacy historical baseline without file_changes key must not emit false file diffs
  delete ctx.base.file_changes;
  assert.equal(vm.runInContext('computeDecisionDiffs(base, cand)', ctx).length, 0);

  // Paired A/B run comparison & UI rendering
  ctx.runA = {
    id: 'evalrun-A', loop_id: 'iter-opt', created_at: '2026-12-08 10:00',
    target: {kind: 'installed', name: '迭代寻优', version: '1'},
    results: [
      {case_id: 'c1', passed: false, candidate: {status: 'completed', outputs: {d: {a: 'old'}}, state_updates: [], planned_tasks: [], file_changes: []}},
      {case_id: 'c2', passed: true, candidate: {status: 'completed', outputs: {d: {a: 'keep'}}, state_updates: [], planned_tasks: [], file_changes: []}},
    ],
  };
  ctx.runB = {
    id: 'evalrun-B', eval_run_id: 'evalrun-B', loop_id: 'iter-opt', created_at: '2026-12-08 10:15',
    target: {kind: 'draft', name: '迭代寻优', version: '2', revision: 3},
    baseline_run: {eval_run_id: 'evalrun-A', target: ctx.runA.target, created_at: ctx.runA.created_at},
    results: [
      {case_id: 'c1', case_name: 'Case 1', node_id: 'decide', passed: true, elapsed_seconds: 1.0,
       sandbox: {source: 'execution_before', file_count: 4},
       historical_baseline: {loop_version: '1', outputs: {d: {a: 'hist'}}, state_updates: [], planned_tasks: []},
       candidate: {status: 'completed', outputs: {d: {a: 'new'}}, state_updates: [], planned_tasks: [],
                   file_changes: [{path: '/ws/note.md', kind: 'added', after_size: 42, diff: '+hello'}]}},
      {case_id: 'c2', case_name: 'Case 2', node_id: 'decide', passed: false, elapsed_seconds: 1.1,
       candidate: {status: 'completed', outputs: {d: {a: 'broken'}}, state_updates: [], planned_tasks: [], file_changes: []}},
    ],
  };
  const compared = vm.runInContext('compareEvalRuns(runB, runA)', ctx);
  assert.equal(compared.mode, 'eval_run');
  assert.equal(compared.summary.fixed, 1);
  assert.equal(compared.summary.regressed, 1);
  assert.equal(compared.summary.changed, 2);

  vm.runInContext('evalState.evalRuns = [runB, runA]; evalState.compareBaselineId = "evalrun-A"; evalState.baselineRunCache["evalrun-A"] = runA;', ctx);
  const html = vm.runInContext('evalResultsHTML(runB)', ctx);
  assert.match(html, /id="eval-baseline-select"/);
  assert.match(html, /默认配对基线/);
  assert.match(html, /✓ 已修复/);
  assert.match(html, /✕ 退化/);
  assert.match(html, /沙盒还原 4 文件/);
  assert.match(html, /本地文件变更（沙盒捕获 1 项）/);
  assert.match(html, /查看当时历史线上参考/);

  // Threshold-only criteria change (identical outputs, passed true -> false) is flagged as criteria change, NOT regressed
  ctx.runThreshA = {
    id: 'evalrun-TA', loop_id: 'iter-opt', created_at: '2026-12-08 11:00',
    target: {kind: 'draft', name: '迭代寻优', version: '2', revision: 1},
    results: [{
      case_id: 'ct1', passed: true,
      assertions_spec: [{message: 'score >= 0.8', test: {op: 'ge'}}],
      candidate: {status: 'completed', outputs: {score: 0.9}, state_updates: [], planned_tasks: [], file_changes: []},
    }],
  };
  ctx.runThreshB = {
    id: 'evalrun-TB', eval_run_id: 'evalrun-TB', loop_id: 'iter-opt', created_at: '2026-12-08 11:05',
    target: {kind: 'draft', name: '迭代寻优', version: '2', revision: 1},
    baseline_run: {eval_run_id: 'evalrun-TA', target: ctx.runThreshA.target},
    results: [{
      case_id: 'ct1', case_name: 'Threshold Case', node_id: 'decide',
      passed: false, baseline_passed: false, regression: 'still_fail', assertions_changed: true,
      assertions_spec: [{message: 'score >= 0.95', test: {op: 'ge'}}],
      sandbox: {source: 'paired_baseline', file_count: 1},
      candidate: {status: 'completed', outputs: {score: 0.9}, state_updates: [], planned_tasks: [], file_changes: []},
    }],
  };
  const threshCmp = vm.runInContext('compareEvalRuns(runThreshB, runThreshA)', ctx);
  assert.equal(threshCmp.summary.changed, 0);
  assert.equal(threshCmp.summary.regressed, 0);
  assert.equal(threshCmp.summary.still_fail, 1);
  assert.equal(threshCmp.summary.assertions_changed, 1);
  vm.runInContext('evalState.evalRuns = [runThreshB, runThreshA]; evalState.compareBaselineId = "evalrun-TA"; evalState.baselineRunCache["evalrun-TA"] = runThreshA;', ctx);
  const threshHtml = vm.runInContext('evalResultsHTML(runThreshB)', ctx);
  assert.match(threshHtml, /验收标准已变/);
  assert.match(threshHtml, /复用基线沙盒 1 文件/);
  assert.doesNotMatch(threshHtml, /✕ 退化/);
});
