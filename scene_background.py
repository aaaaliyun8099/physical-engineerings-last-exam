"""Compile a declarative, source-referenced physical scene into IFC4.

All scene quantities use scene["units"]. Output project geometry and translations
use millimetres, including nested raw IfcCartesianPoint coordinates. Coordinates
are storey-local; its optional rigid frame places the entire storey in the world.
"""
import math
from pathlib import Path
import string
import uuid

import ifcopenshell
import ifcopenshell.guid


def _sc_num(value, positive=False):
    if type(value) not in (int, float) or not math.isfinite(value) or (positive and value <= 0):
        raise ValueError("expected a finite" + (" positive" if positive else "") + " number")
    return float(value)


def _sc_vec(value, length):
    if not isinstance(value, (list, tuple)) or len(value) != length:
        raise ValueError(f"expected {length} coordinates")
    return tuple(_sc_num(v) for v in value)


def _sc_unit(v):
    v = _sc_vec(v, 2)
    length = math.hypot(*v)
    if length < 1e-12:
        raise ValueError("direction must be nonzero")
    return v[0]/length, v[1]/length


def _sc_sources(spec, known):
    refs = spec.get("evidence")
    if isinstance(refs, str):
        refs = [refs]
    if not isinstance(refs,list) or not refs or any(not isinstance(s,str) or s not in known for s in refs):
        raise ValueError("evidence must reference entries in the scene sources map")
    return refs


def _sc_fmt(text, context):
    if not isinstance(text, str):
        raise ValueError("tag or property template must be a string")
    for _, name, fmt, conv in string.Formatter().parse(text):
        if name is not None and (name not in context or conv or "{" in fmt or len(fmt)>8
                                 or (fmt and (name!="i" or not fmt.endswith("d") or not fmt[:-1].isdigit() or int(fmt[:-1])>16))):
            raise ValueError(f"unsupported template field {name!r}")
    return text.format_map(context)


def _sc_yaw(spec):
    if "front" in spec and "yaw_deg" in spec: raise ValueError("specify front or yaw_deg, not both")
    if "front" in spec:
        fx,fy=_sc_unit(spec["front"])
        return math.degrees(math.atan2(-fx,fy))
    return _sc_num(spec.get("yaw_deg",0))


