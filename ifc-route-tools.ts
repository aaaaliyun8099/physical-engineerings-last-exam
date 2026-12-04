import type {ExtensionAPI} from "@earendil-works/pi-coding-agent";
import {createHash, randomUUID} from "node:crypto";
import {readFile, writeFile, rename} from "node:fs/promises";
import http from "node:http";
import {deflateSync} from "node:zlib";
import path from "node:path";
import {Type} from "typebox";
import {registerDrawingRegions} from "./drawing-regions.ts";

const number = Type.Number();
const positive = Type.Number({minimum: 0});
const name = Type.String({minLength: 1, maxLength: 256});
const point = Type.Array(number, {minItems: 2, maxItems: 3});
const rules = Type.Object({
  check_connectivity: Type.Optional(Type.Boolean()),
  check_ports: Type.Optional(Type.Boolean()),
  require_entry_ports: Type.Optional(Type.Boolean()),
  overlap_tolerance_mm: Type.Optional(positive),
  connection_tolerance_mm: Type.Optional(positive),
  service_classes: Type.Optional(Type.Record(Type.String(), name)),
  entry_points_mm: Type.Optional(Type.Record(Type.String(), point)),
  anchors: Type.Optional(Type.Array(Type.Object({
    element: name, point_mm: point, tolerance_mm: positive,
    reference: Type.Union([Type.Literal("placement"), Type.Literal("center")]),
  }))),
  rows: Type.Optional(Type.Array(Type.Object({
    name, axis: Type.Union([Type.Literal("x"), Type.Literal("y")]),
    start_mm: number, end_mm: number, cross_mm: number,
  }))),
  row_reach_mm: Type.Optional(positive),
  min_row_fraction: Type.Optional(Type.Number({minimum: 0, maximum: 1})),
  targets: Type.Optional(Type.Array(Type.Object({name, service: name, point_mm: point, reach_mm: positive}))),
  separations: Type.Optional(Type.Array(Type.Object({
    services: Type.Array(name, {minItems: 2, maxItems: 2}), minimum_mm: positive,
    metric: Type.Optional(Type.Union([Type.Literal("euclidean"), Type.Literal("axis"), Type.Literal("vertical")])),
  }))),
});

