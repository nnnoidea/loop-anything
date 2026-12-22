'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');

function createContext(extra = {}) {
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const ctx = vm.createContext({
    document: {addEventListener() {}, querySelector() { return null; }, querySelectorAll() { return []; }},
    $: () => null,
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
  vm.runInContext(fs.readFileSync('loop_anything/web/companion.js', 'utf8'), ctx);
  return ctx;
}

test('Unified batch topic renders North Star valid-rate warning, L1 silent degradation, L2 Top-5 wave, L3 throughput funnel without hypothesis placeholders, and never hides anomalies behind round strips', () => {
  const ctx = createContext();
  ctx.item = {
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
          name: 'slice-20261101-sample200k',
          status: 'completed',
          is_latest_completion: true,
          row_count: 200000,
          output_path: '/mnt/nas/vol/alice/distill/1m/slice-20261101-sample200k/full-v1/predictions.schema-v2.jsonl.gz',
          completed_at: '2026-12-14 13:00:02',
          updated_at: '2026-12-14 13:00:02',
          stages: {
            smoke: {name: 'smoke-v1', status: 'completed', row_count: 16, attempts: 1},
            full: {name: 'full-v1', status: 'completed', row_count: 200000, attempts: 1},
          },
        },
        {
          name: 'report-oct-1m',
          status: 'waiting_primary',
          status_detail: '仅完成 smoke-v2（16 条），全量 full 尚未启动',
          smoke_row_count: 16,
          updated_at: 100,
          stages: {smoke: {name: 'smoke-v2', status: 'completed', row_count: 16, attempts: 2}, full: {status: 'pending'}},
        },
      ],
    },
  };

  // Overview card: escapes HTML, never renders split "Timeline →" button, and NEVER hides 67.6% degradation behind roundStrip!
  const panelHtml = vm.runInContext('companionOverviewPanelHTML([item])', ctx);
  assert.match(panelHtml, /Distill &lt;Teacher&gt; 1M/);
  assert.doesNotMatch(panelHtml, /Distill <Teacher> 1M/);
  assert.match(panelHtml, /外部目录 · 只读/);
  assert.match(panelHtml, /👤 alice 飞书私聊/);
  assert.match(panelHtml, /valid 67\.6%/);
  assert.match(panelHtml, /格式回退偏高 32\.4%/);
  assert.doesNotMatch(panelHtml, /Timeline →/);

  // 3-Layer Unified Detail: North Star bar + L1 Vitals + L2 Wave + L3 Throughput Funnel (zero hypothesis placeholders!)
  const detailHtml = vm.runInContext('companionDetailHTML(item)', ctx);
  assert.match(detailHtml, /id="topic-north-star"/);
  assert.match(detailHtml, /📦 有效产出: <strong>340万条<\/strong>/);
  assert.match(detailHtml, /🟠 质量护栏: valid 67\.6%/);
  assert.match(detailHtml, /复制可用分片路径/);
  assert.match(detailHtml, /id="topic-l1-vitals"/);
  assert.match(detailHtml, /🟠 静默退化/);
  assert.match(detailHtml, /id="topic-l2-section"/);
  assert.match(detailHtml, /重试修复/);
  assert.match(detailHtml, /id="topic-l3-section"/);
  assert.match(detailHtml, /阶段吞吐漏斗/);
  assert.match(detailHtml, /下游就绪/);
  assert.doesNotMatch(detailHtml, /假设/);

  // Multi-task search & summary generation
  const summary1m = vm.runInContext(`
    companionCache.uiState.query = '1m';
    const tasks = filterCompanionTasks(normalizeCompanionTasks(item), companionCache.uiState);
    buildCompanionTasksSummaryText(item, tasks, null);
  `, ctx);
  assert.match(summary1m, /report-oct-1m/);
  assert.doesNotMatch(summary1m, /slice-20261101/);
  assert.match(summary1m, /冒烟 16 条/);
});

