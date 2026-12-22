#!/usr/bin/env python3
"""scripts/pi_extension.mjs and scripts/opencode_plugin.mjs under Node, with the agent stood in. The events are those
that pi 1.10 and OpenCode 2.3 really send (and the older hooks of OpenCode 1.x). What they must do: block a destructive
command, let others run, save what the human types, give the whole state back after a compaction and remind an agent
that works on without a check. Outside a sci repository, or without a working Python, they do nothing."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
SCI = SCRIPTS / "sci.py"
PY = sys.executable
NODE = shutil.which("node")

COMMON = r'''
import { execFileSync } from "node:child_process";
const [dir, python] = [process.argv[2], JSON.parse(process.argv[3])];
const run = (...args) => execFileSync(%(py)s, [%(sci)s, ...args], { cwd: dir, encoding: "utf8" });
const blocked = async (fn) => { try { await fn(); return ""; } catch (e) { return String(e.message); } };
const out = {};
'''

PI = r'''
import sci from %(pi)s;
const on = {};
const sent = [];
const old = { type: "message", timestamp: "2026-01-02T03:04:05Z", message: { role: "user", content: [{ type: "text", text: "Earlier: keep old/ as it is" }] } };
const ctx = { cwd: dir, sessionManager: { getBranch: () => [old, { type: "compaction" }] } };
sci(python)({ on: (name, fn) => { on[name] = (e) => fn(e, ctx); }, sendMessage: (m, o) => sent.push([m, o]) });
await on.session_start({ reason: "resume" });
await on.input({ text: "Ship the parser. Never touch docs/.", source: "interactive" });
await on.input({ text: "text of another extension", source: "extension" });
out.before = await on.before_agent_start({});
const bash = (command) => on.tool_call({ toolName: "bash", input: { command } });
const result = (command) => on.tool_result({ toolName: "bash", input: { command }, content: [{ type: "text", text: "x" }] });
if (process.argv[4]) { run("init", "--objective", "Parser"); await result("python3 sci.py init --objective Parser"); }
out.reset = await bash("git reset --hard");
out.status = await bash("git status");
out.read = await on.tool_call({ toolName: "read", input: { path: "a.txt" } });
await on.input({ text: "Also: no new dependencies", source: "interactive" });
await on.session_compact({ reason: "threshold" });
out.sent = sent;
await on.session_start({ reason: "startup" });
out.brief = await on.before_agent_start({});
out.again = await on.before_agent_start({});
out.lines = [];
for (let i = 1; i <= 80; i++) { const r = await result("ls"); if (r) out.lines.push([i, r.content]); }
console.log(JSON.stringify(out));
'''

# An agent that works on without a check, stops too early, and loses its connection.
UNATTENDED = r'''
import sci from %(pi)s;
import { readFileSync, writeFileSync } from "node:fs";
const real = globalThis.setTimeout;
const timers = [];
globalThis.setTimeout = (fn, ms) => (ms < 60000 ? real(fn, ms) : (timers.push([fn, ms / 60000]), { unref() {} }));
const on = {};
const sent = [];
let end = "stop";
const ctx = { cwd: dir, mode: "tui", ui: { notify: () => {} }, isIdle: () => true,
              sessionManager: { getBranch: () => [{ type: "message", message: { role: "assistant", stopReason: end } }] } };
sci(python)({ on: (name, fn) => { on[name] = (e) => fn(e, ctx); }, sendMessage: (m, o) => sent.push([m, o]) });
run("init", "--objective", "Parser", "--test-cmd", "true");
run("task", "add", "parser", "--verify", "false", "--scope", "src");
out.off = await on.agent_before_settle({ entries: [] });
run("config", "set", "autopilot", "true");
run("task", "start");
out.go = [];
for (let i = 0; i < 3; i++) out.go.push(await on.agent_before_settle({ entries: ["other"] }));
end = "error";
out.error = await on.agent_before_settle({ entries: [] });
out.tries = [];
for (let i = 0; i < 14; i++) {
  await on.agent_settled({ aborted: false });
  const next = timers.pop();
  if (next) { out.tries.push(next[1]); next[0](); }
}
await on.agent_settled({ aborted: true });
out.sent = sent.length;
out.last = sent.at(-1);
const file = dir + "/.git/sci-backup/state.json";
writeFileSync(file, readFileSync(file, "utf8").replace(/"(started|created)": "20/g, '"$1": "19'));
writeFileSync(dir + "/parser.py", "x = 1\n");
out.lines = [];
for (let i = 1; i <= 100; i++) {
  const command = i === 50 ? ".sci/sci check" : "ls";
  const r = await on.tool_result({ toolName: "bash", input: { command }, content: [{ type: "text", text: "x" }] });
  if (r) out.lines.push([i, r.content[1].text]);
}
console.log(JSON.stringify(out));
'''

OPENCODE = r'''
import sci from %(opencode)s;
const plugin = sci(python);
out.id = plugin.id;
const v2 = {};
await plugin.setup({
  location: { directory: dir },
  tool: { hook: async (name, fn) => { v2[name] = fn; } },
  session: { hook: async (name, fn) => { v2[name] = fn; }, get: async ({ sessionID }) => ({ parentID: sessionID === "sub" ? "s" : undefined }) },
});
const v1 = await plugin.server({ directory: dir, client: { session: { get: async () => ({ data: {} }) } } });
const user = (id, text) => ({ id, role: "user", content: [{ type: "text", text }] });
const request = async (messages, sessionID = "s") => { const e = { sessionID, system: [], messages }; await v2.context(e); return [e.messages.map((m) => m.content[0].text), e.system]; };
await v2.prompt({ sessionID: "s", prompt: { text: "Ship the parser. Never touch docs/." } });
await v2.prompt({ sessionID: "sub", prompt: { text: "a prompt of the main agent" } });
if (process.argv[4]) { run("init", "--objective", "Parser"); }
await v2["execute.after"]({ sessionID: "s", tool: "shell", input: { command: "python3 sci.py init" }, result: { content: [] } });
const shell = (command) => blocked(() => v2["execute.before"]({ sessionID: "s", tool: "shell", input: { command } }));
out.reset = await shell("git reset --hard");
out.status = await shell("git status");
out.read = await blocked(() => v2["execute.before"]({ sessionID: "s", tool: "read", input: { filePath: "a.txt" } }));
const tool = (text) => ({ role: "tool", content: [{ type: "text", text }] });
const asst = (id) => ({ id, role: "assistant", content: [{ type: "text", text: "call" }] });
out.first = await request([user("m1", "go")]);
out.second = await request([user("m1", "go"), asst("m2"), tool("r1")]);
await v2.compaction({ sessionID: "s" });
out.compacted = await request([user("m9", "summary"), asst("m10"), tool("r9")]);
out.later = await request([user("m9", "summary"), asst("m10"), tool("r9"), asst("m11"), tool("r10")]);
out.gone = await request([user("m20", "other")]);
out.sub = await request([user("m1", "go")], "sub");
out.lines = [];
for (let i = 1; i <= 80; i++) {
  const e = { sessionID: "n", tool: "shell", input: { command: "ls" }, result: { content: [] } };
  await v2["execute.after"](e);
  if (e.result.content.length) out.lines.push([i, e.result.content]);
}
out.v1_stash = await blocked(() => v1["tool.execute.before"]({ sessionID: "o", tool: "bash" }, { args: { command: "git stash" } }));
out.v1_ls = await blocked(() => v1["tool.execute.before"]({ sessionID: "o", tool: "bash" }, { args: { command: "ls" } }));
await v1["chat.message"]({ sessionID: "o" }, { parts: [{ type: "text", text: "Use tabs" }, { type: "text", text: "a file", synthetic: true }] });
const system = async () => { const o = { system: [] }; await v1["experimental.chat.system.transform"]({ sessionID: "o" }, o); return o.system; };
out.v1_system = [await system(), await system()];
await v1["experimental.session.compacting"]({ sessionID: "o" }, {});
out.v1_after = await system();
console.log(JSON.stringify(out));
'''


@unittest.skipUnless(NODE, "node not installed")
class TestPlugins(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sci-plugins-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)

    def play(self, script, sci=True, python=(PY,)):
        d = self.tmp / ("repo%d" % len(list(self.tmp.iterdir())))
        d.mkdir()
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@example.com", PYTHONDONTWRITEBYTECODE="1")
        (d / "a.txt").write_text("a\n", encoding="utf-8")
        for args in (["init", "-q"], ["config", "commit.gpgsign", "false"], ["add", "-A"], ["commit", "-q", "-m", "a"]):
            subprocess.run(["git"] + args, cwd=str(d), check=True, env=env)
        names = {"py": json.dumps(PY), "sci": json.dumps(str(SCI)), "pi": json.dumps((SCRIPTS / "pi_extension.mjs").as_uri()),
                 "opencode": json.dumps((SCRIPTS / "opencode_plugin.mjs").as_uri())}
        head, _, body = script.strip().partition("\n")
        harness = self.tmp / "harness.mjs"
        harness.write_text("\n".join([head % names, COMMON % names, body]), encoding="utf-8")
        p = subprocess.run([NODE, str(harness), str(d), json.dumps(list(python))] + ["1"] * sci, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, encoding="utf-8", errors="replace", timeout=120, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout.strip().splitlines()[-1]), d

    def requests(self, d):
        p = subprocess.run([PY, str(SCI), "request"], cwd=str(d), stdout=subprocess.PIPE, encoding="utf-8")
        return [ln.split("] ", 1)[1] for ln in p.stdout.splitlines()]

    def test_pi(self):
        out, d = self.play(PI)
        self.assertNotIn("before", out)  # no plan yet
        self.assertTrue(out["reset"]["block"])
        self.assertIn("git reset --hard", out["reset"]["reason"])
        self.assertNotIn("status", out)
        self.assertNotIn("read", out)
        self.assertEqual(self.requests(d), ["Earlier: keep old/ as it is", "Ship the parser. Never touch docs/.",
                                            "Also: no new dependencies"])
        [[message, options]] = out["sent"]
        self.assertEqual(options, {"deliverAs": "steer"})
        for text in ("was just summarized", "OBJECTIVE: Parser", '"Ship the parser. Never touch docs/."', "NEXT: "):
            self.assertIn(text, message["content"])
        self.assertIn("Long-horizon harness active", out["brief"]["message"]["content"])
        self.assertNotIn("again", out)
        self.assertEqual(out["lines"], [])  # no file changed

    def test_an_unattended_agent_in_pi(self):
        out, _ = self.play(UNATTENDED)
        self.assertNotIn("off", out)  # only when the human wants it
        for go in out["go"][:2]:
            self.assertTrue(go["continue"])
            self.assertEqual((go["entries"][0], go["entries"][1]["type"]), ("other", "custom_message"))
            self.assertIn("[sci autopilot] The objective is not finished. NEXT: ", go["entries"][1]["content"])
        self.assertIsNone(out["go"][2])  # it stopped twice without progress
        self.assertNotIn("error", out)
        self.assertEqual(out["tries"], [1, 5, 15, 30] + [60] * 8)
        self.assertEqual((out["sent"], out["last"][1]), (12, {"triggerTurn": True}))
        self.assertEqual([i for i, _ in out["lines"]], [40, 89])
        self.assertIn("40 tool calls and 1 changed file (parser.py) since the last check of T1", out["lines"][0][1])

    def test_opencode(self):
        out, d = self.play(OPENCODE)
        self.assertEqual((out["id"], out["status"], out["read"]), ("sci", "", ""))
        self.assertIn("`git reset --hard` can destroy", out["reset"])
        self.assertEqual(self.requests(d), ["Ship the parser. Never touch docs/.", "Use tabs"])
        self.assertEqual(out["first"][0][0], "go")
        self.assertIn("Long-horizon harness active", out["first"][0][1])
        self.assertEqual(out["second"][0], out["first"][0] + ["call", "r1"])  # the same start: the provider's cache holds
        texts = out["compacted"][0]
        self.assertEqual((texts[:3], len(texts)), (["summary", "call", "r9"], 4))
        self.assertIn("was just summarized", texts[3])
        self.assertIn('"Ship the parser. Never touch docs/."', texts[3])
        self.assertEqual(out["later"][0], texts + ["call", "r10"])
        self.assertEqual((out["gone"][0], out["sub"][0]), (["other"], ["go"]))  # a subagent does not run the plan
        for k in ("first", "compacted", "later"):
            self.assertEqual(out[k][1], [])  # nothing in the system prompt
        self.assertEqual(out["lines"], [])
        self.assertIn("git stash", out["v1_stash"])
        self.assertEqual(out["v1_ls"], "")
        self.assertEqual(out["v1_system"][0], out["v1_system"][1])
        self.assertIn("Long-horizon harness active", out["v1_system"][0][0])
        self.assertIn("was just summarized", out["v1_after"][0])

    def test_outside_a_sci_repository_and_without_python_they_do_nothing(self):
        for script in (PI, OPENCODE):
            for how in ({"sci": False}, {"python": [str(self.tmp / "no-such-python")]}):
                out, d = self.play(script, **how)
                self.assertFalse(out.get("reset"))
                self.assertFalse(out.get("sent"))
                self.assertEqual(out.get("compacted", [["summary", "call", "r9"]])[0], ["summary", "call", "r9"])
                self.assertEqual(out["lines"], [])
                self.assertEqual((d / ".git" / "sci-backup" / "requests.jsonl").exists(), False)


if __name__ == "__main__":
    unittest.main()
