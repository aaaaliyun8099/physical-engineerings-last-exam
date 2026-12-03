"""Prototype one task-side action for building and verifying a standalone IFC generator.

CLI: python generate_from_scenes.py --library-dir DIR < request.json
The trusted source folder is selected by the caller, outside the JSON contract.
"""
from __future__ import annotations

import argparse
import ast
import base64
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import zlib


LIBRARY = ("geometry_audit","route_repair","fitting_geometry","rectilinear_planner",
           "network_ifc","scene_background","ifc_schema_validation","service_tiers","row_occupancy","tee_geometry","tee_network","tee_realize","branch_corridors")
PLAN_CALL = "plan=plan_service_networks(archive,beam_width)"
BLOB_LIMIT = 2 << 20


def inlet_runtime_source(folder):
    """Export only the geometry-side anchor audit and binding from the resolver."""
    raw=(Path(folder)/"inlet_anchors.py").read_text(encoding="utf-8")
    tree=ast.parse(raw);definitions={}
    for node in tree.body:
        if isinstance(node,(ast.FunctionDef,ast.ClassDef)):
            definitions[node.name]=node
        elif isinstance(node,(ast.ImportFrom,ast.Import)):
            for n in node.names:definitions[n.asname or n.name.split(".")[0]]=node
        elif isinstance(node,(ast.Assign,ast.AnnAssign)):
            for ref in ast.walk(node):
                if isinstance(ref,ast.Name) and isinstance(ref.ctx,ast.Store):definitions[ref.id]=node
    needed=set();queue=["audit_ifc_inlets","bind_inlet_anchors"]
    while queue:
        key=queue.pop();node=definitions.get(key)
        if node is None:
            if key in ("audit_ifc_inlets","bind_inlet_anchors"):raise ValueError("missing inlet geometry API")
            continue
        if node in needed:continue
        needed.add(node)
        for ref in ast.walk(node):
            if isinstance(ref,ast.Name) and isinstance(ref.ctx,ast.Load) and ref.id in definitions:queue.append(ref.id)
    return "\n\n".join(ast.get_source_segment(raw,n) for n in tree.body if n in needed)+"\n"


def library_source(folder):
    """Flatten only pinned intra-helper imports for an actual single-file deliverable."""
    chunks=[]
    for name in (*LIBRARY,"inlet_anchors"):
        f=Path(folder)/(name+".py")
        s=inlet_runtime_source(folder) if name=="inlet_anchors" else f.read_text(encoding="utf-8")
        lines=s.splitlines(keepends=True)
        for node in ast.walk(ast.parse(s)):
            if isinstance(node,ast.ImportFrom) and node.module in LIBRARY+("__future__",):
                prefix=" "*node.col_offset
                alias="; ".join(x.asname+"="+x.name for x in node.names if x.asname)
                lines[node.lineno-1]=prefix+(alias or "pass  # inlined helper imports")+"\n"
                for i in range(node.lineno,node.end_lineno):lines[i]="\n"
        chunks.append("# ---- "+name+".py ----\n"+"".join(lines))
    src="\n\n".join(chunks)
    if src.count(PLAN_CALL)!=1:raise ValueError("unsupported materializer plan-call signature")
    return src


def safe_path(root,name,suffix):
    if not isinstance(name,str) or not name or len(name)>1024:
        raise ValueError("expected a file path")
    path=(root/name).resolve()
    if not path.is_relative_to(root) or path.suffix.lower()!=suffix:
        raise ValueError("unexpected suffix or path outside task workspace")
    return path


def scene_value(value,root):
    if isinstance(value,str):
        path=safe_path(root,value,".json")
        if path.stat().st_size>BLOB_LIMIT:raise ValueError("scene JSON exceeds byte limit")
        value=json.loads(path.read_bytes())
    if not isinstance(value,dict):raise ValueError("scene must be an object or a JSON file")
    return value


