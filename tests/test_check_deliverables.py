import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

from check_deliverables import check_contract


def write_workbook(path, name="Estimate", target="/xl/worksheets/sheet1.xml",
                   sheet_xml="<worksheet><sheetData/></worksheet>"):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml", (
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets><sheet name="{name}" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ))
        archive.writestr("xl/_rels/workbook.xml.rels", (
            f'<Relationships><Relationship Id="rId1" Target="{target}"/></Relationships>'
        ))
        archive.writestr("xl/worksheets/sheet1.xml", sheet_xml)


class DeliverablesTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)

    def check(self, path, **spec):
        return check_contract({"files": [{"path": path, **spec}]}, self.folder)

    def test_missing_then_corrupt_then_repaired_zip(self):
        path = self.folder / "deliver.zip"
        self.assertEqual(self.check(path.name)["status"], "failed")
        path.write_bytes(b"invalid zip")
        self.assertEqual(self.check(path.name)["status"], "failed")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("report.txt", "hello")
        self.assertEqual(self.check(path.name, members=["report.txt"])["status"], "passed")
        result = self.check(path.name, members=["missing.txt"])
        self.assertIn("missing.txt", result["checks"][0]["detail"])
        self.assertIn("report.txt", result["checks"][0]["detail"])
        self.assertEqual(result["status"], "failed")

    def test_workbook_reopens_sheets_and_reports_names(self):
        path = self.folder / "estimate.xlsx"
        for target in ["/xl/worksheets/sheet1.xml", "worksheets/sheet1.xml"]:
            with self.subTest(target=target):
                write_workbook(path, target=target)
                self.assertEqual(self.check(path.name, sheets=["Estimate"])["status"], "passed")
                issue = self.check(path.name, sheets=["Summary"])
                self.assertEqual(issue["status"], "failed")
                self.assertIn("Estimate", issue["checks"][0]["detail"])
                self.assertIn("Summary", issue["checks"][0]["detail"])
        write_workbook(path, target="worksheets/absent.xml")
        self.assertEqual(self.check(path.name)["status"], "failed")
        write_workbook(path, sheet_xml="<random/>")
        self.assertEqual(self.check(path.name)["status"], "failed")

    def test_embedded_workbook_corruption_required_sheets_and_repair(self):
        book = self.folder / "source.xlsx"
        bundle = self.folder / "result.zip"
        member = "calculations/cost.xlsx"
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr(member, b"corrupt workbook")
        result = self.check(bundle.name)
        self.assertEqual(result["status"], "failed")
        self.assertIn(member, result["checks"][0]["detail"])
        write_workbook(book, name="Estimate")
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.write(book, member)
        self.assertEqual(self.check(bundle.name)["status"], "passed")
        result = self.check(bundle.name, workbooks={member: ["Missing"]})
        self.assertEqual(result["status"], "failed")
        self.assertIn("Missing", result["checks"][0]["detail"])
        self.assertIn("Estimate", result["checks"][0]["detail"])
        self.assertIn(member, result["checks"][0]["detail"])
        self.assertEqual(self.check(bundle.name, workbooks={member: ["Estimate"]})["status"], "passed")
        self.assertEqual(self.check(bundle.name, workbooks={"other.xlsx": []})["status"], "failed")

    def test_generator_runs_in_task_cwd_writes_only_scratch_output(self):
        script = self.folder / "build.py"
        (self.folder / "source.txt").write_text("example")
        script.write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "Path(sys.argv[1]).write_text(json.dumps(Path('source.txt').read_text()))\n"
        )
        result = self.check(script.name, generates={"name": "delivery.json"})
        self.assertEqual(result["status"], "passed")
        self.assertIn("regenerated", result["checks"][0]["detail"])
        self.assertFalse((self.folder / "delivery.json").exists())
        script.write_text("import sys\nsys.exit(7)\n")
        failure = self.check(script.name, generates={"name": "delivery.json"})
        self.assertEqual(failure["status"], "failed")
        self.assertIn("code 7", failure["checks"][0]["detail"])
        script.write_text("pass\n")
        self.assertEqual(self.check(script.name, generates={"name": "delivery.json"})["status"], "failed")

    def test_generator_rejects_outside_output_and_has_deadline(self):
        script = self.folder / "build.py"
        script.write_text("import time\ntime.sleep(10)")
        self.assertEqual(self.check(script.name, generates={"name": "../output.json"})["status"],
                         "unverified")
        result = check_contract({"timeout_seconds": 1, "files": [
            {"path": script.name, "generates": {"name": "output.json"}}]}, self.folder)
        self.assertEqual(result["status"], "unverified")
        self.assertIn("time", result["checks"][0]["detail"])

    def test_missing_dependency_and_unsupported_formats_are_unverified(self):
        (self.folder / "model.ifc").write_text("ISO-10303-21;")
        with mock.patch.dict("sys.modules", {"ifcopenshell": None}):
            result = self.check("model.ifc", ifc_counts={"IfcWall": 2})
        self.assertEqual(result["status"], "unverified")
        self.assertIn("ifcopenshell", result["checks"][0]["detail"])
        (self.folder / "sheet.dxf").write_text("DXF")
        self.assertEqual(self.check("sheet.dxf")["status"], "unverified")

    def test_ifc_reopens_model_and_checks_actual_counts(self):
        try:
            import ifcopenshell
        except ImportError:
            self.skipTest("optional ifcopenshell")
        model = ifcopenshell.file(schema="IFC4")
        model.create_entity("IfcWall", Name="sample")
        path = self.folder / "structure.ifc"
        model.write(str(path))
        self.assertEqual(self.check(path.name, ifc_counts={"IfcWall": 1})["status"], "passed")
        result = self.check(path.name, ifc_counts={"IfcWall": 2})
        self.assertEqual(result["status"], "failed")
        self.assertIn("expected 2, observed 1", result["checks"][0]["detail"])

    def test_contract_limits_and_partial_coverage(self):
        self.assertEqual(check_contract({"files": []}, self.folder)["status"], "unverified")
        self.assertEqual(self.check("../outside")["status"], "unverified")
        (self.folder / "data.json").write_text(json.dumps({"data": 42}))
        self.assertEqual(self.check("data.json", sheets=["unrelated"])["status"], "unverified")
        result = check_contract({"files": [{"path": "data.json"}, {"path": "../outside"},
                                           {"path": "missing.txt"}]}, self.folder)
        self.assertEqual(result["status"], "failed")
        self.assertEqual([c["status"] for c in result["checks"]], ["passed", "unverified", "failed"])


if __name__ == "__main__":
    unittest.main()
