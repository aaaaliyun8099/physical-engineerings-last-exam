"""Compile a source-declared DXF policy to finite physical corridor-path MILPs.

Geometry is planar in spec["units"]. This module does not infer permission,
equipment clearance, survey accuracy or costs from drawing colors or layer names.
"""
from collections import Counter, defaultdict, deque
from itertools import product
from pathlib import Path
import argparse
import hashlib
import json
import math

import ezdxf
from ezdxf.path import make_path
from shapely import affinity
from shapely.geometry import Point, LineString, Polygon
from shapely.ops import unary_union

_METRES = {"mm": .001, "m": 1., "ft": .3048, "in": .0254}
_INS = {0: None, 1: "in", 2: "ft", 4: "mm", 6: "m"}
_EPS = 1e-8


def number(value, nonnegative=False):
    if type(value) not in (int,float) or not math.isfinite(value) or (nonnegative and value < 0):
        raise ValueError("expected a finite number" + (" >= 0" if nonnegative else ""))
    return float(value)


def point(value):
    if not isinstance(value,(list,tuple)) or len(value)!=2:raise ValueError("expected [x,y]")
    return tuple(round(number(x),8) for x in value)


def evidence(item, sources):
    key=item.get("source")
    if not isinstance(key,str) or key not in sources:raise ValueError(f"unknown or missing source {key!r}")
    return key


def heading(p,q):
    if abs(p[1]-q[1])<_EPS and abs(p[0]-q[0])>=_EPS:return "E" if p[0]<q[0] else "W"
    if abs(p[0]-q[0])<_EPS and abs(p[1]-q[1])>=_EPS:return "N" if p[1]<q[1] else "S"
    raise ValueError("expected a nonzero rectilinear edge")


def axis(h):
    return "EW" if h in ("E","W") else "NS"


def axes_allowed(opts,h):
    allowed=opts.get("axes",["EW","NS"])
    if not isinstance(allowed,list) or not set(allowed)<= {"EW","NS"}:raise ValueError("invalid permitted axes")
    return axis(h) in allowed


def planar_coords(entity, sagitta):
    """Use true DXF circular arcs and bulges, not a cubic approximation."""
    typ=entity.dxftype()
    def coords(e):
        if e.dxftype()=="LINE":return [e.dxf.start,e.dxf.end]
        if e.dxftype() in {"CIRCLE","ARC"}:return list(e.flattening(sagitta))
        return list(make_path(e).flattening(sagitta,segments=8))
    has_bulges=(typ=="LWPOLYLINE" and entity.has_arc or
                typ=="POLYLINE" and any(v.dxf.get("bulge",0) for v in entity.vertices))
    if has_bulges:
        raw=[]
        first=(next(iter(entity.vertices_in_wcs())) if typ=="LWPOLYLINE"
               else next(iter(entity.points_in_wcs())))
        last=first
        for seg in entity.virtual_entities():
            part=coords(seg)
            if last.distance(part[-1]) < last.distance(part[0]):part.reverse()
            if last.distance(part[0])>max(1e-7,sagitta*1e-3):raise ValueError("disconnected DXF bulge components")
            raw.extend(part if not raw else part[1:]);last=part[-1]
    else:raw=coords(entity)
    if max(p.z for p in raw)-min(p.z for p in raw)>max(1e-6,sagitta*1e-4):
        raise ValueError("non-planar selected feature cannot be projected onto the route plan")
    return [(v.x,v.y) for v in raw],bool(has_bulges or typ in {"ARC","CIRCLE"})


