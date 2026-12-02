"""Offline regression for a starter file surviving a truncated, tool-less finish."""
import asyncio
import hashlib
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock

import harness
from delivery_contract import from_brief, merge_files


class CheckpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_persisted_starter_repair_reopens_real_generated_artifact(self):
        brief = (
            "## Expected output\nOne self-contained script at \x60deliverables/make.py\x60 "
            "that writes one IFC4 file to \x60sys.argv[1]\x60 (default \x60deliverables/rebuilt.ifc\x60). "
            "An optional log may be written to \x60deliverables/extra.json\x60."
        )
        files = from_brief(brief)
        self.assertEqual(files, [{"path": "deliverables/make.py",
                          "generates": {"name": "rebuilt.ifc", "ifc_schema": "IFC4"}}])
        # Explicit generator obligations survive a partial model declaration.
        self.assertEqual(merge_files(files, [{"path": "/demo/deliverables/make.py"}], "/demo")[0]["generates"],
                         files[0]["generates"])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "deliverables"
            out.mkdir()
            script = out / "make.py"
            script.write_text("# starter\npass\n")
            session = harness.taskbridge.Session(None, {"instruction": brief, "workdir": td})
            session.log = AsyncMock()
            async def execute(cmd, timeout):
                if sys.platform == "win32":
                    # Reproduce the task shell's printf-to-Python pipe using the
                    # native interpreter and Windows paths in this local test.
                    args = shlex.split(cmd)
                    payload = args[args.index("printf") + 2].encode()
                    program = args[args.index("-c") + 1]
                    proc = await asyncio.create_subprocess_exec(
                        sys.executable, "-I", "-c", program, cwd=root,
                        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
                else:
                    payload = None
                    env = os.environ.copy()
                    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
                    proc = await asyncio.create_subprocess_exec(
                        "bash", "-c", cmd, env=env, stdout=asyncio.subprocess.PIPE)
                stdout, _ = await asyncio.wait_for(proc.communicate(payload), timeout)
                return {"exit_code": proc.returncode, "output": stdout.decode()}
            session.exec = execute
            snapshot = await harness.check_files(session, {"operation": "snapshot", "files": files})
            self.assertEqual(snapshot["hashes"]["deliverables/make.py"], hashlib.sha256(script.read_bytes()).hexdigest())
            no_declaration = root / "no-contract"
            attempts = []
            async def repair(prompt):
                attempts.append(prompt)
                self.assertIn("unchanged", prompt)
                script.write_text(
                    "import sys, ifcopenshell\n"
                    "f = ifcopenshell.file(schema='IFC4')\n"
                    "f.create_entity('IfcCartesianPoint', Coordinates=(0., 0., 0.))\n"
                    "f.write(sys.argv[1])\n"
                )
                return "stop"
            await harness.review_outputs(session, no_declaration, files, snapshot["hashes"], "length", repair)
            self.assertEqual(len(attempts), 1)
            self.assertIn("Reopened", session.final_message)
            results = await harness.check_files(session, {"files": files, "initial": snapshot["hashes"]})
            self.assertEqual(results["status"], "passed")
            self.assertIn("regenerated 'rebuilt.ifc': opened IFC4", results["checks"][0]["detail"])
            self.assertEqual([p.name for p in out.iterdir()], ["make.py"])

    def test_optional_inputs_and_wrong_schema(self):
        self.assertEqual(from_brief("Read \x60inputs/spec.csv\x60. You may optionally save output/debug.json."), [])
        schemas = from_brief("Write \x60outputs/product.ifc\x60 as IFC4, based on \x60input/spec.json\x60.")
        self.assertEqual(schemas, [{"path": "outputs/product.ifc", "ifc_schema": "IFC4"}])
        import ifcopenshell
        from check_deliverables import check_contract
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "outputs/product.ifc"
            path.parent.mkdir()
            model = ifcopenshell.file(schema="IFC2X3")
            model.create_entity("IfcCartesianPoint", Coordinates=(0., 0., 0.))
            model.write(str(path))
            result = check_contract({"files": schemas}, td)
            self.assertEqual(result["status"], "failed")
            self.assertIn("expected IFC4, reopened IFC2X3", result["checks"][0]["detail"])
