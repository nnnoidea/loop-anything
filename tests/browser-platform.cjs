'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {spawn, execFileSync} = require('node:child_process');
const {once} = require('node:events');

function loadPlaywright() {
  const tmpPkgDir = path.join(os.tmpdir(), 'loop-anything-playwright');
  const tmpPlaywright = path.join(tmpPkgDir, 'node_modules', 'playwright');
  for (const candidate of ['playwright', tmpPlaywright]) {
    try { return require(candidate); } catch {}
  }
  fs.mkdirSync(tmpPkgDir, {recursive: true});
  execFileSync('npm', ['install', '--prefix', tmpPkgDir, '--prefer-offline', '--no-audit', '--no-fund', 'playwright'], {
    env: {...process.env, PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD: '1'},
    stdio: 'ignore',
  });
  return require(tmpPlaywright);
}

const {chromium} = loadPlaywright();

async function withPlatform(check) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'platform-ui-'));
  const env = {
    ...process.env,
    LOOP_ANYTHING_IDENTITY_DIR: path.join(root, 'identity'),
    LOOP_ANYTHING_SPACES: path.join(root, 'spaces.json'),
  };
  let browser, server;

  function startServer(port) {
    server = spawn('python3', [
      '-m', 'loop_anything', '--db', path.join(root, 'db'),
      'serve', '--port', port, '--allow-sleep',
    ], {env, stdio: ['ignore', 'pipe', 'inherit']});
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error('Platform startup timed out')), 15000);
      let output = '';
      server.stdout.on('data', chunk => {
        output += chunk;
        const match = output.match(/Health check: (http:\/\/127\.0\.0\.1:\d+)\/api\/health/);
        if (match) {
          clearTimeout(timeout);
          resolve(match[1]);
        }
      });
      server.once('exit', code => {
        clearTimeout(timeout);
        reject(new Error('Platform exited: ' + code));
      });
    });
  }

  try {
    const url = await startServer('0');

    async function api(route, data) {
      const options = data === undefined ? {} : {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-Loop-Anything': 'workspace'},
        body: JSON.stringify(data),
      };
      const response = await fetch(url + '/api/' + route, options);
      const result = await response.json();
      assert(response.ok, JSON.stringify(result));
      return result;
    }

    assert((await api('health')).ok);
    const tool = (name, args) => api('tools', {tool: name, arguments: args});

    const bp = {
      schema_version: 2,
      id: 'browser',
      version: '1',
      name: '阅读与运行',
      description: '记录 <b>实验结果</b>',
      handbook: {instructions: 'Read the submitted facts.'},
      records: {text: {type: 'string'}},
      nodes: {
        wait: {
          label: '观察进度',
          description: '观察用户提交的结果',
          instructions: 'Wait for result',
          inputs: {},
          outputs: {value: {record_type: 'text'}},
        },
      },
    };
    const implementations = {wait: {options: {signal: {kind: 'event', event: 'measurement'}}, default: 'signal'}};
    const assets = [
      {
        path: 'docs/flow.html',
        base64: Buffer.from('<details open><summary>流程说明</summary><p>获取结果后记录进度。</p><button data-loop-node="wait">观察进度</button></details>').toString('base64'),
      },
    ];
    const packed = await api('packages/export', {document: {loop_definition: bp, implementations}, assets});
    const {key} = await api('packages/install', {base64: packed.base64});

    browser = await chromium.launch({channel: 'chrome', headless: true}).catch(() => chromium.launch({headless: true}));
    const page = await browser.newPage();
    page.setDefaultTimeout(10000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.stack || error.message));

    await check({url, api, tool, key, page, root, errors});
    assert.deepEqual(errors, []);
  } finally {
    if (browser) await browser.close();
    if (server && server.exitCode === null && server.signalCode === null) {
      const stopped = once(server, 'exit');
      server.kill('SIGINT');
      await stopped;
    }
    fs.rmSync(root, {recursive: true, force: true});
  }
}

module.exports = {withPlatform, assert};
