"""Host-only recovery of a live pilot deliverable. A checkpoint has no official score."""
import ast
from datetime import datetime, timezone
import errno
import hashlib
import io
import json
import lzma
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile
import zlib


# The Hall image copies the project to /app/files. The study image uses /filesystem.
TASK_OUTPUTS = {
    "data-hall-mep-routing": ("/app/files", "solution.py", 4 << 20),
    "mv-conveyance-study": ("/filesystem", "submission.zip", 64 << 20),
}

# Resolve every component below the image's physical root through no-follow file
# descriptors. Never follow a solver-created link or read a live partial rewrite.
READ_FILE = """
import os, stat, sys
parts = sys.argv[1].strip('/').split('/')
limit = int(sys.argv[2])
base = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
for part in parts[:-1]:
    new = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=base)
    os.close(base)
    base = new
flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
fd = os.open(parts[-1], flags, dir_fd=base)
with os.fdopen(fd, 'rb') as src:
    before = os.fstat(src.fileno())
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= limit:
        sys.exit(2)
    data = src.read(limit + 1)
    after = os.stat(parts[-1], dir_fd=base, follow_symlinks=False)
    signature = lambda st: (st.st_dev, st.st_ino, st.st_mode, st.st_nlink, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    if signature(before) != signature(after) or len(data) != before.st_size:
        sys.exit(2)
os.close(base)
sys.stdout.buffer.write(data)
"""

INSPECT = '\n'.join([
    '{{.Id}}', '{{.Name}}', '{{.State.Running}}',
    '{{index .Config.Labels "com.docker.compose.project"}}',
    '{{index .Config.Labels "com.docker.compose.service"}}',
    '{{index .Config.Labels "com.docker.compose.project.working_dir"}}',
])


