'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const RunCockpit = require('../loop_anything/web/run_cockpit.js');

test('isLowerBetterMetric applies generic regex, explicit higherIsBetter hint, and user overrides', () => {
  for (const [key, expected] of [
    ['val_loss', true],
    ['error_rate', true],
    ['p99_latency_ms', true],
    ['token_cost', true],
    ['perplexity', true],
    ['accuracy', false],
    ['quality_score', false],
    ['pass_rate', false],
  ]) {
    assert.equal(RunCockpit.isLowerBetterMetric(key), expected, key);
  }
  assert.equal(RunCockpit.isLowerBetterMetric('custom_metric', {higherIsBetter: false}), true);
  assert.equal(RunCockpit.isLowerBetterMetric('val_loss', {higherIsBetter: true}), false);
  const overrides = new Map([['accuracy', true], ['val_loss', false]]);
  assert.equal(RunCockpit.isLowerBetterMetric('accuracy', {polarityOverrides: overrides}), true);
  assert.equal(RunCockpit.isLowerBetterMetric('val_loss', {polarityOverrides: overrides}), false);
});

test('computeBlastRadius computes bidirectional upstream/downstream BFS and stays cycle-safe', () => {
  const run = {
    tasks: {
      a: {id: 'a', spec: {node: 'n'}, origin: {}},
      b: {id: 'b', spec: {node: 'n'}, origin: {}},
      c: {id: 'c', spec: {node: 'n'}, origin: {}},
      d: {id: 'd', spec: {node: 'n'}, origin: {}},
    },
    task_dependencies: {b: ['a'], c: ['b'], d: ['c'], a: ['d']},
    executions: [],
  };
  const blast = RunCockpit.computeBlastRadius(run, 'b');
  assert.deepEqual(blast.upstream, ['a', 'd', 'c']);
  assert.deepEqual(blast.downstream, ['c', 'd', 'a']);
  assert.ok(blast.upstreamSet.has('a'));
  assert.ok(blast.downstreamSet.has('c'));
  assert.ok(blast.edges.length >= 3);
  assert.deepEqual(RunCockpit.computeBlastRadius(run, 'missing').downstream, []);
});

test('Scenario 1: healthy active native Run renders Mode 2, amber regression alert, bounded pulse bar, $flow_agent narrative, and Lens C chart', () => {
  const run = {
    id: 'run-healthy',
    timeline_id: 'tl-healthy',
    title: 'Active Optimization Run',
    status: 'running',
    created_by: 'alice',
    loop_definition: {
      id: 'opt', name: 'Iterative Optimizer', version: '2',
      nodes: {
        train: {label: '训练任务'},
        eval: {label: '评测打分'},
        $flow_agent: {label: '流程决策', builtin: 'flow_agent'},
      },
    },
    timeline: {
      tags: ['project:alpha'],
      owner: 'alice',
      subscription: {route: 'team-hook', preset: 'core', highlight: false, subscribed: true, label: 'Team Alerts'},
    },
    settings: {objective: 'Improve validation score'},
    charts: [{
      name: 'Primary',
      summary: '3 rounds tracked',
      series: [{label: 'quality_score', points: [[1, 0.78], [2, 0.86], [3, 0.82]]}],
    }],
    tasks: {
      r1: {id: 'r1', status: 'completed', created_at: 100, execution_id: 'e1', spec: {node: 'eval', round: '第 1 轮'}},
      r2: {id: 'r2', status: 'completed', created_at: 200, execution_id: 'e2', spec: {node: 'eval', round: '第 2 轮'}},
      r3: {id: 'r3', status: 'completed', created_at: 300, execution_id: 'e3', spec: {node: 'eval', round: '第 3 轮'}},
      f3: {id: 'f3', status: 'completed', created_at: 310, execution_id: 'ef3', spec: {node: '$flow_agent', round: '第 3 轮'}, origin: {flow_agent: {task_id: 'r3'}}},
      r4: {id: 'r4', status: 'executing', created_at: 400, execution_id: 'e4', spec: {node: 'train', round: '第 4 轮'}},
    },
    executions: [
      {id: 'e1', task_id: 'r1', node: 'eval', status: 'completed', started_at: 101, completed_at: 110, implementation: {kind: 'command'}, output_readout: [{label: 'quality_score', value: 0.78}]},
      {id: 'e2', task_id: 'r2', node: 'eval', status: 'completed', started_at: 201, completed_at: 210, implementation: {kind: 'command'}, output_readout: [{label: 'quality_score', value: 0.86}]},
      {id: 'e3', task_id: 'r3', node: 'eval', status: 'completed', started_at: 301, completed_at: 310, implementation: {kind: 'command'}, output_readout: [{label: 'quality_score', value: 0.82}]},
      {id: 'ef3', task_id: 'f3', node: '$flow_agent', status: 'completed', started_at: 311, completed_at: 315, implementation: {kind: 'agent'}, decision_summary: {conclusion: '第 3 轮回撤，切回第 2 轮基线微调', next_step: '启动第 4 轮稳健实验', rationale: '学习率过大导致震荡'}},
      {id: 'e4', task_id: 'r4', node: 'train', status: 'executing', started_at: 401, activity_progress_at: 430, activity_progress: {step: 6, total: 10, phase: 'training'}, implementation: {kind: 'command'}},
    ],
    hook_firings: [],
  };

  const model = RunCockpit.adaptRunToCockpit(run, {nowSec: 450});
  assert.equal(model.mode, 'healthy_running');
  assert.equal(model.urgencyTone, 'none');
  assert.equal(model.northStar.champion.y, 0.86);
  assert.equal(model.northStar.latest.y, 0.82);
  assert.equal(model.northStar.regressed, true);
  assert.equal(model.livePulse.activeTasks.length, 1);
  assert.equal(model.livePulse.activeTasks[0].boundedProgress.percent, 60);

  const cockpitHtml = RunCockpit.renderCockpitView(model, {lens: 'cockpit'});
  assert.match(cockpitHtml, /当前最优（Champion）/);
  assert.match(cockpitHtml, /is-regressed/);
  assert.match(cockpitHtml, /较最优回撤/);
  assert.match(cockpitHtml, /role="progressbar" aria-valuenow="60"/);
  assert.match(cockpitHtml, /最近流程决策（\$flow_agent）/);
  assert.match(cockpitHtml, /第 3 轮回撤，切回第 2 轮基线微调/);
  assert.doesNotMatch(cockpitHtml, /cockpit-triage-deck/);

  // Flip polarity: lower-is-better makes 0.78 Champion instead of 0.86
  const flipped = RunCockpit.adaptRunToCockpit(run, {polarityOverrides: new Map([['quality_score', true]])});
  assert.equal(flipped.northStar.lowerBetter, true);
  assert.equal(flipped.northStar.champion.y, 0.78);

  // Lens C renders interactive SVG chart with >= 12px text and Baseline/Champion markers
  const journalHtml = RunCockpit.renderCockpitView(model, {lens: 'journal'});
  assert.match(journalHtml, /data-interactive-chart/);
  assert.match(journalHtml, /font-size="12"/);
  assert.match(journalHtml, /cockpit-chart-baseline/);
  assert.match(journalHtml, /cockpit-chart-champion-ring/);
  assert.match(journalHtml, /第 3 轮回撤，切回第 2 轮基线微调/);
});

