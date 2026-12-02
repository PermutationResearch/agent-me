import assert from "node:assert/strict";
import { test } from "node:test";
import { chmod, mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import type { AddressInfo } from "node:net";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
import { Store } from "../src/storage";
import { Optimizer, DEFAULT_OLLAMA_MODEL } from "../src/optimization";
import { extractTraces, reviewRecords, prepareExport } from "../src/traces";

// A stand-in for the Python bridge keeps these tests about start()/get() behavior: it answers
// --check and --preflight, and --request writes whatever result FAKE_RESULT names.
const fakePython = (budgetFloor: number) => `#!/bin/sh
case "$*" in
  *--check*) echo '{"available": true}';;
  *--preflight*) python3 - "$@" <<'PY'
import json, sys
request = json.load(open(sys.argv[sys.argv.index("--request") + 1]))
if request["max_metric_calls"] < ${budgetFloor}:
    print(json.dumps({"ok": False, "error": "This selection requires at least ${budgetFloor} metric calls; the request allows %d." % request["max_metric_calls"]})); sys.exit(1)
print(json.dumps({"ok": True}))
PY
  ;;
  *) out="$6"; printf '%s' "$FAKE_RESULT" > "$out";;
esac
`;

async function setup(models: string[] | "down", budgetFloor = 8) {
  const root = await mkdtemp(join(tmpdir(), "agent-me-optimization-"));
  const store = new Store(join(root, "state"));
  const source = join(root, "trace.jsonl");
  await writeFile(source, JSON.stringify({ type: "user", message: { content: "Fictional selected request" } }));
  const extracted = await extractTraces(store, [source]);
  const reviewed = await reviewRecords(store, { extraction_id: extracted.extraction_id });
  const exported = await prepareExport(store, { extraction_id: extracted.extraction_id, event_ids: [reviewed.records[0].id], intent: "personal_export" }, async () => true);
  const python = join(root, "fake-python.sh");
  await writeFile(python, fakePython(budgetFloor)); await chmod(python, 0o755);
  const http = createServer((req, res) => { res.setHeader("Content-Type", "application/json"); res.end(JSON.stringify({ models: models === "down" ? [] : models.map(name => ({ name })) })); });
  let url = "http://127.0.0.1:9";
  if (models !== "down") { await new Promise<void>(resolve => http.listen(0, "127.0.0.1", resolve)); url = `http://127.0.0.1:${(http.address() as AddressInfo).port}`; }
  const optimizer = new Optimizer(store, { python, ollamaUrl: url });
  const input = { export_id: exported.export_id, seed: "Be helpful.", objective: "Stay grounded.", model: "fixture-model" };
  const cleanup = async () => { await optimizer.close(); if (http.listening) await new Promise(resolve => http.close(resolve)); await rm(root, { recursive: true, force: true }); };
  return { store, optimizer, input, cleanup };
}
/** Local Ollama runs never ask: a request to approve one fails the test. */
const neverAsked = async () => { throw new Error("A local run asked for remote approval."); };
const results = (store: Store) => readdir(join(store.root, "optimization-results")).catch(() => [] as string[]);

test("a missing local model fails start() with the pull command and creates no job", async () => {
  const { store, optimizer, input, cleanup } = await setup(["other-model:latest"]);
  try {
    await assert.rejects(() => optimizer.start(input, neverAsked), /"fixture-model" is not installed.*ollama pull fixture-model/);
    assert.deepEqual(await results(store), []);
  } finally { await cleanup(); }
});

test("an unreachable Ollama fails start() before any job exists", async () => {
  const { store, optimizer, input, cleanup } = await setup("down");
  try {
    await assert.rejects(() => optimizer.start(input, neverAsked), /Ollama is not reachable.*ollama pull fixture-model/);
    assert.deepEqual(await results(store), []);
  } finally { await cleanup(); }
});

test("the default model is the one documented in docs/MCP.md", async () => {
  assert.equal(DEFAULT_OLLAMA_MODEL, "qwen2.5:1.5b");
  assert.match(await readFile(fileURLToPath(new URL("../../docs/MCP.md", import.meta.url)), "utf8"), /qwen2\.5:1\.5b/);
});

test("a budget below the dataset minimum is rejected before a process is spawned", async () => {
  const { store, optimizer, input, cleanup } = await setup(["fixture-model:latest"], 40);
  try {
    await assert.rejects(() => optimizer.start({ ...input, max_metric_calls: 12 }, neverAsked), /at least 40 metric calls.*No model work was launched/);
    assert.deepEqual(await results(store), []);
  } finally { await cleanup(); }
});

for (const [name, improved, adoptable] of [["an adoptable candidate", true, true], ["a candidate without a verdict", null, false]] as const) {
  test(`${name} is saved for adoption only when adoptable`, async () => {
    const { store, optimizer, input, cleanup } = await setup(["fixture-model:latest"]);
    process.env.FAKE_RESULT = JSON.stringify({ status: "completed", result: { best_artifact: "Better prompt.", improved, adoptable } });
    try {
      const started = await optimizer.start(input, neverAsked);
      const done = await optimizer.get(started.job_id, 20) as Record<string, any>;
      assert.equal(done.status, "completed");
      const candidates = await readdir(join(store.root, "optimization-candidates")).catch(() => [] as string[]);
      if (adoptable) {
        assert.equal(done.candidate_path, store.path("optimization-candidates", started.job_id));
        assert.deepEqual(JSON.parse(await readFile(done.candidate_path, "utf8")), { artifact: "Better prompt.", adoptable: true, promotion_performed: false });
      } else {
        assert.equal(done.candidate_path, undefined);
        assert.deepEqual(candidates, []);
      }
    } finally { delete process.env.FAKE_RESULT; await cleanup(); }
  });
}
