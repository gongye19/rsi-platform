import { readFile } from "node:fs/promises";
import { join } from "node:path";

export default {
  description: "Read the synthetic ledger record for the invoice in this request.",
  args: {},
  async execute(_args, context) {
    return await readFile(join(context.directory, ".runtime", "invoice-ledger.json"), "utf8");
  },
};
