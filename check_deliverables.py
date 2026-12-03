"""Check the files declared for one task. Run this inside its task container."""

import ast
import hashlib
import io
import json
import os
from pathlib import Path
import posixpath
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib


MAX_BYTES = 64 * 1024 * 1024
MAX_XML = 8 * 1024 * 1024
MAX_CONTRACT = 64 * 1024


class Unverified(Exception):
    """The checker could not establish the requested fact."""


class Mismatch(Exception):
    """An observed deliverable did not meet the declared requirement."""


def names(value):
    if not isinstance(value, list) or len(value) > 128 or not all(
        isinstance(name, str) and 0 < len(name) <= 1024 for name in value
    ):
        raise Unverified("expected a list of at most 128 nonempty names")
    return value


def require_names(label, expected, actual):
    missing = [name for name in expected if name not in actual]
    if missing:
        raise Mismatch(f"missing {label} {missing!r}; observed {sorted(actual)[:24]!r}")


def read_xml(archive, name):
    if archive.getinfo(name).file_size > MAX_XML:
        raise Unverified(f"XML part {name!r} exceeds the inspection limit")
    return ET.fromstring(archive.read(name))


def check_workbook(archive, expected):
    workbook = read_xml(archive, "xl/workbook.xml")
    if workbook.tag.split("}")[-1] != "workbook":
        raise Mismatch("xl/workbook.xml has no workbook root")
    types = read_xml(archive, "[Content_Types].xml")
    if types.tag.split("}")[-1] != "Types":
        raise Mismatch("workbook content-type declaration is invalid")
    relationships = {
        link.get("Id"): link for link in read_xml(archive, "xl/_rels/workbook.xml.rels")
    }
    sheets = {}
    for sheet in workbook.findall("{*}sheets/{*}sheet"):
        name = sheet.get("name")
        rid = next((v for k, v in sheet.attrib.items() if k.endswith("}id")), None)
        rel = relationships.get(rid)
        if not name or name in sheets or rel is None or not rel.get("Target"):
            raise Mismatch("worksheet name or its workbook relationship is invalid")
        target = rel.get("Target")
        part = posixpath.normpath(posixpath.join("xl", target)).lstrip("/")
        sheets[name] = part
        # Iterative parsing avoids retaining a whole sheet of cells.
        with archive.open(part) as stream:
            parser = ET.iterparse(stream, events=("start", "end"))
            _, root = next(parser)
            if root.tag.split("}")[-1] not in {"worksheet", "chartsheet", "dialogsheet", "macrosheet"}:
                raise Mismatch(f"sheet {name!r} points to a non-sheet XML part")
            for event, node in parser:
                if event == "end":
                    node.clear()
    if not sheets:
        raise Mismatch("workbook contains no sheets")
    require_names("sheet names", expected, sheets)
    return f"opened {len(sheets)} sheets; checked {len(expected)} requested names"


def validate_zip(archive, budget):
    entries = archive.infolist()
    expanded_size = sum(e.file_size for e in entries)
    if len(entries) > 4096 or expanded_size > budget:
        raise Unverified("archive contents exceed the inspection limit")
    if any(e.flag_bits & 1 for e in entries):
        raise Unverified("encrypted ZIP requires a password")
    bad = archive.testzip()
    if bad is not None:
        raise Mismatch(f"CRC failure in member {bad!r}")
    members = {entry.filename for entry in entries if not entry.is_dir()}
    return members, expanded_size


def check_archived_workbooks(archive, members, requested, budget):
    if not isinstance(requested, dict) or len(requested) > 128:
        raise Unverified("workbooks must map archive member names to required sheets")
    for name, sheets in requested.items():
        if not isinstance(name, str) or not name.lower().endswith((".xlsx", ".xlsm")):
            raise Unverified("archived workbook name must end in .xlsx or .xlsm")
        names(sheets)
    require_names("archived workbooks", requested, members)
    workbooks = sorted(name for name in members if name.lower().endswith((".xlsx", ".xlsm")))
    for name in workbooks:
        try:
            with zipfile.ZipFile(io.BytesIO(archive.read(name))) as workbook:
                _, expanded = validate_zip(workbook, budget)
                budget -= expanded
                check_workbook(workbook, requested.get(name, []))
        except (Mismatch, KeyError, zipfile.BadZipFile, ET.ParseError, zlib.error,
                EOFError, ValueError) as exc:
            raise Mismatch(f"workbook {name!r}: {exc}") from exc
        except Unverified as exc:
            raise Unverified(f"workbook {name!r}: {exc}") from exc
    return len(workbooks)


