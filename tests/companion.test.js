'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');

const companionSource = fs.readFileSync('loop_anything/web/companion.js', 'utf8');
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[c]));

function createCompanionEnv(extra = {}) {
  const elements = new Map();
  const listeners = new Map();
  const makeEl = id => ({
    id,
    innerHTML: '',
    textContent: '',
    value: '',
    hidden: false,
    open: false,
    checked: false,
    disabled: false,
    clientWidth: 1280,
    selectedOptions: [],
    showModal() { this.open = true; },
    close() { this.open = false; },
    querySelectorAll: () => [],
  });
  const $ = extra.$ || (id => {
    if (!elements.has(id)) elements.set(id, makeEl(id));
    return elements.get(id);
  });
  const ctx = vm.createContext({
    document: {
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      querySelector: () => null,
      querySelectorAll: () => [],
    },
    $,
    page: 'overview',
    esc,
    runDate: v => String(v),
    routeHash: r => {
      if (r.type === 'timeline') return `#work/timelines/${encodeURIComponent(r.id)}${r.focus ? '?focus=' + encodeURIComponent(r.focus) : ''}`;
      if (r.type === 'compare') return `#work/compare${r.tag ? '?tag=' + encodeURIComponent(r.tag) : ''}`;
      if (r.type === 'goals') return `#work/goals/${encodeURIComponent(r.id)}`;
      if (r.type === 'run') return `#run/${encodeURIComponent(r.id)}`;
      return `#${r.type}`;
    },
    toast() {},
    safely: fn => fn(),
    ...extra,
  });
  vm.runInContext(companionSource, ctx);
  return {ctx, $, listeners};
}