test('Research topic separates Champion vs regressed Latest, extracts bottom-of-stack root cause (no Traceback header), collapses L1 when healthy completed, and dichotomizes falsified hypotheses vs engineering faults', () => {
  const ctx = createContext();

  // 1. Reverse bottom-of-stack root cause extraction never outputs "Traceback (most recent call last)"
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

  // 2. Full research canonical_view with Champion vs regressed Latest, L1 blast radius + auto-retry + secondary drawer, L2 native 15m gate, L3 research_spine
  ctx.researchTopic = {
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
        champion: {
          name: 'coverage_first',
          metric_name: 'F1',
          metric_value: '0.842',
          delta_vs_baseline: '+2.8% vs baseline',
          guardrail_ok: true,
          guardrail_text: '✓ 达标',
          output_path: '/mnt/shared/ranking/coverage_first/ckpt-best',
        },
        latest_completion: {name: 'r5_high_temp_ablation', latest_is_regressed: true},
        latest_is_regressed: true,
      },
      vitals: [
        {
          name: 'r6_distill_worker',
          five_state: 'stopped',
          stopped_seconds: 23880, // 6h38m
          root_cause: 'Traceback (most recent call last):',
          log_tail: pyTrace,
          rerun_hint: "cd '/mnt/shared/ranking/r6' && bash 'run_8gpu.sh'",
          blast_radius: {blocked_downstream_count: 2},
          auto_retry: {attempt: 2, max_attempts: 3},
        },
      ],
      up_next: {
        kind: 'native_gate',
        title: 'R7 · lv1cap_nested_1.2m',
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
          {name: 'random_baseline', role: 'baseline', metric_text: 'F1 0.819'},
          {name: 'hard_neg_v1', role: 'promoted', metric_text: 'F1 0.831', delta_vs_baseline: '+1.5%'},
          {name: 'coverage_first', role: 'champion', metric_text: 'F1 0.842', delta_vs_baseline: '+2.8%'},
          {name: 'R7 · lv1cap_nested', role: 'in_flight', metric_text: '待上卡'},
        ],
        falsified_hypotheses: [
          {name: 'r5_high_temp_ablation', metric_text: 'F1 0.829', delta_text: '-1.3% vs champion'},
        ],
        engineering_faults: [
          {name: 'r6_distill_worker', root_cause: pyTrace, stopped_text: '已停摆 6h38m'},
        ],
      },
    },
  };

  const html = vm.runInContext('unifiedTopicBodyHTML(researchTopic)', ctx);
  // North Star: Champion + regressed latest caution + copy best artifact
  assert.match(html, /🏆 当前最优: <code>coverage_first<\/code> \(F1 0\.842, <em class="ns-delta">\+2\.8% vs baseline<\/em>\)/);
  assert.match(html, /护栏: ✓ 达标/);
  assert.match(html, /最新轮 r5_high_temp_ablation 掉点已归档/);
  assert.match(html, /复制 🏆 最佳达标产物/);

  // L1: 6h38m stopped duration, bottom-of-stack root cause, blast radius, auto-retry, secondary drawer (log not bare on top level)
  assert.match(html, /🔴 已停摆 6h38m/);
  assert.match(html, /\[FileNotFoundError\] Missing checkpoint/);
  assert.doesNotMatch(html.split('<details class="vital-drawer">')[0], /Traceback \(most recent call last\)/);
  assert.match(html, /💥 阻塞下游 2 项/);
  assert.match(html, /🔄 第 2\/3 次自动重试中/);
  assert.match(html, /展开日志尾部 \/ 补跑命令 ▾/);

  // L2: Native Run 15m soft gate release & pause buttons + recipe diff chips
  assert.match(html, /⏭ 下一步待跑/);
  assert.match(html, /15m 软闸门倒计时/);
  assert.match(html, /data-topic-gate-release="run-r7"/);
  assert.match(html, /data-topic-gate-pause="run-r7"/);
  assert.match(html, /sampling=coverage_first/);

  // L3: Mainline + strict dichotomy between gray "× 假设已证伪" pill and red "🔧 工程故障未测出" card
  assert.match(html, /spine-falsified-pill[\s\S]*?× r5_high_temp_ablation/);
  assert.match(html, /spine-fault-card[\s\S]*?🔧 r6_distill_worker[\s\S]*?\[FileNotFoundError\]/);

  // Header badges & amber bare-running subscription alert capsule
  const model = ctx.buildUnifiedTopicModel(ctx.researchTopic);
  const badgesHtml = ctx.renderTopicHeaderBadgesHTML(model);
  const subBtnHtml = ctx.renderTopicSubscribeButtonHTML(model);
  assert.match(badgesHtml, /托管 Loop Run/);
  assert.match(badgesHtml, /所属目标：月度检索合版/);
  assert.match(badgesHtml, /同专题演进 \(第 4\/5 轮 · 横向对比 →\)/);
  assert.match(subBtnHtml, /🔕 裸跑无飞书告警 · 开启止损/);

  // 3. When topic is 100% healthy & completed, L1 collapses to 0 rows!
  ctx.healthyCompleted = {
    id: 'companion-done',
    title: 'Completed Cleanly',
    overall_status: 'completed',
    snapshot: {
      mode: 'topic_workspace',
      rounds: [{name: 'exp_r1', status: 'completed', metric_text: 'F1 0.85', output_path: '/mnt/shared/r1'}],
    },
  };
  const cleanHtml = vm.runInContext('companionDetailHTML(healthyCompleted)', ctx);
  assert.doesNotMatch(cleanHtml, /id="topic-l1-vitals"/);
});

