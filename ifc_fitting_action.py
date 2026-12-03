"""Run geometry fitting operations inside the task container. All paths are task paths."""
import ast
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import zlib


def _insert_library(path, library):
    if path.is_symlink() or not path.is_file() or path.suffix.lower() != ".py":
        raise ValueError("choose an existing solver-authored Python generator")
    source=path.read_text(encoding="utf-8")
    begin="# BEGIN PLE PORT AND FITTING HELPERS"
    end="# END PLE PORT AND FITTING HELPERS"
    block=begin+"\n"+library.rstrip()+"\n"+end+"\n\n"
    if begin in source or end in source:
        if block in source: return "already embedded"
        raise ValueError("a different helper block is already present")
    tree=ast.parse(source)
    body=list(tree.body)
    if body and isinstance(body[0],ast.Expr) and isinstance(body[0].value,ast.Constant) and isinstance(body[0].value.value,str):
        body.pop(0)
    while body and isinstance(body[0],ast.ImportFrom) and body[0].module=="__future__":body.pop(0)
    if not body:raise ValueError("the generator contains no implementation yet")
    first=body[0];line=min([first.lineno]+[d.lineno for d in getattr(first,"decorator_list",[])])-1
    lines=source.splitlines(keepends=True)
    merged="".join(lines[:line])+block+"".join(lines[line:])
    compile(merged,str(path),"exec")
    destination=None
    try:
        with tempfile.NamedTemporaryFile(mode="w",dir=path.parent,encoding="utf-8",delete=False) as f:
            destination=Path(f.name);f.write(merged)
        os.chmod(destination,path.stat().st_mode);os.replace(destination,path)
    finally:
        if destination:destination.unlink(missing_ok=True)
    return "embedded"


def fitting_action(args, library):
    action=args["action"]
    if action=="embed":
        result=_insert_library(Path(args["generator"]), library)
        return {"status":result,"use":"After producing model m, call m, report = add_tangent_elbow(m, first_name_or_guid, second_name_or_guid, bend_radius_mm, service_classes); check report['status'], then write m to the brief's path. For explicitly constrained tail shortening use shorten_route_tails(m, rules, selected_services)."}
    if action not in ("preview","apply"):raise ValueError("unknown action")
    import ifcopenshell
    model_path=Path(args["model"])
    if model_path.is_symlink() or not model_path.is_file():raise ValueError("expected an existing IFC model")
    out=Path(args["output"]) if action=="apply" else None
    if out and (out.suffix.lower()!=".ifc" or out.exists() or out.is_symlink() or out.resolve()==model_path.resolve()):
        raise ValueError("apply requires a new, distinct scratch .ifc path")
    ns={"__name__":"ple_fitting_library"}
    exec(compile(library,"<IFC fitting library>","exec"),ns)
    model=ifcopenshell.open(str(model_path))
    revised,report=ns["add_tangent_elbow"](model,args["first"],args["second"],args["radius_mm"],args.get("service_classes"))
    if report["status"]!="applied":return report
    if out:
        # A run that dies part way must never leave a partial IFC at the requested path.
        with tempfile.TemporaryDirectory(dir=out.parent) as staging:
            staged=Path(staging)/"result.ifc";revised.write(str(staged))
            reread=ifcopenshell.open(str(staged));reread.by_guid(report["fitting_guid"])
            os.link(staged,out)
        report["output"]=str(out)
    else:report["status"]="preview"
    return report


"""Task-side network planner commands; a read-only preview or explicitly named scratch output."""
import json
from pathlib import Path


