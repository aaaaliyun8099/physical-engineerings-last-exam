"""Build finite orthogonal three-port IFC coordination fittings from an authored service graph.

The centreline branches must already meet and the through member must be split
at that node. Centre-to-face dimensions are explicit design inputs in mm.
Solid round and rectangular envelopes, and simple hollow round/rectangular
sections with known wall thickness, are supported; no pressure rating is inferred.
"""
import math
import uuid


def _tee_guid(seed, role):
    from ifcopenshell import guid
    return guid.compress(uuid.uuid5(uuid.NAMESPACE_URL, "/".join((*seed,role))).hex)


def _tee_frame(f, matrix):
    p=f("IfcCartesianPoint", Coordinates=tuple(map(float,matrix[:3,3])))
    z=f("IfcDirection", DirectionRatios=tuple(map(float,matrix[:3,2])))
    x=f("IfcDirection", DirectionRatios=tuple(map(float,matrix[:3,0])))
    return f("IfcAxis2Placement3D",Location=p,Axis=z,RefDirection=x)


def _tee_member(model,entity,scale):
    import numpy as np
    from ifcopenshell.util.placement import get_axis2placement,get_local_placement
    if not entity.is_a("IfcFlowSegment") or not entity.ObjectPlacement or not entity.ObjectPlacement.is_a("IfcLocalPlacement"):
        raise ValueError("each selected product must be a placed flow segment")
    reps=[r for r in entity.Representation.Representations if str(r.RepresentationIdentifier).lower()=="body"]
    if len(reps)!=1 or len(reps[0].Items)!=1:raise ValueError("a single longitudinal swept Body is required per leg")
    solid=reps[0].Items[0]
    if not solid.is_a("IfcExtrudedAreaSolid") or model.get_total_inverses(solid)!=1:
        raise ValueError("each leg needs its own straight extrusion")
    profile=solid.SweptArea
    shape=profile.is_a()
    if shape not in ("IfcCircleProfileDef","IfcCircleHollowProfileDef","IfcRectangleProfileDef","IfcRectangleHollowProfileDef"):
        raise ValueError("unsupported cross-section profile for a fabricated tee")
    n=np.array(solid.ExtrudedDirection.DirectionRatios,float);n/=np.linalg.norm(n)
    if abs(n[0])+abs(n[1])>1e-7:raise ValueError("oblique cuts require a dedicated transition")
    world=get_local_placement(entity.ObjectPlacement) @ (get_axis2placement(solid.Position) if solid.Position else np.eye(4))
    pos=profile.Position
    xy=list(pos.Location.Coordinates[:2]) if pos else [0.,0.]
    a=(world@[*xy,0.,1.])[:3]*scale;d=world[:3,:3]@n;d/=np.linalg.norm(d)
    length=float(solid.Depth*scale);b=a+length*d
    if length<=0:raise ValueError("zero length leg")
    x2=np.array(pos.RefDirection.DirectionRatios if pos and pos.RefDirection else [1.,0.],float)
    x2/=np.linalg.norm(x2)
    x=world[:3,:2]@x2; x/=np.linalg.norm(x);y=np.cross(d,x)
    circle=profile.is_a("IfcCircleProfileDef")
    w,h=(2*profile.Radius*scale,)*2 if circle else (profile.XDim*scale,profile.YDim*scale)
    wall=float(getattr(profile,"WallThickness",0.) or 0.)*scale
    if (getattr(profile,"InnerFilletRadius",0.) or getattr(profile,"OuterFilletRadius",0.)):
        raise ValueError("rounded rectangular profiles need a catalogue fitting")
    if wall<0 or 2*wall>=min(w,h):raise ValueError("invalid section wall thickness")
    groups={r.RelatingGroup.GlobalId:r.RelatingGroup for r in getattr(entity,"HasAssignments",())
            if r.is_a("IfcRelAssignsToGroup") and r.RelatingGroup.is_a("IfcDistributionSystem")}
    if not groups:raise ValueError("assign the segments to a named IfcDistributionSystem before connecting a tee")
    return {"o":entity,"a":a,"b":b,"d":d,"x":x,"y":y,"length":length,"w":w,"h":h,"wall":wall,
            "circle":circle,"systems":groups,"rep":reps[0],"solid":solid}


