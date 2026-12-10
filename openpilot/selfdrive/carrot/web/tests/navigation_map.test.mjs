import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const source = await readFile(new URL("../js/pages/navigation_map.js", import.meta.url), "utf8");
const settle = () => new Promise((resolve) => setImmediate(resolve));

async function page(responses, language = "en") {
  const elements = new Map(), timers = [], revoked = [];
  let blobs = 0;
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, {
      hidden: false, textContent: "", addEventListener() {},
      removeAttribute(name) { delete this[name]; },
    });
    return elements.get(id);
  };
  vm.runInNewContext(source, {
    document: { hidden: false, getElementById: element },
    localStorage: { getItem: () => language }, navigator: {},
    URL: { createObjectURL: () => `blob:${++blobs}`, revokeObjectURL: (url) => revoked.push(url) },
    setTimeout: (callback) => timers.push(callback),
    fetch: async (url) => {
      if (url.endsWith("destination")) return { ok: true, json: async () => ({ destination: null }) };
      const response = responses.shift();
      if (response instanceof Error) throw response;
      assert.ok(response, "unexpected map request");
      return { status: response.status, headers: { get: () => response.reason }, blob: async () => ({}) };
    },
  });
  await settle();
  return { element, revoked, blobs: () => blobs, next: async () => { await timers.shift()(); } };
}

test("keys without a route show destination instructions instead of a black image", async () => {
  const p = await page([{ status: 200, reason: "route" }]);
  assert.equal(p.element("map").hidden, true);
  assert.equal(p.element("mapStatus").hidden, false);
  assert.match(p.element("mapStatus").textContent, /select a destination below/);
  assert.match(p.element("mapStatus").textContent, /Saving keys alone/);
  assert.equal(p.blobs(), 0);
});

test("offroad explains when the route map becomes available", async () => {
  const p = await page([{ status: 204, reason: "offroad" }]);
  assert.equal(p.element("mapStatus").hidden, false);
  assert.match(p.element("mapStatus").textContent, /driving screen is active/);
  assert.equal(p.element("map").hidden, true);
});

test("official tile access denial explains both available map sources", async () => {
  const p = await page([{ status: 200, reason: "tiles_access_denied" }]);
  assert.equal(p.element("map").hidden, true);
  assert.match(p.element("mapStatus").textContent, /denied access.*Public key.*PV5.*offline road map/);
  assert.equal(p.blobs(), 0);
});

test("offline tile failure prompts a coverage and archive check in Korean", async () => {
  const p = await page([{ status: 200, reason: "local_tiles" }], "ko");
  assert.equal(p.element("map").hidden, true);
  assert.match(p.element("mapStatus").textContent, /오프라인 도로 지도.*현재 지역.*PMTiles/);
  assert.equal(p.blobs(), 0);
});

test("ready map replaces instructions and GPS loss removes the stale image", async () => {
  const p = await page([{ status: 200, reason: "ready" }, { status: 200, reason: "position" }]);
  assert.equal(p.element("map").hidden, false);
  assert.equal(p.element("map").src, "blob:1");
  assert.equal(p.element("mapStatus").hidden, true);
  await p.next();
  assert.equal(p.element("map").hidden, true);
  assert.equal(p.element("map").src, undefined);
  assert.equal(p.element("mapStatus").hidden, false);
  assert.match(p.element("mapStatus").textContent, /GPS/);
  assert.deepEqual(p.revoked, ["blob:1"]);
});

test("network failure displays a localized connection message", async () => {
  const p = await page([new Error("offline")], "ko");
  assert.equal(p.element("map").hidden, true);
  assert.equal(p.element("mapStatus").hidden, false);
  assert.match(p.element("mapStatus").textContent, /차량과의 연결/);
});

test("Mapbox charge notice distinguishes paid requests from independent offline and OEM/phone guidance", async () => {
  const html = await readFile(new URL("../navigation.html", import.meta.url), "utf8");
  assert.match(html, /id="billingPricing" href="https:\/\/www\.mapbox\.com\/pricing".*rel="noopener noreferrer"/);
  assert.ok(html.indexOf('id="billingTitle"') < html.indexOf('id="form"'));

  const response = { status: 200, reason: "route" };
  const en = await page([response], "en");
  assert.match(en.element("billingUsage").textContent, /destination, calculating a route or loading map tiles.*may incur charges/);
  assert.match(en.element("billingSources").textContent, /built-in or phone navigation guidance.*PV5 offline road map file.*may use Mapbox tiles/);
  const ko = await page([response], "ko-KR");
  assert.match(ko.element("billingSources").textContent, /순정 내비와 휴대전화 내비.*PV5 오프라인 도로 지도/);
  const zh = await page([response], "zh-CN");
  assert.match(zh.element("billingPricing").textContent, /Mapbox 官方定价/);
});

test("Mapbox key setup places the same localized notice before credentials", async () => {
  const settings = await readFile(new URL("../js/pages/setting_mapbox_tokens.js", import.meta.url), "utf8");
  const notice = settings.match(/<aside class="mapbox-token-card__billing">[\s\S]*?<\/aside>/)?.[0];
  assert.ok(notice);
  assert.ok(settings.indexOf(notice) < settings.indexOf('class="mapbox-token-list"'));
  assert.match(notice, /href="https:\/\/www\.mapbox\.com\/pricing".*rel="noopener noreferrer"/);

  for (const language of ["en", "ko", "zh"]) {
    const dictionary = await readFile(new URL(`../js/translations/${language}.js`, import.meta.url), "utf8");
    let strings;
    vm.runInNewContext(dictionary, {
      window: { CarrotTranslations: { register: (locale, data) => { strings = data.strings; } } },
    });
    const p = await page([{ status: 200, reason: "route" }], language);
    for (const field of ["title", "usage", "sources", "pricing"]) {
      const key = `mapbox_billing_${field}`;
      assert.ok(notice.includes(key));
      const id = "billing" + field[0].toUpperCase() + field.slice(1);
      assert.equal(strings[key], p.element(id).textContent);
    }
  }
});