NETWORK_SCHEMA = {
    "units":"All scene dimensions and coordinates share unit mm or m. Output uses world XYZ in mm.",
    "background_scene":"For action=background or build_background(scene), use id, units (mm/m/ft), spatial {project,site,building,storey}, sources (source-id to citation), catalog (named equipment types with ifc_class, shape and size or diameter, evidence IDs), items ({type,tag,at:[x,y,bottomZ],evidence}, optional yaw_deg/mount_under), or rows and shared anchors. Optional rigid storey frame. Keep this separate from the routing scene; its geometric inputs use world coordinates.",
    "required_scene":{"unit":"mm or m","axis":"x or y (axis along parallel rows)","bounds":"[minX,minY,maxX,maxY]",
                      "rows":"[{id,start,end,cross}]; start/end measured along axis; cross is the other coordinate",
                      "services":"list below"},
    "service":{"name":"unique service/system name","entry":"[x,y] or fixed [x,y,z] physical feed",
               "levels":"allowed centreline elevations from drawings","width":"outer width or jacket diameter",
               "height":"outer height or jacket diameter","bend_radius":"permitted centreline radius",
               "row_reach":"maximum perpendicular distance to count as service","row_fraction":"required fraction in (0,1]",
               "terminals":"[{id,box,reach}]; box=[loX,loY,hiX,hiY] or [loX,loY,loZ,hiX,hiY,hiZ], set equal endpoints for a point",
               "for_ifc":"ifc_class (IfcPipeSegment/IfcCableCarrierSegment/IfcCableSegment/IfcDuctSegment), profile (round/rectangle); optional predefined_type, object_type, entry_name, end_name, psets and fitting_psets. Property values may use {tag}, {system}, {index}, {length_mm}, {width_mm}, {height_mm}, {level_mm}, {radius_mm}, {start_x_mm} etc.; explicit IFC length type needs unit mm or m"},
    "optional":{"obstacles":"[{box:[loX,loY,loZ,hiX,hiY,hiZ],clearance,services}]. Omit services to apply to all. Include clearance zones, not just object bounds.",
                "separations":"[{services:[name1,name2],minimum}]. Gaps apply to straight and bent envelopes.",
                "background_obstacles":"ifc_bounds (default, include actual IFC solids) or declared (supply measured boxes). Apply always checks reopened geometry.",
                "storey":"Name or GlobalId if multiple storeys exist","overlap_tolerance":"task-defined allowed physical overlap, defaults to numerical precision"},
    "output":"Ordered untrimmed corners, physical tangent segments, bent fittings/ports, per-row coverage, distances to all supplied terminals and conservative envelope margins. No-plan means a bounded search failed, so revisit evidence, lane/tier choices or solve independently.",
    "embed":"Use on your existing generator. build_background(background_scene) returns (model,storey,context,by_tag), or use the model you already authored. Supply coordinates parsed from this project's files. After making the actual IFC background, call model,report=realize_service_networks(model, routing_scene); handle report['status'] and write that model. The helper emits generic names. Attach explicitly required project property sets/classifications from the brief to report['physical_products'] GlobalIds. Reopen with audit_ifc_routes."
}


NETWORK_SCHEMA["source_tier_options"]={
    "tier_policy":{"source":"evidence for selectable elevations","bands":{"band":{"bottom":"outer-envelope lower elevation","top":"upper elevation","source":"drawing/criterion"}},
    "services":{"service name":{"source":"this service is allowed here","entry_z":"preserve or source_xy_only (requires independently frozen XY to release a 3D guess)",
        "allowed":[{"band":"band","clear_below":"required bottom gap","clear_above":"required upper gap"}]}},
    "band_separations":"optional [{services:[a,b],band,minimum,source}]",
    "clear_below_services":"optional [{service,band,minimum,source}] for access below an envelope"},
    "selection":"All dimensions use routing scene units; physical envelope, pair spacing, original obstacles, coverage and target requirements remain active. The final one-action build ranks verified physical choices by measured length."}
NETWORK_SCHEMA["boundary_faces"]={
    "shape":"inside_wall_face", "ifc_class":"IfcWall", "span":"source-measured length", "height":"source-measured height",
    "at":"bottom midpoint on interior face; yaw sets local X along face","outward_side":"positive_local_y or negative_local_y",
    "thickness":"if documented, positive thickness extruded OUTWARD; if unissued, set thickness_status:unspecified for a bounded actual IFC SurfaceModel. Never discard known solids or offset a measured face to hide a clash."}


NETWORK_SCHEMA["equipment_coverage"]={"scene_field":"{source,ifc_classes,object_types?,max_row_offset}",
    "meaning":"When the task serves rows of physical devices, identify their real IFC classes/types and the drawing-sourced perpendicular row assignment tolerance. The planner derives minimal additional header portions to cover the nominal row, occupied device widths, and device centres; the reopened geometry must satisfy all three."}
