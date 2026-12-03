
"""Source-mapped structure siting on a fixed ordered route, in project feet."""
from collections import defaultdict
import bisect, heapq, math
from shapely import Polygon,Point,LineString,unary_union

def locate_structures(segments, existing, restrictions, *, footprint_radius,
                      max_spacing, min_spacing, terminal_standoff, bend_radius_ft,
                      bend_trigger_deg, structure_methods, clearance_by_zone, survey_increment=1):
    """Return the least total movement over tested stations for the original count; terminal limits are provided by the caller."""
    vertices=[]; distances=[0.];methods=[]
    for method, line in segments:
        if vertices and math.dist(vertices[-1],line[0])>1e-5:raise ValueError("non-contiguous route")
        if not vertices:vertices.append(tuple(line[0]))
        for p in line[1:]:
            h=math.dist(vertices[-1],p)
            if h==0:continue
            methods.append(method);vertices.append(tuple(p));distances.append(distances[-1]+h)
    route=LineString(vertices);length=route.length
    ref=[route.project(Point(p)) for p in existing]
    if any(a>b for a,b in zip(ref,ref[1:])):raise ValueError("structures not in route order")
    if not existing:return dict(status="no structures")
    # For a change of heading requiring a long-sweep, a station can occupy the actual bend,
    # or it must lie beyond the physical tangent and structure footprint.
    turns=[]
    for j in range(1,len(vertices)-1):
        a,b,c=vertices[j-1:j+2]; u=(b[0]-a[0],b[1]-a[1]);v=(c[0]-b[0],c[1]-b[1])
        ang=math.acos(max(-1.,min(1.,sum(x*y for x,y in zip(u,v))/(math.hypot(*u)*math.hypot(*v)))))
        if ang>math.radians(bend_trigger_deg):turns.append((distances[j],bend_radius_ft*math.tan(ang/2)))
    mandatory=set()
    for st,tangent in turns:
        idx=next(i for i,z in enumerate(distances) if abs(z-st)<1e-6)
        spaces=[]
        for jj,step in ((idx-1,-1),(idx,1)):
            method=methods[jj];available=0.
            while 0<=jj<len(methods) and methods[jj]==method:
                available+=distances[jj+1]-distances[jj]
                next_vertex=jj if step<0 else jj+1
                if any(abs(distances[next_vertex]-v)<1e-6 for v,_ in turns):break
                jj+=step
            spaces.append(available)
        if min(spaces)+1e-6<tangent:mandatory.add(st)
    def permits_interval(a,b):
        return not any(a+1e-6<k<b-1e-6 for k in mandatory)
    refs=set(ref)|set(distances)|{k*survey_increment for k in range(1,math.ceil(length/survey_increment))}
    q=[]
    for st in sorted(refs):
        if min(st,length-st)<footprint_radius:continue
        j=min(len(methods)-1,bisect.bisect_right(distances,st)-1)
        if methods[j] not in structure_methods:continue
        if any(1e-5<abs(st-k)<v+footprint_radius for k,v in turns):continue
        po=route.interpolate(st)
        def gap(z):return po.distance(z) if z is not None and not z.is_empty else math.inf
        gaps={k:gap(v) for k,v in restrictions.items()}
        margins={k:footprint_radius for k in gaps}
        if clearance_by_zone is not None:
            margins.update({k:v+footprint_radius for k,v in clearance_by_zone.items()})
        if any(gaps[k]<v-1e-8 for k,v in margins.items()):continue
        q.append((st,[po.x,po.y],gaps))
    def fit(span,endpoint=None):
        a=terminal_standoff[endpoint] if endpoint is not None else max_spacing
        return min_spacing<=span<=a
    costs={i:(abs(z[0]-ref[0]),(i,)) for i,z in enumerate(q) if fit(z[0],0) and permits_interval(0,z[0])}
    required=sorted(mandatory)
    for target in ref[1:]:
        # Every permitted predecessor lies in a monotonically sliding station interval.
        # Earliest predecessor also cannot cross an unsatisfied compulsory bend station.
        prev=sorted(costs);cursor=0;heap=[];d={}
        for j,(st,_,_) in enumerate(q):
            while cursor<len(prev) and q[prev[cursor]][0]<=st-min_spacing+1e-8:
                i=prev[cursor];heapq.heappush(heap,(costs[i][0],costs[i][1],i));cursor+=1
            med=bisect.bisect_left(required,st-1e-6)
            lower=max(st-max_spacing,required[med-1] if med else -math.inf)
            while heap and q[heap[0][2]][0]<lower-1e-8:heapq.heappop(heap)
            if heap:d[j]=(heap[0][0]+abs(st-target),heap[0][1]+(j,))
        costs=d
    finals=[v for i,v in costs.items() if fit(length-q[i][0],1) and permits_interval(q[i][0],length)]
    bands=[]
    for st,_,_ in q:
        if not bands or st-bands[-1][-1]>survey_increment+1e-4:bands.append([st])
        else:bands[-1].append(st)
    zones=[[round(x[0],2),round(x[-1],2)] for x in bands]
    if not finals:return dict(status="fixed route/count cannot meet all tested constraints",route_length_ft=length,
                              candidate_bands=zones,terminal_standoff=terminal_standoff)
    seq=min(finals)[1]
    return dict(status="candidate",stations=[{"station_ft":q[i][0],"xy_ft":q[i][1],
           "clearance_ft":{k:round(v,2) for k,v in q[i][2].items() if math.isfinite(v)}} for i in seq],
           candidate_bands=zones,route_length_ft=length)



