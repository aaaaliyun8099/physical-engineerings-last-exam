import copy
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile

from openpyxl import Workbook, load_workbook

from cost_formulas import BASIS, COSTS, INPUT_RATES, POOL, SAMPLE, EstimateError, business_dsl, process


def fixture(path):
    b=Workbook(); b.remove(b.active)
    def sheet(name,head,data):
        w=b.create_sheet(name);w.append(head)
        for row in data:w.append(row)
        return w
    sheet("Items",["item_id","total_project_cost_usd","cost_per_lf_usd"],[["F",0,0],["G",0,0]])
    calc=[k for k in business_dsl("contract") if k!=BASIS]
    alts=sheet("Alternatives",["item_id","type","length_ft","recommended","labor_mh",*COSTS,*calc],[])
    for item,typ,flag in [("F","A","Y"),("F","B","N"),("G","A","Y")]:
        alts.append([item,typ,10,flag,0,*([0]*4),*([0]*len(calc))])
    alts["O2"]='=O2+SUM(G2:H2)'
    alts["F2"]='=SUMIFS(Takeoff!$D:$D,Takeoff!$A:$A,A2)'
    sheet("Takeoff",["item_id","type","labor_mh",*COSTS],
          [["F","A",1,120,0,0,0],["F","B",2,900,0,0,0],["G","A",1,80,0,0,0]])
    sheet("LaborRates",["class","base_usd","fringe_usd","burden_pct","loaded_rate_usd"],
          [["installer",50,12,20,0]])
    marks=sheet("Markups",["parameter","value","original_source"],
          [[k,1 if k=="escalation_factor" else 0,"untouched source"] for k in INPUT_RATES])
    marks.append(["bond_rate_pct",0,"untouched source"]);marks.append(["area_cost_factor_applied",1.23,"original basis"])
    sheet("Evidence",["description","text"],[["occupant","fixture record"]])
    b.save(path);b.close()


def rules():
    v=copy.deepcopy(SAMPLE["rules"])
    v["markups"]={"jooh_pct":{"value":0,"source":"fixture A2"}}
    v["bond"]={"source":"fixture tier quote","surcharge_pct":10,
               "tiers":[{"up_to_usd":100,"rate_per_1000":10},{"up_to_usd":None,"rate_per_1000":5}]}
    return v


class CompilerTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name);self.path=self.root/"study.xlsx";fixture(self.path)

    def request(self,**extra):
        return process({"path":self.path.name,"mode":"apply","rules":rules(),**extra},self.root)

    def test_inspect_and_dry_run_preserve_input_then_idempotent_apply(self):
        raw=self.path.read_bytes()
        first=process({"path":self.path.name},self.root)
        self.assertEqual(first["before"]["whole_column_sumifs_cells"],1)
        self.assertTrue(first["before"]["cycle_count"])
        preview=self.request(mode="inspect");self.assertFalse(preview["written"])
        self.assertEqual(self.path.read_bytes(),raw)
        applied=self.request()
        self.assertTrue(applied["written"])
        self.assertEqual(applied["after"]["cycle_count"],0)
        self.assertEqual(applied["after"]["whole_column_sumifs_cells"],0)
        after=self.path.read_bytes();self.assertFalse(self.request()["written"])
        self.assertEqual(after,self.path.read_bytes())
        with zipfile.ZipFile(io.BytesIO(raw)) as old,zipfile.ZipFile(io.BytesIO(after)) as new:
            for key in ("xl/worksheets/sheet6.xml","xl/styles.xml","docProps/core.xml","[Content_Types].xml"):
                self.assertEqual(old.read(key),new.read(key),key)
        b=load_workbook(self.path);self.addCleanup(b.close)
        self.assertIn("$D$2:$D$4",b["Alternatives"]["F2"].value)
        self.assertEqual(b["Markups"]["C9"].value,"original basis")
        self.assertEqual(b["Markups"]["B9"].value,1)
        self.assertIn("Synthetic material",b["Markups"]["D9"].value)
        self.assertIn("SUMIFS",b["Items"]["B2"].value)

    def test_zip_repair_preserves_siblings_and_previews_compilation(self):
        outer=self.root/"submit.zip"
        with zipfile.ZipFile(outer,"w",compression=zipfile.ZIP_DEFLATED) as z:
            z.comment=b"preserve";z.writestr("docs/report.md",b"independent report");z.write(self.path,"study.xlsx")
        r=self.request(path=outer.name)
        self.assertEqual(r["member"],"study.xlsx")
        with zipfile.ZipFile(outer) as z:
            self.assertEqual(z.comment,b"preserve")
            self.assertEqual(z.read("docs/report.md"),b"independent report")
            b=load_workbook(io.BytesIO(z.read("study.xlsx")));self.addCleanup(b.close)
            self.assertEqual(b["Evidence"]["B2"].value,"fixture record")

    def test_custom_formula_can_reorder_but_cannot_create_bond_feedback(self):
        rule=rules();rule["formulas"]={"hooh_usd":"jooh_usd+pct('hooh_pct')*direct_cost_usd"}
        self.assertTrue(self.request(rules=rule)["written"])
        original=self.path.read_bytes()
        for f in ["profit_usd+1","bond_usd+direct_cost_usd","__import__('os')","missing_heading * 2"]:
            rule["formulas"]={"profit_usd":f}
            with self.subTest(f=f),self.assertRaises(EstimateError):self.request(rules=rule)
            self.assertEqual(original,self.path.read_bytes())

    def test_missing_recommendation_invalid_tier_provenance_and_escape(self):
        rule=rules()
        rule["bond"]["tiers"].reverse()
        original=self.path.read_bytes()
        with self.assertRaises(EstimateError):self.request(rules=rule)
        rule=rules();rule["pricing_basis"]={"kind":"index_adjusted","factor":1.06,"source":""}
        with self.assertRaises(EstimateError):self.request(rules=rule)
        self.assertEqual(original,self.path.read_bytes())
        with self.assertRaises(EstimateError):process({"path":"../study.xlsx"},self.root)
        b=load_workbook(self.path);b["Alternatives"]["D4"]="N";b.save(self.path);b.close()
        original=self.path.read_bytes()
        with self.assertRaises(EstimateError):self.request()
        self.assertEqual(original,self.path.read_bytes())

    def test_cross_sheet_cycle_in_line_data_rejected_without_writing(self):
        b=load_workbook(self.path);b["Takeoff"]["D2"]="=Alternatives!F2";b.save(self.path);b.close()
        original=self.path.read_bytes()
        with self.assertRaises(EstimateError):self.request()
        self.assertEqual(original,self.path.read_bytes())

    @unittest.skipUnless(os.name=="nt" and os.environ.get("PLE_TEST_EXCEL")=="1",
                         "requires opt-in local Excel for a synthetic workbook")
    def test_actual_excel_recalculates_tiers_pool_selected_totals_and_burden(self):
        self.request()
        b=load_workbook(self.path,read_only=True)
        rows={r[0]:i for i,r in enumerate(b["Markups"].values,1)}
        alts={v:i for i,v in enumerate(next(b["Alternatives"].values),1)}
        b.close()
        script="""
$ErrorActionPreference='Stop'
$excel=New-Object -ComObject Excel.Application
$book=$null
try {
  if ($excel.Workbooks.Count -ne 0) {throw 'expected an isolated Excel instance'}
  $excel.Visible=$false
  $excel.DisplayAlerts=$false
  $excel.AutomationSecurity=3
  $book=$excel.Workbooks.Open($env:PLE_TEST_XLS,0,$true)
  $marks=$book.Worksheets.Item('Markups')
  $alts=$book.Worksheets.Item('Alternatives')
  $items=$book.Worksheets.Item('Items')
  $labor=$book.Worksheets.Item('LaborRates')
  $inputSheet=$book.Worksheets.Item('Takeoff')
  $excel.CalculateFullRebuild()
  $base=$marks.Range($env:PLE_POOL).Value2
  $initial=$marks.Range($env:PLE_RATE).Value2
  $part=$alts.Cells.Item(2,[int]$env:PLE_BOND_COL).Value2
  $loaded=$labor.Range('E2').Value2
  $oldItem=$items.Range('B2').Value2
  $inputSheet.Range('D2').Formula='=140'
  $excel.CalculateFullRebuild()
  $nextPool=$marks.Range($env:PLE_POOL).Value2
  $nextRate=$marks.Range($env:PLE_RATE).Value2
  $alts.Range('D2').Formula='N'
  $alts.Range('D3').Formula='Y'
  $labor.Range('D2').Formula='=40'
  $excel.CalculateFullRebuild()
  [pscustomobject]@{base=$base; rate=$initial; bond=$part; labor=$loaded; oldItem=$oldItem;
    changedPool=$nextPool;changedRate=$nextRate; selectedPool=$marks.Range($env:PLE_POOL).Value2;
    selectedRate=$marks.Range($env:PLE_RATE).Value2;updatedLabor=$labor.Range('E2').Value2;
    selectedItem=$items.Range('B2').Value2} | ConvertTo-Json -Compress
} finally {
  if ($book) { $book.Close($false) }
  if ($excel.Workbooks.Count -eq 0) {$excel.Quit()}
}
"""
        env={**os.environ,"PLE_TEST_XLS":str(self.path),"PLE_POOL":"B"+str(rows[POOL]),
             "PLE_RATE":"B"+str(rows["bond_rate_pct"]),"PLE_BOND_COL":str(alts["bond_usd"])}
        run=subprocess.run(["powershell","-NoProfile","-NonInteractive","-Command",script],
                           env=env,capture_output=True,text=True,timeout=90,check=True)
        v=json.loads(run.stdout)
        self.assertAlmostEqual(v["base"],200);self.assertAlmostEqual(v["rate"],.825)
        self.assertAlmostEqual(v["bond"],.99);self.assertAlmostEqual(v["labor"],72)
        self.assertAlmostEqual(v["oldItem"],120.99)
        self.assertAlmostEqual(v["changedPool"],220)
        self.assertAlmostEqual(v["changedRate"],(1+.6)*1.1/220*100)
        self.assertAlmostEqual(v["selectedPool"],980)
        self.assertAlmostEqual(v["selectedRate"],(1+4.4)*1.1/980*100)
        self.assertAlmostEqual(v["updatedLabor"],82)
        self.assertAlmostEqual(v["selectedItem"],900*(1+(1+4.4)*1.1/980))


if __name__=="__main__":unittest.main()
