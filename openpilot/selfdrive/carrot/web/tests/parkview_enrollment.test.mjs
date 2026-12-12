import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const source = await readFile(new URL("../js/pages/setting_device_actions.js", import.meta.url), "utf8");
const context = { window: {} };
vm.runInNewContext(source, context, { filename: "setting_device_actions.js" });
const run = context.window.CarrotParkViewEnrollment.run;

test("Park View enrollment starts once, confirms the entered code, and returns the fingerprint", async () => {
  const calls = [];
  let shownFingerprint = "";
  const result = await run({
    post: async (url, body) => {
      calls.push({ url, body });
      return calls.length === 1
        ? { ok: true, requestId: "0123456789abcdef0123456789abcdef" }
        : { ok: true, fingerprint: "AB12-CD34-EF56" };
    },
    requestCode: async () => "123456",
    onSuccess: (fingerprint) => { shownFingerprint = fingerprint; },
  });

  assert.equal(result.status, "success");
  assert.equal(shownFingerprint, "AB12-CD34-EF56");
  assert.equal(JSON.stringify(calls), JSON.stringify([
    { url: "/api/parkview/registration/start", body: {} },
    {
      url: "/api/parkview/registration/confirm",
      body: { requestId: "0123456789abcdef0123456789abcdef", code: "123456" },
    },
  ]));
});

test("cancel after start does not confirm or persist the request id", async () => {
  const calls = [];
  const result = await run({
    post: async (url, body) => {
      calls.push({ url, body });
      return { ok: true, requestId: "0123456789abcdef0123456789abcdef" };
    },
    requestCode: async () => null,
  });

  assert.equal(result.status, "cancelled");
  assert.equal(calls.length, 1);
  assert.equal(JSON.stringify(calls[0]), JSON.stringify({ url: "/api/parkview/registration/start", body: {} }));
});

test("backend errors are shown and do not trigger another automatic start", async () => {
  const calls = [];
  const errors = [];
  const result = await run({
    post: async (url, body) => {
      calls.push({ url, body });
      if (url.endsWith("/start")) return { ok: true, requestId: "0123456789abcdef0123456789abcdef" };
      const error = new Error("등록 코드가 만료되었습니다.");
      error.status = 410;
      throw error;
    },
    requestCode: async () => "123456",
    onError: (message) => errors.push(message),
  });

  assert.equal(result.status, "error");
  assert.equal(calls.filter((call) => call.url.endsWith("/start")).length, 1);
  assert.deepEqual(errors, ["등록 코드가 만료되었습니다."]);
});

test("a network failure is surfaced without opening the code prompt", async () => {
  const errors = [];
  let prompted = false;
  const result = await run({
    post: async () => { throw new TypeError("Failed to fetch"); },
    requestCode: async () => { prompted = true; return "123456"; },
    onError: (message) => errors.push(message),
  });

  assert.equal(result.status, "error");
  assert.equal(prompted, false);
  assert.deepEqual(errors, ["콤마와 연결할 수 없습니다. 네트워크를 확인한 뒤 다시 시도하세요."]);
});

test("invalid request ids fail closed before prompting for a code", async () => {
  const errors = [];
  let prompted = false;
  const result = await run({
    post: async () => ({ ok: true, requestId: "not-a-request-id" }),
    requestCode: async () => { prompted = true; return "123456"; },
    onError: (message) => errors.push(message),
  });

  assert.equal(result.status, "error");
  assert.equal(prompted, false);
  assert.deepEqual(errors, ["등록 요청을 시작하지 못했습니다."]);
});
