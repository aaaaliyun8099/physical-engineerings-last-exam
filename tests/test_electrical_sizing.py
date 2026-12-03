from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from electrical_sizing import run_plan


def fixture():
    # Fictional source records; size order is the declared ascending material size order.
    rows = []
    for size, base in (("small", 70), ("large", 100)):
        for occ in (1, 2, 4):
            for rho in (50, 100):
                rows.append([size, occ, rho, base - (occ - 1) * 10 - (rho - 50) / 10])
    return {
        "design_current_a": 100,
        "set_options": [1, 2],
        "fault": {"ka": 9, "seconds": 0.4},
        "cables": [
            {"size": "small", "od_in": 1, "fault_table": [[0.1, 18], [0.5, 12]]},
            {"size": "large", "od_in": 1.2, "fault_table": [[0.1, 24], [0.5, 16]]},
        ],
        "tables": {
            "bank": {"axes": ["occupied", "soil"], "rows": rows, "factors": ["temp"]}
        },
        "factors": {
            "temp": {
                "axis": "ambient",
                "rows": [
                    [k, v, a]
                    for k in ("small", "large")
                    for v, a in [(20, 1), (30, 0.90)]
                ],
            }
        },
        "segments": [
            {
                "id": "trench",
                "table": "bank",
                "length_ft": 100,
                "axes": {"soil": 70, "ambient": 22},
                "other_sets": [1],
                "min_spares": 1,
                "tariff": "bankcost",
                "fit": {
                    "inside_diameter_in": 5,
                    "cables_per_conduit": 3,
                    "max_fill_pct": 40,
                },
            }
        ],
        "cost": {
            "conductors_per_set": 3,
            "extra_circuit_length_ft": 10,
            "rates": {
                "small": {
                    "material_usd_per_conductor_ft": 1,
                    "pull_usd_per_set_ft": 0.4,
                },
                "large": {
                    "material_usd_per_conductor_ft": 2,
                    "pull_usd_per_set_ft": 0.5,
                },
            },
            "tariffs": {
                "bankcost": {
                    "kind": "bundles",
                    "selection": "buy_next",
                    "rows": [[2, 2], [4, 4]],
                    "fixed_usd": 10,
                    "split_equally": True,
                }
            },
        },
    }


def get(result, size, sets):
    return next(
        r for r in result["candidates"] if r["size"] == size and r["sets"] == sets
    )


