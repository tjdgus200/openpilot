import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const root = new URL("../", import.meta.url);
const source = readFileSync(new URL("js/shared/ui/navigation.js", root), "utf8");
const settings = readFileSync(new URL("js/pages/setting.js", root), "utf8");

function functionSource(text, name) {
  const start = text.search(new RegExp(`^(?:async )?function ${name}\\(`, "m"));
  assert.notEqual(start, -1);
  const end = text.indexOf("\n}", start);
  return text.slice(start, end + 2);
}

function createView({ split = false, detail = null, group = "Cruise", previousPage = "tools", inlineSearch = false } = {}) {
  const calls = [];
  const history = {
    state: { page: "setting", screen: detail ? "detail" : "items", group },
    back() { calls.push(["browserBack", previousPage]); },
    replaceState(state) { this.state = state; },
  };
  const context = vm.createContext({
    CURRENT_PAGE: "setting", CURRENT_GROUP: group, CURRENT_SETTING_DETAIL: detail,
    SETTING_INLINE_SEARCH_GROUP: "search", itemsTitle: {}, history,
    window: { scrollTo() {} }, requestAnimationFrame: (fn) => fn(),
    shouldUseSettingSplitLayout: () => split, isCompactLandscapeMode: () => split,
    isCarrotSettingTabActive: () => true,
    closeSettingSearchPanel: (options) => calls.push(["closeSearch", options.syncHistory]),
    syncSettingViewportLayout: async () => calls.push(["splitRoot"]),
    showSettingScreen: (screen, push) => calls.push(["screen", screen, push]),
    setSettingItemsScrollTop: () => {},
    transitionSettingItemsContent: async (render, direction) => {
      calls.push(["transition", direction]);
      await render();
    },
    settingValueRepository: { invalidateGroup: (name) => calls.push(["invalidate", name]) },
    hasRenderedSettingItems: () => false, renderGroups: () => {},
    saveCurrentSettingScrollPosition: () => {},
    syncSettingGroupChrome: () => {
      if (group === "search") history.state.inlineSearchQuery = "StoppingAccel";
    },
    renderItems: async (name, options) => calls.push(["render", name, options.scrollMode]),
    ...(inlineSearch ? {
      showSettingInlineSearchResultsInGroups: async () => calls.push(["inlineSearchSurface"]),
    } : {}),
  });
  vm.runInContext([
    functionSource(source, "goToSettingParent"),
    functionSource(source, "resetSettingPageToRoot"),
    functionSource(settings, "activateSettingGroup"),
    source.match(/^if \(itemsTitle\) itemsTitle\.onclick = .*;$/m)[0],
  ].join("\n"), context);
  return { context, calls, history, click: () => context.itemsTitle.onclick() };
}

for (const previousPage of ["tools", "carrot", "terminal"]) {
  test(`group header returns to settings root even when browser history points to ${previousPage}`, async () => {
    const view = createView({ previousPage });
    await view.click();
    assert.ok(view.calls.some((call) => call[0] === "screen" && call[1] === "groups"));
    assert.equal(view.history.state.page, "setting");
    assert.equal(view.history.state.screen, "groups");
    assert.equal(view.calls.some((call) => call[0] === "browserBack"), false);
  });
}

for (const split of [false, true]) {
  test(`detail header restores its group and scroll position (split=${split})`, async () => {
    const view = createView({ split, detail: "StoppingAccel" });
    await view.click();
    assert.equal(view.context.CURRENT_SETTING_DETAIL, null);
    assert.equal(view.history.state.screen, "items");
    assert.equal(view.history.state.group, "Cruise");
    assert.ok(view.calls.some((call) => call.join() === "render,Cruise,restore"));
    assert.ok(view.calls.some((call) => call.join() === "transition,backward"));
    assert.equal(view.calls.some((call) => call[0] === "browserBack"), false);
  });
}

test("split group header stays on the already visible settings root", async () => {
  const view = createView({ split: true });
  await view.click();
  assert.ok(view.calls.some((call) => call[0] === "splitRoot"));
  assert.equal(view.history.state.page, "setting");
  assert.equal(view.calls.some((call) => call[0] === "browserBack"), false);
});