test('Scenario 2: Mode 1 separates hard faults, held soft gates, and amber-only transient observer retries', () => {
  const baseRun = {
    id: 'run-urgent',
    timeline_id: 'tl-urgent',
    title: 'Urgent Triage Run',
    status: 'running',
    loop_definition: {
      id: 'pipe', name: 'Pipeline', version: '1',
      nodes: {
        prep: {label: '数据准备'},
        train: {label: '远端训练'},
        publish: {label: '发布汇总'},
      },
    },
    task_dependencies: {t2: ['t1'], t3: ['t2']},
    tasks: {
      t1: {id: 't1', status: 'fault', created_at: 100, execution_id: 'e1', spec: {node: 'prep', round: 'R1'}},
      t2: {id: 't2', status: 'waiting', created_at: 200, execution_id: 'e2', spec: {node: 'train', round: 'R2'}},
      t3: {id: 't3', status: 'planned', created_at: 300, spec: {node: 'publish', round: 'R2'}},
    },
    executions: [
      {
        id: 'e1', task_id: 't1', node: 'prep', status: 'fault',
        implementation: {kind: 'command'},
        failure_summary: 'RuntimeError: disk full',
        error_tail: 'File "prep.py", line 10\nRuntimeError: disk full',
      },
      {
        id: 'e2', task_id: 't2', node: 'train', status: 'waiting',
        implementation: {kind: 'external'},
        check_error_count: 2, check_error_limit: 5, wake_at: 560,
        check_error_summary: 'HTTP 503 https://api.example.com/poll',
      },
    ],
    hook_firings: [{
      id: 'pre_burn_gate:t3:r1', hook: 'pre_burn_gate', tasks: 't3',
      action: 'soft_gate', status: 'held', at: 400, expires_at: 1300,
      seconds: 900, ref: 'r-urg/gate-R2', title: '发布汇总',
      why_pivoted: '高成本任务放行前复核', recipe_diff: ['batch=64', 'lr=1e-4'],
    }],
  };

  const full = RunCockpit.adaptRunToCockpit(baseRun, {nowSec: 500});
  assert.equal(full.mode, 'needs_action');
  assert.equal(full.urgencyTone, 'danger');
  assert.equal(full.hardFaults.length, 1);
  assert.equal(full.softGates.length, 1);
  assert.equal(full.observerRetries.length, 1);
  assert.deepEqual(full.hardFaults[0].blastRadius.downstream, ['t2', 't3']);

  const html = RunCockpit.renderCockpitView(full, {lens: 'cockpit'});
  assert.match(html, /id="topic-diagnosis"/);
  assert.match(html, /RuntimeError: disk full/);
  assert.match(html, /展开栈底日志摘录/);
  assert.match(html, /受阻下游（2）/);
  assert.match(html, /data-cockpit-release-gate="pre_burn_gate:t3:r1"/);
  assert.match(html, /data-cockpit-adjust-gate="pre_burn_gate:t3:r1"/);
  assert.match(html, /data-cockpit-pause-run="run-urgent"/);
  assert.match(html, /2 \/ 5 次/);
  assert.match(html, /立即重试监控/);

  // Transient observer retry ALONE must use amber warning tone (never red danger)
  const retryOnlyRun = {
    ...baseRun,
    tasks: {t2: baseRun.tasks.t2},
    executions: [baseRun.executions[1]],
    hook_firings: [],
  };
  const retryModel = RunCockpit.adaptRunToCockpit(retryOnlyRun, {nowSec: 500});
  assert.equal(retryModel.mode, 'needs_action');
  assert.equal(retryModel.urgencyTone, 'warning');
  const retryHtml = RunCockpit.renderCockpitView(retryModel, {lens: 'cockpit'});
  assert.match(retryHtml, /cockpit-alert-card is-warning/);
  assert.doesNotMatch(retryHtml, /cockpit-alert-card is-danger/);
});

