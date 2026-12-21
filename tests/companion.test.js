'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');

function createContext() {
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const ctx = vm.createContext({
    document: {addEventListener() {}},
    $: () => ({}),
    page: 'overview',
    esc,
    runDate: v => String(v),
    routeHash: r => `#work/timelines/${r.id}`,
    toast() {},
    safely: fn => fn(),
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/companion.js', 'utf8'), ctx);
  return ctx;
}

test('companionOverviewPanelHTML and companionDetailHTML render latest completions, paths, filters, and path/volume summaries', () => {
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
    health: {
      status: 'attention',
      normal: false,
      summary: 'full 5/14 完成（1,000,000 条） · 3 项进行中 · 1 项启动异常 · 3 项仅完冒烟未起全量',
      counts: {total: 14, completed: 5, running: 3, stalled: 2, incomplete: 1, waiting_primary: 3, pending: 0},
    },
    latest_completion: {
      name: 'slice-20261101-sample200k',
      row_count: 200000,
      output_path: '/mnt/nas/vol/alice/distill/1m/slice-20261101-sample200k/full-v1/predictions.schema-v2.jsonl.gz',
      completed_at: '2026-12-14 13:00:02',
    },
    subscribed: true,
    subscription_label: 'cc-connect · research-bot',
    interval: 20,
    stall_minutes: 30,
    stage_summary: {
      smoke: {completed: 14, running: 0, stalled: 0, pending: 0},
      full: {completed: 5, running: 2, stalled: 3, pending: 4},
    },
    anomalies: [{kind: 'format_fallback', message: '格式回退偏高 33.9%'}],
    snapshot: {
      mode: 'batch_shards',
      primary_stage: 'full',
      stages: ['smoke', 'full'],
      latest_completion: {
        name: 'slice-20261101-sample200k',
        row_count: 200000,
        output_path: '/mnt/nas/vol/alice/distill/1m/slice-20261101-sample200k/full-v1/predictions.schema-v2.jsonl.gz',
        completed_at: '2026-12-14 13:00:02',
      },
      stage_summary: {
        smoke: {completed: 14, running: 0, stalled: 0, pending: 0},
        full: {completed: 5, running: 2, stalled: 3, pending: 4},
      },
      valid_rate: 0.661,
      metrics: {completion_pct: 35.7, processed_rows: 1000000},
      format_distribution: {valid: 661000, fallback: 339000},
      error_distribution: {none: 999998, truncated_image: 2},
      anomalies: [{kind: 'format_fallback', message: '格式回退偏高 33.9%'}],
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
    notifications: [{status: 'sent', route: 'cc_connect', at: 101, message: '战报测试'}],
  };

  const panelHtml = vm.runInContext('companionOverviewPanelHTML([item])', ctx);
  assert.match(panelHtml, /Distill &lt;Teacher&gt; 1M/);
  assert.doesNotMatch(panelHtml, /Distill <Teacher> 1M/);
  assert.match(panelHtml, /外部伴随 · 只读/);
  assert.match(panelHtml, /已订阅 · cc-connect · research-bot/);
  assert.match(panelHtml, /最新完成/);
  assert.match(panelHtml, /predictions\.schema-v2\.jsonl\.gz/);
  assert.match(panelHtml, /复制结果路径/);
  assert.match(panelHtml, /5\/14 \(3 停滞\)/);
  assert.match(panelHtml, /格式回退偏高 33\.9%/);

  const detailHtml = vm.runInContext('companionDetailHTML(item)', ctx);
  assert.match(detailHtml, /任务与路径清单/);
  assert.match(detailHtml, /重试修复/);
  assert.match(detailHtml, /200,000/);
  assert.match(detailHtml, /predictions\.schema-v2\.jsonl\.gz/);

  // Filter by "1m" and verify multi-task summary generation
  const summary1m = vm.runInContext(`
    companionCache.uiState.query = '1m';
    const tasks = filterCompanionTasks(normalizeCompanionTasks(item), companionCache.uiState);
    buildCompanionTasksSummaryText(item, tasks, null);
  `, ctx);
  assert.match(summary1m, /report-oct-1m/);
  assert.doesNotMatch(summary1m, /slice-20261101/);
  assert.match(summary1m, /冒烟 16 条/);
});

test('companionResearchGraphSectionHTML renders Run-style round frames, SVG Bezier edges, and side-by-side baseline comparison', () => {
  const ctx = createContext();
  ctx.graphItem = {
    id: 'companion-g1',
    title: 'Auto Research <Graph>',
    timeline_id: 'tl-g1',
    rounds_overview: {
      summary: '2 轮推进',
      rounds: [
        {id: 'round-1', index: 1, title: '第 1 轮 · 12/11 批次', status: 'attention', badge_text: '⚠ 2 断链未起', has_issue: true},
        {id: 'round-2', index: 2, title: '第 2 轮 · 12/14 批次', status: 'attention', badge_text: '🔴 1 启动异常', has_issue: true},
      ],
    },
    snapshot: {
      mode: 'batch_shards',
      research_graph: {
        kind: 'batch_rounds',
        summary: '识别出 2 轮实验推进，问题集中在第 1 轮与第 2 轮',
        reference_lane_id: 'round-2-lane-1',
        rounds: [
          {
            id: 'round-1',
            index: 1,
            title: '第 1 轮 · 12/11 批次',
            subtitle: '4/6 完成',
            status: 'attention',
            badge_text: '⚠ 2 断链未起',
            has_issue: true,
            task_names: ['sticker-1028', 'report-oct-1m'],
            lanes: [
              {
                id: 'round-1-lane-1',
                label: 'report-oct-1m',
                sublabel: '待起全量',
                member_count: 1,
                task_names: ['report-oct-1m'],
                status: 'waiting_primary',
                has_issue: true,
                diagnosis: 'smoke-v1 空产出 0 条后重试 smoke-v2 通过，full 未启动',
                nodes: [
                  {id: 'n1', col: 0, title: 'smoke-v1', status: 'failed', status_label: '空产出 0 条', metric_text: '0 条', is_issue: true},
                  {id: 'n2', col: 1, title: 'smoke-v2', status: 'completed', status_label: '重试通过', metric_text: '16 条', is_issue: false},
                  {id: 'n3', col: 2, title: 'full (未启动)', status: 'waiting_primary', status_label: '断链未起', metric_text: '待启动', is_issue: true},
                ],
                edges: [
                  {from: 'n1', to: 'n2', kind: 'retry', label: '重试修复'},
                  {from: 'n2', to: 'n3', kind: 'blocked', label: '断链未起'},
                ],
              },
            ],
            expanded_lanes: [],
          },
          {
            id: 'round-2',
            index: 2,
            title: '第 2 轮 · 12/14 批次',
            subtitle: '1/2 完成',
            status: 'attention',
            badge_text: '🔴 1 启动异常',
            has_issue: true,
            task_names: ['sticker-1101', 'sticker-1110'],
            lanes: [
              {
                id: 'round-2-lane-1',
                label: 'sticker-1101',
                sublabel: '最新完成',
                member_count: 1,
                task_names: ['sticker-1101'],
                status: 'completed',
                has_issue: false,
                is_latest: true,
                output_path: '/mnt/nas/vol/1101/predictions.schema-v2.jsonl.gz',
                diagnosis: 'full-v1 已完成 · 200,000 条',
                nodes: [
                  {id: 'r2n1', col: 0, title: 'smoke-v1', status: 'completed', status_label: '已完成', metric_text: '16 条', is_issue: false},
                  {id: 'r2n2', col: 1, title: 'full-v1', status: 'completed', status_label: '最新完成', metric_text: '200,000 条', is_issue: false, is_latest: true},
                ],
                edges: [{from: 'r2n1', to: 'r2n2', kind: 'normal', label: ''}],
              },
              {
                id: 'round-2-lane-2',
                label: 'sticker-1110',
                sublabel: '启动异常',
                member_count: 1,
                task_names: ['sticker-1110'],
                status: 'incomplete',
                has_issue: true,
                diagnosis: 'full-v1 缺少 state.sqlite',
                nodes: [
                  {id: 'r2b1', col: 0, title: 'smoke-v1', status: 'completed', status_label: '已完成', metric_text: '16 条', is_issue: false},
                  {id: 'r2b2', col: 1, title: 'full-v1', status: 'incomplete', status_label: '缺 state.sqlite', metric_text: '启动异常', is_issue: true},
                ],
                edges: [{from: 'r2b1', to: 'r2b2', kind: 'fault', label: '启动中断'}],
              },
            ],
            expanded_lanes: [],
          },
        ],
        cross_edges: [
          {from_round: 'round-1', to_round: 'round-2', from_lane: 'round-1-lane-1', to_lane: 'round-2-lane-1', kind: 'progression', label: '推进第 2 轮'},
        ],
      },
      shards: [],
    },
  };

  const cardHtml = vm.runInContext('companionCardHTML(graphItem)', ctx);
  assert.match(cardHtml, /轮次推进：/);
  assert.match(cardHtml, /第 1 轮 · 12\/11 批次/);
  assert.match(cardHtml, /🔴 1 启动异常/);

  const graphHtml = vm.runInContext('companionResearchGraphSectionHTML(graphItem)', ctx);
  assert.match(graphHtml, /<svg /);
  assert.match(graphHtml, /20万条/);
  // No floating edge text pills cluttering the canvas
  assert.doesNotMatch(graphHtml, /推进第 2 轮/);
  // Auto-selects the urgent incomplete lane (sticker-1110) in the compact bottom inspector bar and compares in 1 line against sticker-1101
  assert.match(graphHtml, /companion-inspector-bar is-problem/);
  assert.match(graphHtml, /sticker-1110/);
  assert.match(graphHtml, /full-v1 缺少 state\.sqlite/);
  assert.match(graphHtml, /对比正常参照：<code>sticker-1101<\/code>/);
});

test('companionResearchGraphSectionHTML renders topic_pipeline tracks, same-stage vertical edges, prepared status, and AI semantic banner', () => {
  const ctx = createContext();
  const track1m = {
    track_id: 'track_1m',
    summary: '基于 README、data_recipe.yaml 解析出 4 个研发阶段',
    reference_lane_id: 'stage-1-lane-1',
    rounds: [
      {
        id: 'stage-1',
        index: 1,
        title: '第 1 阶段 · 基座 SFT',
        subtitle: '2 项',
        status: 'completed',
        badge_text: '✅ 2/2 完成',
        has_issue: false,
        task_names: ['random_1m_sft', 'random_1m_9b_sft'],
        lanes: [
          {
            id: 'stage-1-lane-1',
            label: 'random_1m_sft',
            sublabel: '十表随机 100 万条 SFT',
            member_count: 1,
            task_names: ['random_1m_sft'],
            status: 'completed',
            has_issue: false,
            diagnosis: '已产出 checkpoint-31250',
            evidence_files: ['README.md', 'exp_dir/data_recipe.yaml'],
            nodes: [{id: 's1n1', col: 0, title: 'random_1m_sft', status: 'completed', status_label: 'checkpoint-31250', metric_text: '1,000,000 条'}],
            edges: [],
          },
          {
            id: 'stage-1-lane-2',
            label: 'random_1m_9b_sft',
            sublabel: '9B 原始答案 SFT',
            member_count: 1,
            task_names: ['random_1m_9b_sft'],
            status: 'completed',
            has_issue: false,
            diagnosis: '复用 1M key，产出 checkpoint-7500',
            evidence_files: ['README.md'],
            nodes: [{id: 's1n2', col: 0, title: 'random_1m_9b_sft', status: 'completed', status_label: 'checkpoint-7500', metric_text: '1,000,000 条'}],
            edges: [],
          },
        ],
        expanded_lanes: [],
      },
      {
        id: 'stage-4',
        index: 2,
        title: '第 4 阶段 · 下游训练 / 对齐蒸馏',
        subtitle: '1 项',
        status: 'prepared',
        badge_text: '🔵 1 项待启动 473万行',
        has_issue: false,
        task_names: ['kd_1m_9bteacher_1m_student_merged_20261214'],
        lanes: [
          {
            id: 'stage-4-lane-1',
            label: 'kd_1m_9bteacher_1m_student_merged_20261214',
            sublabel: '合并伪标签蒸馏',
            member_count: 1,
            task_names: ['kd_1m_9bteacher_1m_student_merged_20261214'],
            status: 'prepared',
            is_prepared: true,
            has_issue: false,
            diagnosis: 'README 明确标注尚未启动训练（29 张表 · 4,730,000 行）',
            evidence_files: ['README.md', 'exp_dir/data_recipe.yaml', 'run_8gpu.sh'],
            nodes: [{id: 's4n1', col: 0, title: 'kd_1m_9bteacher_1m_student_merged_20261214', status: 'prepared', status_label: '待上 GPU 启动', metric_text: '29 表 · 4,730,000 条', is_prepared: true}],
            edges: [],
          },
        ],
        expanded_lanes: [],
      },
    ],
    cross_edges: [
      {from_round: 'stage-1', to_round: 'stage-1', from_lane: 'stage-1-lane-1', to_lane: 'stage-1-lane-2', kind: 'progression', label: '复用选样 key', same_stage: true},
      {from_round: 'stage-1', to_round: 'stage-4', from_lane: 'stage-1-lane-1', to_lane: 'stage-4-lane-1', kind: 'normal', label: 'checkpoint-31250'},
    ],
  };

  ctx.topicItem = {
    id: 'companion-topic',
    title: 'Vision_202605 / Distill',
    timeline_id: 'tl-topic',
    overall_status: 'running',
    mode_label: '多阶段专题工作区 (86 项实验)',
    interval: 20,
    stall_minutes: 30,
    agent_analysis: {
      provider_label: '平台连接 Agent 深度梳理',
      semantic_summary: '1M 主线从十表 SFT 推进到 29 表全量伪标签蒸馏。',
      bottleneck_diagnosis: 'infer_teacher_batch_20261211 尚有 7 个分片未完。',
      next_action: '在 8-GPU 节点启动 merged_20261214/run_8gpu.sh。',
      lane_notes: {kd_1m_9bteacher_1m_student_merged_20261214: '清单核对完毕，可直接上卡'},
    },
    rounds_overview: {
      kind: 'topic_pipeline',
      rounds: track1m.rounds.map(r => ({id: r.id, title: r.title, status: r.status, badge_text: r.badge_text, has_issue: r.has_issue})),
    },
    snapshot: {
      mode: 'topic_workspace',
      metrics: {total_experiments: 86, completed_experiments: 38, prepared_experiments: 8, materialized_tables: 29, latest_recipe_rows: 4730000, attention_experiments: 1},
      rounds: [
        {name: 'kd_1m_9bteacher_1m_student_merged_20261214', status: 'prepared', status_detail: '尚未启动训练', row_count: 4730000},
      ],
      nested_shards: [
        {name: 'slice-20261101-sample200k', qualified_name: 'infer_teacher_batch_20261211/1m/slice-20261101-sample200k', status: 'completed', is_latest_completion: true, row_count: 200000, output_path: '/mnt/nas/vol/1101/out.gz'},
      ],
      research_graph: {
        kind: 'topic_pipeline',
        basis_label: '基于 README / data_recipe.yaml / summary.json 内容交叉推导',
        default_track: 'track_1m',
        tracks: [
          {id: 'track_1m', label: '1M 当前主线 (10)', count: 10, has_issue: true},
          {id: 'all', label: '全部实验 (86)', count: 86, has_issue: true},
        ],
        track_views: {track_1m: track1m, all: track1m},
        ...track1m,
      },
    },
  };

  const cardHtml = vm.runInContext('companionCardHTML(topicItem)', ctx);
  assert.match(cardHtml, /研究阶段脉络：/);
  assert.match(cardHtml, /🔵 1 项待启动 473万行/);
  assert.match(cardHtml, /查任务与路径/);

  // Default Tab 1: Graph view ONLY (no stacked table, no AI prose wall, minimalist 2-line nodes, label-free edges)
  const graphTabHtml = vm.runInContext('companionCache.activeTab = "graph"; companionDetailHTML(topicItem)', ctx);
  assert.match(graphTabHtml, /1M 当前主线 \(10\)/);
  assert.match(graphTabHtml, /kd_1m_9bteac…_20261214/);
  assert.match(graphTabHtml, /29表 · 473万条/);
  assert.match(graphTabHtml, /ckpt-31250/);
  assert.match(graphTabHtml, /复制启动命令/);
  assert.doesNotMatch(graphTabHtml, /平台连接 Agent 深度梳理/);
  assert.doesNotMatch(graphTabHtml, /复用选样 key/);
  assert.doesNotMatch(graphTabHtml, /companion-shard-table/);

  // Tab 2: Task & deliverable path list ONLY
  const tasksTabHtml = vm.runInContext('companionCache.activeTab = "tasks"; companionDetailHTML(topicItem)', ctx);
  assert.match(tasksTabHtml, /companion-shard-table/);
  assert.match(tasksTabHtml, /待启动 \(1\)/);
  assert.match(tasksTabHtml, /slice-20261101-sample200k/);
  assert.doesNotMatch(tasksTabHtml, /<svg /);
});

test('showCompanionPage and applyCompanionRoute drive full-page SPA navigation without modal dialogs', async () => {
  const dom = {
    'companion-page-title': {textContent: ''},
    'companion-page-meta': {innerHTML: ''},
    'companion-page-toolbar': {innerHTML: ''},
    'companion-detail-content': {innerHTML: '', clientWidth: 1280},
  };
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const sample = {
    id: 'companion-page-1',
    title: 'Distill Page Watch',
    owner: 'dana',
    path: '/mnt/nas/vol/dana/distill',
    timeline_id: 'tl-page-1',
    overall_status: 'running',
    mode_label: '多阶段专题工作区 (10 项实验)',
    subscribed: true,
    subscription_label: 'cc-connect · team-bot',
    rounds_overview: {
      kind: 'topic_pipeline',
      rounds: [{id: 'stage-1', title: '第 1 阶段 · 基座 SFT', status: 'completed', badge_text: '✅ 1/1', has_issue: false}],
    },
    snapshot: {
      mode: 'topic_workspace',
      rounds: [{name: 'random_1m_sft', status: 'completed', row_count: 1000000, output_path: '/mnt/nas/vol/sft/checkpoint-31250'}],
      research_graph: {
        kind: 'topic_pipeline',
        rounds: [{
          id: 'stage-1',
          index: 1,
          title: '第 1 阶段 · 基座 SFT',
          status: 'completed',
          badge_text: '✅ 1/1',
          task_names: ['random_1m_sft'],
          lanes: [{
            id: 'stage-1-lane-1',
            label: 'random_1m_sft',
            status: 'completed',
            task_names: ['random_1m_sft'],
            diagnosis: '已产出 checkpoint-31250',
            nodes: [{id: 'n1', col: 0, title: 'random_1m_sft', status: 'completed', status_label: 'checkpoint-31250', metric_text: '1,000,000 条'}],
            edges: [],
          }],
        }],
      },
    },
  };
  const ctx = vm.createContext({
    document: {addEventListener() {}},
    $: id => dom[id] || null,
    page: 'companion',
    esc,
    runDate: v => String(v),
    api: async url => {
      assert.equal(url, 'companions/companion-page-1');
      return {companion: sample, outlets: {channels: [], cc_connect: {configured: false, bots: []}}};
    },
    toast() {},
    safely: fn => fn(),
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/companion.js', 'utf8'), ctx);
  ctx.sample = sample;

  // Overview card emits direct #work/companions/... route links for graph, tasks, and stage pills
  const cardHtml = vm.runInContext('companionCardHTML(sample)', ctx);
  assert.match(cardHtml, /href="#work\/companions\/companion-page-1" data-route-link/);
  assert.match(cardHtml, /href="#work\/companions\/companion-page-1\/tasks" data-route-link/);
  assert.match(cardHtml, /href="#work\/companions\/companion-page-1\?round=stage-1" data-route-link/);

  await vm.runInContext('showCompanionPage({type: "companion", id: "companion-page-1"})', ctx);
  assert.equal(dom['companion-page-title'].textContent, 'Distill Page Watch');
  assert.match(dom['companion-page-meta'].innerHTML, /dana/);
  assert.match(dom['companion-page-meta'].innerHTML, /\/mnt\/nas\/vol\/dana\/distill/);
  assert.match(dom['companion-page-toolbar'].innerHTML, /发战报/);
  assert.match(dom['companion-detail-content'].innerHTML, /<svg /);

  // Intra-companion tab switch via applyCompanionRoute updates to tasks view without re-fetching
  const switched = vm.runInContext('applyCompanionRoute({type: "companion", id: "companion-page-1", tab: "tasks"})', ctx);
  assert.equal(switched, true);
  assert.match(dom['companion-detail-content'].innerHTML, /companion-shard-table/);
  assert.doesNotMatch(dom['companion-detail-content'].innerHTML, /<svg /);
});

test('dedupCompanionRowStats prevents parent + nested shard double counting, disambiguates 1m search, and builds rerun checklists', () => {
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
      status_label: done ? '已完成' : (inc ? '启动异常' : '待起全量'),
      status_detail: done ? '200,000 条' : (inc ? '缺少 state.sqlite' : '仅完冒烟'),
      is_latest_completion: idx === 1,
      row_count: done ? 200000 : null,
      output_path: done ? `/mnt/nas/vol/batch/1m/${name}/full-v1/out.gz` : '',
    };
  });
  ctx.batchTopic = {
    id: 'comp-dedup',
    title: 'Dedup Test',
    path: '/mnt/nas/vol/distill',
    timeline_id: 'tl-dedup',
    snapshot: {
      mode: 'topic_workspace',
      rounds: [
        {name: 'infer_teacher_batch_20261211', is_batch_parent: true, status: 'incomplete', row_count: 1000000, output_path: '/mnt/nas/vol/distill/infer_teacher_batch_20261211'},
        {name: 'random_1m_sft', is_batch_parent: false, status: 'completed', row_count: 1000000, output_path: '/mnt/nas/vol/distill/random_1m_sft'},
        {name: 'dpo_next_exp', is_batch_parent: false, status: 'prepared', launcher_script: 'run_dpo.sh', row_count: 500000, output_path: '/mnt/nas/vol/distill/dpo_next_exp'},
      ],
      nested_shards: shards14,
      research_graph: {
        kind: 'topic_pipeline',
        rounds: [{
          id: 'stage-1',
          index: 1,
          title: '第 1 阶段 · 批量推理',
          status: 'attention',
          badge_text: '🔴 1 异常',
          task_names: ['infer_teacher_batch_20261211'],
          lanes: [{
            id: 's1-l1',
            label: 'infer_teacher_batch_20261211',
            status: 'incomplete',
            has_issue: true,
            task_names: ['infer_teacher_batch_20261211'],
            diagnosis: '5/14 完成',
            inner_shards_digest: shards14.map(s => ({name: s.name, qualified_name: s.qualified_name, status: s.status, status_label: s.status_label, detail: s.status_detail, is_latest: s.is_latest_completion, output_path: s.output_path})),
            nodes: [{id: 'n1', col: 0, title: 'infer_teacher_batch_20261211', status: 'incomplete', status_label: '异常', metric_text: '5/14 · 100万条', is_issue: true}],
            edges: [],
          }],
        }],
      },
    },
  };

  // 1. Filtering by parent experiment includes 1 parent + 14 children, and row sum stays 1,000,000 (never 2,000,000!)
  const parentFilterSummary = vm.runInContext(`
    companionCache.uiState = {query: 'infer_teacher_batch_20261211', filter: 'all', selectedNames: new Set(), showSummaryBox: false};
    const all = normalizeCompanionTasks(batchTopic);
    const filtered = filterCompanionTasks(all, companionCache.uiState);
    const stats = dedupCompanionRowStats(filtered);
    JSON.stringify({len: filtered.length, totalRows: stats.totalRows, countLabel: stats.countLabel, text: buildCompanionTasksSummaryText(batchTopic, filtered, null)});
  `, ctx);
  const parsed = JSON.parse(parentFilterSummary);
  assert.equal(parsed.len, 15);
  assert.equal(parsed.totalRows, 1000000);
  assert.equal(parsed.countLabel, '1 实验 + 14 子分片');
  assert.match(parsed.text, /累计有效数据量 1,000,000 条/);

  // 2. Searching "1m" does NOT match the 12 sample200k shards via their "/1m/" wrapper path, and ranks the 2 "*-1m" shards first!
  const hits1m = JSON.parse(vm.runInContext(`
    companionCache.uiState.query = '1m';
    JSON.stringify(filterCompanionTasks(normalizeCompanionTasks(batchTopic), companionCache.uiState).map(t => t.short_shard_name));
  `, ctx));
  assert.deepEqual(hits1m, ['eval-corpus-1m', 'hard-neg-extra1m', 'random_1m_sft']);

  // 3. All 14 shards render in the bottom inspector bar + rerun checklist lists the 9 unfinished shards
  const graphHtml = vm.runInContext('companionResearchGraphSectionHTML(batchTopic)', ctx);
  assert.match(graphHtml, /全部分片状态（共 14 项）/);
  assert.match(graphHtml, /slice-20261112-sample200k/);
  assert.match(graphHtml, /复制补跑清单/);
  const rerunTxt = vm.runInContext('buildCompanionRerunChecklist(batchTopic, null)', ctx);
  assert.match(rerunTxt, /slice-20261106-sample200k/);
  assert.match(rerunTxt, /bash '?run_dpo\.sh'?/);
});

test('route reset on omitted params, cross-search checked summary, batch paths expansion, and single training_dir detail view', () => {
  const ctx = createContext();

  // 1. Navigating from filtered URL back to bare companion route resets query, filter, track, and lane
  const resetState = JSON.parse(vm.runInContext(`
    applyCompanionRouteParams(null, {tab: 'tasks', q: '1m', f: 'attention', track: 'all', lane: 's1-l1'});
    applyCompanionRouteParams(null, {});
    JSON.stringify({
      tab: companionCache.activeTab,
      q: companionCache.uiState.query,
      f: companionCache.uiState.filter,
      track: companionCache.graphState.track,
      lane: companionCache.graphState.selectedLaneId,
    });
  `, ctx));
  assert.deepEqual(resetState, {tab: 'graph', q: '', f: 'all', track: '', lane: ''});

  // 2. Cross-search checked items are preserved from allTasks, default paths copy expands batch child shards, and shell paths are quoted
  ctx.crossTopic = {
    id: 'comp-cross',
    title: 'Cross Search & Shell Quote',
    path: '/mnt/nas/my team/exp root',
    snapshot: {
      mode: 'topic_workspace',
      rounds: [
        {name: 'batch_parent', is_batch_parent: true, status: 'incomplete', row_count: 400000, output_path: '/mnt/nas/my team/exp root/batch_parent'},
        {name: 'sft_alpha', is_batch_parent: false, status: 'completed', row_count: 100000, output_path: '/mnt/nas/my team/exp root/sft_alpha/ckpt'},
        {name: 'dpo_beta', is_batch_parent: false, status: 'prepared', launcher_script: 'scripts/run dpo.sh', row_count: 250000, output_path: '/mnt/nas/my team/exp root/dpo_beta'},
      ],
      nested_shards: [
        {name: 'shard-a', qualified_name: 'batch_parent/1m/shard-a', parent_experiment: 'batch_parent', wrapper_prefix: '1m', status: 'completed', is_latest_completion: false, row_count: 200000, output_path: '/mnt/nas/my team/exp root/batch_parent/1m/shard-a/out.gz'},
        {name: 'shard-b', qualified_name: 'batch_parent/1m/shard-b', parent_experiment: 'batch_parent', wrapper_prefix: '1m', status: 'completed', is_latest_completion: true, row_count: 200000, output_path: '/mnt/nas/my team/exp root/batch_parent/1m/shard-b/out.gz'},
        {name: 'shard-c', qualified_name: 'batch_parent/1m/shard-c', parent_experiment: 'batch_parent', wrapper_prefix: '1m', status: 'incomplete', is_latest_completion: false, row_count: 0, output_path: ''},
      ],
    },
  };
  const crossRes = JSON.parse(vm.runInContext(`
    companionCache.activeTab = 'tasks';
    companionCache.uiState = {
      query: 'dpo',
      filter: 'all',
      selectedNames: new Set(['sft_alpha', 'dpo_beta']),
      showSummaryBox: true,
    };
    const all = normalizeCompanionTasks(crossTopic);
    const defaultVisible = filterCompanionTasks(all, {query: '', filter: 'all'});
    JSON.stringify({
      detailHtml: companionDetailHTML(crossTopic),
      defaultPaths: buildCompanionPathsOnlyText(defaultVisible, new Set(), all),
      rerun: buildCompanionRerunChecklist(crossTopic, null),
    });
  `, ctx));
  // Both sft_alpha (100k) and dpo_beta (250k) are included in the summary box even while query='dpo' hides sft_alpha!
  assert.match(crossRes.detailHtml, /350,000 条/);
  // Default view expands collapsed shard-a AND latest shard-b deliverable paths (without raw parent folder directory replacing shard-a)
  assert.match(crossRes.defaultPaths, /shard-a\/out\.gz/);
  assert.match(crossRes.defaultPaths, /shard-b\/out\.gz/);
  // Shell command quotes paths with spaces and checklist includes wrapper_prefix '1m'
  assert.match(crossRes.rerun, /cd '\/mnt\/nas\/my team\/exp root\/dpo_beta' && bash 'scripts\/run dpo\.sh'/);
  assert.match(crossRes.rerun, /\/batch_parent\/1m\/shard-c/);

  // 3. Single training_dir renders dedicated single-job detail view instead of empty blank page
  ctx.singleJob = {
    id: 'comp-single',
    title: 'Single SFT Job',
    path: '/mnt/nas/vol/single_sft',
    overall_status: 'running',
    snapshot: {
      mode: 'training_dir',
      summary_line: 'step 800 / 1000 · loss 0.48',
      metrics: {global_step: 800, max_steps: 1000, latest_checkpoint: 'checkpoint-800', latest_loss: 0.48},
      deliverables: [{label: 'checkpoint-800', path: '/mnt/nas/vol/single_sft/checkpoints/checkpoint-800'}],
    },
  };
  const singleHtml = vm.runInContext('companionCache.activeTab = "graph"; companionDetailHTML(singleJob)', ctx);
  assert.match(singleHtml, /已接入单实验\/训练目录/);
  assert.match(singleHtml, /checkpoint-800/);
  assert.equal(vm.runInContext('companionCache.activeTab', ctx), 'tasks');
});
