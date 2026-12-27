import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

import { createSettingsDerivedModel } from "../src/features/settings/derived_model.js";

const catalogSource = new URL("../../../carrot_settings.json", import.meta.url);
const { params } = JSON.parse(readFileSync(catalogSource, "utf8"));
const parent = params.find((item) => item.name === "ClusterHudScreenMode");
const quality = params.find((item) => item.name === "Pv5ArHighQuality");
const wideCamera = params.find((item) => item.name === "Pv5ArWideCamera");
const children = [quality, wideCamera];
const childNames = children.map(({ name }) => name);
const group = "DISP_HUD";

test("PV5 AR camera settings only have rows inside screen mode details", () => {
  const profile = { id: "saved", values: { [quality.name]: 1, [wideCamera.name]: 1 } };
  const model = createSettingsDerivedModel({
    catalog: { groups: [{ group }], items_by_group: { [group]: [parent, ...children] } },
    favorites: childNames,
    profiles: [profile],
  });
  const names = (entries) => entries.map(({ item }) => item.name);
  assert.deepEqual(names(model.getItemEntriesForGroup(group)), [parent.name]);
  assert.deepEqual(names(model.getDetailEntries(group, parent.name)), [parent.name, ...childNames]);
  assert.deepEqual(model.getFavoriteEntries(), []);
  assert.deepEqual(model.getProfileEntries(profile), []);
  for (const name of childNames) {
    assert.deepEqual(model.searchItemEntries(name).entries, []);
  }
  assert.deepEqual(model.buildSearchEntries().map(({ name }) => name), [parent.name]);
});

test("Both PV5 AR camera settings appear and disappear with the live screen selection", () => {
  const source = readFileSync(new URL("../js/pages/setting.js", import.meta.url), "utf8");
  const helper = source.match(/^function updateSettingDetailChildVisibility\(.*?^}/ms)?.[0];
  assert.ok(helper);
  const update = vm.runInNewContext(`(${helper})`);
  const rows = children.map((item) => ({
    dataset: { detailParent: item.detail_parent, detailParentValue: String(item.detail_parent_value) },
    hidden: true,
  }));
  const root = { querySelectorAll: () => rows };
  const hidden = () => rows.map((row) => row.hidden);
  update(root, {});
  assert.deepEqual(hidden(), [true, true]);
  for (let value = parent.min; value < parent.max; value += 1) {
    update(root, { [parent.name]: value });
    assert.deepEqual(hidden(), [true, true], `mode ${value}`);
  }
  update(root, { [parent.name]: 11 });
  assert.deepEqual(hidden(), [false, false]);
  for (const name of childNames) {
    update(root, { [name]: 1 });
    assert.deepEqual(hidden(), [false, false]);
  }
  update(root, { [parent.name]: 8 });
  assert.deepEqual(hidden(), [true, true]);
  update(root, { [parent.name]: "11" });
  assert.deepEqual(hidden(), [false, false]);
  update(root, { [parent.name]: null });
  assert.deepEqual(hidden(), [true, true]);
});
