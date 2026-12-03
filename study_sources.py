"""Index local project documents by source and location. Run only in the task workspace."""
import csv
import hashlib
import heapq
import json
import math
import os
from collections import Counter
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import zipfile

ALLOWED={".pdf",".xlsx",".xlsm",".csv",".tsv",".txt",".md",".json",".xml",".dxf"}
SKIP={"output","outputs","artifacts","tests","grader","graders","__pycache__","node_modules"}
MAXFILE=64*1024*1024

def inventory(root):
    docs=[]
    for parent,dirs,names in os.walk(root,followlinks=False):
        dirs[:]=[n for n in dirs if not n.startswith(".") and n.lower() not in SKIP and not (Path(parent)/n).is_symlink()]
        for n in names:
            p=Path(parent)/n
            if p.suffix.lower() in ALLOWED and not p.is_symlink() and p.is_file() and p.stat().st_size<=MAXFILE:
                docs.append(p)
    return sorted(docs)

def file_hash(p):
    h=hashlib.sha256()
    with p.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):
            h.update(chunk)
    return h.hexdigest()

def snapshot(root):
    return {p.relative_to(root).as_posix():file_hash(p) for p in inventory(root)}

def initial_documents(root, hashes):
    if not isinstance(hashes, dict):
        raise ValueError("invalid initial document inventory")
    found = []
    for name, digest in hashes.items():
        p = root / name
        if (not Path(name).is_absolute() and p.resolve()==p and p.is_relative_to(root)
                and p.is_file() and p.suffix.lower() in ALLOWED and p.stat().st_size <= MAXFILE
                and file_hash(p)==digest):
            found.append(p)
    return sorted(found)

def local(root,name):
    p=(root/name).resolve()
    if not p.is_relative_to(root) or p.suffix.lower() not in ALLOWED or not p.is_file() or p.stat().st_size>MAXFILE:
        raise ValueError("source must be a project document inside the workspace")
    return p

def rows(path):
    import openpyxl
    doc=openpyxl.load_workbook(path,read_only=True,data_only=False)
    try:
        for sheet in doc:
            # Some third-party workbooks leave dimensions blank; streaming still works.
            for i,row in enumerate(sheet.values,1):
                text=" | ".join(str(v).strip() if v is not None else "" for v in row[:70]).strip(" |")
                if text: yield f"{sheet.title}!{i}",text
    finally: doc.close()

def chunks(path):
    ext=path.suffix.lower()
    if ext==".pdf":
        import pymupdf
        with pymupdf.open(path) as d:
            for i,page in enumerate(d):
                txt=page.get_text(sort=True)
                if not txt.strip():
                    yield f"page {i+1}","[diagram or scanned page; inspect visually]"
                for j in range(0,len(txt),950):
                    yield f"page {i+1}",txt[max(0,j-70):j+950]
    elif ext in {".xlsx",".xlsm"}:
        yield from rows(path)
    elif ext==".dxf":
        import ezdxf
        d=ezdxf.readfile(path)
        from collections import Counter
        hist=Counter((e.dxf.layer,e.dxftype()) for e in d.modelspace())
        for (layer,kind),n in hist.items():
            yield layer,f"Layer {layer} contains {n} {kind} entities"
        for e in d.modelspace():
            if e.dxftype() in {"TEXT","MTEXT"}:
                text=e.plain_text() if e.dxftype()=="MTEXT" else e.dxf.text
                yield e.dxf.layer,f"{text} @ ({e.dxf.insert.x:g}, {e.dxf.insert.y:g})"
    else:
        with path.open(errors="replace",encoding="utf-8-sig") as f:
            for i,line in enumerate(f,1):
                if line.strip():
                    for j in range(0,len(line),1150):
                        yield str(i),line[j:j+1150]

def index(root,docs):
    tag=hashlib.sha256(str(root).encode()).hexdigest()[:20]
    wd=Path(tempfile.gettempdir())/("ple-source-index-"+tag)
    wd.mkdir(mode=0o700,exist_ok=True)
    con=sqlite3.connect(wd/'documents.sqlite',timeout=15)
    con.execute("CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY,mtime INTEGER,size INTEGER)")
    con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS passage USING fts5(path,location,text)")
    notices=[]
    for p in docs:
        name=p.relative_to(root).as_posix();st=p.stat()
        row=con.execute("SELECT mtime,size FROM files WHERE path=?",(name,)).fetchone()
        if row==(st.st_mtime_ns,st.st_size):continue
        try:
            with con:
                con.execute("DELETE FROM passage WHERE path=?",(name,))
                con.executemany("INSERT INTO passage VALUES(?,?,?)",((name,loc," ".join(txt.split())[:1600]) for loc,txt in chunks(p)))
                con.execute("INSERT OR REPLACE INTO files VALUES(?,?,?)",(name,st.st_mtime_ns,st.st_size))
        except Exception as e:
            notices.append({"source":name,"issue":type(e).__name__})
    return con,notices

