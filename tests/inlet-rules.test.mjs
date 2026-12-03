import assert from "node:assert/strict";
import {test} from "node:test";
import {execFile as child} from "node:child_process";
import {promisify} from "node:util";
import {mkdtemp,writeFile,readFile,rm,mkdir} from "node:fs/promises";
import http from "node:http";
import {tmpdir} from "node:os";
import path from "node:path";
import {createHash} from "node:crypto";
import register from "../inlet-rules.ts";

const execFile=promisify(child);
test("trusted source hash binds an immutable drawing anchor through the actual task tool", async()=>{
  const root=await mkdtemp(path.join(tmpdir(),"inlets-"));const agent=await mkdtemp(path.join(tmpdir(),"inlet-private-"));
  await mkdir(path.join(root,"input"));
  const raw="Datum survey: easting 15 mm.\nDatum survey: northing 45 mm.\nRevised location easting 55 mm.\n";
  await writeFile(path.join(root,"input","survey.txt"),raw);
  const manifest={version:1,files:{"input/survey.txt":{size:Buffer.byteLength(raw),sha256:createHash("sha256").update(raw).digest("hex")}}};
  const manifestFile=path.join(agent,"inputs.json"),lock=path.join(agent,"frozen.json");
  await writeFile(manifestFile,JSON.stringify(manifest));
  const relay=http.createServer(async(req,res)=>{
    const chunks=[];for await(const data of req)chunks.push(data);
    try{const r=await execFile("sh",["-c",JSON.parse(Buffer.concat(chunks)).command],{cwd:root});res.end(JSON.stringify({output:r.stdout,exit_code:0}));}
    catch{res.end(JSON.stringify({output:"",exit_code:1}));}
  });
  await new Promise(ok=>relay.listen(0,"127.0.0.1",ok));
  const dir=path.dirname(path.dirname(new URL(import.meta.url).pathname));
  Object.assign(process.env,{TASK_WORKDIR:root,TASK_RELAY_URL:"http://127.0.0.1:"+relay.address().port,
    PLE_IFC_SOURCE_DIR:dir,PLE_INLET_MANIFEST_FILE:manifestFile,PLE_INLET_LOCK_FILE:lock});
  let tool;register({registerTool:t=>{tool=t;}});
  const invoke=async args=>JSON.parse((await tool.execute("id",args)).content[0].text);
  const dim=(v,line)=>({value:v,unit:"mm",source:{file:"input/survey.txt",location:"survey trace",line,quote:raw.split("\n")[line-1]}});
  const spec={unit:"mm",anchors:[{id:"J",services:["Loop"],method:"dimension_chain",datum:"declared plant datum, positive East and North",
    x:[dim(15,1)],y:[dim(45,2)]}]};
  try{
    await writeFile(path.join(root,"data.json"),JSON.stringify(spec));
    assert.ok((await invoke({action:"schema"})).dimension_chain);
    const result=await invoke({action:"declare",anchor_file:"data.json"});assert.equal(result.status,"resolved");
    assert.deepEqual(result.anchors.services.Loop.point_mm,[15,45]);
    const unchanged=await readFile(lock,"utf8");
    await invoke({action:"declare",anchor_file:"data.json"});assert.equal(await readFile(lock,"utf8"),unchanged);
    spec.anchors[0].x=[dim(55,3)];await writeFile(path.join(root,"data.json"),JSON.stringify(spec));
    await assert.rejects(invoke({action:"declare",anchor_file:"data.json"}),/frozen/);
    assert.deepEqual((await invoke({action:"show"})).services.Loop.point_mm,[15,45]);
    await writeFile(path.join(root,"input","survey.txt"),raw+"altered");
    assert.equal((await invoke({action:"declare",anchor_file:"data.json"})).status,"unverified");
    assert.equal(await readFile(lock,"utf8"),unchanged);
  }finally{relay.closeAllConnections();await new Promise(done=>relay.close(done));await rm(root,{recursive:true,force:true});await rm(agent,{recursive:true,force:true});}
});