def variations(scene, options):
    """Variants can restrict declared tiers and change search order, never redefine constraints."""
    if not isinstance(options,list) or not 1<=len(options)<=4:raise ValueError("expected one to four variants")
    services=scene.get("services")
    if not isinstance(services,list) or not services:raise ValueError("routing scene requires services")
    names=[s["name"] for s in services]
    if len(set(names))!=len(names):raise ValueError("duplicate service names")
    seen=set()
    for i,opt in enumerate(options):
        if not isinstance(opt,dict) or set(opt)-{"name","levels","service_order","beam_width"}:
            raise ValueError("unsupported variant changes routing requirements")
        label=opt.get("name","candidate-"+str(i+1))
        if not isinstance(label,str) or not label or len(label)>64 or label in seen:raise ValueError("invalid or duplicate candidate label")
        seen.add(label)
        order=opt.get("service_order",names)
        if not isinstance(order,list) or sorted(order)!=sorted(names):raise ValueError("service order must be a permutation")
        levels=opt.get("levels",{})
        if not isinstance(levels,dict) or set(levels)-set(names):raise ValueError("unknown service in tier subset")
        candidate=copy.deepcopy(scene)
        defs={s["name"]:s for s in candidate["services"]}
        for n,subset in levels.items():
            if not isinstance(subset,list) or not subset or len(set(subset))!=len(subset) or any(
                type(v) not in (int,float) or not math.isfinite(v) or v not in defs[n]["levels"] for v in subset):
                raise ValueError("variant tiers must be a subset of permitted levels")
            defs[n]["levels"]=subset
        candidate["services"]=[defs[n] for n in order]
        beam=opt.get("beam_width",6)
        if type(beam) is not int or not 1<=beam<=12:raise ValueError("beam_width must be 1..12")
        yield label,candidate,beam


