"""Derive immutable physical feed coordinates from original drawing evidence."""
from collections import defaultdict
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import struct
import sys
import unicodedata

ANCHOR_EXTENSIONS={".png",".jpeg",".jpg",".pdf",".txt",".md",".csv",".tsv"}
EXCLUDED_DIRS={".git","output","outputs","artifacts","tests","grader","graders","node_modules","__pycache__"}
FACTORS={"mm":1.,"m":1000.,"ft":304.8,"in":25.4}
LIMIT=64<<20


def _an_text(s,label,limit=600):
    if not isinstance(s,str) or not s.strip() or len(s)>limit:raise ValueError("invalid "+label)
    return s.strip()


def _an_norm(s):
    return " ".join(unicodedata.normalize("NFKC",s).casefold().split())


def _an_num(x):
    if isinstance(x,bool) or not isinstance(x,(int,float)) or not math.isfinite(x):raise ValueError("expected finite measurement")
    return float(x)


def _an_vec(a,d):
    if not isinstance(a,(list,tuple)) or len(a)!=d:raise ValueError("invalid coordinate vector")
    return tuple(_an_num(v) for v in a)


def _an_digest(path):
    h=hashlib.sha256()
    with path.open("rb") as f:
        for data in iter(lambda:f.read(1<<20),b""):h.update(data)
    return h.hexdigest()


def _an_path(root,name):
    raw=Path(_an_text(name,"project path",1000))
    if ".." in raw.parts:raise ValueError("source path may not traverse parent directories")
    target=root/raw
    if not target.is_relative_to(root):raise ValueError("source path outside project")
    probe=root
    for k in target.relative_to(root).parts:
        probe=probe/k
        if probe.is_symlink():raise ValueError("symlink in input path")
    return target


def snapshot_drawn_inputs(root):
    root=Path(root).resolve()
    if root.parent==root:raise ValueError("specify an input workspace; root filesystem is not a drawing folder")
    files={}; skipped=0;total=0
    for parent,dirs,names in os.walk(root,followlinks=False):
        dirs[:]=sorted(k for k in dirs if k.casefold() not in EXCLUDED_DIRS and not k.startswith(".") and not (Path(parent)/k).is_symlink())
        for name in sorted(names):
            path=Path(parent)/name
            if path.suffix.lower() not in ANCHOR_EXTENSIONS or path.is_symlink() or not path.is_file():continue
            size=path.stat().st_size
            if size>LIMIT or len(files)>=512 or total+size>384<<20:
                skipped+=1;continue
            files[path.relative_to(root).as_posix()]={"size":size,"sha256":_an_digest(path)};total+=size
    return {"version":1,"files":files,"skipped":skipped}


def _an_verify_ref(root,manifest,ref):
    path=_an_path(root,ref["file"])
    rel=path.relative_to(root).as_posix(); record=manifest["files"].get(rel)
    if not record or not path.is_file() or path.stat().st_size!=record["size"] or _an_digest(path)!=record["sha256"]:
        raise ValueError("drawing absent from, or changed since, initial source snapshot: "+rel)
    locator=_an_text(ref["location"],"sheet/detail/record locator",240)
    return path,{"file":rel,"location":locator,"sha256":record["sha256"]}


def _an_page_image(path,ref):
    if path.suffix.lower()==".png":
        with path.open("rb") as f:head=f.read(24)
        if head[:8]!=b"\x89PNG\r\n\x1a\n" or head[12:16]!=b"IHDR":raise ValueError("invalid PNG")
        return tuple(map(float,struct.unpack(">II",head[16:24])))
    if path.suffix.lower() in (".jpeg",".jpg"):
        # SOF carries native JPEG sample dimensions; no rendering or OCR is necessary.
        with path.open("rb") as f:
            if f.read(2)!=b"\xff\xd8":raise ValueError("invalid JPEG")
            while True:
                prefix=f.read(1)
                if not prefix:break
                if prefix!=b"\xff":continue
                marker=f.read(1)
                while marker==b"\xff":marker=f.read(1)
                if not marker or marker in (b"\xd9",b"\xda"):break
                if marker[0] in (0x01,*range(0xd0,0xd9)):continue
                length=struct.unpack(">H",f.read(2))[0]
                if length<2:raise ValueError("invalid JPEG segment")
                if marker[0] in {0xc0,0xc1,0xc2,0xc3,0xc5,0xc6,0xc7,0xc9,0xca,0xcb,0xcd,0xce,0xcf}:
                    data=f.read(5);h,w=struct.unpack(">HH",data[1:]);return float(w),float(h)
                f.seek(length-2,1)
        raise ValueError("no readable JPEG frame")
    if path.suffix.lower()==".pdf":
        import pymupdf
        with pymupdf.open(path) as book:
            n=ref.get("page")
            if type(n)!=int or not 1<=n<=len(book):raise ValueError("PDF plan needs a valid one-based page")
            rect=book[n-1].rect;return float(rect.width),float(rect.height)
    raise ValueError("calibration requires original raster pixels or PDF page points")


