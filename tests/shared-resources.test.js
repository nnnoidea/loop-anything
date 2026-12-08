'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');

function createContext() {
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const ctx = vm.createContext({
    URL,
    esc,
    runDate: v => String(v),
    routeHash: r => r.type === 'editor'
      ? '#edit/' + encodeURIComponent(r.id) + (r.node ? '/node/' + encodeURIComponent(r.node) : '')
      : '#' + r.type,
    navLink: (r, l) => `<a href="${esc(r.type)}">${esc(l)}</a>`,
    toast() {},
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/shared_resources.js', 'utf8'), ctx);
  return ctx;
}

test('resourcePreviewHTML renders safe internal/external evidence links and drops javascript URLs', () => {
  const ctx = createContext();
  ctx.preview = {
    summary: 'Playbook <summary>',
    facts: [{label: '规律数', value: '12'}],
    sections: [{
      title: '核心经验',
      items: [
        {title: '规律 1', text: '结论 A', timeline_id: 'tl-1', link: '#work/compare?tag=base', link_label: '横向对比'},
        {title: '规律 2', text: '结论 B', link: 'https://example.invalid/doc', link_label: '外链文档'},
        {title: '恶意链接', text: '应忽略', link: 'javascript:alert(1)'},
      ],
    }],
  };
  const html = vm.runInContext('resourcePreviewHTML(preview)', ctx);
  assert.match(html, /Playbook &lt;summary&gt;/);
  assert.match(html, /href="#work\/timelines\/tl-1"[^>]*>查看来源实验 →<\/a>/);
  assert.match(html, /href="#work\/compare\?tag=base"[^>]*>横向对比<\/a>/);
  assert.match(html, /href="https:\/\/example\.invalid\/doc"[^>]*>外链文档<\/a>/);
  assert.doesNotMatch(html, /javascript:/);
});

test('resourceUsedByHTML renders referencing Loops and clickable node pills', () => {
  const ctx = createContext();
  ctx.usedBy = [{
    kind: 'installed', id: 'pkg-1', loop_id: 'iter', name: '迭代寻优 <Loop>', version: '1.2',
    nodes: [{id: 'judge', label: '分析决策'}],
  }];
  const html = vm.runInContext('resourceUsedByHTML(usedBy)', ctx);
  assert.match(html, /迭代寻优 &lt;Loop&gt;/);
  assert.match(html, /href="#edit\/pkg-1"/);
  assert.match(html, /href="#edit\/pkg-1\/node\/judge"/);
  assert.match(html, /分析决策/);
});