test("search detail returns to results with its query, then to the settings root", async () => {
  const view = createView({ group: "search", detail: "StoppingAccel" });
  await view.click();
  assert.ok(view.calls.some((call) => call.join() === "invalidate,search"));
  assert.equal(view.history.state.inlineSearchQuery, "StoppingAccel");
  await view.click();
  assert.equal(view.history.state.screen, "groups");
  assert.equal(view.calls.some((call) => call[0] === "browserBack"), false);
});

test("single-column search detail header returns to the in-place results", async () => {
  const view = createView({ group: "search", detail: "StoppingAccel", inlineSearch: true });
  await view.click();
  assert.ok(view.calls.some((call) => call.join() === "inlineSearchSurface"));
  assert.equal(view.calls.some((call) => call[0] === "transition"), false);
  assert.equal(view.calls.some((call) => call[0] === "render"), false);
  assert.equal(view.history.state.screen, "detail");
  assert.equal(view.history.state.group, "search");
});

test("split layout keeps the items flow for a search detail header", async () => {
  const view = createView({ split: true, group: "search", detail: "StoppingAccel", inlineSearch: true });
  await view.click();
  assert.equal(view.calls.some((call) => call.join() === "inlineSearchSurface"), false);
  assert.ok(view.calls.some((call) => call.join() === "transition,backward"));
});


test("ATC add-on lives in the original mode selector's details", async () => {
  const { createSettingsDerivedModel } = await import("../src/features/settings/derived_model.js");
  const catalog = JSON.parse(readFileSync(new URL("../../carrot_settings.json", root), "utf8"));
  const parent = catalog.params.find((item) => item.name === "AutoTurnControl");
  const child = catalog.params.find((item) => item.name === "AutoTurnControlRightLaneChange");
  const model = createSettingsDerivedModel({
    catalog: { groups: [], categories: [], items_by_group: { ATC: [parent, child] } },
    language: "ko", favorites: [], profiles: [],
  });
  assert.equal(parent.max, 3);
  assert.equal(child.default, 0);
  assert.equal(child.control, "slider");
  assert.equal(child.min, 0);
  assert.equal(child.max, 500);
  assert.equal(child.unit, 50);
  assert.deepEqual(model.getItemEntriesForGroup("ATC").map((e) => e.item.name), [parent.name]);
  assert.deepEqual(model.getDetailEntries("ATC", parent.name).map((e) => e.item.name), [parent.name, child.name]);
});

test("PV5 simple recovery timing controls stay inside the recovery mode details", async () => {
  const { createSettingsDerivedModel } = await import("../src/features/settings/derived_model.js");
  const catalog = JSON.parse(readFileSync(new URL("../../carrot_settings.json", root), "utf8"));
  const names = ["Pv5SteerRecoveryMode", "Pv5SteerReleaseMs", "Pv5SteerRecoveryMs"];
  const items = names.map((name) => catalog.params.find((item) => item.name === name));
  const model = createSettingsDerivedModel({
    catalog: { groups: [], categories: [], items_by_group: { PV5_ASSIST: items } },
    language: "ko", favorites: [], profiles: [],
  });
  assert.equal(items[0].default, 0);
  assert.deepEqual(model.getItemEntriesForGroup("PV5_ASSIST").map((e) => e.item.name), [names[0]]);
  assert.deepEqual(model.getDetailEntries("PV5_ASSIST", names[0]).map((e) => e.item.name), names);
  for (const [index, expected] of [[1, [100, 500, 50, 200]], [2, [1000, 3000, 100, 1500]]]) {
    const item = items[index];
    assert.deepEqual([item.min, item.max, item.unit, item.default], expected);
    assert.equal(item.control, "slider");
    assert.equal(item.display_unit, "timeMs");
    for (const field of ["descr", "edescr", "cdescr"]) assert.ok(item[field].length > 30);
  }
  const pv5 = catalog.menu.find((category) => category.id === "PV5");
  assert.ok(names.every((name) => pv5.groups.find((group) => group.id === "PV5_ASSIST").params.includes(name)));
});


test("live geometry is one directly adjustable setting with zero as vehicle default", async () => {
  const { createSettingsDerivedModel } = await import("../src/features/settings/derived_model.js");
  const catalog = JSON.parse(readFileSync(new URL("../../carrot_settings.json", root), "utf8"));
  assert.equal(catalog.params.some((item) => item.name === "CenterToFrontRatioEnabled"), false);
  const ratio = catalog.params.find((item) => item.name === "CenterToFrontRatio");
  const model = createSettingsDerivedModel({
    catalog: { groups: [], categories: [], items_by_group: { STEER: [ratio] } },
    language: "ko", favorites: [], profiles: [],
  });
  assert.equal(ratio.default, 0);
  assert.equal(ratio.display_unit, "percent");
  assert.equal(ratio.detail_parent, undefined);
  assert.deepEqual(model.getItemEntriesForGroup("STEER").map((e) => e.item.name), [ratio.name]);
});