test('companionResearchGraphSectionHTML renders stage frames, SVG Bezier edges, and bottom inspector comparison', () => {
  const ctx = createContext();
  ctx.graphItem = {
    id: 'companion-g1',
    title: 'Auto Research <Graph>',
    timeline_id: 'tl-g1',
    snapshot: {
      mode: 'batch_shards',
      research_graph: {
        kind: 'batch_rounds',
        reference_lane_id: 'round-2-lane-1',
        rounds: [
          {
            id: 'round-1',
            index: 1,
            title: '第 1 轮 · 12/11 批次',
            status: 'attention',
            badge_text: '⚠ 2 断链未起',
            has_issue: true,
            task_names: ['slice-1028', 'report-oct-1m'],
            lanes: [
              {
                id: 'round-1-lane-1',
                label: 'report-oct-1m',
                status: 'waiting_primary',
                has_issue: true,
                diagnosis: 'smoke-v1 空产出 0 条后重试 smoke-v2 通过，full 未启动',
                nodes: [
                  {id: 'n1', col: 0, title: 'smoke-v1', status: 'failed', status_label: '空产出 0 条', metric_text: '0 条', is_issue: true},
                  {id: 'n2', col: 1, title: 'smoke-v2', status: 'completed', status_label: '重试通过', metric_text: '16 条', is_issue: false},
                ],
                edges: [{from: 'n1', to: 'n2', kind: 'retry', label: '重试修复'}],
              },
            ],
          },
          {
            id: 'round-2',
            index: 2,
            title: '第 2 轮 · 12/14 批次',
            status: 'attention',
            badge_text: '🔴 1 启动异常',
            has_issue: true,
            task_names: ['slice-1101', 'slice-1110'],
            lanes: [
              {
                id: 'round-2-lane-1',
                label: 'slice-1101',
                status: 'completed',
                has_issue: false,
                is_latest: true,
                output_path: '/mnt/nas/vol/1101/predictions.jsonl.gz',
                diagnosis: 'full-v1 已完成 · 200,000 条',
                nodes: [{id: 'r2n2', col: 0, title: 'full-v1', status: 'completed', status_label: '最新完成', metric_text: '200,000 条', is_latest: true}],
                edges: [],
              },
              {
                id: 'round-2-lane-2',
                label: 'slice-1110',
                status: 'incomplete',
                has_issue: true,
                diagnosis: 'full-v1 缺少 state.sqlite',
                nodes: [{id: 'r2b2', col: 0, title: 'full-v1', status: 'incomplete', status_label: '缺 state.sqlite', metric_text: '启动异常', is_issue: true}],
                edges: [],
              },
            ],
          },
        ],
        cross_edges: [
          {from_round: 'round-1', to_round: 'round-2', from_lane: 'round-1-lane-1', to_lane: 'round-2-lane-1', kind: 'progression'},
        ],
      },
      shards: [],
    },
  };

  const graphHtml = vm.runInContext('companionResearchGraphSectionHTML(graphItem)', ctx);
  assert.match(graphHtml, /<svg /);
  assert.match(graphHtml, /20万条/);
  assert.match(graphHtml, /companion-inspector-bar is-problem/);
  assert.match(graphHtml, /slice-1110/);
  assert.match(graphHtml, /full-v1 缺少 state\.sqlite/);
  assert.match(graphHtml, /对比正常参照：<code>slice-1101<\/code>/);
});

