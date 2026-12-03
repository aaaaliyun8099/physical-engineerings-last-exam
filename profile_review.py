"""Source-backed underground longitudinal review using the current ZIP's Segments sheet.

audit_profile(spec, input_root, package=None) accepts an existing ZIP path, or the
path named by spec["package"]. All files in "sources" resolve inside input_root.
Runtime dependencies: openpyxl, shapely, and, for PDF/CAD sources, pymupdf, ezdxf.
Units are feet for site XY/station and inches for vertical depth below local grade.
"""
import bisect
import csv
import hashlib
import io
import json
import math
import re
import sys
import zipfile
from collections import defaultdict
from pathlib import Path

from openpyxl import load_workbook
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union


def finite(value):
    n=float(value)
    if not math.isfinite(n):raise ValueError("non-finite value")
    return n


def positive(value):
    n=finite(value)
    if n<=0:raise ValueError("expected positive dimension")
    return n


def evidence(index, root):
    resolved={}
    root=Path(root).resolve()
    for name, rec in index.items():
        p=(root/rec['path']).resolve()
        if root not in p.parents or not p.is_file() or not rec.get('location'):
            raise ValueError(f"missing or unscoped source {name}")
        if hashlib.sha256(p.read_bytes()).hexdigest()!=rec['sha256']:
            raise ValueError(f"source digest mismatch: {name}")
        if 'quote' in rec:
            text=rec['quote']
            if not text.strip():raise ValueError(f"empty source excerpt {name}")
            if p.suffix.lower()=='.pdf':
                import pymupdf
                with pymupdf.open(p) as doc:
                    page=int(rec['page'])
                    if not 1<=page<=len(doc):raise ValueError("invalid PDF page")
                    content=doc[page-1].get_text()
            else:content=p.read_text(encoding='utf-8-sig')
            if ' '.join(text.split()).casefold() not in ' '.join(content.split()).casefold():
                raise ValueError(f"excerpt absent from issued source: {name}")
        resolved[name]=(p,rec)
    return resolved


def numeric_rule(v,sources):
    value=finite(v['value'])
    if value<0:raise ValueError("negative criterion")
    quote=sources[v['source']][1].get('quote','')
    numbers=re.findall(r'(?<![\d.])-?\d+(?:\.\d+)?(?![\d.])',quote)
    if not any(abs(float(n)-value)<1e-7 for n in numbers):
        raise ValueError("numeric criterion missing from cited source passage")
    return value


def route_rows(package):
    with zipfile.ZipFile(package) as z:
        names=[n for n in z.namelist() if n.lower().endswith('.xlsx')]
        if len(names)!=1:raise ValueError("expected one submitted XLSX")
        wb=load_workbook(io.BytesIO(z.read(names[0])),read_only=True,data_only=True)
        try:
            sheet=iter(wb['Segments'].values)
            headers=next(sheet);by=defaultdict(list)
            for v in sheet:
                if v[0]:
                    row=dict(zip(headers,v));by[str(row['item_id'])].append(row)
            if not by:raise ValueError("empty Segments sheet")
            return {k:sorted(v,key=lambda r:int(r['seg_no'])) for k,v in by.items()}
        finally:wb.close()


def read_utility(spec,sources):
    p=sources[spec['source']][0]
    if p.suffix.lower()!='.csv':raise ValueError("survey must be CSV")
    by=defaultdict(list)
    with p.open(encoding='utf-8-sig',newline='') as f:
        for r in csv.DictReader(f):
            data={k:r[v] for k,v in spec['columns'].items()}
            group=data['id'].strip()
            if not group:raise ValueError("blank utility identifier")
            by[group].append((data['point'],finite(data['x']),finite(data['y']),finite(data['top']),positive(data['od'])))
    if not by or any(len(v)<2 for v in by.values()):raise ValueError("incomplete utility lines")
    # Preserve the original survey order unless it explicitly defines an order key.
    if spec.get('order')=='point':
        for v in by.values():v.sort(key=lambda row:row[0])
    return by


