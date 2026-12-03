"""Reconcile unit-priced trench quantities using the submitted route and issued sections."""
from collections import defaultdict
from io import BytesIO
import json
from math import dist, floor, isfinite, pi
from pathlib import Path
import re


def source_basis(root,hashes):
    from index_escalation import original_bytes
    import pymupdf
    docs=[root/k for k in hashes if k.lower().endswith(".pdf") and not re.search(r"superseded|withdrawn|obsolete|draft",k,re.I)]
    rfps=[p for p in docs if re.search(r"(?<![a-z])rfp(?![a-z])|request.for.proposal",p.stem,re.I)]
    quotes=[p for p in docs if re.search("supplier",p.stem,re.I) and re.search("quot",p.stem,re.I)]
    if len(rfps)!=1 or len(quotes)!=1:return None
    def pages(p):
        with pymupdf.open(stream=original_bytes(root,p,hashes),filetype="pdf") as doc:
            return [page.get_text(sort=True) for page in doc]
    raw=pages(rfps[0]);text=' '.join(' '.join(raw).split()).lower()
    def number(pattern):
        values={float(v) for v in re.findall(pattern,text)}
        if len(values)!=1:raise ValueError("ambiguous/missing issued section factor: "+pattern)
        return values.pop()
    if not all(k in text for k in ("duct envelope width","prismoidal volume","eb20-n / sch40-n","taken off once and allocated in equal shares")):return None
    k={
        "spacing":number(r"duct od \+ ([\d.]+) in between ducts"),
        "encasement":number(r"\(\+\s*([\d.]+) in concrete each side for ce\)"),
        "side_clear":number(r"trench bottom width = envelope width \+ ([\d.]+) in each side"),
        "bed":number(r"height \+ ([\d.]+) in bedding"),
        "slope_threshold":number(r"where the depth is ([\d.]+) ft or more"),
        "hole_w":number(r"precast outside plan ([\d.]+) x [\d.]+ ft"),
        "hole_l":number(r"precast outside plan [\d.]+ x ([\d.]+) ft"),
        "hole_d":number(r"excavation ([\d.]+) ft deep with"),
        "hole_clear":number(r"ft deep with ([\d.]+) ft clearance each side"),
    }
    diam={}
    for page in pages(quotes[0]):
        if "average od" not in page.casefold() or "average id" not in page.casefold():continue
        for m in re.finditer(r"(?im)^\s*(PVC Type EB-?20|PVC Schedule 40)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*$",page):
            method="CE" if "EB" in m[1].upper() else "UE"
            key=(method,float(m[2]));od=float(m[3])
            if key in diam and diam[key]!=od:raise ValueError("conflicting conduit OD")
            diam[key]=od
    if not diam:return None
    return k,diam,[rfps[0].name,quotes[0].name]


def numeric(value):
    n=float(value)
    if not isfinite(n) or n<0:raise ValueError("missing/negative physical dimension")
    return n


def bend_free_length(s):
    points=[tuple(float(v.strip()) for v in p.split(",")) for p in str(s).split(";") if p.strip()]
    if len(points)<2 or any(len(p)!=2 or not all(isfinite(x) for x in p) for p in points):raise ValueError("invalid route polyline")
    return sum(dist(a,b) for a,b in zip(points,points[1:]))


def excavation(segments,structures,params,diameters):
    qty=0.
    if not segments:raise ValueError("route unavailable")
    for row in segments:
        method=row["method"]
        if method in ("HDD","JS","JB","OH","DB"):continue  # separately priced bores, pole holes and direct-bury trenching
        if method not in ("CE","UE"):raise ValueError("unhandled route method")
        share=str(row.get("shared_with") or "").strip()
        if share:raise ValueError("shared trench requires confirmed cross-item allocation")
        nr,nc=numeric(row["duct_rows"]),numeric(row["duct_cols"])
        if not (nr and nc and nr.is_integer() and nc.is_integer()):raise ValueError("invalid duct array")
        od=diameters[(method,numeric(row["duct_size_in"]))]
        jacket=2*params["encasement"] if method=="CE" else 0
        width=nc*od+(nc-1)*params["spacing"]+jacket
        height=nr*od+(nr-1)*params["spacing"]+jacket
        depth=(numeric(row["cover_in"])+height+params["bed"])/12
        bottom=(width+2*params["side_clear"])/12
        protection=str(row.get("protective_system") or "").lower()
        if depth>=params["slope_threshold"] and protection in ("slope","sloping"):
            bottom+=depth*numeric(row["slope_h_per_v"])
        qty+=bend_free_length(row["route"])*bottom*depth/27
    for r in structures:
        if str(r["kind"]).upper()!="MH":continue
        d=params['hole_d'];w=params['hole_w']+2*params['hole_clear'];l=params['hole_l']+2*params['hole_clear']
        slope=numeric(r["slope_h_per_v"]) if str(r.get("protective_system") or "").casefold() in ("slope","sloping") else 0.
        area=lambda z:(w+2*slope*z)*(l+2*slope*z)
        qty+=d*(area(0)+4*area(d/2)+area(d))/162
    return qty


