"""Conservative fallback for explicit output instructions when a model skips declaration."""
import posixpath
import re


def brief_workdir(instruction, provided):
    """Find one explicit, absolute project working directory inside the task mount."""
    matches = re.findall(
        r"(?:\byou are working in|\b(?:project )?working directory (?:is|will be))\s+`(/[^`\r\n]+)`",
        instruction, re.I)
    paths = {posixpath.normpath(p) for p in matches if ".." not in p.split("/")}
    if len(paths) == 1:
        target = paths.pop()
        if posixpath.isabs(provided) and posixpath.commonpath([provided, target]) == posixpath.normpath(provided):
            return target
    return provided


# Recognize a literal filename immediately following an output directive. Do not
# promote arbitrary backticked examples, source files, or optional attachments.
PATH = re.compile(
    r"\x60([^\x60\n]+?\.[a-zA-Z][a-zA-Z0-9]{0,8})\x60"
    r"|(?<![\w./])((?:/|[.\w-]+/)*[\w.-]+\.[A-Za-z][a-zA-Z0-9]{0,8})(?![\w./])"
)
DIRECTIVE = re.compile(
    r"(?:\b(?:write|submit|deliver|return|save|produce|create|complete|update|fill|export)"
    r"(?:\s+(?:a|an|the|your|final|required|completed|output|file|script|workbook|archive|document|report|as|to|at|called|named|in))*"
    r"|\b(?:script|file|workbook|archive|document|report|deliverable|output)\s+(?:at|to|named|called)"
    r"|\b(?:expected\s+output|output|deliverable|destination)(?:\s+file)?\s*:)\s*$", re.I
)


def from_brief(instruction):
    specs = {}
    expecting = False
    for line in instruction.splitlines():
        body = line.strip().lstrip("-* ").strip()
        if body.startswith("#"):
            expecting = bool(re.fullmatch(r"#+\s*(?:expected outputs?|required deliverables?|outputs?|deliverables?)\s*:?", body, re.I))
            continue
        for match in PATH.finditer(body):
            name = match.group(1) or match.group(2)
            before = body[:match.start()]
            clause = re.split(r"[;.!?]\s+|[;\n]", before)[-1]
            if re.search(r"\b(optional(?:ly)?|may|might|example|e\.g|default)\b", clause, re.I):
                continue
            if DIRECTIVE.search(clause) or (expecting and not before.strip()):
                if not any(c in name for c in "*?{}<>") and len(name) <= 1024:
                    specs[posixpath.normpath(name)] = {"path": name}
    # A script with an explicit output-filename parameter can be tested in
    # scratch. Its runtime product need not have been declared for submission.
    scripts = [s for s in specs.values() if s["path"].endswith(".py")]
    argv = re.search(r"(?:sys\.)?argv\s*\[\s*1\s*\]", instruction)
    if len(scripts) == 1 and argv:
        nearby = instruction[argv.end():argv.end() + 160]
        default = re.match(r"[\s\x60,(]*(?:defaults?(?:\s+to)?|e\.g\.)\s*[:=]?\s*", nearby, re.I)
        if default:
            product = PATH.match(nearby, default.end())
            if product:
                filename = posixpath.basename(product.group(1) or product.group(2))
                scripts[0]["generates"] = {"name": filename}
    schemas = set(re.findall(r"\bIFC(?:2X3|4X3|4)\b", instruction.upper()))
    if len(schemas) == 1:
        for spec in specs.values():
            target = spec.get("generates", spec)
            if target.get("name", target.get("path", "")).lower().endswith(".ifc"):
                target["ifc_schema"] = next(iter(schemas))
    return list(specs.values())[:32]


def merge_files(explicit, declared, workdir):
    def key(path):
        return posixpath.normpath(posixpath.join(workdir, path))
    merged = {key(s["path"]): s.copy() for s in explicit}
    for spec in declared:
        if not isinstance(spec, dict) or not isinstance(spec.get("path"), str):
            continue
        k = key(spec["path"])
        previous = merged.get(k, {})
        out = {**previous, **spec}
        if "generates" in previous and isinstance(spec.get("generates"), dict):
            out["generates"] = {**spec["generates"], **previous["generates"]}
        merged[k] = out
    return list(merged.values())
