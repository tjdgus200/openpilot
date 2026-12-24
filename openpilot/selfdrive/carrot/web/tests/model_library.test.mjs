import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import { renderLibrary } from '../src/features/tools/model_library.js';
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.events = {}; }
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
  assert.match(root.querySelector('p').textContent, /CD210 → Scarab/);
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
  assert.match(root.querySelector('p').textContent, /This boot N16/);
  assert.equal(root.querySelector('strong').textContent, 'Flip Flop');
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
  assert.equal(root.querySelector('strong').textContent, 'Selected · Springbock · PV5 HUD (Springbok)');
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
  assert.equal(root.querySelector('p').textContent, 'Downloading · 25%');
  card.dataset.state = 'error';
  elements.get('egpuModelState').textContent = 'eGPU unavailable';
  elements.get('egpuModelAmount').textContent = '';
  renderLibrary({ ...data, selected: 'n16', reboot_required: false, jetson_inventory_fresh: true });
  assert.equal(editor.querySelector('select'), select);
  assert.equal(root.querySelector('button'), button);
  assert.equal(elements.get('modelLibraryDialog').open, true);
  assert.equal(root.dataset.state, 'error');
  assert.equal(root.querySelector('p').textContent, 'eGPU unavailable');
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
  assert.match(poll('requested', 'n16', 'jetson'), /Switch requested.*In use · Jetson N16 Nav/);
  assert.equal(root.querySelector('strong').textContent, 'Selected · Flip Flop');
  assert.match(editor.querySelector('select').children[1].textContent, /Live switch/);
  const select = editor.querySelector('select');
  assert.match(poll('waiting_control', 'n16', 'jetson'), /confirmed disengaged.*In use · Jetson N16 Nav/);
  assert.match(poll('internal', 'cd210', 'internal'), /Switched to.*In use · Internal model CD210/);
  assert.match(poll('loading', 'cd210', 'internal'), /preparing.*In use · Internal model CD210/);
  assert.match(poll('ready', 'cd210', 'internal'), /checks passed.*In use · Internal model CD210/);
  assert.match(poll('active', 'flip-flop', 'jetson'), /switch complete.*In use · Jetson Flip Flop/);
  assert.equal(editor.querySelector('select'), select);
  assert.doesNotMatch(root.querySelector('p').textContent, /restart|reboot/i);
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
  assert.doesNotMatch(root.querySelector('p').textContent, /In use/);
  renderLibrary({ ...liveData, live_switch: {
    target: 'flip-flop', state: 'failed', reason: 'validation', active: 'cd210', backend: 'internal',
  } });
  const retry = editor.querySelector('.model-library__live-retry');
  assert.equal(retry.hidden, false);
  assert.match(root.querySelector('p').textContent, /inference checks failed.*In use · Internal model CD210/);
  await retry.events.click();
  assert.deepEqual(requests, [{ action: 'select', model: 'flip-flop' }, { action: 'select', model: 'flip-flop' }]);
  assert.equal(editor.querySelector('.model-library__live-retry').hidden, true);
});

test('not cached and unsupported paths retain reboot guidance without guessing the running model', t => {
  const old = globalThis.document;
  t.after(() => { globalThis.document = old; });
  const { root, editor } = setupDocument();
  renderLibrary({ ...liveData, live_switch: { target: 'flip-flop', state: 'failed', reason: 'not_cached' } });
  assert.match(root.querySelector('p').textContent, /missing from the SSD.*Reboot/);
  assert.doesNotMatch(root.querySelector('p').textContent, /In use/);
  assert.equal(editor.querySelector('.model-library__live-retry').hidden, true);
  renderLibrary({ ...data, live_switch: { target: 'flip-flop', state: 'unsupported' } });
  assert.match(root.querySelector('p').textContent, /Live switching unavailable.*Apply after restart/);
  renderLibrary({ ...data, live_switch: { target: 'n16', state: 'active', active: 'n16', backend: 'jetson' } });
  assert.doesNotMatch(root.querySelector('p').textContent, /switch complete|In use/);
  assert.match(root.querySelector('p').textContent, /Apply after restart/);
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
  assert.match(root.querySelector('strong').textContent, /선택 모델.*Flip Flop/);
  assert.match(root.querySelector('p').textContent, /전환 실패.*Jetson에서 모델을 불러오지 못했습니다.*사용 중 · 내부 모델 CD210/);
  assert.match(editor.querySelector('select').children[1].textContent, /재부팅 없이 전환/);
});
