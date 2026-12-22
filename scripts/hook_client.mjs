// What the sci plugins for pi (pi_extension.mjs) and OpenCode (opencode_plugin.mjs) share: they ask scripts/sci_hook.py
// the questions that the hook commands of the other agents ask it, and count tool calls for the reminder.
//
// Everything fails open: when Python or the hook is missing, slow or broken, nothing is blocked and nothing is added.
// Outside repositories with an active .sci/ nothing happens at all.
import { spawn } from "node:child_process";
import { statSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HOOK = join(dirname(fileURLToPath(import.meta.url)), "sci_hook.py");
const TIMEOUT_MS = 10000;
/** Tool calls without a sci check after which the hook looks whether files changed. */
const NUDGE_EVERY = 40;

const parse = (text) => {
  try {
    const v = JSON.parse(String(text || "").trim().split("\n").pop() || "null");
    return v && typeof v === "object" ? v : {};
  } catch {
    return {};
  }
};

const exists = (path) => {
  try {
    statSync(path);
    return true;
  } catch {
    return false;
  }
};

/** Whether the repository around `dir` has a sci plan. */
export function active(dir) {
  for (let d = dir; d; ) {
    if (exists(join(d, ".sci", "state.json"))) return true;
    const up = dirname(d);
    if (up === d || exists(join(d, ".git"))) return false; // the repository root holds no .sci/
    d = up;
  }
  return false;
}

/** The hook's answer to `mode`, or {}. */
export function ask(python, mode, payload) {
  return new Promise((done) => {
    let out = "";
    let child;
    try {
      child = spawn(python[0], [...python.slice(1), HOOK, mode], {
        windowsHide: true, // OpenCode 2.x runs plugins in a background service: else each hook opens a console window
        stdio: ["pipe", "pipe", "ignore"],
        env: { ...process.env, PYTHONUTF8: "1" },
      });
    } catch {
      done({});
      return;
    }
    const timer = setTimeout(() => {
      try {
        child.kill();
      } catch {
        /* gone */
      }
      done({});
    }, TIMEOUT_MS);
    child.stdout.setEncoding("utf8");
    child.stdout.on("data", (d) => (out += d));
    child.on("error", () => {
      clearTimeout(timer);
      done({});
    });
    child.on("close", () => {
      clearTimeout(timer);
      done(parse(out));
    });
    child.stdin.on("error", () => {});
    child.stdin.end(JSON.stringify(payload));
  });
}

const text = (v) => (typeof v === "string" ? v : "");

/** The questions of one session, whose working directory `cwd()` returns. */
export function client(python, cwd) {
  const py = Array.isArray(python) && python.length ? python : [process.platform === "win32" ? "python" : "python3"];
  const before = []; // what the human typed before the repository had a plan: the request that started it all
  let calls = 0;

  async function savePrompts(prompts) {
    await ask(py, "js-prompts", { cwd: cwd(), before: before.splice(0), prompts });
  }

  return {
    /** What the human just typed. */
    async prompt(message) {
      const p = { text: text(message), t: new Date().toISOString().slice(0, 19) + "Z" };
      if (!p.text.trim()) return;
      if (active(cwd())) await savePrompts([p]);
      else before.push(p);
    },

    /** Earlier messages of a session that was opened again; saved only when none of its messages is yet. */
    earlier(prompts) {
      before.unshift(...prompts);
    },

    /** The whole state, for an agent whose context was just summarized; "" outside a sci repository. */
    async compacted() {
      if (!active(cwd())) return "";
      if (before.length) await savePrompts([]);
      return text((await ask(py, "js-compacted", { cwd: cwd() })).text);
    },

    /** The short version, for a new session. */
    async brief() {
      return active(cwd()) ? text((await ask(py, "js-brief", { cwd: cwd() })).text) : "";
    },

    /** Why the shell command must not run, or "". Python is asked only about commands that could be meant. */
    async refusal(command) {
      if (!/git|sci/i.test(text(command)) || !active(cwd())) return "";
      return text((await ask(py, "js-pre-tool", { cwd: cwd(), tool_input: { command } })).deny);
    },

    /** With autopilot on and tasks open: what to tell an agent that is about to stop (`failed`: because a request to
     *  the model failed), else "". */
    async stopping(failed = false) {
      return active(cwd()) ? text((await ask(py, "js-stop", { cwd: cwd(), failed })).text) : "";
    },

    /** Count a finished tool call; now and then a reminder to add to its result, else "". */
    async called(command) {
      if (/\bsci(?:\.py|\.cmd)?["']?\s/.test(text(command))) {
        if (before.length && active(cwd())) await savePrompts([]);
        if (/\b(?:check|verify|done|init)\b/.test(command)) calls = 0;
      }
      calls += 1;
      if (calls % NUDGE_EVERY || !active(cwd())) return "";
      return text((await ask(py, "js-nudge", { cwd: cwd(), calls })).text);
    },
  };
}
