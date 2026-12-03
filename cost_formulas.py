"""Compile spreadsheet formulas for cost estimates. Use --schema or --sample for input."""

import argparse
import ast
import contextlib
import copy
import hashlib
import io
import json
import math
import os
from pathlib import Path
import posixpath
import re
import stat
import sys
import tempfile
import zipfile
from xml.dom import minidom

from openpyxl import load_workbook
from openpyxl.formula import Tokenizer
from openpyxl.utils import get_column_letter, range_boundaries, quote_sheetname


class EstimateError(ValueError):
    pass


LIMIT = 64 << 20
COSTS = ("labor_usd", "equipment_usd", "material_usd", "subcontract_usd")
INPUT_RATES = ("jooh_pct", "hooh_pct", "profit_pct", "escalation_factor", "contingency_pct", "sioh_pct")
BASIS = "estimate_pre_bond_basis_usd"
POOL = "estimate_recommended_bond_base_usd"
PCT = "estimate_bond_surcharge_pct"
PREFIX = "estimate_bond_tier_"
SOURCE = "estimate_formula_source"


def finite(v, field, minimum=0):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < minimum:
        raise EstimateError(f"invalid numeric {field}")
    return v


def source(v):
    if not isinstance(v, str) or not v.strip() or len(v) > 2000 or v.lstrip().startswith("="):
        raise EstimateError("supply a short document and clause/source location")
    return v


def bounded(path, root):
    if not isinstance(path, str) or not path:
        raise EstimateError("missing path")
    p = (root / path).resolve()
    if not p.is_relative_to(root):
        raise EstimateError("path outside workspace")
    return p


class Table:
    def __init__(self, wb, name, required):
        if name not in wb.sheetnames:
            raise EstimateError(f"missing sheet {name}")
        self.ws = wb[name]
        if self.ws.max_row * self.ws.max_column > 1_500_000:
            raise EstimateError(f"oversized sheet {name}")
        heads = [(c.value.strip(), c.column) for c in self.ws[1] if isinstance(c.value, str) and c.value.strip()]
        self.cols = dict(heads)
        if len(self.cols) != len(heads):
            raise EstimateError(f"duplicate headers in {name}")
        missing = set(required) - self.cols.keys()
        if missing:
            raise EstimateError(f"{name} missing headers {sorted(missing)}")

    def cell(self, row, key):
        return self.ws.cell(row, self.cols[key])

    def reference(self, row, key):
        return f"{get_column_letter(self.cols[key])}{row}"

    def rows(self, key):
        return [r for r in range(2, self.ws.max_row+1) if self.cell(r, key).value not in (None, "")]

    def span(self, key, end):
        c = get_column_letter(self.cols[key])
        return f"{quote_sheetname(self.ws.title)}!${c}$2:${c}${end}"


def business_dsl(sioh_base):
    """No numerical project rates are embedded in the dependency structure."""
    adj = "direct_cost_usd * param('area_cost_factor_applied')"
    return {
        "direct_cost_usd": "labor_usd+equipment_usd+material_usd+subcontract_usd",
        "jooh_usd": f"({adj})*pct('jooh_pct')",
        "hooh_usd": f"({adj}+jooh_usd)*pct('hooh_pct')",
        "profit_usd": f"({adj}+jooh_usd+hooh_usd)*pct('profit_pct')",
        BASIS: f"{adj}+jooh_usd+hooh_usd+profit_usd",
        "bond_usd": f"{BASIS}*pct('bond_rate_pct')",
        "escalation_usd": f"({BASIS}+bond_usd)*(param('escalation_factor')-1)",
        "contract_cost_usd": f"{BASIS}+bond_usd+escalation_usd",
        "contingency_usd": "contract_cost_usd*pct('contingency_pct')",
        "sioh_usd": ("(contract_cost_usd+contingency_usd)" if sioh_base=="contract_plus_contingency"
                     else "contract_cost_usd")+"*pct('sioh_pct')",
        "total_project_cost_usd": "contract_cost_usd+contingency_usd+sioh_usd",
        "cost_per_lf_usd": "ratio(total_project_cost_usd,length_ft)",
    }


