"""Read-only, provisional crossing hints for a current Segments workbook and frozen source manifest."""
import csv
import hashlib
import math
import re
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

from shapely.geometry import LineString
from profile_review import finite, parts, positive, route_rows


def norm(text):
    return ' '.join(re.findall(r'[a-z]+|[0-9]+',str(text).casefold()))


def verified_sources(root, manifest):
    base=Path(root).resolve()
    for rel,digest in manifest.items():
        rel=Path(rel)
        if rel.is_absolute() or '..' in rel.parts:raise ValueError("untrusted source-manifest path")
        if any(set(norm(part).split()) & {'archive','superseded','withdrawn','obsolete','output'} for part in rel.parts):continue
        suffix=rel.suffix.lower();name=norm(rel.stem)
        if suffix!='.csv' and not (suffix=='.pdf' and re.search(r'\b(?:transmittal|quote|catalog(?:ue)?|dimensions|design standard|criteria|specification|submittal)\b',name)):continue
        p=(base/rel).resolve()
        if base not in p.parents or not p.is_file():raise ValueError(f"source missing: {rel.as_posix()}")
        actual=hashlib.sha256(p.read_bytes()).hexdigest()
        if actual!=str(digest).lower():raise ValueError(f"source changed: {rel.as_posix()}")
        yield rel.as_posix(),p


def find_survey(paths):
    aliases={'id':{'utility id','utility identifier'},'point':{'point no','point id','point number'},
             'x':{'x ft','easting ft'},'y':{'y ft','northing ft'},'top':{'top of pipe depth in','depth to top in','top depth in'},
             'od':{'outside diameter in','outer diameter in'}}
    found=[]
    for rel,p in paths:
        if p.suffix.lower()!='.csv':continue
        with p.open(encoding='utf-8-sig',newline='') as inp:
            r=csv.DictReader(inp);fields=r.fieldnames or []
            columns={k:[field for field in fields if norm(field) in names] for k,names in aliases.items()}
            if not all(len(c)==1 for c in columns.values()):continue
            seq=defaultdict(list)
            ids=set()
            for row in r:
                v={k:row[c[0]] for k,c in columns.items()}
                key=v['id'].strip();point=v['point'].strip()
                if not key or not point or (key,point) in ids:raise ValueError(f"ambiguous utility or point in {rel}")
                ids.add((key,point))
                seq[key].append((point,finite(v['x']),finite(v['y']),finite(v['top']),positive(v['od'])))
            if not seq or any(len(v)<2 for v in seq.values()):raise ValueError(f"incomplete survey centerline in {rel}")
            found.append((rel,seq))
    if len(found)!=1:raise ValueError("expected one unambiguous, unit-labelled utility survey; verify source selection")
    return found[0]


def read_pdfs(paths):
    import pymupdf
    texts={}
    for rel,p in paths:
        if p.suffix.lower()!='.pdf':continue
        with pymupdf.open(p) as doc:
            # This fast path handles short, project-specific evidence. Long code books
            # require a targeted manual citation or the full review.
            if len(doc)>30:continue
            texts[rel]=[pg.get_text() for pg in doc]
    return texts


def confirmed_current(rel,transmittals):
    stem=norm(Path(rel).stem)
    rev=re.search(r'\b(?:rev|revision)\s+(\w+)',stem)
    if not rev:return False
    title=stem[:rev.start()].strip();qualifiers=set(title.split())
    for text in transmittals:
        lines=[norm(x) for x in text.splitlines() if x.strip()]
        for n in range(len(lines)-2):
            if (qualifiers.issubset(set(lines[n].split())) and
                    re.match(r'(?:rev|revision) '+re.escape(rev[1])+r'\b',lines[n+1]) and
                    lines[n+2]=='current'):
                return True
    return False


def recognize_dimensions(texts):
    columns=re.compile(r'Trade size\s*\(in\)\s*Average OD\s*\(in\)\s*Average ID\s*\(in\)',re.I)
    row=re.compile(r'^(PVC Type EB[- ]?\d+|HDPE SDR[- ]?\d+|PVC Schedule \d+|Rigid galvanized steel)\s*\n\s*(\d+(?:\.\d+)?)\s*\n\s*(\d+(?:\.\d+)?)\s*\n\s*(\d+(?:\.\d+)?)\s*$',re.M|re.I)
    hits=defaultdict(list)
    for f,pages in texts.items():
        for n,text in enumerate(pages,1):
            head=columns.search(text)
            if not head:continue
            for m in row.finditer(text[head.end():]):
                od,inside=float(m[3]),float(m[4])
                if od>inside>0:hits[(norm(m[1]),float(m[2]))].append((od,f,n))
    return hits


def issued_rules(texts):
    index=[p for rel,pages in texts.items() if 'transmittal' in norm(Path(rel).stem) for p in pages]
    results=[]
    for f,pages in texts.items():
        if not confirmed_current(f,index):continue
        for n,text in enumerate(pages,1):
            t=' '.join(text.split())
            cross=re.search(r'vertical separation\s+(\d+(?:\.\d+)?)\s*(?:inches|in)\b\s+at crossings',t,re.I)
            if not cross:continue
            ce=re.search(r'(?:ductbanks?|encased ducts?)\s*:\s*(?:Type )?(EB[- ]?\d+)\s+PVC in concrete encasement[^.;]{0,120}?(\d+(?:\.\d+)?)\s*in spacing and\s*(\d+(?:\.\d+)?)\s*in cover',t,re.I)
            hd=re.search(r'directional bores?\s*:[^.;]{0,130}?\b(HDPE SDR[- ]?\d+)\b',t,re.I)
            results.append(dict(crossing_in=float(cross[1]),source=f,page=n,
                       ce_material=norm('PVC Type '+ce[1]) if ce else None,
                       gap_in=float(ce[2]) if ce else None,edge_in=float(ce[3]) if ce else None,
                       hd_material=norm(hd[1]) if hd else None))
    return results[0] if len(results)==1 else {}


