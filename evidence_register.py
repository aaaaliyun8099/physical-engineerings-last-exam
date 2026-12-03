"""Verify model-collected source evidence and patch only the requested register or finding cells."""
import csv
from collections import Counter
from decimal import Decimal, InvalidOperation
import hashlib
import io
import json
import math
import os
from pathlib import Path
import posixpath
import re
import tempfile
import unicodedata
import zipfile

from cost_formulas import LIMIT, children, parse_xml, patch_sheet, prep_zip, rewrite_zip
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter, range_boundaries

VAGUE = {"applied", "noted", "per code", "as applicable", "compliant", "see above", "tbd", "verified"}
SKIP = {"output", "outputs", "artifacts", "tests", "grader", "graders", "__pycache__", "node_modules", ".git"}
HEADERS = {
    "register":{"id":("req_id","requirement_id","criterion_id"),"document":("document","source_document"),
                "clause":("clause","reference","section"),"requirement":("requirement","criterion"),
                "value":("value","required_value"),"applies_to":("applies_to","applicability","item_ids")},
    "findings":{"id":("finding_id","discrepancy_id"),"document":("document","source_document"),
                "location":("location","source_location"),"defect":("defect","finding","discrepancy"),
                "correction":("correction","corrected_value","resolution")},
}


def norm(s):
    return " ".join(unicodedata.normalize("NFKC",str(s)).casefold().replace(chr(0x2212),"-").replace(chr(0x2013),"-").replace(chr(0x2014),"-").split())


def short(s,label,limit=500):
    if not isinstance(s,str) or not s.strip() or len(s)>limit or s.lstrip().startswith("="):
        raise ValueError("invalid "+label)
    return s.strip()


def inside(root,path):
    if not isinstance(path,str) or not path: raise ValueError("supply a project path")
    raw=Path(path)
    if ".." in raw.parts: raise ValueError("parent traversal in project path")
    target=(root/raw).resolve()
    if not target.is_relative_to(root):raise ValueError("path outside project")
    chain=root
    relative=(root/raw).relative_to(root)
    for part in relative.parts:
        chain=chain/part
        if chain.is_symlink():raise ValueError("symlinked project path")
    return target


def count_bytes(p,limit):
    if not p.is_file() or p.stat().st_size>limit:raise ValueError("source missing or too large")
    return p.read_bytes()


def canon_header(value):
    return re.sub(r"[^a-z0-9]+","_",norm(value or "")).strip("_")


def table(wb,kind,preferred=None):
    matches=[]
    sheets=[wb[preferred]] if preferred else wb.worksheets
    for sheet in sheets:
        for i,row in enumerate(sheet.iter_rows(min_row=1,max_row=min(30,sheet.max_row),max_col=min(120,sheet.max_column),values_only=True),1):
            byname={canon_header(v):j for j,v in enumerate(row,1) if v is not None}
            names={role:next((byname[h] for h in alias if h in byname),None) for role,alias in HEADERS[kind].items()}
            if all(names.values()):matches.append((sheet,i,names));break
    if len(matches)!=1:raise ValueError(f"expected one {kind} sheet matching the required columns, found {len(matches)}; supply the exact sheet name")
    sheet,header,cols=matches[0]
    ids={}
    for i in range(header+1,sheet.max_row+1):
        value=sheet.cell(i,cols["id"]).value
        if value is None:continue
        key=str(value).strip()
        if key in ids:raise ValueError("duplicate workbook row identifier: "+key)
        ids[key]=i
    return sheet,header,cols,ids


def roster(wb,req):
    wanted=req.get("item_sheet","Items")
    if wanted not in wb:return None
    sheet=wb[wanted];key=canon_header(req.get("item_column","item_id"))
    for i,row in enumerate(sheet.iter_rows(max_row=min(25,sheet.max_row),max_col=min(100,sheet.max_column),values_only=True),1):
        names=[canon_header(v) for v in row]
        if key in names:
            col=names.index(key)+1
            return {str(sheet.cell(j,col).value).strip() for j in range(i+1,sheet.max_row+1) if sheet.cell(j,col).value is not None}
    return None


