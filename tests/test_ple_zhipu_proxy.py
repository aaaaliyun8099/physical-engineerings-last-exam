"""No provider calls. Fixtures exercise the live relay and optionally pinned Pi over loopback."""
import base64
from contextlib import closing, contextmanager
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import ple_zhipu_proxy as proxy


class Reply(io.BytesIO):
    def __init__(self,payload,status=200,ctype="text/event-stream"):
        super().__init__(payload);self.status=status;self.ctype=ctype

    def getheader(self,name,default=None):
        return self.ctype if name=="Content-Type" else default


def chunk(delta,finish=None,model=proxy.MODEL,usage=None):
    data={"id":"synthetic-completion","object":"chat.completion.chunk","model":model,"created":0,
          "choices":[{"index":0,"delta":delta,"finish_reason":finish}]}
    if usage is not None:data["usage"]=usage
    return data


def stream(*frames,done=True):
    data=b"".join(b"data: "+json.dumps(f).encode()+b"\n\n" for f in frames)
    return Reply(data+(b"data: [DONE]\n\n" if done else b""))


USAGE={"prompt_tokens":10,"completion_tokens":3,"total_tokens":13}
PNG=base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAIAAAD8GO2jAAAAKElEQVR4nO3NsQ0AAAzCMP5/un0CNkuZ41wybXsHAAAAAAAAAAAAxR4yw/wuPL6QkAAAAABJRU5ErkJggg==")


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.label=self.root/"label";self.label.write_text("synthetic")
        self.db=self.root/"usage.sqlite";self.ledger=proxy.Ledger(self.db)
        self.calls=[];self.answer=lambda n,q:stream(chunk({"content":"ok"},"stop",usage=USAGE))

    @contextmanager
    def serve(self):
        @contextmanager
        def forward(request):
            self.calls.append(request)
            with self.answer(len(self.calls),request) as response:
                yield response
        with proxy.Server(("127.0.0.1",0),"LOCAL-ONLY",self.label,self.ledger,32768,forward) as server:
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            self.port=server.server_port
            try:yield
            finally:server.shutdown();thread.join()

    def request(self,body=None,token="LOCAL-ONLY"):
        conn=http.client.HTTPConnection("127.0.0.1",self.port,timeout=5)
        headers={"Authorization":"Bearer "+token}
        try:
            if body is None:conn.request("GET","/v1/models",headers=headers)
            else:conn.request("POST","/v1/chat/completions",json.dumps(body).encode(),headers)
            r=conn.getresponse();return r.status,r.read()
        finally:conn.close()

    def data(self,streaming=True):
        return {"model":proxy.MODEL,"stream":streaming,"messages":[{"role":"user","content":"secret-fixture-prompt"}]}

    def test_pinned_cn_endpoint_with_optional_verified_tls_tunnel(self):
        path=self.root/"settings.json.zhipu"
        env={"ANTHROPIC_AUTH_TOKEN":"SYNTHETIC-KEY","ANTHROPIC_BASE_URL":proxy.ANTHROPIC_BASE}
        path.write_text(json.dumps({"env":env}))
        for tunnel in (None,"http://172.29.32.1:7897"):
            target=proxy.Upstream(path,tunnel)
            with patch.object(http.client,"HTTPSConnection") as connection:
                with target({"model":proxy.MODEL}):pass
            args=connection.call_args
            self.assertEqual(args.args,("172.29.32.1",7897) if tunnel else (proxy.HOST,443))
            self.assertTrue(args.kwargs["context"].check_hostname)
            self.assertEqual(args.kwargs["context"].verify_mode,proxy.ssl.CERT_REQUIRED)
            client=connection.return_value
            if tunnel:client.set_tunnel.assert_called_once_with(proxy.HOST,443)
            self.assertEqual(client.request.call_args.args[:2],("POST","/api/coding/paas/v4/chat/completions"))
            self.assertEqual(client.request.call_args.kwargs["headers"]["Authorization"],"Bearer SYNTHETIC-KEY")
        env["ANTHROPIC_BASE_URL"]="https://open.bigmodel.cn.untrusted.invalid/api/anthropic"
        path.write_text(json.dumps({"env":env}))
        with self.assertRaises(ValueError):proxy.Upstream(path)

    def test_refusal_and_independent_accounting(self):
        with self.serve():
            self.assertEqual(self.request(token="wrong")[0],401)
            self.assertEqual(json.loads(self.request()[1])["data"][0]["id"],proxy.MODEL)
            self.assertFalse(self.calls)
            wrong=self.data();wrong["model"]="deepseek-flash"
            self.assertEqual(self.request(wrong)[0],400)
            data=self.data();data.update(max_completion_tokens=50000,store=False)
            self.assertIn(b"[DONE]",self.request(data)[1])
            self.assertEqual(self.calls[0]["max_tokens"],32768)
            self.assertEqual(self.calls[0]["thinking"],{"type":"enabled","clear_thinking":False})
            self.label.write_text("second")
            self.answer=lambda n,q:stream(chunk({"content":"ok"},"stop"))
            self.assertIn(b"[DONE]",self.request(self.data())[1])
            self.answer=lambda n,q:stream(chunk({"content":"short"},"stop",usage=USAGE),done=False)
            self.assertNotIn(b"[DONE]",self.request(self.data())[1])
            self.answer=lambda n,q:Reply(b'{"error":{"code":"1302","message":"SYNTHETIC-KEY"}}',429)
            code,body=self.request(self.data());self.assertEqual(code,429);self.assertNotIn(b"SYNTHETIC-KEY",body)
            self.assertIn(b"1302",body)
            self.answer=lambda n,q:stream(chunk({"content":"wrong model"},"stop",model="glm-4",usage=USAGE))
            self.assertNotIn(b"[DONE]",self.request(self.data())[1])
        restarted=proxy.Ledger(self.db); restarted.start("interrupted",True)
        summary=restarted.summary(self.db)
        self.assertEqual((summary["requests"],summary["confirmed"],summary["unconfirmed"],summary["errors"]),(6,1,5,3))
        self.assertEqual(summary["total_tokens"],13);self.assertIsNone(summary["amount_cny"])
        self.assertEqual(restarted.summary(self.db,"synthetic")["upstream_models"],[proxy.MODEL])
        self.assertIn("glm-4",restarted.summary(self.db,"second")["upstream_models"])
        with closing(sqlite3.connect(self.db)) as db:
            dump="\n".join(db.iterdump())
        for text in ("secret-fixture-prompt","SYNTHETIC-KEY","LOCAL-ONLY"):self.assertNotIn(text,dump)

    def test_tail_recovers_and_repeated_quota_refusals_are_local_and_scoped(self):
        self.assertIsNone(self.ledger.summary(self.db,"synthetic")["last_finished"])
        with self.serve():
            self.assertEqual(self.request(self.data())[0],200)
            self.answer=lambda *_:Reply(b'{"error":{"code":"1302"}}',429)
            self.assertEqual(self.request(self.data())[0],429)
            tail=self.ledger.summary(self.db,"synthetic")
            self.assertIsNone(tail["terminal_reason"])
            self.assertEqual(tail["last_finished"]["provider_code"],"1302")
            self.answer=lambda *_:Reply(b'{"error":{"code":"1311"}}',429)
            self.request(self.data())
            self.assertEqual(self.ledger.summary(self.db,"synthetic")["terminal_reason"],"permission")
            self.answer=lambda *_:stream(chunk({"content":"ok"},"stop",usage=USAGE))
            self.request(self.data())
            tail=self.ledger.summary(self.db,"synthetic")
            self.assertEqual(tail["last_finished"]["status"],"confirmed");self.assertIsNone(tail["terminal_reason"])
            self.answer=lambda *_:Reply(b'{"error":{"code":"1310"}}',429)
            self.request(self.data()); self.request(self.data())
            count=len(self.calls)
            self.assertEqual(self.request(self.data())[0],429)
            self.assertEqual(len(self.calls),count)
            self.ledger.start("other-label",False)
            tail=self.ledger.summary(self.db,"synthetic")
            self.assertEqual(tail["terminal_reason"],"quota_exhausted")
            self.assertEqual(tail["last_finished"]["http_status"],429)
            self.assertEqual(tail["last_finished"]["provider_code"],"1310")
            self.assertEqual(tail["requests"],count)
            self.label.write_text("new-run")
            self.answer=lambda *_:stream(chunk({"content":"ok"},"stop",usage=USAGE))
            self.assertEqual(self.request(self.data())[0],200)
            self.assertEqual(len(self.calls),count+1)

    def test_business_codes_are_allowlisted_and_bare_rate_limits_are_transient(self):
        for status,code,expected in ((401,"1003","authentication"),(403,"1220","permission"),
                                  (400,"1211","unsupported_model"),(429,"1316","quota_exhausted"),
                                  (429,"1305",None),(429,None,None),(400,"1261",None)):
            with self.subTest(code=code):
                self.assertEqual(proxy.terminal_reason({"status":"http_error","http_status":status,"provider_code":code}),expected)
        self.assertIsNone(proxy.error_code({"error":{"code":"123456789"}}))

    def test_non_stream_usage_and_missing_provider_identity(self):
        reply={"model":"glm-5.4-20261201","choices":[{"index":0,"finish_reason":"stop","message":{"content":"ok"}}],"usage":USAGE}
        self.answer=lambda *_:Reply(json.dumps(reply).encode(),ctype="application/json")
        with self.serve():
            self.assertEqual(self.request(self.data(False))[0],200)
            del reply["model"];self.assertEqual(self.request(self.data(False))[0],502)
        s=self.ledger.summary(self.db);self.assertEqual(s["confirmed"],1);self.assertEqual(s["upstream_models"],["glm-5.4-20261201"])

    @unittest.skipUnless(os.environ.get("PLE_TEST_PI_CLI"),"set PLE_TEST_PI_CLI to the pinned local cli.js")
    def test_pinned_pi_image_and_tool_round_trip(self):
        def respond(n,q):
            if n==1:
                return stream(chunk({"role":"assistant","reasoning_content":"synthetic analysis"}),
                          chunk({"tool_calls":[{"index":0,"id":"fixture-tool","type":"function","function":{"name":"read","arguments":json.dumps({"path":"witness.txt"})}}]}),
                          chunk({},"tool_calls",usage=USAGE))
            return stream(chunk({"role":"assistant","content":"synthetic study complete"},"stop",usage=USAGE))
        self.answer=respond
        (self.root/"witness.txt").write_text("fixture-witness-123")
        (self.root/"image.png").write_bytes(PNG)
        home=self.root/"agent";home.mkdir()
        with self.serve():
            model={"id":proxy.MODEL,"name":proxy.MODEL,"input":["text","image"],"reasoning":True,"contextWindow":100000,"maxTokens":2048,
                   "compat":{"thinkingFormat":"zai","zaiToolStream":True,"supportsReasoningEffort":True,
                             "requiresReasoningContentOnAssistantMessages":True,"supportsStore":False,"maxTokensField":"max_tokens"}}
            config={"providers":{"fixture":{"baseUrl":f"http://127.0.0.1:{self.port}/v1","api":"openai-completions",
                                            "apiKey":"LOCAL-ONLY","models":[model]}}}
            (home/"models.json").write_text(json.dumps(config))
            env={"PATH":os.environ["PATH"],"HOME":str(self.root),"PI_CODING_AGENT_DIR":str(home),"PI_OFFLINE":"1",
                 "PI_SKIP_VERSION_CHECK":"1","PI_TELEMETRY":"0"}
            if "SystemRoot" in os.environ:env["SystemRoot"]=os.environ["SystemRoot"]
            proc=subprocess.run([shutil.which("node"),os.environ["PLE_TEST_PI_CLI"],"--offline","--print","--mode","json",
                        "--no-session","-nc","-ns","-np","-na","-ne","--tools","read","--provider","fixture",
                        "--model",proxy.MODEL,"--thinking","high","@image.png","Read witness.txt and describe the image."],
                        input=b"",capture_output=True,cwd=self.root,env=env,timeout=45)
        self.assertEqual(proc.returncode,0,proc.stderr.decode(errors="replace")[-600:])
        self.assertEqual(len(self.calls),2)
        self.assertTrue(any(p.get("type")=="image_url" for m in self.calls[0]["messages"]
                            if isinstance(m["content"],list) for p in m["content"]),
                        str([(m["role"],str(m.get("content",""))[-300:]) for m in self.calls[0]["messages"]])+"; "+proc.stderr.decode()[-600:])
        self.assertTrue(self.calls[0]["tool_stream"])
        msgs=self.calls[1]["messages"]
        self.assertTrue(any(m["role"]=="tool" and "fixture-witness-123" in str(m.get("content")) for m in msgs))
        self.assertTrue(any(m.get("tool_calls") and m.get("reasoning_content")=="synthetic analysis" for m in msgs))
        self.assertIn(b"synthetic study complete",proc.stdout)
        self.assertEqual(self.ledger.summary(self.db)["confirmed"],2)


if __name__=="__main__":
    unittest.main()
