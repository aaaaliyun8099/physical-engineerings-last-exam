"""Plan connected, finite-radius rectilinear service paths from an explicit design brief.

All scene coordinates are in one supplied plan frame. A row's start/end
coordinates are along scene.axis; its cross coordinate uses the other axis.
Output coordinates and lengths use mm. This is a bounded search over feasible
candidates, not a proof of global optimality. Obstacles are conservative boxes.
"""
import itertools
from functools import lru_cache
import math
import time

PLAN_EPS = 1e-6


def _rp_length(a,b):
    if len(a)!=3 or len(b)!=3:
        return sum(abs(x-y) for x,y in zip(a,b))
    return abs(a[0]-b[0])+abs(a[1]-b[1])+abs(a[2]-b[2])


def _rp_clip(value,lo,hi):
    return max(lo,min(value,hi))


def _rp_unique(seq):
    return list(dict.fromkeys(seq))


def _rp_simplify(points):
    out=[]
    for p in points:
        if out and _rp_length(out[-1],p)<=PLAN_EPS:continue
        if len(out)>1:
            a,b=out[-2:]
            delta=[j for j in range(3) if abs(b[j]-a[j])>PLAN_EPS or abs(p[j]-b[j])>PLAN_EPS]
            if len(delta)==1 and (b[delta[0]]-a[delta[0]])*(p[delta[0]]-b[delta[0]])>0:
                out[-1]=p;continue
        out.append(p)
    return out


def _rp_box(points,pad):
    xyz=tuple(zip(*points))
    return tuple(min(v)-p for v,p in zip(xyz,pad))+tuple(max(v)+p for v,p in zip(xyz,pad))


def _rp_segbox(a,b,width,height):
    k=max(range(3),key=lambda i: abs(a[i]-b[i]))
    pad=[width/2,width/2,height/2]
    if k==2:pad=[max(width,height)/2,max(width,height)/2,0.]
    pad[k]=0.
    return _rp_box((a,b),pad)


def _rp_gap(a,b):
    """Signed largest separating-axis gap. Positive meets an any-axis clearance."""
    return max(a[0]-b[3],b[0]-a[3],a[1]-b[4],b[1]-a[4],a[2]-b[5],b[2]-a[5])


def _rp_dist(seg,box):
    """Exact Euclidean distance from an axis-aligned segment to a closed (2D or 3D) box."""
    a,b=seg;d=len(box)//2
    return math.sqrt(sum(max(0.,box[k]-max(a[k],b[k]),min(a[k],b[k])-box[d+k])**2 for k in range(d)))


@lru_cache(maxsize=4096)
def _rp_corner(a,p,b,r):
    """Reusable bend tangencies for adjacent candidates with a common route prefix."""
    len_a,len_b=_rp_length(a,p),_rp_length(b,p)
    u=tuple((x-y)/len_a for x,y in zip(a,p))
    v=tuple((x-y)/len_b for x,y in zip(b,p))
    if abs(sum(x*y for x,y in zip(u,v)))>PLAN_EPS:return None
    t1=tuple(x+r*d for x,d in zip(p,u));t2=tuple(x+r*d for x,d in zip(p,v))
    center=tuple(x+r*(aa+bb) for x,aa,bb in zip(p,u,v))
    mid=tuple(x-r*(aa+bb)/math.sqrt(2) for x,aa,bb in zip(center,u,v))
    return p,t1,mid,t2


def _rp_geometry(path,w,h,r):
    key=tuple(p if isinstance(p,tuple) else tuple(p) for p in path)
    return _rp_geometry_cached(key,w,h,r)


