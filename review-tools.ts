import type {ExtensionAPI} from "@earendil-works/pi-coding-agent";
import {writeFile} from "node:fs/promises";
import {Type} from "typebox";

const names = Type.Array(Type.String({minLength: 1}));
const counts = Type.Record(Type.String(), Type.Integer({minimum: 0}));
const workbooks = Type.Record(Type.String(), names, {
  description: "ZIP workbook member paths and their explicitly required worksheet names",
});
const file = Type.Object({
  path: Type.String({minLength: 1, description: "Required task-side output path"}),
  members: Type.Optional(names),
  workbooks: Type.Optional(workbooks),
  sheets: Type.Optional(names),
  ifc_counts: Type.Optional(counts),
  generates: Type.Optional(Type.Object({
    name: Type.String({description: "Output basename passed as argv[1] to the required Python generator"}),
    workbooks: Type.Optional(workbooks),
    ifc_counts: Type.Optional(counts),
  })),
});

export default function registerReview(pi: ExtensionAPI) {
  pi.registerTool({
    name: "declare_deliverables",
    label: "Declare deliverables",
    description: "Record all requested output files once after reading the brief. Specify only ZIP members, worksheet names, or exact IFC entity counts explicitly required. An empty list is valid for an MCP-only task.",
    parameters: Type.Object({files: Type.Array(file)}),
    async execute(_id, contract) {
      // This file lives in the per-session serve scratch directory, outside the
      // deliverables. Exclusive creation freezes the targets through repair.
      const path = process.env.PLE_CONTRACT_FILE;
      if (!path) throw new Error("No active review session");
      await writeFile(path, JSON.stringify(contract), {flag: "wx", mode: 0o600});
      return {content: [{type: "text", text: "Recorded the outputs to reopen after you finish."}], details: {}};
    },
  });
}