def expand_scene(scene):
    """Resolve bays and shared edge stations while retaining input coordinates and evidence."""
    sources = scene["sources"]
    if not isinstance(sources,dict) or not sources or any(not isinstance(v,str) or not v.strip() for v in sources.values()):
        raise ValueError("declare a nonempty sources map with drawing or brief references")
    anchors, catalog = scene.get("anchors", {}), scene["catalog"]
    for anchor in anchors.values(): _sc_sources(anchor, sources)
    tags=set()
    output=[]
    def place(item, ctx, fallback_refs=()):
        spec=catalog[item["type"]]
        refs=list(dict.fromkeys([*_sc_sources(spec,sources), *fallback_refs,
                                 *(_sc_sources(item,sources) if "evidence" in item else [])]))
        tag=_sc_fmt(item["tag"],ctx)
        if not tag or tag in tags: raise ValueError(f"duplicate or empty product tag {tag!r}")
        tags.add(tag); ctx={**ctx,"tag":tag}
        # Psets are additive at property granularity across type and occurrence.
        psets={k:dict(v) for k,v in spec.get("psets",{}).items()}
        for k,v in item.get("psets",{}).items(): psets.setdefault(k,{}).update(v)
        detail={**spec,**item,"tag":tag,"psets":psets,"context":ctx,"evidence":refs}
        detail["at"]=_sc_vec(detail["at"],3)
        orientation=item if any(k in item for k in ("front","yaw_deg")) else spec
        detail["yaw_deg"]=_sc_yaw(orientation)
        output.append(detail)

    for item in scene.get("items",[]):
        _sc_sources(item,sources)
        place(item,{"i":1,"row":""})
    for row in scene.get("rows",[]):
        refs=_sc_sources(row,sources)
        u=_sc_unit(row["axis"]); start=_sc_vec(row["start"],3)
        station=0.; counters={}
        def anchored(name):
            a=anchors[name]; point=_sc_vec(a["point"],2); direction=_sc_unit(a["direction"])
            den=u[0]*direction[1]-u[1]*direction[0]
            if abs(den)<1e-10: raise ValueError(f"row {row['id']}: parallel to anchor {name}")
            return ((point[0]-start[0])*direction[1]-(point[1]-start[1])*direction[0])/den
        for step in row["steps"]:
            if "gap" in step:
                gap=_sc_num(step["gap"])
                if gap<0:raise ValueError("negative gap")
                station+=gap; continue
            if "to_anchor" in step:
                n=anchored(step["to_anchor"])
                if n<station-1e-7:raise ValueError(f"row {row['id']}: anchor lies behind accumulated bays")
                station=n; refs=list(dict.fromkeys(refs+_sc_sources(anchors[step["to_anchor"]],sources))); continue
            count=step.get("count",1)
            if type(count)!=int or not 1<=count<=10000:raise ValueError("invalid bay repetition count")
            spec=catalog[step["type"]]
            if any(k in step for k in ("front","yaw_deg")):
                orientation={k:step[k] for k in ("front","yaw_deg") if k in step}
            elif "front" in row:
                orientation={"front": row["front"]}
            elif any(k in spec for k in ("front","yaw_deg")):
                orientation={k:spec[k] for k in ("front","yaw_deg") if k in spec}
            else: orientation={"yaw_deg":math.degrees(math.atan2(u[1],u[0]))}
            theta=math.radians(_sc_yaw(orientation))
            width=step.get("pitch")
            if width is None:
                if spec["shape"]!="box":raise ValueError("non-box bay requires an explicit pitch")
                w,depth,_=_sc_vec(step.get("size",spec.get("size")),3)
                width=(w*abs(u[0]*math.cos(theta)+u[1]*math.sin(theta))
                       +depth*abs(-u[0]*math.sin(theta)+u[1]*math.cos(theta)))
            width=_sc_num(width,True)
            counter=step.get("counter",step["type"])
            for _ in range(count):
                counters[counter]=counters.get(counter,0)+1
                offset=station+width/2
                item={**step,"at":[start[0]+u[0]*offset,start[1]+u[1]*offset,start[2]]}
                item.update(orientation)
                place(item,{"i":counters[counter],"row":row["id"]},refs)
                station+=width
        if "end_anchor" in row and not math.isclose(anchored(row["end_anchor"]),station,abs_tol=1e-7):
            raise ValueError(f"row {row['id']}: measured final edge disagrees with its anchor")
    return output


