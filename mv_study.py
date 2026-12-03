"""Source-driven route, pull and cost audit for civil/electrical study workbooks.

stdin: {"path":"output/package.zip","workbook":"study.xlsx","rules":{...}}
The checker reads submission files and explicitly supplied project parameters.
"""

from __future__ import annotations

import ast
import json
import math
import re
import sys
import zipfile
from collections import Counter, defaultdict
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path

COSTS = ("labor_usd", "equipment_usd", "material_usd", "subcontract_usd")
ROLLUP = (
    "direct_cost_usd",
    "jooh_usd",
    "hooh_usd",
    "profit_usd",
    "bond_usd",
    "escalation_usd",
    "contract_cost_usd",
    "contingency_usd",
    "sioh_usd",
    "total_project_cost_usd",
    "cost_per_lf_usd",
)


class Unknown(ValueError):
    """Evidence is missing, ambiguous, or outside the supported formats."""


class Circular(Unknown):
    """Formula evaluation returned to this cell before its value was computed."""


def number(v):
    if isinstance(v, bool) or v is None or v == "":
        raise Unknown("missing numeric value")
    try:
        value = float(v)
    except (ValueError, TypeError) as exc:
        raise Unknown("expected numeric value") from exc
    if not math.isfinite(value):
        raise Unknown("value is not finite")
    return value


def polyline(value):
    if not isinstance(value, str):
        raise Unknown("expected semicolon-separated x,y coordinates in feet")
    try:
        pts = [
            tuple(number(n) for n in pair.split(","))
            for pair in value.strip("; ").split(";")
        ]
    except ValueError as exc:
        raise Unknown("invalid polyline coordinates") from exc
    if len(pts) < 2 or any(len(p) != 2 for p in pts):
        raise Unknown("a polyline needs at least two x,y pairs")
    return pts


def chain_length(points):
    return sum(math.dist(a, b) for a, b in zip(points, points[1:]))


