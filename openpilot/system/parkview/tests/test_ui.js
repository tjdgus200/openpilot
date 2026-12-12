// Minimal DOM + network fixtures for the static parked-view client. No vehicle or API server used.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const appPath = path.resolve(__dirname, '../static/app.js');
const source = fs.readFileSync(appPath, 'utf8');
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function until(check, label, timeout = 1200) {
  const start = Date.now();
  while (!check()) { if (Date.now() - start > timeout) throw new Error(`timeout waiting for ${label}`); await pause(5); }
}
function element(id = '') {
  const listeners = {};
  const classes = new Set();
  return {
    id, hidden: false, disabled: false, textContent: '', innerHTML: '', value: '', dataset: {}, attributes: {}, children: [], listeners,
    classList: { add: (x) => classes.add(x), remove: (x) => classes.delete(x), toggle: (x, force) => { const on = force === undefined ? !classes.has(x) : force; on ? classes.add(x) : classes.delete(x); return on; }, contains: (x) => classes.has(x) },
    addEventListener: (type, fn) => { (listeners[type] ||= []).push(fn); },
    setAttribute(key, value) { this.attributes[key] = value; },
    removeAttribute(key) { delete this.attributes[key]; },
    append(...nodes) { this.children.push(...nodes); }, replaceChildren(...nodes) { this.children = nodes; },
    querySelector(selector) { return selector === 'button' ? this.button : null; },
    click() { for (const fn of listeners.click || []) fn({ currentTarget: this, preventDefault() {} }); },
    emit(type, event = {}) { for (const fn of listeners[type] || []) fn({ currentTarget: this, preventDefault() {}, ...event }); }
  };
}
function makeEnv(route) {
  const ids = new Map();
  const get = (id) => { if (!ids.has(id)) ids.set(id, element(id)); return ids.get(id); };
  const tabsRoot = element('tabs'); const cameras = ['road', 'driver'].map((camera) => { const e = element(camera); e.dataset.camera = camera; return e; });
  const documentListeners = {}; const windowListeners = {};
  const document = {
    hidden: false,
    getElementById: get,
    querySelector: (selector) => selector === '.tabs' ? tabsRoot : null,
    querySelectorAll: (selector) => selector === '.camera-button' ? cameras : [],
    createElement: (tag) => element(tag),
    addEventListener: (type, fn) => { (documentListeners[type] ||= []).push(fn); }
  };
  const calls = []; const beaconCalls = [];
  const fetch = async (url, options = {}) => {
    calls.push({ url: String(url), options });
    return route(String(url), options, calls.length);
  };
  const context = {
    document, window: { addEventListener: (type, fn) => { (windowListeners[type] ||= []).push(fn); } },
    location: { hash: '', pathname: '/', search: '' }, history: { replaceState() {} },
    URL: { createObjectURL: () => `blob:fixture-${Math.random()}`, revokeObjectURL() {} },
    Blob, AbortController, URLSearchParams, fetch, console,
    navigator: { sendBeacon: (url, body) => { beaconCalls.push({ url, body }); return true; } },
    setTimeout, clearTimeout, Date, Math,
    setInterval: () => 0, clearInterval: () => {}
  };
  vm.runInNewContext(source, context, { filename: appPath });
  return { get, cameras, document, documentListeners, windowListeners, calls, beaconCalls };
}
const json = (data, status = 200) => ({ status, ok: status >= 200 && status < 300, json: async () => data });
const image = () => ({ status: 200, ok: true, blob: async () => new Blob(['fixture-jpeg']) });
const lowPowerStatus = () => json({ parked: true, mode: 'low_power', groups: [] });