def compile_expr(expr, local, parameter, deps):
    if not isinstance(expr, str) or len(expr)>1024:
        raise EstimateError("invalid formula expression")
    tree=ast.parse(expr, mode="eval")
    if len(list(ast.walk(tree)))>100:
        raise EstimateError("formula expression too large")
    def emit(node):
        if isinstance(node, ast.Name):
            deps.add(node.id)
            return local(node.id)
        if isinstance(node, ast.Constant) and type(node.value) in (int,float):
            return str(finite(node.value,"constant"))
        if isinstance(node, ast.BinOp) and type(node.op) in (ast.Add,ast.Sub,ast.Mult,ast.Div):
            op={ast.Add:"+",ast.Sub:"-",ast.Mult:"*",ast.Div:"/"}[type(node.op)]
            return f"({emit(node.left)}{op}{emit(node.right)})"
        if isinstance(node, ast.UnaryOp) and isinstance(node.op,ast.USub):
            return f"(-{emit(node.operand)})"
        if isinstance(node, ast.Call) and isinstance(node.func,ast.Name) and not node.keywords:
            f=node.func.id
            if f in ("param","pct") and len(node.args)==1 and isinstance(node.args[0],ast.Constant):
                k=node.args[0].value
                if not isinstance(k,str): raise EstimateError("invalid parameter name")
                deps.add("@"+k)
                return parameter(k,f=="pct")
            if f=="ratio" and len(node.args)==2:
                a,b=map(emit,node.args)
                return f"IF({b}=0,0,{a}/{b})"
        raise EstimateError(f"unsupported DSL expression {expr!r}")
    return emit(tree.body)


def acyclic(graph):
    visited, active = set(), []
    def visit(n):
        if n in visited:return
        if n in active:
            raise EstimateError("formula cycle: "+" -> ".join(active[active.index(n):]+[n]))
        active.append(n)
        for c in graph.get(n,()):
            if c in graph:visit(c)
        active.pop(); visited.add(n)
    for node in graph:visit(node)


def prep_zip(raw):
    if len(raw)>LIMIT:raise EstimateError("file exceeds 64 MiB")
    arc=zipfile.ZipFile(io.BytesIO(raw))
    try:
        entries=arc.infolist()
        if len(entries)>8192 or sum(i.file_size for i in entries)>2*LIMIT:
            raise EstimateError("ZIP exceeds inspection budget")
        if len({i.filename for i in entries})!=len(entries) or any(i.flag_bits&1 for i in entries):
            raise EstimateError("duplicate or encrypted ZIP member")
        bad=arc.testzip()
        if bad:raise EstimateError("CRC error in package")
        return arc
    except Exception:
        arc.close();raise


def rewrite_zip(arc, replacements):
    result=io.BytesIO()
    with zipfile.ZipFile(result,"w") as out:
        out.comment=arc.comment
        for info in arc.infolist():
            data=replacements.get(info.filename) if info.filename in replacements else arc.read(info)
            if data is not None:out.writestr(copy.copy(info),data)
    return result.getvalue()


def children(node, tag):
    return [x for x in node.childNodes if x.nodeType==x.ELEMENT_NODE and x.localName==tag]


def xml_bytes(doc):
    return doc.toxml(encoding="UTF-8")


def parse_xml(raw):
    if b"<!DOCTYPE" in raw[:65536].upper() or len(raw)>32<<20:
        raise EstimateError("unsupported workbook XML")
    return minidom.parseString(raw)