class SizingTest(unittest.TestCase):
    def test_round_up_thermal_factors_joint_occupancy_and_cheapest_feasible(self):
        o = run_plan(fixture())
        good = get(o, "large", 2)
        bad = get(o, "small", 2)
        self.assertEqual(good["status"], "feasible_priced")
        self.assertEqual(bad["status"], "infeasible")
        detail = good["sections"][0]
        self.assertEqual(detail["occupied"], 3)
        self.assertEqual(detail["selected_axes"], {"occupied": 4, "soil": 100})
        self.assertAlmostEqual(detail["capacity_a"], 2 * 65 * 0.9)
        self.assertAlmostEqual(good["cost"]["provided_direct_usd"], 1320 + 110 + 205)
        self.assertEqual(o["cheapest_provided_direct"], {"size": "large", "sets": 2})
        p = fixture()
        p["segments"][0]["other_sets"] = []
        p["segments"][0]["axes"] = {"soil": 50, "ambient": 20}
        o = run_plan(p)
        self.assertEqual(get(o, "small", 2)["status"], "feasible_priced")
        self.assertEqual(
            o["minimum_sets_then_declared_size"], {"size": "large", "sets": 1}
        )

    def test_full_fault_per_set_and_ceiling_clearing_time(self):
        p = fixture()
        p["fault"]["ka"] = 20
        out = run_plan(p)
        self.assertTrue(
            all(
                any(i["check"] == "per_set_fault_ka" for i in row["failures"])
                for row in out["candidates"]
            )
        )
        # Only a source explicitly allowing equal splitting may change the fault basis.
        p["fault"]["application"] = "split_evenly"
        self.assertEqual(get(run_plan(p), "large", 2)["status"], "feasible_priced")
        p["fault"]["seconds"] = 2
        self.assertEqual(get(run_plan(p), "large", 2)["status"], "indeterminate")

    def test_exemption_fraction_combines_sections_and_applies_only_to_rating(self):
        p = fixture()
        template = p["segments"][0]
        template["length_ft"] = 75
        template["group"] = "buried"
        p["exemptions"] = {"cross": {"group": "buried", "max_fraction": 0.25}}
        for sid, n in (("left", 15), ("right", 10)):
            p["segments"].append(
                {
                    **deepcopy(template),
                    "id": sid,
                    "length_ft": n,
                    "exemption": "cross",
                    "table": "missing_crossing_table",
                }
            )
        out = run_plan(p)
        self.assertTrue(out["exemptions"][0]["exempt"])
        self.assertEqual(get(out, "large", 2)["status"], "feasible_priced")
        p["segments"][1]["fit"]["forbidden_ratio"] = [4, 5]
        out = run_plan(p)
        self.assertIn(
            "jam_ratio", [i["check"] for i in get(out, "large", 2)["failures"]]
        )
        p["segments"][1]["fit"].pop("forbidden_ratio")
        p["segments"][2]["length_ft"] = 11
        out = run_plan(p)
        self.assertFalse(out["exemptions"][0]["exempt"])
        self.assertEqual(get(out, "large", 2)["status"], "indeterminate")

    def test_unpriced_keeps_valid_candidate_missing_table_is_indeterminate(self):
        p = fixture()
        p["cost"]["tariffs"]["bankcost"]["rows"] = [[2, 2]]
        out = run_plan(p)
        good = get(out, "large", 2)
        self.assertEqual(good["status"], "feasible_unpriced")
        self.assertNotIn("provided_direct_usd", good["cost"])
        self.assertIsNone(out["cheapest_provided_direct"])
        p["segments"][0]["axes"]["soil"] = 110
        self.assertEqual(get(run_plan(p), "large", 2)["status"], "indeterminate")
        p = fixture()
        p["tables"]["bank"]["rows"] = [
            r for r in p["tables"]["bank"]["rows"] if r[:3] != ["large", 4, 100]
        ]
        self.assertEqual(get(run_plan(p), "large", 2)["status"], "indeterminate")

    def test_spares_require_positions_but_do_not_derate_and_fit_is_independent(self):
        p = fixture()
        s = p["segments"][0]
        s["min_spare_fraction"] = 0.4
        s["installed_positions"] = 4
        out = run_plan(p)
        c = get(out, "large", 2)
        self.assertEqual(c["sections"][0]["min_positions"], 5)
        self.assertEqual(c["sections"][0]["selected_axes"]["occupied"], 4)
        self.assertIn("spare_capacity", [i["check"] for i in c["failures"]])
        s["fit"]["inside_diameter_in"] = 2
        self.assertIn(
            "conduit_fill_pct",
            [i["check"] for i in get(run_plan(p), "large", 2)["failures"]],
        )

    def test_empty_governing_scope_uncertain(self):
        p = fixture()
        p["segments"][0].update(group="all", exemption="skip")
        p["exemptions"] = {"skip": {"group": "all", "max_fraction": 1}}
        self.assertEqual(get(run_plan(p), "large", 2)["status"], "indeterminate")

    def test_file_entry_and_path_escape(self):
        file = Path(__file__).resolve().parents[1] / "electrical_sizing.py"
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "evidence.json").write_text(json.dumps(fixture()))

            def call(name):
                run = subprocess.run(
                    [sys.executable, str(file)],
                    cwd=root,
                    input=json.dumps({"rules_path": name}),
                    text=True,
                    capture_output=True,
                    check=True,
                )
                return json.loads(run.stdout)

            self.assertEqual(call("evidence.json")["counts"]["feasible_priced"], 1)
            self.assertEqual(
                call("../outside.json")["status"], "invalid_or_unverified_input"
            )


if __name__ == "__main__":
    unittest.main()