test("PV5 recovery is one three-way selector with Carrot as the default", () => {
  const catalog = JSON.parse(readFileSync(new URL("../../carrot_settings.json", root), "utf8"));
  const keys = readFileSync(new URL("../../../common/params_keys.h", root), "utf8");
  const item = catalog.params.find((entry) => entry.name === "Pv5SteerRecoveryMode");
  const pv5 = catalog.menu.find((entry) => entry.id === "PV5");
  const assist = pv5.groups.find((entry) => entry.id === "PV5_ASSIST");
  assert.ok(assist.params.includes(item.name));
  assert.equal(item.control, "select");
  assert.equal(item.default, 0);
  assert.equal(item.min, 0);
  assert.equal(item.max, 2);
  assert.equal(item.unit, 1);
  assert.equal(item.risk, "high");
  assert.deepEqual(item.options.ko, ["0 캐럿 기본", "1 단순 복귀", "2 적응형 복귀"]);
  for (const language of ["en", "zh"]) assert.equal(item.options[language].length, 3);
  assert.ok(keys.includes('{"Pv5SteerRecoveryMode", {PERSISTENT, INT, "0"}}'));
  for (const name of ["Pv5SimpleSteerRecovery", "Pv5SoftSteerReentry"]) {
    assert.ok(!assist.params.includes(name));
    assert.ok(!catalog.params.some((entry) => entry.name === name));
  }
});

test("PV5 steering guidance remains an independent default-off switch in Driving Assist", async () => {
  const { createSettingsDerivedModel } = await import("../src/features/settings/derived_model.js");
  const catalog = JSON.parse(readFileSync(new URL("../../carrot_settings.json", root), "utf8"));
  const keys = readFileSync(new URL("../../../common/params_keys.h", root), "utf8");
  const pv5 = catalog.menu.find((entry) => entry.id === "PV5");
  const assist = pv5.groups.find((entry) => entry.id === "PV5_ASSIST");
  const items = assist.params.map((name) => catalog.params.find((item) => item.name === name));
  const model = createSettingsDerivedModel({
    catalog: { groups: [], categories: [], items_by_group: { [assist.id]: items } },
    language: "ko", favorites: [], profiles: [],
  });
  const context = vm.createContext({ SETTING_CONTROL_KINDS: ["toggle", "segmented", "select", "slider"] });
  vm.runInContext(functionSource(settings, "getSettingControlConfig"), context);
  const rows = model.getItemEntriesForGroup(assist.id).map((entry) => entry.item);
  const recoveryDetails = model.getDetailEntries(assist.id, "Pv5SteerRecoveryMode").map((entry) => entry.item.name);
  const name = "Pv5SteerDirectionGuide";
  const item = rows.find((row) => row.name === name);
  assert.ok(item);
  assert.ok(!recoveryDetails.includes(name));
  assert.equal(item.title, "같은 방향 조향 가이드");
  for (const field of ["descr", "etitle", "edescr", "ctitle", "cdescr"]) {
    assert.ok(item[field].trim());
  }
  const control = context.getSettingControlConfig(item);
  assert.deepEqual([control.kind, control.min, control.max, control.unit, item.default], ["toggle", 0, 1, 1, 0]);
  assert.ok(keys.includes('{"' + name + '", {PERSISTENT, BOOL, "0"}}'));
});

