"""Exercise the solve entry point without an API key or a Docker daemon."""

import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import harness


class HarnessReviewTests(unittest.IsolatedAsyncioTestCase):
  async def test_project_relative_and_absolute_deliveries_resolve_to_one_file(self):
    from delivery_contract import brief_workdir, from_brief, merge_files

    mount = "/filesystem"
    project = "/filesystem/sample"
    brief = ("You are working in `/filesystem/sample`. Write your deliverable to "
             "`/filesystem/sample/output/bid.zip`. Write `output/bid.zip`.")
    self.assertEqual(brief_workdir(brief, mount), project)
    files = merge_files(from_brief(brief), [{"path": "output/bid.zip"}], project)
    self.assertEqual(len(files), 1)
    self.assertEqual(pathlib.PurePosixPath(project, files[0]["path"]),
                     pathlib.PurePosixPath(project, "output/bid.zip"))
    for sentence in ("Read documents in `/filesystem/sample`.",
                     "You are working in `/outside`.",
                     "You are working in `/filesystem/../outside`.",
                     "You are working in `/filesystem/a`. You are working in `/filesystem/b`."):
      self.assertEqual(brief_workdir(sentence,mount), mount)

  async def run_scenario(self, reports, *, enabled=True, declare=True, left=600, stops=None, instruction=None):
    session = harness.taskbridge.Session(None, {
        "instruction": instruction or "Return output/estimate.xlsx with a Costs sheet.",
        "workdir": "/work/project",
    })
    session.log = AsyncMock()
    session.usage = AsyncMock()
    session.time_left = lambda: left
    calls = []
    contract = {"files": [{"path": "output/estimate.xlsx", "sheets": ["Costs"]}]}

    async def pi(argv, active, *, stdin, on_line, env, **kwargs):
      self.assertIs(active, session)
      calls.append((argv, stdin.decode(), kwargs["stop_before_sec"], env.copy()))
      if declare and enabled and len(calls) == 1:
        pathlib.Path(env["PLE_CONTRACT_FILE"]).write_text(json.dumps(contract))
      await on_line(json.dumps({
          "type": "message_end",
          "message": {"role": "assistant", "stopReason": stops[len(calls)-1] if stops else "stop", "content": [{"type": "text", "text": "Workbook prepared."}]},
      }).encode())
      return harness.taskbridge.Finished(0, "", False)

    relay = MagicMock()
    relay.env.return_value = {}
    relay.__aenter__.return_value = relay
    async def check(session, spec):
      if spec.get("operation") == "snapshot":
        return {"status": "snapshot", "hashes": {}}
      return reports.pop(0)

    with (
        tempfile.TemporaryDirectory() as scratch,
        patch.dict(os.environ, {"HOME": scratch, "PLE_VERIFY_DELIVERABLES": str(int(enabled))}),
        patch.object(harness.taskbridge, "Relay", return_value=relay),
        patch.object(harness, "configure", return_value=("model", "offline-test")),
        patch.object(harness.taskbridge, "run_process", side_effect=pi),
        patch.object(harness, "check_files", new_callable=AsyncMock, side_effect=check) as checker,
    ):
      reply = await harness.solve(session)
    checks = [call.args[1] for call in checker.await_args_list
              if call.args[1].get("operation") != "snapshot"]
    if declare:
      for spec in checks:
        self.assertEqual(spec, contract)
    return calls, len(checks), reply

  async def test_passing_files_need_one_model_pass(self):
    calls, checks, reply = await self.run_scenario([{"status": "passed"}])
    self.assertEqual((len(calls), checks), (1, 1))
    self.assertIn("declare_deliverables", calls[0][0][-1])
    self.assertEqual(reply, "Workbook prepared.")
    self.assertEqual(calls[0][2], harness.STOP_BEFORE_SEC)
    for extension in ("study-tools.ts", "ifc-route-tools.ts", "inlet-rules.ts"):
      self.assertNotIn(str(harness.HERE / extension), calls[0][0])

  async def test_ifc_repairs_use_the_original_session_and_geometry_review(self):
    brief = "Route a connected network and write `output/network.ifc` as IFC4."
    failed = {"status": "failed", "checks": [{"path": "output/network.ifc",
              "status": "failed", "geometry": {"diagnostics": ["A bend is disconnected"]}}]}
    with (
        patch.object(harness.inlet_gate, "prepare", new_callable=AsyncMock, return_value="") as inlet,
        patch.object(harness.scene_recovery, "prepare", new_callable=AsyncMock, return_value="") as scenes,
        patch.object(harness.scene_recovery, "recover", new_callable=AsyncMock, return_value=None) as recover,
        patch.object(harness.study_shell_kit, "capture_sources", new_callable=AsyncMock) as sources,
        patch.object(harness.study_review, "review_study", new_callable=AsyncMock) as study,
    ):
      calls, checks, _ = await self.run_scenario(
          [failed, failed, {"status": "passed"}], instruction=brief, declare=False, left=3000)
    self.assertEqual(checks, 3)
    self.assertEqual([call[2] for call in calls], [600, harness.STOP_BEFORE_SEC, harness.STOP_BEFORE_SEC])
    self.assertEqual(len({a[a.index("--session")+1] for a, *_ in calls}), 1)
    for argv, _, _, env in calls:
      self.assertIn(str(harness.HERE / "ifc-route-tools.ts"), argv)
      self.assertIn(str(harness.HERE / "inlet-rules.ts"), argv)
      self.assertNotIn(str(harness.HERE / "study-tools.ts"), argv)
      self.assertIn("PLE_IFC_CHECKER", env)
    inlet.assert_awaited_once()
    scenes.assert_awaited_once()
    self.assertGreaterEqual(recover.await_count, 1)
    sources.assert_not_awaited()
    study.assert_not_awaited()

  async def test_cost_study_keeps_source_capture_and_financial_review(self):
    brief = "Prepare a workbook with a quantity takeoff and write `output/bid.zip`."
    with (
        patch.object(harness.inlet_gate, "prepare", new_callable=AsyncMock) as inlet,
        patch.object(harness.scene_recovery, "prepare", new_callable=AsyncMock) as scenes,
        patch.object(harness.study_shell_kit, "capture_sources", new_callable=AsyncMock,
                     return_value={"input/source.csv": "example"}) as sources,
        patch.object(harness.study_shell_kit, "install", new_callable=AsyncMock,
                     return_value="/tmp/tools") as install,
        patch.object(harness.study_review, "review_study", new_callable=AsyncMock) as study,
    ):
      calls, checks, _ = await self.run_scenario(
          [{"status": "passed"}], instruction=brief, declare=False, left=3500)
    self.assertEqual(checks, 1)
    argv, _, first_reserve, env = calls[0]
    self.assertEqual(first_reserve, 700)
    self.assertIn(str(harness.HERE / "study-tools.ts"), argv)
    self.assertNotIn(str(harness.HERE / "ifc-route-tools.ts"), argv)
    self.assertIn("PLE_STUDY_INPUT_HASHES", env)
    for op in (sources, install, study):
      op.assert_awaited_once()
    self.assertEqual(study.await_args.kwargs["financial_record"].name, "cost-materialization.json")
    self.assertEqual(study.await_args.kwargs["source_record"].name, "original-study-sources.json")
    inlet.assert_not_awaited()
    scenes.assert_not_awaited()

  async def test_repair_receives_the_mismatch_then_reopens_the_same_files(self):
    failed = {"status": "failed", "checks": [{"path": "output/estimate.xlsx",
              "status": "failed", "detail": "Expected Costs sheet; found Summary."}]}
    calls, checks, reply = await self.run_scenario([failed, {"status": "passed"}])
    self.assertEqual((len(calls), checks), (2, 2))
    self.assertIn("found Summary", calls[1][1])
    self.assertNotIn(str(harness.HERE / "review-tools.ts"), calls[1][0])
    self.assertEqual(reply, "Workbook prepared.")
    calls, checks, reply = await self.run_scenario([failed, failed])
    self.assertEqual((len(calls), checks), (2, 2))
    self.assertIn("found Summary", reply)

  async def test_baseline_omitted_declaration_and_short_deadline(self):
    calls, checks, reply = await self.run_scenario([], enabled=False)
    self.assertEqual((len(calls), checks), (1, 0))
    self.assertNotIn("declare_deliverables", calls[0][0][-1])
    calls, checks, reply = await self.run_scenario([{"status": "passed"}], declare=False)
    self.assertEqual((len(calls), checks), (1, 1))
    calls, checks, reply = await self.run_scenario([], declare=False, instruction="Send the memo through the local app.")
    self.assertEqual((len(calls), checks), (1, 0))
    self.assertIn("unverified", reply)
    failed = {"status": "failed", "checks": [{"path": "book", "status": "failed", "detail": "missing"}]}
    calls, checks, reply = await self.run_scenario([failed], left=8)
    self.assertEqual((len(calls), checks), (1, 1))
    self.assertIn("missing", reply)

  async def test_length_without_declaration_repairs_then_reports_persisted_result(self):
    failed = {"status": "failed", "checks": [{"path": "output/estimate.xlsx",
              "status": "failed", "detail": "unchanged starter"}]}
    calls, checks, reply = await self.run_scenario(
        [failed, {"status": "passed"}], declare=False, stops=["length", "length"])
    self.assertEqual((len(calls), checks), (2, 2))
    self.assertIn("unchanged starter", calls[1][1])
    self.assertIn("small runnable", calls[1][1])
    self.assertIn("Reopened", reply)
    self.assertNotIn("Workbook prepared", reply)
    flag = calls[0][0].index("--session")
    self.assertEqual(calls[0][0][flag + 1], calls[1][0][flag + 1])
    self.assertNotEqual(pathlib.Path(calls[0][0][flag + 1]).parent.name, "agent")

  async def test_claimed_success_cannot_mask_missing_artifact_after_retry(self):
    failed = {"status": "failed", "checks": [{"path": "output/estimate.xlsx",
              "status": "failed", "detail": "nothing saved"}]}
    _, _, reply = await self.run_scenario([failed, failed], declare=False, stops=["stop", "stop"])
    self.assertIn("Delivery incomplete", reply)
    self.assertNotIn("Workbook prepared", reply)
