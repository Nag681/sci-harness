// The sci hooks for OpenCode: a plugin. OpenCode has no hook commands, its plugins are modules whose functions it calls.
//
//   after a compaction      the whole state of the work, as `.sci/sci resume` prints it, is the next thing the model
//                           reads; at the start of a session, a short version
//   what the human types    is saved word for word; `resume` shows it from then on
//   before a shell command  a destructive git command (or deleting .sci/) is refused, with the reason
//   every 40 tool calls     one line, only if files changed without a check or without an active task
//   before it stops         with `.sci/sci config set autopilot true` (2.x): it goes on while tasks are open
//
// These texts join the conversation where they arise. Text that changes does not belong in the system prompt: it comes
// first, so every change makes the provider read the whole conversation again instead of using its cache.
//
// install.py --hooks writes ~/.config/opencode/plugins/sci.js, which imports this file and passes the Python to run.
// The default export serves both OpenCode generations: 1.x calls `server`, 2.x calls `setup`.
import { client } from "./hook_client.mjs";

export default function sci(python) {
  /** One client per session of the working directory `dir`, made by `child(id)` (true: a subagent's session). */
  function sessions(dir, child) {
    const all = new Map();
    return async (id) => {
      let s = all.get(id);
      if (!s) {
        s = { hook: client(python, () => dir), due: "brief", child: false };
        all.set(id, s);
        try {
          s.child = Boolean(await child(id)); // its prompts are the main agent's, and the plan is not its job
        } catch {
          /* not known */
        }
      }
      return s;
    };
  }

  /** The text that is due before the next model request of session `s`, or "". */
  async function due(s) {
    const kind = s.due;
    s.due = "";
    return kind && !s.child ? s.hook[kind]() : "";
  }

  return {
    id: "sci",

    // OpenCode 1.x: a hook can only add to the system prompt. So the text stays the same until the next compaction,
    // which empties the cache anyway.
    async server(input) {
      const dir = (input && input.directory) || process.cwd();
      const of = sessions(dir, async (id) => (await input.client.session.get({ path: { id } })).data.parentID);
      const command = (args) => (args && typeof args === "object" ? args.command ?? args.cmd : "");
      return {
        "chat.message": async (call, output) => {
          const s = await of(call && call.sessionID);
          const own = ((output && output.parts) || []).filter((p) => p && p.type === "text" && !p.synthetic);
          if (!s.child) await s.hook.prompt(own.map((p) => p.text).join("\n"));
        },
        "tool.execute.before": async (call, output) => {
          const why = await (await of(call && call.sessionID)).hook.refusal(command(output && output.args));
          if (why) throw new Error(why);
        },
        "tool.execute.after": async (call, output) => {
          const line = await (await of(call && call.sessionID)).hook.called(command(call && call.args));
          if (line && output && typeof output.output === "string") output.output += "\n" + line;
        },
        "experimental.session.compacting": async (call) => {
          (await of(call && call.sessionID)).due = "compacted";
        },
        "experimental.chat.system.transform": async (call, output) => {
          const s = await of(call && call.sessionID);
          s.text = (await due(s)) || s.text;
          if (s.text && output && Array.isArray(output.system)) output.system.push(s.text);
        },
      };
    },

    // OpenCode 2.x. Each hook is registered on its own, so a release without one still gets the others.
    async setup(ctx) {
      const dir = (ctx && ctx.location && ctx.location.directory) || process.cwd();
      const of = sessions(dir, async (id) => (await ctx.session.get({ sessionID: id })).parentID);
      const on = async (part, name, fn) => {
        try {
          await part.hook(name, fn);
        } catch {
          /* not in this release */
        }
      };
      await on(ctx.session, "prompt", async (event) => {
        const s = await of(event.sessionID);
        if (!s.child) await s.hook.prompt(event.prompt && event.prompt.text);
      });
      await on(ctx.session, "compaction", async (event) => {
        (await of(event.sessionID)).due = "compacted";
      });
      await on(ctx.session, "context", async (event) => {
        if (!Array.isArray(event.messages)) return;
        const s = await of(event.sessionID);
        const text = await due(s);
        // Not stored in the session: OpenCode would give a new message a turn of its own. Each request gets the text at
        // the same place instead, until a compaction removes the message it follows.
        const ms = event.messages;
        const known = ms.findLastIndex((m) => m.id); // tool results have no id of their own
        if (text) s.note = { text, after: known < 0 ? undefined : ms[known].id, gap: ms.length - known };
        if (!s.note) return;
        const at = ms.findLastIndex((m) => m.id === s.note.after);
        if (at < 0) s.note = undefined;
        else ms.splice(at + s.note.gap, 0, { role: "user", content: [{ type: "text", text: s.note.text }] });
      });
      await on(ctx.session, "experimental.idle", async (event) => {
        const s = await of(event.sessionID);
        const text = s.child ? "" : await s.hook.stopping();
        if (text) await ctx.session.synthetic({ sessionID: event.sessionID, text }); // a new message: it takes a turn
      });
      await on(ctx.tool, "execute.before", async (event) => {
        const args = event && (event.input ?? event.args);
        const why = await (await of(event.sessionID)).hook.refusal(args && (args.command ?? args.cmd));
        if (why) throw new Error(why);
      });
      await on(ctx.tool, "execute.after", async (event) => {
        const line = await (await of(event.sessionID)).hook.called(event.input && (event.input.command ?? event.input.cmd));
        const content = line && event.result && event.result.content;
        if (Array.isArray(content)) content.push({ type: "text", text: line });
      });
    },
  };
}