class Drawings:
    def __init__(self,spec,workspace):
        self.units=spec["units"];self.layers={};self.provenance=[]
        self.sources=spec["sources"]
        if self.units not in _METRES:raise ValueError("unsupported study units")
        self.tol=number(spec.get("curve_tolerance",.01),True)
        if self.tol<=0:raise ValueError("positive curve_tolerance required")
        for name,desc in spec["drawings"].items():
            ref=evidence(desc,self.sources)
            file=(workspace/desc["file"]).resolve()
            if not file.is_relative_to(workspace.resolve()) or file.suffix.lower()!=".dxf":
                raise ValueError("DXF file must be inside the workspace")
            doc=ezdxf.readfile(file)
            code=int(doc.header.get("$INSUNITS",0))
            declared=desc.get("units")
            native=_INS.get(code)
            if declared is not None and native is not None and declared!=native:
                raise ValueError(f"{file.name}: declared units conflict with DXF $INSUNITS")
            unit=declared or native
            if unit not in _METRES:raise ValueError(f"{file.name}: explicit DXF units required")
            scale=_METRES[unit]/_METRES[self.units]
            layers=defaultdict(list)
            for e in doc.modelspace():layers[e.dxf.layer].append(e)
            self.layers[name]=(layers,scale,number(desc.get("rotation_deg",0)),point(desc.get("offset",[0,0])))
            self.provenance.append({"drawing":name,"file":desc["file"],"source":ref,"native_units":unit,
                                    "sha256":hashlib.sha256(file.read_bytes()).hexdigest()})

    def select(self,sel,kind):
        """Return projected geometry and a conservative curve-approximation error."""
        evidence(sel,self.sources)
        if "coordinates" in sel:
            coords=sel["coordinates"]
            geom=Point(point(coords)) if kind=="point" else (
                Polygon([point(p) for p in coords]) if kind=="area" else LineString([point(p) for p in coords]))
            if geom.is_empty or not geom.is_valid:raise ValueError("invalid authored geometry")
            return geom,0.
        layers,scale,angle,offset=self.layers[sel["drawing"]]
        entities=layers.get(sel["layer"],[])
        allowed=set(sel["types"]) if "types" in sel else None
        handles={str(h).upper() for h in sel.get("handles",[])}
        found=[];matched=set();errors=[]
        for e in entities:
            typ=e.dxftype(); handle=e.dxf.handle.upper()
            if handles and handle not in handles or allowed is not None and typ not in allowed:continue
            if kind=="point":
                if typ=="CIRCLE":
                    center=e.ocs().to_wcs(e.dxf.center);g=Point(center.x,center.y)
                elif typ=="POINT":g=Point(e.dxf.location.x,e.dxf.location.y)
                elif typ=="INSERT":
                    pos=e.ocs().to_wcs(e.dxf.insert);g=Point(pos.x,pos.y)
                else:raise ValueError(f"{typ} is not a terminal point; select actual circle/point/block insertion")
                err=0.
            else:
                if typ not in {"LINE","LWPOLYLINE","POLYLINE","ARC","CIRCLE"}:
                    raise ValueError(f"unsupported selected {typ}; specify relevant entity types")
                if typ=="LINE" and kind=="area":raise ValueError("a single LINE is not an area")
                path=make_path(e)
                if kind=="area" and not path.is_closed:raise ValueError(f"open {typ} cannot define an area")
                coords,curved=planar_coords(e,self.tol/scale)
                if path.is_closed and math.dist(coords[0],coords[-1])<=max(1e-9,self.tol/scale*1e-5):
                    coords[-1]=coords[0]  # exact ring closure after floating-point arc evaluation
                g=Polygon(coords) if kind=="area" else LineString(coords);err=self.tol if curved else 0.
            if g.is_empty or not g.is_valid:raise ValueError(f"empty or invalid DXF feature {handle}")
            g=affinity.scale(g,xfact=scale,yfact=scale,origin=(0,0))
            g=affinity.rotate(g,angle,origin=(0,0))
            g=affinity.translate(g,*offset)
            found.append(g);matched.add(handle);errors.append(err)
        if not found or (handles and handles!=matched):
            raise ValueError(f"DXF selector unmatched: {sel['drawing']}:{sel['layer']}:{sorted(handles-matched)}")
        if kind=="point" and len(found)!=1:raise ValueError("each endpoint selector must resolve to exactly one physical point")
        g=unary_union(found)
        self.provenance.append({"drawing":sel["drawing"],"layer":sel["layer"],"handles":sorted(matched),
                                "kind":kind,"source":sel["source"]})
        return g,max(errors)


def vertices(g):
    if g.is_empty:return
    if hasattr(g,"geoms"):
        for part in g.geoms:yield from vertices(part)
    elif g.geom_type=="Polygon":
        yield from g.exterior.coords
        for ring in g.interiors:yield from ring.coords
    else:yield from g.coords


