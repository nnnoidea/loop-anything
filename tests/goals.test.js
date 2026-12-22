'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const plain = v => JSON.parse(JSON.stringify(v));
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[c]));

function routeHash(route) {
  if (route.type === 'needs') return routeHash({type: 'goals', id: route.id}) + '/needs';
  if (route.type === 'goals') {
    return '#work/goals' + [route.id, route.need].filter(Boolean).map(v => '/' + encodeURIComponent(v)).join('');
  }
  if (route.type === 'timeline') return '#work/timelines/' + encodeURIComponent(route.id);
  if (route.type === 'run') return '#run/' + encodeURIComponent(route.id);
  return '#' + route.type;
}

function createGoalsEnv(extra = {}) {
  const elements = new Map();
  const calls = [];
  const navigated = [];
  const pickerSelect = {options: [], add(opt) { this.options.push(opt); }};
  let lastForm = null;

  function makeEl(id) {
    return {
      id,
      innerHTML: '',
      textContent: '',
      value: '',
      hidden: false,
      open: false,
      disabled: false,
      lastMarkup: undefined,
      dataset: {},
      before() {},
      insertAdjacentHTML(_, v) { this.innerHTML += v; },
      querySelectorAll() { return []; },
      querySelector(sel) {
        if (sel === 'form') {
          lastForm = {
            onsubmit: null,
            querySelector(s) {
              if (s === '[role="alert"]') return {hidden: true, textContent: ''};
              if (s === '[data-timeline-picker]') {
                return {
                  querySelector: inner => (inner === 'select' ? pickerSelect : {hidden: true, disabled: false}),
                };
              }
              return {hidden: true, disabled: false};
            },
          };
          return lastForm;
        }
        return null;
      },
      showModal() { this.open = true; },
      close() { this.open = false; },
      focus() {},
    };
  }

  const $ = id => {
    if (!elements.has(id)) elements.set(id, makeEl(id));
    return elements.get(id);
  };

  const ctx = vm.createContext({
    $,
    URL,
    Option: class MockOption {
      constructor(text, value, defaultSelected, selected) {
        this.textContent = text;
        this.value = value;
        this.selected = Boolean(selected || defaultSelected);
      }
    },
    esc,
    routeHash,
    navLink: (r, label) => `<a href="${esc(routeHash(r))}" data-route-link>${esc(label)}</a>`,
    badge: s => `<span class="badge">${esc(s)}</span>`,
    labels: {running: '运行中', paused: '已暂停', completed: '已完成'},
    runDate: ts => `T${ts}`,
    randomKey: () => `key-${Math.random()}`,
    readerJSON: () => '',
    updateMarkup(el, markup) { el.innerHTML = markup; el.lastMarkup = markup; },
    safely: fn => fn(),
    toast() {},
    navigateTo: async r => { navigated.push(r); },
    platformCall: async (tool, args) => {
      calls.push({tool, args});
      return extra.onPlatformCall ? extra.onPlatformCall(tool, args) : {};
    },
    api: async path => (extra.onApi ? extra.onApi(path) : {}),
    page: extra.page || 'goals',
    activeRoute: extra.activeRoute || {type: 'goals', id: '', need: ''},
    document: {
      activeElement: null,
      addEventListener() {},
      getElementById: $,
      querySelectorAll: () => [],
      createElement: () => makeEl('dyn'),
      body: {append() {}},
    },
    window: {addEventListener() {}},
    ...extra,
  });

  for (const script of (extra.scripts || ['goals.js'])) {
    vm.runInContext(fs.readFileSync(`loop_anything/web/${script}`, 'utf8'), ctx);
  }
  return {ctx, $, calls, navigated, getLastForm: () => lastForm};
}

