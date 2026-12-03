"""Trim an orthogonal service branch to a main envelope at physically connected joints.

Operates on an independent IFC copy. No grading data or drawing-derived constants.
The optional network shortening needs an explicit list of services and coverage requirements.
"""
import math


def _r_junction_cuts(model, requirements):
    from collections import defaultdict
    import numpy as np
    from geometry_audit import _ga_collect, _ga_pair
    tree, items, _, precision, scale = _ga_collect(model, requirements.get("service_classes", {}), True)
    tolerance = requirements["overlap_tolerance_mm"]
    segments = {}
    for i,(o,lo,hi,box,group,lines) in items.items():
        if not group or len(lines) != 1 or not o.is_a("IfcFlowSegment"): continue
        bodies=[s for rep in o.Representation.Representations if rep.RepresentationIdentifier=="Body" for s in rep.Items]
        if len(bodies)!=1 or not bodies[0].is_a("IfcExtrudedAreaSolid"): continue
        solid=bodies[0]
        if not (solid.SweptArea.is_a("IfcRectangleProfileDef") or solid.SweptArea.is_a("IfcCircleProfileDef")): continue
        # Only edit the actual longitudinal extrusion. Other representations need source-level editing.
        a,b=lines[0];length=np.linalg.norm(b-a)
        if length <= precision or abs(length - solid.Depth*scale)>max(precision,1e-5): continue
        axis=int(np.argmax(abs(b-a)))
        if model.get_total_inverses(solid)>1: continue
        segments[i]=(o,lo,hi,group,a,b,length,axis,solid)
    ids=list(segments)
    changes=defaultdict(lambda:[0.,0.])
    for n,i in enumerate(ids):
        a=segments[i]
        for j in ids[n+1:]:
            b=segments[j]
            if a[3]!=b[3] or a[7]==b[7]: continue
            if any(np.linalg.norm(np.delete(t[5]-t[4],t[7]))>max(precision,1e-5) for t in (a,b)): continue
            if min(np.minimum(a[2]-b[1],b[2]-a[1]))<=tolerance: continue
            candidates=[]
            for branch,host in ((a,b),(b,a)):
                k=branch[7]; hv=host[5]-host[4]
                for end, (p,away) in enumerate(((branch[4],branch[5]),(branch[5],branch[4]))):
                    t=np.dot(p-host[4],hv)/np.dot(hv,hv)
                    along=min(1.,max(0.,t))
                    if np.linalg.norm(p-(host[4]+along*hv))>max(precision,1e-4): continue
                    boundary=host[2][k] if away[k]>p[k] else host[1][k]
                    trim=(boundary-p[k])*np.sign(away[k]-p[k])
                    if trim<=precision or trim>=branch[6]-precision:continue
                    # Prefer a dead-ending branch at the interior of a through member.
                    interior=min(along,1-along)*host[6]
                    candidates.append((interior, host[6], -(trim/branch[6]), -branch[0].id(),
                                       branch[0].id(),end,float(trim)))
            if candidates:
                *_,i_branch,end,trim=max(candidates)
                changes[i_branch][end]=max(trim,changes[i_branch][end])
    return items,segments,changes,scale,precision


def _r_replace_axis(model, definition, new_axis):
    """Replace only this product's Axis; retire previous representations only when detached."""
    existing = list(definition.Representations)
    previous = [r for r in existing if str(r.RepresentationIdentifier).casefold() == "axis"]
    definition.Representations = [r for r in existing if r not in previous] + [new_axis]
    for old in previous:
        # Shared axes, mapped representations and shape aspects still have incoming references.
        # Delete only the superseded representation itself, never its context or shared geometry.
        if old != new_axis and model.get_total_inverses(old) == 0:
            model.remove(old)