def patch_sheet(raw, edits, extent):
    d=parse_xml(raw); ws=d.documentElement; data=children(ws,"sheetData")[0]
    rows={int(n.getAttribute("r")):n for n in children(data,"row")}
    byrow={}
    def create(tag):
        prefix=ws.prefix+":" if ws.prefix else ""
        return d.createElementNS(ws.namespaceURI,prefix+tag)
    def append_ordered(parent,node,existing,key):
        later=min((i for i in existing if i>key),default=None)
        if later is None:parent.appendChild(node)
        else:parent.insertBefore(node,existing[later])
        existing[key]=node
    for (r,c),value in sorted(edits.items()):
        if r not in rows:
            node=create("row");node.setAttribute("r",str(r));append_ordered(data,node,rows,r)
        row=rows[r]
        if r not in byrow:
            from openpyxl.utils.cell import column_index_from_string
            byrow[r]={column_index_from_string(re.match(r"[A-Z]+",n.getAttribute("r"))[0]):n
                      for n in children(row,"c")}
        cells=byrow[r]
        if c not in cells:
            node=create("c");node.setAttribute("r",f"{get_column_letter(c)}{r}")
            append_ordered(row,node,cells,c)
        node=cells[c]
        # Never detach the shared parent of a template's shared or array formula block.
        for f in children(node,"f"):
            if f.getAttribute("t") in ("shared","array","dataTable"):
                raise EstimateError(f"shared/array formula at {node.getAttribute('r')} requires expansion first")
        for tag in ("f","v","is"):
            for old in children(node,tag):node.removeChild(old)
        if node.hasAttribute("t"):node.removeAttribute("t")
        if isinstance(value,str) and value.startswith("="):
            f=create("f");f.appendChild(d.createTextNode(value[1:]));node.appendChild(f)
        elif isinstance(value,str):
            node.setAttribute("t","inlineStr")
            is_=create("is");t=create("t");t.appendChild(d.createTextNode(value));is_.appendChild(t);node.appendChild(is_)
        else:
            v=create("v");v.appendChild(d.createTextNode(str(value)));node.appendChild(v)
    for dim in children(ws,"dimension"):
        dim.setAttribute("ref",extent)
    return xml_bytes(d)


def patch_opc(blob, wb, changes):
    if not changes:return blob
    with prep_zip(blob) as arc:
        work=parse_xml(arc.read("xl/workbook.xml")); rel=parse_xml(arc.read("xl/_rels/workbook.xml.rels"))
        relmap={n.getAttribute("Id"):posixpath.normpath(posixpath.join("xl",n.getAttribute("Target"))).lstrip("/")
                for n in children(rel.documentElement,"Relationship")}
        mapping={}
        for sh in work.getElementsByTagNameNS("*","sheet"):
            ids=[att.value for att in sh.attributes.values() if att.localName=="id"]
            if len(ids)==1 and ids[0] in relmap:mapping[sh.getAttribute("name")]=relmap[ids[0]]
        repl={}
        for name, edits in changes.items():
            part=mapping[name];repl[part]=patch_sheet(arc.read(part),edits,wb[name].calculate_dimension())
        # Old cached values in patched formulas have been removed. Excel must
        # recompute dependents even if the input workbook used manual calculation.
        calc=children(work.documentElement,"calcPr")
        if calc:cp=calc[0]
        else:
            rt=work.documentElement;cp=work.createElementNS(rt.namespaceURI,(rt.prefix+":" if rt.prefix else "")+"calcPr")
            extras=children(rt,"extLst")
            if extras:rt.insertBefore(cp,extras[0])
            else:rt.appendChild(cp)
        for k,v in (("calcMode","auto"),("fullCalcOnLoad","1"),("forceFullCalc","1")):cp.setAttribute(k,v)
        repl["xl/workbook.xml"]=xml_bytes(work)
        for n in children(rel.documentElement,"Relationship"):
            if n.getAttribute("Type").endswith("/calcChain"):
                part=relmap[n.getAttribute("Id")];repl[part]=None;rel.documentElement.removeChild(n)
                ct=parse_xml(arc.read("[Content_Types].xml"))
                for k in children(ct.documentElement,"Override"):
                    if k.getAttribute("PartName")=="/"+part:ct.documentElement.removeChild(k)
                repl["[Content_Types].xml"]=xml_bytes(ct);repl["xl/_rels/workbook.xml.rels"]=xml_bytes(rel)
        return rewrite_zip(arc,repl)


