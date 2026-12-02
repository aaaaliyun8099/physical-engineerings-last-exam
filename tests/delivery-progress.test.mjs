import assert from "node:assert/strict";
import {test} from "node:test";
import {firstWriteCheckpoint} from "../delivery-progress.ts";

const file = (path) => ({path});
const event = (toolName, input = {}, isError = false) => ({
  type: "tool_result", toolCallId: "t", toolName, input, isError,
  content: [{type: "text", text: "original tool result"}],
  structuredContent: {count: 1},
});
const declare = (files) => event("declare_deliverables", {files});
const reads = async (hook, n) => {
  const responses = [];
  for (let i = 0; i < n; i++) responses.push(await hook(event("read")));
  return responses.filter(Boolean);
};

test("a temporary helper does not satisfy the declared target; exactly one nudge preserves tool results", async () => {
  const hook = firstWriteCheckpoint("/task", async () => [[20, 100, 1]]);
  await hook(declare([file("output/solution.py")]));
  await hook(event("write", file("/tmp/view.py")));
  assert.equal((await reads(hook, 3)).length, 0);
  const nudge = await hook(event("bash"));
  assert.equal(nudge.content[0].text, "original tool result");
  assert.equal(nudge.structuredContent.count, 1);
  assert.match(nudge.content.at(-1).text, /runnable first increment/);
  assert.equal((await reads(hook, 15)).length, 0);
});

test("properly targeted writes suppress the reminder, even before declaration", async () => {
  for (const early of [true, false]) {
    const hook = firstWriteCheckpoint("/task", async () => [null]);
    const write = event("write", file("output/../output/f"));
    if (early) await hook(write);
    await hook(declare([file("/task/output/f")]));
    if (!early) await hook(write);
    assert.equal((await reads(hook, 7)).length, 0);
  }
});

test("file made through bash suppresses the reminder, unchanged starter file does not", async () => {
  for (const changed of [true, false]) {
    let counter = 0;
    const hook = firstWriteCheckpoint("/task", async () => [[21, changed ? ++counter : 10, 1]]);
    await hook(declare([file("out.py")]));
    assert.equal((await reads(hook, 5)).length, changed ? 0 : 1);
  }
});

test("MCP-only contracts skip file nudges; absent contracts and failed writes give conditional guidance", async () => {
  const toolsOnly = firstWriteCheckpoint("/task", async () => { throw Error("must not inspect"); });
  await toolsOnly(declare([]));
  assert.equal((await reads(toolsOnly, 8)).length, 0);
  const fallback = firstWriteCheckpoint("/task", async () => undefined);
  await fallback(event("write", file("out.py"), true));
  const [nudge] = await reads(fallback, 4);
  assert.match(nudge.content.at(-1).text, /only an application action/);
});
