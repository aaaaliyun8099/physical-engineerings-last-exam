"""Reconcile submitted feeder size, quantity and raceway fit against cited source tables."""

import io, json, math, re, subprocess, sys
from pathlib import Path
from zipfile import ZipFile
from functools import lru_cache
from openpyxl import load_workbook


def confined(root, name):
    if not isinstance(name, str) or not name or Path(name).is_absolute():
        raise ValueError("expected workspace-relative file")
    q = (root / name).resolve()
    if q == root or root not in q.parents or not q.is_file():
        raise ValueError("file unavailable in task workspace")
    return q


def number(v):
    if isinstance(v, bool) or v is None:
        raise ValueError("missing numeric input")
    n = float(v)
    if not math.isfinite(n):
        raise ValueError("nonfinite value")
    return n


def norm(v):
    return " ".join(str(v or "").casefold().strip().split())


def key(v):
    return re.sub(r"\s*(kcmil|mcm|awg)\s*$", "", norm(v))


def enum(v):
    n = number(v)
    if n <= 0 or n != int(n):
        raise ValueError("positive whole number required")
    return int(n)


@lru_cache(maxsize=32)
def source_page(path, page, digest, mtime_and_size):
    import hashlib

    if path.stat().st_size > 40 * 1024**2:
        raise ValueError("oversized source")
    if digest and digest != hashlib.sha256(path.read_bytes()).hexdigest():
        raise ValueError("source digest mismatch")
    if path.suffix.lower() == ".txt":
        return path.read_text(encoding="utf-8").split("\f")[page - 1]
    if path.suffix.lower() != ".pdf":
        raise ValueError("use a PDF or plain-text source")
    r = subprocess.run(
        ["pdftotext", "-f", str(page), "-l", str(page), "-layout", str(path), "-"],
        capture_output=True,
        timeout=12,
    )
    if r.returncode:
        raise ValueError("source PDF page unavailable")
    return r.stdout.decode("utf-8")


def read_source(root, ref):
    p = confined(root, ref["file"])
    st = p.stat()
    return source_page(
        p, enum(ref["page"]), ref.get("sha256"), (st.st_mtime_ns, st.st_size)
    )


def cite(root, ref):
    page = read_source(root, ref)
    literal = norm(ref["quote"])
    if not literal or literal not in norm(page):
        raise ValueError("quoted source passage unavailable")
    return literal


def dimension(root, ref):
    if ref.get("unit") != "in":
        raise ValueError("inch dimensions required")
    lines = read_source(root, ref).splitlines()
    heading = ref["heading"]
    prefix = norm(ref["row_prefix"])
    if not prefix or not heading:
        raise ValueError("table row and column heading required")
    heads = [(i, s.index(heading)) for i, s in enumerate(lines) if heading in s]
    rows = [
        (i, s)
        for i, s in enumerate(lines)
        if norm(s) == prefix or norm(s).startswith(prefix + " ")
    ]
    if len(heads) != 1 or len(rows) != 1 or rows[0][0] <= heads[0][0]:
        raise ValueError(
            "table selector does not identify a unique value below the heading"
        )
    # Preserve PDF column positions and refuse nonunique candidates. Header and cells must be left-aligned.
    anchor = heads[0][1]
    row_no, line = rows[0]
    matches = [
        m
        for m in re.finditer(r"(?<!\S)[+-]?\d+(?:\.\d+)?(?=\s|$)", line)
        if abs(m.start() - anchor) <= 3
    ]
    if len(matches) != 1:
        raise ValueError("numeric value is not uniquely aligned with the named column")
    value = number(matches[0].group())
    if value <= 0:
        raise ValueError("non-positive diameter")
    return value, {
        "file": ref["file"],
        "page": ref["page"],
        "row": norm(line),
        "heading": heading,
        "value_in": value,
    }


