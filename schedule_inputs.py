"""Join a current numeric schedule to a submission using an independently verified project crosswalk."""
import hashlib
import io
import json
import os
from pathlib import Path
import posixpath
import re
import tempfile
import unicodedata
import zipfile
from decimal import Decimal, InvalidOperation

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter


def _si_text(x,what):
    if not isinstance(x,str) or not x.strip() or len(x)>500:raise ValueError("invalid "+what)
    return x.strip()


def _si_n(s):
    return " ".join(unicodedata.normalize("NFKC",str(s)).split()).casefold()


def _si_norm_revision(s):
    s=_si_n(s)
    s=re.sub(r"\b(?:revision|rev\.?)[\s_-]+","rev ",s)
    s=re.sub(r"\b(?:amendment|amd\.?)[\s_-]+","amd ",s)
    return s


def _si_contains(text,term):
    return re.search(r"(?<!\w)"+re.escape(term)+r"(?!\w)",text) is not None


def _si_path(root,name):
    p=Path(_si_text(name,"project file"))
    if ".." in p.parts:raise ValueError("parent traversal in project path")
    target=root/p
    if not target.is_relative_to(root):raise ValueError("path outside project")
    q=root
    for bit in target.relative_to(root).parts:
        q=q/bit
        if q.is_symlink():raise ValueError("symlinked project path")
    return target


def _si_blob(p,cap=64<<20):
    if not p.is_file() or p.stat().st_size>cap:raise ValueError("missing or oversized file: "+p.name)
    return p.read_bytes()


def _si_numeric(x):
    if x is None or isinstance(x,bool):raise ValueError("missing or nonnumeric value")
    raw=str(x).strip()
    if "," in raw and not re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?(?:[eE][+-]?\d+)?",raw):
        raise ValueError("ambiguous grouping or decimal separator")
    try:n=Decimal(raw.replace(",",""))
    except InvalidOperation as e:raise ValueError("not a plain numeric observation") from e
    if not n.is_finite():raise ValueError("non-finite observation")
    return n


def _si_book(blob,cache=False):
    # Inspection only. Apply edits at OPC cell level so other template sheets,
    # styles, formula caches and report members stay byte-for-byte intact.
    return load_workbook(io.BytesIO(blob),read_only=True,data_only=cache)


class SourceFiles:
    def __init__(self,root,forbidden,original):
        self.root=root;self.forbidden=forbidden;self.original=original;self.bytes={};self.pages={}
    def read(self,name):
        p=_si_path(self.root,name);rel=p.relative_to(self.root).as_posix()
        disallowed={"output","outputs","artifacts","grader","graders","tests","superseded","obsolete","withdrawn"}
        if p in self.forbidden or any(k.casefold() in disallowed for k in p.relative_to(self.root).parts) or re.search(r"(^|[^a-z])(superseded|obsolete|withdrawn)([^a-z]|$)",p.name,re.I):
            raise ValueError("choose a current original project input: "+p.name)
        if rel not in self.bytes:
            raw=_si_blob(p)
            if self.original is not None and self.original.get(rel)!=hashlib.sha256(raw).hexdigest():
                raise ValueError("input does not match the original fingerprint: "+rel)
            self.bytes[rel]=raw
        return rel,self.bytes[rel]
    def page(self,name,n):
        import pymupdf
        rel,b=self.read(name)
        if Path(rel).suffix.casefold()!=".pdf" or type(n)!=int or n<1:raise ValueError("choose an original PDF and positive page")
        key=(rel,n)
        if key not in self.pages:
            with pymupdf.open(stream=b,filetype="pdf") as d:
                if n>len(d):raise ValueError("page outside source")
                self.pages[key]=d[n-1].get_text(sort=True)
        return self.pages[key]
    def authority(self,field,identity):
        a=field["authority"];rev=_si_text(field["revision"]["label"],"declared revision")
        doc=_si_text(a["document"],"transmittal document identifier")
        if not _si_contains(_si_n(identity),_si_n(doc)):raise ValueError("transmittal document identifier is not in source identity")
        wanted=_si_norm_revision(rev)
        if not _si_contains(_si_norm_revision(identity),wanted):raise ValueError("revision absent from designated source identity")
        raw=self.page(a["file"],a["page"]);found=[]
        for line in raw.splitlines():
            normal=_si_norm_revision(line)
            if _si_contains(normal,_si_n(doc)) and _si_contains(normal,wanted):
                if re.search(r"\b(?:superseded|obsolete|withdrawn|archived|inactive|not current|replaced)\b",normal):raise ValueError("the transmittal marks the selected revision inactive")
                if re.search(r"\b(?:current|issued for (?:use|construction|bid)|active|governing)\b",normal):found.append(" ".join(line.split()))
        if len(found)!=1:raise ValueError("current transmittal record missing or ambiguous for "+doc+" "+rev)
        return {"file":a["file"],"page":a["page"],"record":found[0]}