test('Single-leaf self-healing reroot banner, ?focus deep-link highlighting, and app.js unified tasks tab attribution', async () => {
  const focusedTargets = [];
  const dom = {
    'companion-page-title': {textContent: ''},
    'companion-page-meta': {innerHTML: ''},
    'companion-page-toolbar': {innerHTML: ''},
    'companion-reroot-slot': {innerHTML: ''},
    'companion-detail-content': {innerHTML: '', clientWidth: 1280},
  };
  const sampleTopic = {
    topic_kind: 'companion',
    timeline_id: 'timeline-leaf-1',
    companion_id: 'companion-leaf-1',
    companion: {
      id: 'companion-leaf-1',
      title: '1M Student Leaf Output',
      owner: 'alice',
      path: '/mnt/shared/distill/outputs/1m_student_with256v',
      timeline_id: 'timeline-leaf-1',
      overall_status: 'failed',
      suggested_parent_workspace: {
        path: '/mnt/shared/distill/outputs',
        sibling_count: 6,
        label: 'outputs 工作区',
      },
      snapshot: {
        mode: 'training_dir',
        summary_line: 'step 400 / 2000',
        metrics: {global_step: 400, max_steps: 2000, latest_loss: 0.62},
        root_cause: 'RuntimeError: size mismatch for embed_tokens.weight',
      },
    },
    subscription: {
      route: 'conversation:bind-alice',
      preset: 'core',
      morning_digest: true,
      subscribed: true,
      label: '👤 alice 飞书私聊',
    },
    outlets: {
      outlets: [{id: 'conversation:bind-alice', kind: 'conversation', label: '👤 alice 飞书私聊', is_group: false, owner: 'alice'}],
      owner_defaults: {alice: {route: 'conversation:bind-alice', preset: 'core', label: '👤 alice 飞书私聊'}},
    },
  };

  const apiCalls = [];
  const ctx = createContext({
    page: 'companion',
    $: id => dom[id] || null,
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
      if (url === 'topics/companion-leaf-1') return sampleTopic;
      return {};
    },
  });

  await ctx.showCompanionPage({type: 'companion', id: 'companion-leaf-1', focus: 'diagnosis'});
  assert.equal(apiCalls[0].url, 'topics/companion-leaf-1');
  assert.equal(dom['companion-page-title'].textContent, '1M Student Leaf Output');
  assert.match(dom['companion-reroot-slot'].innerHTML, /🧭 当前仅挂载单子目录，发现上级工作区含 <strong>6<\/strong> 项同组实验/);
  assert.match(dom['companion-reroot-slot'].innerHTML, /data-companion-reroot="companion-leaf-1"/);
  assert.match(dom['companion-reroot-slot'].innerHTML, /一键切换至上级工作区/);
  assert.match(dom['companion-page-toolbar'].innerHTML, /🔔 核心看护 · 👤 alice 飞书私聊/);
  assert.doesNotMatch(dom['companion-page-toolbar'].innerHTML, /Timeline →/);
  assert.equal(focusedTargets[0].cls, 'is-focus-target');
  assert.match(focusedTargets[0].sel, /#topic-l1-vitals/);

  // Verify app.js maps both companion and timeline pages to the 'tasks' workbench tab!
  const appSource = fs.readFileSync('loop_anything/web/app.js', 'utf8');
  assert.match(appSource, /\['companion','timelines','timeline','runs','run-list'\]\.includes\(page\)\?'tasks'/);
  assert.doesNotMatch(appSource, /page==='companion'\?'overview'/);
});

