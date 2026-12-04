import type {ExtensionAPI} from "@earendil-works/pi-coding-agent";
import {createHash} from "node:crypto";
import {readFileSync} from "node:fs";
import {readFile} from "node:fs/promises";
import {createRequire} from "node:module";
import path from "node:path";
import {Type} from "typebox";

type Sheet = {width: number; height: number; sha256: string; size: number};
type Area = {file: string; box?: number[]; label?: string};
type Block = {type: "text"; text: string} | {type: "image"; mimeType: "image/png"; data: string};
const coordinate = Type.Integer({minimum: 0, maximum: 16384});
const requirePhoton = createRequire(import.meta.url);
const maxBatchPixels = 2_200_000;
const maxBatchBytes = 6 << 20;

function safeSheet(file: string, sheet: Sheet): boolean {
  const parts = file.split("/");
  const excluded = /^(answers?|solutions?|archive|artifacts|history|previous|prior|outputs?|grader|grading|evaluator|tests|reference_solutions?|results|trajectories|verifier)$/i;
  return /^(inputs?|drawings)$/i.test(parts[0]) && parts.length >= 2 &&
    parts.every(p => p && !p.startsWith(".") && !excluded.test(p)) &&
    file.length <= 512 && !/[\\\u0000-\u001f]/.test(file) && /\.png$/i.test(file) &&
    !!sheet && /^[a-f0-9]{64}$/.test(sheet.sha256) &&
    Number.isSafeInteger(sheet.size) && sheet.size >= 33 && sheet.size <= (8 << 20) &&
    [sheet.width,sheet.height].every(n => Number.isInteger(n) && n >= 1 && n <= 16384) &&
    sheet.width * sheet.height <= 24_000_000;
}

export function registerDrawingRegions(pi: ExtensionAPI) {
  const index = process.env.PLE_DRAWING_REGIONS_INDEX;
  if (!index) return;
  let sheets: Map<string,Sheet>;
  try {
    const raw = readFileSync(index,"utf8");
    if (raw.length > 32_768) return;
    sheets = new Map(Object.entries(JSON.parse(raw) as Record<string,Sheet>).filter(([name,s]) => safeSheet(name,s)));
    if (sheets.size === 0 || sheets.size > 16) return;
  } catch { return; }

  const catalog = Array.from(sheets, ([f,s]) => `${f} ${s.width}×${s.height}`).join("; ");
  pi.registerTool({
    name: "inspect_drawing_regions",
    label: "Inspect original drawing regions",
    description: "Read up to four original PNG drawings or detail boxes in one call as real images. " +
      "Use this for the first sheet overview and batches of notes, symbols or dimensions. " +
      "Coordinates are original pixels, origin top-left, box [left,top,right,bottom] with right/bottom exclusive. " +
      "Omit box for the entire sheet. Returned dimensions disclose any downsampling. Sheets: " + catalog,
    parameters: Type.Object({
      regions: Type.Array(Type.Object({
        file: Type.String({minLength:1,maxLength:512,description:"Exact relative name in the sheet list."}),
        box: Type.Optional(Type.Tuple([coordinate,coordinate,coordinate,coordinate])),
        label: Type.Optional(Type.String({minLength:1,maxLength:80})),
      }), {minItems:1,maxItems:4}),
      max_side: Type.Optional(Type.Integer({minimum:64,maximum:1400,description:"Maximum returned image side in pixels. Default 1200; source pixels are never enlarged."})),
    }),
    async execute(_id,args) {
      const regions: Area[] = args.regions;
      if (!Array.isArray(regions) || regions.length < 1 || regions.length > 4) throw new Error("Request one to four regions.");
      const maxSide = args.max_side ?? 1200;
      if (!Number.isInteger(maxSide) || maxSide < 64 || maxSide > 1400) throw new Error("max_side must be between 64 and 1400 pixels.");
      const requests = regions.map(({file,box,label}, pos) => {
        const sheet = sheets.get(file);
        if (!sheet) throw new Error("Choose a file listed in this task's original drawing catalog.");
        const rect = box ?? [0,0,sheet.width,sheet.height];
        if (!Array.isArray(rect) || rect.length !== 4 || !rect.every(Number.isSafeInteger) ||
            rect[0] < 0 || rect[1] < 0 || rect[2] > sheet.width || rect[3] > sheet.height ||
            rect[0] >= rect[2] || rect[1] >= rect[3]) {
          throw new Error(`Invalid box for ${file}. Use 0 ≤ left < right ≤ ${sheet.width} and 0 ≤ top < bottom ≤ ${sheet.height}.`);
        }
        if (label !== undefined && (typeof label !== "string" || !label.trim() || label.length > 80 || /[\u0000-\u001f]/.test(label))) throw new Error("A label must have 1–80 printable characters.");
        const w = rect[2]-rect[0], h = rect[3]-rect[1];
        const ratio = Math.min(1,maxSide/Math.max(w,h),Math.sqrt(maxBatchPixels/(regions.length*w*h)));
        return {file,sheet,rect,pos,label, width: Math.max(1,Math.floor(w*ratio)), height: Math.max(1,Math.floor(h*ratio))};
      });
      // Photon is a pinned dependency of the installed Pi distribution on the serve side.
      const photon: typeof import("@silvia-odwyer/photon-node") = requirePhoton("@silvia-odwyer/photon-node");
      const blocks: Block[][] = new Array(regions.length);
      let bytes = 0;
      for (const file of new Set(requests.map(r => r.file))) {
        const sheet = sheets.get(file)!;
        const raw = await readFile(path.join(path.dirname(index),sheet.sha256+".png"));
        if (raw.length !== sheet.size || createHash("sha256").update(raw).digest("hex") !== sheet.sha256) {
          throw new Error("The cached original failed its source fingerprint check.");
        }
        const image = photon.PhotonImage.new_from_byteslice(raw);
        try {
          if (image.get_width() !== sheet.width || image.get_height() !== sheet.height) throw new Error("The decoded dimensions differ from the original drawing manifest.");
          for (const r of requests.filter(item => item.file === file)) {
            const [left,top,right,bottom] = r.rect;
            const section = photon.crop(image,left,top,right,bottom);
            try {
              const resized = r.width === right-left && r.height === bottom-top ? null :
                photon.resize(section,r.width,r.height,photon.SamplingFilter.Lanczos3);
              let data: Buffer;
              try {
                data = Buffer.from((resized ?? section).get_bytes());
              } finally { resized?.free(); }
              bytes += data.length;
              if (bytes > maxBatchBytes) throw new Error("The image batch exceeds 6 MiB. Request smaller boxes or a lower max_side.");
              const caption = (r.label ? r.label+" — " : "")+r.file+
                ` | original ${sheet.width}×${sheet.height} px | box [${r.rect.join(",")}] (right/bottom exclusive) | returned ${r.width}×${r.height} px | original SHA-256 ${sheet.sha256}`;
              blocks[r.pos] = [{type:"text",text:caption},{type:"image",mimeType:"image/png",data:data.toString("base64")}];
            } finally { section.free(); }
          }
        } finally { image.free(); }
      }
      return {content:blocks.flat(),details:{regions:requests.map(r => ({
        file:r.file,label:r.label,source_sha256:r.sheet.sha256,source_size:[r.sheet.width,r.sheet.height],
        source_box:r.rect,returned_size:[r.width,r.height],
      }))}};
    },
  });
}
