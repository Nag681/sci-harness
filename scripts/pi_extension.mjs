// The sci hooks for pi (https://pi.dev): an extension.
//
//   after a compaction      the whole state of the work, as `.sci/sci resume` prints it, is the next thing the model
//                           reads. Nobody has to remember to look it up.
//   what the human types    is saved word for word; `resume` shows it from then on
//   before a shell command  a destructive git command (or deleting .sci/) is refused, with the reason
//   every 40 tool calls     one line, only if files changed without a check or without an active task
//
// install.py --hooks writes ~/.pi/agent/extensions/sci.js, which imports this file and passes the Python to run.
import { client } from "./hook_client.mjs";

const typed = (entry) => {
  const m = entry && entry.type === "message" ? entry.message : null;
  if (!m || m.role !== "user") return null;
  const text = Array.isArray(m.content)
    ? m.content.filter((c) => c && c.type === "text").map((c) => c.text).join("\n")
    : m.content;
  const t = new Date(entry.timestamp || m.timestamp || Date.now());
  return typeof text === "string" && text.trim() ? { text, t: t.toISOString().slice(0, 19) + "Z" } : null;
};

export default function sci(python) {
  return function (pi) {
    let cwd = process.cwd();
    let unread = ""; // a briefing for the next run
    const hook = client(python, () => cwd);
    const message = (content) => ({ customType: "sci", content, display: true });
    const on = (event, fn) =>
      pi.on(event, async (e, ctx) => {
        try {
          cwd = (ctx && ctx.cwd) || cwd;
          return await fn(e, ctx);
        } catch {
          return undefined; // in pi, an error in a tool_call handler would block the tool
        }
      });

    on("session_start", async (_event, ctx) => {
      hook.earlier(ctx.sessionManager.getBranch().map(typed).filter(Boolean)); // none in a new session
      unread = await hook.brief();
    });

    on("input", async (event) => {
      if (event.source !== "extension") await hook.prompt(event.text);
    });

    on("before_agent_start", async () => {
      const content = unread;
      unread = "";
      return content ? { message: message(content) } : undefined;
    });

    on("session_compact", async () => {
      const content = await hook.compacted();
      if (!content) return;
      unread = "";
      pi.sendMessage(message(content), { deliverAs: "steer" });
    });

    on("tool_call", async (event) => {
      const reason = await hook.refusal(event.input && event.input.command);
      return reason ? { block: true, reason } : undefined;
    });

    on("tool_result", async (event) => {
      const line = await hook.called(event.input && event.input.command);
      return line ? { content: [...(event.content || []), { type: "text", text: line }] } : undefined;
    });
  };
}
