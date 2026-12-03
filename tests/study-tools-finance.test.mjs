import {test} from "node:test";
import assert from "node:assert/strict";
import {createServer} from "node:http";
import {mkdtemp, readFile, rm, writeFile} from "node:fs/promises";
import {fileURLToPath} from "node:url";
import path from "node:path";
import os from "node:os";
import setup from "../study-tools.ts";

test("formula inputs travel as data; reassembly reapplies qualifying registered rules", async()=>{
  const d=await mkdtemp(path.join(os.tmpdir(),"study-"));
  const received=[];
  const server=createServer(async(req,res)=>{
    const pieces=[];for await(const b of req)pieces.push(b);
    const {command}=JSON.parse(Buffer.concat(pieces));
    const capture=command.match(/printf '%s' '([^']+)'/);
    assert.ok(capture);
    const parsed=JSON.parse(capture[1]);received.push({parsed,command});
    let output={status:"passed"};
    if(parsed.mode==="apply")output={written:true,after:{cycle_count:0},report:{status:"synchronized"}};
    if(parsed.spec)output={path:parsed.spec.output};
    res.writeHead(200,{"Content-Type":"application/json"});
    res.end(JSON.stringify({exit_code:0,output:JSON.stringify(output)}));
  });
  await new Promise(ok=>server.listen(0,"127.0.0.1",ok));
  try{
    const sources=path.join(d,"originals.json");
    await writeFile(sources,JSON.stringify({"drawings.pdf":"0".repeat(64)}));
    Object.assign(process.env,{PLE_STUDY_TOOLS:fileURLToPath(new URL("../",import.meta.url)),PLE_STUDY_INPUT_HASHES:sources,PLE_FINANCIAL_CONTRACT:path.join(d,"financial.json"),
      PLE_STUDY_CONTRACT:path.join(d,"audit.json"),TASK_WORKDIR:"/task",TASK_RELAY_URL:"http://127.0.0.1:"+server.address().port});
    const tools={};setup({registerTool(t){tools[t.name]=t;}});
    await tools.project_sources.execute("search",{mode:"batch",requests:[{mode:"search",query:"drawings"},{mode:"sheet",source:"rates",sheet:"labor"}]});
    assert.equal(received.at(-1).parsed.requests.length,2);
    assert.equal(received.at(-1).parsed._initial_hashes["drawings.pdf"],"0".repeat(64));
    assert.ok(tools.project_sources.parameters.properties.requests);
    await tools.materialize_estimate_formulas.execute("recalc",{mode:"apply",path:"output/study.zip",rules_path:"work/rules.json",report_path:"work/revised.md"});
    assert.match(received.at(-1).command,/zlib.decompress/);
    const saved=JSON.parse(await readFile(process.env.PLE_FINANCIAL_CONTRACT,"utf8"));
    assert.deepEqual(saved,{path:"output/study.zip",rules_path:"work/rules.json"});
    const r=await tools.assemble_study_package.execute("assemble",{spec:{output:"output/study.zip"}});
    assert.equal(JSON.parse(r.content[0].text).financial.report.status,"synchronized");
    assert.equal(received.at(-1).parsed.mode,"apply");
    assert.equal(received.at(-1).parsed.report_path,undefined);
    const calls=received.length;
    await tools.assemble_study_package.execute("other",{spec:{output:"output/other.zip"}});
    assert.equal(received.length,calls+1);
    await tools.study_evidence_register.execute("evidence",{action:"schema"});
    assert.equal(received.at(-1).parsed.action,"schema");
  } finally {
    await new Promise(ok=>server.close(ok));await rm(d,{recursive:true,force:true});
  }
});
