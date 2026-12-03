"""Regression tests for unsupported/cache invalidation and byte-preserving financial updates."""

import io
import re
import unittest
from zipfile import ZipFile
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from formula_caches import Unsupported, refresh_formula_caches


def sheet_fixture(formulas):
    wb = Workbook()
    ws = wb.active
    ws.title = "Financial"
    ws["A1"] = 12
    ws["A1"].font = Font(name="Arial", bold=True)
    for k, v in formulas.items():
        ws[k] = v
    raw = io.BytesIO()
    wb.save(raw)
    old = ZipFile(io.BytesIO(raw.getvalue()))
    out = io.BytesIO()
    with ZipFile(out, "w") as new:
        for entry in old.infolist():
            b = old.read(entry)
            if entry.filename == "xl/worksheets/sheet1.xml":
                b = re.sub(rb"(<f>[^<]*</f>)<v></v>", rb"\1<v>987654</v>", b)
            new.writestr(entry, b)
    old.close()
    return out.getvalue()


class CacheTests(unittest.TestCase):
    def test_unknown_dependent_cycle_and_errors_drop_stale_results(self):
        original = sheet_fixture(
            {
                "B1": "=A1+2",
                "C1": "=MISSINGFUNC(A1)",
                "D1": "=C1+2",
                "E1": "=F1",
                "F1": "=E1",
                "G1": "=1/0",
                "H1": "=IF(0,1/0,42)",
            }
        )
        fixed, report = refresh_formula_caches(original)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(
            {r["cell"] for r in report["unverified"]}, {"C1", "D1", "E1", "F1", "G1"}
        )
        vals = load_workbook(io.BytesIO(fixed), data_only=True).active
        self.assertEqual(vals["B1"].value, 14)
        self.assertEqual(vals["H1"].value, 42)
        for k in "CDEFG":
            self.assertIsNone(vals[k + "1"].value)
        self.assertEqual(refresh_formula_caches(fixed)[0], fixed)

    def test_formula_text_types_parts_and_literal_xml_preserved(self):
        original = sheet_fixture(
            {
                "B1": '=IF(A1>0,"gear & <bus>","")',
                "C1": "=A1=12",
                "D1": "=ABS(-2)",
                "E1": "=ROUND(-1.25,1)",
            }
        )
        fixed, report = refresh_formula_caches(original)
        self.assertFalse(report["unverified"])
        ws = load_workbook(io.BytesIO(fixed), data_only=True).active
        self.assertEqual(
            [ws[c].value for c in ["B1", "C1", "D1", "E1"]],
            ["gear & <bus>", True, 2, -1.3],
        )
        with ZipFile(io.BytesIO(original)) as a, ZipFile(io.BytesIO(fixed)) as b:
            for n in a.namelist():
                if not n.endswith("worksheets/sheet1.xml"):
                    self.assertEqual(a.read(n), b.read(n))
            self.assertEqual(
                re.findall(rb"<f>.*?</f>", a.read("xl/worksheets/sheet1.xml")),
                re.findall(rb"<f>.*?</f>", b.read("xl/worksheets/sheet1.xml")),
            )

    def test_reject_ambiguous_array_region(self):
        a = sheet_fixture({"B1": "=A1+2"})
        out = io.BytesIO()
        with ZipFile(io.BytesIO(a)) as src, ZipFile(out, "w") as dst:
            for n in src.infolist():
                b = src.read(n)
                if n.filename.endswith("worksheets/sheet1.xml"):
                    b = b.replace(b"<f>", b'<f t="array" ref="B1:C2">')
                dst.writestr(n, b)
        with self.assertRaises(Unsupported):
            refresh_formula_caches(out.getvalue())

    def test_unsupported_criteria_and_range_return(self):
        a = sheet_fixture({"B1": '=SUMIFS(A1:A2,A1:A2,">0")', "C1": "=A1:A2"})
        result, rep = refresh_formula_caches(a)
        self.assertEqual(rep["calculated"], 0)
        self.assertIsNone(
            load_workbook(io.BytesIO(result), data_only=True).active["B1"].value
        )


if __name__ == "__main__":
    unittest.main()
