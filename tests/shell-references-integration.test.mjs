import test from "node:test";
import assert from "node:assert/strict";
import {createServer} from "node:http";
import {mkdtemp, rm} from "node:fs/promises";
import os from "node:os";
import path from "node:path";

test("real Pi bash preserves changed evidence and Pi read reopens omitted rows", async () => {
  const session = await mkdtemp(path.join(os.tmpdir(), "pi-study-"));
  const source = Array.from({length:60}, (_,i) => `specification row ${i}: revision B, cable distance ${i+11}\n`).join("");
  let reply = source, exit = 0;
  const routes = [];
  const relay = createServer(async (req,res) => {
    for await (const _ of req) {}
    routes.push(req.url);
    res.setHeader("Content-Type","application/json");
    res.end(JSON.stringify({exit_code:exit,output:reply}));
  });
  await new Promise(ok => relay.listen(0,"127.0.0.1",ok));
  try {
    Object.assign(process.env, {TASK_WORKDIR:"/work",PI_CODING_AGENT_DIR:session,
      PLE_STUDY_TOOLS:session,TASK_RELAY_URL:`http://127.0.0.1:${relay.address().port}`});
    const {default:register} = await import("../task-tools.ts");
    const tools = {};
    register({on(){}, registerTool(t){tools[t.name]=t;}});
    const ctx = {cwd:"/work",sessionManager:{getSessionId:()=>"synthetic",getSessionFile:()=>undefined}};
    const exec = () => tools.bash.execute("test",{command:"read source"},undefined,undefined,ctx);
    const out = r => r.content.map(c=>c.text??"").join("");
    assert.ok(out(await exec()).includes("specification row 28: revision B"));
    reply = source.replace("28: revision B", "28: revision C");
    const shorter = out(await exec());
    assert.ok(shorter.includes("28: revision C"));
    const file = shorter.match(/Original shell result: (.+?\.log)\./)?.[1];
    assert.ok(file);
    const second = out(await tools.read.execute("read",{path:file,offset:11,limit:1},undefined,undefined,ctx));
    assert.ok(second.includes("specification row 10: revision B"));
    assert.deepEqual(routes,["/exec","/exec"]);
    exit=1;
    const failure = out(await exec());
    assert.ok(failure.includes("specification row 10: revision B"));
    assert.ok(!failure.includes("Original shell result:"));
  } finally {
    await new Promise(ok=>relay.close(ok));
    await rm(session,{recursive:true,force:true});
  }
});
