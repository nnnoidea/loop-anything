'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function createAppHelpersContext(extra = {}) {
  const listeners = {doc: new Map(), win: new Map()};
  const addListener = (bucket, type, fn) => {
    if (!bucket.has(type)) bucket.set(type, []);
    bucket.get(type).push(fn);
  };
  const fields = new Map();
  const makeEl = (id, init = {}) => {
    const classes = new Set();
    const attrs = new Map();
    return {
      id,
      innerHTML: '',
      textContent: '',
      style: {},
      dataset: {},
      disabled: false,
      hidden: false,
      children: [],
      classList: {
        add: c => classes.add(c),
        remove: c => classes.delete(c),
        toggle: (c, v) => (v === undefined ? (classes.has(c) ? (classes.delete(c), false) : (classes.add(c), true)) : (v ? (classes.add(c), true) : (classes.delete(c), false))),
        contains: c => classes.has(c),
      },
      setAttribute: (k, v) => attrs.set(k, String(v)),
      getAttribute: k => (attrs.has(k) ? attrs.get(k) : null),
      removeAttribute: k => attrs.delete(k),
      querySelector: () => null,
      querySelectorAll: () => [],
      contains: () => false,
      ...init,
    };
  };
  const field = id => {
    if (!fields.has(id)) fields.set(id, makeEl(id));
    return fields.get(id);
  };
  const timers = [];
  let timerId = 0;
  const ctx = vm.createContext({
    Symbol,
    Set,
    Map,
    Promise,
    URLSearchParams,
    document: {
      activeElement: null,
      getSelection: () => null,
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener: (t, fn) => addListener(listeners.doc, t, fn),
      createElement: () => ({style: {}, focus() {}, select() {}, remove() {}}),
      body: {appendChild() {}},
      execCommand: () => false,
    },
    window: {
      innerHeight: 720,
      matchMedia: () => ({matches: false}),
      addEventListener: (t, fn) => addListener(listeners.win, t, fn),
    },
    navigator: {},
    setTimeout: (fn, ms) => {
      const id = ++timerId;
      timers.push({id, fn, ms, cleared: false});
      return id;
    },
    clearTimeout: id => {
      const hit = timers.find(t => t.id === id);
      if (hit) hit.cleared = true;
    },
    $: field,
    ...extra,
  });

  const src = fs.readFileSync('loop_anything/web/app.js', 'utf8');
  const helpersSlice = src.slice(src.indexOf('function hasTextSelection('), src.indexOf('function nodePurposeHTML('));
  const toastSlice = src.slice(src.indexOf('function dismissToast('), src.indexOf('async function safely('));
  const dialogSlice = src.slice(src.indexOf('const NON_BACKDROP_DISMISS_DIALOGS='), src.indexOf('let catalogLoadedWithEvals='));
  vm.runInContext(helpersSlice + '\n' + toastSlice + '\n' + dialogSlice, ctx);
  return {ctx, field, makeEl, timers, listeners};
}