def _tee_choose(model, label):
    try:o=model.by_guid(label)
    except RuntimeError:o=None
    if o:return o
    matches=[o for o in model.by_type("IfcFlowSegment") if o.Name==label]
    if len(matches)!=1:raise ValueError("supply a GlobalId or a unique exact segment Name for each of the three legs")
    return matches[0]


def _tee_node(model,req,scale,precision,cache):
    import numpy as np
    from itertools import product
    from ifcopenshell.util.system import get_ports
    from ifcopenshell.util.placement import get_local_placement
    legs=[]
    for label in (req["run_a"],req["run_b"],req["branch"]):
        o=_tee_choose(model,label);i=o.id()
        if i not in cache:cache[i]=_tee_member(model,o,scale)
        legs.append(cache[i])
    a,b,c=legs
    if len({m["o"].id() for m in legs})!=3:raise ValueError("three distinct legs required")
    if len({m["o"].is_a() for m in legs})!=1 or len({frozenset(m["systems"]) for m in legs})!=1:
        raise ValueError("cross-system or different service-family connection refused")
    if any(m["circle"]!=a["circle"] or bool(m["wall"])!=bool(a["wall"]) for m in legs):
        raise ValueError("use a separate material/section transition")
    if abs(a["w"]-b["w"])+abs(a["h"]-b["h"])+abs(a["wall"]-b["wall"])>3*precision:
        raise ValueError("through members have different sections")
    if not a["circle"]:
        if abs(np.dot(a["x"],b["x"]))<1-1e-6 or abs(np.dot(a["y"],b["y"]))<1-1e-6:raise ValueError("through profiles have incompatible roll")
    if c["w"]*c["h"]>a["w"]*a["h"]+precision:raise ValueError("oversized branch needs a separately designed fitting")
    endpoints=[(m["a"],m["b"]) for m in legs]
    error,ends=min((max(np.linalg.norm(endpoints[0][ix[0]]-endpoints[j][ix[j]]) for j in (1,2)),ix) for ix in product((0,1),repeat=3))
    if error>precision:raise ValueError("legs must meet at the same physical centreline node; split the trunk at the junction first")
    center=sum(endpoints[i][ends[i]] for i in range(3))/3
    dirs=[(m["d"] if end==0 else -m["d"]) for m,end in zip(legs,ends)]
    if np.dot(dirs[0],dirs[1])>-1+1e-7 or abs(np.dot(dirs[0],dirs[2]))>1e-7:
        raise ValueError("two opposite run legs and one orthogonal branch are required")
    r,bv=float(req["run_takeoff_mm"]),float(req["branch_takeoff_mm"])
    if not math.isfinite(r+bv) or min(r,bv)<=precision:raise ValueError("supply positive, documented centre-to-face dimensions")
    def support(m,u):
        return m["w"]/2 if m["circle"] else (abs(np.dot(u,m["x"]))*m["w"]+abs(np.dot(u,m["y"]))*m["h"])/2
    if r+precision<support(c,dirs[0]) or bv+precision<support(a,dirs[2]):
        raise ValueError("centre-to-face length is too short for the adjoining section envelopes")
    for m,end,take in zip(legs,ends,(r,r,bv)):
        if m["length"]<=take+precision:raise ValueError("insufficient straight length for this fitting")
        for port in get_ports(m["o"]):
            pl=port.ObjectPlacement
            if not pl or not pl.is_a("IfcLocalPlacement"):raise ValueError("preexisting port location unavailable")
            if np.linalg.norm(get_local_placement(pl)[:3,3]*scale-center)<=take+precision:
                raise ValueError("existing port lies within proposed tee; reconcile existing connection first")
    return {"legs":legs,"ends":ends,"center":center,"dirs":dirs,"take":[r,r,bv],"tangents":[center+u*k for u,k in zip(dirs,(r,r,bv))]}


