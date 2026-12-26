import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import { renderLibrary } from '../src/features/tools/model_library.js';
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.style = {}; this.events = {}; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
  addEventListener(name, callback) { this.events[name] = callback; }
  querySelector(selector) {
    return this.children.find(e => selector.startsWith('.')
      ? e.className?.split(' ').includes(selector.slice(1)) : e.tag === selector)
      || this.children.map(e => e.querySelector?.(selector)).find(Boolean);
  }
}
function setupDocument() {
  const elements = new Map();
  for (const id of ['externalModelLibrary', 'modelLibraryDialog', 'modelLibraryEditor',
    'modelLibraryTitle', 'btnCloseModelLibrary', 'egpuModelCard', 'egpuModelState', 'egpuModelAmount']) {
    elements.set(id, new Element('div'));
  }
  elements.get('egpuModelCard').hidden = true;
  globalThis.document = { getElementById: id => elements.get(id), createElement: tag => new Element(tag) };
  return { root: elements.get('externalModelLibrary'), editor: elements.get('modelLibraryEditor'), elements };
}
function summaryText(root) {
  return root.querySelector('.model-library__summary').children
    .filter(element => element.tag === 'p').map(element => element.textContent).join(' · ');
}
const data = { effective: 'n16', selected: 'flip-flop', reboot_required: true, models: [
  { id: 'n16', name: 'N16 Nav', noo: true, hidden: false, protected: true, egpu_bytes: 100, jetson_bytes: null },
  { id: 'flip-flop', name: 'Flip Flop', noo: false, hidden: false, protected: true, egpu_bytes: 200, jetson_bytes: 300 },
] };
test('internal changes leave the shared selection alone and survive inventory refresh', async t => {
  const old = { document: globalThis.document, postJson: globalThis.postJson };
  t.after(() => Object.assign(globalThis, old));
  const { root, editor } = setupDocument();
  const library = { ...data, internal: 'CD210', internal_models: { cd210: 'CD210', scarab: 'Scarab' },
    internal_effective: 'cd210', internal_selected: 'cd210' };
  let finish;
  globalThis.postJson = async (_, body) => {
    assert.deepEqual(body, { action: 'select_internal', model: 'scarab' });
    return new Promise(resolve => { finish = resolve; });
  };
  renderLibrary(library);
  const selects = () => editor.children.filter(x => x.tag === 'label').map(x => x.querySelector('select'));
  const [external, local] = selects();
  local.value = 'scarab';
  const saving = local.events.change();
  renderLibrary({ ...library, models: [...library.models, { id: 'other' }] });
  assert.ok(external.disabled && local.disabled);
  assert.equal(selects()[1], local);
  finish({ library: { ...library, internal_selected: 'scarab' } });
  await saving;
  assert.deepEqual(selects().map(x => x.value), ['flip-flop', 'scarab']);
  assert.match(summaryText(root), /Internal boot choice · CD210.*Saved internal model · Scarab/);
});
test('K-model Nav is an independent NOO internal choice', t => {
  const old = globalThis.document;
  t.after(() => { globalThis.document = old; });
  const { editor } = setupDocument();
  renderLibrary({ ...data, internal: 'CD210', internal_models: { cd210: 'CD210', 'k-model': 'K-model Nav' },
    internal_selected: 'k-model', internal_noo: ['k-model'] });
  const [external, local] = editor.children.filter(x => x.tag === 'label').map(x => x.querySelector('select'));
  assert.equal(local.value, 'k-model');
  assert.equal(external.value, 'flip-flop');
  assert.deepEqual(local.children.map(x => x.textContent), ['CD210', 'K-model Nav · NOO supported']);
});
test('model choice distinguishes current/pending/NOO and preserves in-flight choice across polls', t => {
  const old = globalThis.document;
  t.after(() => { globalThis.document = old; });
  const { root, editor, elements } = setupDocument();
  renderLibrary(data);
  const select = editor.querySelector('select');
  assert.equal(select.value, 'flip-flop');
  assert.deepEqual(select.children.map(x => x.value), ['n16', 'flip-flop']);
  assert.match(select.children[0].textContent, /NOO supported/);
  assert.match(select.children[1].textContent, /NOO not supported/);
  assert.match(summaryText(root), /External boot choice · N16/);
  assert.equal(root.querySelector('strong').textContent, 'Saved external model · Flip Flop');
  assert.equal(root.querySelector('select'), undefined);
  assert.equal(root.querySelector('button').textContent, 'Change model');
  assert.equal(root.children.length, 2);
  root.querySelector('button').events.click();
  assert.equal(elements.get('modelLibraryDialog').open, true);
  elements.get('btnCloseModelLibrary').events.click();
  assert.equal(elements.get('modelLibraryDialog').open, false);
  assert.equal(root.children.some(x => x.className === 'model-library__row'), false);
  select.value = 'n16';
  select.disabled = true;
  renderLibrary({ ...data, jetson_inventory_fresh: true });
  assert.equal(editor.querySelector('select').value, 'n16');
  renderLibrary(data, true);
  assert.equal(editor.querySelector('select').value, 'flip-flop');
});