# Included in the generated file. No sibling files or project asset paths are needed.
DRIVER=r'''
def _scene_curve_length(product, scale, fitting):
    import math
    if not fitting:
        solids=[body for rep in product.Representation.Representations
                if rep.RepresentationIdentifier=='Body' for body in rep.Items if body.is_a('IfcExtrudedAreaSolid')]
        if len(solids)!=1:raise ValueError("route segment lacks one measured extrusion")
        return float(solids[0].Depth)*scale
    curves=[curve for rep in product.Representation.Representations if rep.RepresentationIdentifier=='Axis' for curve in rep.Items]
    if not curves:raise ValueError("fitting has no measurable centreline axes")
    total=0.
    for curve in curves:
        if curve.is_a('IfcPolyline'):
            points=[p.Coordinates for p in curve.Points]
            total+=sum(math.dist(a,b)*scale for a,b in zip(points,points[1:]))
            continue
        if not curve.is_a('IfcIndexedPolyCurve'):raise ValueError("unrecognized fitting centreline")
        for primitive in curve.Segments or ():
            pts=[curve.Points.CoordList[i-1] for i in primitive.wrappedValue]
            if primitive.is_a('IfcLineIndex'):
                total+=sum(math.dist(a,b)*scale for a,b in zip(pts,pts[1:]));continue
            if not primitive.is_a('IfcArcIndex') or len(pts)!=3:raise ValueError("unrecognized fitting axis indices")
            a,b,c=pts;ab,bc,ac=math.dist(a,b),math.dist(b,c),math.dist(a,c)
            if min(ab,bc,ac)<=0:raise ValueError("degenerate fitting")
            ca=(ab*ab+bc*bc-ac*ac)/(2*ab*bc);middle=math.acos(max(-1.,min(1.,ca)))
            if abs(math.sin(middle))<1e-9:raise ValueError("degenerate fitting axis")
            total+=2*(math.pi-middle)*ac/(2*math.sin(middle))*scale
    if total<=0:raise ValueError("empty fitting axis")
    return total


def _scene_build(output, capture=None):
    import json, os, tempfile
    from pathlib import Path
    import ifcopenshell
    from ifcopenshell.util.unit import calculate_unit_scale
    background,scene,beam,extra,_,locked=_SCENE_DATA
    model,_,_,tags=build_background(background)
    if scene.get("topology")=="branched":
        generated,report=realize_branch_scene(model,scene,globals().get("_SCENE_BRANCH_PLAN"))
    else:
        generated, report=realize_service_networks(model,scene,beam)
    if report.get("status")!="applied":
        summary={k:report[k] for k in ("status","detail","blocked_services","time_limit_reached") if k in report}
        if report.get("status")=="no_plan":
            # Explain verifiable facts about the attempted tiers and entries.
            # A tested entry point inside a solid is evidence; failed search
            # by itself does not establish that the physical design is impossible.
            actual=_routing_background(model,scene)
            for s in scene["services"]:
                if s["name"] not in report.get("blocked_services",[]):continue
                levels=s["levels"];points=([s["entry"]] if len(s["entry"])==3
                    else [list(s["entry"])+[z] for z in levels])
                blocked=[]
                for j,ob in enumerate(actual.get("obstacles",[])):
                    if ob.get("services") and s["name"] not in ob["services"]:continue
                    box=ob["box"]
                    if len(box)==6 and any(all(box[k]<=point[k]<=box[k+3] for k in range(3)) for point in points):
                        blocked.append(j)
                summary.setdefault("service_diagnostics",[]).append({"name":s["name"],
                    "permitted_levels_tested":levels[:20],"rows_to_cover":len(scene["rows"]),
                    "required_row_fraction":s["row_fraction"],"terminal_count":len(s.get("terminals",[])),
                    "entry_inside_obstacle_indices":blocked[:8]})
        return summary
    output=Path(output)
    output.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".scene-ifc-",dir=output.parent) as stage:
        checked=Path(stage)/"model.ifc"
        write_model(generated,str(checked))
        validation=validate_ifc_schema(checked)
        if validation["status"]!="passed":
            return {"status":"failed_schema" if validation["status"]=="failed" else "unverified",
                    "detail":schema_explanation(validation),"schema_validation":validation}
        reopened=ifcopenshell.open(str(checked))
        if reopened.schema!="IFC4":raise ValueError("expected a reopened IFC4 model")
        schema_units={"mm":1.,"m":1000.}[scene["unit"]]
        required={s["name"]:[q*schema_units for q in s["entry"]] for s in scene["services"]}
        guard={"overlap_tolerance_mm":scene.get("overlap_tolerance",0.)*schema_units,
               "check_connectivity":True,"check_ports":True,"require_entry_ports":True,
               "entry_points_mm":required}
        if scene.get("separations"):
            guard["separations"]=[{"services":c["services"],"minimum_mm":c["minimum"]*schema_units,
                                   "metric":"axis"} for c in scene["separations"]]
        checks=[audit_routes(reopened,guard)]
        if locked:checks.append(audit_ifc_inlets(reopened,locked,wall_tolerance_mm=guard["overlap_tolerance_mm"]))
        if extra:checks.append(audit_routes(reopened,extra))
        for audit in checks:
            if audit["status"]!="passed":
                return {"status":"failed_physics","detail":audit["summary"],"diagnostics":audit["diagnostics"][:6]}
        scale=1000*calculate_unit_scale(reopened)
        pairing=paired_corridor_metrics(reopened,scene)
        if pairing["status"]!="passed":
            return {"status":"failed_physics","detail":"Sourced shared-corridor requirements were not met",
                    "diagnostics":pairing["diagnostics"],"paired_corridors":pairing["pairs"]}
        lengths={}; count=0
        for name,meta in report["physical_products"].items():
            linear=sum(_scene_curve_length(reopened.by_guid(g),scale,False) for g in meta["segments"])
            curved=sum(_scene_curve_length(reopened.by_guid(g),scale,True) for g in meta["fittings"])
            length=linear+curved
            planned_length=report["services"][name]["measured_length_mm"]
            if planned_length is not None and not math.isclose(length,planned_length,rel_tol=1e-7,abs_tol=.001):
                raise ValueError("reopened route length inconsistent with planned tangents and arcs")
            lengths[name]=length;count+=len(meta["segments"])+len(meta["fittings"])
        if capture:
            # This is the exact solved constructive plan for these scene data.
            # The replay keeps all calls to actual IFC constructors and all geometric audits.
            if "branch_skeletons" in report:
                clean={"branch_skeletons":report["branch_skeletons"]}
            else:
                clean={k:report[k] for k in ("units","weighted_length_mm","total_length_mm","services","pair_clearances")}
            clean["status"]="planned"
            Path(capture).write_text(json.dumps(clean,allow_nan=False),encoding="utf-8")
        os.replace(checked,output)
    return {"status":"passed","length_mm":sum(lengths.values()),"lengths_mm":lengths,
            "service_count":len(lengths),"route_products":count,"background_tags":len(tags),
            "schema_validation":validation,"paired_corridors":pairing["pairs"],"physics":[a["summary"] for a in checks],
            "occupied_coverage":{k:v["occupied_coverage"] for k,v in report["physical_products"].items() if "occupied_coverage" in v},
            "levels_mm":{k:v["level_mm"] for k,v in report["services"].items()},
            "assignment":{s["name"]:s["selected_band"] for s in scene["services"] if "selected_band" in s},
            "min_coverage":{k:min(v["verified_coverage"].values()) for k,v in report["physical_products"].items()}}


if __name__=="__main__":
    from pathlib import Path
    import json,sys
    try:
        out=Path(sys.argv[1]) if len(sys.argv)>1 else Path(__file__).resolve().with_name(_SCENE_DATA[4])
        _result=_scene_build(out,sys.argv[2] if len(sys.argv)>2 else None)
    except Exception as _exc:
        _result={"status":"invalid_or_unverified","detail":(type(_exc).__name__+": "+str(_exc))[:500]}
    print(json.dumps(_result,allow_nan=False))
    sys.exit(0 if _result.get("status")=="passed" else 1)
'''


