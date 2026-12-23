'use strict';
// The dashboard's Homedroid for Linux block (linux/ in the repository): menus it hides, the library folder action,
// and the mock's matching route.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {createMockServer} = require('./dashboard-mock/server.cjs');

const html = fs.readFileSync(path.join(__dirname, '../app/src/main/assets/dashboard.html'), 'utf8');
const block = html.slice(html.indexOf('// ---- Homedroid for Linux ----'), html.indexOf('// ---- End Homedroid for Linux ----'));

function load() {
  const head = [], root = {dataset: {}};
  const el = {textContent: ''};
  const ctx = {
    ACT: {}, calls: [],
    document: {documentElement: root, head: {append: x => head.push(x)}, createElement: () => ({...el})},
    $: sel => sel === '#platformStyle' ? head[0] || null : null,
    moduleConnectionLocale: () => 'en',
  };
  vm.createContext(ctx);
  vm.runInContext(`${block}\nthis.L = {LINUX_TABS, setPlatform, linuxCopy};`, ctx);
  return {ctx, root, head};
}

test('every menu Linux keeps exists, and the others are hidden on Linux only', () => {
  const {ctx, root, head} = load();
  for (const t of ctx.L.LINUX_TABS) assert.match(html, new RegExp(`data-tab="${t}"`), t);
  ctx.L.setPlatform('linux');
  assert.equal(root.dataset.platform, 'linux');
  const css = head[0].textContent;
  for (const t of ctx.L.LINUX_TABS) assert.match(css, new RegExp(`:not\\(\\[data-tab="${t}"\\]\\)`));
  assert.match(css, /html\[data-platform="linux"\]/);
  ctx.L.setPlatform(undefined); // a later answer without a platform keeps the first one
  assert.equal(root.dataset.platform, 'linux');
  ctx.L.setPlatform('android');
  assert.equal(head[0].textContent, '');
});

test('Linux copy has the same keys in every language', () => {
  const {ctx} = load();
  const keys = Object.keys(ctx.L.linuxCopy.en).sort();
  for (const [lang, c] of Object.entries(ctx.L.linuxCopy)) assert.deepEqual(Object.keys(c).sort(), keys, lang);
  assert.ok(ctx.L.linuxCopy['pt-BR']);
});

test('mock: a library folder is shared by apps with the same storage key and validated', async t => {
  const server = createMockServer({log: () => {}, delayMs: 0, jobStepMs: 1, stopMs: 10});
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  t.after(() => { server.closeAllConnections(); server.close(); });
  const base = `http://127.0.0.1:${server.address().port}/api/`;
  const req = async (route, method = 'GET', body) => {
    const res = await fetch(base + route, {method, headers: {Authorization: 'Bearer demo', 'Content-Type': 'application/json'}, body: body && JSON.stringify(body)});
    return {status: res.status, data: await res.json()};
  };
  assert.equal((await req('modules/jellyfin/storage', 'POST', {dir: 'relative/x'})).status, 400);
  assert.equal((await req('modules/adguard/storage', 'POST', {dir: '/srv/x'})).status, 400);
  assert.equal((await req('modules/jellyfin/storage', 'POST', {dir: '/srv/homedroid/media'})).status, 200);
  const {data} = await req('modules');
  assert.equal(data.apps.find(a => a.id === 'jellyfin').storageDir, '/srv/homedroid/media');
  assert.equal(data.apps.find(a => a.id === 'qbittorrent').storageDir, '/srv/homedroid/media');
  assert.equal((await req('modules/jellyfin/storage', 'POST', {dir: null})).status, 200);
});
