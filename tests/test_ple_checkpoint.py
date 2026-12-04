"""Synthetic host-side checkpoint acceptance. Never contact a live trial or provider."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import ple_checkpoint as cp


HALL = "data-hall-mep-routing"
STUDY = "mv-conveyance-study"
STARTER = b"import sys\nif len(sys.argv) < 1: pass\nraise SystemExit('starter')\n"
SCRIPT = b"import ifcopenshell\nmodel = ifcopenshell.file(schema='IFC4')\nmodel.write('example.ifc')\n"
CONTAINER = "a" * 64


def archive():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as z:
        z.writestr("study.md", "Measured estimate")
    return stream.getvalue()


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.run = self.root / "isolated-run"
        self.backup = self.root / "external-backup"

    def prepare(self, task=HALL):
        self.task = task
        self.trial = task + "__aBc123"
        self.env = self.run / "tasks" / task / "environment"
        self.proj = self.env / "filesystem" / "synthetic_project"
        (self.proj / "output").mkdir(parents=True)
        if task == HALL:
            (self.proj / "output" / "solution.py").write_bytes(STARTER)
        jobs = self.run / "attempt1" / "jobs" / "dev"
        self.config = jobs / self.trial / "config.json"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(json.dumps({"task": {"path": str(self.env.parent)},
                                          "trial_name": self.trial, "trials_dir": str(jobs)}))
        self.project = self.trial.lower() + "__env"
        self.name = self.project + "-main-1"
        self.info = [CONTAINER, "/" + self.name, "true", self.project, "main", str(self.env)]
        self.requests = []

    def take(self, payload):
        def docker(args, size):
            self.requests.append(args)
            if args[0] == "inspect":
                self.assertEqual(args[-1], self.name)
                return ("\n".join(self.info) + "\n").encode()
            self.assertEqual(args[:3], ["exec", CONTAINER, "python3"])
            self.assertEqual(args[-1], str(size))
            base, file, _ = cp.TASK_OUTPUTS[self.task]
            self.assertEqual(args[-2], f"{base}/synthetic_project/output/{file}")
            return payload
        with patch.object(cp, "_docker", side_effect=docker):
            return cp.capture(self.run, self.task, self.backup)

    def test_checked_python_writes_one_pair_and_repeated_hash_is_unchanged(self):
        self.prepare()
        for candidate in (STARTER, STARTER+b"# comment\n", STARTER.replace(b"starter", b"new stub"),
                          b"pass", b"def unfinished(\n"):
            self.assertEqual(self.take(candidate)["status"], "invalid")
        self.assertFalse(self.backup.exists())
        result = self.take(SCRIPT)
        self.assertEqual(result["status"], "saved")
        self.assertEqual(Path(result["path"]).read_bytes(), SCRIPT)
        current = self.backup / "checkpoint.json"
        meta = json.loads(current.read_text())
        self.assertEqual(meta, json.loads((Path(result["path"]).parent/"provenance.json").read_text()))
        self.assertEqual(meta["sha256"], hashlib.sha256(SCRIPT).hexdigest())
        self.assertEqual(meta["kind"], "unscored-live-checkpoint")
        saved_stat = current.stat().st_mtime_ns
        self.assertEqual(self.take(SCRIPT)["status"], "unchanged")
        self.assertEqual(current.stat().st_mtime_ns, saved_stat)

    def test_corrupt_zip_and_failed_publish_cannot_remove_previous_pair(self):
        self.prepare(STUDY)
        data = archive()
        saved = self.take(data)
        self.assertEqual(saved["status"], "saved")
        current = self.backup / "checkpoint.json"
        old = current.read_bytes()
        for bad in (b"invalid", data[:16], data.replace(b"Measured estimate", b"Altered! estimate")):
            self.assertEqual(self.take(bad)["status"], "invalid")
        self.assertEqual(current.read_bytes(), old)
        replacement = io.BytesIO()
        with zipfile.ZipFile(replacement, "w") as z:
            z.writestr("study.md", "Verified revision")
        with patch.object(cp.os, "replace", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.take(replacement.getvalue())
        self.assertEqual(current.read_bytes(),old)
        self.assertEqual(Path(saved["path"]).read_bytes(),data)
        self.assertEqual(self.take(replacement.getvalue())["status"],"saved")

    def test_ambiguous_wrong_or_inactive_containers_are_never_read(self):
        self.prepare()
        for index,value in [(0,"not-id"),(1,"/other"),(2,"false"),(3,"other"),(4,"verifier"),(5,"/some/other/official/environment")]:
            with self.subTest(field=index):
                old=self.info[index]; self.info[index]=value; self.requests.clear()
                self.assertEqual(self.take(SCRIPT)["status"],"unavailable")
                self.assertEqual([r[0] for r in self.requests],["inspect"])
                self.info[index]=old
        doc=json.loads(self.config.read_text()); doc["task"]["path"]=str(self.root/"stale"/self.task)
        self.config.write_text(json.dumps(doc)); self.requests.clear()
        self.assertEqual(self.take(SCRIPT)["status"],"unavailable"); self.assertEqual(self.requests,[])
        doc["task"]["path"]=str(self.env.parent);doc["trial_name"]="another"
        self.config.write_text(json.dumps(doc))
        self.assertEqual(self.take(SCRIPT)["status"],"unavailable"); self.assertEqual(self.requests,[])
        doc["trial_name"]=self.trial;self.config.write_text(json.dumps(doc))
        other=self.config.parent.parent/(self.task+"__Other")/"config.json";other.parent.mkdir()
        doc["trial_name"]=other.parent.name;other.write_text(json.dumps(doc))
        self.assertEqual(self.take(SCRIPT)["status"],"unavailable");self.assertEqual(self.requests,[])
        self.assertFalse(self.backup.exists())

    @unittest.skipIf(os.name == "nt", "Uses the container's Linux openat/O_NOFOLLOW semantics")
    def test_linux_reader_rejects_links_fifos_and_oversized_files(self):
        p=self.root/"output";p.mkdir(); item=p/"file"; item.write_bytes(b"12345")
        def read(path, limit=32):
            return subprocess.run([sys.executable,"-I","-S","-B","-c",cp.READ_FILE,str(path),str(limit)],
                                  capture_output=True, timeout=4)
        self.assertEqual(read(item).stdout,b"12345")
        self.assertNotEqual(read(item,4).returncode,0)
        (p/"redirect").symlink_to(item); (self.root/"alias").symlink_to(p,target_is_directory=True)
        self.assertNotEqual(read(p/"redirect").returncode,0)
        self.assertNotEqual(read(self.root/"alias"/"file").returncode,0)
        os.mkfifo(p/"pipe")
        self.assertNotEqual(read(p/"pipe").returncode,0)
        os.link(item,p/"hard")
        self.assertNotEqual(read(item).returncode,0)


if __name__ == "__main__":
    unittest.main()
