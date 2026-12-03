"""Model-free traceability tests with synthetic source documents and a styled ZIP template."""
import hashlib
import io
import json
import tempfile
from pathlib import Path
import unittest
import zipfile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from evidence_register import dispatch


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        inp=self.root/"input";inp.mkdir()
        (inp/"Basis Rev B.txt").write_text("Basis Rev B\nClause 4.2: P01 through P03 require a minimum cover of 450 mm.\nClause 4.3: East feeder requires 12 kV.\n")
        (inp/"Sketch Rev A.txt").write_text("Sketch Rev A\nNote 2: P02 cover measured 300 mm.\n")
        (inp/"Index.csv").write_text("item,alias\nP02,East feeder\n")
        wb=Workbook();ws=wb.active;ws.title="Register";ws.append(["req_id","document","clause","requirement","value","applies_to"])
        ws.append(["L4","draft","see spec","Cover","Applied","P01-P03"]);ws["E2"].font=Font(bold=True)
        f=wb.create_sheet("Findings");f.append(["finding_id","document","location","defect","correction"])
        roster=wb.create_sheet("Items");roster.append(["item_id"]);[roster.append([x]) for x in ["P01","P02","P03"]]
        costs=wb.create_sheet("Unrelated");costs.append(["=1+2"])
        out=io.BytesIO();wb.save(out);wb.close()
        with zipfile.ZipFile(self.root/"original.zip","w") as z:z.writestr("result.xlsx",out.getvalue());z.writestr("report.md",b"unaltered bytes\r\n")
        self.refs={
            "b":{"file":"Basis Rev B.txt","location":"line 2","clause":"4.2","revision":"Rev B","quote":"P01 through P03 require a minimum cover of 450 mm."},
            "a":{"file":"Sketch Rev A.txt","location":"line 2","clause":"Note 2","revision":"Rev A","quote":"P02 cover measured 300 mm."},
            "east":{"file":"Basis Rev B.txt","location":"line 3","clause":"4.3","revision":"Rev B","quote":"East feeder requires 12 kV."},
            "items":{"file":"Index.csv","location":"row 2","clause":"row 2","quote":"P02 | East feeder"},
        }
        self.spec={"citations":self.refs,
                   "register":[{"id":"L4","source":"b","value":450,"unit":"mm","applies_to":["P01","P02","P03"]},
                               {"id":"L5","source":"east","value":12,"unit":"kV","applies_to":["P02"],
                                "scope_links":{"P02":{"source":"items","alias":"East feeder"}}}],
                   "findings":[{"id":"D2","field":"cover","observed":"a","raw_value":300,"raw_unit":"mm","controlling":"b","correct_value":450,"unit":"mm","applies_to":["P02"]}]}
    def verify(self,mode="apply",**options):
        (self.root/"records.json").write_text(json.dumps(self.spec))
        return dispatch(self.root,dict(package="original.zip",output="verified.zip",evidence_file="records.json",action=mode,**options))

    def test_supported_revision_value_and_each_scope_preserve_untouched_parts_and_style(self):
        raw=(self.root/"original.zip").read_bytes();r=self.verify()
        self.assertEqual(r["status"],"written",r);self.assertEqual(r["verified_proposals"],3)
        self.assertEqual(self.verify()["sha256"],r["sha256"])
        self.assertEqual((self.root/"original.zip").read_bytes(),raw)
        with zipfile.ZipFile(io.BytesIO(raw)) as old,zipfile.ZipFile(self.root/"verified.zip") as new:
            self.assertEqual(old.read("report.md"),new.read("report.md"))
            with zipfile.ZipFile(io.BytesIO(old.read("result.xlsx"))) as f, zipfile.ZipFile(io.BytesIO(new.read("result.xlsx"))) as g:
                self.assertEqual({k for k in f.namelist() if f.read(k)!=g.read(k)},{"xl/worksheets/sheet1.xml","xl/worksheets/sheet2.xml"})
            book=load_workbook(io.BytesIO(new.read("result.xlsx")))
            self.assertEqual(book["Register"]["E2"].value,"450 mm")
            self.assertTrue(book["Register"]["E2"].font.bold)
            self.assertEqual(book["Register"]["F2"].value,"P01, P02, P03")
            self.assertEqual(book["Register"]["E3"].value,"12 kV")
            self.assertIn("300 mm",book["Findings"]["D2"].value);self.assertIn("450 mm",book["Findings"]["D2"].value)
            self.assertIn("Rev A",book["Findings"]["C2"].value);self.assertIn("Rev B",book["Findings"]["C2"].value)
            book.close()
    def test_vague_unsupported_and_unknown_scope_fail_atomically(self):
        for key,value in [("value","Applied"),("value",460),("unit","m"),("applies_to",["P99"])]:
            with self.subTest(key=key,value=value):
                row=self.spec["register"][0];old=row[key];row[key]=value
                self.assertEqual(self.verify()["status"],"unverified");self.assertFalse((self.root/"verified.zip").exists());row[key]=old
        self.refs["b"]["revision"]="Rev D";self.assertEqual(self.verify()["status"],"unverified")
        self.refs["b"]["revision"]="Rev B";self.refs["b"]["location"]="line 1";self.assertEqual(self.verify()["status"],"unverified")
    def test_apply_forbids_evidence_from_output_or_snapshot_mismatch(self):
        h=self.root/"input/Basis Rev B.txt"
        self.verify("audit")
        got=dispatch(self.root,{"action":"audit","package":"original.zip","evidence_file":"records.json"},trusted_hashes={f"input/{h.name}":"bad"})
        self.assertEqual(got["status"],"unverified")
        self.refs["b"]["file"]="original.zip";self.assertEqual(self.verify()["status"],"unverified")
    def test_audit_without_source_records_is_honest(self):
        r=dispatch(self.root,{"action":"audit","package":"original.zip"})
        self.assertEqual(r["tables"]["register"]["issue_counts"]["generic or missing value"],1)
        self.assertEqual(r["tables"]["register"]["issue_counts"]["scope needs explicit individual item IDs and source verification"],1)
        self.assertEqual(r["verified_proposals"],0);self.assertFalse((self.root/"verified.zip").exists())

    def test_independent_project_folders_accept_only_fingerprinted_originals(self):
        original=self.root/"input"
        folder=self.root/"original documents"
        original.rename(folder)
        for ref in self.refs.values():
            ref["file"]="original documents/"+Path(ref["file"]).name
        evidence=self.root/"records.json"
        evidence.write_text(json.dumps(self.spec))
        hashes={p.relative_to(self.root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
                for p in folder.iterdir()}
        req={"action":"audit","package":"original.zip","evidence_file":"records.json"}
        report=dispatch(self.root,req,trusted_hashes=hashes)
        self.assertEqual(report["verified_proposals"],len(self.spec["register"])+len(self.spec["findings"]))
        (folder/"Basis Rev B.txt").write_text("changed after opening the task")
        self.assertEqual(dispatch(self.root,req,trusted_hashes=hashes)["status"],"unverified")
