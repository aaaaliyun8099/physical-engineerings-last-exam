"""Refresh verified numeric/text/boolean caches without saving or rewriting the workbook with openpyxl."""

from __future__ import annotations
import ast
import io
import math
import operator
import posixpath
import re
from decimal import Decimal, ROUND_HALF_UP
from xml.etree import ElementTree as ET
from xml.parsers import expat
from xml.sax.saxutils import escape
from zipfile import ZipFile
from openpyxl import load_workbook
from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import TokenizerError
from openpyxl.utils.cell import range_boundaries

SHEET = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
FUNCTIONS = {"SUM", "SUMIFS", "MIN", "MAX", "IF", "ABS", "ROUND"}


class Unsupported(ValueError):
    pass


def finite(v):
    if not isinstance(v, (float, int)) or type(v) is bool or not math.isfinite(v):
        raise Unsupported("requires finite numbers")
    return v


def numeric(v):
    return 0 if v is None else finite(v)


class Evaluator:
    def __init__(self, wb, formulas):
        self.wb = wb
        self.formulas = formulas
        self.values = {}
        self.fail = {}
        self.busy = set()
        self.ranges = {}
        self.parsed = {}

    def value(self, sheet, addr):
        key = sheet, addr
        if key in self.values:
            return self.values[key]
        if key in self.fail:
            raise Unsupported(self.fail[key])
        if key in self.busy:
            raise Unsupported("circular dependency")
        if len(self.busy) >= 80:
            raise Unsupported("dependency depth limit")
        c = self.wb[sheet][addr]
        if key not in self.formulas:
            if c.data_type in {"e", "f", "d"}:
                raise Unsupported("error, date or unrecognized formula precedent")
            if c.value is not None and type(c.value) not in (str, bool, int, float):
                raise Unsupported("unknown input cell type")
            return c.value
        self.busy.add(key)
        try:
            if (
                self.formulas[key] != "normal"
                or c.data_type != "f"
                or not isinstance(c.value, str)
            ):
                raise Unsupported("nonordinary formula storage")
            v = self.calc(sheet, self.expression(c.value))
            if isinstance(v, list):
                raise Unsupported("array result")
            if v is None:
                v = 0
            if type(v) not in (str, bool):
                finite(v)
            self.values[key] = v
            return v
        except (
            Unsupported,
            ArithmeticError,
            RecursionError,
            TypeError,
            IndexError,
            SyntaxError,
            ValueError,
            TokenizerError,
        ) as e:
            self.fail[key] = str(e)[:110] or type(e).__name__
            raise Unsupported(self.fail[key]) from None
        finally:
            self.busy.remove(key)

    def expression(self, text):
        if text in self.parsed:
            return self.parsed[text]
        if len(text) > 8192:
            raise Unsupported("formula length limit")
        bits = []
        for t in Tokenizer(text).items:
            typ, val, sub = t.type, t.value, t.subtype
            if typ == "WSPACE":
                continue
            if typ == "OPERAND" and sub == "RANGE":
                bits.append("REF(" + repr(val) + ")")
            elif typ == "OPERAND" and sub == "NUMBER":
                bits.append(repr(finite(float(val))))
            elif typ == "OPERAND" and sub == "TEXT":
                bits.append(repr(val[1:-1].replace('""', '"')))
            elif typ == "OPERAND" and sub == "LOGICAL" and val in ("TRUE", "FALSE"):
                bits.append(str(val == "TRUE"))
            elif typ == "FUNC" and sub == "OPEN" and val[:-1].upper() in FUNCTIONS:
                bits.append(val.upper())
            elif typ == "PAREN" and sub == "OPEN":
                bits.append("(")
            elif typ in ("FUNC", "PAREN") and sub == "CLOSE":
                bits.append(")")
            elif typ == "SEP" and sub == "ARG":
                bits.append(",")
            elif typ == "OP_PRE" and val in ("+", "-"):
                bits.append(val)
            elif typ == "OP_IN" and val in (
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
            ):
                bits.append({"=": "==", "<>": "!="}.get(val, val))
            elif typ == "OPERATOR-PREFIX" and val in ("+", "-"):
                bits.append(val)
            elif typ == "OPERATOR-INFIX" and val in (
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
            ):
                bits.append({"=": "==", "<>": "!="}.get(val, val))
            else:
                raise Unsupported("unsupported Excel token " + val[:30])
        try:
            n = ast.parse("".join(bits), mode="eval").body
        except (SyntaxError, ValueError) as exc:
            raise Unsupported("unsupported expression structure") from exc
        if len(list(ast.walk(n))) > 500:
            raise Unsupported("formula complexity limit")
        self.parsed[text] = n
        return n

    def reference(self, current, ref):
        sheet, sep, addr = ref.rpartition("!")
        sheet = (
            sheet[1:-1].replace("''", "'")
            if sheet.startswith("'") and sheet.endswith("'")
            else sheet
        )
        sheet = sheet if sep else current
        addr = addr.replace("$", "").upper()
        if sheet not in self.wb.sheetnames:
            raise Unsupported("unknown or external sheet")
        cell = r"[A-Z]{1,3}[1-9][0-9]*"
        if re.fullmatch(cell, addr):
            return self.value(sheet, addr)
        if not re.fullmatch(cell + ":" + cell, addr):
            raise Unsupported("requires bounded A1 references")
        key = sheet, addr
        if key in self.ranges:
            return self.ranges[key]
        c1, r1, c2, r2 = range_boundaries(addr)
        if not 0 < (r2 - r1 + 1) * (c2 - c1 + 1) <= 10000 or c2 < c1 or r2 < r1:
            raise Unsupported("range size limit")
        data = [
            self.value(sheet, c.coordinate)
            for row in self.wb[sheet].iter_rows(
                min_row=r1, max_row=r2, min_col=c1, max_col=c2
            )
            for c in row
        ]
        self.ranges[key] = (data, (r2 - r1 + 1, c2 - c1 + 1))
        return self.ranges[key]

    def calc(self, sheet, n):
        get = lambda k: self.calc(sheet, k)
        if isinstance(n, ast.Constant):
            return n.value
        if isinstance(n, ast.UnaryOp) and type(n.op) in (ast.UAdd, ast.USub):
            v = numeric(get(n.operand))
            return -v if isinstance(n.op, ast.USub) else v
        arithmetic = {
            ast.Add: operator.add,
            ast.Sub: operator.sub,
            ast.Mult: operator.mul,
            ast.Div: operator.truediv,
        }
        if isinstance(n, ast.BinOp) and type(n.op) in arithmetic:
            return finite(
                arithmetic[type(n.op)](numeric(get(n.left)), numeric(get(n.right)))
            )
        if isinstance(n, ast.Compare) and len(n.ops) == 1:
            a, b = get(n.left), get(n.comparators[0])
            if type(a) == type(b) == str:
                if not (a.isascii() and b.isascii()):
                    raise Unsupported("locale-sensitive comparison")
                a, b = a.casefold(), b.casefold()
            elif type(a) == type(b) == bool:
                pass
            else:
                a, b = numeric(a), numeric(b)
            return {
                ast.Eq: operator.eq,
                ast.NotEq: operator.ne,
                ast.Lt: operator.lt,
                ast.Gt: operator.gt,
                ast.LtE: operator.le,
                ast.GtE: operator.ge,
            }[type(n.ops[0])](a, b)
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Name)):
            raise Unsupported("unsupported expression")
        f = n.func.id
        if f == "REF":
            return self.reference(sheet, n.args[0].value)
        if f == "IF" and len(n.args) == 3:
            cond = get(n.args[0])
            if cond is not None and type(cond) not in (int, float, bool):
                raise Unsupported("ambiguous IF condition")
            return get(n.args[1] if cond else n.args[2])
        args = [get(a) for a in n.args]
        if f in ("SUM", "MIN", "MAX") and args:
            vals = []
            for arg, node in zip(args, n.args):
                ref = (
                    isinstance(node, ast.Call) and getattr(node.func, "id", "") == "REF"
                )
                if isinstance(arg, tuple):
                    vals.extend(finite(v) for v in arg[0] if type(v) in (int, float))
                elif type(arg) in (int, float):
                    vals.append(finite(arg))
                elif not ref:
                    raise Unsupported("explicit nonnumeric aggregate operand")
            return finite(
                sum(vals)
                if f == "SUM"
                else (min(vals) if f == "MIN" else max(vals))
                if vals
                else 0
            )
        if f == "ABS" and len(args) == 1:
            return abs(numeric(args[0]))
        if f == "ROUND" and len(args) == 2:
            v, places = numeric(args[0]), numeric(args[1])
            if int(places) != places or abs(places) > 15:
                raise Unsupported("rounding precision outside supported subset")
            return finite(
                float(
                    Decimal(str(v)).quantize(
                        Decimal(1).scaleb(-int(places)), rounding=ROUND_HALF_UP
                    )
                )
            )
        if f == "SUMIFS" and len(args) >= 3 and len(args) % 2:
            total = args[0]
            ranges = args[1::2]
            criteria = args[2::2]
            if not isinstance(total, tuple) or any(
                not isinstance(r, tuple) or r[1] != total[1] for r in ranges
            ):
                raise Unsupported("SUMIFS range shape mismatch")
            if any(
                type(v) not in (int, float, str)
                or (
                    isinstance(v, str)
                    and (
                        not v
                        or re.search(r"[~?*<>=]", v)
                        or re.fullmatch(
                            r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?", v, re.I
                        )
                    )
                )
                for v in criteria
            ):
                raise Unsupported("SUMIFS requires literal text or numeric equality")

            def equal(a, b):
                if a is None:
                    if not isinstance(b, str) and b == 0:
                        raise Unsupported("blank numeric criterion")
                    return False
                if type(a) == type(b) == str:
                    if not (a.isascii() and b.isascii()):
                        raise Unsupported("locale-sensitive criterion")
                    return a.casefold() == b.casefold()
                if type(a) in (int, float) and type(b) in (int, float):
                    return a == b
                if (
                    isinstance(b, (int, float))
                    and isinstance(a, str)
                    and re.fullmatch(r"[+-]?\d+(\.\d+)?", a)
                ):
                    raise Unsupported("numeric-text criterion ambiguity")
                return False

            return finite(
                sum(
                    v
                    for i, v in enumerate(total[0])
                    if type(v) in (int, float)
                    and all(equal(r[0][i], b) for r, b in zip(ranges, criteria))
                )
            )
        raise Unsupported("unsupported function arguments")


