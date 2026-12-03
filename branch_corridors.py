"""Source-declared finite-takeoff branch candidates for parallel equipment rows."""
import copy
import itertools
import math


def _br_close(a,b):
    return all(abs(x-y)<1e-5 for x,y in zip(a,b))


def _br_opt(source, name):
    val=float(source[name])
    if not math.isfinite(val) or val<=0:raise ValueError(f"positive {name} required")
    return val


def _br_center_headers(rows,group_set,svc,cfg,slots,axes,bounds,sign,z,add):
    """A central source header supplies separate north/south spines at finite tee stations."""
    from rectilinear_planner import _rp_dist
    from row_occupancy import occupied_needed_end
    eu,ev,sf=axes;ulo,uhi,vmin,vmax=bounds
    r=svc["bend_radius"]*sf; take=cfg["run_takeoff"]*sf; branch=cfg["branch_takeoff"]*sf
    margin=cfg["min_straight"]*sf; reach=svc["row_reach"]*sf; f=svc["row_fraction"]
    axis=cfg["_axis"];xyz=lambda u,v: [sign*u,v,z] if axis=="x" else [v,sign*u,z]
    def end_for(group,start):
        end=start
        for name,a,b,v in group:
            nominal=max(a,start)+(b-a)*f
            if nominal>b+1e-6:return None
            end=max(end,nominal)
            if slots:
                actual=occupied_needed_end(slots[name],start,f)
                if actual is None:return None
                end=max(end,actual)
        return end
    intervals=[(max(r0[3]-reach for r0 in g),min(r0[3]+reach for r0 in g)) for g in group_set]
    # Deduplicate other row-group ordinates that come from real row reach constraints.
    for anchor_i,(vlo,vhi) in enumerate(intervals):
        if not vlo-1e-6<=ev<=vhi+1e-6:continue
        by_side={-1:[],1:[]}
        allowed=True
        for i,(low,high) in enumerate(intervals):
            if i==anchor_i:continue
            side=-1 if (low+high)/2<ev else 1
            if (side==-1 and high>=ev) or (side==1 and low<=ev):allowed=False;break
            by_side[side].append(i)
        if not allowed:continue
        root_end=end_for(group_set[anchor_i],eu)
        if root_end is None:continue
        fits=2*take+margin
        bases=[min(row[1] for row in rows),eu+take+margin,
               min(row[1] for row in rows)-r,min(row[1] for row in rows)+r]
        bases.extend(v*sf*sign for v in cfg.get("spine_stations",[]))
        for first in dict.fromkeys(bases):
            for order in ((-1,1),(1,-1)):
                station={order[0]:first,order[1]:first+fits}
                if any(station[d]<=eu+take or station[d]+take>=root_end for d in (-1,1) if by_side[d]):continue
                # Try source-derived row-band midpoints and near edges. Closer lanes can
                # shorten the spine, but the post-trim and clearance checks still govern.
                for frac in (.5,.25,.75,0.,1.):
                    heads=[]
                    for side,ids in by_side.items():
                        for i in ids:
                            low,high=intervals[i];v=low+frac*(high-low)
                            end=end_for(group_set[i],station[side]+max(r,branch))
                            if end is None:break
                            heads.append((side,v,end))
                    if len(heads)!=len(group_set)-1:continue
                    def edges():
                        ans=[(eu,ev,root_end,ev)]
                        for side in (-1,1):
                            vs=[v for d,v,_ in heads if d==side]
                            if vs:ans.append((station[side],ev,station[side],min(vs) if side==-1 else max(vs)))
                        ans.extend((station[d],v,x,v) for d,v,x in heads)
                        return ans
                    wanted=[]
                    for t in svc.get("terminals",[]):
                        box=[v*sf for v in t["box"]];rad=t["reach"]*sf
                        if min(_rp_dist((xyz(a,b),xyz(c,d)),box) for a,b,c,d in edges())>rad+1e-6:
                            half=len(box)//2;ux=(box[0],box[half]) if axis=="x" else (box[1],box[half+1])
                            vv=(box[1],box[half+1]) if axis=="x" else (box[0],box[half])
                            dz=max(0,box[2]-z,z-box[5]) if half==3 else 0.
                            if dz>rad:wanted=None;break
                            a,b=sorted(sign*v for v in ux)
                            wanted.append((a,b,vv[0],vv[1],math.sqrt(max(0.,rad*rad-dz*dz))))
                    if wanted is None:continue
                    for _ in range(len(wanted)):
                        if not wanted:break
                        outcomes=[]
                        probes=[v for a,b,lo,hi,rr in wanted for v in ((lo+hi)/2,lo-.65*rr,hi+.65*rr,lo,hi)]
                        for v in probes:
                            if not vmin<=v<=vmax:continue
                            side=-1 if v<ev else 1
                            if min(abs(v-y) for y in [ev]+[h[1] for h in heads])<max(take+branch,r+take)+margin:continue
                            far=station[side]+max(r,branch)+margin; served=[]
                            for j,(a,b,lo,hi,rr) in enumerate(wanted):
                                dv=max(0,lo-v,v-hi)
                                if dv>rr:continue
                                horizontal=math.sqrt(max(0,rr*rr-dv*dv))
                                if b+horizontal<station[side]+max(r,branch):continue
                                far=max(far,a-horizontal+margin);served.append(j)
                            if served and far<=uhi:outcomes.append((-len(served),far-station[side]+abs(v-ev),v,far,side,served))
                        if not outcomes:break
                        _,_,v,end,side,served=min(outcomes);heads.append((side,v,end));wanted=[t for k,t in enumerate(wanted) if k not in served]
                    if wanted:continue
                    raw=[dict(start_mm=xyz(a,b),end_mm=xyz(c,d),section_key="main") for a,b,c,d in edges()
                         if abs(a-c)+abs(b-d)>1e-6]
                    if len(svc["entry"])==3 and abs(svc["entry"][2]*sf-z)>1e-4:
                        raw.append(dict(start_mm=[v*sf for v in svc["entry"]],end_mm=xyz(eu,ev),section_key="main"))
                    score=sum(math.dist(e["start_mm"],e["end_mm"]) for e in raw)
                    add(score,raw)


