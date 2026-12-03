"""Audit the physical designs in the final study package, using current task evidence."""
import json
from pathlib import Path


def longitudinal(root, package, spec_path, originals):
    from profile_review import audit_profile, route_rows
    root=Path(root).resolve()
    tag=lambda p:p.resolve().is_relative_to(root)
    path=(root/package).resolve()
    if not tag(path) or path.suffix.casefold()!='.zip':raise ValueError('invalid study package')
    rows=route_rows(path)
    buried=[i for i,segs in rows.items() if any(str(r.get('method','')).upper() in
            {'CE','UE','DB','HDD','JB','JS','CEDB','UEDB','DBC'} for r in segs)]
    if not buried:return {"status":"not_applicable"}
    src=(root/(spec_path or "work/underground-profile.json")).resolve()
    if not tag(src) or src.suffix.lower()!=".json":raise ValueError("invalid longitudinal profile path")
    if not src.is_file():
        from nominal_crossings import screen_nominal
        scan=screen_nominal(path,root,originals,max_rows=6)
        return {"status":"unverified","items":buried,"nominal":{k:scan.get(k) for k in ("count","priority_count","rows","pending")},
                "reason":"Use the reported nominal crossings to design and verify the actual underground profiles, including transitions and field confirmation."}
    if src.stat().st_size>12*1024*1024:raise ValueError("profile specification is too large")
    spec=json.loads(src.read_bytes())
    for name,cite in spec.get("sources",{}).items():
        p=(root/cite["path"]).resolve()
        if not tag(p) or not originals or originals.get(p.relative_to(root).as_posix())!=cite.get("sha256"):
            raise ValueError("source is absent from the original packet or has a different digest: "+str(name))
    result=audit_profile(spec,root,path)
    return {"status":result["status"],"reason":result.get("reason"),"items":[
        {k:r[k][:8] if isinstance(r[k],list) else r[k] for k in ("item","status","reason","failures") if k in r}
        for r in result.get("items",[])]}


SCHEMA={
    "sources":"keyed original PDF, survey CSV and drawing citations with path, sha256, location, and an exact quotation for numerical source rules",
    "limits":"crossing_clear_in, ordinary_cover_in, paved_bore_cover_in, unpaved_bore_cover_in, end_exception_ft, trench_side_clear_in, bedding_in, shield_depth_ft. Each has value and source.",
    "methods":"By submitted method: kind (encased or bore), outside_diameter_in keyed by nominal size, plus inside_spacing_in and outside_encasement_in for encased sections. Each dimension has value and source.",
    "survey":"source key and columns mapping id, point, x, y, top and od to original headings",
    "pavement":"original DXF source key and layer containing the relevant closed pavement polygons",
    "profiles":"By item: datum, datum_source, knots_ft_center_in as ordered [station_ft,center_depth_in] pairs, and turns with station_ft and radius_ft or vault. Use issued grade, actual route stationing and the intended 3D construction design.",
    "excluded_methods":"Above-ground methods require source-backed justification; use the actual methods and final ZIP."
}