test("PV5 cut-in acceleration hold is a localized default-off Driving Assist toggle", async () => {
  const catalog = JSON.parse(readFileSync(new URL("../../carrot_settings.json", root), "utf8"));
  const keys = readFileSync(new URL("../../../common/params_keys.h", root), "utf8");
  const pv5 = catalog.menu.find((entry) => entry.id === "PV5");
  const assist = pv5.groups.find((entry) => entry.id === "PV5_ASSIST");
  const name = "Pv5CutInAccelHold";
  const item = catalog.params.find((entry) => entry.name === name);
  assert.ok(assist.params.includes(name));
  assert.ok(item);
  assert.equal(item.title, "끼어들기 가속 억제");
  assert.match(item.descr, /다음 주행 시작/);
  assert.match(item.descr, /자동 제동 기능은 아님/);
  for (const field of ["descr", "etitle", "edescr", "ctitle", "cdescr"]) {
    assert.ok(item[field].trim());
  }
  assert.deepEqual([item.control, item.risk, item.min, item.max, item.default, item.unit], ["toggle", "high", 0, 1, 0, 1]);
  assert.ok(keys.includes('{"' + name + '", {PERSISTENT, BOOL, "0"}}'));
});

test("PV5 radar modes are children of the default-off longitudinal assist master", () => {
  const catalog = JSON.parse(readFileSync(new URL("../../carrot_settings.json", root), "utf8"));
  const keys = readFileSync(new URL("../../../common/params_keys.h", root), "utf8");
  const assist = catalog.menu.find((entry) => entry.id === "PV5").groups.find((entry) => entry.id === "PV5_ASSIST");
  const parent = catalog.params.find((entry) => entry.name === "Pv5LongitudinalAssist");
  assert.equal(assist.params.indexOf("Pv5LongitudinalAssist"), assist.params.indexOf("Pv5CutInAccelHold") + 1);
  assert.deepEqual([parent.control, parent.risk, parent.min, parent.max, parent.default, parent.unit], ["toggle", "high", 0, 1, 0, 1]);
  for (const name of ["Pv5RadarDec", "Pv5ModelRadarAssist", "Pv5FarRadarApproach"]) {
    const item = catalog.params.find((entry) => entry.name === name);
    assert.equal(item.detail_parent, "Pv5LongitudinalAssist");
    assert.deepEqual([item.control, item.risk, item.min, item.max, item.default, item.unit], ["toggle", "high", 0, 1, 0, 1]);
    assert.match(item.descr, /플래너 시작 시 설정을 읽음/);
    assert.ok(item.descr && item.edescr && item.cdescr);
    assert.ok(keys.includes(`{"${name}", {PERSISTENT, BOOL, "0"}}`));
  }
  assert.match(catalog.params.find((entry) => entry.name === "Pv5RadarDec").descr, /실험 모드도 켜야 동작함/);
  assert.ok(keys.includes('{"Pv5LongitudinalAssist", {PERSISTENT, BOOL, "0"}}'));
});


test("stock ONNX lane settings replace the retired PV5 lane options", () => {
  const catalog = JSON.parse(readFileSync(new URL("../../carrot_settings.json", root), "utf8"));
  const keys = readFileSync(new URL("../../../common/params_keys.h", root), "utf8");
  const pv5 = catalog.menu.find((entry) => entry.id === "PV5");
  const assist = pv5.groups.find((entry) => entry.id === "PV5_ASSIST");
  for (const retired of ["Pv5JetsonLaneReview", "Pv5JetsonLaneColorTest", "Pv5VisionLaneChange"]) {
    assert.ok(!assist.params.includes(retired));
    assert.ok(!catalog.params.some((entry) => entry.name === retired));
    assert.ok(!keys.includes('{"' + retired + '"'));
  }

  const onnx = catalog.params.find((entry) => entry.name === "ShareData");
  assert.deepEqual([onnx.control, onnx.min, onnx.max, onnx.default], ["toggle", 0, 1, 0]);
  assert.match(onnx.edescr, /PV5 detects lane color and type on a connected Jetson/);
  const mode = catalog.params.find((entry) => entry.name === "LaneLineCheck");
  assert.deepEqual([mode.min, mode.max, mode.default], [0, 2, 0]);
  assert.ok(keys.includes('{"ShareData", {PERSISTENT, INT, "0"}}'));
  assert.ok(keys.includes('{"LaneLineCheck", {PERSISTENT, INT, "0"}}'));
});


