import json
from pathlib import Path
import tempfile
import unittest
import zipfile
from io import BytesIO

from corridor_cost import optimize
from study_sources import dispatch
from study_review import applies,audit_request
from study_package import assemble

class CostFlowTests(unittest.TestCase):
    def test_chooses_shared_installation_and_honors_separation(self):
        nodes={'s':[0,0],'t':[4,0],'y':[2,2]}
        edges=[{'id':'short','a':'s','b':'t','options':{'duct':{'per_unit':1,'open_cost':5}}},
               {'id':'a','a':'s','b':'y','options':{'duct':{'per_unit':3}}},
               {'id':'b','a':'y','b':'t','options':{'duct':{'per_unit':3}}}]
        ds=[{'id':i,'start':'s','end':'t','options':['duct']} for i in ('A','B')]
        spec={'nodes':nodes,'edges':edges,'demands':ds}
        result=optimize(spec)
        self.assertEqual(result['status'],'optimal_on_supplied_graph')
        self.assertAlmostEqual(result['total_cost'],13)
        separated=optimize({**spec,'separate':[['A','B']]})
        self.assertEqual(separated['status'],'optimal_on_supplied_graph')
        self.assertEqual(sorted(len(p) for p in separated['paths'].values()),[1,2])
        self.assertGreater(separated['total_cost'],13)
        self.assertEqual(optimize({**spec,'edges':edges[:1],'separate':[['A','B']]})['status'],'infeasible')

    def test_document_queries_preserve_source_and_exclude_output(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name)
            (root/'cost.txt').write_text('Line one\nCable installation uses billed equipment hours.')
            (root/'output').mkdir();(root/'output/other.txt').write_text('incorrect equipment document')
            out=dispatch(root,{'mode':'search','query':'equipment hours','limit':2})
            self.assertEqual(out['hits'][0]['source'],'cost.txt')
            self.assertEqual(out['hits'][0]['location'],'2')
    def test_atomic_writing_and_live_formula(self):
        import openpyxl
        with tempfile.TemporaryDirectory() as name:
            root=Path(name); wb=openpyxl.Workbook();ws=wb.active;ws.title='Estimate'
            ws.append(['qty','price','total']);wb.save(root/'template.xlsx');wb.close()
            (root/'memo.md').write_text('Preliminary cost study, rate traced to quotation.')
            spec={'template':'template.xlsx','output':'out/a.zip','workbook_member':'cost.xlsx','report_member':'memo.md','report_path':'memo.md','sheets':{'Estimate':[{'qty':2,'price':7,'total':'=A2*B2'}]}}
            result=assemble(root,spec);self.assertEqual(result['data_rows'],{'Estimate':1})
            with zipfile.ZipFile(root/'out/a.zip') as z:
                b=openpyxl.load_workbook(BytesIO(z.read('cost.xlsx')))
                self.assertEqual(b['Estimate']['C2'].value,'=A2*B2');b.close()
            original=(root/'out/a.zip').read_bytes()
            with self.assertRaises(ValueError):assemble(root,{**spec,'sheets':{'Estimate':[{'bad':3}]}})
            self.assertEqual((root/'out/a.zip').read_bytes(),original)

    def test_batch_returns_same_sources_without_repeating_full_answers(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'quoted.txt').write_text('material tariff\n'+'price paid for equipment '*85)
            (root/'design.txt').write_text('Lines on the layout refer to route station and nominal diameter.')
            q1={'mode':'search','query':'equipment','source':'quoted','limit':2}
            q2={'mode':'search','query':'station','source':'design','limit':1}
            batch=dispatch(root,{'mode':'batch','requests':[q1,q2,q1]})
            full=json.loads(Path(batch['complete_answers_path']).read_text())['results']
            self.assertEqual(full[0]['answer']['hits'],dispatch(root,q1)['hits'])
            self.assertEqual(full[1]['answer']['hits'],dispatch(root,q2)['hits'])
            self.assertEqual(full[0],full[2])
            self.assertEqual(len(batch['results']),3)
            self.assertRaises(ValueError,dispatch,root,{'mode':'batch','requests':[{'mode':'batch'}]})
    def test_paths_follow_the_brief(self):
        self.assertTrue(applies('Complete the takeoff workbook and estimate roll-up.'))
        self.assertFalse(applies('Produce an IFC model.'))
        with tempfile.TemporaryDirectory() as name:
            root=Path(name)
            self.assertEqual(audit_request(root/'a',root/'b',[{'path':'issued/study.zip'}],'/project'),{'path':'issued/study.zip'})