def tables(pkg, member):
    with ZipFile(pkg) as z:
        xs = [
            n
            for n in z.namelist()
            if n.lower().endswith(".xlsx") and (not member or n == member)
        ]
        if len(xs) != 1 or z.getinfo(xs[0]).file_size > 32 * 1024**2:
            raise ValueError("supply one exact workbook member")
        raw = z.read(xs[0])
    with ZipFile(io.BytesIO(raw)) as z:
        if (
            len(z.namelist()) > 1800
            or sum(i.file_size for i in z.infolist()) > 80 * 1024**2
        ):
            raise ValueError("oversized workbook")
    # Formulas in identity/physical decisions require source inspection. Never accept before-recalculation caches here.
    w = load_workbook(io.BytesIO(raw), read_only=True, data_only=False)
    try:
        result = {}
        for n in (
            "Items",
            "Segments",
            "Takeoff",
            "Pulls",
            "Structures",
            "Alternatives",
        ):
            rows = iter(w[n].values)
            headers = [str(c or "").strip() for c in next(rows)]
            result[n] = [dict(zip(headers, v)) for v in rows if v and v[0]]
        return result, xs[0]
    finally:
        w.close()


def path_points(text):
    pts = [tuple(map(number, v.split(","))) for v in str(text).split(";") if v.strip()]
    if len(pts) < 2 or any(len(v) != 2 for v in pts):
        raise ValueError("incomplete project-foot alignment")
    return pts


def station(p, edges):
    choices = []
    for s, e, a, b, _ in edges:
        u = (b[0] - a[0], b[1] - a[1])
        d = e - s
        fraction = max(
            0.0, min(1.0, sum((p[i] - a[i]) * u[i] for i in (0, 1)) / (d * d))
        )
        z = (a[0] + u[0] * fraction, a[1] + u[1] * fraction)
        if math.dist(z, p) <= 1e-5:
            choices.append(s + fraction * d)
    if not choices or max(choices) - min(choices) > 1e-4:
        raise ValueError("structure not uniquely on submitted alignment")
    return choices[0]