NETWORK_SCHEMA["paired_corridors"]={"scene_field":"optional paired_corridors list of {services:[two distinct native service names],source,layout:vertical|horizontal,prefer_common_band?,alignment_tolerance?,max_center_spacing?,minimum_outer_gap?,minimum_shared_fraction?}",
    "reading":"Use only dimensions or service-access requirements from source. Horizontal shared runs need a documented maximum lateral center spacing and a legal transition from the fixed inlet. Readback measures real outer envelopes and projected common straight lengths; this neither merges networks nor certifies bracket capacity."}


NETWORK_SCHEMA["branched_topology"]={
    "model input":"To compare source-grounded branch candidates, each service needing a branch supplies branch:{source,run_takeoff,branch_takeoff,min_straight,spine_stations?,edges?,junctions?,equipment_ports?}. Lengths are scene units; finite takeoffs and minimum straight fabrication lengths must have a basis. Edges optionally define explicit {start,end,section} with coordinates in world scene units; optional sections_mm and takeoffs_mm are named physical specifications.",
    "search":"When no edges are supplied, enumerate parallel-row coverage groups, candidate spine stations and reach-based peripheral headers. Real 3-port takeoffs, bent tangencies, true source hookups, measured row/device coverage and finite physical envelopes must pass before selection. Supply/return circuits remain separate systems. A nearby run is not an equipment hookup."}


def _inlet_bound_library(library, anchors):
    import base64,json
    packed=base64.b64encode(json.dumps(anchors,allow_nan=False).encode()).decode()
    return library+('''
import json as _ple_json, base64 as _ple_b64, time as _ple_time
_ple_locked_inlets=_ple_json.loads(_ple_b64.b64decode(%r))
_ple_search_original=plan_service_networks
_ple_realize_original=realize_service_networks
def _ple_tier_choices(scene):
    bound=bind_inlet_anchors(scene,_ple_locked_inlets) if _ple_locked_inlets else scene
    return tier_options(bound,_ple_locked_inlets)
def plan_service_networks(scene,beam_width=6,max_seconds=50):
    opts=_ple_tier_choices(scene)
    if not opts:return {"status":"no_plan","detail":"No physically admissible assignment in the declared tier bands"}
    start=_ple_time.monotonic();best=None;attempts=[]
    for i,(name,variant) in enumerate(opts):
        left=max(0.,max_seconds-(_ple_time.monotonic()-start))
        if left<.2:break
        result=_ple_search_original(variant,beam_width,left/(len(opts)-i))
        attempts.append({"name":name,"status":result.get("status"),"detail":result.get("detail")})
        if result.get("status")=="planned" and (best is None or result["total_length_mm"]<best["total_length_mm"]):best=result
    return best or {"status":"no_plan","detail":"Bounded source-compatible tier search was unsuccessful","tier_attempts":attempts}
def realize_service_networks(model,scene,beam_width=6,prepared_plan=None):
    import ifcopenshell
    if prepared_plan is not None:return _ple_realize_original(model,scene,beam_width,prepared_plan)
    opts=_ple_tier_choices(scene)
    best=None;attempts=[]
    for name,design in opts:
        out,report=(realize_branch_scene(model,design) if any(s.get("branch") for s in design["services"]) else _ple_realize_original(model,design,beam_width))
        if report.get("status")=="applied" and _ple_locked_inlets:
            check=audit_ifc_inlets(out,_ple_locked_inlets,wall_tolerance_mm=design.get("overlap_tolerance",0.)*{"mm":1.,"m":1000.}[design["unit"]])
            if check["status"]!="passed":
                report={"status":check["status"],"detail":check["summary"],"diagnostics":check["diagnostics"]}
            else:report["frozen_inlet_audit"]=check["summary"]
        attempts.append({"name":name,"status":report.get("status"),"detail":report.get("detail")})
        if report.get("status")=="applied" and (best is None or report["total_length_mm"]<best[1]["total_length_mm"]):
            report["band_assignment"]={s["name"]:s["selected_band"] for s in design["services"] if "selected_band" in s}
            best=(out,report)
    return best or (ifcopenshell.file.from_string(model.to_string()),{"status":"no_plan","detail":"No verified physical route","tier_attempts":attempts})
''' % packed)