def _an_source_point(p,extent):
    x,y=_an_vec(p,2)
    if not (0<=x<=extent[0] and 0<=y<=extent[1]):raise ValueError("measurement outside source page")
    return x,y


def _an_calibrated(root,manifest,r,unit):
    ref=r["source"];path,citation=_an_verify_ref(root,manifest,ref);extent=_an_page_image(path,ref)
    marks=r["controls"]
    if not isinstance(marks,list) or not 3<=len(marks)<=12:raise ValueError("supply three noncollinear control marks; extra marks cross-check calibration")
    marks=[(_an_source_point(v["point"],extent),_an_vec(v["xy"],2),_an_text(v["mark"],"control mark",180)) for v in marks]
    if len({s for _,_,s in marks})!=len(marks):raise ValueError("label each distinct control mark")
    (a,A,_),(b,B,_),(c,C,_)=marks[:3]
    dx,dy=b[0]-a[0],b[1]-a[1];ex,ey=c[0]-a[0],c[1]-a[1]
    det=dx*ey-dy*ex
    if abs(det)<1e-5*max(1.,math.hypot(dx,dy)*math.hypot(ex,ey)):raise ValueError("source control points nearly collinear")
    u=[(B[i]-A[i])*unit for i in range(2)];v=[(C[i]-A[i])*unit for i in range(2)]
    if abs(u[0]*v[1]-u[1]*v[0])<=1e-9*max(1.,math.hypot(*u)*math.hypot(*v)):raise ValueError("known plan control coordinates are collinear")
    slope_x=[(u[i]*ey-v[i]*dy)/det for i in range(2)]
    slope_y=[(v[i]*dx-u[i]*ex)/det for i in range(2)]
    def world(point):
        return [A[i]*unit+slope_x[i]*(point[0]-a[0])+slope_y[i]*(point[1]-a[1]) for i in range(2)]
    resolution=_an_num(r.get("mark_precision",1.))
    if not 0<resolution<=2:raise ValueError("mark_precision must be within two native pixels/page points; use a clearer source for an ambiguous mark")
    tolerance=max(1e-5,resolution*max(math.hypot(*(x+y for x,y in zip(slope_x,slope_y))),math.hypot(*(x-y for x,y in zip(slope_x,slope_y)))))
    for pos,known,label in marks[3:]:
        if math.dist(world(pos),[q*unit for q in known])>tolerance:raise ValueError("independent control mark disagrees: "+label)
    point=_an_source_point(r["point"],extent);xy=world(point);axis_tolerances=[tolerance,tolerance]
    citation.update({"raw_calibrated_world_mm":list(xy),"mark_uncertainty_mm":tolerance})
    for axis,index in r.get("align_to_control",{}).items():
        if axis not in ("x","y") or type(index)!=int or not 0<=index<len(marks):raise ValueError("invalid control alignment")
        dim="xy".index(axis);fixed=marks[index][1][dim]*unit
        if abs(xy[dim]-fixed)>tolerance:raise ValueError("claimed aligned grid/wall does not agree with measured mark")
        xy[dim]=fixed;axis_tolerances[dim]=1e-4
    for axis,callout in r.get("printed_xy",{}).items():
        if axis not in ("x","y"):raise ValueError("invalid dimension axis")
        dim="xy".index(axis);v=_an_num(callout["value"])*unit
        box=_an_vec(callout["box"],4)
        l,t,rr,bb=box
        if not (0<=l<rr<=extent[0] and 0<=t<bb<=extent[1]):raise ValueError("dimension callout box outside source view")
        _an_text(callout["label"],"dimension callout label")
        if abs(xy[dim]-v)>tolerance:raise ValueError("transcribed printed dimension disagrees with independently calibrated inlet mark")
        xy[dim]=v;axis_tolerances[dim]=1e-4
    if r.get("printed_xy"):citation["visually_transcribed_callouts"]=r["printed_xy"]
    citation.update({"source_size":list(extent),"point":list(point),"mark":_an_text(r["mark"],"inlet symbol",250),
                     "controls":r["controls"],"check_marks":len(marks)-3,"resolution":resolution})
    return xy,axis_tolerances,[citation]