function sampleGoalReadFixture() {
  return {
    goal: {
      id: 'rel-2026-12', root_id: 'rel-2026-12', parent_goal_id: null,
      title: '2026-12 检索模型月度合版',
      objective: '6 个检索评测集无退化合版，综合 F1 +1.2pt',
      constraints: '单评测集回退 <= 0.2pt；12-28 封板',
      group_route: 'feishu-rel', timeline_ids: [], members: [{name: '陈铭'}], revision: 3,
    },
    ancestors: [],
    tree_goals: [
      {id: 'rel-2026-12', title: '2026-12 检索模型月度合版', parent_goal_id: null},
      {id: 'item-todo', title: '多语种新词召回专项', parent_goal_id: 'rel-2026-12'},
      {id: 'item-merged', title: '多语种词表噪声清洗', parent_goal_id: 'rel-2026-12'},
      {id: 'item-blocked', title: '长尾查询误召回优化 <XSS>', parent_goal_id: 'rel-2026-12'},
      {id: 'item-ready', title: '难负例重加权配方', parent_goal_id: 'rel-2026-12'},
    ],
    goals: [
      {id: 'item-todo', title: '多语种新词召回专项', objective: '补齐新热词评测', constraints: '', members: [{name: '赵敏'}], timeline_ids: [], revision: 1, derived_status: 'todo', timelines: []},
      {
        id: 'item-merged', title: '多语种词表噪声清洗', objective: '提供 v1/v2 清洗特征', constraints: '', members: [{name: '李娜'}], timeline_ids: ['tl-lex'], revision: 2, derived_status: 'merged',
        timelines: [{id: 'tl-lex', title: '多语种词表清洗任务', objective: '清洗乱码', active_run_id: 'run-lex', activity: {run_id: 'run-lex', run_status: 'running', progress: {at: 20, text: 'v2 验证中'}}, outputs: [{id: 'clean_lexicon', revision: 2, ready: true, node: 'clean', port: 'lexicon'}]}],
      },
      {
        id: 'item-blocked', title: '长尾查询误召回优化 <XSS>', objective: '压低长尾误召回', constraints: '误召回率 < 0.3%', members: [{name: '张伟'}], timeline_ids: ['tl-tail'], revision: 1, derived_status: 'blocked',
        timelines: [{id: 'tl-tail', title: '长尾难负例精调', objective: '精调第 4 轮', active_run_id: 'run-tail', activity: {run_id: 'run-tail', run_status: 'paused', progress: {at: 30, text: '等待清洗词表'}}, outputs: [{id: 'tail_ckpt', revision: 3, ready: true, node: 'train', port: 'ckpt'}]}],
      },
      {
        id: 'item-ready', title: '难负例重加权配方', objective: '自动子 Loop 挖数', constraints: '', members: [{name: '自主迭代 Loop'}], timeline_ids: ['tl-neg'], revision: 1, derived_status: 'ready',
        timelines: [{id: 'tl-neg', title: '难负例自动挖掘', objective: '挖掘 22k', active_run_id: null, activity: {run_id: null, run_status: null, progress: {at: 25, text: '已完成准入评测'}}, outputs: [{id: 'hardneg_dataset', revision: 1, ready: true}]}],
      },
    ],
    timelines: [],
    results: [
      {id: 'res-lex-v1', goal_id: 'item-merged', kind: 'result', title: '词表清洗配方 v1 (+1.1pt)', author: '李娜', summary: '多语种切词鲁棒性提升', artifact: '/mnt/nas/retrieval/lex_v1', at: 10},
      {id: 'res-tail-v0', goal_id: 'item-blocked', kind: 'result', title: '粗筛负例 v0 (跷跷板已弃用)', author: '张伟', summary: '冲掉代码检索集 -0.6pt', artifact: '/mnt/nas/retrieval/tail_v0', at: 11},
      {id: 'cand-v1', goal_id: 'rel-2026-12', kind: 'result', title: '合版候选 v1', author: '陈铭', summary: '首轮合版检测到跷跷板回退', source_result_ids: ['res-lex-v1', 'res-tail-v0'], at: 12},
      {id: 'cand-v2', goal_id: 'rel-2026-12', kind: 'result', title: '合版候选 v2', author: '陈铭', summary: '剔除长尾粗筛 v0 后全局恢复 +0.9pt', source_result_ids: ['res-lex-v1'], at: 15},
      {id: 'res-neg-v1', goal_id: 'item-ready', kind: 'result', title: '自动挖掘 22k 样本 (+1.9pt)', author: '自主迭代 Loop', summary: '单项准入通过', artifact: '/mnt/nas/retrieval/hardneg_22k', at: 26},
    ],
    needs: [
      {id: 'need-open-1', goal_id: 'item-blocked', goal_title: '长尾查询误召回优化 <XSS>', requester: '张伟', text: '等新版 clean_lexicon 产出后重跑', status: 'waiting', target: {timeline_id: 'tl-lex', id: 'clean_lexicon', revision: 2}, consumer_timeline_id: 'tl-tail', revision: 1, updated_at: 31},
      {id: 'need-closed-1', goal_id: 'item-merged', goal_title: '多语种词表噪声清洗', requester: '李娜', text: '早期评测集对齐', status: 'resolved', updated_at: 5},
    ],
    notices: [
      {id: 'nt-ok', need_id: 'need-open-1', route: 'feishu-rel', status: 'delivered', error: '', revision: 1},
      {id: 'nt-fail', need_id: 'need-open-1', route: 'feishu-rel', status: 'failed', error: 'timeout', revision: 1},
    ],
  };
}

