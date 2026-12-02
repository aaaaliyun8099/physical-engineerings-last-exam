import type {ExtensionAPI, ToolResultEvent} from "@earendil-works/pi-coding-agent";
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
async function snapshot(paths: string[]): Promise<Signature[] | undefined> {
  if (!process.env.TASK_RELAY_URL) return;
  const quote = (s: string) => "'" + s.replaceAll("'", "'\\''") + "'";
  try {
    const response = await fetch(process.env.TASK_RELAY_URL + "/exec", {
      method: "POST", headers: {"content-type": "application/json"},
      body: JSON.stringify({command: "python3 -I -c " + quote(probe) + " " + quote(JSON.stringify(paths)), timeout_sec: 4}),
      signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) return;
    const result = await response.json();
    if (result.exit_code !== 0 || result.timed_out || result.truncated) return;
    const states = JSON.parse(result.output);
    if (Array.isArray(states) && states.length === paths.length &&
        states.every(s => s === null || (Array.isArray(s) && s.length === 3 && s.every(Number.isFinite)))) {
      return states;
    }
  } catch { /* A missing interpreter or unavailable relay leaves progress unknown. */ }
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

export default function register(pi: ExtensionAPI) {
  pi.on("tool_result", firstWriteCheckpoint(process.env.TASK_WORKDIR ?? "/"));
}
