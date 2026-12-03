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
           "network_ifc","scene_background")
PLAN_CALL = "plan=plan_service_networks(archive,beam_width)"
BLOB_LIMIT = 2 << 20


def library_source(folder):
    """Flatten only pinned intra-helper imports for an actual single-file deliverable."""
    chunks=[]
    for name in LIBRARY:
        f=Path(folder)/(name+".py")
        s=f.read_text(encoding="utf-8"); lines=s.splitlines(keepends=True)
        for node in ast.walk(ast.parse(s)):
            if isinstance(node,ast.ImportFrom) and node.module in LIBRARY+("__future__",):
                if any(x.asname for x in node.names):raise ValueError("unsupported aliased helper import")
                prefix=" "*node.col_offset
                lines[node.lineno-1]=prefix+"pass  # inlined helper imports\n"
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
    arcs=[curve for rep in product.Representation.Representations if rep.RepresentationIdentifier=='Axis'
          for curve in rep.Items if curve.is_a('IfcIndexedPolyCurve')]
    if len(arcs)!=1:raise ValueError("fitting lacks one circular axis representation")
    curve=arcs[0]
    total=0.
    for primitive in curve.Segments or ():
        if not primitive.is_a('IfcArcIndex'):raise ValueError("non-circular fitting axis")
        a,b,c=(curve.Points.CoordList[i-1] for i in primitive.wrappedValue)
        ab,bc,ac=math.dist(a,b),math.dist(b,c),math.dist(a,c)
        if min(ab,bc,ac)<=0:raise ValueError("degenerate fitting")
        ca=(ab*ab+bc*bc-ac*ac)/(2*ab*bc)
        middle=math.acos(max(-1.,min(1.,ca)))
        if abs(math.sin(middle))<1e-9:raise ValueError("degenerate fitting axis")
        radius=ac/(2*math.sin(middle))
        total+=2*(math.pi-middle)*radius*scale
    if total<=0:raise ValueError("empty fitting axis")
    return total


def _scene_build(output, capture=None):
    import json, os, tempfile
    from pathlib import Path
    import ifcopenshell
    from ifcopenshell.util.unit import calculate_unit_scale
    background,scene,beam,extra,_=_SCENE_DATA
    model,_,_,tags=build_background(background)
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
        if extra:checks.append(audit_routes(reopened,extra))
        for audit in checks:
            if audit["status"]!="passed":
                return {"status":"failed_physics","detail":audit["summary"],"diagnostics":audit["diagnostics"][:6]}
        scale=1000*calculate_unit_scale(reopened)
        lengths={}; count=0
        for name,meta in report["physical_products"].items():
            linear=sum(_scene_curve_length(reopened.by_guid(g),scale,False) for g in meta["segments"])
            curved=sum(_scene_curve_length(reopened.by_guid(g),scale,True) for g in meta["fittings"])
            length=linear+curved
            if not math.isclose(length,report["services"][name]["measured_length_mm"],rel_tol=1e-7,abs_tol=.001):
                raise ValueError("reopened route length inconsistent with planned tangents and arcs")
            lengths[name]=length;count+=len(meta["segments"])+len(meta["fittings"])
        if capture:
            # This is the exact solved constructive plan for these scene data.
            # The replay keeps all calls to actual IFC constructors and all geometric audits.
            clean={k:report[k] for k in ("units","weighted_length_mm","total_length_mm","services","pair_clearances")}
            clean["status"]="planned"
            Path(capture).write_text(json.dumps(clean,allow_nan=False),encoding="utf-8")
        os.replace(checked,output)
    return {"status":"passed","length_mm":sum(lengths.values()),"lengths_mm":lengths,
            "service_count":len(lengths),"route_products":count,"background_tags":len(tags),
            "physics":[a["summary"] for a in checks],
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


def script(library, data, sealed=None):
    header="from __future__ import annotations\nimport base64,json,zlib\n"
    header+=f"_SCENE_DATA=json.loads(zlib.decompress(base64.b64decode({pack(data)!r})))\n"
    if sealed is not None:
        # Replay the search result captured by this action, never an input-supplied plan.
        header+=f"_SEALED_PLAN={pack(sealed)!r}\n"
        library=library.replace(PLAN_CALL,"plan=json.loads(zlib.decompress(base64.b64decode(_SEALED_PLAN)))",1)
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


def generate_from_scenes(req, library, root, time_budget=180):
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
    candidates=list(variations(route,req.get("variants",[{}])))
    final.parent.mkdir(exist_ok=True,parents=True)
    until=time.monotonic()+time_budget
    notes=[];success=[]
    with tempfile.TemporaryDirectory(prefix=".scene-generator-",dir=final.parent) as d:
        scratch=Path(d)
        for i,(label,variant,beam) in enumerate(candidates):
            folder=scratch/str(i);folder.mkdir()
            f=folder/"draft.py"; model=folder/"scratch.ifc"; capture=folder/"computed-path.json"
            data=[bg,variant,beam,extra,default];f.write_text(script(library,data),encoding="utf-8")
            # Reserve time for one independent deterministic replay before publishing.
            remaining=max(0,until-time.monotonic());budget=min(80.,max(0.,remaining-min(15.,remaining/3))/(len(candidates)-i))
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