def _docker(args, maximum):
    """Bound elapsed time and bytes independently, including Docker diagnostics."""
    with subprocess.Popen(["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL) as process:
        timer = threading.Timer(15, process.kill)
        timer.start()
        try:
            data = process.stdout.read(maximum + 1)
            if len(data) > maximum:
                process.kill()
                return None
            return data if process.wait() == 0 else None
        finally:
            timer.cancel()


def _assignment(official, task):
    env = official / "tasks" / task / "environment"
    jobs = official / "attempt1" / "jobs" / "dev"
    if jobs.resolve() != jobs or env.resolve() != env:
        return None
    trials = []
    for config in jobs.glob("*/config.json"):
        trial = config.parent.name
        if not re.fullmatch(re.escape(task) + r"__[A-Za-z0-9][A-Za-z0-9_-]{0,63}", trial):
            continue
        if config.resolve() != config or not config.is_file() or config.stat().st_size > 128 << 10:
            continue
        try:
            doc = json.loads(config.read_bytes())
        except (ValueError, UnicodeError):
            continue
        if (isinstance(doc, dict) and doc.get("trial_name") == trial
                and isinstance(doc.get("task"), dict) and doc["task"].get("path") == str(env.parent)
                and doc.get("trials_dir", str(jobs)) == str(jobs)):
            trials.append(trial)
    if len(trials) != 1:
        return None
    projects = [p for p in (env / "filesystem").glob("*") if p.is_dir() and not p.is_symlink()
                and (p / "output").is_dir() and not (p / "output").is_symlink()]
    if len(projects) != 1 or projects[0].resolve() != projects[0]:
        return None
    return trials[0], projects[0], env


def _container(trial, env):
    project = trial.lower() + "__env"
    name = project + "-main-1"
    data = _docker(["inspect", "--type", "container", "--format", INSPECT, name], 4096)
    if not data:
        return None
    fields = data.decode().splitlines()
    if (len(fields) != 6 or not re.fullmatch("[0-9a-f]{64}", fields[0])
            or fields[1:] != ["/" + name, "true", project, "main", str(env)]):
        return None
    return fields[0]


def _valid(data, filename, starter):
    if not data:
        return False
    if filename.endswith(".py"):
        if not starter.is_file() or starter.is_symlink() or starter.stat().st_size > 4 << 20:
            return False
        try:
            tree = ast.parse(data)
            compile(tree, filename, "exec")
            original = ast.parse(starter.read_bytes())
            if ast.dump(tree) == ast.dump(original):
                return False
            # A changed stub containing only pass, print or an exit has no generator.
            for index, node in enumerate(tree.body):
                if (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)
                        and isinstance(node.exc.func, ast.Name) and node.exc.func.id == "SystemExit"
                        and not any(isinstance(arg, ast.Call) for arg in node.exc.args)):
                    tree.body = tree.body[:index]
                    break
            return any(isinstance(n, ast.Call) and not (
                isinstance(n.func, ast.Name) and n.func.id in {"print", "len", "exit", "quit", "SystemExit"}
            ) for n in ast.walk(tree))
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            entries = package.infolist()
            if not 0 < len(entries) <= 2048 or not any(not e.is_dir() and e.file_size for e in entries):
                return False
            if sum(e.file_size for e in entries) > 160 << 20 or any(e.flag_bits & 1 for e in entries):
                return False
            return package.testzip() is None
    except (OSError, EOFError, RuntimeError, ValueError, zipfile.BadZipFile, lzma.LZMAError, zlib.error):
        return False


def _flush_dir(path):
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                raise
    finally:
        os.close(fd)


def _write(path, data):
    with path.open("xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _json(value):
    return (json.dumps(value, ensure_ascii=True, indent=2) + "\n").encode()


def capture(official_dir: Path, task_id: str, backup_dir: Path) -> dict:
    """Snapshot one authorized output; checkpoint.json atomically names a complete version."""
    official = Path(official_dir).resolve()
    backup = Path(backup_dir).resolve()
    if task_id not in TASK_OUTPUTS or backup.is_relative_to(official):
        raise ValueError("Unsupported task or backup location within the official run")
    assignment = _assignment(official, task_id)
    if not assignment:
        return {"status": "unavailable", "reason": "no unique matching trial and project"}
    trial, project, env = assignment
    container = _container(trial, env)
    if not container:
        return {"status": "unavailable", "reason": "no matching live task container"}
    base, filename, limit = TASK_OUTPUTS[task_id]
    source = str(PurePosixPath(base, project.name, "output", filename))
    data = _docker(["exec", container, "python3", "-I", "-S", "-B", "-c", READ_FILE, source, str(limit)], limit)
    if data is None:
        return {"status": "unavailable", "reason": "output unavailable or changed during read"}
    digest = hashlib.sha256(data).hexdigest()
    identity = {"official_dir": str(official), "trial_name": trial, "task_id": task_id}
    current = backup / "checkpoint.json"
    if current.is_file():
        previous = json.loads(current.read_bytes())
        if any(previous.get(key) != value for key, value in identity.items()):
            raise ValueError("The backup directory belongs to another trial")
        if previous.get("sha256") == digest:
            return {"status": "unchanged", "sha256": digest}
    if not _valid(data, filename, project / "output" / filename):
        return {"status": "invalid", "reason": "output failed static or archive validation"}

    versions = backup / "versions"
    versions.mkdir(mode=0o700, parents=True, exist_ok=True)
    final = versions / digest
    artifact_rel = (Path("versions") / digest / filename).as_posix()
    info = {**identity, "kind": "unscored-live-checkpoint", "captured_utc": datetime.now(timezone.utc).isoformat(),
            "container_id": container, "source_path": source, "artifact": artifact_rel,
            "sha256": digest, "bytes": len(data)}
    # Publish the pair first. A crash before the pointer swap leaves the old pair readable.
    if not final.exists():
        staging = Path(tempfile.mkdtemp(prefix=".incomplete-", dir=versions))
        try:
            _write(staging / filename, data)
            _write(staging / "provenance.json", _json(info))
            _flush_dir(staging)
            os.rename(staging, final)
            _flush_dir(versions)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
    else:
        existing = json.loads((final / "provenance.json").read_bytes())
        if (any(existing.get(k) != v for k, v in identity.items())
                or existing.get("sha256") != digest or (final / filename).stat().st_size != len(data)):
            raise ValueError("Existing version identity or size does not match")
        info = existing
    with tempfile.NamedTemporaryFile(dir=backup, prefix=".checkpoint-", delete=False) as handle:
        pointer = Path(handle.name)
        try:
            handle.write(_json(info))
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            pointer.unlink(missing_ok=True)
            raise
    try:
        os.replace(pointer, current)
        _flush_dir(backup)
    finally:
        pointer.unlink(missing_ok=True)
    return {"status": "saved", "sha256": digest, "bytes": len(data), "path": str(final / filename)}
