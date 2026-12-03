"""Enumerate cable choices from project-sourced data. No built-in project tables or rates.

Input is JSON on stdin, or {"rules_path":"evidence/sizing.json"} in the task directory.
Each table row is [size, axis_1, ..., axis_N, rating]. A factor row is
[size, axis_value, factor]. "occupied" is computed from the candidate plus neighboring
sets, ignoring spare ducts. Each exemption tag aggregates all marked segments.
"""

from __future__ import annotations

import json
import math
from fractions import Fraction
from pathlib import Path
import sys


class Missing(ValueError):
    """No defensible value is available from the supplied evidence."""


def num(value, field, low=0):
    if isinstance(value, bool):
        raise Missing(f"non-numeric {field}")
    try:
        x = float(value)
    except (ValueError, TypeError) as exc:
        raise Missing(f"missing numeric {field}") from exc
    if not math.isfinite(x) or x < low:
        raise Missing(f"invalid {field}")
    return x


def count(value, field, least=0):
    x = num(value, field, least)
    if x > 100000 or not x.is_integer():
        raise Missing(f"invalid integer {field}")
    return int(x)


def lookup(table, size, conditions):
    axes = table["axes"]
    if not isinstance(axes, list) or len(axes) != len(set(axes)):
        raise Missing("invalid table axes")
    rows = [r for r in table["rows"] if str(r[0]) == size]
    if not rows or any(len(r) != len(axes) + 2 for r in rows):
        raise Missing(f"no complete table for cable {size}")
    chosen = {}
    for index, name in enumerate(axes, start=1):
        request = num(conditions.get(name), name)
        levels = sorted({num(r[index], name) for r in rows})
        above = [n for n in levels if n >= request]
        if not above or (name in table.get("exact_axes", []) and above[0] != request):
            raise Missing(f"no qualifying {name} row for {request:g}")
        chosen[name] = above[0]
    matches = {
        num(r[-1], "table output")
        for r in rows
        if all(num(r[i], a) == chosen[a] for i, a in enumerate(axes, start=1))
    }
    if len(matches) != 1:
        raise Missing(f"table row missing or conflicting for {size}, {chosen}")
    return matches.pop(), chosen


def section_counts(seg, sets):
    neighbors = seg.get("other_sets", [])
    if not isinstance(neighbors, list):
        raise Missing("other_sets should list each other item's occupied circuits")
    occupied = sets + sum(count(n, "neighbor sets", 1) for n in neighbors)
    spare_min = count(seg.get("min_spares", 0), "min_spares")
    fraction = Fraction(
        str(num(seg.get("min_spare_fraction", 0), "min_spare_fraction"))
    )
    if fraction >= 1:
        raise Missing("min_spare_fraction must be below 1")
    positions = max(occupied + spare_min, math.ceil(occupied / (1 - fraction)))
    if "installed_positions" in seg:
        installed = count(seg["installed_positions"], "installed_positions", 1)
    else:
        installed = positions
    return occupied, 1 + len(neighbors), positions, installed


def exempt_sections(plan, segments):
    """Apply each fractional exception to the union of its tagged sections."""
    policy = plan.get("exemptions", {})
    tags = {s["exemption"] for s in segments if s.get("exemption")}
    if tags - policy.keys():
        raise Missing("unknown segment exemption")
    excluded = set()
    facts = []
    for tag, rule in policy.items():
        population = [s for s in segments if s.get("group") == rule["group"]]
        tagged = [s for s in segments if s.get("exemption") == tag]
        if any(s.get("group") != rule["group"] for s in tagged):
            raise Missing("exempt segment outside denominator group")
        if not tagged:
            continue
        length = lambda rows: sum(
            Fraction(str(num(s["length_ft"], "length_ft"))) for s in rows
        )
        total, numerator = length(population), length(tagged)
        limit = Fraction(str(num(rule["max_fraction"], "max_fraction")))
        if not total or limit > 1:
            raise Missing("invalid exemption denominator or fraction")
        apply = numerator <= limit * total
        if apply:
            excluded.update(s["id"] for s in tagged)
        facts.append(
            dict(
                tag=tag,
                length_ft=float(numerator),
                denominator_ft=float(total),
                fraction=float(numerator / total),
                limit=float(limit),
                exempt=apply,
            )
        )
    return excluded, facts