def _r_apply_cuts(model, segments, changes, scale):
    import numpy as np
    from ifcopenshell.util.placement import get_axis2placement
    edits=[]
    for i, (start,end) in sorted(changes.items()):
        o,_,_,group,a,b,length,_,solid=segments[i]
        if start+end>=length-1e-6: continue
        rep=next(rep for rep in o.Representation.Representations if rep.RepresentationIdentifier=="Body")
        if model.get_total_inverses(rep)>1:continue
        if start>0:
            # Rebase the product datum to the fabricated start face. Keeping
            # the old product origin beside a shifted body gives conflicting
            # take-offs to readers that use the product's longitudinal datum.
            from ifcopenshell.util.placement import get_local_placement
            placement=o.ObjectPlacement
            if not placement or not placement.is_a("IfcLocalPlacement"): continue
            old=placement.RelativePlacement
            if not old.is_a("IfcAxis2Placement3D"): continue
            from ifcopenshell.util.system import get_ports
            port_places={p.ObjectPlacement for p in get_ports(o) if p.ObjectPlacement and p.ObjectPlacement.PlacementRelTo==placement}
            if set(getattr(placement,"ReferencedByPlacements",()))-port_places:continue
            port_world={child:get_local_placement(child) for child in port_places}
            parent=get_local_placement(placement.PlacementRelTo)
            delta=parent[:3,:3].T @ ((b-a)/length*start/scale)
            xyz=np.array(old.Location.Coordinates,float)+delta
            loc=model.create_entity("IfcCartesianPoint",Coordinates=tuple(map(float,xyz)))
            rel=model.create_entity("IfcAxis2Placement3D",Location=loc,Axis=old.Axis,RefDirection=old.RefDirection)
            o.ObjectPlacement=model.create_entity("IfcLocalPlacement",PlacementRelTo=placement.PlacementRelTo,RelativePlacement=rel)
            new_inverse=np.linalg.inv(get_local_placement(o.ObjectPlacement))
            for child,world_frame in port_world.items():
                m=new_inverse @ world_frame
                child.PlacementRelTo=o.ObjectPlacement
                child.RelativePlacement=model.create_entity("IfcAxis2Placement3D",
                    Location=model.create_entity("IfcCartesianPoint",Coordinates=tuple(map(float,m[:3,3]))),
                    Axis=model.create_entity("IfcDirection",DirectionRatios=tuple(map(float,m[:3,2]))),
                    RefDirection=model.create_entity("IfcDirection",DirectionRatios=tuple(map(float,m[:3,0]))))
        solid.Depth=float((length-start-end)/scale)
        # Describe the true fabricated axis, including short pieces whose
        # cross-section can be wider than the length between their end faces.
        from ifcopenshell.util.placement import get_local_placement
        transform=np.linalg.inv(get_local_placement(o.ObjectPlacement))
        direction=(b-a)/length
        points=[]
        for xyz in (a+direction*start,b-direction*end):
            local=(transform @ [*(xyz/scale),1.])[:3]
            points.append(model.create_entity("IfcCartesianPoint", Coordinates=tuple(map(float,local))))
        axis=model.create_entity("IfcShapeRepresentation",ContextOfItems=rep.ContextOfItems,
                                 RepresentationIdentifier="Axis",RepresentationType="Curve3D",
                                 Items=[model.create_entity("IfcPolyline",Points=points)])
        _r_replace_axis(model, o.Representation, axis)
        edits.append({"id":i,"element":str(o.Name or o.GlobalId),"service":group,
                      "trim_start_mm":round(start,4),"trim_end_mm":round(end,4)})
    return edits