class Compiler:
    def __init__(self, wb):
        self.wb, self.changes=wb,{}
        self.alts=Table(wb,"Alternatives",("item_id","type","length_ft","recommended","labor_mh",*COSTS,
                                           *(k for k in business_dsl("contract") if k!=BASIS)))
        self.lines=Table(wb,"Takeoff",("item_id","type","labor_mh",*COSTS))
        self.labor=Table(wb,"LaborRates",("class","base_usd","fringe_usd","burden_pct","loaded_rate_usd"))
        self.marks=Table(wb,"Markups",("parameter","value"))
        self.arows=self.alts.rows("item_id"); self.trows=self.lines.rows("item_id")
        self.lrows=self.labor.rows("class")
        if not self.arows or not self.trows or not self.lrows:raise EstimateError("empty estimate inputs")
        self.mrows={}
        for r in self.marks.rows("parameter"):
            key=self.marks.cell(r,"parameter").value
            if key in self.mrows:raise EstimateError("duplicate markup key")
            self.mrows[key]=r

    def put(self, table, row, key, v):
        c=table.cell(row,key)
        if c.value!=v:
            c.value=v
            self.changes.setdefault(table.ws.title,{})[(c.row,c.column)]=v

    def add_col(self,table,key):
        if key not in table.cols:
            table.cols[key]=table.ws.max_column+1
            self.put(table,1,key,key)

    def mark(self,key,v,why=None):
        if key not in self.mrows:
            r=self.marks.ws.max_row+1
            self.mrows[key]=r;self.put(self.marks,r,"parameter",key)
        r=self.mrows[key]
        self.put(self.marks,r,"value",v)
        if why is not None:self.put(self.marks,r,SOURCE,why)
        return self.mref(key)

    def mref(self,k):
        if k not in self.mrows:raise EstimateError(f"missing markup {k}")
        c=self.marks.cell(self.mrows[k],"value")
        return f"{quote_sheetname(self.marks.ws.title)}!${c.column_letter}${c.row}"

    def percent_style(self,k):
        return k in self.mrows and "%" in self.marks.cell(self.mrows[k],"value").number_format

    def param(self,k,percentage):
        ref=self.mref(k)
        return f"({ref}/100)" if percentage and not self.percent_style(k) else ref

    def money_inputs(self,rules):
        self.add_col(self.marks,SOURCE)
        why=source(rules["rollup_source"])
        basis=rules["pricing_basis"]
        where=source(basis["source"])
        if basis["kind"]=="local_quotes":
            if basis.get("factor",1)!=1:raise EstimateError("local quotes cannot receive another location multiplier")
            factor=1
        elif basis["kind"]=="index_adjusted":
            factor=finite(basis["factor"],"area multiplier")
            if factor<=0:raise EstimateError("area multiplier must be positive")
        else:raise EstimateError("unknown pricing basis")
        self.mark("area_cost_factor_applied",factor,where)
        for k, record in rules.get("markups",{}).items():
            if k not in INPUT_RATES:raise EstimateError(f"unknown input markup {k}")
            val=finite(record["value"],k); why_rate=source(record["source"])
            self.mark(k,val/100 if k.endswith("_pct") and self.percent_style(k) else val,why_rate)
        for k in INPUT_RATES:
            self.mref(k)
            val=self.marks.cell(self.mrows[k],"value").value
            if not (isinstance(val,str) and val.startswith("=")):finite(val,k)
        self.add_col(self.alts,BASIS)
        self.put(self.alts,1,BASIS,BASIS)
        return why

    def bond(self,rules):
        b=rules["bond"]; why=source(b["source"])
        tiers=b["tiers"]
        if not isinstance(tiers,list) or not 1<=len(tiers)<=30:raise EstimateError("expected 1 to 30 bond tiers")
        last=max(self.arows)
        base=self.mark(POOL, f'=SUMIFS({self.alts.span(BASIS,last)},{self.alts.span("recommended",last)},"Y")',why)
        surcharge=self.mark(PCT,finite(b["surcharge_pct"],"surcharge_pct"),why)
        previous="0"; level=0;premiums=[]
        for i,band in enumerate(tiers,1):
            tag=f"{PREFIX}{i:02}_"; upper=band["up_to_usd"]
            rate=self.mark(tag+"rate_per_1000",finite(band["rate_per_1000"],"bond rate"),why)
            if upper is None:
                if i!=len(tiers):raise EstimateError("only final bond tier can be open")
                edge=base
            else:
                upper=finite(upper,"tier boundary")
                if upper<=level or i==len(tiers):raise EstimateError("bond tiers must increase and end open")
                level=upper;limit=self.mark(tag+"upper_usd",upper,why);edge=f"MIN({base},{limit})"
            formula=f"=MAX(0,{edge}-{previous})*{rate}/1000"
            premiums.append(self.mark(tag+"premium_usd",formula,why))
            if upper is not None:previous=limit
        mult="1" if self.percent_style("bond_rate_pct") else "100"
        self.mark("bond_rate_pct",
                  f"=IF({base}<=0,0,SUM({','.join(premiums)})*(1+{surcharge}/100)/{base}*{mult})",why)

    def compile(self,rules):
        scope=rules.get("sioh_base","contract_plus_contingency")
        if scope not in ("contract","contract_plus_contingency"):raise EstimateError("unknown SIOH basis")
        why=self.money_inputs(rules)
        self.bond(rules)
        dsl=business_dsl(scope)
        for k,v in rules.get("formulas",{}).items():
            if k not in dsl:raise EstimateError(f"unknown computed heading {k}")
            dsl[k]=v
        live_inputs={"length_ft",*COSTS,*dsl}
        graph={"@bond_rate_pct":{BASIS}}
        for k,expr in dsl.items():
            used=set()
            def name(n):
                if n not in live_inputs:raise EstimateError(f"unknown numeric heading {n}")
                return n
            compile_expr(expr,name,self.param,used);graph[k]=used
        acyclic(graph)
        selected={};counts={}
        seen=set()
        for r in self.arows:
            ident=self.alts.cell(r,"item_id").value
            typ=self.alts.cell(r,"type").value
            if not isinstance(ident,str) or not ident.strip() or not isinstance(typ,str) or not typ.strip():
                raise EstimateError("alternative needs plain item and type keys")
            if (ident,typ) in seen:raise EstimateError("duplicate item/alternative")
            seen.add((ident,typ));counts[ident]=counts.get(ident,0)+1
            flag=self.alts.cell(r,"recommended").value
            if flag=="Y":
                if ident in selected:raise EstimateError(f"multiple recommendations for {ident}")
                selected[ident]=r
            elif flag!="N":raise EstimateError(f"invalid recommendation for {ident}")
            local=lambda k:self.alts.reference(r,k)
            for key in ("labor_mh",*COSTS):
                end=max(self.trows)
                self.put(self.alts,r,key, f'=SUMIFS({self.lines.span(key,end)},{self.lines.span("item_id",end)},{local("item_id")},{self.lines.span("type",end)},{local("type")})')
            for key,expr in dsl.items():
                self.put(self.alts,r,key,"="+compile_expr(expr,local,self.param,set()))
        if set(counts)!=set(selected):raise EstimateError("exactly one recommendation required per item for bond basis")
        for r in self.lrows:
            t=self.labor;b=t.reference(r,"burden_pct")
            burden=b if "%" in t.cell(r,"burden_pct").number_format else f"{b}/100"
            self.put(t,r,"loaded_rate_usd",f'={t.reference(r,"base_usd")}*(1+{burden})+{t.reference(r,"fringe_usd")}')
        if "Items" in self.wb.sheetnames:
            t=Table(self.wb,"Items",("item_id","total_project_cost_usd","cost_per_lf_usd"))
            rows=t.rows("item_id");ids=[t.cell(r,"item_id").value for r in rows]
            if len(set(ids))!=len(ids) or set(ids)!=set(selected):
                raise EstimateError("Items and recommended alternatives disagree")
            for r in rows:
                for k in ("total_project_cost_usd","cost_per_lf_usd"):
                    end=max(self.arows)
                    self.put(t,r,k,f'=SUMIFS({self.alts.span(k,end)},{self.alts.span("item_id",end)},{t.reference(r,"item_id")},{self.alts.span("recommended",end)},"Y")')
        self.mark("estimate_rollup_source",why,why)
        return {"items":len(selected),"alternatives":len(self.arows),"takeoff_rows":len(self.trows),
                "labor_rates":len(self.lrows),"bond_tiers":len(rules["bond"]["tiers"])}