def _an_quoted(root,manifest,component):
    value=_an_num(component["value"]);unit=component["unit"];factor=FACTORS[unit]
    ref=component["source"];path,cite=_an_verify_ref(root,manifest,ref)
    quote=_an_text(ref["quote"],"exact coordinate/dimension quote",650)
    if path.suffix.lower()==".pdf":
        import pymupdf
        page=ref.get("page")
        with pymupdf.open(path) as book:
            if type(page)!=int or not 1<=page<=len(book):raise ValueError("source needs one-based PDF page")
            text=book[page-1].get_text(sort=True)
    elif path.suffix.lower() in (".txt",".md",".csv",".tsv"):
        line=ref.get("line")
        if type(line)!=int or line<1:raise ValueError("text source needs one-based line")
        with path.open(encoding="utf-8-sig") as f:
            text=next((v for i,v in enumerate(f,1) if i==line),"")
    else:raise ValueError("quoted dimensions need searchable source text; use calibrated_plan for image-only sheets")
    if _an_norm(quote) not in _an_norm(text):raise ValueError("measurement quote not found in cited source location")
    pattern=r"(?<![\w.])([+-]?(?:\d[\d,]*(?:\.\d+)?|\.\d+))\s*"+re.escape(unit)+r"(?!\w)"
    if not any(abs(float(m[1].replace(",",""))-value)<=1e-9 for m in re.finditer(pattern,_an_norm(quote))):
        raise ValueError("quoted measurement and unit do not match")
    sign=component.get("sign",1)
    if sign not in (-1,1):raise ValueError("signed dimension chain expects sign +/-1")
    cite.update({"quote":quote,"raw_value":value,"unit":unit,"sign":sign})
    return value*factor*sign,cite


def _an_chain(root,manifest,parts):
    if not isinstance(parts,list) or not 1<=len(parts)<=12:raise ValueError("coordinate needs a nonempty signed dimension chain")
    quantities=[_an_quoted(root,manifest,p) for p in parts]
    return sum(q[0] for q in quantities),[q[1] for q in quantities]


def resolve_drawn_inlets(root,manifest,submission):
    root=Path(root).resolve()
    if manifest.get("version")!=1 or not manifest.get("files"):raise ValueError("original drawings were not fingerprinted before solving")
    unit=FACTORS[submission["unit"]];rows=submission["anchors"]
    if not isinstance(rows,list) or not 1<=len(rows)<=48:raise ValueError("supply 1-48 drawing anchors")
    services={};ids=set()
    for row in rows:
        ident=_an_text(row["id"],"anchor ID",100);datum=_an_text(row["datum"],"description of world-coordinate datum",350)
        if ident in ids:raise ValueError("duplicate anchor ID")
        ids.add(ident);method=row["method"]
        if method=="calibrated_plan":xy,axis_tolerances,refs=_an_calibrated(root,manifest,row,unit)
        elif method=="dimension_chain":
            x,xc=_an_chain(root,manifest,row["x"]);y,yc=_an_chain(root,manifest,row["y"])
            xy,axis_tolerances,refs=[x,y],[1e-4,1e-4],xc+yc
        else:raise ValueError("unknown anchor method")
        if "z" in row:
            z,zc=_an_chain(root,manifest,row["z"]);xy.append(z);axis_tolerances.append(1e-4);refs.extend(zc)
        for supplemental in row.get("supporting_sources",[]):
            _,extra=_an_verify_ref(root,manifest,supplemental);refs.append(extra)
        names=row["services"]
        if not isinstance(names,list) or not names:raise ValueError("identify the services sharing the marked inlet")
        for name in names:
            name=_an_text(name,"physical service name",160)
            if name in services:raise ValueError("service assigned to two different inlet declarations")
            services[name]={"id":ident,"point_mm":xy,"tolerance_mm":math.hypot(*axis_tolerances),"axis_tolerance_mm":axis_tolerances,"datum":datum,"method":method,
                            "evidence":refs,"z_fixed":len(xy)==3}
    frozen={"version":1,"services":services}
    frozen["fingerprint"]=hashlib.sha256(json.dumps(frozen,sort_keys=True,separators=(",",":"),ensure_ascii=True,allow_nan=False).encode()).hexdigest()
    return frozen