def pavement(spec,sources):
    import ezdxf
    p=sources[spec['source']][0];doc=ezdxf.readfile(p)
    shapes=[]
    if doc.units not in (0,2):raise ValueError("CAD must use feet")
    if doc.units==0 and not spec.get('feet_source'):raise ValueError("unitless drawing needs a feet citation")
    if doc.units==0 and not sources[spec['feet_source']][1].get('quote'):raise ValueError("missing drawing feet citation")
    for obj in doc.modelspace().query('LWPOLYLINE'):
        if obj.dxf.layer!=spec['layer'] or not obj.closed:continue
        if any(abs(v[2])>1e-10 for v in obj.get_points('xyb')):raise ValueError("curved pavement boundary requires independent review")
        poly=Polygon(obj.get_points('xy'))
        if not poly.is_valid:raise ValueError("invalid paved polygon")
        shapes.append(poly)
    if not shapes:raise ValueError("no closed pavement found on declared layer")
    return unary_union(shapes)


def spline(knots,end):
    knots=[tuple(map(finite,pt)) for pt in knots]
    if len(knots)<2 or abs(knots[0][0])>1e-5 or abs(knots[-1][0]-end)>1e-4 or min(v[1] for v in knots)<=0:
        raise ValueError("center-depth knots must cover the entire submitted route")
    if any(b[0]<=a[0] for a,b in zip(knots,knots[1:])):raise ValueError("unordered center-depth knots")
    stations=[s for s,_ in knots]
    def depth(s):
        i=max(0,min(len(knots)-2,bisect.bisect_right(stations,s)-1))
        a,z=knots[i];b,zz=knots[i+1];u=(s-a)/(b-a);D=zz-z
        return z+D*u*u*(3-2*u),D*6*u*(1-u)/(12*(b-a)),D*(6-12*u)/(12*(b-a)**2)
    return depth,stations


def parts(g):
    if g.is_empty:return []
    return [part for x in g.geoms for part in parts(x)] if hasattr(g,'geoms') else [g]