def _si_col(ws,header,expected):
    if type(header)!=int or not 1<=header<=ws.max_row:raise ValueError("invalid table header row")
    hdr=next(ws.iter_rows(min_row=header,max_row=header,max_col=min(ws.max_column,240),values_only=True))
    ids=[i+1 for i,x in enumerate(hdr) if x is not None and _si_n(x)==_si_n(expected)]
    if len(ids)!=1:raise ValueError("missing or ambiguous exact source/target header: "+str(expected))
    return ids[0]


def _si_units(header,unit):
    token=_si_text(unit,"unit")
    # Preserve prefix case for units such as mA and MA.
    pattern=r"(?<![A-Za-z0-9])"+re.escape(token)+r"(?![A-Za-z0-9])"
    if re.search(pattern,str(header)):return True
    return token in ("A","V","kV","kA","s","ms","mm","ft","in","lb") and str(header).casefold().endswith("_"+token.casefold()) and token not in ("mA","MA")


def _si_convert(n,fr,to):
    units={"A":("I","1"),"kA":("I","1000"),"mA":("I",".001"),"MA":("I","1000000"),
           "V":("U","1"),"kV":("U","1000"),"s":("t","1"),"ms":("t",".001"),"min":("t","60"),
           "mm":("L",".001"),"m":("L","1"),"ft":("L",".3048"),"in":("L",".0254"),"lb":("F","1"),"%":("pct","1")}
    if fr==to:return n
    if fr not in units or to not in units or units[fr][0]!=units[to][0]:raise ValueError("incompatible or undocumented unit conversion")
    return n*Decimal(units[fr][1])/Decimal(units[to][1])


def _si_crosswalk(files,ref):
    # Position is authoritative: an equipment ID in an adjacent field or
    # description can share tokens and is never accepted as the lookup key.
    text=files.page(ref["file"],ref["page"])
    id_page=files.page(ref["file"],ref["revision"]["page"])
    identity=" ".join(id_page.split())
    authority=files.authority(ref,identity)
    cols=ref["headers"];item=ref["item_header"];equ=ref["source_key_header"]
    if not isinstance(cols,list) or len(set(map(_si_n,cols)))!=len(cols) or item not in cols or equ not in cols or item==equ:
        raise ValueError("specify the two distinct columns in the original crosswalk header")
    lines=text.splitlines()
    def split(line):return [x.strip() for x in re.split(r"\s{2,}",line.strip()) if x.strip()]
    matches=[i for i,l in enumerate(lines) if list(map(_si_n,split(l)))==list(map(_si_n,cols))]
    if len(matches)!=1:raise ValueError("unique PDF crosswalk header not found; supply columns from the controlling page")
    allowed=ref["items"]
    if not isinstance(allowed,list) or not allowed or len(set(allowed))!=len(allowed) or len(allowed)>350:raise ValueError("provide distinct expected project item IDs")
    result={}
    for line in lines[matches[0]+1:]:
        parts=split(line)
        if len(parts)<len(cols):continue
        iid=parts[cols.index(item)]
        if iid not in allowed:continue
        key=parts[cols.index(equ)]
        if iid in result:raise ValueError("ambiguous crosswalk item "+iid)
        result[iid]={"key":key,"quote":" ".join(line.strip().split()),"page":ref["page"]}
    if set(result)!=set(allowed):raise ValueError("crosswalk missing item(s): "+", ".join(sorted(set(allowed)-set(result))))
    return result,authority


