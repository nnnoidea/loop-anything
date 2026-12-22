'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[c]));

function createReaderContext(extra = {}) {
  const fields = new Map();
  const field = id => {
    if (!fields.has(id)) {
      fields.set(id, {
        id, innerHTML: '', textContent: '', hidden: false,
        addEventListener() {}, parentElement: {after() {}},
      });
    }
    return fields.get(id);
  };
  const ctx = vm.createContext({
    URL,
    atob,
    TextDecoder,
    structuredClone,
    location: {origin: 'http://127.0.0.1:8769'},
    document: {createElement: () => ({}), querySelector: () => ({append() {}}), addEventListener() {}},
    window: {addEventListener() {}, scrollTo() {}, matchMedia: () => ({matches: false})},
    history: {pushState() {}, replaceState() {}},
    $: field,
    esc,
    pretty: v => JSON.stringify(v, null, 2),
    randomKey: () => 'fixtureNonce',
    kindNames: {agent: 'Agent', command: '脚本'},
    labels: {completed: '已完成'},
    chosenImplementation: (item, id) => item.implementations[id]?.options?.[item.implementations[id].default],
    implementationOptions: entry => (entry?.kind ? {default: entry} : entry?.options || entry || {}),
    defaultImplementation: entry => (entry?.kind ? 'default' : entry?.default || 'manual'),
    toast() {},
    ...extra,
  });
  for (const name of ['library', 'loop_graph', 'lifecycle', 'navigation', 'shared_resources']) {
    vm.runInContext(fs.readFileSync(`loop_anything/web/${name}.js`, 'utf8'), ctx);
  }
  const authoringReader = fs.readFileSync('loop_anything/web/authoring.js', 'utf8').split('const taskContextDialog=')[0];
  vm.runInContext(authoringReader, ctx);
  return {ctx, field, run: code => vm.runInContext(code, ctx)};
}

test('routes round-trip versions, tabs, draft/Run identities, and navigate read-only without invoking authoring saves', async () => {
  const {ctx, run} = createReaderContext();
  for (const route of [
    {type: 'needs'}, {type: 'needs', id: '项目/一'}, {type: 'goals', id: '项目/一', need: 'need-A'},
    {type: 'timelines'}, {type: 'timelines', tag: '基线对比'}, {type: 'timeline', id: '工作/一'},
    {type: 'companion', id: '伴随/一'}, {type: 'companion', id: '伴随/一', tab: 'tasks', q: '20261101', f: 'latest'},
    {type: 'companion', id: '伴随/一', round: 'stage-2'}, {type: 'companion', id: '伴随/一', track: 'scale_1m', lane: 'stage-2-lane-1'},
    {type: 'compare'}, {type: 'compare', tag: '基线对比'}, {type: 'compare', loopId: 'iter-opt'}, {type: 'compare', timelines: ['t1', 't2']},
    {type: 'run-list'}, {type: 'monitors'}, {type: 'schedules'}, {type: 'communication', tab: 'requests'},
    {type: 'catalog'}, {type: 'loop', key: '版本@1/a <b>', tab: 'prepare'},
    {type: 'editor', id: 'draft-1'}, {type: 'editor', id: 'draft-1', tab: 'review', tag: '核心决策'},
    {type: 'editor', id: 'draft-1', node: '训练/一', implementation: '远端/a'}, {type: 'run', id: 'run-1'},
  ]) {
    assert.deepEqual(JSON.parse(run(`JSON.stringify(parseRoute(routeHash(${JSON.stringify(route)})))`)), route);
  }
  assert.equal(run("parseRoute('#run-legacy').type"), 'home');
  assert.equal(run("parseRoute('#settings/schedules').type"), 'schedules');
  assert.equal(run("parseRoute('#loop/a').tab"), 'overview');

  // Read-only node selection keeps overview without saving or recreating iframe
  ctx.editor = {routeId: 'draft-side', revision: 3, loop_definition: {nodes: {work: {}}}};
  ctx.editorPage = {querySelector: () => ({scrollTop: 10, focus() {}})};
  ctx.page = 'editor';
  ctx.editSelection = null;
  ctx.runViewRequest = null;
  ctx.renderProperties = () => {};
  ctx.updateNavigationUI = () => {};
  ctx.saveEditor = () => { throw new Error('Reading must not save'); };
  ctx.renderEditor = () => { throw new Error('Reading must not recreate iframe'); };
  const before = JSON.stringify(ctx.editor);
  run("activeRoute = {type:'editor', id:'draft-side'}");
  assert.equal(await run("navigateTo({type:'editor', id:'draft-side', node:'work', implementation:'one'})"), true);
  assert.equal(run('activeRoute.implementation'), 'one');
  assert.equal(run('editSelection.node'), 'work');
  assert.equal(await run("navigateTo({type:'editor', id:'draft-side'})"), true);
  assert.equal(run('editSelection'), null);
  assert.equal(JSON.stringify(ctx.editor), before);

  // Direct goals & needs route navigation
  const visited = [];
  ctx.showPage = () => {};
  ctx.showGoals = async r => visited.push(['goals', r]);
  ctx.showNeedsBoard = async r => visited.push(['needs', r]);
  assert.equal(await run("navigateTo({type:'goals', id:'rel-12'})"), true);
  assert.equal(run('page'), 'goals');
  assert.equal(await run("navigateTo({type:'needs', id:'rel-12'})"), true);
  assert.equal(run('page'), 'needs');
  assert.deepEqual(visited.map(v => v[0]), ['goals', 'needs']);
});

