"""Recalculate an explicitly specified, day-interpolated construction index."""
from bisect import bisect_left
from datetime import date, datetime
from fractions import Fraction
import hashlib
from io import BytesIO
from pathlib import Path
import re


def interpolate(series, when):
    dates=sorted(series)
    i=bisect_left(dates,when)
    if i<len(dates) and dates[i]==when:return series[when][0],[series[when][1]]
    if not 0<i<len(dates):raise ValueError("date outside the issued index table")
    a,b=dates[i-1:i+1]
    x,ra=series[a];y,rb=series[b]
    return x+(y-x)*Fraction((when-a).days,(b-a).days),[ra,rb]


def original_bytes(root, path, hashes):
    if path.resolve()!=path or not path.is_relative_to(root):raise ValueError("source outside project")
    data=path.read_bytes()
    if hashes.get(path.relative_to(root).as_posix())!=hashlib.sha256(data).hexdigest():
        raise ValueError("source differs from original")
    return data


def resolve(root, hashes):
    import pymupdf
    from openpyxl import load_workbook
    root=Path(root).resolve()
    paths=[root/k for k in hashes if not re.search(r"superseded|withdrawn|obsolete|(?:^|[_. -])draft(?:[_. -]|$)",k,re.I)]
    mandates=[]
    for p in paths:
        if p.suffix.lower()!=".pdf" or not re.search(r'(?<![a-z])rfp(?![a-z])|request.for.proposal',p.stem,re.I):continue
        with pymupdf.open(stream=original_bytes(root,p,hashes),filetype="pdf") as doc:
            pages=[' '.join(page.get_text(sort=True).split()) for page in doc]
        text=' '.join(pages)
        rule=re.search(r"([A-Z]{2,6})\s+([\d-]+)\s+Table\s+([\d-]+)\s+factor at the midpoint of construction divided by the factor at the study date,? interpolated linearly by day",text,re.I)
        start=set(re.findall(r"\bstudy date\s*[:=]?\s*(\d{4}-\d\d-\d\d)",text,re.I))
        end=set(re.findall(r"\bmidpoint of construction\s*[:=]?\s*(\d{4}-\d\d-\d\d)",text,re.I))
        if rule and len(start)==len(end)==1:mandates.append((p,rule.groups(),date.fromisoformat(start.pop()),date.fromisoformat(end.pop())))
    if len(mandates)!=1:return {"status":"unverified","reason":"no unique controlling day-interpolation provision and project dates"}
    rfp,(series_name,series_id,table_id),start,end=mandates[0]
    def ident(s):return re.sub(r'[^a-z0-9]','',s.casefold())
    matching=[p for p in paths if p.suffix.lower()==".xlsx" and ident(series_name+series_id) in ident(p.stem)]
    if len(matching)!=1:return {"status":"unverified","reason":"no unique original data table for the cited standard"}
    data=matching[0]; book=load_workbook(BytesIO(original_bytes(root,data,hashes)),read_only=True,data_only=True)
    try:
        sheets=[s for s in book if re.match(r'^table\s+'+re.escape(table_id)+r'(?:$|\b)',s.title,re.I)]
        if len(sheets)!=1:return {"status":"unverified","reason":"no unique index sheet"}
        sh=sheets[0];head=None;series={}
        for n,row in enumerate(sh.values,1):
            if head is None:
                names=[str(v or '').casefold().strip() for v in row]
                ds=[i for i,v in enumerate(names) if v.startswith('midpoint of construction')]
                fs=[i for i,v in enumerate(names) if v=='escalation factor']
                if len(ds)==len(fs)==1:head=(ds[0],fs[0])
                continue
            d,f=row[head[0]],row[head[1]]
            if isinstance(d,datetime):d=d.date()
            if not isinstance(d,date) or not isinstance(f,(int,float)) or f<=0:continue
            if d in series:raise ValueError('duplicate index date')
            series[d]=(Fraction(str(f)),n)
        v0,l0=interpolate(series,start);v1,l1=interpolate(series,end)
        return {"status":"verified","factor":float(v1/v0),"base_date":start.isoformat(),"midpoint":end.isoformat(),
                "governing_document":rfp.name,"table":data.name,"sheet":sh.title,"base_rows":l0,"midpoint_rows":l1,
                "source":f"{rfp.name} estimating basis; {data.name}, {sh.title}, rows {','.join(map(str,sorted(set(l0+l1))))}"}
    finally:book.close()
