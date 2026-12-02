import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

import { createRoadOverlayGeometryRenderer } from "../src/features/drive/contents/vision/road_overlay_geometry_renderer.js";

// Minimal cereal Event fixtures serialized with the checked-in Cap'n Proto schema.
const cpBase64 = "AAAAACYAAAAAAAAAAgABAADKmjsAAAAAQwAAAAAAAAAAAAAAEgAOAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAADUAAABCAAAANQAAAEIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABoeXVuZGFpAEtJQV9QVjUA";
const indexBase64 = "AAAAAAoAAAAAAAAAAgABAADKmjsAAAAAWAAAAAAAAAAAAAAABgAAAAEAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAIDZnzgAAAAAAAAAAAAAAAAAAAAAAAAAAA==";
const canBase64 = "AAAAAAsAAAAAAAAAAgABAADKmjsAAAAABAAAAAAAAAABAAAAFwAAAAQAAAABAAEAtQEAAAAAAgABAAAAAgEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";
const sources = ["raw_capnp.js", "replay_log_worker.js"].map((name) =>
  readFileSync(new URL(`../js/realtime/${name}`, import.meta.url), "utf8"),
);
const checksums = new Map([[0, 0x6e82], [4, 0x5f4e], [1, 0x3021], [5, 0x01ed], [9, 0x53b9], [7, 0xbcab], [14, 0x8190]]);
const counterChecksum = [0x0, 0x5946, 0xb28c, 0xebca, 0x7539, 0x2c7f, 0xc7b5, 0x9ef3,
  0xea72, 0xb334, 0x58fe, 0x1b8, 0x9f4b, 0xc60d, 0x2dc7, 0x7481];
const videoStartNs = 950_000_000;

function can(timeMs, left, right, options = {}) {
  const fixture = Buffer.from(canBase64, "base64");
  fixture.writeBigUInt64LE(BigInt(videoStartNs + timeMs * 1_000_000), 16);
  fixture.writeUInt16LE(options.sent ? 16 : 4, 24);
  fixture[26] = options.invalid ? 1 : 0;
  fixture[54] = options.bus ?? 2;
  const counter = options.counter ?? Math.floor(timeMs / 50) + 1;
  fixture.writeUInt16LE(checksums.get(left * 4 + right) ^ counterChecksum[counter] ^ (options.badCrc ? 1 : 0), 64);
  fixture[66] = counter;
  fixture[67] = left << 3;
  fixture[76] = right << 3;
  return fixture;
}

function timeline(events, options = {}) {
  const first = Buffer.from(indexBase64, "base64");
  const last = Buffer.from(first);
  last.writeUInt32LE(9, 56);
  last.writeBigUInt64LE(BigInt(videoStartNs + 500_000_000), 64);
  const params = Buffer.from(cpBase64, "base64");
  if (options.otherCar) params.write("OTHER__", params.length - 8);
  if (options.notCar) params[40 + Math.floor(992 / 8)] |= 1;
  const data = Buffer.concat([
    first, ...events, ...(options.missingParams ? [] : [params]), last,
  ]);
  const context = vm.createContext({ data, TextDecoder, Uint8Array, importScripts() {}, postMessage() {} });
  context.self = context;
  for (const source of sources) vm.runInContext(source, context);
  return JSON.parse(vm.runInContext(`(() => {
    const builder = new ReplayLogBuilder(1);
    builder.push(data.subarray(0, 31));
    builder.push(data.subarray(31));
    return JSON.stringify(builder.finish().metadata);
  })()`, context));
}

test("historical CAN warnings follow source side, CRC, validity and expiry on the camera clock", () => {
  const samples = [
    can(-20, 1, 0), can(20, 1, 0, { bus: 0 }), can(30, 1, 1, { sent: true }),
    can(50, 1, 0, { badCrc: true }), can(70, 2, 1), can(100, 0, 1), can(110, 0, 1, { invalid: true }),
    can(180, 1, 3), can(400, 1, 1), can(450, 3, 2),
  ];
  const metadata = timeline(samples);
  assert.equal(metadata.decodeErrorCount, 0);
  assert.deepEqual(metadata.pv5LdwIntervals, [[0, 50, 1], [70, 110, 2], [180, 330, 1], [400, 450, 3]]);
});

test("ambiguous vehicle identity and reversed CAN time clear the OEM replay overlay", () => {
  const samples = [can(25, 1, 0), can(50, 1, 0)];
  for (const options of [{ missingParams: true }, { otherCar: true }, { notCar: true }]) {
    assert.deepEqual(timeline(samples, options).pv5LdwIntervals, []);
  }
  assert.deepEqual(timeline(samples.toReversed()).pv5LdwIntervals, []);
});

test("duplicate camera counters do not extend the warning or invent another side", () => {
  const samples = [can(25, 1, 0, { counter: 1 }), can(100, 0, 1, { counter: 1 }), can(225, 1, 0, { counter: 1 })];
  assert.deepEqual(timeline(samples).pv5LdwIntervals, [[25, 175, 1]]);
});

test("only the existing high-confidence same-side inner lane is emphasized", () => {
  const colors = [];
  const renderer = createRoadOverlayGeometryRenderer({
    context: {},
    paletteColor: () => null,
    rgba: () => null,
    getCachedGradient: () => null,
    geometry: {
      getSceneMaxDistance: () => 30,
      getPathMaxDistance: () => 30,
      getPathLengthIndex: () => 0,
      buildRibbon: () => ({}),
      buildBandPolygon: () => [],
      smoothRibbon: () => ({ polygon: [] }),
      drawPolygon: (_polygon, fill) => colors.push(fill),
      drawPolyline: () => {},
    },
  });
  const model = { laneLines: Array.from({ length: 4 }, () => ({ x: [20] })), laneLineProbs: [0.8, 0.8, 0.3, 0.8] };
  renderer.drawLaneLines(model, {}, {}, null, 3);
  assert.deepEqual(colors.map((color) => color.startsWith("rgba(255,88,95")), [false, true, false, false]);
});