async function testLowPowerFramesAndLostView() {
  const responses = [ { status: 204, ok: false }, image(), { status: 409, ok: false } ];
  let frameCount = 0;
  const env = makeEnv((url) => {
    if (url === '/api/status') return lowPowerStatus();
    if (url === '/api/view') return json({ view: 'opaque-fixture-view' });
    if (url.startsWith('/api/frame')) return Promise.resolve(responses[frameCount++]);
    throw new Error(`unexpected ${url}`);
  });
  await until(() => env.get('statusUpdated').textContent === '방금 확인', 'initial status');
  env.get('streamToggle').click();
  await until(() => frameCount >= 1, 'first frame request');
  assert.match(env.get('streamStatus').textContent, /카메라 준비/);
  assert.equal(env.get('frame').hidden, true, '204 warming state has no retained image');
  await until(() => frameCount >= 2, 'second frame request', 1500);
  assert.equal(env.get('frame').hidden, false, '200 response displays a frame');
  await until(() => frameCount >= 3, 'lost-view response', 1500);
  assert.equal(env.get('streamToggle').textContent, '영상 시작', '409 ends the view');
  assert.ok(env.beaconCalls.some((call) => call.url === '/api/stop'), 'stop endpoint receives view close');
}
async function testTabChangeAbortsSlowFrame() {
  let releaseFrame; let frameSignal;
  const env = makeEnv((url, options) => {
    if (url === '/api/status?details=1') return lowPowerStatus();
    if (url === '/api/status') return lowPowerStatus();
    if (url === '/api/view') return json({ view: 'slow-view' });
    if (url.startsWith('/api/frame')) { frameSignal = options.signal; return new Promise((resolve, reject) => { releaseFrame = resolve; options.signal.addEventListener('abort', () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' }))); }); }
    throw new Error(`unexpected ${url}`);
  });
  await until(() => env.get('statusUpdated').textContent === '방금 확인', 'initial status');
  env.get('streamToggle').click(); await until(() => frameSignal, 'slow frame');
  env.get('tab-status').click();
  assert.ok(env.calls.some((call) => call.url === '/api/status?details=1'));
  assert.equal(frameSignal.aborted, true, 'tab change aborts the outstanding frame request');
  assert.equal(env.get('streamToggle').textContent, '영상 시작');
  if (releaseFrame) releaseFrame(image());
}
async function testVisibilityChangeAbortsFrame() {
  let signal;
  const env = makeEnv((url, options) => {
    if (url === '/api/status') return lowPowerStatus();
    if (url === '/api/view') return json({ view: 'hidden-view' });
    if (url.startsWith('/api/frame')) return new Promise((resolve, reject) => { signal = options.signal; options.signal.addEventListener('abort', () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' }))); });
    throw new Error(`unexpected ${url}`);
  });
  await until(() => env.get('statusUpdated').textContent === '방금 확인', 'initial status');
  env.get('streamToggle').click(); await until(() => signal, 'frame before hide');
  env.document.hidden = true; for (const listener of env.documentListeners.visibilitychange || []) listener();
  assert.equal(signal.aborted, true, 'visibility change aborts the outstanding frame request');
  assert.equal(env.get('frame').hidden, true, 'hidden tab clears frame');
}
async function testFrameRequestTimeout() {
  const env = makeEnv((url, options) => {
    if (url === '/api/status') return lowPowerStatus();
    if (url === '/api/view') return json({ view: 'timeout-view' });
    if (url.startsWith('/api/frame')) return new Promise((resolve, reject) => options.signal.addEventListener('abort', () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' }))));
    throw new Error(`unexpected ${url}`);
  });
  await until(() => env.get('statusUpdated').textContent === '방금 확인', 'initial status');
  env.get('streamToggle').click();
  await until(() => env.calls.some((call) => call.url.startsWith('/api/frame')), 'frame request');
  await until(() => env.get('streamToggle').textContent === '영상 시작', 'frame timeout stop', 6200);
  assert.match(env.get('streamStatus').textContent, /끊겼습니다/);
}

(async () => {
  await testLowPowerFramesAndLostView();
  await testTabChangeAbortsSlowFrame();
  await testVisibilityChangeAbortsFrame();
  await testFrameRequestTimeout();
  console.log('PASS: low-power Park, frame warm-up and display, denied view, details tab, background tab, frame timeout.');
})().catch((error) => { console.error(error); process.exitCode = 1; });
