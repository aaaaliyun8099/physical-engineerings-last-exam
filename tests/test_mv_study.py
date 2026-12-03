import io
import json
import math
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from mv_study import (
    COSTS,
    ROLLUP,
    ExcelValues,
    audit,
    bend_angles,
    chain_length,
    open_study,
    polyline,
    pull_force,
    station,
    takeoff_quantity,
)
from openpyxl import Workbook


def fixture():
    b = Workbook()
    b.remove(b.active)

    def sheet(name, headers, *rows):
        ws = b.create_sheet(name)
        ws.append(headers)
        for r in rows:
            ws.append(r)
        return ws

    sheet(
        "Items",
        ["item_id", "recommended_type", "route_length_ft", "total_project_cost_usd"],
        ["F", "A", 30, 110],
    )
    sheet(
        "Segments",
        [
            "item_id",
            "seg_no",
            "method",
            "route",
            "duct_rows",
            "duct_cols",
            "duct_size_in",
            "cover_in",
            "shared_with",
            "protective_system",
            "slope_h_per_v",
        ],
        ["F", 1, "method", "0,0; 10,0; 10,20", 1, 2, 4, 36, "", "box", 0],
    )
    sheet("Structures", ["item_id", "structure_id", "x_ft", "y_ft"], ["F", "J", 10, 0])
    sheet(
        "Pulls",
        [
            "item_id",
            "pull_id",
            "from_id",
            "to_id",
            "length_ft",
            "max_tension_lb",
            "max_sidewall_lb_per_ft",
            "fill_pct",
        ],
        ["F", "p1", "START", "J", 10, 5, 0, None],
        ["F", "p2", "J", "END", 20, 10, 0, None],
    )
    sheet(
        "LaborRates",
        ["class", "base_usd", "fringe_usd", "burden_pct", "loaded_rate_usd"],
        ["worker", 10, 2, 10, "=B2*(1+D2/100)+C2"],
    )
    sheet(
        "Markups",
        ["parameter", "value"],
        ["jooh_pct", 0],
        ["hooh_pct", 0],
        ["profit_pct", 0],
        ["bond_rate_pct", 0],
        ["escalation_factor", 1],
        ["contingency_pct", 10],
        ["sioh_pct", 0],
    )
    sheet(
        "Takeoff",
        ["item_id", "type", "code", "quantity", "unit", "labor_mh", *COSTS],
        ["F", "A", "install", 60, "LF", 10, 100, 0, 0, 0],
    )
    sheet(
        "Alternatives",
        [
            "item_id",
            "type",
            "admissible",
            "length_ft",
            "labor_mh",
            *COSTS,
            *ROLLUP,
            "recommended",
        ],
        [
            "F",
            "A",
            "Y",
            30,
            10,
            100,
            0,
            0,
            0,
            "=SUM(F2:I2)",
            "=J2*Markups!B2/100",
            "=(J2+K2)*Markups!B3/100",
            "=SUM(J2:L2)*Markups!B4/100",
            "=SUM(J2:M2)*Markups!B5/100",
            "=SUM(J2:N2)*(Markups!B6-1)",
            "=SUM(J2:O2)",
            "=P2*Markups!B7/100",
            "=(P2+Q2)*Markups!B8/100",
            "=SUM(P2:R2)",
            "=S2/D2",
            "Y",
        ],
    )
    return b


