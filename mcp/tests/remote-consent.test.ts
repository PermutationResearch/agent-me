import assert from "node:assert/strict";
import { test } from "node:test";
import { mkdtemp, writeFile, rm, readdir } from "node:fs/promises";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { Store } from "../src/storage";
import { Optimizer } from "../src/optimization";
import { extractTraces, reviewRecords, prepareExport } from "../src/traces";
import type { ConsentRequest } from "../src/consent";

test("remote optimization rejects a refused approval, a changed checksum and paid model before creating a job", async () => {
  const root = await mkdtemp(join(tmpdir(), "agent-me-remote-consent-"));
  const store = new Store(join(root, "state"));
  const source = join(root, "trace.jsonl");
  const optimizer = new Optimizer(store, { python: process.env.AGENT_ME_OPTIMIZATION_PYTHON ?? "python3", provider: "openrouter" });
  try {
    await writeFile(source, JSON.stringify({ type: "user", message: { content: "Fictional selected request" } }));
    const extracted = await extractTraces(store, [source]);
    const reviewed = await reviewRecords(store, { extraction_id: extracted.extraction_id });
    const exported = await prepareExport(store, { extraction_id: extracted.extraction_id, event_ids: [reviewed.records[0].id], intent: "personal_export" }, async () => true);
    const input = { export_id: exported.export_id, seed: "Be helpful.", objective: "Stay grounded.", model: "fixture/model:free" };
    const asked: ConsentRequest[] = [];
    const refuse = async (request: ConsentRequest) => { asked.push(request); return false; };
    await assert.rejects(() => optimizer.start({ ...input, expected_sha256: exported.sha256 }, refuse), /did not approve.*No remote request was made/);
    assert.equal(asked.length, 1);
    assert.match(asked[0].destination, /^https:\/\/openrouter\.ai\/api\/v1, model fixture\/model:free/);
    assert.deepEqual({ ...asked[0], destination: undefined, details: undefined }, { action: "remote_processing", destination: undefined, sha256: exported.sha256, records: 1, conversations: 1, intent: "personal_export", uses: [], details: undefined });
    await assert.rejects(() => optimizer.start(input, refuse), /exact expected_sha256/);
    await assert.rejects(() => optimizer.start({ ...input, expected_sha256: "0".repeat(64) }, refuse), /exact expected_sha256/);
    await assert.rejects(() => optimizer.start({ ...input, model: "fixture/paid", expected_sha256: exported.sha256 }, refuse), /free models only/);
    assert.equal(asked.length, 1, "checks that fail locally never ask the person");
    assert.equal((await readdir(store.root)).includes("optimization-requests"), false);
    assert.equal((await readdir(store.root)).includes("optimization-results"), false);
  } finally { await optimizer.close(); await rm(root, { recursive: true, force: true }); }
});