@lru_cache(maxsize=1024)
def _rp_geometry_cached(path,w,h,r):
    """Memoized geometry is read-only; caller-specific end reservations use a copy."""
    if len(path)<2:return None
    trim=[[list(a),list(b)] for a,b in zip(path,path[1:])]
    elbows=[]
    for i,(a,p,b) in enumerate(zip(path,path[1:],path[2:])):
        result=_rp_corner(a,p,b,r)
        if result is None:return None
        _,t1,_,t2=result;trim[i][1]=t1;trim[i+1][0]=t2;elbows.append(result)
    boxes=[]
    for i,((a,b),(t1,t2)) in enumerate(zip(zip(path,path[1:]),trim)):
        if sum((y-x)*(v-u) for x,y,u,v in zip(a,b,t1,t2))<=PLAN_EPS:return None
        boxes.append(_rp_segbox(t1,t2,w,h))
        if i<len(elbows):
            p,start,mid,end=elbows[i]
            # More conservative than the exact quarter circle, fully contains its section.
            half=max(w,h)/2
            vertical=abs(start[2]-end[2])>PLAN_EPS
            boxes.append(_rp_box((start,p,end),(half,half,half if vertical else h/2)))
    return trim,elbows,boxes,sum(_rp_length(a,b) for a,b in trim)+len(elbows)*r*math.pi/2


def _rp_coverage(rows,trim,reach):
    fractions={}
    for name,start,end,cross in rows:
        intervals=[]
        for a,b in trim:
            if abs(a[0]-b[0])<=PLAN_EPS or abs(a[1]-cross)>reach+PLAN_EPS:continue
            lo,hi=sorted((a[0],b[0]))
            if min(hi,end)>max(lo,start):intervals.append((max(lo,start),min(hi,end)))
        last=start;covered=0.
        for lo,hi in sorted(intervals):
            covered+=max(0.,hi-max(lo,last));last=max(last,hi)
        fractions[name]=covered/(end-start)
    return fractions


def _rp_safe(path,service,obstacles,bounds):
    geometry=_rp_geometry(path,service["w"],service["h"],service["r"])
    if geometry is None:return None
    straight,elbows,boxes,length=geometry
    if any(box[0]<bounds[0]-PLAN_EPS or box[1]<bounds[1]-PLAN_EPS or
           box[3]>bounds[2]+PLAN_EPS or box[4]>bounds[3]+PLAN_EPS for box in boxes):return None
    lowest=math.inf
    cache=service["_clearance_cache"]
    for b in boxes:
        if b not in cache:
            margin=math.inf
            for ob,gap in obstacles:
                x=max(b[0]-ob[3],ob[0]-b[3])-gap
                if x>=margin:continue
                y=max(b[1]-ob[4],ob[1]-b[4])-gap
                if y>=margin:continue
                z=max(b[2]-ob[5],ob[2]-b[5])-gap
                margin=min(margin,max(x,y,z))
                if margin<-PLAN_EPS:break
            cache[b]=margin
        if cache[b]<-PLAN_EPS:return None
        lowest=min(lowest,cache[b])
    # Immediate pieces of the same bend share tangent faces. Disjoint legs
    # must stay apart; a narrow S-bend is rejected conservatively.
    for i,b in enumerate(boxes):
        for other in boxes[:max(0,i-2)]:
            if _rp_gap(b,other)<-PLAN_EPS:return None
    return geometry,lowest


def _rp_groups(rows,reach,limit=10):
    rows=sorted(rows,key=lambda r:r[3])
    partial=[[]]
    for r in rows:
        nxt=[]
        for groups in partial:
            if groups and r[3]-groups[-1][0][3]<=2*reach+PLAN_EPS:
                nxt.append(groups[:-1]+[groups[-1]+[r]])
            nxt.append(groups+[[r]])
        partial=sorted(nxt,key=lambda g:(len(g),max(map(len,g))))[:limit]
    return partial