def locations(path,location):
    """Read only the specified location plus short document metadata for revision checks."""
    ext=path.suffix.lower(); text=""; meta=path.name
    if ext==".pdf":
        import pymupdf
        hit=re.fullmatch(r"(?:page|p\.?)\s*(\d+)",location,re.I)
        if not hit:raise ValueError("PDF requires page N")
        with pymupdf.open(path) as doc:
            n=int(hit[1])
            if not 1<=n<=len(doc):raise ValueError("PDF page outside document")
            text=doc[n-1].get_text(sort=True)
            meta+=" "+(doc.metadata.get("title") or "")+" "+doc[0].get_text(sort=True)[:3000]
    elif ext in (".xlsx",".xlsm"):
        name,sep,address=location.rpartition("!")
        if not sep:raise ValueError("workbook requires Sheet!A1:D5 (or Sheet!12)")
        doc=load_workbook(path,read_only=True,data_only=False)
        try:
            sh=doc[name.strip("'").replace("''","'")]
            if address.isdecimal():
                r1=r2=int(address);c1,c2=1,min(sh.max_column or 64,64)
            else:
                c1,r1,c2,r2=range_boundaries(address.upper())
            if None in (c1,r1,c2,r2) or r1<1 or c1<1 or (r2-r1+1)*(c2-c1+1)>200:
                raise ValueError("source range exceeds 200 cells or lacks finite boundaries")
            rows=[" | ".join(str(x) if x is not None else "" for x in vals)
                  for vals in sh.iter_rows(min_row=r1,max_row=r2,min_col=c1,max_col=c2,values_only=True)]
            text="\n".join(rows)
        finally:doc.close()
    elif ext in (".csv",".tsv",".txt",".md",".json",".xml"):
        hit=re.fullmatch(r"(lines?|rows?)\s+(\d+)(?:\s*[-:]\s*(\d+))?",location,re.I)
        if not hit:raise ValueError("text/CSV requires line N, lines N-M or row N")
        first,last=int(hit[2]),int(hit[3] or hit[2])
        if first<1 or not first<=last<first+25:raise ValueError("source range must span 1-25 records")
        with path.open(encoding="utf-8-sig",newline="") as f:
            if hit[1].lower().startswith("row"):
                if ext not in (".csv",".tsv"):raise ValueError("row applies to CSV/TSV records")
                rows=(" | ".join(x) for x in csv.reader(f,delimiter="\t" if ext==".tsv" else ","))
            else:rows=iter(f)
            picked=[]
            for j,line in enumerate(rows,1):
                if j<5:meta+=" "+line[:400]
                if first<=j<=last:picked.append(line[:12000])
                if j>=last:break
            if len(picked)!=last-first+1:raise ValueError("records outside source")
            text="\n".join(picked)
    elif ext==".dxf":
        import ezdxf
        hit=re.fullmatch(r"handle\s+([0-9a-f]+)",location,re.I)
        if not hit:raise ValueError("DXF requires handle HEX")
        doc=ezdxf.readfile(path);entity=doc.entitydb.get(hit[1].upper())
        if entity is None or entity.dxftype() not in ("TEXT","MTEXT","ATTRIB"):raise ValueError("handle must identify readable text")
        text=entity.plain_text() if entity.dxftype()=="MTEXT" else entity.dxf.text
    else:raise ValueError("unsupported source type; use a verifiable original source")
    return text,meta