def search_results(root, docs, request, connection):
    terms = re.findall(r'[\w]+', str(request.get('query', '')))[:12]
    if not terms:
        raise ValueError('provide search terms')
    scope = str(request.get('source', '')).casefold()
    allowed = {p.relative_to(root).as_posix() for p in docs}
    terms = list(dict.fromkeys(word.casefold() for word in terms))
    query = ' OR '.join('"'+word+'"' for word in terms)
    limit = min(20, max(1, int(request.get('limit', 8))))
    sql = ("SELECT path, location, text FROM passage WHERE passage MATCH ? "
           "AND instr(lower(path), lower(?))>0")
    # SQLite's built-in BM25 uses *all* indexed sources for word frequency.
    # Rank within this scope so adding unrelated cached documents during a batch
    # cannot change the answer to the same independent question.
    matches = []
    document_frequency = Counter()
    for path, location, passage in connection.execute(sql, (query, scope)):
        if path not in allowed:
            continue
        words = re.findall(r'[\w]+', passage.casefold())
        frequencies = Counter(words)
        title_words = set(re.findall(r'[\w]+', (path+' '+location).casefold()))
        counts = {term: frequencies[term]+0.4*(term in title_words)
                  for term in terms if frequencies[term] or term in title_words}
        document_frequency.update(counts.keys())
        matches.append((path, location, passage, counts, len(words)))
    if not matches:
        return []
    size=len(matches)
    average=max(1.0,sum(item[-1] for item in matches)/size)
    weight={term:math.log1p((size-n+0.5)/(n+0.5)) for term,n in document_frequency.items()}
    def key(item):
        path,location,passage,counts,length=item
        k=1.2*(0.25+0.75*length/average)
        score=sum(weight[t]*2.2*f/(f+k) for t,f in counts.items())
        return (-score,path,location,passage)
    return [{"source": p, "location": loc, "text": txt[:1150]}
            for p,loc,txt,_,_ in heapq.nsmallest(limit,matches,key=key)]


def batch(root, requests, docs=None):
    if not isinstance(requests, list) or not 1 <= len(requests) <= 8:
        raise ValueError("batch expects one to eight independent queries")
    if any(not isinstance(q, dict) or q.get('mode') not in ('search', 'sheet', 'drawing') for q in requests):
        raise ValueError("batch query modes are search, sheet and drawing")
    docs = inventory(root) if docs is None else docs
    filters = [str(q.get('source','')).casefold() for q in requests if q['mode']=='search']
    indexed = [p for p in docs if any(filt in p.relative_to(root).as_posix().casefold() for filt in filters)]
    connection, notices = index(root, indexed) if filters else (None, [])
    results = []
    memo = {}
    try:
        for q in requests:
            signature = json.dumps(q, sort_keys=True)
            if signature not in memo:
                try:
                    if q['mode'] == 'search':
                        memo[signature] = {"hits": search_results(root, indexed, q, connection)}
                    else:
                        memo[signature] = dispatch(root, q, docs)
                except (OSError, ValueError, KeyError, ImportError) as error:
                    memo[signature] = {"error": str(error)[:180]}
            results.append({"query": q, "answer": memo[signature]})
    finally:
        if connection:
            connection.close()
    # A compact response keeps repeated tables and polylines out of model context.
    # Keep the complete answers for calculations in the same task's scratch space.
    raw = json.dumps({"results": results, "unreadable": notices}, ensure_ascii=True).encode()
    cache = Path(tempfile.gettempdir()) / ("ple-source-index-"+hashlib.sha256(str(root).encode()).hexdigest()[:20])
    cache.mkdir(mode=0o700, exist_ok=True)
    saved = cache / ("batch-"+hashlib.sha256(raw).hexdigest()[:24]+".json")
    if not saved.exists():
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as stream:
            stream.write(raw)
        os.replace(stream.name, saved)
    previews = []
    for index_number, record in enumerate(results):
        answer = record['answer']
        if len(json.dumps(answer, ensure_ascii=False)) <= 1400:
            preview = answer
        elif 'hits' in answer:
            preview = {"hits": [{**hit, "text": hit['text'][:350]} for hit in answer['hits'][:2]], "total_hits": len(answer['hits'])}
        else:
            preview = {"fields": list(answer), "total": answer.get('total', len(answer.get('rows', answer.get('entities', []))))}
        previews.append({"query_index": index_number, "answer": preview})
    return {"results": previews, "complete_answers_path": str(saved), "unreadable": notices[:8]}