def range_info(book,current,text):
    if "!" in text:
        sheet,address=text.rsplit("!",1); sheet=sheet.strip("'").replace("''","'")
    else:sheet,address=current,text
    if sheet not in book.sheetnames:return None
    address=address.replace("$","").upper()
    if not re.fullmatch(r"[A-Z]{1,3}(?:[1-9]\d*)?(?::[A-Z]{1,3}(?:[1-9]\d*)?)?",address):return None
    lo,r1,hi,r2=range_boundaries(address)
    if not lo or not hi:return None
    whole=r1 is None and r2 is None
    return sheet,lo,r1 or 1,hi,r2 or max(1,book[sheet].max_row),whole


def inspect_book(wb, compiler=None):
    """Follow formula-cell dependencies, including cross-sheet and whole-column ranges."""
    formulas={}; cols={}
    for ws in wb:
        for c in ws._cells.values():
            if c.data_type=="f" and isinstance(c.value,str):
                key=(ws.title,c.coordinate);formulas[key]=c
                cols.setdefault((ws.title,c.column),[]).append((c.row,key))
    if len(formulas)>30000:raise EstimateError("workbook exceeds formula inspection limit")
    graph={};unbounded=[];unknown=[];edges=0
    for key,c in formulas.items():
        ws,coord=key;formula=c.value
        if len(formula)>8192:raise EstimateError("oversized existing formula")
        try:tokens=Tokenizer(formula).items
        except Exception:unknown.append(key);continue
        deps=set();parts=[];changed=False
        for tok in tokens:
            v=tok.value
            if tok.type=="FUNC" and tok.subtype=="OPEN" and v.upper()[:-1] in ("OFFSET","INDIRECT"):
                unknown.append(key)
            if tok.type=="OPERAND" and tok.subtype=="RANGE":
                info=range_info(wb,ws,v)
                if info:
                    dest,c1,r1,c2,r2,whole=info
                    for col in range(c1,c2+1):
                        for row,other in cols.get((dest,col),()):
                            if r1<=row<=r2:deps.add(other)
                    if whole and re.search(r"\bSUMIFS\s*\(",formula,re.I):
                        unbounded.append(key)
                        if compiler is not None:
                            # Keep the header to preserve row alignment for all SUMIFS arguments.
                            v=f"{quote_sheetname(dest)}!${get_column_letter(c1)}$1:${get_column_letter(c2)}${r2}"
                            changed=True
                else:unknown.append(key)
            parts.append(v)
        if changed:
            new="="+"".join(parts)
            c.value=new;compiler.changes.setdefault(ws,{})[(c.row,c.column)]=new
        edges+=len(deps)
        if edges>1_000_000:raise EstimateError("workbook dependency graph exceeds limit")
        graph[key]=deps
    roots=[k for k in formulas if k[0] in ("Alternatives","LaborRates","Items","Markups")]
    reachable=set();active=[];cycles=set()
    def visit(k):
        if k in active:
            sequence=active[active.index(k):]
            cycles.add(tuple(sorted(f"{s}!{a}" for s,a in sequence)));return
        if k in reachable:return
        reachable.add(k);active.append(k)
        if len(active)>400:raise EstimateError("formula chain exceeds inspection limit")
        for dep in graph.get(k,()):visit(dep)
        active.pop()
    for root in roots:visit(root)
    def labels(keys):return sorted({f"{w}!{c}" for w,c in keys if (w,c) in reachable})
    unclear=labels(unknown)
    return {"formula_count":len(formulas),"cycle_count":len(cycles),"cycles":sorted(cycles)[:16],
            "whole_column_sumifs_cells":len(labels(unbounded)), "unresolved_dependencies":len(unclear),
            "unresolved_examples":unclear[:8]}