_TAGEND = re.compile(rb"""(?:[^"'<>]|"[^"]*"|'[^']*')*>""")
_TYPE = re.compile(rb"""\s+t\s*=\s*(?:"[^"]*"|'[^']*')""")


def records(data):
    """Capture authoritative byte offsets so extensions, original formulas and styles are never reserialized."""
    parser = expat.ParserCreate(namespace_separator="|")
    stack = []
    out = {}
    current = None
    qualified = lambda tag: SHEET + "|" + tag
    data_path = [qualified(t) for t in ("worksheet", "sheetData", "row", "c")]

    def head_end(pos):
        m = _TAGEND.match(data, pos + 1)
        if not m:
            raise Unsupported("unsupported XML start tag")
        return m.end()

    def begin(name, attrs):
        nonlocal current
        stack.append(name)
        pos = parser.CurrentByteIndex
        if stack == data_path:
            current = {
                "addr": attrs.get("r"),
                "t": attrs.get("t", "n"),
                "start": pos,
                "head": head_end(pos),
                "formula": None,
                "v": None,
                "after_f": None,
            }
        elif current is not None and len(stack) == 5:
            if name == qualified("f"):
                if current["formula"] is not None:
                    raise Unsupported("duplicate cell formula")
                kind = attrs.get("t", "normal")
                if kind in ("array", "dataTable") or (
                    "ref" in attrs and kind != "shared"
                ):
                    raise Unsupported(
                        "cannot safely determine all array/table result cells"
                    )
                current["formula"] = kind
                current["fs"] = pos
            elif name == qualified("v"):
                if current["v"] is not None:
                    raise Unsupported("duplicate cell cache")
                current["v"] = [pos, None]

    def end(name):
        nonlocal current
        pos = parser.CurrentByteIndex
        if (
            current is not None
            and len(stack) == 5
            and name in (qualified("f"), qualified("v"))
        ):
            start = current["fs"] if name == qualified("f") else current["v"][0]
            h = head_end(start)
            stop = h if data[h - 2 : h] == b"/>" else head_end(pos)
            if name == qualified("f"):
                current["after_f"] = stop
            else:
                current["v"][1] = stop
        if stack == data_path:
            if current["formula"] is not None:
                key = current["addr"]
                if (
                    not key
                    or not re.fullmatch(r"[A-Z]{1,3}[1-9]\d*", key)
                    or key in out
                ):
                    raise Unsupported("missing or duplicate formula address")
                out[key] = current
            current = None
        stack.pop()

    def no_doctype(*args):
        raise Unsupported("a workbook worksheet may not define a DTD")

    parser.StartDoctypeDeclHandler = no_doctype
    parser.StartElementHandler = begin
    parser.EndElementHandler = end
    parser.Parse(data, True)
    return out


