"""Opt-in stabilization for demonstrably fresh IFC GlobalIds in a current authored output."""
import fcntl
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


def _id_signature(file):
    import ifcopenshell
    model=ifcopenshell.open(str(file))
    ids={e.id():(e.is_a().upper(),e.GlobalId) for e in model.by_type("IfcRoot")}
    data=file.read_bytes(); seen=set()
    # Normalize only the first explicit GlobalId attribute of real parsed
    # IfcRoot entities. Header, geometry, relationship endpoints, STEP order
    # and even other GUID-looking string properties must match verbatim.
    pattern=rb"(?m)^([ \t]*#([0-9]+)[ \t]*=[ \t]*([A-Z0-9_]+)[ \t]*\([ \t]*')([0-3][0-9A-Za-z_$]{21})(')"
    def replace(hit):
        key=int(hit[2])
        if key not in ids:return hit[0]
        if (hit[3].decode(),hit[4].decode())!=ids[key] or key in seen:
            raise ValueError("ambiguous STEP identity field")
        seen.add(key)
        return hit[1]+b"0"*22+hit[5]
    canonical=re.sub(pattern,replace,data)
    if set(ids)!=seen or not ids:raise ValueError("not every IFC root identity could be verified")
    return (hashlib.sha256(data).hexdigest(), hashlib.sha256(canonical).hexdigest(), ids)


def stabilize(req,root,wrap,validate):
    """Never publish a changed generator on missing, ambiguous or incomplete evidence."""
    root=Path(root).resolve()
    raw=Path(req["generator"])
    path=(root/raw).resolve()
    if not path.is_relative_to(root) or path.suffix.lower()!=".py" or not path.is_file():
        return {"status":"unverified","detail":"expected a current task-side Python deliverable"}
    supplied=root/raw
    anc=supplied
    while anc!=root and anc!=anc.parent:
        if anc.is_symlink():return {"status":"unverified","detail":"symlinked output path is not eligible"}
        anc=anc.parent
    if path.stat().st_nlink!=1 or path.stat().st_size>4<<20:
        return {"status":"unverified","detail":"unsupported generator path or size"}
    initial=req.get("initial",{})
    rel=path.relative_to(root).as_posix()
    declared={(root/name).resolve() for name in initial.get("paths",[]) if isinstance(name,str)}
    if not initial.get("verified") or path not in declared:
        return {"status":"unverified","detail":"task-start ownership of this requested generator was not established"}
    prior=initial.get("hashes",{}).get(rel)
    source=path.read_bytes(); sha=lambda s:hashlib.sha256(s).hexdigest();current=sha(source)
    if prior==current:
        return {"status":"preserved","detail":"generator is unchanged from the task-start snapshot"}
    now=time.monotonic();budget=max(1,min(540,int(req.get("seconds",450)))); deadline=now+budget
    with tempfile.TemporaryDirectory(prefix=".guid-replay-",dir=path.parent) as d:
        work=Path(d);script=work/"candidate.py";out=work/"model.ifc";script.write_bytes(source)
        def run():
            left=deadline-time.monotonic()
            if left<1:raise TimeoutError("replay time exhausted")
            out.unlink(missing_ok=True)
            result=subprocess.run([sys.executable,"-I","-B",str(script),str(out)],cwd=work,
                stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                timeout=min(300,left))
            if result.returncode or not out.is_file() or out.is_symlink() or not 0<out.stat().st_size<=64<<20:
                raise ValueError("the self-contained generator did not produce a usable scratch IFC")
            return _id_signature(out)
        a,b=run(),run()
        if a[0]==b[0]:
            return {"status":"preserved","detail":"two original replays already have identical IFC bytes"}
        if a[1]!=b[1] or a[2].keys()!=b[2].keys():
            return {"status":"preserved","detail":"original IFCs differ outside freshly allocated GlobalIds"}
        fixed={k:v for k,v in a[2].items() if b[2][k]==v}
        varying=len(a[2])-len(fixed)
        if varying<1:return {"status":"preserved","detail":"no changed IfcRoot IDs were confirmed"}
        # Only the generator source is fed to the deterministic allocator. It
        # does not receive lookup tables of old GUIDs, IFCs or project objects.
        revised=wrap(source.decode("utf-8-sig"))
        script.write_text(revised,encoding="utf-8")
        c,e=run(),run()
        if not (c[0]==e[0] and c[1]==a[1] and c[2].keys()==a[2].keys()
                and all(c[2][k]==v for k,v in fixed.items())):
            return {"status":"preserved","detail":"wrapper failed byte-repeatability or changed original bindings/structure"}
        native=validate(out)
        if native["status"]!="passed":
            return {"status":"preserved","detail":"wrapped IFC did not pass native EXPRESS","schema_validation":native}
        fd=os.open(path.parent,os.O_RDONLY)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX)
            if not path.is_file() or sha(path.read_bytes())!=current:
                return {"status":"conflict","detail":"generator changed during verification"}
            os.replace(script,path)
        finally:os.close(fd)
        return {"status":"stabilized","source_sha256":current,"stable_ifc_sha256":c[0],
                "stable_ids_preserved":len(fixed),"newly_varying_ids":varying,
                "other_step_bytes_equal":True,"schema_validation":native}

