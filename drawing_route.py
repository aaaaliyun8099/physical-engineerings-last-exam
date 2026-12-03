"""Optimize documented DXF corridor alternatives and retain a reconstructible design."""
import json
import time
from pathlib import Path

def resolve(root, name):
    p=(root/name).resolve()
    if p.suffix.lower()!='.json' or not p.is_relative_to(root):raise ValueError('use a project JSON path')
    return p
def design(request,root):
    from corridor_extract import build_graphs
    from corridor_cost import optimize
    source=resolve(root,request['source_rules_path'])
    if source.stat().st_size>6*1024*1024:raise ValueError('graph specification too large')
    spec=json.loads(source.read_bytes());found=build_graphs(spec,root)
    deadline=time.monotonic()+min(115,max(4,int(request.get('seconds',90))))
    variants=found['variants']; best=None; summaries=[]; complete=True
    for i,v in enumerate(variants):
        left=deadline-time.monotonic()
        if left<2:complete=False;break
        if v.get('individually_unreachable'):
            summaries.append({'variant':i,'status':'unreachable','demands':v['individually_unreachable']});continue
        graph=v['graph']
        graph['seconds']=min(max(2,int(left/max(1,len(variants)-i))),max(2,int(left)))
        ans=optimize(graph)
        summaries.append({'variant':i,'status':ans['status'],'graph_cost':ans.get('total_cost'),'gap':ans.get('gap')})
        if ans['status']=='feasible_incumbent' or ans['status']=='no_incumbent':complete=False
        if 'paths' in ans and (best is None or ans['total_cost']<best['solution']['total_cost']):
            best={'variant':i,'endpoints':v.get('endpoint_choices'),'solution':ans}
    result={'best':best,'variants_examined':summaries,'all_examined_to_completion':complete and len(summaries)==len(variants),'candidate_variants':len(variants),
            'source_provenance':found['provenance'],'limitations':found.get('diagnostics',[])}
    out=resolve(root,request['result_path'])
    out.parent.mkdir(parents=True,exist_ok=True);out.write_text(json.dumps(result,default=str))
    return {'status':'no_verified_path' if best is None else 'feasible_on_supplied_corridors',
            'best_graph_cost':None if best is None else best['solution']['total_cost'],'saved_as':request['result_path'],
            'tried':len(summaries),'candidates':len(variants),'all_examined_to_completion':result['all_examined_to_completion'],
            'note':'Verify design clearances in 3D, equipment schedules and repriced construction quantities independently. This is a result on the supplied candidate geometry.'}
if __name__=='__main__':
    import sys
    try: v=design(json.load(sys.stdin),Path.cwd().resolve())
    except Exception as e:v={'status':'unverified','detail':f'{type(e).__name__}: {str(e)[:280]}'}
    print(json.dumps(v,default=str))
