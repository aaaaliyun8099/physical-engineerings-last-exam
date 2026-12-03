import type {ExtensionAPI} from "@earendil-works/pi-coding-agent";
import {readFile, writeFile} from "node:fs/promises";
import {join, posix} from "node:path";
import {deflateSync} from "node:zlib";
import {Type} from "typebox";

const quote=(arg: string)=>"'"+arg.replaceAll("'","'\\''")+"'";
async function callHelper(name: string, input: object, timeout: number, modules: string[] = []) {
  if (process.env.PLE_STUDY_INPUT_HASHES && (["study_sources.py","evidence_register.py","structure_review.py","ep_equipment_rates.py","schedule_inputs.py","design_evidence.py"].includes(name) || (name==="study_review.py" && "mode" in input && input.mode==="apply"))) {
    const hashes=JSON.parse(await readFile(process.env.PLE_STUDY_INPUT_HASHES,"utf8"));
    input={...input,_initial_hashes:hashes};
  }
  let code="";
  for(const module of modules){
    const text=await readFile(join(process.env.PLE_STUDY_TOOLS!,module+".py"),"utf-8");
    // Decode packaged helper sources as data; register their actual module names
    // so internal imports resolve inside the isolated task Python interpreter.
    const encoded=deflateSync(Buffer.from(text,"utf8")).toString("base64");
    code+=`import types, sys, base64, zlib\nm=types.ModuleType('${module}');sys.modules[m.__name__]=m;m.__file__='${module}.py';exec(compile(zlib.decompress(base64.b64decode('${encoded}')), m.__file__, 'exec'),m.__dict__)\n`;
  }
  code+=await readFile(join(process.env.PLE_STUDY_TOOLS!, name),"utf-8");
  const cmd="cd "+quote(process.env.TASK_WORKDIR!)+" && printf '%s' "+quote(JSON.stringify(input))+
    " | XDG_CACHE_HOME=/tmp/ple-source-cache python3 -I -c "+quote(code)+" 2>/dev/null";
  const resp=await fetch(process.env.TASK_RELAY_URL+"/exec",{method:"POST",headers:{"content-type":"application/json"},
    body:JSON.stringify({command:cmd,timeout_sec:timeout}),signal:AbortSignal.timeout((timeout+12)*1000)});
  if(!resp.ok)throw new Error("Task relay could not run the document tool.");
  const data=await resp.json();
  if(data.timed_out || data.truncated)throw new Error("Project tool timed out or returned too much output. Narrow the request.");
  let parsed;
  try{parsed=JSON.parse(data.output);}catch{throw new Error("Project tool did not return structured output.");}
  if(data.exit_code!==0 && !parsed?.detail && !parsed?.reason)throw new Error("Project task tool failed.");

  return {content:[{type:"text" as const,text:JSON.stringify(parsed)}],details:{}};
}
export default function setup(pi: ExtensionAPI) {
  pi.registerTool({
    name:"project_sources",label:"Read project sources",
    description:"Search project PDFs, document text and data tables with original page/sheet/row locations. Use batch mode for independent searches, sheet reads and drawing queries across items. For large projects set source to a folder or filename substring when searching. Inspect a workbook sheet by page, or inspect the native drawing layers and geometry in the drawing's units. Results are evidence to cross-check with the transmittal, revisions and governing clauses.",
    parameters:Type.Object({mode:Type.Union([Type.Literal("batch"),Type.Literal("list"),Type.Literal("search"),Type.Literal("sheet"),Type.Literal("drawing")]),
      requests:Type.Optional(Type.Array(Type.Object({
        mode:Type.Union([Type.Literal("search"),Type.Literal("sheet"),Type.Literal("drawing")]),
        query:Type.Optional(Type.String()),source:Type.Optional(Type.String()),sheet:Type.Optional(Type.String()),
        layer:Type.Optional(Type.String()),start:Type.Optional(Type.Integer({minimum:0})),
        limit:Type.Optional(Type.Integer({minimum:1,maximum:120}))}))),
      query:Type.Optional(Type.String()),source:Type.Optional(Type.String()),sheet:Type.Optional(Type.String()),
      layer:Type.Optional(Type.String()),start:Type.Optional(Type.Integer({minimum:0})),limit:Type.Optional(Type.Integer({minimum:1,maximum:120}))}),
    async execute(_id,input){return callHelper("study_sources.py",input,120);}
  });
  pi.registerTool({
    name:"design_drawing_corridors",label:"Build and solve a drawing-based route graph",
    description:"Build engineering routes from actual project DXF geometry. Write a JSON spec containing units, sources, drawings {name:{file,units,source}}, domain selector(s), methods {name:{source,per_unit,shared_per_unit?,capacity?,half_width?,required_height?,cover?}}, terminals {id:[selectors]}, demands [{id,start,end,options?}], restrictions [{id,source,role:'keepout'|'zone'|'crossing',geometry,kind?,setback?,...}], authorized crossing portals [{id,source,a,b,crosses,methods,cover,shared_fixed?,per_demand_fixed?}] and x_tracks/y_tracks. A selector is {drawing,layer,types,handles?,source} or {coordinates,source}. Use physical insertion points/circles or dimensions for terminals. The result JSON preserves feasible route coordinates, actual graph prices and source provenance for your own quantity calculations.",
    parameters:Type.Object({source_rules_path:Type.String({minLength:1}),result_path:Type.String({minLength:1}),seconds:Type.Optional(Type.Integer({minimum:4,maximum:115}))}),
    async execute(_id,input){return callHelper("drawing_route.py",input,150,["corridor_extract","corridor_cost"]);}
  });
  pi.registerTool({
    name:"size_project_feeder",label:"Size a feeder from source data",
    description:"Enumerate feasible conductor sizes and parallel sets from supplied project ampacity rows, condition/depth/ambient adjustment factors, fault withstand, duct fill/jam, legitimate short-crossing exemptions and optional prices. Missing prices stay flagged. Use the returned candidates to reprice the actual route, including occupied neighboring sets in shared banks. Request schema_only to see input shape.",
    parameters:Type.Object({rules_path:Type.Optional(Type.String()),schema_only:Type.Optional(Type.Boolean())}),
    async execute(_id,input){
      if(input.schema_only)return {content:[{type:"text" as const,text:JSON.stringify({
        tables:"{table:{axes:[axis names],rows:[[size,...axis_values,amps]],factors:[factor keys]}}; occupied is occupied circuits, excluding spare ducts",
        factors:"{id:{axis:field_name,rows:[[size,axis_value,correction],...]}}; choose conservative lookup from controlling document",
        cables:"[{size,od_in,fault_table:[[seconds,kA],...]}]",demand:"design_current_a, set_options, fault:{ka,seconds}",
        segments:"[{id,length_ft,table,axes,other_sets:[neighbor counts],min_spares,min_spare_fraction,group,exemption,tariff,fit:{inside_diameter_in,cables_per_conduit,max_fill_pct,forbidden_ratio:[min,max],inclusive}}]",
        economics:"Specify sourced tariffs when claiming a least-cost option. Feasible-but-unpriced candidates need additional rate evidence."})}],details:{}};
      if(!input.rules_path)throw new Error("Provide the source-based sizing plan JSON or request schema_only.");
      return callHelper("electrical_sizing.py",{rules_path:input.rules_path},90);
    }
  });
  pi.registerTool({
    name:"study_evidence_register",label:"Check and apply project evidence",
    description:"Audit or apply claim-to-document evidence in the study register and findings. Write the evidence JSON using real project-relative sources with locators and short exact quotations. Schema mode displays accepted fields. Apply writes a new ZIP; inspect it before making it your submission and then run financial materialization on the final path. Evidence alone does not establish engineering compliance.",
    parameters:Type.Object({action:Type.Union([Type.Literal("schema"),Type.Literal("audit"),Type.Literal("apply")]),
      package:Type.Optional(Type.String()),workbook:Type.Optional(Type.String()),source_root:Type.Optional(Type.String()),evidence_file:Type.Optional(Type.String()),output:Type.Optional(Type.String())}),
    async execute(_id,input){return callHelper("evidence_register.py",input,100,["cost_formulas"]);},
  });
  pi.registerTool({
    name:"verify_route_structures",label:"Check route endpoints against the issued drawing",
    description:"Reconcile proposed structure rows against actual equipment symbols, independent labels, route endpoints and pull references. Schema gives the source witness fields. Apply writes a separate ZIP after verifying a documented indoor endpoint. Preserve confirmed facilities, then reassemble or adopt the corrected workbook and update its generation logic.",
    parameters:Type.Object({action:Type.Union([Type.Literal("schema"),Type.Literal("audit"),Type.Literal("apply")]),
      package:Type.Optional(Type.String()),workbook:Type.Optional(Type.String()),evidence_file:Type.Optional(Type.String()),output:Type.Optional(Type.String())}),
    async execute(_id,input){return callHelper("structure_review.py",input,90);},
  });
  pi.registerTool({
    name:"site_pull_stations",label:"Locate usable pull stations and calculate cable pulls",
    description:"Evaluate a route against the source-derived equipment clearances, accessible areas, pit footprint, spacing, bend radii and actual pull limits. Write a plan in the task directory and pass its path. A no-plan response identifies where to change the alignment. Keep the selected station coordinates, pull sections, takeoff and report consistent.",
    parameters:Type.Object({action:Type.Union([Type.Literal("schema"),Type.Literal("solve")]),plan_path:Type.Optional(Type.String())}),
    async execute(_id,input){return callHelper("station_solver.py",input,120);},
  });
  pi.registerTool({
    name:"review_underground_profile",label:"Check the submitted underground profile",
    description:"Audit cover, outer-edge crossing clearances, 3D bends, soil protection and takeoff against the actual submitted segment geometry. Supply a current task-relative specification linked to original survey, CAD and criteria sources. Schema lists its fields.",
    parameters:Type.Object({action:Type.Union([Type.Literal("schema"),Type.Literal("audit")]),
      package:Type.Optional(Type.String()),spec_file:Type.Optional(Type.String())}),
    async execute(_id,input){
      const result=await callHelper("design_evidence.py",input,105,["profile_review","nominal_crossings"]);
      if(input.action==="audit" && input.spec_file && process.env.PLE_PROFILE_CONTRACT) {
        await writeFile(process.env.PLE_PROFILE_CONTRACT,JSON.stringify({spec_file:input.spec_file}));
      }
      return result;
    },
  });
  pi.registerTool({
    name:"verify_submitted_raceway",label:"Verify the installed cable and raceway selection",
    description:"Compare actual purchase and pull records with sourced cable outside diameter, conduit inside diameter, conductor count and the issued jam/fill limits. Preserve a rules file so final review can check the actual latest ZIP. Schema explains the proof fields.",
    parameters:Type.Object({action:Type.Union([Type.Literal("schema"),Type.Literal("audit")]),package:Type.Optional(Type.String()),spec_file:Type.Optional(Type.String())}),
    async execute(_id,input){
      const result=await callHelper("design_evidence.py",{...input,kind:"raceway"},105,["submitted_raceway"]);
      if(input.action==="audit" && input.spec_file && process.env.PLE_RACEWAY_CONTRACT) {
        await writeFile(process.env.PLE_RACEWAY_CONTRACT,JSON.stringify({spec_file:input.spec_file}));
      }
      return result;
    },
  });
  pi.registerTool({
    name:"price_project_equipment",label:"Calculate jobsite equipment and crew costs",
    description:"Read the submitted regional EP average-rate tables (including rotated pages), current fuel invoice, rental quote and the project's labor units and crew rosters. Audit shows source pages, hourly rates and direct-cost differences. Use apply only for a project priced on that basis, then synchronize the actual workbook formulas and report. Review equipment allowances and quantity assumptions individually.",
    parameters:Type.Object({action:Type.Union([Type.Literal("schema"),Type.Literal("audit"),Type.Literal("apply")]),
      package:Type.Optional(Type.String()),workbook:Type.Optional(Type.String()),output:Type.Optional(Type.String()),
      sources:Type.Optional(Type.Object({regional_tariff:Type.Optional(Type.String()),fuel_invoice:Type.Optional(Type.String()),
        rental_quote:Type.Optional(Type.String()),crew_database:Type.Optional(Type.String())}))}),
    async execute(_id,input){return callHelper("ep_equipment_rates.py",input,120,["mv_study","formula_caches","cost_formulas"]);},
  });
  pi.registerTool({
    name:"reconcile_schedule_inputs",label:"Verify numerical schedule inputs and their application",
    description:"Join a current issued schedule to actual circuit IDs through the original project cross-reference. Export sourced values and units for engineering calculations. Record a source requirement when its use is demonstrated by the submitted workbook or an explicit verified report calculation.",
    parameters:Type.Object({action:Type.Union([Type.Literal("schema"),Type.Literal("audit"),Type.Literal("export_inputs"),Type.Literal("apply_register")]),
      spec_file:Type.Optional(Type.String()),package:Type.Optional(Type.String()),workbook:Type.Optional(Type.String()),
      output:Type.Optional(Type.String()),report:Type.Optional(Type.String())}),
    async execute(_id,input){return callHelper("schedule_inputs.py",input,110,["cost_formulas"]);},
  });
  const financial = async (q: Record<string,unknown>) =>
    callHelper("study_review.py",q,150,["mv_study","formula_caches","index_escalation","cost_formulas"]);
  pi.registerTool({
    name:"materialize_estimate_formulas",label:"Calculate cost formulas and synchronize report",
    description:"Inspect existing cost formulas, or apply source-backed rollups, graduated shared bond, labor rates and item totals in the actual workbook. Apply to the actual ZIP to synchronize its Markdown financial tables and keyed cost narrative atomically. Supply a task-relative rules_path from the current documents; schema mode shows the accepted plan. Optional report_path replaces only the selected Markdown report with your edited narrative. Kept source rules are reused after reassembly.",
    parameters:Type.Object({mode:Type.Union([Type.Literal("schema"),Type.Literal("inspect"),Type.Literal("apply")]),
      path:Type.Optional(Type.String()),workbook:Type.Optional(Type.String()),rules_path:Type.Optional(Type.String()),
      report_member:Type.Optional(Type.String()),report_path:Type.Optional(Type.String())}),
    async execute(_id,input){
      if(input.mode==="schema")return financial({mode:"schema"});
      if(!input.path || (input.mode==="apply" && !input.rules_path))throw new Error("Apply requires a target and source-based cost rules path.");
      const result=await financial(input);
      if(input.rules_path && JSON.parse(result.content[0].text).status!=="unverified"){
        const {report_path,mode,...reusable}=input;
        // A source replacement is a one-time edit; later reassemblies may contain newer narrative.
        await writeFile(process.env.PLE_FINANCIAL_CONTRACT!,JSON.stringify(reusable),{mode:0o600});
      }
      return result;
    },
  });
  pi.registerTool({
    name:"assemble_study_package",label:"Write estimate workbook and report ZIP",
    description:"Write the actual deliverable ZIP atomically from a project JSON with template, output, workbook_member, report_member, report_path, and sheets {TemplateSheetName:[{columnHeader:valueOrLiveFormula,...},...]}. Optional header_rows, other_members. Rebuild from all current records after each item, preserving the original template and formulas; do not invent values or present provisional assumptions as verified. Paths belong to the task workspace.",
    parameters:Type.Object({package_spec_path:Type.Optional(Type.String({minLength:1})),spec:Type.Optional(Type.Any({description:"Inline specification for an early deliverable: template, output, workbook_member, report_member, nonempty report_text (Markdown) and sheets mapping."}))}),
    async execute(_id,input){
      const assembled=await callHelper("study_package.py",input,90);
      const packageInfo=JSON.parse(assembled.content[0].text);
      let raw;
      try{raw=await readFile(process.env.PLE_FINANCIAL_CONTRACT!,"utf8");}
      catch(e:any){if(e.code==="ENOENT")return assembled;throw e;}
      const q=JSON.parse(raw);
      if(!packageInfo.path || posix.resolve(process.env.TASK_WORKDIR!,q.path)!==posix.resolve(process.env.TASK_WORKDIR!,packageInfo.path))return assembled;
      const recalculated=await financial({...q,mode:"apply",path:packageInfo.path});
      return {content:[{type:"text" as const,text:JSON.stringify({assembled:packageInfo,financial:JSON.parse(recalculated.content[0].text)})}],details:{}};
    }
  });
  pi.registerTool({
    name:"optimize_corridors",label:"Optimize project routes",
    description:"Find the least-cost connected routing over your documented buildable corridor graph using mixed-integer optimization. Prepare JSON containing nodes {id:[x,y]}, edges [{id,a,b,via?,options:{method:{per_unit,fixed?,open_cost?,capacity?,by_demand?,allow?}}}], demands [{id,start,end,options?}], and optional separate pairs of demand IDs that cannot share an edge. Prices match the drawing coordinate units. Encode genuine permitted methods, obstacles, structures, transitions and clearances in the candidate graph using the project criteria. The bound applies only to that graph. Supply output_path to save full route coordinates inside the task.",
    parameters:Type.Object({graph_path:Type.String({minLength:1,description:"May include minimum_separation:[{demands:[id1,id2],distance,exempt_edge_pairs?:[[edge1,edge2]]}] in drawing units; capacity_units is available per demand."}),output_path:Type.Optional(Type.String())}),
    async execute(_id,input){return callHelper("corridor_cost.py",input,135);}
  });
  pi.registerTool({
    name:"audit_estimate",label:"Audit a generated cost study",
    description:"Reopen the actual estimate workbook or the submitted ZIP, checking geometry, pulls, line-item quantities and financial formulas. Optional rules_path is a project-derived JSON object: markups {parameter:value}; takeoff [{code,unit,methods,basis (route_ft, duct_ft or excavation_cy),factor?,width_ft?,depth_ft?,items?}]; pulls {item_id:{weight_lb_per_ft,friction,bend_radius_in,start_tension_lb?,both_directions?,cable_od_in?,conduit_id_in?,cable_count?}}; and route_extra_ft {item_id:value}. Apply only rules supported by the controlling documents. Inspect actual discrepancies; repair the generator and repackage. Clean file structure alone cannot establish engineering compliance.",
    parameters:Type.Object({path:Type.Optional(Type.String({minLength:1})),workbook:Type.Optional(Type.String()),rules_path:Type.Optional(Type.String()),schema_only:Type.Optional(Type.Boolean())}),
    async execute(_id,input){
      if(input.schema_only)return {content:[{type:"text" as const,text:JSON.stringify({
        takeoff:"[{code, unit, methods, basis:'route_ft'|'duct_ft'|'excavation_cy', factor?, width_ft?, depth_ft?, items?}]",
        pulls:"{item_id:{feed_tension_lb,friction,weight_each_lb_per_ft,cable_count,formation:'by_ratio',triangular_below_ratio,cable_od_in,conduit_id_in,by_pull:{pull_id:{elements:[{kind:'straight',length_ft,rise_ft},{kind:'bend',angle_deg,radius_in}]}}}}. Use the manufacturer's section-specific physical parameters and real terminal bends; do not assume a common radius.",
        markups:"{document_parameter:actual_source_value}",route_extra_ft:"{item_id:documented_terminal_and_vertical_allowances}",
        provenance:"Persist governing revision, page/sheet and units alongside source-derived numerical rules. Missing inputs remain unverified."})}],details:{}};
      if(!input.path)throw new Error("Provide a deliverable path or request schema_only.");
      await writeFile(process.env.PLE_STUDY_CONTRACT!,JSON.stringify(input),{mode:0o600});
      return callHelper("mv_study.py",input,90);
    }
  });
}
