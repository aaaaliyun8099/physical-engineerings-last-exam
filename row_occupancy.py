"""Re-opened physical row occupancy as an additional source-declared design criterion."""
import math


def attach_row_footprints(model,scene,items=None):
    rule=scene.get("equipment_coverage")
    if not rule:return scene
    if not rule.get("source") or not isinstance(rule.get("ifc_classes"),list) or not rule["ifc_classes"]:
        raise ValueError("cite original equipment schedule and declare its IFC classes")
    tol=float(rule["max_row_offset"])
    if not math.isfinite(tol) or tol<0:raise ValueError("invalid row centre offset")
    if items is None:
        from geometry_audit import _ga_collect
        _,items,missing,_,_=_ga_collect(model,{},False)
        if missing:raise ValueError("row coverage requires measurable physical equipment")
    factor={"mm":1.,"m":1000.}[scene["unit"]]
    axis={"x":0,"y":1}[scene["axis"]];other=1-axis
    groups={r["id"]:[] for r in scene["rows"]}
    for obj,lo,hi,*_ in items.values():
        if not any(obj.is_a(c) for c in rule["ifc_classes"]):continue
        if rule.get("object_types") and getattr(obj,"ObjectType",None) not in rule["object_types"]:continue
        center=(hi[other]+lo[other])/(2*factor)
        dist=sorted((abs(center-r["cross"]),r["id"]) for r in scene["rows"])
        if not dist or dist[0][0]>tol+1e-7 or (len(dist)>1 and abs(dist[1][0]-dist[0][0])<1e-7):
            raise ValueError("could not uniquely assign every selected physical device to a declared row")
        groups[dist[0][1]].append((float(lo[axis]),float(hi[axis])))
    if any(not spans for spans in groups.values()):raise ValueError("one or more declared rows contain no matching equipment")
    return {**scene,"_measured_footprints_mm":groups}


def _occ_union(intervals):
    out=[]
    for lo,hi in sorted(intervals):
        if out and lo<=out[-1][1]+1e-8:out[-1]=(out[-1][0],max(out[-1][1],hi))
        elif hi>lo:out.append((lo,hi))
    return out


def occupied_needed_end(spans,start,fraction):
    """Shortest positive-direction header from start covering both occupied width and device count."""
    union=_occ_union(spans)
    centers=sorted((lo+hi)/2 for lo,hi in spans)
    needed=math.ceil(len(centers)*fraction-1e-9)
    eligible=[p for p in centers if p>=start-1e-7]
    if len(eligible)<needed:return None
    required=fraction*sum(hi-lo for lo,hi in union)
    for lo,hi in union:
        left=max(lo,start)
        if hi<left:continue
        if required<=hi-left+1e-7:return max(left+required,eligible[needed-1])
        required-=hi-left
    return None


def occupied_cover(rows,edges,reach,footprints):
    """Weighted physical widths + number of device center stations, using actual straight axes."""
    result={}
    for name,start,end,cross in rows:
        spans=footprints.get(name)
        if not spans:raise ValueError("missing occupied geometry for required row")
        intervals=_occ_union([(min(a[0],b[0]),max(a[0],b[0])) for a,b in edges
                              if abs(a[1]-b[1])<=1e-5 and abs(a[2]-b[2])<=1e-5
                              and abs(a[0]-b[0])>1e-5 and abs(a[1]-cross)<=reach+1e-7])
        occupied=_occ_union(spans);total=sum(hi-lo for lo,hi in occupied)
        covered=sum(max(0,min(hi,q)-max(lo,p)) for lo,hi in occupied for p,q in intervals)
        count=sum(any(p-1e-7<=(lo+hi)/2<=q+1e-7 for p,q in intervals) for lo,hi in spans)
        result[name]={"width_fraction":covered/total,"device_fraction":count/len(spans),"devices":len(spans)}
    return result



def row_deficits(rows, normalized_edges, reach, footprints, fraction):
    """Residual lengths and centres after subtracting the actual straight-run union."""
    def minus(intervals,covered):
        result=[]
        for lo,hi in _occ_union(intervals):
            start=lo
            for a,b in covered:
                if b<=start or a>=hi:continue
                if a>start:result.append((start,min(a,hi)))
                start=max(start,b)
                if start>=hi:break
            if start<hi:result.append((start,hi))
        return result
    out={}
    for name,lo,hi,cross in rows:
        covered=_occ_union([(min(a[0],b[0]),max(a[0],b[0])) for a,b in normalized_edges
                            if abs(a[1]-b[1])<=1e-5 and abs(a[2]-b[2])<=1e-5
                            and abs(a[0]-b[0])>1e-5 and abs(a[1]-cross)<=reach+1e-7])
        remaining=[]
        def add(intervals):
            total=sum(b-a for a,b in _occ_union(intervals));free=minus(intervals,covered)
            need=sum(b-a for a,b in free)-(1-fraction)*total
            if need>1e-6:remaining.append((free,need))
        add([(lo,hi)])
        centres=[];count=0
        if footprints:
            slots=footprints[name];add(slots)
            all_centres=[(a+b)/2 for a,b in slots]
            centres=[p for p in all_centres if not any(a-1e-7<=p<=b+1e-7 for a,b in covered)]
            count=max(0,math.ceil(fraction*len(slots)-1e-9)-(len(slots)-len(centres)))
        if remaining or count:out[name]=(cross,remaining,centres,count)
    return out


def shortest_extension_for_row(deficit,tip,direction):
    """Exact distance for a free header tip to fill all still-missing metrics on its row."""
    _,regions,centres,count=deficit;answers=[0.]
    if direction<0:
        tip=-tip
        regions=[([(-b,-a) for a,b in reversed(spans)],need) for spans,need in regions]
        centres=[-p for p in centres]
    for spans,need in regions:
        for a,b in spans:
            start=max(a,tip)
            if b<=start:continue
            if need<=b-start+1e-7:
                answers.append(start+need-tip);break
            need-=b-start
        else:return None
    if count:
        possible=sorted(v-tip for v in centres if v>=tip-1e-7)
        if len(possible)<count:return None
        answers.append(possible[count-1])
    return max(answers)
