import json
import tempfile
from pathlib import Path
import unittest

try:
    import ifcopenshell
except ImportError:
    ifcopenshell=None

from row_occupancy import row_deficits, shortest_extension_for_row, occupied_needed_end
from generate_from_scenes import generate_from_scenes, library_source


class FootprintTests(unittest.TestCase):
    def test_measured_minimal_header_extension(self):
        rows=[("r",0.,100.,2.)]; straight=[((0.,2.,0.),(80.,2.,0.))]
        footprints={"r":[(0.,2.),(90.,100.)]}
        self.assertAlmostEqual(occupied_needed_end(footprints["r"],0.,.8),97.6)
        deficit=row_deficits(rows,straight,10.,footprints,.8)["r"]
        self.assertAlmostEqual(shortest_extension_for_row(deficit,80.,1),17.6)
        self.assertIsNone(shortest_extension_for_row(deficit,0.,-1))


@unittest.skipUnless(ifcopenshell,"IFC task dependencies required")
class CompositeNetworks(unittest.TestCase):
    def test_four_distinct_systems_current_scenes_and_true_three_port_branch(self):
        from test_generate_from_scenes import schedules
        from ifcopenshell.util.system import get_ports,get_connected_port
        import copy,subprocess,sys
        bg,scene=schedules()
        bg["catalog"]["asset"]={"ifc_class":"IfcFurniture","shape":"box","size":[180,140,340],"evidence":"s"}
        for i,row in enumerate(scene["rows"]):
            for j,x in enumerate((2000,2600,4300,5200,5500)):
                bg["items"].append({"type":"asset","tag":f"R{i}-U{j}","at":[x,row["cross"],0],"evidence":"s"})
        template=scene["services"][0];scene["services"]=[]
        for i,(name,cls,profile) in enumerate((("signal","IfcCableCarrierSegment","rectangle"),
            ("power","IfcCableSegment","rectangle"),("fluid-out","IfcPipeSegment","round"),("fluid-in","IfcPipeSegment","round"))):
            s={**copy.deepcopy(template),"name":name,"ifc_class":cls,"profile":profile,
               "entry":[0,2250],"levels":[800+i*280],"width":85,"height":75 if profile=="rectangle" else 85}
            s.pop("terminals",None)
            if profile=="round":s["branch"]={"run_takeoff":140,"branch_takeoff":120,"min_straight":25,
                                           "source":"synthetic shop design with finite weld allowances"}
            scene["services"].append(s)
        scene["equipment_coverage"]={"ifc_classes":["IfcFurniture"],"max_row_offset":.1,"source":"fixture rack schedule"}
        scene["paired_corridors"]=[{"services":["fluid-out","fluid-in"],"layout":"vertical","source":"fixture plant criteria",
                                   "minimum_outer_gap":100,"minimum_shared_fraction":.4}]
        lib=library_source(Path(__file__).resolve().parents[1])
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);r=generate_from_scenes({"background":bg,"routing":scene,"generator":"solution.py"},lib,root,140)
            self.assertEqual(r["status"],"installed",r)
            branch=next(s for s in r["candidates"] if "branch" in s["name"])
            self.assertEqual(branch["status"],"passed",branch)
            self.assertGreaterEqual(branch["paired_corridors"][0]["shared_fraction"],.4)
            self.assertEqual(len(branch["occupied_coverage"]),4)
            f=root/"demo.ifc";subprocess.run([sys.executable,"-I",str(root/"solution.py"),str(f)],timeout=70,check=True,capture_output=True)
            m=ifcopenshell.open(str(f));self.assertEqual(len(m.by_type("IfcDistributionSystem")),4)
            if r["candidate"].endswith("branch"):
                self.assertGreaterEqual(sum(len(get_ports(o))==3 and all(get_connected_port(p) for p in get_ports(o))
                                            for o in m.by_type("IfcPipeFitting")),2)

