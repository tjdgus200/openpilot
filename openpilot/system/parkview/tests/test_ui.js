// Minimal DOM + network fixtures for the static parked-view client. No vehicle or API server used.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const appPath = path.resolve(__dirname, '../static/app.js');
const source = fs.readFileSync(appPath, 'utf8');
const html = fs.readFileSync(path.resolve(__dirname, '../static/index.html'), 'utf8');
const environments = [];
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
  const tabsRoot = element('tabs'); const cameras = ['road', 'wide', 'driver'].map((camera) => { const e = element(camera); e.dataset.camera = camera; return e; });
  const documentListeners = {}; const windowListeners = {};
  const document = {
    hidden: false,
    fullscreenElement: null,
    getElementById: get,
    querySelector: (selector) => selector === '.tabs' ? tabsRoot : null,
    querySelectorAll: (selector) => selector === '.camera-button' ? cameras : [],
    createElement: (tag) => element(tag),
    addEventListener: (type, fn) => { (documentListeners[type] ||= []).push(fn); }
  };
  const fullscreenChange = () => { for (const fn of documentListeners.fullscreenchange || []) fn(); };
  get('panel-live').requestFullscreen = async function() { document.fullscreenElement = this; fullscreenChange(); };
  document.exitFullscreen = async () => { document.fullscreenElement = null; fullscreenChange(); };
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
  const env = { get, cameras, document, documentListeners, windowListeners, calls, beaconCalls,
    cleanup() {
      document.hidden = true;
      for (const listener of documentListeners.visibilitychange || []) listener();
      for (const listener of windowListeners.pagehide || []) listener();
    } };
  environments.push(env);
  return env;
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
async function testTransientFetchErrorClearsAndRetries() {
  let count = 0;
  const env = makeEnv((url) => {
    if (url === '/api/status') return lowPowerStatus();
    if (url === '/api/view') return json({ view: 'transient-view' });
    if (url.startsWith('/api/frame')) {
      count++;
      if (count === 1) return image();
      if (count === 2) return Promise.reject(new Error('temporary network error'));
      return image();
    }
    throw new Error(`unexpected ${url}`);
  });
  await until(() => env.get('statusUpdated').textContent === '방금 확인', 'initial status');
  env.get('streamToggle').click();
  await until(() => count >= 1, 'first image');
  await until(() => count >= 2, 'temporary fetch error', 1500);
  assert.equal(env.get('frame').hidden, true, 'failed request immediately clears previous pixels');
  await until(() => count >= 3, 'retry after temporary error', 1500);
  assert.equal(env.get('streamToggle').textContent, '영상 종료', 'transient fetch error keeps authorized view active');
  assert.equal(env.get('frame').hidden, false, 'retry displays a fresh frame');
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
  let requests = 0;
  const env = makeEnv((url, options) => {
    if (url === '/api/status') return lowPowerStatus();
    if (url === '/api/view') return json({ view: 'timeout-view' });
    if (url.startsWith('/api/frame')) { requests++; return new Promise((resolve, reject) => options.signal.addEventListener('abort', () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' })))); }
    throw new Error(`unexpected ${url}`);
  });
  await until(() => env.get('statusUpdated').textContent === '방금 확인', 'initial status');
  env.get('streamToggle').click();
  await until(() => env.calls.some((call) => call.url.startsWith('/api/frame')), 'frame request');
  await until(() => requests >= 2, 'retry after frame timeout', 6200);
  assert.equal(env.get('streamToggle').textContent, '영상 종료', 'timeout retries within the existing view');
  assert.equal(env.get('frame').hidden, true, 'timeout does not retain prior pixels');
}
async function testStatusRowsRetainedAsHistoricalOnNetworkError() {
  let fail = false; let unauthorized = false;
  const env = makeEnv((url) => {
    if (url === '/api/status') {
      if (unauthorized) return json({}, 401);
      if (fail) return Promise.reject(new Error('offline'));
      return json({ parked: true, mode: 'low_power', groups: [{ title: '주행 정보', items: [{ label: '속도', value: '0 km/h' }] }] });
    }
    throw new Error(`unexpected ${url}`);
  });
  await until(() => env.get('statusUpdated').textContent === '방금 확인', 'initial status');
  env.get('pairing').hidden = true;
  const rows = env.get('statusGroups').children;
  assert.equal(rows.length, 1);
  fail = true; env.get('refreshStatus').click();
  await until(() => env.get('statusUpdated').textContent.includes('이전 값'), 'historical status marker');
  assert.equal(env.get('statusGroups').children, rows, 'last known status rows remain visible');
  assert.equal(env.get('statusGroups').classList.contains('is-historical'), true);
  assert.match(env.get('modeTitle').textContent, /상태 확인 불가/);
  unauthorized = true; env.get('refreshStatus').click();
  await until(() => env.get('pairing').hidden === false, 'unpair response');
  assert.equal(env.get('statusGroups').children[0].className, 'status-empty', 'true unpair clears retained status rows');
}
async function testThermalTelemetryPresentation() {
  const env = makeEnv((url) => url === '/api/status' ? json({ parked: true, mode: 'low_power', groups: [
    { title: '공조·열관리', items: [
      { label: '배터리 냉각수 In', value: '0.0 °C' },
      { label: '배터리 냉각수 Out', value: null },
      { label: '실내 공조 상태 추정', value: '꺼짐' },
      { label: '실내 온도 추정', value: '21.5 °C' },
      { label: '공기 유입 모드 추정', value: '내기 순환' },
      { label: '송풍 목표 원시 카운트', value: '512' },
      { label: '송풍 실제 원시 카운트', value: '508' },
      { label: '공조 제어기 전압 추정', value: '12.4 V' },
      { label: '압축기 운전 상태 추정', value: '가동' },
      { label: '실내 공조 소비전력', value: 'PV5 신호 미확인' }
    ] }
  ] }) : Promise.reject(new Error(`unexpected ${url}`)));
  await until(() => env.get('statusUpdated').textContent === '방금 확인', 'thermal telemetry status');
  const group = env.get('statusGroups').children[0];
  const rendered = group.children.slice(1).map((row) => row.children.map((cell) => cell.textContent));
  assert.deepEqual(rendered, [
    ['배터리 냉각수 In', '0.0 °C'],
    ['배터리 냉각수 Out', '알 수 없음'],
    ['실내 공조 상태 추정', '꺼짐'],
    ['실내 온도 추정', '21.5 °C'],
    ['공기 유입 모드 추정', '내기 순환'],
    ['송풍 목표 원시 카운트', '512'],
    ['송풍 실제 원시 카운트', '508'],
    ['공조 제어기 전압 추정', '12.4 V'],
    ['압축기 운전 상태 추정', '가동'],
    ['실내 공조 소비전력', 'PV5 신호 미확인']
  ], 'zero remains distinct from unavailable telemetry');
}
async function testFullscreenLensSwitchAndExit() {
  const env = makeEnv((url) => {
    if (url === '/api/status') return lowPowerStatus();
    if (url === '/api/view') return json({ view: `view-${env.calls.filter((call) => call.url === '/api/view').length}` });
    if (url.startsWith('/api/frame')) return image();
    throw new Error(`unexpected ${url}`);
  });
  await until(() => env.get('statusUpdated').textContent === '방금 확인', 'initial status');
  env.get('streamToggle').click();
  await until(() => env.get('frame').hidden === false, 'first displayed frame');
  env.get('fullscreenToggle').click();
  await until(() => env.document.fullscreenElement === env.get('panel-live'), 'fullscreen entry');
  assert.equal(env.get('fullscreenToggle').textContent, '전체 화면 종료');
  env.cameras.find((button) => button.dataset.camera === 'wide').click();
  await until(() => env.calls.filter((call) => call.url === '/api/view').length === 2, 'wide camera open');
  const secondView = env.calls.filter((call) => call.url === '/api/view')[1];
  assert.equal(JSON.parse(secondView.options.body).camera, 'wide');
  assert.equal(env.document.fullscreenElement, env.get('panel-live'), 'lens switch keeps fullscreen active');
  await until(() => env.get('frame').hidden === false, 'fresh wide frame');
  assert.equal(env.get('frame').hidden, false, 'new camera produces a fresh frame');
  env.get('fullscreenToggle').click();
  await until(() => env.document.fullscreenElement === null, 'fullscreen exit');
  assert.equal(env.get('fullscreenToggle').textContent, '전체 화면');
}

(async () => {
  try {
    await testLowPowerFramesAndLostView();
    await testTransientFetchErrorClearsAndRetries();
    await testTabChangeAbortsSlowFrame();
    await testVisibilityChangeAbortsFrame();
    await testFrameRequestTimeout();
    await testStatusRowsRetainedAsHistoricalOnNetworkError();
    await testThermalTelemetryPresentation();
    await testFullscreenLensSwitchAndExit();
    console.log('PASS: low-power Park, frame warm-up and display, denied view, details tab, background tab, frame timeout.');
  } finally {
    environments.forEach((env) => env.cleanup());
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
