"""Materialize a solver-supplied rectilinear plan as IFC4 tangents, swept fittings and ports."""
import math


def _routing_guid(project, *labels):
    import uuid
    from ifcopenshell import guid
    return guid.compress(uuid.uuid5(uuid.NAMESPACE_URL,"/".join((project.GlobalId,*map(str,labels)))).hex)


def _routing_terminal_port(model, product, point, direction, scale, label, guid):
    import numpy as np
    from ifcopenshell.util.placement import get_local_placement
    from fitting_geometry import _fit_frame
    f=model.create_entity
    world=np.eye(4);n=np.asarray(direction,float);n=n/np.linalg.norm(n)
    x=np.cross(np.eye(3)[np.argmin(abs(n))],n);x/=np.linalg.norm(x)
    world[:3,0]=x;world[:3,1]=np.cross(n,x);world[:3,2]=n;world[:3,3]=np.asarray(point)/scale
    local=np.linalg.inv(get_local_placement(product.ObjectPlacement))@world
    loc=f("IfcLocalPlacement",PlacementRelTo=product.ObjectPlacement,RelativePlacement=_fit_frame(model,local))
    port=f("IfcDistributionPort",GlobalId=guid,Name=label,ObjectPlacement=loc,
           FlowDirection="NOTDEFINED")
    rel=next((r for r in product.IsNestedBy if all(x.is_a("IfcDistributionPort") for x in r.RelatedObjects)),None)
    if rel:rel.RelatedObjects=list(rel.RelatedObjects)+[port]
    else:f("IfcRelNests",GlobalId=_routing_guid(product,"boundary-port-rel",label),RelatingObject=product,RelatedObjects=[port])
    return port


def _routing_background(model,scene):
    from geometry_audit import _ga_collect
    # Bounds are conservative; an IFC wall with an opening may require measured
    # component boxes supplied in the brief. The final new solids are still audited.
    from row_occupancy import attach_row_footprints
    if scene.get("background_obstacles","ifc_bounds")=="declared":return attach_row_footprints(model,scene)
    if scene.get("background_obstacles","ifc_bounds")!="ifc_bounds":raise ValueError("invalid background_obstacles mode")
    if not any(e.Representation for e in model.by_type("IfcElement")):return scene
    _,items,missing,_,_=_ga_collect(model,{},False)
    if missing: raise ValueError(f"unable to inspect {missing} existing body geometries for routing")
    factor={"mm":1.,"m":1000.}[scene["unit"]]
    copied=attach_row_footprints(model,dict(scene),items);copied["obstacles"]=list(scene.get("obstacles",[]))
    for o,lo,hi,*_ in items.values():
        copied["obstacles"].append({"box":[float(x)/factor for x in (*lo,*hi)]})
    return copied


def _routing_sets(model,product,definitions,fields,scale):
    """Attach only explicitly declared, solver-sourced property sets and measurement fields."""
    f=model.create_entity
    kinds={"IfcLabel","IfcText","IfcIdentifier","IfcBoolean","IfcInteger","IfcReal","IfcLengthMeasure","IfcPositiveLengthMeasure"}
    for title,properties in definitions.items():
        if not title or not isinstance(properties,dict) or not properties: raise ValueError("invalid route property set")
        rows=[]
        for label,template in properties.items():
            typ=None;unit=None
            if isinstance(template,dict):typ=template["type"];unit=template.get("unit");template=template["value"]
            value=template
            if isinstance(template,str) and template.startswith("{") and template.endswith("}") and template[1:-1] in fields:
                value=fields[template[1:-1]]
            elif isinstance(template,str):
                value=template.format_map(fields)
            if typ is None:typ="IfcBoolean" if type(value) is bool else "IfcInteger" if type(value) is int else "IfcReal" if type(value) is float else "IfcLabel"
            if typ not in kinds:raise ValueError("unsupported explicit IFC property type")
            if unit:
                if typ not in ("IfcLengthMeasure","IfcPositiveLengthMeasure") or unit not in ("mm","m"):raise ValueError("ambiguous property unit")
                value=float(value)*(1 if unit=="mm" else 1000)/scale
            rows.append(f("IfcPropertySingleValue",Name=label,NominalValue=f(typ,value)))
        prop=f("IfcPropertySet",GlobalId=_routing_guid(product,title,"set"),Name=title,HasProperties=rows)
        f("IfcRelDefinesByProperties",GlobalId=_routing_guid(product,title,"defines"),RelatedObjects=[product],RelatingPropertyDefinition=prop)