test('Unified batch & nested-shard topic renders 3-layer funnel view, keeps valid-rate anomalies visible, deduplicates parent+shard rows, and quotes shell rerun paths', () => {
  const {ctx} = createCompanionEnv();
  const batchItem = {
    id: 'companion-1',
    title: 'Distill <Teacher> 1M',
    owner: 'alice',
    path: '/mnt/nas/vol/alice/distill/1m',
    timeline_id: 'tl-123',
    overall_status: 'running',
    mode_label: '多任务批处理 (14 项)',
    headline: 'smoke 14/14 · full 5/14 · 已产出 1,000,000 条',
    rounds_overview: {
      kind: 'batch_rounds',
      rounds: [{id: 'r1', title: '第 1 批 · 12/14', status: 'attention', badge_text: '5/14', has_issue: true}],
    },
    health: {
      status: 'attention',
      normal: false,
      summary: 'full 5/14 完成（1,000,000 条） · 3 项进行中 · 1 项启动异常',
      counts: {total: 14, completed: 5, running: 3, stalled: 2, incomplete: 1, waiting_primary: 3, pending: 0},
    },
    latest_completion: {
      name: 'slice-20261101-sample200k',
      row_count: 200000,
      output_path: '/mnt/nas/vol/alice/distill/1m/slice-20261101-sample200k/full-v1/predictions.schema-v2.jsonl.gz',
      completed_at: '2026-12-14 13:00:02',
    },
    subscribed: true,
    subscription_label: '👤 alice 飞书私聊',
    stage_summary: {
      smoke: {completed: 14, running: 0, stalled: 0, pending: 0},
      full: {completed: 5, running: 2, stalled: 3, pending: 4},
    },
    anomalies: [{kind: 'format_fallback', message: '格式回退偏高 32.4%'}],
    snapshot: {
      mode: 'batch_shards',
      primary_stage: 'full',
      stages: ['smoke', 'full'],
      valid_rate: 0.676,
      metrics: {completion_pct: 35.7, processed_rows: 3400000},
      stage_summary: {
        smoke: {completed: 14, running: 0, stalled: 0, pending: 0},
        full: {completed: 5, running: 2, stalled: 3, pending: 4},
      },
      anomalies: [{kind: 'format_fallback', message: '格式回退偏高 32.4%'}],
      shards: [
        {
          name: 'slice-20261101-sample200k', status: 'completed', is_latest_completion: true, row_count: 200000,
          output_path: '/mnt/nas/vol/alice/distill/1m/slice-20261101-sample200k/full-v1/predictions.schema-v2.jsonl.gz',
          completed_at: '2026-12-14 13:00:02', updated_at: '2026-12-14 13:00:02',
          stages: {smoke: {name: 'smoke-v1', status: 'completed', row_count: 16, attempts: 1}, full: {name: 'full-v1', status: 'completed', row_count: 200000, attempts: 1}},
        },
        {
          name: 'report-oct-1m', status: 'waiting_primary', status_detail: '仅完成 smoke-v2（16 条），全量 full 尚未启动',
          smoke_row_count: 16, updated_at: 100,
          stages: {smoke: {name: 'smoke-v2', status: 'completed', row_count: 16, attempts: 2}, full: {status: 'pending'}},
        },
      ],
    },
  };

  const panelHtml = ctx.companionOverviewPanelHTML([batchItem]);
  assert.match(panelHtml, /Distill &lt;Teacher&gt; 1M[\s\S]*?外部目录 · 只读[\s\S]*?👤 alice 飞书私聊/);
  assert.match(panelHtml, /valid 67\.6%[\s\S]*?格式回退偏高 32\.4%/);
  assert.doesNotMatch(panelHtml, /Distill <Teacher> 1M|Timeline →/);

  const detailHtml = ctx.companionDetailHTML(batchItem);
  for (const needle of [
    /id="topic-north-star"/, /📦 有效产出: <strong>340万条<\/strong>/, /🟠 质量护栏: valid 67\.6%/, /复制可用分片路径/,
    /id="topic-l1-vitals"/, /🟠 静默退化/, /id="topic-l2-section"/, /重试修复/, /id="topic-l3-section"/, /阶段吞吐漏斗/, /下游就绪/,
  ]) {
    assert.match(detailHtml, needle);
  }
  assert.doesNotMatch(detailHtml, /假设/);

  // Parent + 14 nested shards row deduplication, 1m search disambiguation, and shell path quoting
  const shards14 = Array.from({length: 14}, (_, i) => {
    const idx = i + 1;
    const name = idx >= 13 ? (idx === 13 ? 'eval-corpus-1m' : 'hard-neg-extra1m') : `slice-202611${String(idx).padStart(2, '0')}-sample200k`;
    const done = idx <= 5;
    return {
      parent_experiment: 'infer_teacher_batch_20261211',
      wrapper: '1m',
      name,
      qualified_name: `infer_teacher_batch_20261211/1m/${name}`,
      status: done ? 'completed' : (idx === 6 ? 'incomplete' : 'waiting_primary'),
      status_detail: done ? '200,000 条' : (idx === 6 ? '缺少 state.sqlite' : '仅完冒烟'),
      is_latest_completion: idx === 1,
      row_count: done ? 200000 : null,
      output_path: done ? `/mnt/nas/vol/batch/1m/${name}/full-v1/out.gz` : '',
    };
  });
  const nestedTopic = {
    id: 'comp-dedup', title: 'Dedup Test', path: '/mnt/nas/my team/distill', timeline_id: 'tl-dedup',
    snapshot: {
      mode: 'topic_workspace',
      rounds: [
        {name: 'infer_teacher_batch_20261211', is_batch_parent: true, status: 'incomplete', row_count: 1000000, output_path: '/mnt/nas/my team/distill/infer_teacher_batch_20261211'},
        {name: 'random_1m_sft', is_batch_parent: false, status: 'completed', row_count: 1000000, output_path: '/mnt/nas/my team/distill/random_1m_sft'},
        {name: 'dpo_next_exp', is_batch_parent: false, status: 'prepared', launcher_script: 'scripts/run dpo.sh', row_count: 500000, output_path: '/mnt/nas/my team/distill/dpo_next_exp'},
      ],
      nested_shards: shards14,
    },
  };
  const allTasks = ctx.normalizeCompanionTasks(nestedTopic);
  const byParent = ctx.filterCompanionTasks(allTasks, {query: 'infer_teacher_batch_20261211', filter: 'all'});
  const stats = ctx.dedupCompanionRowStats(byParent);
  assert.equal(byParent.length, 15);
  assert.equal(stats.totalRows, 1000000);
  assert.equal(stats.countLabel, '1 实验 + 14 子分片');

  const hits1m = Array.from(ctx.filterCompanionTasks(allTasks, {query: '1m', filter: 'all'}), t => t.short_shard_name);
  assert.deepEqual(hits1m, ['eval-corpus-1m', 'hard-neg-extra1m', 'random_1m_sft']);
  assert.match(ctx.buildCompanionRerunChecklist(nestedTopic, null), /cd '\/mnt\/nas\/my team\/distill\/dpo_next_exp' && bash 'scripts\/run dpo\.sh'/);
});