def _br_graphs(scene, svc):
    import heapq
    from tee_network import split_orthogonal_network
    from rectilinear_planner import _rp_groups, _rp_dist
    from row_occupancy import occupied_needed_end
    spec=svc["branch"]
    if not spec.get("source"):raise ValueError("branch fittings/topology need a source or documented constructible design")
    sf={"mm":1.,"m":1000.}[scene["unit"]]
    if spec.get("edges"):
        raw=[{"start_mm":[x*sf for x in e["start"]],"end_mm":[x*sf for x in e["end"]],
              "section_key":e.get("section","main")} for e in spec["edges"]]
        junctions=[[x*sf for x in pos] for pos in spec.get("junctions",[])]
        graph=split_orthogonal_network(raw,junctions)
        return [(graph["centreline_mm"],raw,junctions)]
    bounds=[x*sf for x in scene["bounds"]];axis=scene["axis"]
    def world(u,v,z):return [u,v,z] if axis=="x" else [v,u,z]
    entry=[x*sf for x in svc["entry"]];eu,ev=entry[:2] if axis=="x" else entry[:2][::-1]
    rows=[(r["id"],r["start"]*sf,r["end"]*sf,r["cross"]*sf) for r in scene["rows"]]
    if not rows:raise ValueError("parallel row spans required")
    sign=1 if sum((a+b)/2 for _,a,b,_ in rows)/len(rows)>=eu else -1
    def xyz(u,v,z):return world(u*sign,v,z)
    eu*=sign
    rows=[(i,*sorted((a*sign,b*sign)),v) for i,a,b,v in rows]
    slots={k:[tuple(sorted((a*sign,b*sign))) for a,b in intervals] for k,intervals in scene.get("_measured_footprints_mm",{}).items()}
    rawu=(bounds[0],bounds[2]) if axis=="x" else (bounds[1],bounds[3])
    ulo,uhi=sorted((rawu[0]*sign,rawu[1]*sign))
    vmin,vmax=(bounds[1],bounds[3]) if axis=="x" else (bounds[0],bounds[2])
    r=float(svc["bend_radius"])*sf;take=max(_br_opt(spec,"run_takeoff"),_br_opt(spec,"branch_takeoff"))*sf
    clearance=_br_opt(spec,"min_straight")*sf;end_budget=max(r,take)
    separation=2*end_budget+clearance
    reach=svc["row_reach"]*sf; fraction=svc["row_fraction"]
    candidates=[];seen=set();limit=48
    def add(weight,raw):
        key=tuple(sorted(tuple(sorted((tuple(e['start_mm']),tuple(e['end_mm'])))) for e in raw))
        if key in seen:return
        seen.add(key)
        candidates.append((weight,raw,[]))
        if len(candidates)>limit*6:
            candidates[:]=sorted(candidates,key=lambda c:c[0])[:limit*3]
    for z0 in svc["levels"]:
        z=z0*sf
        for group_set in _rp_groups(rows,reach,8):
            _br_center_headers(rows,group_set,svc,{**spec,"_axis":axis},slots,
                               (eu,ev,sf),(ulo,uhi,vmin,vmax),sign,z,add)
            corridors=[]
            for g in group_set:
                low=max(a[3]-reach for a in g);high=min(a[3]+reach for a in g)
                low=max(low,vmin+svc["width"]*sf/2);high=min(high,vmax-svc["width"]*sf/2)
                if low>high:break
                mid=(low+high)/2
                vals=[mid,min(high,max(low,ev-separation)),min(high,max(low,ev+separation)),
                      .75*low+.25*high,.25*low+.75*high,low,high]
                corridors.append(sorted(dict.fromkeys(vals),key=lambda v:(abs(v-mid),v)))
            if len(corridors)!=len(group_set):continue
            # A finite source stub and finite room ahead of each root fitting.
            starts=[(min(row[1] for row in rows)-t)/sign for t in (end_budget+clearance,0)]
            starts.extend([(eu+end_budget+clearance)/sign,(eu+2*end_budget+clearance)/sign])
            starts.extend(spec.get("spine_stations",[])[i]*sf for i in range(len(spec.get("spine_stations",[]))))
            for spine in dict.fromkeys(x*sign for x in starts):
                if not ulo<spine<uhi or spine<=eu+take:continue
                # Consider the midpoint family and single-lane shifts before the
                # bounded Cartesian combinations; a midpoint at the feed would
                # create an impermissible four-arm crossing.
                midpoint=tuple(c[0] for c in corridors)
                lane_sets=[midpoint]
                for i,pool in enumerate(corridors):
                    for v in pool[1:]:lane_sets.append(midpoint[:i]+(v,)+midpoint[i+1:])
                lane_sets.extend(itertools.islice(itertools.product(*corridors),120))
                for lanes in dict.fromkeys(lane_sets):
                    if len(set(lanes))!=len(lanes):continue
                    if min(lanes)<ev<max(lanes) and any(abs(v-ev)<separation for v in lanes):continue
                    if any(abs(a-b)<separation for a,b in itertools.combinations(lanes,2)):continue
                    headers=[]
                    for g,v in zip(group_set,lanes):
                        start=spine+end_budget
                        ends=[]
                        for row_id,a,b,_ in g:
                            need=max(a,start)+(b-a)*fraction
                            if slots:
                                occupied=occupied_needed_end(slots[row_id],start,fraction)
                                if occupied is None:break
                                need=max(need,occupied)
                            if need>b+1e-6:break
                            ends.append(need)
                        if len(ends)!=len(g):break
                        headers.append((v,max(ends)))
                    if len(headers)!=len(group_set):continue
                    edges=[(eu,ev,spine,ev)]
                    def raw_edges():
                        return edges+[(spine,min([ev]+[a for a,_ in headers]),spine,max([ev]+[a for a,_ in headers]))]+[(spine,v,end,v) for v,end in headers]
                    pending=[]
                    for terminal in svc.get("terminals",[]):
                        vals=[x*sf for x in terminal["box"]];radius=terminal["reach"]*sf
                        if min(_rp_dist((xyz(a,b,z),xyz(c,d,z)),vals) for a,b,c,d in raw_edges()) > radius+1e-6:
                            half=len(vals)//2;lx,ly=vals[:2];hx,hy=vals[half:half+2]
                            low,high=sorted(([lx*sign,hx*sign] if axis=="x" else [ly*sign,hy*sign]))
                            vb=(ly,hy) if axis=="x" else (lx,hx)
                            dz=max(0,vals[2]-z,z-vals[5]) if half==3 else 0.
                            if dz>radius:pending=None;break
                            rr=math.sqrt(max(0.,radius*radius-dz*dz))
                            pending.append((low,high,vb[0],vb[1],rr))
                    if pending is None:continue
                    # A gallery serves nearby peripherals with a single header.
                    # Its ordinate derives from actual approach disks; do not
                    # assume the marginal point is reachable by a straight tangent.
                    for _ in range(len(pending)):
                        if not pending:break
                        choices=[]
                        probes=[v for a,b,lo,hi,rr in pending for v in (lo,hi,(lo+hi)/2,lo-rr*.75,hi+rr*.75)]
                        for v in probes:
                            if not vmin<=v<=vmax or any(abs(v-w)<separation for w in [ev]+[h[0] for h in headers]):continue
                            served=[]; right=spine+end_budget+clearance
                            for j,(low,high,lo,hi,rr) in enumerate(pending):
                                dv=max(0,lo-v,v-hi)
                                if dv>rr:continue
                                along=math.sqrt(max(0.,rr*rr-dv*dv))
                                if high+along<spine+end_budget:continue
                                right=max(right,low-along+clearance)
                                served.append(j)
                            if served and right<=uhi:choices.append((-len(served),right-spine+abs(v-ev),v,right,served))
                        if not choices:break
                        _,_,v,x,indices=min(choices)
                        headers.append((v,x));pending=[t for j,t in enumerate(pending) if j not in indices]
                    if pending:continue
                    raw=[{"start_mm":xyz(a,b,z),"end_mm":xyz(c,d,z),"section_key":"main"}
                         for a,b,c,d in raw_edges() if abs(a-c)+abs(b-d)>1e-7]
                    if len(entry)==3 and abs(entry[2]-z)>1e-4:raw.append({"start_mm":entry,"end_mm":xyz(eu,ev,z),"section_key":"main"})
                    if not raw or any(end>uhi for _,end in headers):continue
                    # Lower bound ranks search, actual lengths and clearances
                    # after finite tees and elbows decide physical acceptance.
                    length=sum(math.dist(e["start_mm"],e["end_mm"]) for e in raw)
                    if len(candidates)<limit*4 or length<max(c[0] for c in candidates):
                        add(length,raw)
                        if len(candidates)>limit*4:candidates=heapq.nsmallest(limit*2,candidates,key=lambda c:c[0])
    return sorted(candidates,key=lambda c:c[0])[:limit]