def _r_metrics(model,requirements):
    from geometry_audit import _ga_collect, _ga_box_hits, _ga_pair
    import numpy as np
    tree,items,_,_,_= _ga_collect(model,requirements.get("service_classes",{}),True)
    tol=float(requirements["overlap_tolerance_mm"])
    route={i for i,obj in items.items() if obj[4]}
    entities=[record[0] for record in items.values()]
    pairs=set(_ga_box_hits(items,tol))
    for c in tree.clash_intersection_many(entities,entities,tolerance=tol/1000,check_all=True):
        i,j=c.a.id(),c.b.id()
        if i==j or items[i][3] and items[j][3] or c.distance*1000 <= tol+1e-6:continue
        if min(np.minimum(items[i][2]-items[j][1],items[j][2]-items[i][1]))>tol+1e-6:
            pairs.add(_ga_pair(i,j))
    counts={"same_service":0,"cross_service":0,"route_obstacle":0,"background":0}
    for i,j in pairs:
        if i in route and j in route:key="same_service" if items[i][4]==items[j][4] else "cross_service"
        elif i in route or j in route:key="route_obstacle"
        else:key="background"
        counts[key]+=1
    lengths={}
    for i in route:
        obj,_,_,_,g,lines=items[i]
        lengths[g]=lengths.get(g,0.)+sum(np.linalg.norm(b-a) for a,b in lines)
    return {"conflicts":counts,"centreline_mm":{k:round(v,3) for k,v in sorted(lengths.items())}}


def repair_route_joints(model,spec):
    """Return (IFC copy, report). Reject an edit that introduces a new network failure.

    Only centreline joints where orthogonal straight extrusions meet are touched.
    An isolated body alignment, a cross-system clash, or co-located equipment
    never authorizes an edit. Engineering review and diagram-based placement
    constraints still apply. Source generators should replay the returned trims.
    """
    from ifcopenshell import file
    from geometry_audit import audit_routes, _ga_number
    copy=file.from_string(model.to_string())
    try:
        _ga_number(spec["overlap_tolerance_mm"],"overlap_tolerance_mm")
        before=_r_metrics(copy,spec)
        obligations={k:v for k,v in spec.items() if k!="overlap_tolerance_mm"}
        obligations["check_connectivity"]=True
        initial=audit_routes(copy,obligations)
        items,segments,changes,scale,precision=_r_junction_cuts(copy,spec)
        edits=_r_apply_cuts(copy,segments,changes,scale)
        after=_r_metrics(copy,spec)
        final=audit_routes(copy,obligations)
        report={"before":before,"after":after,"network_before":initial,"network_after":final,"edits":edits}
        if not edits:
            return copy,{**report,"status":"unchanged","reason":"no eligible orthogonal terminal joints"}
        if (any(after["conflicts"][k]>before["conflicts"][k] for k in before["conflicts"]) or
              after["conflicts"]["same_service"]>=before["conflicts"]["same_service"] or
              initial["status"]!="passed" or final["status"]!="passed"):
            return file.from_string(model.to_string()),{**report,"status":"rejected","reason":"proposed trims did not strictly reduce same-service clashes with audited network obligations passing before and after"}
        return copy,{**report,"status":"applied","reason":"connected straight branch ends trimmed to adjoining physical envelopes"}
    except (ValueError,KeyError,TypeError,AttributeError,RuntimeError,ImportError) as exc:
        return file.from_string(model.to_string()),{"status":"unverified","reason":str(exc)}

