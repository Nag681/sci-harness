#!/usr/bin/env python3
"""Agent-harness hooks for sci: give the agent the whole state back after a compaction, keep what the human asked for in
their own words, and block destructive git commands.

Does nothing unless the workspace repo has an initialized .sci/ (and is not paused), so it is safe to
install globally. Never fails: on any error it prints the harness's neutral answer and exits 0.

  sci_hook.py agy-session-start | agy-pre-invocation | agy-pre-tool | agy-stop      (Antigravity CLI/IDE)
  sci_hook.py claude-session-start | claude-prompt | claude-pre-tool | claude-stop  (Claude Code, Codex CLI)
  sci_hook.py gemini-session-start | gemini-before-agent | gemini-before-tool | gemini-after-agent    (Gemini CLI)
  sci_hook.py js-compacted | js-brief | js-pre-tool | js-prompts | js-nudge | js-stop    (pi and OpenCode, through
                                           scripts/pi_extension.mjs and scripts/opencode_plugin.mjs)
  sci_hook.py plain [DIR]                                                           (anything else)

The hook payload (JSON) is read from stdin when present.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCI = Path(__file__).resolve().parent / "sci.py"


def read_payload():
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        data = sys.stdin.buffer.read().decode("utf-8", "replace")  # agents send UTF-8 whatever the code page
        return json.loads(data) if data.strip() else {}
    except Exception:
        return {}


def uri_path(c):
    """Filesystem path from a path or a file:// URI (file:///C:/x on Windows, file:///home/x elsewhere)."""
    if not c.startswith("file://"):
        return c
    from urllib.parse import urlparse
    from urllib.request import url2pathname
    u = urlparse(c)
    return url2pathname(("//" + u.netloc if u.netloc else "") + u.path)


def find_root(payload, extra=None):
    cands = []
    if extra:
        cands.append(extra)
    for key in ("workspacePaths", "workspace_paths"):
        v = payload.get(key)
        if isinstance(v, list):
            cands += [x for x in v if isinstance(x, str)]
    for key in ("cwd", "workspacePath", "projectDir"):
        v = payload.get(key)
        if isinstance(v, str):
            cands.append(v)
    if not cands:  # the payload names no directory: fall back to the environment (never to another repo)
        for key in ("CLAUDE_PROJECT_DIR", "GEMINI_PROJECT_DIR"):
            if os.environ.get(key):
                cands.append(os.environ[key])
        cands.append(os.getcwd())
    for c in cands:
        p = Path(uri_path(c)).expanduser()
        for d in [p] + list(p.parents):
            if (d / ".sci" / "state.json").exists():
                return d
            if (d / ".git").exists():
                break
    return None


def own_dir(root):
    """sci's folder in the git directory, or None."""
    try:
        git = root / ".git"
        if git.is_file():  # a worktree or submodule: `gitdir: <path>`
            m = re.match(r"gitdir:\s*(.+)", git.read_text(encoding="utf-8"))
            git = root / m.group(1).strip()
        return git / "sci-backup"
    except Exception:
        return None