def section_price(tariff, length, installed, owners):
    """Installed ducts include spares; price sharing is only applied when declared."""
    setup = num(tariff.get("fixed_usd", 0), "fixed_usd")
    minimum = num(tariff.get("min_usd", 0), "min_usd")
    if tariff["kind"] == "linear":
        if "usd_per_position_ft" not in tariff and "usd_per_route_ft" not in tariff:
            raise Missing("linear tariff has no rate")
        rate = (
            num(tariff.get("usd_per_route_ft", 0), "route rate")
            + num(tariff.get("usd_per_position_ft", 0), "duct rate") * installed
        )
        billed_positions = installed
    elif tariff["kind"] == "bundles":
        quotes = [
            (count(n, "quoted bundle", 1), num(v, "quoted price"))
            for n, v in tariff["rows"]
        ]
        if len({n for n, v in quotes}) != len(quotes):
            raise Missing("ambiguous bundle tariff")
        mode = tariff.get("selection", "exact")
        if mode not in ("exact", "buy_next"):
            raise Missing("invalid bundle selection")
        eligible = [
            (n, v)
            for n, v in quotes
            if n == installed or (mode == "buy_next" and n >= installed)
        ]
        if not eligible:
            raise Missing(f"no quoted bundle for {installed} positions")
        billed_positions, rate = min(eligible)
    else:
        raise Missing("unrecognized tariff kind")
    whole = max(minimum, setup + length * rate)
    share = owners if tariff.get("split_equally", False) else 1
    return whole / share, billed_positions


def issue(flag, section, **facts):
    return {"check": flag, "section": section, **facts}


