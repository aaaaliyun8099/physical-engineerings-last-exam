"""Read average hourly equipment rates from submitted EP regional schedules.

The input is a regional EP PDF, local fuel invoice, and the equipment IDs in
the estimator's workbook. All monetary values are read from the current job.
"""
from decimal import Decimal
from collections import defaultdict
from io import BytesIO
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import pymupdf as pdf


def dollars(line):
    return [Decimal(x.replace(",", "")) for x in re.findall(r"\$\s*([\d,]+\.\d{2})", line)]


def fuel_kind(text):
    t=text.casefold()
    if "gasoline" in t: return "gasoline"
    if "diesel" in t:
        if re.search(r"off[ -]?road|dyed", t): return "diesel-off"
        if re.search(r"on[ -]?road|highway", t): return "diesel-on"
    return None


def invoice_prices(path):
    prices={}
    with pdf.open(path) as doc:
        for page in doc:
            for line in page.get_text(sort=True).splitlines():
                kind=fuel_kind(line)
                amounts=dollars(line)
                if kind and len(amounts)==2:
                    prices.setdefault(kind,set()).add(amounts[0])
    return {k:v.pop() for k,v in prices.items() if len(v)==1}


def on_row(page, wanted):
    words=[]
    for x0,y0,x1,y1,label,*_ in page.get_text("words"):
        box=pdf.Rect(x0,y0,x1,y1)*page.rotation_matrix
        words.append((box.x0,box.y0,box.height,label))
    out={}
    for _,y,h,name in words:
        if name in wanted:
            out[name]=[text for x0,y0,h0,text in sorted(words) if abs(y-y0)<=min(h,h0)*.29]
    return out


def ep_rates(tariff, invoice, ids):
    local=invoice_prices(invoice)
    components={}; types={}; reference={}; reference_page=None
    rule_pages={}; threshold=None
    with pdf.open(tariff) as doc:
        for ix,page in enumerate(doc):
            raw=page.get_text()
            flat=' '.join(raw.casefold().split())
            if "changes in fuel cost" in flat:
                m=re.search(r"more than ([\d.]+) percent above or below",flat)
                if m:threshold=Decimal(m[1])/100;rule_pages['fuel']=ix+1
            if "fog allowance" in flat and "same ratio" in flat:rule_pages['fog']=ix+1
            if not reference and 'gasoline cost per gallon' in flat:
                for line in page.get_text(sort=True).splitlines():
                    kind=fuel_kind(line);nums=dollars(line)
                    if kind and len(nums)==1:reference[kind]=nums[0]
                if reference:reference_page=ix+1
            if not any(i in raw for i in ids):continue
            page_rows=on_row(page,ids)
            for ident,tokens in page_rows.items():
                if "FOG" in raw and 'SEVERE' in raw and "DEPR" in raw:
                    # EP Table 2-2 has two sets of columns. The first covers
                    # average operating conditions. Reconcile all seven components.
                    labels=[t for t in tokens[tokens.index(ident)+1:] if re.fullmatch(r'[\d,]+\.\d{2}',t)]
                    if len(labels) not in (8,16):continue
                    v=[Decimal(x.replace(',','')) for x in labels[:8]]
                    if abs(sum(v[:7])-v[7])>Decimal('.04'):continue
                    if ident in components:raise ValueError(f'ambiguous expense table row for {ident}')
                    components[ident]=(v[2],v[3],v[-1],ix+1)
                elif ("HORSEPOWER" in raw or "HORSEPOWER" in flat.upper()) and 'FUEL' in raw:
                    fuels={'D-OFF':'diesel-off','D-ON':'diesel-on','G':'gasoline','GAS':'gasoline'}
                    matched={fuels[t.upper()] for t in tokens if t.upper() in fuels}
                    if len(matched)==1:types[ident]=(matched.pop(),ix+1)
    if threshold is None or set(rule_pages)!={'fuel','fog'} or not reference_page:
        raise ValueError('the adjustment provisions or reference fuel prices were not established')
    result={}
    for ident in sorted(set(components)&set(types)):
        fuel,fog,total,rate_page=components[ident];kind,type_page=types[ident]
        if kind not in local or kind not in reference or reference[kind]<=0:continue
        ratio=local[kind]/reference[kind]
        adjusted=total+(fuel+fog)*(ratio-1) if abs(ratio-1)>threshold else total
        result[ident]={'hourly_usd':float(adjusted),'base_hourly':float(total),'fuel_component':float(fuel),'fog_component':float(fog),
            'fuel':kind,'reference_per_gallon':float(reference[kind]),'job_per_gallon':float(local[kind]),'threshold_fraction':float(threshold),
            'table_pages':[type_page,rate_page],'adjustment_pages':rule_pages,'reference_price_page':reference_page}
    return result