def inspect(root, tab, cfg, criteria):
    item = str(cfg["item"])
    issue = []
    readback = []
    sources = []

    def problem(status, detail):
        issue.append({"status": status, "detail": detail})

    def rows(tabname):
        return [v for v in tab[tabname] if str(v["item_id"]).strip() == item]

    ids = rows("Items")
    if len(ids) != 1:
        raise ValueError("expected one submitted item")
    row = ids[0]
    size = key(row["cable_size"])
    sets = enum(row["sets"])
    alt = norm(row["recommended_type"])
    if not alt:
        raise ValueError("missing recommended conveyance type")
    picked = [
        a
        for a in rows("Alternatives")
        if norm(a["recommended"]) in ("y", "yes", "true", "1")
    ]
    if len(picked) != 1 or norm(picked[0]["type"]) != alt:
        problem("failed", "selected alternative and item recommendation disagree")
    cables = [v for v in cfg["cables"] if key(v["size"]) == size]
    if len(cables) != 1:
        raise ValueError("submitted cable size has no unique catalog row")
    ref = cables[0]["od"]
    if not re.search(
        r"\b(?:OD|outside diameter|outer diameter)\b", ref["heading"], re.I
    ):
        raise ValueError("cable source must identify the outside diameter column")
    if not re.match(r"^" + re.escape(size) + r"(?:\s|$)", norm(ref["row_prefix"])):
        raise ValueError("source row does not identify the submitted cable size")
    od, src = dimension(root, ref)
    sources.append(src)
    n = enum(cfg["conductors_per_raceway"])
    cite(root, cfg["set_basis"])
    if n != 3:
        raise ValueError(
            "only three equal single-core cables per separately purchased raceway are supported"
        )
    if cfg["raceways_per_set"] != 1:
        raise ValueError("current quantity screen supports one raceway per set")
    lower, upper = criteria["jam"]
    cap = criteria["fill"]
    methods = {}
    qmap = {}
    for m in cfg["products"]:
        method = norm(m["method"])
        trade = number(m["trade_in"])
        code = norm(m["takeoff_code"])
        if not method or not code or trade <= 0:
            raise ValueError("invalid method, purchase code or nominal trade size")
        if (method, trade) in methods or code in qmap:
            raise ValueError("ambiguous purchase code or method/trade combination")
        methods[method, trade] = m
        qmap[code] = m
    take = {}
    for r in rows("Takeoff"):
        if norm(r["type"]) != alt or norm(r["code"]) not in qmap:
            continue
        if norm(r["unit"]) not in ("ft", "lf", "lf.", "linear feet"):
            raise ValueError("purchase quantity must be in linear feet")
        k = norm(r["code"])
        take[k] = take.get(k, 0.0) + number(r["quantity"])
    edges = []
    total = 0.0
    expected = {}
    selected = []
    segrows = sorted(rows("Segments"), key=lambda v: enum(v["seg_no"]))
    if not segrows:
        raise ValueError("no submitted route segments")
    basis = cfg["length_basis"]
    if basis["kind"] not in ("plan_and_terminal_rises", "plan"):
        raise ValueError("unsupported procurement basis")
    cite(root, basis["source"])
    rises = [0.0, 0.0]
    if basis["kind"] == "plan_and_terminal_rises":
        rises = list(map(number, basis["terminal_rises_ft"]))
        riseq = cite(root, basis["rise_source"])
        if (
            len(rises) != 2
            or min(rises) < 0
            or any(
                not re.search(
                    r"(?<![\d.])" + re.escape(format(q, "g")) + r"(?![\d.])", riseq
                )
                for q in rises
            )
        ):
            raise ValueError("terminal rise not in cited source")
    for i, seg in enumerate(segrows):
        name = norm(seg["method"])
        available = [v for (k, _), v in methods.items() if k == name]
        if not available:
            raise ValueError("unmapped submitted physical method " + name)
        quoted = [m for m in available if take.get(norm(m["takeoff_code"]), 0) > 0]
        if seg["duct_size_in"] in (None, ""):
            if len(quoted) != 1:
                raise ValueError(
                    "blank segment size and ambiguous procurement evidence"
                )
            match = quoted[0]
            trade_basis = "inferred from unique priced purchase code"
        else:
            match = methods.get((name, number(seg["duct_size_in"])))
            if not match:
                raise ValueError("no matching source catalog for submitted trade size")
            trade_basis = "explicit segment trade size"
        code = norm(match["takeoff_code"])
        if code not in take:
            problem(
                "failed", "segment nominal size disagrees with purchased identifiers"
            )
        ref = match["id"]
        th = match["trade_heading"]
        if not re.search(
            r"\b(?:ID|inside diameter|internal diameter|inner diameter)\b",
            ref["heading"],
            re.I,
        ):
            raise ValueError("conduit source must identify the inside diameter column")
        if not re.search(r"\b(?:trade|nominal)\b", th, re.I):
            raise ValueError("need nominal trade-size heading")
        nominal, _ = dimension(root, {**ref, "heading": th})
        if abs(nominal - number(match["trade_in"])) > 1e-6:
            raise ValueError("sourced trade size does not match purchased product")
        dia, doc = dimension(root, ref)
        sources.append(doc)
        if dia <= 2 * od:
            problem(
                "failed",
                "inside diameter cannot accommodate this three-cable formation",
            )
        ratio = dia / od
        fill = 100 * n / (ratio * ratio)
        inside = (
            (lower <= ratio <= upper)
            if criteria["inclusive"]
            else (lower < ratio < upper)
        )
        if inside:
            problem(
                "failed",
                "segment " + str(seg["seg_no"]) + " is in the sourced jamming band",
            )
        if fill > cap:
            problem(
                "failed",
                "segment " + str(seg["seg_no"]) + " exceeds sourced maximum fill",
            )
        pts = path_points(seg["route"])
        length = sum(math.dist(a, b) for a, b in zip(pts, pts[1:]))
        if length <= 0 or (edges and math.dist(edges[-1][3], pts[0]) > 1e-5):
            raise ValueError("zero length or discontinuous route")
        r = {
            "segment": seg["seg_no"],
            "trade_in": match["trade_in"],
            "selection": trade_basis,
            "purchase_code": match["takeoff_code"],
            "id_in": dia,
            "od_in": od,
            "jam_ratio": ratio,
            "fill_pct": fill,
            "in_jam_band": inside,
        }
        readback.append(r)
        selected.append(code)
        for a, b in zip(pts, pts[1:]):
            d = math.dist(a, b)
            if d:
                edges.append((total, total + d, a, b, r))
                total += d
        expected[code] = expected.get(code, 0.0) + sets * (
            length
            + (rises[0] if i == 0 else 0)
            + (rises[1] if i == len(segrows) - 1 else 0)
        )
    per_set = total + sum(rises)
    if basis.get("reported_item_length") not in ("plan", "installed_per_set"):
        raise ValueError(
            "declare basis for displayed route separately from purchased conduit length"
        )
    reported = total if basis["reported_item_length"] == "plan" else per_set
    cite(root, basis["reported_length_source"])
    if abs(number(row["route_length_ft"]) - reported) > 0.51:
        problem(
            "failed",
            "item route length does not reconcile to its sourced reporting basis",
        )
    if len(picked) == 1 and abs(number(picked[0]["length_ft"]) - reported) > 0.51:
        problem(
            "failed",
            "selected alternative length differs from the stated engineering basis",
        )
    for c in sorted(take.keys() | expected.keys()):
        if abs(take.get(c, 0.0) - expected.get(c, 0.0)) > 0.51:
            problem(
                "failed",
                "priced raceway LF inconsistent with selected parallel sets: " + c,
            )
    for q in cfg.get("set_scaled_takeoff", []):
        words = cite(root, q["source"])
        basis = q["basis"]
        k = norm(q["code"])
        cable_length = per_set
        if basis in ("conductor_ft", "circuit_ft"):
            extras = q["termination_allowances_ft"]
            if not isinstance(extras, list) or len(extras) != 2:
                raise ValueError("explicit end cutting/termination allowances required")
            extra = [number(v) for v in extras]
            if min(extra) < 0 or any(
                v
                and not re.search(
                    r"(?<![\d.])" + re.escape(format(v, "g")) + r"(?![\d.])", words
                )
                for v in extra
            ):
                raise ValueError("termination allowance not in source clause")
            cable_length += sum(extra)
        basis_qty = {
            "conductor_ft": n * sets * cable_length,
            "circuit_ft": sets * cable_length,
            "terminal_qty": 2 * n * sets,
        }.get(basis)
        if basis_qty is None:
            raise ValueError("unsupported set-scaled quantity basis")
        observed = sum(
            number(r["quantity"])
            for r in rows("Takeoff")
            if norm(r["type"]) == alt and norm(r["code"]) == k
        )
        if abs(observed - basis_qty) > 0.51:
            problem("failed", "set-scaled quantity does not match " + basis + ": " + k)
    st = {"START": 0.0, "END": total}
    for r in rows("Structures"):
        sid = str(r["structure_id"])
        xy = number(r["x_ft"]), number(r["y_ft"])
        if sid in st:
            raise ValueError("duplicate structure identifier")
        st[sid] = station(xy, edges)
    pulls = rows("Pulls")
    pairs = set()
    pulldetail = []
    for r in pulls:
        a, b = str(r["from_id"]), str(r["to_id"])
        if a not in st or b not in st or st[a] == st[b]:
            raise ValueError("unresolved or empty pull span")
        lo, hi = sorted((st[a], st[b]))
        span = [
            v for start, stop, _, _, v in edges if min(stop, hi) - max(start, lo) > 1e-6
        ]
        if not span:
            raise ValueError("no physical raceway for submitted pull")
        pairs.add((lo, hi))
        p = {"pull": r["pull_id"], "from": a, "to": b}
        # A mixed pull has several real ratios. One printed number cannot validate every raceway.
        ratios = {round(v["jam_ratio"], 8) for v in span}
        fills = {round(v["fill_pct"], 8) for v in span}
        if len(ratios) == 1:
            if abs(number(r["jam_ratio"]) - next(iter(ratios))) > 0.011:
                problem(
                    "failed",
                    "reported pull jam ratio inconsistent with physical diameter: "
                    + str(r["pull_id"]),
                )
            if abs(number(r["fill_pct"]) - next(iter(fills))) > 0.11:
                problem(
                    "failed",
                    "reported pull fill inconsistent with physical diameter: "
                    + str(r["pull_id"]),
                )
        p["physical_jam_ratios"] = sorted(ratios)
        pulldetail.append(p)
    cut = sorted(set(st.values()))
    if any((a, b) not in pairs for a, b in zip(cut, cut[1:])):
        problem("failed", "missing pull between consecutive actual structures")
    return dict(
        item=item,
        alternative=alt,
        cable_size=size,
        sets=sets,
        conductors_per_raceway=n,
        segments=readback,
        pulls=pulldetail,
        expected_raceway_lf=expected,
        purchased_raceway_lf=take,
        sources=sources,
        issues=issue,
        status="failed" if issue else "passed",
    )


