from datetime import date
from fractions import Fraction
from io import BytesIO
from pathlib import Path
import hashlib
import tempfile
import unittest
import zipfile
from unittest.mock import AsyncMock,MagicMock,patch

from openpyxl import Workbook,load_workbook
from segment_contract import run,equivalent_codes
from index_escalation import interpolate


class SourceContractTests(unittest.TestCase):
    def test_normalizes_only_proven_equivalents_and_preserves_unknown_codes(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); note=root/'issued-RFP.txt'
            note.write_text("LONG (closed metal conduit).")
            archive=root/'study.zip'; out=BytesIO()
            wb=Workbook(); ws=wb.active;ws.title="Segments";ws.append(["item_id","route","method"])
            for code in ("LONG","CM","UNSPECIFIED"):ws.append(["A10","0,0;12,0",code])
            wb.save(out);wb.close()
            with zipfile.ZipFile(archive,"w") as z:z.writestr("study.xlsx",out.getvalue());z.writestr("notes.md","preserve")
            args={"instruction":"Use segment methods `CM` (closed metal conduit), `OT` (open trench); proceed.",
                  "path":"study.zip","action":"apply","initial_hashes":{note.name:hashlib.sha256(note.read_bytes()).hexdigest()}}
            res=run(root,args)
            self.assertEqual(res["unresolved_codes"],["UNSPECIFIED"])
            self.assertEqual(res["equivalent_cells"],1)
            self.assertFalse(run(root,args)["written"])
            with zipfile.ZipFile(archive) as z:
                wb=load_workbook(BytesIO(z.read("study.xlsx")));self.assertEqual(z.read("notes.md"),b"preserve")
            self.assertEqual([r[2] for r in list(wb["Segments"].values)[1:]],["CM","CM","UNSPECIFIED"])
            wb.close()
            self.assertEqual(equivalent_codes(["LONG (a pipe)","LONG (open trench)"],{"OT":"open trench"},{"OT"}),{})

    def test_index_uses_actual_days_and_requires_bracketing_dates(self):
        series={date(2024,2,28):(Fraction(1),2),date(2024,3,1):(Fraction(2),3)}
        midpoint,rows=interpolate(series,date(2024,2,29))
        self.assertEqual((midpoint,rows),(Fraction(3,2),[2,3]))
        self.assertEqual(interpolate(series,date(2024,3,1)),(Fraction(2),[3]))
        with self.assertRaises(ValueError):interpolate(series,date(2025,1,1))


class FinalReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_passing_spreadsheet_math_cannot_release_a_failed_physical_selection(self):
        import study_review as review
        session=MagicMock(instruction="Reconcile the submitted estimate.",final_message="files ready")
        session.log=AsyncMock();session.time_left.return_value=900
        repair=AsyncMock()
        good={"status":"passed","issues":[],"unverified":[],"checks":100}
        physical={"status":"passed","longitudinal":{"status":"passed"},"raceway":{"status":"failed","observed":[{"item":"Plant","reported_ratio":2.93}]}}
        post={**physical,"raceway":{"status":"passed"}}
        with patch.object(review,"audit_request",return_value={"path":"out.zip","rules_path":"calc.json"}), \
             patch.object(review,"inspect",AsyncMock(return_value=good)), \
             patch.object(review,"reconcile_segments",AsyncMock(side_effect=[physical,post])):
            await review.review_study(session,None,None,[],repair,source_record=Path("originals.json"))
        repair.assert_awaited_once()
        self.assertIn("2.93",repair.await_args.args[0])
        self.assertIn("100 independent",session.final_message)
