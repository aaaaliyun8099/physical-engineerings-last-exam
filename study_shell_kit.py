"""Package approved local study helpers for a task-side Python/Bash workflow."""
import hashlib
import io
import json
import re
from pathlib import Path
import shlex
import zipfile

# Only developer-authored runtime code is admitted to this bundle.
MODULES = (
    'study_sources', 'mv_study', 'cost_formulas',
    'electrical_sizing', 'corridor_cost', 'corridor_extract', 'drawing_route',
    'station_solver',
    'formula_caches',
)
CLI = r'''import argparse
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
COMMANDS={'sources':'study_sources','audit':'mv_study','size':'electrical_sizing','route':'corridor_cost','drawing-route':'drawing_route','stations':'station_solver'}
def main():
    p=argparse.ArgumentParser(description="Compute from your project data and write your own engineering package.")
    p.add_argument('operation',choices=[*COMMANDS,'batch'])
    p.add_argument('--input',type=Path,help='request JSON; stdin by default')
    p.add_argument('--out',type=Path,help='write complete results to this scratch file')
    a=p.parse_args()
    request = a.input.read_bytes() if a.input else sys.stdin.buffer.read()
    if len(request)>20*1024*1024:raise SystemExit("request too large")
    if a.operation=='batch':
        work=json.loads(request)
        if not isinstance(work,list) or not 1<=len(work)<=16:raise SystemExit("expected 1..16 steps")
        results=[]
        for step in work:
            op=step.get('operation')
            if op not in COMMANDS:raise SystemExit("invalid batch operation")
            proc=subprocess.run([sys.executable,sys.argv[0],op],
                input=json.dumps(step.get('request',{})).encode(),capture_output=True,timeout=160)
            try: reply=json.loads(proc.stdout)
            except (UnicodeError,ValueError):reply={'error':'helper returned no complete structured result'}
            results.append({'operation':op,'reply':reply,'exit_code':proc.returncode})
            if proc.returncode or isinstance(reply,dict) and reply.get('error'):break
        text=json.dumps(results,ensure_ascii=True)
    else:
        old_stdin,old_stdout,old_args=sys.stdin,sys.stdout,sys.argv[:]
        stream=io.TextIOWrapper(io.BytesIO(request),encoding='utf-8')
        buffer=io.StringIO()
        try:
            sys.stdin,sys.stdout,sys.argv=stream,buffer,[COMMANDS[a.operation]]
            runpy.run_module(COMMANDS[a.operation],run_name='__main__')
        except SystemExit as e:
            if e.code not in (None,0):raise
        finally:
            sys.stdin,sys.stdout,sys.argv=old_stdin,old_stdout,old_args
        text=buffer.getvalue()
    if a.out:
        a.out.write_text(text+'\n',encoding='utf-8')
        print(json.dumps({'saved':str(a.out),'characters':len(text)}))
    else:print(text)
if __name__=='__main__':main()
'''

def archive(source_dir, initial_hashes=None):
    stream=io.BytesIO()
    with zipfile.ZipFile(stream,'w',compression=zipfile.ZIP_DEFLATED) as bundle:
        files=[(n+'.py',(source_dir/(n+'.py')).read_bytes()) for n in MODULES]+[('__main__.py',CLI.encode())]
        if initial_hashes is not None:
            files.append(('initial-sources.json',json.dumps(initial_hashes,sort_keys=True).encode()))
        for name,content in files:
            member=zipfile.ZipInfo(name,date_time=(2000,1,1,0,0,0))
            member.compress_type=zipfile.ZIP_DEFLATED
            bundle.writestr(member,content)
    return stream.getvalue()

async def capture_sources(session,source_dir):
    script=(source_dir/'study_sources.py').read_text()
    command="cd "+shlex.quote(session.workdir)+" && printf '%s' "+shlex.quote('{"mode":"initial_snapshot"}')+" | python3 -I -c "+shlex.quote(script)
    res=await session.exec(command,90)
    if res.get('exit_code')!=0 or res.get('truncated') or res.get('timed_out'):
        raise ValueError('initial source inventory was incomplete')
    hashes=json.loads(res.get('output',''))
    if not isinstance(hashes,dict) or not hashes or any(
        not isinstance(path,str) or Path(path).is_absolute() or '..' in Path(path).parts
        or not isinstance(digest,str) or not re.fullmatch(r'[a-f0-9]{64}',digest)
        for path,digest in hashes.items()
    ):
        raise ValueError('invalid original document inventory')
    return hashes

async def install(session,source_dir,initial_hashes=None):
    data=archive(source_dir,initial_hashes)
    root=await session.exec("mktemp -d /tmp/ple-study-XXXXXXXX",10)
    path=root.get('output','').strip()
    if root.get('exit_code')!=0 or not re.fullmatch(r'/tmp/ple-study-[A-Za-z0-9]{8}',path):
        raise ValueError('could not allocate a private task scratch directory')
    target=path+'/toolbox.pyz'
    n=await session.write_file(target,data)
    if n!=len(data):raise ValueError('incomplete task tool bundle')
    checksum=hashlib.sha256(data).hexdigest()
    verify=await session.exec('sha256sum '+shlex.quote(target),10)
    if verify.get('exit_code')!=0 or verify.get('output','').split()[:1]!=[checksum]:
        raise ValueError('task tool bundle differed after transmission')
    return target
