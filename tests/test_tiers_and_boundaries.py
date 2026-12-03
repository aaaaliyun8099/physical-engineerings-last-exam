import math
import tempfile
from pathlib import Path
import unittest

from service_tiers import tier_options
from scene_background import build_background,write_model
from geometry_audit import _ga_group
from ifc_schema_validation import validate_ifc_schema


class TierPolicyTests(unittest.TestCase):
    def scenario(self):
        return {"unit":"mm","rows":[{"id":"r","start":10,"end":1810,"cross":200}],
                "services":[{"name":n,"entry":[0,35,450],"levels":[450],"width":110,"height":100,
                             "row_reach":210,"row_fraction":.71} for n in ["feed","return"]],
                "separations":[{"services":["feed","return"],"minimum":130}],
                "tier_policy":{"source":"synthetic section","bands":{"lower":{"bottom":-650,"top":-25,"source":"fixture section"},
                                                                    "upper":{"bottom":300,"top":850,"source":"fixture section"}},
                    "services":{n:{"source":"permitted by fixture", "entry_z":"source_xy_only",
                                   "allowed":[{"band":"lower","clear_above":15},{"band":"upper"}]} for n in ("feed","return")}}}

    def test_joint_tiers_respect_amended_envelopes_source_inlets_and_access(self):
        x=self.scenario();x["tier_policy"]["clear_below_services"]=[{"service":"feed","band":"lower","minimum":130,"source":"test access"}]
        lock={"services":{"feed":{"point_mm":[1,40]},"return":{"point_mm":[1,40]}}}
        choices=tier_options(x,lock)
        self.assertTrue(choices)
        for _,v in choices:
            a,b=v["services"];za=a["levels"][0];zb=b["levels"][0]
            self.assertEqual(a["entry"],[1,40]);self.assertEqual(b["entry"],[1,40])
            self.assertGreaterEqual(abs(za-zb)+1e-7,230)
            for s,z in [(a,za),(b,zb)]:
                bounds=x["tier_policy"]["bands"][s["selected_band"]]
                self.assertGreaterEqual(z-50,bounds["bottom"]);self.assertLessEqual(z+50,bounds["top"])
            if a["selected_band"]=="lower":self.assertGreaterEqual(za-50,-650+130)
        self.assertEqual(x["services"][0]["entry"],[0,35,450]) # input not mutated
        with self.assertRaises(ValueError):tier_options(x,None)

    def test_explicit_xyz_and_unsatisfiable_bands(self):
        x=self.scenario();lock={"services":{"feed":{"point_mm":[3,40,461]},"return":{"point_mm":[6,40,748]}}}
        self.assertTrue(all(s["entry"]==lock["services"][s["name"]]["point_mm"] for _,v in tier_options(x,lock) for s in v["services"]))
        for band in x["tier_policy"]["bands"].values():band["top"]=band["bottom"]+30
        self.assertEqual(tier_options(x,lock),[])


class PhysicalBoundaryTests(unittest.TestCase):
    def test_semantic_boundary_frame_and_real_thickness(self):
        import ifcopenshell.geom as g
        from ifcopenshell.util.placement import get_local_placement
        room={"id":"warehouse-fixture","units":"mm","spatial":{"project":"P","site":"Q","building":"R","storey":"S"},
              "sources":{"doc":"Synthetic span, thickness and outward datum"},
              "catalog":{"known":{"evidence":"doc","shape":"inside_wall_face","ifc_class":"IfcWall","span":1600,
                                  "height":1400,"thickness":180,"outward_side":"negative_local_y"},
                         "face":{"evidence":"doc","shape":"inside_wall_face","ifc_class":"IfcWall","span":800,
                                 "height":1100,"thickness_status":"unspecified","outward_side":"positive_local_y"}},
              "items":[{"type":"known","evidence":"doc","tag":"K","at":[900,640,0]},
                       {"type":"face","evidence":"doc","tag":"U","at":[2400,640,0]}]}
        m,_,_,parts=build_background(room)
        settings=g.settings();settings.set("use-world-coords",True)
        def extent(obj):
            shape=g.create_shape(settings,obj)
            verts=tuple(shape.geometry.verts)
            return [(min(verts[i::3])*1000,max(verts[i::3])*1000) for i in range(3)]
        known,unknown=extent(parts["K"]),extent(parts["U"])
        self.assertAlmostEqual(known[1][0],460);self.assertAlmostEqual(known[1][1],640)
        self.assertAlmostEqual(unknown[1][0],640);self.assertAlmostEqual(unknown[1][1],640)
        self.assertAlmostEqual(unknown[0][1]-unknown[0][0],800)
        self.assertEqual(parts["U"].Representation.Representations[0].RepresentationType,"SurfaceModel")
        with tempfile.TemporaryDirectory() as d:
            f=Path(d)/"wall.ifc";write_model(m,f)
            self.assertEqual(validate_ifc_schema(f)["status"],"passed")

    def test_shared_ifc_class_does_not_merge_two_physical_services(self):
        import ifcopenshell, ifcopenshell.guid
        m=ifcopenshell.file(schema="IFC4");g=ifcopenshell.guid.new
        for name in ("process feed","process return"):
            s=m.create_entity("IfcDistributionSystem",GlobalId=g(),Name=name)
            parts=[m.create_entity(cls,GlobalId=g(),Name=name+cls) for cls in ("IfcPipeSegment","IfcPipeFitting")]
            m.create_entity("IfcRelAssignsToGroup",GlobalId=g(),RelatingGroup=s,RelatedObjects=parts)
            for part in parts:self.assertEqual(_ga_group(part,{"IfcPipeSegment":"wrong","IfcPipeFitting":"wrong"}),name)
        orphan=m.create_entity("IfcPipeSegment",GlobalId=g(),Name="explicit fallback")
        self.assertEqual(_ga_group(orphan,{"IfcPipeSegment":"unassigned fluid"}),"unassigned fluid")