def _si_extract(files,spec):
    source=spec["schedule"];rel,raw=files.read(source["file"])
    if Path(rel).suffix.lower() not in (".xlsx",".xlsm"):raise ValueError("numeric schedule must be XLSX/XLSM")
    cross=spec["crosswalk"]
    if _si_n(source["key_header"])!=_si_n(cross["source_key_header"]):
        eq=cross.get("key_equivalence")
        if not isinstance(eq,dict):raise ValueError("distinct source and crosswalk key headings require an evidenced equivalence")
        quote=_si_text(eq["quote"],"key-equivalence quotation")
        page=files.page(eq["file"],eq["page"])
        if (_si_n(quote) not in _si_n(page) or not all(_si_contains(_si_n(quote),_si_n(h))
                for h in (source["key_header"],cross["source_key_header"]))):
            raise ValueError("key-equivalence citation does not link both exact headers")
    ids,rfp_auth=_si_crosswalk(files,cross)
    fields=spec["fields"]
    if not isinstance(fields,list) or not 1<=len(fields)<=35 or len({f["id"] for f in fields})!=len(fields):raise ValueError("provide distinct field IDs")
    book=_si_book(raw)
    try:
        ws=book[source["sheet"]];head=source["header_row"]
        identity_cells=source["revision"]["cells"]
        if not isinstance(identity_cells,list) or not 1<=len(identity_cells)<=8:raise ValueError("cite source title/revision cells")
        if any(ws[c].row>=head for c in identity_cells):raise ValueError("use the current schedule identity above the table, not a row in revision history")
        identity=" ".join(str(ws[address].value or "") for address in identity_cells)
        auth=files.authority(source,identity)
        keycol=_si_col(ws,head,source["key_header"])
        first,last=source["data_rows"]
        if type(first)!=int or type(last)!=int or not head<first<=last<=ws.max_row or last-first>10000:raise ValueError("use the actual schedule data rows")
        columns={}
        for f in fields:
            c=_si_col(ws,head,f["source_header"]);label=ws.cell(head,c).value
            if not _si_units(label,f["unit"]):
                raise ValueError("unit does not appear in source header: "+str(label))
            columns[f["id"]]=c
        bykey={};wanted={v['key'] for v in ids.values()}
        for cells in ws.iter_rows(min_row=first,max_row=last,max_col=max([keycol,*columns.values()])):
            k=str(cells[keycol-1].value or "").strip()
            if k not in wanted:continue
            if k in bykey:raise ValueError("ambiguous duplicate source row key: "+k)
            bykey[k]=cells
        if wanted-set(bykey):raise ValueError("missing exact schedule row key(s): "+", ".join(sorted(wanted-set(bykey))))
        values={}
        for iid,link in ids.items():
            cells=bykey[link["key"]];values[iid]={}
            for f in fields:
                cid=f["id"];c=cells[columns[cid]-1]
                if c.data_type=="f":raise ValueError("source value is a formula; use verified recalculation with its dependencies")
                n=_si_numeric(c.value)
                values[iid][cid]={"source_value":str(n),"source_unit":f["unit"],"source_file":rel,
                   "sheet":ws.title,"cell":c.coordinate,"source_key":link["key"],"value_header":f["source_header"],
                   "revision":source["revision"]["label"],"mapping_file":spec["crosswalk"]["file"],
                   "mapping_page":link["page"],"mapping_quote":link["quote"]}
        return values,{"schedule":auth,"crosswalk":rfp_auth}
    finally:book.close()