def nominal_height(row,rules,dims):
    method=norm(row['method'])
    ce=method in ('ce','cedb','concrete encased ductbank','concrete encased duct bank')
    hd=method in ('hdd','horizontal directional drilling','directional bore')
    if not ce and not hd:return None,'method/envelope requires independent evidence',None
    material=rules.get('ce_material' if ce else 'hd_material')
    if not material:return None,'unconfirmed current material/section rule',None
    candidates=dims.get((material,positive(row['duct_size_in'])),[])
    if not candidates or len({v[0] for v in candidates})!=1:return None,'unresolved catalogue diameter',None
    od,source,page=candidates[0]
    levels=positive(row['duct_rows']);cols=positive(row['duct_cols'])
    if not levels.is_integer() or not cols.is_integer():return None,'invalid conduit arrangement',None
    if hd and levels!=1:return None,'bore bundle stacking/spacing and reamed envelope need review',None
    h=od*levels+(levels-1)*rules['gap_in']+2*rules['edge_in'] if ce else od
    return h,None,(source,page)


def screen_nominal(package,input_root,source_hashes,*,max_rows=12):
    """Return ranked hints only. The caller must supply its own pre-solve input digest manifest."""
    result={'status':'unverified','scope':'Nominal section centerline crossings in plan, using stated depths below grade. Confirm common finished grade, field survey, road and bore limits, curves, bore tolerances and actual physical envelope before accepting a design.'}
    try:
        paths=list(verified_sources(input_root,source_hashes));survey_path,survey=find_survey(paths)
        texts=read_pdfs(paths);dims=recognize_dimensions(texts);criteria=issued_rules(texts)
        threshold=criteria.get('crossing_in')
        if not criteria:result['source_issue']='Current material specification and numeric clearance could not be uniquely confirmed against a transmittal.'
        groups=route_rows(package);records=[];seen=set();skipped=Counter()
        for item,rows in groups.items():
            for row in rows:
                method=norm(row['method'])
                if method in ('oh','overhead','ct','tray','cable tray','rmc'):continue
                try:
                    pts=[tuple(map(finite,p.strip().split(','))) for p in str(row['route']).split(';')]
                    if len(pts)<2 or any(len(p)!=2 for p in pts):raise ValueError("segment coordinates")
                    design=LineString(pts)
                except (ValueError,TypeError,KeyError,IndexError):
                    skipped['incomplete submitted segment route']+=1;continue
                try:
                    h,issue,dimension_source=nominal_height(row,criteria,dims)
                except (ValueError,TypeError,KeyError,IndexError):
                    h,issue,dimension_source=None,'missing section dimensions',None
                try:
                    cover=finite(row['cover_in'])
                    if cover<0:raise ValueError("cover negative")
                except (ValueError,TypeError,KeyError,IndexError):
                    cover=None
                for name,samples in survey.items():
                    for a,b in zip(samples,samples[1:]):
                        ln=LineString([a[1:3],b[1:3]])
                        if ln.length<=0:raise ValueError("nonunique utility locations")
                        for hit in parts(design.intersection(ln)):
                            if hit.geom_type!='Point':
                                skipped['coincident plan alignment, verify parallel clearance']+=1;continue
                            xy=tuple(round(x,4) for x in hit.coords[0])
                            key=(item,row['seg_no'],name,xy)
                            if key in seen:continue
                            seen.add(key)
                            u=ln.project(hit)/ln.length;top=a[3]+u*(b[3]-a[3]);bottom=top+a[4]+u*(b[4]-a[4])
                            e={'item':item,'seg':row['seg_no'],'method':row['method'],'utility':name,'xy_ft':xy,'existing_depth_range_in':[round(top,3),round(bottom,3)],'proposed_top_in':cover,'survey_points':[a[0],b[0]]}
                            if h is None or cover is None:e.update(nominal_clear_in=None,action=issue or 'missing submitted crown depth')
                            else:
                                gap=max(top-cover-h,cover-bottom)
                                e.update(proposed_bottom_in=round(cover+h,3),nominal_clear_in=round(gap,3),action='rework nominal crossing' if threshold is not None and gap<threshold else 'verify field elevations and construction envelope')
                            records.append(e)
        records.sort(key=lambda x:(0 if x['action']=='rework nominal crossing' else 1 if x['nominal_clear_in'] is None else 2,x['nominal_clear_in'] if x['nominal_clear_in'] is not None else 0,x['item']))
        if not isinstance(max_rows,int) or max_rows<1:raise ValueError('max_rows must be a positive integer')
        catalogs=sorted({(p,n) for values in dims.values() for _,p,n in values})
        result.update(survey=survey_path,catalogs=catalogs,criterion={'required_in':threshold,'file':criteria.get('source'),'page':criteria.get('page')},count=len(records),priority_count=sum(x['action']=='rework nominal crossing' for x in records),omitted=max(0,len(records)-max_rows),rows=records[:max_rows],pending=dict(skipped))
    except (KeyError,TypeError,ValueError,IndexError,OSError,ImportError,UnicodeError,RuntimeError,zipfile.BadZipFile) as err:
        result['source_issue']=str(err)
    return result