test('Scenario 3: external_push handles running step rail + Lens B sticky inspector, failed incidents, and stalled deadlines', () => {
  const topic = {
    source_kind: 'external_push',
    topic_id: 'tl-ext',
    timeline_id: 'tl-ext',
    external_key: 'ext:pipeline',
    title: 'External Pipeline',
    status: 'failed',
    stage: 'verify',
    headline: 'Checksum mismatch in verify',
    heartbeat_ttl_seconds: 1800,
    stall_deadline_at: 2000,
    can_migrate_to_loop: true,
    steps: [
      {id: 'prep', label: '准备数据', status: 'completed', summary: 'ok'},
      {id: 'verify', label: '结果校验', status: 'failed', summary: 'checksum error'},
    ],
    incidents: [{summary: 'ValueError: checksum mismatch', excerpt: 'ValueError: checksum mismatch'}],
    config: {workers: 8},
    rounds: [
      {id: 'r1', label: 'Round 1', stage: 'verify', status: 'completed', metrics: {score: 0.72}, config: {workers: 4}, summary: 'baseline'},
      {id: 'r2', label: 'Round 2', stage: 'verify', status: 'failed', metrics: {score: 0.70}, config: {workers: 8}, summary: 'oom'},
    ],
    artifacts: [{label: 'Report', path: '/shared/report.txt'}],
  };

  const model = RunCockpit.adaptRunToCockpit(topic, {nowSec: 1500});
  assert.equal(model.sourceKind, 'external_push');
  assert.equal(model.mode, 'needs_action');
  const cockpitHtml = RunCockpit.renderTopicWorkspace(topic, {lens: 'cockpit'});
  assert.match(cockpitHtml, /id="topic-diagnosis"/);
  assert.match(cockpitHtml, /ext-step-rail-card/);
  assert.match(cockpitHtml, /ext-step-node is-completed/);
  assert.match(cockpitHtml, /ext-step-node is-failed/);
  assert.match(cockpitHtml, /data-handoff-timeline="tl-ext"/);

  // Lens B renders interactive Step Rail + Sticky Step Inspector (never a fake DAG)
  const topoHtml = RunCockpit.renderTopicWorkspace(topic, {lens: 'topology', selectedStepId: 'verify'});
  assert.match(topoHtml, /cockpit-ext-topology/);
  assert.match(topoHtml, /cockpit-step-inspector/);
  assert.match(topoHtml, /结果校验/);
  assert.doesNotMatch(topoHtml, /process-canvas/);

  // Stalled status surfaces stall deadline cleanly
  const stalled = RunCockpit.adaptRunToCockpit({...topic, status: 'stalled', incidents: []});
  assert.equal(stalled.hardFaults[0].isStall, true);
  assert.match(RunCockpit.renderCockpitView(stalled, {lens: 'cockpit'}), /心跳超时停滞/);
});

