'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const history = require('../loop_anything/web/task_history.js');

const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[c]));

function createEvalContext() {
  const fields = new Map();
  const field = id => {
    if (!fields.has(id)) fields.set(id, {innerHTML: '', textContent: '', value: '', options: []});
    return fields.get(id);
  };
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
  return ctx;
}

test('task history orders by real start time, resolves pinned multi-revision dependencies, and preserves progress readings', () => {
  const run = {
    tasks: {
      late: {id: 'late', created_at: 1, status: 'completed', execution_id: 'late-e', spec: {node: 'n', round: '第2轮', inputs: {x: {record: 'r'}}, outputs: {}}},
      early: {id: 'early', created_at: 2, status: 'completed', execution_id: 'early-e', spec: {node: 'n', round: '第1轮', inputs: {}, outputs: {x: {id: 'r'}}}},
      pending: {id: 'pending', created_at: 0, status: 'planned', spec: {node: 'n', inputs: {x: {record: 'r'}}, outputs: {}}},
    },
    executions: [
      {id: 'late-e', task_id: 'late', created_at: 5, started_at: 20, completed_at: 21, sources: {x: {record: 'r', revision: 1, execution: 'early-e'}}},
      {id: 'early-e', task_id: 'early', created_at: 10, started_at: 11, completed_at: 11, sources: {}},
    ],
    records: {r: [{revision: 1, tasks: 'early', producer: 'early-e'}]},
  };
  assert.equal(history.startTime({created_at: 1, started_at: null}), null);
  assert.equal(history.startTime({created_at: 1}), undefined);
  const before = JSON.stringify(run);
  const rows = history.rows(run);
  assert.deepEqual(rows.map(r => r.tasks.id), ['early', 'late', 'pending']);
  assert.deepEqual(rows[1].dependencies, ['early']);
  assert.deepEqual(rows[2].dependencies, ['early']);
  assert.deepEqual(history.groups(rows).map(g => g.round), ['第1轮', '第2轮', null]);
  assert.equal(JSON.stringify(run), before);

  // Mixed-revision collection pins exact producer tasks
  const pinnedRun = {
    tasks: {
      old: {id: 'old', status: 'completed', spec: {inputs: {}, outputs: {result: {id: 'shared'}}}},
      new: {id: 'new', status: 'completed', spec: {inputs: {}, outputs: {result: {id: 'shared', expected_revision: 1}}}},
      other: {id: 'other', status: 'completed', spec: {inputs: {}, outputs: {result: {id: 'other', expected_revision: 1}}}},
      review: {id: 'review', status: 'planned', spec: {inputs: {results: {records: ['shared', 'other'], revisions: [1, 2]}}, outputs: {}}},
    },
    records: {shared: [{revision: 1, tasks: 'old'}, {revision: 2, tasks: 'new'}], other: [{revision: 2, tasks: 'other'}]},
    executions: [],
  };
  assert.deepEqual(history.rows(pinnedRun).find(r => r.tasks.id === 'review').dependencies, ['old', 'other']);

  const progress = {phase: '采样', metrics: {samples: 0}};
  assert.deepEqual(history.readings([{label: '研究问题', path: 'inputs.question'}], progress), history.readings([], progress));
});

test('runtime links and businessGraph follow recorded planning/fallback evidence and fold internal $flow_agent decisions', () => {
  const run = {
    tasks: {
      a: {id: 'a', spec: {outputs: {}}, origin: {}, status: 'fault'},
      b: {id: 'b', spec: {outputs: {}}, origin: {agent: 'ea'}, status: 'planned'},
      f: {id: 'f', spec: {outputs: {}}, origin: {fallback: true, issues: [{task_id: 'a'}, {task_id: 'a'}, {task_id: 'missing'}]}, status: 'ready'},
      other: {id: 'other', spec: {outputs: {}}, origin: {}, status: 'fault'},
    },
    executions: [{id: 'ea', task_id: 'a'}],
  };
  const items = Object.values(run.tasks).map(tasks => ({tasks, dependencies: []}));
  assert.deepEqual(history.links(run, items), [{from: 'a', to: 'b', kind: 'planning'}, {from: 'a', to: 'f', kind: 'recovery'}]);

  const flowRun = {
    tasks: {
      a: {id: 'a', spec: {node: 'work', inputs: {}, outputs: {}}, origin: {}},
      d: {id: 'd', spec: {node: '$flow_agent', inputs: {}, outputs: {}}, origin: {flow_agent: {task_id: 'a'}, execution: 'ea'}},
      b: {id: 'b', spec: {node: 'work', inputs: {}, outputs: {}}, origin: {agent: 'ed'}},
    },
    executions: [{id: 'ea', task_id: 'a'}, {id: 'ed', task_id: 'd'}],
  };
  const graph = history.businessGraph(flowRun);
  assert.deepEqual(graph.items.map(i => i.tasks.id), ['a', 'b']);
  assert.deepEqual(graph.links, [{from: 'a', to: 'b', kind: 'planning'}]);
  assert.equal(history.rows(flowRun).length, 3);
});