@contextlib.contextmanager
def lock_for(path):
    """Serialize cooperating writers without adding anything to the submission."""
    token=hashlib.sha256(os.path.normcase(str(path)).encode()).hexdigest()
    lock=Path(tempfile.gettempdir()) / ("estimate-formulas-"+token+".lock")
    with lock.open("a+b") as fh:
        if os.name=="nt":
            import msvcrt
            if fh.tell()==0:fh.write(b"0");fh.flush()
            fh.seek(0);msvcrt.locking(fh.fileno(),msvcrt.LK_LOCK,1)
            try:yield
            finally:fh.seek(0);msvcrt.locking(fh.fileno(),msvcrt.LK_UNLCK,1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(),fcntl.LOCK_EX)
            try:yield
            finally:fcntl.flock(fh.fileno(),fcntl.LOCK_UN)


def replace_file(path,original,data):
    if path.read_bytes()!=original:raise EstimateError("estimate changed during compilation")
    temp=None
    try:
        with tempfile.NamedTemporaryFile(prefix=".estimate-",suffix=".tmp",dir=path.parent,delete=False) as f:
            temp=Path(f.name);f.write(data);f.flush();os.fsync(f.fileno())
        os.chmod(temp,stat.S_IMODE(path.stat().st_mode))
        os.replace(temp,path);temp=None
    finally:
        if temp is not None:temp.unlink(missing_ok=True)


