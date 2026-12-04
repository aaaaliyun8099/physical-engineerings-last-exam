"""Cache hash-verified original PNG drawings in the current serve-side agent session."""
import asyncio
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import struct
import zlib


MAX_FILES = 16
MAX_FILE = 8 << 20  # Lower than the task bridge's single-file read limit.
MAX_TOTAL = 32 << 20
MAX_PIXELS = 24_000_000
SOURCE_DIRS = {"input", "inputs", "drawings"}
EXCLUDED = {"answer", "answers", "solution", "solutions", "archive", "artifacts", "history",
            "previous", "prior", "output", "outputs", "grader", "grading", "evaluator", "tests",
            "reference_solution", "reference_solutions", "results", "trajectories", "verifier"}


def input_png(name):
    if not isinstance(name, str) or len(name) > 512 or "\\" in name or any(ord(c) < 32 for c in name):
        return False
    parts = name.split("/")
    return (len(parts) >= 2 and parts[0].casefold() in SOURCE_DIRS
            and all(p and not p.startswith(".") and p.casefold() not in EXCLUDED for p in parts)
            and PurePosixPath(name).suffix.casefold() == ".png")


def png_size(data):
    if (len(data) < 33 or data[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            or zlib.crc32(data[12:29]) != int.from_bytes(data[29:33], "big")):
        return None
    w, h = struct.unpack(">II", data[16:24])
    if min(w, h) < 1 or max(w, h) > 16384 or w*h > MAX_PIXELS:
        return None
    return w, h


def private_write(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600), "wb") as stream:
        stream.write(data)


async def prepare(session, folder: Path, manifest: dict, env: dict) -> None:
    """Run before the first model turn. Skip unavailable or changed sources."""
    from taskbridge import TaskError
    if manifest.get("version") != 1 or not isinstance(manifest.get("files"), dict):
        return
    cache = folder / "original-drawing-pixels"
    records = {}
    reserved = 0
    deadline = asyncio.get_running_loop().time() + 18
    try:
        for name, record in sorted(manifest["files"].items()):
            if len(records) >= MAX_FILES or asyncio.get_running_loop().time() >= deadline:
                break
            if not input_png(name) or not isinstance(record, dict):
                continue
            size, digest = record.get("size"), record.get("sha256")
            if (type(size) is not int or not 33 <= size <= MAX_FILE or reserved+size > MAX_TOTAL
                    or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                continue
            try:
                # Original manifests exclude links; no model has received access at this point.
                source = str(PurePosixPath(session.workdir) / name)
                data = await asyncio.wait_for(session.read_file(source), min(5, deadline-asyncio.get_running_loop().time()))
            except (OSError, TimeoutError, ValueError, TaskError):
                continue
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                continue
            dimensions = png_size(data)
            if not dimensions:
                continue
            cache.mkdir(mode=0o700, exist_ok=True)
            item = cache / (digest + ".png")
            if not item.exists():
                private_write(item, data)
            records[name] = {"sha256": digest, "size": size, "width": dimensions[0], "height": dimensions[1]}
            reserved += size
        if records:
            index = cache / "index.json"
            private_write(index, json.dumps(records, ensure_ascii=False).encode())
            env["PLE_DRAWING_REGIONS_INDEX"] = str(index)
    except OSError:
        # The native task read tool remains usable if the temporary cache is unavailable.
        return