test('Scenario 4: completed Run renders Mode 3 delivery, hot-update v4->v5 audit, artifact links, and Lens C auto-collapse isolating faults & cancellations', () => {
  const run = {
    id: 'run-done',
    timeline_id: 'tl-done',
    title: 'Completed Run',
    status: 'completed',
    superseded_by: 'run-next',
    timeline: {active_run_id: 'run-next'},
    completion: {reason: '达到验收目标并完成交付', at: 1800, settings_revision: 3},
    hot_updates: [{at: 1350, from_key: 'k4', to_key: 'k5', from_version: '4', to_version: '5'}],
    historical_contracts: {'hc-1': {node_id: 'eval', loop_key: 'k4', loop_version: '4', label: '旧评测'}},
    loop_definition: {
      id: 'opt', name: 'Optimizer', version: '5',
      nodes: {eval: {label: '评测'}},
    },
    charts: [{
      name: 'Score',
      series: [{label: 'score', points: [[1, 0.70], [2, 0.84], [3, 0.80], [4, 0.81]]}],
    }],
    tasks: {
      t1: {id: 't1', status: 'completed', created_at: 1100, execution_id: 'e1', spec: {node: 'eval', round: '第 1 轮'}},
      t2: {id: 't2', status: 'completed', created_at: 1200, execution_id: 'e2', spec: {node: 'eval', round: '第 2 轮'}},
      t3: {id: 't3', status: 'completed', created_at: 1300, execution_id: 'e3', spec: {node: 'eval', round: '第 3 轮'}},
      t4: {id: 't4', status: 'completed', created_at: 1400, execution_id: 'e4', spec: {node: 'eval', round: '第 4 轮'}},
      t5: {id: 't5', status: 'fault', created_at: 1500, execution_id: 'e5', spec: {node: 'eval', round: '第 5 轮'}},
      t6: {id: 't6', status: 'cancelled', created_at: 1600, cancellation_reason: '已被更优分支替代', spec: {node: 'eval', round: '第 6 轮'}},
    },
    executions: [
      {id: 'e1', task_id: 't1', node: 'eval', status: 'completed', started_at: 1100, completed_at: 1110, implementation: {kind: 'command'}, output_readout: [{label: 'score', value: 0.70}]},
      {id: 'e2', task_id: 't2', node: 'eval', status: 'completed', started_at: 1200, completed_at: 1210, implementation: {kind: 'command'}, output_readout: [{label: 'score', value: 0.84}], result_files: [{label: 'Best Report', file: {port: 'out', path: ['report'], name: 'best.md'}}]},
      {id: 'e3', task_id: 't3', node: 'eval', status: 'completed', started_at: 1300, completed_at: 1310, implementation: {kind: 'command'}, output_readout: [{label: 'score', value: 0.80}]},
      {id: 'e4', task_id: 't4', node: 'eval', status: 'completed', started_at: 1400, completed_at: 1410, implementation: {kind: 'command'}, output_readout: [{label: 'score', value: 0.81}]},
      {id: 'e5', task_id: 't5', node: 'eval', status: 'fault', started_at: 1500, completed_at: 1510, implementation: {kind: 'command'}, failure_summary: 'ConnectionError: reset'},
    ],
    hook_firings: [],
  };

  const model = RunCockpit.adaptRunToCockpit(run);
  assert.equal(model.mode, 'completed');
  assert.equal(model.livePulse.activeTasks.length, 0);

  const barHtml = RunCockpit.renderCockpitBar(model, {lens: 'cockpit'});
  assert.match(barHtml, /v4 → v5/);

  const cockpitHtml = RunCockpit.renderCockpitView(model, {lens: 'cockpit'});
  assert.match(cockpitHtml, /达到验收目标并完成交付/);
  assert.match(cockpitHtml, /版本热更新审计/);
  assert.match(cockpitHtml, /\/api\/runs\/run-done\/artifact\?/);
  assert.match(cockpitHtml, /#run\/run-next/);
  assert.doesNotMatch(cockpitHtml, /实时运行脉搏/);

  // Lens C collapses non-improving rounds (R3, R4) while keeping Champion (R2), Fault (R5), and Cancelled (R6) distinct
  const journalHtml = RunCockpit.renderCockpitView(model, {lens: 'journal'});
  assert.match(journalHtml, /cockpit-round-collapsed"[^>]*data-cockpit-round="第 3 轮"/);
  assert.match(journalHtml, /cockpit-round-collapsed"[^>]*data-cockpit-round="第 4 轮"/);
  assert.match(journalHtml, /cockpit-round-card is-engineering_fault" data-cockpit-round="第 5 轮"/);
  assert.match(journalHtml, /cockpit-round-card is-cancelled" data-cockpit-round="第 6 轮"/);
  assert.match(journalHtml, /已被更优分支替代/);
  assert.match(journalHtml, /Loop 热更新 v4 → v5/);
});

test('Scenario 5: zero-metric and single-metric Runs enforce strict 0px collapse and no fake Champion', () => {
  const zeroRun = {
    id: 'run-zero',
    title: 'Zero Metric Run',
    status: 'running',
    loop_definition: {id: 'z', name: 'Simple', version: '1', nodes: {step: {label: '执行'}}},
    tasks: {t1: {id: 't1', status: 'executing', created_at: 100, execution_id: 'e1', spec: {node: 'step'}}},
    executions: [{id: 'e1', task_id: 't1', node: 'step', status: 'executing', started_at: 100, implementation: {kind: 'command'}, output_readout: []}],
    charts: [],
    hook_firings: [],
  };
  const zeroModel = RunCockpit.adaptRunToCockpit(zeroRun);
  assert.equal(zeroModel.northStar, null);
  const zeroCockpit = RunCockpit.renderCockpitView(zeroModel, {lens: 'cockpit'});
  assert.doesNotMatch(zeroCockpit, /cockpit-northstar/);
  assert.doesNotMatch(zeroCockpit, /cockpit-decision-card/);
  assert.doesNotMatch(zeroCockpit, /role="progressbar"/);
  assert.doesNotMatch(RunCockpit.renderCockpitView(zeroModel, {lens: 'journal'}), /data-interactive-chart/);

  // Single numeric point shows ONLY 最新读数 (no Champion or delta)
  const singleRun = {
    ...zeroRun,
    charts: [{name: 'M', series: [{label: 'score', points: [[1, 0.91]]}]}],
  };
  const singleModel = RunCockpit.adaptRunToCockpit(singleRun);
  assert.equal(singleModel.northStar.singlePoint, true);
  const singleHtml = RunCockpit.renderCockpitView(singleModel, {lens: 'cockpit'});
  assert.match(singleHtml, /最新读数/);
  assert.doesNotMatch(singleHtml, /当前最优（Champion）/);
});

test('XSS escaping and idempotent bindCockpit prevent injection and duplicate listeners across polls', async () => {
  const evil = '<img src=x onerror=alert(1)><script>evil()</script>';
  const run = {
    id: 'run-xss',
    timeline_id: 'tl-xss',
    title: evil,
    status: 'running',
    loop_definition: {id: 'x', name: evil, version: '1', nodes: {n: {label: evil}}},
    tasks: {t1: {id: 't1', status: 'fault', execution_id: 'e1', spec: {node: 'n', round: evil}}},
    executions: [{id: 'e1', task_id: 't1', node: 'n', status: 'fault', implementation: {kind: 'command'}, failure_summary: evil, error_tail: evil}],
    hook_firings: [{id: 'g1', action: 'soft_gate', status: 'held', tasks: 't1', title: evil, why_pivoted: evil, recipe_diff: [evil]}],
  };
  const html = RunCockpit.renderTopicWorkspace(run, {lens: 'cockpit', showSubscription: true});
  assert.doesNotMatch(html, /<script>|<img src=x/);
  assert.match(html, /&lt;img src=x onerror=alert\(1\)&gt;/);

  // Idempotent bindCockpit attaches once AND refreshes handlers on persistent root elements
  const listeners = new Map();
  const root = {
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
  };
  let lensClicks = 0, lastLens = '', handlerVersion = 0;
  assert.equal(RunCockpit.bindCockpit(root, {onLensChange: l => { lensClicks++; lastLens = l; handlerVersion = 1; }}), true);
  assert.equal(RunCockpit.bindCockpit(root, {onLensChange: l => { lensClicks++; lastLens = l; handlerVersion = 2; }}), false);
  assert.equal(listeners.get('click').length, 1);

  await listeners.get('click')[0]({
    target: {closest: () => ({dataset: {cockpitLens: 'journal'}})},
  });
  assert.equal(lensClicks, 1);
  assert.equal(lastLens, 'journal');
  assert.equal(handlerVersion, 2);

  // parseGateParameters & validateGateSubmission
  assert.deepEqual(RunCockpit.parseGateParameters('max_workers=4\nretries=2\nflag=true'), {max_workers: 4, retries: 2, flag: true});
  assert.deepEqual(RunCockpit.parseGateParameters('{"max_workers": 8}'), {max_workers: 8});
  assert.throws(() => RunCockpit.validateGateSubmission('', false), /请至少输入一项/);
  assert.deepEqual(RunCockpit.validateGateSubmission('', true), {});
});

test('Regression: subscribed=false authoritative, Run-scoped polarity, primary_metric preference, agent_tasks Mode 1, manual pause gate, and Lens C safety', () => {
  // 1. Authoritative subscribed: false even when route is non-empty; unsafe extRef scheme blocked
  const barModel = RunCockpit.adaptRunToCockpit({
    id: 'run-sub',
    timeline_id: 'tl-sub',
    title: 'Sub Check',
    status: 'running',
    loop_definition: {id: 's', name: 'S', version: '1', nodes: {}},
    timeline: {
      external_ref: {label: 'Bad', url: 'javascript:alert(1)'},
      subscription: {route: 'deleted-outlet', subscribed: false, label: 'deleted-outlet'},
    },
    tasks: {}, executions: [], hook_firings: [],
  });
  const barHtml = RunCockpit.renderCockpitBar(barModel, {lens: 'cockpit', showSubscription: true});
  assert.match(barHtml, /🔕 通知订阅/);
  assert.doesNotMatch(barHtml, /is-subscribed|javascript:/);

  // 2. Run-scoped polarity flip (including when higher_is_better disagrees with metric name)
  const extPm = {
    source_kind: 'external_push',
    timeline_id: 'tl-pm',
    title: 'PM Topic',
    status: 'running',
    primary_metric: {name: 'error_score', value: 0.9, higher_is_better: true},
    charts: [{name: 'Secondary', series: [{label: 'other_metric', points: [[1, 10], [2, 20]]}]}],
    rounds: [],
    artifacts: [{label: 'Live Checkpoint', path: '/shared/live.ckpt'}],
  };
  const mPm = RunCockpit.adaptRunToCockpit(extPm);
  // Standalone primary_metric retained and selected as default even when omitted from charts
  assert.equal(mPm.northStar.metricKey, 'error_score');
  assert.equal(mPm.northStar.lowerBetter, false); // honors higher_is_better: true despite "error" in name
  // Nonterminal external artifacts rendered in Mode 2
  assert.match(RunCockpit.renderCockpitView(mPm, {lens: 'cockpit'}), /已上报产物[\s\S]*?\/shared\/live\.ckpt/);
  // Run-scoped override affects tl-pm only, not tl-other
  const overrides = new Map([['tl-pm::error_score', true]]);
  assert.equal(RunCockpit.adaptRunToCockpit(extPm, {polarityOverrides: overrides}).northStar.lowerBetter, true);
  assert.equal(RunCockpit.adaptRunToCockpit({...extPm, timeline_id: 'tl-other'}, {polarityOverrides: overrides}).northStar.lowerBetter, false);

  // 3. agent_tasks, waiting_configuration, recovery_required, manual pause gate, and lazy fault log in Mode 1
  const mode1Run = {
    id: 'run-m1',
    timeline_id: 'tl-m1',
    title: 'Attention Parity Run',
    status: 'running',
    loop_definition: {id: 'a', name: 'A', version: '1', nodes: {work: {label: '核心任务'}}},
    tasks: {
      t_ok: {id: 't_ok', status: 'executing', execution_id: 'e_ok', spec: {node: 'work'}},
      t_fault: {id: 't_fault', status: 'fault', execution_id: 'e_fault', spec: {node: 'work'}},
    },
    executions: [
      {id: 'e_ok', task_id: 't_ok', node: 'work', status: 'executing', started_at: 100, implementation: {kind: 'agent'}, worker_active: true},
      {id: 'e_fault', task_id: 't_fault', node: 'work', status: 'fault', has_error_tail: true, failure_summary: 'Boom', implementation: {kind: 'command'}},
    ],
    agent_tasks: {
      items: [{id: 'it1', kind: 'request', reason: '请复核配置'}, {id: 'it2', kind: 'notification', notification_id: 'n1'}],
      waiting: [{id: 'w1', status: 'waiting_configuration', notification_id: 'n2'}],
    },
    agent_sessions: [{recovery_required: true}],
    hook_firings: [{id: 'manual:t_ok:r1', hook: 'manual', tasks: 't_ok', action: 'pause', status: 'held', title: '核心任务', recipe_diff: ['step: v1 -> v2']}],
  };
  const m1 = RunCockpit.adaptRunToCockpit(mode1Run);
  const m1Html = RunCockpit.renderCockpitView(m1, {lens: 'cockpit'});
  assert.match(m1Html, /请复核配置/);
  assert.match(m1Html, /通知渠道未配置/);
  assert.match(m1Html, /Agent 会话待确认/);
  assert.match(m1Html, /data-tab="hooks"/);
  assert.match(m1Html, /人工确认门禁（无自动放行）/);
  assert.doesNotMatch(m1Html, /暂停 Run（停止倒计时）/);
  assert.match(m1Html, /data-cockpit-fetch-log="t_fault"/);
  assert.match(m1Html, /cockpit-bg-ribbon/); // healthy background active work dimmed into collapsible ribbon
  assert.match(m1Html, /data-agent-session="e_ok" data-agent-session-run="run-m1"/);

  // 4. Lens C: rounds with faults NEVER auto-collapsed; sparse series point-to-round matching; NO fabricated hot-update midpoint; trailing hot-update emitted
  const sparseRun = {
    id: 'run-sparse',
    title: 'Sparse Lens C',
    status: 'completed',
    hot_updates: [{at: 9999, from_key: 'k1', to_key: 'k2', from_version: '1', to_version: '2'}],
    loop_definition: {id: 'sp', name: 'SP', version: '2', nodes: {ev: {label: '评测'}}},
    charts: [{name: 'Main', series: [{label: 'score', points: [[1, 0.80, 'R1'], [2, 0.90, 'R2'], [3, 0.85, 'R3'], [4, 0.82, 'unmatched-pt']]}]}],
    tasks: {
      r1: {id: 'r1', status: 'completed', created_at: 100, execution_id: 'e1', spec: {node: 'ev', round: 'R1'}},
      r2: {id: 'r2', status: 'completed', created_at: 200, execution_id: 'e2', spec: {node: 'ev', round: 'R2'}},
      r3: {id: 'r3', status: 'completed', created_at: 300, execution_id: 'e3', spec: {node: 'ev', round: 'R3'}},
      r3f: {id: 'r3f', status: 'fault', created_at: 305, execution_id: 'e3f', spec: {node: 'ev', round: 'R3'}},
      r4: {id: 'r4', status: 'completed', created_at: 400, execution_id: 'e4', spec: {node: 'ev', round: 'R4'}},
    },
    executions: [
      {id: 'e1', task_id: 'r1', node: 'ev', status: 'completed', started_at: 100, implementation: {kind: 'command'}, output_readout: [{label: 'score', value: 0.80}]},
      {id: 'e2', task_id: 'r2', node: 'ev', status: 'completed', started_at: 200, implementation: {kind: 'command'}, output_readout: [{label: 'score', value: 0.90}]},
      {id: 'e3', task_id: 'r3', node: 'ev', status: 'completed', started_at: 300, implementation: {kind: 'command'}, output_readout: [{label: 'score', value: 0.85}]},
      {id: 'e3f', task_id: 'r3f', node: 'ev', status: 'fault', started_at: 305, implementation: {kind: 'command'}, failure_summary: 'Substep crashed'},
      {id: 'e4', task_id: 'r4', node: 'ev', status: 'completed', started_at: 400, implementation: {kind: 'command'}, output_readout: [{label: 'score', value: 0.82}]},
    ],
    hook_firings: [],
  };
  const spModel = RunCockpit.adaptRunToCockpit(sparseRun);
  const spJournal = RunCockpit.renderCockpitView(spModel, {lens: 'journal'});
  // R3 has a fault alongside completed task -> must NOT auto-collapse!
  assert.match(spJournal, /cockpit-round-card is-non_improving" data-cockpit-round="R3"/);
  assert.match(spJournal, /Substep crashed/);
  // Unmatched point has no fabricated focus round link; hot update at 9999 has no fabricated midpoint chart line, but DOES render trailing divider in rounds
  assert.doesNotMatch(spJournal, /data-chart-position="unmatched-pt"[^>]*data-cockpit-focus-round/);
  assert.doesNotMatch(spJournal, /cockpit-chart-hotupdate/);
  assert.match(spJournal, /Loop 热更新 v1 → v2/);

  // 5. patchDOM & refreshLiveTimers preserve open <details> folds and update countdowns without innerHTML rewrite
  const foldEl = {dataset: {cockpitFold: 'fault-log:t1'}, open: true};
  const timerEl = {dataset: {cockpitCountdown: '1060', cockpitCountdownPrefix: '剩余 '}, textContent: '初始'};
  let innerWrites = 0;
  const host = {
    _html: '',
    get innerHTML() { return this._html; },
    set innerHTML(v) { innerWrites++; this._html = v; },
    querySelectorAll(sel) {
      if (sel.includes('data-cockpit-fold')) return [foldEl];
      if (sel.includes('data-cockpit-countdown')) return [timerEl];
      return [];
    },
  };
  assert.equal(RunCockpit.patchDOM(host, '<div>v1</div>', {nowSec: 1000}), true);
  assert.equal(innerWrites, 1);
  assert.equal(timerEl.textContent, '剩余 1m 0s');
  // Second poll with identical markup updates timer in-place with ZERO innerHTML write!
  assert.equal(RunCockpit.patchDOM(host, '<div>v1</div>', {nowSec: 1015}), false);
  assert.equal(innerWrites, 1);
  assert.equal(timerEl.textContent, '剩余 45s');
  assert.equal(foldEl.open, true);

  // 6. Visual polish regressions: no vv5 double-v version; no bare integer point labels on Champion/Latest cards
  assert.equal(RunCockpit.formatVersion('v5'), 'v5');
  assert.equal(RunCockpit.formatVersion('5'), 'v5');
  assert.equal(RunCockpit.formatPointLabel('3'), '#3');
  assert.equal(RunCockpit.formatPointLabel('夜间批次 #1228'), '夜间批次 #1228');

  const v5Run = RunCockpit.adaptRunToCockpit({
    id: 'run-v5',
    title: 'v5 Check',
    status: 'completed',
    hot_updates: [{at: 50, from_key: 'k4', to_key: 'k5', from_version: 'v4', to_version: 'v5'}],
    loop_definition: {id: 'opt', name: 'Opt', version: 'v5', nodes: {}},
    charts: [{name: 'M', series: [{label: 'val_score', points: [[1, 0.78], [2, 0.86], [3, 0.836]]}]}],
    tasks: {}, executions: [], hook_firings: [],
  });
  const v5Bar = RunCockpit.renderCockpitBar(v5Run, {lens: 'cockpit'});
  assert.match(v5Bar, /v4 → v5/);
  assert.doesNotMatch(v5Bar, /vv[45]/);
  const v5Html = RunCockpit.renderCockpitView(v5Run, {lens: 'cockpit'});
  assert.match(v5Html, /当前最优（Champion）<\/span><span>#2<\/span>/);
  assert.match(v5Html, /最新读数（Latest）<\/span><span>#3<\/span>/);
  assert.doesNotMatch(v5Html, /<\/span><span>3<\/span>/);

  // External chart respects point_labels & matching round labels when present
  const labeledExt = RunCockpit.adaptRunToCockpit({
    source_kind: 'external_push',
    timeline_id: 'tl-lbl',
    title: 'Labeled',
    status: 'running',
    charts: [{name: 'M', series: [{label: 'val_score', points: [[1, 0.78], [2, 0.86], [3, 0.836]], point_labels: ['夜间批次 #1226', '夜间批次 #1227', '夜间批次 #1228']}]}],
    rounds: [],
  });
  const labeledHtml = RunCockpit.renderCockpitView(labeledExt, {lens: 'cockpit'});
  assert.match(labeledHtml, /当前最优（Champion）<\/span><span>夜间批次 #1227<\/span>/);
  assert.match(labeledHtml, /最新读数（Latest）<\/span><span>夜间批次 #1228<\/span>/);
});

test('Regression: Lens C round ordering keeps unexecuted cancelled tasks from shifting later rounds ahead of R1', () => {
  const run = {
    id: 'run-round-order',
    title: 'Round Chronology Check',
    status: 'completed',
    loop_definition: {id: 'opt', name: 'Opt', version: '1', nodes: {eval: {label: '评测'}}},
    charts: [{
      name: 'Primary',
      series: [{label: 'score', points: [[1, 0.70], [2, 0.78], [3, 0.81], [4, 0.92], [5, 0.88]]}],
    }],
    tasks: {
      t1: {id: 't1', status: 'completed', created_at: 100, execution_id: 'e1', spec: {node: 'eval', round: 'R1'}},
      t2: {id: 't2', status: 'completed', created_at: 200, execution_id: 'e2', spec: {node: 'eval', round: 'R2'}},
      t3: {id: 't3', status: 'completed', created_at: 300, execution_id: 'e3', spec: {node: 'eval', round: 'R3'}},
      t4: {id: 't4', status: 'completed', created_at: 400, execution_id: 'e4', spec: {node: 'eval', round: 'R4'}},
      t5_cancel: {id: 't5_cancel', status: 'cancelled', execution_id: null, cancellation_reason: 'superseded before launch', spec: {node: 'eval', round: 'R5'}},
      t5: {id: 't5', status: 'completed', created_at: 500, execution_id: 'e5', spec: {node: 'eval', round: 'R5'}},
    },
    executions: [
      {id: 'e1', task_id: 't1', node: 'eval', status: 'completed', started_at: 101, completed_at: 110, implementation: {kind: 'command'}, output_readout: [{label: 'score', value: 0.70}]},
      {id: 'e2', task_id: 't2', node: 'eval', status: 'completed', started_at: 201, completed_at: 210, implementation: {kind: 'command'}, output_readout: [{label: 'score', value: 0.78}]},
      {id: 'e3', task_id: 't3', node: 'eval', status: 'completed', started_at: 301, completed_at: 310, implementation: {kind: 'command'}, output_readout: [{label: 'score', value: 0.81}]},
      {id: 'e4', task_id: 't4', node: 'eval', status: 'completed', started_at: 401, completed_at: 410, implementation: {kind: 'command'}, output_readout: [{label: 'score', value: 0.92}]},
      {id: 'e5', task_id: 't5', node: 'eval', status: 'completed', started_at: 501, completed_at: 510, implementation: {kind: 'command'}, output_readout: [{label: 'score', value: 0.88}]},
    ],
    hook_firings: [],
  };

  const model = RunCockpit.adaptRunToCockpit(run);
  assert.deepEqual(model.rounds.map(r => r.label), ['R1', 'R2', 'R3', 'R4', 'R5']);
  assert.deepEqual(model.rounds.map(r => r.index), [1, 2, 3, 4, 5]);
  assert.equal(model.rounds[4].startedAt, 501);
  assert.equal(model.rounds[4].cancellations.length, 1);
  assert.equal(model.northStar.baseline.label, 'R1');
  assert.equal(model.northStar.champion.label, 'R4');
  assert.equal(model.northStar.latest.label, 'R5');
});

test('Topology banner supports collapsed round focus, upstream/downstream group chips, expand/clear controls, and missing-upstream legend', async () => {
  const run = {
    id: 'run-topo-banner',
    title: 'Multi-Track Topology',
    status: 'running',
    loop_definition: {id: 'mt', name: 'MultiTrack', version: '1', nodes: {work: {label: '步骤'}}},
    task_dependencies: {b1: ['e0'], b2: ['b1'], b3: ['b2']},
    tasks: {
      e0: {id: 'e0', status: 'completed', created_at: 1, execution_id: 'ee0', spec: {node: 'work', round: '入口'}, origin: {entry: true}},
      b1: {id: 'b1', status: 'completed', created_at: 2, execution_id: 'eb1', spec: {node: 'work', round: '分支B-R1'}, origin: {}},
      b2a: {id: 'b2a', status: 'completed', created_at: 3, execution_id: 'eb2a', spec: {node: 'work', round: '分支B-R2', after: ['b1']}, origin: {}},
      b2: {id: 'b2', status: 'completed', created_at: 4, execution_id: 'eb2', spec: {node: 'work', round: '分支B-R2'}, origin: {}},
      b3: {id: 'b3', status: 'running', created_at: 5, execution_id: 'eb3', spec: {node: 'work', round: '分支B-R3'}, origin: {}},
      orphan: {id: 'orphan', status: 'completed', created_at: 6, execution_id: 'eo', spec: {node: 'work', round: '历史补录'}, origin: {}},
    },
    executions: [
      {id: 'ee0', task_id: 'e0', node: 'work', started_at: 1, implementation: {kind: 'command'}},
      {id: 'eb1', task_id: 'b1', node: 'work', started_at: 2, implementation: {kind: 'command'}},
      {id: 'eb2a', task_id: 'b2a', node: 'work', started_at: 3, implementation: {kind: 'command'}},
      {id: 'eb2', task_id: 'b2', node: 'work', started_at: 4, implementation: {kind: 'command'}},
      {id: 'eb3', task_id: 'b3', node: 'work', started_at: 5, implementation: {kind: 'command'}},
      {id: 'eo', task_id: 'orphan', node: 'work', started_at: 6, implementation: {kind: 'command'}},
    ],
    hook_firings: [],
  };

  const model = RunCockpit.adaptRunToCockpit(run);
  const bannerHtml = RunCockpit.renderCockpitView(model, {
    lens: 'topology',
    selectedGraphNode: '$round:分支B-R2',
  });
  assert.match(bannerHtml, /当前聚焦轮次：分支B-R2<\/strong>（2 个节点） · 上游依赖 2 组 · 下游波及 1 组/);
  assert.match(bannerHtml, /data-cockpit-focus-graph-node="\$round:分支B-R1"/);
  assert.match(bannerHtml, /data-cockpit-focus-graph-node="\$round:分支B-R3"/);
  assert.match(bannerHtml, /data-cockpit-expand-round="分支B-R2"/);
  assert.match(bannerHtml, /data-cockpit-clear-focus="1"/);
  assert.match(bannerHtml, /cockpit-legend-swatch is-missing[\s\S]*?未记录上游依赖（1）/);

  // bindCockpit dispatches the 3 topology round handlers cleanly
  const listeners = new Map();
  const root = {addEventListener: (t, fn) => listeners.set(t, fn)};
  const calls = [];
  RunCockpit.bindCockpit(root, {
    onFocusGraphNode: id => calls.push(['focus', id]),
    onExpandRound: key => calls.push(['expand', key]),
    onClearTopologyFocus: () => calls.push(['clear']),
  });
  const click = listeners.get('click');
  await click({target: {closest: () => ({dataset: {cockpitFocusGraphNode: '$round:分支B-R1'}})}});
  await click({target: {closest: () => ({dataset: {cockpitExpandRound: '分支B-R2'}})}});
  await click({target: {closest: () => ({dataset: {cockpitClearFocus: '1'}})}});
  assert.deepEqual(calls, [['focus', '$round:分支B-R1'], ['expand', '分支B-R2'], ['clear']]);

  // F4, F5, F2 (filtered auto-expand), F11 (focusDescriptor preservation)
  const cycRun = {
    id: 'run-topo-audit',
    title: 'Topology Audit',
    status: 'running',
    loop_definition: {id: 'ta', name: 'TA', version: '1', nodes: {work: {label: '步骤'}, $flow_agent: {label: '流程决策', builtin: 'flow_agent'}}},
    task_dependencies: {b1: ['a1'], a2: ['b1'], c1: ['b1']},
    tasks: {
      a1: {id: 'a1', status: 'completed', created_at: 1, execution_id: 'ea1', spec: {node: 'work', round: '甲'}, origin: {entry: true}},
      f1: {id: 'f1', status: 'completed', created_at: 1.5, execution_id: 'ef1', spec: {node: '$flow_agent', round: '甲'}, origin: {flow_agent: {task_id: 'a1'}, execution: 'ea1'}},
      b1: {id: 'b1', status: 'completed', created_at: 2, execution_id: 'eb1', spec: {node: 'work', round: '乙'}, origin: {agent: 'ef1'}},
      a2: {id: 'a2', status: 'completed', created_at: 3, execution_id: 'ea2', spec: {node: 'work', round: '甲'}, origin: {}},
      c1: {id: 'c1', status: 'completed', created_at: 4, execution_id: 'ec1', spec: {node: 'work', round: '丙'}, origin: {}},
      rec: {id: 'rec', status: 'completed', created_at: 5, execution_id: 'erec', spec: {node: 'work', round: '恢复轮'}, origin: {fallback: true, issues: [{task_id: 'b1'}]}},
    },
    executions: [
      {id: 'ea1', task_id: 'a1', node: 'work', started_at: 1, implementation: {kind: 'command'}},
      {id: 'ef1', task_id: 'f1', node: '$flow_agent', started_at: 1.5, implementation: {kind: 'agent'}},
      {id: 'eb1', task_id: 'b1', node: 'work', started_at: 2, implementation: {kind: 'command'}},
      {id: 'ea2', task_id: 'a2', node: 'work', started_at: 3, implementation: {kind: 'command'}},
      {id: 'ec1', task_id: 'c1', node: 'work', started_at: 4, implementation: {kind: 'command'}},
      {id: 'erec', task_id: 'rec', node: 'work', started_at: 5, implementation: {kind: 'command'}},
    ],
    hook_firings: [],
  };
  const cycModel = RunCockpit.adaptRunToCockpit(cycRun);

  // F4: Bidirectional cycle peer 甲 (a1 -> b1 -> a2) counts in BOTH upstream AND downstream and renders ⇄ chip
  const cycRoundBanner = RunCockpit.renderCockpitView(cycModel, {
    lens: 'topology',
    selectedGraphNode: '$round:乙',
    showTaskOrigins: false,
  });
  assert.match(cycRoundBanner, /上游依赖 1 组 · 下游波及 2 组/);
  assert.match(cycRoundBanner, /data-cockpit-focus-graph-node="\$round:甲">⇄ 甲<\/button>/);
  assert.match(cycRoundBanner, /data-cockpit-focus-graph-node="\$round:丙">丙 →<\/button>/);

  // F2/L3: When filtered=true (auto-expanded on canvas), banner omits redundant 展开本轮 button
  const filteredBanner = RunCockpit.renderCockpitView(cycModel, {
    lens: 'topology',
    selectedGraphNode: '$round:乙',
    filtered: true,
  });
  assert.doesNotMatch(filteredBanner, /data-cockpit-expand-round/);

  // F5: Task-focus banner traces businessGraph -> omits dead $flow_agent chip f1 and hides recovery rec unless showTaskOrigins=true
  const taskBannerHidden = RunCockpit.renderCockpitView(cycModel, {
    lens: 'topology',
    selectedTask: 'b1',
    showTaskOrigins: false,
  });
  assert.doesNotMatch(taskBannerHidden, /data-cockpit-focus-task="f1"/);
  assert.doesNotMatch(taskBannerHidden, /data-cockpit-focus-task="rec"/);
  assert.match(taskBannerHidden, /data-cockpit-focus-task="a1"/);
  const taskBannerOrigins = RunCockpit.renderCockpitView(cycModel, {
    lens: 'topology',
    selectedTask: 'b1',
    showTaskOrigins: true,
  });
  assert.match(taskBannerOrigins, /data-cockpit-focus-task="rec"/);

  // F11: patchDOM preserves focus on new topology banner controls across live polls
  let focusedEl = null;
  const oldFocusBtn = {dataset: {cockpitExpandRound: '乙'}};
  const newFocusBtn = {dataset: {cockpitExpandRound: '乙'}, focus() { focusedEl = 'expand-乙'; }};
  const savedDoc = global.document;
  global.document = {activeElement: oldFocusBtn};
  try {
    const patchHost = {
      innerHTML: 'old',
      lastMarkup: 'old',
      contains: el => el === oldFocusBtn,
      querySelectorAll: () => [],
      querySelector: sel => (sel === '[data-cockpit-expand-round="乙"]' ? newFocusBtn : null),
    };
    RunCockpit.patchDOM(patchHost, '<div>updated</div>');
    assert.equal(focusedEl, 'expand-乙');
  } finally {
    global.document = savedDoc;
  }
});