def dispatch(root,s,docs=None,trusted_hashes=None):
    mode=s.get('mode','list')
    if trusted_hashes is None and docs is None:
        loader = globals().get('__loader__')
        archive = getattr(loader, 'archive', None)
        if archive:
            with zipfile.ZipFile(archive) as bundle:
                if 'initial-sources.json' in bundle.namelist():
                    trusted_hashes = json.loads(bundle.read('initial-sources.json'))
    if trusted_hashes is not None and docs is None:
        docs = initial_documents(root, trusted_hashes)
    if mode=='batch':
        return batch(root, s.get('requests'), docs)
    if docs is None and mode in ('list','search'):
        docs=inventory(root)
    if mode=='list':
        return {"files":[{"path":p.relative_to(root).as_posix(),"bytes":p.stat().st_size} for p in docs[:225]],"total":len(docs)}
    if mode=='search':
        filt=str(s.get('source','')).casefold()
        if filt:docs=[p for p in docs if filt in p.relative_to(root).as_posix().casefold()]
        con,notes=index(root,docs)
        try:
            return {"hits":search_results(root,docs,s,con),"unreadable":notes}
        finally:con.close()
    p=local(root,s.get('source',''))
    if docs is not None and p not in docs:
        raise ValueError("requested file is absent or differs from the original project sources")
    if mode=='sheet':
        import openpyxl
        doc=openpyxl.load_workbook(p,read_only=True,data_only=False)
        try:
            sheet=s.get('sheet')
            if not sheet:return {"sheets":doc.sheetnames}
            start=max(1,int(s.get('start',1)));limit=min(60,max(1,int(s.get('limit',20))))
            return {"source":p.relative_to(root).as_posix(),"sheet":sheet,"start":start,
                    "rows":[[str(v)[:350] if v is not None else None for v in r[:60]] for r in doc[sheet].iter_rows(min_row=start,max_row=start+limit-1,values_only=True)]}
        finally:doc.close()
    if mode=='drawing':
        import ezdxf
        from collections import Counter
        doc=ezdxf.readfile(p); m=doc.modelspace()
        layer=s.get('layer'); start=max(0,int(s.get('start',0)));limit=min(120,max(1,int(s.get('limit',35))))
        if not layer:return {"drawing_units":doc.units,"layer_counts":dict(Counter(e.dxf.layer for e in m))}
        ents=[e for e in m if e.dxf.layer==layer]
        out=[]
        for e in ents[start:start+limit]:
            k=e.dxftype();a={"kind":k,"handle":e.dxf.handle}
            if k=='LINE':a['xy']=[list(e.dxf.start)[:2],list(e.dxf.end)[:2]]
            elif k=='LWPOLYLINE':a.update(points_with_bulge=list(e.get_points('xyb'))[:400],closed=e.closed)
            elif k in {'TEXT','MTEXT','INSERT'}:
                a['xy']=list(e.dxf.insert)[:2];a['label']=e.dxf.name if k=='INSERT' else (e.plain_text() if k=='MTEXT' else e.dxf.text)
            elif k in {'ARC','CIRCLE'}:
                a['xy']=list(e.dxf.center)[:2];a['radius']=e.dxf.radius
                if k=='ARC':a['angles']=[e.dxf.start_angle,e.dxf.end_angle]
            out.append(a)
        return {"drawing_units":doc.units,"layer":layer,"total":len(ents),"start":start,"entities":out}
    raise ValueError('unknown source operation')

if __name__=='__main__':
    try:
        request=json.load(sys.stdin)
        root=Path.cwd().resolve()
        answer=snapshot(root) if request.get('mode')=='initial_snapshot' else dispatch(root,request,trusted_hashes=request.pop('_initial_hashes',None))
    except Exception as e:answer={"error":f"{type(e).__name__}: {str(e)[:180]}"}
    print(json.dumps(answer,default=str,ensure_ascii=True))
