"""Construct a physical tangent elbow between two equal-section IFC flow segments."""
import math


def _fit_guid(first, second, role):
    import uuid
    from ifcopenshell import guid
    key = "/".join(sorted((first.GlobalId, second.GlobalId))) + "/" + role
    return guid.compress(uuid.uuid5(uuid.NAMESPACE_URL,key).hex)


def _fit_frame(model, matrix):
    f=model.create_entity
    def xyz(a): return tuple(map(float,a))
    return f("IfcAxis2Placement3D",Location=f("IfcCartesianPoint",Coordinates=xyz(matrix[:3,3])),
             Axis=f("IfcDirection",DirectionRatios=xyz(matrix[:3,2])),
             RefDirection=f("IfcDirection",DirectionRatios=xyz(matrix[:3,0])))


def _fit_ports(model, fittings, one, two, points, dirs, scale):
    import numpy as np
    from ifcopenshell.util.placement import get_local_placement
    f=model.create_entity
    for n,(segment,world,direction) in enumerate(zip((one,two),points,dirs)):
        ports=[]
        for role,host,normal in (("leg",segment,direction),("fitting",fittings,-direction)):
            reference=np.eye(3)[np.argmin(abs(normal))]
            x=np.cross(reference,normal);x/=np.linalg.norm(x)
            matrix=np.eye(4);matrix[:3,0]=x;matrix[:3,1]=np.cross(normal,x);matrix[:3,2]=normal;matrix[:3,3]=world/scale
            local=np.linalg.inv(get_local_placement(host.ObjectPlacement))@matrix
            place=f("IfcLocalPlacement",PlacementRelTo=host.ObjectPlacement,RelativePlacement=_fit_frame(model,local))
            gid=_fit_guid(one,two,f"port-{n}-{role}")
            port=f("IfcDistributionPort",GlobalId=gid,Name="Tangent connection",
                   ObjectPlacement=place,FlowDirection="NOTDEFINED")
            # IFC4 nesting makes each port discoverable from its owning product.
            group=next((r for r in host.IsNestedBy if r.is_a("IfcRelNests") and
                       all(x.is_a("IfcDistributionPort") for x in r.RelatedObjects)),None)
            if group:group.RelatedObjects=list(group.RelatedObjects)+[port]
            else:f("IfcRelNests",GlobalId=_fit_guid(one,two,f"ports-{host.GlobalId}"),
                   RelatingObject=host,RelatedObjects=[port])
            ports.append(port)
        f("IfcRelConnectsPorts",GlobalId=_fit_guid(one,two,f"connect-{n}"),RelatingPort=ports[0],RelatedPort=ports[1])


