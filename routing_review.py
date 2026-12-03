"""Rules that follow directly from a routing brief and its declared outputs."""
import json
import posixpath
import re


def routing_rules(instruction):
    """Enable the extra pass only for briefs asking to route or coordinate an IFC."""
    if not re.search(r"\bIFC(?:2X3|4(?:X3)?)?\b", instruction, re.I):
        return None
    if not re.search(r"\b(?:rout(?:e|es|ed|ing)|MEP coordination|clash[- ]free)\b", instruction, re.I):
        return None
    rules = {}
    if re.search(r"\b(?:connected network|interconnected|connectivity|fully connected)\b", instruction, re.I):
        rules["check_connectivity"] = True
    # Only extract numbers that explicitly qualify overlap/penetration. Other
    # clearance limits and real drawing dimensions belong to the declared spec.
    patterns = (
        r"\b(?:overlap(?:s|ping)?|penetrat(?:es?|ion)|clash(?:es)?)\b[^.;\n]{0,75}?"
        r"(?:>|greater than|more than|exceeding)\s*(\d+(?:\.\d+)?)\s*(mm|cm|m)\b",
        r"\b(?:overlap|penetration|clash)\s+tolerance\s*(?:of|=|:)?\s*(\d+(?:\.\d+)?)\s*(mm|cm|m)\b",
    )
    limits = {float(n) * {"mm": 1, "cm": 10, "m": 1000}[u.lower()]
              for pattern in patterns for n, u in re.findall(pattern, instruction, re.I)}
    if len(limits) == 1:
        rules["overlap_tolerance_mm"] = next(iter(limits))
    return rules


def attach_rules(files, spec_dir, workdir, defaults):
    if defaults is None:
        return files
    result = []
    rules = {}
    for config in sorted(spec_dir.glob("ifc-rules-*.json"))[:512]:
        try:
            stored = json.loads(config.read_text())
            if isinstance(stored["delivery"], str) and isinstance(stored["rules"], dict):
                key = posixpath.normpath(posixpath.join(workdir, stored["delivery"]))
                rules.setdefault(key, {}).update(stored["rules"])
        except (ValueError, KeyError, TypeError, OSError):
            continue
    from inlet_gate import trusted_policy
    anchor_policy=trusted_policy(spec_dir)
    for original in files:
        spec = original.copy()
        spec.pop("drawn_inlets", None)
        product = spec.get("generates")
        if isinstance(product, dict):
            product = dict(product)
            product.pop("drawn_inlets", None)
            spec["generates"] = product
        destination = product.get("name") if isinstance(product, dict) else spec.get("path")
        if isinstance(destination, str) and destination.lower().endswith(".ifc"):
            key = posixpath.normpath(posixpath.join(workdir, spec["path"]))
            geometry = {**rules.get(key, {}), **defaults}
            if isinstance(product, dict):
                spec["generates"] = {**product, "routing": geometry}
                if anchor_policy:spec["generates"]["drawn_inlets"]=anchor_policy
            else:
                spec["routing"] = geometry
                if anchor_policy:spec["drawn_inlets"]=anchor_policy
        result.append(spec)
    return result


GUIDANCE = (
    " You have a constructive planning tool. Call plan_ifc_networks action=schema to see the scene format. "
    "Derive row intervals, real inlets, terminal reach, section dimensions, allowed tiers and keepouts "
    "from project materials. Write a concise scene JSON and make the actual equipment and architectural "
    "background first. Keep physically distinct named feed/return systems separate even if their IFC segment class matches. When repeated rows share a distribution spine, supply finite tee run/branch takeoffs and fabrication clear lengths from the design, and compare real branched headers with a continuous run. Declare equipment_coverage for physical device rows and compare paired_corridors for pipework intended to share support space. If project drawings allow multiple vertical bands, supply source_tier_options and do not fix an unspecified inlet elevation; complete shapes and swept elbows must fit each band. Define a wall from its measured interior face; use wall thickness only when documented and place it outward. You can use build_background(background_scene) or the background tool with your own source-cited scene. Use generate_ifc_from_scenes for a verified first delivery where available; for custom construction, embed the helpers in your own runnable generator, then invoke "
    "model, report = realize_service_networks(model, scene), verify the returned status, attach any "
    "required project properties to the new products and write the resulting model. Reopen it and run native IFC attribute and EXPRESS rules. If a rule names a superseded Axis, replace its representation at the generating edit and remove only an unreferenced former representation; retain shared maps, shapes and ports. "
    "If planning finds no feasible candidate, use its diagnostics, check the supplied geometry, and "
    "adjust the design without dropping any required equipment or coordination rule. "
    " This is an IFC routing assignment. Derive a coordinate and unit table from the supplied "
    "project. Raw IfcCartesianPoint and placement coordinates use the IFC project units; APIs "
    "expecting metre matrices and world-space tessellation may use SI. Reopen the result, "
    "compare at least two known equipment spacings/sizes and elevations to the drawings, and fix "
    "coordinate conversions at their source. Preserve all required real components, classification, "
    "routes and connections. For each run of a generator write the IFC and audit that actual file "
    "with audit_ifc_routes. Register any available routes, entry points, row extents, required "
    "coverage, component targets, drawing landmarks (placement origin or bounding-box center) and separation requirements with evidence from this task. Use "
    "names from the model or map segment classes to service names. A parseable IFC is only the "
    "start: address independently observed penetrations even between two pieces of one system or "
    "two pieces of background equipment. Butt or miter joints without changing their design "
    "centerline. Use construct_ifc_elbow with a justified radius and two stable IFC Names or GlobalIds "
    "to preview or construct tangent bends and real ports. For a generator, write its source first, use "
    "the tool's embed action on that script, then call the inserted add_tangent_elbow function in your "
    "own generator, handle its report, and regenerate the model. A scratch IFC does not update the "
    "generator. Measure physical entry ports and terminal reach; distinguish bare pipe and jacket sizes. "
    "Apply headroom rules to their specified zones and objects, retain required components and report "
    "any irreconcilable dimensions. Preserve connectivity and required row coverage as you reroute. Resolve large "
    "groups of faults by fixing the common placement or junction constructor. Re-run the generator "
    "and compare the observed fault counts and locations after each change. If geometric constraints "
    "depend on drawings or unsupported rules, independently measure them and describe the remaining "
    "uncertainty. Do not satisfy checks by discarding, hiding, misclassifying, or relabeling "
    "elements, or weakening task-derived dimensions."
)