def build_background(scene):
    """Return (model, storey, body_context, products indexed by their submitted tags)."""
    scale={"mm":1.,"m":1000.,"ft":304.8}[scene["units"]]
    identity=scene["id"]
    if not isinstance(identity,str) or not identity:raise ValueError("supply a stable scene id")
    records=expand_scene(scene)
    f=ifcopenshell.file(schema="IFC4"); make=f.create_entity
    def gid(*parts):
        seed="".join(str(len(x))+":"+x for x in (identity,*parts))
        return ifcopenshell.guid.compress(uuid.uuid5(uuid.NAMESPACE_URL,seed).hex)
    def pt(v): return make("IfcCartesianPoint",Coordinates=tuple(float(x)*scale for x in v))
    def axes(v,angle=0.):
        theta=math.radians(angle)
        return make("IfcAxis2Placement3D",Location=pt(v),Axis=make("IfcDirection",DirectionRatios=(0.,0.,1.)),RefDirection=make("IfcDirection",DirectionRatios=(math.cos(theta),math.sin(theta),0.)))
    def placement(parent,v,angle=0.):
        return make("IfcLocalPlacement",PlacementRelTo=parent,RelativePlacement=axes(v,angle))
    def agg(parent, child):
        return make("IfcRelAggregates",GlobalId=gid("aggregate",parent.GlobalId,child.GlobalId),
                    RelatingObject=parent,RelatedObjects=[child])
    ctx=make("IfcGeometricRepresentationContext",ContextType="Model",CoordinateSpaceDimension=3,
             Precision=1e-5,WorldCoordinateSystem=axes((0,0,0)))
    body=make("IfcGeometricRepresentationSubContext",ContextIdentifier="Body",ContextType="Model",
              ParentContext=ctx,TargetView="MODEL_VIEW")
    units=make("IfcUnitAssignment",Units=[make("IfcSIUnit",UnitType="LENGTHUNIT",Prefix="MILLI",Name="METRE"),
                                         make("IfcSIUnit",UnitType="PLANEANGLEUNIT",Name="RADIAN")])
    names=scene["spatial"]
    project=make("IfcProject",GlobalId=gid("project"),Name=names["project"],RepresentationContexts=[ctx],UnitsInContext=units)
    site=make("IfcSite",GlobalId=gid("site"),Name=names["site"],CompositionType="ELEMENT",ObjectPlacement=placement(None,(0,0,0)));agg(project,site)
    building=make("IfcBuilding",GlobalId=gid("building"),Name=names["building"],CompositionType="ELEMENT",
                  ObjectPlacement=placement(site.ObjectPlacement,(0,0,0)));agg(site,building)
    frame=scene.get("frame",{})
    if frame:_sc_sources(frame,scene["sources"])
    origin=_sc_vec(frame.get("origin",[0,0,0]),3)
    storey=make("IfcBuildingStorey",GlobalId=gid("storey"),Name=names["storey"],CompositionType="ELEMENT",
                ObjectPlacement=placement(building.ObjectPlacement,origin,_sc_num(frame.get("yaw_deg",0))),Elevation=origin[2]*scale)
    agg(building,storey)
    parts={}; shape_info={}
    def scalar(val,context,tag_type=None):
        if isinstance(val,str):val=_sc_fmt(val,context)
        ty=tag_type or {str:"IfcLabel",bool:"IfcBoolean",int:"IfcInteger",float:"IfcReal"}.get(type(val))
        if ty in {"IfcLengthMeasure","IfcPositiveLengthMeasure"}:val=_sc_num(val)*scale
        if not ty or (tag_type and tag_type not in {"IfcLabel","IfcText","IfcIdentifier","IfcBoolean","IfcReal","IfcInteger","IfcLengthMeasure","IfcPositiveLengthMeasure"}):
            raise ValueError("unsupported IFC property type")
        return make(ty,val)
    def pset(obj,title,values,c):
        props=[]
        for key,val in values.items():
            if isinstance(val,dict) and "enum" in val:
                prop=make("IfcPropertyEnumeratedValue",Name=key,EnumerationValues=[scalar(val["enum"],c,"IfcLabel")])
            else:
                raw,typ=(val["value"],val["type"]) if isinstance(val,dict) else (val,None)
                prop=make("IfcPropertySingleValue",Name=key,NominalValue=scalar(raw,c,typ))
            props.append(prop)
        if props:
            group=make("IfcPropertySet",GlobalId=gid("pset",obj.GlobalId,title),Name=title,HasProperties=props)
            make("IfcRelDefinesByProperties",GlobalId=gid("defines",obj.GlobalId,title),RelatedObjects=[obj],RelatingPropertyDefinition=group)

    # The host geometry must exist before a mounted device is sized to its soffit.
    # Preserve source order among unmounted and mounted occurrences.
    for record in sorted(records,key=lambda r:bool(r.get("mount_under"))):
        tag=record["tag"]; mode=record["shape"];x,y,z=record["at"];yaw=record["yaw_deg"]; mount=record.get("mount_under")
        surface=None
        if mode=="box":
            if mount:raise ValueError("mount_under is defined for vertical cylinders")
            sx,sy,h=_sc_vec(record["size"],3)
            if min(sx,sy,h)<=0:raise ValueError(f"{tag}: nonpositive box")
            profile=make("IfcRectangleProfileDef",ProfileType="AREA",XDim=sx*scale,YDim=sy*scale)
            shape_info[tag]=(x,y,z,yaw,sx,sy)
        elif mode=="cylinder":
            diameter=_sc_num(record["diameter"],True)
            if mount:
                if mount not in shape_info:raise ValueError(f"{tag}: mount host {mount!r} must be a box")
                hx,hy,hz,hyaw,w,depth=shape_info[mount];theta=math.radians(hyaw)
                lx=(x-hx)*math.cos(theta)+(y-hy)*math.sin(theta)
                ly=-(x-hx)*math.sin(theta)+(y-hy)*math.cos(theta)
                if abs(lx)+diameter/2>w/2+1e-8 or abs(ly)+diameter/2>depth/2+1e-8:
                    raise ValueError(f"{tag}: full head footprint is outside {mount}")
                h=_sc_num(hz-z,True)
                if "height" in record and not math.isclose(h,_sc_num(record["height"],True),abs_tol=1e-7):
                    raise ValueError(f"{tag}: specified height does not reach host soffit")
            else: h=_sc_num(record["height"],True)
            profile=make("IfcCircleProfileDef",ProfileType="AREA",Radius=diameter*scale/2)
        elif mode=="inside_wall_face":
            if record["ifc_class"]!="IfcWall" or mount:raise ValueError(f"{tag}: inside_wall_face is a wall datum")
            sx=_sc_num(record["span"],True);h=_sc_num(record["height"],True)
            side=record.get("outward_side")
            if side not in ("positive_local_y","negative_local_y"):raise ValueError(f"{tag}: specify outward side from the drawing")
            sign=1 if side=="positive_local_y" else -1
            if "thickness" in record:
                thickness=_sc_num(record["thickness"],True)
                if record.get("thickness_status")=="unspecified":raise ValueError(f"{tag}: contradictory wall thickness")
                theta=math.radians(yaw)
                x-=sign*math.sin(theta)*thickness/2;y+=sign*math.cos(theta)*thickness/2
                profile=make("IfcRectangleProfileDef",ProfileType="AREA",XDim=sx*scale,YDim=thickness*scale)
            else:
                if record.get("thickness_status")!="unspecified":raise ValueError(f"{tag}: provide thickness or its documented absence")
                corners=[(-sx/2,0,0),(sx/2,0,0),(sx/2,0,h),(-sx/2,0,h)]
                if sign>0:corners.reverse()
                ring=make("IfcPolyLoop",Polygon=[pt(a) for a in corners])
                face=make("IfcFace",Bounds=[make("IfcFaceOuterBound",Bound=ring,Orientation=True)])
                surface=make("IfcFaceBasedSurfaceModel",FbsmFaces=[make("IfcConnectedFaceSet",CfsFaces=[face])])
        else: raise ValueError(f"{tag}: unsupported shape {mode}")
        if surface is None:
            solid=make("IfcExtrudedAreaSolid",SweptArea=profile,Position=axes((0,0,0)),
                       ExtrudedDirection=make("IfcDirection",DirectionRatios=(0.,0.,1.)),Depth=h*scale)
            rep=make("IfcShapeRepresentation",ContextOfItems=body,RepresentationIdentifier="Body",RepresentationType="SweptSolid",Items=[solid])
        else:
            rep=make("IfcShapeRepresentation",ContextOfItems=body,RepresentationIdentifier="Body",RepresentationType="SurfaceModel",Items=[surface])
        cls=record["ifc_class"]
        obj=make(cls,GlobalId=gid("element",tag),Name=record.get("name",tag),Tag=tag,
                 ObjectPlacement=placement(storey.ObjectPlacement,(x,y,z),yaw),
                 Representation=make("IfcProductDefinitionShape",Representations=[rep]))
        if not obj.is_a("IfcElement"):raise ValueError(f"{tag}: requires an IFC element class")
        if "object_type" in record:obj.ObjectType=record["object_type"]
        if "predefined_type" in record:obj.PredefinedType=record["predefined_type"]
        if cls=="IfcDoor": obj.OverallWidth=sx*scale; obj.OverallHeight=h*scale
        for title,values in record["psets"].items():pset(obj,title,values,record["context"])
        obj.Description="Sources: "+"; ".join(scene["sources"][s] for s in record["evidence"])
        if surface is not None:obj.Description+="; Documented bounded interior face; exterior thickness unspecified."
        if mount:
            make("IfcRelConnectsElements",GlobalId=gid("mounted",tag,mount),Name="Mounted to soffit",
                 RelatingElement=parts[mount],RelatedElement=obj)
        parts[tag]=obj
    if parts:
        make("IfcRelContainedInSpatialStructure",GlobalId=gid("contains",storey.GlobalId),RelatedElements=list(parts.values()),
             RelatingStructure=storey)
    return f,storey,body,parts


def write_model(model,path):
    """Use deterministic IFC header metadata, including when a caller adds routes."""
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    model.header.file_name.name="model.ifc"
    model.header.file_name.time_stamp="2000-01-01T00:00:00"
    model.header.file_name.author=("Scene compiler",)
    model.header.file_name.organization=("Scene compiler",)
    model.header.file_name.originating_system="IFC scene compiler"
    model.write(str(path))