def run_plan(plan):
    current = num(plan["design_current_a"], "design_current_a")
    sets_options = sorted({count(s, "sets", 1) for s in plan["set_options"]})
    cables, segments = plan["cables"], plan["segments"]
    cable_names = [str(c["size"]) for c in cables]
    ids = [s["id"] for s in segments]
    if (
        not sets_options
        or not cables
        or not segments
        or len(set(ids)) != len(ids)
        or len(set(cable_names)) != len(cables)
        or len(cables) * len(sets_options) > 300
    ):
        raise Missing(
            "empty or ambiguous candidate/section list, or too many candidates"
        )
    if any(num(s["length_ft"], "length_ft") <= 0 for s in segments):
        raise Missing("each segment needs a positive length")
    exemptions, exfacts = exempt_sections(plan, segments)
    prices = plan.get("cost")
    fault = plan["fault"]
    ka = num(fault["ka"], "fault kA")
    duration = num(fault["seconds"], "fault seconds")
    if fault.get("application", "per_set") not in ("per_set", "split_evenly"):
        raise Missing("unrecognized fault application")
    result = []
    for cable in cables:
        size = str(cable["size"])
        for sets in sets_options:
            failures, unknown, unpriced, readings = [], [], [], []
            section_costs = {}
            governing = None
            required_fault = (
                ka / sets if fault.get("application") == "split_evenly" else ka
            )
            fault_capacity = None
            try:
                ft = {
                    "axes": ["seconds"],
                    "rows": [[size, t, cap] for t, cap in cable["fault_table"]],
                }
                fault_capacity, selected = lookup(ft, size, {"seconds": duration})
                if fault_capacity + 1e-9 < required_fault:
                    failures.append(
                        issue(
                            "per_set_fault_ka",
                            None,
                            required=required_fault,
                            observed=fault_capacity,
                            seconds=selected["seconds"],
                        )
                    )
            except (Missing, KeyError, TypeError) as exc:
                unknown.append(issue("fault_evidence", None, reason=str(exc)))
            for seg in segments:
                sid = seg["id"]
                try:
                    occupied, owners, needed, installed = section_counts(seg, sets)
                except (Missing, KeyError, TypeError) as exc:
                    unknown.append(issue("occupancy", sid, reason=str(exc)))
                    continue
                if installed < needed:
                    failures.append(
                        issue(
                            "spare_capacity", sid, required=needed, observed=installed
                        )
                    )
                record = dict(
                    id=sid,
                    occupied=occupied,
                    owners=owners,
                    installed_positions=installed,
                    min_positions=needed,
                    thermal_exempt=sid in exemptions,
                )
                if sid not in exemptions:
                    try:
                        table = plan["tables"][seg["table"]]
                        conditions = {**seg.get("axes", {}), "occupied": occupied}
                        base, picks = lookup(table, size, conditions)
                        adjusted = base
                        adjustments = []
                        for factor_id in table.get("factors", []):
                            factor = plan["factors"][factor_id]
                            f, chosen = lookup(
                                {"axes": [factor["axis"]], "rows": factor["rows"]},
                                size,
                                conditions,
                            )
                            if f <= 0:
                                raise Missing("correction factor must be positive")
                            adjusted *= f
                            adjustments.append(
                                dict(factor=factor_id, selected=chosen, multiplier=f)
                            )
                        record.update(
                            base_amps=base,
                            selected_axes=picks,
                            factors=adjustments,
                            amps_per_set=adjusted,
                            capacity_a=sets * adjusted,
                        )
                        if governing is None or adjusted < governing["amps_per_set"]:
                            governing = dict(
                                section=sid,
                                amps_per_set=adjusted,
                                capacity_a=sets * adjusted,
                            )
                        if sets * adjusted + 1e-9 < current:
                            failures.append(
                                issue(
                                    "ampacity",
                                    sid,
                                    required=current,
                                    observed=sets * adjusted,
                                )
                            )
                    except (Missing, KeyError, TypeError) as exc:
                        unknown.append(issue("thermal_evidence", sid, reason=str(exc)))
                if "fit" in seg:
                    try:
                        fit = seg["fit"]
                        inner = num(fit["inside_diameter_in"], "conduit ID")
                        od = num(cable["od_in"], "cable OD")
                        if inner <= 0 or od <= 0:
                            raise Missing("diameters must be positive")
                        n = count(fit["cables_per_conduit"], "cables/duct", 1)
                        ratio = inner / od
                        fill = 100 * n / ratio**2
                        record.update(jam_ratio=ratio, fill_pct=fill)
                        if (
                            "max_fill_pct" in fit
                            and fill > num(fit["max_fill_pct"], "permitted fill") + 1e-9
                        ):
                            failures.append(
                                issue(
                                    "conduit_fill_pct",
                                    sid,
                                    limit=fit["max_fill_pct"],
                                    observed=fill,
                                )
                            )
                        if "forbidden_ratio" in fit:
                            lower, upper = fit["forbidden_ratio"]
                            lower, upper = (
                                num(lower, "jam lower"),
                                num(upper, "jam upper"),
                            )
                            if upper < lower:
                                raise Missing("inverted jam band")
                            jammed = (
                                lower <= ratio <= upper
                                if fit.get("inclusive", True)
                                else lower < ratio < upper
                            )
                            if jammed:
                                failures.append(
                                    issue(
                                        "jam_ratio",
                                        sid,
                                        forbidden=[lower, upper],
                                        observed=ratio,
                                    )
                                )
                    except (Missing, KeyError, TypeError, ValueError) as exc:
                        unknown.append(issue("fit_evidence", sid, reason=str(exc)))
                readings.append(record)
                if prices is not None:
                    try:
                        tariff = prices["tariffs"][seg["tariff"]]
                        amount, billed = section_price(
                            tariff,
                            num(seg["length_ft"], "length_ft"),
                            installed,
                            owners,
                        )
                        section_costs[sid] = round(amount, 4)
                        record["priced_positions"] = billed
                    except (Missing, KeyError, TypeError, ValueError) as exc:
                        unpriced.append(issue("civil_price", sid, reason=str(exc)))
            if governing is None:
                unknown.append(
                    issue(
                        "thermal_evidence", None, reason="no verified governing section"
                    )
                )
            component = None
            if prices is None:
                unpriced.append(
                    issue("cable_price", None, reason="no declared cost basis")
                )
            else:
                try:
                    rates = prices["rates"][size]
                    cable_ft = (
                        sum(num(s["length_ft"], "length_ft") for s in segments)
                        + num(prices.get("extra_circuit_length_ft", 0), "extra length")
                    ) * sets
                    conductor_ft = cable_ft * count(
                        prices["conductors_per_set"], "conductors/set", 1
                    )
                    mat = conductor_ft * num(
                        rates["material_usd_per_conductor_ft"], "material rate"
                    )
                    install = cable_ft * num(
                        rates["pull_usd_per_set_ft"], "labor/equipment rate"
                    )
                    component = dict(
                        circuit_ft=cable_ft,
                        conductor_ft=conductor_ft,
                        material_usd=mat,
                        pulling_usd=install,
                        section_usd=section_costs,
                    )
                    if not unpriced and len(section_costs) == len(segments):
                        component["provided_direct_usd"] = round(
                            mat + install + sum(section_costs.values()), 4
                        )
                except (Missing, KeyError, TypeError) as exc:
                    unpriced.append(issue("cable_price", None, reason=str(exc)))
            if failures:
                status = "infeasible"
            elif unknown:
                status = "indeterminate"
            elif unpriced:
                status = "feasible_unpriced"
            else:
                status = "feasible_priced"
            result.append(
                dict(
                    size=size,
                    sets=sets,
                    status=status,
                    governing=governing,
                    fault_ka=fault_capacity,
                    failures=failures,
                    unknown=unknown,
                    unpriced=unpriced,
                    cost=component,
                    sections=readings,
                )
            )
    priced = sorted(
        (r for r in result if r["status"] == "feasible_priced"),
        key=lambda r: (
            r["cost"]["provided_direct_usd"],
            r["sets"],
            cable_names.index(r["size"]),
        ),
    )
    feasible = [r for r in result if r["status"].startswith("feasible")]
    minimum = min(
        feasible, key=lambda r: (r["sets"], cable_names.index(r["size"])), default=None
    )
    choice = lambda r: dict(size=r["size"], sets=r["sets"]) if r else None
    return dict(
        exemptions=exfacts,
        minimum_sets_then_declared_size=choice(minimum),
        cheapest_provided_direct=choice(priced[0]) if priced else None,
        counts={
            k: sum(r["status"] == k for r in result)
            for k in (
                "feasible_priced",
                "feasible_unpriced",
                "infeasible",
                "indeterminate",
            )
        },
        cost_scope="Declared cable, pulling, and segment tariff components only.",
        candidates=result,
    )


