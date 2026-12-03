"""One task-local generator transaction, gated by authenticated per-session scene paths."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def transaction(request, library, factory, checker, workspace, seconds):
    import fcntl
    root=Path(workspace).resolve()
    declaration={**request["spec"], "generates":dict(request["spec"]["generates"])}
    if declaration["generates"].get("routing")=={}:declaration["generates"].pop("routing")
    generation=request["generation"]
    output=factory["safe_path"](root,generation["generator"],".py")
    if factory["safe_path"](root,declaration["path"],".py")!=output:
        raise ValueError("output path differs from the current task's declaration")
    declaration["generates"].setdefault("ifc_schema","IFC4")
    default=declaration["generates"]["name"]
    if not isinstance(default,str) or not default.lower().endswith(".ifc") or Path(default).name!=default:
        raise ValueError("expected a declared IFC generator with a basename output")
    pair=request["pair"]
    for field in ("background","routing"):
        a=factory["safe_path"](root,generation[field],".json");b=factory["safe_path"](root,pair[field],".json")
        if a!=b:raise ValueError("use this session's fresh scene paths")
        declared=root/pair[field]
        if declared.is_symlink() or declared.parent.is_symlink() or (a.is_file() and a.stat().st_nlink!=1):
            raise ValueError("expected newly authored regular JSON files in the reserved directory")
        if not a.is_file():return {"status":"no_pair","detail":f"No current-task {field} JSON at the registered path"}
    bg=factory["scene_value"](generation["background"],root)
    rt=factory["scene_value"](generation["routing"],root)
    if not (bg.get("spatial") and isinstance(bg.get("sources"),dict) and bg["sources"]
            and isinstance(bg.get("catalog"),dict) and ("items" in bg or "rows" in bg)
            and isinstance(rt.get("services"),list) and rt["services"] and rt.get("rows")):
        return {"status":"incomplete_pair","detail":"Expected a source-referenced background and a full routing scene."}
    policy=declaration["generates"].get("drawn_inlets")
    locked=policy.get("anchors") if isinstance(policy,dict) else None
    if policy and not locked:
        return {"status":"needs_inlet_evidence","detail":"Freeze drawing-derived service inlets before planning"}
    if locked:
        from inlet_anchors import bind_inlet_anchors
        rt=bind_inlet_anchors(rt,locked)
    started=time.monotonic()
    def check(path,limit):
        local={**declaration,"path":str(path)}
        return checker["check_contract"]({"files":[local],"timeout_seconds":max(1,min(300,int(limit)))},root)
    old=_digest(output)
    if old:
        before=check(output,min(75,seconds*.3))
        if before["status"]!="failed":
            # Preserve both a passing deliverable and an inconclusive one.
            return {"status":"preserved","prior_status":before["status"],"generator_sha256":old,
                    "detail":"The current declared generator has no verified failure; it was retained."}
    output.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".scene-stage-",dir=output.parent) as tmp:
        staged=Path(tmp)/output.name
        left=seconds-(time.monotonic()-started)
        if left<10:return {"status":"unverified","detail":"Insufficient time for generation and a final check"}
        args={**generation,"background":bg,"routing":rt,"generator":str(staged),"default_ifc":default}
        r=factory["generate_from_scenes"](args,library,root,max(1,left-min(25.,left*.25)),frozen_inlets=locked)
        if r["status"]!="installed":return r
        left=seconds-(time.monotonic()-started)
        if left<2:return {"status":"unverified","detail":"Insufficient time for final acceptance"}
        verdict=check(staged,left-1)
        if verdict["status"]!="passed":
            return {"status":"unverified","detail":"Staged scene failed the task's declared acceptance check",
                    "checks":verdict["checks"][:2],"candidates":r["candidates"]}
        fd=os.open(output.parent,os.O_RDONLY)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX)
            if _digest(output)!=old:return {"status":"conflict","detail":"Generator changed during planning"}
            os.replace(staged,output)
        finally:os.close(fd)
        return {**r,"prior_status":"failed" if old else "missing","acceptance":"passed"}