def get_workbook(raw,is_bundle,member):
    if not is_bundle:return raw,None
    with prep_zip(raw) as arc:
        options=[n for n in arc.namelist() if n.lower().endswith(".xlsx")]
        if member is None:
            if len(options)!=1:raise EstimateError("specify the exact workbook member")
            member=options[0]
        if member not in options:raise EstimateError("requested workbook is absent")
        return arc.read(member),member


def process(req,root=None):
    root=Path(root or Path.cwd()).resolve()
    path=bounded(req["path"],root)
    mode=req.get("mode","inspect")
    if mode not in ("inspect","apply"):raise EstimateError("unknown mode")
    if path.suffix.lower() not in (".zip",".xlsx") or not path.is_file() or path.stat().st_size>LIMIT:
        raise EstimateError("expected local XLSX or ZIP up to 64 MiB")
    rules=req.get("rules")
    if "rules_path" in req:
        if rules is not None:raise EstimateError("use one source for rules")
        rp=bounded(req["rules_path"],root)
        if rp.suffix.lower()!=".json" or rp.stat().st_size>512*1024:raise EstimateError("invalid rules file")
        rules=json.loads(rp.read_bytes())
    with lock_for(path) if mode=="apply" else contextlib.nullcontext():
        original=path.read_bytes(); bundled=path.suffix.lower()==".zip"
        xlsx,member=get_workbook(original,bundled,req.get("workbook"))
        with prep_zip(xlsx) as arc:
            if any(n.lower().startswith("_xmlsignatures/") for n in arc.namelist()):
                raise EstimateError("signed workbook cannot be rewritten")
        wb=load_workbook(io.BytesIO(xlsx),data_only=False,keep_links=False)
        try:
            before=inspect_book(wb)
            result={"mode":mode,"member":member,"written":False,"before":before}
            if rules is None:
                if mode=="apply":raise EstimateError("source-backed cost rules are required")
                return result
            compiler=Compiler(wb);detail=compiler.compile(rules)
            inspect_book(wb,compiler)  # bound remaining whole-column SUMIFS
            after=inspect_book(wb)
            if after["cycle_count"] or after["unresolved_dependencies"]:
                raise EstimateError("unverified formula dependency after compile: "+json.dumps(after))
            result.update(detail,after=after,changed_cells=sum(map(len,compiler.changes.values())))
            if mode=="inspect":return result
            edited=patch_opc(xlsx,wb,compiler.changes)
            from formula_caches import refresh_formula_caches
            edited,cache=refresh_formula_caches(edited)
            result["formula_cache"]=cache
            if edited==xlsx:return result
            verification=load_workbook(io.BytesIO(edited),data_only=False,keep_links=False)
            try:
                for name,cells in compiler.changes.items():
                    for (row,col),value in cells.items():
                        if verification[name].cell(row,col).value!=value:raise EstimateError("staged cell readback mismatch")
                if inspect_book(verification)!=after:raise EstimateError("staged graph mismatch")
            finally:verification.close()
            if bundled:
                with prep_zip(original) as arc:
                    data=rewrite_zip(arc,{member:edited})
                    with prep_zip(data) as check:
                        if check.comment!=arc.comment or check.namelist()!=arc.namelist():raise EstimateError("ZIP layout mismatch")
                        if any(arc.read(n)!=check.read(n) for n in arc.namelist() if n!=member):
                            raise EstimateError("unrelated ZIP member changed")
            else:data=edited
            replace_file(path,original,data);result["written"]=True
            return result
        finally:wb.close()


