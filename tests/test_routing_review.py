"""Checks on regenerated IFC deliverables across the evaluator's command boundary."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

import harness
from routing_review import attach_rules, routing_rules


GENERATOR = """\
import ifcopenshell, sys
f = ifcopenshell.file(schema='IFC4')
def ent(cls, **kw):
    return f.create_entity(cls, **kw)
def point(*args):
    return ent('IfcCartesianPoint', Coordinates=tuple(map(float,args)))
def axis(x, y, z):
    return ent('IfcAxis2Placement3D', Location=point(x,y,z))
def guid():
    return ifcopenshell.guid.new()
ctx = ent('IfcGeometricRepresentationContext', ContextType='Model', CoordinateSpaceDimension=3,
          Precision=1e-6, WorldCoordinateSystem=axis(0,0,0))
unit = ent('IfcSIUnit', UnitType='LENGTHUNIT', Prefix='MILLI', Name='METRE')
ent('IfcProject', GlobalId=guid(), Name='fixture', RepresentationContexts=[ctx],
    UnitsInContext=ent('IfcUnitAssignment', Units=[unit]))
def add(cls, name, y):
    profile=ent('IfcRectangleProfileDef',ProfileType='AREA',XDim=1000.,YDim=100.)
    solid=ent('IfcExtrudedAreaSolid',SweptArea=profile,Position=axis(0,0,0),
              ExtrudedDirection=ent('IfcDirection',DirectionRatios=(0.,0.,1.)),Depth=100.)
    rep=ent('IfcShapeRepresentation',ContextOfItems=ctx,RepresentationIdentifier='Body',
            RepresentationType='SweptSolid',Items=[solid])
    ent(cls,GlobalId=guid(),Name=name,ObjectPlacement=ent('IfcLocalPlacement',RelativePlacement=axis(0,y,0)),
        Representation=ent('IfcProductDefinitionShape',Representations=[rep]))
add('IfcPipeSegment','synthetic pipe',0.)
add('IfcColumn','synthetic obstacle',OFFSET)
f.write(sys.argv[1])
"""


class RoutingReviewTest(unittest.IsolatedAsyncioTestCase):
    def test_brief_constraints_override_optional_model_estimates(self):
        self.assertIsNone(routing_rules("Submit an electrical cost workbook."))
        self.assertIsNone(routing_rules("Return an IFC4 site design."))
        rules = routing_rules("Route the IFC4 services as one connected network. Any overlap greater than 3 mm fails.")
        self.assertEqual(rules, {"check_connectivity": True, "overlap_tolerance_mm": 3})
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d/"ifc-rules-one.json").write_text(json.dumps({"delivery": "/project/gen.py",
                "rules": {"overlap_tolerance_mm": 5000, "check_connectivity": False,
                          "row_reach_mm": 960}}))
            files = [{"path":"gen.py","generates":{"name":"building.ifc"}},{"path":"memo.md"}]
            merged = attach_rules(files, d, "/project", rules)
            self.assertEqual(merged[0]["generates"]["routing"], {**rules, "row_reach_mm":960})
            self.assertEqual(merged[1], files[1])
            self.assertNotIn("routing", files[0]["generates"])

    async def test_generated_clash_drives_repair_of_generator_and_fresh_recheck(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            entry = root/"make.py"
            entry.write_text(GENERATOR.replace("OFFSET", "30."))
            session = harness.taskbridge.Session(None, {"workdir": td, "instruction":
                "Route the IFC4 pipe without clashes. A solid overlap greater than 2 mm fails."})
            session.log = AsyncMock()
            async def execute(cmd, timeout):
                proc = await asyncio.create_subprocess_exec("bash","-c",cmd,stdout=asyncio.subprocess.PIPE)
                out, _ = await asyncio.wait_for(proc.communicate(),timeout)
                return {"exit_code":proc.returncode,"output":out.decode()}
            session.exec = execute
            files = [{"path":"make.py","generates":{"name":"fixture.ifc"}}]
            reports = []
            async def repair(prompt):
                reports.append(prompt)
                self.assertIn('"geometry"', prompt)
                entry.write_text(GENERATOR.replace("OFFSET","500."))
                return "stop"
            await harness.review_outputs(session, root/"no-declaration",files,{},"stop",repair)
            self.assertEqual(len(reports),1)
            self.assertNotIn("incomplete",session.final_message.lower())
            self.assertTrue(any("after one repair passed" in c.args[0] for c in session.log.await_args_list))
            self.assertFalse((root/"fixture.ifc").exists())
