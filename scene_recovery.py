"""Trusted serve-side transport and single-attempt recovery for declared IFC scenes."""
import asyncio
import base64
import json
import os
from pathlib import Path
import posixpath
import secrets
import shlex
import lzma

from generate_from_scenes import library_source, inlet_runtime_source


PAIR_NAME="scene-recovery.json"
DRIVER_NAME="scene-task-driver.py"


def make_driver(folder):
    root=Path(folder)
    lib=library_source(root)
    factory=(root/"generate_from_scenes.py").read_text()
    action=(root/"scene_action.py").read_text()
    checker=(root/"check_deliverables.py").read_text()
    geom=(root/"geometry_audit.py").read_text()
    schema=(root/"ifc_schema_validation.py").read_text()
    tiers=(root/"service_tiers.py").read_text()
    stable=(root/"stable_ifc_ids.py").read_text()
    idcheck=(root/"ifc_id_stability.py").read_text()
    inlet=inlet_runtime_source(root)
    pieces=base64.b64encode(lzma.compress(json.dumps([lib,factory,action,checker,geom,schema,stable,idcheck,inlet,tiers]).encode(),preset=4)).decode()
    return (
        "import sys,types,json,lzma,base64,pathlib\n"
        f"L,F,A,C,G,S,W,I,N,T=json.loads(lzma.decompress(base64.b64decode({pieces!r})))\n"
        "def mod(n,s):\n m=types.ModuleType(n);sys.modules[n]=m;exec(compile(s,n,'exec'),m.__dict__);return m.__dict__\n"
        "mod('geometry_audit',G);mod('inlet_anchors',N);mod('service_tiers',T);sch=mod('ifc_schema_validation',S);wrap=mod('scene_wrap',W);ids=mod('scene_stability',I);factory=mod('scene_factory',F);gate=mod('scene_checks',C);ops=mod('scene_ops',A)\n"
        "try:\n q=json.load(sys.stdin); out=(ids['stabilize'](q,pathlib.Path.cwd(),wrap['wrap'],sch['validate_ifc_schema']) if q.get('operation')=='stabilize_ids' else ops['transaction'](q,L,factory,gate,pathlib.Path.cwd(),max(1,min(240,int(q['seconds'])))))\n"
        "except Exception as exc:\n out={'status':'invalid_or_unverified','detail':(type(exc).__name__+': '+str(exc))[:350]}\n"
        "print(json.dumps(out,allow_nan=False))"
    )


_initial_generators = """import hashlib,json,os,sys
from pathlib import Path
r=Path.cwd().resolve(); seen=[]; digests={}
for name in json.loads(sys.argv[1])[:32]:
 try:
  path=(r/name).resolve()
  if not path.is_relative_to(r) or path.suffix.lower()!='.py' or (r/name).is_symlink():continue
  key=path.relative_to(r).as_posix()
  try:info=path.stat()
  except FileNotFoundError:seen.append(key);continue
  if not path.is_file() or info.st_size>4<<20:continue
  digest=hashlib.sha256(path.read_bytes()).hexdigest()
  seen.append(key);digests[key]=digest
 except (OSError,ValueError):continue
print(json.dumps({'verified':True,'paths':seen,'hashes':digests}))"""


async def prepare(session, folder, code, env, explicit):
    import taskbridge
    # Verify exclusivity before the model sees the names. The harness never
    # copies scene data here; only the current agent can populate these files.
    nonce=secrets.token_hex(10);sub=".ple-scenes-"+nonce
    marker={"background":sub+"/background.json","routing":sub+"/routing.json","explicit":explicit}
    names=[s["path"] for s in explicit if isinstance(s.get("path"),str)]
    cmd=("cd "+shlex.quote(session.workdir)+" && mkdir -m 700 -- "+shlex.quote(sub)
         +" && python3 -I -c "+shlex.quote(_initial_generators)+" "+shlex.quote(json.dumps(names)))
    try:
        r=await asyncio.wait_for(session.exec(cmd,5),6)
    except (TimeoutError,taskbridge.TaskError):return ""
    if r.get("exit_code")!=0:return ""
    try:
        marker["initial"]=json.loads(r.get("output","{}"))
    except ValueError:marker["initial"]={}
    driver=folder/DRIVER_NAME;driver.write_text(make_driver(code),encoding="utf-8")
    state=folder/PAIR_NAME;state.write_text(json.dumps(marker),encoding="utf-8")
    libfile=folder/"scene-library.py";libfile.write_text(library_source(code),encoding="utf-8")
    env.update(PLE_SCENE_DRIVER=str(driver),PLE_SCENE_STATE=str(state),PLE_SCENE_LIBRARY=str(libfile))
    return (" For a requested single-file IFC generator you may use generate_ifc_from_scenes. "
            "Write the source-cited background scene to "+marker["background"]+" and the routing scene to "
            +marker["routing"]+" early, using the JSON schemas from plan_ifc_networks. "
            "These are your current task's reserved paths. State the real required deliverable path and evidence. "
            "The action builds and reopens real geometry, keeps a valid existing file, and installs a stand-alone generator only on success. "
            "Run the output for any additional checks required by the brief. If ranges or models are too complex for the bounded planner, complete the generator directly.")


async def recover(session, folder, files, report):
    import taskbridge
    state=folder/PAIR_NAME;driver=folder/DRIVER_NAME
    if not state.is_file() or not driver.is_file() or report.get("status")!="failed":return None
    norm=lambda n:posixpath.normpath(posixpath.join(session.workdir,n))
    failed={norm(row["path"]) for row in report.get("checks",[]) if row.get("status")=="failed" and isinstance(row.get("path"),str)}
    candidates=[x for x in files if isinstance(x.get("path"),str) and norm(x["path"]) in failed and
                x["path"].lower().endswith(".py") and isinstance(x.get("generates"),dict) and
                str(x["generates"].get("name","")).lower().endswith(".ifc")]
    if len(candidates)!=1:return None
    remaining=session.time_left()
    seconds=min(155,int(remaining)-15) if remaining is not None else 155
    if seconds<25:return None
    try:
        pair=json.loads(state.read_text())
        gen={"generator":candidates[0]["path"],"background":pair["background"],"routing":pair["routing"]}
        # An explicit action may have selected tier subsets or a separately
        # declared set of checks. Preserve those refinements on recovery.
        if isinstance(pair.get("generation"),dict) and norm(pair["generation"]["generator"])==norm(gen["generator"]):
            gen.update({k:v for k,v in pair["generation"].items() if k in ("variants","extra_audit")})
        data=json.dumps({"pair":{k:pair[k] for k in ("background","routing")},"generation":gen,"spec":candidates[0],"seconds":seconds})
        command=("cd "+shlex.quote(session.workdir)+" && printf '%s' "+shlex.quote(data)+
                 " | python3 -I -c "+shlex.quote(driver.read_text())+" 2>/dev/null")
        response=await asyncio.wait_for(session.exec(command,seconds+4),seconds+5)
        if response.get("exit_code")!=0 or response.get("timed_out") or response.get("truncated"):
            return {"status":"unverified"}
        return json.loads(response["output"])
    except (TimeoutError,taskbridge.TaskError,ValueError,KeyError,OSError):return {"status":"unverified"}