def review_one(item,rows,profile,definitions,sources,utility,paving,limits):
    sections=[];vertices=[];edges=[];s=0.;issues=[];pending=[];hits=[];cover=[]
    for row in rows:
        method=str(row['method']).upper();definition=definitions.get(method)
        if not isinstance(definition,dict):raise ValueError(f"{method}: missing underground method definition")
        kind=definition['kind']
        if kind not in ('encased','bore'):raise ValueError(f"{kind}: vertical geometry unavailable")
        duct_key=format(positive(row['duct_size_in']),'g')
        od=numeric_rule(definition['outside_diameter_in'][duct_key],sources)
        nc,nr=map(positive,[row['duct_cols'],row['duct_rows']])
        if nc!=int(nc) or nr!=int(nr) or od<=0:raise ValueError("invalid conduit dimensions")
        gap=numeric_rule(definition['inside_spacing_in'],sources) if kind=='encased' else 0.
        edge=numeric_rule(definition['outside_encasement_in'],sources) if kind=='encased' else 0.
        w=od*nc+gap*(nc-1)+2*edge;h=od*nr+gap*(nr-1)+2*edge
        pts=[tuple(map(finite,x.split(','))) for x in str(row['route']).split(';')]
        if len(pts)<2 or any(len(p)!=2 for p in pts):raise ValueError("invalid route")
        if vertices and math.dist(vertices[-1],pts[0])>1e-5:raise ValueError("noncontiguous chain")
        first=s
        for a,b in zip(pts,pts[1:]):
            line=LineString([a,b]);length=line.length
            if length<=1e-9:raise ValueError("zero-length edge")
            edges.append((s,line,len(sections)));s+=length
        vertices+=pts if not vertices else pts[1:]
        sections.append(dict(a=first,b=s,method=kind,h=h,w=w,od=od,n=int(nc*nr),seg=row['seg_no'],declared=finite(row['cover_in'])))
    depth,knots=spline(profile['knots_ft_center_in'],s)
    for i,q in enumerate(sections):
        if q['method']!='bore':continue
        l=r=i
        while l>0 and sections[l-1]['method']=='bore':l-=1
        while r+1<len(sections) and sections[r+1]['method']=='bore':r+=1
        q['bore_start'],q['bore_end']=sections[l]['a'],sections[r]['b']
    # Vertical levels are design proposals. Each needs an accountable current-design datum.
    if not profile.get('datum') or profile.get('datum_source') not in sources:raise ValueError("missing grade datum/source")
    if len({row['seg'] for row in sections})!=len(rows):raise ValueError("duplicate segment identifiers")
    def range_min(a,b):return min(depth(t)[0] for t in [a,b]+[t for t in knots if a<t<b])
    for st,line,ix in edges:
        q=sections[ix];e=st+line.length
        for name,points in utility.items():
            for u,v in zip(points,points[1:]):
                axis=LineString([(u[1],u[2]),(v[1],v[2])])
                if axis.length==0:raise ValueError("duplicate utility survey position")
                for hit in parts(line.intersection(axis)):
                    if hit.geom_type!='Point':
                        pending.append(f"{name}: coincident horizontal alignment needs an independent parallel-clearance review");continue
                    at=st+line.project(hit);frac=axis.project(hit)/axis.length;top=u[3]+frac*(v[3]-u[3]);od=u[4]+frac*(v[4]-u[4]);center=depth(at)[0];crown=center-q['h']/2
                    gap=max(top-(crown+q['h']),crown-(top+od))
                    witness=dict(utility=name,station_ft=at,xy_ft=list(hit.coords[0]),segment=q['seg'],source_points=[u[0],v[0]],design_crown_in=crown,existing_top_in=top,existing_od_in=od,clear_in=gap,workbook_cover_in=q['declared'])
                    if not any(h['utility']==name and h['segment']==q['seg'] and abs(h['station_ft']-at)<1e-6 for h in hits):hits.append(witness)
                    encoded=max(top-q['declared']-q['h'],q['declared']-top-od)
                    witness['workbook_clear_in']=encoded
                    if min(gap,encoded)<limits['crossing_clear_in']-1e-6:issues.append(f"{name}: crossing clearance below criterion in profile or workbook")
        if q['method']=='encased':
            zones=[(st,e,limits['ordinary_cover_in'],'ordinary')]
            if line.intersection(paving).length>1e-6:pending.append("open-cut segment intersects pavement; verify explicit authorization")
        else:
            zones=[]
            for inside,shape in ((True,line.intersection(paving)),(False,line.difference(paving))):
                for g in parts(shape):
                    if g.geom_type!='LineString' or g.length<1e-8:continue
                    a,b=sorted(st+line.project(Point(pt)) for pt in (g.coords[0],g.coords[-1]))
                    if inside:zones.append((a,b,limits['paved_bore_cover_in'],'paved bore'))
                    else:
                        a=max(a,q['bore_start']+limits['end_exception_ft']);b=min(b,q['bore_end']-limits['end_exception_ft'])
                        if b>a+1e-7:zones.append((a,b,limits['unpaved_bore_cover_in'],'unpaved bore'))
        for a,b,need,label in zones:
            actual=range_min(a,b)-q['h']/2
            cover.append(dict(segment=q['seg'],from_ft=a,to_ft=b,zone=label,min_cover_in=actual,required_in=need))
            if min(actual,q['declared'])<need-1e-6:issues.append(f"segment {q['seg']}: insufficient {label} cover in profile or workbook")
    qty=defaultdict(float);curves=[]
    for a,b in zip(knots,knots[1:]):
        D=abs(depth(b)[0]-depth(a)[0])/12
        if D:curves.append(dict(start_ft=a,end_ft=b,maximum_grade_pct=100*1.5*D/(b-a),minimum_vertical_radius_ft=(b-a)**2/(6*D)))
    for q in sections:
        if q['method']!='encased':
            qty['bore_ft']+=q['b']-q['a'];continue
        # Monotone cubic per knot interval; Simpson integrates cover exactly. Split at
        # the shield threshold by bisection, rather than rounding to full segment length.
        W=q['w']/12;H=q['h']/12;width=W+2*limits['trench_side_clear_in']/12
        def bottom(s):return (depth(s)[0]+q['h']/2+limits['bedding_in'])/12
        breaks=sorted({q['a'],q['b'],*(x for x in knots if q['a']<x<q['b'])})
        for a,b in zip(breaks,breaks[1:]):
            L=b-a;avg=(bottom(a)+4*bottom((a+b)/2)+bottom(b))/6;qty['excavation_bcy']+=width*avg*L/27
            qty['backfill_bcy']+=(width*avg-W*H)*L/27;qty['bedding_cy']+=width*(limits['bedding_in']/12)*L/27
            qty['concrete_cy']+=(W*H-q['n']*math.pi*(q['od']/12)**2/4)*L/27
            x,y=bottom(a),bottom(b);threshold=limits['shield_depth_ft']
            if min(x,y)>=threshold:qty['shield_ft']+=L
            elif max(x,y)>threshold:
                low,high=a,b
                for _ in range(42):
                    mid=(low+high)/2
                    if (bottom(mid)<threshold)==(x<y):low=mid
                    else:high=mid
                qty['shield_ft']+=b-low if x<y else low-a
    spatial_bends=[]
    vertex_stations=[0.]+[st+line.length for st,line,_ in edges]
    for j,(p,v,q) in enumerate(zip(vertices,vertices[1:],vertices[2:]),1):
        a,b=math.dist(p,v),math.dist(v,q);u=[(y-x)/a for x,y in zip(p,v)];w=[(y-x)/b for x,y in zip(v,q)]
        angle=math.acos(max(-1.,min(1.,sum(x*y for x,y in zip(u,w)))))
        if angle<1e-6:continue
        st=vertex_stations[j]; found=[x for x in profile.get('turns',[]) if abs(finite(x['station_ft'])-st)<.02]
        if len(found)!=1:
            pending.append(f"turn at {st:.2f} ft needs its current vault or actual horizontal bend radius");continue
        turn=found[0]
        if 'vault' in turn:
            if turn['vault'] not in profile['_vaults'] or math.dist(v,profile['_vaults'][turn['vault']])>.02:issues.append(f"turn at {st:.2f} ft lacks the specified submitted vault")
            continue
        radius=positive(turn['radius_ft']);sweep=radius*math.tan(angle/2)
        if sweep>=min(a,b):issues.append(f"turn at {st:.2f} ft has insufficient tangent space");continue
        if spatial_bends and spatial_bends[-1]['right_tangent_ft']>=st-sweep:issues.append("adjacent bend tangents overlap")
        left,right=st-sweep,st+sweep
        cut=sorted({left,right,*(x for x in knots if left<x<right)})
        # The horizontal fillet replaces two tangents by a shorter arc. Map design
        # elevation to actual arc chainage, and bound curvature conservatively.
        ratio=2*sweep/(radius*angle);max_k=0.
        for f,t in zip(cut,cut[1:]):
            k0=depth(math.nextafter(f,t))[2];k1=depth(math.nextafter(t,f))[2]
            max_k=max(max_k,abs(k0),abs(k1))
        radius_3d=1/math.hypot(1/radius,max_k*ratio**2)
        spatial_bends.append(dict(station_ft=st,left_tangent_ft=left,right_tangent_ft=right,arc_ft=radius*angle,plan_length_delta_ft=radius*angle-2*sweep,minimum_spatial_radius_bound_ft=radius_3d))
        if 'min_radius_ft' in turn and radius_3d<numeric_rule(turn['min_radius_ft'],sources)-1e-6:
            issues.append(f"turn at {st:.2f} ft does not demonstrate source bending radius")
        sign=1 if u[0]*w[1]-u[1]*w[0]>0 else -1
        start=(v[0]-sweep*u[0],v[1]-sweep*u[1])
        cx,cy=start[0]-radius*sign*u[1],start[1]+radius*sign*u[0]
        phi=math.atan2(start[1]-cy,start[0]-cx)
        samples=max(2,math.ceil(angle/.01))
        arc=LineString([(cx+radius*math.cos(phi+sign*angle*n/samples),cy+radius*math.sin(phi+sign*angle*n/samples)) for n in range(samples+1)])
        if any(arc.distance(LineString([r[1:3] for r in surveyed]))<.005 for surveyed in utility.values()):
            pending.append("utility crossing in physical bend needs surveyed curve elevation and section-envelope confirmation")
        if arc.intersection(paving).length>1e-6:pending.append("physical bend crosses pavement; verify method and restored limits")
        if any(f<right-1e-6 and f>left+1e-6 for sec in sections for f in (sec['a'],sec['b'])):pending.append("curve straddles a workbook section boundary; recut the swept takeoff")
        else:
            sec=next(sec for sec in sections if sec['a']<=st<=sec['b'])
            if sec['method']=='encased':
                section_width=(sec['w']+2*limits['trench_side_clear_in'])/12
                depth_int=0.
                for f,t in zip(cut,cut[1:]):
                    mean=(depth(f)[0]+4*depth((f+t)/2)[0]+depth(t)[0])/6
                    depth_int+=(t-f)*(mean+sec['h']/2+limits['bedding_in'])/12
                spatial_bends[-1]['excavation_delta_bcy']=section_width*depth_int*(1/ratio-1)/27
        if any(left-1e-6<=h['station_ft']<=right+1e-6 for h in hits):pending.append("crossing in a fillet needs swept-axis intersection and grade readback")
    return dict(item=item,status='failed' if issues else 'unverified' if pending else 'passed',failures=sorted(set(issues)),unverified=sorted(set(pending)),crossings=hits,cover=cover,vertical_curves=curves,spatial_bends=spatial_bends,takeoff_polyline=dict(qty))