test('selection alone saves next boot and exposes no deletion action', async t => {
  const old = { document: globalThis.document, postJson: globalThis.postJson };
  t.after(() => Object.assign(globalThis, old));
  const { root, editor, elements } = setupDocument();
  const calls = [];
  globalThis.postJson = async (url, body) => { calls.push({url, body}); return {library: {...data, selected: body.model}}; };
  renderLibrary(data, true);
  const select = editor.querySelector('select');
  select.value = 'n16';
  await select.events.change();
  assert.deepEqual(calls, [{url: '/api/egpu/model/library', body: {action:'select',model:'n16'}}]);
  assert.equal(root.querySelector('button').textContent, 'Change model');
  assert.equal(editor.querySelector('select').value, 'n16');
});

test('distinguish the PV5 HUD Springbock choice from stock and keep its model ID', async t => {
  const old = { document: globalThis.document, postJson: globalThis.postJson };
  t.after(() => Object.assign(globalThis, old));
  const { root, editor } = setupDocument();
  const catalog = JSON.parse(readFileSync(new URL('../../../modeld/model_catalog/catalog.json', import.meta.url), 'utf8'));
  const models = ['springbock', 'springbok'].map(id => ({ id, name: catalog[id].name, noo: false }));
  const library = { ...data, models: [...data.models, ...models], live_switch_models: ['springbok'] };
  globalThis.postJson = async (url, body) => {
    assert.equal(url, '/api/egpu/model/library');
    assert.deepEqual(body, { action: 'select', model: 'springbok' });
    return { library: { ...library, selected: body.model } };
  };
  renderLibrary(library, true);
  const select = editor.querySelector('select');
  assert.deepEqual(select.children.slice(-2).map(option => [option.value, option.textContent]), [
    ['springbock', 'Springbock · NOO not supported'],
    ['springbok', 'Springbock · PV5 HUD (Springbok) · NOO not supported · Live switch'],
  ]);
  select.value = 'springbok';
  await select.events.change();
  assert.equal(root.querySelector('strong').textContent, 'Saved external model · Springbock · PV5 HUD (Springbok)');
});

test('failed selection restores the saved choice', async t => {
  const old = { document: globalThis.document, postJson: globalThis.postJson };
  t.after(() => Object.assign(globalThis, old));
  const { root, editor, elements } = setupDocument();
  globalThis.postJson = async () => { throw new Error('offline'); };
  renderLibrary(data, true);
  const select = editor.querySelector('select');
  select.value = 'n16';
  await select.events.change();
  assert.equal(editor.querySelector('select').value, 'flip-flop');
  assert.ok(!editor.querySelector('select').disabled);
});


test('status updates preserve the open dialog and focused selection across inventory polls', t => {
  const old = globalThis.document;
  t.after(() => { globalThis.document = old; });
  const { root, editor, elements } = setupDocument();
  const card = elements.get('egpuModelCard');
  card.hidden = false;
  card.dataset.state = 'downloading';
  elements.get('egpuModelState').textContent = 'Downloading';
  elements.get('egpuModelAmount').textContent = '25%';
  renderLibrary({ ...data, selected: 'n16', reboot_required: false });
  root.querySelector('button').events.click();
  const button = root.querySelector('button');
  const select = editor.querySelector('select');
  assert.equal(summaryText(root), 'Downloading · 25%');
  card.dataset.state = 'error';
  elements.get('egpuModelState').textContent = 'eGPU unavailable';
  elements.get('egpuModelAmount').textContent = '';
  renderLibrary({ ...data, selected: 'n16', reboot_required: false, jetson_inventory_fresh: true });
  assert.equal(editor.querySelector('select'), select);
  assert.equal(root.querySelector('button'), button);
  assert.equal(elements.get('modelLibraryDialog').open, true);
  assert.notEqual(root.dataset.state, 'error');
  assert.equal(summaryText(root), 'eGPU unavailable');
});

