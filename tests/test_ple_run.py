import contextlib
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader("ple_run_tested", str(ROOT / "ple-run"))
spec = importlib.util.spec_from_loader(loader.name, loader)
app = importlib.util.module_from_spec(spec)
loader.exec_module(app)

IMAGE = {
    "image": "plebench-serve:fixture",
    "image_id": "sha256:fixture",
    "commit": "commit",
    "tree": "tree",
    "model_api": app.ZHIPU.declaration,
    "dirty": False,
}


def json_file(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj))


def fixture(
    official,
    mode,
    score,
    files,
    *,
    measured=True,
    model_api=app.ZHIPU.declaration,
    commit="commit",
):
    """Minimal exact subset of the frozen official kit's wire formats."""
    task = app.TASKS[mode]
    trial = f"attempt1/jobs/dev/{task}__test"
    job = official / "attempt1/job.yaml"
    job.parent.mkdir(parents=True, exist_ok=True)
    job.write_text("agents:\n  - name: serve\n    image: plebench-serve:fixture\n")
    verifier = official / trial / "verifier"
    json_file(
        verifier / ("reward.json" if mode == "hall" else "paper_score.json"),
        {"reward": score},
    )
    json_file(verifier / "metrics.json", {"exec_status": "ok"})
    val = round(score, 6)
    json_file(
        official / "results.json",
        {
            "complete": measured,
            "model": model_api,
            "tasks": [
                {
                    "id": task,
                    "trial": trial,
                    "score": val,
                    "reward": val,
                    "kind": "ok" if measured else "no trial",
                    "measured": measured,
                }
            ],
        },
    )
    digest = {}
    for name, data in files.items():
        path = official / "artifacts" / task / "files" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        digest[name] = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
    json_file(
        official / "artifacts/manifest.json",
        {
            "harness": {
                "commit": commit,
                "tree": "tree",
                "model_api": model_api,
                "dirty": model_api == app.DEEPSEEK.declaration,
            },
            "tasks": {
                task: {
                    "tree": "tree",
                    "trial": task + "__test",
                    "reward": val,
                    "files": digest,
                    "skipped": [],
                }
            },
        },
    )


class ResultTests(unittest.TestCase):
    def test_measured_zero_with_empty_manifest_is_a_result(self):
        with tempfile.TemporaryDirectory() as d:
            phase = Path(d)
            official = phase / "official"
            fixture(official, "hall", 0, {})
            result = app.verify_result(official, phase, "hall", IMAGE)
            self.assertEqual(
                (result["status"], result["score"], result["primary_delivery"]),
                ("measured", 0, None),
            )

    def test_full_precision_score_and_git_blob_checked_before_export(self):
        with tempfile.TemporaryDirectory() as d:
            phase = Path(d)
            official = phase / "official"
            filename = "filesystem/project/output/submission.zip"
            data = b"arbitrary fixture file"
            fixture(official, "electrical", 0.19120121258052294, {filename: data})
            result = app.verify_result(official, phase, "electrical", IMAGE)
            self.assertEqual(result["score"], 0.19120121258052294)
            self.assertEqual(
                result["manifest_files"][filename]["sha256"],
                hashlib.sha256(data).hexdigest(),
            )
            self.assertEqual((phase / "delivery/submission.zip").read_bytes(), data)

    def test_bad_manifest_or_unmeasured_stage_cannot_report_zero(self):
        for state in (
            "unmeasured",
            "bad_blob",
            "foreign_trial",
            "foreign_image",
            "unsafe_path",
        ):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as d:
                phase = Path(d)
                official = phase / "official"
                name = "app/files/example/output/solution.py"
                fixture(
                    official, "hall", 0, {name: b"test"}, measured=state != "unmeasured"
                )
                if state == "bad_blob":
                    (
                        official / "artifacts" / app.TASKS["hall"] / "files" / name
                    ).write_bytes(b"different")
                if state == "foreign_image":
                    (official / "attempt1/job.yaml").write_text(
                        "image: plebench-serve:other\n"
                    )
                if state in ("foreign_trial", "unsafe_path"):
                    f = official / "artifacts/manifest.json"
                    m = app.read_json(f)
                    task = m["tasks"][app.TASKS["hall"]]
                    if state == "foreign_trial":
                        task["trial"] = "elsewhere"
                    else:
                        task["files"] = {"../outside": "invalid"}
                    json_file(f, m)
                with self.assertRaises(app.RunError):
                    app.verify_result(official, phase, "hall", IMAGE)

    def test_unsettled_attempt_and_uncertain_tariff_kept(self):
        def receipt(label, start, settled):
            return dict(
                label=label,
                started_ns=start,
                settled_ns=settled,
                prompt_tokens=10,
                completion_tokens=3,
                cached_tokens=7,
                settled_low_nanoyuan=100,
                settled_peak_nanoyuan=200,
                reserved_nanoyuan=1000,
            )

        history = [
            receipt("mine", 1, 2),
            receipt("another", 3, 4),
            receipt("mine", 5, None),
        ]
        bill = app.accounting(
            {"attempt_history": history},
            "mine",
            lambda row: 200 if row["settled_ns"] else None,
        )
        self.assertEqual(
            (bill["requests"], bill["unsettled"], bill["prompt_tokens"]), (2, 1, 10)
        )
        self.assertIsNone(bill["time_band_estimate_cny"])
        self.assertEqual(bill["time_band_range_cny"], [200 / 1e9, 1200 / 1e9])