def raceway(root,package,spec_file,originals):
    from io import BytesIO
    from zipfile import ZipFile
    import hashlib,re
    import pymupdf
    from openpyxl import load_workbook
    from submitted_raceway import dispatch
    root=Path(root).resolve();path=(root/package).resolve()
    if not path.is_relative_to(root):raise ValueError("unscoped study ZIP")
    with ZipFile(path) as arc:
        books=[n for n in arc.namelist() if n.lower().endswith('.xlsx')]
        if len(books)!=1:raise ValueError("expected one workbook")
        wb=load_workbook(BytesIO(arc.read(books[0])),read_only=True,data_only=True)
    def records(sheet):
        rows=iter(wb[sheet].values);cols=next(rows)
        return [dict(zip(cols,row)) for row in rows if row[0] is not None]
    try:
        indoor={r['item_id'] for r in records('Segments') if str(r.get('method','')).upper() in ('RMC','EMT')}
        pulls=records('Pulls') if indoor else []
    finally:wb.close()
    if not indoor:return {"status":"not_applicable"}
    src=(root/(spec_file or "work/raceway-fit.json")).resolve()
    if not src.is_relative_to(root) or src.suffix.lower()!=".json":raise ValueError("invalid source specification for raceway fit")
    if src.is_file():
        cfg=json.loads(src.read_bytes())
        todo=[cfg]
        while todo:
            value=todo.pop()
            if isinstance(value,dict):
                file=value.get("file")
                if isinstance(file,str):
                    match=(root/file).resolve()
                    if not match.is_relative_to(root) or originals.get(match.relative_to(root).as_posix())!=hashlib.sha256(match.read_bytes()).hexdigest():
                        raise ValueError("raceway calculation references an altered or missing original source")
                todo.extend(value.values())
            elif isinstance(value,list):todo.extend(value)
        full=dispatch(root,{"action":"audit","package":path.relative_to(root).as_posix(),"rules_file":src.relative_to(root).as_posix()})
        checked={str(r.get('item')) for r in full.get('items',[]) if r.get("status")=="passed"}
        gap=sorted(str(k) for k in indoor if str(k) not in checked)
        return {"status":full["status"] if not gap or full["status"]=="failed" else "unverified","needs_check":gap,
                "items":[{k:r[k] for k in ('item','status','cable_size','sets','reason','issues') if k in r} for r in full.get('items',[])]}
    bands={}
    for n,digest in originals.items():
        p=root/n
        if p.suffix.lower()!='.pdf' or not re.search(r'cable|TD[-_]',p.stem,re.I) or re.search(r'superseded|withdrawn|draft',n,re.I):continue
        if p.resolve()!=p or not p.is_relative_to(root) or not p.is_file() or p.stat().st_size>20*1024*1024:continue
        data=p.read_bytes()
        if hashlib.sha256(data).hexdigest()!=digest:continue
        with pymupdf.open(stream=data,filetype="pdf") as doc:
            if len(doc)>100:continue
            for ix,page in enumerate(doc):
                text=" ".join(page.get_text(sort=True).split())
                for lo,hi in re.findall(r'avoid\s+(?:conduit[- ]to[- ]cable\s+diameter\s+|jam(?:ming)?\s+)?ratios?\s*(?:D/d\s*)?between\s*([\d.]+)\s*and\s*(\d+(?:\.\d+)?)',text,re.I):
                    bands[(float(lo),float(hi))]=(p.name,ix+1)
    failures=[]
    if len(bands)==1:
        (lo,hi),source=next(iter(bands.items()))
        for row in pulls:
            v=row.get("jam_ratio")
            if row.get("item_id") in indoor and isinstance(v,(int,float)) and lo<v<hi:
                failures.append({"item":row['item_id'],"pull":row.get('pull_id'),"reported_ratio":v,"forbidden":[lo,hi],"source":source})
    return {"status":"failed" if failures else "unverified","items":sorted(indoor),"observed":failures[:12],
            "reason":"Independently check the purchased conduit inside diameter, selected cable outside diameter and conductor count against the final Pulls and Takeoff. Use verify_submitted_raceway with original catalog rows."}

if __name__=="__main__":
    import sys
    try:
        req=json.load(sys.stdin)
        if req.get("kind")=="raceway":
            from submitted_raceway import schema
            result=schema() if req.get("action")=="schema" else raceway(Path.cwd(),req["package"],req.get("spec_file"),req.get("_initial_hashes",{}))
        else:result=SCHEMA if req.get("action")=="schema" else longitudinal(Path.cwd(),req["package"],req.get("spec_file"),req.get("_initial_hashes",{}))
    except (ValueError,OSError,KeyError,TypeError) as exc:result={"status":"unverified","reason":str(exc)[:250]}
    print(json.dumps(result,allow_nan=False))