test('warn before switching to v8, restore on cancel and mark the saved model', async t => {
  const old = { document: globalThis.document, window: globalThis.window, postJson: globalThis.postJson };
  t.after(() => Object.assign(globalThis, old));
  const { root, editor } = setupDocument();
  const model = { id: 'springbock-noo-v8', name: 'Springbock NOO v8', noo: true };
  const library = { ...data, models: [...data.models, model] };
  const calls = [];
  let accept = false;
  globalThis.window = { confirm(message) {
    assert.match(message, /Caution.*Experimental Jetson.*parked/s);
    return accept;
  } };
  globalThis.postJson = async (_, body) => {
    calls.push(body);
    return { library: { ...library, selected: model.id } };
  };
  renderLibrary(library);
  const select = editor.querySelector('select');
  assert.match(select.children.at(-1).textContent, /⚠ Caution/);
  select.value = model.id;
  await select.events.change();
  assert.equal(select.value, data.selected);
  assert.deepEqual(calls, []);
  accept = true;
  select.value = model.id;
  await select.events.change();
  assert.deepEqual(calls, [{ action: 'select', model: model.id }]);
  assert.match(root.querySelector('strong').textContent, /⚠ Caution/);
  assert.ok(editor.children.some(e => e.textContent?.includes('Experimental Jetson')));
  assertModelCard(editor);
});

function assertModelCard(editor) {
  const metadata = JSON.parse(readFileSync(new URL('../../../modeld/parallax/heads/model_card.json', import.meta.url), 'utf8'));
  const card = editor.querySelector('details');
  assert.ok(card.querySelector('summary').textContent.includes(metadata.name + ' · ' + metadata.id));
  assert.deepEqual(metadata.sections.map(section => section.title), ['watch for']);
  assert.deepEqual(metadata.sections[0].items, ['May change lanes or turn by itself', 'Takes the exit from a wrong lane', 'Highway lane wander', 'Still does not stop for walkers']);
  assert.match(card.querySelector('summary').textContent, /Training changes/);
  assert.equal(card.children.length, 2);
  assert.match(card.children[1].textContent, /additional recent drives and driver takeovers/);
  assert.match(card.children[1].textContent, /Parallax without a map/);
  assert.ok(editor.children.some(e => e.textContent?.includes('wrong lane')));
  assert.ok(editor.children.some(e => e.textContent?.includes('pedestrians')));
}

test('show the card for standard Springbock only inside the model editor and clear it after switching', () => {
  const { root, editor } = setupDocument();
  const models = [...data.models, { id: 'springbock', name: 'Springbock', noo: false }];
  renderLibrary({ ...data, models, selected: 'springbock' });
  assertModelCard(editor);
  assert.equal(root.querySelector('details'), undefined);
  renderLibrary({ ...data, models });
  assert.equal(editor.querySelector('details'), undefined);
});

const liveData = {
  ...data, reboot_required: false, live_switch_models: ['n16', 'flip-flop'],
  internal_models: { cd210: 'CD210' }, internal: 'CD210', internal_selected: 'cd210',
};

test('live status tracks the running model through external, internal, validation and external handoff', t => {
  const old = globalThis.document;
  t.after(() => { globalThis.document = old; });
  const { root, editor } = setupDocument();
  function poll(state, active, backend, reason) {
    renderLibrary({ ...liveData, live_switch: { target: 'flip-flop', state, active, backend, reason } });
    return editor.querySelector('.model-library__live-status').textContent;
  }
  assert.match(poll('requested', 'n16', 'jetson'), /Switch requested.*In use · Jetson N16 Nav/s);
  assert.equal(root.querySelector('strong').textContent, 'Saved external model · Flip Flop');
  assert.match(editor.querySelector('select').children[1].textContent, /Live switch/);
  const select = editor.querySelector('select');
  assert.match(poll('waiting_control', 'n16', 'jetson'), /confirmed disengaged.*In use · Jetson N16 Nav/s);
  assert.match(poll('internal', 'cd210', 'internal'), /Switched to.*In use · Internal model CD210/s);
  assert.match(poll('loading', 'cd210', 'internal'), /preparing.*In use · Internal model CD210/s);
  assert.match(poll('ready', 'cd210', 'internal'), /checks passed.*In use · Internal model CD210/s);
  assert.match(poll('active', 'flip-flop', 'jetson'), /switch complete.*In use · Jetson Flip Flop/s);
  assert.equal(editor.querySelector('select'), select);
  assert.doesNotMatch(summaryText(root), /restart|reboot/i);
});

