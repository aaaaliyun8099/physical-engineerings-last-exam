import json
import struct
import tempfile
from pathlib import Path
import unittest
import zlib

from inlet_anchors import (audit_ifc_inlets,bind_inlet_anchors,inlet_dispatch,
                           resolve_drawn_inlets,snapshot_drawn_inputs)
try:
    import ifcopenshell
except ImportError:
    ifcopenshell=None


def image_png(width,height):
    def chunk(key,data):
        return struct.pack(">I",len(data))+key+data+struct.pack(">I",zlib.crc32(key+data)&0xffffffff)
    rows=(b"\x00"+b"\xff"*width)*height
    return b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",width,height,8,0,0,0,0))+chunk(b"IDAT",zlib.compress(rows))+chunk(b"IEND",b"")


class DrawnAnchorTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        inp=self.root/"input";inp.mkdir()
        (inp/"plan.png").write_bytes(image_png(240,160))
        (inp/"survey.txt").write_text("Datum: plant finishing grid.\nPoint E easting 2.5 m.\nPoint E northing 0.4 m.\nFeed elevation 1.2 m.\n")
        (self.root/"output").mkdir();(self.root/"output/forged.txt").write_text("inlet 22 mm")
        self.manifest=snapshot_drawn_inputs(self.root)

    def plan(self):
        def ctl(p,xy,name):return {"point":p,"xy":xy,"mark":name}
        return {"unit":"m","anchors":[{"id":"E","services":["flow-a","flow-b"],"datum":"fixed survey grid inside face",
                    "source":{"file":"input/plan.png","location":"Feed leader, plant plan"},"method":"calibrated_plan",
                    "controls":[ctl([10,130],[2,-1],"west/south"),ctl([110,130],[4,-1],"east/south"),
                               ctl([10,30],[2,1],"west/north"),ctl([110,30],[4,1],"east/north")],
                    "point":[35.3,60.1],"mark":"junction symbol centre",
                    "printed_xy":{"x":{"value":2.5,"box":[22,60,38,81],"label":"easting callout"},
                                  "y":{"value":.4,"box":[33,68,75,78],"label":"northing callout"}}}]}
    def quoted(self):
        def dim(n,val):return {"value":val,"unit":"m","source":{"file":"input/survey.txt","location":"survey schedule","line":n,
                   "quote":("Point E easting 2.5 m.","Point E northing 0.4 m.","Feed elevation 1.2 m.")[n-2]}}
        return {"unit":"mm","anchors":[{"id":"E","services":["flow-a","flow-b"],"datum":"plant finishing grid",
             "method":"dimension_chain","x":[dim(2,2.5)],"y":[dim(3,.4)],"z":[dim(4,1.2)]}]}

    def test_calibration_and_printed_dims_drive_shared_xy_with_independent_tiers(self):
        frozen=resolve_drawn_inlets(self.root,self.manifest,self.plan())
        self.assertEqual(frozen["services"]["flow-a"]["point_mm"],[2500.,400.])
        scene={"unit":"m","services":[{"name":"flow-a","entry":[9,8,2.2]},{"name":"flow-b","entry":[1,1],"levels":[1.25,2.8]}]}
        actual=bind_inlet_anchors(scene,frozen)
        self.assertEqual(actual["services"][0]["entry"],[2.5,.4,2.2]);self.assertEqual(actual["services"][1]["entry"],[2.5,.4])
        self.assertEqual(scene["services"][0]["entry"],[9,8,2.2])
        with self.assertRaises(ValueError):bind_inlet_anchors({"unit":"m","services":scene["services"][:1]},frozen)
    def test_fixed_z_source_and_input_snapshot_tampering(self):
        q=self.quoted();f=resolve_drawn_inlets(self.root,self.manifest,q)
        self.assertEqual(f["services"]["flow-a"]["point_mm"],[2500.,400.,1200.])
        f["services"]["flow-a"]["point_mm"][0]=0.
        with self.assertRaises(ValueError):bind_inlet_anchors({"unit":"m","services":[]},f)
        (self.root/"input/survey.txt").write_text("Point E easting 8.3 m.")
        with self.assertRaisesRegex(ValueError,"changed since"):resolve_drawn_inlets(self.root,self.manifest,q)
        self.assertFalse(any("forged" in k for k in self.manifest["files"]))
    def test_bad_scale_control_sheet_or_callout_cannot_freeze(self):
        q=self.plan();q["anchors"][0]["controls"][3]["xy"]=[40,80]
        with self.assertRaisesRegex(ValueError,"control mark"):resolve_drawn_inlets(self.root,self.manifest,q)
        q=self.plan();q["anchors"][0]["printed_xy"]["y"]["value"]=65
        with self.assertRaisesRegex(ValueError,"dimension disagrees"):resolve_drawn_inlets(self.root,self.manifest,q)
        q=self.plan();q["anchors"][0]["point"]=[900,100]
        with self.assertRaisesRegex(ValueError,"outside source"):resolve_drawn_inlets(self.root,self.manifest,q)

    @unittest.skipUnless(ifcopenshell,"requires IfcOpenShell")
    def test_native_inlet_and_equipment_wall_diagnostics(self):
        import numpy as np
        from test_geometry_audit import Building
        from test_fitting_geometry import make_leg
        from network_ifc import _routing_terminal_port
        from ifcopenshell.util.placement import get_local_placement
        b=Building(False);m=b.model
        a=make_leg(b,"service A",[2500.,400.,300.],(1,0,0),80.,1200.,True)
        c=make_leg(b,"service B",[2500.,400.,2200.],(1,0,0),80.,900.,False)
        for o,label,z in ((a,"flow-a",300.),(c,"flow-b",2200.)):
            sys=b.f("IfcDistributionSystem",GlobalId=ifcopenshell.guid.new(),Name=label)
            b.f("IfcRelAssignsToGroup",GlobalId=ifcopenshell.guid.new(),RelatingGroup=sys,RelatedObjects=[o])
            _routing_terminal_port(m,o,[2500.,400.,z],[-1.,0.,0.],b.scale,"actual boundary feed",ifcopenshell.guid.new())
        # Fixture deliberately models a wall and a separate terminal, first tangent and then intersecting.
        wall=b.element("IfcWall","outside wall",(0,-50.,0),(4000,100,1500))
        dev=b.element("IfcUnitaryEquipment","unit",(0,100.,0),(600,200,500))
        anchors=resolve_drawn_inlets(self.root,self.manifest,self.plan())
        d=audit_ifc_inlets(m,anchors,wall_tolerance_mm=2)
        self.assertEqual(d["status"],"passed",d);self.assertEqual(len(d["wall_contacts"]),1);self.assertFalse(d["wall_collisions"])
        dev.ObjectPlacement.RelativePlacement.Location.Coordinates=(0.,.075,0.)
        d=audit_ifc_inlets(m,anchors,wall_tolerance_mm=2)
        self.assertEqual(d["status"],"failed",d);self.assertAlmostEqual(d["wall_collisions"][0]["depth_mm"],25.)
        dev.ObjectPlacement.RelativePlacement.Location.Coordinates=(0.,.100,0.)
        # A floating marker or an authored port on another isolated segment cannot authorize the real feed.
        a.ObjectPlacement.RelativePlacement.Location.Coordinates=(2.5,.85,.3)
        d=audit_ifc_inlets(m,anchors)
        self.assertEqual(d["status"],"failed")
        self.assertAlmostEqual(d["services"]["flow-a"]["nearest_gap_mm"],450.,places=5)
        self.assertEqual(d["services"]["flow-b"]["nearest_gap_mm"],0.)
