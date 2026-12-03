import math
import unittest
import numpy as np

from test_geometry_audit import Building,ifcopenshell
from fitting_geometry import add_tangent_elbow
from geometry_audit import audit_routes, _ga_collect


def make_leg(b, name, origin, direction, width, depth, round_pipe):
    f=b.f
    forward=np.array(direction,dtype=float);forward/=np.linalg.norm(forward)
    # The same upright orientation is preserved through a plan bend in both scenarios.
    right=np.cross([0.,0.,1.],forward);right/=np.linalg.norm(right)
    pos=f("IfcCartesianPoint",Coordinates=tuple(float(v)/b.scale for v in origin))
    frame=f("IfcAxis2Placement3D",Location=pos,Axis=f("IfcDirection",DirectionRatios=tuple(map(float,forward))),
            RefDirection=f("IfcDirection",DirectionRatios=tuple(map(float,right))))
    prof=(f("IfcCircleProfileDef","AREA",None,None,width/(2*b.scale)) if round_pipe else
          f("IfcRectangleProfileDef","AREA",None,None,width/b.scale,(width/2)/b.scale))
    body=f("IfcExtrudedAreaSolid",prof,b.frame(),f("IfcDirection",[0.,0.,1.]),depth/b.scale)
    rep=f("IfcShapeRepresentation",b.ctx,"Body","SweptSolid",[body])
    return f("IfcPipeSegment" if round_pipe else "IfcCableCarrierSegment",GlobalId=ifcopenshell.guid.new(),Name=name,
             ObjectPlacement=f("IfcLocalPlacement",None,frame),Representation=f("IfcProductDefinitionShape",None,None,[rep]))


@unittest.skipUnless(ifcopenshell,"requires IfcOpenShell")
class TangentFittingTests(unittest.TestCase):
    def test_circle_and_rectangular_elbows_translated_rotated_and_rescaled(self):
        from ifcopenshell.util.system import get_ports,get_port_element,get_connected_port
        for mm,yaw,factor,base,pipe in [(True,0.,1.,(4000.,2500.,1800.),True),
                                         (False,math.pi/6,2.,(-9000.,30000.,150.),False)]:
            with self.subTest(pipe=pipe):
                b=Building(mm)
                x=np.array([math.cos(yaw),math.sin(yaw),0.])
                y=np.array([-math.sin(yaw),math.cos(yaw),0.])
                c=np.array(base)
                R=220.*factor;d=1200.*factor
                a=make_leg(b,"first",c-x*d,x,80.*factor,d,pipe)
                z=make_leg(b,"second",c,y,80.*factor,d,pipe)
                g="tubing" if pipe else "carrier"
                mapping={a.is_a():g}
                original=b.model.to_string()
                m,report=add_tangent_elbow(b.model,a.GlobalId,z.GlobalId,R,mapping)
                self.assertEqual(b.model.to_string(),original)
                self.assertEqual(report["status"],"applied",report)
                self.assertAlmostEqual(report["arc_length_mm"],math.pi/2*R)
                product=m.by_guid(report["fitting_guid"])
                self.assertEqual(len(get_ports(product)),2)
                self.assertEqual({get_port_element(get_connected_port(p)).GlobalId for p in get_ports(product)},{a.GlobalId,z.GlobalId})
                native=audit_routes(m,{"service_classes":mapping,"check_connectivity":True,"overlap_tolerance_mm":2.,
                                       "entry_points_mm":{g:(c-x*d).tolist()},
                                       "targets":[{"service":g,"point_mm":(c+y*d).tolist(),"reach_mm":.1}]})
                self.assertEqual(native["status"],"passed",native)
                _,data,missing,_,_= _ga_collect(m,mapping,True)
                self.assertEqual(missing,0)
                fitted=data[product.id()]
                self.assertGreater(len(fitted[5]),3)
                length=sum(np.linalg.norm(t-s) for s,t in fitted[5])
                self.assertAlmostEqual(length,report["arc_length_mm"],delta=.02)

    def test_reject_a_tee_and_insufficient_radius(self):
        b=Building()
        first=make_leg(b,"a",(-1000,0,40),(1.,0.,0.),70.,1000.,True)
        second=make_leg(b,"b",(0,0,40),(0.,1.,0.),70.,1000.,True)
        _,r=add_tangent_elbow(b.model,first.GlobalId,second.GlobalId,20)
        self.assertEqual(r["status"],"unchanged")
        make_leg(b,"c",(0,0,40),(1.,0.,0.),70.,1000.,True)
        _,r=add_tangent_elbow(b.model,first.GlobalId,second.GlobalId,100)
        self.assertEqual(r["status"],"unchanged")
        self.assertIn("tee",r["reason"])
