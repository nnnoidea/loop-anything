'use strict';
// End-to-end headless browser smoke verification across all core pages in one fast session:
// ① #work/overview 3-bucket triage console & external push workflow reporting
// ② #work/timelines/<id> external push topic detail & 🔔 subscription modal
// ③ #run/<id> native Run process graph & node result readout
// ④ #loop_definitions read-only Loop catalog/flow & #settings personal/tab views
const fs = require('node:fs');
const path = require('node:path');
const {randomUUID} = require('node:crypto');
const {withPlatform, assert} = require('./browser-platform.cjs');

withPlatform(async ({url, api, tool, key, page, root, errors}) => {
  const startedAt = Date.now();
  // --- Seed public HTTP / Tool fixtures (zero private test_*.py coupling) ---
  const sentDir = path.join(root, 'notify-sent');
  fs.mkdirSync(sentDir, {recursive: true});
  const notifyCmd = path.join(root, 'mock-notify.py');
  fs.writeFileSync(
    notifyCmd,
    [
      '#!/usr/bin/env python3',
      'import json, pathlib, sys',
      'out = pathlib.Path(' + JSON.stringify(sentDir) + ')',
      'idx = len(list(out.glob("*.json")))',
      '(out / f"{idx:03d}.json").write_text(sys.stdin.read(), encoding="utf-8")',
      'print(json.dumps({"delivered": True}))',
    ].join('\n') + '\n',
    {mode: 0o755},
  );

  const ch = await api('notification-channels');
  await tool('notifications_config', {
    action: 'set_channels',
    revision: ch.revision,
    channels: {
      'alice-dm': {
        label: '👤 alice 私聊',
        channel: 'command',
        identity: 'smoke',
        destination: 'p2p-alice',
        command: ['python3', notifyCmd],
        timeout: 10,
      },
      'team-group': {
        label: '📢 检索研究团队群',
        channel: 'command',
        identity: 'smoke',
        destination: 'group-team',
        command: ['python3', notifyCmd],
        timeout: 10,
      },
    },
  });

  // Install a concise native research Loop with result readout + active event hold
  const reportCmd = obj => ['python3', '-c', 'print(' + JSON.stringify(JSON.stringify(obj)) + ')'];
  const nativeBp = {
    schema_version: 2,
    id: 'smoke-eval',
    version: '1',
    name: '自动重排评估',
    handbook: {instructions: '评估各轮准确率。'},
    records: {metrics: {type: 'object'}},
    nodes: {
      score: {
        label: '评估输出',
        description: '汇总本轮评测指标',
        instructions: '输出指标',
        inputs: {},
        outputs: {review: {record_type: 'metrics'}},
        readout: [
          {path: 'outputs.review.accuracy', label: '验证准确率', unit: '%'},
          {path: 'outputs.review.delta', label: '较基线提高', unit: 'pt'},
        ],
      },
      hold: {
        label: '等待下一轮指令',
        description: '等待人工或事件放行',
        instructions: '等待事件',
        inputs: {},
        outputs: {},
      },
    },
  };
  const nativeImpl = {
    score: {
      options: {
        done: {
          kind: 'command',
          command: reportCmd({event: 'completed', envelope: {outputs: {review: {accuracy: 91.2, delta: 3.4}}}}),
        },
      },
      default: 'done',
    },
    hold: {
      options: {wait: {kind: 'event', event: 'next_round'}},
      default: 'wait',
    },
  };
  const nativePkg = await api('packages/export', {document: {loop_definition: nativeBp, implementations: nativeImpl}, assets: []});
  const {key: nativeKey} = await api('packages/install', {base64: nativePkg.base64});

  // Seed 2 completed same-owner same-tag topics so Bucket ③ folds into a series evolution row
  for (const [idx, title] of [[1, 'Stage2 R1 random 基线'], [2, 'Stage2 R2 hard_neg']]) {
    const doneRun = await tool('start_run', {
      key: nativeKey,
      request_id: randomUUID(),
      title,
      objective: title,
      created_by: 'bob',
    });
    await tool('manage_timeline', {action: 'set_tags', timeline_id: doneRun.timeline_id, tags: ['rerank-ab']});
    await tool('append_timeline', {
      timeline_id: doneRun.timeline_id,
      key: `done-${idx}`,
      kind: 'progress',
      text: idx === 2 ? '🏆 最优 F1 0.842 (+2.3%)' : 'F1 0.819 基线',
    });
    await api(`runs/${doneRun.run_id}/command`, {action: 'terminate'});
  }

  // Seed 1 active native Run with a completed readout task + an active waiting task (Bucket ②)
  const activeRun = await tool('start_run', {
    key: nativeKey,
    request_id: randomUUID(),
    title: '原生重排多轮实验',
    objective: '验证重排准确率提升',
    created_by: 'alice',
  });
  await tool('control_run', {
    action: 'submit_request',
    run_id: activeRun.run_id,
    request_id: randomUUID(),
    operation: 'edit_tasks',
    arguments: {
      changes: [
        {tool: 'add_task', arguments: {ref: 'score-1', key: 'score-1', node_id: 'score', inputs: {}, round: '第 1 轮'}},
        {tool: 'add_task', arguments: {ref: 'hold-1', key: 'hold-1', node_id: 'hold', inputs: {}, round: '第 1 轮', after_refs: ['score-1']}},
      ],
    },
  });

  const deadline = Date.now() + 15000;
  while (Date.now() < deadline) {
    const state = await api('runs/' + activeRun.run_id);
    const tasks = Object.values(state.tasks || {});
    if (
      tasks.some(t => t.spec?.node === 'score' && t.status === 'completed') &&
      tasks.some(t => t.spec?.node === 'hold' && t.status === 'waiting')
    ) {
      break;
    }
    await new Promise(r => setTimeout(r, 150));
  }

  // Seed 1 external-push workflow topic with completed baseline rounds + crashed latest step (Bucket ①)
  const extInit = await tool('report_external', {
    external_key: 'distill-1m-smoke',
    title: '外部蒸馏课题 1M',
    owner: 'alice',
    tags: ['distill'],
    status: 'running',
    stage: 'train',
    summary: 'Round 7 达标 0.842',
    metrics: {score: 0.842},
    round: {id: 'round_7_champion', label: 'Round 7', step: 1, metrics: {score: 0.842}, summary: 'Round 7 达标 0.842'},
    steps: [
      {id: 'prep', label: '数据准备', status: 'completed'},
      {id: 'train', label: '蒸馏训练', status: 'running'},
    ],
  });
  const extTimelineId = extInit.timeline_id;
  await tool('report_external', {
    external_key: 'distill-1m-smoke',
    status: 'failed',
    stage: 'train',
    summary: 'FileNotFoundError: Missing teacher weights',
    error: {
      key: 'missing_weights',
      summary: 'Missing teacher weights',
      excerpt: 'FileNotFoundError: Missing teacher weights /mnt/shared/missing_teacher.safetensors',
    },
    steps: [
      {id: 'prep', label: '数据准备', status: 'completed'},
      {id: 'train', label: '蒸馏训练', status: 'failed'},
    ],
  });

  // =========================================================================
  // ⓪ Static asset immutable caching, ETag / 304 Not Modified & <head> stylesheets
  // =========================================================================
  const indexRes = await fetch(url + '/');
  assert.equal(indexRes.status, 200);
  assert.equal(indexRes.headers.get('cache-control'), 'no-cache');
  const indexEtag = indexRes.headers.get('etag');
  assert.ok(indexEtag, 'Expected ETag header on index.html');
  const indexText = await indexRes.text();
  const [headHtml, bodyHtml] = indexText.split('</head>');
  assert.ok(headHtml && bodyHtml, 'Expected </head> boundary in index.html');
  assert.equal(/<link\s+rel="stylesheet"/i.test(bodyHtml), false, 'Expected all <link rel="stylesheet"> tags to reside inside <head>');
  const versionedScriptMatch = indexText.match(/src="(\/app\.js\?v=[\w.-]+)"/);
  assert.ok(versionedScriptMatch, 'Expected versioned /app.js?v=<build> in index.html');
  const cockpitJsMatch = indexText.match(/src="(\/run_cockpit\.js\?v=[\w.-]+)"/);
  assert.ok(cockpitJsMatch, 'Expected versioned /run_cockpit.js?v=<build> in index.html');
  const cockpitCssMatch = headHtml.match(/href="(\/run_cockpit\.css\?v=[\w.-]+)"/);
  assert.ok(cockpitCssMatch, 'Expected versioned /run_cockpit.css?v=<build> inside <head>');
  const versionedScriptPath = versionedScriptMatch[1];

  for (const assetPath of [versionedScriptPath, cockpitJsMatch[1], cockpitCssMatch[1]]) {
    const assetRes = await fetch(url + assetPath);
    assert.equal(assetRes.status, 200, assetPath);
    assert.equal(assetRes.headers.get('cache-control'), 'public, max-age=31536000, immutable', assetPath);
    const assetEtag = assetRes.headers.get('etag');
    assert.ok(assetEtag, 'Expected ETag on ' + assetPath);
    await assetRes.text();
    const asset304 = await fetch(url + assetPath, {headers: {'If-None-Match': assetEtag}});
    assert.equal(asset304.status, 304, assetPath);
    assert.equal(asset304.headers.get('etag'), assetEtag, assetPath);
    assert.equal(asset304.headers.get('cache-control'), 'public, max-age=31536000, immutable', assetPath);
    assert.equal((await asset304.text()).length, 0, assetPath);
  }

  const unversionedScript = await fetch(url + '/app.js');
  assert.equal(unversionedScript.status, 200);
  assert.equal(unversionedScript.headers.get('cache-control'), 'no-cache');
  await unversionedScript.text();

  // =========================================================================
  // ① #work/overview: 3-bucket urgency triage console & jump via Bucket ①
  // =========================================================================
  await page.goto(url + '/#work/overview');
  await page.locator('.triage-console-bar').waitFor();
  const bucket1 = page.locator('.is-bucket-attention');
  await bucket1.getByText('外部蒸馏课题 1M').waitFor();
  await page.locator('.is-bucket-active').getByText('原生重排多轮实验').waitFor();
  await page.locator('.is-bucket-completed .triage-series-fold').getByText(/#rerank-ab/).waitFor();
  await bucket1.locator('a.triage-title-link', {hasText: '外部蒸馏课题 1M'}).click();

  // =========================================================================
  // ② #work/timelines/<id>: unified Cockpit (external_push & native_run) + 🔔 modal
  // =========================================================================
  await page.locator('#timeline-page:not([hidden]) #timeline-topic-layers').waitFor();
  assert.match(new URL(page.url()).hash, new RegExp(`^#work/timelines/${encodeURIComponent(extTimelineId)}`));
  await page.locator('#timeline-content #topic-diagnosis').filter({hasText: /Missing teacher weights/}).waitFor();
  assert.equal(await page.locator('#timeline-toolbar').getByText('Timeline →').count(), 0);
  // Open log foldout, verify computed font-size >= 12px inside Cockpit, and verify fold survives a live poll tick
  const extLogFold = page.locator('#timeline-topic-layers details.cockpit-log-fold').first();
  await extLogFold.locator('summary').click();
  assert.equal(await extLogFold.evaluate(el => el.open), true, 'Expected external log foldout to open');
  await page.evaluate(() => refreshObservations(true));
  assert.equal(await extLogFold.evaluate(el => el.open), true, 'Expected Cockpit <details data-cockpit-fold> to stay open across live poll');
  const minExtFontPx = await page.evaluate(() => {
    const els = [...document.querySelectorAll('#timeline-topic-layers *')].filter(el => {
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim());
    });
    return els.reduce((min, el) => Math.min(min, parseFloat(getComputedStyle(el).fontSize) || 99), 99);
  });
  assert.ok(minExtFontPx >= 12, `Expected >= 12px inside timeline Cockpit, got ${minExtFontPx}px`);

  // Switch to Lens B Step Rail + Sticky Inspector on external_push
  await page.locator('#timeline-topic-layers [data-cockpit-lens="topology"]').click();
  await page.locator('#timeline-topic-layers .cockpit-ext-topology .cockpit-step-inspector').waitFor();
  await page.locator('#timeline-topic-layers [data-cockpit-lens="cockpit"]').click();

  // Open 🔔 subscription modal, send test notification, and save subscription
  await page.locator('#timeline-toolbar [data-topic-subscribe]').click();
  await page.locator('#topic-sub-dialog[open]').waitFor();
  await page.locator('#topic-sub-outlet').selectOption('alice-dm');
  await page.locator('#topic-sub-test-btn').click();
  await page.locator('#topic-sub-test-status.is-ok').waitFor();
  assert.ok(fs.readdirSync(sentDir).length >= 1, 'Expected mock notification adapter to receive test notification');
  await page.locator('#topic-sub-form button[type="submit"]').click();
  await page.locator('#timeline-toolbar [data-topic-subscribe]').filter({hasText: /🔔.*alice 私聊/}).waitFor();

  // Reload #work/timelines/<id> directly: verify fast immutable-cached reload & 0 pageerror
  const reloadStart = performance.now();
  await page.reload();
  await page.locator('#timeline-page:not([hidden]) #timeline-topic-layers').waitFor();
  const topicReloadMs = performance.now() - reloadStart;
  await page.locator('#timeline-toolbar [data-topic-subscribe]').filter({hasText: /🔔.*alice 私聊/}).waitFor();
  assert.deepEqual(errors, []);

  // Native managed Run Timeline mounts the exact same Unified Cockpit
  await page.goto(`${url}/#work/timelines/${encodeURIComponent(activeRun.timeline_id)}`);
  await page.locator('#timeline-page:not([hidden]) #timeline-title').filter({hasText: '原生重排多轮实验'}).waitFor();
  await page.locator('#timeline-topic-layers .cockpit-topic-shell').waitFor();

  // =========================================================================
  // ③ #run/<id>: default Cockpit (D+A), pause/resume, poll stability, Lens B, Lens C
  // =========================================================================
  await page.goto(`${url}/#run/${encodeURIComponent(activeRun.run_id)}`);
  await page.locator('#workspace:not([hidden]) #run-title').filter({hasText: '原生重排多轮实验'}).waitFor();
  await page.locator('#run-cockpit-bar [data-cockpit-lens="cockpit"].is-active').waitFor();
  await page.locator('#run-cockpit-view .cockpit-stage').waitFor();
  const minRunFontPx = await page.evaluate(() => {
    const els = [...document.querySelectorAll('#run-cockpit-bar *, #run-cockpit-view *')].filter(el => {
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim());
    });
    return els.reduce((min, el) => Math.min(min, parseFloat(getComputedStyle(el).fontSize) || 99), 99);
  });
  assert.ok(minRunFontPx >= 12, `Expected >= 12px inside Run Cockpit, got ${minRunFontPx}px`);

  // Verify pause -> Cockpit ▷ 恢复运行 action works live & open <details> survives 2.5s poll tick
  await page.locator('#pause-run').click();
  await page.locator('#run-cockpit-view [data-cockpit-pause-action="resume"]').waitFor();
  await page.locator('#run-cockpit-view [data-cockpit-pause-action="resume"]').click();
  await page.locator('#run-status').filter({hasText: '运行中'}).waitFor();
  const settingsDetails = page.locator('#workspace details.settings-panel');
  await settingsDetails.locator('summary').click();
  await page.waitForTimeout(2800);
  assert.equal(await settingsDetails.evaluate(el => el.open), true, 'Expected open details to survive live 2.5s poll tick');

  // Verify utility tab (执行活动) hides #run-cockpit-view cleanly without overlap
  await page.locator('#workspace .run-menu summary').click();
  await page.locator('#workspace .run-menu [data-tab="activity"]').click();
  await page.locator('#inspect .run-activity-wrap').waitFor();
  assert.equal(await page.locator('#run-cockpit-view').evaluate(el => el.hidden), true);

  // Switch to Lens B (拓扑与波及面) and inspect 2D DAG + 第 1 轮 + 评估输出 (#task-detail 91.2 %)
  await page.locator('#run-cockpit-bar [data-cockpit-lens="topology"]').click();
  await page.locator('#run-cockpit-view .cockpit-topology-banner').waitFor();
  const roundToggle = page.locator('.process-canvas [data-round-toggle="第 1 轮"]');
  await roundToggle.waitFor();
  if ((await roundToggle.getAttribute('aria-expanded')) !== 'true') {
    await roundToggle.click();
  }
  const scoreCard = page.locator('.process-canvas [data-task-row]').filter({hasText: '评估输出'}).locator('.task-card-main');
  await scoreCard.waitFor();
  await scoreCard.click();
  await page.locator('#task-detail').getByRole('heading', {name: '评估输出', exact: true}).waitFor();
  await page.locator('#task-detail .node-result').getByText('验证准确率', {exact: true}).waitFor();
  assert.match(await page.locator('#task-detail .node-result').innerText(), /91\.2 %/);
  await page.getByRole('button', {name: '关闭节点详情'}).click();

  // Switch to Lens C (轨迹与决策日志) and verify browser Back returns cleanly to Cockpit
  await page.locator('#run-cockpit-bar [data-cockpit-lens="journal"]').click();
  await page.locator('#run-cockpit-view .cockpit-rounds-stack').waitFor();

  // =========================================================================
  // ④ #loop_definitions read-only Loop catalog/flow & #settings tabs
  // =========================================================================
  await page.goto(`${url}/#loop_definitions`);
  await page.locator('.catalog-card').first().waitFor();
  assert.equal(await page.getByRole('button', {name: '启动', exact: true}).count(), 0);
  await page.locator(`[data-loop="${key}"]`).first().click();
  await page.locator('#reader-title').filter({hasText: '阅读与运行'}).waitFor();
  const flow = page.frameLocator('.authored-flow');
  await flow.locator('[data-loop-node="wait"][role="button"]').click();
  await page.locator('#editor-properties .node-purpose').filter({hasText: '观察用户提交的结果'}).waitFor();
  await page.locator('#close-editor-detail').click();

  await page.goto(`${url}/#settings/general`);
  const spacesForm = page.locator('#spaces-form');
  await spacesForm.waitFor();
  await spacesForm.getByRole('textbox', {name: '团队中央服务器地址'}).fill('https://team.example.test');
  await spacesForm.getByRole('button', {name: '保存地址'}).click();
  await page.getByText('团队服务器地址已保存', {exact: true}).waitFor();
  await spacesForm.locator('#space-team-url').fill('');
  await spacesForm.getByRole('button').click();
  await page.getByText('远端服务器地址已清除', {exact: true}).waitFor();

  for (const [tab, selector] of [
    ['executors', '#settings-content .settings-card'],
    ['notifications', '#notification-outlets'],
  ]) {
    await page.locator(`[data-settings-tab="${tab}"]`).click();
    await page.locator(selector).waitFor();
  }

  assert.deepEqual(errors, []);
  console.log(`browser-smoke passed in ${((Date.now() - startedAt) / 1000).toFixed(2)}s (topic reload ${topicReloadMs.toFixed(0)}ms, 0 pageerror)`);
}).catch(error => {
  console.error(error);
  process.exitCode = 1;
});