def _si_lookup(ws,desc,iid):
    row=desc["header_row"]; key=_si_col(ws,row,desc["item_column"]);col=_si_col(ws,row,desc["value_column"])
    out=[]
    for rr in ws.iter_rows(min_row=row+1,max_row=ws.max_row,max_col=max(key,col)):
        if str(rr[key-1].value or "").strip()==iid:out.append(rr[col-1])
    return out


def _si_formula_value(wb,sheet,formula,changed=None,delta=Decimal(0)):
    """Evaluate plain arithmetic cell references; opaque spreadsheet functions stay unproved."""
    import ast
    import operator
    from openpyxl.formula import Tokenizer
    ops={ast.Add:operator.add,ast.Sub:operator.sub,ast.Mult:operator.mul,ast.Div:operator.truediv}
    refs=set();expr=[]
    for t in Tokenizer(formula).items:
        if t.type in ("WSPACE","WHITE-SPACE"):continue
        if t.type=="OPERAND" and t.subtype=="NUMBER":expr.append(str(_si_numeric(t.value)))
        elif t.type=="OPERAND" and t.subtype=="RANGE":
            name,sep,addr=t.value.rpartition("!"); sh=name.strip("'").replace("''","'") if sep else sheet
            addr=(addr if sep else t.value).replace("$","").upper()
            if not re.fullmatch(r"[A-Z]{1,3}[1-9]\d{0,6}",addr) or sh not in wb:raise ValueError("unsupported formula reference")
            cell=wb[sh][addr];n=_si_numeric(cell.value)
            refs.add((sh,addr));expr.append("("+str(n+(delta if (sh,addr)==changed else 0))+")")
        elif t.value in ("+","-","*","/","(",")"):expr.append(t.value)
        else:raise ValueError("consumer formula outside supported arithmetic; provide a verified calculation separately")
    tree=ast.parse("".join(expr),mode="eval")
    if len(list(ast.walk(tree)))>120:raise ValueError("formula too long")
    def evaluate(n):
        if isinstance(n,ast.Expression):return evaluate(n.body)
        if isinstance(n,ast.Constant) and type(n.value) in (int,float):return _si_numeric(n.value)
        if isinstance(n,ast.UnaryOp) and isinstance(n.op,(ast.USub,ast.UAdd)):return (-1 if isinstance(n.op,ast.USub) else 1)*evaluate(n.operand)
        if isinstance(n,ast.BinOp) and type(n.op) in ops:return ops[type(n.op)](evaluate(n.left),evaluate(n.right))
        raise ValueError("unsupported arithmetic expression")
    return evaluate(tree),refs


def _si_quantity(phrase,unit):
    rx=r"(?<![\w.])([+-]?(?:\d[\d,]*(?:\.\d+)?|\.\d+))\s*(?:[-\u2010\u2011]\s*)?"+re.escape(unit)+r"(?![A-Za-z0-9])"
    found=[_si_numeric(x) for x in re.findall(rx,phrase)]
    if len(found)!=1:raise ValueError("quantitative excerpt must have one unambiguous number with the selected unit")
    return found[0]