test('Minimalist 2-preset + 09:30 morning digest subscription modal auto-preselects owner DM, auto-locks group outlets to stop_loss, and blocks empty destination when unbound', async () => {
  const listeners = new Map();
  const makeRadio = checked => ({checked, disabled: false});
  const elements = {
    'companion-sub-dialog': {open: false, showModal() { this.open = true; }, close() { this.open = false; }},
    'companion-sub-id': {value: ''},
    'companion-sub-companion-id': {value: ''},
    'companion-sub-heading': {textContent: ''},
    'companion-sub-owner': {value: ''},
    'companion-sub-stall': {value: '30'},
    'companion-sub-valid-rate': {value: '80'},
    'companion-sub-outlet': {innerHTML: '', value: '', selectedOptions: []},
    'companion-sub-preset-core': makeRadio(true),
    'companion-sub-preset-stoploss': makeRadio(false),
    'companion-sub-digest': {checked: true},
    'companion-sub-bind-guide': {hidden: true},
    'companion-sub-group-hint': {hidden: true},
    'companion-sub-presets': {querySelectorAll: () => []},
    'companion-sub-error': {hidden: true, textContent: ''},
  };

  let outletsPayload = {
    outlets: [
      {id: 'conversation:dm-alice', kind: 'conversation', label: '👤 alice 飞书私聊', is_group: false, owner: 'alice', chat_type: 'p2p'},
      {id: 'channel:team-group', kind: 'channel', label: '📢 检索研究团队群', is_group: true},
    ],
    owner_defaults: {
      alice: {route: 'conversation:dm-alice', preset: 'core', label: '👤 alice 飞书私聊'},
    },
  };

  const submitted = [];
  const ctx = createContext({
    $: id => elements[id] || null,
    document: {
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
    },
    api: async (url, body) => {
      if (url === 'topics/tl-alice-1') {
        return {
          topic_kind: 'companion',
          timeline_id: 'tl-alice-1',
          companion_id: 'comp-alice-1',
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

  // 1. Opening modal for unsubscribed Alice topic auto-preselects Alice's DM + core preset + 09:30 digest!
  await ctx.openTopicSubscribeDialog('tl-alice-1');
  assert.equal(elements['companion-sub-dialog'].open, true);
  assert.equal(elements['companion-sub-bind-guide'].hidden, true);
  assert.match(elements['companion-sub-outlet'].innerHTML, /value="conversation:dm-alice"[^>]*selected/);
  assert.doesNotMatch(elements['companion-sub-outlet'].innerHTML, /^<option value="" selected>暂不主动推送/);
  assert.equal(elements['companion-sub-preset-core'].checked, true);
  assert.equal(elements['companion-sub-digest'].checked, true);

  // 2. Switching outlet to a team group auto-locks preset to stop_loss and disables core!
  elements['companion-sub-outlet'].value = 'channel:team-group';
  ctx.syncSubscriptionDialogState('companion-sub', outletsPayload);
  assert.equal(elements['companion-sub-preset-stoploss'].checked, true);
  assert.equal(elements['companion-sub-preset-core'].disabled, true);
  assert.equal(elements['companion-sub-group-hint'].hidden, false);

  // Submit group subscription -> posts preset: 'stop_loss' with no empty destination field
  for (const fn of listeners.get('submit') || []) {
    fn({target: {id: 'companion-sub-form', querySelector: () => ({disabled: false})}, preventDefault() {}});
  }
  await new Promise(r => setImmediate(r));
  assert.equal(submitted.length, 1);
  assert.equal(submitted[0].route, 'channel:team-group');
  assert.equal(submitted[0].preset, 'stop_loss');
  assert.equal(submitted[0].morning_digest, true);
  assert.equal(Object.hasOwn(submitted[0], 'destination'), false);

  // 3. When NO Feishu sessions are captured yet — EVEN IF a cc_connect Agent Bot channel with destination="" exists in channels/channel_configs —
  //    buildUnifiedOutletsPool respects authoritative outlets: [], never re-adds blank cc_connect channel, shows "绑定" guide, and rejects empty submission!
  outletsPayload = {
    outlets: [],
    owner_defaults: {},
    channels: [{id: 'agent-bot-map', label: 'Agent Bot 映射', kind: 'cc_connect', is_group: false, destination: ''}],
    channel_configs: {
      'agent-bot-map': {label: 'Agent Bot 映射', destination: '', cc_connect: {project: 'research-bot', platform: 'feishu'}},
    },
  };
  assert.deepEqual(Array.from(ctx.buildUnifiedOutletsPool(outletsPayload)), []);
  assert.equal(ctx.pickSmartSubscriptionDefault(outletsPayload, 'alice', null).route, '');
  assert.equal(ctx.pickSmartSubscriptionDefault(outletsPayload, 'alice', null).hasOutlets, false);
  // Fallback when outlets array is omitted also skips blank cc_connect channels while keeping valid command channels!
  const fallbackPool = Array.from(ctx.buildUnifiedOutletsPool({
    channel_configs: {
      'agent-bot-map': {label: 'Agent Bot 映射', destination: '', cc_connect: {project: 'research-bot', platform: 'feishu'}},
      'webhook-team': {label: 'Webhook 告警群', is_group: true, command: ['send-hook']},
    },
  }));
  assert.equal(fallbackPool.length, 1);
  assert.equal(fallbackPool[0].id, 'webhook-team');

  elements['companion-sub-outlet'].value = '';
  await ctx.openTopicSubscribeDialog('tl-alice-1');
  assert.equal(elements['companion-sub-bind-guide'].hidden, false);
  assert.doesNotMatch(elements['companion-sub-outlet'].innerHTML, /agent-bot-map/);
  for (const fn of listeners.get('submit') || []) {
    fn({target: {id: 'companion-sub-form', querySelector: () => ({disabled: false})}, preventDefault() {}});
  }
  await new Promise(r => setImmediate(r));
  assert.equal(submitted.length, 1); // Did NOT submit a second bogus empty subscription!
  assert.equal(elements['companion-sub-error'].hidden, false);
  assert.match(elements['companion-sub-error'].textContent, /绑定/);
});

test('dedupCompanionRowStats prevents parent + nested shard double counting, disambiguates 1m search, and quotes shell rerun paths', () => {
  const ctx = createContext();
  const shards14 = Array.from({length: 14}, (_, i) => {
    const idx = i + 1;
    const is1m = idx >= 13;
    const done = idx <= 5;
    const inc = idx === 6;
    const name = is1m ? (idx === 13 ? 'eval-corpus-1m' : 'hard-neg-extra1m') : `slice-202611${String(idx).padStart(2, '0')}-sample200k`;
    return {
      parent_experiment: 'infer_teacher_batch_20261211',
      wrapper: '1m',
      name,
      qualified_name: `infer_teacher_batch_20261211/1m/${name}`,
      status: done ? 'completed' : (inc ? 'incomplete' : 'waiting_primary'),
      status_detail: done ? '200,000 条' : (inc ? '缺少 state.sqlite' : '仅完冒烟'),
      is_latest_completion: idx === 1,
      row_count: done ? 200000 : null,
      output_path: done ? `/mnt/nas/vol/batch/1m/${name}/full-v1/out.gz` : '',
    };
  });
  ctx.batchTopic = {
    id: 'comp-dedup',
    title: 'Dedup Test',
    path: '/mnt/nas/my team/distill',
    timeline_id: 'tl-dedup',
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

  const parsed = JSON.parse(vm.runInContext(`
    companionCache.uiState = {query: 'infer_teacher_batch_20261211', filter: 'all', selectedNames: new Set(), showSummaryBox: false};
    const all = normalizeCompanionTasks(batchTopic);
    const filtered = filterCompanionTasks(all, companionCache.uiState);
    const stats = dedupCompanionRowStats(filtered);
    JSON.stringify({len: filtered.length, totalRows: stats.totalRows, countLabel: stats.countLabel});
  `, ctx));
  assert.equal(parsed.len, 15);
  assert.equal(parsed.totalRows, 1000000);
  assert.equal(parsed.countLabel, '1 实验 + 14 子分片');

  const hits1m = JSON.parse(vm.runInContext(`
    companionCache.uiState.query = '1m';
    JSON.stringify(filterCompanionTasks(normalizeCompanionTasks(batchTopic), companionCache.uiState).map(t => t.short_shard_name));
  `, ctx));
  assert.deepEqual(hits1m, ['eval-corpus-1m', 'hard-neg-extra1m', 'random_1m_sft']);

  const rerunTxt = ctx.buildCompanionRerunChecklist(ctx.batchTopic, null);
  assert.match(rerunTxt, /cd '\/mnt\/nas\/my team\/distill\/dpo_next_exp' && bash 'scripts\/run dpo\.sh'/);
});

test('Backend Python canonical_view contract: array log_tail, spine mainline role labels, guardrail prefix dedup, and paused 15m soft-gate state', () => {
  const ctx = createContext();
  ctx.backendPayload = {
    topic_kind: 'companion',
    timeline_id: 'tl-contract-1',
    companion_id: 'companion-contract-1',
    companion: {id: 'companion-contract-1', timeline_id: 'tl-contract-1', title: 'Contract Verification', path: '/mnt/shared/exp'},
    subscription: {route: 'feishu-dm', preset: 'core', morning_digest: true, subscribed: true, label: '核心看护 · 👤 alice 飞书私聊'},
    canonical_view: {
      owner: 'alice',
      north_star: {
        mode: 'research',
        champion: {name: 'round_1_best', metric: 'eval_f1', value: 0.854, delta_vs_baseline: '+3.1%'},
        guardrail: {ok: true, status: 'ok', label: '护栏: ✓ 达标'},
      },
      vitals: [
        // Healthy unit with Python empty list log_tail: [] -> must NOT render an empty vital-drawer!
        {name: 'round_3_healthy', five_state: 'healthy', progress_pct: 45, progress_text: 'step 450/1000', log_tail: [], rerun_hint: ''},
        // Crashed unit with Python list[str] log_tail -> must join with newlines (no comma joining)
        {
          name: 'round_2_crash',
          five_state: 'stopped',
          stopped_seconds: 5400,
          root_cause: 'Traceback (most recent call last):',
          log_tail: ['Traceback (most recent call last):', '  File "train.py", line 88, in step', 'RuntimeError: NCCL watchdog collective timeout'],
          rerun_hint: "cd '/mnt/shared/exp/round_2_crash' && bash 'run_train.sh'",
        },
      ],
      up_next: {
        kind: 'prepared_idle',
        title: 'round_4_next',
        launcher_path: '/mnt/shared/exp/round_4_next/run_8gpu.sh',
        launcher_script: 'run_8gpu.sh',
        idle_seconds: 8100,
      },
      recent_wave: {total_count: 2, items: [{name: 'round_1_best', five_state: 'completed', metric_text: 'eval_f1=0.854', is_champion: true}]},
      spine: {
        kind: 'research_spine',
        mainline: [
          {name: 'round_0_baseline', role: 'baseline', label: '⚓ round_0_baseline', metric_text: 'eval_f1=0.823'},
          {name: 'round_1_best', role: 'champion', label: '🏆 round_1_best', metric_text: 'eval_f1=0.854'},
        ],
        falsified_hypotheses: [],
        engineering_faults: [],
        series: [
          {
            name: 'eval_f1',
            points: [
              {x: 0, y: 0.823, label: 'round_0_baseline'},
              {x: 'round_1_best', y: 0.854, label: 'round_1_best'},
            ],
          },
        ],
      },
    },
  };
  ctx.observationFigure = series => {
    for (const line of series) {
      assert.equal(typeof line.label, 'string');
      assert.ok(line.label.length > 0);
      for (const [x, y] of line.points) {
        assert.ok(Number.isFinite(x) && Number.isFinite(y));
      }
    }
    return `<svg data-test-series="${series[0].label}"></svg>`;
  };

  const html = vm.runInContext('unifiedTopicBodyHTML(backendPayload)', ctx);
  assert.match(html, /data-test-series="eval_f1"/);
  // No double "护栏: 护栏:"
  assert.doesNotMatch(html, /护栏:\s*护栏:/);
  assert.match(html, /护栏: ✓ 达标/);
  // Only 1 vital-drawer (for round_2_crash, NOT for round_3_healthy with log_tail: [])
  assert.equal((html.match(/class="vital-drawer"/g) || []).length, 1);
  // Log lines joined by newline rather than comma
  assert.match(html, /File &quot;train\.py&quot;, line 88, in step\nRuntimeError: NCCL watchdog collective timeout/);
  // Up-next launcher command cds into unit directory rather than workspace root with full path
  assert.match(html, /cd &#39;\/mnt\/shared\/exp\/round_4_next&#39; &amp;&amp; bash &#39;run_8gpu\.sh&#39;/);
  // Spine mainline role tag renders role title rather than repeating directory name twice
  assert.match(html, /⚓ 基线 Baseline/);
  assert.match(html, /🏆 当前擂主/);
  // Subscription button deduplicates preset prefix
  const model = ctx.buildUnifiedTopicModel(ctx.backendPayload);
  assert.equal(model.subscription.buttonText, '🔔 核心看护 · 👤 alice 飞书私聊');

  // Native Run paused at 15m soft gate hides [暂停拦截] and shows paused pill
  ctx.pausedNative = {
    topic_kind: 'native_run',
    timeline_id: 'tl-paused-gate',
    active_run: {id: 'run-g9', title: 'Gated Run', status: 'paused'},
    runs: [{id: 'run-g9', title: 'Gated Run', status: 'paused'}],
    canonical_view: {
      up_next: {
        kind: 'native_gate',
        title: 'r2',
        rationale: '已暂停拦截自动放行',
        gate: {run_id: 'run-g9', hook_firing: 'pre_burn_gate:r2:r1', paused: true, can_release: true, can_pause: false, remaining_seconds: null},
      },
      vitals: [],
      recent_wave: {total_count: 0, items: []},
      spine: {kind: 'research_spine', mainline: [], falsified_hypotheses: [], engineering_faults: []},
    },
  };
  const pausedHtml = vm.runInContext('unifiedTopicBodyHTML(pausedNative)', ctx);
  assert.match(pausedHtml, /⏸ 已暂停拦截（待手动放行）/);
  assert.match(pausedHtml, /data-topic-gate-release="run-g9"/);
  assert.doesNotMatch(pausedHtml, /data-topic-gate-pause/);
});
