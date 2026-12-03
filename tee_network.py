"""Split and classify an explicit orthogonal service graph using world coordinates in mm."""
import math


def split_orthogonal_network(segments, junctions_mm=(), tolerance_mm=1e-4):
    import numpy as np
    if not isinstance(segments,(tuple,list)) or not 1<=len(segments)<=400:raise ValueError("provide 1?400 bounded straight segments")
    eps=float(tolerance_mm)
    if not math.isfinite(eps) or eps<=0:raise ValueError("invalid numeric coincidence tolerance")
    def xyz(v):
        r=np.asarray(v,dtype=float)
        if r.shape!=(3,) or not np.isfinite(r).all():raise ValueError("expected a finite world XYZ in mm")
        return r
    known=[xyz(p) for p in junctions_mm];lines=[]
    for i,s in enumerate(segments):
        a,b=(xyz(s[k]) for k in ("start_mm","end_mm"));vec=b-a;dl=np.linalg.norm(vec)
        if dl<=eps:raise ValueError("zero length segment")
        lines.append((a,b,vec/dl,dl,str(s["section_key"]),i))
    breaks=[[0.,x[3]] for x in lines]
    for i,(a,b,u,len_a,_,_) in enumerate(lines):
        for j in range(i+1,len(lines)):
            c,d,v,len_b,_,_=lines[j];dot=float(np.dot(u,v))
            if abs(dot)>1-1e-8:
                if np.linalg.norm(c-a-np.dot(c-a,u)*u)>eps:continue
                for val in (np.dot(c-a,u),np.dot(d-a,u)):
                    if eps<val<len_a-eps:breaks[i].append(float(val))
                for val in (np.dot(a-c,v),np.dot(b-c,v)):
                    if eps<val<len_b-eps:breaks[j].append(float(val))
                continue
            coef=np.linalg.lstsq(np.column_stack((u,-v)),c-a,rcond=None)[0];sa,sb=map(float,coef)
            if sa< -eps or sa>len_a+eps or sb< -eps or sb>len_b+eps:continue
            p=a+u*sa;q=c+v*sb
            if np.linalg.norm(p-q)>eps:continue
            if abs(dot)>1e-7:raise ValueError("non-orthogonal contact needs a separately designed fitting")
            if eps<sa<len_a-eps and eps<sb<len_b-eps and not any(np.linalg.norm(p-k)<=eps for k in known):
                raise ValueError("interior crossing lacks an explicit junction; separate elevations or declare the intended fitting")
            if eps<sa<len_a-eps:breaks[i].append(sa)
            if eps<sb<len_b-eps:breaks[j].append(sb)
    pts=[];graph={}
    def key(p):
        for ni,prev in enumerate(pts):
            if np.linalg.norm(p-prev)<=eps:return ni
        pts.append(p);return len(pts)-1
    for ix,(a,b,u,length,section,source) in enumerate(lines):
        kk=[key(a+float(v)*u) for v in sorted(breaks[ix])]
        for n,m in zip(kk,kk[1:]):
            if n==m:continue
            pair=tuple(sorted((n,m)))
            if pair in graph and graph[pair]["section_key"]!=section:
                raise ValueError("overlapping collinear runs have incompatible sections")
            graph.setdefault(pair,{"section_key":section,"sources":set()})["sources"].add(source)
    def neighbours():
        adj={}
        for i,j in graph:
            adj.setdefault(i,set()).add(j);adj.setdefault(j,set()).add(i)
        return adj
    # Merge redundant collinear subdivisions of the same specified section.
    while True:
        adj=neighbours();merged=False
        for i,ns in adj.items():
            if len(ns)!=2:continue
            j,k=ns;one,two=tuple(sorted((i,j))),tuple(sorted((i,k)))
            u,v=pts[j]-pts[i],pts[k]-pts[i]
            if np.dot(u,v)/(np.linalg.norm(u)*np.linalg.norm(v))>-1+1e-8:continue
            if graph[one]["section_key"]!=graph[two]["section_key"]:raise ValueError("an inline size transition needs its own reducer")
            x=graph.pop(one);y=graph.pop(two)
            graph[tuple(sorted((j,k)))]={"section_key":x["section_key"],"sources":x["sources"]|y["sources"]}
            merged=True;break
        if not merged:break
    adj=neighbours();pairs=sorted(graph);edge_id={p:i for i,p in enumerate(pairs)}
    if not adj:raise ValueError("empty graph after splitting")
    seen={next(iter(adj))};pending=list(seen)
    while pending:
        for j in adj[pending.pop()]-seen:seen.add(j);pending.append(j)
    if len(seen)!=len(adj):raise ValueError("disconnected service graph")
    result={"straight":[],"tees":[],"elbows":[],"ends":[]}
    for i,p in enumerate(pairs):
        a,b=p;part=graph[p]
        result["straight"].append({"index":i,"start_mm":pts[a].tolist(),"end_mm":pts[b].tolist(),
            "length_mm":float(np.linalg.norm(pts[a]-pts[b])),"section_key":part["section_key"],"source_indices":sorted(part["sources"])})
    for i,others in sorted(adj.items()):
        neigh=sorted(others);ids=[edge_id[tuple(sorted((i,j)))] for j in neigh];p=pts[i]
        dirs=[(pts[j]-p)/np.linalg.norm(pts[j]-p) for j in neigh]
        if len(others)==1:result["ends"].append({"point_mm":p.tolist(),"leg":ids[0]});continue
        if len(others)==2 and abs(np.dot(*dirs))<1e-7:
            result["elbows"].append({"point_mm":p.tolist(),"legs":ids});continue
        if len(others)==3:
            matched=False
            for a,b,c in ((0,1,2),(0,2,1),(1,2,0)):
                if np.dot(dirs[a],dirs[b])<-1+1e-7 and abs(np.dot(dirs[a],dirs[c]))<1e-7:
                    result["tees"].append({"point_mm":p.tolist(),"run_a":ids[a],"run_b":ids[b],"branch":ids[c]});matched=True;break
            if matched:continue
        raise ValueError("node needs a junction other than an orthogonal elbow or three-way tee")
    result["centreline_mm"]=sum(e["length_mm"] for e in result["straight"])
    return result
