"""Synthetic source/geometry checks. Generated input data stays in temporary directories."""
import copy
import hashlib
import io
import math
from pathlib import Path
import tempfile
import unittest
import zipfile
import ezdxf
from openpyxl import Workbook
from profile_review import audit_profile


def seed(root,axis):
    def xy(x,y):return (x,y) if axis==0 else (200-y,300+x)
    cad=ezdxf.new(units=2);cad.layers.add('SURFACE')
    cad.modelspace().add_lwpolyline([xy(12,-5),xy(32,-5),xy(32,5),xy(12,5)],close=True,dxfattribs={'layer':'SURFACE'})
    f=root/'survey.dxf';cad.saveas(f)
    f=root/'utilities.csv'
    f.write_text('id,idx,X,Y,de,di\n'+'\n'.join(f'N,{n},{p[0]},{p[1]},53,6' for n,p in enumerate([xy(22,-7),xy(22,7)])))
    quote='24 cover; 48 paved; 120 unpaved; 8 ft exception; 10 crossing; 3 spacing, jacket and bedding; 6 trench allowance and OD; 5 shield.'
    (root/'issued.txt').write_text(quote)
    def cite(name):return dict(path=name,sha256=hashlib.sha256((root/name).read_bytes()).hexdigest(),location='fixture')
    sources={'rules':{**cite('issued.txt'),'quote':quote},'survey':cite('utilities.csv'),'cad':cite('survey.dxf')}
    def rule(x):return {'source':'rules','value':x}
    limits=dict(crossing_clear_in=10,ordinary_cover_in=24,paved_bore_cover_in=48,unpaved_bore_cover_in=120,end_exception_ft=8,trench_side_clear_in=6,bedding_in=3,shield_depth_ft=5)
    wb=Workbook();tab=wb.active;tab.title='Segments'
    tab.append(['item_id','seg_no','method','route','cover_in','duct_rows','duct_cols','duct_size_in'])
    for i,(a,b,m,c) in enumerate([(0,6,'EB',26),(6,22,'HDD',72),(22,38,'HDD',72),(38,54,'EB',26)],1):
        points=[xy(a,0),xy(b,0)]
        if i==4:points.append(xy(54,16))
        tab.append(['X',i,m,';'.join(f'{x},{y}' for x,y in points),c,1,2,6])
    stream=io.BytesIO();wb.save(stream)
    with zipfile.ZipFile(root/'design.zip','w') as z:z.writestr('design.xlsx',stream.getvalue())
    method={'outside_diameter_in':{'6':rule(6)}}
    return {'sources':sources,'package':str(root/'design.zip'),'methods':{'EB':{**method,'kind':'encased','inside_spacing_in':rule(3),'outside_encasement_in':rule(3)},'HDD':{**method,'kind':'bore'}},'survey':{'source':'survey','columns':dict(id='id',point='idx',x='X',y='Y',top='de',od='di')},'pavement':{'source':'cad','layer':'SURFACE'},'limits':{k:rule(v) for k,v in limits.items()},'profiles':{'X':{'datum':'fixture grade','datum_source':'cad','knots_ft_center_in':[(0,32),(6,75),(38,75),(54,32),(70,32)],'turns':[{'station_ft':54,'radius_ft':4}]}}}


class TestProfile(unittest.TestCase):
    def test_both_axis_directions_and_spatial_quantity(self):
        for axis in [0,1]:
            with self.subTest(axis=axis),tempfile.TemporaryDirectory() as d:
                r=Path(d);s=seed(r,axis);out=audit_profile(s,r)
                self.assertEqual(out['status'],'passed',out)
                x=out['items'][0];self.assertAlmostEqual(x['crossings'][0]['clear_in'],13.)
                self.assertAlmostEqual(x['spatial_bends'][0]['plan_length_delta_ft'],2*math.pi-8.)
                self.assertLess(x['spatial_bends'][0]['excavation_delta_bcy'],0)
                self.assertGreater(x['takeoff_polyline']['shield_ft'],0)
    def test_tampering_missing_design_and_shallow_crossing(self):
        with tempfile.TemporaryDirectory() as d:
            r=Path(d);s=seed(r,0)
            x=copy.deepcopy(s);x['sources']['rules']['sha256']='0'*64
            self.assertEqual(audit_profile(x,r)['status'],'unverified')
            x=copy.deepcopy(s);del x['profiles']['X']
            self.assertEqual(audit_profile(x,r)['status'],'unverified')
            x=copy.deepcopy(s);x['profiles']['X']['knots_ft_center_in']=[(0,32),(6,65),(38,65),(70,32)]
            self.assertEqual(audit_profile(x,r)['status'],'failed')
            x=copy.deepcopy(s);x['limits']['end_exception_ft']['value']=3
            out=audit_profile(x,r);self.assertEqual(out['status'],'failed')
            self.assertTrue(any('unpaved bore' in k for k in out['items'][0]['failures']))

if __name__=='__main__':unittest.main()
