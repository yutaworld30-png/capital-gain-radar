import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { dispatchRefresh, default as worker } from "../cloudflare/update-watchdog/worker.mjs";

test("backup dispatch requests a freshness-gated run", async () => {
  let request;
  await dispatchRefresh({ GITHUB_DISPATCH_TOKEN: "test-token" }, async (url, options) => {
    request = { url, options };
    return { status: 200 };
  });
  assert.match(request.url, /deploy-cloudflare-private\.yml\/dispatches$/);
  assert.equal(request.options.method, "POST");
  assert.equal(request.options.headers.Authorization, "Bearer test-token");
  assert.deepEqual(JSON.parse(request.options.body), {
    ref: "main",
    inputs: { force_refresh: "false" },
  });
});

test("missing token never sends a request", async () => {
  await assert.rejects(dispatchRefresh({}, () => {
    throw new Error("unexpected network request");
  }), /not configured/);
});

test("GitHub rejection reports only the status", async () => {
  await assert.rejects(
    dispatchRefresh({ GITHUB_DISPATCH_TOKEN: "private-token" }, async () => ({ status: 403 })),
    (error) => error.message === "Workflow dispatch failed (HTTP 403)" &&
      !error.message.includes("private-token"),
  );
});

test("scheduled handler fails closed when the secret is missing", async () => {
  let pending;
  worker.scheduled({ cron: "30 9 * * mon-fri" }, {}, {
    waitUntil(promise) { pending = promise; },
  });
  assert.equal(typeof pending?.then, "function");
  await assert.rejects(pending, /not configured/);
});

test("US after-close schedule dispatches its separate workflow", async () => {
  let pending;
  const requests = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, options) => {
    requests.push({ url, options });
    return { status: 204 };
  };
  try {
    worker.scheduled({ cron: "45 21 * * mon-fri" }, { GITHUB_DISPATCH_TOKEN: "test-token" }, {
      waitUntil(promise) { pending = promise; },
    });
    await pending;
  } finally {
    globalThis.fetch = originalFetch;
  }
  assert.equal(requests.length, 1);
  assert.match(requests[0].url, /update-us-market-private\.yml\/dispatches$/);
  assert.deepEqual(JSON.parse(requests[0].options.body), { ref: "main" });
});

test("unknown schedule never dispatches", () => {
  assert.throws(() => worker.scheduled({ cron: "0 0 * * sun" }, {
    GITHUB_DISPATCH_TOKEN: "test-token",
  }, { waitUntil() { throw new Error("unexpected dispatch"); } }), /Unknown watchdog schedule/);
});

test("backup schedule and workflow input stay aligned", () => {
  const config = JSON.parse(readFileSync(
    new URL("../cloudflare/update-watchdog/wrangler.jsonc", import.meta.url), "utf8",
  ));
  assert.equal(config.workers_dev, false);
  assert.deepEqual(config.secrets.required, ["GITHUB_DISPATCH_TOKEN"]);
  assert.deepEqual(config.triggers.crons, [
    "30 9 * * mon-fri", "30 12 * * mon-fri", "45 21 * * mon-fri",
  ]);
  const workflow = readFileSync(
    new URL("../.github/workflows/deploy-cloudflare-private.yml", import.meta.url), "utf8",
  );
  assert.match(workflow, /force_refresh:\s*\n\s*description:.*\n\s*type: boolean\s*\n\s*default: true/);
  assert.match(workflow, /\[ "\$EVENT_NAME" = "workflow_dispatch" \] && \[ "\$FORCE_REFRESH" != "false" \]/);
});

test("watchdog deploy workflow preflight checks never print secrets or response bodies", () => {
  const workflow = readFileSync(
    new URL("../.github/workflows/deploy-update-watchdog.yml", import.meta.url), "utf8",
  );
  assert.match(workflow, /Preflight token and Worker access checks/);
  assert.match(workflow, /workers\/services\/capital-gain-radar-update-watchdog/);
  assert.match(workflow, /deploy-cloudflare-private\.yml/);
  assert.match(workflow, /update-us-market-private\.yml/);
  assert.match(workflow, /if: always\(\)\s*\n\s*run: rm -f "\$RUNNER_TEMP\/watchdog-secrets\.json"/);
  const curlInvocations = workflow.match(/curl[\s\S]*?"https:\/\/api\.[^"]+"/g) || [];
  assert.equal(curlInvocations.length, 2);
  for (const call of curlInvocations) {
    assert.match(call, /-o \/dev\/null/);
    assert.match(call, /-w "%\{http_code\}"/);
  }
  assert.doesNotMatch(workflow, /echo[^\n]*\$(?:\{)?(?:WATCHDOG_GITHUB_TOKEN|CLOUDFLARE_API_TOKEN|CLOUDFLARE_WORKERS_API_TOKEN|CLOUDFLARE_ACCOUNT_ID)/);
});
