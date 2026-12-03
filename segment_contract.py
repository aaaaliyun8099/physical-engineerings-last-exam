"""Check segment method codes against the issued task's explicit vocabulary."""
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import sys


def normalized(text):
    return " ".join(re.findall(r"[a-z0-9]+",text.lower()))


def vocabulary(instruction):
    match=re.search(r"\bsegment methods?\s+(.+?)(?:;|\n\s*\n|$)",instruction,re.I|re.S)
    if not match:return {},set()
    block=match[1]
    desc={k:normalized(v) for k,v in re.findall(r"`([A-Z][A-Z0-9-]*)`\s*\(([^()]+)\)",block)}
    return desc,set(re.findall(r"`([A-Z][A-Z0-9-]*)`",block))


def equivalent_codes(texts, descriptions, allowed):
    by_name={}
    for text in texts:
        # A definition must appear in an actual source. A substring of a code
        # or resemblance between abbreviations is insufficient.
        for code,definition in re.findall(r"\b([A-Z][A-Z0-9-]{1,15})\s*\(([^()]{3,100})\)",text):
            by_name.setdefault(code,set()).add(normalized(definition))
    mapping={}
    for code,names in by_name.items():
        if code in allowed or len(names)!=1:continue
        matches=[c for c,definition in descriptions.items() if definition in names]
        if len(matches)==1:mapping[code]=matches[0]
    return mapping


def original_definitions(root, hashes):
    import pymupdf
    texts=[]
    for name,digest in hashes.items():
        p=root/name
        if re.search(r"(?:superseded|withdrawn|obsolete|(?:^|[_. -])draft(?:[_. -]|$))",name,re.I):continue
        if not re.search(r"(?:\brfp\b|(?:^|[_. -])rfp(?:[_. -]|$)|request.for.proposal)",p.name,re.I):continue
        if p.suffix.lower() not in (".pdf",".txt",".md"):continue
        if p.resolve()!=p or not p.is_relative_to(root) or not p.is_file():continue
        data=p.read_bytes()
        if hashlib.sha256(data).hexdigest()!=digest:continue
        if p.suffix.lower()==".pdf":
            with pymupdf.open(stream=data,filetype="pdf") as doc:
                texts.extend(page.get_text(sort=True) for page in doc)
        else:texts.append(data.decode("utf-8-sig",errors="replace"))
    return texts


def run(root,req):
    from openpyxl import load_workbook
    import cost_formulas as cf
    from formula_caches import refresh_formula_caches
    root=Path(root).resolve()
    desc,allowed=vocabulary(req['instruction'])
    if not allowed:return {"status":"not_applicable"}
    mode=req.get("action","audit")
    if mode not in ("audit","apply"):raise ValueError("unknown segment-contract action")
    mapping=equivalent_codes(original_definitions(root,req.get("initial_hashes",{})),desc,allowed)
    target=cf.bounded(req["path"],root)
    if not target.is_file() or target.stat().st_size>cf.LIMIT:raise ValueError("invalid study package")
    with cf.lock_for(target):
        raw=target.read_bytes()
        bundle=target.suffix.lower()==".zip"
        book,member=cf.get_workbook(raw,bundle,req.get("workbook"))
        wb=load_workbook(BytesIO(book),data_only=False,keep_links=False)
        try:
            if "Segments" not in wb.sheetnames:return {"status":"not_applicable"}
            sheet=wb["Segments"]
            headers={str(c.value or '').strip().lower():c.column for c in sheet[1]}
            if not {"method","item_id","route"}<=headers.keys():return {"status":"not_applicable"}
            edits={};invalid=[];accepted={};needed=set()
            for r in range(2,sheet.max_row+1):
                if sheet.cell(r,headers["item_id"]).value is None:continue
                cell=sheet.cell(r,headers["method"]);current=cell.value
                if current in allowed:continue
                if isinstance(current,str) and current in mapping and cell.data_type!="f":
                    edits[(r,cell.column)]=mapping[current]
                    accepted[current]=mapping[current]
                else:
                    needed.add(str(current))
                    invalid.append({"cell":cell.coordinate,"code":str(current)[:40]})
            result={"status":"needs_review" if invalid else "passed","allowed":sorted(allowed),
                    "verified_aliases":accepted,"equivalent_cells":len(edits),"unresolved_codes":sorted(needed),
                    "examples":invalid[:10],"written":False}
            if mode=="apply" and edits:
                with cf.prep_zip(book) as native:
                    if any(n.lower().startswith("_xmlsignatures/") for n in native.namelist()):
                        raise ValueError("cannot rewrite a signed workbook")
                patched=cf.patch_opc(book,wb,{"Segments":edits})
                patched,cache=refresh_formula_caches(patched)
                final=patched
                if bundle:
                    with cf.prep_zip(raw) as z:final=cf.rewrite_zip(z,{member:patched})
                cf.replace_file(target,raw,final)
                result.update(written=True,formula_cache=cache["status"])
            return result
        finally:wb.close()


if __name__=="__main__":
    try:
        root=Path.cwd();request=json.load(sys.stdin);result=run(root,request)
        if result.get("status")!="not_applicable":
            from trench_quantities import calculate
            try:result["trench_takeoff"]=calculate(root,request)
            except (ValueError,TypeError,KeyError,OSError) as ex:
                result["trench_takeoff"]={"status":"unverified","detail":str(ex)[:220]}
            from design_evidence import longitudinal
            try:
                result["longitudinal"]=longitudinal(root,request["path"],request.get("profile_spec"),request.get("initial_hashes",{}))
            except (ValueError,TypeError,KeyError,OSError) as ex:
                result["longitudinal"]={"status":"unverified","reason":str(ex)[:220]}
            from design_evidence import raceway
            try:
                result["raceway"]=raceway(root,request["path"],request.get("raceway_spec"),request.get("initial_hashes",{}))
            except (ValueError,TypeError,KeyError,OSError) as ex:
                result["raceway"]={"status":"unverified","reason":str(ex)[:220]}
    except Exception as exc:result={"status":"unverified","detail":str(exc)[:250]}
    print(json.dumps(result,allow_nan=False))