def add_tangent_elbow(model,first_global_id,second_global_id,bend_radius_mm,service_classes=None):
    """Return (independent IFC copy, report); radii and coordinates use millimetres.

    A bend replaces an isolated orthogonal two-leg corner only. Branch tees,
    mismatched sections, pre-existing physical connection ports and rolled
    rectangular profiles require their own fitting details. The completed
    model uses the original product frames and project length/angle units.
    """
    import numpy as np
    import ifcopenshell
    from ifcopenshell.util.placement import get_axis2placement,get_local_placement
    from ifcopenshell.util.system import get_ports
    from ifcopenshell.util.unit import calculate_unit_scale
    from geometry_audit import _ga_number, _ga_distance
    from route_repair import _r_junction_cuts, _r_apply_cuts
    copy=ifcopenshell.file.from_string(model.to_string())
    def reject(reason):return ifcopenshell.file.from_string(model.to_string()),{"status":"unchanged","reason":reason}
    radius=_ga_number(bend_radius_mm,"bend_radius_mm")
    if radius<=0:return reject("radius must exceed zero")
    spec={"service_classes":service_classes or {},"overlap_tolerance_mm":0.}
    items,segments,_,scale,precision=_r_junction_cuts(copy,spec)
    def resolve(label):
        try:return copy.by_guid(label)
        except RuntimeError:
            matches=[leg[0] for leg in segments.values() if leg[0].Name==label]
            if len(matches)!=1:raise KeyError("need a unique name or GlobalId")
            return matches[0]
    try:
        one,two=resolve(first_global_id),resolve(second_global_id)
        a,b=segments[one.id()],segments[two.id()]
    except (RuntimeError,KeyError):return reject("select two straight longitudinal sweeps by GlobalId or unique exact Name")
    if a[3]!=b[3] or one.is_a()!=two.is_a() or one.id()==two.id():return reject("sections must belong to the same service and IFC class")

    limit=max(precision,1e-5)
    gap,ia,ib=min((np.linalg.norm(pa-pb),i,j) for i,pa in enumerate(a[4:6]) for j,pb in enumerate(b[4:6]))
    if gap>limit: return reject("centreline endpoints do not coincide")
    corner=(a[4+ia]+b[4+ib])/2
    for host in (one,two):
        for port in get_ports(host):
            if not port.ObjectPlacement or not port.ObjectPlacement.is_a("IfcLocalPlacement"):
                return reject("existing port has unknown placement")
            if np.linalg.norm(get_local_placement(port.ObjectPlacement)[:3,3]*scale-corner)<=radius+limit:
                return reject("existing connection falls within the requested bend")
    u=a[5-ia]-corner; v=b[5-ib]-corner
    if min(np.linalg.norm(u),np.linalg.norm(v))<=radius+limit:return reject("insufficient tangent length")
    u=u/np.linalg.norm(u);v=v/np.linalg.norm(v)
    if abs(np.dot(u,v))>1e-6:return reject("only right-angle bends are supported")
    for i,record in items.items():
        if i not in (one.id(),two.id()) and record[4]==a[3] and record[5] and _ga_distance(corner,record[5])[0]<limit:
            return reject("more than two members meet at this point; use a tee or manifold")
    profiles=[leg[8].SweptArea for leg in (a,b)]
    circle=profiles[0].is_a("IfcCircleProfileDef")
    if circle:
        if not profiles[1].is_a("IfcCircleProfileDef") or abs(profiles[0].Radius-profiles[1].Radius)*scale>limit:
            return reject("different pipe sections")
        if radius<=profiles[0].Radius*scale:return reject("bend radius must exceed the pipe radius")
    else:
        if not all(p.is_a("IfcRectangleProfileDef") for p in profiles):return reject("unsupported section")
        if any(abs(getattr(profiles[0],dim)-getattr(profiles[1],dim))*scale>limit for dim in ("XDim","YDim")):
            return reject("different rectangular section dimensions")
        if radius<=max(profiles[0].XDim,profiles[0].YDim)*scale/2:return reject("bend radius too small for rectangular section")
    tangent1=corner+radius*u;tangent2=corner+radius*v
    center=corner+radius*(u+v);mid=center-radius*(u+v)/math.sqrt(2)
    rot_axis=np.cross(-u,v); rot_axis/=np.linalg.norm(rot_axis)
    f=copy.create_entity
    body_rep=next(r for r in one.Representation.Representations if r.RepresentationIdentifier=="Body")
    cuts={one.id():[0.,0.],two.id():[0.,0.]}
    cuts[one.id()][ia]=radius; cuts[two.id()][ib]=radius
    if len(_r_apply_cuts(copy,segments,cuts,scale))!=2:return reject("unable to safely move original product datums")
    # The fitting's frame is world-aligned at the first tangent, relative to
    # the model's existing spatial hierarchy. Position and all local coordinates
    # below are in the declared IFC length unit.
    frame=np.eye(4);frame[:3,3]=tangent1/scale
    parent=one.ObjectPlacement.PlacementRelTo
    place=f("IfcLocalPlacement",PlacementRelTo=parent,RelativePlacement=_fit_frame(copy,np.linalg.inv(get_local_placement(parent))@frame))
    local=lambda p:tuple(map(float,(p-tangent1)/scale))
    coords=f("IfcCartesianPointList3D",CoordList=[local(p) for p in (tangent1,mid,tangent2)])
    arc=f("IfcIndexedPolyCurve",Points=coords,Segments=[f("IfcArcIndex",(1,2,3))],SelfIntersect=False)
    if circle:
        solid=f("IfcSweptDiskSolid",Directrix=arc,Radius=profiles[0].Radius)
        body_type="AdvancedSweptSolid"
    else:
        # Carry the actual tangent face around the directed arc. The rectangular section's roll at
        # both ends must agree with a rigid quarter-turn around the bend axis.
        def section_dirs(leg):
            product,solid=leg[0],leg[8]
            axes=get_local_placement(product.ObjectPlacement)[:3,:3] @ (get_axis2placement(solid.Position)[:3,:3] if solid.Position else np.eye(3))
            pos=solid.SweptArea.Position
            k=np.asarray(pos.RefDirection.DirectionRatios if pos and pos.RefDirection else [1.,0.],float);k/=np.linalg.norm(k)
            return axes[:,:2] @ k,axes[:,:2] @ [-k[1],k[0]]
        x,y=section_dirs(a); out_x,out_y=section_dirs(b)
        rotate=lambda q: np.cross(rot_axis,q)+rot_axis*np.dot(rot_axis,q)
        if abs(np.dot(rotate(x),out_x))<1-1e-6 or abs(np.dot(rotate(y),out_y))<1-1e-6:
            return reject("rectangular profile roll differs at the two tangent faces")
        if abs(u[2])<1e-8 and abs(v[2])<1e-8 and max(abs(x[2]),abs(y[2]))>1-1e-7:
            # Horizontal planar elbow: use an exact annular sector and the
            # measured vertical tangent-face dimension. This eliminates kernel
            # ambiguity in the FixedReference sweep's rectangular profile roll.
            width_raw,height_raw=(profiles[0].XDim,profiles[0].YDim) if abs(y[2])>.99 else (profiles[0].YDim,profiles[0].XDim)
            half=float(width_raw)*scale/2
            if radius<=half:return reject("specified bend radius does not leave a positive inside radius")
            e1=(tangent1-center)/radius;e2=(tangent2-center)/radius
            def xy(rad,angle):
                pt=center+rad*(math.cos(angle)*e1+math.sin(angle)*e2)
                return local(pt)[:2]
            outer=[xy(radius+half,t) for t in (0.,math.pi/4,math.pi/2)]
            inner=[xy(radius-half,t) for t in (math.pi/2,math.pi/4,0.)]
            outline=f("IfcIndexedPolyCurve",Points=f("IfcCartesianPointList2D",CoordList=outer+inner),
                Segments=[f("IfcArcIndex",(1,2,3)),f("IfcLineIndex",(3,4)),f("IfcArcIndex",(4,5,6)),f("IfcLineIndex",(6,1))],SelfIntersect=False)
            prof=f("IfcArbitraryClosedProfileDef",ProfileType="AREA",OuterCurve=outline)
            base=np.eye(4); base[2,3]=-float(height_raw)/2
            solid=f("IfcExtrudedAreaSolid",SweptArea=prof,Position=_fit_frame(copy,base),
                    ExtrudedDirection=f("IfcDirection",DirectionRatios=(0.,0.,1.)),Depth=float(height_raw))
            body_type="SweptSolid"
        else:
            # The fixed reference is the bend-plane normal, perpendicular to the
            # tangent along the complete arc. A 2D profile placement carries roll.
            basis_y=np.cross(-u,rot_axis)
            ref2=[float(np.dot(x,rot_axis)),float(np.dot(x,basis_y))]
            profile_position=f("IfcAxis2Placement2D",Location=f("IfcCartesianPoint",Coordinates=(0.,0.)),
                               RefDirection=f("IfcDirection",DirectionRatios=tuple(ref2)))
            flat=f("IfcRectangleProfileDef",ProfileType="AREA",Position=profile_position,
                   XDim=profiles[0].XDim,YDim=profiles[0].YDim)
            solid=f("IfcFixedReferenceSweptAreaSolid",SweptArea=flat,Position=_fit_frame(copy,np.eye(4)),
                    Directrix=arc,FixedReference=f("IfcDirection",DirectionRatios=tuple(map(float,rot_axis))))
            body_type="AdvancedSweptSolid"
    area=f("IfcShapeRepresentation",ContextOfItems=body_rep.ContextOfItems,RepresentationIdentifier="Body",RepresentationType=body_type,Items=[solid])
    axrep=f("IfcShapeRepresentation",ContextOfItems=body_rep.ContextOfItems,RepresentationIdentifier="Axis",RepresentationType="Curve3D",Items=[arc])
    fitting_cls=one.is_a().replace("Segment","Fitting")
    fitting=f(fitting_cls,GlobalId=_fit_guid(one,two,"elbow"),Name=f"Elbow {one.Name or one.id()} / {two.Name or two.id()}",
              ObjectPlacement=place,Representation=f("IfcProductDefinitionShape",Representations=[area,axrep]))
    try:fitting.PredefinedType="BEND"
    except (TypeError,RuntimeError):fitting.PredefinedType="USERDEFINED";fitting.ObjectType="Elbow"
    for rel in getattr(one,"ContainedInStructure",[]) or []:
        rel.RelatedElements=list(rel.RelatedElements)+[fitting]
    for rel in getattr(one,"HasAssignments",[]) or []:
        if rel.is_a("IfcRelAssignsToGroup") and rel.RelatingGroup.is_a("IfcSystem"):
            rel.RelatedObjects=list(rel.RelatedObjects)+[fitting]
    _fit_ports(copy,fitting,one,two,(tangent1,tangent2),(u,v),scale)
    from geometry_audit import _ga_collect
    tree,physical,_,eps,_=_ga_collect(copy,service_classes or {},False)
    affected=[one,two,fitting]
    if any(o.id() not in physical for o in affected):return reject("one of the three resulting solid bodies could not be tessellated")
    # Evaluate the result on actual geometry. Prevent both a detached tangent
    # and a bend passing through an obstacle even if semantic ports coincide.
    others=[x[0] for x in physical.values() if x[0].id()!=fitting.id()]
    for c in tree.clash_intersection_many([fitting],others,tolerance=max(eps,1e-5)/1000,check_all=True):
        if c.distance*1000>max(eps,1e-5):
            return reject(f"proposed bend intersects #{c.b.id()} by {c.distance*1000:.3f} mm; revise route or radius")
    touched=tree.clash_collision_many([fitting], [one,two], allow_touching=True)
    near=tree.clash_clearance_many([fitting], [one,two], clearance=max(eps*2,1e-4)/1000,check_all=True)
    contacts={i for c in (*touched,*near) for i in (c.a.id(),c.b.id())}
    if not all(o.id() in contacts for o in (one,two)):return reject("tangent faces do not both contact the generated fitting")
    return copy,{"status":"applied","verified_tangent_contacts":2,"fitting_guid":fitting.GlobalId,"endpoints_mm":[tangent1.tolist(),tangent2.tolist()],
                 "trimmed_tangents_mm":2*radius,"arc_length_mm":math.pi*radius/2,
                 "centreline_saving_mm":radius*(2-math.pi/2)}