def schema():
    quote = {
        "file": "issued source path",
        "page": "one-based page",
        "quote": "exact printed words including governing values",
    }
    selector = {
        "file": "source PDF or original text",
        "page": "one-based page",
        "row_prefix": "exact identifying row text",
        "heading": "exact printed left-aligned diameter header",
        "unit": "in",
    }
    return {
        "action": "schema|audit",
        "package": "workspace-relative submitted ZIP",
        "workbook": "optional exact XLSX member",
        "rules_file": "source-mapped JSON",
        "rules": {
            "jam": {
                "min": "lower dimensionless ratio",
                "max": "upper dimensionless ratio",
                "inclusive": "boolean boundary interpretation",
                "source": quote,
            },
            "max_fill": {"pct": "percent", "source": quote},
            "items": [
                {
                    "item": "chosen case",
                    "conductors_per_raceway": "integer for each parallel set",
                    "raceways_per_set": 1,
                    "set_basis": quote,
                    "cables": [{"size": "submitted conductor size", "od": selector}],
                    "products": [
                        {
                            "method": "actual segment method",
                            "trade_in": "nominal trade size",
                            "takeoff_code": "actual procurement line code",
                            "trade_heading": "printed trade size column",
                            "id": selector,
                        }
                    ],
                    "length_basis": {
                        "kind": "plan or plan_and_terminal_rises",
                        "reported_item_length": "plan|installed_per_set",
                        "reported_length_source": quote,
                        "source": quote,
                        "terminal_rises_ft": [
                            "optional source rise",
                            "optional destination rise",
                        ],
                        "rise_source": quote,
                    },
                    "set_scaled_takeoff": [
                        {
                            "code": "purchased cable/pull/termination code",
                            "basis": "conductor_ft|circuit_ft|terminal_qty",
                            "termination_allowances_ft": [
                                "source cutting allowance",
                                "destination cutting allowance",
                            ],
                            "source": quote,
                        }
                    ],
                }
            ],
        },
        "scope": "Audits nominated conduit/raceway items in site feet with one separately priced raceway per set. Unsupported methods/catalogues/basis are unverified. A fit pass is not an ampacity, tension, costing or full design approval.",
    }


