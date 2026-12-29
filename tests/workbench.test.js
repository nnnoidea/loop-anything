'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');

const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[c]));

function createWebContext(scripts, extra = {}) {
  const fields = new Map();
  const field = id => {
    if (!fields.has(id)) {
      fields.set(id, {
        id,
        innerHTML: '',
        textContent: '',
        value: '',
        hidden: false,
        disabled: false,
        dataset: {},
        addEventListener() {},
        querySelector: field,
        querySelectorAll: () => [],
        insertAdjacentHTML(_, v) { this.innerHTML += v; },
        replaceChildren() { this.innerHTML = ''; },
        remove() { fields.delete(id); },
        close() {},
      });
    }
    return fields.get(id);
  };
  const routeHash = extra.routeHash || (r => {
    if (r.type === 'compare') return '#work/compare' + (r.tag ? '?tag=' + encodeURIComponent(r.tag) : '');
    if (r.type === 'timeline') return '#timeline/' + encodeURIComponent(r.id || '') + (r.focus ? '?focus=' + encodeURIComponent(r.focus) : '');
    return '#' + r.type + (r.id ? '/' + encodeURIComponent(r.id) : '');
  });
  const ctx = vm.createContext({
    Date,
    Intl,
    URL,
    URLSearchParams,
    document: {addEventListener() {}, querySelector: () => null, querySelectorAll: () => []},
    window: {addEventListener() {}},
    $: field,
    page: 'timelines',
    activeRoute: {type: 'timelines'},
    selected: null,
    labels: {running: '运行中', paused: '已暂停', completed: '已完成'},
    workEntryLabels: {decision: '决定', progress: '进展', note: '记录'},
    esc,
    time: t => String(t),
    runDate: v => String(v),
    routeHash,
    navLink: (r, label) => `<a href="${esc(routeHash(r))}">${esc(label)}</a>`,
    badge: s => `<span class="badge">${esc(s)}</span>`,
    readerJSON: () => '',
    toast() {},
    safely: fn => fn(),
    ...extra,
  });
  for (const script of scripts) {
    const code = script.includes('\n') ? script : fs.readFileSync(`loop_anything/web/${script}`, 'utf8');
    vm.runInContext(code, ctx);
  }
  return {ctx, field};
}