def unique(paths, description):
    if len(paths)!=1:raise ValueError(f"expected one current {description}, found {len(paths)}")
    return paths[0]


def records(sheet, required):
    for row in sheet:
        headers={str(c.value).strip().casefold():i for i,c in enumerate(row) if c.value is not None}
        if required<=headers.keys():
            return [{k:cells[i] for k,i in headers.items()} for cells in sheet.iter_rows(min_row=row[0].row+1)
                    if any(c.value is not None for c in cells)]
    raise ValueError(f"{sheet.title} has no header with the requested fields")


def originals(root, hashes, supplied):
    from openpyxl import load_workbook
    if not hashes:raise ValueError("original job fingerprints are required")
    paths=[root / n for n in hashes]
    def select(key,predicate):
        paths_=[p for p in paths if p.is_file() and predicate(p)] if key not in supplied else [root/supplied[key]]
        p=unique(paths_,key)
        if p.resolve()!=p or not p.is_relative_to(root) or hashes.get(p.relative_to(root).as_posix())!=hashlib.sha256(p.read_bytes()).hexdigest():
            raise ValueError(f"{key} differs from the issued file")
        return p
    sched=select("regional_tariff",lambda p:p.suffix.casefold()==".pdf" and re.search(r"\bregion|[_ -]region",p.stem,re.I) and re.search(r"1110[^\d]+1[^\d]+8",p.stem))
    fuel=select("fuel_invoice",lambda p:p.suffix.casefold()==".pdf" and all(k in p.name.casefold() for k in ("fuel","invoice")))
    rental=select("rental_quote",lambda p:p.suffix.casefold()==".pdf" and all(k in p.name.casefold() for k in ("rental","quot")))
    def crew_book(p):
        if p.suffix.casefold()!=".xlsx":return False
        w=load_workbook(p,read_only=True);names=set(w.sheetnames);w.close()
        return {"LaborUnits","Crews"}<=names
    units=select("crew_database",crew_book)
    return sched,fuel,rental,units


def rental_prices(path,ids):
    prices={}
    with pdf.open(path) as doc:
        for page in doc:
            lines=page.get_text(sort=True).splitlines()
            if not any(re.search(r"(per hour|hourly rate)",l,re.I) for l in lines):continue
            for l in lines:
                fields=l.split(); val=dollars(l)
                if fields and fields[0] in ids and len(val)==1:
                    if fields[0] in prices and prices[fields[0]]!=float(val[0]):raise ValueError("conflicting rental prices")
                    prices[fields[0]]=float(val[0])
    return prices