def calculate(root,req):
    from openpyxl import load_workbook
    import cost_formulas as cf
    from formula_caches import refresh_formula_caches
    root=Path(root).resolve()
    basis=source_basis(root,req.get("initial_hashes",{}))
    if basis is None:return {"status":"not_applicable","detail":"No uniquely identified section and conduit quotation"}
    params,diam,docs=basis
    path=cf.bounded(req["path"],root)
    if not path.is_file() or path.stat().st_size>cf.LIMIT:raise ValueError("invalid study package")
    with cf.lock_for(path):
        raw=path.read_bytes();body,member=cf.get_workbook(raw,True,req.get("workbook"))
        wb=load_workbook(BytesIO(body),data_only=False)
        try:
            def records(name):
                rows=iter(wb[name]);head=next(rows)
                return [({str(h.value):c.value for h,c in zip(head,row)}, {str(h.value):c for h,c in zip(head,row)})
                        for row in rows if row[0].value is not None]
            segs=defaultdict(list);structures=defaultdict(list);locations=defaultdict(set)
            for r,_ in records("Segments"):segs[r["item_id"]].append(r)
            for r,_ in records("Structures"):
                structures[r["item_id"]].append(r)
                if r["kind"]=="MH":locations[(r.get("x_ft"),r.get("y_ft"))].add(r["item_id"])
            shared={i for ids in locations.values() if len(ids)>1 for i in ids}
            take=records("Takeoff");edits={};reconciled={};incomplete={}
            for item,_ in records("Items"):
                i=item["item_id"];route=segs[i]
                if not any(r["method"] in ("CE","UE") for r in route):continue
                try:
                    if i in shared:raise ValueError("possible shared manhole; verify allocation")
                    target=excavation(route,structures[i],params,diam)
                    candidates=[(r,c) for r,c in take if (r['item_id'],r['type'],r['code'])==(i,item['recommended_type'],'EX-MACH')]
                    if len(candidates)!=1:raise ValueError("expected one unit-priced machine-excavation line")
                    row,cells=candidates[0];old=numeric(row['quantity'])
                    if old<=0 or str(row['unit']).upper()!='BCY':raise ValueError("no matching original bank-cubic-yard unit price")
                    fields=("quantity","labor_mh","labor_usd","equipment_usd","material_usd","subcontract_usd")
                    if any(cells[key].data_type=='f' for key in fields):raise ValueError("keep the estimator's formulas and reconcile their inputs")
                    amounts={key:numeric(row[key]) for key in fields[1:] if row[key] is not None}
                    if amounts.get('subcontract_usd',0) or amounts.get('material_usd',0):raise ValueError("line includes a separate material or subcontract allowance")
                    reconciled[i]={"from_bcy":old,"measured_bcy":round(target,4),"quantity_change_bcy":round(target-old,4)}
                    if abs(old-target)>.005:
                        amounts={k:v*target/old for k,v in amounts.items()};amounts['quantity']=target
                        for key,v in amounts.items():
                            c=cells[key];edits[(c.row,c.column)]=round(v,6)
                except (ValueError,KeyError,TypeError) as e:incomplete[i]=str(e)
            result={"status":"verified" if not incomplete else "partial","sources":docs,"unit":"BCY","recommended":reconciled,"unverified":incomplete,"written":False}
            if req.get("action")=="apply" and edits:
                with cf.prep_zip(body) as z:
                    if any(n.lower().startswith("_xmlsignatures/") for n in z.namelist()):raise ValueError("signed workbook")
                patched=cf.patch_opc(body,wb,{"Takeoff":edits})
                patched,cache=refresh_formula_caches(patched)
                with cf.prep_zip(raw) as z:final=cf.rewrite_zip(z,{member:patched})
                cf.replace_file(path,raw,final);result.update(written=True,cache=cache["status"])
            return result
        finally:wb.close()
