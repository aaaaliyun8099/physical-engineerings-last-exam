import assert from "node:assert/strict";
import {execFile} from "node:child_process";
import {createServer} from "node:http";
import {mkdtemp, mkdir, readFile, rm, writeFile} from "node:fs/promises";
import {tmpdir} from "node:os";
import path from "node:path";
import test from "node:test";
import {fileURLToPath} from "node:url";
import {promisify} from "node:util";

const exec=promisify(execFile);
const cli=fileURLToPath(new URL("../node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js",import.meta.url));
const extension=fileURLToPath(new URL("../delivery-progress.ts",import.meta.url));
const marker="Your previous response reached its output limit.";

async function runScenario(repeats, fromBrief=false) {
  const root=await mkdtemp(path.join(tmpdir(),"truncated-test-"));
  const agent=path.join(root,"agent"), task=path.join(root,"project");
  await Promise.all([mkdir(agent),mkdir(task)]);
  const output=path.join(task,"generated.py"),contract=path.join(agent,"deliverables.json");
  if(!fromBrief)await writeFile(contract,JSON.stringify({files:[{path:"generated.py"}]}));
  const requests=[];
  let probes=0;
  const server=createServer(async (req,res)=>{
    try {
      const parts=[];for await(const part of req)parts.push(part);
      const payload=JSON.parse(Buffer.concat(parts));
      if(req.url==="/exec"){
        ++probes;
        const result=await exec("/bin/sh",["-c",payload.command],{cwd:task,timeout:7000});
        res.end(JSON.stringify({exit_code:0,output:result.stdout}));return;
      }
      assert.equal(req.url,"/v1/chat/completions");
      requests.push(payload);
      if(requests.length>3)throw new Error("unexpected extra provider request");
      let deltas=[{role:"assistant",reasoning_content:"Synthetic incomplete turn."}], finish="length";
      if(requests.length===2){
        const args=JSON.stringify({path:output,content:"print(7)\n"});
        deltas=[{role:"assistant",tool_calls:[{index:0,id:"fixture-write",type:"function",
          function:{name:"write",arguments:repeats?args.slice(0,-1):args}}]}];
        finish=repeats?"length":"tool_calls";
      } else if(requests.length===3) {
        deltas=[{role:"assistant",content:"Wrote the synthetic file."}];finish="stop";
      }
      const packet=(delta,finish_reason)=>({id:"test",model:"glm-5.4",object:"chat.completion.chunk",
        choices:[{index:0,delta,finish_reason}]});
      const frames=[...deltas.map(d=>packet(d,null)),packet({},finish),{id:"test",model:"glm-5.4",choices:[],
        usage:{prompt_tokens:320,completion_tokens:finish==="length"?32768:10,total_tokens:finish==="length"?33088:330}}];
      res.writeHead(200,{"Content-Type":"text/event-stream"});
      res.end(frames.map(f=>"data: "+JSON.stringify(f)+"\n\n").join("")+"data: [DONE]\n\n");
    }catch(error){res.writeHead(400);res.end(String(error));}
  });
  await new Promise(ok=>server.listen(0,"127.0.0.1",ok));
  try {
    const relay="http://127.0.0.1:"+server.address().port;
    const env={PATH:process.env.PATH,HOME:root,PI_CODING_AGENT_DIR:agent,PI_OFFLINE:"1",PI_SKIP_VERSION_CHECK:"1",PI_TELEMETRY:"0",
      PLE_GLM_RECOVERY:"1",PLE_CONTRACT_FILE:contract,TASK_RELAY_URL:relay,TASK_WORKDIR:task};
    if(fromBrief)env.PLE_BRIEF_DELIVERABLE_PATHS=JSON.stringify(["generated.py"]);
    await writeFile(path.join(agent,"models.json"),JSON.stringify({providers:{model:{api:"openai-completions",baseUrl:relay+"/v1",apiKey:"mock",
      models:[{id:"glm-5.4",name:"glm-5.4",input:["text","image"],reasoning:true,contextWindow:512000,maxTokens:32768,
        thinkingLevelMap:{max:"max"},compat:{thinkingFormat:"zai",zaiToolStream:true,supportsReasoningEffort:true,
          requiresReasoningContentOnAssistantMessages:true,supportsDeveloperRole:false,supportsStore:false,maxTokensField:"max_tokens"}}]}}}));
    const proc=exec(process.execPath,[cli,"--offline","--print","--mode","json","--session",path.join(root,"fixture.jsonl"),
      "-nc","-ns","-np","-na","-ne","--tools","write","-e",extension,"--provider","model","--model","glm-5.4",
      "--thinking","max",fromBrief?"Write the runnable synthetic output to generated.py.":"Implement the fixture."],{env,cwd:task,timeout:30000,maxBuffer:2<<20});
    proc.child.stdin.end();
    await proc;
    const sessionEntries=(await readFile(path.join(root,"fixture.jsonl"),"utf8")).trim().split("\n").map(JSON.parse);
    const lengthMessages=sessionEntries.filter(e=>e.type==="message"&&e.message.stopReason==="length");
    assert.equal(lengthMessages.length,repeats?2:1);
    for(const e of lengthMessages)assert.equal(e.message.usage.output,32768);
    assert.equal(requests.length,repeats?2:3);
    assert.equal(requests[0].max_tokens,32768);
    assert.doesNotMatch(JSON.stringify(requests[0].messages),new RegExp(marker));
    assert.match(JSON.stringify(requests[1].messages),new RegExp(marker));
    assert.ok(JSON.stringify(requests[1].messages).includes("generated.py"));
    assert.equal(sessionEntries.filter(e=>e.customType==="declared-output-after-truncation").length,1);
    assert.ok(probes>=1);
    if(repeats){
      await assert.rejects(readFile(output),{code:"ENOENT"});
      const rejected=sessionEntries.find(e=>e.type==="message"&&e.message.role==="toolResult"&&
        e.message.toolCallId==="fixture-write");
      assert.ok(rejected?.message.isError);
      assert.match(JSON.stringify(rejected.message.content),/not executed/);
    } else {
      const data=await readFile(output,"utf8");
      assert.equal(data,"print(7)\n");
      assert.equal((await exec("python3",[output],{cwd:task})).stdout.trim(),"7");
      assert.ok(requests[2].messages.some(m=>m.role==="tool"&&m.tool_call_id==="fixture-write"));
    }
  } finally {
    server.closeAllConnections();await new Promise(ok=>server.close(ok));await rm(root,{recursive:true,force:true});
  }
}

test("pinned Pi recovers one 32768-token stop with a complete write and an executable output",()=>runScenario(false));
test("a second 32768-token stop with partial write arguments terminates without executing them",()=>runScenario(true));
test("literal output from the original brief recovers a real file when declaration was never called",()=>runScenario(false,true));