def event_coords(g,curved):
    # Tangencies of arbitrary curves are not generic routing stations. Keep
    # only bounding extrema there and use explicitly supplied tracks for more.
    if curved:
        x0,y0,x1,y1=g.bounds
        return [(x0,y0),(x1,y1)]
    return vertices(g)


def amounts(method, length, demand_ids, charges=None):
    charges=charges or {}
    out={"per_unit":number(method["per_unit"],True),
         "open_cost":number(method.get("shared_per_unit",0),True)*length+number(charges.get("shared_fixed",0),True)}
    if "capacity" in method:
        cap=method["capacity"]
        if type(cap)!=int or cap<1:raise ValueError("method capacity must be a positive integer")
        out["capacity"]=cap
    if "per_demand_fixed" in charges:out["fixed"]=number(charges["per_demand_fixed"],True)
    allowed=set(method.get("allow",demand_ids))
    if not allowed<=demand_ids:raise ValueError("unknown demand in allow")
    out["allow"]=sorted(allowed)
    for key,rates in method.get("by_demand",{}).items():
        if key not in demand_ids or set(rates)-{"per_unit","capacity_units"}:raise ValueError("invalid by_demand rates")
        out.setdefault("by_demand",{})[key]={k:number(v,True) for k,v in rates.items()}
    return out


def crossing_interior(line,zone):
    # Zero-width restrictions cannot be bypassed by introducing a graph node
    # directly on the prohibited line. Polygon-boundary contact alone is legal
    # only after source-specified construction half-width/offset is accounted for.
    if zone.geom_type in ("Polygon","MultiPolygon"):
        return line.relate_pattern(zone,"T********")
    return line.intersects(zone)


def compress(edges, protected):
    """Contract unbranched equal-rate single-method runs, keeping all breakpoints."""
    live={edge["id"]:edge for edge in edges}
    attached=defaultdict(set)
    for key,e in live.items():
        for p in e["ends"]:attached[p].add(key)
    queue=deque(p for p,k in attached.items() if len(k)==2 and p not in protected)
    while queue:
        p=queue.popleft()
        if p in protected or len(attached[p])!=2:continue
        k1,k2=sorted(attached[p]);left,right=live[k1],live[k2]
        if (left.get("source") or right.get("source") or left.get("one_way") or right.get("one_way")
                or left.get("capacity")!=right.get("capacity") or len(left["options"])!=1
                or set(left["options"])!=set(right["options"])):continue
        m=next(iter(left["options"]))
        x,y=left["options"][m],right["options"][m]
        if {k:v for k,v in x.items() if k!="open_cost"}!={k:v for k,v in y.items() if k!="open_cost"}:continue
        def away(edge):
            a,b=edge["ends"];path=[a,*edge.get("via",[]),b]
            return path if a==p else list(reversed(path))
        a,b=away(left),away(right)
        if axis(heading(p,a[-1]))!=axis(heading(p,b[-1])) or a[-1]==b[-1]:continue
        full=a[::-1]+b[1:]
        merged={**left,"ends":(full[0],full[-1]),"via":full[1:-1],
                "options":{m:{**x,"open_cost":x["open_cost"]+y["open_cost"]}}}
        for k,old in ((k1,left),(k2,right)):
            del live[k]
            for node in old["ends"]:attached[node].discard(k)
        live[k1]=merged
        for node in merged["ends"]:
            attached[node].add(k1)
            if len(attached[node])==2:queue.append(node)
    return list(live.values())