test('work overview 30s urgency triage console surfaces external anomalies, step pills, tag pulse, and folded completed series', () => {
  const {ctx} = createWebContext(['work.js']);
  const html = vm.runInContext(`workOverviewHTML({
    topics_triage: [
      {
        id:'tl-deg', timeline_id:'tl-deg', title:'Teacher Triple 推理', owner:'alice', source_kind:'external_push',
        overall_status:'failed', urgency_bucket:'attention', subscribed:false, failure_count:2,
        top_anomaly:'valid 67.6% · 32.4% 格式回退',
        steps:[{id:'s1', label:'Stage 1', status:'completed'}, {id:'s2', label:'Stage 2', status:'failed'}],
        step_progress:{total_count:2, completed_count:1, failed_count:1, active_step:'s2', active_step_label:'Stage 2', active_step_status:'failed'},
        can_migrate_to_loop:true, last_activity_at:12
      },
      {id:'tl-s1', timeline_id:'tl-s1', title:'Stage2 R1 random', owner:'bob', source_kind:'external_push', tags:['外部上报','bob','rerank-ab'], primary_tag:'rerank-ab', topic_group_key:'bob::rerank-ab', overall_status:'completed', urgency_bucket:'completed', progress_text:'F1 0.819 基线', last_activity_at:5},
      {id:'tl-s2', timeline_id:'tl-s2', title:'Stage2 R2 hard_neg', owner:'bob', source_kind:'external_push', tags:['外部上报','bob','rerank-ab'], primary_tag:'rerank-ab', topic_group_key:'bob::rerank-ab', overall_status:'completed', urgency_bucket:'completed', progress_text:'F1 0.831 (+1.2%)', last_activity_at:6},
      {id:'tl-s3', timeline_id:'tl-s3', title:'Stage2 R3 coverage_first', owner:'bob', source_kind:'external_push', tags:['外部上报','bob','rerank-ab'], primary_tag:'rerank-ab', topic_group_key:'bob::rerank-ab', overall_status:'completed', urgency_bucket:'completed', progress_text:'🏆 最优 F1 0.842 (+2.8%)', last_activity_at:7},
      {id:'tl-u1', timeline_id:'tl-u1', title:'独立摸底实验 A', owner:'bob', source_kind:'external_push', tags:['外部上报','bob'], primary_tag:'', topic_group_key:'', overall_status:'completed', urgency_bucket:'completed', progress_text:'F1 0.790', last_activity_at:3}
    ],
    active: [{id:'r1', timeline_id:'tl-r1', title:'Eval A', status:'running', loop_name:'自动研究', created_by:'alice', latest_progress:'第 3 轮 +1.2%', subscribed:true, subscription_label:'👤 alice 私聊', last_activity_at:10}],
    active_charts: [{run_id:'r1', run_title:'Eval A', name:'主指标', summary:'best 0.91', series:[{label:'acc', points:[[1,0.8],[2,0.91]]}]}],
    tag_groups: [{tag:'rerank-ab', display_name:'#rerank-ab', attention_count:0, active_count:0, completed_count:3, native_count:0, external_count:3, latest_title:'Stage2 R3 coverage_first', latest_progress:'F1 0.842'}],
    attention: [],
    recent: []
  })`, ctx);

  assert.match(html, /需介入排障/);
  assert.match(html, /valid 67\.6% · 32\.4% 格式回退/);
  assert.match(html, /href="#timeline\/tl-deg\?focus=diagnosis"/);
  assert.match(html, /🔕 订阅告警/);
  assert.match(html, /1\/2 · Stage 2/);
  assert.match(html, /✦ 已异常 2 次 · 迁移为原生 Loop/);
  assert.match(html, /运行中的课题/);
  assert.match(html, /自动研究 · alice/);
  assert.match(html, /第 3 轮 \+1\.2%/);
  assert.match(html, /实时观测走势[\s\S]*?best 0\.91/);
  assert.match(html, /专题 \/ 团队全局态势/);
  assert.match(html, /近期完成/);
  assert.match(html, /#rerank-ab 专题演进/);
  assert.doesNotMatch(html, /#外部上报 专题演进|#bob 专题演进/);
  assert.match(html, /展开 3 轮课题 ▾/);
  assert.match(html, /href="#work\/compare\?tag=rerank-ab"/);
  assert.match(html, /\+ 接入外部工作流/);
  assert.doesNotMatch(html, /尚无定时任务|Timeline →/);

  // Visual polish regression: native attention item never renders green dot for 待处理;
  // external overview card suppresses bare metric=val duplication when primary_metric pill already renders it
  const polishHtml = vm.runInContext(`workOverviewHTML({
    topics_triage: [
      {
        id:'tl-native-attn', timeline_id:'tl-native-attn', active_run_id:'r-attn', title:'原生待处理 Run',
        owner:'alice', source_kind:'native_run', overall_status:'running', status:'running',
        urgency_bucket:'attention', state_label:'待处理', top_anomaly:'1 个节点待处理或排障', last_activity_at:20
      },
      {
        id:'tl-ext-dup', timeline_id:'tl-ext-dup', title:'外部重复指标卡', owner:'bob',
        source_kind:'external_push', overall_status:'running', status:'running',
        urgency_bucket:'active', primary_metric:{name:'val_score', value:0.836},
        progress_text:'val_score=0.836', last_activity_at:19
      },
      {
        id:'tl-ext-info', timeline_id:'tl-ext-info', title:'外部信息摘要卡', owner:'bob',
        source_kind:'external_push', overall_status:'running', status:'running',
        urgency_bucket:'active', primary_metric:{name:'val_score', value:0.836},
        progress_text:'第 3 轮验证达标 0.836', last_activity_at:18
      }
    ],
    active:[], attention:[], recent:[], active_charts:[], tag_groups:[]
  })`, ctx);
  const attnSection = polishHtml.split('is-bucket-active')[0];
  assert.doesNotMatch(attnSection, /is-healthy|🟢 待处理/);
  assert.match(attnSection, /five-state-pill is-slow">🟡 待处理/);
  assert.doesNotMatch(polishHtml, /<p class="triage-summary-line">val_score=0\.836<\/p>/);
  assert.match(polishHtml, /<p class="triage-summary-line">第 3 轮验证达标 0\.836<\/p>/);
});

test('Timeline library groups by Loop and temporary work, paginates expanded groups, sanitizes card KV summaries, and drops stale reads', async () => {
  const calls = [];
  const body = {innerHTML: ''};
  const element = {dataset: {timelineGroup: 'null'}, isConnected: true, querySelector: () => body};
  const {ctx, field} = createWebContext(['work.js'], {
    element,
    platformCall: async (_, args) => {
      calls.push(args);
      if (args && (args.unbound || args.loop_id)) {
        return {total: 25, timelines: [{id: 't1', title: '<script>unsafe</script>', objective: 'Goal', created_at: 1}], next_offset: 24};
      }
      return {groups: [{loop_id: 'research', name: '<Research>', count: 28}, {loop_id: null, name: '临时工作', count: 3}], timelines: []};
    },
  });

  await ctx.showWorkLibrary();
  assert.match(field('timelines-list').innerHTML, /28 条 Timeline/);
  assert.match(field('timelines-list').innerHTML, /临时工作/);
  assert.match(field('timelines-list').innerHTML, /&lt;Research&gt;/);
  assert.doesNotMatch(field('timelines-list').innerHTML, /class="timeline-card"/);

  await vm.runInContext('loadTimelineGroup(element, 12)', ctx);
  assert.equal(calls.at(-1).unbound, true);
  assert.equal(calls.at(-1).offset, 12);
  assert.match(body.innerHTML, /href="#timeline\/t1" data-route-link/);
  assert.match(body.innerHTML, /&lt;script&gt;/);
  assert.doesNotMatch(body.innerHTML, /<script>/);
  assert.match(body.innerHTML, /data-timeline-page="24"/);

  element.dataset.timelineGroup = '"research"';
  await vm.runInContext('loadTimelineGroup(element, 0)', ctx);
  assert.equal(calls.at(-1).loop_id, 'research');
  assert.equal(calls.at(-1).unbound, undefined);

  // Stale read protection when user navigates away mid-request
  let resolveLate;
  ctx.platformCall = () => new Promise(r => { resolveLate = r; });
  const pending = ctx.showWorkLibrary();
  ctx.page = 'overview';
  field('timelines-list').innerHTML = 'new page';
  resolveLate({groups: [], timelines: []});
  await pending;
  assert.equal(field('timelines-list').innerHTML, 'new page');

  // Task list cards source badges, raw machine KV stripping, and subscription badges
  const cards = ctx.timelineCards([
    {
      id: 'tl-ext-1', title: 'Teacher Triple Inference', source_kind: 'external_push', owner: 'alice',
      external: {status: 'running', stage: 'inference'}, subscribed: false,
      progress: {at: 10, text: 'mode · batch_shards · overall_status · running · headline · 17/33 分片推进中 · path · /mnt/shared/triple'},
      tags: ['distill'],
    },
    {
      id: 'tl-run-1', title: 'Managed Ranking Loop', loop_name: '自动研究', active_run_id: 'run-9',
      active_run: {id: 'run-9', title: 'Round 3', status: 'running'},
      subscribed: true, subscription_label: '👤 alice 飞书私聊',
      progress: {at: 12, text: '🏆 当前最优 F1 0.842 (+2.8%)'}, tags: [],
    },
  ]);
  assert.match(cards, /外部上报/);
  assert.match(cards, /托管 Loop/);
  assert.doesNotMatch(cards, /mode · batch_shards/);
  assert.match(cards, /17\/33 分片推进中/);
  assert.match(cards, /🔕 未订阅告警/);
  assert.match(cards, /🔔 👤 alice 飞书私聊/);
});

test('Unified topic detail renders unified Cockpit for both native Run timelines and external_push while preserving archive & diagnosis', async () => {
  const RunCockpit = require('../loop_anything/web/run_cockpit.js');
  // 1. Native Run-backed Timeline mounts unified Cockpit in #timeline-topic-layers & folds archive
  const nativeEnv = createWebContext(['work.js'], {
    RunCockpit,
    page: 'timeline',
    activeRoute: {type: 'timeline', id: 't1'},
    api: async url => {
      if (url === 'topics/t1') return {source_kind: 'native_run', timeline_id: 't1', run_id: 'run1', title: 'Work', status: 'paused', timeline: {id: 't1', active_run_id: 'run1', title: 'Work', objective: 'Goal', constraints: 'Limits'}};
      if (url.startsWith('runs/run1?view=workspace')) {
        return {
          id: 'run1', timeline_id: 't1', title: 'Result', status: 'paused',
          loop_definition: {id: 'demo', name: 'Demo', version: '1', nodes: {n1: {label: '评估'}}},
          settings: {objective: 'Goal'},
          tasks: {a: {id: 'a', status: 'completed', created_at: 1, execution_id: 'e1', spec: {node: 'n1', round: '第 1 轮'}}},
          executions: [{id: 'e1', task_id: 'a', node: 'n1', status: 'completed', implementation: {kind: 'command'}, output_readout: [{label: 'score', value: 0.91}]}],
          charts: [], hook_firings: [],
        };
      }
      return null;
    },
    platformCall: async () => ({
      timeline: {id: 't1', active_run_id: 'run1', title: 'Work', objective: 'Goal', constraints: 'Limits'},
      runs: [{id: 'run1', title: 'Result', status: 'paused'}],
      entries: [
        {at: 2, kind: 'progress', text: 'My <progress>'},
        {at: 1, kind: 'alert', actor: 'platform', text: '[FileNotFoundError] Missing base weights'},
      ],
      has_more: true,
      cursor: 100,
    }),
  });
  await nativeEnv.ctx.showWorkTimeline('t1');
  assert.equal(nativeEnv.field('timeline-mode-switch').hidden, true);
  assert.match(nativeEnv.field('timeline-content').innerHTML, /id="timeline-topic-layers"/);
  assert.match(nativeEnv.field('timeline-content').innerHTML, /cockpit-topic-shell/);
  assert.match(nativeEnv.field('timeline-content').innerHTML, /最新读数/);
  assert.match(nativeEnv.field('timeline-content').innerHTML, /目标、限制、历史 Run 与全部工作记录<\/summary>/);
  assert.doesNotMatch(nativeEnv.field('timeline-content').innerHTML, /目标、限制、历史 Run 与全部工作记录 ▾/);
  assert.match(nativeEnv.field('timeline-content').innerHTML, /href="#run\/run1" data-route-link/);
  assert.match(nativeEnv.field('timeline-content').innerHTML, /My &lt;progress&gt;/);
  assert.match(nativeEnv.field('timeline-content').innerHTML, /\[FileNotFoundError\] Missing base weights/);
  assert.match(nativeEnv.field('work-entries').innerHTML, /data-after="100"/);

  const localResHtml = nativeEnv.ctx.savedResultsHTML({timeline: {}, results: {records: [{id: 'a<1', type: 'score', revision: 2}], complete: true}}, 'local');
  assert.match(localResHtml, /已保存结果[\s\S]*?data-work-result="a&lt;1"[\s\S]*?data-result-timeline="local"/);
  assert.doesNotMatch(localResHtml, /#run\//);

  // 2. External-push Timeline mounts unified Cockpit with step rail, #topic-diagnosis, North Star, and folded archive
  const extTopic = {
    source_kind: 'external_push',
    timeline_id: 'tl-ext-1',
    title: 'Unified Distill Topic',
    owner: 'alice',
    status: 'failed',
    stage: 'train',
    external_key: 'distill-1m',
    headline: '缺权重已停摆 6h',
    heartbeat_ttl_seconds: 1800,
    can_migrate_to_loop: true,
    timeline: {id: 'tl-ext-1', title: 'Unified Distill Topic', objective: 'Distill 1M student', constraints: 'valid >= 80%', tags: ['distill-v1']},
    runs: [],
    subscription: {route: '', subscribed: false, preset: 'core'},
    primary_metric: {name: 'score', value: '0.838'},
    steps: [
      {id: 'prep', label: '数据清洗', status: 'completed', summary: '1M rows'},
      {id: 'train', label: '模型微调', status: 'failed', summary: 'Missing weights'},
    ],
    incidents: [{summary: 'Missing teacher weights', excerpt: 'FileNotFoundError: teacher.safetensors'}],
    config: {lr: '2e-5', batch_size: 32},
    charts: [{summary: 'eval score', series: [{label: 'score', points: [[1, 0.81], [2, 0.838]]}]}],
    rounds: [{id: 'r1', label: 'Round 1', stage: 'train', status: 'completed', metrics: {score: 0.838}, config: {lr: '2e-5'}, summary: 'anchor'}],
    artifacts: [{label: 'checkpoint', path: '/mnt/shared/distill/ckpt'}],
    entries: [{sequence: 1, at: 20, kind: 'progress', actor: 'platform', text: 'mode · training_dir · overall_status · failed · headline · 缺权重已停摆 6h · path · /mnt/shared/exp'}],
    has_more: false,
  };
  const extEnv = createWebContext(['work.js'], {
    RunCockpit,
    page: 'timeline',
    activeRoute: {type: 'timeline', id: 'tl-ext-1'},
    api: async url => {
      assert.equal(url, 'topics/tl-ext-1');
      return extTopic;
    },
    platformCall: async () => extTopic,
  });

  await extEnv.ctx.showWorkTimeline('tl-ext-1');
  assert.equal(extEnv.field('timeline-mode-switch').hidden, true);
  assert.match(extEnv.field('timeline-header-badges').innerHTML, /外部上报/);
  assert.match(extEnv.field('timeline-toolbar').innerHTML, /✦ 复制迁移指令给 Agent/);
  assert.match(extEnv.field('timeline-toolbar').innerHTML, /标记结束/);
  assert.match(extEnv.field('timeline-toolbar').innerHTML, /🔕 通知订阅/);
  assert.doesNotMatch(extEnv.field('timeline-toolbar').innerHTML, /Timeline →/);
  const extHtml = extEnv.field('timeline-content').innerHTML;
  for (const needle of [
    /id="timeline-topic-layers"/,
    /cockpit-topic-shell/,
    /概览驾驶舱/,
    /数据清洗/,
    /id="topic-diagnosis"/,
    /FileNotFoundError: teacher\.safetensors/,
    /2e-5/,
    /当前最优（Champion）/,
    /目标、限制与工作记录<\/summary>/,
  ]) {
    assert.match(extHtml, needle);
  }
  assert.doesNotMatch(extHtml, /目标、限制与工作记录 ▾/);
  assert.doesNotMatch(extHtml, /本平台暂无关联 Run|mode · training_dir/);
});

test('Timeline portable import/export escapes previews, preserves 64-bit bytes and idempotent request keys, rejects invalid/stale files, and omits snapshots', async () => {
  const calls = [], routes = [];
  const doc = {format: 'loop-anything-timeline', timeline: {title: '<Imported>', objective: 'Continue research'}, state: [], results: [], entries: []};
  const file = new Blob([JSON.stringify(doc).replace('"results":[]', '"results":[{"value":9007199254740993}]')]);
  const payload = new Blob(['{"value":9007199254740993}']);
  let downloaded;
  const {ctx, field} = createWebContext(['work.js'], {
    activeRoute: {id: 't1'},
    randomKey: () => 'same-request',
    file,
    navigateTo: async r => routes.push(r),
    URL: {createObjectURL(blob) { downloaded = blob; return 'blob:test'; }},
    setTimeout() {},
    fetch: async (url, options) => {
      if (!options) return {ok: true, blob: async () => payload};
      calls.push(options);
      if (calls.length === 1) throw new Error('temporary failure');
      return {ok: true, json: async () => ({timeline_id: 'local-copy'})};
    },
  });
  ctx.document.createElement = () => ({click() {}});

  await vm.runInContext('selectTimelineFile(file)', ctx);
  assert.match(field('timeline-import-preview').innerHTML, /&lt;Imported&gt;/);
  assert.equal(field('timeline-import-confirm').disabled, false);

  await ctx.importSelectedTimeline();
  assert.equal(field('timeline-import-error').hidden, false);
  await ctx.importSelectedTimeline();
  assert.equal(calls[0].headers['X-Request-Id'], calls[1].headers['X-Request-Id']);
  assert.equal(calls[1].body, file);
  assert.match(await calls[1].body.text(), /9007199254740993/);
  assert.equal(routes[0].id, 'local-copy');

  await ctx.downloadTimeline({});
  assert.equal(downloaded, payload);

  // Delayed file read cannot overwrite a newer invalid choice
  let resolveOld;
  ctx.oldFile = {size: 10, text: () => new Promise(r => { resolveOld = r; })};
  ctx.badFile = {size: 10, text: async () => '{broken'};
  const pending = vm.runInContext('selectTimelineFile(oldFile)', ctx);
  await vm.runInContext('selectTimelineFile(badFile)', ctx);
  resolveOld(JSON.stringify(doc));
  await pending;
  assert.equal(field('timeline-import-confirm').disabled, true);
  assert.equal(field('timeline-import-preview').hidden, true);

  const srcHtml = ctx.importSourceHTML({timeline: {import_source: {exported_at: 1}}});
  assert.match(srcHtml, /Timeline/);
  assert.doesNotMatch(srcHtml, /#run\/|timeline-carried/);
});

test('compare view auto-detects metric polarity, sorts leaderboard with SOTA and regressed latest badges, and renders interactive overlay SVG', () => {
  const {ctx} = createWebContext(['work.js', 'compare.js'], {
    page: 'compare',
    activeRoute: {type: 'compare', tag: '基线对比'},
  });

  for (const [metric, expected] of [['loss', true], ['val.fpr', true], ['p99_latency_ms', true], ['f1', false], ['precision', false], ['recall', false]]) {
    assert.equal(ctx.isLowerBetter(metric), expected, metric);
  }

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
  vm.runInContext("compareSortMetric = 'f1'", ctx);
  const ordered = ctx.sortedCompareTimelines(data);
  assert.deepEqual(Array.from(ordered, x => x.timeline_id), ['t2', 't1']);

  const hero = ctx.compareHeroHTML(data, ordered);
  assert.match(hero, /data-compare-focus="f1"[\s\S]*?0\.91[\s\S]*?\+0\.1[\s\S]*?-0\.02[\s\S]*?Plan B/);

  const table = ctx.compareLeaderboardHTML(data, ordered);
  assert.match(table, /0\.91<span class="best-pill">最优<\/span>/);
  assert.match(table, /0\.02<span class="best-pill">最优<\/span>/);
  assert.match(table, /最新 0\.79/);
  assert.match(table, /&lt;Plan A&gt;/);
  assert.doesNotMatch(table, /<Plan A>/);

  const svg = ctx.compareOverlaySVG(ordered, 'f1');
  assert.match(svg, /data-interactive-chart[\s\S]*?data-chart-series="0"[\s\S]*?第 2 步 · distill-2[\s\S]*?data-chart-series="1"/);

  const cards = ctx.compareCardsHTML(ordered);
  assert.match(cards, /第 2 轮过拟合[\s\S]*?s3:\/\/m\/a/);
});

test('observation charts preserve zero readings and multi-series points', () => {
  const {ctx} = createWebContext(['work.js']);
  const fig = ctx.observationFigure([{label: 'precision', points: [[1, 0.876543], [2, 0]]}, {label: 'recall', points: [[1, 0.5]]}]);
  assert.match(fig, /data-chart-position="1" data-chart-value="0\.876543"/);
  assert.match(fig, /data-chart-position="2" data-chart-value="0"/);
  assert.match(fig, /data-chart-label="recall" data-chart-position="1"/);
});

test('run library groups by creator, computes filter bounds and child inclusion, resets shrinking pagination, and refreshes open child pages', async () => {
  const runLibCode = fs.readFileSync('loop_anything/web/run_library.js', 'utf8');
  const sliceBeforeTimer = runLibCode.slice(0, runLibCode.indexOf('let runFilterTimer'));
  const values = {
    'runs-person': '*', 'runs-sort': 'last_activity_at', 'runs-order': 'desc', 'runs-archived': 'exclude',
    'runs-query': '', 'runs-status': '', 'runs-loop': '', 'runs-kind': '',
    'runs-created-from': '', 'runs-created-to': '', 'runs-active-from': '', 'runs-active-to': '',
  };
  const offsets = [];
  const {ctx, field} = createWebContext([sliceBeforeTimer], {
    catalog: [],
    runs: [],
    listSignature: '',
    api: async url => {
      const offset = Number(new URL('http://local/' + url).searchParams.get('offset'));
      offsets.push(offset);
      return {
        total: 2, offset, next_offset: null,
        groups: [{created_by: 'tdh', count: 2}],
        loops: [{loop_id: 'archived-loop', name: 'Archived project'}],
        runs: offset ? [] : [{id: 'one', title: 'One', created_by: 'tdh'}, {id: 'two', title: 'Two', created_by: 'tdh'}],
      };
    },
  });
  for (const [k, v] of Object.entries(values)) field(k).value = v;

  // 1. Creator grouping, unsigned fallback, XSS escaping, child badge, and Timeline-relative Run roles
  const grouped = ctx.groupedRunsHTML([
    {id: 'one', title: '<unsafe>', created_by: 'tdh', status: 'running', created_at: 10, last_activity_at: 20, child_count: 2},
    {id: 'two', title: 'Unsigned', created_by: '', status: 'running', created_at: 11, last_activity_at: 21, child_count: 0},
  ], [{created_by: 'tdh', count: 90}]);
  assert.match(grouped, /data-run-person="tdh"[\s\S]*?本页 1 \/ 共 90[\s\S]*?data-run-children="one"[\s\S]*?子 Run · 2/);
  assert.match(grouped, /未署名/);
  assert.match(grouped, /&lt;unsafe&gt;/);
  assert.doesNotMatch(grouped, /<unsafe>/);

  assert.match(ctx.runSummaryHTML({id: 'new', status: 'paused', title: '核对', timeline_id: 'work', active_run_id: 'new'}), /当前 Run/);
  assert.match(ctx.runSummaryHTML({id: 'new', status: 'completed', title: '核对', timeline_id: 'work', active_run_id: 'new'}), /最近一次 Run/);
  assert.match(ctx.runSummaryHTML({id: 'old', status: 'continued', title: '核对', timeline_id: 'work', active_run_id: 'new'}), /历史 Run/);

  // 2. Filter bounds & root_only child inclusion
  assert.equal(ctx.runFilters().root_only, true);
  for (const [key, val] of [['runs-loop', 'child-loop'], ['runs-status', 'running'], ['runs-person', 'tdh'], ['runs-created-from', '2026-11-01'], ['runs-archived', 'only']]) {
    const prev = field(key).value;
    field(key).value = val;
    assert.equal(ctx.runFilters().root_only, false, key);
    field(key).value = prev;
  }
  field('runs-person').value = '';
  field('runs-archived').value = 'only';
  field('runs-loop').value = 'research';
  field('runs-created-from').value = '2026-11-01';
  field('runs-created-to').value = '2026-11-09';
  field('runs-active-from').value = '2026-11-08';
  const filterArgs = JSON.parse(JSON.stringify(ctx.runFilters()));
  assert.equal(filterArgs.created_by, '');
  assert.equal(filterArgs.root_only, false);
  assert.equal(new Date(filterArgs.created_to * 1000).getDate(), 10);
  assert.ok(filterArgs.active_from > filterArgs.created_from);
  assert.equal(filterArgs.loop_id, 'research');

  // 3. Shrinking pagination resets to page 0 & archived Loops remain filterable
  for (const [k, v] of Object.entries(values)) field(k).value = v;
  await vm.runInContext('runOffset = 30; refreshRunLibrary()', ctx);
  assert.deepEqual(offsets, [30, 0]);
  assert.equal(field('runs-page-number').textContent, '1–2 / 2');
  assert.match(field('runs-loop').innerHTML, /archived-loop/);

  // 4. Open child lists refresh their current page without cancelling pending navigation
  const childOffsets = [];
  let completeChild;
  const container = {dataset: {}, innerHTML: '', querySelectorAll: () => []};
  const childEl = {isConnected: true, dataset: {runChildren: 'parent'}, querySelector: () => container};
  ctx.api = url => {
    childOffsets.push(Number(new URL('http://local/' + url).searchParams.get('offset')));
    return new Promise(r => { completeChild = r; });
  };
  const pendingNav = ctx.showRunChildren(childEl, 20);
  await ctx.showRunChildren(childEl);
  assert.deepEqual(childOffsets, [20]);
  completeChild({runs: [{id: 'child', title: 'Finished child', status: 'completed'}], total: 21, next_offset: null});
  await pendingNav;
  assert.match(container.innerHTML, /Finished child/);
  assert.equal(childEl.dataset.childOffset, '20');
  const refresh = ctx.showRunChildren(childEl);
  completeChild({runs: [{id: 'child', title: 'Updated child', status: 'completed'}], total: 21, next_offset: null});
  await refresh;
  assert.deepEqual(childOffsets, [20, 20]);
  assert.match(container.innerHTML, /Updated child/);
});

test('local personal settings save team address and default space independently and toggle NAS web URL field', async () => {
  const calls = [];
  const config = {local_url: 'http://localhost:8876', team_url: null, team_web_url: null, default_space: 'local', revision: 1};
  const {ctx, field} = createWebContext(['spaces.js'], {
    api: async (_, body) => {
      calls.push(body);
      return {configuration: {...config, ...body.change, revision: 2}};
    },
  });

  ctx.personalSettings(null);
  assert.equal(field('settings-personal').innerHTML, '');

  ctx.personalSettings(config);
  assert.doesNotMatch(field('settings-personal').innerHTML, /href=|<dialog/);
  assert.equal(field('space-web-field').hidden, true);

  const event = id => ({currentTarget: field(id), preventDefault() {}});
  field('space-team-url').value = 'https://team.example';
  field('spaces-form').onsubmit(event('spaces-form'));
  await Promise.resolve();
  assert.deepEqual({...calls[0].change}, {team_url: 'https://team.example'});

  field('space-default').value = 'team';
  await field('default-platform-form').onsubmit(event('default-platform-form'));
  assert.deepEqual({...calls[1].change}, {default_space: 'team'});

  field('space-team-url').value = 'nas:///team';
  field('space-team-url').oninput();
  assert.equal(field('space-web-field').hidden, false);
});