def check_archive(path, spec):
    with zipfile.ZipFile(path) as archive:
        members, expanded = validate_zip(archive, MAX_BYTES)
        require_names("ZIP members", names(spec.get("members", [])), members)
        if path.suffix.lower() in {".xlsx", ".xlsm"}:
            require_names("workbook parts", ["[Content_Types].xml", "xl/workbook.xml",
                          "xl/_rels/workbook.xml.rels"], members)
            return check_workbook(archive, names(spec.get("sheets", [])))
        if path.suffix.lower() == ".docx":
            read_xml(archive, "[Content_Types].xml")
            doc = read_xml(archive, "word/document.xml")
            if doc.tag.split("}")[-1] != "document":
                raise Mismatch("word/document.xml has no document root")
        if path.suffix.lower() == ".zip":
            count = check_archived_workbooks(archive, members, spec.get("workbooks", {}),
                                             MAX_BYTES - expanded)
            return f"checked CRCs of {len(members)} members; opened {count} embedded workbooks"
        return f"opened {len(members)} ZIP members and checked CRCs"


class RoutingDiagnostic(Exception):
    def __init__(self, report):
        self.report = report
        super().__init__(report["summary"])


def check_ifc(path, counts, schema=None, routing=None, drawn_inlets=None):
    if not isinstance(counts, dict) or len(counts) > 128 or not all(
        isinstance(k, str) and k.startswith("Ifc") and len(k) <= 128
        and type(v) is int and v >= 0 for k, v in counts.items()
    ):
        raise Unverified("ifc_counts requires IFC class names and nonnegative integer counts")
    try:
        import ifcopenshell
    except ImportError:
        raise Unverified("ifcopenshell is unavailable in this task environment")
    try:
        model = ifcopenshell.open(str(path))
        if next(iter(model), None) is None:
            raise Mismatch("IFC model contains no entities")
        if schema and model.schema.upper() != schema.upper():
            raise Mismatch(f"expected {schema}, reopened {model.schema}")
        observed = {k: len(model.by_type(k)) for k in counts}
    except (ifcopenshell.Error, RuntimeError) as exc:
        raise Mismatch(f"IFC parser or class query failed: {exc}") from exc
    differences = [f"{k}: expected {n}, observed {observed[k]}" for k, n in counts.items()
                   if observed[k] != n]
    detail = f"opened {model.schema}; matching requested counts {observed!r}"
    if routing is not None or schema is not None:
        from ifc_schema_validation import validate_ifc_schema, schema_explanation
        verdict = validate_ifc_schema(path)
        if verdict["status"] == "failed":
            raise Mismatch(schema_explanation(verdict))
        if verdict["status"] != "passed":
            raise Unverified(schema_explanation(verdict))
        detail += "; " + schema_explanation(verdict)
    if drawn_inlets is not None:
        anchors = drawn_inlets.get("anchors") if isinstance(drawn_inlets, dict) else None
        if not anchors:
            raise RoutingDiagnostic({"status":"unverified","summary":"Independent drawing inlet anchors unavailable",
                                     "diagnostics":["Declare each service inlet from the snapshotted project sources."]})
        from inlet_anchors import audit_ifc_inlets
        inlet_report = audit_ifc_inlets(model, anchors, wall_tolerance_mm=(routing or {}).get("overlap_tolerance_mm"))
        if inlet_report["status"]!="passed":
            raise RoutingDiagnostic({"status":inlet_report["status"],"summary":inlet_report["summary"],
                                     "diagnostics":inlet_report["diagnostics"][:12]})
        detail += "; " + inlet_report["summary"]
    if routing is not None:
        if not isinstance(routing, dict):
            raise Unverified("routing requires a geometry rule object")
        from geometry_audit import audit_routes
        raw = audit_routes(model, routing)
        if not isinstance(raw, dict) or raw.get("status") not in {"passed", "failed", "unverified"}:
            raise Unverified("independent IFC geometry audit did not complete")
        report = {"status": raw["status"], "summary": str(raw.get("summary", ""))[:1800],
                  "diagnostics": [str(x)[:800] for x in raw.get("diagnostics", [])[:20]]}
        if differences:
            report["diagnostics"].extend(differences[:16])
            report["status"] = "failed"
            report["summary"] += "; class counts differ from declared requirements"
        if report["status"] != "passed":
            raise RoutingDiagnostic(report)
        detail += "; " + report["summary"]
    elif differences:
        raise Mismatch("; ".join(differences))
    return detail