def build_graphs(spec, workspace):
    refs=spec["sources"]
    if not isinstance(refs,dict) or not refs or not all(isinstance(v,str) and v.strip() for v in refs.values()):
        raise ValueError("sources must map evidence IDs to references")
    drawing=Drawings(spec,Path(workspace))
    ds=spec["demands"];methods=spec["methods"];dids={d["id"] for d in ds}
    if not ds or not methods or len(ds)!=len(dids):raise ValueError("demands/methods must be nonempty with unique IDs")
    for method in methods.values():
        evidence(method,refs)
        # An opening/setup cost per arbitrary grid segment is not a facility
        # cost. On ordinary corridors use linear construction/opening rates.
        if set(method)-{"source","per_unit","shared_per_unit","capacity","half_width","required_height",
                       "axes","allow","cover","by_demand"}:
            raise ValueError("unknown method field; fixed construction charges belong to physical portals")
        number(method.get("half_width",0),True)
        if "cover" in method:number(method["cover"],True)
    # Union documented available parcels first, then inset once: adjacent
    # room boundaries are not exterior walls of the union.
    areas=[drawing.select(s,"area") for s in spec["domain"]]
    if not areas:raise ValueError("study domain must be nonempty")
    footprint=unary_union([g for g,_ in areas])
    shrink=max(err for _,err in areas)
    domains={m:footprint.buffer(-shrink-number(v.get("half_width",0),True),join_style="mitre")
             if shrink or v.get("half_width") else footprint for m,v in methods.items()}
    endpoints={}; approaches=[];term_cfg=spec["terminals"]
    for key,group in term_cfg.items():
        points=[]
        for desc in group:
            g,_=drawing.select(desc,"point");p=point(g.coords[0])
            directions=desc.get("outward",["E","W","N","S"])
            if not directions or not set(directions)<=set("EWNS"):raise ValueError("invalid terminal outward headings")
            if any(p==k[0] for k in points):raise ValueError("duplicate point in terminal alternatives")
            points.append((p,set(directions),desc["source"]))
            if "approach" in desc:
                entry=desc["approach"]; evidence(entry,refs)
                inner=point(entry["inner"]);h=heading(p,inner)
                if h not in directions:raise ValueError("terminal connector violates outward heading")
                opened=number(entry["opening_width"],True)
                if not opened:raise ValueError("opening width must be positive")
                allowed=set(entry.get("methods",methods))
                if not allowed or not allowed<=methods.keys():raise ValueError("invalid terminal connector methods")
                if any(opened+_EPS<2*number(methods[m].get("half_width",0),True) for m in allowed):
                    raise ValueError("declared terminal opening too narrow for requested method envelope")
                if not footprint.covers(LineString([p,inner])) or any(not domains[m].covers(Point(inner)) for m in allowed):
                    raise ValueError("terminal connector must stay in raw domain and end inside the inset domain")
                approaches.append((key,p,inner,allowed,entry))
        if not points:raise ValueError("terminal has no physical candidate")
        endpoints[key]=points

    events=set(p for group in endpoints.values() for p,*_ in group)
    events.update(inner for _,_,inner,_,_ in approaches)
    for g,err in areas:events.update(point(p) for p in event_coords(g,err))
    separation=[]
    for rule in spec.get("minimum_separation",[]):
        if len(rule["demands"])!=2 or len(set(rule["demands"]))!=2 or not set(rule["demands"])<=dids:
            raise ValueError("invalid minimum-separation pair")
        evidence(rule,refs);number(rule["distance"],True)
        if "exempt_edge_pairs" in rule:raise ValueError("use evidence-backed exemption areas instead of opaque edge IDs")
        areas_ex=[]
        for desc in rule.get("exempt_areas",[]):
            g,err=drawing.select(desc,"area")
            if err:g=g.buffer(-err)
            areas_ex.append(g);events.update(point(p) for p in event_coords(g,err))
        separation.append((rule,areas_ex))
    masks={}; radii={}; rules=[]
    for rule in spec.get("restrictions",[]):
        key=rule["id"]
        if key in masks:raise ValueError("duplicate restriction id")
        g,err=drawing.select(rule["geometry"],rule.get("kind","area"))
        evidence(rule,refs)
        kind=rule["role"]
        if kind not in {"keepout","crossing","zone"}:raise ValueError("invalid restriction role")
        if kind=="zone" and g.geom_type not in ("Polygon","MultiPolygon"):raise ValueError("zones must be areas")
        affected=set(rule.get("methods",methods))
        if not affected<=methods.keys():raise ValueError("unknown restricted method")
        rm={}
        for m in affected:
            clearance=number(rule.get("setback",0),True)+number(methods[m].get("half_width",0),True)+err
            normal=g.buffer(clearance,join_style="mitre") if clearance else g
            rm[m]=normal; radii[key,m]=clearance
            events.update(point(p) for p in event_coords(normal,err or g.geom_type in ("LineString","Point")))
        masks[key]=rm;rules.append((rule,g,affected))
    portals=[]; portal_ends=set(); physical_portals=set()
    for item in spec.get("portals",[]):
        evidence(item,refs)
        a,b=point(item["a"]),point(item["b"]);h=heading(a,b)
        pair=tuple(sorted([a,b]))
        if pair in physical_portals:raise ValueError("duplicate physical crossing; combine methods and capacity on one portal")
        physical_portals.add(pair)
        allowed=set(item["methods"]); exemptions=set(item["crosses"])
        if not allowed or not allowed<=methods.keys() or not exemptions or not exemptions<=masks.keys():
            raise ValueError("invalid portal method or restriction reference")
        if not axes_allowed(item,h):raise ValueError("portal violates its declared axis")
        line=LineString([a,b])
        for ident in exemptions:
            rule,g,affected=next(v for v in rules if v[0]["id"]==ident)
            if rule["role"]!="crossing":raise ValueError("only an explicitly permitted crossing can be opened")
            permitted=set(rule.get("permit_methods",[]))
            if not allowed<=permitted or not allowed<=affected:raise ValueError("portal method is not authorized for its barrier")
            if not axes_allowed(rule,h):raise ValueError("crossing heading not authorized")
            if "normal_to" in rule:
                alignment,_=drawing.select(rule["normal_to"],"line")
                pieces=alignment.geoms if hasattr(alignment,"geoms") else [alignment]
                vectors=[]
                for piece in pieces:
                    pts=list(piece.coords)
                    for p0,p1 in zip(pts,pts[1:]):
                        seg=LineString([p0,p1])
                        if seg.length>_EPS and line.intersects(seg):
                            vectors.append(((p1[0]-p0[0])/seg.length,(p1[1]-p0[1])/seg.length))
                angle=number(rule.get("angle_tolerance_deg",0),True)
                if angle>=90:raise ValueError("crossing angle tolerance must be below 90 degrees")
                coord=0 if axis(h)=="EW" else 1
                if not vectors or any(abs(v[coord])>math.sin(math.radians(angle))+1e-8 for v in vectors):
                    raise ValueError("crossing not perpendicular to its declared alignment")
            # Positive-length traversal, or crossing at interior of each line.
            if g.geom_type in ("Polygon","MultiPolygon"):
                hit=line.intersection(g)
                if not line.relate_pattern(g,"1********") or hit.geom_type!="LineString" or hit.length<=_EPS:
                    raise ValueError("portal does not traverse the barrier interior in one continuous span")
            elif not line.crosses(g):raise ValueError("portal must cross a zero-width barrier in its interior")
            for m in allowed:
                mask=masks[ident][m]
                if any(mask.contains(Point(p)) or g.distance(Point(p)) + _EPS < radii[ident,m] for p in (a,b)):
                    raise ValueError("portal endpoints must extend across the entire restricted envelope")
            for field in ("min_cover","max_cover"):
                if field not in rule:continue
                cover=item.get("cover")
                if cover is None or (number(cover,True)<number(rule[field],True) if field=="min_cover" else number(cover,True)>number(rule[field],True)):
                    raise ValueError("actual portal cover outside declared permit")
        portals.append((item,a,b,exemptions))
        portal_ends.update((a,b));events.update((a,b))

    def eligible(a,b,m,exemptions,cover,terminal=False):
        line=LineString([a,b]); h=heading(a,b)
        if not (footprint if terminal else domains[m]).covers(line) or not axes_allowed(methods[m],h):return False
        if not terminal and footprint.boundary.distance(line)+_EPS < shrink+methods[m].get("half_width",0):return False
        for rule,g,affected in rules:
            if m not in affected or rule["id"] in exemptions:continue
            zone=masks[rule["id"]][m]
            # Travelling along a closed road edge is not a free crossing. A
            # sourced setback equality can be allowed explicitly for keepouts.
            boundary_allowed=rule["role"]=="keepout" and rule.get("allow_boundary_travel") is True
            if (g.distance(line)+_EPS>=radii[rule["id"],m]
                    and not crossing_interior(line,zone)
                    and (boundary_allowed or line.intersection(zone).length<=_EPS)):
                continue
            if rule["role"]!="zone":return False
            if not axes_allowed(rule,h) or m not in rule.get("allow_methods",methods):return False
            if any(field in rule and (cover is None or (cover<rule[field] if field=="min_cover" else cover>rule[field]))
                   for field in ("min_cover","max_cover")):return False
            if "available_height" in rule and (methods[m].get("required_height") is None
                    or number(methods[m]["required_height"],True)>number(rule["available_height"],True)):return False
        return True

    for m,g in domains.items():
        if g.is_empty:continue
        events.update(point(p) for p in event_coords(g,shrink or any(e for _,e in areas)))
    xs={p[0] for p in events};ys={p[1] for p in events}
    xs.update(number(x) for x in spec.get("x_tracks",[]));ys.update(number(y) for y in spec.get("y_tracks",[]))
    if len(xs)*len(ys)>spec.get("max_grid_intersections",12000):
        raise ValueError(f"candidate grid {len(xs)}x{len(ys)} exceeds limit: select fewer sourced corridors or split the study")
    xs,ys=sorted(xs),sorted(ys); edges=[]; counts=Counter()
    def add(a,b,permitted,exemptions=frozenset(),portal=None,connection=None):
        length=LineString([a,b]).length
        opts={}
        for method in sorted(permitted):
            rates=methods[method]
            cover=portal.get("cover",rates.get("cover")) if portal else rates.get("cover")
            if not eligible(a,b,method,exemptions,cover,connection is not None):continue
            price=amounts(rates,length,dids,portal if portal else None)
            if price["allow"]:opts[method]=price
        if not opts:return
        meta={"id":("portal:"+portal["id"] if portal else f"edge:{len(edges)+1}"),
              "ends":(a,b),"options":opts}
        if portal:
            meta["crosses"]=sorted(exemptions);meta["source"]=portal["source"]
            if portal.get("one_way"):meta["one_way"]=True
            if portal.get("cover") is not None:meta["cover"]=portal["cover"]
            if portal.get("capacity") is not None:meta["capacity"]=portal["capacity"]
        elif spec.get("edge_capacity") is not None:meta["capacity"]=spec["edge_capacity"]
        if connection:
            key,source=connection
            meta.update(terminal_connector=key,source=source)
        edges.append(meta);counts.update(opts.keys())
    for x in xs:
        for y,z in zip(ys,ys[1:]):add((x,y),(x,z),methods)
    for y in ys:
        for x,z in zip(xs,xs[1:]):add((x,y),(z,y),methods)
    for item,a,b,exemptions in portals:
        before=len(edges);add(a,b,item["methods"],exemptions,item)
        if before==len(edges):raise ValueError(f"portal {item['id']} also violates a different constraint")
    for key,a,b,allowed,entry in approaches:
        special={m for m in allowed if not eligible(a,b,m,set(),methods[m].get("cover"))}
        if not special:continue
        before=len(edges);add(a,b,special,connection=(key,entry["source"]))
        if before==len(edges):raise ValueError("terminal connector violates another engineering restriction")
    anchors={p for group in endpoints.values() for p,*_ in group}
    edge_count_before=len(edges)
    if not separation:edges=compress(edges,anchors|portal_ends)
    names={p:f"n{i+1}" for i,p in enumerate(sorted({p for e in edges for p in e["ends"]}|anchors))}
    if len(set(e["id"] for e in edges))!=len(edges):raise ValueError("duplicate physical edge or portal ID")
    nodes={name:list(p) for p,name in names.items()}
    keys=sorted({d[side] for d in ds for side in ("start","end")})
    choices=[endpoints[k] for k in keys]
    n=math.prod(map(len,choices))
    if n>spec.get("max_variants",32):raise ValueError(f"{n} endpoint combinations exceed max_variants; split or narrow candidates")
    variants=[]
    for c in product(*choices):
        selected=dict(zip(keys,c)); demands=[]
        for d in ds:
            a,b=selected[d["start"]][0],selected[d["end"]][0]
            if a==b:raise ValueError("physical start equals end")
            demands.append({**d,"start":names[a],"end":names[b]})
        ee=[];adj={d["id"]:defaultdict(set) for d in ds}
        for e in edges:
            a,b=e["ends"];opts={}
            for m,rates in e["options"].items():
                allow=[]
                for d in ds:
                    if d["id"] not in rates["allow"] or m not in d.get("options",methods):continue
                    connector=e.get("terminal_connector")
                    if connector and (connector not in (d["start"],d["end"]) or selected[connector][0]!=a):continue
                    if any(p in (a,b) and heading(p,b if p==a else a) not in directions
                           for p,directions,_ in (selected[d["start"]],selected[d["end"]])):continue
                    allow.append(d["id"]);adj[d["id"]][a].add(b)
                    if not e.get("one_way"):adj[d["id"]][b].add(a)
                if allow:opts[m]={**rates,"allow":allow}
            if opts:ee.append({**{k:v for k,v in e.items() if k not in {"ends","options"}},
                               "a":names[a],"b":names[b],"options":opts})
        unreachable=[]
        for d in ds:
            a,b=selected[d["start"]][0],selected[d["end"]][0];seen={a};q=deque([a])
            while q:
                v=q.popleft()
                for w in adj[d["id"]][v]-seen:q.append(w);seen.add(w)
            if b not in seen:unreachable.append(d["id"])
        estimate=sum(1+len(opt["allow"])*(1 if edge.get("one_way") else 2)
                     for edge in ee for opt in edge["options"].values())
        if estimate>150000:raise ValueError("candidate exceeds consumer MILP variable limit; reduce permitted corridors")
        graph={"nodes":nodes,"edges":ee,"demands":demands}
        if separation:
            graph["minimum_separation"]=[]
            for rule,areas_ex in separation:
                exempt=set()
                first,second=rule["demands"]
                for zone in areas_ex:
                    candidates=[e for e in ee if zone.covers(LineString([nodes[e["a"]],*e.get("via",[]),nodes[e["b"]]]))]
                    l=[e["id"] for e in candidates if any(first in o["allow"] for o in e["options"].values())]
                    r=[e["id"] for e in candidates if any(second in o["allow"] for o in e["options"].values())]
                    if len(l)*len(r)>25000:raise ValueError("separation exemption region too broad; use smaller terminal zones")
                    exempt.update(product(l,r))
                graph["minimum_separation"].append({"demands":rule["demands"],"distance":rule["distance"],
                                                     "exempt_edge_pairs":sorted(exempt)})
        for key in ("separate","seconds"):
            if key in spec:graph[key]=spec[key]
        if len(nodes)>3000 or len(ee)>6000:raise ValueError("graph exceeds consumer MILP limits; narrow tracks")
        variants.append({"endpoint_choices":{k:list(v[0]) for k,v in selected.items()},
                         "individually_unreachable":unreachable,"graph":graph})
    return {"units":drawing.units,"sources":refs,"provenance":drawing.provenance,"variants":variants,
            "diagnostics":{"x_tracks":len(xs),"y_tracks":len(ys),"method_edge_counts":dict(counts),
            "physical_edges_before_compression":edge_count_before,"physical_edges_after_compression":len(edges),
            "scope":"Finite rectilinear candidate graph only. Connectivity precedes joint MILP capacity/separation. "
                    "Verify cable bending, pull limits, civil sections and missing survey data separately."}}


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("spec",type=Path);ap.add_argument("out",type=Path,help="new output directory")
    args=ap.parse_args(); src=args.spec.resolve()
    result=build_graphs(json.loads(src.read_text()),src.parent)
    args.out.mkdir(parents=True,exist_ok=False)
    for i,v in enumerate(result["variants"],1):
        name=f"graph-{i:03d}.json"
        (args.out/name).write_text(json.dumps(v.pop("graph"),separators=(",",":"))+"\n")
        v["graph_path"]=name
    (args.out/"manifest.json").write_text(json.dumps(result,indent=2)+"\n")


if __name__=="__main__":main()
