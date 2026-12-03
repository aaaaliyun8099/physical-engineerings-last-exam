"""Source-cited elevation bands for joint routing of physically distinct services."""
import copy
import itertools
import math


def _tier_number(v):
    if type(v) not in (int,float) or not math.isfinite(v):raise ValueError("tier values must be finite numbers")
    return float(v)


def _tier_source(obj):
    s=obj.get("source")
    if not isinstance(s,str) or not s.strip():raise ValueError("cite the original drawing/brief for each tier constraint")


def tier_options(scene, frozen=None, limit=4):
    """Enumerate physically separated candidates for common feeds, prior to costly IFC checks.

    All dimensional inputs are expressed in scene.unit. Bands describe OUTER
    envelope boundaries. Obstacles, fixed source Z, required clearances and
    every terminal constraint remain in each plan. Ranking of complete designs
    is still based on read-back solids+ports and true arc/tangent length.
    """
    rules=scene.get("tier_policy")
    if not rules:return [("declared",scene)]
    _tier_source(rules)
    base=copy.deepcopy(scene);base.pop("tier_policy")
    services=base["services"]; n=len(services)
    if not 1<=n<=8:raise ValueError("tier scheduling supports one to eight services")
    names=[s["name"] for s in services]
    if len(set(names))!=n or set(names)!=set(rules["services"]):raise ValueError("tier policy must cover all named services")
    bands=rules["bands"]
    if not isinstance(bands,dict) or not 1<=len(bands)<=8:raise ValueError("invalid elevation bands")
    for k,v in bands.items():
        _tier_source(v)
        if _tier_number(v["top"])<=_tier_number(v["bottom"]):raise ValueError("band top must exceed bottom")
    clearance={}
    for x in base.get("separations",[]):
        a,b=x["services"];key=frozenset((a,b))
        clearance[key]=max(clearance.get(key,0),_tier_number(x["minimum"]))
    extra=[]
    for rule in rules.get("band_separations",[]):
        _tier_source(rule)
        a,b=rule["services"];v=_tier_number(rule["minimum"])
        if a==b or a not in names or b not in names or v<0 or rule["band"] not in bands:raise ValueError("bad band separation")
        extra.append((frozenset((a,b)),rule["band"],v))
    access={}
    for rule in rules.get("clear_below_services",[]):
        _tier_source(rule)
        name=rule["service"];band=rule["band"];v=_tier_number(rule["minimum"])
        if name not in names or band not in bands or v<0:raise ValueError("invalid service access zone")
        access[name,band]=max(v,access.get((name,band),0))
    options=[]
    unit_factor={"m":1000.,"mm":1.}[base["unit"]]
    frozen_services=frozen.get("services",{}) if frozen else {}
    for svc in services:
        name=svc["name"];spec=rules["services"][name];_tier_source(spec)
        free=spec.get("entry_z","preserve")
        if free not in ("preserve","source_xy_only"):raise ValueError("invalid entry elevation policy")
        if name in frozen_services:
            pt=[_tier_number(x)/unit_factor for x in frozen_services[name]["point_mm"]]
            orig=svc["entry"];svc["entry"]=pt if len(pt)==3 or free=="source_xy_only" or len(orig)==2 else pt+[orig[2]]
        elif free=="source_xy_only" and len(svc["entry"])==3:
            raise ValueError("a frozen XY-only source is required to release a fixed inlet Z")
        choices=[];h=_tier_number(svc["height"])
        if h<=0:raise ValueError("service height must be positive")
        for item in spec["allowed"]:
            band=item["band"]
            b=bands[band]
            cb=_tier_number(item.get("clear_below",0));ct=_tier_number(item.get("clear_above",0))
            if min(cb,ct)<0:raise ValueError("negative band clearance")
            lo=b["bottom"]+max(cb,access.get((name,band),0))+h/2;hi=b["top"]-ct-h/2
            # A fully 3D entry may use a modeled riser to another tier. Its
            # actual position remains fixed in the scene and is audited.
            if hi>=lo:choices.append((band,lo,hi))
        if not choices:return []
        options.append(choices)
    assignments=math.prod(map(len,options))
    if assignments>256:raise ValueError("too many cross-service band assignments; narrow the sourced options")
    active={}
    target_hints={}
    for svc in services:
        name=svc["name"]
        static=base.get("obstacles",[])
        active[name]=[o for o in static if not o.get("services") or name in o["services"]]
        target_hints[name]=svc.get("terminals",[])
    picks={}
    for selection in itertools.product(*options):
        band_lo=[o[1] for o in selection]; band_hi=[o[2] for o in selection]
        names_of_bands=tuple(o[0] for o in selection)
        widths=[float(s["height"]) for s in services]
        sep=dict(clearance)
        for pair,zone,val in extra:
            a,b=(names.index(x) for x in pair)
            if names_of_bands[a]==names_of_bands[b]==zone:sep[pair]=max(sep.get(pair,0.),val)
        need={}
        for i,j in itertools.combinations(range(n),2):
            if services[i]["entry"][:2]!=services[j]["entry"][:2]:continue
            need[i,j]=need[j,i]=(widths[i]+widths[j])/2+sep.get(frozenset((names[i],names[j])),0)
        # Max-plus earliest and latest placements give a centered physically
        # buildable stack for each ordering (including real outside dimensions).
        order_limit=max(2,min(48,4096//max(1,assignments)))
        order0=sorted(range(n),key=lambda i:(band_lo[i],band_hi[i],names[i]))
        orders=itertools.chain([tuple(reversed(order0))],itertools.islice(itertools.permutations(order0),order_limit))
        for order in orders:
            lo=band_lo.copy();hi=band_hi.copy()
            physical_need=dict(need);physical_sep=dict(sep)
            for pos,j in enumerate(order):
                for i in order[:pos]:
                    if names_of_bands[i]!=names_of_bands[j]:continue
                    below=access.get((names[j],names_of_bands[j]),0)
                    if below:
                        pair=frozenset((names[i],names[j]))
                        physical_sep[pair]=max(physical_sep.get(pair,0),below)
                        physical_need[i,j]=physical_need[j,i]=max(physical_need.get((i,j),0),(widths[i]+widths[j])/2+below)
            def packing(margin):
                low=[x+margin for x in band_lo]; high=[x-margin for x in band_hi]
                for pos,j in enumerate(order):
                    for i in order[:pos]:
                        if (i,j) in physical_need:
                            low[j]=max(low[j],low[i]+physical_need[i,j]+margin)
                for pos in range(n-1,-1,-1):
                    i=order[pos]
                    for j in order[pos+1:]:
                        if (i,j) in physical_need:
                            high[i]=min(high[i],high[j]-physical_need[i,j]-margin)
                return low,high
            lo,hi=packing(0)
            if any(a>b+1e-8 for a,b in zip(lo,hi)):continue
            # Allocate spare vertical space across *internal* joints and outer
            # faces. Centering a tightly packed stack only at its extremes can
            # leave all adjacent full-width envelopes in continuous contact.
            lower,upper=0.,min((b-a)/2 for a,b in zip(band_lo,band_hi))
            for _ in range(16):
                trial=(lower+upper)/2;left,right=packing(trial)
                if all(a<=b for a,b in zip(left,right)):lower=trial
                else:upper=trial
            lo,hi=packing(lower)
            z=tuple((a+b)/2 for a,b in zip(lo,hi))
            # Reject impossible 3D terminal heights even in an unobstructed plan.
            if any(len(t["box"])==6 and max(0,t["box"][2]-z[i],z[i]-t["box"][5])>t["reach"]+1e-8
                   for i,name in enumerate(names) for t in target_hints[name]):continue
            # Prefer tiers with less horizontal footprint blocked by actual
            # keepouts. This prioritizes search only; it never assigns a score.
            congestion=0.
            for i,name in enumerate(names):
                h=widths[i]/2
                for ob in active[name]:
                    box=ob["box"];gap=float(ob.get("clearance",0))
                    if box[2]-gap-h<z[i]<box[5]+gap+h:
                        congestion+=(box[3]-box[0]+2*gap)*(box[4]-box[1]+2*gap)
            slack=lower
            key=(congestion,-slack,tuple(round(x,7) for x in z))
            item=(key,z,names_of_bands,physical_sep)
            existing=picks.get(names_of_bands)
            if existing is None or key<existing[0]:picks[names_of_bands]=item
    pair_pref=scene.get("paired_corridors",[])
    def ordering(choice):
        _,_,assigned,_=choice
        # This is a search preference, not a fabricated fitting/support claim.
        penalties=0
        for rule in pair_pref:
            if rule.get("prefer_common_band"):
                _tier_source(rule);a,b=rule["services"]
                penalties+=assigned[names.index(a)]!=assigned[names.index(b)]
        return penalties,choice[0]
    selected=sorted(picks.values(),key=ordering)[:limit]
    out=[]
    for i,(_,zs,which,sp) in enumerate(selected):
        design=copy.deepcopy(base)
        for svc,z,band in zip(design["services"],zs,which):
            svc["levels"]=[z];svc["selected_band"]=band
        design["separations"]=[{"services":sorted(pair),"minimum":v} for pair,v in sp.items()]
        out.append((f"tier-option-{i+1}",design))
    return out



def paired_corridor_metrics(model,scene):
    """Measure overlapping straight runs and their external clearances; no inferred supports."""
    pairs=scene.get("paired_corridors",[])
    if not pairs:return {"status":"passed","pairs":[],"diagnostics":[]}
    from geometry_audit import _ga_collect
    _,items,missing,_,_=_ga_collect(model,{},True)
    if missing:return {"status":"unverified","pairs":[],"diagnostics":["unreadable physical bodies"]}
    factor={"mm":1.,"m":1000.}[scene["unit"]]
    groups={}
    for obj,lo,hi,_,_,axes in items.values():
        if not obj.is_a("IfcFlowSegment"):continue
        native={r.RelatingGroup.Name for r in obj.HasAssignments if r.is_a("IfcRelAssignsToGroup")
                and r.RelatingGroup.is_a("IfcDistributionSystem") and r.RelatingGroup.Name}
        if len(native)!=1:continue
        name=next(iter(native))
        for a,b in axes:
            d=[abs(float(x)-float(y)) for x,y in zip(a,b)]
            axis=max(range(3),key=d.__getitem__)
            if axis==2 or d[axis]<=1e-6 or any(d[k]>1e-4 for k in range(3) if k!=axis):continue
            groups.setdefault(name,[]).append((axis,min(a[axis],b[axis]),max(a[axis],b[axis]),
                                              float(a[1-axis]),float(a[2]),lo,hi))
    def union_len(intervals):
        total=0.; last=-math.inf
        for lo,hi in sorted(intervals):
            total+=max(0.,hi-max(lo,last));last=max(last,hi)
        return total
    result=[];errors=[]
    band={s["name"]:s.get("selected_band") for s in scene["services"]}
    for rule in pairs:
        _tier_source(rule);a,b=rule["services"]
        if a==b or not groups.get(a) or not groups.get(b):
            return {"status":"unverified","pairs":result,"diagnostics":["missing two distinct native route systems"]}
        layout=rule.get("layout","vertical")
        if layout not in ("horizontal","vertical"):raise ValueError("paired layout must be vertical/horizontal")
        tolerance=_tier_number(rule.get("alignment_tolerance",0))*factor+1e-5
        spacing=rule.get("max_center_spacing")
        if layout=="horizontal" and spacing is None:raise ValueError("horizontal shared corridor requires a sourced maximum center spacing")
        if spacing is not None:spacing=_tier_number(spacing)*factor
        AA,BB=groups[a],groups[b];seen_a={};seen_b={};gaps=[]
        for i,e in enumerate(AA):
            for j,f in enumerate(BB):
                axis=e[0]
                if axis!=f[0]:continue
                dxy,dz=abs(e[3]-f[3]),abs(e[4]-f[4])
                if (dxy if layout=="vertical" else dz)>tolerance:continue
                if spacing is not None and (dz if layout=="vertical" else dxy)>spacing+1e-7:continue
                start,end=max(e[1],f[1]),min(e[2],f[2])
                if end-start<=1e-5:continue
                seen_a.setdefault(i,[]).append((start,end));seen_b.setdefault(j,[]).append((start,end))
                check_axis=2 if layout=="vertical" else 1-axis
                gaps.append(float(max(e[5][check_axis]-f[6][check_axis],f[5][check_axis]-e[6][check_axis])))
        common=min(sum(union_len(r) for r in seen_a.values()),sum(union_len(r) for r in seen_b.values()))
        denominator=min(sum(v[2]-v[1] for v in AA),sum(v[2]-v[1] for v in BB));fraction=common/denominator
        minimum=min(gaps) if gaps else None
        if "minimum_shared_fraction" in rule and fraction+1e-7<_tier_number(rule["minimum_shared_fraction"]):
            errors.append(f"{a}/{b}: measured straight shared corridor fraction {fraction:.4f} below requirement")
        if "minimum_outer_gap" in rule and (minimum is None or minimum+1e-5<_tier_number(rule["minimum_outer_gap"])*factor):
            errors.append(f"{a}/{b}: measured jacket clearance {minimum} fails stated requirement")
        result.append({"services":[a,b],"layout":layout,"same_declared_band":bool(band[a] and band[a]==band[b]),
                       "common_straight_mm":float(common),"shared_fraction":float(fraction),"minimum_outer_gap_mm":minimum,
                       "actual_shared_supports_verified":False})
    return {"status":"failed" if errors else "passed","pairs":result,"diagnostics":errors}
