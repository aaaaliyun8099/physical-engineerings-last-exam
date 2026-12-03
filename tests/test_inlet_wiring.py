import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import inlet_gate
from inlet_anchors import snapshot_drawn_inputs,resolve_drawn_inlets
from routing_review import attach_rules
from scene_recovery import make_driver
from test_generate_from_scenes import schedules


class InletWiringTests(unittest.TestCase):
    def test_source_requirement_never_quietly_passes_a_missing_lock(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/inlet_gate.REQUIRED).write_text("1")
            f=attach_rules([{"path":"out.py","generates":{"name":"out.ifc"}}],root,"/work",{})
            self.assertEqual(f[0]["generates"]["drawn_inlets"],{"required":True,"anchors":None})
            self.assertTrue(inlet_gate.drawing_entry_required("Route from the entries marked on drawing sheets."))
            self.assertFalse(inlet_gate.drawing_entry_required("Generate the IFC from numeric route coordinates."))

    def test_same_trusted_anchor_reaches_bind_output_and_postrun_checker(self):
        try:import ifcopenshell
        except ImportError:self.skipTest("task-side IFC required")
        code=Path(__file__).resolve().parents[1]
        driver=make_driver(code)
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/"input").mkdir();(root/"scene").mkdir()
            source=root/"input"/"survey.txt"
            sx="Feed easting 0 mm.";sy="Feed northing 2250 mm."
            source.write_text(sx+"\n"+sy+"\n")
            manifest=snapshot_drawn_inputs(root)
            def component(n,value,line):
                return {"value":value,"unit":"mm","source":{"file":"input/survey.txt","location":"inlet schedule","line":n,"quote":line}}
            record={"unit":"mm","anchors":[{"id":"E","services":["supply"],"datum":"fixture grid origin",
                        "method":"dimension_chain","x":[component(1,0,sx)],"y":[component(2,2250,sy)]}]}
            locked=resolve_drawn_inlets(root,manifest,record)
            bg,route=schedules();route["services"][0]["entry"]=[0,3200]
            pair={"background":"scene/room.json","routing":"scene/routes.json"}
            (root/pair["background"]).write_text(json.dumps(bg));(root/pair["routing"]).write_text(json.dumps(route))
            gen={"path":"out.py","generates":{"name":"out.ifc","routing":{"overlap_tolerance_mm":1},
                                              "drawn_inlets":{"required":True,"anchors":None}}}
            req={"pair":pair,"generation":{**pair,"generator":"out.py"},"spec":gen,"seconds":100}
            def invoke():
                ran=subprocess.run([sys.executable,"-I","-B","-c",driver],cwd=root,input=json.dumps(req),
                                   capture_output=True,text=True,check=True,timeout=115)
                return json.loads(ran.stdout)
            self.assertEqual(invoke()["status"],"needs_inlet_evidence")
            self.assertFalse((root/"out.py").exists())
            gen["generates"]["drawn_inlets"]["anchors"]=locked
            r=invoke();self.assertEqual(r["status"],"installed",r)
            scratch=root/"output.ifc";out=subprocess.run([sys.executable,"-I","-B",str(root/"out.py"),str(scratch)],
                cwd=root,capture_output=True,timeout=60,text=True,check=True)
            result=json.loads(out.stdout)
            self.assertTrue(any("fingerprint" in s for s in result["physics"]),result)
            import ifcopenshell.util.placement as pl
            m=ifcopenshell.open(str(scratch))
            coords=[pl.get_local_placement(p.ObjectPlacement)[:2,3] for p in m.by_type("IfcDistributionPort") if p.ObjectPlacement]
            self.assertTrue(any(abs(x)<.001 and abs(y-2250)<.001 for x,y in coords))
            self.assertFalse(any(abs(x)<.001 and abs(y-3200)<.001 for x,y in coords))

