"""Synthetic tees with different rotations, length units and unequal branch diameters."""
import math
import unittest
import numpy as np
import ifcopenshell
import ifcopenshell.validate as val
from test_fitting_geometry import Building,make_leg
from tee_geometry import add_orthogonal_tee,add_orthogonal_tees
from ifcopenshell.util.system import get_ports,get_connected_port,get_port_element


def fixture(mm=True,yaw=0.,circle=True,hollow=False):
    b=Building(mm); c=np.array([4800.,-3700.,650.]) if mm else np.array([-12500.,28000.,2200.])
    k=1. if mm else 2.
    d=np.array([math.cos(yaw),math.sin(yaw),0.]);v=np.array([-d[1],d[0],0.]);s=[]
    for name,start,direction,width in (("A",c-d*1300*k,d,120.),("B",c,d,120.),("C",c,v,60.)):
        o=make_leg(b,name,start,direction,width*k,1300*k,circle);s.append(o)
        if hollow:
            solid=o.Representation.Representations[0].Items[0];prev=solid.SweptArea
            if circle:
                solid.SweptArea=b.f("IfcCircleHollowProfileDef",ProfileType="AREA",Radius=prev.Radius,WallThickness=5*k/b.scale)
            else:
                solid.SweptArea=b.f("IfcRectangleHollowProfileDef",ProfileType="AREA",XDim=prev.XDim,YDim=prev.YDim,WallThickness=3*k/b.scale)
    sys=b.f("IfcDistributionSystem",GlobalId=ifcopenshell.guid.new(),Name="Synthetic supply loop")
    b.f("IfcRelAssignsToGroup",GlobalId=ifcopenshell.guid.new(),RelatingGroup=sys,RelatedObjects=s)
    b.model.by_type("IfcProject")[0].Name="Synthetic coordination study"
    for frame in b.model.by_type("IfcAxis2Placement3D"):
        if frame.RefDirection and not frame.Axis:frame.Axis=b.f("IfcDirection",DirectionRatios=(0.,0.,1.))
    return b,c,s


class TeeTests(unittest.TestCase):
    def test_fabricated_bodies_ports_and_centerlines_on_reopen(self):
        for mm,angle,pipe,hollow in ((True,0.,True,False),(False,.42,False,False),(True,.23,True,True),(False,.36,False,True)):
            with self.subTest(mm=mm,hollow=hollow):
                b,c,legs=fixture(mm,angle,pipe,hollow);scale=1 if mm else 2
                src=b.model.to_string();m,r=add_orthogonal_tee(b.model,"A","B","C",200*scale,150*scale)
                self.assertEqual(r['status'],'applied',r);self.assertEqual(b.model.to_string(),src)
                self.assertAlmostEqual(r['trimmed_mm'],r['added_fitting_axis_mm'])
                f=m.by_guid(r['fitting_guid'])
                surfaces=m.by_type("IfcRelConnectsElements")
                self.assertEqual(len(surfaces),3)
                self.assertTrue(all(rel.ConnectionGeometry.SurfaceOnRelatingElement.is_a("IfcCurveBoundedPlane") for rel in surfaces))
                self.assertEqual(len(get_ports(f)),3);self.assertEqual(len(m.by_type('IfcRelConnectsPorts')),3)
                self.assertEqual({get_port_element(get_connected_port(p)).GlobalId for p in get_ports(f)},{o.GlobalId for o in legs})
                rec=r["fittings"][0];self.assertEqual(rec['bore_explicit'],hollow)
                self.assertTrue(all(x['fitting_face_mm2']>0 and x['port_gap_mm']<=1e-4 for x in rec['verified_faces']))
                self.assertAlmostEqual(rec['measured_axis_length_mm'],550*scale)
                # Both sources in the test fixture and generated IFC remain semantically valid.
                logger=val.json_logger();val.validate(m,logger,express_rules=True)
                self.assertFalse(logger.statements,[(x.get('attribute'),x.get('message','')[:90]) for x in logger.statements])

    def test_mismatched_systems_and_unbuildable_takeoffs_preserve_input(self):
        b,c,legs=fixture();s=b.f("IfcDistributionSystem",GlobalId=ifcopenshell.guid.new(),Name="Separate return")
        b.f("IfcRelAssignsToGroup",GlobalId=ifcopenshell.guid.new(),RelatingGroup=s,RelatedObjects=[legs[2]])
        m,r=add_orthogonal_tee(b.model,'A','B','C',100,120)
        self.assertEqual(r['status'],'unchanged');self.assertIn('cross-system',r['reason'])
        b,c,legs=fixture()
        _,r=add_orthogonal_tee(b.model,'A','B','C',.01,10)
        self.assertEqual(r['status'],'unchanged');self.assertIn('too short',r['reason'])

    def test_duplicate_port_or_interfering_obstacle_not_accepted(self):
        b,c,legs=fixture(); req={'run_a':'A','run_b':'B','branch':'C','run_takeoff_mm':200,'branch_takeoff_mm':150}
        _,r=add_orthogonal_tees(b.model,[req,req])
        self.assertEqual(r['status'],'unchanged');self.assertIn('same straight endpoint',r['reason'])
        b.element('IfcColumn','real obstacle',c-[0,0,100],(70,70,250))
        _,r=add_orthogonal_tees(b.model,[req]);self.assertEqual(r['status'],'unchanged');self.assertIn('intersects',r['reason'])