test('goals static HTML wiring, local-space zero-clutter tab visibility, and Timeline header goal capsule pill', async () => {
  const html = fs.readFileSync('loop_anything/web/index.html', 'utf8');
  const css = fs.readFileSync('loop_anything/web/workbench.css', 'utf8');
  const js = fs.readFileSync('loop_anything/web/goals.js', 'utf8');
  for (const needle of [/id="work-tab-goals">目标<\/a>/, /id="goals-section"/, /id="goals-page"/, /id="needs-page"/, /id="goal-dialog"/, /id="timeline-goals"/, /<script src="\/goals\.js" defer><\/script>/]) {
    assert.match(html, needle);
  }
  assert.doesNotMatch(html + css + js, /tailwindcss|cdn\.jsdelivr|unpkg\.com|gstatic\.com/);

  const {ctx, $} = createGoalsEnv({
    scripts: ['goals.js', 'work.js'],
    page: 'overview',
    activeRoute: {type: 'overview'},
    onPlatformCall: () => ({
      timeline: {id: 'tl-tail', title: '长尾查询精调', objective: '降低误召回', tags: []},
      goals: [{id: 'item-blocked', title: '长尾查询误召回 <歧义>', ancestors: [{id: 'rel-2026-12', title: '2026-12 检索模型合版'}]}],
      runs: [], entries: [], has_more: false,
    }),
  });
  const tab = $('work-tab-goals');

  ctx.updateGoalsTabState({space: 'local', goal_count: 0, goal_needs: []});
  assert.equal(tab.hidden, true);

  ctx.page = 'goals';
  ctx.activeRoute = {type: 'goals', id: ''};
  ctx.syncGoalsWorkTab();
  assert.equal(tab.hidden, false);

  ctx.page = 'timelines';
  ctx.activeRoute = {type: 'timelines'};
  ctx.syncGoalsWorkTab();
  assert.equal(tab.hidden, true);

  ctx.updateGoalsTabState({
    space: 'local',
    goals: [
      {id: 'g1', parent_goal_id: null, counts: {blocked: 2, running: 1, ready: 0, merged: 0, todo: 1, total: 4}},
      {id: 'g2', parent_goal_id: null, counts: {blocked: 1, running: 0, ready: 1, merged: 0, todo: 0, total: 2}},
    ],
  });
  assert.equal(tab.hidden, false);
  assert.match(tab.innerHTML, /goals-tab-badge[^>]*>3<\/span>/);

  ctx.updateGoalsTabState({
    space: 'local', goal_count: 1,
    goal_needs: [{id: 'n1', status: 'posted'}, {id: 'n2', status: 'waiting'}, {id: 'n3', status: 'reported'}, {id: 'n4', status: 'resolved'}],
  });
  assert.match(tab.innerHTML, /goals-tab-badge[^>]*>2<\/span>/);

  ctx.updateGoalsTabState({space: 'team', goal_count: 0, goal_needs: []});
  assert.equal(tab.hidden, false);
  assert.equal(tab.innerHTML, '目标');

  ctx.page = 'timeline';
  ctx.activeRoute = {type: 'timeline', id: 'tl-tail'};
  await ctx.showWorkTimeline('tl-tail');
  assert.equal($('timeline-goals').hidden, false);
  assert.match($('timeline-goals').innerHTML, /href="#work\/goals\/item-blocked" data-route-link[\s\S]*?所属目标：2026-12 检索模型合版 \/ 长尾查询误召回 &lt;歧义&gt;/);
  assert.doesNotMatch($('timeline-goals').innerHTML, /<歧义>/);
});