def refresh_formula_caches(workbook_bytes):
    """Return (XLSX bytes, report); unsupported scalar results lose their old values. Fatal structure errors refuse the operation."""
    with ZipFile(io.BytesIO(workbook_bytes)) as book:
        entries = book.infolist()
        if (
            len(entries) > 2000
            or len(entries) != len(set(book.namelist()))
            or sum(x.file_size for x in entries) > 100 * 1024 * 1024
        ):
            raise Unsupported("workbook ZIP limit or duplicate members")
        if any(x.flag_bits & 1 or x.file_size > 28 * 1024 * 1024 for x in entries):
            raise Unsupported("encrypted or oversized workbook member")
        if any(n.startswith("_xmlsignatures/") for n in book.namelist()):
            raise Unsupported(
                "signed package cannot be edited while preserving its signature"
            )
        wbdoc = ET.fromstring(book.read("xl/workbook.xml"))
        rels = ET.fromstring(book.read("xl/_rels/workbook.xml.rels"))
        internal = {r.get("Id"): r for r in rels if r.get("TargetMode") != "External"}
        sheets = {}
        formulas = {}
        for sh in wbdoc.findall("{" + SHEET + "}sheets/{" + SHEET + "}sheet"):
            title = sh.get("name")
            rel = internal[sh.get("{" + REL + "}id")]
            if not rel.get("Type", "").endswith("/worksheet"):
                continue
            t = rel.get("Target")
            path = (
                t[1:]
                if t.startswith("/")
                else posixpath.normpath(posixpath.join("xl", t))
            )
            if path not in book.namelist() or path.startswith("../"):
                raise Unsupported("invalid worksheet relationship")
            data = book.read(path)
            if data.startswith((b"\xff\xfe", b"\xfe\xff")):
                raise Unsupported("UTF-16 worksheet unsupported")
            rec = records(data)
            if rec:
                sheets[title] = (path, data, rec)
                formulas.update({(title, k): v["formula"] for k, v in rec.items()})
        rep = {
            "status": "current",
            "formula_cells": len(formulas),
            "calculated": 0,
            "changed_caches": 0,
            "invalidated_caches": 0,
            "unverified": [],
        }
        if not formulas:
            return workbook_bytes, rep
        wb = load_workbook(
            io.BytesIO(workbook_bytes),
            read_only=False,
            data_only=False,
            keep_links=False,
        )
        ev = Evaluator(wb, formulas)
        edits = {}
        try:
            for sheet, (path, data, rec) in sheets.items():
                replacements = []
                for addr, meta in rec.items():
                    old = data[meta["start"] : meta["head"]]
                    prefix = re.match(rb"<((?:[\w.-]+:)?)(?:c)\b", old)
                    if prefix is None:
                        raise Unsupported("unsupported cell namespace prefix")
                    label = prefix[1] + b"v"
                    v = meta["v"]
                    prev = data[v[0] : v[1]] if v else b""
                    try:
                        value = ev.value(sheet, addr)
                        if type(value) == bool:
                            typ = "b"
                            rendered = "1" if value else "0"
                        elif isinstance(value, str):
                            typ = "str"
                            rendered = escape(value).replace("\r", "&#13;")
                        else:
                            typ = "n"
                            rendered = str(finite(value))
                        desired = (
                            b"<"
                            + label
                            + b">"
                            + rendered.encode("utf-8")
                            + b"</"
                            + label
                            + b">"
                        )
                        rep["calculated"] += 1
                    except (Unsupported, ValueError) as err:
                        typ = "n"
                        desired = b""
                        rep["unverified"].append(
                            {"sheet": sheet, "cell": addr, "reason": str(err)[:120]}
                        )
                        if prev or meta["t"] != "n":
                            rep["invalidated_caches"] += 1
                    changed = False
                    if typ != meta["t"]:
                        h = _TYPE.sub(b"", old, count=1)
                        if typ != "n":
                            h = h[:-1] + b' t="' + typ.encode() + b'">'
                        replacements.append((meta["start"], meta["head"], h))
                        changed = True
                    if desired != prev:
                        loc = v or (meta["after_f"], meta["after_f"])
                        replacements.append((loc[0], loc[1], desired))
                        changed = True
                    if changed:
                        rep["changed_caches"] += 1
                if replacements:
                    result = bytearray()
                    offset = 0
                    for a, b, sub in sorted(replacements):
                        if a < offset:
                            raise Unsupported("overlapping cache XML edits")
                        result.extend(data[offset:a])
                        result.extend(sub)
                        offset = b
                    result.extend(data[offset:])
                    edits[path] = bytes(result)
        finally:
            wb.close()
        rep["status"] = (
            "partial" if rep["unverified"] else "refreshed" if edits else "current"
        )
        if not edits:
            return workbook_bytes, rep
        output = io.BytesIO()
        with ZipFile(output, "w") as z:
            z.comment = book.comment
            for m in entries:
                z.writestr(
                    m, edits[m.filename] if m.filename in edits else book.read(m)
                )
        return output.getvalue(), rep
