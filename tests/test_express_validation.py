"""Offline validation cases for IFC representation ownership and fail-closed publication."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

try:
    import ifcopenshell
except ImportError:
    ifcopenshell=None

from ifc_schema_validation import validate_ifc_schema, schema_explanation
from generate_from_scenes import generate_from_scenes,library_source,safe_path,scene_value
from route_repair import _r_replace_axis
from scene_action import transaction


@unittest.skipUnless(ifcopenshell,"requires native IFC task dependencies")
class ExpressValidationTests(unittest.TestCase):
    def setUp(self):
        from test_generate_from_scenes import schedules
        from scene_background import build_background
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.room,self.routes=schedules();self.model,_,_,self.products=build_background(self.room)
        self.body=next(iter(self.products.values()))
        self.rep=self.body.Representation.Representations[0];self.ctx=self.rep.ContextOfItems

    def axis(self):
        f=self.model.create_entity
        one=f("IfcCartesianPoint",Coordinates=(0.,0.,0.));two=f("IfcCartesianPoint",Coordinates=(0.,0.,1.))
        line=f("IfcPolyline",Points=[one,two])
        return f("IfcShapeRepresentation",ContextOfItems=self.ctx,RepresentationIdentifier="Axis",
                 RepresentationType="Curve3D",Items=[line])

    def validate(self):
        f=self.root/"check.ifc";self.model.write(str(f));return validate_ifc_schema(f)

    def test_real_orphan_and_only_unused_replaced_axis_removed(self):
        old=self.axis()
        v=self.validate()
        self.assertEqual(v["status"],"failed",v)
        self.assertEqual(v["rules"],{"IfcShapeModel.WR11":1},v)
        self.assertEqual(v["examples"][0]["id"],old.id())
        self.assertIn("no owning",schema_explanation(v))
        body_id=self.rep.id();product_guid=self.body.GlobalId
        self.body.Representation.Representations=[self.rep,old]
        self.assertEqual(self.validate()["status"],"passed")
        replace=self.axis();old_id=old.id()
        _r_replace_axis(self.model,self.body.Representation,replace)
        self.assertEqual(self.validate()["status"],"passed")
        self.assertEqual(self.model.by_guid(product_guid).Representation.Representations[0].id(),body_id)
        with self.assertRaises(RuntimeError):self.model.by_id(old_id)

    def test_replacing_product_axis_retains_representation_used_by_map(self):
        old=self.axis();self.body.Representation.Representations=[self.rep,old]
        map_=self.model.create_entity("IfcRepresentationMap",MappingOrigin=self.ctx.WorldCoordinateSystem,
                                      MappedRepresentation=old)
        ident=old.id()
        _r_replace_axis(self.model,self.body.Representation,self.axis())
        self.assertEqual(map_.MappedRepresentation.id(),ident)
        self.assertEqual(self.model.by_id(ident).RepresentationIdentifier,"Axis")
        self.assertEqual(self.validate()["status"],"passed")

    def test_missing_native_dependency_is_inconclusive_and_cannot_replace_prior(self):
        f=self.root/"check.ifc"; self.model.write(str(f))
        with patch("ifc_schema_validation.find_spec",return_value=None):
            report=validate_ifc_schema(f)
        self.assertEqual(report["status"],"unverified")
        gen=self.root/"generator.py";gen.write_text("prior bytes")
        (self.root/"background.json").write_text(json.dumps(self.room))
        (self.root/"routing.json").write_text(json.dumps(self.routes))
        pair={"background":"background.json","routing":"routing.json"}
        req={"pair":pair,"generation":{**pair,"generator":gen.name},
             "spec":{"path":gen.name,"generates":{"name":"model.ifc"}}}
        def inconclusive(spec,root):
            self.assertEqual(spec["files"][0]["generates"]["ifc_schema"],"IFC4")
            return {"status":"unverified","detail":schema_explanation(report)}
        result=transaction(req,"unused",{"safe_path":safe_path,"scene_value":scene_value},
                           {"check_contract":inconclusive},self.root,20)
        self.assertEqual(result["status"],"preserved")
        self.assertEqual(gen.read_text(),"prior bytes")

    def test_generator_rejects_unowned_shape_introduced_at_last_write(self):
        # Inject a real bad representation *after* the solve, to exercise the
        # serialized-file gate rather than the planner's intermediate checks.
        lib=library_source(Path(__file__).resolve().parents[1])
        lib+="""
_original_write = write_model
def write_model(model, path):
    src=model.by_type('IfcShapeRepresentation')[0]
    model.create_entity('IfcShapeRepresentation', ContextOfItems=src.ContextOfItems,
                        RepresentationIdentifier=src.RepresentationIdentifier,
                        RepresentationType=src.RepresentationType, Items=src.Items)
    _original_write(model,path)
"""
        dest=self.root/"solution.py";dest.write_text("previous")
        out=generate_from_scenes({"background":self.room,"routing":self.routes,"generator":dest.name},
                                 lib,self.root,60)
        self.assertEqual(out["status"],"no_verified_generator",out)
        row=out["candidates"][0]
        self.assertEqual(row["status"],"failed_schema",row)
        self.assertGreaterEqual(row["schema_validation"]["rules"]["IfcShapeModel.WR11"],1)
        self.assertEqual(dest.read_text(),"previous")


if __name__=="__main__":unittest.main()