def _rp_headers(group,svc,z,bounds,obstacles):
    reach,f,r=svc["reach"],svc["fraction"],svc["r"]
    lower=max(bounds[1]+svc["w"]/2,max(a[3]-reach for a in group))
    upper=min(bounds[3]-svc["w"]/2,min(a[3]+reach for a in group))
    if lower>upper+PLAN_EPS:return []
    # Exact feasible interval for each run start when a single lane serves the group.
    left_max=min(b-(b-a)*f for _,a,b,_ in group)
    right_min=max(a+(b-a)*f for _,a,b,_ in group)
    length=max(right_min-left_max,max((b-a)*f for _,a,b,_ in group))
    left_min=right_min-length
    entry=svc["entry"]
    xs=_rp_unique([_rp_clip(entry[0],left_min,left_max),left_min,left_max,(left_min+left_max)/2])
    mid=(lower+upper)/2
    ys=[mid,_rp_clip(entry[1],lower,upper),lower,upper]+[_rp_clip(row[3],lower,upper) for row in group]
    for box,_ in svc["targets"].values():
        d=len(box)//2;ys.append(_rp_clip((box[1]+box[d+1])/2,lower,upper))
    # A blocked common midpoint can be replaced by a lane tangent to a real keepout.
    for box,margin in obstacles:
        if box[2]-margin-svc["h"]/2<=z<=box[5]+margin+svc["h"]/2:
            ys.extend(y for y in (box[1]-margin-svc["w"]/2,box[4]+margin+svc["w"]/2) if lower<=y<=upper)
    for box,radius in svc["targets"].values():
        d=len(box)//2
        xs.extend([_rp_clip(box[0]-radius-length,left_min,left_max), _rp_clip(box[d]+radius,left_min,left_max)])
    occupied=svc.get("footprints",{})
    if occupied:
        from row_occupancy import occupied_needed_end
        xs.extend(a for _,a,b,_ in group)
        for name,a,b,_ in group:
            spans=occupied[name]
            # Symmetric right-biased start with enough equipment remaining.
            reverse=occupied_needed_end([(-hi,-lo) for lo,hi in spans],-max(b,max(hi for _,hi in spans)),f)
            if reverse is not None:xs.append(-reverse)
    xs=_rp_unique(xs)
    headers=[]
    for y in sorted(_rp_unique(ys),key=lambda k:abs(k-mid))[:12]:
        for x in xs:
            needed_length=length
            if occupied:
                right=[]
                for row_id,row_x,row_end,_ in group:
                    required=occupied_needed_end(occupied[row_id],x,f)
                    nominal=max(x,row_x)+(row_end-row_x)*f
                    if required is None or nominal>row_end+PLAN_EPS:break
                    right.append(max(required,nominal))
                if len(right)!=len(group):continue
                needed_length=max(right)-x
            for pad in _rp_unique([r,0.]):
                # Guard coverage even if both ends become trimmed bend tangencies.
                lo=max(bounds[0],x-pad);hi=min(bounds[2],x+needed_length+pad)
                if hi-lo<needed_length-PLAN_EPS:continue
                a,b=(lo,y,z),(hi,y,z)
                box=_rp_segbox(a,b,svc["w"],svc["h"])
                if all(_rp_gap(box,ob)>=gap-PLAN_EPS for ob,gap in obstacles):
                    headers.extend([(a,b),(b,a)])
    return _rp_unique(headers)


def _rp_doglegs(a,b,obstacles,svc,bounds):
    z=b[2];x,y=a[:2];u,v=b[:2]
    if abs(a[2]-z)>PLAN_EPS: raise ValueError("connector must stay on its selected tier")
    yield [a,(u,y,z),b]
    yield [a,(x,v,z),b]
    # Alternative lanes follow the nearest obstacle faces or a reserved bend tangency.
    xs=[x+svc["r"],x-svc["r"],u+svc["r"],u-svc["r"]];ys=[y+svc["r"],y-svc["r"],v+svc["r"],v-svc["r"]]
    for box,g in obstacles:
        if box[2]-g-svc["h"]/2<=z<=box[5]+g+svc["h"]/2 and box[0]<=max(x,u)+svc["r"]+g and box[3]>=min(x,u)-svc["r"]-g and box[1]<=max(y,v)+svc["r"]+g and box[4]>=min(y,v)-svc["r"]-g:
            offset=g+svc["w"]/2+svc["r"]
            xs.extend([box[0]-offset,box[3]+offset]);ys.extend([box[1]-offset,box[4]+offset])
    for k in sorted(_rp_unique(xs),key=lambda c:abs(x-c)+abs(u-c))[:8]:
        if bounds[0]<=k<=bounds[2]:yield [a,(k,y,z),(k,v,z),b]
    for k in sorted(_rp_unique(ys),key=lambda c:abs(y-c)+abs(v-c))[:8]:
        if bounds[1]<=k<=bounds[3]:yield [a,(x,k,z),(u,k,z),b]


