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

test('work overview 30s urgency triage console surfaces silent degradation with round strips, unifies active topics, and folds completed series', () => {
  const {ctx} = createWebContext(['work.js']);
  const html = vm.runInContext(`workOverviewHTML({
    active_total: 1,
    active: [{id:'r1', timeline_id:'tl-r1', title:'Eval A', status:'running', loop_name:'自动研究', created_by:'alice', latest_progress:'第 3 轮 +1.2%', subscribed:true, subscription_label:'👤 alice 私聊', last_activity_at:10}],
    companions: [
      {
        id:'comp-deg', timeline_id:'tl-deg', title:'Teacher Triple 推理', owner:'alice', overall_status:'running', subscribed:false,
        rounds_overview:{rounds:[{id:'s1', title:'Stage 1'}]},
        anomalies:[{kind:'format_fallback', message:'32.4% 格式回退'}],
        snapshot:{mode:'batch_shards', valid_rate:0.676}
      },
      {id:'comp-done-1', timeline_id:'tl-s1', title:'Stage2 R1 random', owner:'bob', tags:['外部伴随','bob','rerank-ab'], primary_tag:'rerank-ab', topic_group_key:'bob::rerank-ab', overall_status:'completed', north_star:{summary_text:'F1 0.819 基线'}, last_activity_at:5},
      {id:'comp-done-2', timeline_id:'tl-s2', title:'Stage2 R2 hard_neg', owner:'bob', tags:['外部伴随','bob','rerank-ab'], primary_tag:'rerank-ab', topic_group_key:'bob::rerank-ab', overall_status:'completed', north_star:{summary_text:'F1 0.831 (+1.2%)'}, last_activity_at:6},
      {id:'comp-done-3', timeline_id:'tl-s3', title:'Stage2 R3 coverage_first', owner:'bob', tags:['外部伴随','bob','rerank-ab'], primary_tag:'rerank-ab', topic_group_key:'bob::rerank-ab', overall_status:'completed', north_star:{summary_text:'🏆 最优 F1 0.842 (+2.8%)'}, last_activity_at:7},
      {id:'comp-solo-1', timeline_id:'tl-u1', title:'独立摸底实验 A', owner:'bob', tags:['外部伴随','bob'], primary_tag:'', topic_group_key:'', overall_status:'completed', north_star:{summary_text:'F1 0.790'}, last_activity_at:3}
    ],
    active_charts: [{run_id:'r1', run_title:'Eval A', name:'主指标', summary:'best 0.91', series:[{label:'acc', points:[[1,0.8],[2,0.91]]}]}],
    attention: [],
    recent: [],
    goal_count: 1,
    goal_needs: [{id:'n1', goal_id:'g1', goal_title:'G', text:'Hidden raw prose', requester:'bob', status:'posted'}]
  }, [])`, ctx);

  assert.match(html, /需介入与止损/);
  assert.match(html, /valid 67\.6% · 32\.4% 格式回退/);
  assert.match(html, /href="#timeline\/tl-deg\?focus=diagnosis"/);
  assert.match(html, /🔕 未绑飞书告警/);
  assert.match(html, /进行中的任务/);
  assert.match(html, /自动研究 · alice/);
  assert.match(html, /第 3 轮 \+1\.2%/);
  assert.match(html, /运行指标走势[\s\S]*?best 0\.91/);
  assert.match(html, /近期完结课题/);
  assert.match(html, /#rerank-ab 专题演进/);
  assert.doesNotMatch(html, /#外部伴随 专题演进|#bob 专题演进/);
  assert.match(html, /展开 3 轮课题 ▾/);
  assert.match(html, /href="#work\/compare\?tag=rerank-ab"/);
  assert.match(html, /\+ 接入实验目录/);
  assert.match(html, /协作目标 1 项卡点待协同/);
  assert.doesNotMatch(html, /Hidden raw prose|尚无定时任务|Timeline →/);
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
  ctx.page = 'monitors';
  field('timelines-list').innerHTML = 'new page';
  resolveLate({groups: [], timelines: []});
  await pending;
  assert.equal(field('timelines-list').innerHTML, 'new page');

  // Task list cards source badges, raw machine KV stripping, and subscription badges
  const cards = ctx.timelineCards([
    {
      id: 'tl-comp-1', title: 'Teacher Triple Inference', companion_id: 'comp-triple', owner: 'alice',
      overall_status: 'running', subscribed: false,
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
  assert.match(cards, /外部目录 · 只读/);
  assert.match(cards, /托管 Loop/);
  assert.doesNotMatch(cards, /mode · batch_shards/);
  assert.match(cards, /17\/33 分片推进中/);
  assert.match(cards, /🔕 无飞书告警/);
  assert.match(cards, /🔔 👤 alice 飞书私聊/);
});

test('Bidirectional canonical topic detail renders identical 3-layer view on #work/timelines and #work/companions, keeps platform diagnostics, and hides empty Run shells', async () => {
  // 1. Native Run-backed Timeline retains platform alert diagnostics & saved local results
  const nativeEnv = createWebContext(['work.js'], {
    page: 'timeline',
    activeRoute: {type: 'timeline', id: 't1'},
    platformCall: async () => ({
      timeline: {title: 'Work', objective: 'Goal', constraints: 'Limits'},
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
  assert.match(nativeEnv.field('timeline-mode-switch').innerHTML, /执行过程 \(Run\)/);
  assert.match(nativeEnv.field('timeline-content').innerHTML, /href="#run\/run1" data-route-link/);
  assert.match(nativeEnv.field('timeline-content').innerHTML, /My &lt;progress&gt;/);
  assert.match(nativeEnv.field('timeline-content').innerHTML, /\[FileNotFoundError\] Missing base weights/);
  assert.match(nativeEnv.field('work-entries').innerHTML, /data-after="100"/);

  const localResHtml = nativeEnv.ctx.savedResultsHTML({timeline: {}, results: {records: [{id: 'a<1', type: 'score', revision: 2}], complete: true}}, 'local');
  assert.match(localResHtml, /已保存结果[\s\S]*?data-work-result="a&lt;1"[\s\S]*?data-result-timeline="local"/);
  assert.doesNotMatch(localResHtml, /#run\//);

  // 2. Companion-backed Timeline without native Run hides disabled mode switch & strips raw companion_status KV echo
  const compOnly = createWebContext(['work.js'], {
    page: 'timeline',
    activeRoute: {type: 'timeline', id: 't-comp'},
    platformCall: async () => ({
      timeline: {id: 't-comp', title: 'External SFT', companion_id: 'comp-1', objective: 'Distill 1M'},
      runs: [],
      progress: {at: 5, kind: 'state', text: 'mode · training_dir · overall_status · failed · headline · 缺权重已停摆 6h · path · /mnt/shared/exp'},
      business_state: {total: 1, complete: true, records: [{type: 'companion_status', id: 'latest', revision: 1, summary: {mode: 'training_dir', headline: '缺权重已停摆 6h'}}]},
      entries: [],
      has_more: false,
    }),
  });
  await compOnly.ctx.showWorkTimeline('t-comp');
  assert.equal(compOnly.field('timeline-mode-switch').hidden, true);
  assert.doesNotMatch(compOnly.field('timeline-content').innerHTML, /本平台暂无关联 Run|mode · training_dir/);

  // 3. Bidirectional #work/timelines/<id> & #work/companions/<id> render identical 3-layer body
  const topicFixture = {
    topic_kind: 'companion',
    timeline_id: 'tl-uni-1',
    companion_id: 'comp-uni-1',
    timeline: {id: 'tl-uni-1', title: 'Unified Distill Topic', companion_id: 'comp-uni-1', objective: 'Distill 1M student', constraints: 'valid >= 80%', tags: ['distill-v1']},
    companion: {
      id: 'comp-uni-1', timeline_id: 'tl-uni-1', title: 'Unified Distill Topic', owner: 'alice',
      path: '/mnt/shared/distill/leaf_job', overall_status: 'running',
      suggested_parent_workspace: {path: '/mnt/shared/distill', sibling_count: 4},
    },
    subscription: {route: '', subscribed: false, preset: 'core', morning_digest: true},
    canonical_view: {
      owner: 'alice',
      north_star: {
        mode: 'research',
        champion: {name: 'sft_anchor', metric_name: 'F1', metric_value: '0.838', delta_vs_baseline: '+2.1%', guardrail_ok: true, guardrail_text: '✓ 达标', output_path: '/mnt/shared/distill/sft_anchor/ckpt'},
      },
      vitals: [{name: 'student_run', five_state: 'healthy', progress_pct: 60, progress_text: 'step 600/1000', eta_text: 'ETA 12m'}],
      recent_wave: {total_count: 2, items: [
        {name: 'student_run', five_state: 'healthy', metric_text: 'step 600/1000', recipe_diff: ['lr=2e-5']},
        {name: 'sft_anchor', five_state: 'completed', metric_text: 'F1 0.838 (+2.1%)', output_path: '/mnt/shared/distill/sft_anchor/ckpt', is_champion: true},
      ]},
      spine: {kind: 'research_spine', mainline: [{name: 'sft_anchor', role: 'champion', metric_text: 'F1 0.838'}], falsified_hypotheses: [], engineering_faults: []},
    },
    entries: [{sequence: 1, at: 20, kind: 'progress', actor: 'platform', text: 'student_run 推进至 step 600/1000'}],
    has_more: false,
  };
  const biEnv = createWebContext(['companion.js', 'work.js'], {
    page: 'timeline',
    activeRoute: {type: 'timeline', id: 'tl-uni-1'},
    routeHash: r => `#work/${r.type}s/${r.id}`,
    api: async url => {
      assert.ok(url === 'topics/tl-uni-1' || url === 'topics/comp-uni-1');
      return topicFixture;
    },
    platformCall: async () => topicFixture,
  });

  await biEnv.ctx.showWorkTimeline('tl-uni-1');
  assert.match(biEnv.field('timeline-header-badges').innerHTML, /外部目录 · 只读/);
  assert.match(biEnv.field('timeline-reroot-slot').innerHTML, /发现上级工作区含 <strong>4<\/strong> 项同组实验/);
  assert.match(biEnv.field('timeline-toolbar').innerHTML, /🔕 裸跑无飞书告警 · 开启止损/);
  assert.doesNotMatch(biEnv.field('timeline-toolbar').innerHTML, /Timeline →/);
  for (const needle of [/id="topic-north-star"/, /🏆 当前最优: <code>sft_anchor<\/code>/, /id="topic-l1-vitals"/, /step 600\/1000/, /目标、限制与工作记录 ▾/]) {
    assert.match(biEnv.field('timeline-content').innerHTML, needle);
  }

  biEnv.ctx.page = 'companion';
  biEnv.ctx.activeRoute = {type: 'companion', id: 'comp-uni-1'};
  await biEnv.ctx.showCompanionPage({type: 'companion', id: 'comp-uni-1'});
  for (const needle of [/id="topic-north-star"/, /🏆 当前最优: <code>sft_anchor<\/code>/, /id="topic-l1-vitals"/, /step 600\/1000/]) {
    assert.match(biEnv.field('companion-detail-content').innerHTML, needle);
  }
  assert.doesNotMatch(biEnv.field('companion-page-toolbar').innerHTML, /Timeline →/);

  // 4. Native managed Loop Run with 3-layer canonical_view deduplicates work-focus and duplicate L3 spine.series observation chart while keeping intent, Run link, trail, state & results
  const nativeRichTopic = {
    topic_kind: 'native_run',
    timeline_id: 'tl-native-rich',
    timeline: {id: 'tl-native-rich', title: 'Managed Auto Research', objective: 'Improve F1 >= 0.90', constraints: '8xA100 <= 12h', active_run_id: 'run-ar-1'},
    active_run: {id: 'run-ar-1', title: 'Auto Research R3', status: 'running', created_by: 'alice'},
    runs: [{id: 'run-ar-1', title: 'Auto Research R3', status: 'running', created_by: 'alice'}],
    progress: {at: 30, kind: 'progress', text: 'R3 准确率提升至 0.912 (+3.4pt)'},
    observations: {
      views: [{name: '评估趋势', at: 30, view: {summary: 'best 0.912', series: [{label: 'accuracy', points: [[1, 0.878], [2, 0.912]]}]}}],
      arrangements: [],
    },
    business_state: {total: 1, complete: true, records: [{type: 'best_checkpoint', id: 'r3', revision: 1, at: 29, summary: {value: 'ckpt-r3'}}]},
    results: {complete: true, records: [{id: 'res-r3', summary: 'R3 评估产出', revision: 1, at: 28, source_run_id: 'run-ar-1', task_id: 'score-3'}]},
    entries: [{sequence: 2, at: 30, kind: 'progress', text: 'R3 准确率提升至 0.912 (+3.4pt)'}],
    canonical_view: {
      owner: 'alice',
      north_star: {
        mode: 'research',
        champion: {name: 'round_3', metric_name: 'accuracy', metric_value: '0.912', delta_vs_baseline: '+3.4pt', guardrail_ok: true},
      },
      vitals: [{name: 'Auto Research R3', five_state: 'healthy', progress_text: 'R3 进行中'}],
      recent_wave: {total_count: 1, items: [{name: 'round_3', five_state: 'completed', metric_text: 'accuracy 0.912', is_champion: true}]},
      spine: {
        kind: 'research_spine',
        mainline: [{name: 'round_1', role: 'baseline', metric_text: '0.878'}, {name: 'round_3', role: 'champion', metric_text: '0.912'}],
        falsified_hypotheses: [],
        engineering_faults: [],
        series: [{label: 'accuracy', points: [[1, 0.878], [2, 0.912]]}],
      },
    },
    has_more: false,
  };
  const nativeRichEnv = createWebContext(['companion.js', 'work.js'], {
    page: 'timeline',
    activeRoute: {type: 'timeline', id: 'tl-native-rich'},
    routeHash: r => `#work/${r.type}s/${r.id}`,
    api: async () => nativeRichTopic,
    platformCall: async () => nativeRichTopic,
  });
  await nativeRichEnv.ctx.showWorkTimeline('tl-native-rich');
  const richContent = nativeRichEnv.field('timeline-content').innerHTML;
  assert.match(richContent, /id="topic-north-star"/);
  assert.doesNotMatch(richContent, /class="progress-focus"/); // work-focus deduplicated!
  assert.equal((richContent.match(/class="observation-chart/g) || []).length, 1); // chart rendered once in L3 spine-trend-fold, not duplicated in timeline-observations!
  assert.match(richContent, /Improve F1 &gt;= 0\.90/); // intent preserved
  assert.match(richContent, /Auto Research R3/); // Run link preserved
  assert.match(richContent, /近期工作脉络[\s\S]*?R3 准确率提升至 0\.912/); // trail preserved
  assert.match(richContent, /业务状态[\s\S]*?best_checkpoint/); // business state preserved
  assert.match(richContent, /已保存结果[\s\S]*?R3 评估产出/); // saved results preserved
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
  assert.match(table, /0\.91<span class="sota-pill">最优<\/span>/);
  assert.match(table, /0\.02<span class="sota-pill">最优<\/span>/);
  assert.match(table, /最新 0\.79/);
  assert.match(table, /&lt;Plan A&gt;/);
  assert.doesNotMatch(table, /<Plan A>/);

  const svg = ctx.compareOverlaySVG(ordered, 'f1');
  assert.match(svg, /data-interactive-chart[\s\S]*?data-chart-series="0"[\s\S]*?第 2 步 · distill-2[\s\S]*?data-chart-series="1"/);

  const cards = ctx.compareCardsHTML(ordered);
  assert.match(cards, /第 2 轮过拟合[\s\S]*?s3:\/\/m\/a/);
});

test('monitoring trends and observation charts preserve zero readings, break across sampling gaps, and reuse canonical #run routes', () => {
  const monitorScript = fs.readFileSync('loop_anything/web/monitoring.js', 'utf8');
  const {ctx} = createWebContext(['work.js', monitorScript]);

  assert.doesNotMatch(monitorScript, /taskDependencyGraph|renderGraph|read_task|read_run|task_history/);
  assert.match(ctx.monitoringRunLink('run-one', 'One'), /href="#run\/run-one" data-route-link/);

  const m = {metrics: [], sample: {data: {available: 0, done: true, status: 'running'}}};
  assert.equal(ctx.monitorMetrics(m).length, 1);
  assert.equal(ctx.monitorMetrics(m)[0].unit, '');
  assert.equal(ctx.monitorValue(m.sample.data, 'available'), 0);

  const trend = ctx.monitorTrend([{at: 1, data: {n: 0}}, {at: 2, data: null, error: 'timeout'}, {at: 3, data: {n: 8}}], {key: 'n', label: 'count', unit: ''});
  assert.match(trend, /M42\.0 92\.0 M512\.0 27\.0/);
  assert.doesNotMatch(trend, / L/);
  assert.match(trend, /data-chart-value="0"[\s\S]*?chart-tooltip/);

  const fig = ctx.observationFigure([{label: 'precision', points: [[1, 0.876543], [2, 0]]}, {label: 'recall', points: [[1, 0.5]]}]);
  assert.match(fig, /data-chart-position="1" data-chart-value="0\.876543"/);
  assert.match(fig, /data-chart-label="recall" data-chart-position="1"/);
});

test('monitoring readings group resource rows and pool sections, handle stale/ambiguous metrics, and support display overrides', () => {
  const {ctx} = createWebContext(['work.js', 'monitoring.js'], {
    localStorage: {getItem: key => (key === 'monitor-section:group:gpu:私有池' ? 'false' : null)},
  });

  const capacity = {
    name: '容量', data_state: 'fresh', sample: {data: {a: 0, b: 3, c: 5, d: 2}},
    metrics: [
      {key: 'a', label: 'west · 总量', unit: '张'}, {key: 'b', label: 'east · 空余', unit: '张'},
      {key: 'c', label: 'east · 总量', unit: '张'}, {key: 'd', label: 'west · 空余', unit: '张'},
    ],
  };
  const freshHtml = ctx.monitorReadings(capacity);
  assert.match(freshHtml, /scope="row">west<\/th><td>0 <small>张<\/small><\/td><td>2 /);
  assert.match(freshHtml, /scope="row">east<\/th><td>5 <small>张<\/small><\/td><td>3 /);

  capacity.data_state = 'stale';
  assert.equal(ctx.monitorReadings(capacity).match(/>—<\/span>/g).length, 4);
  capacity.metrics[3].label = 'west · 总量';
  assert.equal(ctx.monitorReadings(capacity).match(/<dt>/g).length, 4);

  const barsMonitor = {
    name: '样例', display: 'bars', data_state: 'fresh', sample: {data: {net: -8, memory: 0}},
    metrics: [{key: 'net', unit: 'MB/s'}, {key: 'memory', unit: 'GB'}],
  };
  const barsHtml = ctx.monitorReadings(barsMonitor);
  assert.equal(barsHtml.match(/class="comparison-bars"/g).length, 2);
  assert.match(barsHtml, /left:0%;width:100%[\s\S]*?>0 <small>GB/);
  assert.match(ctx.monitorReadings(barsMonitor, {view: 'table'}), /<td>-8 <small>MB\/s/);
  assert.match(ctx.monitorReadings(barsMonitor, {view: 'trend', metric: 'memory'}), /data-trend-metric="memory"/);

  const poolMetrics = (pool, row, name) => ['总量', '空余'].map((label, i) => ({key: [pool, row, i].join('.'), label: `${name} · ${label}`, unit: '张'}));
  const gpuMonitor = {
    id: 'gpu', name: 'GPU', display: 'table', metrics: [], data_state: 'fresh',
    sample: {
      data: {
        private: {total: [8, 0], queue: [8, 0]}, public: {total: [50, 20], queue: [50, 20]},
        metric_groups: [
          {label: '私有池', metrics: [...poolMetrics('private', 'total', '合计'), ...poolMetrics('private', 'queue', 'private-a')]},
          {label: '公有池', metrics: [...poolMetrics('public', 'total', '合计'), ...poolMetrics('public', 'queue', 'public-a')]},
        ],
      },
    },
  };
  const gpuHtml = ctx.monitorReadings(gpuMonitor);
  assert.match(gpuHtml, /data-monitor-section="group:gpu:私有池"><summary>/);
  assert.match(gpuHtml, /data-monitor-section="group:gpu:公有池" open><summary>/);
  assert.match(gpuHtml, /合计<\/th><td>8 <small>张<\/small><\/td><td>0 /);
  assert.match(gpuHtml, /合计<\/th><td>50 <small>张<\/small><\/td><td>20 /);
  assert.match(ctx.monitorReadings(gpuMonitor, {view: 'trend', metric: 'public.total.1'}), /公有池 · 合计 · 空余/);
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