def _si_report_use(archive,desc,field,iid,record):
    case=desc["cases"].get(iid)
    if case is None:return {"status":"extracted_only","reason":"no delivered calculation passage for this item"}
    member=desc["member"]
    if member not in archive.namelist() or Path(member).suffix.lower() not in (".txt",".md") or archive.getinfo(member).file_size>4<<20:
        raise ValueError("choose a plain-text/Markdown calculation report in the original deliverable ZIP")
    first,last=case["lines"]
    if type(first)!=int or type(last)!=int or first<1 or last<first or last>first+3:raise ValueError("select one to four lines of a calculation")
    lines=archive.read(member).decode("utf-8-sig").splitlines()
    if last>len(lines):raise ValueError("calculation location outside report")
    passage=" ".join(" ".join(lines[first-1:last]).split())
    if not _si_contains(_si_n(passage),_si_n(iid)):raise ValueError("report calculation does not identify this item")
    def quoted(key):
        v=_si_text(case[key],key)
        if v not in passage:raise ValueError("declared calculation excerpt not in report")
        return v
    input_quote=quoted("input_quote");decision=quoted("decision_phrase")
    unit=desc["unit"];numeric=_si_quantity(input_quote,unit)
    expected=_si_convert(_si_numeric(record['source_value']),field['unit'],unit)
    if abs(numeric-expected)>Decimal("1e-8")*max(1,abs(expected)):raise ValueError("reported quantity disagrees with source")
    compare_unit=case["compare_unit"];left=quoted("lhs_quote");right=quoted("rhs_quote")
    if not any(all(excerpt in sentence for excerpt in (input_quote,left,right,decision))
               for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])",passage)):
        raise ValueError("input, comparison and decision are not in the same reported calculation")
    lhs=_si_quantity(left,compare_unit);rhs=_si_quantity(right,compare_unit)
    op=case["comparison"]
    checks={"<=":lhs<=rhs,">=":lhs>=rhs,"<":lhs<rhs,">":lhs>rhs,"==":lhs==rhs}
    if op not in checks or not checks[op]:raise ValueError("separately recomputed quantitative comparison failed")
    return {"status":"verified_reported_calculation","matches":[{"target":f"{member} lines {first}-{last}","observed":str(numeric),"unit":unit,
       "evidence":input_quote,"decision":decision,"arithmetic":f"{lhs} {op} {rhs} {compare_unit}"}]}


def _si_consumer(wb,cache,desc,field,item,record,archive):
    if not desc:return {"status":"extracted_only","reason":"no delivered field or numeric consumer designated"}
    if desc.get("role")=="documented_calculation":return _si_report_use(archive,desc,field,item,record)
    if desc.get("role") not in ("delivered","calculation_input"):raise ValueError("consumer role must be delivered or calculation_input")
    sheet=desc["sheet"]
    if sheet not in wb:raise ValueError("consumer sheet absent")
    ws=wb[sheet]
    if _si_n(sheet) in {"register","findings"}:raise ValueError("a source register cannot prove its own adoption")
    vals=_si_lookup(ws,desc,item)
    if not vals:raise ValueError("no matching delivered item row")
    header=ws.cell(desc["header_row"],vals[0].column).value
    if not _si_units(header,desc["unit"]):raise ValueError("declared destination unit does not appear in its column header")
    if len(vals)>1 and desc.get("repeat")!="all":raise ValueError("multiple rows for this item; select all explicitly or use an unambiguous consumer")
    expected=_si_convert(_si_numeric(record["source_value"]),field["unit"],desc["unit"])
    seen=[]
    for c in vals:
        value=c.value
        if c.data_type=="f":
            value,refs=_si_formula_value(wb,sheet,c.value)
            cached=cache[sheet][c.coordinate].value
            if cached is not None and abs(_si_numeric(cached)-value)>Decimal("1e-8")*max(1,abs(value)):raise ValueError("cached formula and independently recomputed value differ")
        actual=_si_numeric(value)
        if abs(actual-expected)>Decimal("1e-8")*max(1,abs(expected)):
            return {"status":"mismatch","expected":str(expected),"observed":str(actual),"unit":desc["unit"],"target":f"{sheet}!{c.coordinate}"}
        record_of_use={"target":f"{sheet}!{c.coordinate}","observed":str(actual),"unit":desc["unit"]}
        if desc["role"]=="calculation_input":
            cd=desc["consumed_by"]
            matches=[]
            for output in _si_lookup(wb[cd["sheet"]],cd,item):
                if output.data_type!="f":continue
                baseline,refs=_si_formula_value(wb,cd["sheet"],output.value)
                if (sheet,c.coordinate) not in refs:continue
                changed,_=_si_formula_value(wb,cd["sheet"],output.value,(sheet,c.coordinate),max(1,abs(actual))*Decimal("0.001"))
                if changed!=baseline:matches.append({"target":f"{cd['sheet']}!{output.coordinate}","recomputed":str(baseline)})
            if not matches:raise ValueError("no demonstrated value-sensitive calculation consuming this exact source cell")
            record_of_use["calculations"]=matches
        seen.append(record_of_use)
    return {"status":"verified_delivered_value" if desc["role"]=="delivered" else "verified_calculation_use","matches":seen}


