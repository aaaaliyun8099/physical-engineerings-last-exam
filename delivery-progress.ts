import type {ExtensionAPI, ExtensionContext, ToolResultEvent, TurnEndEvent} from "@earendil-works/pi-coding-agent";
import {readFile} from "node:fs/promises";
import {posix} from "node:path";

const probe = [
  "import json,os,stat,sys",
  "result=[]",
  "for path in json.loads(sys.argv[1]):",
  " try:",
  "  s=os.lstat(path)",
  "  result.append([s.st_size,s.st_mtime_ns,s.st_ino] if stat.S_ISREG(s.st_mode) and s.st_size else None)",
  " except OSError: result.append(None)",
  "print(json.dumps(result))",
].join("\n");

type Signature = [number, number, number] | null;
type Snapshot = (paths: string[]) => Promise<Signature[] | undefined>;

// All reads go through the task relay. Compare metadata so an unchanged starter
// stub or a helper in /tmp cannot masquerade as progress on a declared file.
async function relayProbe(program: string, paths: string[]): Promise<unknown> {
  if (!process.env.TASK_RELAY_URL) return;
  const quote = (s: string) => "'" + s.replaceAll("'", "'\\''") + "'";
  try {
    const response = await fetch(process.env.TASK_RELAY_URL + "/exec", {
      method: "POST", headers: {"content-type": "application/json"},
      body: JSON.stringify({command: "python3 -I -c " + quote(program) + " " + quote(JSON.stringify(paths)), timeout_sec: 4}),
      signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) return;
    const result = await response.json();
    if (result.exit_code !== 0 || result.timed_out || result.truncated) return;
    return JSON.parse(result.output);
  } catch { /* A missing interpreter or unavailable relay leaves progress unknown. */ }
}

async function snapshot(paths: string[]): Promise<Signature[] | undefined> {
  const states = await relayProbe(probe, paths);
  if (Array.isArray(states) && states.length === paths.length &&
      states.every(s => s === null || (Array.isArray(s) && s.length === 3 && s.every(Number.isFinite)))) {
    return states;
  }
}

const observe = new Set(["read", "bash", "ls", "find", "grep", "write", "edit"]);
const note = "Delivery checkpoint: if the brief requires files and you have not saved real work at the requested path, use your next tool call to implement the smallest substantive part you can justify from the evidence already collected. For a generator, write a runnable first increment and execute it against a temporary output; for a workbook or report, write the first supported calculation or section. Extend and recheck the same deliverable as you inspect more inputs. Preserve existing correct work. Never substitute empty files, invented values or a placeholder for a required result. If the brief requires only an application action, continue that action.";

// The first five actions can inspect the brief and inputs. The checkpoint can
// affect a maximum of one tool result per Pi invocation and makes no model call.
export function firstWriteCheckpoint(workdir: string, inspect: Snapshot = snapshot) {
  let actions = 0;
  let finished = false;
  let targets: Set<string> | undefined;
  let before: Promise<Signature[] | undefined> | undefined;
  const writes = new Set<string>();
  return async (event: ToolResultEvent) => {
    if (finished) return;
    if (event.toolName === "declare_deliverables" && !event.isError && Array.isArray(event.input.files)) {
      targets = new Set(event.input.files.flatMap(file =>
        file && typeof file.path === "string" && file.path.trim()
          ? [posix.resolve(workdir, file.path)] : []));
      if (!targets.size || [...writes].some(path => targets!.has(path))) {
        finished = true;
      } else {
        before = inspect([...targets].slice(0, 32));
        await before;
      }
      return;
    }
    if (!observe.has(event.toolName)) return;
    if (!event.isError && (event.toolName === "write" || event.toolName === "edit") && typeof event.input.path === "string") {
      const path = posix.resolve(workdir, event.input.path);
      writes.add(path);
      if (targets?.has(path)) {
        finished = true;
        return;
      }
    }
    if (++actions < 5) return;
    finished = true;
    if (targets && before) {
      const old = await before;
      const now = old && await inspect([...targets].slice(0, 32));
      if (now?.some((s, i) => s && JSON.stringify(s) !== JSON.stringify(old![i]))) return;
    }
    console.error("delivery checkpoint: first incremental output requested");
    return {
      content: [...event.content, {type: "text" as const, text: note}],
      structuredContent: event.structuredContent,
    };
  };
}

const checkpointType = "declared-output-after-truncation";
const digestProbe = [
  "import hashlib,json,os,stat,sys",
  "root,*paths=json.loads(sys.argv[1])",
  "root=os.path.realpath(root)",
  "def digest(path):",
  " try:",
  "  if os.path.islink(path) or os.path.commonpath([root,os.path.realpath(path)])!=root: return 'unsafe'",
  "  fd=os.open(path,os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW)",
  "  with os.fdopen(fd,'rb') as f:",
  "   before=os.fstat(fd)",
  "   if not stat.S_ISREG(before.st_mode) or not before.st_size: return None",
  "   h=hashlib.sha256()",
  "   for block in iter(lambda:f.read(65536),b''): h.update(block)",
  "   after=os.fstat(fd)",
  "   return h.hexdigest() if (before.st_size,before.st_mtime_ns)==(after.st_size,after.st_mtime_ns) else 'unavailable'",
  " except FileNotFoundError: return None",
  " except OSError: return 'unavailable'",
  "print(json.dumps([digest(p) for p in paths]))",
].join("\n");

type Digests = (string | null)[];
async function fileDigests(paths: string[], workdir: string): Promise<Digests | undefined> {
  const data = await relayProbe(digestProbe, [workdir, ...paths]);
  if (Array.isArray(data) && data.length === paths.length &&
      data.every(d => d === null || d === "unsafe" || d === "unavailable" ||
        (typeof d === "string" && /^[0-9a-f]{64}$/.test(d)))) return data;
}

function projectPaths(workdir: string, values: unknown): string[] {
  if (!posix.isAbsolute(workdir) || !Array.isArray(values)) return [];
  const paths = new Set<string>();
  for (const value of values) {
    if (typeof value !== "string" || !value.trim() || value.length > 4095 ||
        /[\u0000-\u001f\u007f]/.test(value)) continue;
    const path = posix.resolve(workdir, value);
    const relative = posix.relative(workdir, path);
    if (relative && relative !== ".." && !relative.startsWith("../")) paths.add(path);
    if (paths.size === 32) break;
  }
  return [...paths].sort();
}

export async function declaredPaths(workdir: string, env = process.env): Promise<string[]> {
  if (env.PLE_CONTRACT_FILE) {
    try {
      const contract = JSON.parse(await readFile(env.PLE_CONTRACT_FILE, "utf8"));
      const targets = projectPaths(workdir, Array.isArray(contract.files) ? contract.files.map((f: {path?: unknown} | null) => f?.path) : []);
      if (targets.length) return targets;
    } catch { /* The model may never have used the declaration tool. */ }
  }
  // Only the harness sets this variable, from literal outputs in the original brief.
  try {
    return projectPaths(workdir, JSON.parse(env.PLE_BRIEF_DELIVERABLE_PATHS || "[]"));
  } catch { return []; }
}

// Store the follow-up and its fingerprint together in Pi's session branch. A new
// CLI process resuming this session observes the same allowance as the first.
export function truncationCheckpoint(workdir: string, readTargets = declaredPaths, inspect = fileDigests) {
  return async (event: TurnEndEvent, ctx: ExtensionContext) => {
    const msg = event.message;
    if (ctx.model?.id !== "glm-5.4" || msg.role !== "assistant" || msg.stopReason !== "length") return;
    if (event.toolResults.some(result => !result.isError)) return;
    let paths = await readTargets(workdir);
    if (!paths.length) return;
    let digests = await inspect(paths, workdir);
    if (digests) {
      paths = paths.filter((_, i) => digests![i] !== "unsafe" && digests![i] !== "unavailable");
      digests = digests.filter(d => d !== "unsafe" && d !== "unavailable");
      if (!paths.length) return;
    }
    const hasReply = msg.content.some(part => part.type === "text" && part.text.trim());
    if (hasReply && (!digests || digests.every(d => d !== null))) return;
    const branch = ctx.sessionManager.getBranch();
    const i = branch.findLastIndex(e => e.type === "custom_message" && e.customType === checkpointType);
    const previous = branch[i];
    if (i >= 0 && !branch.slice(i + 1).some(e => e.type === "message" && e.message.role === "toolResult" && !e.message.isError)) {
      // Pi may schedule another turn after rejecting a partial tool call. Stop
      // this invocation and let the independent deliverable checker take over.
      ctx.abort();
      return;
    }
    if (previous?.type === "custom_message") {
      const last = previous.details as {paths?: string[]; digests?: Digests} | undefined;
      if (!last?.digests || JSON.stringify(last.paths) !== JSON.stringify(paths) ||
          !digests?.some((digest, index) => digest !== null && digest !== last.digests![index])) {
        ctx.abort();
        return;
      }
    }
    const target = paths[digests?.findIndex(d => d === null) ?? -1] || paths[0];
    return {
      entries: [{type: "custom_message" as const, customType: checkpointType, display: false,
        content: "Your previous response reached its output limit. Make one small, complete tool call now toward the declared output " +
          JSON.stringify(target) + ". Use the evidence already collected. Write a runnable increment or a supported calculation with the appropriate tool, preserving existing work. Reopen the file before claiming completion.",
        details: {paths, digests}}],
      continue: true,
    };
  };
}

export default function register(pi: ExtensionAPI) {
  pi.on("tool_result", firstWriteCheckpoint(process.env.TASK_WORKDIR ?? "/"));
  if (process.env.PLE_GLM_RECOVERY === "1") {
    pi.on("turn_end", truncationCheckpoint(process.env.TASK_WORKDIR ?? "/"));
  }
}
