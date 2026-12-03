"""Build an actual XLSX/report package atomically from a template and sourced records."""
import json
import os
from pathlib import Path,PurePosixPath
import tempfile
import zipfile

def local(root, text):
    path=(root/text).resolve()
    if not path.is_relative_to(root):raise ValueError('path outside project')
    return path

def member(name):
    p=PurePosixPath(name)
    if not name or p.is_absolute() or '..' in p.parts or '\\' in name:
        raise ValueError('invalid archive member')
    return name

def assemble(root, spec):
    import openpyxl
    root=Path(root).resolve();template=local(root,spec['template']);out=local(root,spec['output'])
    if out.suffix.lower()!='.zip' or template.suffix.lower()!='.xlsx':raise ValueError('expected a template XLSX and an output ZIP')
    book_name=member(spec['workbook_member']);report_name=member(spec['report_member'])
    if book_name==report_name or not book_name.lower().endswith('.xlsx'):raise ValueError('distinct workbook and report members required')
    report=None
    if 'report_text' in spec:
        if not report_name.lower().endswith(('.txt','.md')) or not isinstance(spec['report_text'],str) or not spec['report_text'].strip():
            raise ValueError('inline report requires actual text and a text or Markdown member')
    else:
        report=local(root,spec['report_path'])
        if not report.is_file() or not report.stat().st_size:raise ValueError('report is missing or empty')
    wb=openpyxl.load_workbook(template)
    requested=spec['sheets']
    if not isinstance(requested,dict) or not requested:raise ValueError('expected per-sheet records')
    if set(requested)-set(wb.sheetnames):raise ValueError('unexpected sheet names: '+str(sorted(set(requested)-set(wb.sheetnames))))
    headers=spec.get('header_rows',{})
    observed={}
    for name,records in requested.items():
        ws=wb[name];hr=int(headers.get(name,1))
        if hr<1 or hr>ws.max_row:raise ValueError('invalid header row')
        columns={str(c.value).strip():c.column for c in ws[hr] if c.value is not None and str(c.value).strip()}
        if not columns:raise ValueError(f'{name}: no headers')
        if not isinstance(records,list):raise ValueError(f'{name}: expected a list')
        if ws.max_row>hr:ws.delete_rows(hr+1,ws.max_row-hr)
        for nr,row in enumerate(records,hr+1):
            if not isinstance(row,dict) or set(row)-set(columns):raise ValueError(f'{name} row {nr}: unknown field')
            for field,value in row.items():
                if value is not None:ws.cell(nr,columns[field],value)
        observed[name]=len(records)
    out.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as td:
        book=Path(td)/'study.xlsx';wb.save(book);wb.close()
        zp=Path(td)/'submission.zip'
        with zipfile.ZipFile(zp,'w',compression=zipfile.ZIP_DEFLATED) as z:
            z.write(book,book_name)
            if report is None:z.writestr(report_name,spec['report_text'])
            else:z.write(report,report_name)
            occupied={book_name,report_name}
            for arc,src in spec.get('other_members',{}).items():
                arc=member(arc)
                if arc in occupied:raise ValueError('duplicate archive member')
                occupied.add(arc);z.write(local(root,src),arc)
        with zipfile.ZipFile(zp) as z:
            if z.testzip() is not None:raise ValueError('damaged ZIP')
        os.replace(zp,out)
    return {'path':str(out.relative_to(root)),'bytes':out.stat().st_size,'data_rows':observed,'template_sheets':list(wb.sheetnames)}

if __name__=='__main__':
    import sys
    try:
        req=json.load(sys.stdin);root=Path.cwd().resolve()
        if 'spec' in req:spec=req['spec']
        else:
            p=local(root,req['package_spec_path'])
            if p.suffix.lower()!='.json' or p.stat().st_size>20*1024*1024:raise ValueError('expected a project JSON specification within 20 MiB')
            spec=json.loads(p.read_bytes())
        result=assemble(root,spec)
    except Exception as e:result={'error':f'{type(e).__name__}: {str(e)[:250]}'}
    print(json.dumps(result,ensure_ascii=True))