def _br_preview(graph, scene, service, footprints,geometry_only=False):
    """Reject overlap, starved fittings, missed rows or terminals before expensive construction."""
    from rectilinear_planner import _rp_segbox,_rp_gap,_rp_dist,_rp_coverage
    from row_occupancy import occupied_cover
    sf={"mm":1.,"m":1000.}[scene["unit"]]
    cfg=service["branch"]; length_budget=_br_opt(cfg,"min_straight")*sf
    legs=graph["straight"]; cuts=[[0.,0.] for _ in legs]
    sizes={"main":{"width_mm":service["width"]*sf,"height_mm":service["height"]*sf,
                   "bend_radius_mm":service["bend_radius"]*sf},**cfg.get("sections_mm",{})}
    take={"main":{"run_mm":cfg["run_takeoff"]*sf,"branch_mm":cfg["branch_takeoff"]*sf},**cfg.get("takeoffs_mm",{})}
    def cut(i,p,v):
        end=0 if _br_close(legs[i]["start_mm"],p) else 1
        if end and not _br_close(legs[i]["end_mm"],p):raise ValueError("junction endpoint lost during split")
        cuts[i][end]=max(cuts[i][end],v)
    for t in graph["tees"]:
        dim=take[legs[t["branch"]]["section_key"]]
        for which in ("run_a","run_b","branch"):cut(t[which],t["point_mm"],dim["branch_mm" if which=="branch" else "run_mm"])
    for t in graph["elbows"]:
        for leg in t["legs"]:cut(leg,t["point_mm"],sizes[legs[leg]["section_key"]]["bend_radius_mm"])
    straight=[];bounds=[v*sf for v in scene["bounds"]]
    relevant=[([v*sf for v in o["box"]],o.get("clearance",0)*sf) for o in scene.get("obstacles",[])
              if not o.get("services") or service["name"] in o["services"]]
    for i,r in enumerate(legs):
        a,b=r["start_mm"],r["end_mm"];L=math.dist(a,b)
        if L-sum(cuts[i])<length_budget-1e-7:return "insufficient clear assembly length between fittings"
        d=[(y-x)/L for x,y in zip(a,b)]
        one=tuple(q+cuts[i][0]*k for q,k in zip(a,d)); two=tuple(q-cuts[i][1]*k for q,k in zip(b,d))
        straight.append((one,two));dim=sizes[r['section_key']]; box=_rp_segbox(one,two,dim['width_mm'],dim['height_mm'])
        if min(box[0]-bounds[0],box[1]-bounds[1],bounds[2]-box[3],bounds[3]-box[4]) < -1e-5:return "route envelope outside plan extents"
        if any(_rp_gap(box,ob)<margin-1e-5 for ob,margin in relevant):return "straight envelope intersects a source keepout"
    if geometry_only:return straight
    norm=lambda q:q if scene["axis"]=="x" else (q[1],q[0],q[2])
    rows=[(r["id"],r["start"]*sf,r["end"]*sf,r["cross"]*sf) for r in scene["rows"]]
    transformed=[(norm(a),norm(b)) for a,b in straight]
    reach=service["row_reach"]*sf;fraction=service["row_fraction"]
    if min(_rp_coverage(rows,transformed,reach).values())+1e-7<fraction:return "straight runs miss nominal coverage"
    if footprints and any(min(v["width_fraction"],v["device_fraction"])+1e-7<fraction
                          for v in occupied_cover(rows,transformed,reach,footprints).values()):return "insufficient occupied device coverage"
    if any(min(_rp_dist(e,[x*sf for x in t["box"]]) for e in straight)>t["reach"]*sf+1e-5 for t in service.get("terminals",[])):
        return "a terminal lies outside the post-trim straight runs"
    return ""