def _si_distinct_file(path,payload):
    if not path.parent.is_dir():raise ValueError("output directory missing")
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as dst:
        tmp=Path(dst.name)
        try:
            dst.write(payload);dst.flush();os.fsync(dst.fileno());dst.close()
            try:os.link(tmp,path)
            except FileExistsError:
                if _si_blob(path)!=payload:raise ValueError("output exists with different content")
        finally:tmp.unlink(missing_ok=True)


def _si_patch_register(blob,wb,rows,layout):
    from cost_formulas import prep_zip,rewrite_zip,parse_xml,children,patch_sheet
    headers=layout.get("columns",{"id":"req_id","document":"document","clause":"clause","requirement":"requirement","value":"value","applies_to":"applies_to"})
    required={"id","document","clause","requirement","value","applies_to"}
    if set(headers)!=required:raise ValueError("map all six register columns")
    ws=wb[layout["sheet"]];head=layout["header_row"];cols={role:_si_col(ws,head,value) for role,value in headers.items()}
    ids={}
    for i in range(head+1,ws.max_row+1):
        v=ws.cell(i,cols['id']).value
        if v is not None:
            if str(v) in ids:raise ValueError("duplicate register IDs")
            ids[str(v)]=i
    last=ws.max_row;edits={}
    for row in rows:
        rid=row["id"]
        if rid in ids:idx=ids[rid]
        else:
            if ws.tables:raise ValueError("extend the named register table before appending rows")
            last+=1;idx=last
        for key,col in cols.items():
            val=row[key]
            if str(val).lstrip().startswith("="):raise ValueError("unsafe register text")
            cell=ws.cell(idx,col)
            if cell.data_type=="f" or cell.__class__.__name__=="MergedCell":raise ValueError("target register cell contains a formula or merge")
            if cell.value!=val:edits[idx,col]=val
    if not edits:return blob
    with prep_zip(blob) as w:
        if any("_xmlsignatures/" in n.lower() for n in w.namelist()):raise ValueError("signed workbook cannot be modified safely")
        main=parse_xml(w.read("xl/workbook.xml")); rel=parse_xml(w.read("xl/_rels/workbook.xml.rels"))
        targets={n.getAttribute("Id"):posixpath.normpath(posixpath.join("xl",n.getAttribute("Target"))).lstrip("/") for n in children(rel.documentElement,"Relationship") if n.getAttribute("TargetMode")!="External"}
        sh=next(s for s in main.getElementsByTagNameNS("*","sheet") if s.getAttribute("name")==ws.title)
        part=targets[next(a.value for a in sh.attributes.values() if a.localName=="id")]
        updated=rewrite_zip(w,{part:patch_sheet(w.read(part),edits,ws.calculate_dimension())})
    reread=load_workbook(io.BytesIO(updated),read_only=False,data_only=False)
    try:
        assert all(reread[ws.title].cell(i,j).value==v for (i,j),v in edits.items())
    finally:reread.close()
    return updated