def _an_valid_contract(anchors):
    payload={k:anchors[k] for k in ("version","services")}
    if payload["version"]!=1 or not payload["services"]:raise ValueError("missing declared drawing inlets")
    digest=hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(",",":"),ensure_ascii=True,allow_nan=False).encode()).hexdigest()
    if anchors.get("fingerprint")!=digest:raise ValueError("drawing inlet contract fingerprint disagrees")
    return anchors["services"]


def bind_inlet_anchors(scene,anchors):
    services=_an_valid_contract(anchors);result=copy.deepcopy(scene)
    unit=FACTORS[scene["unit"]]
    names=[s["name"] for s in result["services"]]
    if set(names)!=set(services) or len(names)!=len(set(names)):
        raise ValueError("routing scene service names must match the immutable drawing declaration exactly")
    for s in result["services"]:
        locked=services[s["name"]]["point_mm"]
        entry=[n/unit for n in locked]
        if len(locked)==2 and len(s.get("entry",[]))==3:entry.append(_an_num(s["entry"][2]))
        s["entry"]=entry
    return result

def audit_ifc_inlets(model,anchors,check_walls=True,wall_tolerance_mm=None):
    """Check anchored *physical* boundary ports and the interior of as-authored wall solids."""
    import numpy as np
    from ifcopenshell.util.placement import get_local_placement
    from ifcopenshell.util.system import get_ports,get_connected_port,get_port_element
    try:
        collect=globals().get("_ga_collect")
        if collect is None:
            from geometry_audit import _ga_collect as collect
        required=_an_valid_contract(anchors)
        tree,items,missing,eps,scale=collect(model,{},True)
        by_service=defaultdict(list);errors=[];unknown=[];notes=[];reports={}
        for i,(o,lo,hi,box,group,lines) in items.items():
            if group and (o.is_a("IfcFlowSegment") or o.is_a("IfcFlowFitting")):
                by_service[group].append(i)
        if missing:unknown.append(f"{missing} represented physical products had no readable Body mesh")
        wall_tol=eps if wall_tolerance_mm is None else _an_num(wall_tolerance_mm)
        if wall_tol<0:raise ValueError("negative wall tolerance")
        for name,anchor in required.items():
            point=_an_vec(anchor["point_mm"],len(anchor["point_mm"]))
            if len(point) not in (2,3):raise ValueError("invalid anchor dimension")
            tolerance=_an_num(anchor["tolerance_mm"])
            per_axis=_an_vec(anchor.get("axis_tolerance_mm",[tolerance]*len(point)),len(point))
            group=by_service.get(name,[]);report={"anchor_id":anchor["id"],"expected_mm":list(point),
                "z_fixed":len(point)==3,"tolerance_mm":tolerance,"physical_members":len(group)}
            reports[name]=report
            if not group:
                errors.append(f"{name}: declared feed has no matching flow segment or fitting system. Keep the verified drawing system name.");continue
            objects=[items[i][0] for i in group];adj={i:set() for i in group}
            def link(i,j):
                if i!=j and i in adj and j in adj:adj[i].add(j);adj[j].add(i)
            for hits in (tree.clash_collision_many(objects,objects,allow_touching=True),
                    tree.clash_clearance_many(objects,objects,clearance=max(eps*2,1e-4)/1000.,check_all=True)):
                for hit in hits:link(hit.a.id(),hit.b.id())
            for pos,i in enumerate(group):
                o,lo,hi,box,_,axes=items[i]
                if box:
                    for j in group[pos+1:]:
                        _,lo2,hi2,b2,_,_=items[j]
                        if b2 and np.linalg.norm(np.maximum(0.,np.maximum(lo2-hi,lo-hi2)))<=max(2*eps,.0001):link(i,j)
            valid_ports=[];open_ports=0;unsupported=0
            for i in group:
                o,lo,hi,_,_,axes=items[i]
                for port in get_ports(o):
                    # Internal fitting ports are not a supply feed, even when they pass close in plan.
                    peer=get_connected_port(port)
                    if peer:
                        owner=get_port_element(peer)
                        if not owner or owner.id() not in items or owner.is_a("IfcFlowSegment") or owner.is_a("IfcFlowFitting"):
                            continue
                        if not any(owner.is_a(k) for k in ("IfcEnergyConversionDevice","IfcFlowController","IfcFlowTerminal","IfcDistributionControlElement")):
                            continue
                    else:open_ports+=1
                    pl=port.ObjectPlacement
                    if not pl or not pl.is_a("IfcLocalPlacement") or not axes:
                        unsupported+=1;continue
                    xyz=get_local_placement(pl)[:3,3]*scale
                    if peer:
                        pp=peer.ObjectPlacement
                        if not pp or not pp.is_a("IfcLocalPlacement"):unsupported+=1;continue
                        neighbour=get_local_placement(pp)[:3,3]*scale
                        other=items[owner.id()]
                        if (np.linalg.norm(xyz-neighbour)>max(eps*2,.0001) or
                            ((neighbour<other[1]-eps)|(neighbour>other[2]+eps)).any()):continue
                    axis_tip=min(np.linalg.norm(xyz-axes[0][0]),np.linalg.norm(xyz-axes[-1][1]))
                    # Port coordinates must be at the real product datum/end, independent of drawing-reading uncertainty.
                    geom_tol=max(2*eps,.0001)
                    if axis_tip>geom_tol or ((xyz<lo-geom_tol)|(xyz>hi+geom_tol)).any():continue
                    deltas=[abs(float(v)-p) for p,v in zip(point,xyz)]
                    scaled=max(d/max(eps,t,1e-6) for d,t in zip(deltas,per_axis))
                    valid_ports.append((scaled,math.dist(point,xyz[:len(point)]),i,port.GlobalId,xyz.tolist()))
            report["unconnected_terminal_ports"]=open_ports
            report["physical_terminal_ports"]=len(valid_ports)
            if not valid_ports:
                (unknown if unsupported else errors).append(f"{name}: no physically placed external-feed distribution port at a measurable member end; an entry marker or a passing line cannot establish a feed")
            else:
                scaled,gap,i,uid,xyz=min(valid_ports,key=lambda r:(r[0],r[1]));seen={i};pending=[i]
                while pending:
                    for neighbour in adj[pending.pop()]:
                        if neighbour not in seen:seen.add(neighbour);pending.append(neighbour)
                report.update({"nearest_gap_mm":round(gap,6),"nearest_port":uid,"observed_world_mm":xyz,"connected_members":len(seen)})
                if any(abs(v-p)>t+eps for v,p,t in zip(xyz,point,per_axis)):
                    errors.append(f"{name}: verified drawing anchor {anchor['id']} on {anchor['datum']}: expected {list(point)} mm; nearest real port {uid} at {[round(x,3) for x in xyz]}, gap {gap:.2f} mm outside component bounds {per_axis} mm. Recover the feed from its cited drawing, then regenerate the connected route.")
                if len(seen)<len(group):
                    errors.append(f"{name}: nearest physical feed reaches {len(seen)} of {len(group)} service members by real contact; reconnect the actual network")
        collisions=[];contacts=[]
        if check_walls:
            walls=[x for x in items.values() if x[0].is_a("IfcWall")]
            equipment=[x for x in items.values() if any(x[0].is_a(k) for k in ("IfcEnergyConversionDevice","IfcFlowTerminal","IfcFlowController","IfcDistributionControlElement","IfcFurniture","IfcTransportElement"))]
            native={};surface_hits=set()
            surface_walls=[w for w in walls if min(w[2]-w[1])<=max(eps,1e-6)]
            if surface_walls and equipment:
                surface_hits={frozenset((h.a.id(),h.b.id())) for h in tree.clash_collision_many(
                    [r[0] for r in equipment],[w[0] for w in surface_walls],allow_touching=True)}
            if walls and equipment:
                for c in tree.clash_intersection_many([r[0] for r in equipment],[w[0] for w in walls],tolerance=wall_tol/1000.,check_all=True):
                    native[frozenset((c.a.id(),c.b.id()))]=(float(c.distance)*1000.,(np.asarray(c.p1)*1000.).tolist())
            for o,lo,hi,box,_,_ in equipment:
                for wall,wl,wh,wall_box,_,_ in walls:
                    depth=np.minimum(hi-wl,wh-lo)
                    key=frozenset((o.id(),wall.id()))
                    flat=np.where((wh-wl)<=max(eps,1e-6))[0]
                    if len(flat)==1 and key in surface_hits:
                        axis=int(flat[0]);plane=(wl[axis]+wh[axis])/2
                        witness=(np.maximum(lo,wl)+np.minimum(hi,wh))/2
                        through=min(plane-lo[axis],hi[axis]-plane)
                        report={"equipment":o.Name or o.GlobalId,"equipment_guid":o.GlobalId,"wall":wall.Name or wall.GlobalId,
                                "wall_guid":wall.GlobalId,"witness_world_mm":[round(float(v),3) for v in witness]}
                        if through>wall_tol+1e-6:
                            collisions.append({**report,"kind":"crosses represented wall surface; physical thickness unavailable",
                                               "depth_mm":round(float(through),3)})
                        else:
                            contacts.append({**report,"kind":"surface contact; physical wall thickness unavailable","penetration_mm":None})
                        continue
                    if np.min(depth)<=wall_tol+1e-6:
                        overlap=np.minimum(hi,wh)-np.maximum(lo,wl)
                        if box and wall_box and abs(float(overlap.min()))<=max(eps,1e-6) and sum(overlap>max(eps,1e-6))==2:
                            center=(np.maximum(lo,wl)+np.minimum(hi,wh))/2
                            contacts.append({"equipment":o.Name or o.GlobalId,"wall":wall.Name or wall.GlobalId,"kind":"face contact",
                                             "penetration_mm":0.,"witness_world_mm":[round(float(x),3) for x in center]})
                        continue
                    if box and wall_box:
                        penetration=float(np.min(depth));witness=(np.maximum(lo,wl)+np.minimum(hi,wh))/2
                    else:
                        if frozenset((o.id(),wall.id())) not in native:continue
                        penetration,witness=native[frozenset((o.id(),wall.id()))]
                        if penetration<=wall_tol+1e-6:continue
                    collisions.append({"equipment":o.Name or o.GlobalId,"equipment_guid":o.GlobalId,"wall":wall.Name or wall.GlobalId,
                        "wall_guid":wall.GlobalId,"depth_mm":round(penetration,3),"witness_world_mm":[round(float(v),3) for v in witness]})
            if collisions:
                errors.append(f"{len(collisions)} equipment/wall solid intersections exceed {wall_tol:g} mm. Check the drawing's interior finished face, equipment back/front datum and any documented recess or opening. Correct the placement or model the documented opening and recheck the solids; retain all required equipment and structure.")
                for c in sorted(collisions,key=lambda v:-v["depth_mm"])[:5]:
                    errors.append(f"{c['equipment']} / {c['wall']}: {c['depth_mm']} mm, witness {c['witness_world_mm']} mm")
            if contacts:
                notes.append(f"{len(contacts)} pairs have boundary contact without a demonstrated positive volumetric penetration. Check the cited drawing inside-face datum, actual mounting condition and any explicit stand-off; a touching face alone does not prove a hard clash.")
            if surface_walls:
                notes.append(f"{len(surface_walls)} walls have surface-only world bounds. Verify the issued inside-face datum and any required wall thickness separately.")
            notes.append(f"Wall/equipment audit examined {len(walls)} represented walls and {len(equipment)} equipment bodies, with {len(collisions)} verified pairs")
        state="failed" if errors else "unverified" if unknown else "passed"
        return {"status":state,"summary":f"drawing anchor fingerprint {anchors['fingerprint'][:12]}; {len(required)} services",
                "diagnostics":(errors[:15]+unknown[:4]+notes),"services":reports,"wall_collisions":collisions[:30],"wall_contacts":contacts[:30]}
    except (ValueError,KeyError,TypeError,RuntimeError,AttributeError,ImportError,OSError) as exc:
        return {"status":"unverified","summary":"Source/physical inlet audit unavailable","diagnostics":[str(exc)[:350]],"services":{}}