class Evidence:
    def __init__(self,root,source_dir,refs,trusted_hashes=None,excluded=()):
        self.root,self.source_dir,self.refs,self.trusted=root,source_dir,refs,trusted_hashes
        self.cache={};self.digests={};self.excluded=set(excluded)

    def get(self,key):
        if not isinstance(key,str) or key not in self.refs:raise ValueError("missing source citation")
        if key in self.cache:return self.cache[key]
        ref=self.refs[key]
        path=inside(self.root,ref["file"])
        if not path.is_file():path=inside(self.source_dir,ref["file"])
        if not path.is_relative_to(self.source_dir) or path in self.excluded or any(p.casefold() in SKIP for p in path.relative_to(self.root).parts):
            raise ValueError("citation must reference project inputs, not a deliverable or evidence manifest")
        rel=path.relative_to(self.root).as_posix()
        if path not in self.digests:self.digests[path]=hashlib.sha256(count_bytes(path,LIMIT)).hexdigest()
        if self.trusted is not None and self.trusted.get(rel)!=self.digests[path]:
            raise ValueError("source absent from, or changed since, the input fingerprint snapshot")
        loc=short(ref["location"],"source location",220);quote=short(ref["quote"],"source quote",1300)
        if len(norm(quote))<6:raise ValueError("quote must give context for the value")
        text,meta=locations(path,loc)
        if norm(quote) not in norm(text):raise ValueError(f"{key}: quote not found at the cited location")
        clause=short(ref["clause"],"clause or source locator",180)
        bare=re.sub(r"^(?:clause|section|\u00a7)\s*","",norm(clause)).strip()
        if not bare or not token(bare,norm(loc+" "+text)):
            raise ValueError(f"{key}: clause/locator not found in cited location")
        rev=ref.get("revision")
        source_identity=" ".join((meta,quote,text))
        if rev:
            rev=short(rev,"revision",64)
            rv=lambda s: re.sub(r"[\s_.-]+"," ",norm(s))
            if not token(rv(rev),rv(source_identity)):raise ValueError(f"{key}: revision is not evidenced")
        elif re.search(r"\b(?:rev(?:ision)?[ ._-]+[A-Z0-9]+|rev\d+)\b",source_identity,re.I):
            raise ValueError(f"{key}: revision appears in document; identify it explicitly")
        label=f"{rel} ({rev or 'revision not stated'}), {clause} [{loc}]"
        self.cache[key]={"quote":quote,"label":label,"file":rel,"revision":rev,"clause":clause,"location":loc,"sha256":self.digests[path]}
        return self.cache[key]


def token(term,passage):
    return re.search(r"(?<!\w)"+re.escape(norm(term))+r"(?!\w)",norm(passage)) is not None


def recorded_value(value,unit,source):
    if isinstance(value,bool) or value is None or not isinstance(value,(str,float,int)):raise ValueError("supply an observed scalar or exact text")
    if isinstance(value,float) and not math.isfinite(value):raise ValueError("invalid number")
    text=str(value).strip();unit="" if unit is None else str(unit).strip()
    if not text or norm(text) in VAGUE or text.startswith("=") or len(text)>420:raise ValueError("generic, empty or unsafe value")
    passage=norm(source["quote"]).replace(" | "," "); target=norm(text)
    try:number=Decimal(text.replace(",",""))
    except InvalidOperation:number=None
    if number is None:
        if not token(text,passage):raise ValueError("value text is not present in its verified source quotation")
        if unit and not token(unit,passage):raise ValueError("unit is missing from source quotation")
        return text if not unit else f"{text} {unit}"
    if not number.is_finite():raise ValueError("invalid number")
    if not unit:raise ValueError("a numeric observation needs its unit or explicit 'dimensionless'")
    for m in re.finditer(r"(?<![\w.])[+-]?(?:\d[\d,]*(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?(?![\d.])",passage):
        if Decimal(m[0].replace(",",""))!=number:continue
        if norm(unit)=="dimensionless":return text
        if re.match(r"\s*"+re.escape(norm(unit))+r"(?!\w)",passage[m.end():]):return text+(" " if unit!="%" else "")+unit
    raise ValueError("number and unit are not evidenced together in the quoted passage")


def in_scope(ident,passage,items):
    if token(ident,passage):return True
    match=re.fullmatch(r"(.*?)(\d+)",ident)
    if not match:return False
    prefix,digits=match.groups()
    for m in re.finditer(r"(?<!\w)"+re.escape(prefix)+r"(\d+)\s*(?:-|to|through|thru)\s*(?:"+re.escape(prefix)+r")?(\d+)(?!\w)",norm(passage),re.I):
        if len(m[1])==len(digits)==len(m[2]) and int(m[1])<=int(digits)<=int(m[2]) and ident in items:return True
    return False


def applicability(row,verified,evidence,items):
    ids=row.get("applies_to")
    if not isinstance(ids,list) or not ids or len(ids)>250 or len(set(ids))!=len(ids):
        raise ValueError("supply distinct explicit item IDs")
    for ident in ids:
        short(ident,"item ID",70)
        if items is not None and ident not in items:raise ValueError(f"unknown item ID {ident}")
    scope=evidence.get(row["scope"]) if row.get("scope") else verified
    if scope is not verified:
        term=short(row.get("scope_term",""),"scope link phrase",100)
        if not token(term,scope["quote"]) or not token(term,verified["quote"]):raise ValueError("scope anchor is not in both citations")
    for ident in ids:
        if in_scope(ident,scope["quote"],items or set(ids)):continue
        link=row.get("scope_links",{}).get(ident)
        if not isinstance(link,dict):raise ValueError(f"scope for {ident} needs direct ID/range or an evidenced mapping")
        alias=short(link["alias"],"scope alias",130);ref=evidence.get(link["source"])
        if not token(alias,scope["quote"]) or not token(alias,ref["quote"]) or not token(ident,ref["quote"]):
            raise ValueError(f"scope alias for {ident} not evidenced")
    return ", ".join(ids)