def _br_extend_to_coverage(raw,junctions,scene,svc):
    """Extend free straight endpoints using the reopened-design width/count deficit."""
    from tee_network import split_orthogonal_network
    from rectilinear_planner import _rp_coverage
    from row_occupancy import occupied_cover
    sf={"mm":1.,"m":1000.}[scene["unit"]];axis=0 if scene["axis"]=="x" else 1
    low,high=scene["bounds"][axis]*sf,scene["bounds"][axis+2]*sf
    rows=[(v["id"],v["start"]*sf,v["end"]*sf,v["cross"]*sf) for v in scene["rows"]]
    real=scene.get("_measured_footprints_mm",{});reach=svc["row_reach"]*sf;required=svc["row_fraction"]
    inlet=[v*sf for v in svc["entry"]]
    from row_occupancy import row_deficits,shortest_extension_for_row
    norm=lambda pt:pt if axis==0 else (pt[1],pt[0],pt[2])
    trial=copy.deepcopy(raw)
    for _ in range(len(rows)+1):
        graph=split_orthogonal_network(trial,junctions);lines=_br_preview(graph,scene,svc,real,geometry_only=True)
        if isinstance(lines,str):return None
        deficit=row_deficits(rows,[(norm(a),norm(b)) for a,b in lines],reach,real,required)
        if not deficit:return trial
        choices=[]
        for end in graph["ends"]:
            tip=end["point_mm"];leg=graph["straight"][end["leg"]]
            if _br_close(tip[:len(inlet)],inlet):continue
            other=leg["start_mm"] if _br_close(leg["end_mm"],tip) else leg["end_mm"]
            if abs(tip[axis]-other[axis])<1e-6:continue
            direction=1 if tip[axis]>other[axis] else -1
            limit=high-tip[axis] if direction>0 else tip[axis]-low
            if limit<=1e-5:continue
            distances=[]
            for record in deficit.values():
                if abs(record[0]-tip[1-axis])>reach+1e-7:continue
                distance=shortest_extension_for_row(record,tip[axis],direction)
                if distance is not None and distance<=limit+1e-7:distances.append(distance)
            for distance in distances:
                done=sum(v<=distance+1e-7 for v in distances)
                choices.append((distance/done,distance,tuple(tip),direction))
        if not choices:return None
        _,distance,tip,direction=min(choices)
        endpoints=[(e,k) for e in trial for k in ("start_mm","end_mm") if _br_close(e[k],tip)]
        if len(endpoints)!=1:return None
        edge,key=endpoints[0];edge[key][axis]+=direction*distance
    return None


