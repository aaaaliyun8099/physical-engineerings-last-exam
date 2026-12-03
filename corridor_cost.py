"""Least-cost routing over the project-derived, feasible corridor graph.

Use user-supplied engineering rates and admissibility decisions. A mathematical
optimum is specific to this candidate graph, not a certification of the site.
"""
import json
import math
import sys
from pathlib import Path

def nonnegative(value):
    v=float(value)
    if not math.isfinite(v) or v<0:raise ValueError('expected a finite nonnegative cost')
    return v

def optimize(spec):
    import numpy as np
    from scipy.optimize import milp, Bounds, LinearConstraint
    from scipy.sparse import coo_matrix
    nodes={k:tuple(float(x) for x in xy) for k,xy in spec['nodes'].items()}
    ds=spec['demands']; edges=spec['edges']
    if not nodes or not ds or not edges or len(nodes)>3000 or len(ds)>75 or len(edges)>6000: raise ValueError('unsupported graph size')
    if any(len(pt)!=2 or not all(math.isfinite(x) for x in pt) for pt in nodes.values()):raise ValueError('expected finite planar coordinates')
    ids=[d['id'] for d in ds]; edge_ids=[e['id'] for e in edges]
    if len(set(ids))!=len(ids) or len(set(edge_ids))!=len(edge_ids):raise ValueError('duplicate demand or corridor ID')
    for d in ds:
        if d['start'] not in nodes or d['end'] not in nodes or d['start']==d['end']:raise ValueError('invalid demand endpoints')
    costs=[];meta={};opened={}; flow={};by_edge={}; by_option={};pairs=spec.get('separate',[])
    space_use={}; edge_shapes={}
    def variable(cost):
        idx=len(costs);costs.append(cost);return idx
    for e in edges:
        a,b=e['a'],e['b']; via=[nodes[a],*[tuple(float(x) for x in p) for p in e.get('via',[])],nodes[b]]
        length=sum(math.dist(p,q) for p,q in zip(via,via[1:]))
        edge_shapes[e['id']]=via
        if not math.isfinite(length) or length<=0:raise ValueError('invalid corridor length')
        for opt,rates in e['options'].items():
            key=(e['id'],opt)
            opened[key]=variable(nonnegative(rates.get('open_cost',0)))
            for d in ds:
                di=d['id']
                if 'allow' in rates and di not in rates['allow']:continue
                if 'options' in d and opt not in d['options']:continue
                v=rates.get('by_demand',{}).get(di,{})
                cost=length*nonnegative(v.get('per_unit',rates.get('per_unit',0)))+nonnegative(v.get('fixed',rates.get('fixed',0)))
                for first,last,pts in [(a,b,via)]+([] if e.get('one_way') else [(b,a,via[::-1])]):
                    ix=variable(cost)
                    space_use[ix]=nonnegative(v.get('capacity_units',d.get('capacity_units',1)))
                    meta[ix]=(di,e['id'],opt,first,last,length,pts)
                    flow.setdefault((di,first),{})[ix]=1
                    flow.setdefault((di,last),{})[ix]=-1
                    by_edge.setdefault((di,e['id']),[]).append(ix)
                    by_option.setdefault(key,[]).append(ix)
    if len(costs)>150000:raise ValueError('graph too large; restrict to candidate corridors')
    ri=[];ci=[];data=[];lb=[];ub=[]
    def constraint(terms,low,high):
        row=len(lb);lb.append(low);ub.append(high)
        for k,v in terms.items():ri.append(row);ci.append(k);data.append(v)
    for d in ds:
        for n in nodes:
            balance=int(n==d['start'])-int(n==d['end'])
            terms=flow.get((d['id'],n),{})
            if terms or balance:constraint(terms,balance,balance)
            if terms:
                constraint({i:1 for i,sign in terms.items() if sign==1},0,1)
    for key,indices in by_edge.items():constraint(dict.fromkeys(indices,1),0,1)
    for e in edges:
        for opt,rates in e['options'].items():
            key=e['id'],opt
            xs=by_option.get(key,[])
            capacity=int(rates.get('capacity',len(ds)))
            if capacity<=0:raise ValueError('option capacity must be positive')
            constraint({**{i:space_use[i] for i in xs},opened[key]:-capacity},-np.inf,0)
            constraint({opened[key]:1,**dict.fromkeys(xs,-1)},-np.inf,0)
        if 'capacity' in e:
            constraint({i:space_use[i] for d in ds for i in by_edge.get((d['id'],e['id']),[])},0,int(e['capacity']))
        for pair in pairs:
            if len(pair)!=2 or set(pair)-set(ids):raise ValueError('unknown separation group')
            constraint({i:1 for d in pair for i in by_edge.get((d,e['id']),[])},0,1)
    for rule in spec.get('minimum_separation',[]):
        from shapely.geometry import LineString
        from shapely.strtree import STRtree
        first,second=rule['demands']; distance=nonnegative(rule['distance'])
        if first==second or first not in ids or second not in ids:raise ValueError('invalid separation demand pair')
        shapes=[LineString(edge_shapes[key]) for key in edge_ids]; spatial=STRtree(shapes)
        exempt={tuple(x) for x in rule.get('exempt_edge_pairs',[])}
        for i,edge in enumerate(edge_ids):
            lhs=by_edge.get((first,edge),[])
            if not lhs:continue
            for j in spatial.query(shapes[i].buffer(distance)):
                other=edge_ids[j];rhs=by_edge.get((second,other),[])
                if rhs and (edge,other) not in exempt and shapes[i].distance(shapes[j])+1e-9<distance:
                    constraint(dict.fromkeys(lhs+rhs,1),0,1)
    a=coo_matrix((data,(ri,ci)),shape=(len(lb),len(costs))).tocsc()
    res=milp(np.array(costs),integrality=np.ones(len(costs)),bounds=Bounds(0,1),
             constraints=LinearConstraint(a,np.array(lb),np.array(ub)),options={'time_limit':min(120,max(1,float(spec.get('seconds',30)))),'mip_rel_gap':0.0})
    if res.x is None:return {'status':'infeasible' if res.status==2 else 'no_incumbent','solver_status':res.message}
    paths={}
    for d in ds:
        chosen={v[3]:(i,v) for i,v in meta.items() if v[0]==d['id'] and res.x[i]>.5}
        n=d['start'];visited=set();route=[]
        while n!=d['end']:
            if n in visited or n not in chosen:raise ValueError('solver did not return a valid connected path')
            visited.add(n);i,v=chosen[n]
            route.append({'corridor':v[1],'method':v[2],'from':v[3],'to':v[4],'length':v[5],'polyline':v[6],'marginal_cost':costs[i]});n=v[4]
        paths[d['id']]=route
    return {'status':'optimal_on_supplied_graph' if res.success else 'feasible_incumbent',
            'total_cost':float(res.fun),'graph_lower_bound':getattr(res,'mip_dual_bound',None),
            'gap':getattr(res,'mip_gap',None),'paths':paths,
            'opened':[{'corridor':a,'method':b,'open_cost':costs[i]} for (a,b),i in opened.items() if res.x[i]>.5]}
if __name__=='__main__':
    try:
        q=json.load(sys.stdin);p=(Path.cwd()/q['graph_path']).resolve()
        if not p.is_relative_to(Path.cwd().resolve()) or not p.is_file() or p.suffix.lower()!='.json' or p.stat().st_size>5*1024*1024:raise ValueError('expected a project graph JSON inside the workspace')
        answer=optimize(json.loads(p.read_bytes()))
        if q.get('output_path'):
            out=(Path.cwd()/q['output_path']).resolve()
            if not out.is_relative_to(Path.cwd().resolve()) or out.suffix.lower()!='.json':raise ValueError('output must be a local JSON path')
            out.parent.mkdir(exist_ok=True,parents=True);out.write_text(json.dumps(answer,default=float))
            if 'paths' in answer:answer={k:v for k,v in answer.items() if k not in ('paths','opened')}|{'saved_as':q['output_path']}
    except Exception as e:answer={'status':'unverified','reason':f'{type(e).__name__}: {str(e)[:220]}'}
    print(json.dumps(answer,default=float,ensure_ascii=True))
