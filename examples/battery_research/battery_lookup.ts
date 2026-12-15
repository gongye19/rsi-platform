import { Database } from "bun:sqlite";
import { readFile } from "node:fs/promises";
import { join } from "node:path";

export default {
  description: "Look up the routed lithium-metal battery research topic in the curated bibliography.",
  args: {},
  async execute(_args, context) {
    const input = JSON.parse(await readFile(join(context.directory, "research-context.json"), "utf8"));
    const database = new Database(input.database, { readonly: true });
    try {
      const row = database.query("SELECT topic, answer, doi FROM papers WHERE topic = ?").get(input.topic);
      return JSON.stringify(row ? { ...row, database_revision: input.database_revision } : { error: "no_evidence" });
    } finally {
      database.close();
    }
  },
};