test('Jetson SSD progress updates the summary and dialog without rebuilding the picker', t => {
  const old = globalThis.document;
  t.after(() => { globalThis.document = old; });
  const { root, editor } = setupDocument();
  renderLibrary(liveData);
  const select = editor.querySelector('select');
  const status = editor.querySelector('.model-library__live-status');
  assert.equal(status.hidden, true);

  const states = {
    checking: 'Checking files', downloading: 'Downloading a model file', sending: 'Sending a model file over USB',
    space: 'Insufficient SSD space', busy: 'Waiting for Jetson to finish another task', error: 'File preparation failed',
    ready: 'File check complete', waiting: 'Waiting to prepare files',
  };
  for (const [state, explanation] of Object.entries(states)) {
    const ready = state === 'waiting' ? 0 : state === 'ready' ? 9 : 3;
    renderLibrary({ ...liveData, jetson_ssd: { ready, total: 9, state } });
    const progress = `Jetson SSD · ${ready}/9 ONNX model files stored · ${explanation}`;
    assert.equal(summaryText(root).includes(progress), true);
    assert.equal(status.textContent.split('\n')[0], progress);
    assert.match(status.textContent, /one model at a time.*first load may take time/);
    assert.equal(status.hidden, false);
    assert.equal(editor.querySelector('select'), select);
  }

  for (const ssd of [undefined, null, { ready: 3, total: 9 }, { ready: 3, total: 9, state: 'unknown' },
    { ready: '3', total: 9, state: 'ready' }, { ready: -1, total: 9, state: 'checking' },
    { ready: 10, total: 9, state: 'ready' }, { ready: 1.5, total: 9, state: 'checking' },
    { ready: 0, total: 0, state: 'waiting' }]) {
    renderLibrary({ ...liveData, jetson_ssd: { ready: 3, total: 9, state: 'sending' } });
    renderLibrary({ ...liveData, jetson_ssd: ssd });
    assert.doesNotMatch(summaryText(root), /Jetson SSD/);
    assert.equal(status.textContent, '');
    assert.equal(status.hidden, true);
    assert.equal(editor.querySelector('select'), select);
  }
});

test('live POST reports its state and retry submits the same selected model', async t => {
  const old = { document: globalThis.document, postJson: globalThis.postJson, showAppToast: globalThis.showAppToast };
  t.after(() => Object.assign(globalThis, old));
  const { root, editor } = setupDocument();
  const requests = [];
  const toasts = [];
  globalThis.showAppToast = message => toasts.push(message);
  globalThis.postJson = async (_, body) => {
    requests.push(body);
    return { library: { ...liveData, live_switch: { target: body.model, state: 'requested' } } };
  };
  renderLibrary({ ...liveData, selected: 'n16' });
  const select = editor.querySelector('select');
  select.value = 'flip-flop';
  await select.events.change();
  assert.equal(toasts[0], 'Switch requested');
  assert.doesNotMatch(summaryText(root), /In use/);
  renderLibrary({ ...liveData, live_switch: {
    target: 'flip-flop', state: 'failed', reason: 'validation', active: 'cd210', backend: 'internal',
  } });
  const retry = editor.querySelector('.model-library__live-retry');
  assert.equal(retry.hidden, false);
  assert.match(summaryText(root), /In use · Internal model CD210.*inference checks failed/);
  await retry.events.click();
  assert.deepEqual(requests, [{ action: 'select', model: 'flip-flop' }, { action: 'select', model: 'flip-flop' }]);
  assert.equal(editor.querySelector('.model-library__live-retry').hidden, true);
});

test('not cached and unsupported paths retain reboot guidance without guessing the running model', t => {
  const old = globalThis.document;
  t.after(() => { globalThis.document = old; });
  const { root, editor } = setupDocument();
  renderLibrary({ ...liveData, live_switch: { target: 'flip-flop', state: 'failed', reason: 'not_cached' } });
  assert.match(summaryText(root), /missing from the SSD.*Reboot/);
  renderLibrary({ ...liveData, live_switch: { target: 'flip-flop', state: 'waiting_ssd' } });
  assert.match(summaryText(root), /offroad.*automatic retry/i);
  assert.doesNotMatch(summaryText(root), /reboot|restart/i);
  assert.doesNotMatch(summaryText(root), /In use/);
  assert.equal(editor.querySelector('.model-library__live-retry').hidden, true);
  renderLibrary({ ...data, live_switch: { target: 'flip-flop', state: 'unsupported' } });
  assert.match(summaryText(root), /Live switching unavailable.*Apply after restart/);
  renderLibrary({ ...data, live_switch: { target: 'n16', state: 'active', active: 'n16', backend: 'jetson' } });
  assert.doesNotMatch(summaryText(root), /switch complete|In use/);
  assert.match(summaryText(root), /Apply after restart/);
});