def network_action(args,library):
    if args.get("_trusted_inlets") is not None or "def tier_options(" in library:
        library=_inlet_bound_library(library,args.get("_trusted_inlets"))
    import os,tempfile
    if args["action"]=="schema":return NETWORK_SCHEMA
    if args["action"]=="embed":
        result=_insert_library(Path(args["generator"]),library)
        return {"status":result,"use":NETWORK_SCHEMA["embed"]}
    if args["action"] not in ("background","plan","apply"):raise ValueError("unknown network action")
    path=Path(args["scene"])
    if path.is_symlink() or not path.is_file() or path.stat().st_size>2_000_000:raise ValueError("provide a plain JSON scene of at most 2 MB")
    scene=json.loads(path.read_text(encoding="utf-8"))
    ns={"__name__":"ple_network_library"};exec(compile(library,"<network library>","exec"),ns)
    model=None
    if args.get("model"):
        import ifcopenshell
        src=Path(args["model"])
        if src.is_symlink() or not src.is_file():raise ValueError("expected solver-authored background IFC")
        model=ifcopenshell.open(str(src))
    def fresh(file,extension):
        file=Path(file)
        if file.suffix.lower()!=extension or file.exists() or file.is_symlink():raise ValueError("choose a new scratch "+extension+" path")
        return file
    if args["action"]=="background":
        import ifcopenshell
        output=fresh(args["output"],".ifc")
        constructed,storey,_,parts=ns["build_background"](scene)
        with tempfile.TemporaryDirectory(dir=output.parent) as stage:
            saved=Path(stage)/"background.ifc";constructed.write(str(saved))
            reread=ifcopenshell.open(str(saved));reread.by_guid(storey.GlobalId);os.link(saved,output)
        return {"status":"applied","output":str(output),"storey":storey.Name,"parts":len(parts)}
    output=fresh(args["output"],".ifc") if args["action"]=="apply" else None
    target=fresh(args["plan_output"],".json") if args.get("plan_output") else None
    beam=args.get("beam_width",6)
    if output is not None:
        if model is None:raise ValueError("apply requires a solver-authored model with its project background")
        revised,report=ns["realize_service_networks"](model,scene,beam)
        if report["status"]=="applied":
            with tempfile.TemporaryDirectory(dir=output.parent) as stage:
                saved=Path(stage)/"verified.ifc";revised.write(str(saved));ifcopenshell.open(str(saved))
                if "validate_ifc_schema" in ns:
                    schema=ns["validate_ifc_schema"](saved)
                    if schema["status"]!="passed":return {"status":schema["status"],"schema_validation":schema,"detail":ns["schema_explanation"](schema)}
                os.link(saved,output)
            report["output"]=str(output)
    else:
        if model is not None:scene=ns["_routing_background"](model,scene)
        report=ns["plan_service_networks"](scene,beam)
    if target:
        with target.open("x",encoding="utf-8") as f:json.dump(report,f,allow_nan=False)
        report["plan_output"]=str(target)
    if len(json.dumps(report))>13000:
        return {"status":report["status"],"detail":report.get("detail"),"total_length_mm":report.get("total_length_mm"),
                "output":report.get("output"),"plan_output":str(target) if target else None,
                "services":{s:{"level_mm":r["level_mm"],"bends":len(r["elbows"]),
                               "min_row_coverage":min(r["row_coverage"].values())} for s,r in report.get("services",{}).items()},
                "note":"Provide plan_output when you need the complete geometry JSON."}
    return report


if __name__=="__main__":
    try:
        args=json.load(sys.stdin)
        library=zlib.decompress(base64.b64decode(args.pop("library"),validate=True)).decode("utf8")
        operation=network_action if args.pop("network",False) else fitting_action
        print(json.dumps(operation(args,library),allow_nan=False))
    except (OSError,RuntimeError,ValueError,TypeError,KeyError,ImportError,SyntaxError) as error:
        print(json.dumps({"status":"unverified","reason":str(error)[:450]}))
