"""Check the relay configuration and exercise the pinned Pi CLI over loopback SSE."""
import base64
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import runpy
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import harness
import model_policy


def configure(directory, env):
    with patch.dict(os.environ, env, clear=True):
        return harness.configure(directory, MagicMock(), MagicMock(mcp_servers=[]), env)


class RelayModelTests(unittest.TestCase):
    def test_specific_relay_models_preserve_their_capabilities(self):
        for model in ("glm-5.4", "deepseek-flash"):
            with self.subTest(model=model), tempfile.TemporaryDirectory() as temp:
                path = Path(temp)
                env = {"MODEL_NAME": model, "MODEL_BASE_URL": "http://127.0.0.1:17165/v1",
                       "ANTHROPIC_BASE_URL": "http://invalid.example", "MODEL_API_KEY": "dummy"}
                with patch.object(harness, "in_catalog", side_effect=AssertionError("unexpected catalog override")):
                    self.assertEqual(configure(path, env), ("model", model))
                provider = json.loads((path / "models.json").read_text())["providers"]["model"]
                self.assertEqual(provider["api"], "openai-completions")
                self.assertEqual(provider["baseUrl"], env["MODEL_BASE_URL"])
                self.assertEqual(provider["apiKey"], "$MODEL_API_KEY")
                selected, = provider["models"]
                self.assertEqual((selected["id"], selected["input"]), (model, ["text", "image"]))
                if model == "deepseek-flash":
                    self.assertEqual((selected["contextWindow"], selected["maxTokens"]), (128000, 32768))
                    self.assertEqual(harness.thinking_level("model",model),"max")
                else:
                    self.assertEqual(selected["contextWindow"], 512000)
                    self.assertEqual(selected["maxTokens"],model_policy.RELAY_OUTPUT_TOKENS)
                    self.assertEqual(selected["thinkingLevelMap"]["max"], "max")
        for provider,model in (("anthropic","claude"),("google","gemini"),("model","other")):
            self.assertEqual(harness.thinking_level(provider,model),"max")

    def test_recovery_paths_come_only_from_the_current_glm_brief(self):
        env = {"PLE_GLM_RECOVERY":"inherited","PLE_BRIEF_DELIVERABLE_PATHS":"stale"}
        brief = "## Expected output\nWrite `output/package.zip` and `./output/package.zip`."
        harness.set_recovery_context(env,"model","glm-5.4",harness.from_brief(brief),"/task")
        self.assertEqual(env["PLE_GLM_RECOVERY"],"1")
        self.assertEqual(json.loads(env["PLE_BRIEF_DELIVERABLE_PATHS"]),["output/package.zip"])
        harness.set_recovery_context(env,"model","glm-5.4",harness.from_brief("Update the crop via MCP."),"/task")
        self.assertNotIn("PLE_BRIEF_DELIVERABLE_PATHS",env)
        harness.set_recovery_context(env,"model","deepseek-flash",[{"path":"output/other.zip"}],"/task")
        self.assertNotIn("PLE_GLM_RECOVERY",env)
        self.assertNotIn("PLE_BRIEF_DELIVERABLE_PATHS",env)

    @unittest.skipUnless(shutil.which(harness.PI), "requires npm ci with the pinned Pi CLI")
    def test_pinned_cli_streams_image_tools_and_unmodified_reasoning_via_chat_completions(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers.get("Authorization"), request))
                if len(requests) == 1:
                    deltas = [
                        {"role": "assistant", "reasoning_content": "Fixture "},
                        {"reasoning_content": "step."},
                        {"tool_calls": [{"index": 0, "id": "call-fixture", "type": "function",
                                         "function": {"name": "read", "arguments": '{"path":'}}]},
                        {"tool_calls": [{"index": 0, "function": {"arguments": '"fixture.txt"}'}}]},
                    ]
                    finish = "tool_calls"
                else:
                    deltas = [{"role": "assistant", "content": "Fixture complete."}]
                    finish = "stop"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for delta in deltas + [{}]:
                    chunk = {"id": "loopback", "object": "chat.completion.chunk", "created": 1,
                             "model": "glm-5.4", "choices": [{"index": 0, "delta": delta,
                             "finish_reason": None if delta else finish}]}
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.write(b"data: [DONE]\n\n")

        with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            root = Path(temp)
            (root / "fixture.txt").write_text("fixture tool result")
            image = root / "fixture.png"
            image.write_bytes(base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAEUlEQVR4nGNwaDiDFTEMLQkAjAJjAUTJju0AAAAASUVORK5CYII="))
            agent = root / "agent"
            agent.mkdir()
            env = {"HOME": temp, "PATH": os.environ["PATH"], "PI_CODING_AGENT_DIR": str(agent),
                   "PI_OFFLINE": "1", "PI_TELEMETRY": "0", "PI_SKIP_VERSION_CHECK": "1",
                   "MODEL_NAME": "glm-5.4", "MODEL_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                   "MODEL_API_KEY": "synthetic-credential"}
            if "SystemRoot" in os.environ:
                env["SystemRoot"] = os.environ["SystemRoot"]
            try:
                provider, model = configure(agent, env)
                result = subprocess.run(
                    [harness.PI, "--offline", "--print", "--no-session", "-nc", "-ns", "-np", "-na", "-ne",
                     "--tools", "read", "--provider", provider, "--model", model, "--thinking", harness.thinking_level(provider,model),
                     "@" + str(image), "Read the fixture."],
                    env=env, cwd=root, capture_output=True, text=True, timeout=40, stdin=subprocess.DEVNULL)
            finally:
                server.shutdown()
                worker.join()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(requests), 2, result.stdout + result.stderr)
            for route, authorization, payload in requests:
                self.assertEqual(route, "/v1/chat/completions")
                self.assertEqual(authorization, "Bearer synthetic-credential")
                self.assertEqual(payload["model"], "glm-5.4")
                self.assertTrue(payload["stream"])
                self.assertTrue(payload["tool_stream"])
                self.assertEqual(payload["thinking"], {"type": "enabled", "clear_thinking": False})
                self.assertEqual(payload["reasoning_effort"], "high")
                self.assertEqual(payload["max_tokens"],model_policy.RELAY_OUTPUT_TOKENS)
                self.assertNotIn("max_completion_tokens", payload)
            first = requests[0][2]
            self.assertIn("image_url", json.dumps(first["messages"]))
            self.assertTrue(any(t["function"]["name"] == "read" for t in first["tools"]))
            history = requests[-1][2]["messages"]
            assistant = next(m for m in history if m["role"] == "assistant")
            self.assertEqual(assistant["reasoning_content"], "Fixture step.")
            self.assertEqual(assistant["tool_calls"][0]["id"], "call-fixture")
            self.assertTrue(any(m["role"] == "tool" and m["tool_call_id"] == "call-fixture"
                                and "fixture tool result" in m["content"] for m in history))

    @unittest.skipUnless(shutil.which(harness.PI), "requires npm ci with the pinned Pi CLI")
    def test_actual_solve_and_repair_requests_match_host_relay_policy(self):
        import ple_zhipu_proxy

        launcher = runpy.run_path(str(harness.HERE / "ple-run"))
        args = launcher["proxy_argv"](launcher["ZHIPU"], harness.HERE, Path("/local-state"), "127.0.0.1")
        host_limit = int(args[args.index("--max-output-tokens") + 1])
        self.assertEqual(host_limit, 32768)
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(request)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                message = {"role":"assistant","content":"Saved fixture " + str(len(requests))}
                for delta, end in ((message,None),({},"stop")):
                    data = {"id":"fixture","object":"chat.completion.chunk","model":"glm-5.4",
                            "choices":[{"index":0,"delta":delta,"finish_reason":end}]}
                    self.wfile.write(("data: "+json.dumps(data)+"\n\n").encode())
                self.wfile.write(b"data: [DONE]\n\n")

        with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1",0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            session = harness.taskbridge.Session(None, {"instruction":"Return the file `output/demo.xlsx`.","workdir":"/task"})
            session.log = AsyncMock()
            session.usage = AsyncMock()
            session.time_left = lambda: 600
            reports = [
                {"status":"snapshot","hashes":{}},
                {"status":"failed","checks":[{"path":"output/demo.xlsx","status":"failed","detail":"missing saved workbook"}]},
                {"status":"passed","checks":[]},
            ]
            env = {"HOME":temp, "MODEL_NAME":"glm-5.4", "MODEL_API_KEY":"synthetic",
                   "MODEL_BASE_URL":f"http://127.0.0.1:{server.server_port}/v1",
                   "PATH":os.environ["PATH"],"PLE_VERIFY_DELIVERABLES":"1"}
            child_contexts = []
            real_run = harness.taskbridge.run_process
            async def run_with_context(*args,**kwargs):
                pi_env = kwargs["env"]
                child_contexts.append((pi_env["PLE_GLM_RECOVERY"],json.loads(pi_env["PLE_BRIEF_DELIVERABLE_PATHS"]),
                                       Path(pi_env["PLE_CONTRACT_FILE"]).exists()))
                return await real_run(*args,**kwargs)
            try:
                with (patch.dict(os.environ,env,clear=True), patch.object(harness,"check_files",AsyncMock(side_effect=reports)),
                      patch.object(harness.taskbridge,"run_process",new=run_with_context)):
                    asyncio.run(harness.solve(session))
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual(len(requests),2)
        self.assertEqual(child_contexts,[("1",["output/demo.xlsx"],False)]*2)
        self.assertIn("missing saved workbook",json.dumps(requests[1]["messages"]))
        for data in requests:
            self.assertEqual((data["model"],data["reasoning_effort"],data["max_tokens"]),("glm-5.4","high",host_limit))
            forwarded=ple_zhipu_proxy.prepare(data,host_limit)
            self.assertEqual((forwarded["reasoning_effort"],forwarded["max_tokens"]),("high",host_limit))


if __name__ == "__main__":
    unittest.main()