test('library cards, execution placement badges, task snapshot precedence, and handbook/Skill views escape prose without mutation', () => {
  const {ctx, run} = createReaderContext();
  assert.match(run("libraryCard({key:'x',loop_definition:{id:'x',version:'1',nodes:{a:{},b:{}}},implementations:{a:{options:{default:{kind:'agent'}},default:'default'}}},{caseCount:2,lastRun:{summary:{passed:2,total:2}}})"), /2 条回归用例 · 最近评测 2\/2 通过/);
  assert.match(run("libraryCard({key:'x',loop_definition:{id:'x',version:'1',nodes:{a:{},b:{}}},implementations:{a:{options:{default:{kind:'agent'}},default:'default'}}})"), /部分实现/);
  assert.match(run("checkHTML({checks:[{kind:'runtime',status:'unknown'}]})"), /未验证/);
  assert.doesNotMatch(run("checkHTML({checks:[{kind:'runtime',status:'unknown'}]})"), /保证运行成功。<\/strong>/);

  const escapedCard = run("libraryCard({key:'<script>',loop_definition:{name:'<img onerror=x>',version:'1',guide:{purpose:'<script>x</script>'},nodes:{}},implementations:{}})");
  assert.doesNotMatch(escapedCard, /<script>/);
  assert.match(escapedCard, /&lt;script&gt;/);

  assert.match(run("executionLabel({kind:'agent',command:['run'],simulation:'example'})"), /仍执行命令/);
  assert.match(run("executionLabel({kind:'agent',simulation:'example'})"), /等待外部提交/);
  assert.match(run("executionLabel({kind:'agent',command:['codex'],executor:'worker-2'})"), /执行端 worker-2/);
  assert.match(run("executionLabel({kind:'agent',dispatch:{location:'group',agent_id:'papers'}})"), /团队具名 Agent papers/);
  assert.match(run("executionLabel({kind:'agent',dispatch:{location:'local',agent_id:'papers'}})"), /本服务具名 Agent/);
  assert.match(run("executionLabel({kind:'command',command:['script']})"), /平台所在机器/);
  assert.match(run("fallbackSummary({loop_definition:{nodes:{repair:{}}},implementations:{repair:{options:{default:{kind:'agent',dispatch:{location:'group',agent_id:'papers'}}},default:'default'}}},'repair')"), /接单后执行/);

  const item = {settings: {bindings: {work: 'script'}}, implementations: {work: {default: 'script', options: {script: {kind: 'command'}, reason: {kind: 'agent', agent_cli: 'codex'}}}}};
  const task = {spec: {node: 'work', implementation: 'reason'}};
  assert.equal(ctx.taskImplementation(item, task).kind, 'agent');
  assert.equal(ctx.taskImplementation(item, task, {implementation: {kind: 'external'}}).kind, 'external');
  task.spec.implementation = null;
  assert.equal(ctx.taskImplementation(item, task).kind, 'command');
  item.settings.bindings.work = null;
  assert.equal(ctx.taskImplementation(item, task), null);

  const hand = {name: 'Loop 手册', instructions: '<b>启动与后续任务</b>'};
  const skill = {name: '专业方法', content: '<b>证据分析</b>'};
  assert.match(ctx.docView('Loop', hand), /&lt;b&gt;启动与后续任务&lt;\/b&gt;/);
  assert.match(ctx.docView('Skill', skill), /<pre>&lt;b&gt;证据分析&lt;\/b&gt;<\/pre>/);
  assert.equal(hand.instructions, '<b>启动与后续任务</b>');
  assert.equal(skill.content, '<b>证据分析</b>');
});