def generate(script, request, workdir, deadline):
    if not isinstance(request, dict):
        raise Unverified("generates requires an output name and optional content checks")
    name = request.get("name")
    if (not isinstance(name, str) or not name or len(name) > 250 or
            name in {".", ".."} or "/" in name or "\\" in name or Path(name).is_absolute()):
        raise Unverified("generator output name must be a simple filename")
    if set(request) - {"name", "sheets", "ifc_counts", "ifc_schema", "members", "workbooks", "routing", "drawn_inlets"}:
        raise Unverified("unsupported generated-output check")
    with tempfile.TemporaryDirectory(prefix="deliverable-check-") as scratch:
        output = Path(scratch) / name
        remaining = deadline - time.monotonic()
        if remaining < 1:
            raise Unverified("insufficient time remaining for the generator")
        # Every argument is literal. The generator is the task's deliverable and
        # must only be replayed in the task sandbox with its normal working dir.
        with subprocess.Popen(
            [sys.executable, "-B", str(script), str(output)], cwd=workdir,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=os.name == "posix",
        ) as proc:
            try:
                result = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    proc.kill()
                proc.wait()
                raise Unverified("generator exceeded the time available for verification")
        if result:
            raise Mismatch(f"generator exited with code {result}, expected 0")
        if output.resolve().parent != Path(scratch).resolve():
            raise Unverified("generated output points outside the scratch directory")
        detail = inspect_file(output, {k: v for k, v in request.items() if k != "name"},
                              workdir, deadline)
        return f"regenerated {name!r}: {detail}"


def inspect_file(path, spec, workdir, deadline):
    if not path.is_file():
        raise Mismatch("expected a regular file; none found at the requested path")
    size = path.stat().st_size
    if size == 0:
        raise Mismatch("expected nonempty file; observed 0 bytes")
    if size > MAX_BYTES:
        raise Unverified(f"{size} bytes exceeds the inspection limit")
    ext = path.suffix.lower()
    archives = {".zip", ".xlsm", ".xlsx", ".docx"}
    allowed = {"path"}
    if ext in archives:
        allowed.add("members")
    if ext == ".zip":
        allowed.add("workbooks")
    if ext in {".xlsx", ".xlsm"}:
        allowed.add("sheets")
    if ext == ".ifc":
        allowed.update(("ifc_counts", "ifc_schema", "routing", "drawn_inlets"))
    if ext == ".py":
        allowed.add("generates")
    if set(spec) - allowed:
        raise Unverified(f"unsupported check for {ext!r}: {sorted(set(spec) - allowed)!r}")
    if ext in archives:
        return check_archive(path, spec)
    if ext == ".ifc":
        return check_ifc(path, spec.get("ifc_counts", {}), spec.get("ifc_schema"), spec.get("routing"), spec.get("drawn_inlets"))
    if ext == ".py":
        if size > MAX_XML:
            raise Unverified("Python source exceeds inspection limit")
        ast.parse(path.read_bytes(), filename=path.name)
        if "generates" in spec:
            return generate(path, spec["generates"], workdir, deadline)
        return f"parsed Python source ({size} bytes)"
    if ext == ".json":
        if size > MAX_XML:
            raise Unverified("JSON exceeds inspection limit")
        json.loads(path.read_bytes())
        return f"parsed JSON ({size} bytes)"
    if ext in {".txt", ".md", ".csv", ".tsv"}:
        with path.open("rb") as stream:
            while stream.read(65536):
                pass
        return f"read {size} bytes; content requirements untested"
    raise Unverified(f"found {size} bytes; format {ext!r} has no checker")


