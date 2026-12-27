import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

import { createSettingsDerivedModel } from "../src/features/settings/derived_model.js";

const catalogSource = new URL("../../../carrot_settings.json", import.meta.url);
const { params } = JSON.parse(readFileSync(catalogSource, "utf8"));
const parent = params.find((item) => item.name === "ClusterHudScreenMode");
const child = params.find((item) => item.name === "Pv5ArHighQuality");
const group = "DISP_HUD";

test("PV5 AR quality only has a row inside screen mode details", () => {
  const profile = { id: "saved", values: { [child.name]: 1 } };
  const model = createSettingsDerivedModel({
    catalog: { groups: [{ group }], items_by_group: { [group]: [parent, child] } },
    favorites: [child.name],
    profiles: [profile],
  });
  const names = (entries) => entries.map(({ item }) => item.name);
  assert.deepEqual(names(model.getItemEntriesForGroup(group)), [parent.name]);
  assert.deepEqual(names(model.getDetailEntries(group, parent.name)), [parent.name, child.name]);
  assert.deepEqual(model.getFavoriteEntries(), []);
  assert.deepEqual(model.getProfileEntries(profile), []);
  assert.deepEqual(model.searchItemEntries(child.name).entries, []);
  assert.deepEqual(model.buildSearchEntries().map(({ name }) => name), [parent.name]);
});

test("PV5 AR quality appears and disappears with the live screen selection", () => {
  const source = readFileSync(new URL("../js/pages/setting.js", import.meta.url), "utf8");
  const helper = source.match(/^function updateSettingDetailChildVisibility\(.*?^}/ms)?.[0];
  assert.ok(helper);
  const update = vm.runInNewContext(`(${helper})`);
  const row = { dataset: { detailParent: child.detail_parent, detailParentValue: String(child.detail_parent_value) }, hidden: true };
  const root = { querySelectorAll: () => [row] };
  update(root, {});
  assert.equal(row.hidden, true);
  for (let value = parent.min; value < parent.max; value += 1) {
    update(root, { [parent.name]: value });
    assert.equal(row.hidden, true, `mode ${value}`);
  }
  update(root, { [parent.name]: 11 });
  assert.equal(row.hidden, false);
  update(root, { [child.name]: 1 });
  assert.equal(row.hidden, false);
  update(root, { [parent.name]: 8 });
  assert.equal(row.hidden, true);
  update(root, { [parent.name]: "11" });
  assert.equal(row.hidden, false);
  update(root, { [parent.name]: null });
  assert.equal(row.hidden, true);
});