test('roundGraph groups declared rounds (including single-task and parallel proposal rounds) and expands cleanly', () => {
  const items = [
    ['previous', 'completed', '第 1 轮'], ['prepare', 'completed', '第 2 轮'], ['train', 'completed', '第 2 轮'],
    ['predict', 'waiting', '第 2 轮'], ['failed', 'fault', '第 1 轮'], ['cancelled', 'cancelled', '第 2 轮'],
  ].map(([id, status, round]) => ({tasks: {id, status}, round, attempts: []}));
  const links = [
    ['previous', 'prepare', 'dependency'], ['previous', 'train', 'dependency'], ['prepare', 'train', 'dependency'],
    ['train', 'predict', 'dependency'], ['failed', 'train', 'recovery'], ['train', 'cancelled', 'dependency'],
    ['cancelled', 'predict', 'dependency'],
  ].map(([from, to, kind]) => ({from, to, kind}));
  const graph = {items, links};
  const collapsed = history.roundGraph(graph, new Set(), null, false);
  const card = collapsed.nodes.find(node => node.id === '$round:第 2 轮');
  assert.deepEqual(card.card.members.map(i => i.tasks.id), ['prepare', 'train', 'predict', 'cancelled']);
  assert.deepEqual(collapsed.links, [
    {from: '$round:第 1 轮', to: card.id, kind: 'dependency', tasks: links.slice(0, 2)},
    {from: '$round:第 1 轮', to: card.id, kind: 'recovery', tasks: [links[4]]},
  ]);
  for (const expanded of [
    history.roundGraph(graph, new Set(['第 2 轮']), null, false),
    history.roundGraph(graph, new Set(), 'cancelled', false),
    history.roundGraph(graph, new Set(), null, true),
  ]) {
    const round = expanded.nodes.find(node => node.id === card.id).card;
    assert.equal(round.open, true);
    assert.deepEqual(round.links, [links[2], links[3], links[5], links[6]]);
  }

  // Single-task round remains foldable
  const singleNodes = history.roundGraph({
    items: [
      {tasks: {id: 'replacement-review', status: 'cancelled'}, round: '结果判读', attempts: [{observation_error: true}]},
      {tasks: {id: 'score', status: 'completed'}, round: '对照实验', attempts: []},
    ],
    links: [],
  }, new Set(), null, false).nodes;
  assert.equal(singleNodes[0].card.round, '结果判读');
  assert.equal(singleNodes[0].card.open, false);

  // Parallel proposals + decision within declared round stay together
  const pItems = [['evidence', '第 1 轮'], ['from-evidence', '第 1 轮'], ['from-model', '第 1 轮'], ['decision', '第 1 轮'], ['experiment', '第 2 轮']]
    .map(([id, round]) => ({tasks: {id, status: 'completed'}, round, attempts: []}));
  const pLinks = [['evidence', 'from-evidence', 'planning'], ['evidence', 'from-model', 'planning'], ['from-evidence', 'decision', 'dependency'], ['from-model', 'decision', 'dependency'], ['decision', 'experiment', 'planning']]
    .map(([from, to, kind]) => ({from, to, kind}));
  const pGraph = history.roundGraph({items: pItems, links: pLinks}, new Set(['第 1 轮']), null, false);
  assert.deepEqual(pGraph.nodes[0].card.members, pItems.slice(0, 4));
  assert.deepEqual(pGraph.links, [{from: '$round:第 1 轮', to: '$round:第 2 轮', kind: 'planning', tasks: [pLinks[4]]}]);
});