def _rp_fixed_extend(path,member,svc,bounds,obstacles):
    a=path[-1]; b=member[0]
    seen=set(); direct=False
    for idx,con in enumerate(_rp_doglegs(a,b,obstacles,svc,bounds)):
        if idx>=2 and direct:break
        new=_rp_simplify(path+con[1:]+list(member[1:]))
        key=tuple(new)
        if len(new)<2 or key in seen:continue
        seen.add(key)
        safe=_rp_safe(new,svc,obstacles,bounds)
        if safe:
            if idx<2:direct=True
            yield safe[0][3],new
            # A direct Manhattan connector reaches the L1 lower bound.
            if idx<2:continue
            break



def _rp_extend(path,member,svc,bounds,obstacles):
    yield from _rp_fixed_extend(path,member,svc,bounds,obstacles)
    if len(path)<2 or len(member)!=2 or abs(path[-2][1]-path[-1][1])>PLAN_EPS:return
    a,b=member;x=path[-1][0]
    if abs(a[0]-x)<PLAN_EPS or (b[0]-a[0])*(b[0]-x)<=0:return
    # A switchback may extend a lane to share the same turning station.
    # This removes two unconstructibly short offset bends at differing row extents.
    if abs(b[0]-x)>=abs(b[0]-a[0])-2*svc["r"]:
        yield from _rp_fixed_extend(path,((x,a[1],a[2]),b),svc,bounds,obstacles)
    old=path[-2];end=path[-1]
    if (end[0]-old[0])*(a[0]-old[0])>0 and abs(a[0]-old[0])>=abs(end[0]-old[0])-2*svc["r"]:
        changed=path[:-1]+[(a[0],end[1],end[2])]
        yield from _rp_fixed_extend(changed,member,svc,bounds,obstacles)


def _rp_terminal_candidates(point,box,reach,z):
    """Inside the closed reach region; an actual terminal box is never treated as a passage."""
    d=len(box)//2
    dz=max(0.,box[2]-z,z-box[5]) if d==3 else 0.
    if dz>reach+PLAN_EPS:return []
    radius=math.sqrt(max(0.,reach*reach-dz*dz))
    x,y=point[:2]
    q=(_rp_clip(x,box[0],box[d]),_rp_clip(y,box[1],box[d+1]))
    delta=(x-q[0],y-q[1]);dist=math.hypot(*delta)
    candidates=[]
    if dist>0:candidates.append((q[0]+delta[0]*min(1.,radius/dist),q[1]+delta[1]*min(1.,radius/dist),z))
    candidates.extend([(box[0]-radius,q[1],z),(box[d]+radius,q[1],z),
                       (q[0],box[1]-radius,z),(q[0],box[d+1]+radius,z)])
    return _rp_unique(candidates)


def _rp_finish(path,svc,bounds,obstacles,rows):
    pending=dict(svc["targets"]);z=path[-1][2]
    for _ in range(len(pending)+1):
        safe=_rp_safe(path,svc,obstacles,bounds)
        if not safe:return None
        (straight,bends,boxes,length),gap=safe
        pending={name:(box,r) for name,(box,r) in pending.items() if min(_rp_dist(s,box) for s in straight)>r+PLAN_EPS}
        if not pending:
            fractions=_rp_coverage(rows,straight,svc["reach"])
            if min(fractions.values(),default=1.)+1e-9<svc["fraction"]:return None
            if svc.get("footprints"):
                from row_occupancy import occupied_cover
                actual=occupied_cover(rows,straight,svc["reach"],svc["footprints"])
                if any(min(z["width_fraction"],z["device_fraction"])+1e-7<svc["fraction"] for z in actual.values()):return None
            terminals={name:min(_rp_dist(s,box) for s in straight) for name,(box,r) in svc["targets"].items()}
            return {"path":path,"straight":straight,"elbows":bends,"boxes":boxes,"length":length,
                    "row_coverage":fractions,"terminal_gaps":terminals,"margin":gap,"level":z}
        _,box,r=min(((_rp_dist((path[-1],path[-1]),b),b,r) for b,r in pending.values()),key=lambda k:k[0])
        best=None
        for endpoint in _rp_terminal_candidates(path[-1],box,r,z):
            if _rp_length(endpoint,path[-1])<PLAN_EPS:continue
            for length,new in _rp_extend(path,[endpoint],svc,bounds,obstacles):
                geom=_rp_geometry(new,svc["w"],svc["h"],svc["r"])
                if not geom or min(_rp_dist(s,box) for s in geom[0])>r+PLAN_EPS:continue
                if best is None or length<best[0]:best=(length,new)
        if best is None:return None
        path=best[1]
    return None