def station(points, xy, tolerance=1.0):
    """Return travel distance to a structure projected onto its route."""
    offset, candidates = 0.0, []
    for a, b in zip(points, points[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = math.hypot(dx, dy)
        if length == 0:
            continue
        t = max(0.0, min(1.0, ((xy[0] - a[0]) * dx + (xy[1] - a[1]) * dy) / length**2))
        dist = math.dist(xy, (a[0] + t * dx, a[1] + t * dy))
        candidates.append((dist, offset + t * length))
        offset += length
    if not candidates:
        raise Unknown("route has no length")
    dist, at = min(candidates)
    if dist > tolerance:
        raise ValueError(f"structure is {dist:.2f} ft off route")
    if any(abs(d - dist) < 1e-7 and abs(s - at) > tolerance for d, s in candidates):
        raise Unknown("structure projects to multiple route stations")
    return at


def bend_angles(points, start, end):
    """Return (station relative to pull start, angle radians) strictly inside the pull."""
    angles, pos = [], 0.0
    for a, b, c in zip(points, points[1:], points[2:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        ex, ey = c[0] - b[0], c[1] - b[1]
        left, right = math.hypot(dx, dy), math.hypot(ex, ey)
        pos += left
        if left and right and start + 1e-6 < pos < end - 1e-6:
            cos = max(-1.0, min(1.0, (dx * ex + dy * ey) / (left * right)))
            angle = math.acos(cos)
            if angle > 1e-7:
                angles.append((pos - start, angle))
    return angles


def pull_force(length_ft, bends, spec):
    """Level straight friction + capstan bend model; sidewall in lb/ft."""
    weight, mu, radius = (
        number(spec[k]) for k in ("weight_lb_per_ft", "friction", "bend_radius_in")
    )
    if min(weight, radius) <= 0 or mu < 0:
        raise Unknown("weight and radius must be positive, friction nonnegative")
    entry_angle = math.radians(number(spec.get("start_bend_deg", 0)))
    exit_angle = math.radians(number(spec.get("end_bend_deg", 0)))
    turns = [(0.0, entry_angle), *bends, (length_ft, exit_angle)]
    tension, pressure, last = number(spec.get("start_tension_lb", 0)), 0.0, 0.0
    for position, angle in turns:
        tension += weight * mu * (position - last)
        if angle:
            tension *= math.exp(mu * angle)
            pressure = max(pressure, tension / (radius / 12))
        last = position
    return tension, pressure


def cable_formation(spec):
    """Return the weight and sidewall multipliers for the stated arrangement."""
    mode = spec.get("formation")
    if mode == "single":
        if number(spec["cable_count"]) != 1:
            raise Unknown("single-cable formation requires one cable")
        return 1.0, 1.0
    if mode == "explicit":
        wc, sw = number(spec["weight_factor"]), number(spec["sidewall_factor"])
        if min(wc, sw) <= 0:
            raise Unknown("explicit factors must be positive")
        return wc, sw
    if number(spec["cable_count"]) != 3:
        raise Unknown("triangular/cradled model requires three cables")
    inside, od = number(spec["conduit_id_in"]), number(spec["cable_od_in"])
    if od <= 0 or inside <= 2 * od:
        raise Unknown("conduit is too small for three cables")
    ratio_sq = (od / (inside - od)) ** 2
    if mode == "by_ratio":
        mode = ("triangular" if inside / od < number(spec["triangular_below_ratio"])
                else "cradled")
    if mode == "triangular":
        wc = 1 / math.sqrt(1 - ratio_sq)
        return wc, wc / 2
    if mode == "cradled":
        wc = 1 + 4 * ratio_sq / 3
        return wc, (3 * wc - 2) / 3
    raise Unknown("declare the project cable formation or explicit factors")


def section_pull(spec):
    """Evaluate ordered straights and bends, including signed elevation changes.

    A straight's length_ft is its actual (sloping) length; rise_ft is signed in
    the declared from-to direction. Bend radius_in is the governing local radius.
    """
    elems = spec.get("elements")
    if not isinstance(elems, list) or not 1 <= len(elems) <= 300:
        raise Unknown("section pull requires an ordered list of 1 to 300 elements")
    feed = number(spec["feed_tension_lb"])
    if feed < 0:
        raise Unknown("feed tension cannot be negative")
    def simulate(reverse):
        force = peak = feed
        swbp = length = horizontal = 0.
        for elem in (reversed(elems) if reverse else elems):
            if not isinstance(elem, dict):
                raise Unknown("invalid pull element")
            params = {**spec, **elem}
            wc, sw = cable_formation(params)
            mu = number(params["friction"])
            weight = number(params["weight_each_lb_per_ft"]) * number(params["cable_count"])
            if mu < 0 or weight <= 0:
                raise Unknown("invalid cable weight or friction")
            if elem["kind"] == "straight":
                run = number(elem["length_ft"])
                rise = number(elem.get("rise_ft", 0)) * (-1 if reverse else 1)
                if run < 0 or abs(rise) > run:
                    raise Unknown("straight length must cover its vertical rise")
                span = math.sqrt(max(0., run * run - rise * rise))
                # Weight normal to an inclined run and signed gravitational lift.
                force = max(0., force + weight * (wc * mu * span + rise))
                length += run
                horizontal += span
            elif elem["kind"] == "bend":
                angle = number(elem["angle_deg"])
                radius = number(params["radius_in"]) / 12
                if angle < 0 or radius <= 0:
                    raise Unknown("invalid bend radius/angle")
                force *= math.exp(wc * mu * math.radians(angle))
                if angle:
                    swbp = max(swbp, sw * force / radius)
            else:
                raise Unknown("unrecognized pull element")
            peak = max(peak, force)
        return dict(direction="reverse" if reverse else "forward", max_tension_lb=peak,
                    exit_tension_lb=force, max_sidewall_lb_per_ft=swbp, length_ft=length,
                    plan_ft=horizontal)
    candidates = [simulate(False)]
    if spec.get("both_directions", True):
        candidates.append(simulate(True))
    return min(candidates, key=lambda c: (c["max_tension_lb"], c["max_sidewall_lb_per_ft"]))


def takeoff_quantity(row, length, item, rule, ev):
    """Geometry in project feet; profile dimensions in inches, 27 ft? per yd?."""
    basis = rule["basis"]
    count = 1
    if rule.get("allocate_shared"):
        shared = str(raw(row, "shared_with") or "").strip()
        others = {
            s.strip()
            for s in shared.split(",")
            if s.strip().lower() not in ("", "none", "n/a", "-") and s.strip() != item
        }
        count += len(others)
    if basis == "route_ft":
        qty = length
    elif basis == "duct_ft":
        qty = length * value(row, "duct_rows", ev) * value(row, "duct_cols", ev)
    elif basis == "spacing_ea":
        spacing = number(rule["spacing_ft"])
        qty = math.floor(length / spacing + 1e-9) + int(rule.get("include_end", True))
        if rule.get("per_duct"):
            qty *= value(row, "duct_rows", ev) * value(row, "duct_cols", ev)
    elif basis == "excavation_cy" and {"width_ft", "depth_ft"} <= rule.keys():
        qty = length * number(rule["width_ft"]) * number(rule["depth_ft"]) / 27
    elif basis in ("excavation_cy", "concrete_cy", "envelope_cy"):
        nrow, ncol = (value(row, k, ev) for k in ("duct_rows", "duct_cols"))
        size = value(row, "duct_size_in", ev)
        sizes = {float(k): number(v) for k, v in rule["od_in_by_size"].items()}
        od = sizes[size]
        gap = number(rule["spacing_in"])
        face = number(rule.get("enclosure_face_in", 0))
        width = (ncol * od + (ncol - 1) * gap + 2 * face) / 12
        height = (nrow * od + (nrow - 1) * gap + 2 * face) / 12
        if basis == "concrete_cy":
            area = width * height - nrow * ncol * math.pi * (od / 24) ** 2
        elif basis == "envelope_cy":
            area = width * height
        else:
            bottom = width + 2 * number(rule["working_clearance_in"]) / 12
            depth = (
                height + (value(row, "cover_in", ev) + number(rule["bedding_in"])) / 12
            )
            if str(
                raw(row, "protective_system")
            ).lower() == "slope" and depth >= number(rule["sloping_from_ft"]):
                bottom += depth * value(row, "slope_h_per_v", ev)
            area = bottom * depth
        qty = length * area / 27
    else:
        raise Unknown("unknown takeoff basis " + str(basis))
    return qty * number(rule.get("factor", 1)) / count


def rollup(direct, rates, length, sioh_on_contingency=True):
    jooh = direct * rates["jooh_pct"] / 100
    hooh = (direct + jooh) * rates["hooh_pct"] / 100
    profit = (direct + jooh + hooh) * rates["profit_pct"] / 100
    net = direct + jooh + hooh + profit
    bond = net * rates["bond_rate_pct"] / 100
    escalation = (net + bond) * (rates["escalation_factor"] - 1)
    contract = net + bond + escalation
    contingency = contract * rates["contingency_pct"] / 100
    sioh = (
        (contract + (contingency if sioh_on_contingency else 0))
        * rates["sioh_pct"]
        / 100
    )
    total = contract + contingency + sioh
    return dict(
        zip(
            ROLLUP,
            (
                direct,
                jooh,
                hooh,
                profit,
                bond,
                escalation,
                contract,
                contingency,
                sioh,
                total,
                total / length,
            ),
        )
    )


class Cells(list):
    def __init__(self, values, columns):
        super().__init__(values)
        self.columns = columns


class ExcelValues:
    """Small non-executing Excel arithmetic reader. Unsupported formulas remain unverified."""

    def __init__(self, book, overrides=None):
        self.book, self.overrides = book, overrides or {}
        self.cache = {}
        self.stack = set()

    def ref(self, current, text):
        from openpyxl.utils.cell import range_boundaries

        text = text.replace("$", "")
        sheet, _, address = text.rpartition("!")
        sheet = sheet.strip("'").replace("''", "'") if sheet else current
        columns = re.fullmatch(r"([A-Za-z]{1,3}):([A-Za-z]{1,3})", address)
        if columns and sheet in self.book.sheetnames:
            # Rows after the used range have no values in this workbook. Keep
            # row 1 so matched ranges in SUMIFS retain their original alignment.
            last = self.book[sheet].max_row
            address = f"{columns[1]}1:{columns[2]}{last}"
        if sheet not in self.book.sheetnames or not re.fullmatch(
            r"[A-Za-z]{1,3}[1-9][0-9]*(?::[A-Za-z]{1,3}[1-9][0-9]*)?", address
        ):
            raise Unknown("unsupported cell reference")
        if ":" not in address:
            return self.value(sheet, address)
        lo, rlo, hi, rhi = range_boundaries(address)
        if (hi - lo + 1) * (rhi - rlo + 1) > 10000:
            raise Unknown("formula range exceeds inspection limit")
        return Cells(
            (
                self.value(sheet, cell.coordinate)
                for row in self.book[sheet].iter_rows(
                    min_row=rlo, max_row=rhi, min_col=lo, max_col=hi
                )
                for cell in row
            ),
            hi - lo + 1,
        )

    def value(self, sheet, address):
        key = (sheet, address)
        if key in self.overrides:
            return self.overrides[key]
        if key in self.cache:
            return self.cache[key]
        if key in self.stack:
            raise Circular(f"{sheet}!{address}")
        if len(self.stack) > 50:
            raise Unknown("formula reference chain exceeds 50 cells")
        raw = self.book[sheet][address].value
        if not isinstance(raw, str) or not raw.startswith("="):
            return raw
        self.stack.add(key)
        try:
            val = self.formula(sheet, raw)
            self.cache[key] = val
            return val
        finally:
            self.stack.remove(key)

    def formula(self, sheet, raw):
        from openpyxl.formula import Tokenizer

        pieces = []
        if len(raw) > 8192:
            raise Unknown("formula too long")
        supported = {
            "SUM",
            "SUMIFS",
            "IF",
            "MIN",
            "MAX",
            "ABS",
            "ROUND",
            "INDEX",
            "MATCH",
            "VLOOKUP",
        }
        for tok in Tokenizer(raw).items:
            t, v, sub = tok.type, tok.value, tok.subtype
            if t == "WSPACE":
                continue
            if t == "OPERAND" and sub == "RANGE":
                pieces.append(f"REF({v!r})")
            elif t == "OPERAND" and sub == "NUMBER":
                pieces.append(repr(number(v)))
            elif t == "OPERAND" and sub == "LOGICAL" and v.upper() in ("TRUE", "FALSE"):
                pieces.append("True" if v.upper() == "TRUE" else "False")
            elif t == "OPERAND" and sub == "TEXT":
                pieces.append(repr(v[1:-1].replace('""', '"')))
            elif t == "FUNC" and sub == "OPEN" and v[:-1].upper() in supported:
                pieces.append(v.upper())
            elif t in ("FUNC", "PAREN") and sub == "CLOSE":
                pieces.append(")")
            elif t == "PAREN" and sub == "OPEN":
                pieces.append("(")
            elif t == "SEP" and sub == "ARG":
                pieces.append(",")
            elif t.startswith("OPERATOR") and v in (
                "+",
                "-",
                "*",
                "/",
                "=",
                "<>",
                "<",
                ">",
                "<=",
                ">=",
                "%",
            ):
                pieces.append({"=": "==", "<>": "!=", "%": "/100"}.get(v, v))
            else:
                raise Unknown("unsupported Excel formula operation")
        try:
            tree = ast.parse("".join(pieces), mode="eval")
        except (SyntaxError, RecursionError) as exc:
            raise Unknown("unreadable Excel formula") from exc
        if len(list(ast.walk(tree))) > 300:
            raise Unknown("formula too complex")

        def calc(n):
            if isinstance(n, ast.Constant):
                return n.value
            if isinstance(n, ast.UnaryOp):
                v = number(calc(n.operand))
                return -v if isinstance(n.op, ast.USub) else v
            if isinstance(n, ast.BinOp):
                a, b = (number(calc(c)) for c in (n.left, n.right))
                if isinstance(n.op, ast.Add):
                    return a + b
                if isinstance(n.op, ast.Sub):
                    return a - b
                if isinstance(n.op, ast.Mult):
                    return a * b
                if isinstance(n.op, ast.Div):
                    return a / b
            if isinstance(n, ast.Compare) and len(n.ops) == 1:
                a, b = calc(n.left), calc(n.comparators[0])
                import operator

                return {
                    ast.Eq: operator.eq,
                    ast.NotEq: operator.ne,
                    ast.Lt: operator.lt,
                    ast.LtE: operator.le,
                    ast.Gt: operator.gt,
                    ast.GtE: operator.ge,
                }[type(n.ops[0])](a, b)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
                f = n.func.id
                if f == "IF" and len(n.args) == 3:
                    return calc(n.args[1] if calc(n.args[0]) else n.args[2])
                args = [calc(arg) for arg in n.args]
                if f == "REF":
                    return self.ref(sheet, args[0])
                if f == "MATCH" and len(args) == 3:
                    target, values, match = args
                    if match != 0 or not isinstance(values, Cells):
                        raise Unknown("MATCH requires exact lookup")
                    for pos, cell in enumerate(values, 1):
                        if cell == target or (
                            isinstance(cell, str)
                            and isinstance(target, str)
                            and cell.casefold() == target.casefold()
                        ):
                            return pos
                    raise Unknown("MATCH lookup missing")
                if f == "INDEX" and len(args) in (2, 3) and isinstance(args[0], Cells):
                    cells = args[0]
                    row = int(args[1])
                    col = int(args[2]) if len(args) == 3 else 1
                    if (
                        row <= 0
                        or not 1 <= col <= cells.columns
                        or (row - 1) * cells.columns + col > len(cells)
                    ):
                        raise Unknown("INDEX outside range")
                    return cells[(row - 1) * cells.columns + col - 1]
                if f == "VLOOKUP" and len(args) == 4:
                    key, cells, col, approx = args
                    if (
                        approx
                        or not isinstance(cells, Cells)
                        or not 1 <= int(col) <= cells.columns
                    ):
                        raise Unknown("VLOOKUP requires exact lookup")
                    for i in range(0, len(cells), cells.columns):
                        if cells[i] == key or (
                            isinstance(cells[i], str)
                            and isinstance(key, str)
                            and cells[i].casefold() == key.casefold()
                        ):
                            return cells[i + int(col) - 1]
                    raise Unknown("VLOOKUP lookup missing")
                if (
                    f == "SUMIFS"
                    and len(args) >= 3
                    and len(args) % 2
                    and isinstance(args[0], list)
                ):
                    if any(
                        not isinstance(r, list) or len(r) != len(args[0])
                        for r in args[1::2]
                    ):
                        raise Unknown("SUMIFS incompatible ranges")
                    if any(
                        isinstance(v, str) and re.search(r"[?*<>=]", v)
                        for v in args[2::2]
                    ):
                        raise Unknown("SUMIFS expression criteria unsupported")
                    return sum(
                        number(x)
                        for i, x in enumerate(args[0])
                        if x is not None
                        and all(
                            str(r[i]).casefold() == str(v).casefold()
                            for r, v in zip(args[1::2], args[2::2])
                        )
                    )
                vals = [
                    number(x)
                    for group in args
                    for x in (group if isinstance(group, list) else [group])
                    if x is not None and not isinstance(x, str)
                ]
                if f == "SUM":
                    return sum(vals)
                if f == "MIN":
                    return min(vals)
                if f == "MAX":
                    return max(vals)
                if f == "ABS":
                    return abs(number(args[0]))
                if f == "ROUND":
                    from decimal import ROUND_HALF_UP, Decimal

                    return float(
                        Decimal(str(args[0])).quantize(
                            Decimal(1).scaleb(-int(args[1])), rounding=ROUND_HALF_UP
                        )
                    )
            raise Unknown("unsupported formula structure")

        return calc(tree.body)


class Report:
    def __init__(self):
        self.checks = 0
        self.counts = Counter()
        self.issues = []
        self.skips = Counter()

    def check(self, key, item, expected, actual, rel=0, abs_tol=0):
        self.checks += 1
        if isinstance(expected, (int, float)) and not isinstance(expected, bool):
            try:
                good = math.isclose(
                    number(actual), expected, rel_tol=rel, abs_tol=abs_tol
                )
            except ValueError:
                good = False
        else:
            good = actual == expected
        if not good:
            self.counts[key] += 1
            if self.counts[key] <= 4 and len(self.issues) < 150:
                self.issues.append(
                    dict(
                        check=key,
                        item=str(item)[:180],
                        expected=expected,
                        observed=actual,
                    )
                )

    def skip(self, key):
        self.skips[str(key)[:150]] += 1

    def result(self):
        return dict(
            status="failed"
            if self.counts
            else "unverified"
            if self.skips
            else "passed",
            checks=self.checks,
            issue_counts=self.counts,
            issues=self.issues,
            unverified=self.skips,
        )


class Table:
    def __init__(self, sheet):
        self.sheet = sheet.title
        self.rows = []
        headers = [str(c.value or "").strip() for c in sheet[1]]
        if len(set(k for k in headers if k)) != len([k for k in headers if k]):
            raise Unknown(f"duplicate {self.sheet} headers")
        for cells in sheet.iter_rows(min_row=2):
            if any(c.value is not None for c in cells):
                self.rows.append({k: c for k, c in zip(headers, cells) if k})

    def __iter__(self):
        return iter(self.rows)


def raw(row, key):
    if key not in row:
        raise Unknown(f"missing column {key}")
    return row[key].value


def value(row, key, ev):
    if key not in row:
        raise Unknown(f"missing column {key}")
    c = row[key]
    return number(ev.value(c.parent.title, c.coordinate))


def pct(row, key, ev):
    return value(row, key, ev) * (100 if "%" in row[key].number_format else 1)


@contextmanager
def open_study(path, member):
    from openpyxl import load_workbook

    if not path.is_file() or path.stat().st_size > 64 * 1024**2:
        raise Unknown("missing workbook/ZIP or exceeds 64 MiB")
    with zipfile.ZipFile(path) as outer:
        if (
            len(outer.infolist()) > 4096
            or sum(i.file_size for i in outer.infolist()) > 128 * 1024**2
        ):
            raise Unknown("archive exceeds inspection limits")
        if path.suffix.lower() == ".zip":
            candidates = [i for i in outer.namelist() if i.lower().endswith(".xlsx")]
            if member not in candidates and not (
                member is None and len(candidates) == 1
            ):
                raise Unknown(
                    "expected named workbook or exactly one workbook in package"
                )
            data = BytesIO(outer.read(member or candidates[0]))
            with zipfile.ZipFile(data) as inner:
                if sum(i.file_size for i in inner.infolist()) > 64 * 1024**2:
                    raise Unknown("workbook exceeds inspection limits")
            data.seek(0)
        else:
            data = path
        book = load_workbook(data, data_only=False, read_only=False, keep_links=False)
        try:
            yield book
        finally:
            book.close()


def workspace_path(root, name):
    if not isinstance(name, str) or not name:
        raise Unknown("expected a task workspace path")
    candidate = (root / name).resolve()
    if not candidate.is_relative_to(root.resolve()):
        raise Unknown("path outside task directory")
    return candidate


def spatial_features(rule, workspace):
    """Read only selected drawing entities or declared plan polygons in feet."""
    from shapely.geometry import LineString, Point, Polygon

    features = []
    if "polygons_ft" in rule:
        for i, coords in enumerate(rule["polygons_ft"]):
            geom = Polygon(coords)
            if not geom.is_valid:
                raise Unknown("invalid source polygon")
            features.append((f"polygon {i + 1}", geom))
    if "dxf" in rule:
        import ezdxf
        from ezdxf import path as dpath

        filename = workspace_path(workspace, rule["dxf"])
        if filename.suffix.lower() != ".dxf" or filename.stat().st_size > 64 * 1024**2:
            raise Unknown("invalid or oversized drawing")
        drawing = ezdxf.readfile(filename)
        if "drawing_units_to_ft" in rule:
            factor = number(rule["drawing_units_to_ft"])
        elif drawing.units:
            from ezdxf.units import FT, conversion_factor

            factor = conversion_factor(drawing.units, FT)
        else:
            raise Unknown("drawing units unspecified; supply drawing_units_to_ft")
        layers = set(rule.get("layers", []))
        handles = set(rule.get("handles", []))
        if not layers and not handles:
            raise Unknown("select drawing layers or entity handles")
        types = set(
            rule.get(
                "entity_types", ["LWPOLYLINE", "POLYLINE", "CIRCLE", "LINE", "ARC"]
            )
        )
        for e in drawing.modelspace():
            if (
                e.dxftype() not in types
                or (layers and e.dxf.layer not in layers)
                or (handles and e.dxf.handle not in handles)
            ):
                continue
            if e.dxftype() == "CIRCLE":
                c = e.dxf.center
                geom = Point(c.x * factor, c.y * factor).buffer(
                    e.dxf.radius * factor, quad_segs=64
                )
            elif e.dxftype() == "POINT":
                c = e.dxf.location
                geom = Point(c.x * factor, c.y * factor)
            else:
                shape = dpath.make_path(e)
                pts = [
                    (q.x * factor, q.y * factor)
                    for q in shape.flattening(0.025 / factor)
                ]
                geom = Polygon(pts) if shape.is_closed else LineString(pts)
            if not geom.is_valid:
                raise Unknown("invalid geometry in selected DXF features")
            features.append((f"{e.dxf.layer}/{e.dxf.handle}", geom))
    if not features:
        raise Unknown("no drawing features selected")
    return features


def audit_spatial(rep, item, segs, ev, rule, features):
    from shapely.geometry import LineString

    name = str(rule.get("name", "zone"))
    for s in segs:
        method = str(raw(s, "method"))
        if "methods" in rule and method not in rule["methods"]:
            continue
        line = LineString(polyline(raw(s, "route")))
        for label, g0 in features:
            g = g0.buffer(number(rule["setback_ft"])) if rule.get("setback_ft") else g0
            # Touching a boundary at a segment endpoint is allowed; crossing
            # it or occupying a prohibited area is a separate construction act.
            overlap = line.intersection(g)
            if overlap.is_empty or not (
                line.crosses(g)
                or line.within(g)
                or (
                    overlap.length > number(rule.get("tolerance_ft", 0.05))
                    and not line.touches(g)
                )
            ):
                continue
            location = f"{item}/segment {raw(s, 'seg_no')}/{label}"
            if "allowed_methods" in rule:
                rep.check(
                    "drawing_method." + name,
                    location,
                    True,
                    method in rule["allowed_methods"],
                )
                if (
                    method not in rule["allowed_methods"]
                    and rep.issues
                    and rep.issues[-1]["item"] == location
                ):
                    rep.issues[-1].update(
                        expected=rule["allowed_methods"], observed=method
                    )
            if "min_cover_in" in rule:
                limit = number(rule["min_cover_in"])
                cover = value(s, "cover_in", ev)
                if cover < limit:
                    rep.check("drawing_cover_in." + name, location, limit, cover)
                else:
                    rep.check("drawing_cover_in." + name, location, True, True)


def audit(book, rules, workspace=None):
    tab = {
        s: Table(book[s])
        for s in (
            "Items",
            "Alternatives",
            "Segments",
            "Pulls",
            "Structures",
            "Takeoff",
            "Markups",
            "LaborRates",
        )
        if s in book.sheetnames
    }
    rep = Report()
    missing = sorted(
        set(
            (
                "Items",
                "Alternatives",
                "Segments",
                "Pulls",
                "Structures",
                "Takeoff",
                "Markups",
                "LaborRates",
            )
        )
        - set(tab)
    )
    if missing:
        rep.skip("missing sheets: " + ", ".join(missing))
        return rep.result()
    ev = ExcelValues(book)
    cycles = set()
    for sheet, fields in (("Alternatives", ROLLUP), ("LaborRates", ("loaded_rate_usd",))):
        for record in tab[sheet]:
            for field in fields:
                cell = record.get(field)
                if cell is None or cell.data_type != "f":
                    continue
                try:
                    ev.value(sheet, cell.coordinate)
                except Circular as error:
                    cycles.add(str(error))
                except (ArithmeticError, ValueError, KeyError, TypeError):
                    # The field-level audit below records other unsupported formulas.
                    pass
    for address in sorted(cycles):
        rep.check("formula.circular_reference", address, "acyclic formula", "cycle")

    def group(sheet, *keys):
        out = defaultdict(list)
        for r in tab[sheet]:
            out[tuple(str(raw(r, k)).strip() for k in keys)].append(r)
        return out

    parts = group("Segments", "item_id")
    structures = group("Structures", "item_id")
    pulls = group("Pulls", "item_id")
    alts = group("Alternatives", "item_id")
    take = group("Takeoff", "item_id", "type")
    rate_rows = {str(raw(r, "parameter")).strip(): r for r in tab["Markups"]}
    keys = (
        "jooh_pct",
        "hooh_pct",
        "profit_pct",
        "bond_rate_pct",
        "escalation_factor",
        "contingency_pct",
        "sioh_pct",
    )
    try:
        rates = {
            k: (
                pct(rate_rows[k], "value", ev)
                if k.endswith("_pct")
                else value(rate_rows[k], "value", ev)
            )
            for k in keys
        }
    except (ArithmeticError, KeyError, ValueError) as exc:
        rates = {}
        rep.skip("markup inputs: " + str(exc))
    for k, v in rules.get("markups", {}).items():
        if k in rates:
            rep.check(
                "document_markup",
                k,
                number(v),
                rates[k],
                abs_tol=0.02 if k.endswith("_pct") else 0.0001,
            )
    for r in tab["LaborRates"]:
        try:
            item = raw(r, "class")
            amount = value(r, "base_usd", ev) * (
                1 + pct(r, "burden_pct", ev) / 100
            ) + value(r, "fringe_usd", ev)
            rep.check(
                "labor_live", item, True, str(raw(r, "loaded_rate_usd")).startswith("=")
            )
            rep.check(
                "labor_loaded_rate",
                item,
                amount,
                value(r, "loaded_rate_usd", ev),
                0.02,
                0.01,
            )
        except (ArithmeticError, ValueError, KeyError) as exc:
            rep.skip("labor: " + str(exc))
    prepared = []
    for rule in rules.get("spatial", []):
        try:
            prepared.append(
                (rule, spatial_features(rule, Path(workspace or Path.cwd())))
            )
        except (OSError, ValueError, KeyError, TypeError, ImportError) as exc:
            rep.skip("drawing: " + str(exc))
    expected_items = rules.get("items", {})
    actual_items = [str(raw(r, "item_id")).strip() for r in tab["Items"]]
    rep.check("contains_items", "Items", True, bool(actual_items))
    rep.check("unique_items", "Items", len(set(actual_items)), len(actual_items))
    for required in expected_items:
        rep.check("required_item", required, True, required in actual_items)
    for item_row in tab["Items"]:
        item = str(raw(item_row, "item_id")).strip()
        rec = str(raw(item_row, "recommended_type")).strip()
        try:
            criteria = expected_items.get(item, {})
            item_alts = alts.get((item,), [])
            if "design_current_a" in criteria:
                rep.check(
                    "design_current_a",
                    item,
                    number(criteria["design_current_a"]),
                    value(item_row, "design_current_a", ev),
                    0.03,
                    0.05,
                )
            if "evaluated_types" in criteria:
                rep.check(
                    "evaluated_types",
                    item,
                    sorted(criteria["evaluated_types"]),
                    sorted(str(raw(r, "type")) for r in item_alts),
                )
            if criteria.get("ampacity_conditions"):
                capacities = []
                for cond in criteria["ampacity_conditions"]:
                    if "exclude_if_fraction_at_most" in cond and number(
                        cond["route_fraction"]
                    ) <= number(cond["exclude_if_fraction_at_most"]):
                        continue
                    capacities.append(
                        number(cond["table_ampacity_a"])
                        * math.prod(number(v) for v in cond.get("factors", []))
                    )
                if capacities:
                    ampacity = min(capacities)
                    rep.check(
                        "governing_ampacity_per_set_a",
                        item,
                        ampacity,
                        value(item_row, "ampacity_per_set_a", ev),
                        0.03,
                        0.05,
                    )
                else:
                    rep.skip("ampacity: no included route conditions")
            selections = [
                str(raw(r, "type")).strip()
                for r in item_alts
                if str(raw(r, "recommended")).upper() == "Y"
            ]
            rep.check("recommended_choice", item, [rec], selections)
            available = []
            for r in item_alts:
                typ = str(raw(r, "type")).strip()
                id_ = item + "/" + typ
                try:
                    if str(raw(r, "admissible")).strip().upper() == "Y":
                        if typ == rec:
                            rep.check("recommended_admissible", id_, True, True)
                    elif typ == rec:
                        rep.check("recommended_admissible", id_, True, False)
                    lines = take.get((item, typ), [])
                    if (
                        not lines
                        and str(raw(r, "admissible")).upper() == "N"
                        and not raw(r, "length_ft")
                    ):
                        continue
                    for k in ("labor_mh", *COSTS):
                        total = sum(
                            value(l, k, ev)
                            for l in lines
                            if raw(l, k) not in (None, "")
                        )
                        rep.check(
                            "takeoff_sum." + k, id_, total, value(r, k, ev), 0.02, 0.01
                        )
                    direct = sum(value(r, k, ev) for k in COSTS)
                    length = value(r, "length_ft", ev)
                    for k in ROLLUP:
                        rep.check(
                            "live_formula." + k,
                            id_,
                            True,
                            str(raw(r, k)).startswith("="),
                        )
                    if rates and length > 0:
                        amounts = rollup(
                            direct,
                            rates,
                            length,
                            rules.get("sioh_on_contingency", True),
                        )
                        for k, amount in amounts.items():
                            rep.check(
                                "cost_cascade." + k,
                                id_,
                                amount,
                                value(r, k, ev),
                                0.02,
                                0.02,
                            )
                        # Perturb the source markup cell in memory. Merely containing an
                        # '=' formula does not guarantee it tracks the project's rates.
                        key = "contingency_pct"
                        c = rate_rows[key]["value"]
                        d = number(ev.value(c.parent.title, c.coordinate))
                        change = 0.01 if "%" in c.number_format else 1
                        scenario = ExcelValues(
                            book, {(c.parent.title, c.coordinate): d + change}
                        )
                        expected = rollup(
                            direct,
                            {**rates, key: rates[key] + 1},
                            length,
                            rules.get("sioh_on_contingency", True),
                        )
                        observed_delta = value(
                            r, "total_project_cost_usd", scenario
                        ) - value(r, "total_project_cost_usd", ev)
                        rep.check(
                            "markup_input_sensitivity",
                            id_,
                            expected["total_project_cost_usd"]
                            - amounts["total_project_cost_usd"],
                            observed_delta,
                            0.02,
                            0.05,
                        )
                        if typ == rec:
                            rep.check(
                                "item_total",
                                item,
                                amounts["total_project_cost_usd"],
                                value(item_row, "total_project_cost_usd", ev),
                                0.03,
                                0.02,
                            )
                        if str(raw(r, "admissible")).upper() == "Y":
                            available.append((typ, amounts["total_project_cost_usd"]))
                except (ArithmeticError, ValueError, KeyError, TypeError) as exc:
                    rep.skip("alternative: " + str(exc))
            if available and any(t == rec for t, v in available):
                best = min(v for t, v in available)
                chosen = next(v for t, v in available if t == rec)
                rep.check(
                    "lowest_permitted_cost", item, best, chosen, rel=1e-7, abs_tol=0.01
                )
            segs = sorted(parts.get((item,), []), key=lambda r: value(r, "seg_no", ev))
            for rule, features in prepared:
                if "items" not in rule or item in rule["items"]:
                    audit_spatial(rep, item, segs, ev, rule, features)
            points = []
            lengths = []
            gap = False
            for s in segs:
                pts = polyline(raw(s, "route"))
                lengths.append(chain_length(pts))
                if points:
                    distance = math.dist(points[-1], pts[0])
                    rep.check("segment_gap_ft", item, 0.0, distance, abs_tol=0.05)
                    gap |= distance > 0.05
                points.extend(pts if not points else pts[1:])
            if not points:
                rep.check("route_exists", item, True, False)
                continue
            for end, idx in (("start", 0), ("end", -1)):
                if end + "_ft" in criteria:
                    reference = criteria[end + "_ft"]
                    rep.check(
                        "route_" + end + "_distance_ft",
                        item,
                        0.0,
                        math.dist(points[idx], reference),
                        abs_tol=number(criteria.get("terminal_tolerance_ft", 0.1)),
                    )
            extra = number(rules.get("route_extra_ft", {}).get(item, 0))
            rep.check(
                "route_length_ft",
                item,
                sum(lengths) + extra,
                value(item_row, "route_length_ft", ev),
                0.03,
                0.05,
            )
            for rule in rules.get("takeoff", []):
                if "items" in rule and item not in rule["items"]:
                    continue
                selected = [
                    (r, n)
                    for r, n in zip(segs, lengths)
                    if str(raw(r, "method")) in rule["methods"]
                ]
                if not selected:
                    continue
                rule["basis"]
                expected = 0.0
                for r, n in selected:
                    expected += takeoff_quantity(r, n, item, rule, ev)
                observed = sum(
                    value(l, "quantity", ev)
                    for l in take.get((item, rec), [])
                    if str(raw(l, "code")) == rule["code"]
                    and str(raw(l, "unit")).casefold() == rule["unit"].casefold()
                )
                rep.check(
                    "geometry_takeoff." + rule["code"],
                    item,
                    expected,
                    observed,
                    0.03,
                    0.01,
                )
            if gap:
                rep.skip("pull chainage crosses a discontinuity")
                continue
            st = {"START": 0.0, "END": chain_length(points)}
            for row in structures.get((item,), []):
                sid = str(raw(row, "structure_id"))
                try:
                    st[sid] = station(
                        points, (value(row, "x_ft", ev), value(row, "y_ft", ev))
                    )
                except Unknown as exc:
                    rep.skip(str(exc))
                except ValueError as exc:
                    rep.check(
                        "structure_on_route", item + "/" + sid, "on route", str(exc)
                    )
            for row in pulls.get((item,), []):
                a, b = str(raw(row, "from_id")), str(raw(row, "to_id"))
                identity = item + "/" + str(raw(row, "pull_id"))
                if a not in st or b not in st:
                    rep.check("known_pull_endpoints", identity, True, False)
                    continue
                low, high = sorted([st[a], st[b]])
                item_spec = rules.get("pulls", {}).get(item, {})
                spec = {**item_spec, **item_spec.get("by_pull", {}).get(str(raw(row, "pull_id")), {})}
                distance = high - low
                if "elements" in spec:
                    try:
                        result = section_pull(spec)
                        rep.check("pull_sections_plan_ft", identity, distance, result["plan_ft"], .03, .05)
                        for key in ("length_ft", "max_tension_lb", "max_sidewall_lb_per_ft"):
                            rep.check("section_pull." + key, identity, result[key], value(row, key, ev), .03, .05)
                        for result_key, limit_key in (("max_tension_lb","tension_limit_lb"),
                                                     ("max_sidewall_lb_per_ft","sidewall_limit_lb_per_ft")):
                            if limit_key in spec:
                                limit = number(spec[limit_key])
                                if result[result_key] > limit:
                                    rep.check("exceeds." + limit_key, identity, limit, result[result_key])
                                else:
                                    rep.check("exceeds." + limit_key, identity, False, False)
                    except (ArithmeticError, ValueError, KeyError) as exc:
                        rep.skip("section pull: " + str(exc))
                    continue
                rise = spec.get("terminal_rise_ft", {})
                allowance = number(spec.get("extra_length_ft", 0)) + sum(
                    number(rise.get(x, 0)) for x in (a, b)
                )
                observed_length = value(row, "length_ft", ev)
                if (
                    "terminal_rise_ft" in spec
                    or "extra_length_ft" in spec
                    or observed_length <= distance * 1.03 + 0.05
                ):
                    rep.check(
                        "pull_length_ft",
                        identity,
                        distance + allowance,
                        observed_length,
                        0.03,
                        0.05,
                    )
                else:
                    rep.skip(
                        "pull length exceeds planar distance; supply rise/bend/allowances"
                    )
                if (
                    spec.get("force_model") != "planar_simple" or
                    not {"weight_lb_per_ft", "friction", "bend_radius_in"}
                    <= spec.keys()
                ):
                    continue
                turns = bend_angles(points, low, high)
                reverse = [(distance - x, y) for x, y in reversed(turns)]
                reverse_spec = {
                    **spec,
                    "start_bend_deg": spec.get("end_bend_deg", 0),
                    "end_bend_deg": spec.get("start_bend_deg", 0),
                }
                values = (
                    [pull_force(distance, turns, spec)]
                    if st[a] <= st[b]
                    else [pull_force(distance, reverse, reverse_spec)]
                )
                if spec.get("both_directions"):
                    values = [
                        pull_force(distance, turns, spec),
                        pull_force(distance, reverse, reverse_spec),
                    ]
                t, s = min(values)
                rep.check(
                    "pull_tension_lb",
                    identity,
                    t,
                    value(row, "max_tension_lb", ev),
                    0.03,
                    0.05,
                )
                rep.check(
                    "pull_sidewall_lb_per_ft",
                    identity,
                    s,
                    value(row, "max_sidewall_lb_per_ft", ev),
                    0.03,
                    0.05,
                )
                if {"conduit_id_in", "cable_od_in", "cable_count"} <= spec.keys():
                    ratio = number(spec["conduit_id_in"]) / number(spec["cable_od_in"])
                    fill = 100 * number(spec["cable_count"]) / ratio**2
                    rep.check(
                        "pull_fill_pct",
                        identity,
                        fill,
                        value(row, "fill_pct", ev),
                        0.03,
                        0.05,
                    )
        except (ArithmeticError, ValueError, KeyError, TypeError) as exc:
            rep.skip("item: " + str(exc))
    result = rep.result()
    result["observations"] = {
        "items": len(tab["Items"].rows),
        "alternatives": len(tab["Alternatives"].rows),
        "segments": len(tab["Segments"].rows),
        "takeoff_lines": len(tab["Takeoff"].rows),
    }
    return result


def main():
    inp = sys.stdin.buffer.read(65537)
    if len(inp) > 65536:
        raise Unknown("contract exceeds 64 KiB")
    req = json.loads(inp)
    root = Path.cwd().resolve()
    path = workspace_path(root, req["path"])
    rules = {}
    if "rules_path" in req:
        src = workspace_path(root, req["rules_path"])
        if src.suffix.lower() != ".json" or src.stat().st_size > 512 * 1024:
            raise Unknown("rules_path must be JSON within 512 KiB")
        saved = json.loads(src.read_bytes())
        if not isinstance(saved, dict):
            raise Unknown("rules_path must contain a rules object")
        rules.update(saved)
    inline = req.get("rules", {})
    if not isinstance(inline, dict):
        raise Unknown("rules must be a JSON object")
    rules.update(inline)
    with open_study(path, req.get("workbook")) as wb:
        return audit(wb, rules, root)


if __name__ == "__main__":
    try:
        result = main()
    except Exception as exc:
        result = {
            "status": "unverified",
            "checks": 0,
            "issues": [],
            "unverified": [str(exc)[:240]],
        }
    print(json.dumps(result, ensure_ascii=True, allow_nan=False))
