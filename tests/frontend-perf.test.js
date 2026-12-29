'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[c]));

function createApiContext(fetchImpl) {
  const src = fs.readFileSync('loop_anything/web/app.js', 'utf8');
  const slice = src.slice(src.indexOf('const API_ETAG_MAX ='), src.indexOf('function dismissToast('));
  const ctx = vm.createContext({
    Map,
    Set,
    Promise,
    AbortSignal,
    fetch: fetchImpl,
    run: null,
  });
  vm.runInContext(slice, ctx);
  return ctx;
}

test('api() Weak-ETag 304 cache reuses exact object reference, skips spaces/POST, and enforces 64-entry LRU bound', async () => {
  const seenHeaders = [];
  let jsonCalls = 0;
  let serverVersion = 1;
  const ctx = createApiContext(async (url, opts = {}) => {
    seenHeaders.push({url, method: opts.method || 'GET', inm: opts.headers?.['If-None-Match'] || null});
    if (url === '/api/spaces') {
      return {ok: true, status: 200, headers: new Headers({ETag: 'W/"sp1"'}), json: async () => ({space: 'local', configuration: {revision: 1}})};
    }
    if (opts.method === 'POST') {
      return {ok: true, status: 200, headers: new Headers({ETag: 'W/"post1"'}), json: async () => ({ok: true})};
    }
    if (url === '/api/gone') {
      return {ok: false, status: 404, headers: new Headers(), json: async () => ({error: 'missing'})};
    }
    const tag = `W/"v${serverVersion}-${url}"`;
    if (opts.headers?.['If-None-Match'] === tag) {
      return {
        ok: false,
        status: 304,
        headers: new Headers({ETag: tag}),
        json: async () => { jsonCalls++; throw new Error('304 must not parse JSON'); },
      };
    }
    return {
      ok: true,
      status: 200,
      headers: new Headers({ETag: tag}),
      json: async () => { jsonCalls++; return {url, ver: serverVersion}; },
    };
  });

  // 1. Initial GET stores ETag; second GET sends If-None-Match and returns identical reference on 304
  const first = await ctx.api('workbench');
  const second = await ctx.api('workbench');
  assert.equal(second, first, '304 must return exact cached JS object reference');
  assert.equal(jsonCalls, 1, '304 must skip response.json()');
  assert.equal(seenHeaders[0].inm, null);
  assert.equal(seenHeaders[1].inm, 'W/"v1-/api/workbench"');

  // 2. Server version bumps -> 200 replaces cached object
  serverVersion = 2;
  const third = await ctx.api('workbench');
  assert.notEqual(third, first);
  assert.equal(third.ver, 2);

  // 3. spaces and POST bypass ETag cache completely
  await ctx.api('spaces');
  await ctx.api('spaces');
  assert.equal(seenHeaders.at(-1).inm, null);
  await ctx.api('tools', {tool: 'list_timelines'});
  assert.equal(seenHeaders.at(-1).method, 'POST');
  assert.equal(seenHeaders.at(-1).inm, null);

  // 4. Bounded 64-entry LRU: fill 64 entries, refresh entry #0 via 304, insert #64 -> #1 evicted, #0 kept!
  ctx.clearApiEtagCache();
  for (let i = 0; i < 64; i++) await ctx.api(`item/${i}`);
  const refreshedZero = await ctx.api('item/0'); // 304 refreshes item/0 to MRU
  assert.equal(refreshedZero.url, '/api/item/0');
  await ctx.api('item/64'); // evicts LRU (item/1)
  seenHeaders.length = 0;
  await ctx.api('item/0');
  await ctx.api('item/1');
  assert.ok(seenHeaders[0].inm, 'Refreshed MRU entry item/0 should remain cached');
  assert.equal(seenHeaders[1].inm, null, 'Evicted LRU entry item/1 should miss cache');

  // 5. 404 clears entry cleanly
  await assert.rejects(() => ctx.api('gone'), /missing/);
});

