import assert from "node:assert/strict";
import {execFile} from "node:child_process";
import {createHash} from "node:crypto";
import {createServer} from "node:http";
import {mkdtemp,mkdir,rm,writeFile} from "node:fs/promises";
import {createRequire} from "node:module";
import {tmpdir} from "node:os";
import path from "node:path";
import {test} from "node:test";
import {fileURLToPath} from "node:url";
import {promisify} from "node:util";
import register from "../ifc-route-tools.ts";

const exec=promisify(execFile), require=createRequire(import.meta.url);
const photon=require("@silvia-odwyer/photon-node");
const here=fileURLToPath(new URL("../",import.meta.url));
const sample=[{file:"input/A.png",box:[3,4,9,7],label:"dimension"},
              {file:"input/B.png",label:"overview"},{file:"input/A.png",box:[31,23,32,24],label:"corner"}];

async function fixture(root) {
  if(process.env.PLE_DRAWING_REGIONS_INDEX) return process.env.PLE_DRAWING_REGIONS_INDEX;
  const catalog={};
  for(const [file,w,h,offset] of [["A",32,24,0],["B",180,100,50]]) {
    const pixels=Buffer.alloc(w*h*4);
    for(let y=0;y<h;y++)for(let x=0;x<w;x++)pixels.set([(x+offset)%256,y%256,(x+y)%256,255],4*(y*w+x));
    const img=new photon.PhotonImage(pixels,w,h);
    let data;
    try {data=Buffer.from(img.get_bytes());}finally{img.free();}
    const digest=createHash("sha256").update(data).digest("hex");
    await writeFile(path.join(root,digest+".png"),data);
    catalog["input/"+file+".png"]={width:w,height:h,size:data.length,sha256:digest};
  }
  const index=path.join(root,"index.json");await writeFile(index,JSON.stringify(catalog));
  return index;
}

test("one registered tool returns labelled crops from two pages with native pixel coordinates",async()=>{
  const temp=await mkdtemp(path.join(tmpdir(),"ple-originals-"));
  const old=process.env.PLE_DRAWING_REGIONS_INDEX;
  try{
    process.env.PLE_DRAWING_REGIONS_INDEX=await fixture(temp);
    const tools=new Map(); register({registerTool:t=>tools.set(t.name,t)});
    const tool=tools.get("inspect_drawing_regions");assert.ok(tool);
    assert.deepEqual(tool.parameters.properties.regions.items.properties.box, {
      type:"array", items:{type:"integer",minimum:0,maximum:16384}, minItems:4, maxItems:4,
    });
    assert.match(tool.description,/input\/A.png 32×24/);
    const out=await tool.execute("id",{regions:sample,max_side:64});
    assert.deepEqual(out.content.map(p=>p.type),["text","image","text","image","text","image"]);
    assert.deepEqual(out.details.regions.map(r=>r.returned_size),[[6,3],[64,35],[1,1]]);
    assert.deepEqual(out.details.regions[0].source_box,[3,4,9,7]);
    assert.deepEqual(out.details.regions[1].source_box,[0,0,180,100]);
    for(const [i,expected] of [[0,[3,4,7,255]],[2,[31,23,54,255]]]){
      const raw=Buffer.from(out.content[2*i+1].data,"base64");
      const im=photon.PhotonImage.new_from_byteslice(raw);
      try{assert.deepEqual(Array.from(im.get_raw_pixels().slice(0,4)),expected);}
      finally{im.free();}
      assert.ok(out.content[2*i].text.includes(sample[i].label));
      assert.equal(out.content[2*i+1].mimeType,"image/png");
    }
    for(const bad of [[{file:"../grader/secret.png"}],[{file:"output/answer.png"}],[{file:"input/A.png",box:[0,0,33,1]}],
                       [{file:"input/A.png",box:[0,0,1.5,3]}],[...sample,...sample],[]]){
      await assert.rejects(()=>tool.execute("invalid",{regions:bad}));
    }
  }finally{if(old)process.env.PLE_DRAWING_REGIONS_INDEX=old;else delete process.env.PLE_DRAWING_REGIONS_INDEX;await rm(temp,{recursive:true,force:true});}
});

test("pinned Pi passes two typed image blocks, labelled by source, to an isolated vision transport",
  {skip:!process.env.PLE_TEST_PINNED_PI,timeout:45000},async()=>{
  const tmp=await mkdtemp(path.join(tmpdir(),"ple-drawing-pi-"));
  const calls=[];
  const server=createServer(async(req,res)=>{
    const parts=[];for await(const buf of req)parts.push(buf);
    const data=JSON.parse(Buffer.concat(parts));calls.push(data);
    const first=calls.length===1;
    const delta=first?{tool_calls:[{index:0,id:"draw-call",type:"function",
      function:{name:"inspect_drawing_regions",arguments:JSON.stringify({regions:sample.slice(0,2),max_side:64})}}]}:{content:"crop witnesses received"};
    const frames=[{role:"assistant"},delta,{}].map((d,i)=>({id:"local",created:0,object:"chat.completion.chunk",model:"vision-fixture",
      choices:[{index:0,delta:d,finish_reason:i===2?(first?"tool_calls":"stop"):null}]}));
    res.writeHead(200,{"Content-Type":"text/event-stream"});res.end(frames.map(f=>"data: "+JSON.stringify(f)+"\n\n").join("")+"data: [DONE]\n\n");
  });
  await new Promise(ok=>server.listen(0,"127.0.0.1",ok));
  try{
    const agent=path.join(tmp,"agent");await mkdir(agent);
    await writeFile(path.join(agent,"models.json"),JSON.stringify({providers:{fixture:{
      api:"openai-completions",baseUrl:`http://127.0.0.1:${server.address().port}/v1`,apiKey:"local-offline",
      models:[{id:"vision-fixture",name:"vision fixture",input:["text","image"],contextWindow:64000,maxTokens:1024}]
    }}}));
    const index=await fixture(tmp);
    const cli=path.join(here,"node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js");
    const job=exec(process.execPath,[cli,"--offline","--print","--mode","json","--no-session","-nc","-ns","-np","-na","-nbt",
      "-e",path.join(here,"ifc-route-tools.ts"),"--provider","fixture","--model","vision-fixture","--thinking","off","Inspect the two requested synthetic drawing details."],
      {cwd:tmp,timeout:30000,maxBuffer:8<<20,env:{PATH:process.env.PATH,HOME:tmp,PI_OFFLINE:"1",PI_CODING_AGENT_DIR:agent,PI_TELEMETRY:"0",PI_SKIP_VERSION_CHECK:"1",PLE_DRAWING_REGIONS_INDEX:index}});
    job.child.stdin.end();
    const {stdout}=await job;assert.match(stdout,/crop witnesses received/);
    assert.equal(calls.length,2);
    assert.ok(calls[0].tools.some(t=>t.function.name==="inspect_drawing_regions"));
    const blocks=calls[1].messages.flatMap(m=>Array.isArray(m.content)?m.content:[]);
    const images=blocks.filter(b=>b.type==="image_url");
    assert.equal(images.length,2);assert.ok(images.every(x=>x.image_url.url.startsWith("data:image/png;base64,")));
    const texts=JSON.stringify(calls[1].messages.filter(m=>m.role==="tool"));
    assert.match(texts,/input\/A.png/);assert.match(texts,/input\/B.png/);
  }finally{server.closeAllConnections();await new Promise(ok=>server.close(ok));await rm(tmp,{recursive:true,force:true});}
});
