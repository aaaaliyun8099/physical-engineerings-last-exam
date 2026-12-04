"""Serve-side provenance for immutable, current-task inlet declarations."""
import asyncio
import json
from pathlib import Path
import re
import shlex


LOCK="drawn-inlets.json"
REQUIRED="drawn-inlets-required"
MANIFEST="original-inlet-sources.json"


def drawing_entry_required(instruction):
    drawing=re.search(r"\b(?:drawings?|sheets?|plans?)\b",instruction,re.I)
    inlet=re.search(r"\b(?:inlets?|entr(?:y|ies)|feed points?)\b[^.;\n]{0,90}\b(?:marked|shown|drawn|indicated|specified|labelled|labeled|drawing|sheet)\b",instruction,re.I)
    reverse=re.search(r"\b(?:drawing|sheet|plan|marked|shown)\b[^.;\n]{0,75}\b(?:inlets?|entr(?:y|ies)|feed points?)\b",instruction,re.I)
    return bool(drawing and (inlet or reverse))


def trusted_policy(folder):
    required=(folder/REQUIRED).is_file()
    f=folder/LOCK; anchors=None
    if not required and not f.exists():return None
    try:
        if f.stat().st_size<=256<<10:
            a=json.loads(f.read_bytes())
            if a.get("version")==1 and isinstance(a.get("services"),dict) and a["services"] and a.get("fingerprint"):
                anchors=a
    except (OSError,ValueError,AttributeError):pass
    return {"required":required,"anchors":anchors}


async def prepare(session,folder,source,env):
    """Hash only supported original files before the model receives the task."""
    import taskbridge
    import drawing_regions
    required=drawing_entry_required(session.instruction)
    if required:(folder/REQUIRED).write_text("1")
    manifest=folder/MANIFEST
    # Snapshot is always produced in the task container, not from a model
    # declaration. Only digests and relative paths cross the task protocol.
    command=("cd "+shlex.quote(session.workdir)+" && printf '%s' "+shlex.quote('{"action":"snapshot"}')
             +" | python3 -I -c "+shlex.quote((source/"inlet_anchors.py").read_text())+" 2>/dev/null")
    data={"version":1,"files":{}}
    try:
        out=await asyncio.wait_for(session.exec(command,25),28)
        if out.get("exit_code")==0 and not out.get("timed_out") and not out.get("truncated"):
            val=json.loads(out["output"])
            if val.get("status")=="snapshot" and val.get("manifest",{}).get("version")==1 and isinstance(val["manifest"].get("files"),dict):
                data=val["manifest"]
    except (OSError,TimeoutError,ValueError,KeyError,taskbridge.TaskError):pass
    manifest.write_text(json.dumps(data),encoding="utf-8")
    await drawing_regions.prepare(session, folder, data, env)
    drawing_note = (" Use inspect_drawing_regions for the first sheet overviews and for batches of up to four "
                    "detail boxes. Its sheet list gives native pixel dimensions; each returned image identifies "
                    "the original coordinates. Batch related dimensions, notes and symbols in one call."
                    if env.get("PLE_DRAWING_REGIONS_INDEX") else "")
    env.update(PLE_INLET_MANIFEST_FILE=str(manifest),PLE_INLET_LOCK_FILE=str(folder/LOCK),
               PLE_INLET_REQUIRED="1" if required else "0")
    if required:
        return drawing_note + (" Before choosing service entries, use declare_drawn_inlets with the original drawings or other "
                "specified source documents. Calibrate real drawing coordinates against controls, attach source "
                "references and measured uncertainty, then freeze each required service entry. A route which "
                "only meets its own assumed inlet has not been verified. If port checks fail, check physical "
                "network contact at the frozen source location and diagnose actual wall/equipment overlaps.")
    return drawing_note + " Freeze drawing-derived service inlets with declare_drawn_inlets whenever the project requires them."