test('definition relationships distinguish repeat planning, data dependencies, explicit fallback overrides, and declared input sources', () => {
  const {ctx, run} = createReaderContext();
  const bp = {
    schema_version: 2, entry: 'start',
    nodes: {start: {plan_nodes: ['work']}, work: {}, judge: {plan_nodes: ['work', 'judge', 'end']}, end: {}, freeAgent: {}},
    plans: {batch: {steps: {work: {node: 'work'}, judge: {node: 'judge', inputs: {value: {from: 'work', port: 'result'}}}}}},
  };
  const before = JSON.stringify(bp);
  const edges = JSON.parse(run(`JSON.stringify(loopRelationships(${before}))`));
  assert.ok(edges.some(e => e.from === 'work' && e.to === 'judge' && e.kind === 'dependency' && !e.repeats));
  assert.ok(edges.some(e => e.from === 'judge' && e.to === 'work' && e.repeats));
  assert.ok(edges.some(e => e.from === 'judge' && e.to === 'judge' && e.repeats));
  assert.ok(edges.some(e => e.from === 'judge' && e.to === 'end' && !e.repeats));
  assert.ok(!edges.some(e => e.from === 'end' || e.from === 'freeAgent'));
  assert.equal(JSON.stringify(bp), before);

  const recBp = {schema_version: 2, entry: 'start', fallback_node: 'recover', nodes: {start: {plan_nodes: ['work']}, work: {}, recover: {}}, plans: {}};
  const recJson = JSON.stringify(recBp);
  assert.deepEqual(JSON.parse(run(`JSON.stringify(loopRelationships(${recJson}))`)).filter(e => e.kind === 'recovery').map(e => [e.from, e.to]), [['start', 'recover'], ['work', 'recover']]);
  assert.ok(!JSON.parse(run(`JSON.stringify(loopRelationships(${recJson}, null))`)).some(e => e.kind === 'recovery'));
  for (const fb of [null, undefined, 'toString']) {
    const rels = ctx.loopRelationships({...recBp, fallback_node: fb, nodes: {start: {}, null: {}, undefined: {}}});
    assert.ok(!Array.from(rels).some(e => e.kind === 'recovery'));
  }

  const inputBp = {
    entry: 'init', nodes: {init: {inputs: {}}, data: {inputs: {}, outputs: {dataset: {}}}, predict: {inputs: {dataset: {}, checkpoint: {}, zero: {}, flag: {}}, outputs: {}}},
    plans: {experiment: {steps: {data: {node: 'data'}, predict: {node: 'predict', inputs: {dataset: {from: 'data', port: 'dataset'}, zero: {literal: 0}, flag: {literal: false}}}}}},
  };
  const rows = JSON.parse(run(`JSON.stringify(nodeInputRows(${JSON.stringify(inputBp)}, 'predict'))`));
  assert.deepEqual(rows.filter(r => r.missing).map(r => r.port), ['checkpoint']);
  assert.equal(rows[0].text, 'data / dataset');
  delete inputBp.plans.experiment.steps.data;
  assert.ok(JSON.parse(run(`JSON.stringify(nodeInputRows(${JSON.stringify(inputBp)}, 'predict'))`)).find(r => r.port === 'dataset').missing);
});

