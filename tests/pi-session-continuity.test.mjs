import assert from "node:assert/strict";
import {execFile} from "node:child_process";
import {mkdir, mkdtemp, readFile, rm, writeFile} from "node:fs/promises";
import {createServer} from "node:http";
import {tmpdir} from "node:os";
import path from "node:path";
import test from "node:test";
import {fileURLToPath} from "node:url";
import {promisify} from "node:util";

const exec = promisify(execFile);
const cli = fileURLToPath(new URL("../node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js", import.meta.url));

test("the repair request retains the original task and the first agent response", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "pi-session-test-"));
  const requests = [];
  const description = "Synthetic job Q17 asks for a cable length.";
  const finding = "The computed cable length is 1375 fictional units.";
  const provider = createServer(async (req,res) => {
    const body = [];
    for await (const part of req) body.push(part);
    requests.push(JSON.parse(Buffer.concat(body)).messages);
    const events = [{role:"assistant"}, {content:finding}, {}].map((delta,i) => ({
      id:"test",object:"chat.completion.chunk",model:"mock",created:0,
      choices:[{index:0,delta,finish_reason:i===2?"stop":null}]
    }));
    res.writeHead(200,{"Content-Type":"text/event-stream"});
    res.end(events.map(e=>"data: "+JSON.stringify(e)+"\n\n").join("")+"data: [DONE]\n\n");
  });
  await new Promise(ok => provider.listen(0,"127.0.0.1",ok));
  try {
    async function runPair(label, legacy) {
      const scratch=path.join(dir,label), agent=path.join(scratch,"agent");
      await mkdir(agent,{recursive:true});
      await writeFile(path.join(agent,"models.json"),JSON.stringify({providers:{local:{
        baseUrl:`http://127.0.0.1:${provider.address().port}/v1`,api:"openai-completions",apiKey:"local-test",
        models:[{id:"mock",name:"mock",contextWindow:64000,maxTokens:2048,input:["text"]}]
      }}}));
      const env={PATH:process.env.PATH,HOME:scratch,PI_CODING_AGENT_DIR:agent,PI_OFFLINE:"1",PI_SKIP_VERSION_CHECK:"1",PI_TELEMETRY:"0"};
      if (process.env.SystemRoot) env.SystemRoot=process.env.SystemRoot;
      const sessions=legacy?agent:path.join(agent,"runs"); await mkdir(sessions,{recursive:true});
      const log=path.join(sessions,"task.jsonl");
      const args=[cli,"--offline","--print","--mode","json","--session",log,"-nc","-ns","-np","-na","-ne","-nbt",
        "--provider","local","--model","mock","--thinking","off"];
      async function invoke(prompt) {
        const proc=exec(process.execPath,[...args,prompt],{cwd:scratch,env,timeout:30000,maxBuffer:2<<20});
        proc.child.stdin.end();
        await proc;
        return JSON.parse((await readFile(log,"utf8")).split("\n")[0]).id;
      }
      const first=await invoke(description);
      const second=await invoke("Review your calculation.");
      const payload=JSON.stringify(requests.at(-1));
      return {same_session:first===second,prior_task:payload.includes(description),prior_answer:payload.includes(finding)};
    }
    if(process.env.PI_COMPARE_OLD_ROOT) console.log("legacy",await runPair("legacy",true));
    const fixed=await runPair("fixed",false);
    assert.deepEqual(fixed,{same_session:true,prior_task:true,prior_answer:true});
    if(process.env.PI_COMPARE_OLD_ROOT) console.log("corrected",fixed);
  } finally {
    provider.closeAllConnections();
    await new Promise(ok=>provider.close(ok));
    await rm(dir,{recursive:true,force:true});
  }
});
