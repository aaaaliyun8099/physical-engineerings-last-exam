import assert from "node:assert/strict";
import {test} from "node:test";
import {mkdtemp, writeFile, rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import path from "node:path";
import {declaredPaths, firstWriteCheckpoint, truncationCheckpoint} from "../delivery-progress.ts";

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

function lengthTurn(content = [], toolResults = []) {
  return {type:"turn_end", message:{role:"assistant", stopReason:"length", content}, toolResults};
}

test("only an empty final GLM length stop with an existing declaration asks for a file", async () => {
  const ctx={model:{id:"glm-5.4"},sessionManager:{getBranch:()=>[]}};
  const hook=truncationCheckpoint("/task",async()=>["/task/output.py"],async()=>[null]);
  assert.equal(await hook(lengthTurn(),{...ctx,model:{id:"deepseek-flash"}}),undefined);
  const textTurn=lengthTurn([{type:"text",text:"Delivered."}]);
  assert.equal((await hook(textTurn,ctx)).continue,true);
  const withFile=truncationCheckpoint("/task",async()=>["/task/output.py"],async()=>["a".repeat(64)]);
  assert.equal(await withFile(textTurn,ctx),undefined);
  assert.equal(await hook(lengthTurn([],[{isError:false}]),ctx),undefined);
  assert.equal(await truncationCheckpoint("/task",async()=>[])(lengthTurn(),ctx),undefined);
  assert.equal(await hook({...lengthTurn(),message:{role:"assistant",stopReason:"stop",content:[]}},ctx),undefined);
  const n=await hook(lengthTurn([{type:"toolCall",name:"write",arguments:{}}],[{isError:true}]),ctx);
  assert.equal(n.continue,true);assert.match(n.entries[0].content,/"\/task\/output.py"/);
});

test("progress needs a successful tool and a new nonempty digest across session restarts", async () => {
  const targets=async()=>["/task/keep.py","/task/new.py"];
  const state=[];
  const ctx={model:{id:"glm-5.4"},sessionManager:{getBranch:()=>state},abort(){this.stops++;},stops:0};
  let hashes=["a".repeat(64),null];
  const next=()=>truncationCheckpoint("/task",targets,async()=>hashes)(lengthTurn(),ctx);
  let n=await next();state.push(...n.entries);assert.match(n.entries[0].content,/new.py/);
  assert.equal(await next(),undefined);assert.equal(ctx.stops,1);
  state.push({type:"message",message:{role:"toolResult",isError:false}});
  assert.equal(await next(),undefined);assert.equal(ctx.stops,2);
  hashes=[null,null];assert.equal(await next(),undefined);assert.equal(ctx.stops,3);
  hashes=undefined;assert.equal(await next(),undefined);assert.equal(ctx.stops,4);
  hashes=["a".repeat(64),"b".repeat(64)];
  n=await next();assert.equal(n.continue,true);state.push(...n.entries);
  state.push({type:"message",message:{role:"toolResult",isError:true}});
  hashes=["c".repeat(64),"b".repeat(64)];
  assert.equal(await next(),undefined);assert.equal(ctx.stops,5);
});

test("select project-local declared outputs first and use only literal brief outputs as fallback", async()=>{
  const root=await mkdtemp(path.join(tmpdir(),"contract-"));
  const contract=path.join(root,"contract.json");
  const env={PLE_CONTRACT_FILE:contract,PLE_BRIEF_DELIVERABLE_PATHS:JSON.stringify(["deliverables/out.py","../external","/outside","a/../deliverables/out.py",".","bad\u0000path"])};
  try {
    for (const contents of [undefined,{files:[]},{files:[{path:"../../outside"}]}]) {
      if(contents)await writeFile(contract,JSON.stringify(contents));
      assert.deepEqual(await declaredPaths("/task",env),["/task/deliverables/out.py"]);
    }
    await writeFile(contract,JSON.stringify({files:[{path:"other.py"}]}));
    assert.deepEqual(await declaredPaths("/task",env),["/task/other.py"]);
    await writeFile(contract,JSON.stringify({files:[]}));
    for(const value of [undefined,"not-json","[]"])assert.deepEqual(await declaredPaths("/task",{...env,PLE_BRIEF_DELIVERABLE_PATHS:value}),[]);
    const many=Array.from({length:40},(_,i)=>`output/${i}.txt`);
    assert.equal((await declaredPaths("/task",{PLE_BRIEF_DELIVERABLE_PATHS:JSON.stringify(many)})).length,32);
  }finally{await rm(root,{recursive:true,force:true});}
});
