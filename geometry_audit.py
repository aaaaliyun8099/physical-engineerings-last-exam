"""Audit world-space IFC routing geometry using explicit task requirements in millimetres."""
import math


def _ga_number(value, what, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{what} must be a finite number")
    if value < 0 or maximum is not None and value > maximum:
        raise ValueError(f"invalid {what}")
    return float(value)


def _ga_point(value, lengths=(2, 3)):
    import numpy as np
    point = np.asarray(value, dtype=float)
    if point.shape not in [(n,) for n in lengths] or not np.isfinite(point).all():
        raise ValueError("invalid world point in mm")
    return point


def _ga_vec(values):
    return "(" + ", ".join(f"{v:.2f}" for v in values) + ")"


def _ga_name(entity):
    name = str(getattr(entity, "Name", "") or "").replace("\n", " ")[:65]
    return f"{entity.is_a()} #{entity.id()} {name}"


def _ga_pair(a, b):
    return (min(a, b), max(a, b))


def _ga_box(verts, faces, lo, hi):
    """Certify an axis-aligned rectangular solid from its closed triangulated surface."""
    import numpy as np
    extent = hi - lo
    if len(faces) != 12 or (extent <= 1e-7).any():
        return False
    snapped = np.where(np.isclose(verts, lo, rtol=0., atol=1e-5), 0,
                       np.where(np.isclose(verts, hi, rtol=0., atol=1e-5), 1, -1))
    if (snapped < 0).any() or len(set(map(tuple, snapped))) != 8:
        return False
    # Each of the six bounding faces must be fully tiled by two triangles.
    coverage = {}
    for tri in snapped[faces]:
        dimensions = np.flatnonzero(np.ptp(tri, axis=0) == 0)
        if len(dimensions) != 1 or len(set(map(tuple, tri))) != 3:
            return False
        axis = dimensions[0]
        face = (axis, tri[0, axis])
        coverage.setdefault(face, []).append(set(map(tuple, np.delete(tri, axis, axis=1))))
    for patches in coverage.values():
        if len(patches) != 2 or len(patches[0] | patches[1]) != 4:
            return False
        shared = list(patches[0] & patches[1])
        if len(shared) != 2 or not all(a != b for a, b in zip(*shared)):
            return False
    return len(coverage) == 6


def _ga_axis(o, verts, scale, is_box):
    """Prefer the IFC Axis or intrinsic sweep; use box centres for long rectangular bodies."""
    import numpy as np
    from ifcopenshell.util.placement import get_axis2placement, get_local_placement
    placement = getattr(o, "ObjectPlacement", None)
    if placement is not None and not placement.is_a("IfcLocalPlacement"):
        return []
    world = get_local_placement(placement)
    def to_world(p):
        xyz = list(p) + [0.] * (3 - len(p))
        return (world @ [*xyz, 1.])[:3] * scale
    lines = []
    for rep in o.Representation.Representations:
        if str(rep.RepresentationIdentifier).lower() != "axis":
            continue
        for item in rep.Items:
            if item.is_a("IfcPolyline"):
                pts = [to_world(p.Coordinates) for p in item.Points]
                lines.extend(zip(pts, pts[1:]))
            elif item.is_a("IfcIndexedPolyCurve"):
                pts = [to_world(p) for p in item.Points.CoordList]
                if not item.Segments:
                    lines.extend(zip(pts, pts[1:]))
                else:
                    for segment in item.Segments:
                        ordered = [pts[i - 1] for i in segment.wrappedValue]
                        if segment.is_a("IfcArcIndex") and len(ordered) == 3:
                            first,via,last = ordered; av,ab=via-first,last-first
                            normal=np.cross(av,ab)
                            if np.linalg.norm(normal) < 1e-9: return []
                            normal=normal/np.linalg.norm(normal); e=av/np.linalg.norm(av); f=np.cross(normal,e)
                            cx=np.linalg.norm(av)/2; bx,by=np.dot(ab,e),np.dot(ab,f)
                            cy=(np.dot(ab,ab)-2*cx*bx)/(2*by)
                            center=first+cx*e+cy*f; r=np.linalg.norm(first-center)
                            x=(first-center)/r; y=np.cross(normal,x)
                            angle=lambda q: math.atan2(np.dot(q-center,y),np.dot(q-center,x)) % (2*math.pi)
                            sweep=angle(last)
                            if angle(via)>sweep+1e-10: sweep+=2*math.pi
                            # Chord sampling is used solely for axis-distance and row projections.
                            n=max(2,min(4096,math.ceil(sweep/math.radians(.5))))
                            ordered=[center+r*(x*math.cos(t)+y*math.sin(t)) for t in np.linspace(0,sweep,n+1)]
                        elif not segment.is_a("IfcLineIndex"): return []
                        lines.extend(zip(ordered, ordered[1:]))
    if lines:
        return lines
    bodies = [item for rep in o.Representation.Representations
              if str(rep.RepresentationIdentifier).lower() == "body" for item in rep.Items]
    if len(bodies) != 1:
        return []
    sweep = bodies[0]
    if sweep.is_a("IfcExtrudedAreaSolid"):
        profile = sweep.SweptArea
        if profile.is_a("IfcCircleProfileDef") or profile.is_a("IfcRectangleProfileDef"):
            # Short sideways extrusions are sometimes used to construct long ducts.
            # In that case the extrusion does not describe the longitudinal axis.
            cross_size = (2 * profile.Radius if profile.is_a("IfcCircleProfileDef")
                          else max(profile.XDim, profile.YDim))
            # A circular profile explicitly defines a tube axis even for a short tube.
            transform = world @ (get_axis2placement(sweep.Position) if sweep.Position else np.eye(4))
            pos2 = getattr(profile, "Position", None)
            offset = (list(pos2.Location.Coordinates) if pos2 else [0., 0.])[:2]
            normal = np.array(sweep.ExtrudedDirection.DirectionRatios, float)
            normal /= np.linalg.norm(normal)
            start = np.array([*offset, 0., 1.])
            if profile.is_a("IfcCircleProfileDef") or sweep.Depth > cross_size:
                end = start + [*(normal * sweep.Depth), 0.]
            elif (abs(normal[2]) > 1 - 1e-10 and cross_size >
                  1.25 * max(min(profile.XDim, profile.YDim), sweep.Depth)):
                # Some exporters extrude a long rectangular footprint by its height.
                # Account for both the 2D profile rotation and all nested 3D placements.
                dx = np.array(pos2.RefDirection.DirectionRatios if pos2 and pos2.RefDirection else [1.,0.])
                dx = dx / np.linalg.norm(dx)
                if profile.YDim > profile.XDim: dx = np.array([-dx[1], dx[0]])
                half = np.array([*(dx * cross_size / 2), 0., 0.])
                center = start + [*(normal*sweep.Depth/2), 0.]
                start,end = center - half, center + half
            else:
                return []
            return [((transform @ start)[:3] * scale, (transform @ end)[:3] * scale)]
    if is_box:
        lo, hi = verts.min(axis=0), verts.max(axis=0)
        dims = hi - lo
        first, second = np.argsort(dims)[-2:][::-1]
        if dims[first] > 1.25 * dims[second]:
            a = (lo + hi) / 2
            b = a.copy()
            a[first], b[first] = lo[first], hi[first]
            return [(a, b)]
    return []


def _ga_group(o, mapping):
    flow=o.is_a("IfcFlowSegment") or o.is_a("IfcFlowFitting")
    if flow:
        systems={rel.RelatingGroup.Name for rel in getattr(o,"HasAssignments",()) or ()
                 if rel.is_a("IfcRelAssignsToGroup") and rel.RelatingGroup.is_a("IfcSystem") and rel.RelatingGroup.Name}
        if len(systems)==1:return next(iter(systems))
        if len(systems)>1:raise ValueError("ambiguous native service membership for IFC entity #"+str(o.id()))
    if o.is_a() in mapping:return mapping[o.is_a()]
    inherited={name for cls,name in mapping.items() if o.is_a(cls)}
    if len(inherited)==1:return inherited.pop()
    if not flow:return None
    if o.is_a("IfcFlowFitting"):
        family=o.is_a().replace("Fitting","Segment")
        return mapping.get(family,family)
    return o.is_a()


def _ga_collect(model, mapping, need_axes):
    import ifcopenshell.geom as geom
    import numpy as np
    from ifcopenshell.util.unit import calculate_unit_scale
    scale = calculate_unit_scale(model) * 1000.
    products = [o for o in model.by_type("IfcElement") if o.Representation
                and not o.is_a("IfcFeatureElement") and not o.is_a("IfcVirtualElement")
                and not (o.is_a("IfcElementAssembly") and o.IsDecomposedBy)]
    if not products or len(products) > 2000:
        raise ValueError(f"world geometry requires 1?2000 represented elements, found {len(products)}")
    settings = geom.settings()
    settings.set("use-world-coords", True)
    settings.set("convert-back-units", False)
    settings.set("context-identifiers", ["Body"])
    tree, items = geom.tree(), {}
    it = geom.iterator(settings, model, 1, include=products)
    if it.initialize():
        while True:
            shape = it.get()
            verts = np.asarray(shape.geometry.verts, dtype=float).reshape(-1, 3) * 1000.
            faces = np.asarray(shape.geometry.faces, dtype=int).reshape(-1, 3)
            if len(verts) and len(faces) and np.isfinite(verts).all():
                o = model.by_id(shape.id)
                lo, hi = verts.min(axis=0), verts.max(axis=0)
                box = _ga_box(verts, faces, lo, hi)
                group = _ga_group(o, mapping)
                lines = _ga_axis(o, verts, scale, box) if need_axes and group else []
                items[o.id()] = (o, lo, hi, box, group, lines)
                tree.add_element(shape)  # The triangle BVH requires get(), not get_native().
            if not it.next():
                break
    precision = [c.Precision * scale for c in model.by_type("IfcGeometricRepresentationContext", False) if c.Precision]
    return tree, items, len(products) - len(items), max(precision, default=1e-5), scale


def _ga_box_hits(items, tol):
    import numpy as np
    boxes = [x for x in items.values() if x[3]]
    lo = np.array([x[1] for x in boxes])
    hi = np.array([x[2] for x in boxes])
    hits = {}
    for i, (a, low, high, _, _, _) in enumerate(boxes[:-1]):
        # Minimum axial movement to separate two boxes, including containment.
        depth = np.minimum(high - lo[i+1:], hi[i+1:] - low)
        for j in np.flatnonzero(np.min(depth, axis=1) > tol + 1e-6):
            b, low_b, high_b, *_ = boxes[i+1+j]
            axis = int(np.argmin(depth[j]))
            center = (np.maximum(low, low_b) + np.minimum(high, high_b))/2
            size = float(depth[j, axis])
            sign = 1 if high_b[axis] - low[axis] < high[axis] - low_b[axis] else -1
            hits[_ga_pair(a.id(), b.id())] = (size, f"box separation {sign*size:+.2f} mm on {'XYZ'[axis]} for #{a.id()}, witness {_ga_vec(center)} mm")
    return hits


def _ga_interval(row, lines, reach):
    import numpy as np
    axis = {"x": 0, "y": 1}[row["axis"]]
    cross, start, end = (float(row[k]) for k in ("cross_mm", "start_mm", "end_mm"))
    if not all(map(math.isfinite, (cross, start, end))) or end <= start:
        raise ValueError("row requires finite coordinates and end_mm > start_mm")
    pieces = []
    for a, b in lines:
        y, dy = a[1-axis] - cross, b[1-axis] - a[1-axis]
        if abs(dy) < 1e-9:
            if abs(y) > reach: continue
            t0, t1 = 0., 1.
        else:
            t0,t1 = sorted(((-reach-y)/dy, (reach-y)/dy))
            t0,t1 = max(0., t0), min(1., t1)
            if t0 > t1: continue
        lo,hi = sorted((a[axis]+(b[axis]-a[axis])*t0, a[axis]+(b[axis]-a[axis])*t1))
        lo,hi = max(lo,start), min(hi,end)
        if hi > lo: pieces.append((lo,hi))
    cursor, gaps = start, []
    for lo,hi in sorted(pieces):
        if lo > cursor: gaps.append((cursor,lo))
        cursor = max(cursor,hi)
    if cursor < end: gaps.append((cursor,end))
    return 1-sum(b-a for a,b in gaps)/(end-start), gaps


def _ga_axis_tips(lines, tolerance):
    """Degree-one vertices of the physical centreline graph, including all three tee ends."""
    import numpy as np
    if len(lines)==1:return list(lines[0])
    if lines and all(np.linalg.norm(lines[i-1][1]-lines[i][0])<=tolerance for i in range(1,len(lines))):
        return [lines[0][0],lines[-1][1]] if np.linalg.norm(lines[0][0]-lines[-1][1])>tolerance else []
    nodes=[]
    for a,b in lines:
        if np.linalg.norm(b-a)<=tolerance:continue
        for p in (a,b):
            same=next((v for v in nodes if np.linalg.norm(v[0]-p)<=tolerance),None)
            if same is None:nodes.append([p,1])
            else:same[1]+=1
    return [p for p,n in nodes if n==1]


def _ga_distance(p, lines):
    import numpy as np
    best, near = math.inf, None
    for a,b in lines:
        a,b = a[:len(p)],b[:len(p)]
        v = b-a
        t = np.clip(np.dot(p-a,v)/np.dot(v,v),0.,1.) if np.dot(v,v) else 0.
        q = a+t*v
        distance = float(np.linalg.norm(p-q))
        if distance < best: best,near = distance,q
    return best, near


def _ga_run(model, spec):
    from collections import Counter, defaultdict
    import numpy as np
    if not isinstance(spec, dict):
        raise ValueError("geometry requirements must be an object")
    mapping = spec.get("service_classes", {})
    if not isinstance(mapping,dict) or not all(isinstance(k,str) and isinstance(v,str) and v for k,v in mapping.items()):
        raise ValueError("service_classes must map IFC class names to service names")
    rows, targets, entries = spec.get("rows", []), spec.get("targets", []),spec.get("entry_points_mm", {})
    need_axes = bool(rows or targets or entries or spec.get("check_ports"))
    tree,items,missing,eps,scale = _ga_collect(model,mapping,need_axes)
    if not items:
        raise ValueError("no triangulated physical bodies found")
    ids = list(items)
    entities = [items[i][0] for i in ids]
    services = defaultdict(list)
    for i in ids:
        if items[i][4]:
            services[items[i][4]].append(i)
    errors, unknown, notes = [], [], []
    done = 0
    supported = {"service_classes", "overlap_tolerance_mm", "connection_tolerance_mm",
                 "check_connectivity", "entry_points_mm", "rows", "row_reach_mm", "min_row_fraction",
                 "targets", "separations", "anchors", "check_ports", "require_entry_ports"}
    if extra := sorted(set(spec) - supported):
        unknown.append("unrecognized requirements: " + ", ".join(extra))
    if missing: unknown.append(f"{missing} represented elements have no usable world-space Body mesh")
    for group in set(mapping.values()) - set(services):
        errors.append(f"declared service {group} has 0 modelled elements")
    tol = spec.get("overlap_tolerance_mm")
    hits = {}
    if tol is not None:
        done += 1
        tol = _ga_number(tol,"overlap_tolerance_mm")
        hits = _ga_box_hits(items,tol)
        # Many proven intersections need a placement correction before fine mesh checks.
        sparse = len(hits) < 100
        if sparse:
            for c in tree.clash_intersection_many(entities,entities,tolerance=tol/1000.,check_all=True):
                pair = _ga_pair(c.a.id(),c.b.id())
                if pair[0] == pair[1] or (items[pair[0]][3] and items[pair[1]][3]): continue
                depth = c.distance * 1000.
                if depth <= tol + 1e-6: continue
                a,b = (items[i] for i in pair)
                if np.min(np.minimum(a[2]-b[1],b[2]-a[1])) <= tol + 1e-6: continue
                hits[pair]=(depth,f"mesh intersection witness length {depth:.2f} mm between {_ga_vec(np.array(c.p1)*1000)} and {_ga_vec(np.array(c.p2)*1000)} mm")
        collided = defaultdict(list)
        for (ia,ib), witness in hits.items():
            ga,gb = items[ia][4],items[ib][4]
            category = ("same-service" if ga==gb else "cross-service") if ga and gb else ("route/obstacle" if ga or gb else "background")
            collided[category].append((witness[0],ia,ib,witness[1]))
        if hits:
            errors.append(f"{'' if sparse else 'at least '}{len(hits)} distinct physical pairs exceed {tol:g} mm; "
                          + ", ".join(f"{k}={len(v)}" for k,v in collided.items()))
            for group,found in collided.items():
                for _,ia,ib,witness in sorted(found,reverse=True)[:2]:
                    errors.append(f"{group}: {_ga_name(items[ia][0])} / {_ga_name(items[ib][0])}: {witness}")
        notes.append(f"world dimensions in mm, project-unit to mm scale {scale:g}")
        span_groups=defaultdict(list)
        for o,lo,hi,_,group,_ in items.values():
            if not group: span_groups[o.is_a()].append((lo,hi))
        for name, group in sorted(span_groups.items(),key=lambda kv:-len(kv[1]))[:3]:
            bounds=np.array(group)
            notes.append(f"{len(group)} {name}: centre spread {_ga_vec(np.ptp(bounds.mean(axis=1),axis=0))}, median body size {_ga_vec(np.median(bounds[:,1]-bounds[:,0],axis=0))} mm")
    for anchor in spec.get("anchors", []):
        done += 1
        from ifcopenshell.util.placement import get_local_placement
        label = anchor["element"]
        picked = [r for r in items.values() if label in (r[0].Name, r[0].GlobalId, f"#{r[0].id()}")]
        if len(picked) != 1:
            unknown.append(f"anchor {label!r} matches {len(picked)} physical elements"); continue
        item,lo,hi,_,_,_ = picked[0]
        point = _ga_point(anchor["point_mm"])
        limit = _ga_number(anchor["tolerance_mm"], "anchor tolerance")
        ref = anchor.get("reference", "center")
        if ref == "center": observed = (lo+hi)/2
        elif ref == "placement" and item.ObjectPlacement and item.ObjectPlacement.is_a("IfcLocalPlacement"):
            observed = get_local_placement(item.ObjectPlacement)[:3,3]*scale
        else:
            unknown.append(f"anchor {label!r}: reference {ref!r} unavailable"); continue
        delta = observed[:len(point)] - point
        if np.linalg.norm(delta) > limit+1e-6:
            errors.append(f"anchor {_ga_name(item)} {ref}: expected {_ga_vec(point)}, observed {_ga_vec(observed[:len(point)])} mm; "
                          f"offset {_ga_vec(delta)} exceeds {limit:g} mm")
    connect = spec.get("check_connectivity") or "connection_tolerance_mm" in spec or bool(entries)
    tolerance = _ga_number(spec.get("connection_tolerance_mm",eps),"connection_tolerance_mm")
    if connect:
        done += 1
        if not services: unknown.append("no identifiable route elements for connectivity check")
        for name, group in services.items():
            if len(group) == 1: continue
            objects=[items[i][0] for i in group]
            edges = {_ga_pair(c.a.id(),c.b.id()) for c in tree.clash_collision_many(objects,objects,allow_touching=True)}
            edges.update(_ga_pair(c.a.id(),c.b.id()) for c in tree.clash_clearance_many(objects,objects,clearance=(tolerance+1e-6)/1000.,check_all=True))
            edges.update(pair for pair in hits if pair[0] in group and pair[1] in group)
            # Exact distance for certified boxes also covers contained solids and flush contacts.
            for n,i in enumerate(group):
                _,lo,hi,box,_,_ = items[i]
                if box:
                    for j in group[n+1:]:
                        _,lo2,hi2,box2,_,_ = items[j]
                        if box2 and np.linalg.norm(np.maximum(0.,np.maximum(lo2-hi,lo-hi2))) <= tolerance+1e-6:
                            edges.add((i,j))
            adjacency = {i:set() for i in group}
            for i,j in edges:
                adjacency[i].add(j);adjacency[j].add(i)
            todo=set(group);components=[]
            while todo:
                pending=[todo.pop()];comp=[]
                while pending:
                    i=pending.pop();comp.append(i)
                    neighbours=adjacency[i]&todo;todo-=neighbours;pending.extend(neighbours)
                components.append(comp)
            if len(components)>1:
                first=min(components,key=len)
                other=set(group)-set(first)
                sep,i,j=min((np.linalg.norm(np.maximum(0.,np.maximum(items[i][1]-items[j][2],items[j][1]-items[i][2]))),i,j)
                            for i in first for j in other)
                errors.append(f"{name}: {len(components)} disconnected geometric components at {tolerance:g} mm; nearest bounds of #{i}/#{j} are {sep:.2f} mm apart")
        notes.append("connectivity used geometric intersection, face contact and measurable clearance; numerical tolerance %.5g mm"%tolerance)
    def routes(name):
        if name not in services:
            errors.append(f"cannot locate requested service {name}"); return [], True
        indices=services[name]
        return [line for i in indices for line in items[i][5]], any(not items[i][5] for i in indices)
    def coverage_problem(text, incomplete):
        (unknown if incomplete else errors).append(text + ("; centreline missing on some members" if incomplete else ""))
    if rows:
        done += 1
        if not services: unknown.append("no identifiable services for row checks")
        reach=_ga_number(spec["row_reach_mm"],"row_reach_mm")
        min_fraction=_ga_number(spec["min_row_fraction"],"min_row_fraction",1.)
        for name in services:
            lines,incomplete=routes(name)
            lowest=1.
            for row in rows:
                frac,gaps=_ga_interval(row,lines,reach); lowest=min(lowest,frac)
                if frac+1e-9 < min_fraction:
                    hole=max(gaps,key=lambda ab:ab[1]-ab[0],default=(0.,0.))
                    coverage_problem(f"{name}/{row.get('name',row['axis'])}: row coverage {frac:.3f} < {min_fraction:g}; largest uncovered interval {_ga_vec(hole)} mm",incomplete)
            notes.append(f"{name}: minimum row coverage {lowest:.3f} ({len(rows)} rows)")
    port_points=defaultdict(list)
    if entries or spec.get("check_ports"):
        from ifcopenshell.util.system import get_ports,get_port_element,get_connected_port
        from ifcopenshell.util.placement import get_local_placement
        inspected=0
        for name,group in services.items():
            for i in group:
                product,lo,hi,_,_,axes=items[i]
                for port in get_ports(product):
                    place=getattr(port,"ObjectPlacement",None)
                    if not place or not place.is_a("IfcLocalPlacement"):
                        if spec.get("check_ports"): unknown.append(f"port #{port.id()} lacks a world placement")
                        continue
                    p=get_local_placement(place)[:3,3]*scale
                    in_bounds=not ((p<lo-tolerance-1e-6).any() or (p>hi+tolerance+1e-6).any())
                    tips=_ga_axis_tips(axes,max(eps,1e-6))
                    at_end=tips and min(np.linalg.norm(p-q) for q in tips)<=tolerance+1e-6
                    if in_bounds and at_end:port_points[name].append(p)
                    elif spec.get("check_ports"):
                        coverage_problem(f"port #{port.id()} is off the physical product end on #{i}",not axes)
                    peer=get_connected_port(port)
                    if spec.get("check_ports") and peer and port.id()<peer.id():
                        inspected+=1
                        pp=getattr(peer,"ObjectPlacement",None)
                        if not pp or not pp.is_a("IfcLocalPlacement"):
                            unknown.append(f"paired port #{peer.id()} has no location");continue
                        q=get_local_placement(pp)[:3,3]*scale
                        gap=float(np.linalg.norm(p-q))
                        if gap>tolerance+1e-6: errors.append(f"ports #{port.id()}/#{peer.id()}: gap {gap:.3f} > {tolerance:g} mm")
        if spec.get("check_ports"):
            done+=1
            if not inspected:unknown.append("no explicit connection between IFC distribution ports to verify")
            notes.append(f"{inspected} explicit IFC port pairs inspected")
    if entries:
        done+=1
        for name,raw in entries.items():
            p=_ga_point(raw); points=[]
            for i in services.get(name,()):
                product,_,_,_,_,axis=items[i]
                if axis and (product.is_a("IfcFlowSegment") or product.is_a("IfcFlowFitting")):
                    points.extend(_ga_axis_tips(axis,max(eps,1e-6)))
            if spec.get("require_entry_ports"):points=port_points[name]
            else:points+=port_points[name]
            near=min((np.linalg.norm(q[:len(p)]-p) for q in points),default=math.inf)
            if near>tolerance+1e-6:
                what="physical port" if spec.get("require_entry_ports") else "route endpoint or physical port"
                coverage_problem(f"entry {name}: nearest {what} distance {near:.3f} > {tolerance:g} mm",
                                 not spec.get("require_entry_ports") and any(not items[i][5] for i in services.get(name,())))
    points=[(r.get("name","target"),r["service"],r["point_mm"],_ga_number(r["reach_mm"],"reach_mm")) for r in targets]
    if points:
        done+=1
        for label,name,p,limit in points:
            point=_ga_point(p);lines,incomplete=routes(name);dist,near=_ga_distance(point,lines)
            if dist > limit+1e-6:
                coverage_problem(f"{label}/{name}: distance {dist:.2f} mm > {limit:g} mm; closest route point {_ga_vec(near) if near is not None else 'unknown'}",incomplete)
    for rule in spec.get("separations", []):
        done+=1
        first,second=rule["services"]; required=_ga_number(rule["minimum_mm"],"minimum_mm")
        metric=rule.get("metric","euclidean")
        if metric not in ("axis","vertical","euclidean"): raise ValueError("unknown separation metric")
        def select(name):
            return services.get(name) or [i for i in items if items[i][0].is_a(name)]
        ga,gb=select(first),select(second)
        if not ga or not gb:
            unknown.append(f"separation {first}/{second}: one group is empty");continue
        mesh_gaps={}
        if metric=="euclidean" and required>0:
            left,right=[items[i][0] for i in ga],[items[i][0] for i in gb]
            mesh_gaps={_ga_pair(c.a.id(),c.b.id()): c.distance*1000. for c in tree.clash_clearance_many(left,right,clearance=required/1000.,check_all=True)}
            for c in tree.clash_collision_many(left,right,allow_touching=True):
                mesh_gaps[_ga_pair(c.a.id(),c.b.id())]=0.
            for c in tree.clash_intersection_many(left,right,tolerance=0.,check_all=False):
                mesh_gaps[_ga_pair(c.a.id(),c.b.id())]=0.
        worst=(math.inf,0,0)
        for i in ga:
            for j in gb:
                if i==j:continue
                a,b=items[i],items[j]
                d=np.maximum(0.,np.maximum(a[1]-b[2],b[1]-a[2]))
                if metric=="vertical":
                    if d[:2].any():continue
                    # Overlapping XY AABBs alone cannot prove a vertical obstruction on curved solids.
                    if d[2] < required and not (a[3] and b[3]):
                        if len(unknown)<12:unknown.append(f"vertical clearance #{i}/#{j}: XY bounds overlap; non-box footprint needs confirmation")
                        continue
                    gap=d[2]
                elif metric=="axis":gap=np.max(d)
                elif a[3] and b[3]:gap=np.linalg.norm(d)
                else:gap=mesh_gaps.get(_ga_pair(i,j),math.inf)
                worst=min(worst,(float(gap),i,j))
        gap,i,j=worst
        if gap+1e-6<required:errors.append(f"{first}/{second} #{i}/#{j}: {metric} separation {gap:.2f} < {required:g} mm")
    state="failed" if errors else "unverified" if unknown or not done else "passed"
    summary=f"{len(items)} world-space bodies; "+", ".join(f"{k}={len(v)}" for k,v in services.items())
    if not done: unknown.append("no measurable geometric requirement supplied")
    return {"status":state,"summary":summary,
            "diagnostics":errors[:15]+unknown[:3]+notes[:9]}


def audit_routes(model,spec):
    """Return independent checks for the provided task-derived criteria; never an official grade."""
    try:
        return _ga_run(model,spec)
    except (ImportError, ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError, OSError) as exc:
        return {"status":"unverified","summary":"IFC geometry audit could not complete","diagnostics":[str(exc)[:350]]}
