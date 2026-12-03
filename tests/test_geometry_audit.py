import math
import unittest

try:
    import ifcopenshell
    import ifcopenshell.geom
except ImportError:
    ifcopenshell = None

from geometry_audit import audit_routes


class Building:
    def __init__(self, millimetres=True):
        self.model = ifcopenshell.file(schema="IFC4")
        self.scale = 1. if millimetres else 1000.
        self.f = self.model.create_entity
        self.ctx = self.f("IfcGeometricRepresentationContext", None, "Model", 3, 1e-7,
                          self.frame(), None)
        units = self.f("IfcUnitAssignment", [self.f("IfcSIUnit", None, "LENGTHUNIT",
                                                    "MILLI" if millimetres else None, "METRE")])
        self.f("IfcProject", GlobalId=ifcopenshell.guid.new(), RepresentationContexts=[self.ctx], UnitsInContext=units)

    def frame(self, point=(0, 0, 0), yaw=0):
        p=self.f("IfcCartesianPoint", [float(v)/self.scale for v in point])
        direction=self.f("IfcDirection", [math.cos(yaw), math.sin(yaw), 0.0])
        return self.f("IfcAxis2Placement3D", p, None, direction)

    def element(self, kind, name, xyz, size, yaw=0., parent=None):
        profile=self.f("IfcRectangleProfileDef","AREA",None,None,float(size[0])/self.scale,float(size[1])/self.scale)
        shape=self.f("IfcExtrudedAreaSolid",profile,self.frame(),self.f("IfcDirection",[0.,0.,1.]),float(size[2])/self.scale)
        rep=self.f("IfcShapeRepresentation",self.ctx,"Body","SweptSolid",[shape])
        geom=self.f("IfcProductDefinitionShape",None,None,[rep])
        place=self.f("IfcLocalPlacement",parent,self.frame(xyz,yaw))
        return self.f(kind,GlobalId=ifcopenshell.guid.new(),Name=name,ObjectPlacement=place,Representation=geom)


@unittest.skipIf(ifcopenshell is None, "requires IfcOpenShell")
class GeometryAuditTests(unittest.TestCase):
    def test_overlap_same_service_contact_and_project_units(self):
        for millimetres in (True,False):
            b=Building(millimetres)
            base=b.f("IfcLocalPlacement",None,b.frame((15000,9000,200)))
            b.element("IfcPipeSegment","leg1",(0,0,0),(1000,100,100),parent=base)
            b.element("IfcPipeSegment","leg2",(1000,0,0),(1000,100,100),parent=base)
            cfg={"overlap_tolerance_mm":2,"check_connectivity":True}
            self.assertEqual(audit_routes(b.model,cfg)["status"],"passed")
            b.element("IfcPipeSegment","bad leg",(0,30,0),(1000,100,100),parent=base)
            out=audit_routes(b.model,cfg)
            self.assertEqual(out["status"],"failed")
            self.assertIn("same-service",str(out))
            self.assertIn("70.00 mm",str(out))
            self.assertIn("15000.00",str(out))

    def test_rotated_oblique_body_and_aabb_false_alarm(self):
        b=Building()
        angle=math.pi/4
        b.element("IfcCableSegment","diagonal",(0,0,0),(1200,80,60),angle)
        b.element("IfcColumn","nearby",(0,450,0),(70,70,100))
        cfg={"overlap_tolerance_mm":2}
        self.assertEqual(audit_routes(b.model,cfg)["status"],"passed")
        b.element("IfcColumn","intrusion",(20,20,-20),(110,110,100))
        self.assertEqual(audit_routes(b.model,cfg)["status"],"failed")

    def test_nested_placement_makes_rotated_centreline_cover_the_row(self):
        b=Building(False)
        parent=b.f("IfcLocalPlacement",None,b.frame((2000,9000,0),math.pi/2))
        # The two centres land at (2000,9500) and (2000,10500).
        b.element("IfcCableCarrierSegment","leg1",(500,0,0),(1000,90,60),parent=parent)
        b.element("IfcCableCarrierSegment","leg2",(1500,0,0),(1000,90,60),parent=parent)
        cfg={"service_classes":{"IfcCableCarrierSegment":"Data"},"check_connectivity":True,
             "entry_points_mm":{"Data":[2000,9000]},
             "rows":[{"name":"North","axis":"y","start_mm":9000,"end_mm":11000,"cross_mm":2010}],
             "row_reach_mm":25,"min_row_fraction":1,
             "targets":[{"name":"terminal","service":"Data","point_mm":[2000,11000,30],"reach_mm":1}]}
        self.assertEqual(audit_routes(b.model,cfg)["status"],"passed")
        cfg["targets"][0]["point_mm"]=[2000,11250,30]
        result=audit_routes(b.model,cfg)
        self.assertIn("250.00 mm",str(result))
        self.assertEqual(result["status"],"failed")

    def test_separation_coverage_and_connectivity_diagnoses(self):
        b=Building()
        b.element("IfcPipeSegment","p1",(250,0,0),(500,100,100))
        b.element("IfcPipeSegment","p2",(850,0,0),(300,100,100))
        b.element("IfcCableSegment","bus",(500,200,0),(1000,100,100))
        cfg={"service_classes":{"IfcPipeSegment":"water","IfcCableSegment":"power"},
             "check_connectivity":True,"overlap_tolerance_mm":2,
             "separations":[{"services":["power","water"],"minimum_mm":120,"metric":"axis"}],
             "rows":[{"axis":"x","name":"R","start_mm":0,"end_mm":1000,"cross_mm":0}],
             "row_reach_mm":250,"min_row_fraction":.9}
        out=audit_routes(b.model,cfg)
        self.assertEqual(out["status"],"failed")
        evidence=" ".join(out["diagnostics"])
        self.assertIn("2 disconnected",evidence)
        self.assertIn("200.00 mm apart",evidence)
        self.assertIn("coverage 0.800",evidence)
        self.assertIn("100.00 < 120",evidence)

    def test_unknown_spec_never_yields_a_pass(self):
        b=Building()
        b.element("IfcBuildingElementProxy","block",(0,0,0),(300,300,250))
        self.assertEqual(audit_routes(b.model,{})["status"],"unverified")
        self.assertEqual(audit_routes(b.model,{"overlap_tolerance_mm":-2})["status"],"unverified")


if __name__=="__main__":
    unittest.main()