def pull_spans(request,answer):
    """Screen each pair of consecutive structures in both directions using the supplied cable rules."""
    profile=request.get("pull")
    if not profile:return None
    if not profile.get("source"):raise ValueError("pulling data and limit source are required")
    def scalar(v,minimum=0,positive=False):
        z=float(v)
        if not math.isfinite(z) or (z<=minimum if positive else z<minimum):raise ValueError("invalid pulling data")
        return z
    count=profile["conductor_count"]
    if count!=3:raise ValueError("this helper supports three equal single-core cables in circular conduit")
    weight=scalar(profile["weight_each_lb_per_ft"],0,True)*count
    od=scalar(profile["od_in"],0,True);feed=scalar(profile["feed_tension_lb"])
    ratio_cut=scalar(profile["triangular_below_ratio"],2,True)
    jam_lo,jam_hi=(scalar(x,0,True) for x in profile["avoid_jam_ratio"])
    if jam_lo>=jam_hi:raise ValueError("invalid jam range")
    max_t=scalar(profile["max_tension_lb"],0,True);max_sw=scalar(profile["max_sidewall_lb_per_ft"],0,True)
    max_fill=scalar(profile["max_fill_pct"],0,True);rad=scalar(request["rules"]["bend_radius_ft"],0,True)
    termrad=scalar(profile["terminal_bend_radius_ft"],0,True);rises=[scalar(q) for q in profile["terminal_risers_ft"]]
    if len(rises)!=2 or any(not str(x) for x in profile.get("terminal_ids",["START","END"])):raise ValueError("two signed-end descriptions required")
    segments=[];chain=0.
    for r in request["route"]:
        pts=r['points_ft'];dz=r.get('rise_ft_by_edge')
        if dz is None and profile.get("level_route_declared") is True:dz=[0.]*(len(pts)-1)
        if not isinstance(dz,list) or len(dz)!=len(pts)-1:raise ValueError("supply signed rise_ft_by_edge or explicitly confirm a level alignment")
        mat=profile["raceways"][r["method"]];inside=scalar(mat["id_in"],0,True);mu=scalar(mat["friction"])
        if inside<=2.*od:raise ValueError("conduit cannot carry stated three conductor diameters")
        ratio=inside/od;frac=(od/(inside-od))**2
        wc=1/math.sqrt(1-frac) if ratio<ratio_cut else 1+4*frac/3
        sw=wc/2 if ratio<ratio_cut else (3*wc-2)/3
        for a,b,h in zip(pts,pts[1:],dz):
            L=math.dist(a,b);h=float(h)
            if not math.isfinite(h) or L<=0:raise ValueError("nonfinite rise or zero-length projected edge")
            vec=[(b[i]-a[i])/L for i in (0,1)]+[h/L]
            den=math.sqrt(sum(q*q for q in vec));unit=tuple(q/den for q in vec)
            segments.append((chain,chain+L,unit,h/L,wc,sw,mu,ratio,300*(od/inside)**2))
            chain+=L
    startid,endid=profile.get("terminal_ids",["START","END"])
    stops=[(startid,0.),*[(s['id'],s['station_ft']) for s in answer['stations']],(endid,chain)]
    if len({p[0] for p in stops})!=len(stops):raise ValueError("terminal and structure ids must be distinct")
    result=[]
    for j,((start,lo),(end,hi)) in enumerate(zip(stops,stops[1:])):
        parts=[]
        for a,b,u,gradient,wc,sw,mu,ratio,fill in segments:
            span=min(hi,b)-max(lo,a)
            if span>1e-7:parts.append((span,u,gradient,wc,sw,mu,ratio,fill))
        if not parts:raise ValueError("empty pull span")
        directions=[]
        for reverse in [False,True]:
            force=peak=feed;pressure=length=0.;prior=None;worst_jam=False;maxfill=0.;angles=0.;minjam=math.inf
            seq=list(reversed(parts)) if reverse else parts
            for k,(span,unit,grade,wc,sw,mu,ratio,fill) in enumerate(seq):
                unit=tuple(-c if reverse else c for c in unit);dz=span*grade*(-1 if reverse else 1)
                def bend(angle,radius):
                    nonlocal force,peak,pressure,angles
                    if angle<=1e-7:return
                    force*=math.exp(wc*mu*angle);peak=max(peak,force);pressure=max(pressure,sw*force/radius);angles+=math.degrees(angle)
                entering=(rises[1] if j==len(stops)-2 else 0.) if reverse else (rises[0] if j==0 else 0.)
                leaving=(rises[0] if j==0 else 0.) if reverse else (rises[1] if j==len(stops)-2 else 0.)
                if k==0 and entering:
                    force=max(0.,force-weight*entering);length+=entering;bend(math.pi/2,termrad)
                if prior:
                    a=math.acos(max(-1.,min(1.,sum(p*q for p,q in zip(prior,unit)))));bend(a,rad)
                force=max(0.,force+weight*(wc*mu*span+dz));peak=max(force,peak);length+=math.hypot(span,dz);prior=unit
                worst_jam|=jam_lo<=ratio<=jam_hi;minjam=min(minjam,ratio);maxfill=max(maxfill,fill)
                if k==len(seq)-1 and leaving:
                    bend(math.pi/2,termrad);length+=leaving;force+=weight*leaving;peak=max(peak,force)
            violations=[]
            if peak>max_t:violations.append("pulling tension")
            if pressure>max_sw:violations.append("sidewall")
            if maxfill>max_fill:violations.append("fill")
            if worst_jam:violations.append("jam ratio")
            if profile.get("max_bend_deg") is not None and angles>float(profile["max_bend_deg"])+1e-6:violations.append("accumulated bends")
            directions.append(dict(direction="reverse" if reverse else "forward",max_tension_lb=round(peak,3),max_sidewall_lb_per_ft=round(pressure,3),
            length_ft=round(length,3),minimum_jam_ratio=round(minjam,4),max_fill_pct=round(maxfill,3),bend_degrees=round(angles,3),violations=violations))
        chosen=min(directions,key=lambda f:(bool(f["violations"]),f["max_tension_lb"],f["max_sidewall_lb_per_ft"]))
        result.append(dict(from_id=start,to_id=end,**chosen))
    return {"source":profile["source"],"status":"review" if any(v["violations"] for v in result) else "passed",
            "spans":result,"length_basis":"polyline length adjusted for signed grade and declared terminal rises; final cut lengths need actual fitting tangent and allowance schedules"}

