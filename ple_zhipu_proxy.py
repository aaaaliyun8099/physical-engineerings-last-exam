"""Host-side Pi relay for the China GLM Coding Plan. Runtime uses only the Python standard library."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import sys
from urllib.parse import urlsplit

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from model_policy import RELAY_OUTPUT_TOKENS

MODEL = "glm-5.4"
HOST = "open.bigmodel.cn"
ANTHROPIC_BASE = "https://open.bigmodel.cn/api/anthropic"
CHAT = "/api/coding/paas/v4/chat/completions"
BODY_LIMIT = 64 << 20
EVENT_LIMIT = 8 << 20

# Public China API business codes. Never store or return upstream message text.
# https://docs.bigmodel.cn/cn/api/api-code
PROVIDER_CODES = frozenset("""1000 1001 1003 1005 1113 1200 1210 1211 1212 1213 1214 1215
    1220 1221 1222 1230 1234 1261 1301 1302 1305 1308 1309 1310 1311 1313 1314 1315
    1316 1317 1318 1319 1320 1321""".split())
QUOTA_CODES = frozenset("1113 1308 1309 1310 1314 1316 1317 1318 1319 1320 1321".split())


def terminal_reason(row):
    if not row or row["status"] != "http_error":
        return None
    http, code = row["http_status"], row["provider_code"]
    if http == 401:
        return "authentication"
    if http == 400 and code in ("1211", "1212"):
        return "unsupported_model"
    if (http == 403 and code in (None, "1220")) or (http == 429 and code in ("1311", "1315")):
        return "permission"
    if http == 402 or (http == 429 and code in QUOTA_CODES):
        return "quota_exhausted"
    return None


def recent_finished(db, label, limit):
    fields = ("id", "status", "http_status", "provider_code", "ended_utc")
    query = "SELECT "+",".join(fields)+" FROM glm_requests WHERE ended_utc IS NOT NULL"
    args = []
    if label is not None:
        query += " AND label=?"
        args.append(label)
    rows = []
    for values in db.execute(query+" ORDER BY ended_utc DESC, id DESC LIMIT ?", (*args, limit)):
        row = dict(zip(fields, values))
        if row["provider_code"] not in PROVIDER_CODES:
            row["provider_code"] = None
        rows.append(row)
    return rows


class RepeatedDenial(Exception):
    def __init__(self, row):
        self.http_status = row["http_status"]
        self.reason = terminal_reason(row)


def check(condition):
    if not condition:
        raise ValueError("unsupported or malformed request")


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def valid_label(label):
    return isinstance(label, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,159}", label)


def prepare(data, maximum):
    """Normalize Pi's OpenAI-compatible fields while retaining text, images, reasoning and tools."""
    check(isinstance(data, dict) and data.get("model") == MODEL)
    allowed = {"model","messages","tools","tool_choice","stream","stream_options","max_tokens",
               "max_completion_tokens","n","store","temperature","top_p","stop","user",
               "thinking","reasoning_effort","tool_stream","response_format","parallel_tool_calls"}
    check(not (data.keys()-allowed) and data.pop("store", False) is False)
    check(type(data.get("stream", False)) is bool and type(data.get("n", 1)) is int and data.pop("n", 1) == 1)
    messages = data.get("messages")
    check(isinstance(messages, list) and messages)
    for msg in messages:
        check(isinstance(msg,dict) and msg.get("role") in ("system","developer","user","assistant","tool"))
        check(not (msg.keys()-{"role","name","content","tool_calls","tool_call_id","reasoning_content"}))
        if msg["role"] == "developer":
            msg["role"] = "system"
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                check(isinstance(part,dict))
                if part.get("type") == "text":
                    check(isinstance(part.get("text"),str))
                else:
                    image = part.get("image_url")
                    check(msg["role"]=="user" and part.get("type")=="image_url" and isinstance(image,dict))
                    check(isinstance(image.get("url"),str) and image["url"].startswith(
                        ("data:image/png;base64,","data:image/jpeg;base64,","data:image/gif;base64,","data:image/webp;base64,")))
            if msg["role"] != "user":
                msg["content"] = "\n".join(p["text"] for p in content)
        else:
            check(content is None or isinstance(content,str))
        if "tool_calls" in msg:
            check(isinstance(msg["tool_calls"],list) and all(
                  isinstance(t,dict) and t.get("type")=="function" and isinstance(t.get("function"),dict)
                  for t in msg["tool_calls"]))
    tools = data.get("tools", [])
    check(isinstance(tools,list))
    for tool in tools:
        check(isinstance(tool,dict) and tool.get("type")=="function" and isinstance(tool.get("function"),dict))
        check(tool["function"].pop("strict",False) is False)
    if "tool_choice" in data:
        choice = data["tool_choice"]
        check(choice in ("auto","none","required") or (isinstance(choice,dict) and choice.get("type")=="function"
                                                      and isinstance(choice.get("function"),dict)))
    limits = [maximum]
    for key in ("max_tokens","max_completion_tokens"):
        if key in data:
            n=data.pop(key)
            check(type(n) is int and n>0)
            limits.append(n)
    data["max_tokens"] = min(limits)
    opt=data.pop("stream_options",{})
    check(isinstance(opt,dict) and not (opt.keys()-{"include_usage"}))
    if data.get("stream"):
        data["stream_options"]={"include_usage":True}
        if tools:
            data["tool_stream"]=True
    # GLM-5.4 supports enabled thinking; keep intermediate reasoning between tool calls.
    opt=data.get("thinking",{})
    check(isinstance(opt,dict) and opt.get("type","enabled")=="enabled")
    data["thinking"]={"type":"enabled","clear_thinking":False}
    effort=data.get("reasoning_effort","max")
    data["reasoning_effort"]="max" if effort=="xhigh" else effort
    return data


