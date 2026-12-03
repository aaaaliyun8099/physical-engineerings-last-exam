"""Realize one independently supplied branch graph as three-port fittings and true tangent straights."""
import math


def realize_tee_graph(model, graph, service):
    """Return (fresh model, report); only known equipment port positions can count as a physical hookup."""
    import numpy as np
    import ifcopenshell
    from ifcopenshell.util.placement import get_local_placement
    from ifcopenshell.util.unit import calculate_unit_scale
    from ifcopenshell.util.system import get_ports,get_connected_port
    from fitting_geometry import add_tangent_elbow
    from network_ifc import _routing_terminal_port,_routing_sets
    from tee_geometry import _tee_frame,_tee_guid,add_orthogonal_tees
    original=model.to_string();out=ifcopenshell.file.from_string(original)
    def failed(reason):return ifcopenshell.file.from_string(original),{"status":"unchanged","reason":str(reason)[:600]}
    try:
        name=service["name"];sections=service["sections"]; cls=service["ifc_class"]
        if cls not in ("IfcPipeSegment","IfcCableCarrierSegment","IfcCableSegment","IfcDuctSegment"):return failed("unsupported IFC section type")
        if not name or any(x.Name==name for x in out.by_type("IfcDistributionSystem")):return failed("duplicate or empty system name")
        scale=calculate_unit_scale(out)*1000.;storeys=out.by_type("IfcBuildingStorey")
        if service.get("storey"):storeys=[s for s in storeys if service["storey"] in (s.Name,s.GlobalId)]
        if len(storeys)!=1:return failed("specify one receiving storey")
        project=out.by_type("IfcProject")[0];storey=storeys[0];f=out.create_entity
        seed=(project.GlobalId,name,"branch-graph")
        contexts=[v for v in out.by_type("IfcGeometricRepresentationContext") if v.CoordinateSpaceDimension==3]
        ctx=next((v for v in contexts if v.ContextIdentifier=="Body"),contexts[0])
        system=f("IfcDistributionSystem",GlobalId=_tee_guid(seed,"system"),Name=name)
        objects=[]; IDs={}
        for rec in graph["straight"]:
            i=rec["index"];a=np.asarray(rec["start_mm"]);b=np.asarray(rec["end_mm"])
            a=a.astype(float);b=b.astype(float);d=b-a;length=np.linalg.norm(d)
            if not math.isfinite(length) or length<=0:return failed("invalid straight length")
            d=d/length;spec=sections[rec["section_key"]];width=float(spec["width_mm"]);height=float(spec["height_mm"]);kind=spec["shape"]
            if kind not in ("round","rectangle") or min(width,height)<=0:return failed("invalid section")
            if cls=="IfcPipeSegment" and kind!="round":return failed("a non-round pipe needs a separately supported section")
            if kind=="round" and abs(width-height)>1e-4:return failed("round profile has unequal diameter dimensions")
            if "width_axis" in spec:x=np.asarray(spec["width_axis"],float)
            elif abs(d[2])<1-1e-8:x=np.cross([0.,0.,1.],d)
            elif kind=="round":x=np.array([1.,0.,0.])
            else:return failed("vertical rectangular leg needs an explicit cross-section width axis")
            x=x-np.dot(x,d)*d
            if np.linalg.norm(x)<=1e-7:return failed("width orientation parallel to leg")
            x=x/np.linalg.norm(x);frame=np.eye(4);frame[:3,0]=x;frame[:3,1]=np.cross(d,x);frame[:3,2]=d;frame[:3,3]=a/scale
            place=f("IfcLocalPlacement",PlacementRelTo=storey.ObjectPlacement,
                    RelativePlacement=_tee_frame(f,np.linalg.inv(get_local_placement(storey.ObjectPlacement))@frame))
            wall=float(spec.get("wall_mm",0.))
            if not 0<=wall<min(width,height)/2:return failed("invalid bore thickness")
            definition={"ProfileType":"AREA"}
            if wall:definition["WallThickness"]=wall/scale
            if kind=="round":
                definition["Radius"]=width/(2*scale);profile=f("IfcCircleHollowProfileDef" if wall else "IfcCircleProfileDef",**definition)
            else:
                definition.update(XDim=width/scale,YDim=height/scale);profile=f("IfcRectangleHollowProfileDef" if wall else "IfcRectangleProfileDef",**definition)
            solid=f("IfcExtrudedAreaSolid",SweptArea=profile,Position=_tee_frame(f,np.eye(4)),
                    ExtrudedDirection=f("IfcDirection",DirectionRatios=(0.,0.,1.)),Depth=float(length/scale))
            body=f("IfcShapeRepresentation",ContextOfItems=ctx,RepresentationIdentifier="Body",RepresentationType="SweptSolid",Items=[solid])
            obj=f(cls,GlobalId=_tee_guid(seed,"leg-"+str(i)),Name=f"{name} straight {i+1}",ObjectPlacement=place,
                  Representation=f("IfcProductDefinitionShape",Representations=[body]))
            if spec.get("predefined_type"):obj.PredefinedType=spec["predefined_type"]
            if spec.get("object_type"):obj.ObjectType=spec["object_type"]
            objects.append(obj);IDs[i]=obj.GlobalId
        f("IfcRelContainedInSpatialStructure",GlobalId=_tee_guid(seed,"spatial"),RelatingStructure=storey,RelatedElements=objects)
        f("IfcRelAssignsToGroup",GlobalId=_tee_guid(seed,"assignment"),RelatingGroup=system,RelatedObjects=objects)
        requests=[]
        for t in graph["tees"]:
            branch_section=graph["straight"][t["branch"]]["section_key"]; rules=service["takeoffs"][branch_section]
            requests.append({"run_a":IDs[t["run_a"]],"run_b":IDs[t["run_b"]],"branch":IDs[t["branch"]],
                             "run_takeoff_mm":rules["run_mm"],"branch_takeoff_mm":rules["branch_mm"]})
        tees=[];tol=service.get("overlap_tolerance_mm")
        if requests:
            out,tresult=add_orthogonal_tees(out,requests,tol)
            if tresult["status"]!="applied":return failed(tresult["reason"])
            tees=tresult["fittings"]
        elbows=[]
        for e in graph["elbows"]:
            a,b=e["legs"];spec=sections[graph["straight"][a]["section_key"]]
            if spec.get("wall_mm"):return failed("elbow for explicitly hollow sections needs a matching hollow elbow implementation")
            out,data=add_tangent_elbow(out,IDs[a],IDs[b],spec["bend_radius_mm"])
            if data["status"]!="applied":return failed(data["reason"])
            elbows.append(data)
        actual=service["entry_mm"]
        entry=[e for e in graph["ends"] if np.linalg.norm(np.array(e["point_mm"][:len(actual)])-actual)<1e-4]
        if len(entry)!=1:return failed("true feed must match one graph endpoint")
        ends=[]
        for e in graph["ends"]:
            elem=out.by_guid(IDs[e["leg"]]);leg=graph["straight"][e["leg"]];p=np.asarray(e["point_mm"]);a=np.asarray(leg["start_mm"]);b=np.asarray(leg["end_mm"])
            q=b if np.linalg.norm(p-a)<1e-4 else a;direc=p-q;direc=direc/np.linalg.norm(direc)
            label=f"{name} source" if e==entry[0] else f"{name} terminal {e['leg']}"
            port=_routing_terminal_port(out,elem,p,direc,scale,label,_tee_guid(seed,"end-"+str(e["leg"])+"-"+str(tuple(e["point_mm"]))))
            ends.append(dict(point_mm=e["point_mm"],port=port.GlobalId,source=e==entry[0]))
        # A nearby equipment box is not a physical hookup. Accept a supplied real
        # equipment port only when it coincides with one actual service termination.
        hookups=[]
        for item in service.get("equipment_ports",[]):
            equipment=out.by_guid(item["equipment"]);dest=out.by_guid(item["port"])
            if dest not in get_ports(equipment) or get_connected_port(dest):return failed("equipment nozzle is missing or already occupied")
            q=get_local_placement(dest.ObjectPlacement)
            choices=[e for e in ends if not e["source"] and np.linalg.norm(np.array(e["point_mm"])-q[:3,3]*scale)<1e-4]
            if len(choices)!=1:return failed("equipment nozzle has no coincident authored route termination")
            port=out.by_guid(choices[0]["port"])
            if get_connected_port(port) or np.dot(get_local_placement(port.ObjectPlacement)[:3,2],q[:3,2])>-1+1e-7:return failed("equipment nozzle faces are misaligned")
            out.create_entity("IfcRelConnectsPorts",GlobalId=_tee_guid(seed,"nozzle-"+dest.GlobalId),RelatingPort=port,RelatedPort=dest)
            hookups.append(dest.GlobalId)
        out=ifcopenshell.file.from_string(out.to_string()); physical={name:[]}
        # Readback of fabricated route geometry allows explicit reporting of straight
        # coverage versus primary centreline path, including the genuine curved/tee arms.
        from geometry_audit import _ga_collect
        tree,items,missing,eps,_=_ga_collect(out,{},True)
        if missing:return failed("unreadable represented products")
        gids=set(IDs.values())|{t["guid"] for t in tees}|{e["fitting_guid"] for e in elbows}
        routes=[r for r in items.values() if r[0].GlobalId in gids]
        if len(routes)!=len(gids):return failed("incomplete geometry after IFC serialization")
        all_lines=[(a,b) for r in routes for a,b in r[5]]
        straight_lines=[(a,b) for r in routes if r[0].is_a("IfcFlowSegment") for a,b in r[5]]
        length=sum(np.linalg.norm(b-a) for a,b in all_lines)
        invalid=[]
        for c in tree.clash_intersection_many([r[0] for r in routes],[r[0] for r in items.values()],
                                               tolerance=max(eps,tol or 0.)/1000.,check_all=True):
            if c.a.id()!=c.b.id() and c.distance*1000>max(eps,tol or 0.)+1e-5:invalid.append((c.a.id(),c.b.id(),round(c.distance*1000,3)))
        if invalid:return failed(f"new physical network collides: {invalid[:3]}")
        return out,{"status":"applied","service":name,"segs":IDs,"tee_fittings":tees,"elbows":elbows,"end_ports":ends,
                    "equipment_hookups":hookups,"line_length_mm":round(float(length),3),
                    "physical_port_pairs":3*len(tees)+2*len(elbows)+len(hookups),
                    "straight_axes_mm":[[a.tolist(),b.tolist()] for a,b in straight_lines],
                    "all_axes_mm":[[a.tolist(),b.tolist()] for a,b in all_lines]}
    except (ValueError,KeyError,TypeError,AttributeError,IndexError,RuntimeError,ImportError,ArithmeticError) as exc:
        return failed(exc)
