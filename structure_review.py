"""Check structure records against source-declared indoor equipment interfaces.
Requires openpyxl for readback. Edits a copy of only the Structures sheet XML.
"""
import hashlib
import io
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET
from zipfile import ZipFile
from openpyxl import load_workbook

SCHEMA = {
    "action": "schema|audit|apply", "package": "existing task-relative ZIP",
    "workbook": "optional exact member name", "output": "new ZIP for apply",
    "evidence_file": "task-relative JSON {terminals:[...]}",
    "terminal": {"item": "item id", "id": "structure id", "end": "start|end",
                 "xy_ft": "two coordinates", "environment": "indoor", "physical_kind": "switchgear|transformer|switchboard|panelboard",
                 "confirmed_structure": "boolean, true always preserves the row",
                 "source": {"file": "task-relative original drawing or issued file",
                            "location": "sheet/detail/terminal tag", "sha256": "optional exact file digest"}},
    "dxf_point": {"handle":"equipment point/circle/block handle","label_handle":"drawing label handle","layer":"symbol layer","label":"exact printed label","equipment_tag":"exact equipment tag","label_distance_ft":"label association range in drawing feet","unit":"ft when DXF units not declared","unit_source":"drawing notes when unitless"},
    "assumptions": "Coordinates are site-grid feet. All segments must be continuous RMC/tray, each representing indoor wiring, and every candidate must coincide with an actual end. Only unreferenced nonphysical RISER_POLE records qualify. Facility classes/locations are declarations from the source reader."
}
def path_under(root, value, existing=True):
    if not value or Path(value).is_absolute() or "\\" in str(value):
        raise ValueError("supply a task-relative path")
    p=(root/value).resolve()
    if p==root or root not in p.parents or (existing and not p.is_file()):
        raise ValueError("path missing or outside task workspace")
    return p

def tables(content, names):
    wb=load_workbook(io.BytesIO(content),read_only=True,data_only=True)
    try:
        out={}
        for name in names:
            sheet=wb[name];rows=iter(sheet.values);headers=tuple(str(v or "").strip() for v in next(rows))
            out[name]=[(n,dict(zip(headers,row))) for n,row in enumerate(rows,2) if row and row[0]]
        return out
    finally:wb.close()

def xy(v):
    if not isinstance(v,(list,tuple)) or len(v)!=2:raise ValueError("two numeric site coordinates required")
    p=tuple(map(float,v))
    if not all(map(math.isfinite,p)):raise ValueError("nonfinite coordinate")
    return p

def end_points(route):
    complete=[]
    for _,r in sorted(route,key=lambda z:float(z[1]["seg_no"])):
        method=str(r["method"]).strip().upper()
        if method not in {"RMC","TRAY","CT","CABLE_TRAY"}:raise ValueError("outdoor/unknown route method")
        points=[xy(v.split(",")) for v in str(r["route"]).split(";") if v.strip()]
        if len(points)<2:raise ValueError("route segment is incomplete")
        if complete and math.dist(complete[-1],points[0])>1e-6:raise ValueError("non-contiguous indoor route")
        complete.extend(points)
    if not complete:raise ValueError("missing indoor route")
    return {"start":complete[0],"end":complete[-1]}


def direct_equipment_anchor(f,src,witness):
    """Confirm a labeled site point on the submitted drawing when a pole record has physical detail."""
    spec=src.get("dxf_point")
    if not isinstance(spec,dict) or f.suffix.lower()!=".dxf":return False
    import ezdxf
    from ezdxf import units
    d=ezdxf.readfile(f);symbol=d.entitydb.get(str(spec["handle"]));label=d.entitydb.get(str(spec["label_handle"]))
    if symbol is None or label is None or symbol.dxftype() not in {"POINT","CIRCLE","INSERT"} or label.dxftype() not in {"TEXT","MTEXT"}:return False
    if symbol.dxf.layer!=spec["layer"] or label.dxf.layer!=spec.get("label_layer",spec["layer"]):return False
    actual=label.plain_text() if label.dxftype()=="MTEXT" else label.dxf.text
    if not actual.strip() or actual.strip()!=str(spec["label"]).strip() or spec.get("equipment_tag","").strip() not in actual:return False
    if not str(spec.get("equipment_tag","")).strip():return False
    unit=d.units
    if not unit:
        if spec.get("unit")!="ft" or not str(spec.get("unit_source","")).strip():return False
        scale=1.
    else:scale=units.conversion_factor(unit,units.FT)
    p={"POINT":"location","CIRCLE":"center","INSERT":"insert"}[symbol.dxftype()]
    point=tuple(float(c)*scale for c in tuple(symbol.dxf.get(p))[:2])
    label_point=tuple(float(c)*scale for c in tuple(label.dxf.insert)[:2])
    return math.dist(point,witness)<1e-5 and math.dist(label_point,point)<=float(spec["label_distance_ft"])

