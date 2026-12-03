import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

from cost_formulas import SAMPLE
from study_review import BLOCK_START, finalize_financials, materialize_request, sync_markdown
from test_cost_formulas import fixture


class FormulaReportIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_normal_task_exec_rewrites_and_rechecks_without_overwriting_siblings(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            wb=root/"estimate.xlsx"
            fixture(wb)
            (root/"work").mkdir()
            (root/"work/cost-rules.json").write_text(json.dumps(SAMPLE["rules"]))
            p=root/"package.zip"
            with zipfile.ZipFile(p,"w",zipfile.ZIP_DEFLATED) as arc:
                arc.write(wb,wb.name)
                arc.writestr("report.md","# Design report\n\nUse the measured alignment.\n\n"+BLOCK_START+"\n")
                arc.writestr("drawing.txt","extra file\n")
            session=SimpleNamespace(workdir=td,time_left=lambda:180)
            async def execute(command,timeout):
                proc=await asyncio.create_subprocess_exec("bash","-c",command,stdout=asyncio.subprocess.PIPE)
                out,_=await asyncio.wait_for(proc.communicate(),timeout)
                return {"output":out.decode(),"exit_code":proc.returncode}
            session.exec=execute
            registered=root/"record.json"
            registered.write_text(json.dumps({"path":"package.zip","rules_path":"work/cost-rules.json","report_member":"report.md"}))
            q={"path":"package.zip"}
            result=await finalize_financials(session,registered,q)
            self.assertEqual(result["before"]["cycle_count"],1)
            self.assertEqual(result["after"]["cycle_count"],0)
            self.assertEqual(result["after"]["whole_column_sumifs_cells"],0)
            self.assertEqual(result["report"]["status"],"synchronized")
            with zipfile.ZipFile(p) as out:
                self.assertEqual(out.read("drawing.txt"),b"extra file\n")
                report=out.read("report.md").decode()
                self.assertIn("Use the measured alignment.",report)
                self.assertIn(f'{result["financial_summary"]["total_project_cost_usd"]:,.2f}',report)
                self.assertIn("| F | A |",report)
            stable=p.read_bytes()
            again=await finalize_financials(session,registered,q)
            self.assertFalse(again["written"])
            self.assertEqual(stable,p.read_bytes())

    async def test_missing_evidence_does_not_modify_the_package(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"x.zip";p.write_bytes(b"original bytes")
            with self.assertRaises((ValueError,OSError)):
                materialize_request({"mode":"apply","path":"x.zip","rules_path":"absent.json"},Path(td))
            self.assertEqual(p.read_bytes(),b"original bytes")

    async def test_rewrites_keyed_values_flags_ambiguous_prose(self):
        row={"item_id":"X","type":"Y","recommended":"Y","admissible":"Y","length_ft":20.,
             "labor_mh":2.,"blended_usd_mh":50.,"labor_usd":100.,"equipment_usd":10.,"material_usd":30.,
             "subcontract_usd":0.,"direct_cost_usd":140.,"total_project_cost_usd":159.,"cost_per_lf_usd":7.95}
        inp=("## X\n\n| Type | Labor $ | Equipment $ | Material $ | Total $ | $/LF |\n"
             "|---|---|---|---|---|---|\n| Y | $0 | $0 | $0 | $0 | $0.00 |\n"
             "\nTPC $4,999; weighted average $4.50/LF. A prior quoted project total of $99,999 may be obsolete.\n")
        new,status=sync_markdown(inp,[row],row,{})
        self.assertIn("$159 | $7.95 |",new)
        self.assertIn("TPC $159.00",new)
        self.assertEqual(status["status"],"needs_narrative_update")
