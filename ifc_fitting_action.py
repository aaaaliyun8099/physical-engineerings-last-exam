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


def network_action(args,library):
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
                saved=Path(stage)/"verified.ifc";revised.write(str(saved));ifcopenshell.open(str(saved));os.link(saved,output)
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