def audit_profile(spec,input_root,package=None):
    try:
        groups=route_rows(package or spec['package']); defs=spec['methods'];sources=evidence(spec['sources'],input_root)
        required=('crossing_clear_in','ordinary_cover_in','paved_bore_cover_in','unpaved_bore_cover_in','end_exception_ft','trench_side_clear_in','bedding_in','shield_depth_ft')
        limits={k:numeric_rule(spec['limits'][k],sources) for k in required}
        survey=read_utility(spec['survey'],sources);paved=pavement(spec['pavement'],sources)
        excluded=spec.get('excluded_methods',{});results=[]
        eligible_exclusions={'OH','OVERHEAD','CT','TRAY','CABLE_TRAY','RMC'}
        if set(excluded)-eligible_exclusions:raise ValueError("only explicitly documented overhead and indoor raceway methods can be excluded")
        vaults=defaultdict(dict)
        with zipfile.ZipFile(package or spec['package']) as z:
            workbook=load_workbook(io.BytesIO(z.read(next(n for n in z.namelist() if n.lower().endswith('.xlsx')))),read_only=True,data_only=True)
            try:
                if 'Structures' in workbook:
                    it=iter(workbook['Structures'].values);keys=next(it)
                    for v in it:
                        row=dict(zip(keys,v))
                        if str(row.get('kind','')).upper() in ('MH','MANHOLE','VAULT'):
                            vaults[str(row['item_id'])][str(row['structure_id'])]=(finite(row['x_ft']),finite(row['y_ft']))
            finally:workbook.close()
        for item,rows in groups.items():
            methods={str(r['method']).upper() for r in rows}
            if methods and all(m in excluded and excluded[m] in sources and sources[excluded[m]][1].get('quote') for m in methods):continue
            if item not in spec.get('profiles',{}):
                results.append(dict(item=item,status='unverified',reason='missing current-design longitudinal profile or sourced method exemption'))
                continue
            try:results.append(review_one(item,rows,{**spec['profiles'][item],'_vaults':vaults[item]},defs,sources,survey,paved,limits))
            except (KeyError,ValueError,TypeError,IndexError) as e:results.append(dict(item=item,status='unverified',reason=str(e)))
        flags={r['status'] for r in results}
        status='failed' if 'failed' in flags else 'unverified' if 'unverified' in flags or not results else 'passed'
        return dict(status=status,items=results,scope='Submitted underground centerlines, nominal section envelopes, vertical clearances and trench quantities. Site grade, rig tolerances, bore reaming envelope, finite horizontal sweeps and release checks require separate review.')
    except (OSError,ValueError,IndexError,TypeError,KeyError,zipfile.BadZipFile) as e:return dict(status='unverified',reason=str(e),items=[])


if __name__=='__main__':
    import argparse
    ap=argparse.ArgumentParser()
    ap.add_argument('--inputs',required=True,type=Path);ap.add_argument('--package',required=True,type=Path)
    ap.add_argument('--spec',type=Path);args=ap.parse_args()
    data=json.loads(args.spec.read_text()) if args.spec else json.load(sys.stdin)
    result=audit_profile(data,args.inputs,args.package);print(json.dumps(result,indent=2))
    sys.exit({'passed':0,'failed':1,'unverified':2}[result['status']])