def pack(obj):
    return base64.b64encode(zlib.compress(json.dumps(obj,allow_nan=False,separators=(",",":")).encode(),9)).decode()


def script(library, data, sealed=None, search_seconds=None):
    header="from __future__ import annotations\nimport base64,json,zlib\n"
    header+=f"_SCENE_DATA=json.loads(zlib.decompress(base64.b64decode({pack(data)!r})))\n"
    if sealed is not None:
        # Replay the search result captured by this action, never an input-supplied plan.
        header+=f"_SEALED_PLAN={pack(sealed)!r}\n"
        if "branch_skeletons" in sealed:
            header+="_SCENE_BRANCH_PLAN=json.loads(zlib.decompress(base64.b64decode(_SEALED_PLAN)))['branch_skeletons']\n"
        else:
            library=library.replace(PLAN_CALL,"plan=json.loads(zlib.decompress(base64.b64decode(_SEALED_PLAN)))",1)
    elif search_seconds is not None:
        library=library.replace(PLAN_CALL,f"plan=plan_service_networks(archive,beam_width,{float(search_seconds)!r})",1)
    return header+library+"\n\n"+DRIVER


def run(script_path, ifc, capture, deadline):
    remain=deadline-time.monotonic()
    if remain<1:return {"status":"timeout","detail":"action time budget exhausted"}
    args=[sys.executable,"-I","-B",str(script_path),str(ifc)]
    if capture:args.append(str(capture))
    try:
        proc=subprocess.run(args,cwd=script_path.parent,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL,timeout=remain)
    except subprocess.TimeoutExpired:return {"status":"timeout","detail":"candidate exceeded verification time"}
    try:
        result=json.loads(proc.stdout.decode())
        if not isinstance(result,dict) or (result.get("status")=="passed" and proc.returncode!=0):raise ValueError
        if result.get("status")=="passed" and not ifc.is_file():raise ValueError
        return result
    except (ValueError,UnicodeError):
        return {"status":"unverified","detail":f"generator produced no valid verification report (exit {proc.returncode})"}