def own_copy(root, name):
    """sci's own copy of a state file, from the git directory. Never the one in `.sci/`: a clone or a pull can bring
    a `.sci/state.json` with any text in it, and these hooks put its text in front of the agent."""
    try:
        with open(str(own_dir(root) / name), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def load_state(root):
    return own_copy(root, "state.json")


def load_config(root):
    return own_copy(root, "config.json") or {}


def anchor(st):
    a = st.get("anchor")
    if a:
        return a
    return "[sci] Objective: %s\n[sci] NEXT: %s" % (st.get("objective", ""), st.get("next", ""))


def briefing(root, st):
    return ("[sci] Long-horizon harness active in %s. The plan and progress live in .sci/ (your memory may be "
            "summarized; trust .sci). Run `.sci/sci resume` before acting.\n%s" % (root, anchor(st)))


def after_compaction(root, st):
    """Everything `resume` prints. An agent that has just lost its context does not know what to ask for, and a small
    model seldom runs `resume` by itself."""
    try:
        p = subprocess.run([sys.executable, str(SCI), "resume"], cwd=str(root), stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8,
                           env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1"))
        text = p.stdout.decode("utf-8", "replace").strip() if p.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        text = ""
    if not text:
        return briefing(root, st)
    return ("[sci] This conversation was just summarized. Below is the state of the work in %s as .sci/ holds it; where the "
            "summary says something else, this is right.\n%s" % (root, text))


def remember(root, prompts):
    """Save what the human typed ([{"text": ..., "t": ...}]) to sci's list of their requests."""
    sys.dont_write_bytecode = True
    import sci  # here only: it takes 0.08 s, which a prompt can afford and a tool call cannot
    repo = sci.Repo(root)
    for p in prompts:
        sci.add_request(repo, p.get("text"), "hook", p.get("t"))


def requests_file(root):
    d = own_dir(root)
    return d / "requests.jsonl" if d else None


TYPED_RE = re.compile(r'"(?:type|role)":\s*"(?:user|user_message)"')


def typed_prompts(path):
    """What the human typed in a session, from its transcript (Claude Code or Codex). The first message comes before sci
    has a plan, so no hook could save it then."""
    res = []
    try:
        with open(str(path), encoding="utf-8", errors="replace") as f:
            for ln in f:
                if not TYPED_RE.search(ln):
                    continue
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                pl, origin = e.get("payload"), e.get("origin")
                if isinstance(pl, dict) and pl.get("role") == "user" and pl.get("type") == "message":  # Codex
                    text = pl.get("content")
                elif isinstance(pl, dict) and pl.get("type") == "user_message":  # older Codex
                    text = pl.get("message")
                elif e.get("type") == "user" and not (
                        e.get("isMeta") or e.get("isSidechain") or e.get("isCompactSummary")
                        or (isinstance(origin, dict) and origin.get("kind") != "human")):  # Claude Code
                    text = (e.get("message") or {}).get("content")
                else:
                    continue
                if isinstance(text, list):
                    text = "\n".join(x.get("text") or "" for x in text
                                     if isinstance(x, dict) and x.get("type") in ("text", "input_text"))
                # What an agent adds itself comes in tags, or is the text of an instruction file.
                if isinstance(text, str) and text.strip() and not text.lstrip().startswith(
                        ("<", "[Request interrupted", "Caveat:", "# AGENTS.md instructions")):
                    res.append({"text": text, "t": str(e["timestamp"])[:19] + "Z" if e.get("timestamp") else None})
    except OSError:
        pass
    return res


def keep_prompt(root, payload):
    """Save the prompt in `payload`; the first time, also what the human typed earlier in this session."""
    f = requests_file(root)
    new = []
    try:
        if f and not f.exists() and isinstance(payload.get("transcript_path"), str):
            new = typed_prompts(Path(payload["transcript_path"]).expanduser())
        text = payload.get("prompt")
        if isinstance(text, str) and text not in [p["text"] for p in new[-2:]]:
            new.append({"text": text})
        if new:
            remember(root, new)
    except Exception:
        pass  # the agent still gets its briefing


def epoch(iso):
    try:
        return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return 0.0


NO_CODE_RE = re.compile(r"(?:^|/)\.sci/|\.(?:md|rst|txt|log|csv|lock)$", re.I)


def changed_since(root, when):
    """Files (no documents) changed since `when` that git does not ignore, committed meanwhile or not."""
    def git(*args):
        p = subprocess.run(["git", "--no-optional-locks", "-c", "core.quotePath=false"] + list(args), cwd=str(root),
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4)
        return [x.strip() for x in p.stdout.decode("utf-8", "replace").split("\0")]
    since = "--since=@%d" % when
    names = set(git("ls-files", "-z", "-m", "-o", "--exclude-standard") + git("log", since, "--format=", "--name-only", "-z"))
    res = []
    for n in names:
        try:
            if n and not NO_CODE_RE.search(n) and os.stat(str(root / n)).st_mtime > when:
                res.append(n)
        except OSError:
            pass
    return sorted(res)


def job_running(root):
    for p in (root / ".sci" / "jobs").glob("*.json"):
        try:
            if time.time() - p.stat().st_mtime < 3600 and json.loads(p.read_text(encoding="utf-8")).get("state") != "done":
                return True
        except (OSError, ValueError, AttributeError):
            pass
    return False


def nudge(root, st, calls):
    """One line for an agent that changed files for `calls` tool calls without a check, or without a task."""
    tasks = [t for t in st.get("tasks") or [] if isinstance(t, dict)]
    t = next((x for x in tasks if x.get("id") == st.get("active")), None)
    if t and t.get("stop"):
        return ""
    when = max([epoch((t.get("last_check") or {}).get("t")), epoch(t.get("started"))] if t else
               [epoch(x.get("done_at")) for x in tasks] + [epoch(st.get("created"))])
    if time.time() - when < 60 or job_running(root):
        return ""
    files = changed_since(root, when)
    if not files:
        return ""
    names = "%d changed file%s (%s)" % (len(files), "s"[:len(files) != 1], ", ".join(files[:3]) + (", ..." if len(files) > 3 else ""))
    if t:
        return ("[sci] %d tool calls and %s since the last check of %s. Run `.sci/sci check` now: a mistake is easiest to find "
                "right after it was made." % (calls, names, t["id"]))
    done = set(x["id"] for x in tasks if x.get("status") == "done")
    nxt = next((x for x in tasks if x.get("status") == "todo" and all(d in done for d in x.get("deps") or [])), None)
    return ("[sci] %s, but no task is active, so nothing checks this work or commits it. %s" % (
        names, "`.sci/sci task start` (%s: %s)." % (nxt["id"], str(nxt.get("title"))[:60]) if nxt else
        '`.sci/sci task add "<what>" --verify "<cmd>" --scope <path>`, then `.sci/sci task start`.'))


QUOTED_RE = re.compile(r'"((?:\\.|[^"\\])*)"|\'([^\']*)\'')
SEP_RE = re.compile(r"&&|\|\||;|\||\n")
CHECKOUT_BRANCH_OPTS = ("-b", "-B", "--orphan", "-t", "--track", "--detach", "-")


def _unquote(seg):
    """Quoted words stay (`rm -rf ".sci"`); quoted text with spaces (messages, notes) is blanked."""
    return QUOTED_RE.sub(lambda m: '""' if re.search(r"\s", m.group(1) or m.group(2) or "")
                         else (m.group(1) or m.group(2) or '""'), seg)


def _checkout_files(s):
    """git checkout <ref> <path>... overwrites files even without `--`; `git checkout <branch>` does not."""
    words = s.split()
    args = words[words.index("checkout") + 1:] if "checkout" in words else []
    if any(a in CHECKOUT_BRANCH_OPTS for a in args):
        return False
    return len([a for a in args if not a.startswith("-") and a != '""' and not re.match(r"\d*[<>&]", a)]) >= 2


# sh -c "..", bash -c -- "..", sh -c $'..', cmd /c "..", eval ".."
SHELL_ARG_RE = re.compile(r"(?:^|\s)(?:-\w*c|-Command|/c|eval)(?:\s+--)?\s*\$?$", re.I)
SCI_PATH_RE = re.compile(r"(?:^|/)\.sci(?:/|$)")
SCRATCH_RE = re.compile(r"(?:^|/)\.sci/scratch(?:/|$)")


def _deletes_sci(s):
    """A delete command whose target lies in .sci/, except the agent's own scratch files in .sci/scratch/."""
    if not re.search(r"(^|\s)(?:\S*[/\\])?(rm|rmdir|rd|del|erase|ri|remove-item)\s", s, re.I):  # also /bin/rm, \\rm
        return False
    for tok in s.split():
        t = tok.strip("'\"").replace("\\", "/")
        if SCI_PATH_RE.search(t) and not (SCRATCH_RE.search(t) and ".." not in t):
            return True
    return False


def _restore_is_destructive(s):
    """git restore overwrites files unless it only unstages (--staged / -S, without --worktree / -W)."""
    words = s.split()
    args = words[words.index("restore") + 1:] if "restore" in words else []
    short = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
    staged = "--staged" in args or "S" in short
    worktree = "--worktree" in args or "W" in short
    return not staged or worktree


def destructive_reason(cmd):
    if not isinstance(cmd, str):
        return None
    # Quoted text is checked as a command only where a shell runs it (bash -c "git stash", cmd /c "..."); a
    # commit message or a note that mentions a git command is not one.
    for m in QUOTED_RE.finditer(cmd):
        if not SHELL_ARG_RE.search(cmd[:m.start()]):
            continue
        q = (m.group(1) if m.group(1) is not None else m.group(2)).replace('\\"', '"')
        r = destructive_reason(q)
        if r:
            return r
    for seg in SEP_RE.split(_unquote(cmd)):
        s = " " + " ".join(seg.split()) + " "
        if re.search(r"(^|[\s/\\])sci(\.py|\.cmd)?\s+(purge\b|review\s.*--clear\b)", s):
            return "sci purge / review --clear (human only)"
        has_git = re.search(r"(^|[\s/\\])git(\.exe)?\s", s) is not None
        if has_git:
            if re.search(r"\sreset\s.*--hard\b", s):
                return "git reset --hard"
            if re.search(r"\scheckout\s", s) and (re.search(r"\s--\s|\s\.\s|\s-f\s|--force|--ours|--theirs", s)
                                                  or _checkout_files(s)):
                return "git checkout of files"
            if re.search(r"\srestore\s", s) and _restore_is_destructive(s):
                return "git restore"
            if re.search(r"\sclean\s", s) and re.search(r"\s-[a-zA-Z]*[fdxX]", s):
                return "git clean"
            if re.search(r"\sstash(\s|$)", s) and not re.search(r"\sstash\s+(list|show)\s", s):
                return "git stash"
            if re.search(r"\spush\s", s) and re.search(r"--force|\s-f\s", s):
                return "git push --force"
            if re.search(r"\sbranch\s", s) and re.search(r"\s-D\s|\s--delete\s.*--force|\s--force\s.*--delete", s):
                return "git branch -D"
            if re.search(r"\sswitch\s", s) and re.search(r"--discard-changes|\s-f\s|--force", s):
                return "git switch --discard-changes"
            if re.search(r"\supdate-ref\s.*refs/sci", s):
                return "deleting sci refs"
        if _deletes_sci(s):
            return "deleting .sci"
    return None


DENY_TEXT = ("Blocked by the sci harness: `%s` can destroy uncommitted work or harness state. Use "
             "`.sci/sci restore` (it saves the current attempt first) or `.sci/sci restore --paths <file>`. "
             "If the human explicitly asked for this command, ask them to run it themselves.")


def active_state(payload, extra=None):
    root = find_root(payload, extra)
    if root is None:
        return None, None
    st = load_state(root)
    if not st or st.get("paused"):
        return None, None
    return root, st


def tool_command(payload):
    tc = payload.get("toolCall") or {}
    args = tc.get("args") or {}
    for k in ("CommandLine", "commandLine", "command", "cmd"):
        if isinstance(args.get(k), str):
            return args[k]
    ti = payload.get("tool_input") or {}
    for k in ("command", "cmd"):
        v = ti.get(k)
        if isinstance(v, str):
            return v
        if isinstance(v, list) and all(isinstance(x, str) for x in v):  # Codex: ["bash", "-lc", "..."]
            return " ".join(v)
    return None


def context(event, text):
    """Context injection in the Claude Code / Codex / Gemini CLI hook protocol."""
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def where_it_stands(st):
    """What changes when the work gets on: the tasks, the results of checks, the code they ran on, hypotheses, new
    experiments. Reading, notes and the same failing check again change nothing here. While a long command runs in the
    background, time does."""
    def result(r):
        return [(r or {}).get(k) for k in ("ok", "tree", "task", "failing")]
    now = [[[t.get("id"), t.get("status"), result(t.get("last_check"))] for t in st.get("tasks") or []],
           result(st.get("last_verify")), [[h.get("id"), h.get("status")] for h in st.get("hyps") or []], st.get("tried"),
           int(time.time() / 600) if str(st.get("next")).startswith("Wait for the running") else 0]
    return hashlib.sha256(json.dumps(now).encode("utf-8")).hexdigest()[:16]


def keep_going(root, st, failed=False):
    """What to tell an agent that is about to stop while work is left, or "" (stop). Only with `config set autopilot
    true`: an agent that stops halfway leaves the work standing until the human comes back. It gives up when the agent
    stops twice without progress; a `failed` request is not the agent's doing."""
    if not load_config(root).get("autopilot"):
        return ""
    tasks = st.get("tasks") or []
    active = [t for t in tasks if t.get("status") == "active"]
    done = set(t["id"] for t in tasks if t.get("status") == "done")
    eligible = [t for t in tasks if t.get("status") == "todo" and all(d in done for d in t.get("deps") or [])]
    if not active and not eligible and (len(done) < len(tasks) or st.get("finished", True)):
        return ""  # finished, or only the human can go on
    hs_path = root / ".sci" / "hook_state.json"
    try:
        hs = json.loads(hs_path.read_text(encoding="utf-8"))
    except Exception:
        hs = {}
    here, seen = where_it_stands(st), hs.get("seen") or []
    if here not in seen:
        hs = {"seen": (seen + [here])[-200:], "streak": 0}
    if hs.get("streak", 0) >= 2 and not failed:
        return ""
    hs["streak"] = hs.get("streak", 0) + (not failed)
    try:
        hs_path.write_text(json.dumps(hs), encoding="utf-8")
    except Exception:
        pass
    return ("[sci autopilot] The objective is not finished. NEXT: %s  If you need the human, run "
            "`.sci/sci task block <ID> --reason \"<question>\"`, go on with another task, and stop only when none is "
            "left. If the human told you to stop: `.sci/sci config set autopilot false`." % st.get("next", ""))


def main(argv):
    mode = argv[1] if len(argv) > 1 else "plain"
    extra = argv[2] if len(argv) > 2 else None
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # agents read hook output as UTF-8
        except Exception:
            pass
    payload = read_payload()
    json_neutral = mode.startswith(("agy-", "gemini-", "js-"))  # these expect a JSON object on stdout
    try:
        root, st = active_state(payload, extra)
        if mode == "plain":
            if st:
                print(briefing(root, st))
            return 0
        if mode == "agy-session-start":
            res = {"injectSteps": [{"systemMessage": {"systemMessage": briefing(root, st)}}]} if st else {}
        elif mode == "agy-pre-invocation":
            res = {}
            if st:
                every = int(load_config(root).get("anchor_every") or 1)
                n = int(payload.get("invocationNum") or 0)
                if every <= 1 or n % every == 0:
                    res = {"injectSteps": [{"ephemeralMessage": anchor(st)}]}
        elif mode == "agy-pre-tool":
            reason = destructive_reason(tool_command(payload)) if st else None
            res = {"decision": "deny", "reason": DENY_TEXT % reason} if reason else {}
        elif mode == "agy-stop":
            res = {}
            if st and payload.get("terminationReason") in (None, "", "NO_TOOL_CALL"):
                why = keep_going(root, st)
                res = {"decision": "continue", "reason": why} if why else {}
        elif mode in ("claude-stop", "gemini-after-agent"):
            why = keep_going(root, st) if st else ""
            res = {"decision": "block" if mode == "claude-stop" else "deny", "reason": why} if why else (
                None if mode == "claude-stop" else {})
        elif mode == "claude-session-start":
            res = None
            if st and payload.get("source") == "compact":
                keep_prompt(root, dict(payload, prompt=None))
                res = context("SessionStart", after_compaction(root, st))
            elif st:
                res = context("SessionStart", briefing(root, st))
        elif mode == "claude-prompt":
            res = context("UserPromptSubmit", anchor(st)) if st else None
            if st:
                keep_prompt(root, payload)
        elif mode == "claude-pre-tool":
            reason = destructive_reason(tool_command(payload)) if st else None
            res = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                          "permissionDecisionReason": DENY_TEXT % reason}} if reason else None
        elif mode == "gemini-session-start":
            res = context("SessionStart", briefing(root, st)) if st else {}
        elif mode == "gemini-before-agent":
            res = context("BeforeAgent", anchor(st)) if st else {}
            if st:
                keep_prompt(root, {"prompt": payload.get("prompt")})
        elif mode == "gemini-before-tool":
            reason = destructive_reason(tool_command(payload)) if st else None
            res = {"decision": "deny", "reason": DENY_TEXT % reason} if reason else {}
        elif mode == "js-compacted":
            res = {"text": after_compaction(root, st)} if st else {}
        elif mode == "js-brief":
            res = {"text": briefing(root, st)} if st else {}
        elif mode == "js-pre-tool":
            reason = destructive_reason(tool_command(payload)) if st else None
            res = {"deny": DENY_TEXT % reason} if reason else {}
        elif mode == "js-prompts":
            res = {}
            if st:
                f = requests_file(root)
                remember(root, (payload.get("before") or [] if f and not f.exists() else []) + (payload.get("prompts") or []))
        elif mode == "js-stop":
            why = keep_going(root, st, bool(payload.get("failed"))) if st else ""
            res = {"text": why} if why else {}
        elif mode == "js-nudge":
            text = nudge(root, st, int(payload.get("calls") or 0)) if st else ""
            res = {"text": text} if text else {}
        else:
            res = {} if json_neutral else None
        if res is not None:
            print(json.dumps(res))
    except Exception:
        if json_neutral:
            print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