function createNavigationContext(extra = {}) {
  const winListeners = new Map();
  const scrollCalls = [];
  const historyStack = [{hash: '#work/overview', state: null}];
  let historyIndex = 0;
  let scrollY = 0;
  const historyObj = {
    scrollRestoration: 'auto',
    get state() { return historyStack[historyIndex]?.state ?? null; },
    pushState(state, _, url) {
      historyStack.splice(historyIndex + 1);
      historyStack.push({hash: url, state});
      historyIndex = historyStack.length - 1;
      ctx.location.hash = url;
    },
    replaceState(state, _, url) {
      historyStack[historyIndex] = {hash: url, state};
      ctx.location.hash = url;
    },
  };
  const fields = new Map();
  const field = id => {
    if (!fields.has(id)) {
      fields.set(id, {
        id, innerHTML: '', textContent: '', hidden: false, open: false,
        classList: {add() {}, remove() {}, toggle() {}},
        scrollIntoView(opts) { this._scrolled = opts; },
        querySelectorAll: () => [],
      });
    }
    return fields.get(id);
  };
  const ctx = vm.createContext({
    structuredClone,
    AbortController,
    URLSearchParams,
    location: {hash: '#work/overview'},
    history: historyObj,
    document: {
      addEventListener() {},
      querySelector: () => ({open: false}),
      querySelectorAll: () => [],
    },
    window: {
      get scrollY() { return scrollY; },
      set scrollY(v) { scrollY = v; },
      scrollTo(x, y) {
        const nextY = typeof x === 'object' ? (x.top ?? 0) : y;
        scrollY = nextY;
        scrollCalls.push(nextY);
      },
      addEventListener(type, fn) {
        if (!winListeners.has(type)) winListeners.set(type, []);
        winListeners.get(type).push(fn);
      },
    },
    $: field,
    esc: v => String(v ?? ''),
    randomKey: () => 'abcdef1234567890',
    settingsLabels: {general: '常规与空间', executors: '执行端', notifications: '通知出口'},
    page: 'overview',
    run: null,
    selected: null,
    editor: null,
    editSelection: null,
    runViewRequest: null,
    filterNode: null,
    activeLens: 'cockpit',
    activeTab: 'task-history',
    taskOrder: 'graph',
    taskRound: '',
    taskStatus: '',
    taskSearch: '',
    selectedTask: null,
    cockpitMetric: '',
    cockpitFocusedRound: '',
    inspectSignature: '',
    toast() {},
    dismissToast() {},
    updateMarkup(el, html) { if (el) el.innerHTML = html; },
    showPage() {},
    safely: fn => fn(),
    restoreRounds() {},
    renderRun() {},
    refreshWorkOverview: async () => {},
    showWorkLibrary: async () => {},
    showWorkTimeline: async () => {},
    showComparePage: async () => {},
    refreshAssignments: async () => {},
    showEvalsPage: async () => {},
    refreshRunLibrary: async () => {},
    openSharedResources: async () => {},
    loadCatalog: async () => {},
    renderSettings: async () => {},
    fetchRunView: async () => ({id: 'r1', title: 'Run 1', tasks: {}, loop_definition: {nodes: {}}}),
    runWorkspacePath: id => 'runs/' + id,
    ...extra,
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/navigation.js', 'utf8'), ctx);

  function fireWin(type) {
    for (const fn of (winListeners.get(type) || [])) fn();
  }
  function back() {
    assert.ok(historyIndex > 0, 'Cannot go back past index 0');
    historyIndex--;
    ctx.location.hash = historyStack[historyIndex].hash;
    fireWin('popstate');
    fireWin('hashchange');
  }
  return {ctx, field, scrollCalls, historyStack, getScrollY: () => scrollY, setScrollY: v => { scrollY = v; fireWin('scroll'); }, fireWin, back};
}

test('3-mode scroll & history architecture classifies transitions, awaits async renders before Back restore, and guards VM environments', async () => {
  const order = [];
  let releaseOverview;
  const nav = createNavigationContext({
    refreshWorkOverview: async () => {
      order.push('overview-start');
      await new Promise(r => { releaseOverview = r; });
      order.push('overview-done');
    },
    showPage: () => order.push('showPage'),
  });
  const {ctx, scrollCalls, historyStack, setScrollY, back} = nav;

  // Manual scrollRestoration set cleanly
  assert.equal(ctx.history.scrollRestoration, 'manual');

  // Pure classification checks across all 3 modes (and open-source purity: no non-OSS route types)
  assert.equal(ctx.isSameViewContext({type: 'monitors'}, {type: 'monitors'}), false);
  assert.equal(ctx.classifyScrollMode({previous: {type: 'overview'}, next: {type: 'overview', filter: 'attention'}}), 'preserve');
  assert.equal(ctx.classifyScrollMode({previous: {type: 'timelines'}, next: {type: 'timelines', tag: 'ab'}}), 'preserve');
  assert.equal(ctx.classifyScrollMode({previous: {type: 'compare'}, next: {type: 'compare', tag: 'ab'}}), 'preserve');
  assert.equal(ctx.classifyScrollMode({previous: {type: 'evals'}, next: {type: 'evals', loopId: 'l1'}}), 'preserve');
  assert.equal(ctx.classifyScrollMode({previous: {type: 'settings', tab: 'general'}, next: {type: 'settings', tab: 'executors'}}), 'preserve');
  assert.equal(ctx.classifyScrollMode({previous: {type: 'run', id: 'r1'}, next: {type: 'run', id: 'r1', lens: 'topology'}}), 'preserve');
  assert.equal(ctx.classifyScrollMode({previous: {type: 'editor', id: 'e1'}, next: {type: 'editor', id: 'e1', tab: 'review', tag: 't'}}), 'preserve');
  assert.equal(ctx.classifyScrollMode({previous: {type: 'run', id: 'r1'}, next: {type: 'run', id: 'r2'}}), 'top');
  assert.equal(ctx.classifyScrollMode({previous: {type: 'overview'}, next: {type: 'timelines'}}), 'top');
  assert.equal(ctx.classifyScrollMode({previous: {type: 'resources'}, next: {type: 'resources', id: 'res-1'}}), 'top');
  assert.equal(ctx.classifyScrollMode({previous: {type: 'run', id: 'r1'}, next: {type: 'overview'}, fromPopstate: true}), 'restore');
  assert.equal(ctx.classifyScrollMode({previous: {type: 'run', id: 'r1'}, next: {type: 'overview'}, restoreScroll: true}), 'restore');
  assert.equal(ctx.classifyScrollMode({previous: {type: 'overview'}, next: {type: 'timeline', id: 't1', focus: 'diagnosis'}}), 'focus');
  assert.equal(ctx.classifyScrollMode({previous: {type: 'run', id: 'r1'}, next: {type: 'timeline', id: 't1', focus: 'diagnosis'}, fromPopstate: true}), 'restore');

  // Initial boot stamps navKey in history.state without resetting scroll
  const bootPromise = ctx.navigateTo({type: 'overview'}, {replace: true, initial: true});
  releaseOverview();
  await bootPromise;
  assert.equal(typeof historyStack[0].state.navKey, 'string');
  assert.equal(scrollCalls.length, 0);

  // Scroll down on overview, then click identical hash -> preserves scrollY and does NOT push duplicate history
  setScrollY(640);
  const samePromise = ctx.navigateTo({type: 'overview'});
  releaseOverview();
  await samePromise;
  assert.equal(historyStack.length, 1);
  assert.equal(scrollCalls.length, 0);
  assert.equal(nav.getScrollY(), 640);

  // Navigate forward to Run -> Mode (c) scrolls to 0 and pushes a distinct navKey
  await ctx.navigateTo({type: 'run', id: 'r1'});
  assert.equal(historyStack.length, 2);
  assert.notEqual(historyStack[1].state.navKey, historyStack[0].state.navKey);
  assert.equal(nav.getScrollY(), 0);
  assert.deepEqual(scrollCalls, [0]);

  // Browser Back (popstate + immediate hashchange): awaits refreshWorkOverview BEFORE restoring scrollY=640!
  order.length = 0;
  scrollCalls.length = 0;
  back();
  // Still awaiting refreshWorkOverview -> scroll must NOT have restored prematurely yet
  assert.deepEqual(order, ['overview-start']);
  assert.deepEqual(scrollCalls, []);
  releaseOverview();
  await new Promise(r => setImmediate(r));
  assert.deepEqual(order, ['overview-start', 'overview-done', 'showPage']);
  assert.equal(nav.getScrollY(), 640);

  // Navigate forward again to Run, then click UI Back link (restoreScroll: true) -> restores 640
  await ctx.navigateTo({type: 'run', id: 'r1'});
  assert.equal(nav.getScrollY(), 0);
  const uiBackPromise = ctx.navigateTo({type: 'overview'}, {restoreScroll: true});
  releaseOverview();
  await uiBackPromise;
  assert.equal(nav.getScrollY(), 640);

  // Preserve mode reapplies captured Y if an interim height dip dropped scrollY during render
  setScrollY(520);
  const dipPromise = ctx.navigateTo({type: 'overview', filter: 'attention'});
  // Simulate transient layout collapse clamping scrollY to 0 before render completes
  ctx.window.scrollY = 0;
  releaseOverview();
  await dipPromise;
  assert.equal(nav.getScrollY(), 520);
});

test('popstate supersedes pending click, rapid double-Back preserves middle entry Y, and Back to run/task skips revealRunTask', async () => {
  const revealed = [];
  const runResolvers = [];
  const nav = createNavigationContext({
    fetchRunView: () => new Promise(resolve => {
      runResolvers.push(resolve);
    }),
    revealRunTask: id => revealed.push(id),
    refreshWorkOverview: async () => {},
  });
  const {ctx, setScrollY, back, historyStack} = nav;

  // Boot at overview (A) and scroll to 700
  await ctx.navigateTo({type: 'overview'}, {replace: true, initial: true});
  setScrollY(700);

  // Forward to Run 1 / task t1 (B), scroll to 350
  const pRun1 = ctx.navigateTo({type: 'run', id: 'r1', task: 't1'});
  runResolvers.shift()({id: 'r1', title: 'R1', tasks: {t1: {id: 't1'}}, loop_definition: {nodes: {}}});
  await pRun1;
  assert.deepEqual(revealed, ['t1']);
  setScrollY(350);

  // Forward to Run 2 (C)
  const pRun2 = ctx.navigateTo({type: 'run', id: 'r2'});
  runResolvers.shift()({id: 'r2', title: 'R2', tasks: {}, loop_definition: {nodes: {}}});
  await pRun2;
  assert.equal(nav.getScrollY(), 0);

  // Start an in-flight forward click to Run 3, then hit Back (popstate) to Run 1 BEFORE Run 3 resolves
  const pRun3 = ctx.navigateTo({type: 'run', id: 'r3'});
  assert.equal(runResolvers.length, 1);
  // Rapid double-Back: C -> B (still pending), immediately B -> A!
  back(); // pops to B (#run/r1/task/t1), starts fetching r1
  assert.equal(runResolvers.length, 2);
  back(); // pops to A (#work/overview) while B is still applying!
  await new Promise(r => setImmediate(r));
  assert.equal(nav.getScrollY(), 700, 'Double-Back should restore overview Y=700');
  // Middle entry B's saved scroll (350) MUST NOT have been corrupted by C's scroll (0)!
  const keyB = historyStack[1].state.navKey;
  assert.equal(vm.runInContext(`historyScroll.get(${JSON.stringify(keyB)})`, ctx), 350);

  // Now simulate popstate directly to B (#run/r1/task/t1): restores 350 and MUST NOT call revealRunTask!
  revealed.length = 0;
  const pBackB = ctx.navigateTo({type: 'run', id: 'r1', task: 't1'}, {external: true, fromPopstate: true, navKey: keyB});
  runResolvers.pop()({id: 'r1', title: 'R1', tasks: {t1: {id: 't1'}}, loop_definition: {nodes: {}}});
  await pBackB;
  assert.equal(nav.getScrollY(), 350);
  assert.deepEqual(revealed, [], 'Back restoration on #run/<id>/task/<t> must not call revealRunTask');
  // Resolve stale pRun3 so no dangling promise remains
  runResolvers.shift()?.({id: 'r3', title: 'R3', tasks: {}, loop_definition: {nodes: {}}});
  await pRun3;
});

test('Top-Layer popover toast re-promotes on show, falls back cleanly when unsupported, and scrollBehavior respects reduced motion', () => {
  const ops = [];
  const {ctx, field} = createAppHelpersContext({
    window: {
      innerHeight: 720,
      matchMedia: q => ({matches: q.includes('prefers-reduced-motion')}),
      addEventListener() {},
    },
  });

  // prefers-reduced-motion: reduce -> 'auto'
  assert.equal(ctx.scrollBehavior(), 'auto');

  // Popover-capable element: hidePopover -> showPopover cycle on every toast()
  const toastEl = field('toast');
  toastEl.showPopover = () => ops.push('showPopover');
  toastEl.hidePopover = () => ops.push('hidePopover');
  const n1 = ctx.toast('Saved', 0);
  assert.equal(toastEl.textContent, 'Saved');
  assert.deepEqual(ops, ['hidePopover', 'showPopover']);
  assert.equal(toastEl.style.display, '');
  ctx.dismissToast(n1);
  assert.deepEqual(ops, ['hidePopover', 'showPopover', 'hidePopover']);
  assert.equal(toastEl.style.display, 'none');

  // Fallback when showPopover throws or is absent
  toastEl.showPopover = () => { throw new Error('unsupported'); };
  const n2 = ctx.toast('Fallback', 0);
  assert.equal(toastEl.style.display, 'block');
  ctx.dismissToast(n2);
  assert.equal(toastEl.style.display, 'none');
});

test('withButtonBusy prevents double-submit and copyWithFeedback flashes button text cleanly', async () => {
  const toasts = [];
  let copied = '';
  const {ctx, makeEl, timers} = createAppHelpersContext({
    navigator: {clipboard: {writeText: async text => { copied = text; }}},
  });
  ctx.toast = msg => toasts.push(msg);

  // withButtonBusy drops concurrent re-entry and restores state in finally
  const btn = makeEl('action-btn');
  let calls = 0;
  let finish;
  const p1 = ctx.withButtonBusy(btn, async () => {
    calls++;
    await new Promise(r => { finish = r; });
  });
  assert.equal(btn.disabled, true);
  assert.equal(btn.getAttribute('aria-busy'), 'true');
  const p2 = ctx.withButtonBusy(btn, async () => { calls++; });
  await p2;
  assert.equal(calls, 1);
  finish();
  await p1;
  assert.equal(btn.disabled, false);
  assert.equal(btn.getAttribute('aria-busy'), null);

  // syncDisabled keeps button disabled when state transitioned to terminal
  await ctx.withButtonBusy(btn, async () => {}, {syncDisabled: () => true});
  assert.equal(btn.disabled, true);

  // copyWithFeedback flashes ✓ 已复制 for 1.6s, respects label rebind (resetCopyButton), and limits window.prompt to short single-line text
  const copyBtn = makeEl('copy-btn', {textContent: '复制链接'});
  const ok = await ctx.copyWithFeedback(copyBtn, 'https://example.test/#cmp', '已复制链接');
  assert.equal(ok, true);
  assert.equal(copied, 'https://example.test/#cmp');
  assert.equal(copyBtn.textContent, '✓ 已复制');
  assert.equal(copyBtn.classList.contains('is-copied'), true);
  assert.deepEqual(toasts, ['已复制链接']);
  const resetTimer = timers.find(t => !t.cleared && t.ms === 1600);
  assert.ok(resetTimer, 'Expected 1600ms reset timer');
  resetTimer.fn();
  assert.equal(copyBtn.textContent, '复制链接');
  assert.equal(copyBtn.classList.contains('is-copied'), false);

  // Label rebind within 1.6s must not be clobbered by prior timer
  const handoffBtn = makeEl('handoff-copy-btn', {textContent: '复制迁移指令'});
  await ctx.copyWithFeedback(handoffBtn, 'short', 'ok');
  assert.equal(handoffBtn.textContent, '✓ 已复制');
  ctx.resetCopyButton(handoffBtn);
  handoffBtn.textContent = '复制复盘指令';
  for (const t of timers) if (!t.cleared) t.fn();
  assert.equal(handoffBtn.textContent, '复制复盘指令');

  // Multiline failure must NOT invoke window.prompt; short single-line may
  const prompts = [];
  ctx.navigator = {};
  ctx.window.prompt = (_, v) => prompts.push(v);
  await ctx.copyWithFeedback(null, 'line1\nline2', 'ok', '手动复制提示');
  assert.equal(prompts.length, 0);
  assert.equal(toasts.at(-1), '手动复制提示');
  await ctx.copyWithFeedback(null, 'res-id-123', 'ok', '手动复制提示');
  assert.deepEqual(prompts, ['res-id-123']);

  // beginLoading / endLoading per-element tokens isolate overlapping loads cleanly
  const panel = makeEl('panel');
  const tok1 = ctx.beginLoading(panel);
  assert.equal(panel.classList.contains('is-loading'), true);
  assert.equal(panel.getAttribute('aria-busy'), 'true');
  const tok2 = ctx.beginLoading(panel);
  ctx.endLoading(panel, tok1);
  assert.equal(panel.classList.contains('is-loading'), true, 'Stale token must not clear newer load');
  ctx.endLoading(panel, tok2);
  assert.equal(panel.classList.contains('is-loading'), false);
  assert.equal(panel.getAttribute('aria-busy'), null);
});

test('patchPreservingState protects text selection and focused form controls while preserving details, scrollLeft, and focus', () => {
  let hasSelection = false;
  const focusedSelect = {tagName: 'SELECT', id: 'run-view-notify'};
  const {ctx} = createAppHelpersContext({
    document: {
      activeElement: null,
      getSelection: () => (hasSelection ? {rangeCount: 1, isCollapsed: false, getRangeAt: () => ({intersectsNode: () => true})} : null),
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener() {},
    },
  });

  // 1. updateMarkup skips when element holds a focused <select> or active text selection
  const settingsBox = {
    innerHTML: '<select id="run-view-notify"></select>',
    lastMarkup: '<select id="run-view-notify"></select>',
    contains: el => el === focusedSelect,
  };
  ctx.document.activeElement = focusedSelect;
  assert.equal(ctx.updateMarkup(settingsBox, '<select id="run-view-notify"><option>new</option></select>', true), false);
  ctx.document.activeElement = null;
  hasSelection = true;
  assert.equal(ctx.updateMarkup(settingsBox, '<select id="run-view-notify"><option>new</option></select>', true), false);
  hasSelection = false;
  assert.equal(ctx.updateMarkup(settingsBox, '<select id="run-view-notify"><option>new</option></select>', true), true);

  // 2. patchPreservingState preserves open/closed <details>, scrollLeft, and button focus with preventScroll:true
  let focusOpts = null;
  let phase = 0;
  const oldDet1 = {tagName: 'DETAILS', dataset: {preserveKey: 'card-a:artifacts'}, open: true};
  const oldDet2 = {tagName: 'DETAILS', dataset: {preserveKey: 'card-b:highlights'}, open: false};
  const newDet1 = {tagName: 'DETAILS', dataset: {preserveKey: 'card-a:artifacts'}, open: false};
  const newDet2 = {tagName: 'DETAILS', dataset: {preserveKey: 'card-b:highlights'}, open: true};
  const oldScroll = {scrollLeft: 240, scrollTop: 0};
  const newScroll = {scrollLeft: 0, scrollTop: 0};
  const oldBtn = {tagName: 'BUTTON', dataset: {compareSort: 'f1'}};
  const newBtn = {tagName: 'BUTTON', dataset: {compareSort: 'f1'}, focus: opts => { focusOpts = opts; }};

  const container = {
    innerHTML: 'old',
    lastMarkup: 'old',
    contains: el => el === oldBtn,
    querySelectorAll(sel) {
      if (sel === 'details') return phase === 0 ? [oldDet1, oldDet2] : [newDet1, newDet2];
      if (sel === '.compare-table-wrap') return phase === 0 ? [oldScroll] : [newScroll];
      return [];
    },
    querySelector(sel) {
      return sel === '[data-compare-sort="f1"]' ? newBtn : null;
    },
  };
  Object.defineProperty(container, 'innerHTML', {
    get() { return this._html || 'old'; },
    set(v) { this._html = v; phase = 1; },
  });
  ctx.document.activeElement = oldBtn;
  assert.equal(ctx.patchPreservingState(container, 'new', {preserveSelection: true, scrollSelector: '.compare-table-wrap'}), true);
  assert.equal(newDet1.open, true);
  assert.equal(newDet2.open, false);
  assert.equal(newScroll.scrollLeft, 240);
  assert.deepEqual({...focusOpts}, {preventScroll: true});
});

test('isDialogBackdropHit allows ordinary backdrop clicks and blocks inside clicks or excluded interactive dialogs', () => {
  const {ctx} = createAppHelpersContext();
  const rect = {left: 100, right: 500, top: 80, bottom: 400, width: 400, height: 320};
  const ordinary = {tagName: 'DIALOG', id: 'detail-dialog', open: true, getBoundingClientRect: () => rect};
  const terminal = {tagName: 'DIALOG', id: 'terminal-dialog', open: true, getBoundingClientRect: () => rect};
  const graph = {tagName: 'DIALOG', id: 'run-graph-dialog', open: true, getBoundingClientRect: () => rect};

  assert.equal(ctx.isDialogBackdropHit(ordinary, {target: ordinary, clientX: 20, clientY: 20}), true);
  assert.equal(ctx.isDialogBackdropHit(ordinary, {target: ordinary, clientX: 250, clientY: 200}), false);
  assert.equal(ctx.isDialogBackdropHit(ordinary, {target: {}, clientX: 20, clientY: 20}), false);
  assert.equal(ctx.isDialogBackdropHit(terminal, {target: terminal, clientX: 20, clientY: 20}), false);
  assert.equal(ctx.isDialogBackdropHit(graph, {target: graph, clientX: 20, clientY: 20}), false);
});

test('stale-while-revalidate preserves existing eval results and open timeline groups without 1-line blanks', async () => {
  // 1. evals.js: evalResultsHTML keeps prior content dimmed (.is-loading) while switching runs
  const evalCtx = vm.createContext({
    document: {addEventListener() {}},
    $: () => ({innerHTML: '', textContent: ''}),
    page: 'evals',
    activeRoute: {type: 'evals'},
    esc: v => String(v ?? ''),
    runDate: v => String(v),
    routeHash: () => '#evals',
    toast() {},
    safely: fn => fn(),
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/evals.js', 'utf8'), evalCtx);
  const existing = {
    eval_run_id: 'er-1', loop_id: 'l1', created_at: '10:00',
    target: {kind: 'installed', name: 'Demo', version: '1'},
    results: [{case_id: 'c1', case_name: 'Case A', node_id: 'n1', passed: true, baseline: {}, candidate: {status: 'completed', outputs: {}, state_updates: [], planned_tasks: []}}],
  };
  const loadingSwr = evalCtx.evalResultsHTML(existing, true);
  assert.match(loadingSwr, /eval-results-section is-loading" aria-busy="true"/);
  assert.match(loadingSwr, /Case A/);
  assert.doesNotMatch(loadingSwr, /正在读取该次评测对比详情/);
  assert.match(evalCtx.evalResultsHTML(null, true), /正在读取该次评测对比详情/);

  // 2. work.js: showWorkLibrary(false) dims existing content with .is-loading, and showWorkLibrary(true) preserves open group bodies
  const loadingStates = [];
  let resolveFetch;
  const openBody = {innerHTML: '<div class="progress-list">Existing Group Items</div>', lastMarkup: 'sig-g1'};
  const newOpenBody = {innerHTML: '', lastMarkup: ''};
  const oldGroup = {dataset: {timelineGroup: '"loop-a"', loaded: 'true'}, querySelector: sel => (sel === '.timeline-group-body' ? openBody : null)};
  const newGroup = {isConnected: true, dataset: {timelineGroup: '"loop-a"'}, querySelector: sel => (sel === '.timeline-group-body' ? newOpenBody : null)};
  let listSwapped = false;
  const listEl = {
    _html: '<div class="progress-list"><article>Existing Row</article></div>',
    get innerHTML() { return this._html; },
    set innerHTML(v) { this._html = v; listSwapped = true; },
    children: [{}],
    querySelector: () => null,
    querySelectorAll: sel => (sel === '[data-timeline-group][open]' ? (listSwapped ? [newGroup] : [oldGroup]) : []),
  };
  const workCtx = vm.createContext({
    Date, Intl, URL, URLSearchParams,
    document: {addEventListener() {}, querySelector: () => null, querySelectorAll: () => []},
    window: {addEventListener() {}},
    $: id => (id === 'timelines-list' ? listEl : {value: '', innerHTML: '', hidden: false, dataset: {}, querySelectorAll: () => []}),
    page: 'timelines',
    activeRoute: {type: 'timelines'},
    esc: v => String(v ?? ''),
    runDate: v => String(v),
    routeHash: () => '#work/timelines',
    badge: s => s,
    hasRenderedContent: el => Boolean(el.innerHTML.trim()),
    beginLoading: el => { el._tok = (el._tok || 0) + 1; loadingStates.push(true); return el._tok; },
    endLoading: (el, tok) => { if (el._tok === tok) loadingStates.push(false); },
    setLoadingState: (_, active) => loadingStates.push(active),
    platformCall: (_, args) => {
      if (args.loop_id === 'loop-a') {
        return new Promise(r => { resolveFetch = r; });
      }
      return Promise.resolve({groups: [{loop_id: 'loop-a', name: 'Loop A', count: 1}], timelines: [], tags: []});
    },
    toast() {},
    safely: fn => fn(),
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/work.js', 'utf8'), workCtx);
  const bgRefresh = workCtx.showWorkLibrary(false);
  await new Promise(r => setImmediate(r));
  // Open group body was copied across innerHTML replacement without flashing '正在读取…'!
  assert.match(newOpenBody.innerHTML, /Existing Group Items/);
  assert.doesNotMatch(newOpenBody.innerHTML, /正在读取/);
  resolveFetch({total: 1, timelines: [{id: 't9', title: 'Updated Item', created_at: 1}], next_offset: null});
  await bgRefresh;
  assert.match(newOpenBody.innerHTML, /Updated Item/);
  assert.deepEqual(loadingStates, [true, false]);
});

test('strict same-entity SWR, serial isolation, trailing forced refresh, signature certification, and reply-notice submit target', async () => {
  // 1. work.js: separate workLibrarySerial vs workTimelineSerial, strict ID change reset, lens reset, and trailing forced refresh queue
  const fields = new Map();
  const field = id => {
    if (!fields.has(id)) {
      fields.set(id, {id, innerHTML: '', textContent: '', value: '', hidden: false, dataset: {}, querySelector: () => null, querySelectorAll: () => [], insertAdjacentHTML(_, v) { this.innerHTML += v; }});
    }
    return fields.get(id);
  };
  let overviewCalls = 0;
  let releaseOverview1;
  const workCtx = vm.createContext({
    Date, Intl, URL, URLSearchParams,
    document: {addEventListener() {}, querySelector: () => null, querySelectorAll: () => []},
    window: {addEventListener() {}},
    $: field,
    page: 'overview',
    activeRoute: {type: 'overview'},
    esc: v => String(v ?? ''),
    runDate: v => String(v),
    routeHash: r => '#' + r.type + (r.id ? '/' + r.id : ''),
    navLink: (_, l) => l,
    badge: s => s,
    runViewTimeout: 5000,
    hasRenderedContent: el => Boolean(el.innerHTML.trim()),
    beginLoading: () => 1,
    endLoading: () => {},
    api: async url => {
      if (url === 'workbench') {
        overviewCalls++;
        if (overviewCalls === 1) {
          await new Promise(r => { releaseOverview1 = r; });
          return {topics_triage: [{id: 'stale', title: 'Stale Poll', overall_status: 'running', urgency_bucket: 'active'}], active: [], attention: [], recent: []};
        }
        return {topics_triage: [{id: 'fresh', title: 'Fresh Post-Mutation', overall_status: 'running', urgency_bucket: 'active'}], active: [], attention: [], recent: []};
      }
      if (url === 'topics/tl-B') return {source_kind: 'external_push', timeline_id: 'tl-B', title: 'Topic B', status: 'running', timeline: {id: 'tl-B', title: 'Topic B', tags: []}, runs: [], entries: []};
      if (url === 'topics/tl-A') return {source_kind: 'external_push', timeline_id: 'tl-A', title: 'Topic A', status: 'running', timeline: {id: 'tl-A', title: 'Topic A', tags: ['v2']}, runs: [], entries: []};
      return null;
    },
    platformCall: async () => ({groups: [], timelines: [], tags: []}),
    toast() {},
    safely: fn => fn(),
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/work.js', 'utf8'), workCtx);

  // Trailing forced refresh queue: force=true while background poll is in flight queues a fresh fetch!
  const pBg = workCtx.refreshWorkOverview(false);
  const pForced = workCtx.refreshWorkOverview(true);
  releaseOverview1();
  await Promise.all([pBg, pForced]);
  assert.equal(overviewCalls, 2);
  assert.match(field('work-overview-content').innerHTML, /Fresh Post-Mutation/);

  // Strict cross-entity reset on Timeline A -> Timeline B (toolbar & content wiped before B resolves)
  workCtx.page = 'timeline';
  workCtx.activeRoute = {type: 'timeline', id: 'tl-A', lens: 'journal'};
  await workCtx.showWorkTimeline('tl-A');
  assert.equal(field('timeline-content').dataset.timelineId, 'tl-A');
  assert.equal(vm.runInContext('timelineActiveLens', workCtx), 'journal');
  // Navigating to lens-less same timeline resets lens back to cockpit & refreshes tags
  workCtx.activeRoute = {type: 'timeline', id: 'tl-A'};
  await workCtx.showWorkTimeline('tl-A');
  assert.equal(vm.runInContext('timelineActiveLens', workCtx), 'cockpit');
  assert.match(field('timeline-tags').innerHTML, /#v2/);

  // Navigating to tl-B clears tl-A's toolbar and dataset.timelineId immediately before fetch completes
  let releaseB;
  workCtx.api = url => {
    if (url === 'topics/tl-B') return new Promise(r => { releaseB = r; });
    return Promise.resolve(null);
  };
  workCtx.activeRoute = {type: 'timeline', id: 'tl-B'};
  const pB = workCtx.showWorkTimeline('tl-B');
  assert.equal(field('timeline-content').dataset.timelineId, '');
  assert.equal(field('timeline-toolbar').innerHTML, '');
  assert.match(field('timeline-content').innerHTML, /正在读取课题进度/);
  // Concurrent library load uses separate workLibrarySerial and MUST NOT cancel tl-B!
  workCtx.page = 'timeline';
  await workCtx.showWorkLibrary(false);
  releaseB({source_kind: 'external_push', timeline_id: 'tl-B', title: 'Topic B', status: 'running', timeline: {id: 'tl-B', title: 'Topic B', tags: []}, runs: [], entries: []});
  await pB;
  assert.equal(field('timeline-title').textContent, 'Topic B');
  assert.equal(field('timeline-content').dataset.timelineId, 'tl-B');

  // 2. evals.js: selectEvalRun error rolls back activeRunId so stale results never sit under failed row
  const evalCtx = vm.createContext({
    document: {addEventListener() {}},
    $: () => ({innerHTML: '', textContent: ''}),
    page: 'evals',
    activeRoute: {type: 'evals'},
    esc: v => String(v ?? ''),
    runDate: v => String(v),
    routeHash: () => '#evals',
    platformCall: async () => { throw new Error('boom'); },
    toast() {},
    safely: fn => fn(),
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/evals.js', 'utf8'), evalCtx);
  vm.runInContext('evalState.activeRunId = "run-ok"; evalState.activeResult = {eval_run_id: "run-ok", results: []};', evalCtx);
  await evalCtx.selectEvalRun('run-bad');
  assert.equal(vm.runInContext('evalState.activeRunId', evalCtx), 'run-ok');

  // 3. assignments.js & compare.js: signature NOT committed when patchPreservingState skips, and error clears lastMarkup
  let blockedPatch = true;
  const evoEl = {innerHTML: 'old', lastMarkup: 'old'};
  const revEl = {innerHTML: 'old', lastMarkup: 'old'};
  const assignCtx = vm.createContext({
    Date,
    document: {addEventListener() {}},
    $: id => (id === 'loop-evolution-content' ? evoEl : id === 'review-items' ? revEl : null),
    page: 'rsi',
    activeRoute: {type: 'rsi'},
    esc: v => String(v ?? ''),
    runDate: v => String(v),
    navLink: (_, l) => l,
    pretty: v => JSON.stringify(v),
    api: async url => (url === 'assignments/review' ? {items: []} : {versions: [], route_graduation: {candidates: []}}),
    patchPreservingState: (el, html, {preserveSelection}) => {
      if (preserveSelection && blockedPatch) return false;
      el.innerHTML = html;
      el.lastMarkup = html;
      return true;
    },
    safely: fn => fn(),
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/assignments.js', 'utf8'), assignCtx);
  await assignCtx.refreshAssignments(false);
  assert.equal(vm.runInContext('assignmentSignature', assignCtx), '', 'Blocked poll must not commit assignmentSignature');
  blockedPatch = false;
  vm.runInContext('assignmentLastRead = 0', assignCtx);
  await assignCtx.refreshAssignments(false);
  assert.ok(vm.runInContext('assignmentSignature', assignCtx).length > 0);

  // 4. notifications.js: #reply-notice-form uses explicit type="submit" & e.submitter (not ＋ 字段 button)
  const notifSrc = fs.readFileSync('loop_anything/web/notifications.js', 'utf8');
  assert.match(notifSrc, /<button type="submit" class="primary">提交回复<\/button>/);
  assert.match(notifSrc, /e\.submitter\|\|e\.target\.querySelector\('button\[type="submit"\]'\)/);
});

test('switching to Topology lens keeps vertical scroll on narrow screens (<960px) and in list view without jumping to #task-detail', () => {
  const scrolled = [];
  let focusedClose = false;
  const detailEl = {
    scrollIntoView: opts => scrolled.push('detail:' + (opts?.block || '')),
    querySelector: sel => (sel === '[data-close-task]' ? {focus: () => { focusedClose = true; }} : null),
  };
  const cardEl = {
    closest: () => null, // time/list view (outside .dependency-scroll)
    scrollIntoView: opts => scrolled.push('card:' + (opts?.block || '')),
  };
  const rafs = [];
  const wsCtx = vm.createContext({
    CSS: {escape: s => String(s)},
    window: {
      scrollY: 0,
      matchMedia: q => ({matches: q.includes('max-width:959.98px')}),
      addEventListener() {},
      scrollTo() {},
    },
    document: {
      querySelector: sel => (sel.includes('[data-task-row="t1"]') ? cardEl : null),
      createElement: () => ({addEventListener() {}, querySelector() { return null; }, style: {}, dataset: {}}),
      body: {append() {}},
      addEventListener() {},
    },
    $: id => (id === 'task-detail' ? detailEl : id === 'run-graph-dialog' ? {open: false, addEventListener() {}} : {addEventListener() {}, style: {}, dataset: {}}),
    run: {id: 'r1', tasks: {t1: {id: 't1', status: 'executing', spec: {node: 'train'}}}},
    selectedTask: 't1',
    positionGraph() {},
    sizeTaskGraph() {},
    requestAnimationFrame: fn => rafs.push(fn),
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/workspace.js', 'utf8'), wsCtx);
  vm.runInContext('selectedTask = "t1";', wsCtx);

  // Lens switch calls revealRunTask(id, true, {scrollDetail: false}): MUST NOT scroll card or #task-detail
  wsCtx.revealRunTask('t1', true, {scrollDetail: false});
  assert.deepEqual(scrolled, [], 'Lens switch to Topology must not scroll to card or bottom #task-detail');
  assert.equal(focusedClose, false, 'Lens switch must not steal focus to #task-detail close button');

  // Explicit node click on narrow screen (<960px) without scrollDetail:false still reveals #task-detail
  wsCtx.revealRunTask('t1', true, {});
  assert.deepEqual(scrolled, ['detail:start']);
  assert.equal(focusedClose, true);

  // Verify app.js setRunLens passes {scrollDetail:focusTask} and workspace.js avoids 960px overlap
  const appSrc = fs.readFileSync('loop_anything/web/app.js', 'utf8');
  assert.match(appSrc, /revealRunTask\(selectedTask,true,\{scrollDetail:focusTask\}\)/);
});

