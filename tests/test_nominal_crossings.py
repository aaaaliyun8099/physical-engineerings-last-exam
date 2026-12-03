import hashlib
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

import pymupdf
from openpyxl import Workbook
from nominal_crossings import screen_nominal


def pdf(path,text):
    with pymupdf.open() as doc:
        doc.new_page().insert_text((15,20),text,fontsize=8)
        doc.save(path)


def example(root):
    root=Path(root)
    (root/'survey.csv').write_text('utility_id,point_no,x_ft,y_ft,top_of_pipe_depth_in,outside_diameter_in\nU,A,20,0,44,8\nU,B,20,50,44,8\n')
    pdf(root/'Transmittal.pdf','Example Design Standard\nRevision 7, May\nCurrent')
    pdf(root/'Example_Design_Standard_Rev7.pdf',
        'Vertical separation 11 inches at crossings.\nDuctbanks: Type EB-40 PVC in concrete encasement, 2 in spacing and 2 in cover.')
    pdf(root/'Supplier_Quote.pdf','Trade size (in)\nAverage OD (in)\nAverage ID (in)\nPVC Type EB-40\n4\n4.5\n4.0')
    wb=Workbook();sheet=wb.active;sheet.title='Segments'
    sheet.append(['item_id','seg_no','method','route','cover_in','duct_rows','duct_cols','duct_size_in'])
    sheet.append(['Alpha',1,'CE','0,10;30,10',33,1,2,4])
    sheet.append(['Beta',1,'JB','0,20;30,20',33,1,2,4])
    sheet.append(['Gamma',1,'CE','0,30;30,30',None,1,2,4])
    sheet.append(['Delta',1,'CE','0,40;30,40',62,1,2,4])
    stream=io.BytesIO();wb.save(stream)
    with zipfile.ZipFile(root/'current.zip','w') as z:z.writestr('current.xlsx',stream.getvalue())
    return {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.glob('*') if p.suffix!='.zip'}


class TestNominal(unittest.TestCase):
    def test_fields_and_scope(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);m=example(root);a=screen_nominal(root/'current.zip',root,m)
            self.assertEqual(a['status'],'unverified');self.assertEqual(a['criterion']['required_in'],11)
            self.assertEqual(a['count'],4);self.assertEqual(a['priority_count'],2)
            gap={x['item']:x['nominal_clear_in'] for x in a['rows']}
            self.assertEqual(gap,{'Alpha':2.5,'Beta':None,'Gamma':None,'Delta':10.})
            self.assertEqual(screen_nominal(root/'current.zip',root,m,max_rows=1)['omitted'],3)
    def test_stale_and_unknown_survey(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);m=example(root)
            m.pop('Transmittal.pdf')
            result=screen_nominal(root/'current.zip',root,m)
            self.assertIsNone(result['criterion']['required_in'])
            self.assertTrue(all(x['nominal_clear_in'] is None for x in result['rows']))
            (root/'old.csv').write_bytes((root/'survey.csv').read_bytes());m['old.csv']=m['survey.csv']
            self.assertIn('unambiguous',screen_nominal(root/'current.zip',root,m)['source_issue'])
            (root/'survey.csv').write_text('changed')
            self.assertIn('source changed',screen_nominal(root/'current.zip',root,m)['source_issue'])

if __name__=='__main__':unittest.main()