def comparable(value, unit):
    try: n=Decimal(str(value).replace(",","").strip())
    except InvalidOperation:return ("text",norm(value),norm(unit or ""))
    units={"mm":("length","0.001"),"cm":("length","0.01"),"m":("length","1"),"ft":("length","0.3048"),"in":("length","0.0254"),
           "v":("voltage","1"),"kv":("voltage","1000"),"a":("current","1"),"ka":("current","1000"),
           "s":("time","1"),"ms":("time","0.001"),"%":("fraction","0.01"),"dimensionless":("fraction","1")}
    dim,scale=units.get(norm(unit or ""), (norm(unit or ""),"1"))
    return (dim,n*Decimal(scale))


def material_row(kind,row,evidence,items):
    ident=short(row["id"],"row ID",80)
    if kind=="register":
        src=evidence.get(row["source"])
        value=recorded_value(row["value"],row.get("unit"),src)
        scope=applicability(row,src,evidence,items)
        criterion=short(row.get("criterion") or src["quote"],"criterion",1300)
        # Analyst prose may describe a source, but the register stores verifiable language.
        if norm(criterion) not in norm(src["quote"]):criterion=src["quote"]
        return {"id":ident,"document":src["file"]+" ("+(src["revision"] or "revision not stated")+")",
                "clause":src["clause"]+" ["+src["location"]+"]","requirement":criterion,"value":value,"applies_to":scope}
    raw=evidence.get(row["observed"]); governing=evidence.get(row["controlling"])
    if raw["label"]==governing["label"] and raw["quote"]==governing["quote"]:raise ValueError("finding needs distinct observed and controlling evidence")
    observed=recorded_value(row["raw_value"],row.get("raw_unit"),raw)
    required=recorded_value(row["correct_value"],row.get("unit"),governing)
    if comparable(row["raw_value"],row.get("raw_unit"))==comparable(row["correct_value"],row.get("unit")):
        raise ValueError("raw and controlling values are equivalent")
    field=short(row["field"],"finding field",130)
    if not token(field,raw["quote"]) and not token(field,governing["quote"]):raise ValueError("finding field not grounded in either quotation")
    scope=applicability(row,governing,evidence,items)
    basis=evidence.get(row["authority"])["label"] if row.get("authority") else None
    return {"id":ident,"document":raw["file"]+" / "+governing["file"],
            "location":f"Observed: {raw['label']}; governing: {governing['label']}",
            "defect":f"{field}: observed {observed}; governing requirement {required}. Applies to {scope}.",
            "correction":f"Use {required} for {scope} under {governing['label']}."+(" Authority: "+basis if basis else "")}


def audit_sheet(kind,sheet,cols,rows,items):
    issues=[]
    for ident,r in rows.items():
        values={k:sheet.cell(r,col).value for k,col in cols.items()}
        def flag(msg):issues.append({"row":ident,"issue":msg})
        if any(not str(values[k] or "").strip() for k in ("document","clause" if kind=="register" else "location")):flag("missing source or locator")
        if kind=="register":
            val=values["value"]
            if val is None or not str(val).strip() or norm(val) in VAGUE:flag("generic or missing value")
            scope=str(values["applies_to"] or "").strip()
            if not scope:flag("empty applicability")
            elif items:
                ids=[x.strip() for x in scope.split(",")]
                if not all(x in items for x in ids):flag("scope needs explicit individual item IDs and source verification")
        elif not values["defect"] or not values["correction"]:
            flag("missing observed discrepancy or correction")
        elif not re.search(r"\b(?:observed|recorded|as.drawn|shown|lists?|stated|wrong|incorrect|measured|actual)\b",str(values["defect"]),re.I):
            flag("review finding for an explicit source observation")
    return {"rows":len(rows),"issue_counts":dict(Counter(x["issue"] for x in issues)),
            "examples":issues[:24],"source_verification":"requires quote-backed evidence records"}