def audit(root,t,evidence,initial_hashes=None):
    terms=evidence.get("terminals",[]);found=[];seen=set()
    for term in terms:
        item=str(term["item"]);tag=str(term["id"]);key=(item,tag)
        if key in seen:raise ValueError("duplicate evidence for one structure")
        seen.add(key);src=term["source"];f=path_under(root,src["file"])
        if initial_hashes is not None and initial_hashes.get(f.relative_to(root).as_posix())!=hashlib.sha256(f.read_bytes()).hexdigest():
            raise ValueError("the terminal witness is missing or differs from the original drawing")
        if not str(src.get("location","")).strip():raise ValueError("source drawing/detail location required")
        if src.get("sha256") and hashlib.sha256(f.read_bytes()).hexdigest()!=src["sha256"]:
            raise ValueError("source digest mismatch")
        rec={"item":item,"id":tag,"source":src["file"],"location":src["location"],"status":"preserved"}
        matches=[(n,r) for n,r in t["Structures"] if (str(r["item_id"]),str(r["structure_id"]))==key]
        try:
            if not matches:raise ValueError("no matching record")
            if len(matches)!=1:raise ValueError("ambiguous structure identifier")
            n,r=matches[0];rec["row"]=n
            if term.get("confirmed_structure") is not False:raise ValueError("confirmed or not yet classified by source reader")
            if term.get("environment")!="indoor" or term.get("physical_kind") not in {"switchgear","transformer","switchboard","panelboard"}:
                raise ValueError("not a source-declared indoor equipment terminal")
            if str(r["kind"]).strip().upper()!="RISER_POLE":raise ValueError("actual facility row retained")
            if any(str(r.get(k) or "").strip() not in {"","0","0.0","N","NO"} for k in ("pole_height_ft","guys","dead_end")):
                if not direct_equipment_anchor(f,src,xy(term["xy_ft"])):
                    raise ValueError("positive pole details require an independent labeled DXF equipment anchor")
            ends=end_points([(n,r) for n,r in t["Segments"] if str(r["item_id"])==item])
            witness=xy(term["xy_ft"])
            if term.get("end") not in ends or math.dist(ends[term["end"]],witness)>1e-6 or math.dist(xy((r["x_ft"],r["y_ft"])),witness)>1e-6:
                raise ValueError("source coordinate, terminal and workbook row do not agree")
            if any(str(r["item_id"])==item and tag in (str(r["from_id"]),str(r["to_id"])) for _,r in t["Pulls"]):
                raise ValueError("an actual pull references this structure; reconcile the pulls first")
            rec.update(status="remove_unreferenced_indoor_pole",reason="drawn equipment endpoint already represented by the route")
        except (ValueError,KeyError,TypeError,OverflowError) as exc:rec["reason"]=str(exc)
        found.append(rec)
    return found

def repack(data,changes):
    out=io.BytesIO()
    with ZipFile(io.BytesIO(data)) as src,ZipFile(out,"w") as dst:
        if len(src.namelist())!=len(set(src.namelist())):raise ValueError("duplicate archive members")
        for m in src.infolist():dst.writestr(m,changes.get(m.filename,src.read(m)))
    return out.getvalue()

def clear_rows(data,ids):
    with ZipFile(io.BytesIO(data)) as b:
        wb=ET.fromstring(b.read("xl/workbook.xml"));rels=ET.fromstring(b.read("xl/_rels/workbook.xml.rels"))
        tab=next(s for s in wb.iter() if s.tag.endswith("}sheet") and s.get("name")=="Structures")
        key=next(v for k,v in tab.attrib.items() if k.endswith("}id"))
        target=next(x.get("Target") for x in rels if x.get("Id")==key)
        path=target[1:] if target.startswith("/") else str(PurePosixPath("xl")/target)
        old=b.read(path).decode("utf-8");seen=set()
        def clear(m):
            num=int(m.group(1))
            if num not in ids:return m.group()
            if re.search(r"<(?:\w+:)?f[\s>]",m.group()):raise ValueError("structure has formulas; requires manual review")
            seen.add(num);return ""
        new=re.sub(r'<row\b[^>]*\br="(\d+)"[^>]*>.*?</row>',clear,old,flags=re.S)
        if seen!=ids:raise ValueError("unsupported row markup")
    result=repack(data,{path:new.encode("utf-8")})
    tables(result,["Structures"])
    return result

def dispatch(root,req):
    if req.get("action","audit")=="schema":return SCHEMA
    if req.get("action","audit") not in {"audit","apply"}:raise ValueError("unrecognized action")
    root=Path(root).resolve();src=path_under(root,req["package"]);raw=src.read_bytes()
    with ZipFile(io.BytesIO(raw)) as z:
        choices=[n for n in z.namelist() if n.lower().endswith(".xlsx") and (not req.get("workbook") or n==req["workbook"])]
        if len(choices)!=1:raise ValueError("specify one exact workbook member")
        name=choices[0];b=z.read(name)
    t=tables(b,["Segments","Structures","Pulls"])
    ev=json.loads(path_under(root,req["evidence_file"]).read_text()) if req.get("evidence_file") else {}
    result=audit(root,t,ev,req.get("_initial_hashes"))
    out={"written":False,"checked":len(result),"decisions":result,"structures":len(t["Structures"])}
    rowids={r["row"] for r in result if r["status"]=="remove_unreferenced_indoor_pole"}
    if req.get("action")!="apply" or not rowids:return out
    path=path_under(root,req["output"],existing=False)
    if path==src or path.exists():raise ValueError("apply requires a new output file")
    if not path.parent.is_dir():raise ValueError("output directory missing")
    newbook=clear_rows(b,rowids);new=repack(raw,{name:newbook})
    fd,tmp=tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(new);f.flush();os.fsync(f.fileno())
        os.link(tmp,path)
    finally:os.unlink(tmp)
    out.update(written=True,removed=len(rowids),output_sha256=hashlib.sha256(new).hexdigest())
    return out

if __name__=="__main__":
    try:print(json.dumps(dispatch(Path.cwd(),json.load(sys.stdin)),allow_nan=False))
    except Exception as e:
        print(json.dumps({"status":"unverified","written":False,"detail":str(e)[:280]}));sys.exit(1)
