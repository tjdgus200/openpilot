import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const page = readFileSync(new URL("../js/pages/setting.js", import.meta.url), "utf8");
function section(first, after) {
  const start = page.indexOf(first);
  const end = page.indexOf(after, start);
  assert.ok(start >= 0 && end > start);
  return page.slice(start, end);
}

function createToggle(committed, next, rejects) {
  const val = { dataset: { committedValue: String(committed) } };
  const toggleInput = { checked: Boolean(next) };
  const errorToasts = [];
  const el = {
    dataset: {},
    querySelector: (selector) => ({ ".val": val, ".c-switch__input": toggleInput }[selector] || null),
    querySelectorAll: () => [],
  };
  const commit = runInNewContext(
    section("function updateSettingDetailChildVisibility(", "function applyRestoredSettingValuesToRenderedItems(")
    + section("function syncSettingControlState(", "let settingGroupTransitionLock")
    + section("    async function commitSettingValue(", "    function bindPopularDetailRows()")
    + "commitSettingValue",
    {
      val, el, toggleInput, itemsBox: { querySelectorAll: () => [] }, profile: null, name: "PV5ParkAutoSsh", group: "PV5", originGroup: "PV5",
      setParam: async () => { if (rejects) throw new Error("HTTP 409"); },
      formatSettingDisplayValue: (_item, value) => String(value),
      cacheSettingValue() {}, refreshSettingHistory() {}, showAppToast: (message) => errorToasts.push(message),
      UI_STRINGS: { ko: {} }, LANG: "ko",
    },
  );
  return { commit, val, toggleInput, errorToasts };
}

test("Park SSH activation rejected by the server restores the saved OFF value", async () => {
  const state = createToggle(0, 1, true);
  await state.commit(1);
  assert.equal(state.toggleInput.checked, false);
  assert.equal(state.val.dataset.committedValue, "0");
  assert.equal(state.errorToasts.length, 1);
});

test("a failed switch-off retains a saved boolean ON value", async () => {
  const state = createToggle(true, 0, true);
  await state.commit(0);
  assert.equal(state.toggleInput.checked, true);
});

test("a successful switch-on still commits and displays ON", async () => {
  const state = createToggle(0, 1, false);
  await state.commit(1);
  assert.equal(state.toggleInput.checked, true);
  assert.equal(state.val.dataset.committedValue, "1");
  assert.equal(state.errorToasts.length, 0);
});
