'use strict';
// Root features "charge-current", "thermal-guard", "wifi-watchdog" and "zram": their dashboard blocks (drawn and driven in
// node:vm) and mock endpoints. The phone's side is covered by RootChargeCurrentCoreTest, RootThermalGuardCoreTest,
// RootWifiWatchdogCoreTest and RootZramCoreTest.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {rootPage, STATUS} = require('./root-dashboard.test.cjs');
const {createMockServer} = require('./dashboard-mock/server.cjs');
const html = fs.readFileSync('app/src/main/assets/dashboard.html', 'utf8').replace(/\r\n/g, '\n');

const LOCALES = ['en', 'pt-BR', 'ar', 'ru'];
const IDS = ['charge-current', 'thermal-guard', 'wifi-watchdog', 'zram', 'root-updates'];
const placeholders = text => [...String(text).matchAll(/\{(\w+)\}/g)].map(m => m[1]).sort().join(',');
const plain = x => JSON.parse(JSON.stringify(x));

function status(id, over = {}, enabled = true) {
  const s = STATUS();
  s.features[id] = {enabled, settings: over.settings || {}, status: over.status || {}, last: null};
  return s;
}
async function page(id, over, {language = 'en', enabled = true} = {}) {
  const p = rootPage(language, {status: status(id, over, enabled)});
  await p.P.renderRoot();
  return p;
}
const card = (p, id) => {
  const h = p.nodes['#rtFeatures'].innerHTML, at = h.indexOf(`data-root-feature="${id}"`);
  const next = h.indexOf('data-root-feature=', at + 10);
  return h.slice(at, next < 0 ? undefined : next);
};
/** A stand-in for the card element: querySelector answers from [fields], querySelectorAll from [lists]. */
const fakeCard = (fields, lists = {}) => ({closest: () => ({querySelector: sel => fields[sel], querySelectorAll: sel => lists[sel] || []})});

async function mock(t) {
  const server = createMockServer({log() {}, delayMs: 5, jobStepMs: 1});
  await new Promise(r => server.listen(0, '127.0.0.1', r)); t.after(() => { server.closeAllConnections(); server.close(); });
  const base = `http://127.0.0.1:${server.address().port}`;
  return async (route, method = 'GET', body) => {
    const res = await fetch(base + '/api/' + route, {method, headers: {Authorization: 'Bearer demo', ...(body === undefined ? {} : {'Content-Type': 'application/json'})}, body: body === undefined ? undefined : JSON.stringify(body)});
    return {status: res.status, data: await res.json().catch(() => null)};
  };
}

test('each block sits between its markers and has the same copy keys in all four languages', () => {
  const p = rootPage('en');
  for (const id of IDS) {
    const a = html.indexOf(`// ---- Root feature: ${id} ----`), b = html.indexOf(`// ---- End root feature: ${id} ----`);
    assert.ok(a > 0 && b > a, id);
    const copy = p.P.ROOT_UI[id].copy, en = copy.en;
    assert.deepEqual(Object.keys(copy), LOCALES);
    for (const locale of LOCALES.slice(1)) {
      assert.deepEqual(Object.keys(copy[locale]), Object.keys(en), `${id} ${locale}`);
      for (const k of Object.keys(en)) {
        assert.ok(String(copy[locale][k]).trim(), `${id}.${locale}.${k}`);
        assert.equal(placeholders(copy[locale][k]), placeholders(en[k]), `${id}.${locale}.${k}`);
      }
    }
  }
});

test('every block is drawn in every language', async () => {
  for (const lang of LOCALES) for (const id of IDS) {
    const p = await page(id, {}, {language: lang});
    const h = card(p, id);
    assert.ok(h.length > 100, `${lang} ${id}`);
    assert.doesNotMatch(h, /\{\w+\}/, `${lang} ${id}: placeholder left`);
  }
});

