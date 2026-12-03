import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock
import scene_recovery


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_recover_only_an_unambiguous_failed_ifc_generator(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d)
            (folder/scene_recovery.DRIVER_NAME).write_text("pass")
            (folder/scene_recovery.PAIR_NAME).write_text(json.dumps({"background":"a.json","routing":"b.json"}))
            class S:
                workdir="/workspace"
                def time_left(self):return 1000
                exec=AsyncMock(return_value={"exit_code":0,"output":'{"status":"no_pair"}'})
            s=S()
            files=[{"path":"output/solution.py","generates":{"name":"model.ifc"}}]
            for r in [{"status":"passed","checks":[]},{"status":"unverified","checks":[]},
                      {"status":"failed","checks":[{"path":"somewhere.txt","status":"failed"}]}]:
                self.assertIsNone(await scene_recovery.recover(s,folder,files,r))
            s.exec.assert_not_awaited()
            r={"status":"failed","checks":[{"path":files[0]["path"],"status":"failed"}]}
            self.assertIsNone(await scene_recovery.recover(s,folder,files*2,r))
            self.assertEqual((await scene_recovery.recover(s,folder,files,r))["status"],"no_pair")
            self.assertIn("a.json",s.exec.await_args.args[0])


class TransactionTests(unittest.TestCase):
    def test_real_scoped_recovery_and_declared_counts(self):
        from test_generate_from_scenes import schedules, ifcopenshell
        if ifcopenshell is None:self.skipTest("requires the IFC task environment")
        driver=scene_recovery.make_driver(Path(__file__).resolve().parents[1])
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/"decl").mkdir();(root/"output").mkdir()
            dest=root/"output/solution.py";dest.write_text("raise ValueError('unfinished')")
            original=dest.read_bytes()
            pair={"background":"decl/background.json","routing":"decl/routing.json"}
            bg,rt=schedules()
            rules={"path":"output/solution.py","generates":{"name":"model.ifc","routing":{"overlap_tolerance_mm":1}}}
            request={"pair":pair,"generation":{**pair,"generator":rules["path"]},"spec":rules,"seconds":90}
            def call():
                run=subprocess.run([sys.executable,"-I","-B","-c",driver],input=json.dumps(request),text=True,
                                   cwd=root,capture_output=True,check=True,timeout=100)
                return json.loads(run.stdout)
            self.assertEqual(call()["status"],"no_pair");self.assertEqual(dest.read_bytes(),original)
            (root/pair["background"]).write_text(json.dumps(bg));(root/pair["routing"]).write_text(json.dumps(rt))
            rules["generates"]["ifc_counts"]={"IfcColumn":20}
            failed=call()
            self.assertEqual(failed["status"],"unverified",failed);self.assertEqual(dest.read_bytes(),original)
            del rules["generates"]["ifc_counts"]
            success=call();self.assertEqual(success["status"],"installed",success)
            digest=hashlib.sha256(dest.read_bytes()).hexdigest()
            self.assertEqual(call()["status"],"preserved")
            self.assertEqual(hashlib.sha256(dest.read_bytes()).hexdigest(),digest)
            self.assertEqual(list((root/"output").iterdir()),[dest])


if __name__=="__main__":unittest.main()