test("PV5 model navigation map preview is a localized default-off comma display toggle", () => {
  const catalog = JSON.parse(readFileSync(new URL("../../carrot_settings.json", root), "utf8"));
  const keys = readFileSync(new URL("../../../common/params_keys.h", root), "utf8");
  const name = "Pv5ModelNavMapPreview";
  const pv5 = catalog.menu.find((entry) => entry.id === "PV5");
  const display = pv5.groups.find((entry) => entry.id === "PV5_COMMA_DISPLAY");
  assert.equal(display.params.filter((param) => param === name).length, 1);
  const items = catalog.params.filter((entry) => entry.name === name);
  assert.equal(items.length, 1);
  const [item] = items;
  const context = vm.createContext({ SETTING_CONTROL_KINDS: ["toggle", "segmented", "select", "slider"] });
  vm.runInContext(functionSource(settings, "getSettingControlConfig"), context);
  const control = context.getSettingControlConfig(item);
  assert.deepEqual([control.kind, control.min, control.max, control.unit, item.default], ["toggle", 0, 1, 1, 0]);
  for (const field of ["title", "descr", "etitle", "edescr", "ctitle", "cdescr"]) {
    assert.ok(item[field]?.trim(), field);
  }
  assert.ok(keys.includes('{"Pv5ModelNavMapPreview", {PERSISTENT, BOOL, "0"}}'));
});

test("PV5 CCNC settings use independent integer defaults and localized choices", () => {
  const catalog = JSON.parse(readFileSync(new URL("../../carrot_settings.json", root), "utf8"));
  const keys = readFileSync(new URL("../../../common/params_keys.h", root), "utf8");
  const pv5 = catalog.menu.find((entry) => entry.id === "PV5");
  const cluster = pv5.groups.find((entry) => entry.id === "PV5_CLUSTER");
  assert.deepEqual(cluster.params, ["Pv5CcncClusterDisplay", "Pv5CcncTrafficBackground"]);

  const [display, traffic] = cluster.params.map((name) => {
    assert.ok(keys.includes(`{"${name}", {PERSISTENT, INT, "0"}}`));
    const item = catalog.params.find((entry) => entry.name === name);
    assert.equal(item.detail_parent, undefined);
    assert.equal(item.min, 0);
    assert.equal(item.default, 0);
    return item;
  });
  assert.equal(display.control, "toggle");
  assert.equal(display.max, 1);
  assert.equal(traffic.control, "select");
  assert.equal(traffic.max, 2);
  for (const locale of ["ko", "en", "zh"]) assert.equal(traffic.options[locale].length, 3);
  assert.deepEqual(traffic.options.en, ["Off", "Red only", "Red + green after confirmed red"]);
});

test("geometry numeric entry and step buttons skip the unsupported gap in both directions", () => {
  const context = vm.createContext({});
  vm.runInContext(functionSource(settings, "normalizeSettingNumericValue"), context);
  const normalize = context.normalizeSettingNumericValue;
  const p = { min: 0, max: 69, nonzero_min: 31 };
  assert.equal(normalize(1, p, 0), 31);
  assert.equal(normalize(30, p, 31), 0);
  assert.equal(normalize(30, p), 31);
  assert.equal(normalize(0, p), 0);
  assert.equal(normalize(60, p), 60);
  assert.equal(normalize(100, p), 69);
  assert.equal(normalize(-10, p), 0);
  assert.equal(normalize("bad", p), null);
  assert.equal(normalize("", p), null);
  assert.equal(normalize(1, { min: 0, max: 300 }), 1);
});

test("geometry zero label shows vehicle default without a misleading percent suffix", () => {
  const context = vm.createContext({ LANG: "ko", getDeclaredSettingOptionLabel: () => null, getSettingUnits: () => ({format: value => value + "%"}) });
  vm.runInContext(functionSource(settings, "formatSettingDisplayValue"), context);
  const p = { name: "CenterToFrontRatio", zero_label: { ko: "0 · 차량 기본", en: "0 · Vehicle default" } };
  assert.equal(context.formatSettingDisplayValue(p, 0), "0 · 차량 기본");
  assert.equal(context.formatSettingDisplayValue(p, 60), "60%");
});