class LifecycleTests(unittest.TestCase):
    def test_five_minute_progress_keeps_one_minute_checkpoint_polling(self):
        proc = mock.Mock()
        proc.wait.side_effect = [subprocess.TimeoutExpired("fixture", 60)] * 10 + [0]
        progress, capture = mock.Mock(), mock.Mock()
        with mock.patch.object(app.time, "monotonic", side_effect=range(0, 601, 60)):
            self.assertEqual(app.wait_for_stage(proc, capture, progress), 0)
        self.assertEqual(capture.call_count, 10)
        self.assertEqual(progress.call_args_list, [mock.call(300), mock.call(600)])

    def test_progress_reads_only_local_phase_receipts_and_survives_unavailable_sources(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            official = root / "official"
            backup = root / "backup"
            task = app.TASKS["hall"]
            json_file(
                backup / "checkpoint.json",
                {
                    "sha256": "a" * 64,
                    "task_id": task,
                    "bytes": 93,
                    "official_dir": str(official.resolve()),
                },
            )
            with mock.patch("builtins.print") as printer:
                for accepted in (
                    {"confirmed": 2, "unconfirmed": 1},
                    {"settled": 2, "unsettled": 1},
                ):
                    usage = mock.Mock(
                        return_value={
                            **accepted,
                            "prompt_tokens": 100,
                            "completion_tokens": 40,
                        }
                    )
                    app.print_stage_progress(
                        task, 300, "fixture", usage, official, backup
                    )
                    usage.assert_called_once_with("fixture")
                    text = printer.call_args.args[0]
                    for expected in (
                        task,
                        "5 min",
                        "2 confirmed / 1 unconfirmed",
                        "140 confirmed tokens",
                        "saved (93 bytes",
                    ):
                        self.assertIn(expected, text)
                (backup / "checkpoint.json").write_text("partial")
                app.print_stage_progress(
                    task,
                    600,
                    "fixture",
                    mock.Mock(side_effect=OSError),
                    official,
                    backup,
                )
                self.assertIn("usage unavailable", printer.call_args.args[0])
                self.assertIn("checkpoint: unavailable", printer.call_args.args[0])

    def test_existing_compatible_relay_is_never_started_or_stopped(self):
        with (
            mock.patch.object(app, "output", return_value="172.17.0.1"),
            mock.patch.object(app, "relay_matches", return_value=True),
            mock.patch.object(app, "models_ready", return_value=True),
            mock.patch.object(app.subprocess, "Popen") as popen,
            mock.patch.object(app, "stop_process") as stop,
        ):
            with app.relay(
                app.DEEPSEEK,
                Path("/main"),
                Path("/state"),
                Path("/session"),
                "test-token",
            ) as conn:
                self.assertFalse(conn["owned"])
            popen.assert_not_called()
            stop.assert_not_called()

    def test_owned_relay_is_stopped_on_stage_error(self):
        with tempfile.TemporaryDirectory() as d:
            session = Path(d)
            proc = mock.Mock(pid=4321)
            proc.poll.return_value = None

            def spawn(*args, **kwargs):
                kwargs["stdout"].write(b"budget relay listening\n")
                kwargs["stdout"].flush()
                return proc

            with (
                mock.patch.object(app, "output", return_value="172.17.0.1"),
                mock.patch.object(app, "relay_matches", side_effect=[False, proc.pid]),
                mock.patch.object(app, "models_ready", return_value=True),
                mock.patch.object(app.subprocess, "Popen", side_effect=spawn),
                mock.patch.object(app, "stop_process") as stop,
            ):
                with self.assertRaisesRegex(ValueError, "stage"):
                    with app.relay(
                        app.ZHIPU, session, session, session, "test-token"
                    ) as conn:
                        self.assertTrue(conn["owned"])
                        raise ValueError("stage")
                stop.assert_called_once_with(proc)

    @unittest.skipUnless(sys.platform.startswith("linux"), "WSL/Linux coordinator")
    def test_both_zero_then_paid_free_simulated_electrical_and_lock_cleanup(self):
        self.exercise_sequence("complete", ["hall", "electrical"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "WSL/Linux coordinator")
    def test_infrastructure_failure_stops_second_stage_and_restores_label(self):
        self.exercise_sequence("infrastructure_error", ["hall"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "WSL/Linux coordinator")
    def test_explicit_deepseek_both_uses_single_checked_projection_then_restores(self):
        self.exercise_sequence("complete", ["hall", "electrical"], app.DEEPSEEK)

    def test_wrong_model_in_official_output_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            phase = Path(tmp)
            official = phase / "official"
            fixture(official, "hall", 0, {})
            path = official / "results.json"
            doc = app.read_json(path)
            doc["model"] = app.DEEPSEEK.declaration
            json_file(path, doc)
            with self.assertRaises(app.RunError):
                app.verify_result(official, phase, "hall", IMAGE)

    def test_subscription_never_reads_deepseek_tariff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(
                app,
                "output",
                return_value='{"provider":"zhipu","model":"glm-5.4","label":"unit-01","requests":2,"confirmed":1,"unconfirmed":1,"errors":1,"total_tokens":12,"amount_cny":null}',
            ) as summary:
                state, usage = app.provider_state(root, root, app.ZHIPU)
                self.assertEqual(state, root / "ple-runs/zhipu/private")
                bill = usage("unit-01")
                self.assertIsNone(bill["amount_cny"])
                self.assertEqual(summary.call_args.args[0][-2:], ["--label", "unit-01"])
                self.assertNotIn("time_band_range_cny", bill)

    @unittest.skipUnless(sys.platform.startswith("linux"), "WSL/Linux coordinator")
    def test_one_success_then_terminal_quota_or_permission_preserves_score_and_stops(
        self,
    ):
        for reason, http_status, code in (
            ("quota_exhausted", 429, "1113"),
            ("permission", 403, "1220"),
        ):
            with self.subTest(reason=reason):
                receipt = {
                    "requests": 2,
                    "confirmed": 1,
                    "unconfirmed": 1,
                    "errors": 1,
                    "total_tokens": 12,
                    "terminal_reason": reason,
                    "last_finished": {
                        "id": 2,
                        "status": "http_error",
                        "http_status": http_status,
                        "provider_code": code,
                        "ended_utc": "2026-12-03T12:00:00Z",
                    },
                }
                self.exercise_sequence("provider_stopped", ["hall"], meter=receipt)

    @unittest.skipUnless(sys.platform.startswith("linux"), "WSL/Linux coordinator")
    def test_429_followed_by_success_keeps_next_phase(self):
        receipt = {
            "requests": 2,
            "confirmed": 1,
            "unconfirmed": 1,
            "errors": 1,
            "total_tokens": 12,
            "terminal_reason": None,
            "last_finished": {
                "id": 2,
                "status": "confirmed",
                "http_status": 200,
                "provider_code": None,
                "ended_utc": "2026-12-03T12:00:00Z",
            },
        }
        self.exercise_sequence("complete", ["hall", "electrical"], meter=receipt)

    def exercise_sequence(self, status, expected, provider=app.ZHIPU, meter=None):
        import fcntl

        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            home = Path(tmp)
            state = home / "ple-runs/deepseek-round-01/private"
            state.mkdir(parents=True)
            (state / "label").write_bytes(b"previous\n")
            (state / "downstream.token").write_text("synthetic")
            (state / "ledger.sqlite3").touch()
            published = home / "src/physical-engineerings-last-exam"
            published.mkdir(parents=True)
            subprocess.run(
                ["git", "-C", str(published), "init", "-q", "-b", "main"], check=True
            )
            (published / "submission.yaml").write_text(
                "name: main\nmodel_api: " + app.ZHIPU.declaration + "\n"
            )
            (published / "ple_zhipu_proxy.py").write_text(
                'import sys,json\nr=dict(provider="zhipu",model="glm-5.4",label=sys.argv[-1],requests=0,confirmed=0,unconfirmed=0,errors=0,total_tokens=0,amount_cny=None,last_finished=None,terminal_reason=None)\n'
                + f"r.update({meter or {}!r})\nprint(json.dumps(r))\n"
            )
            subprocess.run(["git", "-C", str(published), "add", "."], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(published),
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "-qm",
                    "fixture",
                ],
                check=True,
            )
            commit = app.repository_commit(published)
            for task in app.TASKS.values():
                p = home / ".cache/ple-pilots" / app.DATA_REV / "tasks" / task
                p.mkdir(parents=True)
                (p / "task.toml").touch()
            kit = home / "src/ple-tools"
            (kit / ".venv/bin").mkdir(parents=True)
            (kit / ".venv/bin/python").symlink_to(sys.executable)
            (kit / "eval").mkdir()
            # The stand-in evaluator performs local file IO only, under the same normal subprocess entry point.
            simulator = (
                "import importlib.util, sys, pathlib, os\n"
                f"spec=importlib.util.spec_from_file_location('fake', {str(Path(__file__).resolve())!r})\n"
                "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)\n"
                "task=sys.argv[sys.argv.index('--tasks')+1];mode=next(k for k,v in m.app.TASKS.items() if v==task)\n"
                "out=pathlib.Path(sys.argv[sys.argv.index('--out')+1]);assert os.environ['MODEL_API_KEY']\n"
                "model=(pathlib.Path(sys.argv[1])/'submission.yaml').read_text().split('model_api: ')[1].splitlines()[0]\n"
                f"assert sys.argv[sys.argv.index('--model-base-url')+1]=='http://localhost:{provider.port}/v1'\n"
                f"m.fixture(out,mode,{0.5 if status == 'provider_stopped' else 0} if mode=='hall' else .25,{{'app/files/task/output/solution.py':b'delivered'}} if mode=='hall' else {{'filesystem/task/output/submission.zip':b'simulated'}},measured={status != 'infrastructure_error'},model_api=model,commit={commit!r})\n"
            )
            (kit / "eval/run.py").write_text(simulator)
            ledger = mock.Mock()
            ledger.read_summary.return_value = {"frozen": False, "attempt_history": []}
            capture = mock.Mock(side_effect=OSError("backup temporarily unavailable"))
            fake = {
                "budget": types.SimpleNamespace(BudgetLedger=ledger),
                "efficiency": types.SimpleNamespace(operating_cost=lambda a: 0),
                "ple_checkpoint": types.SimpleNamespace(capture=capture),
            }
            orig_path = list(sys.path)
            stack.callback(lambda: sys.path.__setitem__(slice(None), orig_path))
            stack.enter_context(mock.patch.dict(sys.modules, fake))
            stack.enter_context(mock.patch.object(Path, "home", return_value=home))

            def attest(kit, entry, session, rev, config):
                model = app.manifest_bytes(entry, config)
                return {
                    **IMAGE,
                    "commit": rev,
                    "model_api": config.declaration,
                    "dirty": config != app.ZHIPU,
                    "manifest_sha256": hashlib.sha256(model).hexdigest(),
                }

            stack.enter_context(mock.patch.object(app, "attest", side_effect=attest))
            runner = app.output
            stack.enter_context(
                mock.patch.object(
                    app,
                    "output",
                    side_effect=lambda args, **kwargs: (
                        IMAGE["image_id"]
                        if args[0] == "docker"
                        else runner(args, **kwargs)
                    ),
                )
            )
            stack.enter_context(
                mock.patch.object(
                    app, "relay", return_value=contextlib.nullcontext({"owned": False})
                )
            )
            if status == "complete":
                self.assertEqual(app.run("both", provider), 0)
            elif status == "provider_stopped":
                with self.assertRaisesRegex(
                    app.ProviderStopped,
                    f"HTTP {meter['last_finished']['http_status']}, provider code {meter['last_finished']['provider_code']}",
                ):
                    app.run("both", provider)
            else:
                with self.assertRaises(app.RunError):
                    app.run("both", provider)
            (session,) = list((home / "ple-runs/fresh").iterdir())
            batch = app.read_json(session / "run.json")
            self.assertEqual(batch["status"], status)
            if status == "provider_stopped":
                self.assertEqual(
                    batch["batch_stop"]["reason"], meter["terminal_reason"]
                )
                self.assertEqual(
                    batch["batch_stop"]["last_finished"], meter["last_finished"]
                )
                phase = app.read_json(session / "hall/result.json")
                self.assertEqual((phase["status"], phase["score"]), ("measured", 0.5))
                self.assertEqual(
                    (session / "hall/delivery/solution.py").read_bytes(), b"delivered"
                )
                self.assertFalse((session / "electrical").exists())
            elif status == "complete":
                self.assertNotIn("batch_stop", batch)
            self.assertEqual(batch["model_api"], provider.declaration)
            self.assertEqual(batch["source"]["commit"], commit)
            self.assertEqual(app.repository_commit(published), commit)
            self.assertEqual([s["mode"] for s in batch["stages"]], expected)
            self.assertEqual(set(batch["selected"]), set(app.TASKS))
            self.assertEqual(capture.call_count, len(expected))
            self.assertEqual((state / "label").read_bytes(), b"previous\n")
            with (state / "coord.lock").open("a+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            labels = [
                app.read_json(session / m / "launch.json")["label"] for m in expected
            ]
            self.assertEqual(len(labels), len(set(labels)))
            for m in expected:
                launch = app.read_json(session / m / "launch.json")
                self.assertEqual(launch["source"]["model_api"], provider.declaration)
                self.assertEqual(launch["source"]["dirty"], provider == app.DEEPSEEK)
                if provider == app.DEEPSEEK:
                    self.assertFalse(Path(launch["args"][3]).exists())
                else:
                    self.assertEqual(Path(launch["args"][3]), published)


if __name__ == "__main__":
    unittest.main()
