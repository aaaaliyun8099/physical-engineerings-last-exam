"""Check the relay configuration and exercise the pinned Pi CLI over loopback SSE."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import harness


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
                else:
                    self.assertEqual(selected["contextWindow"], 512000)
                    self.assertEqual(selected["thinkingLevelMap"]["max"], "max")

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
                     "--tools", "read", "--provider", provider, "--model", model, "--thinking", harness.THINKING,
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
                self.assertEqual(payload["reasoning_effort"], "max")
                self.assertIn("max_tokens", payload)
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


if __name__ == "__main__":
    unittest.main()