class Upstream:
    def __init__(self, settings, proxy=None):
        if settings.name != "settings.json.zhipu":
            raise ValueError("expected explicitly selected settings.json.zhipu")
        with settings.open(encoding="utf-8-sig") as src:
            env=json.load(src).get("env",{})
        base=env.get("ANTHROPIC_BASE_URL","")
        if not isinstance(base,str) or base.rstrip("/")!=ANTHROPIC_BASE:
            raise ValueError("settings must name the official China Anthropic endpoint")
        key=env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY")
        if not isinstance(key,str) or not re.fullmatch(r"[!-~]+",key):
            raise ValueError("credential missing or invalid")
        self.key=key
        self.proxy=None
        if proxy:
            parsed=urlsplit(proxy)
            if (parsed.scheme!="http" or not parsed.hostname or not parsed.port or parsed.username is not None
                    or parsed.password is not None or parsed.path not in ("","/") or parsed.query or parsed.fragment):
                raise ValueError("expected explicit HTTP CONNECT proxy URL")
            self.proxy=(parsed.hostname,parsed.port)
        self.tls=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.tls.load_default_certs()

    @contextmanager
    def __call__(self,data):
        conn=http.client.HTTPSConnection(*(self.proxy or (HOST,443)),timeout=300,context=self.tls)
        if self.proxy:
            conn.set_tunnel(HOST,443)
        try:
            conn.request("POST",CHAT,body=json.dumps(data,ensure_ascii=False,allow_nan=False).encode(),
                         headers={"Host":HOST,"Authorization":"Bearer "+self.key,
                                  "Content-Type":"application/json","Accept-Encoding":"identity"})
            with conn.getresponse() as response:
                yield response
        finally:
            conn.close()


def reported_usage(raw):
    if not isinstance(raw,dict):
        return None
    counts=tuple(raw.get(k) for k in ("prompt_tokens","completion_tokens","total_tokens"))
    if not all(type(i) is int and 0<=i<=2**31-1 for i in counts) or counts[0]+counts[1]!=counts[2]:
        return None
    return counts


