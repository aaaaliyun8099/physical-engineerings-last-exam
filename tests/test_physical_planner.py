"""End-to-end physical verification of the planner. Run in the IFC task image."""
import unittest

try:
    import ifcopenshell
except ImportError:
    ifcopenshell=None
from test_planner import two_bank_scene, rotated_scene
from network_ifc import realize_service_networks


@unittest.skipUnless(ifcopenshell, "requires IfcOpenShell")
class PhysicalPlannerTests(unittest.TestCase):
    def test_true_tangent_bodies_and_ports_in_both_world_frames(self):
        from test_geometry_audit import Building
        from ifcopenshell.util.system import get_ports
        for scene,kind,cls in ((two_bank_scene(),"round","IfcPipeSegment"),
                               (rotated_scene(),"rectangle","IfcCableCarrierSegment")):
            with self.subTest(cls=cls):
                s=scene["services"][0];s.update(ifc_class=cls,profile=kind)
                scene["background_obstacles"]="declared"
                mm=scene["unit"]=="mm";b=Building(mm)
                b.f("IfcBuildingStorey",GlobalId=ifcopenshell.guid.new(),Name="Plant room",
                    ObjectPlacement=b.f("IfcLocalPlacement",None,b.frame((1250,860,330))))
                # Physical obstacles are actually present. Planner boxes use project
                # coordinates and are independently checked against these solids.
                for ix,ob in enumerate(scene["obstacles"]):
                    lo,hi=ob["box"][:3],ob["box"][3:]
                    u=1 if mm else 1000.
                    b.element("IfcBuildingElementProxy","obstacle"+str(ix),((lo[0]+hi[0])*u/2,(lo[1]+hi[1])*u/2,lo[2]*u),
                              tuple((h-l)*u for l,h in zip(lo,hi)))
                orig=b.model.to_string()
                model,r=realize_service_networks(b.model,scene)
                self.assertEqual(b.model.to_string(),orig)
                self.assertEqual(r["status"],"applied",r)
                data=r["physical_products"][s["name"]]
                self.assertGreaterEqual(len(data["fittings"]),2)
                self.assertEqual(len(model.by_type("IfcRelConnectsPorts")),2*len(data["fittings"]))
                self.assertEqual(len(get_ports(model.by_guid(data["fittings"][0]))),2)
                self.assertGreaterEqual(min(data["verified_coverage"].values())+1e-7,s["row_fraction"])
                self.assertLessEqual(max(data["verified_terminal_gap_mm"].values()),s["terminals"][0]["reach"]*(1 if mm else 1000)+1e-4)
                self.assertTrue(model.by_guid(data["entry"]).is_a("IfcDistributionPort"))