def fingerprint(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def initial_files(contract, workdir):
    """Record byte identities of existing output files before any model actions."""
    workdir = Path(workdir).resolve()
    requested = [workdir / spec["path"] for spec in contract.get("files", [])
                 if isinstance(spec, dict) and isinstance(spec.get("path"), str)]
    found = {}
    remaining = MAX_BYTES * 2
    for folder in ("output", "outputs", "deliverables", "submission"):
        directory = workdir / folder
        if directory.is_dir() and not directory.is_symlink():
            for file in directory.rglob("*"):
                requested.append(file)
                if len(requested) >= 512:
                    break
    for file in requested:
        try:
            path = file.resolve()
            if not path.is_relative_to(workdir) or not path.is_file():
                continue
            name = path.relative_to(workdir).as_posix()
            size = path.stat().st_size
            if name not in found and size <= min(remaining, MAX_BYTES):
                found[name] = fingerprint(path)
                remaining -= size
        except (ValueError, OSError):
            continue
    return {"status": "snapshot", "checks": [], "hashes": found}


def check_contract(contract, workdir):
    if isinstance(contract, dict) and contract.get("operation") == "snapshot":
        return initial_files(contract, workdir)
    checks = []
    files = contract.get("files") if isinstance(contract, dict) else None
    if not isinstance(files, list) or not 1 <= len(files) <= 32:
        return {"status": "unverified", "checks": [], "detail": "expected 1 to 32 file checks"}
    budget = contract.get("timeout_seconds", 60)
    if type(budget) is not int or not 1 <= budget <= 300:
        return {"status": "unverified", "checks": [], "detail": "timeout_seconds must be 1 to 300"}
    workdir = Path(workdir).resolve()
    deadline = time.monotonic() + budget
    for spec in files:
        name = spec.get("path") if isinstance(spec, dict) else None
        if not isinstance(name, str) or not name or len(name) > 1024 or "\x00" in name:
            checks.append({"path": "", "status": "unverified", "detail": "invalid file path"})
            continue
        try:
            if time.monotonic() >= deadline:
                raise Unverified("verification budget exhausted")
            path = (workdir / name).resolve()
            if not path.is_relative_to(workdir):
                raise Unverified("declared file is outside the task working directory")
            initial = contract.get("initial", {}).get(path.relative_to(workdir).as_posix())
            if initial and path.is_file() and path.stat().st_size <= MAX_BYTES and fingerprint(path) == initial:
                raise Mismatch("file is byte-for-byte unchanged from before the task; no new deliverable observed")
            detail = inspect_file(path, spec, workdir, deadline)
            status = "passed"
        except RoutingDiagnostic as exc:
            checks.append({"path": name, "status": exc.report["status"], "detail": exc.report["summary"],
                           "geometry": exc.report})
            continue
        except (Unverified, PermissionError, NotImplementedError) as exc:
            status, detail = "unverified", str(exc)
        except (Mismatch, OSError, ValueError, SyntaxError, EOFError, KeyError,
                ET.ParseError, zipfile.BadZipFile, zlib.error) as exc:
            status, detail = "failed", str(exc)
        except Exception as exc:
            status, detail = "unverified", f"checker could not complete ({type(exc).__name__})"
        checks.append({"path": name, "status": status, "detail": detail[:640]})
    states = {item["status"] for item in checks}
    status = "failed" if "failed" in states else "unverified" if "unverified" in states else "passed"
    return {"status": status, "checks": checks}


if __name__ == "__main__":
    try:
        data = sys.stdin.buffer.read(MAX_CONTRACT + 1)
        if len(data) > MAX_CONTRACT:
            raise ValueError("contract exceeds 64 KiB")
        report = check_contract(json.loads(data), Path.cwd())
    except (ValueError, RecursionError) as error:
        report = {"status": "unverified", "checks": [], "detail": str(error)[:640]}
    print(json.dumps(report, ensure_ascii=True))