SCHEMA={
 "modes":"schema; audit; export_inputs (writes new JSON); apply_register (writes a distinct verified ZIP). Use spec_file for non-schema requests.",
 "schedule":"{file,sheet,header_row,key_header,data_rows:[first,last],revision:{cells:[title and revision],label},authority:{file:transmittal PDF,page,document:identifier from title block or document number}}",
 "crosswalk":"{file:controlling PDF,page,headers:[exact printed table headings],item_header,source_key_header,items:[expected individual item IDs],revision:{page,label},authority:{file,page,document}}",
 "fields":"[{id,source_header,unit,target?}]; sources must be numeric cells with units in the actual header. No target means extracted for calculation only.",
 "target":"{role:delivered|calculation_input,sheet,header_row,item_column,value_column,unit,repeat?:all}. Calculation_input also needs consumed_by:{sheet,header_row,item_column,value_column} for a delivered effective arithmetic formula.",
 "report_target":"For an existing numerical report use role=documented_calculation, member, unit, cases:{item_id:{lines:[first,last],input_quote,decision_phrase,compare_unit,lhs_quote,rhs_quote,comparison}}. Each quantity/unit must occur once in its source-bounded excerpt; the comparison must recompute true. This certifies the stated report input, not physical suitability by itself.",
 "request":"{action,spec_file,package,workbook?:XLSX member,output?:new .json/.zip}. Spec may include register:{sheet,header_row,columns?,replace_first?:{field_id:existing_row_id}}.",
 "audit_scope":"A delivered-field match proves the number is reported. A calculation-input claim also requires a real formula reference and nonzero response to a perturbation. Extraction alone, another register, an unused JSON value and unverified units generate no register claims."
}