class StudyAuditTest(unittest.TestCase):
    def test_whole_column_sumifs_and_named_cycle(self):
        b = fixture()
        b["Alternatives"]["E2"] = '=SUMIFS(Takeoff!$F:$F,Takeoff!$A:$A,$A2,Takeoff!$B:$B,$B2)'
        self.assertEqual(audit(b, {})["status"], "passed")
        b["Alternatives"]["O2"] = '=(SUM(J2:N2)+O2)*(Markups!B6-1)'
        report = audit(b, {})
        self.assertIn("formula.circular_reference", report["issue_counts"])
        issue = next(x for x in report["issues"] if x["check"]=="formula.circular_reference")
        self.assertEqual(issue["item"], "Alternatives!O2")

    def test_section_pull_uses_source_formation_and_local_radius(self):
        from mv_study import section_pull
        spec = dict(formation="by_ratio", triangular_below_ratio=2.8, cable_count=3,
                    cable_od_in=1.0, conduit_id_in=4.0, weight_each_lb_per_ft=2.0,
                    friction=.3, feed_tension_lb=80, both_directions=False,
                    elements=[dict(kind="straight", length_ft=100),
                              dict(kind="bend", angle_deg=90, radius_in=48),
                              dict(kind="straight", length_ft=6, rise_ft=6),
                              dict(kind="bend", angle_deg=45, radius_in=12,
                                   conduit_id_in=2.7)])
        wc1=1+4/3*(1/3)**2
        wc2=1/math.sqrt(1-(1/1.7)**2)
        first=(80+wc1*.3*6*100)*math.exp(wc1*.3*math.pi/2)
        second=(first+6*6)*math.exp(wc2*.3*math.pi/4)
        calculated=section_pull(spec)
        self.assertAlmostEqual(calculated["max_tension_lb"],second)
        self.assertAlmostEqual(calculated["max_sidewall_lb_per_ft"],
                               max((3*wc1-2)*first/12,wc2*second/2))
        self.assertEqual(calculated["plan_ft"],100)
        self.assertEqual(calculated["length_ft"],106)
        bidirectional=section_pull({**spec,"both_directions":True})
        self.assertEqual(bidirectional["direction"],"reverse")
        self.assertLess(bidirectional["max_tension_lb"],second)

    def test_section_pull_audit_uses_evidence_and_skips_missing_formation(self):
        b=fixture()
        base=dict(formation="single", cable_count=1,weight_each_lb_per_ft=1,friction=.5,
                  feed_tension_lb=0,by_pull={"p1":{"elements":[{"kind":"straight","length_ft":10}]},
                                            "p2":{"elements":[{"kind":"straight","length_ft":20}]}})
        self.assertEqual(audit(b,{"pulls":{"F":base}})["status"],"passed")
        b["Pulls"]["F2"]=100
        self.assertIn("section_pull.max_tension_lb",audit(b,{"pulls":{"F":base}})["issue_counts"])
        del base["formation"]
        report=audit(b,{"pulls":{"F":base}})
        self.assertEqual(report["status"],"unverified")
        self.assertNotIn("section_pull.max_tension_lb",report["issue_counts"])

    def test_chain_length_station_angles_and_units(self):
        p = polyline("0,0; 3,4; 3,14")
        self.assertEqual(chain_length(p), 15)
        self.assertAlmostEqual(station(p, (1.5, 2)), 2.5)
        with self.assertRaises(ValueError):
            station(p, (9, 9), 0.1)
        self.assertEqual(bend_angles(p, 5, 15), [])
        self.assertAlmostEqual(
            bend_angles([(0, 0), (10, 0), (10, 10)], 0, 20)[0][1], math.pi / 2
        )
        t, pres = pull_force(
            20,
            [(10, math.pi / 2)],
            {"weight_lb_per_ft": 2, "friction": 0.5, "bend_radius_in": 24},
        )
        self.assertAlmostEqual(t, 10 * math.exp(0.5 * math.pi / 2) + 10)
        self.assertAlmostEqual(pres, 10 * math.exp(0.5 * math.pi / 2) / 2)

    def test_consistent_workbook_and_mutation(self):
        b = fixture()
        rule = {
            "code": "install",
            "unit": "LF",
            "methods": ["method"],
            "basis": "duct_ft",
        }
        clean = audit(b, {"takeoff": [rule]})
        self.assertEqual(clean["status"], "passed", clean)
        b["Alternatives"]["Q2"] = "=P2*0.1"
        out = audit(b, {"takeoff": [rule]})
        self.assertIn("markup_input_sensitivity", out["issue_counts"])
        self.assertNotIn("cost_cascade.contingency_usd", out["issue_counts"])

    def test_geometry_takeoff_handles_shared_costs_and_volume(self):
        b = fixture()
        b["Segments"]["I2"] = "G"  # equal division between F and G
        e = ExcelValues(b)
        row = dict(zip([c.value for c in b["Segments"][1]], b["Segments"][2]))
        self.assertEqual(
            takeoff_quantity(
                row, 30, "F", {"basis": "duct_ft", "allocate_shared": True}, e
            ),
            30,
        )
        self.assertAlmostEqual(
            takeoff_quantity(
                row,
                30,
                "F",
                {"basis": "excavation_cy", "width_ft": 3, "depth_ft": 3},
                e,
            ),
            10,
        )
        # Two 4-inch OD ducts, one 2-inch gap, with a 3-inch envelope face all around.
        spec = {
            "basis": "concrete_cy",
            "od_in_by_size": {"4": 4},
            "spacing_in": 2,
            "enclosure_face_in": 3,
        }
        self.assertAlmostEqual(
            takeoff_quantity(row, 30, "F", spec, e),
            ((16 * 10 - 2 * math.pi * 4) / 144) * 30 / 27,
        )

    def test_geometry_discrepancy_and_riser_allowance(self):
        b = fixture()
        b["Pulls"]["E2"] = 15
        b["Takeoff"]["D2"] = 30
        rule = {
            "code": "install",
            "unit": "LF",
            "methods": ["method"],
            "basis": "duct_ft",
        }
        out = audit(
            b,
            {
                "takeoff": [rule],
                "pulls": {"F": {"terminal_rise_ft": {"START": 5, "END": 0}}},
            },
        )
        self.assertEqual(out["issue_counts"], {"geometry_takeoff.install": 1}, out)
        out = audit(b, {"pulls": {"F": {"terminal_rise_ft": {"START": 0, "END": 0}}}})
        self.assertIn("pull_length_ft", out["issue_counts"])

    def test_formula_interpreter_and_no_code_execution(self):
        b = Workbook()
        w = b.active
        w["A1"] = 10
        w["A2"] = 4
        w["B1"] = "X"
        w["B2"] = "Y"
        w["C1"] = '=IF(B1="X",SUMIFS(A1:A2,B1:B2,"Y"),0)'
        self.assertEqual(ExcelValues(b).value(w.title, "C1"), 4)
        w["D1"] = '=INDEX(A1:A2,MATCH("Y",B1:B2,0))'
        w["D2"] = "=VLOOKUP(10,A1:B2,2,FALSE)"
        self.assertEqual(ExcelValues(b).value(w.title, "D1"), 4)
        self.assertEqual(ExcelValues(b).value(w.title, "D2"), "X")
        w["C2"] = '=HYPERLINK("https://invalid","open")'
        with self.assertRaises(ValueError):
            ExcelValues(b).value(w.title, "C2")

    def test_polygon_transition_and_rules_file(self):
        try:
            import shapely
        except ImportError:
            self.skipTest("Shapely optional")
        rule = {
            "name": "regulated corridor",
            "polygons_ft": [[[2, -1], [8, -1], [8, 1], [2, 1], [2, -1]]],
            "allowed_methods": ["bore"],
        }
        out = audit(fixture(), {"spatial": [rule]})
        self.assertIn("drawing_method.regulated corridor", out["issue_counts"])
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            fixture().save(root / "study.xlsx")
            (root / "rules.json").write_text(json.dumps({"spatial": [rule]}))
            script = Path(__file__).resolve().parents[1] / "mv_study.py"
            data = {"path": "study.xlsx", "rules_path": "rules.json"}
            run = subprocess.run(
                [sys.executable, str(script)],
                input=json.dumps(data),
                text=True,
                capture_output=True,
                cwd=root,
                check=True,
            )
            self.assertIn(
                "drawing_method.regulated corridor",
                json.loads(run.stdout)["issue_counts"],
            )
            data["rules_path"] = "../private.json"
            run = subprocess.run(
                [sys.executable, str(script)],
                input=json.dumps(data),
                text=True,
                capture_output=True,
                cwd=root,
                check=True,
            )
            self.assertEqual(json.loads(run.stdout)["status"], "unverified")

    def test_dxf_layer_geometry_in_project_units(self):
        try:
            import ezdxf, shapely
        except ImportError:
            self.skipTest("DXF+Shapely optional")
        from mv_study import spatial_features

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            drawing = ezdxf.new()
            drawing.units = 2
            drawing.modelspace().add_lwpolyline(
                [(2, -1), (8, -1), (8, 1), (2, 1)],
                close=True,
                dxfattribs={"layer": "TEST"},
            )
            drawing.saveas(root / "drawing.dxf")
            geometry = spatial_features(
                {"dxf": "drawing.dxf", "layers": ["TEST"]}, root
            )
            self.assertEqual(len(geometry), 1)
            self.assertAlmostEqual(geometry[0][1].area, 12.0)

    def test_zip_roundtrip_and_select_member(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "package.zip"
            stream = io.BytesIO()
            fixture().save(stream)
            with zipfile.ZipFile(f, "w") as z:
                z.writestr("study.xlsx", stream.getvalue())
            with open_study(f, None) as b:
                self.assertEqual(audit(b, {})["status"], "passed")
            with self.assertRaises(ValueError):
                with open_study(f, "absent.xlsx"):
                    pass


if __name__ == "__main__":
    unittest.main()