def generate_from_scenes(req, library, root, time_budget=180, frozen_inlets=None):
    root=Path(root).resolve()
    if not isinstance(req,dict) or set(req)-{"background","routing","generator","variants","extra_audit","default_ifc"}:
        raise ValueError("unsupported request")
    if library.count(PLAN_CALL)!=1:raise ValueError("incompatible trusted materializer")
    bg=scene_value(req["background"],root); route=scene_value(req["routing"],root)
    extra=scene_value(req["extra_audit"],root) if req.get("extra_audit") else {}
    default=req.get("default_ifc","model.ifc")
    if not isinstance(default,str) or Path(default).name!=default or "/" in default or "\\" in default or not default.endswith(".ifc"):
        raise ValueError("default IFC must be a simple .ifc filename")
    final=safe_path(root,req["generator"],".py")
    original=hashlib.sha256(final.read_bytes()).hexdigest() if final.is_file() else None
    if route.get("tier_policy") and "variants" in req:raise ValueError("choose a source tier policy or explicit discrete variants")
    if route.get("tier_policy"):
        from service_tiers import tier_options
        candidates=[(n,v,6) for n,v in tier_options(route,frozen_inlets)]
        if not candidates:return {"status":"no_verified_generator","detail":"No envelope-compatible tier assignment in sourced bands","candidates":[]}
    else:
        candidates=list(variations(route,req.get("variants",[{}])))
    if any(s.get("branch") for s in route["services"]):

        branches=[(label+"-branch",{**v,"topology":"branched"},bw) for label,v,bw in candidates]
        # A genuine complete network is prioritized; keep a continuous alternative for comparison.
        candidates=branches[:2]+candidates[:1]+branches[2:3]
    final.parent.mkdir(exist_ok=True,parents=True)
    until=time.monotonic()+time_budget
    notes=[];success=[]
    with tempfile.TemporaryDirectory(prefix=".scene-generator-",dir=final.parent) as d:
        scratch=Path(d)
        for i,(label,variant,beam) in enumerate(candidates):
            folder=scratch/str(i);folder.mkdir()
            f=folder/"draft.py"; model=folder/"scratch.ifc"; capture=folder/"computed-path.json"
            data=[bg,variant,beam,extra,default,frozen_inlets]
            # Give a physical solve time to finish. Equal slices can interrupt *all*
            # four large alternatives before even the first complete IFC is ready.
            remaining=max(0,until-time.monotonic())
            budget=min(85.,max(0.,remaining-min(20.,time_budget/3)))
            if budget<6:
                notes.append({"name":label,"status":"not_attempted","detail":"time reserved for sealed-plan validation"})
                continue
            solve_seconds=min(50.,max(.2,budget-min(15.,budget*.28)))
            f.write_text(script(library,data,search_seconds=solve_seconds),encoding="utf-8")
            started=time.monotonic()
            report=run(f,model,capture,started+budget)
            notes.append({"name":label,"seconds":round(time.monotonic()-started,3),**report})
            if report.get("status")=="passed" and capture.is_file():
                success.append((report["length_mm"],i,data,capture,model,label))
        for length,i,data,capture,model,label in sorted(success,key=lambda row:(row[0],row[1])):
            f=scratch/f"accepted-{i}.py"; out=scratch/f"replay-{i}.ifc"
            f.write_text(script(library,data,json.loads(capture.read_bytes())),encoding="utf-8")
            rep=run(f,out,None,until)
            if rep.get("status")!="passed":notes.append({"name":label,"phase":"replay",**rep});continue
            original_ifc=hashlib.sha256(model.read_bytes()).hexdigest()
            if hashlib.sha256(out.read_bytes()).hexdigest()!=original_ifc:
                notes.append({"name":label,"phase":"replay","status":"unverified","detail":"replayed IFC bytes differ"})
                continue
            # Cooperating actions share an advisory lock on the output directory,
            # so a late-finishing request cannot overwrite a newer valid deliverable.
            import fcntl
            lock=os.open(final.parent,os.O_RDONLY)
            try:
                fcntl.flock(lock,fcntl.LOCK_EX)
                if (hashlib.sha256(final.read_bytes()).hexdigest() if final.is_file() else None)!=original:
                    return {"status":"conflict","detail":"generator changed while candidates ran","candidates":notes}
                digest=hashlib.sha256(f.read_bytes()).hexdigest()
                os.replace(f,final)
            finally:
                os.close(lock)
            return {"status":"installed","candidate":label,"length_mm":length,"ifc_sha256":original_ifc,
                    "generator_sha256":digest,"candidates":notes}
    return {"status":"no_verified_generator","detail":"No candidate produced a repeatable physically verified IFC",
            "candidates":notes}


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument("--library-dir",type=Path,required=True)
    parser.add_argument("--time-budget",type=int,choices=range(1,301),default=180,metavar="SECONDS")
    args=parser.parse_args()
    try:
        raw=sys.stdin.buffer.read(BLOB_LIMIT+1)
        if len(raw)>BLOB_LIMIT:raise ValueError("request exceeds byte limit")
        answer=generate_from_scenes(json.loads(raw),library_source(args.library_dir),Path.cwd(),args.time_budget)
    except (ValueError,TypeError,KeyError,IndexError,RecursionError,OSError) as e:
        answer={"status":"invalid_or_unverified","detail":str(e)[:450]}
    print(json.dumps(answer,allow_nan=False))
    sys.exit(0 if answer["status"]=="installed" else 1)