INLET_SCHEMA={
    "scope":"Declare required drawing feed(s) from original inputs before producing a route. Share an ID across services only if the source confirms a common point. All fixed X/Y coordinates are in project world axes, not IFC offsets, room bounding boxes, generated markers or guessed centreline coordinates.",
    "top":{"unit":"mm/m/ft/in","anchors":"list of entries below"},
    "calibrated_plan":{"id":"stable drawing mark","services":["source system identifier"],"datum":"project origin, axes, physical inside face/grid reference and its source",
       "method":"calibrated_plan","source":{"file":"path in initial input inventory","location":"sheet and detail","page":"only for PDF, 1-based"},
       "controls":"At least three noncollinear original-drawing marks {point:[image u,v], xy:[known world X,Y in top-level unit], mark: exact grid/tile/dimension reference}. Additional controls independently test derived calibration.",
       "point":"[u,v] of the drawn inlet symbol in the original PNG/JPEG pixels or native PDF page points",
       "mark":"physical inlet symbol/leader being measured","align_to_control":"optional {x:control_index,y:control_index} when actually marked on that known datum; must already agree within resolution",
       "mark_precision":"native pixels/points; defaults to 1, maximum 2"},
    "supporting_sources":"Additional original documents establishing the common datum or dimension chain can be cited as [{file,location}]; their original hashes are verified.",
    "dimension_chain":{"id":"anchor ID","services":["system"],"datum":"documented origin and axes","method":"dimension_chain",
       "x":"signed dimension components","y":"signed dimension components","component":{"value":"number appearing with unit","unit":"mm/m/ft/in","sign":"+1 or -1",
       "source":{"file":"original text/PDF source","location":"section or drawing-note label","line":"1-based for text/CSV","page":"1-based for PDF","quote":"exact located phrase containing value and unit"}}},
    "printed_dimensions":"Prefer governing dimensions over scaling. For a raster/PDF plan, printed_xy can include e.g. one x or y object {value: numeric ordinate in declared unit, box:[left,top,right,bottom] of printed dimension, label: description}. The transcription is retained with the original source and must agree with a separate calibrated mark. Use align_to_control when the marked point is on a documented grid or inside wall face.",
    "elevation":"Omit z if the source specifies plan coordinates only; the route may choose a permitted tier. Supply z as a signed textual dimension chain only when the drawing actually fixes its elevation."
}


def inlet_dispatch(root,req):
    root=Path(root).resolve();op=req.get("action","schema")
    if op=="schema":return INLET_SCHEMA
    if op=="snapshot":return {"status":"snapshot","manifest":snapshot_drawn_inputs(root)}
    if op=="resolve":
        path=_an_path(root,req["anchor_file"])
        if not path.is_file() or path.stat().st_size>256<<10:raise ValueError("invalid anchor JSON path")
        frozen=resolve_drawn_inlets(root,req["manifest"],json.loads(path.read_text()))
        return {"status":"resolved","anchors":frozen}
    if op=="audit":
        import ifcopenshell
        return audit_ifc_inlets(ifcopenshell.open(str(_an_path(root,req["model"]))),req["anchors"],
                                check_walls=req.get("check_walls",True),wall_tolerance_mm=req.get("wall_tolerance_mm"))
    raise ValueError("unknown inlet operation")


if __name__=="__main__":
    try:result=inlet_dispatch(Path.cwd(),json.load(sys.stdin))
    except Exception as exc:result={"status":"unverified","detail":str(exc)[:400]}
    print(json.dumps(result,ensure_ascii=True,allow_nan=False))