test('Korean translations display live status, confirmed model and failure reason', t => {
  const old = { document: globalThis.document, getUIText: globalThis.getUIText };
  t.after(() => Object.assign(globalThis, old));
  let strings;
  const translation = readFileSync(new URL('../js/translations/ko.js', import.meta.url), 'utf8');
  runInNewContext(translation, { window: { CarrotTranslations: { register(lang, pack) {
    assert.equal(lang, 'ko');
    strings = pack.strings;
  } } } });
  globalThis.getUIText = (key, fallback) => strings[key] ?? fallback;
  const { root, editor } = setupDocument();
  renderLibrary({ ...liveData, live_switch: {
    target: 'flip-flop', state: 'failed', reason: 'load_failed', active: 'cd210', backend: 'internal',
  } });
  assert.match(root.querySelector('strong').textContent, /저장한 외부 모델.*Flip Flop/);
  assert.match(summaryText(root), /사용 중 · 내부 모델 CD210.*Jetson에서 모델을 불러오지 못했습니다/);
  assert.match(editor.querySelector('select').children[1].textContent, /재부팅 없이 전환/);
  renderLibrary({ ...liveData, switch_pending: true, live_switch: {
    target: 'flip-flop', state: 'failed', reason: 'load_failed', active: 'cd210', backend: 'internal',
  } });
  assert.match(editor.querySelector('.model-library__live-status').textContent,
    /마지막 선택을 저장했습니다.*P단.*주행 보조.*자동으로 다시 시도합니다.*Jetson에서 모델을 불러오지 못했습니다.*사용 중 · 내부 모델 CD210/s);
  renderLibrary({ ...liveData, live_switch: { target: 'flip-flop', state: 'waiting_control', deferred: true } });
  assert.match(editor.querySelector('.model-library__live-status').textContent, /P단 완전 정차와 주행 보조 해제 확인 대기 중/);
  renderLibrary({ ...liveData, jetson_ssd: { ready: 3, total: 9, state: 'sending' } });
  const ssdProgress = 'Jetson SSD에 모델 파일(ONNX) 3개 저장됨 · 전체 9개 · USB로 모델 파일 전송 중';
  assert.ok(summaryText(root).includes(ssdProgress));
  const dialogStatus = editor.querySelector('.model-library__live-status').textContent;
  assert.equal(dialogStatus.split('\n')[0], ssdProgress);
  assert.match(dialogStatus, /한 번에 모델 하나를 실행합니다.*처음 불러올 때 엔진 준비에 시간이 걸릴 수 있습니다/);
});

test('latest choice can be saved during a failed update and waits for safe automatic retry', async t => {
  const old = { document: globalThis.document, postJson: globalThis.postJson, showAppToast: globalThis.showAppToast };
  t.after(() => Object.assign(globalThis, old));
  const { root, editor, elements } = setupDocument();
  const models = [...liveData.models, { id: 'impala', name: 'Impala' },
    { id: 'springbok', name: 'Springbock · PV5 HUD (Springbok)' }];
  const library = { ...liveData, models, selected: 'n16', live_switch_models: [] };
  const card = elements.get('egpuModelCard');
  card.hidden = false;
  card.dataset.state = 'error';
  elements.get('egpuModelState').textContent = 'Jetson update failed';
  const requests = [];
  const toasts = [];
  globalThis.showAppToast = message => toasts.push(message);
  globalThis.postJson = async (_, body) => {
    requests.push(body);
    return { library: { ...library, selected: body.model, switch_pending: true, reboot_required: true,
      live_switch: { target: 'impala', state: 'failed', reason: 'disconnected' } } };
  };
  renderLibrary(library);
  for (const model of ['impala', 'springbok']) {
    const select = editor.querySelector('select');
    assert.ok(!select.disabled);
    select.value = model;
    await select.events.change();
  }
  assert.deepEqual(requests.map(({ model }) => model), ['impala', 'springbok']);
  assert.deepEqual(toasts, Array(2).fill('Latest choice saved. Automatically retries when Jetson is ready, stopped in Park with driving assist off.'));
  assert.match(root.querySelector('strong').textContent, /^Saved external model · Springbock/);
  assert.match(summaryText(root), /Latest choice saved.*Jetson update failed/);
  assert.doesNotMatch(summaryText(root), /Switch failed|In use|This boot|restart/i);
  assert.match(editor.querySelector('.model-library__live-status').textContent, /Automatically retries/);
  assert.equal(editor.querySelector('select').value, 'springbok');
  assert.equal(editor.querySelector('.model-library__live-retry').hidden, true);
  renderLibrary({ ...library, selected: 'springbok', reboot_required: true });
  assert.match(summaryText(root), /External boot choice · N16 Nav · Apply after restart/);
});

