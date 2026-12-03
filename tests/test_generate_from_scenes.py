import json
import unittest
import tempfile
import os
import sys
import subprocess
import hashlib
from pathlib import Path
try:
    import ifcopenshell
except ImportError:
    ifcopenshell=None
from generate_from_scenes import generate_from_scenes, library_source


def schedules():
    background={"id":"fixture-room","units":"mm","spatial":{"project":"Trial","site":"Site","building":"Works","storey":"Bay"},
                "sources":{"s":"Synthetic QA geometry"},"catalog":{"pedestal":{"ifc_class":"IfcBuildingElementProxy",
                "shape":"box","size":[300,320,450],"evidence":"s"}},"items":[{"type":"pedestal","tag":"PED-7",
                "at":[6220,4900,0],"evidence":"s"}]}
    route={"unit":"mm","axis":"x","bounds":[0,0,6900,5350],"overlap_tolerance":1.3,
           "rows":[{"id":"r1","start":1500,"end":5800,"cross":1500},{"id":"r2","start":1600,"end":5700,"cross":3990}],
           "services":[{"name":"supply","entry":[0,2250],"levels":[1170,2200],"width":84,"height":84,"bend_radius":175,
                        "row_reach":540,"row_fraction":.78,"ifc_class":"IfcPipeSegment","profile":"round",
                        "terminals":[{"id":"outlet","box":[5500,3750,5850,4200],"reach":660}]}]}
    return background,route


@unittest.skipUnless(ifcopenshell is not None, "requires the IFC task environment")
class SceneGeneratorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.library=library_source(Path(os.environ.get("SCENE_LIBRARY",Path(__file__).resolve().parents[1])))
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.p=Path(self.tmp.name);self.f=self.p/"output"/"solution.py";self.f.parent.mkdir()
        self.f.write_text("prior usable candidate")
        self.bg,self.rt=schedules()
        self.req={"generator":"output/solution.py","background":self.bg,"routing":self.rt}

    def go(self):return generate_from_scenes(self.req,self.library,self.p,80)

    def test_install_and_reproduce_after_removing_input_scene_files(self):
        # This obstacle only affects the lower permitted tier. Both remain buildable.
        self.bg["catalog"]["block"]={"ifc_class":"IfcBuildingElementProxy","shape":"box",
                                      "size":[750,1200,360],"evidence":"s"}
        self.bg["items"].append({"type":"block","tag":"T1","at":[4925,2900,990],"evidence":"s"})
        self.rt["obstacles"]=[{"box":[4550,2300,990,5300,3500,1350],"clearance":20}]
        (self.p/"bg.json").write_text(json.dumps(self.bg))
        (self.p/"r.json").write_text(json.dumps(self.rt));self.req.update(background="bg.json",routing="r.json")
        self.req["variants"]=[{"name":"higher","levels":{"supply":[2200]}},{"name":"lower","levels":{"supply":[1170]}}]
        r=self.go();self.assertEqual(r["status"],"installed",r)
        passing=[x for x in r["candidates"] if x["status"]=="passed"]
        self.assertEqual(len(passing),2,r)
        self.assertGreater(abs(passing[0]["length_mm"]-passing[1]["length_mm"]),10,r)
        self.assertAlmostEqual(r["length_mm"],min(x["length_mm"] for x in passing))
        self.assertGreater(r["length_mm"],2000)
        for name in ("bg.json","r.json"):(self.p/name).unlink()
        out=self.p/"elsewhere"/"new.ifc"
        sub=subprocess.run([sys.executable,"-I",str(self.f),str(out)],cwd=self.p,capture_output=True,text=True,timeout=60)
        self.assertEqual(sub.returncode,0,sub.stdout)
        self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(),r["ifc_sha256"])
        self.assertEqual(ifcopenshell.open(str(out)).schema,"IFC4")
        self.assertEqual([p.name for p in self.f.parent.iterdir()],["solution.py"])

    def test_no_plan_preserves_existing_entry(self):
        self.rt["obstacles"]=[{"box":[0,0,-1000,6900,5350,5000],"clearance":0}]
        r=self.go();self.assertEqual(r["status"],"no_verified_generator",r)
        self.assertEqual(r["candidates"][0]["status"],"no_plan",r)
        self.assertIn("supply",r["candidates"][0]["blocked_services"])
        self.assertTrue(r["candidates"][0]["service_diagnostics"][0]["entry_inside_obstacle_indices"])
        self.assertEqual(self.f.read_text(),"prior usable candidate")

    def test_metre_frame_with_required_semantic_anchor(self):
        self.bg["units"]="m"
        self.bg["catalog"]["pedestal"]["size"]=[.17,.5,.24]
        self.bg["items"][0]["at"]=[-1.65,6.8,0]
        self.rt.update(unit="m",axis="y",bounds=[-2,0,3.5,7.2],
                       rows=[{"id":"north","start":1.32,"end":5.9,"cross":-.9},
                             {"id":"south","start":1.15,"end":5.72,"cross":2.55}],
                       overlap_tolerance=.001)
        self.rt["services"]=[{"name":"air","entry":[.20,0],"levels":[1.25],"width":.11,
            "height":.08,"bend_radius":.2,"row_reach":.72,"row_fraction":.66,
            "ifc_class":"IfcDuctSegment","profile":"rectangle"}]
        self.req["extra_audit"]={"anchors":[{"element":"PED-7","point_mm":[-1650,6800,120],
                                             "tolerance_mm":.1,"reference":"center"}]}
        ans=self.go();self.assertEqual(ans["status"],"installed",ans)
        old=self.f.read_bytes();self.req["extra_audit"]["anchors"][0]["point_mm"]=[-50,50,30]
        ans=self.go();self.assertEqual(ans["status"],"no_verified_generator",ans)
        self.assertIn("failed",ans["candidates"][0]["status"])
        self.assertEqual(self.f.read_bytes(),old)

    def test_bad_background_clash_cannot_win(self):
        self.bg["items"].append({**self.bg["items"][0],"tag":"overlapping-unit"})
        r=self.go();self.assertEqual(r["status"],"no_verified_generator",r)
        self.assertEqual(r["candidates"][0]["status"],"failed_physics",r)
        self.assertEqual(self.f.read_text(),"prior usable candidate")

    def test_no_variant_can_remove_mandatory_targets_or_add_unapproved_levels(self):
        for variant in [{"rows":[]},{"levels":{"supply":[-75]}},{"service_order":[]}]:
            self.req["variants"]=[variant]
            with self.assertRaises(ValueError):self.go()
        self.assertEqual(self.f.read_text(),"prior usable candidate")

if __name__=="__main__":unittest.main()