def _tee_sweep(f,leg,start,end,center,scale,inner=False):
    import numpy as np
    thin=leg["wall"] if inner else 0.
    width,height=leg["w"]-2*thin,leg["h"]-2*thin
    if leg["circle"]:profile=f("IfcCircleProfileDef",ProfileType="AREA",Radius=width/(2*scale))
    else:profile=f("IfcRectangleProfileDef",ProfileType="AREA",XDim=width/scale,YDim=height/scale)
    vec=end-start;dl=np.linalg.norm(vec)
    z=vec/dl;x=leg["x"].copy();x-=np.dot(x,z)*z;x/=np.linalg.norm(x)
    m=np.eye(4);m[:3,3]=(start-center)/scale;m[:3,2]=z;m[:3,0]=x;m[:3,1]=np.cross(z,x)
    return f("IfcExtrudedAreaSolid",SweptArea=profile,Position=_tee_frame(f,m),
             ExtrudedDirection=f("IfcDirection",DirectionRatios=(0.,0.,1.)),Depth=float(dl/scale))


def _tee_connect_port(model,owner,point,normal,scale,seed,role):
    import numpy as np
    from ifcopenshell.util.placement import get_local_placement
    f=model.create_entity;world=np.eye(4);world[:3,2]=normal
    x=np.cross(np.eye(3)[np.argmin(abs(normal))],normal);x/=np.linalg.norm(x)
    world[:3,0]=x;world[:3,1]=np.cross(normal,x);world[:3,3]=point/scale
    loc=f("IfcLocalPlacement",PlacementRelTo=owner.ObjectPlacement,
          RelativePlacement=_tee_frame(f,np.linalg.inv(get_local_placement(owner.ObjectPlacement))@world))
    port=f("IfcDistributionPort",GlobalId=_tee_guid(seed,role),Name=role,ObjectPlacement=loc,FlowDirection="NOTDEFINED")
    nest=next((r for r in getattr(owner,"IsNestedBy",()) if r.is_a("IfcRelNests") and
               all(p.is_a("IfcDistributionPort") for p in r.RelatedObjects)),None)
    if nest:nest.RelatedObjects=list(nest.RelatedObjects)+[port]
    else:f("IfcRelNests",GlobalId=_tee_guid(seed,role+"-owner"),RelatingObject=owner,RelatedObjects=[port])
    return port


def _tee_interface_surface(model,port,leg,scale):
    """Represent the measured common material end face in its owner's local coordinates."""
    import numpy as np
    from ifcopenshell.util.placement import get_local_placement
    f=model.create_entity
    plane=f("IfcPlane",Position=port.ObjectPlacement.RelativePlacement)
    orientation=get_local_placement(port.ObjectPlacement)[:3,:2]
    def loop(inner):
        thickness=leg["wall"] if inner else 0.
        w=(leg["w"]-2*thickness)/scale;h=(leg["h"]-2*thickness)/scale
        if leg["circle"]:
            origin=f("IfcCartesianPoint",Coordinates=(0.,0.))
            return f("IfcCircle",Position=f("IfcAxis2Placement2D",Location=origin),Radius=w/2)
        x=orientation.T @ leg["x"];y=orientation.T @ leg["y"]
        if np.linalg.det(np.column_stack((x,y)))<0:y=-y
        coordinates=[(-w/2,-h/2),(w/2,-h/2),(w/2,h/2),(-w/2,h/2)]
        if inner:coordinates.reverse()
        points=[f("IfcCartesianPoint",Coordinates=tuple(map(float,a*x+b*y))) for a,b in coordinates]
        return f("IfcPolyline",Points=points+[points[0]])
    return f("IfcCurveBoundedPlane",BasisSurface=plane,OuterBoundary=loop(False),InnerBoundaries=[loop(True)] if leg["wall"] else [])