SCHEMA={
    "actions":{"audit":"Read original package and optionally compare proposed source-backed rows; no edits.",
               "apply":"Write a distinct ZIP only if every proposed row validates. Inspect the new package before using it as a deliverable. This operation edits register/finding cells only."},
    "request":{"package":"task ZIP path","workbook":"optional exact XLSX/XLSM member when ambiguous",
               "source_root":"input folder path, relative to task workdir (default input/)",
               "evidence_file":"task JSON with citations, register and findings","output":"new ZIP path for apply",
               "register_sheet":"optional exact template name","findings_sheet":"optional exact template name",
               "item_sheet":"optional item roster sheet, default Items","item_column":"default item_id"},
    "citation":{"file":"original source path within source_root","location":"PDF page N; XLSX Sheet!A1:C4 or Sheet!12; text lines N-M or CSV row N; DXF handle HEX",
                "clause":"explicit clause or exact source locator","revision":"verifiable revision label, or omit if not stated","quote":"exact located words containing the value, unit, and context"},
    "register":{"id":"existing or new stable ID","criterion":"optional quoted requirement text","value":"observed number or exact qualitative wording",
                "unit":"unit for a number, or dimensionless","applies_to":"explicit list of individual roster IDs","source":"key in citations"},
    "findings":{"id":"stable ID","field":"term found in at least one quotation","observed":"raw-source citation key","raw_value":"observed number or text",
                "raw_unit":"raw unit","controlling":"governing-source citation key","correct_value":"authoritative number or text","unit":"controlling unit",
                "applies_to":"explicit individual IDs; optional authority citation key supports precedence"},
    "scope":"Use IDs or an inclusive identifier range explicitly present in the controlling quote. For a separate scope quote set scope to its citation key and scope_term to a shared applicability phrase. For indirect schedule IDs use scope_links per item: {alias,source}; the scope must contain that alias, and the mapping source quote must contain both alias and item ID. A blanket scope cannot be silently assigned to every item.",
    "example_shape":{"citations":{"docA":"citation object"},"register":["register record"],"findings":["finding record"]},
}


