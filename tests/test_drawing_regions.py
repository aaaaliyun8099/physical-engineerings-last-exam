"""Tests for pre-Pi staging of original PNGs. The optional Docker test uses synthetic inputs."""
import asyncio
import binascii
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock
import uuid
import zlib

import drawing_regions as regions
from inlet_anchors import snapshot_drawn_inputs


def grid(w, h, offset=0):
    def chunk(kind, body):
        return struct.pack(">I", len(body))+kind+body+struct.pack(">I", binascii.crc32(kind+body))
    scan = b"".join(b"\0"+b"".join(bytes(((x+offset)%256, y%256, (x+y)%256)) for x in range(w)) for y in range(h))
    return (b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",w,h,8,2,0,0,0))+
            chunk(b"IDAT",zlib.compress(scan))+chunk(b"IEND",b""))


class DrawingSourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_frozen_pixels_and_allowlisted_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); source = root/"task"; cache = root/"agent";cache.mkdir()
            for dirname in ("input","output","input/history","input/answers"):
                (source/dirname).mkdir(parents=True, exist_ok=True)
            raw = grid(16,12)
            for name in ("input/A.png","input/changed.png","output/old.png","input/history/Z.png","input/answers/Z.png"):
                (source/name).write_bytes(raw)
            manifest = snapshot_drawn_inputs(source)
            manifest["files"]["input/large.png"] = {"size":regions.MAX_FILE+1,"sha256":"a"*64}
            (source/"input/changed.png").write_bytes(grid(16,12,1))
            session=AsyncMock()
            session.workdir=str(source)
            session.read_file.side_effect=lambda p: Path(p).read_bytes()
            env={}
            await regions.prepare(session,cache,manifest,env)
            index=Path(env["PLE_DRAWING_REGIONS_INDEX"])
            catalog=json.loads(index.read_text())
            self.assertEqual(list(catalog),["input/A.png"])
            self.assertEqual([Path(c.args[0]).name for c in session.read_file.await_args_list],["A.png","changed.png"])
            entry=catalog["input/A.png"]
            self.assertEqual((entry["width"],entry["height"]),(16,12))
            cached=index.parent/(entry["sha256"]+".png")
            (source/"input/A.png").unlink()
            self.assertEqual(cached.read_bytes(),raw)
            if os.name!="nt":
                self.assertEqual(stat.S_IMODE(cached.stat().st_mode),0o600)

    async def test_invalid_paths_header_and_unavailable_cache_leave_tool_optional(self):
        for name in ("/input/foo.png","input/../answer.png","output/winner.png","input/grader/a.png",
                     "input/.hidden.png","input/x\\y.png","input/a.jpg"):
            self.assertFalse(regions.input_png(name),name)
        raw=bytearray(grid(16,12));raw[17]^=1
        self.assertIsNone(regions.png_size(raw))
        with tempfile.TemporaryDirectory() as tmp:
            s=AsyncMock();s.workdir="/task";s.read_file.side_effect=OSError("read unavailable")
            env={}
            await regions.prepare(s,Path(tmp),{"version":1,"files":{"input/x.png":{"size":100,"sha256":"f"*64}}},env)
            self.assertNotIn("PLE_DRAWING_REGIONS_INDEX",env)

    @unittest.skipUnless(os.environ.get("PLE_DRAWING_TEST_IMAGES"),"set PLE_DRAWING_TEST_IMAGES=1 for local pinned Docker images")
    async def test_task_image_to_pinned_pi(self):
        task="plebench-task-data-hall-mep-routing:c80baa65a00c2877afdc"
        serve="plebench-serve:c09322e568bf2988"
        src=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);issued=root/"input";issued.mkdir(); agent=root/"agent";agent.mkdir()
            (issued/"A.png").write_bytes(grid(32,24))
            (issued/"B.png").write_bytes(grid(180,100,50))
            name="ple-drawing-fixture-"+uuid.uuid4().hex[:12]
            container=subprocess.check_output(["docker","run","--rm","--pull=never","--network","none","-d",
                "--name",name,"--mount",f"type=bind,source={issued},target=/synthetic/input,readonly",
                "--entrypoint","sleep",task,"95"],text=True).strip()
            try:
                # Hash, import and read the two test drawings inside the actual Hall image.
                with (src/"inlet_anchors.py").open("rb") as code:
                    command="import pathlib,sys,json;ns={'__name__':'fixture'};exec(sys.stdin.read(),ns);print(json.dumps(ns['snapshot_drawn_inputs'](pathlib.Path('/synthetic'))))"
                    output=subprocess.check_output(["docker","exec","-i",container,"python3","-I","-c",command],stdin=code)
                manifest=json.loads(output)
                session=AsyncMock();session.workdir="/synthetic"
                session.read_file.side_effect=lambda file:subprocess.check_output(["docker","exec",container,"cat",file])
                env={}
                await regions.prepare(session,agent,manifest,env)
                self.assertEqual(session.read_file.await_count,2)
            finally:
                subprocess.run(["docker","rm","-f",container],check=True,stdout=subprocess.DEVNULL)
            index=Path(env["PLE_DRAWING_REGIONS_INDEX"])
            # Remove the task before tool invocation. Only the two verified original drawings are available.
            command=["docker","run","--rm","--pull=never","--network","none","--workdir","/opt/harness/src",
                "-e","PLE_DRAWING_REGIONS_INDEX=/fixture/index.json","-e","PLE_TEST_PINNED_PI=1",
                "--mount",f"type=bind,source={index.parent},target=/fixture,readonly"]
            for file in ("ifc-route-tools.ts","drawing-regions.ts","tests/drawing-regions.test.mjs"):
                command+=["--mount",f"type=bind,source={src/file},target=/opt/harness/src/{file},readonly"]
            command+=["--entrypoint","node",serve,"--experimental-strip-types","--test","tests/drawing-regions.test.mjs"]
            result=subprocess.run(command,capture_output=True,text=True,timeout=60)
            self.assertEqual(result.returncode,0,result.stdout[-3500:]+result.stderr[-1000:])
            self.assertIn("# pass 2",result.stdout)


if __name__=="__main__":
    unittest.main()