test("related setting links navigate to visible controls and omit vehicle-filtered targets", async () => {
  const calls = [];
  const child = { name: "VehicleNaviRouteDrive", title: "경로 기반 감속", detail_parent: null };
  const entries = {
    VehicleNaviRouteDrive: { group: "Navigation", item: child },
    Unavailable: null,
  };
  const element = () => ({
    children: [],
    get childElementCount() { return this.children.length; },
    appendChild(node) { this.children.push(node); },
  });
  const context = vm.createContext({
    document: { createElement: element }, getUIText: () => "세부 설정", screenItems: { style: {} },
    CURRENT_GROUP: "Navigation", CURRENT_SETTING_DETAIL: null, SETTING_INLINE_SEARCH_GROUP: "Search",
    findSettingItemByName: name => entries[name], getSettingDetailTitle: item => item.title,
    closeSettingSearchPanel() {}, pendingSettingFocus: null,
    selectSettingDetail: (group, parent) => calls.push(["details", group, parent]),
    activateSettingGroup: group => calls.push(["group", group]),
    focusSettingItem: name => calls.push(["focus", name]),
  });
  for (const name of ["appendRelatedSettings", "selectSettingSearchEntry"]) {
    vm.runInContext(functionSource(settings, name), context);
  }
  const row = element();
  context.appendRelatedSettings(row, { name: "VehicleNaviCanControl", related: ["VehicleNaviRouteDrive", "Unavailable"] });
  assert.equal(row.children.length, 1);
  assert.deepEqual(row.children[0].children.map(button => button.textContent), ["경로 기반 감속"]);
  await row.children[0].children[0].onclick();
  assert.deepEqual(calls, [["focus", "VehicleNaviRouteDrive"]]);
});

test("retired PV5 camera corrections disappear from the catalog and menu", () => {
  const catalog = JSON.parse(readFileSync(new URL("../../carrot_settings.json", root), "utf8"));
  const names = new Set(catalog.params.map(item => item.name));
  const retired = [
    "Pv5WideModelFov", "Pv5WideModelDown", "Pv5FovPreviewPitch", "Pv5CameraFovPreview",
    "Pv5ModelFovExposure", "Pv5RoadExposureAssist", "Pv5WideExposureAssist",
    "Pv5RoadLaneExposure", "Pv5WideLaneExposure",
  ];
  const extras = catalog.menu.find(entry => entry.id === "PV5");
  const assist = extras.groups.find(entry => entry.id === "PV5_ASSIST");
  for (const name of retired) assert.ok(!names.has(name), name);
  assert.ok(!extras.groups.some(entry => entry.id === "PV5_CAMERA"));
  assert.ok(assist.params.includes("Pv5LaneHeightCorrection"));
  assert.ok(names.has("UseWideCamera"));
});

test("settings re-entry refreshes a catalog loaded before vehicle identification", async () => {
  const requests = [];
  const context = vm.createContext({
    SETTINGS: { camera_vehicle_scope: "unknown" }, settingsEntryViewPromise: null,
    scheduleSettingInitialLoadingState() {}, presentSettingsEntry: catalog => catalog,
    settingEntryController: {
      prepare: ({ force }) => {
        requests.push(force);
        context.SETTINGS = { camera_vehicle_scope: "pv5" };
        return Promise.resolve({ catalog: context.SETTINGS });
      },
    },
  });
  vm.runInContext(functionSource(settings, "loadSettings"), context);
  assert.equal((await context.loadSettings()).camera_vehicle_scope, "pv5");
  await context.loadSettings();
  assert.deepEqual(requests, [true, false]);
});

test("PV5 longitudinal mode rows are visible only in parent details", async () => {
  const catalog = JSON.parse(readFileSync(new URL("../../carrot_settings.json", root), "utf8"));
  const parentName = "Pv5LongitudinalAssist";
  const assist = catalog.menu.find((entry) => entry.id === "PV5").groups.find((entry) => entry.id === "PV5_ASSIST");
  const items = assist.params.map((name) => catalog.params.find((entry) => entry.name === name));
  const { createSettingsDerivedModel } = await import("../src/features/settings/derived_model.js");
  const model = createSettingsDerivedModel({
    catalog: { groups: [], categories: [], items_by_group: { [assist.id]: items } },
    language: "ko", favorites: [], profiles: [],
  });
  const visible = model.getItemEntriesForGroup(assist.id).map((entry) => entry.item.name);
  assert.ok(visible.includes(parentName) && visible.includes("Pv5SccDecelAssist") && visible.includes("Pv5CutInAccelHold"));
  assert.ok(!visible.includes("Pv5RadarDec") && !visible.includes("Pv5ModelRadarAssist") && !visible.includes("Pv5FarRadarApproach"));
  assert.deepEqual(model.getDetailEntries(assist.id, parentName).map((entry) => entry.item.name),
                   [parentName, "Pv5RadarDec", "Pv5ModelRadarAssist", "Pv5FarRadarApproach"]);
});