def schedule_dispatch(root,req,original_hashes=None):
    from cost_formulas import prep_zip,rewrite_zip
    root=Path(root).resolve();mode=req.get("action","audit")
    if mode=="schema":return SCHEMA
    if mode not in ("audit","export_inputs","apply_register"):raise ValueError("unknown operation")
    spec_path=_si_path(root,req["spec_file"]);spec=json.loads(_si_blob(spec_path,2<<20));package=_si_path(root,req["package"]);raw=_si_blob(package)
    files=SourceFiles(root,{package,spec_path},original_hashes)
    values,authority=_si_extract(files,spec);fields={f["id"]:f for f in spec["fields"]};groups={};observed={}
    with prep_zip(raw) as arc:
        names=[n for n in arc.namelist() if n.lower().endswith((".xlsx",".xlsm")) and not Path(n).name.startswith("~$")]
        member=req.get("workbook") or (names[0] if len(names)==1 else "")
        if member not in names:raise ValueError("choose the exact submission workbook")
        blob=arc.read(member);wb=load_workbook(io.BytesIO(blob),data_only=False);cache=_si_book(blob,True)
        try:
            for iid,rec in values.items():
                observed[iid]={}
                for fid,ev in rec.items():
                    field=fields[fid]
                    try:state=_si_consumer(wb,cache,field.get("target"),field,iid,ev,arc)
                    except (ArithmeticError,KeyError,TypeError,ValueError,SyntaxError,IndexError) as ex:
                        state={"status":"unverified_use","reason":str(ex)[:240]}
                    observed[iid][fid]=state
                    if not state["status"].startswith("verified_"):continue
                    key=(fid,str(_si_numeric(ev["source_value"]).normalize()),ev["source_unit"])
                    groups.setdefault(key,[]).append((iid,ev,state))
            rows=[];sequence={}
            replace=spec.get("register",{}).get("replace_first",{})
            for (fid,value,unit),matches in groups.items():
                ev=matches[0][1];ids=[m[0] for m in matches];refs=", ".join(m[1]["cell"] for m in matches)
                consumers=", ".join(x["target"] for _,_,st in matches for x in st["matches"])
                mode_use=matches[0][2]["status"]
                h=hashlib.sha256(json.dumps([ev['source_file'],ev['sheet'],fid,ids],ensure_ascii=True).encode()).hexdigest()[:11]
                rid="SRC-"+h
                if fid not in sequence and fid in replace:
                    rid=_si_text(replace[fid],"existing register ID")
                    layout=spec['register'];sheet=wb[layout['sheet']];header=layout['header_row']
                    c=_si_col(sheet,header,layout.get("columns",{}).get("id","req_id"))
                    existing_rows=[i for i,v in enumerate(sheet.iter_rows(min_row=header+1,min_col=c,max_col=c,values_only=True),header+1) if str(v[0])==rid]
                    if len(existing_rows)!=1:raise ValueError("specified register row does not already exist uniquely")
                    document=sheet.cell(existing_rows[0],_si_col(sheet,header,layout.get("columns",{}).get("document","document"))).value or ""
                    if (_si_n(spec["schedule"]["authority"]["document"]) not in _si_n(document)
                            and _si_n(Path(ev["source_file"]).name)!=_si_n(str(document).split(";")[0])):
                        raise ValueError("the proposed register row already belongs to a different source")
                sequence[fid]=True
                display=format(_si_numeric(ev["source_value"]),"f")
                rows.append({"id":rid,"document":Path(ev['source_file']).name+"; "+ev["revision"],
                        "clause":f"{ev['sheet']}!{refs} - {ev['value_header']}; {Path(ev['mapping_file']).name}, p. {ev['mapping_page']}",
                        "requirement":f"{ev['value_header']}: "+({"verified_delivered_value":"matches delivered field ","verified_calculation_use":"verified formula input at ","verified_reported_calculation":"matches stated calculation input at "}[mode_use])+consumers,
                        "value":display+" "+unit,"applies_to":", ".join(ids)})
            if len({r['id'] for r in rows})!=len(rows):raise ValueError("duplicate register IDs requested")
            result={"status":"audited","model_calls":0,"workbook":member,"sources":{p:hashlib.sha256(b).hexdigest() for p,b in files.bytes.items()},
                "current_authority":authority,"observations":values,"adoption":observed,"register_candidates":rows}
            if mode=="apply_register":
                if not rows:raise ValueError("no independently matched/adopted input to register")
                new_blob=_si_patch_register(blob,wb,rows,spec["register"])
                payload=rewrite_zip(arc,{member:new_blob}) if new_blob!=blob else raw
            elif mode=="export_inputs":
                def machine_number(raw):
                    n=_si_numeric(raw)
                    return int(n) if n==n.to_integral_value() else float(n)
                numbers={iid:{k:{"value":machine_number(v["source_value"]),"source_decimal":v["source_value"],"unit":v["source_unit"],"source":v["source_file"],"cell":f"{v['sheet']}!{v['cell']}"}
                              for k,v in fields_.items()} for iid,fields_ in values.items()}
                payload=(json.dumps({"units_attached_to_each_entry":True,"items":numbers,"provenance":result["sources"],"current_authority":authority},indent=2,ensure_ascii=True)+"\n").encode()
            else:return result
        finally:wb.close();cache.close()
    dest=_si_path(root,req["output"])
    if dest in (package,spec_path) or dest.relative_to(root).as_posix() in files.bytes:raise ValueError("output must be distinct")
    if dest.suffix.lower()!=(".zip" if mode=="apply_register" else ".json"):raise ValueError("wrong output file extension")
    _si_distinct_file(dest,payload);result.update(status="written",output=str(dest.relative_to(root)),sha256=hashlib.sha256(payload).hexdigest())
    return result


if __name__=="__main__":
    try:
        req=json.load(sys.stdin);root=Path.cwd().resolve();result=schedule_dispatch(root,req,req.pop("_initial_hashes",None))
        if req.get("report") and req["action"]!="schema":
            dest=_si_path(root,req["report"])
            if dest.suffix.lower()!=".json":raise ValueError("report requires distinct JSON output")
            _si_distinct_file(dest,(json.dumps(result,indent=2,ensure_ascii=True,allow_nan=False)+"\n").encode())
            result["report"]=str(dest.relative_to(root))
        if len(json.dumps(result))>12000:
            counts={}
            for rows in result.get("adoption",{}).values():
                for row in rows.values():counts[row["status"]]=counts.get(row["status"],0)+1
            result={**{k:v for k,v in result.items() if k not in ("observations","adoption","register_candidates")},
                    "items":len(result.get("observations",{})),"adoption_counts":counts,
                    "candidate_count":len(result.get("register_candidates",[])),
                    "candidate_examples":result.get("register_candidates",[])[:3],"details":"Use report to save full local provenance and per-target discrepancies."}
    except Exception as ex:result={"status":"unverified","detail":str(ex)[:400]}
    print(json.dumps(result,ensure_ascii=True,allow_nan=False))