def realize_branch_scene(model,scene,sealed=None):
    import ifcopenshell
    import numpy as np
    from ifcopenshell.util.unit import calculate_unit_scale
    from network_ifc import _routing_background,_routing_sets
    from rectilinear_planner import _rp_coverage,_rp_dist
    from row_occupancy import occupied_cover,attach_row_footprints
    from geometry_audit import _ga_collect,audit_routes
    from tee_network import split_orthogonal_network
    from tee_realize import realize_tee_graph
    src=model.to_string()
    def fail(detail):return ifcopenshell.file.from_string(src),{"status":"no_plan","detail":str(detail)[:650]}
    try:
        choices={}; physical={}; services={}; notes={}; out=ifcopenshell.file.from_string(src)
        sf={"m":1000.,"mm":1.}[scene["unit"]]
        bounds=scene["bounds"];axis=scene["axis"]
        rows=[(r["id"],r["start"]*sf,r["end"]*sf,r["cross"]*sf) for r in scene["rows"]]
        for svc in scene["services"]:
            name=svc["name"]; single=copy.deepcopy(scene)
            if not svc.get("branch"):
                from network_ifc import realize_service_networks as continuous_route
                single["services"]=[svc];single["separations"]=[];single.pop("topology",None)
                # Previously fabricated service bodies stay physical obstacles.
                # Include their explicitly required extra clearance as well.
                for rule in scene.get("separations",[]):
                    if name not in rule["services"]:continue
                    peer=next((n for n in rule["services"] if n!=name),None)
                    if peer not in physical:continue
                    known=set(physical[peer]["segments"]+physical[peer]["fittings"])
                    _,prior,_,_,_=_ga_collect(out,{},False)
                    for obj,lo,hi,*_ in prior.values():
                        if obj.GlobalId in known:single.setdefault("obstacles",[]).append({"box":[float(x)/sf for x in (*lo,*hi)],"clearance":rule["minimum"]})
                oldplan=sealed[name]["plan"] if sealed is not None else None
                made,report=continuous_route(out,single,6,oldplan)
                if report.get("status")!="applied":return fail(name+": "+str(report.get("detail")))
                choices[name]={"plan":{k:report[k] for k in ("units","weighted_length_mm","total_length_mm","services","pair_clearances")}}
                choices[name]["plan"]["status"]="planned"
                physical.update(report["physical_products"]);services.update(report["services"])
                out=made;continue
            cfg=svc["branch"];single=_routing_background(out,single)
            if "main" in cfg.get("sections_mm",{}) or "main" in cfg.get("takeoffs_mm",{}):
                return fail("reserve main for the declared physical service dimensions")
            forms=([tuple(sealed[name])] if sealed is not None else _br_graphs(single,svc))
            why=[];accepted=None;screened=[];seen_shapes=set()
            for weight,raw,junctions in forms:
                try:
                    graph=split_orthogonal_network(raw,junctions)
                    bad=_br_preview(graph,single,svc,single.get("_measured_footprints_mm",{}))
                    if sealed is None and bad and "coverage" in bad and not cfg.get("edges"):
                        revised=_br_extend_to_coverage(raw,junctions,single,svc)
                        if revised:
                            raw=revised;graph=split_orthogonal_network(raw,junctions)
                            bad=_br_preview(graph,single,svc,single.get("_measured_footprints_mm",{}))
                    if bad:why.append(bad);continue
                    key=tuple(sorted(tuple(sorted((tuple(e["start_mm"]),tuple(e["end_mm"])))) for e in raw))
                    if key in seen_shapes:continue
                    seen_shapes.add(key);weight=sum(math.dist(e["start_mm"],e["end_mm"]) for e in raw)
                    screened.append((weight,graph,raw,junctions))
                except (ValueError,TypeError) as exc:why.append(str(exc));continue
            for weight,graph,raw,junctions in sorted(screened,key=lambda c:c[0]):
                section={"shape":svc["profile"],"width_mm":svc["width"]*sf,"height_mm":svc["height"]*sf,
                         "bend_radius_mm":svc["bend_radius"]*sf}
                for k in ("predefined_type","object_type"):
                    if k in svc:section[k]=svc[k]
                config={"name":name,"ifc_class":svc["ifc_class"],"sections":{"main":section,**cfg.get("sections_mm",{})},
                        "takeoffs":{"main":{"run_mm":_br_opt(cfg,"run_takeoff")*sf,"branch_mm":_br_opt(cfg,"branch_takeoff")*sf},**cfg.get("takeoffs_mm",{})},
                        "entry_mm":[x*sf for x in svc["entry"]],"overlap_tolerance_mm":scene.get("overlap_tolerance",0)*sf}
                if cfg.get("equipment_ports"):config["equipment_ports"]=cfg["equipment_ports"]
                if scene.get("storey"):config["storey"]=scene["storey"]
                made,result=realize_tee_graph(out,graph,config)
                if result["status"]!="applied":why.append(result.get("reason","no verified tee"));continue
                actual=[(tuple(a),tuple(b)) for a,b in result["straight_axes_mm"]]
                normalize=lambda q:tuple(q) if axis=="x" else (q[1],q[0],q[2])
                edges=[(normalize(a),normalize(b)) for a,b in actual]
                coverage=_rp_coverage(rows,edges,svc["row_reach"]*sf)
                if min(coverage.values())+1e-7<svc["row_fraction"]:why.append("post-trim straight row coverage");continue
                foot=single.get("_measured_footprints_mm")
                occupied=occupied_cover(rows,edges,svc["row_reach"]*sf,foot) if foot else {}
                if any(min(v["width_fraction"],v["device_fraction"])+1e-7<svc["row_fraction"] for v in occupied.values()):
                    why.append("insufficient post-trim serviced devices");continue
                gaps={t["id"]:min(_rp_dist(e,[q*sf for q in t["box"]]) for e in actual) for t in svc.get("terminals",[])}
                if any(gaps[t["id"]]>t["reach"]*sf+1e-5 for t in svc.get("terminals",[])):
                    why.append("terminal outside reachable straight geometry");continue
                source=next(v for v in result["end_ports"] if v["source"])
                if svc.get("psets") or svc.get("fitting_psets"):
                    _tree,_items,_missing,_eps,_scale=_ga_collect(made,{},True)
                    for kind,guids,defs in (("segment",list(result["segs"].values()),svc.get("psets",{})),
                           ("fitting",[x["guid"] for x in result["tee_fittings"]]+[x["fitting_guid"] for x in result["elbows"]],svc.get("fitting_psets",{}))):
                        for idx,guid in enumerate(guids,1):
                            if not defs:continue
                            obj=made.by_guid(guid);axis_edges=_items[obj.id()][5]
                            if not axis_edges:raise ValueError("missing geometric axis for property evidence")
                            first=axis_edges[0][0];last=axis_edges[-1][1]
                            fields=dict(tag=obj.Name,system=name,kind=kind,index=idx,width_mm=svc["width"]*sf,
                                        height_mm=svc["height"]*sf,radius_mm=svc["bend_radius"]*sf,
                                        level_mm=float(first[2]),length_mm=sum(float(np.linalg.norm(b-a)) for a,b in axis_edges))
                            fields.update({k+"_"+dim+"_mm":float(pt[q]) for k,pt in (("start",first),("end",last)) for q,dim in enumerate("xyz")})
                            _routing_sets(made,obj,defs,fields,_scale)
                accepted=(made,result,coverage,occupied,gaps,source)
                choices[name]=[weight,raw,junctions];break
            if not accepted:return fail(name+": "+("; ".join(list(dict.fromkeys(why))[:4]) if why else "no eligible orthogonal header graph"))
            out,result,cov,occ,gaps,source=accepted
            ids=list(result["segs"].values());bends=[b["fitting_guid"] for b in result["elbows"]]
            tee=[b["guid"] for b in result["tee_fittings"]];end=result["end_ports"]
            physical[name]={"segments":ids,"fittings":bends+tee,"tee_fittings":tee,"entry":source["port"],
                            "termination":next(e["port"] for e in end if not e["source"]),"verified_coverage":cov,
                            "occupied_coverage":occ,"verified_terminal_gap_mm":gaps,"equipment_hookups":result["equipment_hookups"]}
            services[name]={"entry_mm":source["point_mm"],"level_mm":source["point_mm"][2],"measured_length_mm":None}
        out=ifcopenshell.file.from_string(out.to_string())
        rules=[{"services":x["services"],"minimum_mm":x["minimum"]*sf,"metric":"axis"} for x in scene.get("separations",[])]
        chk=audit_routes(out,{"separations":rules,"overlap_tolerance_mm":scene.get("overlap_tolerance",0)*sf,"check_connectivity":True,
                               "check_ports":True,"require_entry_ports":True,"entry_points_mm":{k:v["entry_mm"] for k,v in services.items()}})
        if chk["status"]!="passed":return fail(chk["diagnostics"][:4])
        return out,{"status":"applied","services":services,"physical_products":physical,"branch_skeletons":choices}
    except (OSError,RuntimeError,ValueError,KeyError,TypeError,ArithmeticError) as error:return fail(error)