test('goals list segmented progress bar, 2-level panorama with blocked-first sorting & filtering, and standalone root goal actions', async () => {
  const fixture = sampleGoalReadFixture();
  let mode = 'list';
  const {ctx, $} = createGoalsEnv({
    onPlatformCall: () => {
      if (mode === 'list') {
        return {
          goals: [
            {id: 'rel-12', root_id: 'rel-12', parent_goal_id: null, title: '12月合版 <img src=x onerror=1>', objective: 'F1 +1.2pt', members: [{name: '陈铭'}, {name: '张伟'}], child_count: 5, counts: {blocked: 1, running: 1, ready: 1, merged: 1, todo: 1, total: 5}},
            {id: 'child-1', root_id: 'rel-12', parent_goal_id: 'rel-12', title: 'Should not appear as root card', members: [{name: '李娜'}]},
          ],
          needs: [{id: 'n1', status: 'waiting'}],
        };
      }
      if (mode === 'child') {
        return {...fixture, goal: {...fixture.goals[2], parent_goal_id: 'rel-2026-12', root_id: 'rel-2026-12'}, ancestors: [fixture.goal], goals: [], timelines: fixture.goals[2].timelines};
      }
      if (mode === 'solo') {
        return {
          goal: {id: 'solo-goal', root_id: 'solo-goal', parent_goal_id: null, title: '单目标快速协同', objective: '直接挂载 Timeline', constraints: '', group_route: '', timeline_ids: ['tl-solo'], members: [{name: '李娜'}], revision: 1},
          ancestors: [], tree_goals: [{id: 'solo-goal', title: '单目标快速协同', parent_goal_id: null}], goals: [],
          timelines: [{id: 'tl-solo', title: '独立基准评测', objective: '跑基线', active_run_id: 'r-solo', activity: {run_id: 'r-solo', run_status: 'running'}, outputs: []}],
          results: [], needs: [], notices: [],
        };
      }
      return fixture;
    },
  });

  await ctx.showGoals({type: 'goals', id: '', need: ''});
  const listHtml = $('goals-page').innerHTML;
  assert.match(listHtml, /12月合版 &lt;img src=x onerror=1&gt;/);
  assert.doesNotMatch(listHtml, /<img src=x|Should not appear as root card/);
  assert.match(listHtml, /卡住 1[\s\S]*?共 <b>5<\/b> 个分项[\s\S]*?参与：陈铭、张伟、李娜/);
  for (const seg of ['is-merged', 'is-ready', 'is-running', 'is-blocked', 'is-todo']) assert.match(listHtml, new RegExp(`goal-progress-seg ${seg}`));

  mode = 'root';
  ctx.activeRoute = {type: 'goals', id: 'rel-2026-12', need: ''};
  await ctx.showGoals(ctx.activeRoute);
  const rootHtml = $('goals-page').innerHTML;
  assert.deepEqual([...rootHtml.matchAll(/data-goal-item-row="([^"]+)"/g)].map(m => m[1]), ['item-blocked', 'item-ready', 'item-merged', 'item-todo']);
  assert.match(rootHtml, /data-item-action="progress" data-item-id="item-blocked"/);
  assert.match(rootHtml, /data-resolve-need="need-open-1"/);
  assert.match(rootHtml, /data-retry-notice="nt-fail"/);
  assert.doesNotMatch(rootHtml, /data-retry-notice="nt-ok"|<XSS>/);
  assert.match(rootHtml, /data-goal-modal="add-item"/);

  vm.runInContext("goalUiState.statusFilter = 'ready'; rerenderCurrentGoalLocal();", ctx);
  assert.deepEqual([...$('goals-page').innerHTML.matchAll(/data-goal-item-row="([^"]+)"/g)].map(m => m[1]), ['item-ready']);

  // Child sub-item shows return-to-root link and disallows 3rd-level nesting
  mode = 'child';
  ctx.activeRoute = {type: 'goals', id: 'item-blocked', need: ''};
  await ctx.showGoals(ctx.activeRoute);
  assert.match($('goals-page').innerHTML, /返回根目标：2026-12 检索模型月度合版/);
  assert.doesNotMatch($('goals-page').innerHTML, /data-goal-modal="add-item"/);

  // Standalone root goal without child items renders linked timeline & direct actions without empty candidate column
  mode = 'solo';
  ctx.activeRoute = {type: 'goals', id: 'solo-goal', need: ''};
  await ctx.showGoals(ctx.activeRoute);
  assert.match($('goals-page').innerHTML, /独立基准评测[\s\S]*?data-item-action="progress" data-item-id="solo-goal"/);
  assert.doesNotMatch($('goals-page').innerHTML, /goal-candidate-side/);
});

test('release candidate panel computes seesaw rollback diffs, live selection diffs, and non-contiguous version numbers on root publish', async () => {
  const fixture = sampleGoalReadFixture();
  const {ctx, $, calls} = createGoalsEnv({
    activeRoute: {type: 'goals', id: 'rel-2026-12', need: ''},
    onPlatformCall: (_, args) => {
      if (args.action === 'read') return fixture;
      if (args.action === 'list') return {goals: [fixture.goal], needs: []};
      if (args.action === 'publish') return {result: {id: 'cand-new', ...args}};
      return {};
    },
  });

  await ctx.showGoals({type: 'goals', id: 'rel-2026-12', need: ''});
  let html = $('goals-page').innerHTML;
  assert.deepEqual([...html.matchAll(/data-toggle-candidate-result="([^"]+)"/g)].map(m => m[1]), ['res-lex-v1', 'res-tail-v0', 'res-neg-v1']);
  assert.ok(html.indexOf('合版候选 v2') < html.indexOf('合版候选 v1'));
  assert.match(html, /− 剔除：长尾查询误召回优化 &lt;XSS&gt; · 粗筛负例 v0/);

  vm.runInContext("selectedResultIdsByGoal.get('rel-2026-12').add('res-neg-v1'); rerenderCurrentGoalLocal();", ctx);
  html = $('goals-page').innerHTML;
  assert.match(html, /\+ 纳入：难负例重加权配方 · 自动挖掘 22k 样本 \(\+1\.9pt\)/);
  assert.match(html, /生成合版候选 \(v3\)/);

  $('candidate-author-input').value = '陈铭';
  $('candidate-note-input').value = '纳入难负例 22k，全局 F1 +1.4pt';
  await ctx.buildReleaseCandidate();

  const pub1 = calls.find(c => c.tool === 'goals' && c.args.action === 'publish');
  assert.equal(pub1.args.goal_id, 'rel-2026-12');
  assert.equal(pub1.args.title, '合版候选 v3');
  assert.deepEqual(plain(pub1.args.source_result_ids), ['res-lex-v1', 'res-neg-v1']);

  fixture.results.push({id: 'cand-v5', goal_id: 'rel-2026-12', kind: 'result', title: '合版候选 v5 · 较 v11.2 基线验证', author: '李娜', summary: '跳号候选', source_result_ids: ['res-lex-v1'], at: 40});
  await ctx.showGoals({type: 'goals', id: 'rel-2026-12', need: ''});
  assert.match($('goals-page').innerHTML, /生成合版候选 \(v6\)/);

  fixture.results.push({id: 'cand-v7', goal_id: 'rel-2026-12', kind: 'result', title: '合版候选 v7', author: '王磊', summary: '并发提交', source_result_ids: ['res-lex-v1'], at: 45});
  $('candidate-note-input').value = '';
  await ctx.buildReleaseCandidate();
  const pubs = calls.filter(c => c.tool === 'goals' && c.args.action === 'publish');
  assert.equal(pubs[1].args.title, '合版候选 v8');
  assert.notEqual(pubs[0].args.key, pubs[1].args.key);
});

test('modal forms call goals save, publish (from outputs dropdown without manual revision), and need open', async () => {
  const fixture = sampleGoalReadFixture();
  let formPayload = {};
  const {ctx, $, calls, navigated, getLastForm} = createGoalsEnv({
    activeRoute: {type: 'goals', id: 'rel-2026-12', need: ''},
    FormData: class TestFormData {
      get(k) { const v = formPayload[k]; return Array.isArray(v) ? v[0] : (v ?? ''); }
      getAll(k) { const v = formPayload[k]; return Array.isArray(v) ? v : (v ? [v] : []); }
    },
    onPlatformCall: (tool, args) => {
      if (tool === 'list_timelines') return {timelines: [{id: 'tl-tail', title: '长尾难负例精调'}], next_offset: null};
      if (args.action === 'read') return fixture;
      if (args.action === 'list') return {goals: [fixture.goal], needs: []};
      if (args.action === 'save') return {goal: {id: 'created-goal-1'}};
      if (args.action === 'publish') return {result: {id: 'res-new'}};
      if (args.action === 'need') return {need: {id: 'need-new'}};
      return {};
    },
  });

  await ctx.showGoals({type: 'goals', id: 'rel-2026-12', need: ''});

  await ctx.openRootGoalModal(true);
  formPayload = {title: 'Q1 合版', objective: '提升 2pt', constraints: '无回退', group_route: 'feishu-q1', members: '陈铭、李娜'};
  await getLastForm().onsubmit({preventDefault() {}});
  const rootSave = calls.find(c => c.args.action === 'save' && !c.args.parent_goal_id);
  assert.equal(rootSave.args.title, 'Q1 合版');
  assert.deepEqual(plain(rootSave.args.members), [{name: '陈铭'}, {name: '李娜'}]);
  assert.deepEqual(plain(navigated[0]), {type: 'goals', id: 'created-goal-1'});

  await ctx.openSubItemModal(true);
  assert.match($('goal-dialog').innerHTML, /负责人署名/);
  assert.doesNotMatch($('goal-dialog').innerHTML, /成员通知出口|group_route/);
  formPayload = {title: '跨语种同义改写召回', owner: '赵敏', objective: '提升跨语种对齐召回', constraints: '', timeline: ['tl-tail']};
  await getLastForm().onsubmit({preventDefault() {}});
  const itemSave = calls.find(c => c.args.action === 'save' && c.args.parent_goal_id === 'rel-2026-12');
  assert.deepEqual(plain(itemSave.args.members), [{name: '赵敏'}]);
  assert.deepEqual(plain(itemSave.args.timeline_ids), ['tl-tail']);

  ctx.openProgressModal('item-blocked');
  formPayload = {summary: '第 4 轮评估跑完一半', author: '张伟'};
  await getLastForm().onsubmit({preventDefault() {}});
  assert.equal(calls.find(c => c.args.action === 'publish' && c.args.kind === 'progress').args.goal_id, 'item-blocked');

  await ctx.openResultModal('item-blocked');
  assert.match($('goal-dialog').innerHTML, /name="record_choice"[\s\S]*?tail_ckpt/);
  assert.doesNotMatch($('goal-dialog').innerHTML, /record_revision/);
  formPayload = {record_choice: JSON.stringify({timeline_id: 'tl-tail', id: 'tail_ckpt', revision: 3}), title: '配方 12k', summary: '恢复基线', artifact: '/mnt/nas/retrieval/tail_r4', author: '张伟'};
  await getLastForm().onsubmit({preventDefault() {}});
  const resCall = calls.find(c => c.args.action === 'publish' && c.args.kind === 'result');
  assert.deepEqual(plain(resCall.args.record), {timeline_id: 'tl-tail', id: 'tail_ckpt', revision: 3});

  ctx.openNeedModal('item-blocked');
  assert.match($('goal-dialog').innerHTML, /多语种词表噪声清洗 · clean\/clean_lexicon/);
  formPayload = {text: '等待 clean_lexicon 新版', target_output: JSON.stringify({timeline_id: 'tl-lex', id: 'clean_lexicon', revision: 2}), requester: '张伟'};
  await getLastForm().onsubmit({preventDefault() {}});
  const needCall = calls.find(c => c.args.action === 'need' && c.args.op === 'open');
  assert.equal(needCall.args.consumer_timeline_id, 'tl-tail');
  assert.deepEqual(plain(needCall.args.target), {timeline_id: 'tl-lex', id: 'clean_lexicon', revision: 2});
});

test('needs board neutralizes javascript: artifact URLs, matches close/retry_notice contracts, and shares unified outlets pool with notifications.js', async () => {
  const fixture = sampleGoalReadFixture();
  fixture.needs.push({
    id: 'need-reported-1', goal_id: 'item-ready', goal_title: '难负例重加权配方', requester: '王磊',
    text: '等待上游特征蒸馏包', status: 'reported',
    report: {status: 'completed', summary: '已产出 parquet', locations: ['javascript:alert(1)', 'https://example.com/pkg']},
    updated_at: 35,
  });
  const unifiedPayload = {
    revision: 2,
    outlets: [
      {id: 'conversation:topic-rel12', kind: 'conversation', label: '💬 原发起话题 (research-bot)', is_group: true, chat_type: 'group'},
      {id: 'channel:team-feishu', kind: 'channel', label: '📢 检索月度合版群', is_group: true},
      {id: 'conversation:dm-chen', kind: 'conversation', label: '👤 陈铭 飞书私聊', is_group: false, owner: '陈铭', chat_type: 'p2p'},
    ],
    channels: [{id: 'agent-bot-empty', label: 'Agent Bot 映射', kind: 'cc_connect', is_group: false, destination: ''}],
    channel_configs: {'agent-bot-empty': {label: 'Agent Bot 映射', destination: '', cc_connect: {project: 'research-bot', platform: 'feishu'}}},
  };

  const {ctx, $, calls} = createGoalsEnv({
    scripts: ['notifications.js', 'goals.js'],
    page: 'needs',
    activeRoute: {type: 'needs', id: 'rel-2026-12'},
    onApi: path => {
      assert.equal(path, 'notification-channels');
      return unifiedPayload;
    },
    onPlatformCall: (_, args) => {
      if (args.action === 'read') return fixture;
      if (args.action === 'list') return {goals: [fixture.goal], needs: fixture.needs};
      return {ok: true};
    },
  });

  await ctx.showNeedsBoard({type: 'needs', id: 'rel-2026-12'});
  const html = $('needs-page').innerHTML;
  assert.match(html, /等新版 clean_lexicon 产出后重跑[\s\S]*?上游已回报[\s\S]*?已产出 parquet/);
  assert.doesNotMatch(html, /href="javascript:/i);
  assert.match(html, /<code class="goal-artifact-code">javascript:alert\(1\)<\/code>/);
  assert.match(html, /href="https:\/\/example\.com\/pkg"/);

  await ctx.resolveGoalNeed('need-open-1');
  assert.deepEqual(plain(calls.find(c => c.args.op === 'close').args), {action: 'need', op: 'close', need_id: 'need-open-1', status: 'resolved'});
  await ctx.retryFailedGoalNotice('nt-fail');
  assert.deepEqual(plain(calls.find(c => c.args.op === 'retry_notice').args), {action: 'need', op: 'retry_notice', notice_id: 'nt-fail'});

  ctx.activeRoute = {type: 'needs'};
  await ctx.showNeedsBoard({type: 'needs'});
  assert.match($('needs-page').innerHTML, /全局需求看板[\s\S]*?等待上游特征蒸馏包/);

  // Shared unified outlets pool across goals.js and notifications.js
  await ctx.openRootGoalModal(true);
  const modalHtml = $('goal-dialog').innerHTML;
  assert.match(modalHtml, /value="conversation:topic-rel12"[^>]*>💬 原发起话题 \(research-bot\)</);
  assert.match(modalHtml, /value="conversation:dm-chen"[^>]*>👤 陈铭 飞书私聊</);
  assert.doesNotMatch(modalHtml, /agent-bot-empty/);
  assert.deepEqual(Array.from(ctx.collectGoalUnifiedOutlets({outlets: [], channels: unifiedPayload.channels, channel_configs: unifiedPayload.channel_configs})), []);

  await ctx.loadNotificationChannels();
  const runSelectHtml = ctx.outletOptions('conversation:dm-chen', false, false);
  assert.match(runSelectHtml, /value="conversation:dm-chen" selected>👤 陈铭 飞书私聊</);
  assert.doesNotMatch(runSelectHtml, /agent-bot-empty/);
  assert.equal(ctx.outletLabel('conversation:dm-chen'), '👤 陈铭 飞书私聊');
  assert.deepEqual(Array.from(ctx.unifiedNotificationOutlets({outlets: [], channels: unifiedPayload.channels, channel_configs: unifiedPayload.channel_configs})), []);
});
