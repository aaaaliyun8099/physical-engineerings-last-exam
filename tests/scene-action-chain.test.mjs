import assert from "node:assert/strict";
import {test} from "node:test";
import http from "node:http";
import {mkdtemp, mkdir, readFile, writeFile, unlink, rm} from "node:fs/promises";
import {createHash} from "node:crypto";
import {execFile} from "node:child_process";
import {promisify} from "node:util";
import os from "node:os";
import path from "node:path";
import register from "../ifc-route-tools.ts";

const run = promisify(execFile);
const digest = b => createHash("sha256").update(b).digest("hex");
const python = process.env.PLE_IFC_PYTHON;

test("scene action produces a self-contained physically connected IFC; a blocked run leaves the installed generator untouched",
     {skip: !python, timeout:240000}, async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(),"scene-action-"));
  const task = path.join(dir,"project"), agent=path.join(dir,"agent"), elsewhere=path.join(dir,"replay");
  await Promise.all([mkdir(task),mkdir(agent),mkdir(elsewhere)]);
  await mkdir(path.join(task,"deliverables"));
  let execs = 0;
  const relay = http.createServer(async (req,res) => {
    try{
      assert.equal(req.method,"POST"); assert.equal(req.url,"/exec");
      const chunks=[]; for await (const chunk of req) chunks.push(chunk);
      const {command,timeout_sec} = JSON.parse(Buffer.concat(chunks));
      assert.ok(Number.isFinite(timeout_sec)); execs++;
      const result=await run("/bin/sh",["-c",command],{cwd:task,timeout:(timeout_sec+2)*1000,maxBuffer:3<<20});
      res.writeHead(200,{"content-type":"application/json"}); res.end(JSON.stringify({output:result.stdout,exit_code:0}));
    }catch(e){
      res.writeHead(200,{"content-type":"application/json"});
      res.end(JSON.stringify({output:e.stdout||"",exit_code:typeof e.code==="number"?e.code:1}));
    }
  });
  await new Promise(ok=>relay.listen(0,"127.0.0.1",ok));
  const bg={id:"standalone-dev-synthetic",units:"mm",sources:{s:"Synthetic fixture layout and footprint"},
    spatial:{project:"Training annex",site:"Synthetic site",building:"Annex",storey:"Upper bay"},
    catalog:{bench:{ifc_class:"IfcBuildingElementProxy",shape:"box",size:[300,320,450],evidence:"s"}},
    items:[{type:"bench",tag:"CAL-PAD",at:[6220,4900,0],evidence:"s"}]};
  const rt={unit:"mm",axis:"x",bounds:[0,0,6900,5350],overlap_tolerance:1.3,
    rows:[{id:"row-a",start:1500,end:5800,cross:1500},{id:"row-b",start:1600,end:5700,cross:3990}],
    services:[{name:"supply",entry:[0,2250],levels:[1170,2200],width:84,height:84,bend_radius:175,
      row_reach:540,row_fraction:.78,ifc_class:"IfcPipeSegment",profile:"round",
      terminals:[{id:"test-outlet",box:[5500,3750,5850,4200],reach:660}]}]};
  const file=(name)=>path.join(task,name);
  const destination="deliverables/make.py";
  try{
    process.env.TASK_RELAY_URL="http://127.0.0.1:"+relay.address().port;
    process.env.TASK_WORKDIR=task;process.env.PI_CODING_AGENT_DIR=agent;
    const code=process.env.PLE_IFC_SOURCE_DIR;
    assert.ok(code,"provide the frozen harness source directory");
    process.env.PLE_SCENE_DRIVER=path.join(agent,"driver.py");
    process.env.PLE_SCENE_STATE=path.join(agent,"scene-state.json");
    process.env.PLE_IFC_BRIEF_RULES=JSON.stringify({overlap_tolerance_mm:1,check_connectivity:true});
    await run(python,["-I","-c","import pathlib,sys; sys.path.insert(0,sys.argv[1]); import scene_recovery; pathlib.Path(sys.argv[2]).write_text(scene_recovery.make_driver(pathlib.Path(sys.argv[1])))",code,process.env.PLE_SCENE_DRIVER]);
    await writeFile(process.env.PLE_SCENE_STATE,JSON.stringify({background:"background.json",routing:"routing.json",explicit:[{path:destination,generates:{name:"qa.ifc",ifc_schema:"IFC4"}}]}));
    const tools=new Map();register({registerTool:t=>tools.set(t.name,t)});
    const tool=tools.get("generate_ifc_from_scenes");
    assert.ok(tool,"production registration includes the synthesis action");
    const invoke=async args=>JSON.parse((await tool.execute("test",args)).content[0].text);
    await writeFile(file("background.json"),JSON.stringify(bg));await writeFile(file("routing.json"),JSON.stringify(rt));
    await writeFile(file(destination),"# previous authored work\n");
    const request={generator:destination,background:"background.json",routing:"routing.json",
      source:"Synthetic project geometry and route schedule",default_ifc:"qa.ifc"};
    const good=await invoke(request);assert.equal(good.status,"installed",JSON.stringify(good));
    const initial=await readFile(file(destination));assert.equal(digest(initial),good.generator_sha256);
    assert.ok(good.length_mm>2000);
    await unlink(file("background.json"));await unlink(file("routing.json"));
    for (const name of ["one.ifc","two.ifc"]){
      const model=path.join(elsewhere,name);
      await run(python,["-I",file(destination),model],{cwd:elsewhere,timeout:60000});
      assert.equal(digest(await readFile(model)),good.ifc_sha256);
    }
    const validate=[
      "import ifcopenshell, ifcopenshell.geom,sys",
      "m=ifcopenshell.open(sys.argv[1]);assert m.schema=='IFC4'",
      "assert len(m.by_type('IfcFlowSegment'))>=2 and m.by_type('IfcFlowFitting') and m.by_type('IfcRelConnectsPorts')",
      "pad=next(p for p in m.by_type('IfcBuildingElementProxy') if p.Tag=='CAL-PAD')",
      "s=ifcopenshell.geom.settings();s.set('use-world-coords',True);shape=ifcopenshell.geom.create_shape(s,pad);v=shape.geometry.verts",
      "assert abs((min(v[0::3])+max(v[0::3]))/2-6.22)<1e-6 and abs(max(v[2::3])-.45)<1e-6"
    ].join("\n");
    await run(python,["-I","-c",validate,path.join(elsewhere,"one.ifc")],{cwd:elsewhere});
    // No feasible tier can reach the entry, even if the solver relaxes its search order.
    const blocked=structuredClone(rt);
    blocked.obstacles=[{id:"closed-enclosure",box:[-100,-100,-1000,6900,5350,5000],clearance:0}];
    await writeFile(file("background.json"),JSON.stringify(bg));await writeFile(file("routing.json"),JSON.stringify(blocked));
    const protectedFile=await invoke(request);
    assert.equal(protectedFile.status,"preserved",JSON.stringify(protectedFile));
    assert.deepEqual(await readFile(file(destination)),initial);
    await assert.rejects(()=>invoke({...request,generator:"another.py"}));
    const rejectedStarter=Buffer.from("# Placeholder requiring a solution\n");
    await writeFile(file(destination),rejectedStarter);
    let failed;
    try{failed=await invoke(request);}catch(e){failed={status:"rejected",reason:e.message};}
    assert.notEqual(failed.status,"installed",JSON.stringify(failed));
    assert.equal(failed.status,"no_verified_generator",JSON.stringify(failed));
    assert.deepEqual(await readFile(file(destination)),rejectedStarter);
    // Run Pi's actual extension loader + streaming tool event sequence as well
    // when the pinned CLI is supplied. This server is scripted and loopback-
    // only; it exercises the API protocol without invoking a real model.
    if(process.env.PLE_TEST_PI_CLI){
      await writeFile(file("routing.json"),JSON.stringify(rt));
      const calls=[];
      const responder=http.createServer(async (req,res)=>{
        const chunks=[];for await(const ch of req)chunks.push(ch);
        const reqBody=JSON.parse(Buffer.concat(chunks));calls.push(reqBody);
        const first=calls.length===1;
        const output=first?{tool_calls:[{index:0,id:"test-scene-call",type:"function",
          function:{name:"generate_ifc_from_scenes",arguments:JSON.stringify(request)}}]}:{content:"Finished the local smoke."};
        const messages=[{role:"assistant"},output,{}];
        const frames=messages.map((delta,n)=>({id:"fixture-chat",created:1234,model:"loopback-only",
          object:"chat.completion.chunk",choices:[{index:0,delta,finish_reason:n===2?(first?"tool_calls":"stop"):null}]}));
        const wire=frames.map(frame=>"data: "+JSON.stringify(frame)+"\n\n").join("")+"data: [DONE]\n\n";
        res.writeHead(200,{"content-type":"text/event-stream","content-length":Buffer.byteLength(wire)});
        res.end(wire);
      });
      await new Promise(ok=>responder.listen(0,"127.0.0.1",ok));
      try{
        const url="http://127.0.0.1:"+responder.address().port+"/v1";
        await writeFile(path.join(agent,"models.json"),JSON.stringify({providers:{model:{baseUrl:url,
          api:"openai-completions",apiKey:"synthetic-loopback-only",models:[{id:"loopback-only",name:"loopback-only",
            contextWindow:64000,maxTokens:2048,input:["text"]}]}}}));
        const clean=Object.fromEntries(Object.entries(process.env).filter(([k])=>!/(?:TOKEN|_KEY|PROXY|BASE_URL)/i.test(k)));
        Object.assign(clean,{HOME:agent,PI_CODING_AGENT_DIR:agent,PI_OFFLINE:"1",PI_SKIP_VERSION_CHECK:"1",PI_TELEMETRY:"0"});
        const extension=new URL("../ifc-route-tools.ts",import.meta.url).pathname;
        const pending=run(process.execPath,[process.env.PLE_TEST_PI_CLI,"--offline","--print","--mode","json",
          "--no-session","-nc","-ns","-np","-na","-ne","-nbt","-e",extension,"--provider","model","--model",
          "loopback-only","--thinking","off","Build the synthetic fixture."],{cwd:elsewhere,env:clean,timeout:65000,maxBuffer:3<<20});
        pending.child.stdin.end(); // Pi consumes piped stdin before processing an argv prompt.
        const child=await pending.catch(e=>{throw new Error("Synthetic Pi CLI failed; loopback calls="+calls.length+"; "+String(e.stderr||e.stdout||"").slice(-300));});
        assert.match(child.stdout,/generate_ifc_from_scenes/);
        assert.equal(calls.length,2);
        assert.ok(calls[0].tools.some(t=>t.function?.name==="generate_ifc_from_scenes"));
        assert.match(JSON.stringify(calls[1].messages),/installed/);
        assert.deepEqual(digest(await readFile(file(destination))),good.generator_sha256);
      }finally{responder.closeAllConnections();await new Promise(ok=>responder.close(ok));}
    }
    assert.ok(execs>=3);
  } finally {
    relay.closeAllConnections();await new Promise(ok=>relay.close(ok));
    await rm(dir,{recursive:true,force:true});
  }
});
