"""Independent numeric schedule, crosswalk and actual signed-off consumers."""
import copy
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

import pymupdf
from openpyxl import Workbook,load_workbook
from schedule_inputs import schedule_dispatch


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        (self.root/"inputs").mkdir()
        def pdf(name,lines):
            d=pymupdf.open();pg=d.new_page()
            for i,line in enumerate(lines):pg.insert_text((35,45+i*17),line,fontsize=9,fontname="cour")
            d.save(self.root/"inputs"/name);d.close()
        pdf("issue.pdf",["Motor Schedule    Rev B    Current","Scope Bulletin    Amendment 3    Current","Motor Schedule    Rev A    Superseded"])
        pdf("brief.pdf",["Scope Bulletin - Amendment 3","Asset    From    Device    Purpose",
                         "D0       M-10    M-1       Local panel","D1       M-1     M-10      Remote panel"])
        w=Workbook();s=w.active;s.title="Sheet";s.append(["Motor Schedule Revision B"]);s.append(["Device","Trip level (kA)","Delay (ms)"])
        s.append(["M-1",2.4,20.]);s.append(["M-10",1.1,50.]);w.save(self.root/"inputs/schedule.xlsx");w.close()
        w=Workbook();s=w.active;s.title="Delivered";s.append(["asset","trip_A"]);s.append(["D0",2400]);s.append(["D1",1100])
        s=w.create_sheet("Inputs");s.append(["asset","time_s"]);s.append(["D0",.020]);s.append(["D1",.050])
        s=w.create_sheet("OutputCalc");s.append(["asset","double_time_s"]);s.append(["D0","=Inputs!B2*2"]);s.append(["D1","=Inputs!B3*0"])
        s=w.create_sheet("Register");s.append(["req_id","document","clause","requirement","value","applies_to"])
        s.append(["EXISTING","Motor Schedule Rev B","table","trip","applied","global"])
        buf=io.BytesIO();w.save(buf);w.close()
        with zipfile.ZipFile(self.root/"before.zip","w") as z:
            z.writestr("calc.xlsx",buf.getvalue());z.writestr("report.md",b"D0 passes the 20-ms delay test at 2.4-kA demand against 3.1 kA capacity.\n")
        self.spec={"schedule":{"file":"inputs/schedule.xlsx","sheet":"Sheet","header_row":2,"key_header":"Device","data_rows":[3,4],
                      "revision":{"cells":["A1"],"label":"Revision B"},"authority":{"file":"inputs/issue.pdf","page":1,"document":"Motor Schedule"}},
                   "crosswalk":{"file":"inputs/brief.pdf","page":1,"headers":["Asset","From","Device","Purpose"],"item_header":"Asset","source_key_header":"Device",
                                "items":["D0","D1"],"revision":{"page":1,"label":"Amendment 3"},"authority":{"file":"inputs/issue.pdf","page":1,"document":"Scope Bulletin"}},
                   "fields":[{"id":"trip","source_header":"Trip level (kA)","unit":"kA","target":{"role":"delivered","sheet":"Delivered","header_row":1,"item_column":"asset","value_column":"trip_A","unit":"A"}},
                             {"id":"delay","source_header":"Delay (ms)","unit":"ms","target":{"role":"calculation_input","sheet":"Inputs","header_row":1,"item_column":"asset","value_column":"time_s","unit":"s",
                              "consumed_by":{"sheet":"OutputCalc","header_row":1,"item_column":"asset","value_column":"double_time_s"}}}],
                   "register":{"sheet":"Register","header_row":1,"replace_first":{"trip":"EXISTING"}}}

    def run_tool(self,mode="audit",out=None,snapshot=None):
        (self.root/"spec.json").write_text(json.dumps(self.spec))
        req={"action":mode,"spec_file":"spec.json","package":"before.zip"}
        if out:req["output"]=out
        return schedule_dispatch(self.root,req,snapshot)

    def test_exact_crosswalk_units_and_effective_use(self):
        r=self.run_tool()
        self.assertEqual(r["observations"]["D0"]["trip"]["source_key"],"M-1")
        self.assertEqual(r["adoption"]["D0"]["trip"]["status"],"verified_delivered_value")
        self.assertEqual(r["adoption"]["D0"]["delay"]["status"],"verified_calculation_use")
        self.assertEqual(r["adoption"]["D1"]["delay"]["status"],"unverified_use")
        self.assertEqual(len(r["register_candidates"]),3)

    def test_edit_only_register_and_emit_typed_inputs(self):
        before=(self.root/"before.zip").read_bytes();a=self.run_tool("apply_register","after.zip")
        self.assertEqual(self.run_tool("apply_register","after.zip")["sha256"],a["sha256"])
        self.assertEqual((self.root/"before.zip").read_bytes(),before)
        with zipfile.ZipFile(io.BytesIO(before)) as z,zipfile.ZipFile(self.root/"after.zip") as k:
            self.assertEqual(z.read("report.md"),k.read("report.md"))
            with zipfile.ZipFile(io.BytesIO(z.read("calc.xlsx"))) as old,zipfile.ZipFile(io.BytesIO(k.read("calc.xlsx"))) as new:
                self.assertEqual([name for name in old.namelist() if old.read(name)!=new.read(name)],["xl/worksheets/sheet4.xml"])
        self.run_tool("export_inputs","typed.json");v=json.loads((self.root/"typed.json").read_text())["items"]["D0"]["trip"]
        self.assertEqual(v["value"],2.4);self.assertEqual(v["unit"],"kA")

    def test_changed_revision_unit_or_generated_source_never_accepted(self):
        with self.assertRaisesRegex(ValueError,"fingerprint"):self.run_tool(snapshot={})
        old=copy.deepcopy(self.spec);self.spec["schedule"]["revision"]["label"]="Rev A"
        with self.assertRaisesRegex(ValueError,"revision absent"):self.run_tool()
        self.spec=copy.deepcopy(old);self.spec["fields"][0]["unit"]="A"
        with self.assertRaisesRegex(ValueError,"unit does not appear"):self.run_tool()
        self.spec=copy.deepcopy(old);self.spec["crosswalk"]["source_key_header"]="From"
        with self.assertRaisesRegex(ValueError,"key headings"):self.run_tool()
        self.spec=copy.deepcopy(old);self.spec["fields"][0].pop("target");r=self.run_tool()
        self.assertEqual(r["adoption"]["D0"]["trip"]["status"],"extracted_only")

    def test_report_requires_numeric_comparison(self):
        report={"role":"documented_calculation","member":"report.md","unit":"ms","cases":{"D0":{"lines":[1,1],"input_quote":"20-ms delay",
          "decision_phrase":"passes the 20-ms delay test","compare_unit":"kA","lhs_quote":"2.4-kA demand","rhs_quote":"3.1 kA capacity","comparison":"<="}}}
        self.spec["fields"][1]["target"]=report;r=self.run_tool()
        self.assertEqual(r["adoption"]["D0"]["delay"]["status"],"verified_reported_calculation")
        self.assertEqual(r["adoption"]["D1"]["delay"]["status"],"extracted_only")
        report["cases"]["D0"]["comparison"]=">";r=self.run_tool()
        self.assertEqual(r["adoption"]["D0"]["delay"]["status"],"unverified_use")


if __name__=="__main__":unittest.main()