test('summary separates internal boot fallback, saved choices and Jetson rollback', t => {
  const old = globalThis.document;
  t.after(() => { globalThis.document = old; });
  const { root, editor, elements } = setupDocument();
  const card = elements.get('egpuModelCard');
  card.hidden = false;
  card.dataset.state = 'error';
  elements.get('egpuModelState').textContent = 'Jetson rolled back the update';
  renderLibrary({ ...data, models: [...data.models, { id: 'impala', name: 'Impala' }],
    selected: 'impala', switch_pending: true, internal: 'CD210', internal_failed: true,
    internal_models: { cd210: 'CD210', scarab: 'Scarab' }, internal_selected: 'scarab' });
  const list = root.querySelector('.model-library__summary');
  assert.equal(root.querySelector('strong').textContent, 'Saved external model · Impala');
  const lines = list.children.filter(e => e.tag === 'p' && !e.hidden).map(e => e.textContent);
  assert.ok(lines.includes('Internal model failed to start. Boot fallback · CD210'));
  assert.ok(lines.includes('Saved internal model · Scarab'));
  assert.ok(lines.includes('Running model unconfirmed'));
  assert.ok(lines.includes('Jetson rolled back the update'));
  assert.ok(lines.some(line => line.includes('Park')));
  assert.ok(lines.every(line => !line.includes('→') && !line.includes('In use')));
  assert.notEqual(root.dataset.state, 'error');
  assert.ok(editor.children.some(e => e.textContent === 'Internal model failed to start. Boot fallback · CD210'));
  assert.ok(editor.children.some(e => e.textContent === 'Saved. Restart comma to apply.'));
});

test('known internal failure details are localized and unknown backend values stay generic', t => {
  const old = globalThis.document;
  t.after(() => { globalThis.document = old; });
  const { root, editor } = setupDocument();
  const failure = { ...data, internal: 'CD210', internal_failed: true, internal_failed_model: 'scarab',
    internal_models: { cd210: 'CD210', scarab: 'Scarab' }, internal_selected: 'scarab' };
  renderLibrary({ ...failure, internal_failure_reason: 'compile' });
  assert.match(summaryText(root), /Internal model failed to start.*Scarab.*Boot fallback · CD210/);
  assert.ok(editor.children.some(e => e.textContent === 'Model compilation failed.'));
  renderLibrary({ ...failure, running_model: { backend: 'internal', active: 'cd210' } });
  assert.match(summaryText(root), /In use · Internal model CD210/);
  assert.doesNotMatch(summaryText(root), /Running model unconfirmed/);
  renderLibrary({ ...failure, internal_failed_model: 'private-data', internal_failure_reason: 'private-data' });
  assert.doesNotMatch(summaryText(root), /private-data/);
  assert.ok(editor.children.every(e => !e.textContent?.includes('compilation failed') && !e.textContent?.includes('private-data')));
});


test('a saved selection is not rolled back when status is temporarily unavailable', async t => {
  const old = { document: globalThis.document, postJson: globalThis.postJson, CarrotEgpuModel: globalThis.CarrotEgpuModel,
    showAppToast: globalThis.showAppToast };
  t.after(() => Object.assign(globalThis, old));
  const { editor } = setupDocument();
  const messages = [];
  let reads = 0;
  globalThis.CarrotEgpuModel = { refresh() { reads++; } };
  globalThis.showAppToast = message => messages.push(message);
  globalThis.postJson = async () => ({ ok: true, status_pending: true, library: null });
  renderLibrary(data, true);
  const select = editor.querySelector('select');
  select.value = 'n16';
  await select.events.change();
  assert.equal(editor.querySelector('select').value, 'n16');
  assert.equal(select.disabled, false);
  assert.equal(reads, 1);
  assert.match(messages[0], /saved.*checking/i);
});