test('authored overview renders UTF-8 flow HTML in CSP-locked opaque sandbox, falls back to entry-first node list, and validates flow_bridge messages', () => {
  const {ctx, run} = createReaderContext();
  const flowHtml = `<html data-theme="paper"><head><meta http-equiv="Content-Security-Policy" content="script-src 'sha256-OLD'"></head><body><h1>研究流程</h1><script>parent.document.body.remove()</script></body></html>`;
  const item = {
    loop_definition: {nodes: {'n"<': {label: '</script><script>alert(1)</script>'}}},
    assets: [{path: 'docs/flow.html', base64: Buffer.from(flowHtml).toString('base64')}],
  };
  const before = JSON.stringify(item);
  ctx.location.origin = 'http://[::1]:9000';
  const rendered = ctx.overviewFlowHTML(item);
  ctx.location.origin = 'http://127.0.0.1:8769';
  assert.match(rendered, /title="Loop 整体流程图"[\s\S]*?sandbox="allow-scripts"/);
  assert.doesNotMatch(rendered, /allow-same-origin|allow-top-navigation|sha256-OLD|script-src &#39;unsafe-inline&#39;|<script>/);
  assert.match(rendered, /script-src &#39;nonce-fixtureNonce&#39;[\s\S]*?connect-src &#39;none&#39;/);
  assert.match(rendered, /script nonce=&quot;fixtureNonce&quot; src=&quot;http:\/\/\[::1\]:9000\/flow_bridge\.js/);
  assert.match(rendered, /data-theme=&quot;paper&quot;[\s\S]*?研究流程/);
  assert.equal(JSON.stringify(item), before);

  // Empty, missing-diagram (entry-first order), and corrupt-diagram fallbacks
  assert.match(ctx.overviewFlowHTML({assets: []}), /这个 Loop 还没有节点/);
  const noFlow = ctx.overviewFlowHTML({loop_definition: {entry: 'first', nodes: {other: {label: 'Other'}, first: {label: '<Entry>', description: '准备数据'}}}});
  assert.ok(noFlow.indexOf('data-editor-node="first"') < noFlow.indexOf('data-editor-node="other"'));
  assert.match(noFlow, /尚未绘制整体流程图[\s\S]*?&lt;Entry&gt;[\s\S]*?准备数据/);
  const corrupt = ctx.overviewFlowHTML({loop_definition: {nodes: {work: {label: '分析结果'}}}, assets: [{path: 'docs/flow.html', base64: '!!!'}]});
  assert.match(corrupt, /整体流程图无法读取[\s\S]*?data-editor-node="work"/);

  // Parent message validators
  const sender = {};
  const frame = {contentWindow: sender};
  for (const [source, data, expected] of [
    [sender, {type: 'loop-node-select', node: 'real'}, 'real'],
    [{}, {type: 'loop-node-select', node: 'real'}, null],
    [sender, {type: 'loop-node-select', node: 'missing'}, null],
    [sender, {type: 'loop-node-select', node: '__proto__'}, null],
    [sender, null, null],
  ]) {
    assert.equal(ctx.overviewNodeMessage({source, data}, frame, {real: {}}), expected);
  }
  for (const [source, data, expected] of [
    [sender, {type: 'loop-overview-height', height: 1200}, 1200],
    [sender, {type: 'loop-overview-height', height: 200000}, 100000],
    [sender, {type: 'loop-overview-height', height: 1.5}, null],
    [sender, {type: 'loop-overview-height', height: 0}, null],
    [{}, {type: 'loop-overview-height', height: 1200}, null],
  ]) {
    assert.equal(ctx.overviewHeightMessage({source, data}, frame), expected);
  }

  // flow_bridge.js inside sandbox
  const make = attrs => ({attrs: {...attrs}, events: {}, getAttribute(k) { return this.attrs[k] ?? null; }, setAttribute(k, v) { this.attrs[k] = v; }, addEventListener(k, v) { this.events[k] = v; }, closest: () => null});
  const els = [make({'data-key': '训练'}), make({'data-key': '重复'}), make({'data-key': '结束'}), make({'data-loop-node': 'b', 'data-key': '重复'}), make({'data-loop-node': 'missing', 'data-key': '训练'})];
  const sent = [], handlers = {}, parent = {postMessage: msg => sent.push(msg)};
  const body = {scrollHeight: 986, getBoundingClientRect: () => ({height: 986.5})};
  const sandbox = vm.createContext({
    parent,
    ResizeObserver: class { constructor(fn) { handlers.resize = fn; } observe(el) { assert.equal(el, body); } },
    document: {body, documentElement: {clientHeight: 585}, querySelectorAll: () => els, currentScript: {dataset: {nodes: JSON.stringify([['a', '训练'], ['b', '重复'], ['c', '重复']])}}},
    window: {innerHeight: 600, addEventListener: (name, fn) => { handlers[name] = fn; }},
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/flow_bridge.js', 'utf8'), sandbox);
  assert.equal(els[0].attrs['data-loop-node'], 'a');
  for (const el of [els[1], els[2], els[4]]) assert.equal(el.events.click, undefined);
  els[0].events.keydown({key: 'Enter', preventDefault() {}, stopPropagation() {}});
  els[3].events.click({preventDefault() {}, stopPropagation() {}});
  assert.deepEqual(JSON.parse(JSON.stringify(sent)), [{type: 'loop-node-select', node: 'a'}, {type: 'loop-node-select', node: 'b'}]);
  handlers.message({source: parent, data: {type: 'loop-node-selected', node: 'b'}});
  assert.equal(els[3].attrs['aria-pressed'], 'true');
  handlers.resize();
  handlers.resize();
  assert.equal(sent.length, 3);
  assert.equal(sent.at(-1).height, 1002);
});

test('lifecycle diagram and transition matrix render conditions, side effects, grouped targets, role triplets, and scoped target filtering', () => {
  const {ctx} = createReaderContext();
  const matrixCfg = {
    kind: 'external',
    lifecycle: {
      initial: 'waiting',
      transitions: [
        {from: 'waiting', event: 'failed', when: {path: 'attempt', op: 'lt', value: 3}, to: 'retry', parameters: {batch: 4}, notify: [{message: '<check>', route: 'chat', reply: {event: 'answer', key: 'q', schema: {type: 'object'}}}]},
        {from: 'waiting', event: 'failed', when: {path: 'attempt', op: 'gte', value: 3}, to: 'agent'},
      ],
    },
  };
  const matrixHtml = ctx.lifecycleMatrix(matrixCfg, undefined, true);
  assert.match(matrixHtml, /class="lifecycle-matrix" open/);
  for (const text of ['判断条件', '附加动作', '&lt;check&gt;', 'batch', 'answer', 'gte', '规则 2']) assert.ok(matrixHtml.includes(text), text);

  const toneHtml = ctx.lifecycleDiagram({
    kind: 'external',
    lifecycle: {initial: 'waiting', transitions: [
      {from: 'waiting', event: 'progress', to: 'waiting'},
      {from: 'waiting', event: 'check_error', to: 'waiting'},
      {from: 'waiting', event: 'custom_unknown', to: 'waiting'},
      {from: 'waiting', event: 'failed', to: 'retry'},
      {from: 'waiting', event: 'failed', to: 'agent'},
    ]},
  });
  assert.equal((toneHtml.match(/data-lifecycle-to="waiting"/g) || []).length, 1);
  assert.doesNotMatch(toneHtml.split('data-rule-index="1"')[1].split('data-rule-index="2"')[0], /停止检查/);
  assert.match(toneHtml.split('data-rule-index="2"')[1].split('data-rule-index="3"')[0], /停止检查/);
  for (const text of ['tone-normal', 'tone-failure', 'tone-other', 'tone-retry', 'tone-agent']) assert.ok(toneHtml.includes(text), text);

  // Role triplets & grouped retry endpoints
  assert.equal(ctx.stateExecutionRole({kind: 'command'}, 'executing').kind, 'script');
  assert.equal(ctx.stateExecutionRole({kind: 'agent'}, 'custom_business_state').kind, 'agent');
  assert.equal(ctx.stateExecutionRole({kind: 'external'}, 'submitting').label, '提交脚本');
  assert.equal(ctx.stateExecutionRole({kind: 'external'}, 'waiting', {}, {from: 'waiting', event: 'check_error'}).label, '外部任务 / 检查暂停');
  assert.equal(ctx.stateExecutionRole({kind: 'command'}, 'agent', {fallback: '修复'}).kind, 'agent');
  assert.equal(ctx.stateExecutionRole({kind: 'command'}, 'agent', {fallback: null}).kind, 'idle');

  const groupedCfg = {
    kind: 'external',
    lifecycle: {initial: 'waiting', transitions: [
      {from: 'waiting', event: 'retry_decided', when: {op: 'le', args: [{path: 'attempt'}, 2]}, to: 'retry', parameters: {batch: 4}},
      {from: 'waiting', event: 'retry_decided', when: {op: 'ge', args: [{path: 'attempt'}, 3]}, to: 'retry', parameters: {batch: 1}, notify: [{message: '<check>'}]},
      {from: 'waiting', event: 'needs_help', to: 'agent'},
    ]},
  };
  const groupedHtml = ctx.lifecycleDiagram(groupedCfg, undefined, {taskLabel: '训练模型', fallback: '运行修复'});
  assert.equal((groupedHtml.match(/data-lifecycle-to="retry"/g) || []).length, 1);
  assert.match(groupedHtml, /执行次数（从 1 开始）≤2[\s\S]*?规则 2[\s\S]*?执行次数（从 1 开始）≥3[\s\S]*?兜底节点“运行修复”/);
  assert.match(ctx.transitionConditionHTML({when: false}), /始终不成立/);
  assert.match(ctx.transitionConditionHTML({when: {op: 'unknown', args: ['<value>']}}), /unknown[\s\S]*?&lt;value&gt;/);

  // Scoped target filtering
  const groups = [['agent', 2, 'agent'], ['retry', 1, 'retry'], ['agent', 1, 'agent'], ['fault', 1, 'failure'], ['completed', 1, 'normal']].map(([to, count, tones]) => ({dataset: {lifecycleGroupTo: to, ruleCount: String(count), ruleTones: tones}, hidden: false}));
  const phases = [groups.slice(0, 2), groups.slice(2, 4), groups.slice(4)].map(items => ({hidden: false, querySelectorAll: () => items}));
  const rows = ['agent', 'agent', 'retry', 'agent', 'fault', 'completed'].map(to => ({dataset: {lifecycleRowTo: to}, hidden: false}));
  const extras = ['retry', 'agent'].map(to => ({dataset: {lifecycleExtraTarget: to}, hidden: false}));
  const legend = ['agent', 'retry', 'failure', 'normal'].map(tone => ({dataset: {lifecycleTone: tone}, hidden: false}));
  const count = {}, matrixCount = {};
  const filterRoot = {
    dataset: {totalRules: '6'},
    querySelectorAll: sel => (sel === '[data-lifecycle-group-to]' ? groups : sel === '[data-lifecycle-tone]' ? legend : phases),
    querySelector: () => count,
    closest: () => ({querySelectorAll: sel => (sel === '[data-lifecycle-row-to]' ? rows : extras), querySelector: () => matrixCount}),
  };
  ctx.filterLifecycleTargets(filterRoot, 'agent');
  assert.deepEqual(groups.map(g => g.hidden), [false, true, false, true, true]);
  assert.equal(matrixCount.textContent, '3 / 6');
  ctx.filterLifecycleTargets(filterRoot, '');
  assert.equal(matrixCount.textContent, '6');
});

test('node state inspector and axes separate incoming/outgoing task creation, script vs flow-agent advancement, and candidate rules', () => {
  const {ctx} = createReaderContext();
  const item = {
    loop_definition: {
      schema_version: 2, entry: 'a', fallback_node: 'repair',
      nodes: {a: {label: '入口', plan_nodes: ['b']}, b: {label: '工作', plan_nodes: ['b'], routes: [{id: 'again', event: 'completed', plan: 'down', when: {eq: [1, 1]}}]}, c: {label: '下游'}, repair: {}},
      plans: {down: {steps: {b: {node: 'b'}, c: {node: 'c', after: ['b']}}}},
    },
    implementations: {},
  };
  const stateHtml = ctx.nodeStateHTML(item, 'b', {kind: 'external', lifecycle: {initial: 'waiting', transitions: []}});
  for (const text of ['转入本节点', '从本节点转出', '入口 → 工作', '工作 → 下游', '工作 → repair', '创建新 Task']) assert.ok(stateHtml.includes(text), text);
  item.settings = {fallback_node: null};
  assert.doesNotMatch(ctx.nodeStateHTML(item, 'b', {kind: 'command'}), /工作 → repair/);

  // Same-node scheduling is an outgoing relation, not an internal retry
  const sameHtml = ctx.nodeStateHTML({loop_definition: {schema_version: 2, nodes: {work: {plan_nodes: ['work']}}, plans: {}}, implementations: {}}, 'work');
  assert.doesNotMatch(sameHtml.split('<section class="state-internal"')[1].split('<section class="state-direction"')[0], /创建新 Task/);
  assert.match(sameHtml, /再次安排同一节点，创建新 Task/);

  // Script executor with built-in flow Agent advancement
  const flowItem = {loop_definition: {schema_version: 2, nodes: {work: {routes: [{id: 'judge', event: 'completed', flow_agent: true, when: false}], plan_nodes: ['target']}, target: {}}, plans: {}}, implementations: {work: {options: {default: {kind: 'command'}}, default: 'default'}, target: {options: {default: {kind: 'agent'}}, default: 'default'}}};
  const axesHtml = ctx.nodeAxesHTML(flowItem, 'work', {kind: 'command', executor: 'worker-A'}, '等待中');
  for (const text of ['executor-command', '运行：脚本 · worker-A', 'advancement-agent', '推进：流程 Agent', '状态：等待中']) assert.ok(axesHtml.includes(text), text);
  assert.match(ctx.nodeStateHTML(flowItem, 'work', {kind: 'command'}), /内置流程 Agent[\s\S]*?由 Agent 选择[\s\S]*?始终不成立/);

  // Candidate inspector inspects non-default candidate without mutating default
  const inspected = {
    loop_definition: {schema_version: 2, nodes: {a: {label: '前置', plan_nodes: ['work']}, work: {label: '工作', plan_nodes: ['next']}, next: {}}, plans: {}},
    implementations: {work: {default: 'standard', options: {
      standard: {kind: 'command', lifecycle: {initial: 'executing', transitions: [{from: 'executing', event: 'completed', to: 'completed'}]}},
      remote: {kind: 'external', lifecycle: {initial: 'waiting', transitions: [{from: 'waiting', event: 'failed', when: {path: 'attempt', op: 'lt', value: 3}, to: 'retry', parameters: {batch: 9}, notify: [{message: 'need repair'}]}]}},
    }}},
  };
  const inspectorHtml = ctx.nodeStateInspectorHTML(inspected, 'work', 'remote');
  for (const text of ['<strong>remote</strong>', '前置 → 工作', '工作 → next', 'batch', 'need repair']) assert.ok(inspectorHtml.includes(text), text);
  assert.equal(inspected.implementations.work.default, 'standard');
  assert.match(ctx.nodeStateInspectorHTML(inspected, 'next'), /尚未配置实现/);
});

test('loadReader fetches installed or archived Loops read-only and node/candidate inspectors render contracts without edit inputs', async () => {
  const calls = [];
  const loop = {key: 'pkg-one', package_key: 'pkg-one', loop_definition: {nodes: {}}, implementations: {}};
  const assets = [{path: 'docs/flow.html', base64: 'Zmxvdw=='}];
  const models = {default: 'gpt-6.1-sol', nodes: {}};
  const {ctx, field} = createReaderContext({
    catalog: [], // even when hidden/archived from catalog, loadReader resolves cleanly
    platformCall: async (tool, args) => {
      calls.push([tool, args]);
      return tool === 'loop_config' && args.action === 'read_models' ? models : {loop};
    },
    api: async (path, args) => {
      calls.push([path, args]);
      return {document: {checks: {}}, assets};
    },
  });
  const editorSrc = fs.readFileSync('loop_anything/web/editor.js', 'utf8');
  vm.runInContext(editorSrc.slice(editorSrc.indexOf('async function loadReader('), editorSrc.indexOf('function readerIdentity(')), ctx);
  const loaded = await ctx.loadReader('pkg-one');
  assert.equal(loaded.installedKey, 'pkg-one');
  assert.equal(loaded.assets, assets);
  assert.equal(loaded.models, models);
  assert.deepEqual(calls.map(c => c[0]), ['read_loop', 'packages/read', 'loop_config']);
  assert.equal(loop.installedKey, undefined);

  // Node introduction renders user purpose before expandable executor instructions
  const appSrc = fs.readFileSync('loop_anything/web/app.js', 'utf8');
  vm.runInContext(appSrc.slice(appSrc.indexOf('function nodePurposeHTML('), appSrc.indexOf('const randomKey')), ctx);
  ctx.nodeSignalsHTML = () => '';
  ctx.editor = {
    loop_definition: {nodes: {init: {label: 'Prepare', description: '准备本轮工作。', instructions: '完整 <执行指令>', inputs: {}, outputs: {}, skills: [{name: 'Method', content: '完整方法'}]}}},
    implementations: {},
  };
  ctx.editSelection = {node: 'init'};
  ctx.activeRoute = {};
  ctx.renderAuthorProperties();
  const propHtml = field('editor-properties').innerHTML;
  assert.ok(propHtml.indexOf('职责与目的') < propHtml.indexOf('输入契约'));
  assert.match(propHtml, /准备本轮工作。[\s\S]*?<details class="reader-detail" ><summary>给执行者的说明<\/summary><pre>完整 &lt;执行指令&gt;<\/pre>[\s\S]*?完整方法/);

  // Candidate reading & Loop call child Run link without edit controls
  ctx.promptDefaults = {task: 'default context'};
  const candHtml = ctx.readerCandidateHTML(
    {loop_definition: {nodes: {n: {}}}, implementations: {n: {default: 'one'}}, assets: []},
    'n', 'one',
    {kind: 'agent', executor: 'worker-demo', command: ['codex', 'exec', '{{prompt}}'], resume_command: ['codex', 'resume', '{{session_id}}'], prompt: 'Business instructions', parameter_schema: {type: 'object', properties: {x: {type: ['string', 'null']}}}, lifecycle: {initial: 'running', transitions: [{from: 'running', event: 'failed', when: {path: 'attempt', op: 'lt', value: 2}, to: 'retry', parameters: {batch: 2}}]}},
  );
  for (const text of ['worker-demo', 'codex', 'resume', 'Business instructions', '完整实现配置', 'batch']) assert.ok(candHtml.includes(text), text);
  assert.doesNotMatch(candHtml, /<input|<textarea|<select|data-reader-default/);

  const loopCallImpl = {kind: 'loop', loop: {key: 'installed-child', inputs: {x: {$: 'inputs.source'}}, result: {outputs: {y: {$: 'records.answer'}}}}};
  const loopCallHtml = ctx.readerCandidateHTML({loop_definition: {nodes: {n: {}}}, implementations: {n: {default: 'one'}}, assets: []}, 'n', 'one', loopCallImpl);
  for (const text of ['调用的 Loop', 'installed-child', 'inputs.source', 'records.answer']) assert.ok(loopCallHtml.includes(text), text);

  const wsSrc = fs.readFileSync('loop_anything/web/workspace.js', 'utf8');
  vm.runInContext(wsSrc.slice(wsSrc.indexOf('function childRunLink('), wsSrc.indexOf('function taskDetails(')), ctx);
  const childDetail = ctx.childRunLink({id: 'e', implementation: loopCallImpl, child_run_id: 'run-child<1>', child_status: 'completed', external_id: 'run-child<1>', status: 'waiting'});
  assert.match(childDetail, /href="#run\/run-child%3C1%3E"[\s\S]*?查看子 Run[\s\S]*?已完成/);
  assert.doesNotMatch(childDetail, /下次检查|外部任务/);
});

test('shared resources preview renders safe evidence links (dropping javascript: URLs) and referencing Loop node pills', () => {
  const {ctx} = createReaderContext();
  const previewHtml = ctx.resourcePreviewHTML({
    summary: 'Playbook <summary>',
    facts: [{label: '规律数', value: '12'}],
    sections: [{
      title: '核心经验',
      items: [
        {title: '规律 1', text: '结论 A', timeline_id: 'tl-1', link: '#work/compare?tag=base', link_label: '横向对比'},
        {title: '规律 2', text: '结论 B', link: 'https://example.invalid/doc', link_label: '外链文档'},
        {title: '恶意链接', text: '应忽略', link: 'javascript:alert(1)'},
      ],
    }],
  });
  assert.match(previewHtml, /Playbook &lt;summary&gt;/);
  assert.match(previewHtml, /href="#work\/timelines\/tl-1"[^>]*>查看来源实验 →<\/a>/);
  assert.match(previewHtml, /href="#work\/compare\?tag=base"[^>]*>横向对比<\/a>/);
  assert.match(previewHtml, /href="https:\/\/example\.invalid\/doc"[^>]*>外链文档<\/a>/);
  assert.doesNotMatch(previewHtml, /javascript:/);

  const usedByHtml = ctx.resourceUsedByHTML([{
    kind: 'installed', id: 'pkg-1', loop_id: 'iter', name: '迭代寻优 <Loop>', version: '1.2',
    nodes: [{id: 'judge', label: '分析决策'}],
  }]);
  assert.match(usedByHtml, /href="#edit\/pkg-1"[\s\S]*?迭代寻优 &lt;Loop&gt;[\s\S]*?href="#edit\/pkg-1\/node\/judge"[\s\S]*?分析决策/);
});