def _rp_terminal_bands(exterior,svc,z,bounds,obstacles):
    """Group required outlying terminals into additional sweep lanes in reachable disks."""
    bands=[]
    for box,radius in exterior:
        d=len(box)//2
        dz=0 if d==2 else max(0.,box[2]-z,z-box[5])
        if dz>radius:return []
        reach=math.sqrt(max(0.,radius**2-dz**2))
        bands.append((box[1]-reach,box[d+1]+reach,box,reach))
    groups=[]
    for lo,hi,box,r in sorted(bands,key=lambda item:item[1]):
        if groups and max(lo,groups[-1][0])<=min(hi,groups[-1][1]):
            group=groups[-1];group[0]=max(lo,group[0]);group[1]=min(hi,group[1]);group[2].append((box,r))
        else:groups.append([lo,hi,[(box,r)]])
    extra=[]
    for bottom,top,terminals in groups:
        lower=max(bottom,bounds[1]+svc["w"]/2);upper=min(top,bounds[3]-svc["w"]/2)
        if lower>upper:return []
        center=sum((box[1]+box[len(box)//2+1])/2 for box,_ in terminals)/len(terminals)
        lanes=_rp_unique([_rp_clip(center,lower,upper),(lower+upper)/2,lower,upper,
                          _rp_clip(svc["entry"][1],lower,upper),(3*lower+upper)/4,(lower+3*upper)/4])
        candidates=[]
        for y in lanes:
            xbands=[]
            for box,r in terminals:
                d=len(box)//2;dy=max(0.,box[1]-y,y-box[d+1])
                slack=math.sqrt(max(0.,r*r-dy*dy))
                xbands.append((box[0]-slack,box[d]+slack))
            l=min(x[1] for x in xbands);h=max(x[0] for x in xbands)
            if h<=l:
                middle=_rp_clip(svc["entry"][0],h,l);l,h=middle-svc["r"],middle+svc["r"]
            for pad in _rp_unique([svc["r"],0.]):
                a=(max(bounds[0],l-pad),y,z);b=(min(bounds[2],h+pad),y,z)
                if a[0]>=b[0]-PLAN_EPS:continue
                vol=_rp_segbox(a,b,svc["w"],svc["h"])
                if all(_rp_gap(vol,ob)>=margin-PLAN_EPS for ob,margin in obstacles):
                    candidates.extend([(a,b),(b,a)])
        if not candidates:return []
        extra.append(((lower+upper)/2,_rp_unique(candidates)))
    return extra


def _rp_service(svc,rows,bounds,obstacles,beam_width,deadline):
    best=None
    for z in svc["levels"]:
        xy=svc["entry"][:2]
        start=[(*xy,z)]
        if len(svc["entry"])==3 and abs(svc["entry"][2]-z)>PLAN_EPS:start.insert(0,svc["entry"])
        relevant=[(b,g) for b,g in obstacles if len(start)>1 or
                  b[2]-g-svc["h"]/2<=z+PLAN_EPS and b[5]+g+svc["h"]/2>=z-PLAN_EPS]
        svc["_clearance_cache"]={}
        # Cache group membership, since neighboring partitions share their lanes.
        cache={}
        def headers(group):
            key=tuple(r[0] for r in group)
            if key not in cache:cache[key]=_rp_headers(group,svc,z,bounds,relevant)
            return cache[key]
        for groups in _rp_groups(rows,svc["reach"]):
            if time.monotonic()>=deadline:return best
            hs=[headers(g) for g in groups]
            if not hs or any(not h for h in hs):continue
            starts=[(0.,start)]
            # Try visiting a terminal near the inlet first if none of the available
            # row lanes can reach it. This can avoid a long return after the final row.
            possible=[seg for group in hs for seg in group]
            exterior=[(box,radius) for box,radius in svc["targets"].values()
                      if all(_rp_dist(seg,box)>radius+PLAN_EPS for seg in possible)]
            ys=[sum(r[3] for r in g)/len(g) for g in groups]
            required_groups=list(groups)
            supplements=_rp_terminal_bands(exterior,svc,z,bounds,relevant)
            if supplements:
                arranged=sorted(list(zip(ys,hs,required_groups))+[(y,h,[]) for y,h in supplements],key=lambda q:q[0])
                ys=[v[0] for v in arranged];hs=[v[1] for v in arranged];required_groups=[v[2] for v in arranged]
            for box,radius in sorted(exterior,key=lambda v:_rp_dist((start[-1],start[-1]),v[0]))[:3]:
                paths=[]
                for dest in _rp_terminal_candidates(start[-1],box,radius,z):
                    paths.extend(_rp_extend(start,[dest],svc,bounds,relevant))
                if paths:starts.append(min(paths,key=lambda t:t[0]))
            target_cache={}
            def remaining_distance(legs):
                if not svc["targets"]:return 0.
                target_rows=svc["targets"].values()
                all_gaps=[]
                for a,b in legs:
                    key=tuple(sorted((a,b)))
                    if key not in target_cache:
                        target_cache[key]=tuple(max(0.,_rp_dist((a,b),box)-radius) for box,radius in target_rows)
                    all_gaps.append(target_cache[key])
                return max((min(gaps) for gaps in zip(*all_gaps)),default=0.)
            orders=[list(range(len(hs))),list(reversed(range(len(hs))))]
            nearest=min(range(len(hs)),key=lambda k:abs(ys[k]-xy[1]))
            orders.extend([list(range(nearest,-1,-1))+list(range(nearest+1,len(hs))),
                           list(range(nearest,len(hs)))+list(range(nearest-1,-1,-1))])
            for order in _rp_unique([tuple(g) for g in orders]):
                beam=starts.copy()
                required_rows=[]
                for step,ix in enumerate(order):
                    required_rows+=required_groups[ix]
                    paths={}
                    for cost,path in beam:
                        if time.monotonic()>=deadline:return best
                        candidates=hs[ix]
                        ranked=sorted(candidates,key=lambda m: _rp_length(path[-1],m[0])+_rp_length(*m))
                        # Keep both short approaches and lanes serving otherwise distant terminals.
                        diverse=sorted(candidates,key=lambda m: remaining_distance([m])+0.35*_rp_length(path[-1],m[0]))[:8]
                        longest=max((_rp_length(*k) for k in candidates),default=0.)
                        padded=sorted((h for h in candidates if _rp_length(*h)>=longest-PLAN_EPS),
                                      key=lambda h:_rp_length(path[-1],h[0]))[:8]
                        for member in _rp_unique(ranked[:20]+diverse+padded):
                            for length,new in _rp_extend(path,member,svc,bounds,relevant):
                                if best is not None and length>best["length"]+2*svc["r"]:continue
                                # Preserve already commissioned row intervals while exploring later lanes.
                                # Reserve the free end's tangent before picking the shortest beam states.
                                straights=_rp_geometry(new,svc["w"],svc["h"],svc["r"])[0]
                                if step+1<len(order):
                                    aa,bb=straights[-1];distance=_rp_length(aa,bb)
                                    if distance>svc["r"]:
                                        bb=tuple(b-(b-a)*svc["r"]/distance for a,b in zip(aa,bb))
                                        straights=straights[:-1]+[(aa,bb)]
                                coverage=_rp_coverage(required_rows,straights,svc["reach"])
                                if any(frac+1e-9<svc["fraction"] for frac in coverage.values()):continue
                                key=(new[-1],new[-2])
                                if key not in paths or length<paths[key][0]:paths[key]=(length,new)
                    beam=sorted(paths.values(),key=lambda t:t[0]+0.7*remaining_distance(list(zip(t[1],t[1][1:]))))[:beam_width]
                    if not beam:break
                for _,path in beam:
                    result=_rp_finish(path,svc,bounds,relevant,rows)
                    if result and (best is None or result["length"]<best["length"]):best=result
            # An obstacle-free minimal grouping has covered this tier. Try a finer
            # partition only if more lanes are necessary to find a feasible route.
            if best is not None:break
    return best

def _rp_num(x,field):
    if isinstance(x,bool) or not isinstance(x,(int,float)) or not math.isfinite(x):raise ValueError("invalid "+field)
    return float(x)


def _rp_parse(scene):
    unit=scene["unit"]
    if unit not in ("mm","m"):raise ValueError("unit must be mm or m")
    factor={"mm":1.,"m":1000.}[unit]
    axis=scene["axis"]
    if axis not in ("x","y"):raise ValueError("axis must be x or y")
    def coordinates(p):
        if len(p) not in (2,3):raise ValueError("expected plan or spatial coordinates")
        x,y=(_rp_num(v,"coordinate")*factor for v in p[:2])
        return ((x,y) if axis=="x" else (y,x))+tuple(_rp_num(v,"elevation")*factor for v in p[2:])
    def box(raw,dim):
        if len(raw)!=dim*2:raise ValueError("invalid box")
        lo,hi=coordinates(raw[:dim]),coordinates(raw[dim:])
        if any(a>b for a,b in zip(lo,hi)):raise ValueError("box endpoints reversed")
        return lo+hi
    limits=box(scene["bounds"],2)
    if limits[0]>=limits[2] or limits[1]>=limits[3]:raise ValueError("room bounds must have positive width and length")
    rows=[(r["id"],_rp_num(r["start"],"start")*factor,_rp_num(r["end"],"end")*factor,_rp_num(r["cross"],"cross")*factor) for r in scene["rows"]]
    if not 1<=len(rows)<=32 or len({r[0] for r in rows})!=len(rows) or any(r[2]<=r[1] for r in rows):raise ValueError("provide 1?32 distinct parallel row spans of positive length")
    obs=[]
    for row in scene.get("obstacles",[]):
        clearance=_rp_num(row.get("clearance",0),"obstacle clearance")*factor
        if clearance<0:raise ValueError("negative obstacle clearance")
        obs.append((box(row["box"],3),clearance,set(row.get("services",[]))))
    services=[]
    for s in scene["services"]:
        levels=_rp_unique([_rp_num(z,"allowed elevation")*factor for z in s["levels"]])
        required={"name":s["name"],"w":_rp_num(s["width"],"section width")*factor,
                  "h":_rp_num(s["height"],"section height")*factor,"r":_rp_num(s["bend_radius"],"bend radius")*factor,
                  "reach":_rp_num(s["row_reach"],"row reach")*factor,"fraction":_rp_num(s["row_fraction"],"coverage fraction"),
                  "entry":coordinates(s["entry"]),"levels":levels,"targets":{},
                  "weight":_rp_num(s.get("weight",1.),"unit length weighting"),
                  "footprints":scene.get("_measured_footprints_mm",{})}
        if not levels or len(levels)>12 or not required["name"] or min(required["w"],required["h"],required["weight"])<=0 or required["reach"]<0:
            raise ValueError("invalid service dimensions, weight or permitted elevations")
        if required["r"]<=max(required["w"],required["h"])/2 or not 0<required["fraction"]<=1:
            raise ValueError("each service needs realizable bend radius and coverage in (0,1]")
        for t in s.get("terminals",[]):
            raw=t["box"];dim=len(raw)//2;radius=_rp_num(t["reach"],"terminal reach")*factor
            if dim not in (2,3) or radius<0 or t["id"] in required["targets"]:raise ValueError("invalid terminal")
            required["targets"][t["id"]]=(box(raw,dim),radius)
        services.append(required)
    labels={s["name"] for s in services}
    if len(labels)!=len(services) or not 1<=len(services)<=8:raise ValueError("provide 1?8 distinct services")
    separations={}
    for rule in scene.get("separations",[]):
        key=frozenset(rule["services"])
        val=_rp_num(rule["minimum"],"separation")*factor
        if len(key)!=2 or not key<=labels or val<0:raise ValueError("invalid pair separation")
        separations[key]=val
    return axis,limits,rows,obs,services,separations


def plan_service_networks(scene,beam_width=6,max_seconds=50):
    """Return one continuous, tangent-constructible path per service; no IFC or source files are read.

    The result measures straight-run row coverage and terminal approach, includes
    true inlet coordinates, and checks boxes enclosing every straight and elbow
    against the declared keepouts, other planned services, room edges and itself.
    The same-tier connector search is bounded. Failure is not proof of infeasibility.
    """
    _rp_corner.cache_clear()
    _rp_geometry_cached.cache_clear()
    try:
        axis,bounds,rows,obs,services,separations=_rp_parse(scene)
        if type(beam_width) is not int or not 1<=beam_width<=32:raise ValueError("beam_width must be 1?32")
        index=list(range(len(services)))
        orders=[tuple(index),tuple(sorted(index,key=lambda i:(-len(services[i]["targets"]),len(services[i]["levels"])))),
                tuple(reversed(index))]
        if not 0<max_seconds<=180:raise ValueError("max_seconds must be within (0,180]")
        deadline=time.monotonic()+max_seconds
        best=None;blocked=set()
        for order in _rp_unique(orders):
            if time.monotonic()>=deadline:break
            paths={};total=0.
            for i in order:
                s=services[i]; name=s["name"]
                obstacles=[(box,margin) for box,margin,allow in obs if not allow or name in allow]
                for previous,route in paths.items():
                    sep=separations.get(frozenset((previous,name)),0.)
                    obstacles.extend((b,sep) for b in route["boxes"])
                # Allocate time across remaining services, preserving an already feasible tier.
                remaining=len(order)-len(paths)
                service_deadline=time.monotonic()+max(0.,deadline-time.monotonic())/remaining
                result=_rp_service(s,rows,bounds,obstacles,beam_width,service_deadline)
                if result is None:
                    blocked.add(name);break
                paths[name]=result;total+=s["weight"]*result["length"]
            if len(paths)==len(services) and (best is None or total<best[0]):best=(total,paths)
        if best is None:return {"status":"no_plan","detail":"no feasible network in bounded candidates","blocked_services":sorted(blocked),"time_limit_reached":time.monotonic()>=deadline}
        total,paths=best
        def xyz(p):return list(p if axis=="x" else (p[1],p[0],p[2]))
        result={}
        # Recompute minimum L-infinity box clearances for every service pair in the chosen solution.
        pair_clearances=[]
        for a,b in itertools.combinations(paths,2):
            actual=min(_rp_gap(x,y) for x in paths[a]["boxes"] for y in paths[b]["boxes"])
            required=separations.get(frozenset((a,b)),0.)
            pair_clearances.append({"services":[a,b],"minimum_box_gap_mm":actual,"required_mm":required})
        for s in services:
            route=paths[s["name"]]
            static=[(box,gap) for box,gap,names in obs if not names or s["name"] in names]
            static_margin=min((_rp_gap(x,y)-gap for x in route["boxes"] for y,gap in static),default=None)
            segments=[{"index":i,"start_mm":xyz(a),"end_mm":xyz(b),"length_mm":_rp_length(a,b)}
                      for i,(a,b) in enumerate(route["straight"])]
            elbows=[{"between":[i,i+1],"corner_mm":xyz(p),"tangencies_mm":[xyz(start),xyz(end)],
                     "arc_mid_mm":xyz(mid),"radius_mm":s["r"]} for i,(p,start,mid,end) in enumerate(route["elbows"])]
            result[s["name"]]={"level_mm":route["level"],"entry_mm":xyz(route["path"][0]),
                "polyline_mm":[xyz(p) for p in route["path"]],"segments":segments,"elbows":elbows,
                "end_ports_mm":[xyz(route["straight"][0][0]),xyz(route["straight"][-1][1])],
                "measured_length_mm":route["length"],"row_coverage":route["row_coverage"],
                "terminal_gap_mm":route["terminal_gaps"],
                "minimum_static_obstacle_margin_mm":static_margin}
        return {"status":"planned","units":"mm","weighted_length_mm":total,
                "total_length_mm":sum(x["length"] for x in paths.values()),"services":result,"pair_clearances":pair_clearances}
    except (ValueError, KeyError, TypeError) as error:
        return {"status":"invalid","detail":str(error)}