def shorten_route_tails(model,spec,optimize_services):
    """Shorten straight unconnected ends within explicitly declared service, row and target constraints.

    Keeps every existing branch joint's contact interval, the required entry
    points, and all specified terminal/row coverage. Produces a new model and
    declines edits for incomplete centrelines or already-failing obligations.
    """
    import numpy as np
    from collections import defaultdict
    from ifcopenshell import file
    from geometry_audit import _ga_interval, _ga_distance, _ga_point, audit_routes
    copy=file.from_string(model.to_string())
    req=dict(spec)
    if not isinstance(optimize_services,(tuple,list)) or not optimize_services or not req.get("rows"):
        return copy,{"status":"unverified","reason":"explicit services, row coverage, and their entry points are required"}
    if any(name not in req.get("entry_points_mm",{}) for name in optimize_services):
        return copy,{"status":"unverified","reason":"missing fixed entry point for a service selected for shortening"}
    obligations={k:v for k,v in req.items() if k!="overlap_tolerance_mm"}
    obligations["check_connectivity"]=True
    initial=audit_routes(copy,obligations)
    if initial["status"]!="passed":
        return copy,{"status":"unchanged","reason":"existing declared obligations need reconciliation","network":initial}
    before=_r_metrics(copy,req)
    items,segs,_,scale,eps=_r_junction_cuts(copy,req)
    conn=req.get("connection_tolerance_mm",eps)
    lines=defaultdict(dict)
    for i,(o,lo,hi,box,g,axis) in items.items():
        if g in optimize_services and not axis: return copy,{"status":"unverified","reason":"unresolved route axis on "+str(o.Name)}
        if g in optimize_services:lines[g][i]=list(axis)
    edits={}
    for i,(o,lo,hi,g,a,b,length,k,solid) in segs.items():
        if g not in optimize_services or np.linalg.norm(np.delete(b-a,k))>max(eps,1e-5):continue
        direction=(b-a)/length
        contacts=[]
        for j,(other,lo2,hi2,box2,g2,_) in items.items():
            if j==i or g!=g2:continue
            gaps=np.maximum(0.,np.maximum(lo-hi2,lo2-hi))
            if np.linalg.norm(gaps)>conn+1e-6:continue
            coords=sorted(((lo2[k]-a[k])*direction[k],(hi2[k]-a[k])*direction[k]))
            contacts.append((max(0.,coords[0]),min(length,coords[1])))
        if not contacts:continue
        # Protect the whole projected joint envelope. A zero cut means this side already terminates at a fitting.
        bounds=(max(0.,min(x[0] for x in contacts)),max(0.,length-max(x[1] for x in contacts)))
        cuts=[0.,0.]
        def legal(start,end):
            lines[g][i]=[(a+start*direction,b-end*direction)]
            network=[segment for pieces in lines[g].values() for segment in pieces]
            if any(_ga_interval(row,network,req["row_reach_mm"])[0]+1e-12<req["min_row_fraction"] for row in req["rows"]):
                return False
            if _ga_distance(_ga_point(req["entry_points_mm"][g]),network)[0]>conn+1e-8:
                return False
            return all(_ga_distance(_ga_point(t["point_mm"]),network)[0]<=t["reach_mm"]+1e-8
                       for t in req.get("targets",[]) if t["service"]==g)
        for end,cap in enumerate(bounds):
            if cap<=1e-4:continue
            # Leave a meaningful segment if one whole free tail serves no terminal.
            cap=min(cap,length-sum(cuts)-max(.25*max(hi[ax]-lo[ax] for ax in range(3) if ax!=k),eps))
            if cap<=1e-4:continue
            good,bad=0.,cap
            for _ in range(22):
                trial=(good+bad)/2; options=cuts.copy();options[end]=trial
                if legal(*options):good=trial
                else:bad=trial
            cuts[end]=max(0.,math.floor(good*1000)/1000)
        lines[g][i]=[(a+cuts[0]*direction,b-cuts[1]*direction)]
        if sum(cuts)>1e-4:
            edits[i]=cuts
    applied=_r_apply_cuts(copy,segs,edits,scale)
    final=audit_routes(copy,obligations)
    after=_r_metrics(copy,req)
    saved=sum(before["centreline_mm"].values())-sum(after["centreline_mm"].values())
    report={"before":before,"after":after,"network_after":final,"edits":applied,"saved_mm":round(saved,3)}
    if final["status"]!="passed" or any(after["conflicts"][k]>before["conflicts"][k] for k in before["conflicts"]):
        return file.from_string(model.to_string()),{**report,"status":"rejected","reason":"post-edit audit failed"}
    return copy,{**report,"status":"applied" if applied else "unchanged"}