def dispatch(req):
    import json
    if "plan_path" in req:
        from pathlib import Path
        root=Path.cwd().resolve()
        src=(root/req["plan_path"]).resolve()
        if not src.is_relative_to(root) or src.suffix.lower()!=".json" or not src.is_file() or src.stat().st_size>12*1024*1024:
            raise ValueError("expected a route-and-constraint JSON inside the task workspace")
        req=json.loads(src.read_bytes())
    """Audit source-declared geometry, returning a candidate only; never mutates the workbook."""
    from shapely.geometry import shape
    schema={"action":"solve|schema","units":"ft","route_source":"issued drawing/detail",
        "route":[{"method":"source-declared method","points_ft":[[0,0],[10,0]]}],
        "structures":[{"id":"original structure id","xy_ft":[0,0]}],
        "zones":[{"name":"unique zone","geometry":"GeoJSON geometry in site feet (Point/LineString/Polygon/etc)",
                 "minimum_clear_ft":"required offset in addition to excavation footprint","source":"issued file and locator"}],
        "rules":{"source":"issued controlling clause(s), include units","footprint_radius_ft":"conservative excavation envelope radius",
            "max_spacing_ft":"ordinary maximum, or greater only when permitted by separate documented pull design",
            "min_spacing_ft":"minimum occupied installation length","terminal_limits_ft":["source","destination"],
            "structure_methods":["allowed raceway method(s)"],"bend_radius_ft":"field sweep radius",
            "bend_trigger_deg":"minimum deflection for a field sweep","survey_increment_ft":"positive station sampling step"}}
    schema["pull"]={"source":"cable data and actual addenda; optional", "conductor_count":3, "od_in":"single core OD","weight_each_lb_per_ft":"single core weight",
        "feed_tension_lb":"reel feed","triangular_below_ratio":"formation boundary","avoid_jam_ratio":["low","high"],
        "max_tension_lb":"actual allowable","max_sidewall_lb_per_ft":"actual approved limit","max_fill_pct":"actual allowed fill",
        "terminal_risers_ft":["source down","destination up"],"terminal_bend_radius_ft":"actual radius","terminal_ids":["START","END"],
        "raceways":{"METHOD":{"id_in":"actual supplied inside diameter","friction":"actual conduit friction"}},
        "max_bend_deg":"optional maximum","level_route_declared":"true only if supported; otherwise provide rise_ft_by_edge per route section"}
    if req.get("action")=="schema":return schema
    if req.get("action","solve")!="solve" or req.get("units")!="ft":raise ValueError("explicit feet-only design required")
    config=req["rules"]
    if not str(req.get("route_source") or "").strip() or not str(config.get("source") or "").strip():raise ValueError("route and controlling rule source required")
    def number(v, minimum, positive=False):
        v=float(v)
        if not math.isfinite(v) or (v<=minimum if positive else v<minimum):raise ValueError("invalid numeric rule")
        return v
    def pos(p):
        if not isinstance(p,(tuple,list)) or len(p)!=2 or not all(math.isfinite(float(i)) for i in p):raise ValueError("finite XY in feet required")
        return tuple(map(float,p))
    segments=[(s["method"],[pos(q) for q in s["points_ft"]]) for s in req["route"]]
    if not segments or any(len(q)<2 for _,q in segments):raise ValueError("at least two points per route section required")
    structures=req["structures"];known=[s["id"] for s in structures];arrays=[pos(s["xy_ft"]) for s in structures]
    if not 1<=len(known)<=50 or len(set(known))!=len(known):raise ValueError("1?50 unique ordered structure ids required")
    zones={};clear={};sources={}
    for z in req["zones"]:
        n=z["name"];g=shape(z["geometry"])
        if not n or n in zones or not z.get("source") or g.is_empty or not g.is_valid:raise ValueError("unique, valid, sourced zone required")
        zones[n]=g;clear[n]=number(z["minimum_clear_ft"],0);sources[n]=z["source"]
    if not zones:raise ValueError("no verified exclusion zones provided")
    step=number(config["survey_increment_ft"],0,True);total=sum(math.dist(a,b) for _,q in segments for a,b in zip(q,q[1:]))
    if total/step>3000:raise ValueError("scope the search or use an explicitly coarser station increment (maximum 3000 steps)")
    maxgap=number(config["max_spacing_ft"],0,True);mingap=number(config["min_spacing_ft"],0,True)
    terminal=[number(x,0,True) for x in config["terminal_limits_ft"]]
    methods=config["structure_methods"]
    if mingap>maxgap or len(terminal)!=2 or not isinstance(methods,list) or not methods:raise ValueError("inconsistent spacing or method constraints")
    ans=locate_structures(segments,arrays,zones,footprint_radius=number(config["footprint_radius_ft"],0),
           max_spacing=maxgap,min_spacing=mingap,terminal_standoff=terminal,bend_radius_ft=number(config["bend_radius_ft"],0,True),
           bend_trigger_deg=number(config["bend_trigger_deg"],0),structure_methods=set(methods),clearance_by_zone=clear,survey_increment=step)
    for tag,s in zip(known,ans.get("stations",[])):s["id"]=tag
    ans.update(source={"route":req["route_source"],"criteria":config["source"],"zones":sources},
       limits="Existing route, number, and order of structures. Finite search over vertices and stated station increment. Verify surveyed utilities, hydraulic/geotechnical conditions, special permits, pulling, takeoffs and report after placement.")
    if ans["status"]=="candidate" and req.get("pull") is not None:ans["pulls"]=pull_spans(req,ans)
    return ans

if __name__=="__main__":
    import json,sys
    try:print(json.dumps(dispatch(json.load(sys.stdin)),allow_nan=False))
    except Exception as ex:print(json.dumps({"status":"unverified","detail":str(ex)[:300]}));sys.exit(1)
