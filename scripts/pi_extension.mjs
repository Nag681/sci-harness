// The sci hooks for pi (https://pi.dev): an extension.
//
//   after a compaction      the whole state of the work, as `.sci/sci resume` prints it, is the next thing the model
//                           reads. Nobody has to remember to look it up.
//   what the human types    is saved word for word; `resume` shows it from then on
//   before a shell command  a destructive git command (or deleting .sci/) is refused, with the reason
//   every 40 tool calls     one line, only if files changed without a check or without an active task
//   before it stops         with `.sci/sci config set autopilot true`: it goes on while tasks are open, and tries again
//                           after a failed request (a lost connection, a usage limit), with growing pauses
//
// install.py --hooks writes ~/.pi/agent/extensions/sci.js, which imports this file and passes the Python to run.
import { client } from "./hook_client.mjs";

/** Minutes until each new try after a failed request: about ten hours in all, enough for most usage limits. */
const PAUSES = [1, 5, 15, 30, 60, 60, 60, 60, 60, 60, 60, 60];

const typed = (entry) => {
  const m = entry && entry.type === "message" ? entry.message : null;
  if (!m || m.role !== "user") return null;
  const text = Array.isArray(m.content)
    ? m.content.filter((c) => c && c.type === "text").map((c) => c.text).join("\n")
    : m.content;
  const t = new Date(entry.timestamp || m.timestamp || Date.now());
  return typeof text === "string" && text.trim() ? { text, t: t.toISOString().slice(0, 19) + "Z" } : null;
};

/** Whether the last request to the model failed. */
const requestFailed = (ctx) => {
  const last = ctx.sessionManager.getBranch().findLast((e) => e.type === "message");
  return Boolean(last && last.message.role === "assistant" && last.message.stopReason === "error");
};

export default function sci(python) {
  return function (pi) {
    let cwd = process.cwd();
    let unread = ""; // a briefing for the next run
    let failures = 0; // failed requests in a row
    let timer;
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
      clearTimeout(timer);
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

    on("agent_before_settle", async (event, ctx) => {
      const content = requestFailed(ctx) ? "" : await hook.stopping();
      if (!content) return undefined;
      return { entries: [...(event.entries || []), { type: "custom_message", ...message(content) }], continue: true };
    });

    on("agent_settled", async (event, ctx) => {
      const failed = !event.aborted && requestFailed(ctx);
      if (!failed) failures = 0;
      if (!failed || failures >= PAUSES.length || !(ctx.mode === "tui" || ctx.mode === "rpc")) return;
      const content = await hook.stopping(true);
      if (!content) return;
      const minutes = PAUSES[failures++];
      ctx.ui.notify(`sci autopilot: the request failed; trying again in ${minutes} min (type anything to cancel)`, "info");
      timer = setTimeout(() => {
        if (ctx.isIdle()) pi.sendMessage(message(content), { triggerTurn: true });
      }, minutes * 60000);
      timer.unref();
    });

    on("session_shutdown", async () => clearTimeout(timer));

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