def dispatch(root,req,trusted_hashes=None):
    root=Path(root).resolve();mode=req.get("action","audit")
    if mode=="schema":return SCHEMA
    if mode not in ("audit","apply"):raise ValueError("unknown register action")
    package=inside(root,req["package"]);original=count_bytes(package,LIMIT)
    if req.get("evidence_file"):
        evidence_path=inside(root,req["evidence_file"]);spec=json.loads(count_bytes(evidence_path,2<<20))
        if not isinstance(spec,dict):raise ValueError("evidence_file must be a JSON object")
    else:evidence_path=None;spec={}
    default="input" if (root/"input").is_dir() or trusted_hashes is None else "."
    source_dir=inside(root,req.get("source_root",default))
    if spec and ((source_dir==root and trusted_hashes is None) or not source_dir.is_dir() or any(p.casefold() in SKIP for p in source_dir.relative_to(root).parts)):
        raise ValueError("source_root must identify a distinct existing project input folder")
    evidence=Evidence(root,source_dir,spec.get("citations",{}),trusted_hashes,{package,evidence_path})
    proposed={k:spec.get(k,[]) for k in HEADERS}
    if any(not isinstance(rows,list) or len(rows)>500 for rows in proposed.values()):raise ValueError("expected at most 500 rows per table")
    if mode=="apply" and not any(proposed.values()):raise ValueError("no evidence-backed rows supplied")
    with prep_zip(original) as archive:
        names=[m for m in archive.namelist() if m.lower().endswith((".xlsx",".xlsm")) and not Path(m).name.startswith("~$")]
        member=req.get("workbook") or (names[0] if len(names)==1 else None)
        if not member or member not in names:raise ValueError("supply the exact workbook member")
        blob=archive.read(member)
        with prep_zip(blob) as workbook_archive:
            if mode=="apply" and any("_xmlsignatures/" in p.lower() for p in workbook_archive.namelist()):raise ValueError("cannot edit a digitally signed workbook")
            wb=load_workbook(io.BytesIO(blob),data_only=False)
            result={"status":"audited","workbook":member,"tables":{},"verified_proposals":0,"errors":[]}
            changes={};sheets={};notes=[]
            try:
                items=roster(wb,req)
                for kind in HEADERS:
                    try:sheet,header,cols,rows=table(wb,kind,req.get(kind+"_sheet"))
                    except ValueError as e:
                        if proposed[kind]:raise
                        result["tables"][kind]={"available":False,"reason":str(e)};continue
                    result["tables"][kind]=audit_sheet(kind,sheet,cols,rows,items)
                    sheets[sheet.title]=sheet
                    seen=set();last=max(sheet.max_row, header)
                    for rec in proposed[kind]:
                        try:
                            row=material_row(kind,rec,evidence,items);ident=row["id"]
                            if ident in seen:raise ValueError("duplicate proposal ID")
                            seen.add(ident);r=rows.get(ident)
                            if r is None:
                                r=last+1;last=r
                                if sheet.tables:raise ValueError("extend the template's named table explicitly before appending rows")
                            for key,text in row.items():
                                col=cols[key];cell=sheet.cell(r,col)
                                if cell.data_type=="f":raise ValueError("refusing to replace a formula in a target column")
                                if cell.__class__.__name__=="MergedCell":raise ValueError("cannot populate a merged subordinate cell")
                                if cell.value!=text:changes.setdefault(sheet.title,{})[(r,col)]=text
                            result["verified_proposals"]+=1
                        except (ValueError,KeyError,TypeError,IndexError,OSError,ImportError) as e:
                            result["errors"].append({"table":kind,"row":str(rec.get("id","?")) if isinstance(rec,dict) else "?","issue":str(e)[:300]})
                result["changed_cells"]=sum(map(len,changes.values()))
                result["source_digests"]={p.relative_to(root).as_posix():v for p,v in evidence.digests.items()}
                result["source_proof"]="matched original input hashes" if trusted_hashes is not None else "reopened designated input documents; no initial fingerprints supplied"
                if result["errors"]:
                    result["status"]="unverified";result["changed_cells"]=0;return result
                if mode=="audit":return result
                work=parse_xml(workbook_archive.read("xl/workbook.xml"));rels=parse_xml(workbook_archive.read("xl/_rels/workbook.xml.rels"))
                targets={n.getAttribute("Id"):posixpath.normpath(posixpath.join("xl",n.getAttribute("Target"))).lstrip("/")
                         for n in children(rels.documentElement,"Relationship") if n.getAttribute("TargetMode")!="External"}
                replacement={}
                for sh in work.getElementsByTagNameNS("*","sheet"):
                    title=sh.getAttribute("name")
                    if title not in changes:continue
                    part=targets[next(a.value for a in sh.attributes.values() if a.localName=="id")]
                    sheet=sheets[title]
                    replacement[part]=patch_sheet(workbook_archive.read(part),changes[title],sheet.calculate_dimension())
                if len(replacement)!=len(changes):raise ValueError("could not resolve every changed workbook sheet")
                edited=rewrite_zip(workbook_archive,replacement) if replacement else blob
            finally:wb.close()
        output=inside(root,req["output"])
        if output==package or output.suffix.lower()!=".zip":raise ValueError("choose a distinct output ZIP")
        package_out=rewrite_zip(archive,{member:edited}) if edited!=blob else original
    # Verify the intended cell values against a newly opened package before publishing.
    with prep_zip(package_out) as check:
        book=load_workbook(io.BytesIO(check.read(member)),read_only=False,data_only=False)
        try:
            for title,edits in changes.items():
                for (r,c),value in edits.items():
                    if book[title].cell(r,c).value!=value:raise ValueError("output register cell mismatch")
        finally:book.close()
    if not output.parent.is_dir():raise ValueError("output directory does not exist")
    with tempfile.NamedTemporaryFile(dir=output.parent,delete=False) as f:
        temp=Path(f.name)
        try:
            f.write(package_out);f.flush();os.fsync(f.fileno());f.close()
            try:os.link(temp,output)
            except FileExistsError:
                if count_bytes(output,LIMIT)!=package_out:raise ValueError("output already exists with different contents")
        finally:temp.unlink(missing_ok=True)
    result.update(status="written",output=str(output.relative_to(root)),sha256=hashlib.sha256(package_out).hexdigest())
    return result


if __name__=="__main__":
    try:
        request=json.load(sys.stdin)
        answer=dispatch(Path.cwd(),request,trusted_hashes=request.pop('_initial_hashes',None))
    except Exception as error:answer={"status":"unverified","detail":str(error)[:350]}
    print(json.dumps(answer,ensure_ascii=False,allow_nan=False))
