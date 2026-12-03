import type {ExtensionAPI} from "@earendil-works/pi-coding-agent";
import {link,open,readFile,unlink} from "node:fs/promises";
import {randomUUID} from "node:crypto";
import {join} from "node:path";
import {Type} from "typebox";

function quote(value:string){return "'"+value.replaceAll("'","'\\''")+"'";}
function summarize(contract:any){
  return {fingerprint:contract.fingerprint,services:Object.fromEntries(Object.entries(contract.services).map(([name,raw])=>{
    const v=raw as any;
    return [name,{id:v.id,point_mm:v.point_mm,z_fixed:v.z_fixed,axis_tolerance_mm:v.axis_tolerance_mm,datum:v.datum}];
  }))};
}
export default function registerInlets(pi:ExtensionAPI){
  pi.registerTool({
    name:"declare_drawn_inlets",label:"Declare original drawing feed anchors",
    description:"Lock real physical feed positions independently of the route. Call schema first. Refer to originally supplied drawing files: measure the labelled inlet and known grid marks, document the project datum, or cite original dimensioned text. Sharing an anchor means those services share a physical feed location. Plan-only drawings do not fix Z. Save your evidence JSON as a task-side file before declare. Once locked it cannot be overwritten.",
    parameters:Type.Object({action:Type.Union([Type.Literal("schema"),Type.Literal("declare"),Type.Literal("show")]),
      anchor_file:Type.Optional(Type.String({minLength:1,maxLength:1000}))}),
    async execute(_id,args){
      const lock=process.env.PLE_INLET_LOCK_FILE!;
      if(args.action==="show"){
        try{const data=JSON.parse(await readFile(lock,"utf8"));return {content:[{type:"text",text:JSON.stringify(summarize(data))}],details:{}};}
        catch{return {content:[{type:"text",text:"No frozen drawing declaration is available."}],details:{}};}
      }
      const payload:Record<string,unknown>={action:args.action==="schema"?"schema":"resolve"};
      if(args.action==="declare"){
        if(!args.anchor_file)throw new Error("Name the source-cited task-side JSON file.");
        payload.anchor_file=args.anchor_file;payload.manifest=JSON.parse(await readFile(process.env.PLE_INLET_MANIFEST_FILE!,"utf8"));
      }
      const src=await readFile(join(process.env.PLE_IFC_SOURCE_DIR!,"inlet_anchors.py"),"utf8");
      const cmd="cd "+quote(process.env.TASK_WORKDIR||"/")+" && printf '%s' "+quote(JSON.stringify(payload))+" | python3 -I -c "+quote(src);
      const resp=await fetch(process.env.TASK_RELAY_URL+"/exec",{method:"POST",headers:{"content-type":"application/json"},
        body:JSON.stringify({command:cmd,timeout_sec:50}),signal:AbortSignal.timeout(55000)});
      const r=await resp.json();
      if(!resp.ok||r.exit_code!==0||r.timed_out||r.truncated)throw new Error("Drawing evidence operation was interrupted.");
      const result=JSON.parse(r.output);
      if(args.action==="declare" && result.status==="resolved"){
        const pending=lock+"."+randomUUID()+".pending";
        const handle=await open(pending,"wx",0o600);
        try{
          try{await handle.writeFile(JSON.stringify(result.anchors),"utf8");await handle.sync();}
          finally{await handle.close();}
          try{await link(pending,lock);}
          catch(e:any){
            if(e.code!=="EEXIST")throw e;
            const kept=JSON.parse(await readFile(lock,"utf8"));
            if(kept.fingerprint!==result.anchors.fingerprint)throw new Error("Original drawing anchor is frozen. Keep its World XY and fix the route to it.");
          }
        }finally{await unlink(pending);}
        result.anchors=summarize(result.anchors);
      }
      return {content:[{type:"text",text:JSON.stringify(result)}],details:{}};
    },
  });
}