def labor_units(db, units, roster):
    notes=[str(row[0].value) for row in db["Notes"] if row[0].value]
    conversion=None
    for note in notes:
        m=re.search(r"\bMH\s*[x×]\s*([\d.]+)\s*/\s*([\d.]+)",note,re.I)
        if m and "p-405" in note.casefold() and "efficiency" in note.casefold():
            conversion=float(m[1])/float(m[2])
    gear=defaultdict(list)
    for row in roster:
        if str(row['resource type'].value).casefold().startswith('equipment'):
            gear[row['crew'].value].append(str(row['classification / description'].value).casefold())
    values={}
    for r in units:
        code=r["code"].value;crew=r["crew"].value;unit=r["mh per unit"].value
        if not isinstance(unit,(float,int)) or unit<=0:continue
        basis=str(r["basis"].value).casefold()
        if 'historical' in basis:
            values[code]=float(unit);continue
        if "p-405" not in basis or not conversion:continue
        adjusted=float(unit)*conversion
        # A size-dependent schedule must be reconciled with the selected
        # conductor, which does not follow from an LF quantity alone.
        desc=str(r['description'].value).casefold()
        if "string" in desc and any('string conductors larger than' in n.casefold() for n in notes):continue
        for note in notes:
            n=note.casefold()
            m=re.search(r"when using (.*?) use ([\d.]+) multiplier \(table ([\d-]+)",n)
            if not m or ("table "+m[3]) not in basis:continue
            if "historical" in n:n=n.split("historical")[0]
            equipment=m[1]
            key=next((x for x in ("puller","bucket") if x in equipment),None)
            if not key or not any(key in g for g in gear[crew]):continue
            listed=re.search(r"(?<![\w-])"+re.escape(str(code).casefold())+r"(?![\w-])",n)
            described=any(word in n and word in desc for word in ("crossarm","guy","string"))
            if listed or described:adjusted*=float(m[2])
        values[code]=adjusted
    return values