test('charge-current: shows the control and the limit, saves milliamps and scans', async () => {
  const p = await page('charge-current', {settings: {ma: 1200}, status: {control: '/sys/devices/platform/charger/chg1_current', format: 'hex', currentMa: 1200, scanned: 5, appliedMa: 1200, recheckS: 300}});
  const h = card(p, 'charge-current');
  assert.match(h, /value="1200"/);
  assert.ok(h.includes('/sys/devices/platform/charger/chg1_current'));
  assert.ok(h.includes('Set on the phone now: 1200 mA'));
  assert.ok(h.includes('checked every 5 minutes'));
  await p.ACT.rtCcSave(fakeCard({'[data-rt-cc]': {value: '900'}}));
  assert.deepEqual(plain(p.calls.at(-1)), ['root/charge-current', 'POST', {settings: {ma: 900}}]);
  await p.ACT.rtCcScan();
  assert.deepEqual(plain(p.calls.at(-1)), ['root/charge-current/scan', 'POST', {}]);
  assert.ok(card(await page('charge-current', {status: {scanned: 5, control: null}}), 'charge-current').includes('No charge current control was found'));
  assert.ok(card(await page('charge-current', {status: {scanned: 5, control: '/sys/x', currentMa: null}}), 'charge-current').includes('no limit'));
});

test('thermal-guard: lists modules to pick, shows heat pauses and posts the band', async () => {
  const p = await page('thermal-guard', {settings: {high: 44, low: 39, modules: ['jellyfin']},
    status: {tempC: 46.2, paused: ['jellyfin'], modules: [{id: 'jellyfin', name: 'Jellyfin'}, {id: 'immich', name: 'Immich'}]}});
  const h = card(p, 'thermal-guard');
  assert.ok(h.includes('Battery now: 46.2 °C'));
  assert.ok(h.includes('Paused because of heat: Jellyfin'));
  assert.match(h, /value="jellyfin" checked/);
  assert.match(h, /value="immich">/);
  await p.ACT.rtTgSave(fakeCard({'[data-rt-tg-high]': {value: '46'}, '[data-rt-tg-low]': {value: '41'}},
    {'[data-rt-tg-mod]': [{value: 'jellyfin', checked: false}, {value: 'immich', checked: true}]}));
  assert.deepEqual(plain(p.calls.at(-1)), ['root/thermal-guard', 'POST', {settings: {high: 46, low: 41, modules: ['immich']}}]);
  assert.ok(card(await page('thermal-guard', {}), 'thermal-guard').includes('No installed module runs a service yet.'));
});

test('wifi-watchdog: shows the last check and restarts, and posts failures and target', async () => {
  const p = await page('wifi-watchdog', {settings: {failures: 4, target: ''}, status: {health: 'unreachable', checked: 1700000000, restarts: 2, lastRestart: 1700000000, gateway: '192.168.1.1'}});
  const h = card(p, 'wifi-watchdog');
  assert.ok(h.includes('the router did not answer'));
  assert.ok(h.includes('Wi-Fi restarted 2 times'));
  assert.match(h, /placeholder="192.168.1.1"/);
  await p.ACT.rtWwSave(fakeCard({'[data-rt-ww-failures]': {value: '5'}, '[data-rt-ww-target]': {value: ' 1.1.1.1 '}}));
  assert.deepEqual(plain(p.calls.at(-1)), ['root/wifi-watchdog', 'POST', {settings: {failures: 5, target: '1.1.1.1'}}]);
  assert.ok(card(await page('wifi-watchdog', {}), 'wifi-watchdog').includes('The first check runs'));
});

test('zram: shows size, compression and RAM, offers the kernel\'s algorithms and saves', async () => {
  const p = await page('zram', {settings: {sizeMb: 2048, algorithm: 'lz4', swappiness: 60},
    status: {present: true, sizeMb: 2048, algorithm: 'lz4', algorithms: ['lzo', 'lzo-rle', 'lz4'], swappiness: 60, usedMb: 300, swapOn: true, memTotalMb: 3736, memAvailableMb: 1172, scanned: 5}});
  const h = card(p, 'zram');
  assert.ok(h.includes('Now: 2048 MB, lz4, 300 MB in use, swappiness 60'));
  assert.ok(h.includes('RAM: 1172 MB free of 3736 MB'));
  assert.match(h, /<option value="lz4" selected>lz4<\/option>/);
  assert.match(h, /<option value="">Leave as it is<\/option>/);
  await p.ACT.rtZSave(fakeCard({'[data-rt-z-size]': {value: '3072'}, '[data-rt-z-algo]': {value: 'lzo-rle'}, '[data-rt-z-swappiness]': {value: '-1'}}));
  assert.deepEqual(plain(p.calls.at(-1)), ['root/zram', 'POST', {settings: {sizeMb: 3072, algorithm: 'lzo-rle', swappiness: -1}}]);
  await p.ACT.rtZScan();
  assert.deepEqual(plain(p.calls.at(-1)), ['root/zram/scan', 'POST', {}]);
  assert.ok(card(await page('zram', {status: {scanned: 5, present: false}}), 'zram').includes('This phone has no zram device.'));
});