def _tee_create(model,node,scale):
    import numpy as np
    from ifcopenshell.util.placement import get_local_placement
    a,b,c=node["legs"];pa,pb,pc=node["tangents"];center=node["center"];base=a["o"];f=model.create_entity
    seed=tuple(sorted((a["o"].GlobalId,b["o"].GlobalId)))+(c["o"].GlobalId, "orthogonal-tee")
    # The header remains one continuous core; the perpendicular stub is fused as a
    # single solid rather than two products whose overlapping volumes would clash.
    def union(inner):
        straight=_tee_sweep(f,a,pa,pb,center,scale,inner)
        stub=_tee_sweep(f,c,center,pc,center,scale,inner)
        return f("IfcBooleanResult",Operator="UNION",FirstOperand=straight,SecondOperand=stub)
    solid=union(False)
    if a["wall"]:
        solid=f("IfcBooleanResult",Operator="DIFFERENCE",FirstOperand=solid,SecondOperand=union(True))
    context=a["rep"].ContextOfItems
    body=f("IfcShapeRepresentation",ContextOfItems=context,RepresentationIdentifier="Body",RepresentationType="CSG",Items=[solid])
    zero=f("IfcCartesianPoint",Coordinates=(0.,0.,0.))
    curves=[f("IfcPolyline",Points=[zero,f("IfcCartesianPoint",Coordinates=tuple(map(float,(p-center)/scale)))])
            for p in (pa,pb,pc)]
    axis=f("IfcShapeRepresentation",ContextOfItems=context,RepresentationIdentifier="Axis",RepresentationType="Curve3D",Items=curves)
    world=np.eye(4);world[:3,3]=center/scale
    parent=base.ObjectPlacement.PlacementRelTo
    loc=f("IfcLocalPlacement",PlacementRelTo=parent,RelativePlacement=_tee_frame(f,np.linalg.inv(get_local_placement(parent))@world))
    kind=base.is_a().replace("Segment","Fitting")
    obj=f(kind,GlobalId=_tee_guid(seed,"fitting"),Name="Tee " + " / ".join(x["o"].Name or x["o"].GlobalId for x in node["legs"]),
          ObjectPlacement=loc,Representation=f("IfcProductDefinitionShape",Representations=[body,axis]))
    for typename in (("TEE","JUNCTION") if kind=="IfcCableCarrierFitting" else ("JUNCTION","TEE")):
        try:obj.PredefinedType=typename;break
        except (TypeError,RuntimeError):continue
    else:obj.PredefinedType="USERDEFINED";obj.ObjectType="Orthogonal tee"
    for rel in getattr(base,"ContainedInStructure",()):
        if rel.is_a("IfcRelContainedInSpatialStructure"):rel.RelatedElements=list(rel.RelatedElements)+[obj]
    for rel in getattr(base,"HasAssignments",()):
        if rel.is_a("IfcRelAssignsToGroup") and rel.RelatingGroup.is_a("IfcSystem"):rel.RelatedObjects=list(rel.RelatedObjects)+[obj]
    port_ids=[]
    for leg,p,u,role in zip(node["legs"],node["tangents"],node["dirs"],("run A","run B","branch")):
        host=_tee_connect_port(model,leg["o"],p,-u,scale,seed,role+" leg port")
        fit=_tee_connect_port(model,obj,p,u,scale,seed,role+" tee port")
        f("IfcRelConnectsPorts",GlobalId=_tee_guid(seed,role+" connection"),RelatingPort=fit,RelatedPort=host)
        interface=f("IfcConnectionSurfaceGeometry",SurfaceOnRelatingElement=_tee_interface_surface(model,fit,leg,scale),
                    SurfaceOnRelatedElement=_tee_interface_surface(model,host,leg,scale))
        f("IfcRelConnectsElements",GlobalId=_tee_guid(seed,role+" mating faces"),Name="Fabricated end-face interface",
          ConnectionGeometry=interface,RelatingElement=obj,RelatedElement=leg["o"])
        port_ids.append((fit.GlobalId,host.GlobalId))
    return {"guid":obj.GlobalId,"legs":[leg["o"].GlobalId for leg in node["legs"]],"ports":port_ids,
            "tangencies_mm":[p.tolist() for p in node["tangents"]],
            "center_mm":center.tolist(),"length_mm":sum(node["take"]),"bore_explicit":bool(a["wall"]),
            "service_systems":[v.Name or k for k,v in a["systems"].items()],
            "service_system_guids":sorted(a["systems"])}

def _tee_port_terminals(lines,tolerance=1e-6):
    """Only true graph endpoints, including the third terminal of an explicit tee Axis."""
    import numpy as np
    grouped=[]
    for a,b in lines:
        for p in (a,b):
            found=next((v for v in grouped if np.linalg.norm(v[0]-p)<=tolerance),None)
            if found is None:grouped.append([p,1])
            else:found[1]+=1
    return [p for p,count in grouped if count==1]