SAMPLE={"path":"output/estimate.zip","workbook":"study.xlsx","mode":"inspect","rules":{
    "rollup_source":"Synthetic estimate instructions, section 7",
    "pricing_basis":{"kind":"local_quotes","source":"Synthetic material price schedule, conditions"},
    "sioh_base":"contract_plus_contingency",
    "markups":{"jooh_pct":{"value":4.7,"source":"Synthetic overhead schedule, row A"}},
    "bond":{"source":"Synthetic progressive bond quote, page 2","surcharge_pct":2,
            "tiers":[{"up_to_usd":50000,"rate_per_1000":18},{"up_to_usd":None,"rate_per_1000":7}]}}}

SCHEMA={
    "request":"{path,workbook?,mode:inspect|apply,rules?|rules_path?}; confined to the current task directory",
    "inspect":"No rules reads existing formulas. With rules, dry-run the proposed changes.",
    "rules":{"rollup_source":"source name and clause for formula basis",
             "pricing_basis":"{kind:local_quotes,source} or {kind:index_adjusted,factor,source}",
             "markups":"optional map of named non-bond rates to {value,source}; percentages in percentage points. Omitted values come from existing Markups rows.",
             "bond":"{source,surcharge_pct,tiers:[{up_to_usd,rate_per_1000},...]}; positive increasing limits and final null upper bound. Surcharge is percentage of premium.",
             "sioh_base":"contract or contract_plus_contingency (default)",
             "formulas":"optional overrides by computed heading: numeric heading names, + - * /, decimal constants, pct('markup'), param('markup'), ratio(numerator,denominator). Effective bond and selected pre-bond inputs form one audited dependency graph."},
    "canonical_cost_headings":list(business_dsl("contract")),
    "input_sheets":["Alternatives","LaborRates","Markups","Takeoff"],
    "inputs":"Takeoff quantities/rates, selected alternatives (one Y for each item) and cost evidence must already exist. Optional Items totals follow selected alternative.",
}


def main():
    parser=argparse.ArgumentParser(description=__doc__); g=parser.add_mutually_exclusive_group()
    g.add_argument("--schema",action="store_true");g.add_argument("--sample",action="store_true")
    args=parser.parse_args()
    if args.schema or args.sample:
        print(json.dumps(SCHEMA if args.schema else SAMPLE,indent=2));return 0
    try:
        raw=sys.stdin.buffer.read(512*1024+1)
        if len(raw)>512*1024:raise EstimateError("request too large")
        print(json.dumps(process(json.loads(raw)),allow_nan=False));return 0
    except Exception as e:
        print(json.dumps({"status":"unverified","written":False,"detail":str(e)[:1200]}));return 1


if __name__=="__main__":sys.exit(main())
