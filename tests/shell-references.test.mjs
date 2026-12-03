import assert from "node:assert/strict";
import {mkdtemp, rm, writeFile} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import test from "node:test";
import {ShellReferences} from "../shell-references.mjs";

const rows = Array.from({length: 42}, (_, i) => `row ${i}: engineering value ${i * 0.173} and its current revision\r\n`);
async function withDir(run) {
  const dir = await mkdtemp(join(tmpdir(), "shell-evidence-"));
  try { await run(dir); } finally { await rm(dir, {recursive:true, force:true}); }
}

test("keeps edited rows and restores original UTF-8 bytes and CRLFs", () => withDir(async dir => {
  const ref = new ShellReferences(dir);
  const initial = rows.join("");
  assert.equal(await ref.summarize(initial), initial);
  const edit = rows.with(21, "第 22 行：revised scope\r\n").join("") + "new final line";
  const output = await ref.summarize(edit);
  assert.ok(output.includes("第 22 行：revised scope") && output.includes("new final line"));
  assert.ok(output.includes("lines 1–21") && output.includes("lines 23–42"));
  const file = [...ref.paths][0];
  assert.ok(ref.has(file));
  assert.deepEqual(await ref.read(file), Buffer.from(edit));
  assert.ok(!ref.has(join(dir, "models.json")));
  assert.throws(() => ref.read(join(dir, "models.json")), /Unknown/);
}));

test("keeps short results and never cites a response too long for Pi to display", () => withDir(async dir => {
  const ref = new ShellReferences(dir);
  const huge = "a".repeat(45000) + "\n" + rows.join("");
  assert.equal(await ref.summarize(huge), huge);
  assert.equal(await ref.summarize(rows.join("")), rows.join(""));
  assert.equal(await ref.summarize("important 2.1"), "important 2.1");
}));

test("shows all output if the original cannot be retained and isolates task sessions", () => withDir(async dir => {
  await writeFile(join(dir, "shell-evidence"), "blocked");
  const ref = new ShellReferences(dir);
  const text = rows.join("");
  await ref.summarize(text);
  assert.equal(await ref.summarize(text), text);
  assert.equal(new ShellReferences(dir).paths.size, 0);
}));
