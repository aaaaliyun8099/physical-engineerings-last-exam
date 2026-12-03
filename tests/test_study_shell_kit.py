import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import AsyncMock

import study_shell_kit


class ShellKitTests(unittest.IsolatedAsyncioTestCase):
    async def test_install_hash_and_short_write(self):
        root = Path(study_shell_kit.__file__).parent
        payload = study_shell_kit.archive(root)
        path = "/tmp/ple-study-X2BK4ilO"
        session = AsyncMock()
        session.exec.side_effect = [
            {"exit_code": 0, "output": path},
            {"exit_code": 0, "output": hashlib.sha256(payload).hexdigest() + "  toolbox.pyz"},
        ]
        session.write_file.return_value = len(payload)
        self.assertEqual(await study_shell_kit.install(session, root), path + "/toolbox.pyz")
        session.write_file.assert_awaited_once_with(path + "/toolbox.pyz", payload)
        session.exec.side_effect = [{"exit_code": 0, "output": path}]
        session.write_file.return_value = 0
        with self.assertRaisesRegex(ValueError, "incomplete"):
            await study_shell_kit.install(session, root)

    def test_shell_batch_and_python_imports_use_current_project_sources(self):
        original = b"Revision B lists 17 devices."
        hashes = {"device.txt":hashlib.sha256(original).hexdigest()}
        data = study_shell_kit.archive(Path(study_shell_kit.__file__).parent,hashes)
        expected = {name + ".py" for name in study_shell_kit.MODULES} | {"__main__.py","initial-sources.json"}
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertEqual(set(z.namelist()), expected)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            kit = folder / "toolbox.pyz"
            kit.write_bytes(data)
            (folder / "device.txt").write_bytes(original)
            lookup = {"mode": "search", "query": "devices", "limit": 2}
            work = [{"operation": "sources", "request": {"mode":"list"}},
                    {"operation": "sources", "request": lookup}]
            def call(*args, payload=None, env=None):
                return subprocess.check_output([sys.executable, *args], cwd=folder,
                    input=json.dumps(payload).encode() if payload is not None else None, env=env)
            saved = json.loads(call(str(kit), "batch", "--out", "results.json", payload=work))
            self.assertEqual(saved["saved"], "results.json")
            rows = json.loads((folder / "results.json").read_bytes())
            self.assertEqual([x["exit_code"] for x in rows], [0, 0])
            command = (
                "from pathlib import Path; import sys, json, study_sources; "
                "print(json.dumps(study_sources.dispatch(Path.cwd(),json.load(sys.stdin))))"
            )
            direct = json.loads(call("-c", command, payload=lookup, env={**os.environ,"PYTHONPATH":str(kit)}))
            self.assertTrue(direct["hits"])
            self.assertEqual(rows[1]["reply"]["hits"], direct["hits"])
            self.assertEqual({h["source"] for h in direct["hits"]},{"device.txt"})
            (folder / "device.txt").write_text("Self-authored revision with 50 devices.")
            listing=json.loads(call(str(kit),"sources",payload={"mode":"list"}))
            self.assertEqual(listing["files"],[])
