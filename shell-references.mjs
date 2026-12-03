import {createHash} from "node:crypto";
import {mkdir, writeFile, readFile} from "node:fs/promises";
import {join} from "node:path";

const bytes = text => Buffer.byteLength(text, "utf8");
const linesOf = text => text.match(/[^\n]*\n|[^\n]+$/g) ?? [];

// Keep only text that actually fitted in the tool response. Pi can truncate
// large results independently, so such results cannot establish prior evidence.
export class ShellReferences {
  constructor(sessionDir) {
    this.dir = join(sessionDir, "shell-evidence");
    this.paths = new Set();
    this.history = [];
    this.historyBytes = 0;
  }

  remember(lines) {
    const size = lines.reduce((n, line) => n + bytes(line), 0);
    if (!size || size > 42000 || lines.length > 1800) return;
    this.history.push({lines, size});
    this.historyBytes += size;
    while (this.historyBytes > 1100000 || this.history.length > 90) {
      this.historyBytes -= this.history.shift().size;
    }
  }

  rememberVisible(parts, result) {
    if (bytes(result) > 42000 || linesOf(result).length > 1800) return;
    for (const part of parts) this.remember(part);
  }

  async summarize(text) {
    const lines = linesOf(text);
    if (lines.length > 5000 || bytes(text) < 850) {
      this.remember(lines);
      return text;
    }
    const starts = new Map();
    // A small per-line cap bounds repeated boilerplate, e.g. blank table cells.
    for (const record of this.history.slice().reverse()) {
      record.lines.forEach((line, i) => {
        if (line.length < 12) return;
        const loc = starts.get(line) ?? [];
        if (loc.length < 4) {
          loc.push([record.lines, i]);
          starts.set(line, loc);
        }
      });
    }
    const result = [], visible = [];
    let from = 0;
    for (let i = 0; i < lines.length;) {
      let match = 0;
      for (const [other, k] of starts.get(lines[i]) ?? []) {
        let n = 1;
        while (i+n < lines.length && k+n < other.length && lines[i+n] === other[k+n]) n++;
        match = Math.max(match, n);
      }
      if (match && bytes(lines.slice(i, i+match).join("")) >= 850) {
        const newLines = lines.slice(from, i);
        visible.push(newLines);
        result.push(newLines.join(""), `[Previously returned shell text, lines ${i+1}–${i+match} of this result.]\n`);
        i += match;
        from = i;
      } else {
        i++;
      }
    }
    if (!from) { this.remember(lines); return text; }
    const tail = lines.slice(from);
    visible.push(tail);
    result.push(tail.join(""));
    const hash = createHash("sha256").update(text).digest("hex");
    const file = join(this.dir, hash + ".log");
    const preview = result.join("") + `\n[Original shell result: ${file}. Use read with offset and limit for the indicated lines.]\n`;
    if (bytes(preview) >= bytes(text)) { this.remember(lines); return text; }
    try {
      await mkdir(this.dir, {mode: 0o700, recursive: true});
      await writeFile(file, text, {mode: 0o600, flag: "wx"});
    } catch (e) {
      if (e?.code !== "EEXIST" || !this.paths.has(file)) return text;
    }
    this.paths.add(file);
    this.rememberVisible(visible, preview);
    return preview;
  }

  has(path) { return this.paths.has(path); }
  read(path) {
    if (!this.has(path)) throw new Error("Unknown shell result");
    return readFile(path);
  }
}
