"""Native EXPRESS and attribute validation of serialized IFC files, with bounded diagnostics."""
from collections import Counter
from importlib.util import find_spec
from pathlib import Path


def _ifc_issue(state, message):
    instance = state.get("instance")
    entity, ident = None, None
    if instance is not None and hasattr(instance, "id") and hasattr(instance, "is_a"):
        entity, ident = instance.is_a(), instance.id()
    rule = str(state.get("attribute") or state.get("type") or "IFC validation")
    data = {"rule": rule, "entity": entity, "id": ident}
    if rule == "IfcShapeModel.WR11" and ident and entity:
        # Inverse relationship counts give the producer an actionable distinction
        # between abandoned representations and incorrectly multiply owned ones.
        types = ("IfcProductRepresentation", "IfcRepresentationMap", "IfcShapeAspect")
        try:
            inverse = instance.file.get_inverse(instance)
            data["owners"] = {t: sum(owner.is_a(t) for owner in inverse) for t in types}
        except (AttributeError, RuntimeError, TypeError):
            pass
    if data.get("owners") and not any(data["owners"].values()):
        data["detail"] = "Shape representation has no owning product representation, representation map, or shape aspect."
    else:
        data["detail"] = " ".join(str(message).split("Violated by:",1)[0].split())[:180]
    return data


def validate_ifc_schema(path, sample_limit=6):
    """Validate from disk. A missing ruleset, dependency or interrupted engine cannot pass."""
    try:
        import ifcopenshell
        import ifcopenshell.validate as native
        path = Path(path)
        model = ifcopenshell.open(str(path))
        schema = model.schema_identifier
        if not schema.isalnum() and not schema.replace("_", "").isalnum():
            raise ValueError("unsupported schema identifier")
        if find_spec("ifcopenshell.express.rules." + schema) is None:
            raise ValueError(f"packaged EXPRESS rules unavailable for {schema}")
        if find_spec("_pytest") is None:
            raise ImportError("native IfcOpenShell EXPRESS engine requires _pytest")
        if not 1 <= sample_limit <= 12:
            raise ValueError("sample limit out of range")

        class Summary(native.json_logger):
            def __init__(self):
                super().__init__()
                self.counts = Counter()
                self.error_count = self.warning_count = 0
                self.examples = []

            def log(self, level, message, *args):
                level = str(level).lower()
                if level not in ("error", "critical", "warning"):
                    return
                if level == "warning":
                    self.warning_count += 1
                else:
                    self.error_count += 1
                rule = str(self.state.get("attribute") or self.state.get("type") or "IFC validation")
                self.counts[rule] += 1
                if len(self.examples) < sample_limit:
                    text = message % args if args else message
                    issue = _ifc_issue(self.state, text)
                    self.examples.append({"severity": level, **issue})

        log = Summary()
        previous = ifcopenshell.settings.unpack_non_aggregate_inverses
        try:
            native.validate(str(path), log, express_rules=True)
        finally:
            ifcopenshell.settings.unpack_non_aggregate_inverses = previous
        status = "failed" if log.error_count else "unverified" if log.warning_count else "passed"
        return {"status":status,"schema":schema,"express_rules":True,
                "error_count":log.error_count,"warning_count":log.warning_count,
                "rules":dict(log.counts),"examples":log.examples}
    except Exception as error:
        return {"status":"unverified","express_rules":False,
                "detail":f"Native IFC/EXPRESS validation did not complete ({type(error).__name__}: {str(error)[:160]})"}


def schema_explanation(report):
    if report["status"] == "passed":
        return f"{report['schema']} attributes and EXPRESS rules passed"
    if not report.get("express_rules"):
        return report.get("detail", "IFC/EXPRESS validation unavailable")
    counts = ", ".join(f"{rule} x{n}" for rule,n in report["rules"].items())
    examples = "; ".join(f"#{e['id']} {e['entity']}: {e['detail']}" for e in report["examples"][:3])
    return (f"Native IFC/EXPRESS: {report['error_count']} errors, {report['warning_count']} warnings; "
            f"{counts}. {examples}")[:1300]