def calculate(root, req):
    from openpyxl import load_workbook
    from cost_formulas import bounded, get_workbook, patch_opc, prep_zip, rewrite_zip
    if req.get('action')=='schema':
        return {"action":"audit|apply","package":"your complete ZIP","output":"distinct ZIP for apply",
                "sources":{"regional_tariff":"issued regional EP rate volume","fuel_invoice":"current jobsite prices",
                           "rental_quote":"issued hourly rental quote","crew_database":"issued labor units, crews and notes workbook"},
                "basis":"EP average operating conditions with the cited fuel and FOG adjustment. Review allowances, selection of crew, market conditions and conductor sizes separately."}
    if req.get("action","audit") not in ("audit","apply"):raise ValueError("unknown costing action")
    root=Path(root).resolve()
    schedule,fuel,quote,database=originals(root,req.get("_initial_hashes"),req.get("sources",{}))
    package=bounded(req["package"],root)
    if package.suffix.casefold()!=".zip":raise ValueError("expected a study ZIP")
    raw=package.read_bytes()
    book_data,member=get_workbook(raw,True,req.get("workbook"))
    wb=load_workbook(BytesIO(book_data),data_only=False)
    db=load_workbook(database,read_only=True,data_only=True)
    try:
        rates=records(wb["EquipmentRates"],{"equipment_id","hourly_rate_usd"})
        take=records(wb["Takeoff"],{"item_id","type","code","quantity","unit","labor_mh","labor_usd","equipment_usd"})
        alternatives=records(wb["Alternatives"],{"item_id","type","equipment_usd"})
        roster=records(db["Crews"],{"crew","crew size (craft)","resource type","resource code","count","classification / description"})
        units=records(db["LaborUnits"],{"code","crew","unit","mh per unit","basis","description"})
        productivity=labor_units(db,units,roster)
        from mv_study import ExcelValues
        ev=ExcelValues(wb)
        employee_rates={}
        for r in records(wb["LaborRates"],{"class","loaded_rate_usd"}):
            cell=r['loaded_rate_usd']
            try:employee_rates[r['class'].value]=float(ev.value("LaborRates",cell.coordinate))
            except (ArithmeticError,ValueError,TypeError,KeyError):continue
        all_ids={str(r["equipment_id"].value) for r in rates}
        source_rates=ep_rates(schedule,fuel,all_ids)
        prices={k:v["hourly_usd"] for k,v in source_rates.items()}
        rented=rental_prices(quote,all_ids);prices.update(rented)
        op_crew={}; units_by_code={}; crews=defaultdict(list); labor_crews=defaultdict(list); sizes={}
        for r in units:
            op=str(r["code"].value);crew=r["crew"].value
            if op in op_crew and op_crew[op]!=crew:raise ValueError("ambiguous labor code")
            op_crew[op]=crew
            units_by_code[op]=r
        for r in roster:
            kind=str(r["resource type"].value).casefold()
            if not kind.startswith(("equipment","labor")):continue
            crew=r["crew"].value;size=float(r["crew size (craft)"].value);count=float(r["count"].value)
            if size<=0 or count<=0 or sizes.get(crew,size)!=size:raise ValueError("inconsistent crew counts")
            sizes[crew]=size
            group=crews if kind.startswith("equipment") else labor_crews
            group[crew].append((str(r["resource code"].value),count))
        edits={};pending=set();sum_cost=defaultdict(float);touched_groups=set();incomplete=set()
        def update(sheet,cell,new):
            old=cell.value
            if cell.data_type=="f":return False
            if isinstance(old,(int,float)) and abs(old-new)<=.005:return False
            edits.setdefault(sheet,{})[(cell.row,cell.column)]=round(new,6);return True
        for r in rates:
            id_=str(r["equipment_id"].value)
            if id_ in prices:update("EquipmentRates",r["hourly_rate_usd"],prices[id_])
        for row in take:
            group=(row['item_id'].value,row['type'].value)
            cell=row["equipment_usd"];old=cell.value
            code=row["code"].value;crew=op_crew.get(code);items=crews.get(crew)
            labor=row["labor_mh"].value
            rule=units_by_code.get(code)
            quantity=row['quantity'].value
            previous_labor=labor
            if (rule and code in productivity and row['labor_mh'].data_type!='f' and row['labor_usd'].data_type!='f'
                    and isinstance(quantity,(int,float)) and quantity>0
                    and str(row['unit'].value).casefold()==str(rule['unit'].value).casefold()
                    and sum(n for _,n in labor_crews[crew])==sizes.get(crew,-1)
                    and all(i in employee_rates for i,_ in labor_crews[crew])):
                labor=quantity*productivity[code]
                update('Takeoff',row['labor_mh'],labor)
                update('Takeoff',row['labor_usd'],labor/sizes[crew]*sum(employee_rates[i]*n for i,n in labor_crews[crew]))
                if previous_labor in (0,None) and isinstance(old,(float,int)) and old>0:
                    # A pre-existing independent equipment allowance with zero
                    # recorded labor cannot be attributed to a particular machine.
                    pending.add(str(code))
                    sum_cost[group]+=old
                    continue
            if items and isinstance(labor,(int,float)) and labor>=0 and all(i in prices for i,n in items):
                new=labor/sizes[crew]*sum(prices[i]*n for i,n in items)
                if update("Takeoff",cell,new):touched_groups.add(group);old=round(new,6)
            elif items:pending.add(str(code))
            if isinstance(old,(float,int)):sum_cost[group]+=old
            elif old not in (None,""):incomplete.add(group)
        for row in alternatives:
            group=(row['item_id'].value,row['type'].value)
            if group in touched_groups-incomplete:update("Alternatives",row["equipment_usd"],sum_cost[group])
        result={"owned_rates":source_rates,"rental_rates":rented,"changed_cells":{s:len(v) for s,v in edits.items()},
                "examples":[{"sheet":sheet,"cell":wb[sheet].cell(r,c).coordinate,"current":wb[sheet].cell(r,c).value,"calculated":v}
                            for sheet,changes in edits.items() for (r,c),v in list(changes.items())[:4]],
                "unresolved_labor_codes":sorted(pending),"uncalculated_alternative_groups":len(incomplete&touched_groups)}
        if req.get("action")=="apply" and edits:
            dest=bounded(req['output'],root)
            if dest==package or dest.exists():raise ValueError("choose a new output ZIP")
            patched=patch_opc(book_data,wb,edits)
            from formula_caches import refresh_formula_caches
            patched,result['formula_cache']=refresh_formula_caches(patched)
            with prep_zip(raw) as arc:updated=rewrite_zip(arc,{member:patched})
            with tempfile.NamedTemporaryFile(dir=dest.parent,delete=False) as f:
                tmp=Path(f.name)
                try:
                    f.write(updated);f.flush();os.fsync(f.fileno());f.close();os.link(tmp,dest)
                finally:tmp.unlink(missing_ok=True)
            result['written']=True
        return result
    finally:
        db.close();wb.close()


if __name__=="__main__":
    import sys
    try:out=calculate(Path.cwd(),json.load(sys.stdin))
    except Exception as e:out={"status":"unverified","detail":str(e)[:260]}
    print(json.dumps(out,allow_nan=False))