function quote(s: string) { return "'" + s.replace(/'/g, "'\\''") + "'"; }

function request(command: string, timeout=125): Promise<any> {
  const payload = Buffer.from(JSON.stringify({command, timeout_sec: timeout}));
  const target = new URL(process.env.TASK_RELAY_URL! + "/exec");
  return new Promise((resolve, reject) => {
    const req = http.request(target, {method: "POST", headers: {"Content-Type": "application/json",
      "Content-Length": payload.length}}, (res) => {
      const chunks: Buffer[] = [];
      res.on("data", chunk => chunks.push(chunk));
      res.on("error", reject);
      res.on("end", () => {
        try {
          if (res.statusCode !== 200) throw new Error("task relay did not complete the check");
          resolve(JSON.parse(Buffer.concat(chunks).toString()));
        } catch (err) { reject(err); }
      });
    });
    req.on("error", reject);
    req.end(payload);
  });
}

async function drawnInletPolicy():Promise<{required:boolean,anchors:any}|undefined> {
  const required=process.env.PLE_INLET_REQUIRED==="1";
  const file=process.env.PLE_INLET_LOCK_FILE;
  if(!file)return required?{required,anchors:null}:undefined;
  try{
    const record=JSON.parse(await readFile(file,"utf8"));
    if(record.version!==1||!record.fingerprint||!record.services||!Object.keys(record.services).length)throw new Error("invalid immutable inlet contract");
    return {required,anchors:record};
  } catch(e:any){
    if(e.code==="ENOENT")return required?{required,anchors:null}:undefined;
    return {required:true,anchors:null};
  }
}

async function runIfcAuthorTool(args: Record<string, unknown>){
  const dir=process.env.PLE_IFC_SOURCE_DIR!;
  const names=["geometry_audit","route_repair","fitting_geometry","rectilinear_planner","network_ifc","scene_background"];
  const pieces=await Promise.all(names.map(async n=>
    (await readFile(path.join(dir,n+".py"),"utf8")).split("\n").filter(line=>!/^\s*from (geometry_audit|route_repair|fitting_geometry|rectilinear_planner|network_ifc) import /.test(line)).join("\n")));
  const compiled=process.env.PLE_SCENE_LIBRARY?await readFile(process.env.PLE_SCENE_LIBRARY,"utf8"):pieces.join("\n\n");
  const library=deflateSync(Buffer.from(compiled,"utf8")).toString("base64");
  args={...args};delete args._trusted_inlets;
  const scope=await drawnInletPolicy();
  if(args.network && ["plan","apply","embed"].includes(String(args.action)) && scope?.required && !scope.anchors)
    return {content:[{type:"text" as const,text:JSON.stringify({status:"unverified",detail:"Freeze the project drawing inlets with declare_drawn_inlets before constructing a routed network."})}],details:{}};
  if(args.network && scope?.anchors)args={...args,_trusted_inlets:scope.anchors};
  const code=await readFile(path.join(dir,"ifc_fitting_action.py"),"utf8");
  const command="cd "+quote(process.env.TASK_WORKDIR||"/")+" && printf '%s' "+quote(JSON.stringify({...args,library}))+" | python3 -I -c "+quote(code);
  const result=await request(command,285);
  if (result.exit_code!==0 || result.timed_out || result.truncated) throw new Error("Task-side IFC construction was interrupted");
  const report=JSON.parse(result.output);
  return {content:[{type:"text" as const,text:JSON.stringify(report)}],details:{}};
}

export default function registerAudit(pi: ExtensionAPI) {
  registerDrawingRegions(pi);
  if (process.env.PLE_SCENE_DRIVER && process.env.PLE_SCENE_STATE) {
    pi.registerTool({
      name:"stabilize_ifc_generator_ids",label:"Verify and stabilize fresh IFC GlobalIds",
      description:"Explicit opt-in for a current-task authored IFC generator with suspected nondeterministic fresh IDs. Replays it, checks all other STEP bytes, preserves stable identities, verifies native EXPRESS and requires two identical revised IFCs. Use only when fresh GlobalIds are a real issue.",
      parameters:Type.Object({generator:Type.String({minLength:1,maxLength:1024}),
        source:Type.String({minLength:1,maxLength:1000,description:"Observed reason to investigate repeated outputs"})}),
      async execute(_id,args){
        if(!args.source.trim())throw new Error("Describe the observed repeatability issue");
        const marker=JSON.parse(await readFile(process.env.PLE_SCENE_STATE!,"utf8"));
        const driver=await readFile(process.env.PLE_SCENE_DRIVER!,"utf8");
        const body={operation:"stabilize_ids",generator:args.generator,initial:marker.initial||{},seconds:500};
        const command="cd "+quote(process.env.TASK_WORKDIR!)+" && printf '%s' "+quote(JSON.stringify(body))+
          " | python3 -I -c "+quote(driver)+" 2>/dev/null";
        const result=await request(command,510);
        if(result.timed_out||result.truncated||result.exit_code!==0)throw new Error("Repeatability verification did not complete");
        return {content:[{type:"text" as const,text:JSON.stringify(JSON.parse(result.output))}],details:{}};
      },
    });
  }
  if (process.env.PLE_SCENE_DRIVER && process.env.PLE_SCENE_STATE) {
    pi.registerTool({
      name:"generate_ifc_from_scenes", label:"Build and verify the IFC generator",
      description:"Use your two source-derived JSON files at this task's fresh scene paths. Constructs, reopens, checks and installs one stand-alone Python generator. Verified or inconclusive prior files are retained. Fields for each scene follow plan_ifc_networks schema. Optional variants may only reorder services or narrow permitted levels.",
      parameters:Type.Object({
        generator:Type.String({minLength:1,maxLength:1024}),
        background:Type.String({minLength:1,maxLength:1024}),
        routing:Type.String({minLength:1,maxLength:1024}),
        source:Type.String({minLength:1,maxLength:1000}),
        default_ifc:Type.Optional(Type.String({minLength:1,maxLength:250})),
        extra_audit:Type.Optional(Type.String({description:"Optional JSON file of additional source-derived requirements"})),
        variants:Type.Optional(Type.Array(Type.Object({
          name:Type.Optional(Type.String({minLength:1,maxLength:64})),
          levels:Type.Optional(Type.Record(Type.String(),Type.Array(number,{minItems:1}))),
          beam_width:Type.Optional(Type.Integer({minimum:1,maximum:12})),
          service_order:Type.Optional(Type.Array(name)),
        }), {minItems:1,maxItems:4})),
      }),
      async execute(_id,args) {
        const stateFile=process.env.PLE_SCENE_STATE!;
        const marker=JSON.parse(await readFile(stateFile,"utf8"));
        const wd=process.env.TASK_WORKDIR!;
        const abs=(s:string)=>path.posix.resolve(wd,s);
        if(!args.source.trim() || abs(args.background)!==abs(marker.background) || abs(args.routing)!==abs(marker.routing))
          throw new Error("Write both source-derived scenes at the fresh paths assigned in this task: "+marker.background+", "+marker.routing);
        let originals=marker.explicit||[];
        const declared=process.env.PLE_CONTRACT_FILE;
        if(declared)try {const d=JSON.parse(await readFile(declared,"utf8"));if(Array.isArray(d.files)) originals=originals.concat(d.files);}
        catch(e:any){if(e.code!=="ENOENT")throw e;}
        const candidates=originals.filter((s:any)=>typeof s?.path==="string" && s.path.endsWith(".py"));
        const matching=candidates.filter((s:any)=>abs(s.path)===abs(args.generator));
        if(candidates.length && !matching.length)throw new Error("The requested generator differs from the current deliverable declaration");
        let spec:any={path:args.generator};
        for(const d of matching)spec={...spec,...d,generates:{...spec.generates,...d.generates}};
        const name=spec.generates?.name||args.default_ifc||"model.ifc";
        if(args.default_ifc && args.default_ifc!==name)throw new Error("Default IFC differs from the task declaration");
        const frozen:Record<string,unknown>={...JSON.parse(process.env.PLE_IFC_BRIEF_RULES||"{}")};
        const key=createHash("sha256").update(abs(args.generator)).digest("hex");
        if(process.env.PI_CODING_AGENT_DIR)for(const field of Object.keys(rules.properties)){
          const file=path.join(process.env.PI_CODING_AGENT_DIR,"ifc-rules-"+key+"-"+field+".json");
          try{const r=JSON.parse(await readFile(file,"utf8"));if(r.delivery===abs(args.generator))Object.assign(frozen,r.rules);}
          catch(e:any){if(e.code!=="ENOENT")throw e;}
        }
        if(spec.generates)delete spec.generates.drawn_inlets;
        delete spec.drawn_inlets;
        const scoped=await drawnInletPolicy();
        if(scoped?.required&&!scoped.anchors)return {content:[{type:"text" as const,text:JSON.stringify({status:"needs_inlet_evidence",detail:"Declare drawing-derived inlets from the original sources first."})}],details:{}};
        spec={...spec,generates:{...spec.generates,name,routing:{...spec.generates?.routing,...frozen},...(scoped?{drawn_inlets:scoped}:{})}};
        const generation:any={generator:args.generator,background:marker.background,routing:marker.routing};
        if(args.extra_audit)generation.extra_audit=args.extra_audit;
        if(args.variants)generation.variants=args.variants;
        const saved={...marker,generation};
        const temp=stateFile+"."+randomUUID();
        await writeFile(temp,JSON.stringify(saved),{flag:"wx",mode:0o600}); await rename(temp,stateFile);
        const driver=await readFile(process.env.PLE_SCENE_DRIVER!,"utf8");
        const task={pair:{background:marker.background,routing:marker.routing},generation,spec,seconds:220};
        const command="cd "+quote(wd)+" && printf '%s' "+quote(JSON.stringify(task))+" | python3 -I -c "+quote(driver)+" 2>/dev/null";
        const result=await request(command,230);
        if(result.timed_out||result.truncated||result.exit_code!==0)throw new Error("Scene generation was interrupted; inspect current deliverable");
        const report=JSON.parse(result.output);
        return {content:[{type:"text" as const,text:JSON.stringify(report)}],details:{}};
      },
    });
  }
  pi.registerTool({
    name:"plan_ifc_networks",label:"Plan and construct IFC service networks",
    description:"Plan straight runs, genuine elbow fittings and physical ports from scratch using your project dimensions, parallel row spans, terminal boxes, obstacle keepouts and allowed tiers. Call schema for JSON fields; background builds a scratch IFC from your own source-cited equipment scene. plan reads your scene JSON and optionally a background IFC without changing it; apply writes a new scratch IFC using your background and verifies its geometry. embed inserts the readable reusable functions in your existing Python generator. For a generator delivery, call realize_service_networks in that script, create any required project attributes, then regenerate and audit.",
    parameters:Type.Object({action:Type.Union(["schema","background","plan","apply","embed"].map(a=>Type.Literal(a))),
      scene:Type.Optional(name),model:Type.Optional(name),output:Type.Optional(name),plan_output:Type.Optional(name),
      generator:Type.Optional(name),source:Type.Optional(Type.String({minLength:1,maxLength:1500})),
      beam_width:Type.Optional(Type.Integer({minimum:1,maximum:32}))}),
    async execute(_id,args){
      if (args.action==="embed" && !args.generator) throw new Error("Name your existing generator");
      if (["background","plan","apply"].includes(args.action) && (!args.scene||!args.source?.trim())) throw new Error("Supply a task-side scene JSON path and its design basis");
      if (args.action==="apply" && (!args.output || !args.model)) throw new Error("Apply requires a background IFC and a new output path");
      if (args.action==="background" && !args.output) throw new Error("Supply a new scratch IFC output path");
      return runIfcAuthorTool({...args,network:true});
    },
  });
  pi.registerTool({
    name: "construct_ifc_elbow", label: "Construct or embed IFC fitting",
    description: "Preview a real circular tangent elbow on two existing equal-section orthogonal straight members; give their unique IFC Names/GlobalIds and a drawing-supported radius in mm. Apply writes a new scratch IFC with swept solids and four ports. Embed inserts readable generic Python functions in an existing generator; call add_tangent_elbow there and regenerate your delivery.",
    parameters: Type.Object({
      action: Type.Union([Type.Literal("preview"),Type.Literal("apply"),Type.Literal("embed")]),
      model: Type.Optional(name), output: Type.Optional(name), generator: Type.Optional(name),
      first: Type.Optional(name), second: Type.Optional(name), radius_mm: Type.Optional(Type.Number({exclusiveMinimum:0})),
      service_classes: Type.Optional(Type.Record(Type.String(),name)), source: Type.Optional(Type.String({minLength:1,maxLength:1000})),
    }),
    async execute(_id,args) {
      if (args.action==="embed" && !args.generator) throw new Error("Name an existing task-side generator");
      if (args.action!=="embed" && (!args.model || !args.first || !args.second || !args.radius_mm || !args.source?.trim()))
        throw new Error("Supply model, both segments, radius and design basis");
      if (args.action==="apply" && !args.output) throw new Error("Supply a new scratch IFC output path");
      return runIfcAuthorTool(args);
    },
  });
  pi.registerTool({
    name: "audit_ifc_routes",
    label: "Audit IFC routes",
    description: "Reopen a real IFC model inside the task container and inspect world-space clashes and service connectivity. The model must have been written before calling. Give delivery as the final submitted file (usually the generating script). Additional project rules can be recorded with source evidence. Each field is frozen once set; add missing checks in later calls, then test the regenerated geometry.",
    parameters: Type.Object({
      model: Type.String({description: "Path of the generated IFC inside the task workdir"}),
      delivery: Type.String({description: "Path of the submitted generator script, or of the IFC when submitted directly"}),
      source: Type.Optional(Type.String({maxLength: 1500, description: "Brief or drawing references for the additional rules"})),
      rules: Type.Optional(rules),
    }),
    async execute(_id, args) {
      if (!args.model.toLowerCase().endsWith(".ifc")) throw new Error("Expected an IFC file");
      const workdir = process.env.TASK_WORKDIR!;
      const delivery = path.posix.resolve(workdir, args.delivery);
      const relative = path.posix.relative(workdir, delivery);
      if (!relative || relative === ".." || relative.startsWith("../")) throw new Error("Delivery must be inside the task working directory");
      const key = createHash("sha256").update(delivery).digest("hex");
      const dir = process.env.PI_CODING_AGENT_DIR!;
      const supplied = args.rules ?? {};
      if (Object.keys(supplied).length && !args.source?.trim()) throw new Error("Cite the task evidence for these geometry rules");
      const frozen: Record<string,unknown> = {};
      const unchanged: string[] = [];
      for (const field of Object.keys(rules.properties)) {
        const file = path.join(dir, "ifc-rules-" + key + "-" + field + ".json");
        if (Object.hasOwn(supplied, field)) {
          const value = (supplied as Record<string,unknown>)[field];
          const stored = {delivery, rules: {[field]:value}, source: args.source};
          try { await writeFile(file, JSON.stringify(stored), {flag: "wx", mode: 0o600}); }
          catch (err: any) { if (err.code !== "EEXIST") throw err; }
        }
        try {
          const record = JSON.parse(await readFile(file, "utf8"));
          frozen[field] = record.rules[field];
          if (Object.hasOwn(supplied,field) && JSON.stringify(frozen[field]) !== JSON.stringify((supplied as Record<string,unknown>)[field])) unchanged.push(field);
        } catch (err: any) { if (err.code !== "ENOENT") throw err; }
      }
      const fixed = JSON.parse(process.env.PLE_IFC_BRIEF_RULES!);
      const routing = {...frozen, ...fixed};
      const scoped=await drawnInletPolicy();
      const contract = {files: [{path: args.model, routing,...(scoped?{drawn_inlets:scoped}:{})}], timeout_seconds: 120};
      const checker = await readFile(process.env.PLE_IFC_CHECKER!, "utf8");
      const command = "cd " + quote(workdir) + " && printf '%s' " + quote(JSON.stringify(contract)) +
        " | python3 -I -c " + quote(checker) + " 2>/dev/null";
      const res = await request(command);
      if (res.exit_code !== 0 || res.timed_out || res.truncated) throw new Error("IFC audit unavailable or incomplete");
      const report = JSON.parse(res.output);
      if (unchanged.length) report.retained_previous_requirements = unchanged;
      return {content: [{type: "text", text: JSON.stringify(report).slice(0, 18000)}], details: {}};
    },
  });
}