def realize_service_networks(model,scene,beam_width=6,prepared_plan=None):
    """Return (new ifcopenshell.file, measurements); on failure return an unchanged copy.

    The model must already contain its spatial hierarchy and real background.
    For a generator task embed this helper and call it with the generator's own
    scene; source files and task-specific coordinates are never retrieved here.
    """
    import ifcopenshell as ifc
    import numpy as np
    from ifcopenshell.util.placement import get_local_placement
    from ifcopenshell.util.unit import calculate_unit_scale
    from geometry_audit import _ga_collect, audit_routes
    from fitting_geometry import add_tangent_elbow,_fit_frame
    from rectilinear_planner import plan_service_networks,_rp_dist
    original=model.to_string();out=ifc.file.from_string(original)
    def reject(detail):return ifc.file.from_string(original),{"status":"unverified","detail":str(detail)[:650]}
    try:
        if not model.schema.upper().startswith("IFC4"):return reject("requires an IFC4 model")
        sf={"mm":1., "m":1000.}[scene["unit"]]
        scale=calculate_unit_scale(out)*1000.
        project=next(iter(out.by_type("IfcProject")),None)
        contexts=[c for c in out.by_type("IfcGeometricRepresentationContext") if c.CoordinateSpaceDimension==3]
        ctx=next((c for c in contexts if c.ContextIdentifier=="Body"),None) or next(iter(contexts),None)
        if project is None or ctx is None:return reject("create the project and 3D representation context first")
        context_id=ctx.id()
        storeys=out.by_type("IfcBuildingStorey")
        if scene.get("storey"):storeys=[s for s in storeys if scene["storey"] in (s.GlobalId,s.Name)]
        if len(storeys)!=1:return reject("select one existing storey by Name or GlobalId")
        storey_id=storeys[0].GlobalId
        archive=_routing_background(out,scene)
        if prepared_plan is None:
            plan=plan_service_networks(archive,beam_width)
        else:
            import copy
            plan=copy.deepcopy(prepared_plan)
        if plan["status"]!="planned":return ifc.file.from_string(original),plan
        eligible={"IfcPipeSegment","IfcCableCarrierSegment","IfcCableSegment","IfcDuctSegment"}
        all_guids=[];physical_metadata={}; fittings=0
        for s in scene["services"]:
            label=s["name"];route=plan["services"][label];ifc_class=s["ifc_class"];section=s["profile"]
            if ifc_class not in eligible or section not in ("round","rectangle"):return reject(f"{label}: unsupported IFC segment class or section")
            if section=="round" and abs(s["width"]-s["height"])>1e-9:return reject(f"{label}: round sections require equal outside width and height")
            if any(system.Name==label for system in out.by_type("IfcDistributionSystem")):return reject(f"{label}: named IFC system already exists")
            storey=out.by_guid(storey_id);pr=out.by_type("IfcProject")[0]
            ctx=out.by_id(context_id)
            f=out.create_entity
            pts=[np.array(p,float) for p in route["polyline_mm"]]
            vectors=[(b-a)/np.linalg.norm(b-a) for a,b in zip(pts,pts[1:])]
            # Width stays horizontal on horizontal legs. Transport this frame back
            # from the first horizontal direction if the inlet includes a riser.
            horizontal=next((v for v in vectors if abs(v[2])<1e-7),None)
            if horizontal is None:return reject("row route needs a horizontal run")
            xaxis=np.cross([0.,0.,1.],horizontal);xaxis/=np.linalg.norm(xaxis)
            sys=f("IfcDistributionSystem",GlobalId=_routing_guid(pr,label,"system"),Name=label)
            segments=[]
            for idx,(a,b,v) in enumerate(zip(pts,pts[1:],vectors)):
                if idx:
                    old=vectors[idx-1];normal=np.cross(old,v)
                    xaxis=np.cross(normal,xaxis)+normal*np.dot(normal,xaxis)
                xaxis-=v*np.dot(v,xaxis);xaxis/=np.linalg.norm(xaxis)
                frame=np.eye(4);frame[:3,0]=xaxis;frame[:3,1]=np.cross(v,xaxis);frame[:3,2]=v;frame[:3,3]=a/scale
                place=f("IfcLocalPlacement",PlacementRelTo=storey.ObjectPlacement,
                        RelativePlacement=_fit_frame(out,np.linalg.inv(get_local_placement(storey.ObjectPlacement))@frame))
                if section=="round":profile=f("IfcCircleProfileDef",ProfileType="AREA",Radius=s["width"]*sf/(2*scale))
                else:profile=f("IfcRectangleProfileDef",ProfileType="AREA",XDim=s["width"]*sf/scale,YDim=s["height"]*sf/scale)
                body=f("IfcExtrudedAreaSolid",SweptArea=profile,Position=_fit_frame(out,np.eye(4)),
                       ExtrudedDirection=f("IfcDirection",DirectionRatios=(0.,0.,1.)),Depth=float(np.linalg.norm(b-a))/scale)
                shape=f("IfcShapeRepresentation",ContextOfItems=ctx,RepresentationIdentifier="Body",RepresentationType="SweptSolid",Items=[body])
                obj=f(ifc_class,GlobalId=_routing_guid(pr,label,"segment",idx),Name=f"{label} straight {idx+1}",
                      ObjectPlacement=place,Representation=f("IfcProductDefinitionShape",Representations=[shape]))
                if "object_type" in s:obj.ObjectType=s["object_type"]
                if "predefined_type" in s:obj.PredefinedType=s["predefined_type"]
                segments.append(obj)
            f("IfcRelContainedInSpatialStructure",GlobalId=_routing_guid(pr,label,"containment"),RelatingStructure=storey,RelatedElements=segments)
            f("IfcRelAssignsToGroup",GlobalId=_routing_guid(pr,label,"membership"),RelatingGroup=sys,RelatedObjects=segments)
            ids=[o.GlobalId for o in segments]; bends=[]
            for i,j in zip(ids,ids[1:]):
                out,report=add_tangent_elbow(out,i,j,s["bend_radius"]*sf)
                if report["status"]!="applied":return reject(f"{label}: {report.get('reason',report['status'])}")
                bends.append(report["fitting_guid"]);fittings+=1
            pr=out.by_type("IfcProject")[0]
            entry=_routing_terminal_port(out,out.by_guid(ids[0]),pts[0],-vectors[0],scale,
                                         s.get("entry_name",label+" entry"),_routing_guid(pr,label,"entry"))
            end_port=_routing_terminal_port(out,out.by_guid(ids[-1]),pts[-1],vectors[-1],scale,
                                      s.get("end_name",label+" termination"),_routing_guid(pr,label,"end"))
            for kind,keys,recs in (("segment",ids,route["segments"]),("fitting",bends,route["elbows"])):
                defs=s.get("psets",{}) if kind=="segment" else s.get("fitting_psets",{})
                for idx,(uid,rec) in enumerate(zip(keys,recs),1):
                    if not defs:continue
                    product=out.by_guid(uid)
                    start,end=(rec["start_mm"],rec["end_mm"]) if kind=="segment" else rec["tangencies_mm"]
                    fields={"tag":product.Name,"system":label,"kind":kind,"index":idx,"width_mm":s["width"]*sf,
                            "height_mm":s["height"]*sf,"radius_mm":s["bend_radius"]*sf,"level_mm":route["level_mm"],
                            "length_mm":rec["length_mm"] if kind=="segment" else math.pi*rec["radius_mm"]/2}
                    fields.update({k+"_"+a+"_mm":float(pt[j]) for k,pt in (("start",start),("end",end)) for j,a in enumerate("xyz")})
                    _routing_sets(out,product,defs,fields,scale)
            physical_metadata[label]={"segments":ids,"fittings":bends,"entry":entry.GlobalId,"termination":end_port.GlobalId}
            all_guids.extend(ids+bends)
        # Reopen the serialized, final IFC and compare its physical solids/ports,
        # including actual obstacles beyond the planner's conservative path model.
        out=ifc.file.from_string(out.to_string())
        tree,items,missing,eps,_=_ga_collect(out,{},True)
        if missing:return reject(f"{missing} physical bodies could not be reopened")
        route_ids=set(all_guids);routed=[r[0] for r in items.values() if r[0].GlobalId in route_ids]
        if len(routed)!=len(all_guids):return reject("some generated products have no measurable solid")
        tol=float(scene.get("overlap_tolerance",0))*sf
        if not math.isfinite(tol) or tol<0:return reject("invalid overlap tolerance")
        conflict=tree.clash_intersection_many(routed,[r[0] for r in items.values()],tolerance=max(eps,tol)/1000.,check_all=True)
        bad=[c for c in conflict if c.a.id()!=c.b.id() and c.distance*1000>max(eps,tol)+1e-5]
        if bad:return reject(f"reopened model: generated #{bad[0].a.id()} intersects #{bad[0].b.id()} by {bad[0].distance*1000:.2f} mm")
        from row_occupancy import occupied_cover,attach_row_footprints
        final_footprints=attach_row_footprints(out,scene,items).get("_measured_footprints_mm",{})
        for s in scene["services"]:
            label=s["name"];r=plan["services"][label]
            checked=audit_routes(out,{"check_connectivity":True,"check_ports":True,"require_entry_ports":True,
                                      "entry_points_mm":{label:r["entry_mm"]}})
            if checked["status"]!="passed":return reject(f"{label}: "+str(checked["diagnostics"])[:450])
            elements=physical_metadata[label]
            axes=[edge for data in items.values() if data[0].GlobalId in elements["segments"] for edge in data[5]]
            axis=scene["axis"]
            measured_rows=[]
            for row in scene["rows"]:
                measured_rows.append((row["id"],row["start"]*sf,row["end"]*sf,row["cross"]*sf))
            from rectilinear_planner import _rp_coverage
            straight=[(tuple((p[0],p[1],p[2]) if axis=="x" else (p[1],p[0],p[2])),
                       tuple((q[0],q[1],q[2]) if axis=="x" else (q[1],q[0],q[2]))) for p,q in axes]
            observed=_rp_coverage(measured_rows,straight,s["row_reach"]*sf)
            if not observed or min(observed.values())+1e-7<s["row_fraction"]:return reject(f"{label}: reopened row coverage deficient")
            if final_footprints:
                physical=occupied_cover(measured_rows,straight,s["row_reach"]*sf,final_footprints)
                if any(min(o["width_fraction"],o["device_fraction"])+1e-7<s["row_fraction"] for o in physical.values()):
                    return reject(f"{label}: reopened occupied-width/device-centre coverage deficient")
                elements["occupied_coverage"]=physical
            observed_gaps={}
            for t in s.get("terminals",[]):
                box=[q*sf for q in t["box"]]
                gap=min(_rp_dist(edge,box) for edge in axes)
                if gap>t["reach"]*sf+1e-4:return reject(f"{label}: reopened route misses terminal {t['id']}")
                observed_gaps[t["id"]]=round(gap,4)
            elements.update({"verified_coverage":observed,"verified_terminal_gap_mm":observed_gaps})
        plan.update({"status":"applied","physical_products":physical_metadata,"verified_fittings":fittings,"verified_crossings":0})
        return out,plan
    except (ImportError,RuntimeError,ValueError,KeyError,TypeError,IndexError,AttributeError,OSError) as e:
        return reject(e)
