"""Exercise the solve entry point without an API key or a Docker daemon."""

import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import harness


class HarnessReviewTests(unittest.IsolatedAsyncioTestCase):
  async def run_scenario(self, reports, *, enabled=True, declare=True, left=600):
    session = harness.taskbridge.Session(None, {
        "instruction": "Return output/estimate.xlsx with a Costs sheet.",
        "workdir": "/work/project",
    })
    session.log = AsyncMock()
    session.usage = AsyncMock()
    session.time_left = lambda: left
    calls = []
    contract = {"files": [{"path": "output/estimate.xlsx", "sheets": ["Costs"]}]}

    async def pi(argv, active, *, stdin, on_line, env, **kwargs):
      self.assertIs(active, session)
      calls.append((argv, stdin.decode()))
      if declare and enabled and len(calls) == 1:
        pathlib.Path(env["PLE_CONTRACT_FILE"]).write_text(json.dumps(contract))
      await on_line(json.dumps({
          "type": "message_end",
          "message": {"role": "assistant", "content": [{"type": "text", "text": "Workbook prepared."}]},
      }).encode())
      return harness.taskbridge.Finished(0, "", False)

    relay = MagicMock()
    relay.env.return_value = {}
    relay.__aenter__.return_value = relay
    with (
        tempfile.TemporaryDirectory() as scratch,
        patch.dict(os.environ, {"HOME": scratch, "PLE_VERIFY_DELIVERABLES": str(int(enabled))}),
        patch.object(harness.taskbridge, "Relay", return_value=relay),
        patch.object(harness, "configure", return_value=("model", "offline-test")),
        patch.object(harness.taskbridge, "run_process", side_effect=pi),
        patch.object(harness, "check_files", new_callable=AsyncMock, side_effect=reports) as checker,
    ):
      reply = await harness.solve(session)
    for call in checker.await_args_list:
      self.assertEqual(call.args, (session, contract))
    return calls, checker.await_count, reply

  async def test_passing_files_need_one_model_pass(self):
    calls, checks, reply = await self.run_scenario([{"status": "passed"}])
    self.assertEqual((len(calls), checks), (1, 1))
    self.assertIn("declare_deliverables", calls[0][0][-1])
    self.assertEqual(reply, "Workbook prepared.")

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
    calls, checks, reply = await self.run_scenario([], declare=False)
    self.assertEqual((len(calls), checks), (1, 0))
    self.assertIn("unverified", reply)
    failed = {"status": "failed", "checks": [{"path": "book", "status": "failed", "detail": "missing"}]}
    calls, checks, reply = await self.run_scenario([failed], left=8)
    self.assertEqual((len(calls), checks), (1, 1))
    self.assertIn("missing", reply)
