import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const source = await readFile(new URL("../src/features/logs/dashcam.js", import.meta.url), "utf8");

function session(saved, pv5, duringLoad) {
  const requests = [];
  const writes = [];
  const context = vm.createContext({
    localStorage: {
      getItem(key) {
        assert.equal(key, "carrot_dashcam_segment_sort");
        if (saved instanceof Error) throw saved;
        return saved;
      },
      setItem(key, value) { writes.push([key, value]); },
    },
    document: { getElementById: () => null },
    isLogsPageActive: () => true,
    setDashcamLoadingMoreUi() {}, renderDashcamRoutes() {}, requestAnimationFrame() {},
    dashcamRoutePageSize: () => 10, dashcamRoutesSignature: () => "empty",
    logsScrollTops: { dashcam: 1 },
    getJson: async (url) => {
      requests.push(new URL(url, "http://localhost").searchParams);
      if (requests.length === 1) await duringLoad?.(context.setDashcamSort);
      return pv5 ? { routes: [], pv5Layout: true } : { routes: [] };
    },
    showAppToast(message) { throw new Error(message); },
  });
  const part = (start, end) => source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));
  vm.runInContext([
    part("const DASHCAM_UPLOAD_JOB_STORAGE_KEY", "function dashcamSegmentIndex("),
    part("async function loadDashcamRoutes(", "\n}\n") + "\n}",
    part("async function setDashcamSort(", "\n}\n") + "\n}",
  ].join("\n"), context);
  return { context, requests, writes };
}

for (const pv5 of [true, false]) {
  test("dashcam resolves missing, invalid and inaccessible storage only once, PV5=" + pv5, async () => {
    for (const saved of [null, "broken", new Error("blocked"), "asc", "desc"]) {
      const { context, requests, writes } = session(saved, pv5);
      const explicit = saved === "asc" || saved === "desc";
      const expected = explicit ? saved : pv5 ? "desc" : "asc";
      await context.loadDashcamRoutes();
      assert.equal(context.dashcamSortDirection(), expected);
      assert.equal(requests[0].get("view"), "segments");
      assert.equal(requests[0].get("sort"), explicit ? saved : "auto");
      await context.loadDashcamRoutes({ silent: true });
      assert.equal(requests[1].get("sort"), expected);
      assert.equal(requests[1].has("view"), false);
      assert.deepEqual(writes, []);
    }
  });
}

test("changing order during the first request cannot commit an opposite-order page", async () => {
  const { context, requests, writes } = session(null, true, (change) => change("asc"));
  await context.loadDashcamRoutes();
  assert.equal(context.dashcamSortDirection(), "asc");
  assert.deepEqual(requests.map((q) => q.get("sort")), ["auto", "asc"]);
  assert.deepEqual(writes, [["carrot_dashcam_segment_sort", "asc"]]);
});