test('index.html excludes eager xterm assets and terminal.js lazy-loads with build version & clean error retry', async () => {
  const html = fs.readFileSync('loop_anything/web/index.html', 'utf8');
  assert.doesNotMatch(html, /\/xterm\.js|\/xterm-fit\.js|\/xterm\.css/, 'index.html must not eagerly load xterm assets');

  const appended = [];
  let failOnce = true;
  const head = {
    append(node) {
      appended.push(node);
      if (node.tagName === 'SCRIPT') {
        if (node.src.includes('/xterm.js') && failOnce) {
          failOnce = false;
          queueMicrotask(() => node.onerror?.());
        } else {
          queueMicrotask(() => {
            if (node.src.includes('/xterm.js')) ctx.Terminal = function MockTerminal() {};
            if (node.src.includes('/xterm-fit.js')) ctx.FitAddon = {FitAddon: function MockFit() {}};
            node.onload?.();
          });
        }
      }
    },
  };
  const elementsBySel = new Map();
  const ctx = vm.createContext({
    Promise,
    CSS: {escape: s => s},
    document: {
      currentScript: {getAttribute: () => '/terminal.js?v=build-42'},
      head,
      body: {append() {}},
      createElement(tag) {
        const el = {tagName: tag.toUpperCase(), dataset: {}, remove() { this._removed = true; }, addEventListener() {}};
        return el;
      },
      querySelector(sel) { return elementsBySel.get(sel) || null; },
      addEventListener() {},
    },
    $: () => ({onclick: null, onchange: null, addEventListener() {}}),
    safely: fn => fn(),
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/terminal.js', 'utf8'), ctx);

  // First attempt fails -> clears promise so retry can succeed cleanly
  await assert.rejects(() => ctx.ensureXtermLoaded(), /无法加载终端组件/);
  await ctx.ensureXtermLoaded();
  assert.equal(typeof ctx.Terminal, 'function');
  assert.equal(typeof ctx.FitAddon.FitAddon, 'function');
  const srcs = appended.filter(n => n.tagName === 'SCRIPT').map(n => n.src);
  assert.ok(srcs.includes('/xterm.js?v=build-42'));
  assert.ok(srcs.includes('/xterm-fit.js?v=build-42'));
  assert.ok(appended.some(n => n.tagName === 'LINK' && n.href === '/xterm.css?v=build-42'));
});

test('library.js supports ?summary=true counts, groups versions by loop_id, and filters via instant search', () => {
  const ctx = vm.createContext({
    Map, Set, esc,
    pretty: v => JSON.stringify(v, null, 2),
    document: {addEventListener() {}},
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/library.js', 'utf8'), ctx);

  // 1. Summary projection counts work without nodes/implementations trees
  assert.equal(ctx.implementationSummary({node_count: 6, bound_node_count: 6}).text, '已就绪（全部节点已绑定）');
  assert.equal(ctx.implementationSummary({node_count: 6, bound_node_count: 2}).text, '部分实现 · 2/6 节点已绑定');
  assert.equal(ctx.implementationSummary({node_count: 6, bound_node_count: 0}).text, '仅定义流程，尚未绑定执行方式');

  // 2. Group versions by loop_id: non-archived highest numeric version (v10 > v2 > v1) leads, archived v11 folded
  const items = [
    {key: 'alpha@v1', archived_at: null, aliases: [{alias: 'legacy'}], node_count: 3, bound_node_count: 3, loop_definition: {id: 'alpha', name: 'Alpha Search', version: '1', description: 'v1 desc'}},
    {key: 'alpha@v2', archived_at: null, aliases: [], node_count: 3, bound_node_count: 3, loop_definition: {id: 'alpha', name: 'Alpha Search', version: '2', description: 'v2 desc'}},
    {key: 'alpha@v10', archived_at: null, aliases: [{alias: 'stable'}], node_count: 4, bound_node_count: 4, loop_definition: {id: 'alpha', name: 'Alpha Search', version: '10', description: 'v10 latest'}},
    {key: 'alpha@v11', archived_at: 1700000000, aliases: [], node_count: 4, bound_node_count: 4, loop_definition: {id: 'alpha', name: 'Alpha Search', version: '11', description: 'archived'}},
    {key: 'beta@v1', archived_at: null, aliases: [], node_count: 2, bound_node_count: 1, loop_definition: {id: 'beta', name: 'Beta Trainer', version: '1', description: 'beta desc'}},
  ];
  const html = ctx.renderCatalogCardsHTML(items, new Map([['alpha', {caseCount: 4}]]), '');
  assert.equal((html.match(/class="panel catalog-card"/g) || []).length, 2, 'Should render 2 grouped Loop cards instead of 5 flat cards');
  assert.match(html, /@stable[\s\S]*?v10[\s\S]*?data-loop="alpha@v10">Alpha Search/);
  assert.match(html, /class="catalog-older-versions" data-preserve-key="loop-versions:alpha"><summary>历史版本（3）<\/summary>/);
  assert.match(html, /data-loop="alpha@v2"/);
  assert.match(html, /data-loop="alpha@v1"/);
  assert.match(html, /data-loop="alpha@v11"/);
  assert.match(html, /部分实现 · 1\/2 节点已绑定/);

  // 3. Instant search matching an older version's alias auto-opens the older-versions disclosure
  const legacyHit = ctx.renderCatalogCardsHTML(items, new Map(), 'legacy');
  assert.equal((legacyHit.match(/class="panel catalog-card"/g) || []).length, 1);
  assert.match(legacyHit, /class="catalog-older-versions"[^>]*open>/);
  assert.match(legacyHit, /data-loop="alpha@v1"/);
  assert.doesNotMatch(legacyHit, /Beta Trainer/);

  // 4. Unmatched query shows clean empty message
  assert.match(ctx.renderCatalogCardsHTML(items, new Map(), 'nonexistent-xyz'), /没有匹配的 Loop/);
});

test('work.js: fetchMergedTimelineTopic uses 1-RTT embedded payload without mutating ETag cache, parallelizes fallback, and workbenchPage skips redundant list_runs', async () => {
  const fields = new Map();
  const field = id => {
    if (!fields.has(id)) {
      fields.set(id, {id, innerHTML: '', textContent: '', value: '', hidden: false, disabled: false, options: [], dataset: {}, add() {}, showModal() {}, querySelector: () => null, querySelectorAll: () => []});
    }
    return fields.get(id);
  };
  const apiCalls = [];
  const toolCalls = [];
  const cachedTopic = {
    source_kind: 'native_run',
    timeline_id: 'tl-1',
    run_id: 'r-1',
    title: 'Unified Run',
    status: 'completed',
    timeline: {id: 'tl-1', active_run_id: 'r-1', title: 'Unified Run'},
    runs: [{id: 'r-1', status: 'completed'}],
    entries: [{sequence: 1, at: 10, kind: 'progress', text: 'done'}],
    has_more: false,
    charts: [{name: 'pre-mig', series: [{label: 'loss', points: [[1, 0.5]]}]}],
    artifacts: [{label: 'ckpt', path: '/tmp/ckpt'}],
    workspace_run: {
      id: 'r-1', status: 'completed',
      charts: [{name: 'native', series: [{label: 'acc', points: [[1, 0.9]]}]}],
      tasks: {}, executions: [], loop_definition: {nodes: {}},
    },
  };
  const beforeSnapshot = JSON.stringify(cachedTopic);
  const ctx = vm.createContext({
    Date, Intl, URL, URLSearchParams, Map, Set, Promise,
    document: {addEventListener() {}, querySelector: () => null, querySelectorAll: () => []},
    window: {addEventListener() {}},
    $: field,
    page: 'timeline',
    activeRoute: {type: 'timeline', id: 'tl-1'},
    esc,
    runDate: v => String(v),
    routeHash: r => '#' + r.type + (r.id ? '/' + r.id : ''),
    navLink: (_, l) => l,
    badge: s => s,
    api: async url => {
      apiCalls.push(url);
      if (url === 'topics/tl-1') return cachedTopic;
      if (url === 'topics/tl-1?meta_only=1') return {outlets: [], subscription: {}, source_kind: 'native_run'};
      return null;
    },
    platformCall: async (tool, args) => {
      toolCalls.push([tool, args]);
      if (tool === 'list_timelines') {
        return {
          timelines: [
            {id: 't1', active_run_id: 'r1', active_run: {id: 'r1', title: 'Run 1', status: 'running', user_action: {label: '确认'}}},
            {id: 't2', active_run_id: 'r2', active_run: {id: 'r2', title: 'Run 2', status: 'completed'}, user_action: {label: '审批'}},
          ],
          groups: [],
        };
      }
      return {runs: []};
    },
    toast() {},
    safely: fn => fn(),
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/work.js', 'utf8'), ctx);

  // 1. Embedded 1-RTT path skips read_timeline & workspace GET AND leaves cachedTopic unmutated
  const merged = await ctx.fetchMergedTimelineTopic('tl-1', 0);
  assert.deepEqual(apiCalls, ['topics/tl-1']);
  assert.deepEqual(toolCalls, []);
  assert.equal(merged.workspace_run.charts.length, 2);
  assert.equal(merged.workspace_run._migrated_artifacts.length, 1);
  assert.equal(JSON.stringify(cachedTopic), beforeSnapshot, 'Cached topicData & workspace_run must not be mutated in place');

  // 2. openTopicSubDialog requests ?meta_only=1
  await ctx.openTopicSubDialog('tl-1');
  assert.equal(apiCalls.at(-1), 'topics/tl-1?meta_only=1');

  // 3. workbenchPage skips 2nd list_runs POST when active_run is embedded
  const pageData = await ctx.workbenchPage({limit: 6});
  assert.deepEqual(toolCalls.map(c => c[0]), ['list_timelines']);
  assert.equal(pageData.timelines[0].user_action.label, '确认');
  assert.equal(pageData.timelines[1].user_action.label, '审批');

  // 4. Fallback mode parallelizes read_timeline & workspace GET when both needed
  let releaseTl, releaseWs;
  const started = [];
  ctx.api = url => {
    if (url === 'topics/tl-fallback') return Promise.resolve({source_kind: 'native_run', timeline_id: 'tl-fallback', run_id: 'r-fb', timeline: {id: 'tl-fallback', active_run_id: 'r-fb'}});
    if (url.startsWith('runs/r-fb?view=workspace')) {
      started.push('workspace');
      return new Promise(r => { releaseWs = r; });
    }
    return Promise.resolve(null);
  };
  ctx.platformCall = tool => {
    if (tool === 'read_timeline') {
      started.push('read_timeline');
      return new Promise(r => { releaseTl = r; });
    }
    return Promise.resolve({});
  };
  const fallbackPromise = ctx.fetchMergedTimelineTopic('tl-fallback', 0);
  await new Promise(r => setImmediate(r));
  assert.deepEqual(started.sort(), ['read_timeline', 'workspace'], 'Fallback read_timeline and workspace GET should run in parallel');
  releaseTl({entries: [{sequence: 1, at: 1, kind: 'progress', text: 'ok'}], has_more: false});
  releaseWs({id: 'r-fb', status: 'running', tasks: {}, executions: [], charts: []});
  const fbRes = await fallbackPromise;
  assert.equal(fbRes.workspace_run.id, 'r-fb');
  assert.equal(fbRes.entries.length, 1);

  // 5. Overview DOM folding caps visible tag_groups at 10 and completed bucket at 12
  const manyTags = Array.from({length: 14}, (_, i) => ({tag: `t${i}`, display_name: `#t${i}`, native_count: 1, external_count: 0}));
  const manyCompleted = Array.from({length: 16}, (_, i) => ({
    id: `c${i}`, timeline_id: `c${i}`, title: `Done ${i}`, source_kind: 'native_run',
    overall_status: 'completed', urgency_bucket: 'completed', last_activity_at: i + 1,
  }));
  const overviewHtml = ctx.workOverviewHTML({topics_triage: manyCompleted, tag_groups: manyTags, active: [], attention: [], recent: []});
  assert.match(overviewHtml, /data-preserve-key="overview:more-tags"><summary>展开其余 4 个专题<\/summary>/);
  assert.match(overviewHtml, /data-preserve-key="overview:more-completed"><summary>展开其余 4 项近期完成<\/summary>/);
  const smallOverview = ctx.workOverviewHTML({topics_triage: manyCompleted.slice(0, 5), tag_groups: manyTags.slice(0, 4), active: [], attention: [], recent: []});
  assert.doesNotMatch(smallOverview, /overview-more-fold/);
});

test('polling backoff throttles run_library (8s), rsi (30s), terminal topics (30s); evals parallelizes A/B read_run; run_cockpit hoists edge graph', async () => {
  // 1. run_library background throttle (8s) vs immediate explicit call
  const runLibCode = fs.readFileSync('loop_anything/web/run_library.js', 'utf8');
  let runApiCount = 0;
  let nowMs = 100000;
  const runFields = new Map();
  const rField = id => {
    if (!runFields.has(id)) runFields.set(id, {id, value: id === 'runs-person' ? '*' : (id === 'runs-archived' ? 'exclude' : ''), innerHTML: '', textContent: '', disabled: false, querySelectorAll: () => []});
    return runFields.get(id);
  };
  const rlCtx = vm.createContext({
    Date: {now: () => nowMs},
    URLSearchParams, Map, Set,
    document: {addEventListener() {}, activeElement: null},
    $: rField, esc, badge: s => s, labels: {}, catalog: [], runs: [], listSignature: '',
    api: async () => { runApiCount++; return {runs: [], groups: [], loops: [], total: 0, next_offset: null}; },
    safely: fn => fn(),
  });
  vm.runInContext(runLibCode.slice(0, runLibCode.indexOf('let runFilterTimer')), rlCtx);
  await rlCtx.refreshRunLibrary({background: true});
  assert.equal(runApiCount, 1);
  nowMs += 3000; // < 8s -> throttled
  await rlCtx.refreshRunLibrary({background: true});
  assert.equal(runApiCount, 1);
  await rlCtx.refreshRunLibrary({background: false}); // explicit -> immediate
  assert.equal(runApiCount, 2);
  nowMs += 9000; // >= 8s -> polls again
  await rlCtx.refreshRunLibrary({background: true});
  assert.equal(runApiCount, 3);

  // 2. assignments.js (#rsi) throttles background refresh to 30s
  let rsiCalls = 0;
  let rsiNow = 200000;
  const rsiCtx = vm.createContext({
    Date: {now: () => rsiNow},
    document: {addEventListener() {}},
    $: () => ({innerHTML: '', lastMarkup: ''}),
    page: 'rsi', activeRoute: {type: 'rsi'},
    esc, runDate: v => String(v), navLink: (_, l) => l, pretty: v => JSON.stringify(v),
    api: async url => { rsiCalls++; return url === 'assignments/review' ? {items: []} : {versions: [], route_graduation: {candidates: []}}; },
    safely: fn => fn(),
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/assignments.js', 'utf8'), rsiCtx);
  await rsiCtx.refreshAssignments(false);
  assert.equal(rsiCalls, 2);
  rsiNow += 15000; // < 30s -> skipped
  await rsiCtx.refreshAssignments(false);
  assert.equal(rsiCalls, 2);
  rsiNow += 16000; // >= 30s -> refreshes
  await rsiCtx.refreshAssignments(false);
  assert.equal(rsiCalls, 4);

  // 3. evals.js parallelizes active + paired baseline read_run in showEvalsPage
  const readRunIds = [];
  const resolvers = {};
  const evalCtx = vm.createContext({
    Map, Set, Promise,
    document: {addEventListener() {}},
    $: () => ({innerHTML: '', textContent: '', value: '', dataset: {}, options: []}),
    page: 'evals', activeRoute: {type: 'evals'},
    esc, runDate: v => String(v), routeHash: () => '#evals', toast() {}, safely: fn => fn(),
    platformCall: (tool, args) => {
      if (args.operation === 'list') return Promise.resolve({cases: [], total: 0, has_more: false, tags: []});
      if (tool === 'list_loops') return Promise.resolve({loops: [], drafts: []});
      if (args.operation === 'list_runs') {
        return Promise.resolve({eval_runs: [{id: 'er-B', loop_id: 'l1', baseline_run: {eval_run_id: 'er-A'}, summary: {total: 1, passed: 1, failed: 0, changed: 0}}]});
      }
      if (args.operation === 'read_run') {
        readRunIds.push(args.eval_run_id);
        return new Promise(r => { resolvers[args.eval_run_id] = r; });
      }
      return Promise.resolve({});
    },
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/evals.js', 'utf8'), evalCtx);
  const evalP = evalCtx.showEvalsPage({type: 'evals'});
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.deepEqual(readRunIds.sort(), ['er-A', 'er-B'], 'Active and paired baseline read_run should fire in parallel');
  resolvers['er-B']({eval_run: {id: 'er-B', loop_id: 'l1', baseline_run: {eval_run_id: 'er-A'}, results: []}});
  resolvers['er-A']({eval_run: {id: 'er-A', loop_id: 'l1', results: []}});
  await evalP;

  // 3b. work.js terminal topic backoff (30s vs 5s active)
  let topicPollCalls = 0;
  let topicNow = 300000;
  const tFields = new Map();
  const tField = id => {
    if (!tFields.has(id)) tFields.set(id, {id, innerHTML: '', textContent: '', value: '', hidden: false, dataset: {}, querySelector: () => null, querySelectorAll: () => []});
    return tFields.get(id);
  };
  const tCtx = vm.createContext({
    Date: {now: () => topicNow},
    Intl, URL, URLSearchParams, Map, Set, Promise,
    document: {addEventListener() {}, querySelector: () => null, querySelectorAll: () => []},
    window: {addEventListener() {}},
    $: tField, page: 'timeline', activeRoute: {type: 'timeline', id: 'tl-done'},
    esc, runDate: v => String(v), routeHash: r => '#' + r.type + '/' + (r.id || ''), navLink: (_, l) => l, badge: s => s,
    api: async url => {
      if (url === 'topics/tl-done') {
        topicPollCalls++;
        return {source_kind: 'external_push', timeline_id: 'tl-done', title: 'Done Topic', status: 'completed', timeline: {id: 'tl-done', title: 'Done Topic', tags: []}, runs: [], entries: []};
      }
      return null;
    },
    platformCall: async () => ({entries: []}),
    toast() {}, safely: fn => fn(),
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/work.js', 'utf8'), tCtx);
  await tCtx.showWorkTimeline('tl-done');
  assert.equal(topicPollCalls, 1);
  topicNow += 10000; // 10s < 30s terminal backoff -> skipped!
  await tCtx.refreshObservations(false);
  assert.equal(topicPollCalls, 1);
  topicNow += 21000; // 31s >= 30s -> polls again
  await tCtx.refreshObservations(false);
  assert.equal(topicPollCalls, 2);

  // 4. run_cockpit.js hoists edge graph construction once across multiple faulted tasks
  let linksCalls = 0;
  const rcCtx = vm.createContext({
    Map, Set, Intl, Date,
    TaskHistory: {
      links() { linksCalls++; return [{from: 't0', to: 't1', kind: 'dependency'}, {from: 't1', to: 't2', kind: 'dependency'}]; },
    },
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/run_cockpit.js', 'utf8'), rcCtx);
  const multiFaultRun = {
    id: 'r-multi', status: 'running', loop_definition: {nodes: {n: {label: 'Node'}}},
    tasks: Object.fromEntries(Array.from({length: 6}, (_, i) => [`t${i}`, {id: `t${i}`, status: 'fault', created_at: i + 1, spec: {node: 'n'}}])),
    executions: [], hook_firings: [], charts: [],
  };
  const model = rcCtx.RunCockpit.adaptRunToCockpit(multiFaultRun);
  assert.equal(model.hardFaults.length, 6);
  assert.equal(linksCalls, 1, 'adaptNativeRun must build edge adjacency at most once across all faulted tasks');
});

test('F12: deferred poll DOM patches replay on subsequent 304 cached object references once selection/detail clears', async () => {
  // 1. Run workspace (app.js): cockpit patch skipped during text selection replays on next 304 identical ref
  const appSrc = fs.readFileSync('loop_anything/web/app.js', 'utf8');
  let selectedEl = null;
  const runFields = new Map();
  const rEl = id => {
    if (!runFields.has(id)) {
      runFields.set(id, {
        id, innerHTML: '', textContent: '', title: '', hidden: false, disabled: false, lastMarkup: '', dataset: {},
        querySelector: () => null, querySelectorAll: () => [],
      });
    }
    return runFields.get(id);
  };
  let nextRunPayload = null;
  let runEtag = 'W/"r1"';
  let run304Count = 0;
  const runV1 = {
    id: 'run-f12', title: 'Initial Title', status: 'running', created_by: 'alice',
    loop_definition: {id: 'lp', name: 'Loop', version: '1.0.0', nodes: {}},
    implementations: {}, tasks: {}, executions: [], settings: {revision: 1},
    hook_firings: [], notifications: [], events: [], agent_sessions: [],
    workspace_view: {tab: 'task-history', task: ''},
  };
  const runV2 = {...runV1, title: 'Updated Title', revision: 2};
  nextRunPayload = runV1;
  const appCtx = vm.createContext({
    Map, Set, Promise, URLSearchParams, AbortController, AbortSignal, Headers, Date,
    document: {
      activeElement: null,
      getElementById: rEl,
      getSelection: () => (selectedEl ? {rangeCount: 1, isCollapsed: false, getRangeAt: () => ({intersectsNode: el => el === selectedEl})} : null),
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener() {},
    },
    window: {addEventListener() {}, matchMedia: () => ({matches: false})},
    history: {state: null, replaceState() {}},
    location: {hash: ''},
    $: rEl,
    labels: {running: '运行中'},
    navigationSerial: 1, pendingRunNavigation: false, selectedTask: null,
    updateNavigationUI() {}, renderTimelineSettings: () => false,
    taskNeedsDetail: () => false, runAttentionItems: () => [], renderRunPanel: () => '<div>panel</div>',
    fetch: async (_url, opts = {}) => {
      if (opts.headers?.['If-None-Match'] === runEtag) {
        run304Count++;
        return {ok: false, status: 304, headers: new Headers({ETag: runEtag}), json: async () => { throw new Error('304 has no body'); }};
      }
      return {ok: true, status: 200, headers: new Headers({ETag: runEtag}), json: async () => nextRunPayload};
    },
    RunCockpit: {
      adaptRunToCockpit: r => ({title: r.title}),
      renderCockpitBar: m => `<bar>${m.title}</bar>`,
      renderCockpitView: m => `<view>${m.title}</view>`,
      patchDOM(el, html, {preserveSelection} = {}) {
        if (el.lastMarkup === html) return false;
        if (preserveSelection && el === selectedEl) return false;
        el.innerHTML = html; el.lastMarkup = html; return true;
      },
      bindCockpit() {},
      refreshLiveTimers() {},
    },
  });
  vm.runInContext(appSrc.slice(0, appSrc.indexOf("document.addEventListener('click'")), appCtx);
  appCtx.__initRun = runV1;
  vm.runInContext("page = 'runs'; selected = 'run-f12'; run = __initRun; renderRun();", appCtx);
  assert.equal(rEl('run-cockpit-view').innerHTML, '<view>Initial Title</view>');

  // User selects text in cockpit view; 200 poll delivers runV2 -> patch skipped and marked deferred
  selectedEl = rEl('run-cockpit-view');
  nextRunPayload = runV2;
  runEtag = 'W/"r2"';
  await appCtx.refreshRunWorkspace();
  assert.equal(rEl('run-cockpit-view').innerHTML, '<view>Initial Title</view>', 'Must preserve user text selection on poll');

  // User clears selection; next poll hits real ETag 304 returning identical cached runV2 ref -> deferred patch MUST apply now
  selectedEl = null;
  await appCtx.refreshRunWorkspace();
  assert.equal(run304Count, 1, 'Second poll must hit Weak-ETag 304 cache');
  assert.equal(rEl('run-cockpit-view').innerHTML, '<view>Updated Title</view>', 'Deferred cockpit DOM patch must apply on subsequent 304 ref');

  // 2. Topic page (work.js): open .business-record-detail skips section patch on 200, then replays on 304 once closed
  let topicNow = 500000;
  let detailOpen = false;
  const tFields = new Map();
  const tEl = id => {
    if (!tFields.has(id)) {
      tFields.set(id, {
        id, innerHTML: '', textContent: '', value: '', hidden: false, dataset: {}, lastMarkup: '',
        querySelector: () => null,
        querySelectorAll: sel => (sel === '.business-record-detail' && detailOpen ? [{innerHTML: '<div>expanded</div>'}] : []),
      });
    }
    return tFields.get(id);
  };
  const topicV1 = {
    source_kind: 'external_push', timeline_id: 'tl-f12', title: 'Topic V1', status: 'running',
    timeline: {id: 'tl-f12', title: 'Topic V1', objective: 'Obj V1', tags: []},
    runs: [], entries: [], business_state: {records: []}, results: {records: []},
  };
  const topicV2 = {
    ...topicV1, title: 'Topic V2',
    timeline: {id: 'tl-f12', title: 'Topic V2', objective: 'Obj V2', tags: []},
  };
  let curTopicObj = topicV1;
  const wCtx = vm.createContext({
    Date: {now: () => topicNow},
    Intl, URL, URLSearchParams, Map, Set, Promise,
    document: {addEventListener() {}, querySelector: () => null, querySelectorAll: () => []},
    window: {addEventListener() {}},
    $: tEl, page: 'timeline', activeRoute: {type: 'timeline', id: 'tl-f12'},
    esc, runDate: v => String(v), routeHash: r => '#' + r.type + '/' + (r.id || ''), navLink: (_, l) => l, badge: s => s,
    api: async url => (url === 'topics/tl-f12' ? curTopicObj : null),
    platformCall: async () => ({entries: []}),
    toast() {}, safely: fn => fn(),
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/work.js', 'utf8'), wCtx);
  await wCtx.showWorkTimeline('tl-f12');
  assert.match(tEl('work-intent').lastMarkup, /Obj V1/);

  // Open detail blocks section update when 200 poll delivers topicV2
  detailOpen = true;
  curTopicObj = topicV2;
  topicNow += 6000;
  await wCtx.refreshObservations(false);
  assert.match(tEl('work-intent').lastMarkup, /Obj V1/, 'Section must not overwrite open business-record-detail');
  assert.equal(tEl('work-intent').innerHTML, '', 'Blocked section must not mutate innerHTML while detail is open');

  // Detail closed; next poll returns 304 (EXACT SAME topicV2 ref!) -> deferred section update MUST apply
  detailOpen = false;
  topicNow += 6000;
  await wCtx.refreshObservations(false);
  assert.match(tEl('work-intent').innerHTML, /Obj V2/, 'Deferred topic section update must apply on subsequent 304 ref');
});

test('F16: cold #work/runs/<loopId> preserves synthetic runs-loop option when catalog and result.loops are empty', async () => {
  const runLibCode = fs.readFileSync('loop_anything/web/run_library.js', 'utf8');
  const fields = new Map();
  const makeSelect = (id, initVal = '') => {
    const el = {
      id,
      _html: '',
      _value: initVal,
      get innerHTML() { return this._html; },
      set innerHTML(v) {
        this._html = v;
        const vals = [...v.matchAll(/value="([^"]*)"/g)].map(m => m[1]);
        if (!vals.includes(this._value)) this._value = vals[0] || '';
      },
      get value() { return this._value; },
      set value(v) {
        const vals = [...this._html.matchAll(/value="([^"]*)"/g)].map(m => m[1]);
        this._value = (!this._html || vals.includes(v)) ? v : (vals[0] || '');
      },
      querySelectorAll: () => [],
      contains: () => false,
    };
    return el;
  };
  const field = id => {
    if (!fields.has(id)) {
      if (id === 'runs-loop') fields.set(id, makeSelect(id, 'cold-loop-xyz'));
      else if (id === 'runs-person') fields.set(id, makeSelect(id, '*'));
      else fields.set(id, {id, value: '', innerHTML: '', hidden: false, disabled: false, textContent: '', querySelectorAll: () => [], contains: () => false});
    }
    return fields.get(id);
  };
  const rlCtx = vm.createContext({
    Date, URLSearchParams, Map, Set,
    document: {activeElement: null, addEventListener() {}},
    $: field, esc, badge: s => s, labels: {}, catalog: [], runs: [], listSignature: '',
    api: async () => ({runs: [], total: 0, next_offset: null, groups: [], loops: []}),
    safely: fn => fn(),
  });
  vm.runInContext(runLibCode.slice(0, runLibCode.indexOf('let runFilterTimer')), rlCtx);
  await rlCtx.refreshRunLibrary();
  assert.equal(field('runs-loop').value, 'cold-loop-xyz', 'Synthetic loop option must survive refreshRunLibrary');
  assert.match(field('runs-loop').innerHTML, /value="cold-loop-xyz"/);
});

test('F14: openTerminal and ensureXtermLoaded do not throw ReferenceError when Terminal is loaded but FitAddon is undeclared', async () => {
  const termCode = fs.readFileSync('loop_anything/web/terminal.js', 'utf8');
  const loadedSrcs = [];
  const head = {
    append(el) {
      if (el.src) {
        loadedSrcs.push(el.src);
        if (el.src.includes('/xterm-fit.js')) {
          ctx.FitAddon = {FitAddon: class { fit() {} }};
        }
        el.onload?.();
      }
    },
  };
  const makeEl = (tag = 'div') => ({
    tagName: tag.toUpperCase(), id: '', innerHTML: '', textContent: '', hidden: false, disabled: false, open: false,
    dataset: {}, options: [],
    addEventListener() {}, replaceChildren() {}, remove() {},
    showModal() { this.open = true; }, close() { this.open = false; },
  });
  const elements = new Map();
  const getEl = id => { if (!elements.has(id)) elements.set(id, makeEl()); return elements.get(id); };
  const ctx = vm.createContext({
    Promise, Map, Set, Date, setTimeout: () => 0, clearTimeout() {},
    ResizeObserver: class { observe() {} disconnect() {} },
    Terminal: class {
      constructor() { this.cols = 80; this.rows = 24; this.options = {}; this.parser = {registerCsiHandler() {}}; }
      loadAddon() {} open() {} onData() {} dispose() {}
    },
    // Intentionally omit FitAddon completely (undeclared identifier!)
    document: {
      head,
      body: {append() {}},
      currentScript: null,
      createElement: tag => makeEl(tag),
      querySelector: () => null,
      addEventListener() {},
    },
    $: getEl,
    run: {id: 'r-term', executions: [{id: 'ex-1', node: 'n1', attempt: 1, implementation: {}}], loop_definition: {nodes: {n1: {label: 'Node 1'}}}},
    attemptNode: () => ({label: 'Node 1'}),
    api: async () => ({session: null, sessions: []}),
  });
  vm.runInContext(termCode, ctx);
  await assert.doesNotReject(() => ctx.openTerminal('ex-1'));
  assert.ok(loadedSrcs.some(s => s.includes('/xterm-fit.js')), 'Must lazily load xterm-fit.js when FitAddon is undeclared');
});

test('F17: compareCatalogVersions ranks final releases above prereleases (1.0.0 > 1.0.0-rc.1 > 1.0.0-beta.2) and orders prereleases cleanly', () => {
  const libCode = fs.readFileSync('loop_anything/web/library.js', 'utf8');
  const ctx = vm.createContext({Map, Set, esc});
  vm.runInContext(libCode.slice(0, libCode.indexOf('function aliasBadgesHTML')), ctx);
  const mk = (ver, archived = false) => ({loop_definition: {version: ver}, archived_at: archived ? 1 : null, aliases: []});
  const input = [
    mk('1.0.0-alpha'),
    mk('1.0.0-rc.2'),
    mk('1.9.9'),
    mk('1.0.0-beta.2'),
    mk('1.0.0'),
    mk('2.0.0-rc.1'),
    mk('1.0.0-rc.10'),
    mk('1.0.0-rc.1'),
    mk('1.0.0-alpha.1'),
    mk('3.0.0', true),
  ];
  const sorted = input.sort(ctx.compareCatalogVersions).map(x => (x.archived_at ? 'arch:' : '') + x.loop_definition.version);
  assert.deepEqual(sorted, [
    '2.0.0-rc.1',
    '1.9.9',
    '1.0.0',
    '1.0.0-rc.10',
    '1.0.0-rc.2',
    '1.0.0-rc.1',
    '1.0.0-beta.2',
    '1.0.0-alpha.1',
    '1.0.0-alpha',
    'arch:3.0.0',
  ]);
});