def read_request():
    inp = sys.stdin.buffer.read(512 * 1024 + 1)
    if len(inp) > 512 * 1024:
        raise Missing("input exceeds 512 KiB")
    req = json.loads(inp)
    if "rules_path" in req:
        root = Path.cwd().resolve()
        file = (root / req["rules_path"]).resolve()
        if (
            not file.is_relative_to(root)
            or file.suffix.lower() != ".json"
            or file.stat().st_size > 2 * 1024**2
        ):
            raise Missing("rules_path must be a workspace JSON file of at most 2 MiB")
        with file.open("rb") as f:
            req = json.load(f)
    return req


def summary(result):
    """Bounded CLI view; run_plan/--full expose every governing condition."""
    by_status = {}
    for row in result["candidates"]:
        bucket = by_status.setdefault(row["status"], [])
        if len(bucket) < 8:
            bucket.append(
                dict(
                    size=row["size"],
                    sets=row["sets"],
                    governing=row["governing"],
                    provided_direct_usd=(row["cost"] or {}).get("provided_direct_usd"),
                    failures=row["failures"][:2],
                    unknown=row["unknown"][:2],
                    unpriced=row["unpriced"][:2],
                )
            )
    return {
        **{k: v for k, v in result.items() if k != "candidates"},
        "examples": by_status,
    }


if __name__ == "__main__":
    try:
        req = read_request()
        result = run_plan(req)
        print(
            json.dumps(
                result
                if "--full" in sys.argv or req.get("view") == "full"
                else summary(result),
                ensure_ascii=True,
                allow_nan=False,
            )
        )
    except (
        KeyError,
        IndexError,
        ValueError,
        TypeError,
        OSError,
        OverflowError,
        RecursionError,
    ) as exc:
        print(
            json.dumps(
                {"status": "invalid_or_unverified_input", "detail": str(exc)[:250]}
            )
        )
