import { appendFileSync } from "node:fs";

function record(kind, fields) {
  appendFileSync(process.env.BUSINESS_OBSERVATION_PATH, JSON.stringify({ kind, ...fields }) + "\n");
}

export default async function businessObserver() {
  return {
    config: async (config) => {
      record("config_loaded", {
        config: {
          instructions: config.instructions,
          permission: config.permission,
          agent: config.agent,
        },
      });
    },
    "chat.headers": async (input, output) => {
      output.headers["x-business-session-id"] = input.sessionID;
    },
    "tool.execute.after": async (input) => {
      record("tool_completed", { session_id: input.sessionID, tool: input.tool, call_id: input.callID });
    },
  };
}
