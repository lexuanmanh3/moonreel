import "./helpers/test-env.mjs";
import assert from "node:assert/strict";
import test from "node:test";
import { getDb } from "../src/db/index";
import { classifyProviderError, executeOrResumeGenerationJob } from "../src/lib/generation/reliability-engine";
import { generateThumbnail } from "../src/lib/pipeline/jobs";
import { Muse2ApiProvider, MuseProxyError, MuseRefusedError } from "../src/lib/providers/muse2api";

const failure = "[MUSE_PROXY_ERROR] Proxy timeout";
const provider = new Muse2ApiProvider();

test("Muse proxy errors stop chat before quota, region and transient-error routing", async (t) => {
  const message = "[MUSE_PROXY_ERROR] Proxy 403";
  const fetch = t.mock.method(globalThis, "fetch", async () =>
    Response.json({ error: { message, type: "server_error" } }, { status: 502 }),
  );
  await assert.rejects(provider.chat("offline"), (error) => {
    assert.ok(error instanceof MuseProxyError);
    assert.deepEqual(classifyProviderError(error), {
      category: "NETWORK_UNREACHABLE", retryable: false, pausesOnQuota: false, message,
    });
    return true;
  });
  assert.equal(fetch.mock.callCount(), 1);
  assert.equal(classifyProviderError(new Error("timeout")).retryable, true);
});

test("a failed Muse video proxy task causes no download or resubmission", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async (_url: unknown, init?: RequestInit) =>
    Response.json(init?.method === "POST" ? { task_id: "test" } : { status: "failed", error: failure }),
  );
  await assert.rejects(
    provider.generateVideo({ prompt: "offline", aspectRatio: "9:16", durationSeconds: 5 }),
    MuseProxyError,
  );
  assert.equal(fetch.mock.callCount(), 2);
  assert.equal(classifyProviderError(new Error(failure)).retryable, false);
});

test("thumbnail worker skips both immediate image retry and fallback to another frame", async (t) => {
  const db = getDb();
  const updates: Record<string, unknown>[] = [];
  const project = {
    thumbnail: { prompt: "offline", scene: 1 }, niche: {}, cast: [], aspectRatio: "9:16",
    scenes: [{ keyframePath: "unused.png" }],
  };
  t.mock.method(db.query.projects, "findFirst", async () => project);
  t.mock.method(db, "update", () => ({
    set: (values: Record<string, unknown>) => ({ where: () => updates.push(values) }),
  }));
  const fetch = t.mock.method(globalThis, "fetch", async (_url: unknown, init?: RequestInit) =>
    Response.json(init?.method === "POST" ? { task_id: "test" } : { status: "failed", error: failure }),
  );
  await generateThumbnail("test-project");
  assert.equal(fetch.mock.callCount(), 2);
  assert.equal(updates.at(-1)?.thumbnailStatus, "failed");
  assert.equal(updates.at(-1)?.thumbnailError, failure);
});

test("duplicate delivery of a stopped proxy job only reads its terminal state", async (t) => {
  const payload = { status: "FAILED_TERMINAL", lastErrorMessage: failure };
  const select = t.mock.method(getDb(), "select", () => ({
    from: () => ({ where: () => ({ limit: async () => [{ ...payload, jobPayload: payload }] }) }),
  }));
  assert.deepEqual(await executeOrResumeGenerationJob({ jobId: "test" }), payload);
  assert.equal(select.mock.callCount(), 1);
});

test("a regular Muse refusal still follows the refusal path", async (t) => {
  t.mock.method(globalThis, "fetch", async (_url: unknown, init?: RequestInit) =>
    Response.json(init?.method === "POST" ? { task_id: "test" } : { status: "failed", error: "仅返回文本: declined" }),
  );
  await assert.rejects(provider.generateImage({ prompt: "offline", aspectRatio: "1:1" }), MuseRefusedError);
});

test("a video that failed verification cannot be resubmitted by the worker", () => {
  const error = classifyProviderError(new Error("[MUSE_VIDEO_INVALID] missing file"));
  assert.equal(error.retryable, false);
  assert.equal(error.category, "ARTIFACT_VALIDATION_FAILED");
});