test('roundGraph and parallelRows preserve cross-round handoff decisions, untagged dependency clusters, and parallel row alignment', () => {
  const crossItems = [['a1', '甲'], ['a2', '甲'], ['b1', '乙'], ['b2', '乙'], ['decision', '甲'], ['c1', '丙'], ['c2', '丙'], ['d1', '丁'], ['d2', '丁']]
    .map(([id, round]) => ({tasks: {id, status: 'completed'}, round, attempts: []}));
  const crossLinks = [['a2', 'decision', 'dependency'], ['b2', 'decision', 'dependency'], ['decision', 'c1', 'planning'], ['decision', 'd1', 'planning'], ['c2', 'd2', 'dependency']]
    .map(([from, to, kind]) => ({from, to, kind}));
  const crossGraph = history.roundGraph({items: crossItems, links: crossLinks}, new Set(), null, false);
  assert.deepEqual(crossGraph.nodes.filter(n => n.handoff).map(n => n.id), ['decision']);
  assert.ok(!crossGraph.nodes.find(n => n.id === '$round:甲').card.members.some(i => i.tasks.id === 'decision'));
  assert.deepEqual(crossGraph.links.map(({from, to, kind}) => [from, to, kind]), [
    ['$round:甲', 'decision', 'dependency'], ['$round:乙', 'decision', 'dependency'],
    ['decision', '$round:丙', 'planning'], ['decision', '$round:丁', 'planning'], ['$round:丙', '$round:丁', 'dependency'],
  ]);

  const untaggedItems = ['first', 'score', 'alternative', 'decision', 'prepare', 'result', 'unrelated']
    .map(id => ({tasks: {id, status: 'completed'}, round: null, attempts: []}));
  const untaggedLinks = [
    {from: 'first', to: 'score', kind: 'dependency'}, {from: 'score', to: 'decision', kind: 'dependency'},
    {from: 'alternative', to: 'decision', kind: 'dependency'}, {from: 'decision', to: 'prepare', kind: 'dependency', arranged: true},
    {from: 'prepare', to: 'result', kind: 'dependency'},
  ];
  const untaggedGraph = history.roundGraph({items: untaggedItems, links: untaggedLinks}, new Set(), null, false);
  assert.deepEqual(untaggedGraph.nodes.filter(n => n.card).map(n => n.card.members.map(i => i.tasks.id)), [['first', 'score'], ['prepare', 'result']]);
  assert.ok(untaggedGraph.nodes.some(n => n.id === 'unrelated' && n.item));

  const pNodes = ['a', 'unrelated', 'b', 'decision', 'c', 'd', 'review'].map(id => ({id}));
  const levels = new Map([['a', 0], ['unrelated', 0], ['b', 0], ['decision', 1], ['c', 2], ['d', 2], ['review', 3]]);
  const pLinks = [['a', 'decision', 'dependency'], ['b', 'decision', 'dependency'], ['decision', 'c', 'planning'], ['decision', 'd', 'planning'], ['c', 'review', 'dependency'], ['d', 'review', 'dependency'], ['unrelated', 'decision', 'recovery']]
    .map(([from, to, kind]) => ({from, to, kind}));
  assert.deepEqual(history.parallelRows(pNodes, pLinks, levels), [['a', 'b'], ['decision'], ['c', 'd'], ['review'], ['unrelated']]);
});

