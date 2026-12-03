import hashlib
from pathlib import Path
import tempfile
import unittest

try:
    import ifcopenshell
except ImportError:
    ifcopenshell=None

from ifc_id_stability import stabilize
from ifc_schema_validation import validate_ifc_schema
from stable_ifc_ids import wrap


SOURCE="""import ifcopenshell
from ifcopenshell import guid
from pathlib import Path
import sys
m=ifcopenshell.file(schema='IFC4')
m.header.file_name.time_stamp='2000-01-01T00:00:00'
m.header.file_name.name='undirected.ifc'
m.create_entity('IfcWall',GlobalId='0000000000000000000001',Name='stable allocation')
m.create_entity('IfcWall',GlobalId=guid.new(),Name='new allocation')
m.write(sys.argv[1])
"""


@unittest.skipUnless(ifcopenshell,"requires native task-side IFC support")
class IdentityTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name);self.file=self.root/"generate.py";self.file.write_text(SOURCE)
        self.req={"initial":{"verified":True,"paths":["generate.py"],"hashes":{}},
                  "generator":"generate.py","seconds":50}

    def test_only_genuinely_new_ids_change_and_wrapper_is_idempotent(self):
        r=stabilize(self.req,self.root,wrap,validate_ifc_schema)
        self.assertEqual(r["status"],"stabilized",r)
        self.assertEqual(r["newly_varying_ids"],1);self.assertEqual(r["stable_ids_preserved"],1)
        self.assertTrue(r["other_step_bytes_equal"]);self.assertEqual(r["schema_validation"]["status"],"passed")
        now=self.file.read_bytes()
        self.assertEqual(stabilize(self.req,self.root,wrap,validate_ifc_schema)["status"],"preserved")
        self.assertEqual(self.file.read_bytes(),now)

    def test_other_random_bytes_and_initial_file_are_protected(self):
        self.file.write_text(SOURCE.replace("Name='new allocation'","Name=guid.new()"))
        before=self.file.read_bytes()
        r=stabilize(self.req,self.root,wrap,validate_ifc_schema)
        self.assertEqual(r["status"],"preserved",r)
        self.assertIn("outside",r["detail"]);self.assertEqual(self.file.read_bytes(),before)
        self.req["initial"]["hashes"]["generate.py"]=hashlib.sha256(before).hexdigest()
        self.assertIn("unchanged",stabilize(self.req,self.root,wrap,validate_ifc_schema)["detail"])
        self.req["initial"]["verified"]=False
        self.assertEqual(stabilize(self.req,self.root,wrap,validate_ifc_schema)["status"],"unverified")

    def test_unavailable_validator_does_not_replace_script(self):
        unchanged=self.file.read_bytes()
        r=stabilize(self.req,self.root,wrap,lambda _p:{"status":"unverified"})
        self.assertEqual(r["status"],"preserved",r);self.assertEqual(self.file.read_bytes(),unchanged)


if __name__=="__main__":unittest.main()