test('mock: the new features validate their settings and report status', async t => {
  const r = await mock(t);
  await r('root', 'POST', {enabled: true});
  const f = (await r('root')).data.features;
  for (const id of IDS) assert.ok(f[id], id);
  assert.deepEqual(Object.keys(f), ['keep-alive', 'ports', 'repeater-routing', 'disks', 'cpu', ...IDS, 'reboot', 'chroot']);

  for (const bad of [{ma: 50}, {ma: 7000}, {ma: 1.5}]) assert.equal((await r('root/charge-current', 'POST', {settings: bad})).status, 400, JSON.stringify(bad));
  const cc = (await r('root/charge-current', 'POST', {enabled: true, settings: {ma: 1500}})).data.features['charge-current'];
  assert.equal(cc.status.control, '/sys/devices/platform/charger/chg1_current'); assert.equal(cc.status.currentMa, 1500);

  for (const bad of [{high: 70}, {high: 42, low: 41}, {modules: ['Bad Id']}]) assert.equal((await r('root/thermal-guard', 'POST', {settings: bad})).status, 400, JSON.stringify(bad));
  const tg = (await r('root/thermal-guard', 'POST', {enabled: true, settings: {high: 40, low: 35, modules: ['x']}})).data.features['thermal-guard'];
  assert.equal(tg.status.tempC, 41.5); assert.deepEqual(tg.settings, {high: 40, low: 35, modules: ['x']});

  for (const bad of [{failures: 1}, {target: 'router.lan'}, {target: '1.2.3.256'}]) assert.equal((await r('root/wifi-watchdog', 'POST', {settings: bad})).status, 400, JSON.stringify(bad));
  const ww = (await r('root/wifi-watchdog', 'POST', {enabled: true, settings: {failures: 4, target: '1.1.1.1'}})).data.features['wifi-watchdog'];
  assert.equal(ww.status.health, 'up'); assert.equal(ww.status.threshold, 4);

  for (const bad of [{sizeMb: 64}, {swappiness: 300}, {algorithm: 'a b'}]) assert.equal((await r('root/zram', 'POST', {settings: bad})).status, 400, JSON.stringify(bad));
  assert.equal((await r('root/zram/scan', 'POST', {})).data.features.zram.status.present, true);
  const z = (await r('root/zram', 'POST', {enabled: true, settings: {sizeMb: 2048, algorithm: 'lz4', swappiness: 80}})).data.features.zram;
  assert.equal(z.status.sizeMb, 2048); assert.equal(z.status.algorithm, 'lz4'); assert.equal(z.status.swappiness, 80);
});

test('root-updates: names the feature and explains it in every language; the mock turns it on and off', async t => {
  for (const language of LOCALES) {
    const p = await page('root-updates', {status: {active: true}}, {language});
    const c = card(p, 'root-updates');
    assert.ok(c.length > 0, language);
    assert.ok(c.includes('class="hint"'), language);
  }
  const call = await mock(t);
  await call('root', 'POST', {enabled: true});
  let r = await call('root/root-updates', 'POST', {enabled: true});
  assert.equal(r.status, 200);
  assert.equal(r.data.features['root-updates'].enabled, true);
  assert.equal(r.data.features['root-updates'].status.active, true);
  r = await call('root/root-updates', 'POST', {enabled: false});
  assert.equal(r.data.features['root-updates'].status.active, false);
});