class Ledger:
    def __init__(self,path):
        self.path=Path(path)
        self.path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        with closing(sqlite3.connect(self.path,timeout=10)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS glm_requests (
                id INTEGER PRIMARY KEY, label TEXT NOT NULL, model TEXT NOT NULL, stream INTEGER NOT NULL,
                started_utc TEXT NOT NULL, ended_utc TEXT, status TEXT NOT NULL, http_status INTEGER,
                prompt_tokens INTEGER, completion_tokens INTEGER, total_tokens INTEGER, provider_code TEXT,
                observed_model TEXT)""")
            if "observed_model" not in {row[1] for row in db.execute("PRAGMA table_info(glm_requests)")}:
                db.execute("ALTER TABLE glm_requests ADD COLUMN observed_model TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS glm_requests_label ON glm_requests(label)")

    def start(self,label,stream):
        if not valid_label(label):
            raise ValueError("invalid run label")
        with closing(sqlite3.connect(self.path,timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            recent = recent_finished(db, label, 2)
            threshold = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
            if (len(recent) == 2 and recent[1]["ended_utc"] >= threshold and terminal_reason(recent[0])
                    and terminal_reason(recent[0]) == terminal_reason(recent[1])):
                raise RepeatedDenial(recent[0])
            return db.execute("INSERT INTO glm_requests(label,model,stream,started_utc,status) VALUES(?,?,?,?,?)",
                              (label,MODEL,stream,timestamp(),"pending")).lastrowid

    def finish(self,rid,status,http_status=None,usage=None,code=None):
        code = code if code in PROVIDER_CODES else None
        with closing(sqlite3.connect(self.path,timeout=10)) as db, db:
            db.execute("""UPDATE glm_requests SET ended_utc=?,status=?,http_status=?,prompt_tokens=?,
                       completion_tokens=?,total_tokens=?,provider_code=? WHERE id=? AND status='pending'""",
                       (timestamp(),status,http_status,*(usage or (None,None,None)),code,rid))

    def observe(self,rid,model):
        with closing(sqlite3.connect(self.path,timeout=10)) as db, db:
            db.execute("UPDATE glm_requests SET observed_model=? WHERE id=?", (model,rid))

    @staticmethod
    def summary(path,label=None):
        if label is not None and not valid_label(label):
            raise ValueError("invalid run label")
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
            db.execute("BEGIN")
            sql="""SELECT count(*),coalesce(sum(status='confirmed'),0),
                   coalesce(sum(status IN ('http_error','transport_error','incomplete')),0),
                   coalesce(sum(prompt_tokens),0),coalesce(sum(completion_tokens),0),coalesce(sum(total_tokens),0)
                   FROM glm_requests"""
            row=db.execute(sql+(" WHERE label=?" if label is not None else ""),(() if label is None else (label,))).fetchone()
            observed=[v for (v,) in db.execute("SELECT DISTINCT observed_model FROM glm_requests WHERE observed_model IS NOT NULL"
                       +(" AND label=?" if label is not None else "")+" ORDER BY observed_model",
                       (() if label is None else (label,)))]
            latest = next(iter(recent_finished(db, label, 1)), None)
        return {"provider":"zhipu","model":MODEL,"label":label,"requests":row[0],"confirmed":row[1],
                "unconfirmed":row[0]-row[1],"errors":row[2],"prompt_tokens":row[3],
                "completion_tokens":row[4],"total_tokens":row[5],"amount_cny":None,"upstream_models":observed,
                "last_finished":latest,"terminal_reason":terminal_reason(latest)}


def events(response):
    data=[]; size=0
    while line:=response.readline(EVENT_LIMIT+1):
        size+=len(line)
        if size>EVENT_LIMIT:
            raise ValueError("oversized stream event")
        line=line.rstrip(b"\r\n")
        if not line:
            if data:
                yield b"\n".join(data)
            data=[]; size=0
        elif line.startswith(b"data:"):
            data.append(line[5:].removeprefix(b" "))
    if data:
        raise ValueError("truncated stream frame")


def finished(reply):
    choices=reply.get("choices") if isinstance(reply,dict) else None
    return isinstance(choices,list) and len(choices)==1 and isinstance(choices[0],dict) and bool(choices[0].get("finish_reason"))


def error_code(raw):
    if isinstance(raw,dict) and isinstance(raw.get("error"),dict):
        code=str(raw["error"].get("code",""))
        if code in PROVIDER_CODES:
            return code
    return None


def observed_model(ledger,rid,reply,previous):
    raw=reply.get("model")
    if raw is None:
        return previous
    check(isinstance(raw,str) and re.fullmatch(r"[A-Za-z0-9._-]{1,96}",raw))
    if raw!=previous:
        ledger.observe(rid,raw)
        check(previous is None and re.fullmatch(r"glm-5\.4(?:-[0-9][A-Za-z0-9._-]*)?",raw,re.I))
    return raw


class Handler(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.0"

    def log_message(self,*args):
        pass

    def reply(self,status,obj):
        body=json.dumps(obj,ensure_ascii=False).encode()
        self.send_response(status); self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(body)));self.end_headers()
        self.wfile.write(body)

    def reject(self,status,reason):
        self.reply(status,{"error":{"message":reason,"type":"zhipu_relay_error"}})

    def authorized(self):
        if hmac.compare_digest(self.headers.get("Authorization","").encode(),self.server.auth):
            return True
        self.reject(401,"invalid downstream credential")
        return False

    def do_GET(self):
        if self.authorized():
            if self.path=="/v1/models":
                self.reply(200,{"object":"list","data":[{"id":MODEL,"object":"model","owned_by":"zhipu"}]})
            else:
                self.reject(404,"unknown route")

    def do_POST(self):
        if not self.authorized():
            return
        if self.path!="/v1/chat/completions":
            return self.reject(404,"unknown route")
        try:
            self.connection.settimeout(300)
            size=int(self.headers["Content-Length"])
            check(not self.headers.get("Transfer-Encoding") and 0<size<=BODY_LIMIT)
            data=prepare(json.loads(self.rfile.read(size)),self.server.maximum)
        except (ValueError,KeyError,TypeError,UnicodeError,RecursionError,TimeoutError):
            return self.reject(400,"unsupported GLM chat request")
        try:
            rid=self.server.ledger.start(self.server.label.read_text().strip(),bool(data.get("stream")))
        except RepeatedDenial as denied:
            return self.reject(denied.http_status, "recent repeated coding-plan refusal: "+denied.reason)
        except (ValueError,OSError,sqlite3.Error):
            return self.reject(503,"usage ledger or run label unavailable")
        started=False
        http_status=None
        try:
            with self.server.forward(data) as response:
                http_status=response.status
                if http_status!=200:
                    try:
                        code=error_code(json.loads(response.read(65536)))
                    except (ValueError,UnicodeError):
                        code=None
                    self.server.ledger.finish(rid,"http_error",http_status,code=code)
                    return self.reject(http_status if 400<=http_status<=599 else 502,
                                       "coding-plan upstream rejected request"+(" ("+code+")" if code else ""))
                if not data.get("stream"):
                    body=response.read(BODY_LIMIT+1)
                    check(len(body)<=BODY_LIMIT)
                    reply=json.loads(body)
                    check(finished(reply) and "error" not in reply)
                    check(observed_model(self.server.ledger,rid,reply,None))
                    counts=reported_usage(reply.get("usage"))
                    self.server.ledger.finish(rid,"confirmed" if counts else "missing_usage",http_status,counts)
                    return self.reply(200,reply)
                check(response.getheader("Content-Type","").split(";")[0].strip()=="text/event-stream")
                self.send_response(200);self.send_header("Content-Type","text/event-stream")
                self.send_header("Cache-Control","no-store");self.end_headers();started=True
                ended=False; counts=None; observed=None
                for frame in events(response):
                    if frame==b"[DONE]":
                        check(ended and observed)
                        self.server.ledger.finish(rid,"confirmed" if counts else "missing_usage",http_status,counts)
                        self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush(); return
                    chunk=json.loads(frame)
                    check(isinstance(chunk,dict) and "error" not in chunk)
                    observed=observed_model(self.server.ledger,rid,chunk,observed)
                    ended=ended or finished(chunk)
                    if ended and chunk.get("usage") is not None:
                        counts=reported_usage(chunk["usage"])
                    self.wfile.write(b"data: "+frame.replace(b"\n",b"\ndata: ")+b"\n\n");self.wfile.flush()
                raise ValueError("stream ended without completion")
        except (OSError,http.client.HTTPException,sqlite3.Error,ValueError,TypeError,RecursionError):
            self.server.ledger.finish(rid,"incomplete" if http_status==200 else "transport_error",http_status)
            self.close_connection=True
            if not started:
                self.reject(502,"no complete response from the coding-plan endpoint")


class Server(ThreadingHTTPServer):
    daemon_threads=True

    def __init__(self,address,token,label,ledger,maximum,forward):
        if not token or not re.fullmatch(r"[!-~]+",token) or type(maximum) is not int or maximum<1:
            raise ValueError("invalid local token or output cap")
        self.auth=("Bearer "+token).encode();self.label=Path(label)
        self.ledger=ledger;self.maximum=maximum;self.forward=forward
        super().__init__(address,Handler)

    def handle_error(self,*args):
        pass


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    cmds=parser.add_subparsers(dest="command",required=True)
    summary=cmds.add_parser("summary")
    summary.add_argument("--ledger",type=Path,required=True);summary.add_argument("--label")
    serve=cmds.add_parser("serve")
    serve.add_argument("--bind",default="127.0.0.1");serve.add_argument("--port",type=int,default=18766)
    for name in ("token-file","label-file","ledger","settings-file"):
        serve.add_argument("--"+name,type=Path,required=True)
    serve.add_argument("--max-output-tokens",type=int,default=RELAY_OUTPUT_TOKENS);serve.add_argument("--https-proxy")
    args=parser.parse_args()
    if args.command=="summary":
        print(json.dumps(Ledger.summary(args.ledger,args.label))); return
    os.umask(0o077)
    try:
        upstream=Upstream(args.settings_file,args.https_proxy)
        downstream=args.token_file.read_text().strip()
        if hmac.compare_digest(downstream.encode(),upstream.key.encode()):
            raise ValueError("a distinct local token is required")
        with Server((args.bind,args.port),downstream,args.label_file,
                    Ledger(args.ledger),args.max_output_tokens,upstream) as server:
            server.serve_forever()
    except (ValueError,KeyError,TypeError,OSError,sqlite3.Error):
        parser.exit(2,"GLM relay could not start with the specified settings and local state.\n")


if __name__=="__main__":
    main()