test('Unified research topic separates Champion vs regressed Latest, extracts bottom-of-stack root cause, enforces L3 hypothesis vs fault dichotomy, and honors backend canonical_view contracts', () => {
  const {ctx} = createCompanionEnv({
    observationFigure: series => {
      for (const line of series) {
        assert.ok(typeof line.label === 'string' && line.label.length > 0);
        for (const [x, y] of line.points) assert.ok(Number.isFinite(x) && Number.isFinite(y));
      }
      return `<svg data-test-series="${series[0].label}"></svg>`;
    },
  });

  const pyTrace = [
    'Traceback (most recent call last):',
    '  File "/workspace/train.py", line 142, in main',
    '    model = load_weights(cfg.init_ckpt)',
    '  File "/workspace/loader.py", line 58, in load_weights',
    '    raise FileNotFoundError("Missing checkpoint: /mnt/shared/base/ckpt-31250/model.safetensors")',
    'FileNotFoundError: Missing checkpoint: /mnt/shared/base/ckpt-31250/model.safetensors',
  ].join('\n');
  const rootCause = ctx.extractBottomRootCause('Traceback (most recent call last):', pyTrace);
  assert.doesNotMatch(rootCause, /Traceback \(most recent call last\)/i);
  assert.match(rootCause, /\[FileNotFoundError\] Missing checkpoint/);

  // 1. Active research Run with Champion vs regressed Latest, L1 blast radius + auto-retry + secondary drawer, L2 native 15m soft gate, L3 spine dichotomy
  const researchTopic = {
    topic_kind: 'native_run',
    timeline_id: 'timeline-res-1',
    timeline: {id: 'timeline-res-1', title: 'Dual-Path Ranking Optimization', tags: ['ranking-v2']},
    active_run: {id: 'run-r7', title: 'R7 Training', status: 'running', created_by: 'dana'},
    runs: [{id: 'run-r7', title: 'R7 Training', status: 'running'}],
    goals: [{id: 'goal-dec', title: '月度检索合版'}],
    topic_group: {tag: 'ranking-v2', index: 4, total: 5},
    subscription: {route: '', subscribed: false, preset: 'core', morning_digest: true},
    canonical_view: {
      owner: 'dana',
      north_star: {
        mode: 'research',
        champion: {name: 'coverage_first', metric_name: 'F1', metric_value: '0.842', delta_vs_baseline: '+2.8% vs baseline', guardrail_ok: true, guardrail_text: '护栏: ✓ 达标', output_path: '/mnt/shared/ranking/coverage_first/ckpt-best'},
        latest_completion: {name: 'r5_high_temp_ablation', latest_is_regressed: true},
        latest_is_regressed: true,
      },
      vitals: [
        {name: 'round_healthy', five_state: 'healthy', progress_pct: 45, progress_text: 'step 450/1000', log_tail: [], rerun_hint: ''},
        {
          name: 'r6_distill_worker', five_state: 'stopped', stopped_seconds: 23880,
          root_cause: 'Traceback (most recent call last):',
          log_tail: pyTrace.split('\n'),
          rerun_hint: "cd '/mnt/shared/ranking/r6' && bash 'run_8gpu.sh'",
          blast_radius: {blocked_downstream_count: 2},
          auto_retry: {attempt: 2, max_attempts: 3},
        },
      ],
      up_next: {
        kind: 'native_gate', title: 'R7 · lv1cap_nested_1.2m',
        rationale: 'R6 F1 0.842 (+2.8%) 长尾召回见顶，放弃纯扩 lr 分支',
        recipe_diff: ['data=600k→1.2m', 'lr=2e-5'],
        gate: {run_id: 'run-r7', hook_firing: 'hf-gate-7', remaining_seconds: 900},
      },
      recent_wave: {
        total_count: 3,
        items: [
          {name: 'r6_distill_worker', five_state: 'stopped', stopped_seconds: 23880, metric_text: '未产出', recipe_diff: ['ckpt=student_256v']},
          {name: 'r5_high_temp_ablation', five_state: 'completed', metric_text: 'F1 0.829 (-1.3%)', recipe_diff: ['temp=1.2'], is_regressed: true},
          {name: 'coverage_first', five_state: 'completed', metric_text: 'F1 0.842 (+2.8%)', recipe_diff: ['sampling=coverage_first', 'lr=2e-5'], output_path: '/mnt/shared/ranking/coverage_first/ckpt-best', is_champion: true},
        ],
      },
      spine: {
        kind: 'research_spine',
        mainline: [
          {name: 'random_baseline', role: 'baseline', label: '⚓ random_baseline', metric_text: 'F1 0.819'},
          {name: 'coverage_first', role: 'champion', label: '🏆 coverage_first', metric_text: 'F1 0.842', delta_vs_baseline: '+2.8%'},
        ],
        falsified_hypotheses: [{name: 'r5_high_temp_ablation', metric_text: 'F1 0.829', delta_text: '-1.3% vs champion'}],
        engineering_faults: [{name: 'r6_distill_worker', root_cause: pyTrace, stopped_text: '已停摆 6h38m'}],
        series: [{name: 'eval_f1', points: [{x: 0, y: 0.819, label: 'random_baseline'}, {x: 'coverage_first', y: 0.842, label: 'coverage_first'}]}],
      },
    },
  };

  const html = ctx.unifiedTopicBodyHTML(researchTopic);
  assert.match(html, /🏆 当前最优: <code>coverage_first<\/code> \(F1 0\.842, <em class="ns-delta">\+2\.8% vs baseline<\/em>\)/);
  assert.match(html, /护栏: ✓ 达标/);
  assert.doesNotMatch(html, /护栏:\s*护栏:/);
  assert.match(html, /最新轮 r5_high_temp_ablation 掉点已归档[\s\S]*?复制 🏆 最佳达标产物/);
  assert.match(html, /🔴 已停摆 6h38m[\s\S]*?\[FileNotFoundError\] Missing checkpoint/);
  assert.doesNotMatch(html.split('<details class="vital-drawer">')[0], /Traceback \(most recent call last\)/);
  assert.equal((html.match(/class="vital-drawer"/g) || []).length, 1); // empty log_tail: [] emits no drawer
  assert.match(html, /File &quot;\/workspace\/train\.py&quot;, line 142, in main\n/); // array log_tail joined with newlines
  assert.match(html, /💥 阻塞下游 2 项[\s\S]*?🔄 第 2\/3 次自动重试中[\s\S]*?展开日志尾部 \/ 补跑命令 ▾/);
  assert.match(html, /⏭ 下一步待跑[\s\S]*?15m 软闸门倒计时[\s\S]*?data-topic-gate-release="run-r7"[\s\S]*?data-topic-gate-pause="run-r7"/);
  assert.match(html, /⚓ 基线 Baseline[\s\S]*?🏆 当前擂主/);
  assert.match(html, /spine-falsified-pill[\s\S]*?× r5_high_temp_ablation/);
  assert.match(html, /spine-fault-card[\s\S]*?🔧 r6_distill_worker[\s\S]*?\[FileNotFoundError\]/);
  assert.match(html, /data-test-series="eval_f1"/);

  const model = ctx.buildUnifiedTopicModel(researchTopic);
  assert.match(ctx.renderTopicHeaderBadgesHTML(model), /托管 Loop Run[\s\S]*?所属目标：月度检索合版[\s\S]*?同专题演进 \(第 4\/5 轮 · 横向对比 →\)/);
  assert.match(ctx.renderTopicSubscribeButtonHTML(model), /🔕 裸跑无飞书告警 · 开启止损/);

  // 2. Paused soft gate, prepared_idle cd command, subscription prefix dedup, and 100% healthy L1 collapse
  const pausedHtml = ctx.unifiedTopicBodyHTML({
    topic_kind: 'native_run',
    timeline_id: 'tl-paused-gate',
    active_run: {id: 'run-g9', status: 'paused'},
    runs: [{id: 'run-g9', status: 'paused'}],
    canonical_view: {
      up_next: {kind: 'native_gate', title: 'r2', rationale: '已暂停拦截自动放行', gate: {run_id: 'run-g9', hook_firing: 'pre_burn_gate:r2:r1', paused: true, can_release: true, can_pause: false}},
      vitals: [], recent_wave: {total_count: 0, items: []}, spine: {kind: 'research_spine', mainline: [], falsified_hypotheses: [], engineering_faults: []},
    },
  });
  assert.match(pausedHtml, /⏸ 已暂停拦截（待手动放行）[\s\S]*?data-topic-gate-release="run-g9"/);
  assert.doesNotMatch(pausedHtml, /data-topic-gate-pause/);

  const idleHtml = ctx.unifiedTopicBodyHTML({
    topic_kind: 'companion',
    companion: {id: 'c1', path: '/mnt/shared/exp'},
    subscription: {route: 'feishu-dm', preset: 'core', subscribed: true, label: '核心看护 · 👤 alice 飞书私聊'},
    canonical_view: {
      up_next: {kind: 'prepared_idle', title: 'round_4_next', launcher_path: '/mnt/shared/exp/round_4_next/run_8gpu.sh', launcher_script: 'run_8gpu.sh', idle_seconds: 8100},
      vitals: [], recent_wave: {total_count: 0, items: []}, spine: {kind: 'research_spine', mainline: [], falsified_hypotheses: [], engineering_faults: []},
    },
  });
  assert.match(idleHtml, /cd &#39;\/mnt\/shared\/exp\/round_4_next&#39; &amp;&amp; bash &#39;run_8gpu\.sh&#39;/);
  assert.equal(ctx.buildUnifiedTopicModel({
    topic_kind: 'companion', companion: {id: 'c1'},
    subscription: {route: 'feishu-dm', preset: 'core', subscribed: true, label: '核心看护 · 👤 alice 飞书私聊'},
  }).subscription.buttonText, '🔔 核心看护 · 👤 alice 飞书私聊');

  const cleanHtml = ctx.companionDetailHTML({
    id: 'companion-done', title: 'Completed Cleanly', overall_status: 'completed',
    snapshot: {mode: 'topic_workspace', rounds: [{name: 'exp_r1', status: 'completed', metric_text: 'F1 0.85', output_path: '/mnt/shared/r1'}]},
  });
  assert.doesNotMatch(cleanHtml, /id="topic-l1-vitals"/);
});

test('Research stage SVG graph, single-leaf self-healing reroot banner, ?focus deep-link highlighting, and unified tasks tab attribution', async () => {
  const focusedTargets = [];
  const apiCalls = [];
  const {ctx, $} = createCompanionEnv({
    page: 'companion',
    document: {
      addEventListener() {},
      querySelectorAll: () => [],
      querySelector: sel => ({
        sel,
        classList: {add(cls) { focusedTargets.push({sel, cls}); }},
        scrollIntoView() {},
        focus() {},
      }),
    },
    api: async (url, body) => {
      apiCalls.push({url, body});
      if (url === 'topics/companion-leaf-1') {
        return {
          topic_kind: 'companion',
          timeline_id: 'timeline-leaf-1',
          companion_id: 'companion-leaf-1',
          companion: {
            id: 'companion-leaf-1', title: '1M Student Leaf Output', owner: 'alice',
            path: '/mnt/shared/distill/outputs/1m_student_with256v', timeline_id: 'timeline-leaf-1', overall_status: 'failed',
            suggested_parent_workspace: {path: '/mnt/shared/distill/outputs', sibling_count: 6, label: 'outputs 工作区'},
            snapshot: {mode: 'training_dir', summary_line: 'step 400 / 2000', metrics: {global_step: 400, max_steps: 2000, latest_loss: 0.62}, root_cause: 'RuntimeError: size mismatch for embed_tokens.weight'},
          },
          subscription: {route: 'conversation:bind-alice', preset: 'core', morning_digest: true, subscribed: true, label: '👤 alice 飞书私聊'},
        };
      }
      return {};
    },
  });

  const graphHtml = ctx.companionResearchGraphSectionHTML({
    id: 'companion-g1', title: 'Auto Research <Graph>', timeline_id: 'tl-g1',
    snapshot: {
      mode: 'batch_shards',
      research_graph: {
        kind: 'batch_rounds',
        reference_lane_id: 'round-2-lane-1',
        rounds: [
          {
            id: 'round-1', index: 1, title: '第 1 轮 · 12/11 批次', status: 'attention', badge_text: '⚠ 2 断链未起', has_issue: true,
            lanes: [{
              id: 'round-1-lane-1', label: 'report-oct-1m', status: 'waiting_primary', has_issue: true,
              diagnosis: 'smoke-v1 空产出 0 条后重试 smoke-v2 通过，full 未启动',
              nodes: [
                {id: 'n1', col: 0, title: 'smoke-v1', status: 'failed', status_label: '空产出 0 条', metric_text: '0 条', is_issue: true},
                {id: 'n2', col: 1, title: 'smoke-v2', status: 'completed', status_label: '重试通过', metric_text: '16 条', is_issue: false},
              ],
              edges: [{from: 'n1', to: 'n2', kind: 'retry', label: '重试修复'}],
            }],
          },
          {
            id: 'round-2', index: 2, title: '第 2 轮 · 12/14 批次', status: 'attention', badge_text: '🔴 1 启动异常', has_issue: true,
            lanes: [
              {id: 'round-2-lane-1', label: 'slice-1101', status: 'completed', has_issue: false, is_latest: true, output_path: '/mnt/nas/vol/1101/predictions.jsonl.gz', diagnosis: 'full-v1 已完成 · 200,000 条', nodes: [{id: 'r2n2', col: 0, title: 'full-v1', status: 'completed', status_label: '最新完成', metric_text: '200,000 条', is_latest: true}], edges: []},
              {id: 'round-2-lane-2', label: 'slice-1110', status: 'incomplete', has_issue: true, diagnosis: 'full-v1 缺少 state.sqlite', nodes: [{id: 'r2b2', col: 0, title: 'full-v1', status: 'incomplete', status_label: '缺 state.sqlite', metric_text: '启动异常', is_issue: true}], edges: []},
            ],
          },
        ],
        cross_edges: [{from_round: 'round-1', to_round: 'round-2', from_lane: 'round-1-lane-1', to_lane: 'round-2-lane-1', kind: 'progression'}],
      },
      shards: [],
    },
  });
  assert.match(graphHtml, /<svg [\s\S]*?20万条[\s\S]*?companion-inspector-bar is-problem[\s\S]*?slice-1110[\s\S]*?full-v1 缺少 state\.sqlite[\s\S]*?对比正常参照：<code>slice-1101<\/code>/);

  await ctx.showCompanionPage({type: 'companion', id: 'companion-leaf-1', focus: 'diagnosis'});
  assert.equal(apiCalls[0].url, 'topics/companion-leaf-1');
  assert.equal($('companion-page-title').textContent, '1M Student Leaf Output');
  assert.match($('companion-reroot-slot').innerHTML, /🧭 当前仅挂载单子目录，发现上级工作区含 <strong>6<\/strong> 项同组实验[\s\S]*?data-companion-reroot="companion-leaf-1"[\s\S]*?一键切换至上级工作区/);
  assert.match($('companion-page-toolbar').innerHTML, /🔔 核心看护 · 👤 alice 飞书私聊/);
  assert.doesNotMatch($('companion-page-toolbar').innerHTML, /Timeline →/);
  assert.equal(focusedTargets[0].cls, 'is-focus-target');
  assert.match(focusedTargets[0].sel, /#topic-l1-vitals/);

  const appSource = fs.readFileSync('loop_anything/web/app.js', 'utf8');
  assert.match(appSource, /\['companion','timelines','timeline','runs','run-list'\]\.includes\(page\)\?'tasks'/);
  assert.doesNotMatch(appSource, /page==='companion'\?'overview'/);
});

test('Feishu 2-preset + 09:30 morning digest subscription modal auto-preselects owner DM, locks group outlets to stop_loss, and blocks unbound empty submissions', async () => {
  let outletsPayload = {
    outlets: [
      {id: 'conversation:dm-alice', kind: 'conversation', label: '👤 alice 飞书私聊', is_group: false, owner: 'alice', chat_type: 'p2p'},
      {id: 'channel:team-group', kind: 'channel', label: '📢 检索研究团队群', is_group: true},
    ],
    owner_defaults: {alice: {route: 'conversation:dm-alice', preset: 'core', label: '👤 alice 飞书私聊'}},
  };
  const submitted = [];
  const {ctx, $, listeners} = createCompanionEnv({
    api: async (url, body) => {
      if (url === 'topics/tl-alice-1') {
        return {
          topic_kind: 'companion', timeline_id: 'tl-alice-1', companion_id: 'comp-alice-1',
          companion: {id: 'comp-alice-1', title: 'Alice Distill', owner: 'alice', timeline_id: 'tl-alice-1', overall_status: 'running'},
          subscription: {route: '', subscribed: false},
          outlets: outletsPayload,
        };
      }
      if (url === 'topics/tl-alice-1/subscribe') {
        submitted.push(body);
        return {ok: true, subscription: body};
      }
      return {};
    },
  });
  $('companion-sub-stall').value = '30';
  $('companion-sub-valid-rate').value = '80';
  $('companion-sub-preset-core').checked = true;
  $('companion-sub-digest').checked = true;

  await ctx.openTopicSubscribeDialog('tl-alice-1');
  assert.equal($('companion-sub-dialog').open, true);
  assert.equal($('companion-sub-bind-guide').hidden, true);
  assert.match($('companion-sub-outlet').innerHTML, /value="conversation:dm-alice"[^>]*selected/);
  assert.equal($('companion-sub-preset-core').checked, true);
  assert.equal($('companion-sub-digest').checked, true);

  // Switching to team group locks preset to stop_loss
  $('companion-sub-outlet').value = 'channel:team-group';
  ctx.syncSubscriptionDialogState('companion-sub', outletsPayload);
  assert.equal($('companion-sub-preset-stoploss').checked, true);
  assert.equal($('companion-sub-preset-core').disabled, true);
  assert.equal($('companion-sub-group-hint').hidden, false);

  const submitDialog = async () => {
    for (const fn of listeners.get('submit') || []) {
      fn({target: {id: 'companion-sub-form', querySelector: () => ({disabled: false})}, preventDefault() {}});
    }
    await new Promise(r => setImmediate(r));
  };
  await submitDialog();
  assert.equal(submitted.length, 1);
  assert.equal(submitted[0].route, 'channel:team-group');
  assert.equal(submitted[0].preset, 'stop_loss');
  assert.equal(submitted[0].morning_digest, true);
  assert.equal(Object.hasOwn(submitted[0], 'destination'), false);

  // Unbound state ignores blank cc_connect channels, shows bind guide, and blocks empty destination submit
  outletsPayload = {
    outlets: [],
    owner_defaults: {},
    channels: [{id: 'agent-bot-map', label: 'Agent Bot 映射', kind: 'cc_connect', is_group: false, destination: ''}],
    channel_configs: {'agent-bot-map': {label: 'Agent Bot 映射', destination: '', cc_connect: {project: 'research-bot', platform: 'feishu'}}},
  };
  assert.deepEqual(Array.from(ctx.buildUnifiedOutletsPool(outletsPayload)), []);
  assert.equal(ctx.pickSmartSubscriptionDefault(outletsPayload, 'alice', null).hasOutlets, false);
  const fallbackPool = Array.from(ctx.buildUnifiedOutletsPool({
    channel_configs: {
      'agent-bot-map': {label: 'Agent Bot 映射', destination: '', cc_connect: {project: 'research-bot', platform: 'feishu'}},
      'webhook-team': {label: 'Webhook 告警群', is_group: true, command: ['send-hook']},
    },
  }));
  assert.equal(fallbackPool.length, 1);
  assert.equal(fallbackPool[0].id, 'webhook-team');

  $('companion-sub-outlet').value = '';
  await ctx.openTopicSubscribeDialog('tl-alice-1');
  assert.equal($('companion-sub-bind-guide').hidden, false);
  assert.equal($('companion-sub-outlet-builder').hidden, false);
  assert.doesNotMatch($('companion-sub-outlet').innerHTML, /agent-bot-map/);
  await submitDialog();
  assert.equal(submitted.length, 1);
  assert.equal($('companion-sub-error').hidden, false);
  assert.match($('companion-sub-error').textContent, /绑定/);
});

test('Wide L3 flow graphs default open inside an independent scroll viewport without shrinking below readable autoZoom, and CSS prevents full-page overflow', () => {
  const {ctx} = createCompanionEnv();
  const makeWideGraph = kind => ({
    kind,
    reference_lane_id: 'round-1-lane-1',
    rounds: Array.from({length: 10}, (_, i) => ({
      id: `round-${i + 1}`,
      index: i + 1,
      title: `第 ${i + 1} 轮 · 批次`,
      status: i === 9 ? 'attention' : 'completed',
      badge_text: i === 9 ? '1 未完' : '✅ 全部完成',
      has_issue: i === 9,
      task_names: [`slice-${i + 1}`],
      lanes: [{
        id: `round-${i + 1}-lane-1`,
        label: `slice-${i + 1}`,
        status: i === 9 ? 'incomplete' : 'completed',
        has_issue: i === 9,
        diagnosis: i === 9 ? '缺少 state.sqlite' : '200,000 条',
        nodes: [
          {id: `n-${i}-0`, col: 0, title: 'smoke-v1', status: 'completed', status_label: '完', metric_text: '16 条'},
          {id: `n-${i}-1`, col: 1, title: 'full-v1', status: i === 9 ? 'incomplete' : 'completed', status_label: i === 9 ? '缺 state.sqlite' : '完', metric_text: i === 9 ? '异常' : '200,000 条', is_issue: i === 9},
        ],
        edges: [{from: `n-${i}-0`, to: `n-${i}-1`, kind: 'normal'}],
      }],
    })),
    cross_edges: [],
  });

  const batchHtml = ctx.companionDetailHTML({
    id: 'comp-wide-batch',
    title: 'Wide Batch Shards',
    overall_status: 'running',
    stage_summary: {smoke: {completed: 10}, full: {completed: 9, incomplete: 1}},
    snapshot: {
      mode: 'batch_shards',
      primary_stage: 'full',
      stages: ['smoke', 'full'],
      stage_summary: {smoke: {completed: 10}, full: {completed: 9, incomplete: 1}},
      research_graph: makeWideGraph('batch_rounds'),
      shards: [{name: 'slice-1', status: 'completed', row_count: 200000, stages: {smoke: {status: 'completed'}, full: {status: 'completed'}}}],
    },
  });
  assert.match(batchHtml, /<details class="spine-graph-fold" open><summary>批次分片流转图（框内左右滑动查看） ▾<\/summary>/);
  const extentMatch = batchHtml.match(/class="companion-graph-extent" style="width:(\d+)px;height:(\d+)px"/);
  assert.ok(extentMatch, 'Expected .companion-graph-extent dimensions');
  assert.ok(Number(extentMatch[1]) > 2000, `Expected wide graph extent > 2000px, got ${extentMatch[1]}`);
  const scaleMatch = batchHtml.match(/class="companion-graph-canvas" style="width:\d+px;height:\d+px;transform:scale\(([\d.]+)\)"/);
  assert.ok(scaleMatch && Number(scaleMatch[1]) >= 0.85, `Expected readable autoZoom >= 0.85, got ${scaleMatch?.[1]}`);

  const researchHtml = ctx.companionDetailHTML({
    id: 'comp-wide-res',
    title: 'Wide Research Pipeline',
    overall_status: 'completed',
    snapshot: {
      mode: 'topic_workspace',
      research_graph: makeWideGraph('topic_pipeline'),
      rounds: [{name: 'r1', status: 'completed', metric_text: 'F1 0.85'}],
    },
  });
  assert.match(researchHtml, /<details class="spine-graph-fold" open><summary>阶段依赖流转图（框内左右滑动查看） ▾<\/summary>/);

  const styleCss = fs.readFileSync('loop_anything/web/style.css', 'utf8');
  const companionCss = fs.readFileSync('loop_anything/web/companion.css', 'utf8');
  assert.match(styleCss, /main\s*\{[^}]*overflow-x:\s*clip/);
  assert.match(companionCss, /\.topic-layer\s*\{[\s\S]*?grid-template-columns:\s*minmax\(0,\s*1fr\)/);
  assert.match(companionCss, /\.companion-graph-scroll\s*\{[\s\S]*?overflow:\s*auto[\s\S]*?overscroll-behavior:\s*contain/);
  assert.match(companionCss, /\.companion-graph-extent\s*\{[^}]*margin:\s*0;/);
});

test('Subscription dialog plain-language copy, origin_route top option, shared-bot custom outlet creation, refresh list, and inline test notification', async () => {
  const indexHtml = fs.readFileSync('loop_anything/web/index.html', 'utf8');
  assert.match(indexHtml, /class="topic-sub-explainer"[\s\S]*?不用一直开着网页盯进度[\s\S]*?查日志/);
  assert.match(indexHtml, /🎯 个人全程看护（推荐发给负责人私聊）/);
  assert.match(indexHtml, /🛡️ 仅重大异常与最优捷报（推荐发给团队群）/);
  assert.match(indexHtml, /🌅 每日 09:30 早间巡检汇总/);
  assert.doesNotMatch(indexHtml, /P0 止损 \+ P1 烧卡前/);

  let outletsState = {
    outlets: [
      {id: 'conversation:dm-alice', kind: 'conversation', label: '👤 alice 飞书私聊', is_group: false, owner: 'alice'},
    ],
    owner_defaults: {},
    cc_connect: {
      configured: true,
      bots: [{project: 'research-bot', platform: 'feishu', label: 'research-bot (feishu)', selectable: true}],
    },
  };
  const createdOutlets = [];
  const testNotifies = [];
  let failNextTest = false;

  const {ctx, $, listeners} = createCompanionEnv({
    api: async (url, body) => {
      if (url === 'topics/tl-shared-1') {
        return {
          topic_kind: 'native_run',
          timeline_id: 'tl-shared-1',
          origin_route: 'conversation:origin-thread-1',
          origin_outlet_label: '👤 李四 发起私聊',
          timeline: {id: 'tl-shared-1', title: 'Shared Bot Experiment', owner: 'zhangsan'},
          runs: [{id: 'run-s1', title: 'Shared Run', status: 'running'}],
          subscription: {route: '', subscribed: false},
          outlets: outletsState,
        };
      }
      if (url === 'notification-channels') {
        return outletsState;
      }
      if (url === 'notification-outlets') {
        createdOutlets.push(body);
        const cid = `zhangsan-${createdOutlets.length}`;
        const newOutlet = {
          id: cid,
          kind: 'channel',
          label: body.label,
          destination: `feishu:${body.destination}`,
          is_group: Boolean(body.is_group),
          owner: body.owner || '',
          project: body.bot?.project || 'research-bot',
        };
        outletsState = {
          ...outletsState,
          outlets: [...outletsState.outlets, newOutlet],
          owner_defaults: body.owner ? {...outletsState.owner_defaults, [body.owner]: {route: cid, label: newOutlet.label}} : outletsState.owner_defaults,
        };
        return {ok: true, outlet_id: cid, outlet: newOutlet, outlets: outletsState};
      }
      if (url === 'topics/tl-shared-1/notify-test') {
        testNotifies.push(body);
        if (failNextTest) {
          return {ok: false, delivered: false, route: body.route, error: 'cc-connect Unix socket 未连接'};
        }
        return {ok: true, delivered: true, route: body.route, outlet_label: '👤 张三 飞书私聊', receipt: {status: 'sent', delivered: true}};
      }
      return {};
    },
  });

  await ctx.openTopicSubscribeDialog('tl-shared-1');
  // 1. origin_route is pinned at the very top as 💬 原发起会话（原出口 · ...） and auto-selected when owner 'zhangsan' has no DM yet
  const initialOpts = $('companion-sub-outlet').innerHTML;
  assert.match(initialOpts, /^<option value="conversation:origin-thread-1"[^>]*selected>💬 原发起会话（原出口 · 李四 发起私聊）<\/option>/);
  assert.match(initialOpts, /关闭飞书推送（仅在网页看板查看）/);
  assert.equal($('companion-sub-bot-hint').textContent, 'research-bot');
  assert.equal($('companion-sub-no-cc-hint').hidden, true);
  assert.match($('companion-sub-new-bot').innerHTML, /research-bot/);

  // 2. Open "+ 配置新用户 / 群出口", fill fields WITHOUT clicking save first, and click "📨 发送测试通知" directly -> auto-saves outlet & sends test!
  const fireClick = async btnObj => {
    for (const fn of listeners.get('click') || []) {
      fn({target: {closest: sel => (sel === 'button' ? btnObj : null)}});
    }
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
  };

  await fireClick({dataset: {toggleOutletBuilder: 'companion-sub'}});
  assert.equal($('companion-sub-outlet-builder').hidden, false);
  $('companion-sub-new-bot').value = JSON.stringify({project: 'research-bot', platform: 'feishu'});
  $('companion-sub-new-type').value = 'p2p';
  $('companion-sub-new-label').value = '张三 飞书私聊';
  $('companion-sub-new-owner').value = 'zhangsan';
  $('companion-sub-new-dest').value = 'ou_zhangsan_123';

  await fireClick({id: 'companion-sub-test-btn', dataset: {}, textContent: '📨 发送测试通知', disabled: false});
  assert.equal(createdOutlets.length, 1);
  assert.deepEqual(JSON.parse(JSON.stringify(createdOutlets[0])), {
    label: '张三 飞书私聊',
    destination: 'ou_zhangsan_123',
    bot: {project: 'research-bot', platform: 'feishu'},
    is_group: false,
    owner: 'zhangsan',
  });
  assert.equal($('companion-sub-outlet').value, 'zhangsan-1');
  assert.equal($('companion-sub-outlet-builder').hidden, true);
  assert.equal(testNotifies.length, 1);
  assert.deepEqual(JSON.parse(JSON.stringify(testNotifies[0])), {route: 'zhangsan-1', preset: 'core'});
  assert.equal($('companion-sub-test-status').hidden, false);
  assert.match($('companion-sub-test-status').className, /is-success/);
  assert.match($('companion-sub-test-status').textContent, /✓ 测试消息已发送至「👤 张三 飞书私聊」，请前往飞书确认/);

  // 3. Test failure renders prominent red status banner with backend error detail
  failNextTest = true;
  await fireClick({id: 'companion-sub-test-btn', dataset: {}, textContent: '📨 发送测试通知', disabled: false});
  assert.match($('companion-sub-test-status').className, /is-error/);
  assert.match($('companion-sub-test-status').textContent, /✕ 测试发送失败：cc-connect Unix socket 未连接/);

  // 4. Refresh outlets list picks up newly bound session
  outletsState.outlets.push({id: 'conversation:dm-wangwu', kind: 'conversation', label: '👤 wangwu 飞书私聊', is_group: false, owner: 'wangwu'});
  await fireClick({dataset: {refreshOutlets: 'companion-sub'}, disabled: false});
  assert.match($('companion-sub-outlet').innerHTML, /👤 wangwu 飞书私聊/);
});