def dispatch(root, request):
    if request.get("action", "audit") == "schema":
        return schema()
    if request.get("action", "audit") != "audit":
        raise ValueError("read-only audit")
    root = Path(root).resolve()
    t, name = tables(confined(root, request["package"]), request.get("workbook"))
    cfg = json.loads(confined(root, request["rules_file"]).read_text())
    jam = cfg["jam"]
    fill = cfg["max_fill"]
    lo, hi, cap = number(jam["min"]), number(jam["max"]), number(fill["pct"])
    if not 0 < lo < hi or not 0 < cap <= 100 or type(jam["inclusive"]) is not bool:
        raise ValueError("invalid physical criteria")
    for r, ns in ((jam, (lo, hi)), (fill, (cap,))):
        words = cite(root, r["source"])
        if not all(
            re.search(r"(?<![\d.])" + re.escape(format(x, "g")) + r"(?![\d.])", words)
            for x in ns
        ):
            raise ValueError("declared numeric limit absent from the cited passage")
    items = cfg["items"]
    if (
        not isinstance(items, list)
        or not items
        or len(items) > 200
        or len(set(str(x["item"]) for x in items)) != len(items)
    ):
        raise ValueError("require unique bounded item list")
    reports = []
    for data in items:
        try:
            reports.append(
                inspect(
                    root,
                    t,
                    data,
                    {"jam": (lo, hi), "inclusive": jam["inclusive"], "fill": cap},
                )
            )
        except (
            KeyError,
            ValueError,
            IndexError,
            TypeError,
            ArithmeticError,
            subprocess.SubprocessError,
            OSError,
        ) as e:
            reports.append(
                dict(item=str(data["item"]), status="unverified", reason=str(e)[:250])
            )
    return {
        "status": "failed"
        if any(x["status"] == "failed" for x in reports)
        else "unverified"
        if any(x["status"] == "unverified" for x in reports)
        else "passed",
        "workbook": name,
        "items": reports,
        "bounds": {
            "forbidden_jam": [lo, hi],
            "inclusive": jam["inclusive"],
            "max_fill_pct": cap,
        },
        "written": False,
    }


if __name__ == "__main__":
    try:
        print(json.dumps(dispatch(Path.cwd(), json.load(sys.stdin)), allow_nan=False))
    except Exception as e:
        print(
            json.dumps(
                {"status": "unverified", "written": False, "reason": str(e)[:220]}
            )
        )
        sys.exit(1)