def _tee_validate_connections(model,nodes,precision,collision_tol):
    import ifcopenshell.geom as geom
    import numpy as np
    from geometry_audit import _ga_collect
    from ifcopenshell.util.system import get_ports,get_connected_port,get_port_element
    from ifcopenshell.util.placement import get_local_placement
    from ifcopenshell.util.unit import calculate_unit_scale
    unit=calculate_unit_scale(model)*1000.
    tree,items,missing,_,_=_ga_collect(model,{},True)
    if missing:raise ValueError(f"{missing} represented products have unreadable bodies; new tee clearance not verified")
    by_id=[v[0] for v in items.values()]
    settings=geom.settings();settings.set("use-world-coords",True);settings.set("convert-back-units",False);settings.set("context-identifiers",["Body"])
    shapes={}
    def cap(product,p,normal):
        ident=product.id()
        if ident not in shapes:
            sh=geom.create_shape(settings,product)
            shapes[ident]=(np.array(sh.geometry.verts,dtype=float).reshape(-1,3)*1000.,np.array(sh.geometry.faces,dtype=int).reshape(-1,3))
        v,t=shapes[ident];tri=v[t]
        face=tri[np.all(np.abs((tri-p)@normal)<max(5*precision,.0001),axis=1)]
        if not len(face):return 0.,None
        areas=np.linalg.norm(np.cross(face[:,1]-face[:,0],face[:,2]-face[:,0]),axis=1)/2
        if sum(areas)<=0:return 0.,None
        return sum(areas),np.average(face.mean(axis=1),axis=0,weights=areas)
    for rec in nodes:
        fit=model.by_guid(rec["guid"]);stubs=[model.by_guid(g) for g in rec["legs"]]
        if fit.id() not in items or any(s.id() not in items for s in stubs):raise ValueError("new tee or straight has no reopened Body mesh")
        arms=items[fit.id()][5];center=np.array(rec["center_mm"]);tips=[np.array(p) for p in rec["tangencies_mm"]]
        terminal_points=_tee_port_terminals(arms,precision)
        if len(terminal_points)!=3 or any(min(np.linalg.norm(t-p) for p in terminal_points)>precision for t in tips):raise ValueError("tee Axis geometry does not have the three constructed physical terminals")
        measured=sum(np.linalg.norm(b-a) for a,b in arms)
        if abs(measured-rec["length_mm"])>precision*3:raise ValueError("tee path length does not equal the sum of its three fabricated arms")
        if len(get_ports(fit))!=3:raise ValueError("expected three distinct fitting ports")
        common=rec["service_system_guids"]
        for uid in rec["legs"]+[rec["guid"]]:
            ent=model.by_guid(uid)
            own={r.RelatingGroup.GlobalId for r in getattr(ent,"HasAssignments",())
                 if r.is_a("IfcRelAssignsToGroup") and r.RelatingGroup.is_a("IfcDistributionSystem")}
            if own!=set(common):raise ValueError("service identity changed while constructing the fitting")
        matches=[]
        for index,(leg,p) in enumerate(zip(stubs,tips)):
            normal=p-center;normal/=np.linalg.norm(normal)
            port=model.by_guid(rec["ports"][index][0]);peer=get_connected_port(port)
            if not peer or get_port_element(port).id()!=fit.id() or get_port_element(peer).id()!=leg.id():raise ValueError("reopened fitting-to-straight port attachment is invalid")
            first=get_local_placement(port.ObjectPlacement);second=get_local_placement(peer.ObjectPlacement)
            if max(np.linalg.norm(first[:3,3]*unit-p),np.linalg.norm(second[:3,3]*unit-p))>precision or np.dot(first[:3,2],second[:3,2])>-1+1e-7:
                raise ValueError("port faces do not coincide with opposite normals")
            a,c=cap(fit,p,normal);b,d=cap(leg,p,normal)
            if min(a,b)<=0 or abs(a-b)>max(1e-5,0.01*max(a,b)) or np.linalg.norm(c-d)>max(.01,precision*10):
                raise ValueError(f"fabricated tangent face section does not match for {leg.Name}")
            matches.append({"port_gap_mm":round(float(np.linalg.norm((first[:3,3]-second[:3,3])*unit)),8),
                            "fitting_face_mm2":round(float(a),4),"leg_face_mm2":round(float(b),4)})
        other=[o for o in by_id if o.id()!=fit.id()]
        # Check designed interfaces to numeric precision; unrelated bodies use the supplied project tolerance.
        for group,tol in ((stubs,precision),([o for o in other if o.id() not in {s.id() for s in stubs}],collision_tol)):
            if not group:continue
            for hit in tree.clash_intersection_many([fit],group,tolerance=max(tol,1e-6)/1000.,check_all=True):
                if hit.distance*1000>tol+1e-5:
                    raise ValueError(f"tee intersects another actual body: #{hit.a.id()}/#{hit.b.id()}, {hit.distance*1000:.3f} mm")
        rec["verified_faces"]=matches;rec["measured_axis_length_mm"]=round(float(measured),5)


