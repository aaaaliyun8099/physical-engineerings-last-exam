import unittest

from test_geometry_audit import Building, ifcopenshell
from route_repair import repair_route_joints, shorten_route_tails


def segment(b, name, xyz, axis, depth):
    f=b.f
    pos=f("IfcCartesianPoint",list(map(float,xyz)))
    z=f("IfcDirection",list(map(float,axis)))
    x=f("IfcDirection", [0.,1.,0.] if axis[0] else [1.,0.,0.])
    place=f("IfcLocalPlacement",None,f("IfcAxis2Placement3D",pos,z,x))
    prof=f("IfcRectangleProfileDef","AREA",None,None,100.,40.)
    solid=f("IfcExtrudedAreaSolid",prof,b.frame(),f("IfcDirection",[0.,0.,1.]),float(depth))
    rep=f("IfcShapeRepresentation",b.ctx,"Body","SweptSolid",[solid])
    return f("IfcCableCarrierSegment",GlobalId=ifcopenshell.guid.new(),Name=name,
             ObjectPlacement=place,Representation=f("IfcProductDefinitionShape",None,None,[rep]))


@unittest.skipUnless(ifcopenshell,"requires IfcOpenShell")
class RemediationTests(unittest.TestCase):
    def test_trim_tee_and_shorten_with_constraints(self):
        b=Building()
        segment(b,"main",(0,0,100),(1,0,0),1000)
        segment(b,"branch",(500,0,100),(0,1,0),600)
        req={"service_classes":{"IfcCableCarrierSegment":"data"},
             "overlap_tolerance_mm":2, "check_connectivity":True,
             "entry_points_mm":{"data":[0,0]},
             "rows":[{"axis":"x","start_mm":0,"end_mm":1000,"cross_mm":0}],
             "row_reach_mm":60,"min_row_fraction":.8,
             "targets":[{"name":"terminal","service":"data","point_mm":[500,600],"reach_mm":100}]}
        original=b.model.to_string()
        fixed,report=repair_route_joints(b.model,req)
        self.assertEqual(report["status"],"applied",report)
        self.assertEqual(report["before"]["conflicts"]["same_service"],1)
        self.assertEqual(report["after"]["conflicts"]["same_service"],0)
        self.assertAlmostEqual(report["edits"][0]["trim_start_mm"],50.)
        self.assertEqual(b.model.to_string(),original)
        _,short=shorten_route_tails(fixed,req,["data"])
        self.assertEqual(short["status"],"applied",short)
        self.assertAlmostEqual(short["saved_mm"],300,delta=.01)
        self.assertEqual(short["network_after"]["status"],"passed")

    def test_independent_cross_service_obstruction_is_preserved(self):
        b=Building()
        segment(b,"duct",(0,0,100),(1,0,0),1000)
        b.element("IfcColumn","column",(600,0,0),(80,80,160))
        _,report=repair_route_joints(b.model,{"overlap_tolerance_mm":2})
        self.assertEqual(report["status"],"unchanged")
        self.assertEqual(report["after"]["conflicts"]["route_obstacle"],1)