test('Run workspace usability hints surface true idle state, active node links, and recorded user actions', () => {
  const ctx = vm.createContext({esc, routeHash: r => `#run/${r.id}/task/${r.task}`});
  const loadSlice = (file, begin, end) => {
    const text = fs.readFileSync(`loop_anything/web/${file}`, 'utf8');
    vm.runInContext(text.slice(text.indexOf(begin), text.indexOf(end, text.indexOf(begin))), ctx);
  };
  loadSlice('settings.js', 'function runIdleHint(', 'function runTaskLink(');
  loadSlice('workspace.js', 'function activeRunTasks(', 'function currentBlastRadius(');

  const idleVal = {status: 'running', settings: {}, tasks: {a: {status: 'completed'}}};
  assert.match(ctx.runIdleHint(idleVal), /没有自动结束规则/);
  for (const status of ['waiting', 'decision', 'fault', 'retrying']) {
    idleVal.tasks.a.status = status;
    assert.equal(ctx.runIdleHint(idleVal), '');
  }
  idleVal.tasks.a.status = 'completed';
  assert.equal(ctx.runIdleHint({...idleVal, agent_sessions: [{}]}), '');
  assert.equal(ctx.runIdleHint({...idleVal, settings: {completion_rule: {eq: [1, 1]}}}), '');
  assert.equal(ctx.runIdleHint({...idleVal, settings: {completion_rule: false}}), '');
  assert.equal(ctx.runIdleHint({status: 'running', settings: {}, tasks: {}}), '');

  const attnVal = {
    status: 'running',
    tasks: {a: {id: 'a', status: 'decision', execution_id: 'e'}, b: {id: 'b', status: 'blocked'}},
    executions: [{id: 'e', implementation: {kind: 'agent'}}],
    agent_tasks: {items: [{kind: 'task', task_id: 'a', reason: 'raw instructions'}]},
  };
  assert.equal(ctx.runAttentionItems(attnVal).length, 1);
  assert.equal(ctx.runAttentionItems(attnVal)[0].label, '等待 Agent');
  assert.doesNotMatch(JSON.stringify(ctx.runAttentionItems(attnVal)), /raw instructions/);
  attnVal.executions[0].worker_active = true;
  assert.equal(ctx.runAttentionItems(attnVal).length, 0);

  const [deferred] = ctx.runAttentionItems({
    status: 'running', tasks: {a: {id: 'a', status: 'fault'}}, executions: [],
    task_dispositions: {a: {reason: '请确认第七轮预算上限。'}},
  });
  assert.equal(deferred.label, '等待用户处理');
  assert.equal(deferred.note, '请确认第七轮预算上限。');

  const nodes = {}, tasks = {}, executions = [];
  for (const [id, status, attempt] of [
    ['local', 'executing', {}],
    ['live-agent', 'decision', {worker_active: 'worker'}],
    ['prediction', 'waiting', {implementation: {kind: 'external'}, activity_progress: {external_status: 'STARTED'}}],
    ['child', 'waiting', {implementation: {kind: 'loop'}, child_status: 'running'}],
    ['external-queued', 'waiting', {implementation: {kind: 'external'}, activity_progress: {external_status: 'QUEUED'}}],
    ['external-poll', 'executing', {implementation: {kind: 'external'}, activity_progress: {classification: 'resource_wait'}}],
    ['external-unknown', 'waiting', {implementation: {kind: 'external'}, activity_progress: {external_status: 'RUNNING'}, observation_error: true}],
    ['agent-idle', 'decision', {}], ['event', 'waiting', {implementation: {kind: 'event'}}],
    ['failure', 'fault', {}], ['later', 'planned', {}], ['done', 'completed', {}],
  ]) {
    tasks[id] = {id, status, execution_id: id, spec: {node: id}};
    nodes[id] = {label: id};
    executions.push({id, ...attempt});
  }
  const runSummary = ctx.runningNodesHTML({id: 'r', status: 'running', tasks, executions, loop_definition: {nodes}});
  assert.deepEqual([...runSummary.matchAll(/href="#run\/r\/task\/([^"]+)"/g)].map(m => m[1]), ['local', 'live-agent', 'prediction', 'child']);
  assert.equal(ctx.runningNodesHTML({id: 'r', status: 'completed', tasks, executions, loop_definition: {nodes}}), '');

  // Transient monitor check_error summary, immediate retry button, and openTaskEdit monitorRetry flag
  const fields = new Map();
  const field = id => {
    if (!fields.has(id)) fields.set(id, {id, innerHTML: '', textContent: '', value: ''});
    return fields.get(id);
  };
  let modalOpened = 0;
  const wsCtx = vm.createContext({
    esc,
    $: field,
    TaskHistory: history,
    RunCockpit: require('../loop_anything/web/run_cockpit.js'),
    labels: {waiting: '等待中', fault: '失败'},
    badge: s => `<span class="badge">${esc(s)}</span>`,
    graphRelations: {dependency: {label: '执行依赖'}, planning: {label: '任务安排'}, recovery: {label: '异常来源'}},
    routeHash: r => `#run/${r.id}`,
    randomKey: () => 'k1',
    toast() {},
    taskNode: t => ({label: t.spec.node}),
    attemptNode: a => ({label: a.node}),
    taskLabel: t => t.spec.node,
    taskBadge: () => '',
    nodePurposeHTML: () => '',
    waitDetails: () => '',
    waitSummary: () => '',
    runViewErrorHTML: () => '',
    document: {
      createElement: () => ({id: '', innerHTML: '', showModal() { modalOpened++; }}),
      body: {append() {}},
      addEventListener() {},
    },
    window: {addEventListener() {}, matchMedia: () => ({matches: false})},
    run: {
      id: 'run-obs',
      status: 'running',
      task_dependencies: {failed: ['transient']},
      tasks: {
        transient: {id: 'transient', status: 'waiting', execution_id: 'e-trans', spec: {node: 'train'}},
        latched: {id: 'latched', status: 'waiting', execution_id: 'e-latch', spec: {node: 'train'}},
        failed: {id: 'failed', status: 'fault', execution_id: 'e-fail', spec: {node: 'eval'}},
      },
      executions: [
        {id: 'e-trans', task_id: 'transient', node: 'train', status: 'waiting', check_error_count: 2, check_error_limit: 5, check_error_summary: 'HTTP 503 upstream busy', wake_at: Math.floor(Date.now() / 1000) + 45, implementation: {kind: 'external'}},
        {id: 'e-latch', task_id: 'latched', node: 'train', status: 'waiting', observation_error: true, implementation: {kind: 'external'}},
        {id: 'e-fail', task_id: 'failed', node: 'eval', status: 'fault', failure_summary: 'RuntimeError: OOM', error_tail: 'File "eval.py", line 12\nRuntimeError: OOM', implementation: {kind: 'external'}},
      ],
      task_dispositions: {},
      agent_sessions: [],
    },
  });
  const wsSrc = fs.readFileSync('loop_anything/web/workspace.js', 'utf8');
  vm.runInContext(
    wsSrc.slice(wsSrc.indexOf('function taskReadout('), wsSrc.indexOf('function activeRunTasks('))
    + '\n' + wsSrc.slice(wsSrc.indexOf('function taskError('), wsSrc.indexOf('function renderTaskHistory('))
    + '\n' + wsSrc.slice(wsSrc.indexOf('const editDialog='), wsSrc.indexOf('function collectTaskEdit(')),
    wsCtx,
  );
  const transItem = {tasks: wsCtx.run.tasks.transient, attempts: [wsCtx.run.executions[0]]};
  const latchItem = {tasks: wsCtx.run.tasks.latched, attempts: [wsCtx.run.executions[1]]};
  const failItem = {tasks: wsCtx.run.tasks.failed, attempts: [wsCtx.run.executions[2]]};
  assert.equal(wsCtx.taskSummary(transItem), '监控检查重试中（已失败 2 次）');
  assert.equal(wsCtx.taskSummary(latchItem), '监控采集失败，外部任务可能仍在运行');
  const transHtml = wsCtx.taskDetails(transItem, false, null);
  assert.match(transHtml, /data-task-retry="transient">立即重试监控<\/button>/);
  assert.match(transHtml, /task-monitor-retry[\s\S]*?2 \/ 5 次[\s\S]*?HTTP 503 upstream busy/);
  assert.match(transHtml, /下游波及（1）[\s\S]*?data-task-focus="failed"/);
  assert.match(wsCtx.taskDetails(latchItem, false, null), /data-task-retry="latched">恢复监控<\/button>/);
  const failHtml = wsCtx.taskDetails(failItem, false, null);
  assert.match(failHtml, /展开栈底日志摘录[\s\S]*?RuntimeError: OOM/);
  assert.match(failHtml, /上游依赖（1）[\s\S]*?data-task-focus="transient"/);

  wsCtx.openTaskEdit('retry', 'transient');
  assert.equal(wsCtx.taskEdit.monitorRetry, true);
  assert.match(field('task-edit-fields').innerHTML, /将继续跟踪原来的外部任务，不会重复提交/);
  wsCtx.openTaskEdit('retry', 'latched');
  assert.equal(wsCtx.taskEdit.monitorRetry, true);
  wsCtx.openTaskEdit('retry', 'failed');
  assert.equal(wsCtx.taskEdit.monitorRetry, false);
  assert.match(field('task-edit-fields').innerHTML, /按当前配置和参数重新执行一次/);
  // Generalized openTaskEdit supports explicit targetRun & onDone callback (used by Timeline Cockpit)
  const customRun = {
    id: 'run-tl-custom',
    status: 'running',
    loop_definition: {nodes: {job: {label: '远端作业'}}},
    tasks: {t9: {id: 't9', status: 'waiting', execution_id: 'e9', spec: {node: 'job'}}},
    executions: [{id: 'e9', task_id: 't9', node: 'job', status: 'waiting', check_error_count: 1}],
    agent_sessions: [],
  };
  let cbCalled = false;
  wsCtx.openTaskEdit('retry', 't9', customRun, () => { cbCalled = true; });
  assert.equal(wsCtx.taskEdit.runId, 'run-tl-custom');
  assert.equal(wsCtx.taskEdit.monitorRetry, true);
  wsCtx.taskEdit.onDone();
  assert.equal(cbCalled, true);
  assert.equal(modalOpened, 4);
});

test('computeDecisionDiffs detects output, multi-revision state, file_changes, and semantic planned_tasks diffs without Run-ID or ordering noise', () => {
  const ctx = createEvalContext();

  // 1. Outputs, state, and planned_tasks added/removed/changed
  const diffs1 = ctx.computeDecisionDiffs(
    {outputs: {report: {decision: 'continue', old_key: 1, same: true}}, state_updates: [{type: 'judgment', id: 'j1', value: {effect: 'continue'}}], planned_tasks: [{node: 'train', ref: 'r1'}]},
    {outputs: {report: {decision: 'resolve', rollback_to: 'r3', same: true}}, state_updates: [{type: 'judgment', id: 'j1', value: {effect: 'resolve'}}], planned_tasks: [{node: 'verify', ref: 'v1'}]},
  );
  const byPath1 = Object.fromEntries(Array.from(diffs1, d => [`${d.path}:${d.kind}`, d]));
  assert.equal(byPath1['outputs.report.decision:changed'].after, 'resolve');
  assert.equal(byPath1['outputs.report.rollback_to:added'].after, 'r3');
  assert.equal(byPath1['outputs.report.old_key:removed'].before, 1);
  assert.equal(byPath1['state.judgment.j1.effect:changed'].after, 'resolve');
  assert.equal(byPath1['planned_tasks:added'].after, 'verify · v1');
  assert.equal(byPath1['planned_tasks:removed'].before, 'train · r1');

  // 2. Key order stability, null vs undefined, multi-revision state, duplicate planned_tasks, and file_changes
  const diffs2 = ctx.computeDecisionDiffs(
    {
      outputs: {a: {x: 1, y: 2}, b: {v: null}},
      state_updates: [{type: 'judgment', id: 'j1', value: {step: 1}}, {type: 'judgment', id: 'j1', value: {step: 2}}],
      planned_tasks: [{node: 'train', ref: 'r1'}],
      file_changes: [{path: '/ws/config.yaml', kind: 'modified', after_sha256: 'aaaa1111'}],
    },
    {
      outputs: {a: {y: 2, x: 1}, b: {}},
      state_updates: [{type: 'judgment', id: 'j1', value: {step: 1}}, {type: 'judgment', id: 'j1', value: {step: 3}}],
      planned_tasks: [{node: 'train', ref: 'r1'}, {node: 'train', ref: 'r1'}],
      file_changes: [{path: '/ws/config.yaml', kind: 'modified', after_sha256: 'bbbb2222'}, {path: '/ws/note.md', kind: 'added', after_sha256: 'cccc3333'}],
    },
  );
  assert.equal(diffs2.some(d => d.path.startsWith('outputs.a')), false);
  const byPath2 = Object.fromEntries(Array.from(diffs2, d => [`${d.path}:${d.kind}`, d]));
  assert.equal(byPath2['outputs.b.v:removed'].before, null);
  assert.deepEqual(JSON.parse(JSON.stringify(byPath2['state.judgment.j1:changed'].after)), [{step: 1}, {step: 3}]);
  assert.ok(byPath2['file:/ws/config.yaml:changed'] && byPath2['file:/ws/note.md:added']);
  assert.equal(ctx.computeDecisionDiffs({outputs: {ok: 1}, state_updates: [], planned_tasks: []}, {outputs: {ok: 1}, state_updates: [], planned_tasks: [], file_changes: [{path: '/ws/note.md', kind: 'added', after_sha256: 'c'}]}).length, 0);

  // 3. Planned task input changes, Run-scoped sibling IDs, and swapped parallel task order
  const inputDiffs = ctx.computeDecisionDiffs(
    {outputs: {}, state_updates: [], planned_tasks: [{node: 'train', ref: 'r1', inputs: {dataset: {literal: 'ds-v1'}}}]},
    {outputs: {}, state_updates: [], planned_tasks: [{node: 'train', ref: 'r1', inputs: {dataset: {literal: 'ds-v2'}}}]},
  );
  assert.equal(inputDiffs.length, 2);

  const chainedA = {
    outputs: {}, state_updates: [],
    planned_tasks: [
      {id: 'task-run1-train', node: 'train', inputs: {dataset: {literal: 'ds-v1'}}},
      {id: 'task-run1-eval', node: 'eval', after: ['task-run1-train'], inputs: {ckpt: {record: 'task-run1-train.model'}, split: {literal: 'val'}}},
    ],
  };
  const chainedB = {
    outputs: {}, state_updates: [],
    planned_tasks: [
      {id: 'task-run2-train', node: 'train', inputs: {dataset: {literal: 'ds-v1'}}},
      {id: 'task-run2-eval', node: 'eval', after: ['task-run2-train'], inputs: {ckpt: {record: 'task-run2-train.model'}, split: {literal: 'val'}}},
    ],
  };
  assert.equal(ctx.computeDecisionDiffs(chainedA, chainedB).length, 0);
  chainedB.planned_tasks[1].inputs.split = {literal: 'test'};
  assert.equal(ctx.computeDecisionDiffs(chainedA, chainedB).length, 2);

  assert.equal(ctx.computeDecisionDiffs(
    {outputs: {}, state_updates: [], planned_tasks: [{id: 'a1', node: 'train', inputs: {d: {literal: 'A'}}}, {id: 'a2', node: 'train', inputs: {d: {literal: 'B'}}}]},
    {outputs: {}, state_updates: [], planned_tasks: [{id: 'b2', node: 'train', inputs: {d: {literal: 'B'}}}, {id: 'b1', node: 'train', inputs: {d: {literal: 'A'}}}]},
  ).length, 0);
});

test('eval runs, read-only cases, diagnostic review, errored replays, and A/B paired comparison distinguish regressions from criteria changes', () => {
  const ctx = createEvalContext();

  // Runs list, read-only cases, and Loop diagnostic review
  const runsHtml = ctx.evalRunsListHTML([{
    id: 'evalrun-2', loop_id: 'iter-opt', created_at: '2026-12-08', notes: '收紧 <FPR> 红线',
    target: {kind: 'draft', name: '迭代寻优', version: '1.2', revision: 2},
    summary: {total: 2, passed: 2, failed: 0, changed: 1},
  }], 'evalrun-2');
  assert.match(runsHtml, /is-active[\s\S]*?data-eval-select-run="evalrun-2"[\s\S]*?收紧 &lt;FPR&gt; 红线[\s\S]*?2\/2 通过[\s\S]*?1 处变化/);
  assert.match(ctx.evalRunsListHTML([], ''), /eval-copy-agent-hint/);

  const casesHtml = ctx.evalCasesHTML([{
    id: 'eval-1', loop_id: 'iter-opt', loop_name: '迭代寻优', node_label: '决策节点',
    name: '第3轮收敛决策', notes: '避免继续降阈值', tags: ['benchmark'], assertion_count: 2,
    baseline_summary: {loop_version: '1', output_keys: ['decision'], state_update_count: 1, planned_task_count: 1},
    last_eval: {passed: true, changed: true},
  }]);
  assert.match(casesHtml, /第3轮收敛决策[\s\S]*?data-eval-inspect-case="eval-1"[\s\S]*?data-eval-copy-id="eval-1"/);
  assert.doesNotMatch(casesHtml, /data-eval-run-case|data-eval-delete-case/);

  const reviewItems = [{id: 's1', title: '<Iter> Loop', state: 'completed', count: 4, reported_at: 1000, scope: {loop_id: 'iter-opt'}, report_url: '/api/assignments/review/report?k=1'}];
  assert.match(ctx.loopDiagnosticReviewHTML('iter-opt', reviewItems, true), /&lt;Iter&gt; Loop[\s\S]*?覆盖 4 个 Run[\s\S]*?查看报告/);
  assert.match(ctx.loopDiagnosticReviewHTML('other-loop', reviewItems, true, 'pkg-2'), /还没有已发布的运行复盘报告[\s\S]*?data-review-loop="other-loop"/);

  // Errored replay without bogus removals & HTML escaping
  const errHtml = ctx.evalResultsHTML({
    eval_run_id: 'evalrun-err',
    notes: '测试 <draft>',
    target: {kind: 'draft', name: '<Draft>', version: '1', revision: 1, loop_id: 'iter-opt'},
    summary: {total: 1, passed: 0, failed: 1, changed: 0, dry_run: false},
    results: [{
      case_id: 'eval-err', case_name: '<Broken>', node_id: 'decide', passed: false, error: 'Execution timed out',
      baseline: {loop_version: '1', outputs: {report: {strategy: 'old'}}, state_updates: [], planned_tasks: []},
      candidate: null, diff: {changed: false}, assertions: [],
    }],
  });
  assert.match(errHtml, /&lt;Draft&gt;[\s\S]*?&lt;Broken&gt;[\s\S]*?未完成回放[\s\S]*?Execution timed out/);
  assert.doesNotMatch(errHtml, /<Broken>|is-removed/);

  // Paired A/B run comparison: fixes, regressions, sandbox file diffs, and threshold-only criteria change
  const runA = {
    id: 'evalrun-A', loop_id: 'iter-opt', created_at: '2026-12-08 10:00',
    target: {kind: 'installed', name: '迭代寻优', version: '1'},
    results: [
      {case_id: 'c1', passed: false, candidate: {status: 'completed', outputs: {d: {a: 'old'}}, state_updates: [], planned_tasks: [], file_changes: []}},
      {case_id: 'c2', passed: true, candidate: {status: 'completed', outputs: {d: {a: 'keep'}}, state_updates: [], planned_tasks: [], file_changes: []}},
    ],
  };
  const runB = {
    id: 'evalrun-B', eval_run_id: 'evalrun-B', loop_id: 'iter-opt', created_at: '2026-12-08 10:15',
    target: {kind: 'draft', name: '迭代寻优', version: '2', revision: 3},
    baseline_run: {eval_run_id: 'evalrun-A', target: runA.target, created_at: runA.created_at},
    results: [
      {
        case_id: 'c1', case_name: 'Case 1', node_id: 'decide', passed: true, elapsed_seconds: 1.0,
        sandbox: {source: 'execution_before', file_count: 4},
        historical_baseline: {loop_version: '1', outputs: {d: {a: 'hist'}}, state_updates: [], planned_tasks: []},
        candidate: {status: 'completed', outputs: {d: {a: 'new'}}, state_updates: [], planned_tasks: [], file_changes: [{path: '/ws/note.md', kind: 'added', after_size: 42, diff: '+hello'}]},
      },
      {
        case_id: 'c2', case_name: 'Case 2', node_id: 'decide', passed: false, elapsed_seconds: 1.1,
        candidate: {status: 'completed', outputs: {d: {a: 'broken'}}, state_updates: [], planned_tasks: [], file_changes: []},
      },
    ],
  };
  const cmp = ctx.compareEvalRuns(runB, runA);
  assert.equal(cmp.summary.fixed, 1);
  assert.equal(cmp.summary.regressed, 1);
  ctx.runA = runA;
  ctx.runB = runB;
  vm.runInContext('evalState.evalRuns = [runB, runA]; evalState.compareBaselineId = "evalrun-A"; evalState.baselineRunCache["evalrun-A"] = runA;', ctx);
  const abHtml = ctx.evalResultsHTML(runB);
  for (const text of ['默认配对基线', '✓ 已修复', '✕ 退化', '沙盒还原 4 文件', '本地文件变更（沙盒捕获 1 项）', '查看当时历史线上参考']) {
    assert.ok(abHtml.includes(text), text);
  }

  // Threshold-only criteria change is NOT flagged as regressed
  const threshA = {id: 'evalrun-TA', loop_id: 'iter-opt', created_at: '2026-12-08 11:00', target: {kind: 'draft', name: '迭代寻优', version: '2', revision: 1}, results: [{case_id: 'ct1', passed: true, assertions_spec: [{message: 'score >= 0.8', test: {op: 'ge'}}], candidate: {status: 'completed', outputs: {score: 0.9}, state_updates: [], planned_tasks: [], file_changes: []}}]};
  const threshB = {id: 'evalrun-TB', eval_run_id: 'evalrun-TB', loop_id: 'iter-opt', created_at: '2026-12-08 11:05', target: threshA.target, baseline_run: {eval_run_id: 'evalrun-TA', target: threshA.target}, results: [{case_id: 'ct1', case_name: 'Threshold Case', node_id: 'decide', passed: false, baseline_passed: false, regression: 'still_fail', assertions_changed: true, assertions_spec: [{message: 'score >= 0.95', test: {op: 'ge'}}], sandbox: {source: 'paired_baseline', file_count: 1}, candidate: {status: 'completed', outputs: {score: 0.9}, state_updates: [], planned_tasks: [], file_changes: []}}]};
  const threshCmp = ctx.compareEvalRuns(threshB, threshA);
  assert.equal(threshCmp.summary.regressed, 0);
  assert.equal(threshCmp.summary.assertions_changed, 1);
  ctx.threshA = threshA;
  ctx.threshB = threshB;
  vm.runInContext('evalState.evalRuns = [threshB, threshA]; evalState.compareBaselineId = "evalrun-TA"; evalState.baselineRunCache["evalrun-TA"] = threshA;', ctx);
  const threshHtml = ctx.evalResultsHTML(threshB);
  assert.match(threshHtml, /复用基线沙盒 1 文件[\s\S]*?验收标准已变/);
  assert.doesNotMatch(threshHtml, /✕ 退化/);
});