def add_orthogonal_tees(model,requests,overlap_tolerance_mm=None):
    """Return (IFC copy, report). Requests identify three straight IDs and two takeoff lengths.

    All nodes are validated against original geometry, all affected segment ends
    are trimmed once, and the result is serialized/reopened before contacts,
    port mates, system membership, axis length and obstacle clearance are measured.
    Any failure leaves the source model unchanged. An unchanged result carries its reason.
    """
    import ifcopenshell
    import numpy as np
    from ifcopenshell.util.unit import calculate_unit_scale
    from route_repair import _r_apply_cuts
    original=model.to_string();out=ifcopenshell.file.from_string(original)
    try:
        if not isinstance(requests,list) or not 1<=len(requests)<=75:raise ValueError("supply 1 to 75 independently specified tee nodes")
        if not out.schema.upper().startswith("IFC4"):raise ValueError("requires IFC4")
        scale=calculate_unit_scale(out)*1000.
        precision=max([1e-5]+[c.Precision*scale for c in out.by_type("IfcGeometricRepresentationContext",False) if c.Precision])
        tol=precision if overlap_tolerance_mm is None else float(overlap_tolerance_mm)
        if not math.isfinite(tol) or tol<0:raise ValueError("invalid physical overlap tolerance")
        cache={};nodes=[_tee_node(out,r,scale,precision,cache) for r in requests]
        cuts={};ids={}
        for node in nodes:
            for leg,end,take in zip(node["legs"],node["ends"],node["take"]):
                i=leg["o"].id();pair=cuts.setdefault(i,[0.,0.])
                if pair[end]>0:raise ValueError("two fittings claim the same straight endpoint")
                pair[end]=take
                if sum(pair)>=leg["length"]-precision:raise ValueError("tee takeoffs overlap or consume the entire intervening straight")
                # _r_apply_cuts needs the original longitudinal axis and sweep, not a guessed AABB.
                ids[i]=(leg["o"],None,None,None,leg["a"],leg["b"],leg["length"],None,leg["solid"])
        edits=_r_apply_cuts(out,ids,cuts,scale)
        if len(edits)!=len(cuts):raise ValueError("a member is shared or its existing placements prevent a safe trim")
        result=[_tee_create(out,node,scale) for node in nodes]
        out=ifcopenshell.file.from_string(out.to_string())
        _tee_validate_connections(out,result,precision,tol)
        return out,{"status":"applied","fittings":result,"trimmed_mm":sum(sum(v) for v in cuts.values()),
                    "added_fitting_axis_mm":sum(r["length_mm"] for r in result),
                    "verified_port_pairs":3*len(result),"verified_physical_interfaces":3*len(result)}
    except (ValueError,TypeError,RuntimeError,AttributeError,KeyError,IndexError,ImportError,ArithmeticError) as exc:
        return ifcopenshell.file.from_string(original),{"status":"unchanged","reason":str(exc)[:500]}


def add_orthogonal_tee(model,run_a,run_b,branch,run_takeoff_mm,branch_takeoff_mm,service_classes=None,overlap_tolerance_mm=None):
    """One node; explicit IFC distribution-system identity, not a class alias, governs hydraulic separation."""
    if service_classes is not None and not isinstance(service_classes,dict):raise ValueError("invalid optional service class map")
    result,report=add_orthogonal_tees(model,[dict(run_a=run_a,run_b=run_b,branch=branch,
                                run_takeoff_mm=run_takeoff_mm,branch_takeoff_mm=branch_takeoff_mm)],overlap_tolerance_mm)
    if report["status"]=="applied":report["fitting_guid"]=report["fittings"][0]["guid"]
    return result,report
