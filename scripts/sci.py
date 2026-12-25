#!/usr/bin/env python3
"""sci: durable state, verification and recovery for long, multi-step software work.

Everything lives in <repo>/.sci/ (git-ignored through .git/info/exclude):
  state.json    plan, tasks, hypotheses, notes, goldens, locks (change it only through sci)
  HANDOFF.md    human-readable view of the state, regenerated on every change
  events.jsonl  append-only history
  runs/         full log of every command sci ran
  attempts/     patches of failed or reverted attempts (nothing is ever lost)
  golden/       reference numerical outputs
  scratch/      derivation scripts and experiments (never committed)

Standard library only; Python >= 3.8; git >= 2.23. Run `.sci/sci help` for the commands.
"""
from __future__ import annotations

import argparse
import ast
import base64
import collections
import contextlib
import datetime as _dt
import difflib
import fnmatch
import functools
import hashlib
import itertools
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

VERSION = "3.5.1"
REGIONS_V = 3  # how sci cuts Rust test regions (see rust_test_spans)
SD = ".sci"
SCHEMA = 1
WINDOWS = os.name == "nt"

DEFAULT_CONFIG = {
    "test_cmd": "",
    "regress_cmd": "",
    "build_cmd": "",
    "shell": "",
    "build_globs": [
        "**/*.c", "**/*.h", "**/*.cc", "**/*.cpp", "**/*.cxx", "**/*.hpp", "**/*.cu",
        "**/*.f", "**/*.for", "**/*.f90", "**/*.F90", "**/*.f95", "**/*.F",
        "**/*.pyx", "**/*.pxd", "**/*.rs", "**/CMakeLists.txt", "**/*.cmake", "**/meson.build", "setup.py",
        "setup.cfg", "pyproject.toml", "**/Cargo.toml",
        "**/*.ts", "**/*.tsx", "**/*.mts", "**/*.cts", "**/tsconfig*.json", "**/package.json",
        "**/*.java", "**/*.kt", "**/*.kts", "**/*.scala", "**/pom.xml", "**/*.gradle",
        "**/*.cs", "**/*.csproj", "**/*.swift", "**/*.go", "**/go.mod", "**/*.zig",
    ],
    "test_globs": [
        "tests/**", "test/**", "testing/**", "**/tests/**", "**/test/**", "**/testing/**",
        "**/test_*", "**/*_test.*", "**/*_tests.*", "**/*.test.*", "**/*.spec.*",
        "**/*_spec.*", "**/spec/**", "**/conftest.py", "**/runtests.jl", "**/__tests__/**", "**/*Test.*",
        "**/*Tests.*",
    ],
    "ignore_globs": [
        ".gemini/**", ".claude/**", ".codex/**", ".cursor/**", ".agents/**", ".agent/**",
        ".vscode/**", ".idea/**", "**/__pycache__/**", "**/*.pyc", "**/.pytest_cache/**",
        "**/.mypy_cache/**", "**/.ruff_cache/**", "**/.hypothesis/**", "**/.ipynb_checkpoints/**",
        "**/.DS_Store", "**/*.egg-info/**", ".coverage", "**/.coverage.*", "**/*.swp", "**/*~",
        "graphify-out/**",
    ],
    # Documentation: edits to these never make a verify stale, unless a test or a command reads the file.
    "doc_globs": [
        "**/*.md", "**/*.markdown", "**/*.rst", "**/*.adoc", "**/LICENSE", "**/LICENCE", "**/COPYING",
        "**/AUTHORS", "**/CHANGELOG", "**/CHANGES", "**/NEWS", "**/HISTORY", "**/CITATION.cff",
    ],
    "background": True,
    "wait_secs": 100,
    "check_timeout": 900,
    "verify_timeout": 3600,
    "verify_budget": 600,
    "check_budget": 10,
    "tail_lines": 25,
    "max_diff_lines": 400,
    "snapshot_max_kb": 512,
    "scratch_warn_mb": 5000,
    "keep_runs": 80,
    "commit": True,
    "autopilot": False,
    "anchor_every": 1,
}

NOTE_KINDS = ("code", "units", "derivation", "decision", "env", "gotcha", "perf", "other")


# --------------------------------------------------------------------------- basics

class Refuse(Exception):
    """A refusal or usage problem shown to the agent as `REFUSED: ...` (exit 2)."""


def refuse(what, do=None):
    raise Refuse(what + ("\nDO: " + do if do else ""))


def now_iso():
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ago(iso):
    if not iso:
        return "never"
    try:
        t = _dt.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        return iso
    s = int((_dt.datetime.now(_dt.timezone.utc) - t).total_seconds())
    if s < 60:
        return "%ds ago" % max(s, 0)
    if s < 3600:
        return "%dm ago" % (s // 60)
    if s < 86400:
        return "%dh ago" % (s // 3600)
    return "%dd ago" % (s // 86400)


def trunc(s, n):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: max(n - 3, 1)] + "..."


def sha256_text(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def file_sha(path):
    try:
        h = hashlib.sha256()
        with open(str(path), "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def read_text(path):
    try:
        with open(str(path), "rb") as f:
            return f.read().decode("utf-8", "replace")
    except OSError:
        return None


def atomic_write(path, text, sync=True):
    """Write text exactly as given (no newline translation, so shell scripts keep LF on Windows)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp%d" % os.getpid())
    with open(str(tmp), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        if sync:
            os.fsync(f.fileno())
    for attempt in range(20):
        try:
            os.replace(str(tmp), str(path))
            return
        except PermissionError:  # Windows: a reader (hook, editor, virus scanner) has the file open
            if attempt == 19:
                raise
            time.sleep(0.1)


def chunked(items, n):
    for i in range(0, len(items), n):
        yield items[i:i + n]


def fmt_secs(s):
    s = int(max(s or 0, 0))
    if s < 60:
        return "%ds" % s
    if s < 3600:
        return "%dm%02ds" % (s // 60, s % 60)
    return "%dh%02dm" % (s // 3600, (s % 3600) // 60)


def fmt_size(n):
    return "%.0f GB" % (n / 1e9) if n >= 9.95e9 else "%.1f GB" % (n / 1e9) if n >= 9.5e7 else "%.0f MB" % (n / 1e6)


_GLOB_CACHE = {}


def glob_re(pat):
    rx = _GLOB_CACHE.get(pat)
    if rx is None:
        out, i = "", 0
        while i < len(pat):
            if pat.startswith("**/", i):
                out += "(?:.*/)?"
                i += 3
            elif pat.startswith("**", i):
                out += ".*"
                i += 2
            elif pat[i] == "*":
                out += "[^/]*"
                i += 1
            elif pat[i] == "?":
                out += "[^/]"
                i += 1
            else:
                out += re.escape(pat[i])
                i += 1
        rx = _GLOB_CACHE[pat] = re.compile(out + r"\Z")
    return rx


_ANY_CACHE = {}


def any_re(pats):
    """One compiled regex for a list of globs, exact paths and directory prefixes (see match_any)."""
    key = tuple(pats or ())
    rx = _ANY_CACHE.get(key)
    if rx is None:
        parts = []
        for p in key:
            p = p.strip()
            if p.startswith("./"):
                p = p[2:]
            if not p:
                continue
            if "*" in p or "?" in p:
                parts.append(glob_re(p).pattern[:-2])  # without its \Z
            else:
                parts.append(re.escape(p.rstrip("/")) + "(?:/.*)?")
        rx = _ANY_CACHE[key] = re.compile("(?:%s)\\Z" % "|".join(parts)) if parts else None
    return rx


def match_any(path, pats):
    """True if repo-relative posix `path` matches any glob, exact path, or directory prefix."""
    rx = any_re(pats)
    return bool(rx is not None and rx.match(path))


def norm_rel(root, p):
    """Repo-relative posix path for user input `p` (relative to cwd or repo root)."""
    p = p.strip()
    cand = Path(p)
    if not cand.is_absolute():
        c1 = (Path.cwd() / cand).resolve()
        c2 = (root / cand).resolve()
        cand = c1 if c1.exists() else c2
    try:
        return cand.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        refuse("Path is outside the repository: %s" % p)


# --------------------------------------------------------------------------- git

def git(root, args, env=None, check=True, input=None, timeout=None):
    try:
        # No stdin unless given: git must never wait for the agent's terminal (a credential or pinentry prompt).
        kw = {"input": input} if input is not None else {"stdin": subprocess.DEVNULL}
        p = subprocess.run(["git"] + list(args), cwd=str(root), env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, encoding="utf-8", errors="replace", timeout=timeout, **kw)
    except FileNotFoundError:
        raise Refuse("git is not installed or not on PATH.")
    if check and p.returncode != 0:
        msg = (p.stderr or p.stdout).strip()
        raise Refuse("git %s failed: %s" % (" ".join(list(args)[:3]), msg[-800:]))
    return p


SCI_GIT_ENV = {"GIT_AUTHOR_NAME": "sci", "GIT_AUTHOR_EMAIL": "sci@localhost",
               "GIT_COMMITTER_NAME": "sci", "GIT_COMMITTER_EMAIL": "sci@localhost"}


class Repo:
    def __init__(self, root):
        self.root = Path(root)
        self.dir = self.root / SD
        self._gitdir = None

    @property
    def gitdir(self):
        if self._gitdir is None:
            g = Path(git(self.root, ["rev-parse", "--git-dir"]).stdout.strip())
            self._gitdir = g if g.is_absolute() else (self.root / g).resolve()
        return self._gitdir

    def git_path(self, name):
        g = Path(git(self.root, ["rev-parse", "--git-path", name]).stdout.strip())
        return g if g.is_absolute() else (self.root / g)

    @property
    def backup_dir(self):
        return self.gitdir / "sci-backup"

    def foreign(self):
        """Why `.sci/` was not made by sci in this clone, or None. A clone, a pull or an unpacked archive can bring a
        `.sci/` with any content: a program named sci, commands sci would run, text for the agent. None of that can
        reach `.git/`, where sci keeps its own copy of the plan."""
        if not any((self.dir / n).exists() for n in ("sci", "sci.py", "sci.cmd", "run.py", "state.json", "config.json")):
            return None
        own, kept = read_text(self.dir / "state.json"), read_text(self.backup_dir / "state.json")
        if own is not None and own == kept:
            return None  # also when a human committed sci's own folder by mistake
        if git(self.root, ["ls-files", "-z", "--", SD], check=False).stdout:
            return "git tracks files in it, so it came with the repository"
        return None if kept is not None else "the git directory has no record of it"

    def rel(self, path):
        try:
            return Path(path).resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return str(path)


def head_sha(repo):
    return git(repo.root, ["rev-parse", "--verify", "-q", "HEAD"], check=False).stdout.strip() or None


CACHE_TAG = b"Signature: 8a477f597d28d172789f06886806bc55"  # the CACHEDIR.TAG standard: cargo, pytest, mypy ...


def tool_folders(repo, paths):
    """The folders among untracked `paths` that hold what a tool made: build output and caches (marked CACHEDIR.TAG),
    virtualenvs, node_modules. A project that forgot them in .gitignore must not have them compared or committed."""
    res = set()
    for p in paths:
        d, _, name = p.rpartition("/")
        if d and name == "CACHEDIR.TAG":
            with contextlib.suppress(OSError):
                with open(str(repo.root / p), "rb") as f:
                    if f.read(len(CACHE_TAG)) == CACHE_TAG:
                        res.add(d + "/")
        elif d and name == "pyvenv.cfg":
            res.add(d + "/")
        elif "node_modules/" in p:
            res.add(p[:p.index("node_modules/")] + "node_modules/")
    return tuple(sorted(res))


def without_tool_folders(repo, paths):
    dirs = tool_folders(repo, paths)
    return [p for p in paths if not p.startswith(dirs)] if dirs else paths


# Files that hold keys by convention, and stray notes that hold one. sci treats them as ignored when git does not track
# them: what is in a snapshot stays in .git/ even after the file is gone.
SECRET_FILE_RE = re.compile(r"(?:^|/)(?:\.env(?:\.(?!example|sample|template|dist|defaults?|test)[\w.-]+)?|\.netrc|\.pgpass|"
                            r"id_(?:rsa|dsa|ecdsa|ed25519))$")
_KEPT_OUT = {}  # {file: why} seen by this process, for one note to the human


def holds_secret(repo, p):
    if SECRET_FILE_RE.search(p):
        _KEPT_OUT[p] = "can hold keys, and git does not ignore it (add it to .gitignore)"
    elif LOOSE_TEXT_RE.match(p) and secrets_in(read_text(repo.root / p)):
        _KEPT_OUT[p] = "holds something that looks like a key"
    return p in _KEPT_OUT


def snapshot(repo, cfg):
    """Tree id of the current worktree: tracked files plus small untracked files, never .sci/.

    Files matching ignore_globs are left out, and tracked ones keep their committed content, so files that other
    tools regenerate (caches, graphs) never count as changes. Uses a private index per process, so the user's
    index, branches and working tree are untouched and two sci commands can snapshot at the same time."""
    bd = repo.backup_dir
    bd.mkdir(parents=True, exist_ok=True)
    tmp = bd / ("snap.%d.index" % os.getpid())
    real = repo.git_path("index")
    try:
        if real.exists():
            # copy2 keeps the index mtime: git's racy-entry detection depends on it. A fresh mtime would make a
            # same-size rewrite within the same second as the cached stat look unchanged.
            shutil.copy2(str(real), str(tmp))
        elif tmp.exists():
            tmp.unlink()
        env = dict(os.environ)
        env["GIT_INDEX_FILE"] = str(tmp)
        ign = cfg.get("ignore_globs") or []
        held = ""
        if ign and tmp.exists():
            specs = []
            for g in (x.strip() for x in ign):
                g = g[2:] if g.startswith("./") else g
                if g:
                    specs.append((":(glob)" if any(c in g for c in "*?[") else ":(literal)") + g)
            ign_tracked = [p for p in git(repo.root, ["ls-files", "-z", "--"] + specs, env=env, check=False)
                           .stdout.split("\0") if p and match_any(p, ign)]
            for chunk in chunked(ign_tracked, 200):
                lit = [":(literal)" + p for p in chunk]
                if git(repo.root, ["diff", "--name-only", "-z", "--"] + lit, env=env).stdout.strip("\0"):
                    held += git(repo.root, ["ls-files", "-s", "-z", "--"] + lit, env=env).stdout
        git(repo.root, ["add", "-u"], env=env)
        if held:
            git(repo.root, ["update-index", "-z", "--index-info"], env=env, input=held)
        git(repo.root, ["rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", SD], env=env)
        out = git(repo.root, ["ls-files", "--others", "--exclude-standard", "-z", "--", ".",
                              ":(exclude)" + SD], env=env).stdout
        limit = int(cfg.get("snapshot_max_kb", 512)) * 1024
        small, big = [], []
        for p in without_tool_folders(repo, [x for x in out.split("\0") if x]):
            if p.endswith("/") or match_any(p, ign):
                continue
            try:
                size = os.lstat(str(repo.root / p)).st_size
            except OSError:
                continue
            if size > limit:
                big.append((p, size))
            elif not holds_secret(repo, p):
                small.append(p)
        for chunk in chunked(small, 200):
            git(repo.root, ["add", "--"] + [":(literal)" + p for p in chunk], env=env)
        return git(repo.root, ["write-tree"], env=env).stdout.strip(), big
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def snap_commit(repo, tree, msg):
    env = dict(os.environ)
    env.update(SCI_GIT_ENV)
    args = ["commit-tree", "--no-gpg-sign", tree]
    h = head_sha(repo)
    if h:
        args += ["-p", h]
    return git(repo.root, args + ["-m", msg], env=env).stdout.strip()


def set_ref(repo, name, tree, msg):
    sha = snap_commit(repo, tree, msg)
    git(repo.root, ["update-ref", "refs/sci/" + name, sha])
    return sha


def drop_refs(repo, prefix):
    out = git(repo.root, ["for-each-ref", "--format=%(refname)", "refs/sci/" + prefix], check=False).stdout
    for r in out.split():
        git(repo.root, ["update-ref", "-d", r], check=False)


def tree_changes(repo, a, b, paths=None):
    """[(status, path)] between two tree-ish ids; status is A, D, M or T (no rename detection). A file that is kept out of
    snapshots did not change when an earlier one still has it: it got its key later, or an older sci took it in."""
    args = ["diff", "--name-status", "--no-renames", "-z", a, b, "--"] + list(paths or [])
    toks = git(repo.root, args).stdout.split("\0")
    res, i = [], 0
    while i + 1 < len(toks):
        if toks[i] and toks[i + 1] not in _KEPT_OUT:
            res.append((toks[i][0], toks[i + 1]))
        i += 2
    return res


def tree_numstat(repo, a, b):
    out = {}
    for tok in git(repo.root, ["diff", "--numstat", "--no-renames", "-z", a, b]).stdout.split("\0"):
        parts = tok.split("\t", 2)
        if len(parts) == 3:
            out[parts[2]] = (int(parts[0]) if parts[0].isdigit() else 0,
                             int(parts[1]) if parts[1].isdigit() else 0)
    return out


def tree_diff_text(repo, a, b, path):
    return git(repo.root, ["--literal-pathspecs", "diff", "-U0", "--no-renames", "--no-color", "--no-ext-diff",
                           a, b, "--", path]).stdout


def blob_text(repo, tree, path):
    p = git(repo.root, ["cat-file", "blob", "%s:%s" % (tree, path)], check=False)
    return p.stdout if p.returncode == 0 else None


def tracked_set(repo):
    return set(p for p in git(repo.root, ["ls-files", "-z"]).stdout.split("\0") if p)


def untracked_list(repo, cfg):
    out = git(repo.root, ["ls-files", "--others", "--exclude-standard", "-z", "--", ".",
                          ":(exclude)" + SD]).stdout
    return sorted(p for p in without_tool_folders(repo, [x for x in out.split("\0") if x])
                  if not p.endswith("/") and not match_any(p, cfg.get("ignore_globs")))


def dirty_tracked(repo, cfg=None):
    out = git(repo.root, ["diff", "--name-only", "-z", "HEAD", "--"], check=False).stdout
    ign = (cfg or {}).get("ignore_globs")
    return sorted(p for p in out.split("\0") if p and not p.startswith(SD + "/") and not match_any(p, ign))


# --------------------------------------------------------------------------- state

def new_state(objective):
    t = now_iso()
    return {
        "schema": SCHEMA, "version": VERSION, "objective": objective or "", "objective_history": [],
        "created": t, "updated": t, "session": 1, "active": None, "tasks": [],
        "next_task": 1, "next_hyp": 1, "next_note": 1, "hyps": [], "notes": [], "now": None,
        "goldens": {}, "protected": {}, "protected_regions": {}, "acks": {}, "review": [], "baseline": None, "runs": 0,
        "paused": False, "last_verify": None, "violations": [], "last_build_tree": None,
        "passes": {}, "durations": {}, "ran": {}, "regions_v": REGIONS_V, "auto_ignored": [],
    }


def upgrade_regions(repo, st, old):
    """Rust test regions recorded by an earlier sci (`old`: the regions_v it wrote) get the current boundaries
    when their tests are unchanged, so the upgrade flags nothing. sci 3.4.0 started a region at its test attribute,
    3.4.1 at the item's first attribute but a proptest! block at the macro, 3.4.2 every item at its first attribute."""
    def redo(p, sha):
        text = read_text(repo.root / p)
        if text is None or sha256_text(test_region_text(p, text, v=old)) != sha:
            return None
        cur = test_region_text(p, text)
        if cur:
            store_protected_text(repo, cur)
        return sha256_text(cur)
    for p, info in (st.get("protected_regions") or {}).items():
        info["sha"] = redo(p, info["sha"]) or info["sha"]
    for t in st.get("tasks") or []:
        for p, h in list((t.get("locked_regions") or {}).items()):
            t["locked_regions"][p] = redo(p, h) or h
    st["regions_v"] = REGIONS_V


TASK_DEFAULTS = (("scope", []), ("invariants", []), ("deps", []), ("locked", {}), ("lock_none", None), ("unlocked", []), ("locked_regions", {}),
                 ("strikes", 0), ("stop", None), ("stop_cycles", 0), ("stop_edits", 0), ("resets", 0), ("was_locked", []),
                 ("last_check", None), ("attempts", 0),
                 ("why", ""), ("block_reason", ""), ("status", "todo"))


def upgrade_task(t):
    for k, v in TASK_DEFAULTS:
        if k not in t:
            t[k] = json.loads(json.dumps(v))
    return t


def upgrade_state(st):
    old = version_key(st.get("version")) < (3, 5)  # it took `cmd | tail` and a run without any test for a PASS
    for k, v in new_state("").items():
        st.setdefault(k, v)
    if old:
        st["passes"] = {}
    for t in st["tasks"]:
        upgrade_task(t)
        if old and t["status"] == "active":
            t["verified_tree"] = None
    return st


@contextlib.contextmanager
def file_lock(path, wait=0.0):
    """Exclusive advisory lock on a file (flock; msvcrt on Windows). Yields True if it was acquired within `wait`
    seconds, else False."""
    try:
        import fcntl
    except ImportError:
        fcntl = None
    try:
        import msvcrt
    except ImportError:
        msvcrt = None
    f = open(str(path), "a+")
    held, win_locked = fcntl is None and msvcrt is None, False
    deadline = time.time() + wait
    try:
        while not held:
            try:
                if fcntl is not None:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    win_locked = True
                held = True
            except OSError:
                if time.time() >= deadline:
                    break
                time.sleep(0.05)
        yield held
    finally:
        if win_locked:
            with contextlib.suppress(OSError):
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        f.close()


@contextlib.contextmanager
def state_lock(repo, required=True):
    """Short lock around reading and writing state.json. Long commands take it only to read the state before they
    run something and to save the result, so `note`, `hyp` and `now` work while a long verify runs."""
    repo.dir.mkdir(parents=True, exist_ok=True)
    with file_lock(repo.dir / ".lock", wait=30.0 if required else 3.0) as held:
        if not held and required:
            raise Refuse("Another sci command kept the state locked for 30 s. Retry in a moment.")
        yield held


@contextlib.contextmanager
def locked(store):
    """The state lock, with state and config re-read from disk: another command (say, a verify finishing in the
    background) may have saved since this one started. Look tasks up again inside the block."""
    with state_lock(store.repo):
        store.load()
        yield store.st, store.cfg


_RUN_LOCK_HELD = []  # non-empty while this process holds the run lock


@contextlib.contextmanager
def run_lock(repo):
    """Held for the whole of check/verify/run/baseline/golden, and by commands that change files or task status
    (done, restore, lock, unlock, task start/block). Only one of them runs at a time in a repo."""
    if _RUN_LOCK_HELD or not repo.dir.is_dir():
        yield  # not set up yet: the command itself refuses
        return
    with file_lock(repo.dir / ".run.lock", wait=2.0) as held:
        if not held:
            refuse(*busy_text(repo))
        _RUN_LOCK_HELD.append(True)
        try:
            mark_stale_jobs(repo)
            if starting_job(repo):
                refuse(*busy_text(repo))
            if JOB:
                job_update(state="running", pid=os.getpid())
            yield
        finally:
            del _RUN_LOCK_HELD[:]


_COMMAND = []  # non-empty while a sci command runs: whatever else saves the state is a script that uses this file


class Store:
    def __init__(self, repo):
        self.repo = repo
        self.state_path = repo.dir / "state.json"
        self.config_path = repo.dir / "config.json"
        self.events_path = repo.dir / "events.jsonl"
        self.st = None
        self.cfg = None
        self.warnings = []
        self.listed = set()  # the review items that were in the saved state
        self.max_run = 0  # highest run number this process used; survives a reload of the state

    def exists(self):
        return self.state_path.exists()

    def _read_json(self, path, label):
        # The copy in the git directory is from the last save, state.json.bak from the one before: with that one a finished
        # task was active again. Where the git directory cannot be written (a sandbox) its copy is the older one.
        found = []
        for c in (path, self.repo.backup_dir / path.name, path.with_name(path.name + ".bak")):
            with contextlib.suppress(OSError, ValueError):
                data = json.loads(c.read_text(encoding="utf-8"))
                if isinstance(data, dict) and c == path:
                    return data
                found += [(c, data)] if isinstance(data, dict) else []
        if not found:
            return None
        c, data = max(found, key=lambda x: str(x[1].get("updated") or ""))  # the first of two that are as new
        self.warnings.append("%s was missing or corrupt; recovered it from %s" % (label, c))
        return data

    def _outside_edits(self, path, now=None):
        """What differs in `path` (state.json, config.json), or in the text `now` for it, from the copy sci saved last in
        the git directory: the names of changed settings, or of changed state fields (T2.strikes). [] when they match."""
        now, saved = now or read_text(path), read_text(self.repo.backup_dir / path.name)
        if now is None or saved is None or now == saved:
            return []
        try:
            a, b = json.loads(saved), json.loads(now)
        except ValueError:
            return []
        if not isinstance(a, dict) or not isinstance(b, dict):
            return []
        out = []
        for k in sorted(set(a) | set(b)):
            if k in ("updated", "next", "anchor") or a.get(k) == b.get(k):
                continue  # sci rewrites the first three on every save
            old, new = a.get(k), b.get(k)
            if k == "tasks" and isinstance(old, list) and isinstance(new, list):
                ta = {x.get("id"): x for x in old if isinstance(x, dict)}
                tb = {x.get("id"): x for x in new if isinstance(x, dict)}
                for tid in sorted(set(ta) | set(tb), key=str):
                    x, y = ta.get(tid) or {}, tb.get(tid) or {}
                    out += ["%s.%s" % (tid, f) for f in sorted(set(x) | set(y)) if x.get(f) != y.get(f)] if x and y \
                        else ["%s (%s)" % (tid, "added" if y else "removed")] if x != y else []
            else:
                out.append(k)
        return out

    def load(self):
        st = self._read_json(self.state_path, "state.json")
        if st is None:
            refuse("sci is not set up in %s yet." % self.repo.root,
                   '%s init --objective "<the user\'s request, in their own words>"' % self_hint())
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(self._read_json(self.config_path, "config.json") or {})
        regions_v = int(st.get("regions_v") or 1)
        self.st, self.cfg = upgrade_state(st), cfg
        if regions_v < REGIONS_V:
            upgrade_regions(self.repo, self.st, regions_v)
        self.listed = set(map(review_key, self.st["review"]))
        for path in (self.state_path, self.config_path):
            changed = self._outside_edits(path)
            if changed:
                what = "%s (%s)" % (path.name, ", ".join(changed[:6]) + (" ..." if len(changed) > 6 else ""))
                msg = ("%s was changed outside sci. Change sci's files only with sci commands; this is listed for "
                       "the human's review." % what)
                if msg not in self.warnings:
                    self.warnings.append(msg)
                add_review(self.st, None, "edited-outside-sci", "%s changed without a sci command. If you did not "
                           "make this change, the agent edited sci's records by hand." % what)
        self.st["runs"] = max(int(self.st.get("runs") or 0), self.max_run)
        return self.st, self.cfg

    def save(self, live_tree=None):
        st = self.st
        st["updated"] = now_iso()
        st["version"] = VERSION
        live_ok = still_verified(self, live_tree) if live_tree else None
        st["asked"] = requests_path(self.repo).exists()
        st["next"] = compute_next(st, self.cfg, live_tree, live_ok, running_job(self.repo))
        st["finished"] = st["next"].startswith(FINISHED)
        st["anchor"] = anchor_block(st)
        self.repo.dir.mkdir(parents=True, exist_ok=True)
        if self.state_path.exists():
            shutil.copyfile(str(self.state_path), str(self.state_path.with_name("state.json.bak")))
        for path, data in ((self.state_path, st), (self.config_path, self.cfg)) if not _COMMAND else ():
            changed = self._outside_edits(path, json.dumps(data))
            if changed:
                add_review(st, None, "edited-outside-sci", "a script changed %s through sci's own code, without a sci "
                           "command: %s" % (path.name, few(changed)))
        for r in st["review"]:
            if review_key(r) not in self.listed:
                self.log("REVIEW", task=r.get("task"), msg=r["msg"], kind=r["kind"])
                self.listed.add(review_key(r))
        state_text = json.dumps(st, indent=1)
        cfg_text = json.dumps(self.cfg, indent=1)
        atomic_write(self.state_path, state_text)
        atomic_write(self.config_path, cfg_text)
        try:
            atomic_write(self.repo.backup_dir / "state.json", state_text)
            atomic_write(self.repo.backup_dir / "config.json", cfg_text)
        except OSError:
            pass
        atomic_write(self.repo.dir / "HANDOFF.md", render_handoff(st, self.cfg, request_lines(self.repo, st, 6000)))

    def log(self, ev, task=None, msg="", **data):
        rec = {"t": now_iso(), "ev": ev}
        if task:
            rec["task"] = task
        if msg:
            rec["msg"] = msg
        if data:
            rec["data"] = data
        self.repo.dir.mkdir(parents=True, exist_ok=True)
        with open(str(self.events_path), "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec) + "\n")


def find_task(st, tid):
    if tid is None:
        return None
    k = str(tid).strip().upper()
    if k.isdigit():
        k = "T" + k
    for t in st["tasks"]:
        if t["id"] == k:
            return t
    return None


def need_task(st, tid):
    t = find_task(st, tid)
    if t is None:
        refuse("No task %s." % tid, "List tasks: .sci/sci task list")
    return t


def active_task(st):
    return find_task(st, st.get("active"))


def require_active(st):
    t = active_task(st)
    if t is None:
        refuse("No active task.", "Start one: .sci/sci task start")
    return t


def next_eligible(st):
    done = set(t["id"] for t in st["tasks"] if t["status"] == "done")
    for t in st["tasks"]:
        if t["status"] == "todo" and all(d in done for d in t["deps"]):
            return t
    return None


def spec_hash(t):
    return sha256_text(json.dumps({"title": t["title"], "verify": t["verify"],
                                   "inv": t["invariants"]}, sort_keys=True))


# Default test globs that match by file name. They make a file a test only if it is source code or lies in a test
# directory: test_output.json, written by a test run, is not a test.
NAME_TEST_GLOBS = frozenset(("**/test_*", "**/*_test.*", "**/*_tests.*", "**/*.test.*", "**/*.spec.*",
                             "**/*_spec.*", "**/*Test.*", "**/*Tests.*"))
TEST_DIR_RE = re.compile(r"(?:^|/)(?:tests?|testing|spec|__tests__|testdata)/")
_NON_NAME_GLOBS = {}


RS_TEST_FILE_RE = re.compile(r"(?:^|/)tests?\.rs$")  # `#[cfg(test)] mod tests;` keeps a module's tests there
SNAPSHOT_RE = re.compile(r"(?:^|/)__snapshots__/|\.snap$")  # jest/vitest and Rust insta snapshots: expected values


def is_test(path, cfg):
    pats = cfg.get("test_globs")
    if SNAPSHOT_RE.search(path) or RS_TEST_FILE_RE.search(path):
        return True
    if not match_any(path, pats):
        return False
    if SRC_EXT_RE.search(path) or TEST_DIR_RE.search(path):
        return True
    key = tuple(pats or ())
    if key not in _NON_NAME_GLOBS:
        _NON_NAME_GLOBS[key] = tuple(p for p in key if p not in NAME_TEST_GLOBS)
    return match_any(path, _NON_NAME_GLOBS[key])


def is_doc(path, cfg):
    return match_any(path, cfg.get("doc_globs")) and not is_test(path, cfg)


# Commands that may read source as text, so that a comment changes what they check. Broad on purpose: a false
# match only costs a re-verify. `cov` must not follow a letter, or unittest's `discover` would match.
SOURCE_TEXT_RE = re.compile(r"lint|clippy|flake|format|fmt|style|mypy|pyright|pytype|pyre|black|isort|yapf|bandit|vulture|"
                            r"ruff|pycodestyle|pyflakes|pydocstyle|interrogate|doctest|(?<![a-z])cov|"
                            r"(?<![\w.])(?:grep|egrep|fgrep|rg|ag|ack|awk|sed|diff|cmp|wc|cat|head|tail|git|md5sum|"
                            r"sha\d*sum)(?![\w.])", re.I)


RS_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d[\w.]*|::|->|=>|\.\.=?|[&|<>=!+\-*/%^]=?|\S")


def rust_tokens(text, lines=False):
    """Rust source as tokens without plain comments and layout. Doc comments (///, //!, /** */, /*! */) stay: cargo
    runs the examples in them as doc tests. With `lines`, each token carries its line number. None if unreadable."""
    if text is None:
        return None
    out, i, n, line = [], 0, len(text), 1

    def add(tok):
        out.append((tok, line) if lines else tok)
    while i < n:
        c = text[i]
        if c == "\n":
            line += 1
            i += 1
        elif c.isspace():
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            if text.startswith(("///", "//!"), i) and not text.startswith("////", i):
                add(text[i:j].rstrip())
            i = j
        elif text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            if text.startswith(("/**", "/*!"), i) and not text.startswith(("/***", "/**/"), i):
                add(text[i:j])
            line += text.count("\n", i, j)
            i = j
        elif c in "rbc" and (i == 0 or not RS_IDENT.match(text[i - 1])) and RS_RAW_RE.match(text, i):
            m = RS_RAW_RE.match(text, i)
            end = text.find('"' + m.group(1), m.end())
            end = n if end < 0 else end + 1 + len(m.group(1))
            add(text[i:end])
            line += text.count("\n", i, end)
            i = end
        elif c == '"' or (c == "b" and text.startswith('b"', i)):
            j = i + (2 if c == "b" else 1)
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            add(text[i:j + 1])
            line += text.count("\n", i, j + 1)
            i = j + 1
        elif c == "'" and i + 2 < n and (text[i + 1] == "\\" or text[i + 2] == "'"):
            j = text.find("'", i + 3 if text[i + 1] == "\\" else i + 2)
            j = n if j < 0 else j
            add(text[i:j + 1])
            i = j + 1
        else:
            m = RS_TOKEN_RE.match(text, i)
            add(m.group(0))
            i = m.end()
    return _drop_trailing_commas(out)


def _drop_trailing_commas(toks):
    """Tokens without the trailing comma of a bracketed list of two or more items, which rustfmt adds when it wraps
    a list. A one-item group keeps it: `(x,)` is a tuple, `(x)` is not."""
    out, commas = [], []

    def val(t):
        return t[0] if isinstance(t, tuple) else t
    for t in toks:
        v = val(t)
        if v in ("(", "[", "{"):
            commas.append(0)
        elif v in (")", "]", "}"):
            if out and val(out[-1]) == "," and commas and commas[-1] >= 2:
                out.pop()
            if commas:
                commas.pop()
        elif v == "," and commas:
            commas[-1] += 1
        out.append(t)
    return out


def same_syntax(a, b, lines=False, path=".py"):
    """True when two versions of a source file differ only in comments or layout: Python files that parse to the
    same syntax tree (docstrings included), Rust files with the same tokens (doc comments included). With
    `lines`, everything must also keep its line number (warnings, tracebacks and panics print line numbers,
    which a golden output would compare)."""
    if path.endswith(".rs"):
        ta, tb = rust_tokens(a, lines), rust_tokens(b, lines)
        return ta is not None and ta == tb
    try:
        ta, tb = ast.parse(a), ast.parse(b)
    except (SyntaxError, ValueError, TypeError):
        return False
    if lines and [getattr(n, "lineno", 0) for n in ast.walk(ta)] != [getattr(n, "lineno", 0) for n in ast.walk(tb)]:
        return False
    return ast.dump(ta) == ast.dump(tb)


def unseen_changes(store, old, new):
    """The files that differ between snapshots `old` and `new` when no check can see the difference: documentation
    that no check reads, and comments or layout in Python and Rust files when no check reads source as text (a
    linter, grep). File-mode changes always count; with goldens, so do moved lines. Otherwise None."""
    repo, st = store.repo, store.st
    changes = tree_changes(repo, old, new)
    files = tree_entries(repo, new)
    inert = inert_docs(store, new, files)
    code = [(s_, p) for s_, p in changes if p not in inert]
    if code:
        cmds = step_commands(st, store.cfg)
        before = tree_entries(repo, old)
        if any(s_ != "M" or not p.endswith((".py", ".rs")) or before.get(p, (0,))[0] != files[p][0]
               for s_, p in code) or any(
                SOURCE_TEXT_RE.search(c) or any(w.rsplit("/", 1)[-1].lower() in DOC_TOOLS for w in verify_tokens(c))
                for c in cmds):
            return None
        keep_lines = bool(st.get("goldens"))
        if not all(same_syntax(blob_text(repo, old, p), blob_text(repo, new, p), keep_lines, p) for _, p in code):
            return None
    return [p for _, p in changes]


def verified_changes_since(store, t, cur_tree):
    """None if the task is not verified on these files. Otherwise the files changed since its verify that no check
    can see (empty if nothing changed)."""
    vt = t.get("verified_tree")
    if not vt or t.get("verified_sig") not in (None, gate_sig(store.st, store.cfg)):
        return None
    if vt == cur_tree:
        return []
    if t.get("verified_fp") and code_fp(store, cur_tree) == t["verified_fp"]:
        return [p for _, p in tree_changes(store.repo, vt, cur_tree)]
    return unseen_changes(store, vt, cur_tree)


def still_verified(store, live_tree):
    """Whether the last verify still holds on snapshot `live_tree`: the active task's verify, or with no active task
    the final one."""
    t = active_task(store.st)
    return verified_changes_since(store, t, live_tree) is not None if t else last_verify_holds(store, live_tree)


def last_verify_holds(store, live_tree):
    lv = store.st.get("last_verify") or {}
    if not lv.get("tree") or lv.get("sig") not in (None, gate_sig(store.st, store.cfg)):
        return False
    if lv["tree"] == live_tree or (lv.get("fp") and code_fp(store, live_tree) == lv["fp"]):
        return True
    return unseen_changes(store, lv["tree"], live_tree) is not None


def unproven(st):
    """The finished tasks that no full verify has covered: committed with --unverified, or marked as done by something
    other than `done`."""
    return [t for t in st["tasks"] if t["status"] == "done" and not t.get("verified_full")]


def ids(tasks, n=12):
    return ", ".join(t["id"] for t in tasks[:n]) + (" and %d more" % (len(tasks) - n) if len(tasks) > n else "")


def is_locked(t):
    """Acceptance is frozen: files or the tests inside source files are locked, or `lock` established that there
    is nothing to lock."""
    return bool(t.get("locked")) or bool(t.get("locked_regions")) or bool(t.get("lock_none"))


def lock_desc(t):
    if t.get("locked") or t.get("locked_regions"):
        return ", ".join(sorted(t.get("locked") or {}) +
                         ["%s (its tests only)" % p for p in sorted(t.get("locked_regions") or {})])
    if t.get("lock_none"):
        return "(nothing to lock: %s)" % trunc(t["lock_none"], 90)
    return "(nothing yet)"


def review_key(r):
    return r.get("task"), r.get("kind"), r.get("msg")


def add_review(st, task, kind, msg):
    st["review"].append({"t": now_iso(), "task": task, "kind": kind, "msg": msg})


# --------------------------------------------------------------------------- running commands

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

def _dotted(name, where):
    return where if where.endswith("." + name) else where + "." + name


# (pattern, match -> test id; None takes group 1): the failing-test lines of the runners sci knows.
FAIL_RES = [
    (re.compile(r"^(?:FAILED|ERROR)\s+(?!\()(\S+?)(?:\s+-\s.*)?\s*$"), None),  # pytest short summary
    (re.compile(r"^(\S+::\S+?)\s+(?:FAILED|ERROR)\b"), None),                 # pytest -v
    (re.compile(r"^(?:FAIL|ERROR):\s+(\w+)\s+\(([\w.]+)\)"), lambda m: _dotted(m.group(1), m.group(2))),  # unittest
    (re.compile(r"^\s*--- FAIL:\s+(\S+)"), None),                             # go test
    (re.compile(r"^test\s+(.+?)\s+\.\.\.\s+FAILED\s*$"), None),               # cargo test (doc tests have spaces)
    (re.compile(r"^(\S+) --- FAILED\s*$"), None),                             # cargo test -q
    (re.compile(r"^---- (.+?) stdout ----\s*$"), None),                       # cargo test failure report
    (re.compile(r"^\s*FAIL \[\s*[\d.]+m?s\]\s+(?:\(\s*\d+/\d+\)\s+)?\S+\s+(\S+)"), None),  # cargo nextest
    (re.compile(r"^\s*\d+/\d+\s+Test\s+#\d+:\s+(\S+)\s+\.*\**\s*(?:Failed|Exception|Timeout|SEGFAULT)"), None),
    (re.compile(r"^\s*\d+\s+-\s+(\S+)\s+\((?:Failed|Timeout|SEGFAULT|Subprocess aborted|Exception|Not Run)\)"), None),
    (re.compile(r"^\s*FAIL\s+(\S+\.[cm]?[jt]sx?(?:\s+>\s+[^\[(]*?)?)\s*(?:\[.*\])?\s*(?:\([\d.]+\s*m?s\))?\s*$"),
     lambda m: " ".join(m.group(1).split())),                                     # jest (file), vitest (test)
    (re.compile(r"^\s*not ok \d+ - (.+?)\s*$"), None),                         # TAP: node --test, tape, bats
    (re.compile(r"^\[ERROR\]\s+(?:(\w+)\(([\w$.]+)\)|([\w$.]+))\s+(?:--\s+)?Time elapsed:.*<<<\s*(?:FAILURE|ERROR)!"),
     lambda m: m.group(3) or _dotted(m.group(1), m.group(2))),                     # maven surefire
    (re.compile(r"^\s*([\w$]+(?:\.[\w$]+)+|[\w$]*(?:Test|Spec|IT)\w*)\s+>\s+(\w+)(?:\(\))?\s+FAILED\s*$"),
     lambda m: m.group(1) + "." + m.group(2)),                                     # gradle
    (re.compile(r"^\s*Failed\s+([\w`<>+]+(?:\.[\w`<>+]+)+)(?:\(.*\))?\s+\[[\d.]+\s*m?s\]"), None),  # dotnet test
    (re.compile(r"^rspec\s+(\./\S+?:\d+)\s+#"), None),                            # rspec
    (re.compile(r"^\d+\)\s+([\w\\]*Test\w*::\w+)"), None),                       # phpunit
]

SUMMARY_RES = [
    re.compile(r"^=+ (.*\b(?:passed|failed|errors?|skipped|no tests ran|deselected|xfailed)\b.*?) =+$"),
    re.compile(r"^(Ran \d+ tests? in [\d.]+s)$"),
    re.compile(r"^((?:OK|FAILED)(?: \(.*\))?)$"),
    re.compile(r"^(test result: .*)$"),
    re.compile(r"^(\d+% tests passed, \d+ tests failed out of \d+)"),
    re.compile(r"^(Tests?:\s+.*\b(?:passed|failed)\b.*)$"),
    re.compile(r"^(Tests\s{2,}.*\b(?:passed|failed)\b.*)$"),
    re.compile(r"^(?:\[\w+\]\s+)?(Tests run: \d+, Failures: \d+, Errors: \d+, Skipped: \d+)\s*$"),
    re.compile(r"^(\d+ tests? completed, \d+ failed.*)$"),
    re.compile(r"^((?:Passed|Failed)!\s+-\s+Failed:.*)$"),
    re.compile(r"^(\d+ examples?, \d+ failures?.*)$"),
    re.compile(r"^(Tests: \d+, Assertions: \d+.*)$"),
    re.compile(r"^(Summary \[.*\b(?:passed|failed)\b.*)$"),                    # cargo nextest
    re.compile(r"^ℹ (fail \d+)$"),                                            # node --test
    re.compile(r"^# (fail \d+)$"),                                                 # TAP (node --test, tape)
]

FAILCOUNT_RE = re.compile(r"(\d+)\s+(?:tests?\s+)?(?:failed|failures?|errors?)\b|"
                          r"(?<!expected )\b(?:failures?|errors?|failed)\s*[=:]\s*(\d+)|^fail\s+(\d+)$", re.I)


def failure_count(lines):
    """Failed tests counted from every summary line of a run (each cargo test target prints one), or None if the
    run printed no summary with a count. Only compared between runs of the same command."""
    n, seen = 0, False
    for ln in lines:
        s = ln.strip()
        for rx in SUMMARY_RES:
            m = rx.match(s)
            if m:
                for g in FAILCOUNT_RE.finditer(m.group(1)):
                    n += int(next(x for x in g.groups() if x is not None))
                    seen = True
                break
    return n if seen else None


# Summary lines that say how many tests ran, for runners that exit 0 when a name filter matches nothing. The count is
# every "<n> passed|failed ..." in the line (SUM), the pattern's first group, or none at all (0).
SUM = "sum"
RAN_COUNT_RE = re.compile(r"(\d+) (?:passed|failed|measured|xfailed|xpassed|errors?)\b")
RAN_RES = [
    (re.compile(r"^test result: \w+\. "), SUM),                                                    # cargo test
    (re.compile(r"^Summary \[.*\] (\d+)(?:/\d+)? tests? run:"), 1),                                # cargo nextest
    (re.compile(r"^Ran (\d+) tests? in [\d.]+s$"), 1),                                             # unittest
    (re.compile(r"^(?:=+ )?\d+ (?:passed|failed|skipped|x?failed|x?passed|errors?)\b.* in [\d.]+s"), SUM),  # pytest
    (re.compile(r"^Tests:?\s.*(?: total|\(\d+\))$"), SUM),                                         # jest, vitest
    (re.compile(r"^No test(?: files|s)? found, exiting with code 0"), 0),
    (re.compile(r"^ok\s+\S+\s+[\d.]+s\s+\[no tests to run\]"), 0),                                # go
    (re.compile(r"^\?\s+\S+\s+\[no test files\]"), 0),
    (re.compile(r"^(?:ok|FAIL)\s+\S*[A-Za-z]\S*\s+(?:[\d.]+s|\(cached\))"), "one"),
    (re.compile(r"^(?:\[\w+\]\s+)?Tests run: (\d+), Failures:"), 1),                                # Maven
    (re.compile(r"^No test (?:matches the given testcase filter|is available in)"), 0),            # dotnet
    (re.compile(r"^(?:Passed|Failed)!\s+-\s+Failed:.*Total:\s+(\d+)"), 1),
    (re.compile(r"^(\d+) examples?, \d+ failures?"), 1),                                           # rspec
    (re.compile(r"^No tests executed!"), 0),                                                       # phpunit
    (re.compile(r"^No tests were found!!!"), 0),                                                   # ctest
    (re.compile(r"^\d+% tests passed, \d+ tests failed out of (\d+)"), 1),
    (re.compile(r"^(\d+) (?:passing|pass)(?: \([\d.]+m?s\))?$"), 1),                               # mocha, bun
]
NODE_RAN_RE = re.compile(r"^[ℹ#] (?:pass|fail) (\d+)$")
NODE_FILE_PASS_RE = re.compile(r"^(?:✔|ok \d+ -) \S+\.[cm]?[jt]sx?(?: \([\d.]+m?s\))?$")
LEFT_OUT_RE = re.compile(r"(\d+) (?:filtered out|skipped|ignored|deselected)\b")
# What runners print when they found no test at all and exit with an error for it: pytest, unittest (Python 3.12+), jest,
# vitest, mocha, cargo, nextest, node, ctest, phpunit, Maven, Gradle.
NO_TESTS_RE = re.compile(r"^(?:=+ )?(?:no tests ran in |\d+ deselected in )|^NO TESTS RAN|^(?:Error: )?No test(?: files|s)? found\b|"
                         r"^error: no tests? (?:to run|target named )|^Could not find '.*'$|^No tests were found!!!|"
                         r"^No tests executed!|No tests (?:matching pattern .* )?were executed!|No tests found for given includes")


def tests_ran(lines, cmd=""):
    """(tests run, tests a filter left out or that were skipped) according to the runners that printed these lines, or
    None when no line is a summary sci knows."""
    ran, left, seen, node, files = 0, 0, False, None, 0
    for ln in lines:
        s = ln.strip()
        m = NODE_RAN_RE.match(s)
        if m:
            node = (node or 0) + int(m.group(1))
            continue
        files += bool(NODE_FILE_PASS_RE.match(s))
        m = re.match(r"^OK \((?:.*, )?skipped=(\d+)", s)
        if m:  # unittest counts skipped tests as run
            ran, left = ran - int(m.group(1)), left + int(m.group(1))
            continue
        for rx, how in RAN_RES:
            m = rx.match(s)
            if m:
                seen = True
                ran += (sum(int(x) for x in RAN_COUNT_RE.findall(s)) if how == SUM else
                        int(m.group(1)) if how == 1 else 1 if how == "one" else 0)
                left += sum(int(x) for x in LEFT_OUT_RE.findall(s))
                break
    if node is not None:
        # node --test counts a file whose tests a name pattern all left out as one passing test.
        seen, ran = True, ran + node - (files if "--test-name-pattern" in cmd else 0)
    return (max(ran, 0), left) if seen else None

KEY_RE = re.compile(r"^E\s{2,}\S|\b\w*(?:Error|Exception)\b|Traceback \(most recent|panicked at|"
                    r"Segmentation fault|core dumped|\bKilled\b|\bAborted\b|FloatingPointError|"
                    r"RuntimeWarning|not close|Mismatch")


class Run(object):
    def __init__(self, n, cmd, rc, secs, log, timed_out, lines):
        self.n, self.cmd, self.rc, self.secs, self.log, self.timed_out = n, cmd, rc, secs, log, timed_out
        self.ok = (rc == 0 and not timed_out)
        self.lines = lines
        self.ran = tests_ran(lines, cmd)
        self.empty = False  # no test ran, whatever its exit code (set by run_cmd)
        self.note = ""      # what to say before its result (set by run_suite)
        self.had = ""       # of a suite in which no test ran: what ran before (set by judge_suite)
        self.hidden = 0     # failed tests its output reports although it exited 0 (set by run_cmd)
        self.failing = extract_failures(lines)
        self.summary = extract_summary(lines)


def read_log_lines(path, max_bytes=40 * 1024 * 1024):
    try:
        size = os.path.getsize(str(path))
        with open(str(path), "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                data = f.read().split(b"\n", 1)[-1]
            else:
                data = f.read()
    except OSError:
        return []
    text = ANSI_RE.sub("", data.decode("utf-8", "replace")).replace("\r\n", "\n")
    return [ln.rsplit("\r", 1)[-1] for ln in text.split("\n")]


JEST_FILE_RE = re.compile(r"^\s*(FAIL|PASS)\s+(\S+\.[cm]?[jt]sx?)\s*(?:\([\d.]+\s*m?s\))?\s*$")  # jest adds (5.1 s)
JEST_TEST_RE = re.compile(r"^\s+● (.+?)\s*$")                       # "  ● describe › test"
NODE_AT_RE = re.compile(r"^test at (.+?):\d+:\d+\s*$")                   # node --test, spec reporter
NODE_FAIL_RE = re.compile(r"^✖ (.+?)(?: \([\d.]+m?s\))?\s*$")       # "✖ name (1.2ms)"
TAP_DIRECTIVE_RE = re.compile(r"#\s*(?:SKIP|TODO)\b", re.I)


MOCHA_LIST_RE = re.compile(r"^\s+\d+ failing$")
MOCHA_FAIL_RE = re.compile(r"^ +\d+\) (\S.*)$")


def extract_failures(lines):
    """Ids of the failing tests in a runner's output. Jest and `node --test` name a failing test on a line after its
    file, so their ids are `file › test` and `file > test`; a file alone (a suite that did not run) is an id too. Mocha
    lists them at its end without a file, each `describe` title on a line of its own, two spaces deeper."""
    seen, out = set(), []
    jest_file = node_file = mocha = None  # mocha: the title read so far, once its list has begun

    def add(fid):
        if fid and fid not in seen:
            seen.add(fid)
            out.append(fid)
    for ln in list(lines) + [""]:
        if mocha is not None:
            m, deeper = MOCHA_FAIL_RE.match(ln), re.match(r"^ {%d}(\S.*)$" % (5 + 2 * len(mocha)), ln) if mocha else None
            if not deeper and mocha:
                add(" > ".join(mocha).rstrip(":"))
            mocha = mocha + [deeper.group(1)] if deeper else [m.group(1)] if m else []
        elif MOCHA_LIST_RE.match(ln):
            mocha = []
        m = JEST_FILE_RE.match(ln)
        if m:
            jest_file = m.group(2) if m.group(1) == "FAIL" else None
        elif jest_file and JEST_TEST_RE.match(ln) and not ln.strip().startswith("● Console"):
            add("%s › %s" % (jest_file, JEST_TEST_RE.match(ln).group(1)))
            continue
        m = NODE_AT_RE.match(ln)
        if m:
            node_file = m.group(1)
            continue
        if node_file:
            m, f, node_file = NODE_FAIL_RE.match(ln), node_file, None
            if m:
                add("%s > %s" % (f, m.group(1)))
                continue
        for rx, to_id in FAIL_RES:
            m = rx.match(ln)
            if not m:
                continue
            if rx.pattern.startswith(r"^\s*not ok") and TAP_DIRECTIVE_RE.search(ln):
                break  # an expected failure or a skipped test
            add(to_id(m) if to_id else m.group(1))
            break
    return out


CARGO_RESULT_RE = re.compile(r"^test result: (\w+)\. (\d+) passed; (\d+) failed; (\d+) ignored; \d+ measured; "
                             r"(\d+) filtered out")


def extract_summary(lines):
    cargo = [m.groups() for m in (CARGO_RESULT_RE.match(ln.strip()) for ln in lines) if m]
    if len(cargo) > 1:  # one line per test target; the last ones are usually empty doc tests
        n = [sum(int(g[k]) for g in cargo) for k in range(1, 5)]
        return ["test result: %s. %d passed; %d failed; %d ignored; %d filtered out (%d test targets)" % (
            "FAILED" if any(g[0] != "ok" for g in cargo) else "ok", n[0], n[1], n[2], n[3], len(cargo))]
    found = []
    for ln in lines:
        s = ln.strip()
        for rx in SUMMARY_RES:
            m = rx.match(s)
            if m:
                found.append(m.group(1))
                break
    return found[-2:]


@functools.lru_cache(maxsize=None)
def windows_bash():
    """Git for Windows' bash.exe, or None. Never WSL's System32\\bash.exe, which would run the command in Linux."""
    cands = []
    g = shutil.which("git")
    if g:
        root = Path(g).resolve().parent.parent  # <Git>\cmd\git.exe or <Git>\mingw64\bin\git.exe
        for base in (root, root.parent):
            cands += [base / "bin" / "bash.exe", base / "usr" / "bin" / "bash.exe"]
    w = shutil.which("bash")
    if w and not re.search(r"[\\/](?:system32|windowsapps)[\\/]", w, re.I):
        cands.append(Path(w))
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if os.environ.get(var):
            base = Path(os.environ[var])
            cands += [base / "Git" / "bin" / "bash.exe", base / "Programs" / "Git" / "bin" / "bash.exe"]
    for c in cands:
        if c.is_file():
            return str(c)
    return None


def shell_words(cmd):
    """Words and operators of a shell command, or None when its quotes do not match."""
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        return list(lex)
    except ValueError:
        return None


def bare_cmd(cmd):
    """`cmd` without a final `| tail -20` (or head, cat, more, less). sci logs everything and shows the end itself, and
    the pipe would replace the exit code of the tests with its own, which is always 0."""
    while True:
        toks = shell_words(cmd) or []
        at = max([k for k, x in enumerate(toks) if x in ("|", "|&")] or [0])
        if not at or toks[at + 1:at + 2] not in (["tail"], ["head"], ["cat"], ["more"], ["less"]) or not all(
                re.match(r"-|\d", x) for x in toks[at + 2:]):
            return cmd
        cmd = cmd[:cmd.rindex("|")].rstrip()


# Pipe stages that may close the pipe early: `pipefail` would then report the program before them as killed.
EARLY_QUIT_RE = re.compile(r"\|&?\s*(?:head\b|e?grep\s(?:[^|]*\s)?(?:-\w*[qm]|--quiet|--max-count)|sed\s[^|]*q\b|"
                           r"awk\s[^|]*\bexit\b)")


def shell_argv(cfg, cmd):
    """(args, use_shell) for subprocess to run a command string. POSIX: bash -c (else sh). Windows: Git Bash -c,
    else cmd.exe. The `shell` config key overrides: a POSIX shell path, "cmd", "powershell" or "pwsh"."""
    want = ((cfg or {}).get("shell") or "").strip()
    kind = os.path.basename(want).lower()
    kind = kind[:-4] if kind.endswith(".exe") else kind
    if kind == "cmd" or (not want and WINDOWS and not windows_bash()):
        return cmd, True  # Python's own cmd.exe quoting (/c "...") is the one cmd understands
    if kind in ("powershell", "pwsh"):
        enc = base64.b64encode(cmd.encode("utf-16-le")).decode("ascii")
        return [want, "-NoProfile", "-NonInteractive", "-EncodedCommand", enc], False
    if want:
        return [want, "-c", cmd], False
    bash = windows_bash() if WINDOWS else shutil.which("bash")
    if bash and "|" in cmd and not EARLY_QUIT_RE.search(cmd):
        return [bash, "-o", "pipefail", "-c", cmd], False  # a failing test must not hide behind `| grep ...`
    return [bash or "/bin/sh", "-c", cmd], False


def shell_label(cfg):
    args, use_shell = shell_argv(cfg, "")
    return (os.environ.get("COMSPEC") or "cmd.exe") if use_shell else args[0]


def uses_bash(cfg):
    args, use_shell = shell_argv(cfg, "")
    return not use_shell and os.path.basename(args[0]).lower() in ("bash", "bash.exe", "sh", "sh.exe")


def python_argv():
    """How a shell here calls Python 3.8+: python3 on POSIX; py -3, python or python3 on Windows. Each candidate
    is run once, because the Microsoft Store stubs named python/python3 only print an install hint."""
    cands = [["py", "-3"], ["python"], ["python3"]] if WINDOWS else [["python3"], ["python"]]
    for c in cands:
        if not shutil.which(c[0]):
            continue
        try:
            p = subprocess.run(c + ["-c", "import sys; sys.exit(sys.version_info < (3, 8))"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if p.returncode == 0:
            return c
    return None


PY_HINT = ("py -3" if shutil.which("py") else "python") if WINDOWS else "python3"


def self_hint():
    """How to run this very file, for commands sci prints before `.sci/sci` exists."""
    path, home = str(Path(__file__).resolve()), str(Path.home())
    if WINDOWS:
        return '%s "%s"' % (PY_HINT, path)
    if path.startswith(home + os.sep) and shlex.quote(path[len(home):]) == path[len(home):]:
        return "%s ~%s" % (PY_HINT, path[len(home):])
    return "%s %s" % (PY_HINT, shlex.quote(path))


def wait_for(p, timeout):
    """p.wait(timeout) that returns the moment the process ends. Python's own looks only every 50 ms by then, which is
    longer than many a test takes."""
    if WINDOWS:  # there it does not poll
        return p.wait(timeout=timeout)
    waiter = threading.Thread(target=p.wait, daemon=True)
    waiter.start()
    waiter.join(timeout)
    if waiter.is_alive():
        raise subprocess.TimeoutExpired(p.args, timeout)
    return p.returncode


def kill_tree(p):
    try:
        if os.name == "posix":
            os.killpg(p.pid, signal.SIGTERM)
        else:
            # terminate() would end only the shell; its children would keep running and holding the log open
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            if os.name == "posix":
                os.killpg(p.pid, signal.SIGKILL)
            else:
                p.kill()
        except OSError:
            pass
        p.wait()


def next_run_number(store):
    """Run numbers come from the state and the saved logs, so a runner never needs the state lock to number its
    logs (only one runner works at a time: it holds the run lock)."""
    top = max(int(store.st.get("runs") or 0), store.max_run)
    with contextlib.suppress(OSError):
        for p in (store.repo.dir / "runs").glob("*.log"):
            head = p.name.split("-", 1)[0]
            if head.isdigit():
                top = max(top, int(head))
    store.max_run = top + 1
    store.st["runs"] = top + 1
    return top + 1


def run_cmd(store, cmd, kind, task_id=None, timeout=900):
    """Run a shell command from the repo root; full output goes to .sci/runs/, never to the screen."""
    cfg, repo = store.cfg, store.repo
    judged = kind in ("check", "verify", "regress", "baseline", "build")
    if judged:
        cmd = bare_cmd(cmd)
    n = next_run_number(store)
    runs = repo.dir / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    log = runs / ("%04d-%s%s.log" % (n, kind, ("-" + task_id) if task_id else ""))
    env = dict(os.environ)
    for k in ("FORCE_COLOR", "CLICOLOR_FORCE"):
        env.pop(k, None)
    env.update({"NO_COLOR": "1", "PY_COLORS": "0", "TERM": "dumb", "CLICOLOR": "0",
                "CARGO_TERM_COLOR": "never", "GTEST_COLOR": "no", "SCI_HARNESS": "1",
                "PYTHONUNBUFFERED": "1"})
    args, use_shell = shell_argv(cfg, cmd)
    t0 = time.time()
    timed_out = False
    with open(str(log), "wb") as f:
        f.write(("$ %s\n" % cmd).encode("utf-8"))
        f.flush()
        try:
            p = subprocess.Popen(args, shell=use_shell, cwd=str(repo.root), stdout=f, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, env=env, start_new_session=(os.name == "posix"))
        except OSError as e:
            f.write(("sci: could not start command: %s\n" % e).encode("utf-8"))
            p = None
        rc = 127
        if p is not None:
            job_update(child=p.pid, log=str(log))
            try:
                rc = wait_for(p, timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                kill_tree(p)
                rc = 124
                f.write(("\nsci: TIMEOUT after %ss; process group killed\n" % timeout).encode("utf-8"))
            except KeyboardInterrupt:
                kill_tree(p)
                raise
            finally:
                job_update(child=None)
    secs = time.time() - t0
    keep = int(cfg.get("keep_runs") or 80)
    old = sorted(runs.glob("*.log"))
    for stale in old[:-keep] if len(old) > keep else []:
        with contextlib.suppress(OSError):
            stale.unlink()
    r = Run(n, cmd, rc, secs, log, timed_out, read_log_lines(log))
    suite, one = kind in ("regress", "baseline"), kind in ("check", "verify")
    if r.ok and r.ran and r.ran[0] == 0 and (suite or one):
        r.ok, r.empty = suite, True  # for a suite judge_suite decides
    elif (suite or one) and not (r.ok or timed_out or r.failing or r.ran and r.ran[0]):
        r.empty = any(NO_TESTS_RE.search(ln.strip()) for ln in r.lines[1:]) and not failure_count(r.lines)
    elif r.ok and judged and failure_count(r.lines):
        r.ok, r.hidden = False, failure_count(r.lines)
    return r


def left_out(r):
    return " (%d filtered out or skipped)" % r.ran[1] if r.ran and r.ran[1] else ""


def empty_text(r):
    if r.had:
        return ("NO TEST RAN: the suite ran %s before. Were they moved, or does something (a skip, a filter, a setting) leave "
                "them all out%s? If another command runs them now: .sci/sci config set regress_cmd \"<command>\""
                % (r.had, left_out(r)))
    return ("NO TEST RAN: %s ran 0 tests%s, so it proves nothing. Write the "
            "test it names, or correct the name (.sci/sci task amend <ID> --verify \"...\" --reason \"...\"). In Rust, "
            "tests in a file that no `mod` line declares are never compiled."
            % ("the test runner" if r.rc else "the command exited 0, but its test runner", left_out(r)))


def report_run(repo, cfg, r, label, quiet_pass=False):
    head = "%s %s: exit %d in %.1fs | log %s" % ("PASS" if r.ok else "FAIL", label, r.rc, r.secs, repo.rel(r.log))
    if r.timed_out:
        head += " | TIMED OUT (killed). Use a narrower command or raise check_timeout/verify_timeout."
    out = [head, "  $ " + trunc(r.cmd, 220)]
    if r.empty:
        out.append("  " + empty_text(r))
    if r.hidden:
        out.append("  EXIT 0 HIDES A FAILURE: the output reports %d failed test(s), but something after the tests "
                   "(`|| true`, `; echo ...`, a script without `set -e`) replaced their exit code. sci counts this as "
                   "FAIL. Give sci the bare test command: .sci/sci task amend <ID> --verify \"...\" --reason \"...\""
                   % r.hidden)
    if r.summary:
        out.append("  summary: " + " | ".join(trunc(s, 120) for s in r.summary))
    if r.ok and quiet_pass:
        return out
    if r.failing:
        more = " ..." if len(r.failing) > 12 else ""
        out.append("  failing (%d): %s%s" % (len(r.failing), ", ".join(r.failing[:12]), more))
    prefix = str(repo.root.resolve()) + os.sep
    body = [ln.replace(prefix, "") for ln in r.lines[1:] if ln.strip()]
    n = int(cfg.get("tail_lines") or 25)
    if not r.ok:
        if len(body) <= n + 15:
            out.append("  --- output (%d lines) ---" % len(body))
            out += ["  | " + trunc(ln, 220) for ln in body]
        else:
            key, seen = [], set()
            for ln in body[:-n]:
                if KEY_RE.search(ln) and ln not in seen:
                    seen.add(ln)
                    key.append("  | " + trunc(ln, 220))
                    if len(key) >= 15:
                        break
            if key:
                out.append("  --- key lines (of %d) ---" % len(body))
                out += key
            out.append("  --- last %d lines ---" % n)
            out += ["  | " + trunc(ln, 220) for ln in body[-n:]]
        out.append("  (full log: .sci/sci out %d --grep <pattern>)" % r.n)
        if WINDOWS and "\\" in r.cmd and uses_bash(cfg):
            out.append("  note: sci runs commands with bash (%s), where \\ is an escape character. Write paths "
                       "with forward slashes: tests/test_x.py" % shell_label(cfg))
    else:
        out += ["  | " + trunc(ln, 220) for ln in body[-3:]]
    return out


# --------------------------------------------------------------------------- test-weakening guard

SKIP_RE = re.compile(
    r"@pytest\.mark\.(?:skip|skipif|xfail)\b|\bpytest\.(?:skip|xfail|importorskip)\s*\(|"
    r"@unittest\.(?:skip|skipIf|skipUnless|expectedFailure)\b|\bself\.skipTest\s*\(|"
    r"\braise\s+(?:unittest\.)?SkipTest\b|\b(?:it|describe|test|suite|bench)\.(?:skip|todo|skipIf|fails)\b|"
    r"\bx(?:it|describe|test)\s*\(|#\[ignore\b|\bt\.Skip(?:Now|f)?\s*\(|@test_skip\b|"
    r"@test_broken\b|@Disabled\b|@Ignore\b|\bGTEST_SKIP\b|\bDISABLED_\w+|\bSkip\s*=|\[Ignore\b|"
    r"markTest(?:Skipped|Incomplete)\s*\(|\b(?:it|describe|test|context)\.only\s*\(|\bf(?:it|describe)\s*\(")
ASSERT_RE = re.compile(r"\b[aA]ssert\w*|\bexpect\s*\(|\bASSERT_\w+|\bEXPECT_\w+|@test\b|\bisapprox\b|"
                       r"\bcheck_close\b|\ballclose\b|\bisclose\b|\bapprox\s*\(|\bshould\b|"
                       r"\bt\.(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)\s*\(|\bprop_assert\w*")
TRIVIAL_RE = re.compile(r"^\s*(?:assert\s+(?:True|1)\s*(?:#.*)?$|self\.assert(?:True|_)\(\s*(?:True|1)\s*\)|"
                        r"expect\(\s*true\s*\)|@test\s+true\b|assert!\(\s*true\s*\))")
DEAD_RE = re.compile(r"^\s*(?:\}\s*else\s+)?if\s*(?:\(\s*(?:false|0)\s*\)|false\b)")  # Rust, Go, JS, C: `if false {`
TOL_KEYS = (r"rtol|atol|rel_tol|abs_tol|rel|abs|tol|tolerance|eps|epsilon|delta|places|decimal|significant|ulps?|"
            r"maxulp|max_relative|max_ulps|max_abs_diff")
TOL_RE = re.compile(r"\b(%s)\s*[=:]\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eEdD][-+]?\d+)?)" % TOL_KEYS, re.I)
TOL_KEY_RE = re.compile(r"\b(%s)\s*[=:](?!=)" % TOL_KEYS, re.I)
CLOSE_TO_RE = re.compile(r"\b(toBeCloseTo)\(\s*[^,()]+,\s*(\d+)\s*\)")  # jest/vitest: the number of digits
DIGIT_TOLS = ("places", "decimal", "significant", "tobecloseto")
NUM_RE = re.compile(r"(?<![\w.])[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eEdD][-+]?\d+)?(?![\w.])")


def _num(s):
    try:
        return float(s.replace("d", "e").replace("D", "e"))
    except ValueError:
        return None


def parse_hunks(diff_text):
    hunks, cur = [], None
    for ln in diff_text.splitlines():
        if ln.startswith("diff --git"):
            cur = None
        elif ln.startswith("@@"):
            cur = {"rem": [], "add": []}
            hunks.append(cur)
        elif cur is not None:
            if ln.startswith("-"):
                cur["rem"].append(ln[1:])
            elif ln.startswith("+"):
                cur["add"].append(ln[1:])
    return hunks


def tol_values(lines):
    vals = {}
    for ln in lines:
        for m in list(TOL_RE.finditer(ln)) + list(CLOSE_TO_RE.finditer(ln)):
            v = _num(m.group(2))
            if v is not None:
                vals.setdefault(m.group(1).lower(), []).append(v)
    return vals


def _strip_tols(ln):
    ln = CLOSE_TO_RE.sub(lambda m: m.group(0)[:m.start(2) - m.start(0)] + "#)", ln)
    return " ".join(TOL_RE.sub(lambda m: m.group(1).lower() + "=#", ln).split())


CMP_RE = re.compile(r"<=|>=|==|!=|<|>")


def _skeleton(ln):
    """The line with numbers and comparison operators blanked: `err < 1e-6` and `err <= 1e-1` look the same."""
    return " ".join(CMP_RE.sub("<op>", NUM_RE.sub("#", ln)).split())


def pair_lines(rem, add):
    """Pair each removed line with the most similar added line of the same hunk (not by position, so an inserted
    comment does not shift the pairs)."""
    if len(rem) * len(add) > 2500:
        return list(zip(rem, add))
    cands = sorted(((difflib.SequenceMatcher(None, a, b).ratio(), i, j) for i, a in enumerate(rem)
                    for j, b in enumerate(add)), reverse=True)
    used_r, used_a, pairs = set(), set(), []
    for ratio, i, j in cands:
        if ratio < 0.6:
            break
        if i not in used_r and j not in used_a:
            used_r.add(i)
            used_a.add(j)
            pairs.append((i, rem[i], add[j]))
    return [(a, b) for _, a, b in sorted(pairs)]


def _looser(k, o, n):
    return min(n) < min(o) if k in DIGIT_TOLS else max(n) > max(o)


def _swallows_failures(node):
    """A try statement whose handler catches assertion failures without re-raising."""
    if not isinstance(node, ast.Try) or not any(isinstance(x, ast.Assert) or (
            isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute) and x.func.attr.startswith("assert"))
            for b in node.body for x in ast.walk(b)):
        return False
    def fails(body):  # raise, self.fail(...) or pytest.fail(...)
        return any(isinstance(x, ast.Raise) or (isinstance(x, ast.Call) and getattr(x.func, "attr",
                   getattr(x.func, "id", "")) == "fail") for b in body for x in ast.walk(b))
    if fails(node.orelse):
        return False  # "this must fail" pattern
    for h in node.handlers:
        names = [h.type] if not isinstance(h.type, ast.Tuple) else list(h.type.elts)
        catches = h.type is None or any(getattr(x, "id", getattr(x, "attr", "")) in
                                        ("AssertionError", "Exception", "BaseException") for x in names)
        if catches and not fails(h.body):
            return True
    return False


def _const_truth(node):
    """True/False for a constant condition (`True`, `0`, `not True`), else None."""
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        v = _const_truth(node.operand)
        return None if v is None else not v
    return None


def _cond_text(node):
    if isinstance(node, ast.UnaryOp):
        return "not " + _cond_text(node.operand)
    return repr(getattr(node, "value", "?"))


def py_test_issues(text):
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()
    issues = set()

    def target_name(t):
        if isinstance(t, ast.Name):
            return t.id
        if isinstance(t, ast.Attribute):
            return "%s.%s" % (target_name(t.value) or "?", t.attr)
        return None

    def replaced(body):
        """Names a test file imports and then binds to something else, so its tests check that instead."""
        origin = {}
        for node in body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                src = "" if isinstance(node, ast.Import) else "%s%s." % ("." * node.level, node.module or "")
                got = [(a.asname or a.name.split(".")[0], src + (a.name if a.asname or src else a.name.split(".")[0]))
                       for a in node.names if a.name != "*"]
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                got = [(node.name, None)]
            else:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
                got = [(x.id, None) for t in targets for x in ast.walk(t) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)]
            for name, src in got:
                if name in origin and origin[name] != src:
                    issues.add("`%s`, imported as %s, is replaced by %s further down" % (name, origin[name], src or "another definition"))
                elif src:
                    origin[name] = src

    def scan(body, where):
        seen, classes = set(), set()
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                if node.name in seen:
                    issues.add("%s is defined twice in %s (the later definition silently replaces the earlier test)"
                               % (node.name, where))
                seen.add(node.name)
                for stmt in node.body[:-1]:
                    if isinstance(stmt, ast.Return):
                        issues.add("early `return` in %s turns the rest of the test into dead code" % node.name)
                        break
                for sub in ast.walk(node):
                    if isinstance(sub, ast.If) and _const_truth(sub.test) is False:
                        issues.add("`if %s:` block in %s never runs" % (_cond_text(sub.test), node.name))
                    elif (isinstance(sub, ast.If) and _const_truth(sub.test) is True
                          and any(isinstance(x, ast.Return) for x in sub.body)):
                        issues.add("early `return` in %s turns the rest of the test into dead code" % node.name)
                    elif _swallows_failures(sub):
                        issues.add("try/except in %s catches assertion failures without re-raising" % node.name)
            elif isinstance(node, ast.ClassDef):
                if node.name in classes:
                    issues.add("class %s is defined twice in %s (the later definition silently replaces the earlier "
                               "tests)" % (node.name, where))
                classes.add(node.name)
                scan(node.body, "class " + node.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.Delete)):
                targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
                for t in targets:
                    name = target_name(t)
                    last = (name or "").rsplit(".", 1)[-1]
                    if name and (last.startswith("test") and ("." in name or last in seen)
                                 or (isinstance(node, ast.Delete) and name in classes)):
                        issues.add("%s is %s in %s (the test no longer runs as written)"
                                   % (name, "deleted" if isinstance(node, ast.Delete) else "replaced by an assignment",
                                      where))

    replaced(tree.body)
    scan(tree.body, "the module")
    return issues


# --------------------------------------------------------------------------- tests inside source files (Rust)
#
# Rust unit tests live in the file they test: `#[cfg(test)] mod tests { ... }` and `#[test]` functions. Such a file
# is code the task changes, so it cannot be locked whole; its test regions are locked, protected and checked for
# weakening instead, while the code around them stays editable.

RS_IDENT = re.compile(r"[A-Za-z0-9_]")
RS_RAW_RE = re.compile(r'[bc]?r(#*)"')
RS_CFG_TEST_RE = re.compile(r"#\[\s*cfg\s*\((?P<arg>[^\]]*)\)\s*\]")
RS_TEST_ATTR_RE = re.compile(r"#\[\s*(?P<path>(?:\w+\s*::\s*)*\w+)")
RS_TEST_ATTRS = ("test", "rstest", "quickcheck", "wasm_bindgen_test", "test_case", "proptest", "bench")
RS_PROPTEST_RE = re.compile(r"\bproptest\s*!\s*\{")
REGION_SEP = "// ---- sci: next test region ----"


def rust_mask(text):
    """`text` with comments, string and char literals blanked (newlines kept), so braces and attributes can be
    found with plain searches."""
    out, i, n = list(text), 0, len(text)

    def blank(a, b):
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = " "
    while i < n:
        c = text[i]
        if c == "/" and text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif c == "/" and text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            blank(i, j)
            i = j
        elif c in "rbc" and (i == 0 or not RS_IDENT.match(text[i - 1])) and RS_RAW_RE.match(text, i):
            m = RS_RAW_RE.match(text, i)
            end = text.find('"' + m.group(1), m.end())
            end = n if end < 0 else end
            blank(m.end(), end)
            i = end + 1 + len(m.group(1))
        elif c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            blank(i + 1, j)
            i = j + 1
        elif c == "'":
            if i + 1 < n and text[i + 1] == "\\":
                j = text.find("'", i + 3)  # past the escaped character: '\'' and '\\' end at i + 3
                j = n if j < 0 else j
                blank(i + 1, j)
                i = j + 1
            elif i + 2 < n and text[i + 2] == "'":
                blank(i + 1, i + 2)
                i += 3
            else:
                i += 1  # a lifetime
        else:
            i += 1
    return "".join(out)


def _rs_item_end(m, start):
    """End offset of the item that starts at `start` in masked text `m`: its matching `}` or its `;`."""
    depth, i, n = 0, start, len(m)
    while i < n:
        c = m[i]
        if c in "([":
            depth += 1
        elif c in ")]":
            depth -= 1
        elif c == ";" and depth <= 0:
            return i + 1
        elif c == "{" and depth <= 0:
            d = 0
            while i < n:
                if m[i] == "{":
                    d += 1
                elif m[i] == "}":
                    d -= 1
                    if d == 0:
                        return i + 1
                i += 1
            return n
        i += 1
    return n


def _rs_skip_attrs(m, i):
    """Offset of the item after the attributes at `i` (each `#[...]`, brackets balanced)."""
    n = len(m)
    while True:
        while i < n and m[i].isspace():
            i += 1
        if not m.startswith("#[", i):
            return i
        depth = 0
        while i < n:
            if m[i] == "[":
                depth += 1
            elif m[i] == "]":
                depth -= 1
                if depth == 0:
                    i += 1
                    break
            i += 1


def _rs_attrs_start(m, i):
    """Offset of the first outer attribute of the item whose attribute at `i` is one of them. Attributes may come in
    any order, so `#[cfg(feature = "x")]` or `#[ignore]` above `#[cfg(test)]` or `#[test]` belongs to the tests."""
    while True:
        j = i - 1
        while j >= 0 and m[j].isspace():
            j -= 1
        if j < 0 or m[j] != "]":
            return i
        depth, k = 0, j
        while k >= 0:
            if m[k] == "]":
                depth += 1
            elif m[k] == "[":
                depth -= 1
                if depth == 0:
                    break
            k -= 1
        if k <= 0 or m[k - 1] != "#":
            return i
        i = k - 1


def _rs_path_start(m, i):
    """Offset where the macro path ending at `i` starts: `proptest::proptest!` begins at its first `proptest`."""
    while True:
        j = i
        while j > 0 and m[j - 1].isspace():
            j -= 1
        if j < 2 or m[j - 2:j] != "::":
            return i
        colon = j = j - 2
        while j > 0 and m[j - 1].isspace():
            j -= 1
        k = j
        while k > 0 and (m[k - 1].isalnum() or m[k - 1] == "_"):
            k -= 1
        if k == j:
            return colon  # `::proptest::proptest!`: a path from the crate root
        i = k


def rust_test_spans(text, v=REGIONS_V):
    """[(start, end)] character spans of the test code in Rust source: items under #[cfg(test)], functions with a
    test attribute (#[test], #[tokio::test], #[rstest], #[test_case(..)] ...) and proptest! blocks. A span starts at
    the item's first attribute. `v` cuts them as an earlier sci did: 1 (sci 3.4.0) at the test attribute, 2 (3.4.1)
    a proptest! block at the macro name, without the attributes above it."""
    if "test" not in text:
        return []
    m = rust_mask(text)
    spans = []
    first = (lambda i: i) if v < 2 else (lambda i: _rs_attrs_start(m, i))
    for a in RS_CFG_TEST_RE.finditer(m):
        arg = a.group("arg")
        if re.search(r"\btest\b", arg) and not re.search(r"\bnot\s*\(\s*test\b", arg):
            spans.append((first(a.start()), _rs_item_end(m, _rs_skip_attrs(m, a.start()))))
    for a in RS_TEST_ATTR_RE.finditer(m):
        last = re.split(r"\s*::\s*", a.group("path"))[-1]
        if last in RS_TEST_ATTRS or last.startswith("test_"):
            spans.append((first(a.start()), _rs_item_end(m, _rs_skip_attrs(m, a.start()))))
    for a in RS_PROPTEST_RE.finditer(m):
        spans.append((first(_rs_path_start(m, a.start())) if v >= 3 else a.start(), _rs_item_end(m, a.start())))
    spans.sort()
    merged = []
    for s_, e in spans:
        if merged and s_ <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s_, e))
    return merged


RS_ITEM_HEAD_RE = re.compile(r"\s*(?:pub(?:\s*\([^)]*\))?\s+)?(?:default\s+)?(?:const\s+)?(?:async\s+)?(?:unsafe\s+)?"
                             r"(?:extern\s+\"[^\"]*\"\s+)?(fn|mod)\s+([A-Za-z_]\w*)")
RS_OFF_ATTR_RE = re.compile(r"^#\[\s*(?:cfg_attr\b|cfg\s*\((?!\s*test\s*\)\s*\])|should_panic\b)")


def _rs_attr_end(m, i):
    """End offset of the attribute `#[...]` at `i` in masked text (brackets balanced)."""
    depth, n = 0, len(m)
    while i < n:
        if m[i] == "[":
            depth += 1
        elif m[i] == "]":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def rust_item_attrs(text):
    """{"fn name" | "mod name" (#2 for a repeated name): set of its outer attributes} for the items of Rust code."""
    m = rust_mask(text)
    found, seen, i, n = {}, {}, 0, len(m)
    while True:
        i = m.find("#[", i)
        if i < 0:
            return found
        attrs, j = set(), i
        while m.startswith("#[", j):
            e = _rs_attr_end(m, j)
            attrs.add(" ".join(text[j:e].split()))
            j = e
            while j < n and m[j].isspace():
                j += 1
        head = RS_ITEM_HEAD_RE.match(m, j)
        if head:
            key = "%s %s" % head.groups()
            seen[key] = seen.get(key, 0) + 1
            found.setdefault(key if seen[key] == 1 else "%s #%d" % (key, seen[key]), attrs)
        i = max(j, i + 2)


def rust_attr_issues(old_text, new_text):
    """An existing Rust test or test module that gained an attribute that can switch it off or invert it:
    #[cfg(feature = "x")] (or any cfg but `test`), #[cfg_attr(...)], #[should_panic]. New tests may carry them."""
    old, new = rust_item_attrs(old_text), rust_item_attrs(new_text)
    issues = []
    for key in sorted(set(old) & set(new)):
        for a in sorted(new[key] - old[key]):
            if RS_OFF_ATTR_RE.match(a):
                issues.append("%s added to existing %s (it may no longer run, or pass when it fails)" % (a, key))
    return issues


def has_inline_tests(path):
    """Whether files like `path` can hold tests inside source code that sci finds (Rust)."""
    return path.endswith(".rs")


def test_region_text(path, text, v=REGIONS_V):
    """The test code inside source file `path` (whole lines), regions separated by REGION_SEP; '' if none. `v`: as
    rust_test_spans."""
    if text is None or not has_inline_tests(path):
        return ""
    blocks = []
    for s_, e in rust_test_spans(text, v):
        a = text.rfind("\n", 0, s_) + 1
        b = text.find("\n", e)
        blocks.append(text[a:len(text) if b < 0 else b].rstrip("\n"))
    return ("\n%s\n" % REGION_SEP).join(blocks)


def splice_regions(path, text, regions):
    """`text` with its test regions replaced by `regions` (a test_region_text), or None if they do not line up."""
    want = regions.split("\n%s\n" % REGION_SEP) if regions else []
    spans = rust_test_spans(text)
    if len(spans) != len(want):
        return None
    out, pos = [], 0
    for (s_, e), block in zip(spans, want):
        a = text.rfind("\n", 0, s_) + 1
        b = text.find("\n", e)
        b = len(text) if b < 0 else b
        out += [text[pos:a], block]
        pos = b
    out.append(text[pos:])
    return "".join(out)


def weakening_issues(path, hunks, old_text=None, new_text=None, strict=False):
    """Signs that an existing test was weakened. strict=True also flags any changed/removed line."""
    issues = []
    rem = [ln for h in hunks for ln in h["rem"]]
    add = [ln for h in hunks for ln in h["add"]]
    if strict and rem:
        issues.append("%d existing line(s) changed or removed" % len(rem))
    for ln in add:
        if SKIP_RE.search(ln):
            issues.append("skip/xfail added: " + trunc(ln.strip(), 90))
        if TRIVIAL_RE.search(ln):
            issues.append("trivial assertion added: " + trunc(ln.strip(), 90))
        if DEAD_RE.search(ln):
            issues.append("block that never runs added: " + trunc(ln.strip(), 90))
    kr, ka = {}, {}  # numeric tolerances removed vs tolerance keywords (any value) added
    for lines, d, rxs in ((rem, kr, (TOL_RE, CLOSE_TO_RE)), (add, ka, (TOL_KEY_RE, CLOSE_TO_RE))):
        for ln in lines:
            for rx in rxs:
                for m in rx.finditer(ln):
                    d[m.group(1).lower()] = d.get(m.group(1).lower(), 0) + 1
    for k in sorted(kr):
        if ka.get(k, 0) < kr[k]:
            issues.append("tolerance removed: %s (the default may be looser)" % k)
    n_rem = sum(len(ASSERT_RE.findall(ln)) for ln in rem)
    n_add = sum(len(ASSERT_RE.findall(ln)) for ln in add)
    if n_rem > n_add:
        issues.append("%d assertion(s) removed" % (n_rem - n_add))
    old_t, new_t = tol_values(rem), tol_values(add)
    for k in sorted(set(old_t) & set(new_t)):
        o, n = old_t[k], new_t[k]
        if _looser(k, o, n):
            pick = min if k in DIGIT_TOLS else max
            issues.append("tolerance loosened: %s %g -> %g" % (k, pick(o), pick(n)))
    for h in hunks:
        for a, b in pair_lines(h["rem"], h["add"]):
            # line by line too: a looser tolerance elsewhere in the file must not hide this one
            old_t, new_t = tol_values([a]), tol_values([b])
            for k in sorted(set(old_t) & set(new_t)):
                if _looser(k, old_t[k], new_t[k]):
                    pick = min if k in DIGIT_TOLS else max
                    issues.append("tolerance loosened: %s %g -> %g" % (k, pick(old_t[k]), pick(new_t[k])))
            if not (ASSERT_RE.search(a) or ASSERT_RE.search(b) or TOL_RE.search(a)):
                continue
            if _skeleton(a) != _skeleton(b):
                continue
            if NUM_RE.findall(a) == NUM_RE.findall(b):
                continue
            if _strip_tols(a) == _strip_tols(b):
                continue  # only tolerance values changed; handled by the tolerance rule above
            issues.append("number changed in an existing assertion: `%s` -> `%s`"
                          % (trunc(a.strip(), 70), trunc(b.strip(), 70)))
    if new_text is not None and path.endswith(".py"):
        issues += sorted(py_test_issues(new_text) - py_test_issues(old_text or ""))
    if new_text is not None and old_text is not None and path.endswith(".rs"):
        issues += rust_attr_issues(old_text, new_text)
    out = []
    for i in issues:
        if i not in out:
            out.append(i)
    return out


_EOL = r"[ \t]*\r?(?:\n|\Z)"
RS_USE_RE = re.compile(r"^[ \t]*(?:pub(?:\s*\([^()]*\))?\s+)?use\s+([^;]+);" + _EOL, re.M)
JS_IMPORT_RE = re.compile(r"^[ \t]*(?:import\b([^'\"`;=()]*)|(?:const|let|var)\s+([\w$]+|\{[^{}]*\})\s*=\s*(?:await\s+)?"
                          r"(?:require|import)\s*\(\s*)(['\"])([^'\"\n]+)\3[ \t]*\)?[ \t]*;?[ \t]*(?://[^\n]*)?" + _EOL, re.M)
GO_IMPORT_RE = re.compile(r"^import[ \t]*(?:\(([^()]*)\)|((?:[\w.]+[ \t]+)?\"[^\"\n]+\"))" + _EOL, re.M)


def rust_use_names(tree, prefix=""):
    """Every (name, full path) that the tree of a `use` item brings in: `a::{b, c as d}` -> (b, a::b), (d, a::c)."""
    head, brace, rest = tree.partition("{")
    if not brace:
        full, _, alias = (prefix + " ".join(tree.split())).partition(" as ")
        full = full.replace(" ", "")
        return {(alias or full.rsplit("::", 1)[-1], full)} if tree.strip() else set()
    found, depth, item = set(), 0, ""
    for c in rest[:rest.rfind("}")] + ",":
        depth += (c == "{") - (c == "}")
        if c == "," and not depth:
            found |= rust_use_names(item, prefix + "".join(head.split()))
            item = ""
        else:
            item += c
    return found


def imports_of(path, text):
    """What the import statements of a test file bring in, as (name, where it comes from), and the text without these
    statements; None where sci does not read imports."""
    found, cut = set(), []
    if path.endswith(".py"):
        try:
            nodes = [n for n in ast.walk(ast.parse(text)) if isinstance(n, (ast.Import, ast.ImportFrom))]
        except (SyntaxError, ValueError):
            return None
        lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+", text)
        for n in nodes:
            src = "" if isinstance(n, ast.Import) else "%s%s:" % ("." * n.level, n.module or "")
            found |= {(a.asname or a.name, src + a.name) for a in n.names}
            a, b = n.lineno - 1, n.end_lineno - 1
            tail = lines[b].encode("utf-8")[n.end_col_offset:].decode("utf-8", "replace").strip()
            if not lines[a][:n.col_offset].strip() and (not tail or tail.startswith("#")):
                cut.append((a, b + 1))  # alone on its lines
        for a, b in sorted(cut, reverse=True):
            del lines[a:b]
        return found, "".join(lines)
    if path.endswith(".rs"):
        spans = list(RS_USE_RE.finditer(rust_mask(text)))
        found = {x for m in spans for x in rust_use_names(m.group(1))}
    elif re.search(r"\.[cm]?[jt]sx?$", path):
        spans = list(JS_IMPORT_RE.finditer(text))
        for m in spans:
            src = m.group(4)
            words = re.sub(r"//[^\n]*|/\*.*?\*/", " ", re.sub(r"\bfrom\s*$", "", m.group(1) or m.group(2) or ""), flags=re.S)
            braces = re.search(r"\{([^{}]*)\}", words)
            named = braces.group(1).split(",") if braces else []
            found |= {("", src)} | {(" ".join(x.split()), src + sep) for sep, xs in (
                (" {}", named), ("", re.sub(r"\{[^{}]*\}", "", words).split(","))) for x in xs if x.strip()}
    elif path.endswith(".go"):
        spans = list(GO_IMPORT_RE.finditer(text))
        found = {(" ".join(x.split()), "") for m in spans for x in re.split(r"[\n;]", m.group(1) or m.group(2)) if x.strip()}
    else:
        return None
    for m in reversed(spans):
        text = text[:m.start()] + text[m.end():]
    return found, text


def guard_issues(path, old, new):
    """What an edit did to a guarded test: [] when it only added lines, or changed nothing but comments, layout or
    imports that still bring in the same things from the same places; else what weakening_issues finds, any other
    changed line included."""
    def same(a, b):
        return a == b or (path.endswith((".py", ".rs")) and same_syntax(a, b, path=path))
    if same(old, new):
        return []
    a, b, hunks = imports_of(path, old), imports_of(path, new), []
    was, now = (a[1], b[1]) if a and b and a[0] <= b[0] else (old, new)
    if not same(was, now):
        hunks = parse_hunks("\n".join(difflib.unified_diff(was.splitlines(), now.splitlines(), lineterm="", n=0)))
    return weakening_issues(path, hunks, old, new, strict=True)


def weakened_tests(repo, cfg, base, tree, path):
    """What got weaker in the tests of `path` (a test file, or source code with tests inside) between the snapshots `base`
    and `tree`, which holds the files as they are now: see weakening_issues. [] when `base` had no test there."""
    old, new = blob_text(repo, base, path), read_text(repo.root / path)
    if old is None:
        return []
    if has_inline_tests(path) and not is_test(path, cfg):
        old, new = test_region_text(path, old), test_region_text(path, new)
        diff = "\n".join(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0)) if old else ""
        if not diff:
            return []
    else:
        diff = tree_diff_text(repo, base, tree, path)
    return weakening_issues(path, parse_hunks(diff), old, new)


def guarded_version(st, t, path):
    """(sha of its guarded content, True if that is only the tests inside it, owning task) or None: what the guard
    compares `path` with, unless the active task unlocked it."""
    if t and path in (t.get("unlocked") or []):
        return None
    for kind, region in (("locked", False), ("locked_regions", True)):
        if t and path in (t.get(kind) or {}):
            return t[kind][path], region, t["id"]
    for kind, region in (("protected", False), ("protected_regions", True)):
        info = (st.get(kind) or {}).get(path)
        if info and (st.get("acks") or {}).get(path) is None:
            return info["sha"], region, info["task"]
    return None


def protected_copy_path(repo, sha):
    """The saved copy of a locked test or a golden. The one in the git directory outlives the loss of .sci/."""
    p, kept = repo.dir / "protected" / sha, repo.backup_dir / "protected" / sha
    return kept if not p.exists() and kept.exists() else p


def viol(kind, path=None, detail="", task=None):
    return {"kind": kind, "path": path, "detail": detail, "task": task}


def fmt_viol(v):
    if isinstance(v, str):
        return v
    s = v["kind"]
    if v.get("task") and v["kind"].startswith("PROTECTED"):
        s += " (locked by %s)" % v["task"]
    if v.get("path"):
        s += ": " + v["path"]
    if v.get("detail"):
        s += ": " + v["detail"]
    return s


def run_guard(repo, st, cfg, t, cur_tree):
    """Return a list of violations (dicts, see viol()). Empty list means clean."""
    found = []
    for task in st["tasks"]:
        if task.get("spec_hash") and spec_hash(task) != task["spec_hash"]:
            found.append(viol("SPEC CHANGED OUTSIDE sci", None,
                              "%s verify/invariants were edited by hand" % task["id"], task["id"]))
    acks = st.get("acks") or {}
    checked = set(t.get("unlocked") or []) if t else set()  # unlocked for this task: open until `done`
    ign = cfg.get("ignore_globs") or []
    checked |= set(p for p in list((t or {}).get("locked") or {}) + list((t or {}).get("locked_regions") or {}) +
                   list(st.get("protected") or {}) + list(st.get("protected_regions") or {}) if match_any(p, ign))
    if t:
        for p, h in sorted((t.get("locked") or {}).items()):
            if p in checked:
                continue
            checked.add(p)
            cur = file_sha(repo.root / p)
            if cur == h:
                continue
            old = read_text(protected_copy_path(repo, h))
            if cur is None or old is None:
                found.append(viol("LOCKED FILE DELETED" if cur is None else "LOCKED FILE CHANGED", p, "", t["id"]))
                continue
            found += [viol("LOCKED FILE CHANGED", p, issue, t["id"])
                      for issue in guard_issues(p, old, read_text(repo.root / p))]
    for p, info in sorted((st.get("protected") or {}).items()):
        if p in checked:
            continue
        checked.add(p)
        cur = file_sha(repo.root / p)
        if cur == info["sha"] or (cur is not None and acks.get(p) == cur):
            continue
        if cur is None:
            found.append(viol("PROTECTED TEST DELETED", p, "", info["task"]))
            continue
        old = read_text(protected_copy_path(repo, info["sha"]))
        new = read_text(repo.root / p)
        if old is None:
            found.append(viol("PROTECTED TEST CHANGED", p, "", info["task"]))
            continue
        for issue in guard_issues(p, old, new):
            found.append(viol("PROTECTED TEST CHANGED", p, issue, info["task"]))
    # Tests inside source files (Rust): locked by this task or protected by an earlier one. Like protected files,
    # new tests may be added; existing lines may not change.
    regions = {}
    for p, info in sorted((st.get("protected_regions") or {}).items()):
        regions[p] = (info["sha"], "PROTECTED TESTS CHANGED", info["task"])
    if t:
        for p, h in sorted((t.get("locked_regions") or {}).items()):
            regions[p] = (h, "LOCKED TESTS CHANGED", t["id"])
    for p, (h, kind, owner) in sorted(regions.items()):
        if p in checked:
            continue
        checked.add(p)
        text = read_text(repo.root / p)
        cur = test_region_text(p, text)
        if text is not None and sha256_text(cur) == h:
            continue
        if text is None or not cur:
            found.append(viol(kind.replace("CHANGED", "DELETED"), p, "", owner))
            continue
        old = read_text(protected_copy_path(repo, h))
        if old is None:
            found.append(viol(kind, p, "", owner))
            continue
        for issue in guard_issues(p, old, cur):
            found.append(viol(kind, p, issue, owner))
    if t and t.get("start_tree") and cur_tree:
        for status, p in tree_changes(repo, t["start_tree"], cur_tree):
            if p in checked or not (is_test(p, cfg) or status == "M" and has_inline_tests(p)):
                continue
            if status == "D":
                # Out of the snapshot is not deleted: the file may be ignored since, or have outgrown the size limit.
                if not match_any(p, ign) and not (repo.root / p).exists():
                    found.append(viol("EXISTING TEST FILE DELETED", p))
                continue
            if status != "M":
                continue
            cur = file_sha(repo.root / p)
            if cur is not None and acks.get(p) == cur:
                continue
            found += [viol("EXISTING TEST WEAKENED", p, issue)
                      for issue in weakened_tests(repo, cfg, t["start_tree"], cur_tree, p)]
    return found


def guard_fix_hint(viols):
    if any(isinstance(v, dict) and v["kind"].startswith("SPEC") for v in viols):
        return "Undo hand edits to .sci/state.json, or change the task properly: .sci/sci task amend <ID> ... --reason \"...\""
    files = []
    for v in viols:
        p = v.get("path") if isinstance(v, dict) else None
        if p and p not in files:
            files.append(p)
    target = " ".join(files[:4]) or "<file>"
    return ("Undo it: `.sci/sci restore --paths %s`. If the test has to change because it is wrong or must follow "
            "an intended change of this task (a new signature, a renamed function): `.sci/sci unlock %s --reason "
            "\"<why>\"` (listed for human review)." % (target, target))


# --------------------------------------------------------------------------- change-aware verification
#
# verify never repeats work whose answer it already has:
#   - a step whose command passed on byte-identical code is reused. "Code" is every file in the snapshot except
#     documentation that no test or check command reads, so editing a README or CHANGELOG does not force a rerun;
#   - an earlier task's check whose tests the regression suite runs anyway is left to the suite, so no test runs
#     twice in one verify.

def tree_entries(repo, tree):
    """{path: (mode, blob id, size)} of every file in a tree object, given by its id. Not to be changed: it is shared."""
    return _tree_entries(repo.root, tree)


@functools.lru_cache(maxsize=4)  # what an id stands for never changes, and on a large repository reading it takes a while
def _tree_entries(root, tree):
    files = {}
    for rec in git(root, ["ls-tree", "-r", "-l", "-z", tree]).stdout.split("\0"):
        meta, sep, path = rec.partition("\t")
        parts = meta.split()
        if sep and len(parts) >= 4:
            files[path] = (parts[0], parts[2], int(parts[3]) if parts[3].isdigit() else 0)
    return files


def tree_with(repo, tree, entries):
    """Id of a tree like `tree` in which `entries` ({path: (mode, blob id, ...), or None: no such file}) replace what is
    there."""
    if not entries:
        return tree
    env = dict(os.environ, GIT_INDEX_FILE=str(repo.backup_dir / ("snap.%d.index-tree" % os.getpid())))
    try:
        git(repo.root, ["read-tree", tree], env=env)
        git(repo.root, ["update-index", "-z", "--index-info"], env=env, input="".join(
            "%s %s\t%s\0" % (e[0] if e else "0", e[1] if e else "0" * len(tree), p)
            for p, e in sorted(entries.items(), key=lambda x: (bool(x[1]), x[0]))))  # first out, then in: `x` for `x/y`
        return git(repo.root, ["write-tree"], env=env).stdout.strip()
    finally:
        with contextlib.suppress(OSError):
            os.unlink(env["GIT_INDEX_FILE"])


def write_files(repo, tree, paths, gone=()):
    """Bring `paths` in the working tree to their version in `tree`, and delete `gone` and the folders this empties."""
    for chunk in chunked(list(paths), 150):
        git(repo.root, ["--literal-pathspecs", "restore", "--source=%s" % tree, "--worktree", "--"] + chunk)
    for p in gone:
        fp = repo.root / p
        with contextlib.suppress(OSError):
            fp.unlink()
        d = fp.parent
        while d != repo.root and d.is_dir() and not any(d.iterdir()):
            with contextlib.suppress(OSError):
                d.rmdir()
            d = d.parent


def cat_blobs(repo, shas):
    """{blob id: text}, read with one `git cat-file --batch`."""
    want = sorted(set(shas))
    if not want:
        return {}
    p = subprocess.run(["git", "cat-file", "--batch"], cwd=str(repo.root), input=("\n".join(want) + "\n").encode(),
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    data, res, i = p.stdout, {}, 0
    while i < len(data):
        nl = data.find(b"\n", i)
        if nl < 0:
            break
        head = data[i:nl].split()
        i = nl + 1
        if len(head) < 3 or not head[2].isdigit():
            continue  # "<id> missing"
        size = int(head[2])
        res[head[0].decode("ascii", "replace")] = data[i:i + size].decode("utf-8", "replace")
        i += size + 1
    return res


def step_commands(st, cfg):
    """The commands `verify` runs now: the active task's check, finished tasks' checks, goldens, the regression
    suite and the build. A document one of them names is something a check reads."""
    t = active_task(st)
    cmds = [d.get("verify") or "" for d in st["tasks"] if d["status"] == "done" or (t and d["id"] == t["id"])]
    cmds += [(g or {}).get("cmd") or "" for g in (st.get("goldens") or {}).values()]
    cmds += [cfg.get(k) or "" for k in ("regress_cmd", "build_cmd")]
    return [c for c in cmds if c]


def all_commands(st, cfg):
    """Every command sci knows, including those of tasks not started yet: a script one of them names is read
    like source code."""
    cmds = [d.get("verify") or "" for d in st["tasks"]]
    cmds += [(g or {}).get("cmd") or "" for g in (st.get("goldens") or {}).values()]
    cmds += [cfg.get(k) or "" for k in ("regress_cmd", "test_cmd", "build_cmd")]
    return [c for c in cmds if c]


def py_strings(text):
    """String literals of Python source, except docstrings: those cite documents, they don't read them."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return text
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                docs.add(id(first.value))
    return "\n".join(n.value for n in ast.walk(tree)
                     if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs)


DOC_TOOLS = frozenset("codespell cspell markdownlint markdownlint-cli2 mdl mdformat prettier vale proselint doc8 "
                      "rstcheck sphinx-build mkdocs lychee markdown-link-check linkchecker pandoc typos remark "
                      "textlint pre-commit".split())
BUILD_FILE_RE = re.compile(r"(?:^|/)(?:GNUmakefile|[Mm]akefile|[^/]+\.mk|[Jj]ustfile|tox\.ini|CMakeLists\.txt|"
                           r"[^/]+\.cmake|Taskfile\.ya?ml)$")


def doc_mentions(text, refs):
    """The document names (lowercase basenames) and extensions that `text` mentions."""
    low = text.lower()
    found = set(tok for tok in (m.group(0).rstrip(".-") for m in re.finditer(r"[\w.-]+", low)) if tok in refs["names"])
    found.update(n for n in refs["odd"] if n in low)
    found.update(e for e in re.findall(r"(?<![\w-])(\.\w+)", low) if e in refs["exts"])
    return found


_REFS_MEMO = {}


# Text files at the top of the repository that git does not track: the human's notes and prompts, stray logs. They count
# as documents, unless code, a test or a command names them.
LOOSE_TEXT_RE = re.compile(r"(?!requirements|constraints|cmakelists|robots)[^/]+\.(?:txt|log)\Z", re.I)


def doc_refs(store, tree, files):
    """What snapshot `tree` says about its documentation files (doc_globs): which ones exist, the names and
    extensions that source code, tests, build files (Makefile, tox.ini ...) or scripts named by a sci command
    mention, and the directories that hold source code. Python docstrings and comments do not count: they cite
    documents, they don't read them. Neither does setup.py: it reads the README to build a package."""
    cfg = store.cfg
    cmds = all_commands(store.st, cfg)
    key = (tree, json.dumps([cfg.get("doc_globs"), cfg.get("test_globs"), cmds]))
    if key in _REFS_MEMO:
        return _REFS_MEMO[key]
    loose = [p for p in files if LOOSE_TEXT_RE.match(p) and not is_doc(p, cfg)]
    if loose:
        loose = sorted(set(loose) - tracked_set(store.repo))
    docs = [p for p in files if is_doc(p, cfg)] + loose
    names = set(p.rsplit("/", 1)[-1].lower() for p in docs)
    refs = {"docs": docs, "names": names, "exts": set(os.path.splitext(n)[1] for n in names) - {""},
            "odd": set(n for n in names if not re.match(r"^[\w.-]+$", n)),  # spaces etc.: substring search
            "code_dirs": set(p.rsplit("/", 1)[0] for p in files if "/" in p and SRC_EXT_RE.search(p)),
            "hits": set(), "loose": set(loose)}
    if docs:
        refs["hits"] = doc_mentions(" ".join(pytest_ini(store.repo.root).get("addopts") or []), refs)
        doc_set = set(docs)
        named = set(_norm_target(w) for c in cmds for w in verify_tokens(c))

        def reader(p):
            return p not in doc_set and p.rsplit("/", 1)[-1] != "setup.py" and bool(
                SRC_EXT_RE.search(p) or is_test(p, cfg) or BUILD_FILE_RE.search(p) or p in named)
        for mentions in mentions_by_file(store, tree, files, refs, reader, key[1]).values():
            refs["hits"].update(mentions)
    _REFS_MEMO[key] = refs
    return refs


def mentions_by_file(store, tree, files, refs, reader, salt):
    """{path: [document names and extensions it mentions]} for the files of `tree` that `reader` accepts and that
    mention any. Kept in .sci/mentions.json for the last tree, so after an edit only the changed files are read:
    on a large repository a full scan (git grep, then parsing every file that matches) takes seconds."""
    repo = store.repo
    needles = sorted(refs["names"] | refs["exts"])
    key = sha256_text(json.dumps([VERSION, needles, salt]))[:16]
    path = repo.dir / "mentions.json"
    try:
        cache = json.loads(read_text(path) or "{}")
    except ValueError:
        cache = {}
    old_tree, hits = cache.get("tree"), cache.get("hits") or {}
    todo = None
    if cache.get("key") == key and old_tree:
        try:
            changed = tree_changes(repo, old_tree, tree)
        except Refuse:
            changed = None
        if changed is not None and len(changed) <= 2000:
            for _, p in changed:
                hits.pop(p, None)
            todo = [p for _, p in changed if p in files and reader(p)]
    if todo is None:
        # `git grep` finds the few files that mention any document at all; only those are read and parsed.
        hits = {}
        pf = repo.dir / ("needles.%d" % os.getpid())
        try:
            atomic_write(pf, "\n".join(needles) + "\n", sync=False)
            g = git(repo.root, ["grep", "-I", "-l", "-i", "-F", "-z", "-f", str(pf), tree], check=False)
        finally:
            with contextlib.suppress(OSError):
                pf.unlink()
        todo = [p for p in (rec.split(":", 1)[-1] for rec in g.stdout.split("\0") if rec) if p in files and reader(p)]
    blobs = cat_blobs(repo, [files[p][1] for p in todo])
    for p in todo:
        text = blobs.get(files[p][1]) or ""
        low = text.lower()
        if not any(n in low for n in needles):
            continue
        found = doc_mentions(py_strings(text) if p.endswith(".py") else text, refs)
        if found:
            hits[p] = sorted(found)
    with contextlib.suppress(OSError):
        atomic_write(path, json.dumps({"key": key, "tree": tree, "hits": hits}), sync=False)
    return hits


def inert_docs(store, tree, files, cmds=None):
    """Documentation files that the commands `cmds` (default: everything verify runs) cannot read, so editing them
    cannot change a result. A document is not inert if it sits in a test directory or below a directory that
    holds source code (package data such as a prompt template), if source code, a test or a build file names it
    or its extension (see doc_refs), if a command runs a documentation tool, or if a command names the document,
    its directory or (like a link checker that globs `*.md`) its extension."""
    refs = doc_refs(store, tree, files)
    if not refs["docs"]:
        return set()
    cmds = step_commands(store.st, store.cfg) if cmds is None else [c for c in cmds if c]
    if any(w.rsplit("/", 1)[-1].lower() in DOC_TOOLS for c in cmds for w in verify_tokens(c)):
        return set()
    named_dirs = set()
    for c in cmds:
        if parse_test_cmd(c):
            continue  # pytest and unittest read Python files; a doctest glob (*.md) counts as an extension
        for w in verify_tokens(c)[1:]:
            v = _norm_target(w.split("=", 1)[-1] if w.startswith("-") else w)
            if v not in (".", "..") and not v.startswith(("../", "/")):
                named_dirs.add(v)
    hits = refs["hits"] | doc_mentions("\n".join(cmds), refs)

    def inert(p):
        name = p.rsplit("/", 1)[-1].lower()
        if name in hits or (p not in refs["loose"] and os.path.splitext(name)[1] in hits):
            return False
        d = p
        while "/" in d:
            d = d.rsplit("/", 1)[0]
            if d in refs["code_dirs"] or d in named_dirs:
                return False
        return True

    return set(p for p in refs["docs"] if inert(p))


_FP_MEMO = {}


def code_fp(store, tree, cmds=None):
    """Fingerprint of what checks can see in snapshot `tree`: every file except documentation they cannot read.
    `cmds` are the commands of one verify step (with the build); by default everything verify runs."""
    cfg = store.cfg
    cmds = step_commands(store.st, cfg) if cmds is None else [c for c in cmds if c]
    salt = sha256_text(json.dumps([cfg.get("doc_globs"), cfg.get("test_globs"), all_commands(store.st, cfg), cmds]))
    key = "%s:%s" % (tree, salt[:16])
    if key in _FP_MEMO:
        return _FP_MEMO[key]
    path = store.repo.dir / "fingerprints.json"
    try:
        cache = json.loads(read_text(path) or "{}")
    except ValueError:
        cache = {}
    fp = cache.pop(key, None)
    if not fp:
        files = tree_entries(store.repo, tree)
        skip = inert_docs(store, tree, files, cmds)
        h = hashlib.sha256()
        for p in sorted(files):
            if p not in skip:
                h.update(("%s %s %s\n" % (files[p][0], files[p][1], p)).encode("utf-8"))
        fp = h.hexdigest()
    cache[key] = fp
    with contextlib.suppress(OSError):
        atomic_write(path, json.dumps(dict(list(cache.items())[-200:])), sync=False)
    _FP_MEMO[key] = fp
    return fp


def step_fp(store, tree, cmd):
    """Fingerprint for reusing one step's PASS: only documents that this command (or the build) reads count. A
    different build command makes different binaries, so it is part of the fingerprint."""
    build = (store.cfg.get("build_cmd") or "").strip()
    fp = code_fp(store, tree, [cmd, build])
    return sha256_text(fp + "\0" + build) if build else fp


def reuse_blocker(cmd):
    """The word of a command that keeps sci from reusing its PASS, because it can name something outside the repository
    that changes unseen (a file, a server), or None. The program itself may come from anywhere
    (`../venv/bin/python -m pytest`)."""
    root, s = _ROOT[0] if _ROOT else None, simple_cmd(cmd)
    folder, toks = (s.dir, ["%s=%s" % e for e in s.env] + list(s.words[1:])) if s else (".", verify_tokens(cmd))
    for k, tok in enumerate(toks):
        name = re.match(r"^(\w+)=", tok)
        if (name and name.group(1) in PLUMBING_ENV) or (not s and not name and (k == 0 or toks[k - 1] in ("&&", ";"))):
            continue
        v = tok.split("=", 1)[-1] if tok.startswith("-") or name else tok
        if v.startswith(("~", "$")) or "://" in v or (("/" in v or v == "..") and inside_repo(root, folder, v) is None):
            return tok
    return None


def cacheable(cmd):
    return reuse_blocker(cmd) is None


_ENV_MEMO = {}


def env_stamp(root, cmd):
    """When the packages a check's program can import last changed ('' if sci cannot tell): the change times of
    the site-packages folders of the program's virtualenv or conda environment, or of a plain interpreter's own
    site folders. Installing, upgrading or removing a package changes them, so an earlier PASS is not reused."""
    s = simple_cmd(cmd)
    toks = list(s.words) if s else verify_tokens(cmd)
    while toks and re.match(r"^\w+=", toks[0]):
        toks = toks[1:]
    if not toks:
        return ""
    prog, search = toks[0], (s.path if s else None)
    search = re.sub(r"\$PATH\b|\$\{PATH\}", lambda _: os.environ.get("PATH", ""), search) if search else None
    memo = (prog, search, s.dir if s else ".")
    if memo in _ENV_MEMO:
        return _ENV_MEMO[memo]
    root, envs, sites = Path(root) / memo[2], [], []
    if prog in ("uv", "poetry", "pipenv", "pdm", "rye", "hatch", "pixi"):
        envs = [root / ".venv", root / "venv"] + sorted((root / ".pixi" / "envs").glob("*"))
    else:
        found = prog if "/" in prog or "\\" in prog else shutil.which(prog, path=search)
        exe = Path(found) if found else None
        if exe is not None and not exe.is_absolute():
            exe = root / exe
        envs = [d for d in ((exe.parent, exe.parent.parent) if exe else ())
                if (d / "pyvenv.cfg").is_file() or (d / "conda-meta").is_dir()][:1]
        if exe and not envs and PY_PROG_RE.search(prog):
            argv = [str(exe)] + [a for a in toks[1:2] if re.match(r"^-\d[\d.]*$", a)]  # py -3
            code = "import site; print('\\n'.join(site.getsitepackages() + [site.getusersitepackages()]))"
            with contextlib.suppress(OSError, subprocess.SubprocessError, AttributeError):
                p = subprocess.run(argv + ["-c", code], cwd=str(root), stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace", timeout=20)
                sites = [Path(s) for s in p.stdout.splitlines() if s.strip()]
    for e in envs:
        sites += [e / "conda-meta", e / "Lib" / "site-packages", e / "lib" / "site-packages"]
        sites += sorted(e.glob("lib/python*/site-packages")) + sorted(e.glob("lib64/python*/site-packages"))
    marks = []
    for s in sites:
        with contextlib.suppress(OSError):
            marks.append("%s=%d" % (s, s.stat().st_mtime_ns))
    _ENV_MEMO[memo] = sha256_text("\n".join(marks))[:12] if marks else ""
    return _ENV_MEMO[memo]


def cached_pass(st, key, fp, env=""):
    rec = (st.get("passes") or {}).get(key)
    return rec if rec and rec.get("fp") == fp and rec.get("env", "") == env else None


def note_result(st, key, fp, ok, secs, env=""):
    """Remember the code fingerprint and package environment a check last passed on, and how long it took."""
    for name, rec in (("passes", {"fp": fp, "env": env, "t": now_iso(), "secs": round(secs, 1)} if ok and fp
                       else None), ("durations", round(secs, 1))):
        d = st.setdefault(name, {})
        d.pop(key, None)
        if rec is not None:
            d[key] = rec
        for k in list(d)[:-300]:
            del d[k]


def note_ran(st, t, key, r, label="this check"):
    """Remember how many tests a passing command ran; `done` keeps the numbers of its task. Returns a line when fewer
    run than when a task was last done: a test was removed or renamed, or its file is no longer compiled or
    collected. Nothing else would show that."""
    if not r.ran or not r.ok:
        return []
    keep_ran(t.setdefault("ran", {}) if t else st.setdefault("ran", {}), {key: r.ran[0]})
    was = (st.get("ran") or {}).get(key)
    if was is None or r.ran[0] >= was:
        return []
    return ["FEWER TESTS: %s ran %d test(s), %d before this task. If you did not remove any, one no longer runs (renamed, "
            "or its file is not compiled or collected any more): look at `git diff` for test names and `mod` lines."
            % (label, r.ran[0], was)]


def keep_ran(d, new):
    for k, n in new.items():
        d.pop(k, None)
        d[k] = n
    for k in list(d)[:-300]:
        del d[k]


PY_PROG_RE = re.compile(r"(?:^|/)(?:python[\d.]*|pypy[\d.]*|py)(?:\.exe)?$", re.I)
PYTEST_FLAGS = frozenset("-q -qq -qqq -v -vv -vvv -s -l --showlocals --verbose --quiet --no-header --no-summary "
                         "--disable-warnings --disable-pytest-warnings --strict-markers --strict --ff --failed-first "
                         "--nf --new-first --maxfail=0 --continue-on-collection-errors".split())
PYTEST_VALUED = frozenset("--tb --color --durations --durations-min --capture -n --numprocesses --dist "
                          "--maxprocesses".split())
PYTEST_NARROWING = frozenset("-x --exitfirst --sw --stepwise --lf --last-failed -k -m --deselect --ignore "
                             "--ignore-glob --maxfail".split())
UNITTEST_FLAGS = frozenset("-v --verbose -q --quiet -b --buffer -c --catch --locals".split())
PYTEST_NORECURSE = ("*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}")


def cmd_words(cmd):
    """Shell words of a plain command; None if it has shell operators, redirections or env assignments."""
    words = _cmd_words(cmd)
    return None if words is None else list(words)


@functools.lru_cache(maxsize=4096)
def _cmd_words(cmd):
    if WINDOWS:
        cmd = cmd.replace("\\", "/")
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        return None
    if not toks or re.match(r"^\w+=", toks[0]) or any(t and all(c in "();<>|&" for c in t) for t in toks):
        return None
    return toks


_ASSIGN = r"""\w+=(?:'[^']*'|"[^"]*"|\\.|[^\s;&|<>()'"\\])*"""
PREFIX_RE = re.compile(r"""\s*(?:cd\s+(?:'[^']*'|"[^"]*"|[^\s;&|<>()'"]+)\s*&&\s*|export(?:\s+%s)+\s*&&\s*|(?:env\s+)?%s\s+)*"""
                       % (_ASSIGN, _ASSIGN))
# Variables that say where tools and build output live, or how output looks: never which tests run or how they build.
PLUMBING_ENV = frozenset("PATH CARGO_TARGET_DIR CARGO_HOME RUSTUP_HOME TMPDIR TEMP TMP RUST_BACKTRACE RUST_LIB_BACKTRACE "
                         "CARGO_TERM_COLOR CARGO_TERM_PROGRESS_WHEN CARGO_BUILD_JOBS NO_COLOR FORCE_COLOR CLICOLOR "
                         "CLICOLOR_FORCE PY_COLORS TERM COLUMNS PYTHONUNBUFFERED PYTHONDONTWRITEBYTECODE".split())
# A check that is one plain command: its folder inside the repository, the variables that can change its result, the
# PATH it sets, its words, and the text before them (`cd DIR && NAME=value `).
SimpleCmd = collections.namedtuple("SimpleCmd", "dir env path words prefix")


def inside_repo(root, folder, p):
    """Repo-relative path of `p` as a command in `folder` sees it, or None when it is outside or only the shell knows."""
    p = p.replace("\\", "/") if WINDOWS else p
    if "$" in p or "`" in p or p.startswith("~") or (not root and p.startswith("/")) or re.match(r"^[A-Za-z]:/", p) and not WINDOWS:
        return None
    base = os.path.realpath(str(root)) if root else "/repo"
    full = os.path.realpath(p) if os.path.isabs(p) else os.path.normpath(os.path.join(base, folder, p))
    try:
        rel = Path(os.path.relpath(full, base)).as_posix()
    except ValueError:  # another drive
        return None
    return None if rel == ".." or rel.startswith("../") else rel


def simple_cmd(cmd):
    """`cmd` as a SimpleCmd; None when it has other shell operators, leaves the repository, or has words whose value
    only the shell knows."""
    return _simple_cmd(cmd or "", str(_ROOT[0]) if _ROOT else None)


@functools.lru_cache(maxsize=4096)
def _simple_cmd(cmd, root):
    at = PREFIX_RE.match(cmd).end()
    prefix, words = cmd[:at], cmd_words(re.sub(r"\s+2>&1\s*$", "", cmd[at:]))
    if not words:
        return None
    folder, env, path, toks, i = ".", {}, None, shell_words(prefix) or [], 0
    while i < len(toks):
        if toks[i] == "cd":
            folder = inside_repo(root, folder, toks[i + 1])
            if folder is None:
                return None
            i += 2
        elif "=" in toks[i]:
            k, v = toks[i].split("=", 1)
            if k == "PATH":
                path = v
            elif k not in PLUMBING_ENV:
                env[k] = v
        i += 1
    norm = []
    for w in words:
        if "$" in w or "`" in w or w.startswith("~"):
            return None
        head, v = w.split("=", 1) if w.startswith("-") and "=" in w else ("", w)
        if os.path.isabs(v):
            rel = inside_repo(root, ".", v)
            if rel is not None:
                w = (head + "=" if head else "") + Path(os.path.relpath(rel, folder)).as_posix()
        norm.append(w)
    return SimpleCmd(folder, tuple(sorted(env.items())), path, tuple(norm), prefix)


def join_words(words):
    return " ".join(shlex.quote(w) for w in words)


def canon(cmd):
    """One spelling for commands that run the same thing: `cd /repo/sub && PATH=... cargo test` is `cd sub && cargo test`."""
    s = simple_cmd(cmd)
    if s is None:
        return (cmd or "").strip()
    return ("" if s.dir == "." else "cd %s && " % shlex.quote(s.dir)) + "".join(
        "%s=%s " % (k, shlex.quote(v)) for k, v in s.env) + join_words(s.words)


def cmd_core(cmd):
    """(`cd DIR && NAME=value ` or "", the plain command after it, its folder)."""
    s = simple_cmd(cmd)
    return (s.prefix, join_words(s.words), s.dir) if s and s.prefix.strip() else ("", cmd, ".")


_SUB_MEMO = {}


def files_in(files, folder):
    """The paths of `files` under `folder`, as a command there sees them."""
    if folder == ".":
        return files
    memo = _SUB_MEMO.get((id(files), folder))
    if memo is None or memo[0] is not files:
        pre = folder + "/"
        memo = (files, {p[len(pre):]: v for p, v in dict(files).items() if p.startswith(pre)})
        if len(_SUB_MEMO) > 20:
            _SUB_MEMO.clear()
        _SUB_MEMO[(id(files), folder)] = memo
    return memo[1]


def parse_test_cmd(cmd):
    """What a plain `pytest ...` or `python -m pytest|unittest ...` command runs, and whether it narrows the
    selection or stops early. None for anything else (scripts, other runners, pipelines)."""
    toks = cmd_words(cmd or "")
    if not toks:
        return None
    pre = []
    if len(toks) > 2 and toks[0] in ("uv", "poetry", "pipenv", "pdm", "rye", "hatch") and toks[1] == "run":
        pre, toks = toks[:2], toks[2:]
    base = toks[0].rsplit("/", 1)[-1].lower()
    base = base[:-4] if base.endswith(".exe") else base
    if base in ("pytest", "py.test"):
        spec, i = {"kind": "pytest", "form": "prog", "interp": " ".join(pre + toks[:1])}, 1
    elif PY_PROG_RE.search(toks[0]):
        i = 1
        while i < len(toks) and (toks[i] in ("-B", "-u", "-E", "-s", "-I")
                                 or (base == "py" and re.match(r"^-\d[\d.]*$", toks[i]))):
            i += 1
        if i + 1 >= len(toks) or toks[i] != "-m" or toks[i + 1] not in ("pytest", "py.test", "unittest"):
            return None
        spec = {"kind": "unittest" if toks[i + 1] == "unittest" else "pytest", "form": "python",
                "interp": " ".join(pre + toks[:i])}
        i += 2
    else:
        return None
    rest = toks[i:]
    spec.update({"targets": [], "raw": [], "discover": None, "narrow": False, "stop": False, "unknown": False})
    j = 0
    if spec["kind"] == "unittest":
        disc = bool(rest) and rest[0] == "discover"
        d, pos, j = {"start": ".", "pattern": "test*.py"}, [], (1 if disc else 0)
        while j < len(rest):
            a = rest[j]
            if disc and a in ("-s", "--start-directory", "-p", "--pattern", "-t", "--top-level-directory"):
                if j + 1 < len(rest) and a in ("-s", "--start-directory", "-p", "--pattern"):
                    d["start" if a in ("-s", "--start-directory") else "pattern"] = rest[j + 1]
                j += 2
                continue
            if a in ("-f", "--failfast"):
                spec["stop"] = True
            elif a == "-k" or a == "--durations":
                spec["narrow"] = spec["narrow"] or a == "-k"
                j += 1
            elif a.startswith("-k"):
                spec["narrow"] = True
            elif a.startswith("-") and a not in UNITTEST_FLAGS:
                spec["unknown"] = True
            elif not a.startswith("-"):
                pos.append(a)
            j += 1
        if disc or not pos:  # a bare `python -m unittest` discovers from the current directory
            d.update(zip(("start", "pattern"), pos if disc else []))
            spec["discover"] = d
        else:
            spec["targets"] = pos
        return spec
    while j < len(rest):
        a = rest[j]
        if (a in PYTEST_FLAGS or re.match(r"^-r\w+$|^-n(?:\d+|auto|logical)$|^-pno:", a)
                or ("=" in a and a.split("=", 1)[0] in PYTEST_VALUED)):
            pass
        elif a in PYTEST_VALUED or (a == "-p" and rest[j + 1:j + 2] and rest[j + 1].startswith("no:")):
            j += 1
        elif a in ("-k", "--deselect") or a.startswith(("-k", "--deselect=")) or a in ("--lf", "--last-failed"):
            spec["narrow"] = True
            j += 1 if a in ("-k", "--deselect") else 0
        elif a in ("-x", "--exitfirst", "--sw", "--stepwise") or a.startswith("--maxfail"):
            spec["stop"] = True
            j += 1 if a == "--maxfail" else 0
        elif a.startswith("-"):
            spec["unknown"] = True
            break
        else:
            spec["targets"].append(a.split("::", 1)[0].split("[", 1)[0])
            spec["raw"].append(a)
        j += 1
    return spec


def pytest_ini(root):
    """testpaths / python_files / norecursedirs / addopts of the first pytest config file with a pytest section."""
    for name, sect in (("pytest.ini", "pytest"), ("pyproject.toml", "tool.pytest.ini_options"), ("tox.ini", "pytest"),
                       ("setup.cfg", "tool:pytest")):
        text = read_text(Path(root) / name)
        m = re.search(r"(?ms)^\[" + re.escape(sect) + r"\][ \t]*$(.*?)(?=^\[|\Z)", text or "")
        if not m:
            continue
        res = {}
        for key in ("testpaths", "python_files", "norecursedirs", "addopts"):
            mm = re.search(r"(?m)^[ \t]*" + key + r"[ \t]*=[ \t]*(.*(?:\n[ \t]+\S.*)*)", m.group(1))
            if mm:
                res[key] = re.findall(r"[^\s,\[\]\"']+", mm.group(1))
        return res
    return {}


def _norm_target(t):
    t = t.replace("\\", "/")
    while t.startswith("./"):
        t = t[2:]
    return t.rstrip("/") or "."


def _under(path, d):
    return d == "." or path == d or path.startswith(d + "/")


def unittest_runs(d, path, files):
    """Would `python -m unittest discover -s START -p PATTERN`, run from the repo root, import test file `path`?
    Discovery imports only files whose names are module names (test-io.py is skipped) inside packages."""
    start = _norm_target(d["start"])
    name = path.rsplit("/", 1)[-1]
    if not re.match(r"[_a-z]\w*\.py\Z", name, re.I) or not fnmatch.fnmatchcase(name, d["pattern"]):
        return False
    if not _under(path, start):
        return False
    base = "" if start == "." else start + "/"
    parts = path[len(base):].split("/")[:-1]
    return all(base + "/".join(parts[:k]) + "/__init__.py" in files for k in range(1, len(parts) + 1))


def pytest_runs(spec, ini, path):
    """Would this pytest command collect test file `path`?"""
    targets = ([_norm_target(t) for t in spec["targets"]] or [_norm_target(t) for t in ini.get("testpaths") or []]
               or ["."])
    pats = ini.get("python_files") or ["test_*.py", "*_test.py"]
    skip = ini.get("norecursedirs") or PYTEST_NORECURSE
    for tg in targets:
        if path == tg:
            return True
        if not _under(path, tg):
            continue
        dirs = (path if tg == "." else path[len(tg) + 1:]).split("/")[:-1]
        if not any(fnmatch.fnmatchcase(x, s) for x in dirs for s in skip) and any(
                fnmatch.fnmatchcase(path.rsplit("/", 1)[-1], p) for p in pats):
            return True
    return False


def test_files_of(spec, files, ini):
    """Repo paths of the test files a parsed test command runs; None when that cannot be told."""
    if spec["discover"] is not None:
        return [p for p in files if unittest_runs(spec["discover"], p, files)] or None
    res = []
    for t in (_norm_target(x) for x in spec["targets"]):
        if spec["kind"] == "unittest" and not t.endswith(".py"):
            parts = t.split(".")
            hit = next((c for c in ("/".join(parts[:k]) + ".py" for k in range(len(parts), 0, -1)) if c in files), None)
            if not hit:
                return None
            res.append(hit)
        elif t in files:
            res.append(t)
        else:
            sub = [p for p in files if spec["kind"] == "pytest" and p.endswith(".py") and _under(p, t)
                   and pytest_runs({"targets": [t]}, ini, p)]
            if not sub:
                return None
            res += sub
    return res or None


def _stems(paths):
    return set(p.rsplit("/", 1)[-1][:-3] for p in paths if p.endswith(".py"))


def _id_parts(test_id):
    return set(re.split(r"[/.:\\]+", test_id))


def suite_covers(suite, cmd, files, ini, baseline):
    """The test files of check `cmd` if the regression suite (parsed) is sure to run every one of them, else None.

    Only plain pytest/unittest commands with the same interpreter qualify. A suite that narrows the selection
    (-k, -m, --ignore ...), stops at the first failure (-x, -f) or has options sci does not know covers nothing,
    and neither does a test file with a known baseline failure (the suite tolerates that file failing)."""
    task = parse_test_cmd(cmd)
    if not suite or not task or task["unknown"] or suite["unknown"] or suite["narrow"] or suite["stop"]:
        return None
    if suite["form"] != task["form"] or suite["interp"] != task["interp"]:
        return None
    if suite["kind"] == "unittest" and task["kind"] != "unittest":
        return None
    if suite["kind"] == "pytest" and any(o.split("=", 1)[0] in PYTEST_NARROWING or re.match(r"^-[km]\S", o)
                                         for o in ini.get("addopts") or []):
        return None
    tf = test_files_of(task, files, ini)
    if not tf:
        return None
    if suite["kind"] == "pytest":
        if not all(pytest_runs(suite, ini, p) for p in tf):
            return None
    elif suite["discover"] is not None:
        if not all(unittest_runs(suite["discover"], p, files) for p in tf):
            return None
    elif not set(tf) <= set(test_files_of(suite, files, ini) or []):
        return None
    stems = _stems(tf)
    if any(stems & _id_parts(f) for f in baseline or []):
        return None
    return tf


def narrow_suite(cmd, failing, files):
    """A command that reruns only the `failing` tests of suite `cmd` (pytest node ids, or unittest ids that import
    from the repo root), or None when sci cannot build one that selects exactly those tests."""
    prefix, core, folder = cmd_core(cmd)
    if prefix:
        res = narrow_suite(core, failing, files_in(files, folder))
        return prefix + res if res else None
    spec = parse_test_cmd(cmd)
    toks = cmd_words(cmd)
    if not spec:
        return narrow_cargo(cmd, failing) or narrow_js(cmd, failing, files)
    if spec["unknown"] or not failing or len(failing) > 40:
        return None
    if spec["kind"] == "pytest":
        if not all("::" in f and f.split("::", 1)[0] in files for f in failing):
            return None
        head = [w for w in toks if w not in spec["raw"]]
    else:
        ids = []
        for f in failing:
            parts = f.split(".")
            if parts[-1] in ("setUpClass", "tearDownClass", "setUpModule", "tearDownModule"):
                parts = parts[:-1]  # the fixture is not a test; its class or module is
            if not any("/".join(parts[:k]) + ".py" in files for k in range(len(parts), 0, -1)):
                return None
            if ".".join(parts) not in ids:
                ids.append(".".join(parts))
        head, failing = toks[:toks.index("-m") + 2], ids
    return " ".join(shlex.quote(w) for w in head + list(failing))


JS_ID_SPLIT_RE = re.compile(r"\s+(?:›|>)\s+")


def js_test_script(root=None):
    """The runner package.json's "test" script starts (jest, vitest ...), or None."""
    root = root or (_ROOT[0] if _ROOT else None)
    try:
        script = json.loads(read_text(Path(root) / "package.json") or "{}").get("scripts", {}).get("test") or ""
    except (ValueError, AttributeError, TypeError):
        return None
    prog, _ = _runner_word(cmd_words(script) or [])
    return prog


def narrow_js(cmd, failing, files):
    """`cmd` with the test files of the `failing` jest/vitest/node --test ids appended: those files run again, not
    the whole suite (`npm test -- <files>` when package.json's test script is jest or vitest). None if sci cannot
    tell which files hold every failing test."""
    words = cmd_words(cmd) or []
    prog, rest = _runner_word(words)
    if not failing or len(failing) > 40:
        return None
    paths = []
    for f in failing:
        path = JS_ID_SPLIT_RE.split(f, 1)[0].strip()
        if path not in files:
            return None
        if path not in paths:
            paths.append(path)
    if prog in ("jest", "vitest") or (prog == "node" and "--test" in rest) or (prog == "bun" and rest[:1] == ["test"]):
        at = next(k for k, w in enumerate(words) if w.rsplit("/", 1)[-1].lower() == prog) + 1
        if prog == "bun" or (prog == "vitest" and rest[:1] in (["run"], ["watch"], ["related"])):
            at += 1  # the subcommand
        return " ".join(shlex.quote(w) for w in _drop_js_dirs(words, at, paths) + paths)
    # `prog` is "test" for `yarn test`, `pnpm run test` ...: _runner_word drops those words; bun's `run` stays.
    script = prog == "test" or (prog in ("npm", "bun") and (rest[:1] in (["test"], ["t"]) or rest[:2] == ["run", "test"]))
    if script and js_test_script() in ("jest", "vitest"):
        if "--" in words:
            return " ".join(shlex.quote(w) for w in _drop_js_dirs(words, words.index("--") + 1, paths) + paths)
        return " ".join(shlex.quote(w) for w in words + ([] if prog == "test" else ["--"]) + paths)
    return None


# Flags of jest, vitest and node --test that take no value, so the word after one may be a path the suite selects.
JS_BOOL_FLAGS = {"--", "--test", "--ci", "--runInBand", "-i", "--silent", "--verbose", "--coverage",
                 "--passWithNoTests", "--no-cache", "--detectOpenHandles", "--forceExit", "--run", "--no-watch"}


def _drop_js_dirs(words, start, paths):
    """`words` without the folders and files (from `start` on) that hold any of `paths`: jest and vitest run a
    path given together with others as `either`, so `jest tests/ tests/a.test.ts` would run all of tests/."""
    keep = list(words[:start])
    for k in range(start, len(words)):
        w = words[k]
        prev = words[k - 1] if k > 0 else ""
        value = prev.startswith("-") and "=" not in prev and prev not in JS_BOOL_FLAGS  # the value of a flag
        d = w[2:] if w.startswith("./") else w
        d = d.rstrip("/")
        if not w.startswith("-") and not value and d and any(p == d or p.startswith(d + "/") for p in paths):
            continue
        keep.append(w)
    return keep


def narrow_cargo(cmd, failing):
    """`cargo test ... -- --exact <ids>`: reruns only the failing tests of a cargo test suite (every target, each
    running just the tests with those exact names), or None."""
    words = cmd_words(cmd) or []
    prog, rest = _runner_word(words)
    if prog != "cargo" or rest[:1] != ["test"] or not failing or len(failing) > 40:
        return None
    if not all(re.match(r"^[A-Za-z_][\w:]*$", f) for f in failing):
        return None  # doc tests ("src/lib.rs - add (line 3)") cannot be selected exactly
    cut = words.index("--") if "--" in words else len(words)
    head, tail = words[:cut], words[cut + 1:]
    if "--no-fail-fast" not in head:
        head.append("--no-fail-fast")
    tail = [w for w in tail if w != "--exact"] + ["--exact"]
    return " ".join(shlex.quote(w) for w in head + ["--"] + tail + list(failing))


# Test runners whose checks are usually the suite's command plus a selection, as in `cargo test` and
# `cargo test energy`. Only selections that cannot reach a test the suite leaves out are listed: cargo's --test
# and --lib can run a target that has `test = false`, and Maven's -Dtest overrides the suite's excludes.
# start: the words that begin the command. value: selecting flags that take a value. flags: selecting flags
# without one. words: what a bare word is (a test-name or path filter, a go package that a suite pattern must
# cover, or None: an ordinary argument). quiet/quietv: flags a check may add that change neither which tests
# run nor how they build (quietv ones take a value).
# skip: flags that leave tests out of a suite.
RUNNERS = [
    {"start": [["go", "test"]], "value": {"-run"}, "flags": set(), "words": "package",
     "quiet": {"-v", "-count", "-json"}, "quietv": set(), "skip": {"-skip"}},
    {"start": [["ctest"]], "value": {"-R", "--tests-regex"}, "flags": set(), "words": None,
     "quiet": {"-V", "-VV", "--verbose", "--extra-verbose", "--output-on-failure", "-Q", "--quiet"},
     "quietv": {"-j", "--parallel"},
     "skip": {"-E", "--exclude-regex", "-L", "--label-regex", "-LE", "--label-exclude", "-I", "--tests-information",
              "-U", "--union", "-FA", "--fixture-exclude-any", "--rerun-failed"}},
    {"start": [[l, "jest"] for l in ("npx", "yarn", "pnpm", "bunx")] + [["jest"], ["pnpm", "exec", "jest"]],
     "value": {"-t", "--testNamePattern", "--testPathPattern", "--testPathPatterns"}, "flags": set(),
     "words": "filter", "quiet": {"--ci", "--silent", "--verbose"}, "quietv": set(),
     "skip": {"-o", "--onlyChanged", "--changedSince", "--findRelatedTests", "--lastCommit", "-f", "--onlyFailures",
              "--testPathIgnorePatterns", "--shard"}},
    {"start": [[l, "vitest", "run"] for l in ("npx", "yarn", "pnpm", "bunx")] + [["vitest", "run"]],
     "value": {"-t", "--testNamePattern"}, "flags": set(), "words": "filter", "quiet": {"--silent", "--reporter"},
     "quietv": set(), "skip": {"--changed", "--related", "--exclude", "--shard"}},
    {"start": [["dotnet", "test"]], "value": {"--filter"}, "flags": set(), "words": None,
     "quiet": {"--nologo"}, "quietv": {"-v", "--verbosity"}, "skip": set()},
    {"start": [["gradle"], ["./gradlew"], ["gradlew"], ["gradlew.bat"]], "value": {"--tests"}, "flags": set(),
     "words": None, "quiet": {"-q", "--quiet", "-i", "--info", "--console"}, "quietv": set(),
     "skip": {"-x", "--exclude-task"}},
]


def runner_args(r, words):
    """A runner's arguments: sel (what picks tests), pkgs (go packages), other (options the suite must share) and
    bad (a flag that leaves tests out). Flags that change neither which tests run nor how they build are dropped."""
    res, i = {"sel": [], "pkgs": [], "other": [], "bad": False}, 0
    while i < len(words):
        w = words[i]
        key = w.split("=", 1)[0]
        if key in r["value"]:
            if "=" in w:
                res["sel"].append(w.split("=", 1)[1])
            elif i + 1 < len(words):
                res["sel"].append(words[i + 1])
                i += 1
            else:
                res["bad"] = True
        elif w in r["flags"]:
            res["sel"].append("")
        elif key in r["quiet"]:
            pass
        elif w in r["quietv"]:
            i += 1
        elif key in r["skip"]:
            res["bad"] = True
        elif not w.startswith("-") and r["words"] == "filter":
            res["sel"].append(w)
        elif not w.startswith("-") and r["words"] == "package":
            res["pkgs"].append(w)
        else:
            res["other"].append(w)
        i += 1
    return res


CARGO_QUIET = {"-q", "--quiet", "-v", "--verbose", "--nocapture", "--show-output", "--no-fail-fast", "--offline",
               "--locked", "--frozen", "--exact", "--"}


def cargo_args(words):
    """What a `cargo test` command selects: packages, `workspace`, targets, test-name filters, and the other options
    (features, profile ...). None when it leaves something out."""
    res = {"pkgs": set(), "workspace": False, "targets": set(), "filters": [], "other": []}
    i = 0
    while i < len(words):
        w = words[i]
        key, eq, val = w.partition("=")
        if key in ("-p", "--package", "--test", "--bin", "-j", "--jobs", "--color", "--message-format", "--target-dir"):
            if not eq:
                i += 1
                val = words[i] if i < len(words) else ""
            if key in ("-p", "--package"):
                res["pkgs"].add(val)
            elif key in ("--test", "--bin"):
                res["targets"].add("%s %s" % (key, val))
        elif w in ("--workspace", "--all"):
            res["workspace"] = True
        elif w in ("--lib", "--bins", "--tests", "--doc"):
            res["targets"].add(w)
        elif key in ("--exclude", "--skip"):
            return None
        elif w in CARGO_QUIET:
            pass
        elif w.startswith("-"):
            res["other"].append(w)
            if key in ("--features", "-F", "--profile", "--target", "--manifest-path", "--config", "-Z") and not eq:
                i += 1
                res["other"].append(words[i] if i < len(words) else "")
        else:
            res["filters"].append(w)
        i += 1
    return res


_CRATES_MEMO = {}


def cargo_manifests(root, folder, files):
    """{package name: (path, text)} of every Cargo.toml in `files`; a workspace root without a package is listed as
    "Cargo.toml"."""
    memo = _CRATES_MEMO.get((str(root), folder))
    if memo and memo[0] is files:
        return memo[1]
    res = {}
    for p in sorted(p for p in files if p == "Cargo.toml" or p.endswith("/Cargo.toml")):
        text = read_text(Path(root) / folder / p) or ""
        m = re.search(r"(?ms)^\s*\[package\](.*?)(?=^\s*\[|\Z)", text)
        name = re.search(r"(?m)^\s*name\s*=\s*[\"']([^\"']+)", m.group(1)) if m else None
        res[p if not name else name.group(1)] = (p, text)
    _CRATES_MEMO[(str(root), folder)] = (files, res)
    return res


def cargo_covers(suite, check, files, folder="."):
    """The names check `cargo test CHECK` selects when `cargo test SUITE` in the same folder surely runs all its tests,
    else None. A package with features of its own may be built differently next to others, and a target with
    `test = false` runs only when it is named: neither counts as covered."""
    a, b = cargo_args(suite), cargo_args(check)
    if a is None or b is None or a["filters"] or a["other"] != b["other"]:
        return None
    if a["targets"] and not (b["targets"] and b["targets"] <= a["targets"]):
        return None
    if (a["pkgs"], a["workspace"]) != (b["pkgs"], b["workspace"]) or (b["targets"] and not a["targets"]):
        root = _ROOT[0] if _ROOT else None
        if root is None:
            return None
        crates = cargo_manifests(root, folder, files)
        top = next((n for n, (p, _) in crates.items() if p == "Cargo.toml"), None)
        text = crates[top][1] if top else ""
        virtual = top == "Cargo.toml"
        if re.search(r"(?m)^\s*default-members\s*=", text) and not a["pkgs"] and not a["workspace"]:
            return None
        whole = a["workspace"] or (virtual and not a["pkgs"])
        if b["workspace"] or (virtual and not b["pkgs"]):
            names = set(n for n in crates if n != "Cargo.toml") if whole else None
        else:
            names = b["pkgs"] or {top}
            if not whole and not names <= (a["pkgs"] or {top}):
                names = None
        if names is None or any(n not in crates for n in names):
            return None
        texts = [crates[n][1] for n in names]
        if (a["pkgs"], a["workspace"]) != (b["pkgs"], b["workspace"]) and len(names) < len(crates) and any(
                re.search(r"(?m)^\s*\[features\]|\boptional\s*=\s*true", x) for x in texts):
            return None
        if b["targets"] and not a["targets"] and any(re.search(r"(?m)^\s*(?:doc)?test\s*=\s*false", x) for x in texts):
            return None
    return b["filters"] or sorted(x.split()[-1] for x in b["targets"] if " " in x) or sorted(b["pkgs"])


NODE_TEST_FILE_RE = re.compile(r"(?:^|/)(?:(?:test|test-[^/]*|[^/]*[.\-_]test)|test/(?:.*/)?[^/]+)\.[cm]?[jt]s$")


def node_covers(suite, check, files=(), folder="."):
    """The test files of `node --test CHECK` when `node --test SUITE` surely runs every one of them, else None."""
    def split(words):
        paths, other = [], []
        for w in words:
            if w.split("=", 1)[0] in ("--test-reporter", "--test-concurrency"):
                if "=" not in w:
                    return None
            elif w.startswith("-"):
                other.append(w)
            else:
                paths.append(w[2:] if w.startswith("./") else w)
        return paths, other
    a, b = split(suite), split(check)
    if not a or not b or not b[0] or a[1] != [x for x in b[1] if not x.startswith("--test-name-pattern=")]:
        return None
    if any(x.startswith(("--test-name-pattern", "--test-skip-pattern", "--test-only", "--test-shard")) for x in a[1]):
        return None
    for p in b[0]:
        if "*" in p or not (any(glob_re(x).match(p) for x in a[0]) if a[0] else
                            NODE_TEST_FILE_RE.search(p) and "node_modules/" not in p):
            return None
    return b[0]


def script_cmd(s):
    """`npm test` (yarn, pnpm, bun run) as the plain command that package.json's "test" script holds, else `s` itself.
    None when the script is more than one plain command."""
    w = list(s.words)
    if w[:1] in (["npm"], ["pnpm"], ["yarn"], ["bun"]) and (
            w[1:2] in (["test"], ["t"]) and w[0] != "bun" or w[1:3] == ["run", "test"]):
        rest = w[3:] if w[1] == "run" else w[2:]
        rest = rest[1:] if rest[:1] == ["--"] else rest if w[0] != "npm" else [x for x in rest if x not in ("-s", "--silent")]
        try:
            scripts = json.loads(read_text(Path(_ROOT[0]) / s.dir / "package.json") or "{}").get("scripts") or {}
        except (ValueError, AttributeError, IndexError):
            return None
        inner = simple_cmd(scripts.get("test") or "")
        if inner is None or inner.dir != "." or scripts.get("pretest") or scripts.get("posttest"):
            return None
        w = list(inner.words) + rest
        s = s._replace(env=tuple(sorted(dict(s.env, **dict(inner.env)).items())))
        w = ["npx"] + w if w[0] in ("jest", "vitest") else w
    if w[:2] in (["npx", "vitest"], ["yarn", "vitest"], ["pnpm", "vitest"], ["bunx", "vitest"]) and (
            len(w) == 2 or w[2].startswith("-") or "--run" in w):
        w = w[:2] + ["run"] + [x for x in w[2:] if x != "--run"]  # without a terminal, vitest runs once
    return s._replace(words=tuple(w))


def covers(by, cmd, files, known=(), ini=None):
    """(test files, names) that check `cmd` selects when command `by`, in the same folder and with the same variables,
    surely runs every test it runs; else None. `known`: failures of `by` that are tolerated (the baseline)."""
    a, b = simple_cmd(by), simple_cmd(cmd)
    if not a or not b:
        return ([], []) if by.strip() == cmd.strip() and not known else None
    if a.dir != b.dir:
        return None
    if (a.env, a.words) == (b.env, b.words) and not known:
        return [], []
    a, b = script_cmd(a), script_cmd(b)
    if not a or not b or a.env != b.env:
        return None
    sub, by, cmd = files_in(files, a.dir), join_words(a.words), join_words(b.words)
    suite = parse_test_cmd(by)
    if suite:
        if ini is None:
            ini = pytest_ini(Path(_ROOT[0]) / a.dir) if _ROOT and suite["kind"] == "pytest" else {}
        tf = suite_covers(suite, cmd, sub, ini, known)
        return (tf, []) if tf else None
    keys = runner_covers(by, cmd, known, sub, a.dir)
    return ([], keys) if keys is not None else None


def go_covers(patterns, pkg, files):
    """Whether `go test PATTERNS` tests package `pkg`. A `/...` pattern skips vendor/ and testdata/, directories
    whose names start with . or _, and nested modules (directories with their own go.mod)."""
    if pkg in patterns:
        return True
    path = pkg[:-4] if pkg.endswith("/...") else pkg
    if path != "." and not path.startswith("./"):
        return False
    parts = [x for x in path[2:].split("/") if x]
    if any(x in ("vendor", "testdata") or x[0] in "._" for x in parts) or any(
            "/".join(parts[:k]) + "/go.mod" in files for k in range(1, len(parts) + 1)):
        return False
    for pat in patterns:
        base = pat[:-4] if pat.endswith("/...") else None
        if base == "." or (base and (path == base or path.startswith(base + "/"))):
            return True
    return False


def runner_covers(suite_cmd, cmd, known, files=(), folder="."):
    """The selection of check `cmd` (test-name filters, paths, packages) when the suite surely runs every test it
    runs: the same runner with the same options, a suite that selects nothing and a check that only narrows it.
    None otherwise, and when the baseline has failures and the suite stops at a failing target (it might never
    run the tests after it)."""
    if known and stops_early(suite_cmd):
        return None
    ts, tt = cmd_words(suite_cmd), cmd_words(cmd)
    if not ts or not tt:
        return None
    for own, start in ((cargo_covers, ["cargo", "test"]), (node_covers, ["node", "--test"])):
        if ts[:2] == start:
            return own(ts[2:], tt[2:], files, folder) if tt[:2] == start else None
    for r in RUNNERS:
        start = next((x for x in r["start"] if ts[:len(x)] == x), None)
        if start:
            break
    else:
        return None
    if tt[:len(start)] != start:
        return None
    a, b = runner_args(r, ts[len(start):]), runner_args(r, tt[len(start):])
    if a["bad"] or b["bad"] or a["sel"] or a["other"] != b["other"]:
        return None
    if r["words"] == "package" and not all(go_covers(a["pkgs"] or ["."], x, files) for x in b["pkgs"] or ["."]):
        return None
    return [k for k in b["sel"] if k] + b["pkgs"]


def blame_tasks(covered, failures):
    """[(task id, failing test ids)] for covered earlier tasks whose tests are among the suite's failures: Python
    test files by module name, other runners by the names in their selection (a check with none owns them all)."""
    res = []
    for tid, tf, keys in covered:
        stems = _stems(tf)
        words = [w for k in keys for w in re.split(r"[|,#+*()^$\s~=!&]+", k) if len(w) >= 3]  # shorter ones match all
        mine = [f for f in failures if stems & _id_parts(f) or any(w in f for w in words)
                or not (tf or keys)]
        if mine:
            res.append((tid, mine))
    return res


# --------------------------------------------------------------------------- next step / anchor / handoff

# A quoted heredoc: in double quotes the shell would run a `$(...)` or a backtick of the message.
SAVE_REQUEST = ('.sci/sci request "<their message>"' if WINDOWS else
                ".sci/sci request - <<'END_REQUEST' (next lines: their message, then a line END_REQUEST).")


def finish_text(t, live_tree):
    return ("%s. If %s is complete: `.sci/sci done -m \"<type>: <summary>\"` (it locks the tests, runs the full "
            "verify, commits and starts the next task). If not: the next small step, then `.sci/sci check`."
            % ("Check passes" if live_tree else "The last check passed", t["id"]))


def files_moved(t, live_tree, live_ok):
    """Whether the files are known to differ from those that the last check of `t` saw."""
    lc = t.get("last_check") or {}
    return bool(lc.get("restored") or live_tree and lc.get("tree") not in (None, live_tree) and not live_ok)


FINISHED = "All tasks done and the final verify passed"


def compute_next(st, cfg, live_tree=None, live_ok=None, job=None):
    if st.get("paused"):
        return "Harness paused (`.sci/sci unpause` to resume)."
    if job:
        return ("Wait for the running %s: `.sci/sci wait` (repeat until it finishes). Meanwhile read code or use "
                "note/hyp/now; do not edit files." % (job.get("label") or "sci command"))
    if not st.get("objective"):
        return 'Set the objective: .sci/sci objective "<one-line goal>"'
    tasks = st["tasks"]
    if not tasks and st.get("asked") is False:
        return ("Save what the human asked for, word for word: a summary of this conversation will drop parts of it. "
                + SAVE_REQUEST + " Then plan the tasks.")
    if not tasks:
        nxt = ('Plan: explore (.sci/sci map, .sci/sci find <symbol>), then add a task for each change that can be tested alone: '
               '.sci/sci task add "<title>" --verify "<cmd>" --scope <path>')
        if not st.get("baseline") and (cfg.get("regress_cmd") or cfg.get("test_cmd")):
            nxt += ". Once, before task 1: .sci/sci baseline"
        return nxt
    t = active_task(st)
    if t:
        if t.get("stop"):
            if int(t.get("resets") or 0) >= 2:
                return ("ESCALATE: %s still fails after %d fresh starts. Stop and ask the human: `.sci/sci task block %s "
                        "--reason \"<what you tried and what blocks you>\"`, then continue with another task."
                        % (t["id"], t["resets"], t["id"]))
            if t.get("stop_cycles", 0) >= 1 or int(t.get("strikes") or 0) >= 6:
                return ("ESCALATE: %s failed 6+ fix attempts. Run `.sci/sci restore --to start`, write down a different "
                        "approach (.sci/sci note --kind decision), or `.sci/sci task block %s --reason \"<question>\"` and ask "
                        "the human." % (t["id"], t["id"]))
            return ("STOP (3 failed fixes on %s): do not edit code. `.sci/sci hyp add` >=2 causes, test each with a "
                    "small `.sci/sci run` experiment, then `.sci/sci hyp refute|confirm H<n> \"<evidence>\"`." % t["id"])
        if st.get("violations"):
            return "Guard violation: %s. %s" % (trunc(fmt_viol(st["violations"][0]), 140), guard_fix_hint(st["violations"]))
        if rewrote_next(t, cfg):
            return rewrote_next(t, cfg)
        lc = t.get("last_check")
        if files_moved(t, live_tree, live_ok):
            return "Files changed since the last check, which %s. Run `.sci/sci check`." % (
                "passed" if lc.get("ok") else "failed: the fix may be in them already")
        if lc and lc.get("empty"):
            return ("No test ran, so nothing was checked. Write the test that the verify command names, or correct the "
                    "name (`.sci/sci task amend %s --verify \"...\" --reason \"...\"`), then `.sci/sci check`." % t["id"])
        if lc and lc.get("ok") and t.get("uncompiled"):
            return uncompiled_text(t["uncompiled"])
        if lc and lc.get("ok") and t.get("verified_tree") and t.get("verified_full") and (
                not live_tree or live_tree == t["verified_tree"] or live_ok):
            return 'Verified. Run `.sci/sci done -m "<type>: <summary>"`.'
        p = t.get("pending")  # the step the last verify failed on (set_pending)
        if not is_locked(t) and not (lc and (lc.get("broke") or p and lc.get("by_verify"))):
            if lc is None:
                return ("Read the code (.sci/sci find <symbol>), write or pick the acceptance test, then `.sci/sci check` "
                        "(FAIL expected for new behavior, PASS for a refactor).")
            if lc.get("ok"):
                return finish_text(t, live_tree)
            return ("If the check fails for the expected reason (feature missing, not a broken test), lock the "
                    "acceptance tests: `.sci/sci lock`, then implement in small steps.")
        if lc is None or not lc.get("ok"):
            g = p["name"] if p and p["kind"] == "golden" else None
            if g and (st["goldens"].get(g, {}).get("last") or {}).get("lost"):
                return ("The reference file of golden %s is lost. Record it again, on code that you trust: `.sci/sci golden "
                        "update %s --reason \"its file was lost\"`, then `.sci/sci verify`." % (g, g))
            if g and (st["goldens"].get(g, {}).get("last") or {}).get("crashed"):
                return ("The command of golden %s fails, so there are no numbers to compare; its output says why. Fix the code, "
                        "then `.sci/sci check`: it reruns the golden. Strike %d/3." % (g, t.get("strikes", 0)))
            if g and g in st["goldens"] and not (st["goldens"][g].get("last") or {}).get("ok"):
                return ('Golden %s changed. Not intended: fix the code, then `.sci/sci check` (it reruns the golden). '
                        'Intended (bug fix, better method): `.sci/sci golden update %s --reason "..."`, then '
                        '`.sci/sci verify`. Strike %d/3.' % (g, g, t.get("strikes", 0)))
            if g and lc and (lc.get("by_verify") or lc.get("pending_failed") or lc.get("broke")):
                return "Golden %s is up to date. Run `.sci/sci verify` again." % g
            if lc is None and not p:
                return "The tests are locked. Implement in small steps, and run `.sci/sci check` after each."
            if p and lc and lc.get("broke"):
                return ("This task's own check passes, but the change broke an earlier one (%s). %s" % (
                    p["label"], "Fix the code (not the tests), then `.sci/sci check`: it runs both." if p.get("fails", 1) < 4 else
                    "It failed in %d checks in a row. In the middle of a larger change? Go on. Trying to fix it? Find the cause "
                    "first (`.sci/sci hyp add`, a small `.sci/sci run` experiment), or go back: `.sci/sci restore`." % p["fails"]))
            if p:
                return ("Fix the code (not the tests), then `.sci/sci check`; it also reruns what failed (%s). Strike "
                        "%d/3." % (p["label"], t.get("strikes", 0)))
            cause = hyps_for(st, t["id"], "confirmed")[-1:]
            if cause and not t.get("strikes"):
                return "Fix the confirmed cause (%s: %s), then `.sci/sci check`." % (cause[0]["id"], trunc(cause[0]["text"], 160))
            return "Fix the code (not the tests), then `.sci/sci check`. Strike %d/3." % t.get("strikes", 0)
        if p and p.get("passed_tree") != lc.get("tree"):
            return "Run `.sci/sci check`: it also reruns what failed (%s)." % p["label"]
        return finish_text(t, live_tree)
    nxt = next_eligible(st)
    if nxt:
        start = "`.sci/sci task start` (%s: %s)." % (nxt["id"], trunc(nxt["title"], 70))
        if not st.get("baseline") and (cfg.get("regress_cmd") or cfg.get("test_cmd")) and not any(
                x.get("started") or x["status"] == "done" for x in tasks):
            return ("Before the first task run `.sci/sci baseline`, once: it records which tests fail already, and from then on "
                    "every verify runs all tests. Then " + start)
        return "Start the next task: " + start
    if all(x["status"] == "done" for x in tasks):
        lv, suite = st.get("last_verify") or {}, unused_suite(st, cfg)
        add_suite = ("All tasks are done, but only their own checks ran, never the whole test suite. Run `%s`, then "
                     "`.sci/sci verify`." % set_suite(suite)) if suite else ""
        if (lv.get("ok") and not lv.get("quick") and not lv.get("task") and lv.get("sig") in (None, gate_sig(st, cfg))
                and (lv.get("t") or "") >= max(x.get("done_at") or "" for x in tasks)
                and (live_tree is None or lv.get("tree") in (None, live_tree) or live_ok)):
            if st.get("gaps"):
                return ("%s, but %d line(s) in the code say that something is missing, for example %s: `%s`. Did the human ask "
                        "for it (`.sci/sci request`)? Then it is not done yet: `.sci/sci task add`. Otherwise `.sci/sci report`: "
                        "it lists them for the human."
                        % (FINISHED, len(st["gaps"]), st["gaps"][0]["p"], trunc(st["gaps"][0]["text"], 110)))
            return add_suite or (
                "%s%s. Is everything done that the human asked for (`.sci/sci request`)? If not: `.sci/sci task add`. If so: "
                "`.sci/sci report`, and give the human the report with every NEEDS YOUR REVIEW item."
                % (FINISHED, "" if cfg.get("regress_cmd") else
                   " (no command that runs all tests is set: it ran only the tasks' own checks)"))
        same = not lv.get("task") and live_tree in (None, lv.get("tree"))  # nothing changed since the last final verify
        if same and st.get("violations"):
            return "Guard violation: %s. %s Then `.sci/sci verify`." % (
                trunc(fmt_viol(st["violations"][0]), 140), guard_fix_hint(st["violations"]))
        bad = lv.get("failed") if same else None
        if bad and bad["kind"] == "golden":
            return ("The final verify failed: golden %s changed. Intended? `.sci/sci golden update %s --reason \"...\"`, then "
                    "`.sci/sci verify`. Not intended? `.sci/sci task add \"Fix golden %s\" --verify \"<tests of that code>\"`; its "
                    "`done` checks the golden again." % (bad["name"], bad["name"], bad["name"]))
        if bad:
            old = ("Failed before the work began too? `.sci/sci baseline` records it as known, and the human sees that. If not: "
                   "add") if bad["kind"] == "suite" and not st.get("baseline") else "Add"
            return ("The final verify failed (%s). %s a task that fixes it: `.sci/sci task add \"Fix: %s\" --verify %s`, then "
                    "`.sci/sci task start`." % (bad["label"], old, bad["label"], json.dumps(bad["cmd"], ensure_ascii=False)))
        if unproven(st):
            return ("All tasks are done, but no full verify has covered %s yet. Run `.sci/sci verify`, then report to the human "
                    "with `.sci/sci report`. No time for it? The report names what is not verified: say so to the human."
                    % ids(unproven(st)))
        return add_suite or ("All tasks done. Run `.sci/sci verify` (final regression), then report to the human with "
                             "`.sci/sci report`.")
    blocked = [x for x in tasks if x["status"] == "blocked"]
    if blocked:
        return "Remaining tasks are blocked. Ask the human: " + "; ".join(
            "%s: %s" % (x["id"], trunc(x.get("block_reason", ""), 100)) for x in blocked[:3]) + (
            ". With the answer: `.sci/sci task unblock %s --answer \"<answer>\"`." % blocked[0]["id"])
    return "No eligible task (check dependencies): .sci/sci task list"


def task_counts(st):
    c = {"done": 0, "todo": 0, "active": 0, "blocked": 0}
    for t in st["tasks"]:
        c[t["status"]] = c.get(t["status"], 0) + 1
    return c


def check_state(t, rel=True):
    lc = t.get("last_check")
    if not lc:
        return "not run"
    when = ago(lc.get("t")) if rel else "at " + (lc.get("t") or "?")[11:16] + "Z"
    return "%s %s" % ("PASS" if lc.get("ok") else "FAIL", when)


def anchor_block(st):
    """Short re-orientation block. Hooks inject this before model calls; resume prints a longer version."""
    if st.get("paused"):
        return "[sci] harness paused in this repo (`.sci/sci unpause` to resume)."
    c = task_counts(st)
    late = unproven(st)
    lines = ["[sci] Objective: " + trunc(st.get("objective") or "(not set)", 180),
             "[sci] Progress: %d/%d tasks done%s" % (c["done"], len(st["tasks"]), ", %d of them not verified (%s)" % (
                 len(late), ids(late)) if late else "")]
    t = active_task(st)
    if t:
        lines.append("[sci] Active %s: %s | verify: %s" % (t["id"], trunc(t["title"], 90), trunc(t["verify"], 90)))
        lines.append("[sci] Last check: %s | strikes %d/3 | scope: %s" % (
            check_state(t, rel=False), t.get("strikes", 0), trunc(", ".join(t["scope"]) or "(none)", 80)))
        if st.get("now") and st["now"].get("task") == t["id"]:
            lines.append("[sci] Doing: " + trunc(st["now"]["text"], 160))
    lines.append("[sci] NEXT: " + (st.get("next") or ""))
    lines.append("[sci] Lost context? Run `.sci/sci resume`. Never edit .sci/ by hand.")
    return "\n".join(lines)


def anchor_line(st):
    t = active_task(st)
    if st.get("paused"):
        return "[sci] paused"
    if t:
        return "[sci] %s \"%s\" | check %s | strikes %d/3 | NEXT: %s" % (
            t["id"], trunc(t["title"], 50), check_state(t), t.get("strikes", 0), trunc(st.get("next", ""), 260))
    return "[sci] no active task | NEXT: " + trunc(st.get("next", ""), 260)


# What the human asked for, in their own words. A summary drops rules first ("run the linter before each commit", "leave
# the old API alone"), and a plan holds only what the agent made of them. Kept in the git directory, one JSON object per line: a hook
# appends to it without touching the plan.
REQUEST_MAX = 200000  # characters of one message that are kept
REQUEST_PART = 10000  # how many of them `request R1` prints at once: the tools of some agents cut a longer output
ROUTINE_RE = re.compile(
    r"(?i)^(?:(?:ok(?:ay)?|yes|yep|yeah|no|nope|y|n|sure|fine|good|great|nice|cool|perfect|thanks?|thank you|please|pls|now|"
    r"and|then|so|go(?: on| ahead)?|continue|carry on|keep going|proceed|resume|next|done|hi|hello|hey|(?:from )?where "
    r"(?:you|we) left(?: off)?|with (?:it|that)|(?:the|your) (?:work|task|plan)|progress|status|update|cd|ls|test)[\s,.!?;:-]*)+$|"
    r"^(?:how (?:much|many|long|far)|what(?:'s| is) (?:the |your )?(?:progress|status|next)|does it|is it|are you|did (?:it|you))"
    r"\b[^.!\n]*\?+$|^<(?:skill|command|task|system|local|environment)[\w-]*[ >]")
RULE_RE = re.compile(r"(?i)\b(?:do not|don'?t|never|must|only|always|without|make sure|ensure|avoid|should(?:n'?t)?|no need|"
                     r"instead of|exactly|keep|not? (?:allowed|excuses)|have to|absolutely)\b")


def requests_path(repo):
    return repo.backup_dir / "requests.jsonl"


def add_request(repo, text, src, t=None):
    """Save a message of the human. False for one that asks for nothing new ("continue", "progress?")."""
    text = SECRET_RE.sub("<key removed>", (text or "").replace("\r\n", "\n")).strip()
    if ROUTINE_RE.match(re.sub(r"(?:^|\s)/[\w:-]+(?=\s|$)", " ", text).strip() or "ok"):
        return False
    rec = {"t": t or now_iso(), "src": src, "text": text}
    if len(text) > REQUEST_MAX:
        rec["n"] = len(text)
        rec["text"] = "%s\n[... %d characters left out ...]\n%s" % (
            text[:REQUEST_MAX * 3 // 4], len(text) - REQUEST_MAX, text[-(REQUEST_MAX // 4):])
    path = requests_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path), "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return True


def said_in(part, whole):
    """Whether `part` only repeats what `whole` says: whole sentences or lines of it, or a long beginning. Not when it stops
    within a word: "port it to C" is no copy of "port it to C++"."""
    i = whole.find(part) if len(part) > 20 else -1
    if i < 0:
        return False
    before, after = whole[max(i - 2, 0):i], whole[i + len(part):][:1]
    return (i == 0 or before[-1] == "\n" or before.strip()[-1:] in (".", "!", "?", ":", ";")) and (
        after in ("", "\n", ".", "!") or i == 0 and len(part) >= 100 and after == " ")


def load_requests(repo):
    """[{id, t, last, times, src, text, n}], in the order they were first said. A message said again counts up, but only the
    same one: a single sign can be the whole correction (+5, -5). The agent's copy of a message that a hook saved, or of a
    part of it, is left out."""
    res, seen = [], {}
    for ln in (read_text(requests_path(repo)) or "").splitlines():
        try:
            rec = json.loads(ln)
            flat = "\n".join(x for x in (" ".join(y.split()) for y in rec["text"].splitlines()) if x).rstrip(" .!")
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        key, hook = flat[:1].lower() + flat[1:].replace("\n", " "), rec.get("src") == "hook"
        new = {"t": rec.get("t") or "", "last": rec.get("t") or "", "src": rec.get("src"), "text": rec["text"],
               "n": rec.get("n") or len(rec["text"]), "flat": flat}
        q, copies = seen.get(key), []
        if q is None and hook:
            copies = [x for x in res if x["src"] != "hook" and said_in(x["flat"], flat)]
            q = copies[0] if copies else None
        elif q is None:
            q = next((x for x in res if x["src"] == "hook" and said_in(flat, x["flat"])), None)
        if q is None:
            res.append(dict(new, id="R%d" % (len(res) + 1), times=1))
            seen[key] = res[-1]
        elif hook and q["src"] != "hook":  # the human's own words take the place of the agent's copy of them
            for k in [k for k, x in seen.items() if x in copies]:
                del seen[k]
            for x in copies[1:]:
                x["part"] = True  # not removed: the numbers of the others must not change
            q.update(new)
            seen[key] = q
        elif hook == (q["src"] == "hook"):
            q["times"] += 1
            q["last"] = new["last"]
    return [q for q in res if not q.get("part")]


def digest(text, width):
    """`text` in about `width` characters: how it starts, then its sentences that state a rule."""
    flat = " ".join(text.split())
    if len(flat) <= width:
        return flat
    parts = [" ".join(p.split()) for p in re.split(r"(?<=[.!?;])\s+|\n+", text) if p.strip()]
    keep, used = set(), 0
    for rules in (False, True):
        for i, p in enumerate(parts):
            if i in keep or (rules and not RULE_RE.search(p)):
                continue
            if used + len(p) > (width if rules else width * 2 // 5):
                if rules:
                    continue
                break
            keep.add(i)
            used += len(p) + 1
    if not keep:
        return trunc(flat, width)
    L, last = [], -1
    for i in sorted(keep):
        L += (["..."] if i != last + 1 else []) + [parts[i]]
        last = i
    return " ".join(L + (["..."] if last != len(parts) - 1 else []))


def request_lines(repo, st, budget=2400):
    """The human's requests for a briefing: the one that began this objective, the newest four, then as many as fit:
    what they had to say twice and what states a rule first."""
    reqs = load_requests(repo)
    if not reqs:
        return []
    hist = st.get("objective_history") or []
    since = hist[-1].get("t") or "" if hist else ""
    first = ([q for q in reqs if q["t"] <= since] or reqs[:1])[-1]

    def line(q, width):
        text = digest(q["text"], width)
        return '  %s [%s%s] "%s"%s' % (q["id"], q["last"][5:10], ", said %d times" % q["times"] if q["times"] > 1 else "", text,
                                       "" if q["n"] <= width else " (all %d characters: .sci/sci request %s)" % (q["n"], q["id"]))
    shown = {first["id"]: line(first, 480)}  # at most 20: a list nobody reads helps nobody
    used = len(shown[first["id"]])
    new = sorted(reqs, key=lambda x: x["last"], reverse=True)
    lasting = [q for q in new[4:] if q["times"] > 1 or RULE_RE.search(q["text"])]
    for q in new[:4] + lasting + new[4:]:
        ln = line(q, 240)
        if q["id"] not in shown and used + len(ln) <= budget and len(shown) < 20:
            shown[q["id"]] = ln
            used += len(ln)
    L = ["THE HUMAN ASKED (their own words; what they said last counts most):"]
    L += [shown[q["id"]] for q in sorted(reqs, key=lambda x: x["last"]) if q["id"] in shown]
    if len(shown) < len(reqs):
        L.append("  ... and %d older ones: .sci/sci request" % (len(reqs) - len(shown)))
    return L


def hyps_for(st, tid=None, status=None):
    return [h for h in st["hyps"] if (tid is None or h.get("task") == tid) and (status is None or h["status"] == status)]


def render_handoff(st, cfg, asked=()):
    c = task_counts(st)
    L = ["# sci handoff", "",
         "_Generated %s by sci %s. Do not edit; run `.sci/sci resume` for a live briefing._" % (now_iso(), VERSION),
         "", "**Objective:** " + (st.get("objective") or "(not set)"), ""] + (list(asked) + [""] if asked else []) + [
         "**Next:** " + (st.get("next") or ""), "",
         "## Tasks (%d/%d done)" % (c["done"], len(st["tasks"]))]
    mark = {"done": "[x]", "active": "[>]", "blocked": "[!]", "todo": "[ ]"}
    for t in st["tasks"]:
        extra = ""
        if t["status"] == "done" and t.get("commit"):
            extra = " (commit %s)" % t["commit"][:8]
        if t["status"] == "blocked":
            extra = " BLOCKED: " + t.get("block_reason", "")
        L.append("- %s %s %s%s" % (mark.get(t["status"], "[?]"), t["id"], t["title"], extra + aside_text(t)))
    t = active_task(st)
    if t:
        L += ["", "## Active task %s" % t["id"], "- Title: " + t["title"], "- Verify: `%s`" % t["verify"],
              "- Scope: " + (", ".join(t["scope"]) or "(none)"),
              "- Invariants: " + ("; ".join(t["invariants"]) or "(none)"),
              "- Locked: " + lock_desc(t),
              "- Unlocked for this task: " + (", ".join(t.get("unlocked") or []) or "(none)"),
              "- Last check: %s; strikes %d/3" % (check_state(t), t.get("strikes", 0))]
        if st.get("now") and st["now"].get("task") == t["id"]:
            L.append("- Doing: " + st["now"]["text"])
    ref = hyps_for(st, status="refuted")
    if ref:
        L += ["", "## Ruled out (tested and false; do not re-test)"]
        L += ["- %s [%s] %s -- evidence: %s" % (h["id"], h.get("task") or "-", h["text"], h.get("evidence", ""))
              for h in ref]
    conf = hyps_for(st, status="confirmed")
    if conf:
        L += ["", "## Confirmed findings"]
        L += ["- %s [%s] %s -- evidence: %s" % (h["id"], h.get("task") or "-", h["text"], h.get("evidence", ""))
              for h in conf]
    opn = hyps_for(st, status="open")
    if opn:
        L += ["", "## Open hypotheses"] + ["- %s [%s] %s" % (h["id"], h.get("task") or "-", h["text"]) for h in opn]
    notes = [n for n in st["notes"] if not n.get("dropped")]
    if notes:
        L += ["", "## Notes"] + ["- N%s [%s] %s" % (n["id"], n["kind"], n["text"]) for n in notes]
    if st["goldens"]:
        L += ["", "## Golden outputs"]
        for name, g in sorted(st["goldens"].items()):
            last = g.get("last") or {}
            L.append("- %s: %d numbers, rtol=%g atol=%g, last check %s" % (
                name, g.get("n", 0), g.get("rtol", 0), g.get("atol", 0),
                ("OK" if last.get("ok") else "FAIL") + " " + ago(last.get("t")) if last else "never"))
    if st["review"]:
        L += ["", "## Needs human review"] + ["- [%s] %s %s: %s" % (r["kind"], r.get("task") or "-", r["t"], r["msg"])
                                              for r in st["review"]]
    L += ["", "## Commands", "`.sci/sci resume` | `check` | `verify` | `done -m` | `restore` | `hyp add` | `note` | "
          "`help`"]
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- golden numbers

GOLD_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])[-+]?(?:(?:\d+\.\d*|\.\d+|\d+)(?:[eEdD][-+]?\d+)?|"
                         r"(?:nan|inf(?:inity)?)\b)(?![A-Za-z0-9_]|\.\d)", re.I)


def parse_numbers(lines, filt=None):
    rx = re.compile(filt) if filt else None
    vals = []
    for ln in lines:
        if rx is not None and not rx.search(ln):
            continue
        for tok in GOLD_NUM_RE.findall(ln):
            try:
                vals.append(float(tok.replace("d", "e").replace("D", "e")))
            except ValueError:
                pass
    return vals


def compare_numbers(ref, new, rtol, atol):
    if len(ref) != len(new):
        return False, "count changed: %d -> %d numbers (output format changed?)" % (len(ref), len(new)), []
    bad, max_abs, max_rel = [], 0.0, 0.0
    for i, (a, b) in enumerate(zip(ref, new)):
        if math.isnan(a) or math.isnan(b):
            ok = math.isnan(a) and math.isnan(b)
        elif math.isinf(a) or math.isinf(b):
            ok = a == b
        else:
            d = abs(a - b)
            ok = d <= atol + rtol * abs(a)
            max_abs = max(max_abs, d)
            if a != 0:
                max_rel = max(max_rel, d / abs(a))
            elif d != 0:
                max_rel = float("inf")
        if not ok:
            bad.append(i)
    msg = "%d/%d numbers outside tolerance; max abs err %.3g, max rel err %.3g" % (len(bad), len(ref), max_abs, max_rel)
    return not bad, msg, bad


def undo_golden_edit(store, name):
    """The numbers of a golden change only through `golden update`: an edit of its file is undone. Lines to print."""
    p, sha = golden_path(store.repo, name), (store.st["goldens"].get(name) or {}).get("sha")
    if not sha or file_sha(p) == sha or not protected_copy_path(store.repo, sha).exists():
        return []
    gone = not p.exists()
    p.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(str(protected_copy_path(store.repo, sha)), str(p))
    return ["WARNING: .sci/golden/%s.json was %s outside sci, so sci put the recorded numbers back. To change them: "
            ".sci/sci golden update %s --reason \"...\"" % (name, "deleted" if gone else "edited", name)]


def save_golden(repo, name, rec):
    """Write a golden's file and a copy to compare it with; returns its digest for the state."""
    atomic_write(golden_path(repo, name), json.dumps(rec, indent=1))
    sha = file_sha(golden_path(repo, name))
    store_protected_copy(repo, golden_path(repo, name), sha)
    return sha


def golden_path(repo, name):
    return repo.dir / "golden" / (name + ".json")


def golden_key(repo, name):
    """The name under which sci remembers a golden's last PASS and duration; other numbers or tolerances, another name."""
    return "golden:%s|%s" % (name, sha256_text(read_text(golden_path(repo, name)) or "")[:16])


def golden_check_one(store, name, label_prefix="golden", timeout=None):
    """Run golden `name` and compare its numbers. Returns (ok, lines, record for goldens[name]["last"], seconds);
    the caller stores the record (it runs without the state lock)."""
    repo, cfg = store.repo, store.cfg
    note = undo_golden_edit(store, name)
    try:
        with open(str(golden_path(repo, name)), encoding="utf-8") as f:
            ref = json.load(f)
    except (OSError, ValueError):
        return False, ["FAIL %s %s: reference file .sci/golden/%s.json is missing or corrupt" % (
            label_prefix, name, name)], {"ok": False, "t": now_iso(), "lost": True}, 0.0
    limit = int(ref.get("timeout") or cfg["verify_timeout"])
    r = run_cmd(store, ref["cmd"], "golden-" + name, None, min(limit, timeout or limit))
    if not r.ok:
        return (False, note + report_run(repo, cfg, r, "%s %s (command failed)" % (label_prefix, name)),
                {"ok": False, "t": now_iso(), "timed_out": r.timed_out, "crashed": True}, r.secs)
    vals = parse_numbers(r.lines[1:], ref.get("filter"))
    refv = [float(v) for v in ref["values"]]
    ok, msg, bad = compare_numbers(refv, vals, float(ref["rtol"]), float(ref["atol"]))
    last = {"ok": ok, "t": now_iso(), "msg": msg}
    if ok:
        return True, note + ["PASS %s %s: %d numbers within rtol=%g atol=%g" % (label_prefix, name, len(refv),
                                                                        float(ref["rtol"]), float(ref["atol"]))], last, r.secs
    out = note + ["FAIL %s %s: %s | log %s" % (label_prefix, name, msg, repo.rel(r.log))]
    for i in bad[:8]:
        out.append("  value #%d: reference %r, now %r" % (i, refv[i], vals[i]))
    out.append("  If this change of numbers is intended (better scheme, bug fix), justify it: "
               ".sci/sci golden update %s --reason \"...\"" % name)
    return False, out, last, r.secs


# --------------------------------------------------------------------------- toolchain detection

def type_check(root):
    """The command that checks the types of a TypeScript project, or "" (none, or the compiler is not a dependency)."""
    try:
        pkg = json.loads(read_text(Path(root) / "package.json") or "{}")
        deps = set(pkg.get("dependencies") or {}) | set(pkg.get("devDependencies") or {})
        if "typescript" not in deps or not (Path(root) / "tsconfig.json").is_file():
            return ""
        name = next((s for s in ("typecheck", "type-check", "check-types") if s in (pkg.get("scripts") or {})), None)
    except (ValueError, TypeError, AttributeError):
        return ""
    return "npm run %s" % name if name else "npx tsc --noEmit"


def unused_suite(st, cfg):
    """The command that runs all tests of the project, as long as no verify runs it. "" when none is known."""
    return "" if cfg.get("regress_cmd") else st.get("suite_said") or cfg.get("test_cmd") or ""


def set_suite(cmd):
    return ".sci/sci config set regress_cmd " + json.dumps(cmd, ensure_ascii=False)


def suite_hint(store, paths):
    """Said once, as long as a verify runs only the checks of the tasks: lines to print. The project may have got its first
    tests just now."""
    st, cfg = store.st, store.cfg
    if cfg.get("regress_cmd") or st.get("suite_said"):
        return []
    root = store.repo.root
    cmd = cfg.get("test_cmd") or (detect_toolchain(root)[0] if any(is_test(p, cfg) for p in paths) else "")
    if cmd:
        types = type_check(root)
        st["suite_said"] = " && ".join(x for x in (types if types not in cmd else "", cmd) if x)
        return ["The project's whole test suite does not run with the verify yet. To add it: " + set_suite(st["suite_said"])]
    if st.get("suite_said") is None:
        st["suite_said"] = ""
        return ["No command that runs all tests is set, so a verify runs only the checks of the tasks. Does the project have "
                "more tests? " + set_suite("<command>")]
    return []


PROJECT_RE = re.compile(r"(?:^|/)(?:Cargo\.toml|package\.json|pyproject\.toml|setup\.py|pytest\.ini|tox\.ini|go\.mod|"
                        r"Project\.toml|fpm\.toml|CMakeLists\.txt)\Z")
NO_PROJECT_RE = re.compile(r"(?:^|/)(?:\.\w[^/]*|\.?vendor(?:ed)?|third[_-]?party|node_modules|target|build|dist|examples?|"
                           r"samples?|demos?|templates?|fixtures?|testdata|tests?|benches|benchmarks?|docs?)/")


def projects_below(root):
    """[(folder, command that runs its tests)] of the projects in subfolders; a folder inside one of them belongs to it."""
    files = git(root, ["ls-files", "-co", "--exclude-standard", "-z"], check=False).stdout.split("\0")
    folders, found = set(p.rsplit("/", 1)[0] for p in files if 0 < p.count("/") <= 3 and PROJECT_RE.search(p)
                         and not NO_PROJECT_RE.search(p) and not re.search(r"[\"'$`\\]", p)), []
    for d in sorted(folders, key=lambda x: (x.count("/"), x)):
        if not any(d.startswith(x + "/") for x, _ in found) and len(found) < 5:
            cmd = detect_toolchain(Path(root) / d, below=False)[0]
            found += [(d, cmd)] if cmd else []
    return found


def in_folders(found):
    """One command that runs the commands of `projects_below` one after the other, in any shell."""
    parts, at = [], "."
    for d, cmd in found:
        to = os.path.relpath(d, at).replace(os.sep, "/")
        parts += ["cd " + (to if re.match(r"[\w./-]+\Z", to) else '"%s"' % to), cmd]
        at = d
    return " && ".join(parts)


def detect_toolchain(root, below=True):
    """(command that runs all tests of the project in `root`, or in its subfolders when it has none itself; notes)."""
    root = Path(root)
    notes, cmd = [], ""

    def has(*names):
        return any((root / n).exists() for n in names)

    py = None
    for cand in (".venv/bin/python", "venv/bin/python", "env/bin/python",
                 ".venv/Scripts/python.exe", "venv/Scripts/python.exe", "env/Scripts/python.exe"):
        if (root / cand).exists():
            py = cand
            break
    pyproj = has("pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini", "conftest.py")
    root_tests = any(root.glob("test*.py"))
    if pyproj or root_tests or ((root / "tests").is_dir() and any((root / "tests").glob("*.py"))):
        found = python_argv()
        interp_s = py or (" ".join(found) if found else PY_HINT)
        if py and WINDOWS and not windows_bash():
            interp_s = py.replace("/", "\\")  # cmd.exe reads /Scripts as a switch
        interp_exec = [str(root / py)] if py else (found or [sys.executable])
        try:
            probe = subprocess.run(interp_exec + ["-m", "pytest", "--version"], cwd=str(root),
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   encoding="utf-8", errors="replace", timeout=60)
            has_pytest = probe.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            has_pytest = False
        if has_pytest:
            cmd = "%s -m pytest -q" % interp_s
        elif has("uv.lock") and shutil.which("uv"):
            cmd = "uv run pytest -q"
        elif has("pixi.toml") and shutil.which("pixi"):
            cmd = "pixi run pytest -q"
        else:
            start = "tests" if (root / "tests").is_dir() and not root_tests else "."
            cmd = "%s -m unittest discover -s %s -q" % (interp_s, start)
            notes.append("pytest not importable with %s; using unittest. Set test_cmd if the project uses pytest "
                         "in another environment (conda/module/venv)." % interp_s)
        notes.append("Python project detected -> %s" % cmd)
    alts = []
    if has("Cargo.toml"):
        # Every test target runs even after one fails, so a known failure cannot hide a new one.
        nextest = has(".config/nextest.toml") and shutil.which("cargo-nextest")
        alts.append("cargo nextest run --no-fail-fast" if nextest else "cargo test --no-fail-fast -q")
        pyproject = read_text(root / "pyproject.toml") or ""
        if re.search(r"maturin|setuptools[-_]rust|pyo3", pyproject, re.I):
            notes.append("Rust extension for Python (%s). Python tests import the built module, so set a rebuild "
                         "command: .sci/sci config set build_cmd \"maturin develop\" (or \"pip install -e .\"); "
                         "cargo tests run with: cargo test --no-fail-fast -q"
                         % ("maturin" if "maturin" in pyproject.lower() else "setuptools-rust/PyO3"))
    if has("go.mod"):
        alts.append("go test ./...")
    if has("Project.toml"):
        alts.append("julia --project=. -e 'using Pkg; Pkg.test()'")
    if has("fpm.toml"):
        alts.append("fpm test")
    if has("CMakeLists.txt"):
        alts.append("ctest --test-dir build --output-on-failure")
    mk = root / "Makefile"
    if mk.exists() and re.search(r"(?m)^(test|check)\s*:", read_text(mk) or ""):
        alts.append("make test")
    pkg = root / "package.json"
    if pkg.exists():
        try:
            if json.loads(read_text(pkg) or "{}").get("scripts", {}).get("test"):
                pm = ("pnpm" if has("pnpm-lock.yaml") else "yarn" if has("yarn.lock") else
                      "bun" if has("bun.lockb", "bun.lock") else "npm")
                alts.append("%s test%s" % (pm, " --silent" if pm == "npm" else ""))
        except ValueError:
            pass
    if has("DESCRIPTION") and (root / "tests").is_dir():
        alts.append("Rscript -e 'devtools::test()'")
    inner = projects_below(root) if below else []
    if not cmd and not alts and inner:
        cmd = in_folders(inner) if len(inner) < 5 else ""
        notes.append("Projects in subfolders: %s%s" % (", ".join(d for d, _ in inner), "" if cmd else ", and more. Set the "
                     "command that tests those the work is about: " + set_suite("cd <folder> && <command>")))
    else:
        alts += [in_folders([x]) for x in inner]
    types = type_check(root)
    if types:
        notes.append("TypeScript: the test runner does not check types. A suite that does both: .sci/sci config set "
                     "regress_cmd \"%s\"" % " && ".join([types] + alts[:1]))
    if not cmd and alts:
        cmd = alts[0]
    if alts:
        notes.append("Other runners seen: " + " | ".join(alts))
    compiled = []
    for pat in ("*.pyx", "*.f90", "*.F90", "*.f", "*.c", "*.cpp", "*.cu"):
        out = [x for x in git(root, ["ls-files", "-z", "--", pat, "**/" + pat], check=False).stdout.split("\0") if x]
        if out:
            compiled.append("%d %s" % (len(out), pat))
    if compiled and pyproj:
        notes.append("Compiled sources tracked (%s). If tests import compiled extensions, set a rebuild command: "
                     ".sci/sci config set build_cmd \"<e.g. pip install -e . --no-build-isolation>\"" % ", ".join(compiled))
    return cmd, notes


def repo_map(repo, limit_dirs=14):
    files = [p for p in git(repo.root, ["ls-files", "-z"]).stdout.split("\0") if p]
    lines = ["%d tracked files" % len(files)]
    if not files:
        return lines
    top, exts = {}, {}
    for p in files:
        parts = p.split("/")
        key = parts[0] + ("/" if len(parts) > 1 else "")
        top.setdefault(key, []).append(p)
        ext = os.path.splitext(p)[1].lower() or "(none)"
        exts[ext] = exts.get(ext, 0) + 1
    lines.append("by extension: " + ", ".join("%s %d" % (e, n) for e, n in
                                              sorted(exts.items(), key=lambda kv: -kv[1])[:12]))
    lines.append("top-level (files):")
    ranked = sorted(top.items(), key=lambda kv: -len(kv[1]))
    for key, fl in ranked[:limit_dirs]:
        e = {}
        for p in fl:
            x = os.path.splitext(p)[1].lower() or "(none)"
            e[x] = e.get(x, 0) + 1
        lines.append("  %-28s %6d  %s" % (key, len(fl), ", ".join("%s %d" % kv for kv in
                                                                  sorted(e.items(), key=lambda kv: -kv[1])[:4])))
        if key.endswith("/") and len(fl) > 40 and len(lines) < 40:
            sub = {}
            for p in fl:
                parts = p.split("/")
                if len(parts) > 2:
                    sub[parts[1] + "/"] = sub.get(parts[1] + "/", 0) + 1
            for s, n in sorted(sub.items(), key=lambda kv: -kv[1])[:5]:
                lines.append("      %-24s %6d" % (s, n))
    if len(ranked) > limit_dirs:
        lines.append("  ... %d more top-level entries" % (len(ranked) - limit_dirs))
    keys = [p for p in files if os.path.basename(p) in (
        "pyproject.toml", "setup.py", "setup.cfg", "CMakeLists.txt", "Makefile", "meson.build", "Cargo.toml",
        "go.mod", "Project.toml", "package.json", "environment.yml", "requirements.txt", "conftest.py",
        "pytest.ini", "tox.ini", "noxfile.py", "fpm.toml") and p.count("/") <= 1]
    if keys:
        lines.append("build/test config: " + ", ".join(keys[:12]))
    tdirs = sorted(set(p.split("/")[0] for p in files if p.split("/")[0] in ("tests", "test", "testing")))
    nested = sorted(set("/".join(p.split("/")[:2]) for p in files
                        if len(p.split("/")) > 2 and p.split("/")[1] in ("tests", "test")))
    if tdirs or nested:
        lines.append("test dirs: " + ", ".join((tdirs + nested)[:10]))
    big = []
    for p in files:
        try:
            s = os.path.getsize(str(repo.root / p))
        except OSError:
            continue
        if s > 2 * 1024 * 1024:
            big.append((s, p))
    if big:
        big.sort(reverse=True)
        lines.append("large tracked files (do not read): " + ", ".join("%s (%.0f MB)" % (p, s / 1e6)
                                                                       for s, p in big[:5]))
    return lines


def def_patterns(sym):
    s = re.escape(sym)
    return [
        re.compile(r"^\s*(?:async\s+)?def\s+%s\b" % s),
        re.compile(r"^\s*class\s+%s\b" % s),
        re.compile(r"^%s\s*(?::[^=]*)?=[^=]" % s),
        re.compile(r"^\s*(?:(?:pure|elemental|recursive|impure|module)\s+)*(?:subroutine|function|module|program|"
                   r"type|interface)\s*(?:,[^:]*::)?\s*%s\b" % s, re.I),
        re.compile(r"^\s*(?:[\w()*,=\s]+\s)?function\s+%s\b" % s, re.I),
        re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:default\s+)?(?:const\s+)?(?:async\s+)?(?:unsafe\s+)?"
                   r"(?:extern\s+\"[^\"]*\"\s+)?(?:fn|struct|enum|trait|type|mod|const|static|union)\s+%s\b" % s),
        re.compile(r"^\s*(?:unsafe\s+)?impl\b(?:\s*<[^>]*>)?\s+(?:[\w:<>,&' ]+\s+for\s+)?%s\b" % s),
        re.compile(r"^\s*macro_rules!\s*%s\b" % s),
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\*?\s+%s\b" % s),
        re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?%s\b" % s),
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:const|let|var|class|interface|type)\s+%s\b" % s),
        re.compile(r"^\s*(?:mutable\s+struct|struct|abstract\s+type|primitive\s+type|macro|module)\s+%s\b" % s),
        re.compile(r"^\s*%s\s*\([^)]*\)\s*=[^=]" % s),
        re.compile(r"^\s*(?:typedef\s+)?(?:struct|enum|union|namespace|class)\s+%s\b" % s),
        re.compile(r"^\s*#\s*define\s+%s\b" % s),
        re.compile(r"^[A-Za-z_][\w:<>,\s\*&]*?\b%s\s*\([^;]*$" % s),
    ]


# --------------------------------------------------------------------------- background jobs
#
# check, verify, run, baseline and golden add/update/check run in a detached worker process. The command that
# started the worker relays its output for up to `wait_secs` seconds and then returns, so neither a shell-tool
# timeout nor a session restart can kill a long verify, and `.sci/sci wait` picks the output up again later.

JOB = {}  # set in the worker: {"n", "repo", "data", "lock"}
JOB_RUNNING = 3  # exit code of a command whose background job is still running
OTHER_SANDBOX = ("Job %d (%s) goes on: it runs in another sandbox or container, and nothing there reacted. Stop it from in "
                 "there: `.sci/sci cancel`.")


def jobs_dir(repo):
    return repo.dir / "jobs"


def job_path(repo, n, ext="json"):
    return jobs_dir(repo) / ("%d.%s" % (n, ext))


def read_job(repo, n):
    try:
        with open(str(job_path(repo, n)), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return None


def write_job(repo, n, data):
    with contextlib.suppress(OSError):
        atomic_write(job_path(repo, n), json.dumps(data), sync=False)


def job_numbers(repo):
    try:
        return sorted(int(p.stem) for p in jobs_dir(repo).glob("*.json") if p.stem.isdigit())
    except OSError:
        return []


def job_update(**kw):
    """Record the progress of this worker's job (no-op outside a worker)."""
    if not JOB:
        return
    with JOB["lock"]:
        JOB["data"].update(kw)
        write_job(JOB["repo"], JOB["n"], JOB["data"])


def job_step(label, i, n, est, rest=None):
    """What a background job is doing: step `i` of `n`, its estimated seconds and those of the steps after it."""
    job_update(step=label, step_i=i, step_n=n, step_t=time.time(), step_est=est, rest_est=rest, log=None)


def run_lock_busy(repo):
    """True while another process holds the run lock."""
    p = repo.dir / ".run.lock"
    if _RUN_LOCK_HELD or not p.exists():
        return False
    with file_lock(p, wait=0) as held:
        return not held


def job_alive(repo, j):
    if not j or j.get("state") == "done":
        return False
    if j.get("state") == "starting":
        return time.time() - float(j.get("t0") or 0) < 30
    return run_lock_busy(repo)


def running_job(repo):
    """The background job that is still running (never this worker's own), else None."""
    for n in reversed(job_numbers(repo)[-6:]):
        if JOB and JOB["n"] == n:
            continue
        j = read_job(repo, n)
        if job_alive(repo, j):
            return j
    return None


def starting_job(repo):
    """An earlier background job whose worker has not taken the run lock yet: it goes first."""
    for n in job_numbers(repo)[-6:]:
        if JOB and n >= JOB["n"]:
            continue
        j = read_job(repo, n)
        if j and j.get("state") == "starting" and time.time() - float(j.get("t0") or 0) < 30:
            return j
    return None


def mark_stale_jobs(repo):
    """Called with the run lock held: any other unfinished job lost its process."""
    for n in job_numbers(repo)[-6:]:
        j = read_job(repo, n)
        if j and j.get("state") == "running" and not (JOB and JOB["n"] == n):
            j.update(state="done", rc=1, interrupted=True)
            write_job(repo, n, j)


def job_progress(j):
    now = time.time()
    s = "job %s, %s so far" % (j.get("n"), fmt_secs(now - float(j.get("t0") or now)))
    if j.get("step"):
        k = "%s/%s " % (j.get("step_i"), j.get("step_n")) if (j.get("step_n") or 0) > 1 else ""
        s += "; now %s%s for %s" % (k, j["step"], fmt_secs(now - float(j.get("step_t") or now)))
        if j.get("step_est"):
            s += ", it took %s last time" % fmt_secs(j["step_est"])
    if j.get("log"):
        with contextlib.suppress(OSError):
            quiet = now - os.path.getmtime(j["log"])
            last = next((ln.strip() for ln in reversed(read_log_lines(j["log"])) if ln.strip()), "")
            if last and not last.startswith("$ "):
                s += "; last output %s ago: %s" % (fmt_secs(quiet), trunc(last, 90))
            elif quiet >= 30:
                s += "; no output yet"
    return s


def job_left(j):
    """Estimated seconds until job `j` ends, from what its steps took last time, or None."""
    if not j.get("step_est") and not j.get("rest_est"):
        return None
    ran = time.time() - float(j.get("step_t") or time.time())
    return max(float(j.get("step_est") or 0) - ran, 5.0) + float(j.get("rest_est") or 0)


def busy_text(repo):
    j = running_job(repo)
    if j:
        return ("%s is still running (%s)." % (j.get("label") or "A sci command", job_progress(j)),
                "Wait for it: `.sci/sci wait` (repeat until it finishes). Meanwhile read code or use note/hyp/now; "
                "do not edit files. To stop it: `.sci/sci cancel`.")
    return "Another sci command (check, verify, run, ...) is running in this repo.", "Wait for it to finish, then retry."


def detach_kwargs(breakaway=False):
    if os.name == "posix":
        return {"start_new_session": True}
    flags = 0x00000200 | 0x08000000  # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW (children keep a hidden console)
    return {"creationflags": flags | (0x01000000 if breakaway else 0)}  # CREATE_BREAKAWAY_FROM_JOB


def start_job(repo, argv, label):
    jd = jobs_dir(repo)
    jd.mkdir(parents=True, exist_ok=True)
    nums = job_numbers(repo)
    for old in nums[:-30]:
        for ext in ("json", "out", "seen", "cancel"):
            with contextlib.suppress(OSError):
                job_path(repo, old, ext).unlink()
    n = (nums[-1] if nums else 0) + 1
    while True:
        try:
            fd = os.open(str(job_path(repo, n)), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            n += 1
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"n": n, "argv": argv, "label": label, "state": "starting", "t": now_iso(), "t0": time.time()}, f)
    open(str(job_path(repo, n, "out")), "wb").close()
    try:
        p = subprocess.Popen(self_cmd() + ["_spawn", str(n)] + argv,
                             cwd=os.getcwd(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, **detach_kwargs())
        if wait_for(p, 60) != 0:
            raise OSError("the worker did not start (exit %s)" % p.returncode)
    except (OSError, subprocess.SubprocessError):
        write_job(repo, n, {"n": n, "argv": argv, "label": label, "state": "done", "rc": 1, "t0": time.time()})
        raise
    return n


def spawn_worker(n, argv):
    """Runs in a short-lived middle process, so the worker is not a child of the command that waits for it: a shell
    tool that kills that command's process tree on a timeout cannot reach the worker."""
    repo = Repo(find_root())
    args = self_cmd() + ["_job", str(n)] + argv
    with open(str(job_path(repo, n, "out")), "ab") as f:
        kw = dict(cwd=os.getcwd(), stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT)
        try:
            subprocess.Popen(args, **dict(kw, **detach_kwargs(breakaway=True)))
        except OSError:
            if os.name == "posix":
                raise
            subprocess.Popen(args, **dict(kw, **detach_kwargs()))  # the job object does not allow breakaway
    return 0


def _raise_interrupt(signum, frame):
    raise KeyboardInterrupt


def job_worker(n, argv):
    repo = Repo(find_root())
    JOB.update({"n": n, "repo": repo, "lock": threading.Lock(), "data": read_job(repo, n) or {"n": n, "t0": time.time()}})
    for s in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError, OSError):
            s.reconfigure(line_buffering=True)
    if os.name == "posix":
        signal.signal(signal.SIGTERM, _raise_interrupt)  # `.sci/sci cancel`: stop the command, then exit
    stop, asked = threading.Event(), job_path(repo, n, "cancel")

    def beat():
        last = time.time()
        while not stop.wait(1):
            if os.name == "posix" and asked.exists():  # asked from outside this sandbox, see cancel_job
                with contextlib.suppress(OSError):
                    asked.unlink()
                signal.pthread_kill(threading.main_thread().ident, signal.SIGTERM)
            if time.time() - last >= 5:
                last = time.time()
                job_update(beat=last)
    threading.Thread(target=beat, daemon=True).start()
    rc = 1
    try:
        rc = dispatch(argv)
    finally:
        stop.set()
        for s in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                s.flush()
        job_update(state="done", rc=rc, ended=time.time())
    return rc


def job_label(repo, args):
    try:
        tid = (json.loads(read_text(repo.dir / "state.json") or "{}") or {}).get("active")
    except ValueError:
        tid = None
    c = command_name(args)
    if c == "run":
        return "run " + trunc(" ".join(args.command), 60)
    if c == "golden":
        return " ".join(["golden", args.action] + list(args.names or []))
    return c + (" " + tid if tid and c in ("check", "verify", "done") else "")


def wait_done(repo, n, secs):
    end = time.time() + secs
    while time.time() < end:
        if (read_job(repo, n) or {}).get("state") == "done" and not run_lock_busy(repo):
            return True
        time.sleep(0.2)
    return False


def is_worker(pid, n):
    """Whether process `pid` is the worker of job `n`. A sandbox or container numbers its processes on its own: seen from
    outside, the number in the job file can be any other program's."""
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            words = f.read().decode("utf-8", "replace").split("\0")
    except OSError:
        if os.path.exists("/proc/self/cmdline"):
            return False
        try:  # macOS
            words = subprocess.run(["ps", "-ww", "-o", "args=", "-p", str(pid)], stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace", timeout=10).stdout.split()
        except (OSError, subprocess.TimeoutExpired):
            return True
    return "_job" in words and str(n) in words


def cancel_job(repo, n):
    """Stop job `n`. False if it goes on because it runs in a sandbox where nothing reacted."""
    j = read_job(repo, n) or {}
    pids = [int(x) for x in (j.get("pid"), j.get("child")) if x]
    if os.name == "posix" and pids and not is_worker(pids[0], n):
        with contextlib.suppress(OSError):
            job_path(repo, n, "cancel").touch()  # its worker looks for this file
        return wait_done(repo, n, 10)
    if os.name == "posix":
        if j.get("pid"):
            with contextlib.suppress(OSError):
                os.killpg(int(j["pid"]), signal.SIGTERM)  # the worker stops its command and exits
        if not wait_done(repo, n, 10):
            for pid in pids:  # the worker and its command each lead their own process group
                with contextlib.suppress(OSError):
                    os.killpg(pid, signal.SIGKILL)
    else:
        for pid in pids:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=30)
    wait_done(repo, n, 5)
    j = read_job(repo, n) or j
    if j.get("state") != "done":
        j.update(state="done", rc=130, cancelled=True)
        write_job(repo, n, j)
    return True


def job_seen(repo, n):
    try:
        return json.loads(read_text(job_path(repo, n, "seen")) or "{}")
    except ValueError:
        return {}


def job_interrupted(repo, n, j, left_at):
    j = dict(j, state="done", rc=1, interrupted=True)
    write_job(repo, n, j)
    print("INTERRUPTED: background job %d (%s) stopped before it finished: its process is gone (killed, or the "
          "machine slept or restarted)." % (n, j.get("label") or "?"))
    print("Run the command again. Steps that already passed on these files are reused.")
    beat = float(j.get("beat") or j.get("t0") or 0)
    if left_at and beat and beat - float(left_at) < 20:
        print("It died right after the command that started it returned, so this environment probably ends "
              "background processes. Run sci in the foreground: `.sci/sci config set background false` (and give "
              "your shell tool a long timeout).")
    return 1


def follow_job(repo, n, secs):
    """Relay a job's output until it finishes (exit with its code) or `secs` pass (exit JOB_RUNNING)."""
    out_p, seen_p = job_path(repo, n, "out"), job_path(repo, n, "seen")
    seen = job_seen(repo, n)
    cur = {"pos": int(seen.get("pos") or 0), "buf": b"", "saved": 0}
    began = time.time()
    deadline = began + max(secs, 0)

    def pull(final=False):
        try:
            with open(str(out_p), "rb") as f:
                f.seek(cur["pos"])
                data = f.read()
        except OSError:
            data = b""
        cur["pos"] += len(data)
        lines = (cur["buf"] + data).split(b"\n")
        cur["buf"] = b"" if final else lines.pop()
        if final and lines and not lines[-1]:
            lines.pop()
        for ln in lines:
            print(ln.decode("utf-8", "replace").rstrip("\r"), flush=True)
        if data or final or time.time() - cur["saved"] > 0.4:
            cur["saved"] = time.time()
            with contextlib.suppress(OSError):
                atomic_write(seen_p, json.dumps({"pos": cur["pos"] - len(cur["buf"]), "until": cur["saved"]}), sync=False)

    gone = None
    try:
        while True:
            pull()
            j = read_job(repo, n) or {}
            if j.get("state") == "done":
                pull(final=True)
                return int(j["rc"]) if isinstance(j.get("rc"), int) else 1
            if job_alive(repo, j):
                gone = None
            elif gone is None:
                gone = time.time()
            elif time.time() - gone > 3:
                pull(final=True)
                return job_interrupted(repo, n, j, seen.get("until"))
            if time.time() >= deadline:
                print("STILL RUNNING in the background: %s (%s)." % (j.get("label") or "job %d" % n, job_progress(j)))
                print("Its result is saved even if this session ends. Meanwhile read code or use note/hyp/now, but do not "
                      "edit files.")
                left = job_left(j)
                print("[sci] %sNEXT: `.sci/sci wait` again until it finishes (it waits %ds; `--secs 500` if your shell tool "
                      "may run that long). Put no loop, `sleep` or `&` around it. To stop it: `.sci/sci cancel`."
                      % ("about %s left | " % fmt_secs(left) if left else "", max(int(secs), 1)))
                return JOB_RUNNING
            time.sleep(min(max((time.time() - began) / 20, 0.02), 0.5))  # at most 5% late
    except KeyboardInterrupt:
        print("Interrupted: stopped background job %d." % n if cancel_job(repo, n) else
              OTHER_SANDBOX % (n, (read_job(repo, n) or {}).get("label") or "?"))
        return 130


def job_state_lines(repo):
    """resume/status lines about a running or interrupted background job."""
    live = running_job(repo)
    if live:
        return ["RUNNING: %s (%s). `.sci/sci wait` shows its output; its result is saved when it finishes."
                % (live.get("label"), job_progress(live))], live
    nums = job_numbers(repo)
    j = read_job(repo, nums[-1]) if nums else None
    if j and j.get("state") != "done" and not job_alive(repo, j):
        j.update(state="done", rc=1, interrupted=True)
        write_job(repo, nums[-1], j)
    if j and j.get("interrupted") and time.time() - float(j.get("t0") or 0) < 86400:
        return ["INTERRUPTED: background job %d (%s) stopped before it finished. Run it again; steps that passed on "
                "these files are reused." % (nums[-1], j.get("label"))], None
    return [], None


def cmd_wait(args):
    repo = Repo(find_root())
    nums = job_numbers(repo)
    live = running_job(repo)
    n = int(str(args.job).lstrip("#")) if args.job else (live["n"] if live else (nums[-1] if nums else None))
    j = read_job(repo, n) if n is not None else None
    if not j:
        print("No background job has run in this repo yet.")
        return 0
    try:
        out_size = os.path.getsize(str(job_path(repo, n, "out")))
    except OSError:
        out_size = 0
    if j.get("state") == "done" and int(job_seen(repo, n).get("pos") or 0) >= out_size:
        rc = int(j["rc"]) if isinstance(j.get("rc"), int) else 1
        print("Job %d (%s) already finished (exit %d) and its output was shown. Its last lines:" % (
            n, j.get("label") or "?", rc))
        lines = read_log_lines(job_path(repo, n, "out"))
        while lines and not lines[-1].strip():
            lines.pop()
        for ln in lines[-30:]:
            print(ln)
        return rc
    bg = background_cfg()
    return follow_job(repo, n, args.secs if args.secs is not None else (bg[1] if bg else DEFAULT_CONFIG["wait_secs"]))


def cmd_cancel(args):
    repo = Repo(find_root())
    j = running_job(repo)
    if not j:
        print("No background job is running.")
        return 0
    if not cancel_job(repo, j["n"]):
        print(OTHER_SANDBOX % (j["n"], j.get("label") or "?"))
        return 1
    print("Stopped job %d (%s). Its partial output: .sci/sci wait %d" % (j["n"], j.get("label") or "?", j["n"]))
    return 0


def background_cfg():
    """(enabled, wait_secs) from this repo's sci config, or None when sci is not set up here."""
    try:
        root = find_root()
    except Refuse:
        return None
    try:
        cfg = json.loads(read_text(root / SD / "config.json") or "null")
    except ValueError:
        cfg = None
    if not isinstance(cfg, dict) or not (root / SD / "state.json").exists():
        return None
    env = os.environ.get("SCI_BACKGROUND", "").strip().lower()
    on = cfg.get("background", True) if not env else env not in ("0", "false", "no", "off")
    try:
        secs = int(cfg.get("wait_secs") or DEFAULT_CONFIG["wait_secs"])
    except (TypeError, ValueError):
        secs = DEFAULT_CONFIG["wait_secs"]
    return bool(on), secs


def run_in_background(argv, args, wait_default):
    repo = Repo(find_root())
    if run_lock_busy(repo) or running_job(repo):
        refuse(*busy_text(repo))
    try:
        n = start_job(repo, argv, job_label(repo, args))
    except (OSError, subprocess.SubprocessError) as e:
        print("note: could not start a background worker (%s); running in the foreground." % e)
        with run_lock(repo):
            return int(args.fn(args) or 0)
    return follow_job(repo, n, args.wait if getattr(args, "wait", None) is not None else wait_default)


# --------------------------------------------------------------------------- commands

def out(lines):
    if isinstance(lines, str):
        lines = [lines]
    for ln in lines:
        print(ln)


def footer(store):
    st = store.st
    out(low_disk(store))
    print(anchor_line(st))


def load_store():
    repo = Repo(find_root())
    _ROOT[:] = [repo.root]
    store = Store(repo)
    if store.exists():
        with state_lock(repo, required=False):  # not between two files that another command is saving
            store.load()
    else:
        store.load()
    for w in store.warnings:
        print("WARNING: " + w)
    return store


def find_root():
    here = Path(__file__).resolve()
    if here.parent.name == SD:
        return here.parent.parent
    p = subprocess.run(["git", "rev-parse", "--show-toplevel"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       encoding="utf-8", errors="replace")
    if p.returncode != 0:
        refuse("Not inside a git repository (cwd: %s)." % os.getcwd(),
               "cd into the repository root first. sci needs git; if the project has no git repo, ask the human "
               "to run `git init && git add -A && git commit -m baseline`.")
    root = Path(p.stdout.strip())
    why = Repo(root).foreign()
    if why:
        refuse("The .sci/ folder in this repository was not made here (%s). Do not run `.sci/sci`: it can be any "
               "program, and the plan next to it can hold any command." % why,
               '%s init --objective "<the user\'s request>"  (moves that folder into .git/ and starts a fresh plan). '
               "If the human says the plan is theirs, add --adopt." % self_hint())
    return root


def version_key(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "")) or (0,)


def update_project_copy(repo):
    """Run from the installed skill: give the project this version of the tool, unless its own copy is newer. A copy
    that git tracks came with a clone or a pull, whatever version it claims to be."""
    dst = repo.dir / "sci.py"
    if Path(__file__).resolve().parent.name == SD or not dst.exists():
        return None
    text = read_text(dst) or ""
    m = re.search(r'(?m)^VERSION = "([\w.]+)"', text[:8192])
    have = m.group(1) if m else ""
    brought = git(repo.root, ["ls-files", "-z", "--"] + [
        SD + "/" + n for n in ("sci.py", "sci", "sci.cmd", "run.py", "__pycache__")], check=False).stdout
    if brought:
        shutil.rmtree(str(repo.dir / "__pycache__"), ignore_errors=True)
    if text == read_text(Path(__file__).resolve()) and read_text(repo.dir / "sci") == SCI_WRAPPER and (
            read_text(repo.dir / "run.py") == SCI_STARTER):
        return None
    if version_key(have) > version_key(VERSION) and not brought:
        return None
    vendor_self(repo)
    return have or "?"


# Each interpreter is tried, because on Windows (Git Bash) python3/python may be Microsoft Store stubs.
SCI_WRAPPER = """#!/bin/sh
# sci launcher (generated). Usage: .sci/sci <command>   (see: .sci/sci help)
d=$(dirname "$0")
for py in python3 python; do
  if command -v "$py" >/dev/null 2>&1 && "$py" -c 'import sys; sys.exit(sys.version_info < (3, 8))' >/dev/null 2>&1; then
    exec "$py" "$d/run.py" "$@"
  fi
done
if command -v py >/dev/null 2>&1; then exec py -3 "$d/run.py" "$@"; fi
echo "sci: Python 3.8+ not found (tried python3, python, py -3)" >&2
exit 127
"""

# For cmd.exe and PowerShell, which find .sci/sci.cmd when told to run .sci/sci. The interpreter that ran
# `init` comes first. The last line runs sci and exits with an explicit code: a bare `exit /b` makes `cmd /c`
# (how PowerShell runs .cmd files) report 0. After `purge` this file is gone and cmd.exe would fail reading on
# ("The system cannot find the path specified."), so `(goto) 2>nul` ends the batch first and a child cmd sets the code.
SCI_CMD_WRAPPER = "\r\n".join([
    "@echo off",
    "rem sci launcher (generated). Usage: .sci\\sci COMMAND   (see: .sci\\sci help)",
    "setlocal",
    'set "SCI_PY=%s"',
    'set "SCI_PY_ARG="',
    'if exist "%%SCI_PY%%" goto run',
    'set "SCI_PY=python"',
    "where py >nul 2>nul",
    'if not errorlevel 1 (set "SCI_PY=py" & set "SCI_PY_ARG=-3")',
    ":run",
    '"%%SCI_PY%%" %%SCI_PY_ARG%% "%%~dp0run.py" %%* & if not exist "%%~dp0sci.py" (if errorlevel 1 '
    '((goto) 2>nul & cmd /d /c exit 1) else ((goto) 2>nul & cmd /d /c exit 0)) else if errorlevel 130 '
    '(exit /b 130) else if errorlevel 2 (exit /b 2) else if errorlevel 1 (exit /b 1) else if not errorlevel 0 '
    '(exit /b 1) else (exit /b 0)',
    ""])


# Python compiles a script anew on every start, which for sci.py takes as long as all the rest of the start. It keeps the
# compiled form of a module it imports (in .sci/__pycache__, whatever the user's setting for their own code is).
SCI_STARTER = """# sci starter (generated): python3 .sci/run.py COMMAND
import sys

keep, sys.dont_write_bytecode = sys.dont_write_bytecode, False
import sci  # noqa: E402

sys.dont_write_bytecode = keep
sys.exit(sci.main())
"""


def self_cmd():
    """The command that starts this tool again."""
    here = Path(__file__).resolve()
    run = here.with_name("run.py")
    return [sys.executable, str(run if here.parent.name == SD and run.exists() else here)]


def vendor_self(repo):
    """Copy this script into .sci/ so `.sci/sci` works without knowing the skill directory."""
    src = Path(__file__).resolve()
    dst = repo.dir / "sci.py"
    changed = False
    same_file = dst.exists() and dst.resolve() == src
    if not same_file and (not dst.exists() or read_text(dst) != read_text(src)):
        shutil.copyfile(str(src), str(dst))
        shutil.rmtree(str(repo.dir / "__pycache__"), ignore_errors=True)
        changed = True
    if read_text(repo.dir / "run.py") != SCI_STARTER:
        atomic_write(repo.dir / "run.py", SCI_STARTER)
        changed = True
    w = repo.dir / "sci"
    if read_text(w) != SCI_WRAPPER:
        atomic_write(w, SCI_WRAPPER)
        changed = True
    os.chmod(str(w), 0o755)
    wc = repo.dir / "sci.cmd"
    launcher = SCI_CMD_WRAPPER % sys.executable.replace("%", "%%")
    if read_text(wc) != launcher:
        atomic_write(wc, launcher)
    return changed


def ensure_excluded(repo):
    ex = repo.git_path("info/exclude")
    text = read_text(ex) or ""
    if not re.search(r"(?m)^/?\.sci/?$", text):
        ex.parent.mkdir(parents=True, exist_ok=True)
        with open(str(ex), "a", encoding="utf-8", newline="\n") as f:
            if text and not text.endswith("\n"):
                f.write("\n")
            f.write("# sci harness state (local only)\n/.sci/\n")


def import_v2(repo, st):
    p = repo.root / ".agent" / "feature_list.json"
    if not p.exists():
        return 0
    try:
        data = json.loads(read_text(p) or "{}")
    except ValueError:
        return 0
    idmap = {}
    feats = data.get("features") or []
    for f in feats:
        idmap[f.get("id")] = "T%d" % (st["next_task"] + len(idmap))
    for f in feats:
        status = {"passing": "done", "blocked": "blocked"}.get(f.get("status"), "todo")
        t = {"id": idmap[f.get("id")], "title": "%s (%s)" % (f.get("title") or f.get("id"), f.get("id")),
             "verify": f.get("verification_cmd") or "", "scope": [], "invariants": list(f.get("invariants") or []),
             "deps": [idmap[d] for d in f.get("dependencies") or [] if d in idmap], "status": status,
             "why": f.get("description") or "", "created": now_iso()}
        t["spec_hash"] = spec_hash(t)
        st["tasks"].append(upgrade_task(t))
    st["next_task"] += len(feats)
    return len(feats)


def cmd_init(args):
    p = subprocess.run(["git", "rev-parse", "--show-toplevel"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       encoding="utf-8", errors="replace")
    if p.returncode != 0:
        refuse("Not inside a git repository (cwd: %s)." % os.getcwd(),
               "cd into the repository root. If the project has no git repo, ask the human to run "
               "`git init && git add -A && git commit -m baseline` first.")
    repo = Repo(p.stdout.strip())
    store = Store(repo)
    why = None if Path(__file__).resolve().parent.name == SD else repo.foreign()
    if why and args.adopt:
        print("Adopting the .sci/ folder that was here (%s). sci will run the commands in its plan." % why)
    elif why:
        dst = repo.gitdir / ("sci-foreign-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
        shutil.move(str(repo.dir), str(dst))
        print("WARNING: this repository had a .sci/ folder that was not made here (%s). sci moved it to %s, ran "
              "nothing from it and starts a fresh plan. Tell the human." % (why, dst))
    ver = re.search(r"(\d+)\.(\d+)", git(repo.root, ["--version"]).stdout)
    if ver and (int(ver.group(1)), int(ver.group(2))) < (2, 23):
        print("WARNING: git %s.%s is old; `.sci/sci restore` needs git >= 2.23." % (ver.group(1), ver.group(2)))
    with state_lock(repo):
        ensure_excluded(repo)
        for d in ("scratch", "runs", "attempts", "golden", "patches", "protected"):
            (repo.dir / d).mkdir(parents=True, exist_ok=True)
        if store.exists() or (repo.backup_dir / "state.json").exists():
            store.load()
            restored = bool(store.warnings)
            for w in store.warnings:
                print("WARNING: " + w)
            if args.objective and not store.st.get("objective"):
                store.st["objective"] = args.objective
            upgraded = vendor_self(repo)
            store.log("INIT_AGAIN", msg="restored" if restored else "")
            store.save()
            print("sci already initialized in %s%s." % (repo.root, " (state restored from backup)" if restored else ""))
            if upgraded:
                print("Updated .sci/sci.py to sci %s." % VERSION)
            print("Run: .sci/sci resume")
            return 0
        st = new_state(args.objective)
        cfg = dict(DEFAULT_CONFIG)
        cmd, notes = detect_toolchain(repo.root)
        cfg["test_cmd"] = args.test_cmd or cmd
        if args.regress_cmd:
            cfg["regress_cmd"] = args.regress_cmd
        n_imp = import_v2(repo, st)
        store.st, store.cfg = st, cfg
        vendor_self(repo)
        mp = repo_map(repo)
        atomic_write(repo.dir / "map.txt", "\n".join(mp) + "\n")
        store.log("INIT", msg=args.objective or "", data_version=VERSION)
        store.save()
    print("sci %s initialized in %s" % (VERSION, repo.root))
    print("  state: .sci/ (git-ignored via .git/info/exclude; never commit it)")
    print("  tool : .sci/sci <command>   (use this path from now on%s)" % ("; in cmd.exe: .sci\\sci" if WINDOWS else ""))
    print("  test_cmd: %s" % (cfg["test_cmd"] or "(none detected: .sci/sci config set test_cmd \"<cmd>\")"))
    if WINDOWS:
        print("  shell: sci runs check/verify/golden commands with %s%s" % (
            shell_label(cfg), " (use forward slashes and bash quoting)" if uses_bash(cfg) else ""))
    for n in notes:
        print("  note: " + n)
    if n_imp:
        print("  imported %d tasks from the old .agent/feature_list.json. The old .agent/ folder is read by some "
              "agent tools as a customization folder; ask the human whether to delete it." % n_imp)
    br = git(repo.root, ["rev-parse", "--abbrev-ref", "HEAD"], check=False).stdout.strip()
    if br in ("main", "master"):
        print("  note: you are on %s. Unless the human said otherwise, work on a branch: git switch -c sci/<topic>" % br)
    dirty = dirty_tracked(repo, cfg) if head_sha(repo) else []
    if dirty:
        print("  WARNING: %d files have uncommitted changes from before sci (%s). Ask the human to commit or stash "
              "them before you start tasks." % (len(dirty), ", ".join(dirty[:5])))
    print("Repo map saved to .sci/map.txt (view: .sci/sci map).")
    print("NEXT: " + store.st["next"])
    return 0


def installed_newer():
    """(installed version, this version, installed sci.py) when the installed skill is newer than this copy. The sandbox of
    an agent may hold only the skills folder that the agent reads."""
    home, new = Path.home(), None
    for d in (Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share") / "agent-skills",
              home / ".agents" / "skills", Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude") / "skills"):
        src = d / "sci" / "scripts" / "sci.py"
        try:
            with open(str(src), encoding="utf-8", errors="replace") as f:
                m = re.search(r'(?m)^VERSION = "(\d+(?:\.\d+)*)"', f.read(8192))
        except OSError:
            continue
        if m and version_key(m.group(1)) > version_key(new[0] if new else VERSION):
            new = (m.group(1), VERSION, str(src))
    return new


def remove_leftovers(repo):
    """Half-written files of commands that were killed more than an hour ago."""
    for p in itertools.chain(repo.dir.glob("*.tmp[0-9]*"), repo.backup_dir.glob("*.tmp[0-9]*"),
                             repo.backup_dir.glob("snap.*.index*")):
        with contextlib.suppress(OSError):
            if re.search(r"(?:\.tmp\d+|snap\.\d+\.index(?:\.lock)?)\Z", p.name) and time.time() - p.stat().st_mtime > 3600:
                p.unlink()


def entry_sizes(folder, secs=2.0):
    """([(bytes, name, last change)] of what lies in `folder`, the largest first, whether `secs` were enough to count it
    all). Folders take turns, so one with a million small files hides no large one. A file with two names counts once."""
    size, last, seen = {}, {}, set()
    todo, end = collections.deque([("", str(folder))]), time.time() + secs
    while todo and time.time() < end:
        name, path = todo.popleft()
        with contextlib.suppress(OSError), os.scandir(path) as it:
            for e in it:
                top = name or e.name
                try:
                    if e.is_dir(follow_symlinks=False):
                        todo.append((top, e.path))
                        continue
                    s = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if s.st_nlink > 1:
                    if (s.st_dev, s.st_ino) in seen:
                        continue
                    seen.add((s.st_dev, s.st_ino))
                size[top] = size.get(top, 0) + (s.st_blocks * 512 if hasattr(s, "st_blocks") else s.st_size)
                last[top] = max(last.get(top, 0), s.st_mtime)
    return sorted(((n, name, last[name]) for name, n in size.items()), reverse=True), not todo


def scratch_use(store, least):
    """(bytes in .sci/scratch, from `least` bytes on also what takes them and what could go). Builds, downloads and old runs
    pile up there, and git ignores the folder, so nobody sees it grow until the disk is full."""
    repo, st, cfg = store.repo, store.st, store.cfg
    rows, whole = entry_sizes(repo.dir / "scratch")
    total = sum(r[0] for r in rows)
    if total < max(least, 1):
        return total, ""
    cmds = " ".join([t.get("verify") or "" for t in st["tasks"]] + [g.get("cmd") or "" for g in st["goldens"].values()]
                    + [cfg.get(k) or "" for k in ("test_cmd", "regress_cmd", "build_cmd")])
    said, unused = [], None
    for n, name, last in [r for r in rows[:5] if r[0] * 50 >= total]:
        key, days = "scratch/" + name, int((time.time() - last) / 86400)
        by = "a check uses it" if re.search(re.escape(key) + r"(?![\w.-])", cmds) else ""
        if not by:
            hit = git(repo.root, ["grep", "-lFw", "-e", key], check=False).stdout.splitlines()
            by = "named in " + hit[0] if hit else ""
        if not by and days and unused is None:
            unused = name
        by = ", ".join(x for x in (by, "unchanged for %d day%s" % (days, "s" * (days > 1)) if days else "") if x)
        said.append("%s %s%s" % (name, fmt_size(n), " (%s)" % by if by else ""))
    return total, "%s/scratch takes %s%s: %s. sci deletes nothing there. Delete what you do not need any more%s" % (
        SD, "" if whole else "more than ", fmt_size(total), ", ".join(said),
        ", for example: rm -r " + shlex.quote("%s/scratch/%s" % (SD, unused)) if unused else ".")


def scratch_hint(store):
    """Said at `done` when the folder got large, and again each time it has grown by half."""
    least, st = int(store.cfg.get("scratch_warn_mb") or 0) * 10 ** 6, store.st
    total, line = scratch_use(store, least) if least else (0, "")
    said = st.get("scratch_said") or 0
    if not line:
        st.pop("scratch_said", None)
    elif total < 1.5 * said:
        st["scratch_said"] = min(said, total)
    else:
        st["scratch_said"] = total
        return [line]
    return []


DISK_LOW = 10 ** 9


def low_disk(store):
    """Lines to print when a disk that the work needs is almost full. WSL keeps Linux's disk and its swap as files on a
    Windows drive, by default C:. When that one is full, Linux still reports free space, and programs get killed."""
    places = [(str(store.repo.root), "this disk")]
    if hasattr(os, "uname") and "microsoft" in os.uname().release.lower() and os.path.ismount("/mnt/c"):
        places.append(("/mnt/c", "the Windows drive C:, where WSL keeps Linux's disk and swap,"))
    for d, name in places:
        with contextlib.suppress(OSError):
            free = shutil.disk_usage(d).free
            if free < DISK_LOW:
                return ["DISK ALMOST FULL: %s has %s left. Builds, tests and saved files then fail in ways that look like "
                        "bugs. Free some space before you go on, or ask the human what can go." % (name, fmt_size(free))
                        ] + [x for x in [scratch_use(store, 10 ** 8)[1]] if x]
    return []


def cmd_resume(args):
    store = load_store()
    repo = store.repo
    live_tree = None
    updated = update_project_copy(repo)
    remove_leftovers(repo)
    if updated:
        print("note: updated this project's .sci/sci from %s to %s; the plan is kept." % (updated, VERSION))
    with state_lock(repo, required=False) as held:
        st, cfg = store.load()
        t = active_task(st)
        if st["tasks"] and not args.brief:
            live_tree = snapshot(repo, cfg)[0]
        if held and not args.brief:
            st["session"] = int(st.get("session") or 0) + 1
            st["gaps"] = open_gaps(repo, st)
            store.log("RESUME", task=st.get("active"), msg="session %d" % st["session"])
            store.save(live_tree)
    job_lines, live = job_state_lines(repo)
    live_ok = still_verified(store, live_tree) if live_tree else None
    st["next"] = compute_next(st, cfg, live_tree, live_ok, live)
    if not held:
        print("note: another sci command is saving its state; showing the last saved state.")
    if args.brief:
        print(anchor_block(st))
        return 0
    br = git(repo.root, ["rev-parse", "--abbrev-ref", "HEAD"], check=False).stdout.strip() or "?"
    h = head_sha(repo)
    status = git(repo.root, ["status", "--porcelain=v1", "-z", "--", ".", ":(exclude)" + SD], check=False).stdout
    ndirty = len([x for x in status.split("\0") if len(x) > 3 and x[2] == " "])
    c = task_counts(st)
    L = ["=== .sci/sci resume | session %d | %s @ %s | %d changed/untracked files | sci %s ===" % (
        st["session"], br, h[:8] if h else "(no commits)", ndirty, VERSION)]
    L += low_disk(store)
    newer = installed_newer()
    if newer:
        L.append("note: sci %s is installed; this project still runs %s. Update its copy (the state is kept): "
                 "python3 %s init" % newer)
    L.append("OBJECTIVE: " + (st.get("objective") or "(not set)"))
    L.append("PROGRESS: %d/%d done, %d blocked, %d todo" % (c["done"], len(st["tasks"]), c["blocked"], c["todo"]))
    mark = {"done": "[x]", "active": "[>]", "blocked": "[!]", "todo": "[ ]"}
    shown = st["tasks"]
    if len(shown) > 14:
        idx = [i for i, x in enumerate(shown) if x["status"] != "done"]
        first = max(0, (idx[0] if idx else len(shown)) - 2)
        shown = shown[first:first + 14]
        if first:
            L.append("  ... (%d earlier tasks done)" % first)
    for x in shown:
        tag = "  <- ACTIVE" if x["status"] == "active" else (
            "  BLOCKED: " + trunc(x.get("block_reason", ""), 70) if x["status"] == "blocked" else "") + aside_text(x)
        L.append("  %s %s %s%s" % (mark.get(x["status"], "[?]"), x["id"], trunc(x["title"], 80), tag))
    if unproven(st):
        L.append("NOT VERIFIED: %s. They count as done, but no full verify has covered them; the next one that passes will."
                 % ids(unproven(st)))
    if t:
        L.append("ACTIVE %s: %s" % (t["id"], t["title"]))
        if t.get("why"):
            L.append("  why: " + trunc(t["why"], 200))
        L.append("  verify: " + t["verify"])
        L.append("  scope : " + (", ".join(t["scope"]) or "(none: keep changes minimal)"))
        if t["invariants"]:
            L.append("  invariants: " + "; ".join(t["invariants"]))
        L.append("  locked: " + lock_desc(t))
        if t.get("unlocked"):
            L.append("  unlocked for this task (the human reviews them): " + ", ".join(t["unlocked"]))
        if live_tree and t.get("start_tree"):
            mine = [p for _, p in tree_changes(repo, t["start_tree"], live_tree)]
            L.append("  changed since it began: " + (", ".join(mine[:10]) or "nothing yet") + (
                " (+%d more)" % (len(mine) - 10) if len(mine) > 10 else ""))
        lv = "never"
        if t.get("verified_tree"):
            lv = ("on current files" if live_tree == t["verified_tree"] else
                  "on current code (only docs, comments or layout changed since)" if live_ok else
                  "STALE (files changed since)") + ("" if t.get("verified_full") else ", but not complete")
        L.append("  last check: %s%s | strikes %d/3 | verify: %s" % (
            check_state(t), ", and files changed since" if files_moved(t, live_tree, live_ok) else "", t.get("strikes", 0), lv))
        if t.get("last_check") and not t["last_check"].get("ok") and t["last_check"].get("failing"):
            L.append("  failing: " + ", ".join(t["last_check"]["failing"][:6]))
        if t.get("failed_with"):
            L.append("  earlier attempts ended with: " + " | ".join(trunc(x, 120) for x in t["failed_with"][-3:]))
        if st.get("now") and st["now"].get("task") == t["id"]:
            L.append("  doing (%s): %s" % (ago(st["now"]["t"]), st["now"]["text"]))
    ref = hyps_for(st, t["id"] if t else None, "refuted") if t else hyps_for(st, None, "refuted")[-5:]
    if ref:
        L.append("RULED OUT (tested and false; do not re-test):")
        L += ["  %s: %s -- %s" % (x["id"], trunc(x["text"], 110), trunc(x.get("evidence", ""), 90)) for x in ref[-8:]]
    opn = hyps_for(st, t["id"], "open") if t else []
    conf = hyps_for(st, t["id"], "confirmed") if t else []
    if conf:
        L += ["CONFIRMED: %s: %s" % (x["id"], trunc(x["text"], 150)) for x in conf[-3:]]
    if opn:
        L += ["OPEN HYPOTHESES: " + "; ".join("%s %s" % (x["id"], trunc(x["text"], 60)) for x in opn[-4:])]
    notes = [n for n in st["notes"] if not n.get("dropped")]
    if notes:
        # A newer decision replaces an older one; facts about the project itself (env, units) stay true: four of them always.
        keep, new = [n for n in notes[::-1] if n["kind"] in ("env", "units")][:4], notes[::-1]
        for kinds in (("decision", "gotcha", "env", "units"), NOTE_KINDS):
            keep += [n for n in new if n["kind"] in kinds and n not in keep][:max(14 - len(keep), 0)]
        L.append("NOTES (the newest first%s):" % (
            "; %d more in .sci/HANDOFF.md" % (len(notes) - len(keep)) if len(notes) > len(keep) else ""))
        L += ["  N%s [%s] %s" % (n["id"], n["kind"], trunc(n["text"], 150)) for n in new if n in keep]
    if st["goldens"]:
        L.append("GOLDENS: " + " | ".join("%s %s" % (k, ("OK" if (g.get("last") or {}).get("ok") else
                                                           ("FAIL" if g.get("last") else "unchecked")))
                                          for k, g in sorted(st["goldens"].items())))
    if st.get("baseline"):
        L.append("BASELINE: %d known pre-existing failures (not your job unless a task says so)" %
                 len(st["baseline"].get("failures") or []))
    if st["review"]:
        L.append("NEEDS HUMAN REVIEW: %d item(s) (.sci/sci review)" % len(st["review"]))
    if st.get("violations"):
        L.append("GUARD: " + " | ".join(trunc(fmt_viol(v), 140) for v in st["violations"][:3]))
    if st.get("paused"):
        L.append("PAUSED: the harness is paused.")
    L += request_lines(repo, st) + job_lines
    L.append("NEXT: " + st["next"])
    out([x for x in L if x is not None])
    return 0


def cmd_objective(args):
    store = load_store()
    with locked(store) as (st, _):
        if st.get("objective") and st["objective"] != args.text:
            st["objective_history"].append({"t": now_iso(), "text": st["objective"]})
        st["objective"] = args.text
        store.log("OBJECTIVE", msg=args.text)
        store.save()
    print("Objective set.")
    footer(store)
    return 0


WHOLE_SUITE_RE = re.compile(r"^\s*(?:(?:\S*python(?:3[\d.]*)?(?:\.exe)?|py(?:\s+-3[\d.]*)?)\s+-m\s+)?"
                            r"(?:pytest|py\.test)(?:\s+-{1,2}[\w=-]+)*\s*$|"
                            r"^\s*(?:make\s+(?:test|check)|npm\s+test(?:\s+--?s(?:ilent)?)?|cargo\s+test(?:\s+-q)?|go\s+test\s+\./\.\.\.)\s*$")


def print_trimmed(cmd):
    if bare_cmd(cmd.strip()) != cmd.strip():
        print("  note: saved without the final `| tail`: sci logs everything and shows the end, and a pipe hides the exit "
              "code of the tests.")


def cmd_task_add(args):
    store = load_store()
    st, cfg = store.st, store.cfg
    title = args.title or args.title_opt
    if not title:
        refuse("Missing task title.", '.sci/sci task add "<title>" --verify "<cmd>"')
    if not args.verify:
        refuse("Every task needs --verify: a command that passes only when the task is done (usually targeted tests).",
               '.sci/sci task add "%s" --verify "python -m pytest tests/test_x.py -q" --scope src/x.py' % trunc(title, 40))
    deps = []
    for d in args.dep or []:
        for x in re.split(r"[,\s]+", d):
            if x:
                deps.append(need_task(st, x)["id"])
    with locked(store) as (st, cfg):
        tid = "T%d" % st["next_task"]
        st["next_task"] += 1
        t = {"id": tid, "title": title.strip(), "verify": bare_cmd(args.verify.strip()), "scope": split_scope(args.scope),
             "invariants": [s.strip() for s in args.inv or []], "deps": deps, "status": "todo",
             "why": (args.why or "").strip(), "created": now_iso()}
        t["spec_hash"] = spec_hash(t)
        st["tasks"].append(upgrade_task(t))
        store.log("TASK_ADD", task=tid, msg=title, spec_hash=t["spec_hash"], verify=t["verify"])
        store.save()
    print("Added %s: %s" % (tid, title))
    print_trimmed(args.verify)
    if WHOLE_SUITE_RE.match(args.verify) or args.verify.strip() == (cfg.get("test_cmd") or "").strip():
        print("  WARNING: --verify runs a whole test suite. Target this task's tests (a file or test id) so checks "
              "stay fast and meaningful: .sci/sci task amend %s --verify \"...\" --reason \"narrow\"" % tid)
    if not t["scope"]:
        print("  WARNING: no --scope. Scope keeps edits surgical; add it now: .sci/sci task amend %s --scope <path> "
              "--reason \"scope\"" % tid)
    footer(store)
    return 0


def task_card(t):
    L = ["%s [%s] %s" % (t["id"], t["status"], t["title"])]
    if t.get("why"):
        L.append("  why: " + t["why"])
    L.append("  verify: " + t["verify"])
    L.append("  scope : " + (", ".join(t["scope"]) or "(none)"))
    if t["invariants"]:
        L.append("  invariants: " + "; ".join(t["invariants"]))
    if t["deps"]:
        L.append("  deps: " + ", ".join(t["deps"]))
    if is_locked(t):
        L.append("  locked: " + lock_desc(t))
    if t.get("block_reason") and t["status"] == "blocked":
        L.append("  blocked: " + t["block_reason"])
    if aside_text(t):
        L.append(" " + aside_text(t))
    if t.get("commit"):
        L.append("  commit: " + t["commit"])
    return L


def cmd_task_list(args):
    store = load_store()
    st = store.st
    if not st["tasks"]:
        print("No tasks yet.")
    for t in st["tasks"]:
        out("%-4s %-8s %s%s" % (t["id"], t["status"], trunc(t["title"], 90),
                                (" (deps %s)" % ",".join(t["deps"])) if t["deps"] and t["status"] == "todo" else
                                " NOT VERIFIED" if unproven({"tasks": [t]}) else ""))
    footer(store)
    return 0


def cmd_task_show(args):
    store = load_store()
    t = need_task(store.st, args.id) if args.id else require_active(store.st)
    out(task_card(t))
    return 0


# A task parked with a question keeps its unfinished work: `done` has to commit that too, and its locked test must not
# change unnoticed. But the next task must not see it: a test written for the parked task fails until it is finished.
# So the files are put aside when another task starts, and come back, merged with what happened since, when it resumes.

def unfinished(store, t, now_tree):
    """The uncommitted changes of a task that was started before: {path: its entry before the task, None if it did not
    exist}. A file that somebody committed since then counts from the committed version."""
    repo, head = store.repo, head_sha(store.repo)
    now, old = tree_entries(repo, now_tree), tree_entries(repo, t["start_tree"])
    top = tree_entries(repo, head) if head else {}
    was = tree_entries(repo, t["start_head"]) if t.get("start_head") else {}
    return {p: (top if top.get(p) != was.get(p) else old).get(p)
            for _, p in tree_changes(repo, t["start_tree"], now_tree) if now.get(p) != top.get(p)}


def committed_since(store, t):
    """The files of the commits made by hand since task `t` began: those that no remote has, for a pull brings the work of
    others."""
    if not head_sha(store.repo) or head_sha(store.repo) == t.get("start_head"):
        return set()
    return set(p.strip("\n") for p in git(store.repo.root, ["log", "-z", "--format=", "--name-only", "HEAD", "--not", "--remotes"] + (
        [t["start_head"]] if t.get("start_head") else [])).stdout.split("\0") if p.strip("\n"))


def committed_early(store, t, now_tree):
    """What somebody committed by hand of the unfinished task `t` and the suite of every other task could fail on: (files
    to put aside, source files that stay although they hold such tests). Its own test files go: those that it locked, that
    its check names or that no remote has (a pull brings the tests of others). Tests inside a source file (Rust) stay
    with the code. But when its state does not even compile, no other task could work with it, so all its files go."""
    repo, head, lc = store.repo, head_sha(store.repo), t.get("last_check") or {}
    if not head or head == t.get("start_head"):
        return [], []
    top, was = tree_entries(repo, head), tree_entries(repo, t["start_head"]) if t.get("start_head") else {}
    unbuilt, cfg = lc.get("unbuilt"), store.cfg
    found = [p for _, p in tree_changes(repo, t["start_tree"], now_tree) if top.get(p) and top.get(p) != was.get(p)]
    inline = set(p for p in found if p in (t.get("locked_regions") or {}) or region_lockable(repo, cfg, p))
    found = [p for p in found if is_test(p, cfg) or p in inline or unbuilt and p not in not_of_task(store, t, [p])]
    if not found:
        return [], []
    own = set(t.get("locked") or {}) | named_by_check(store, t, now_tree) | committed_since(store, t)
    return [p for p in found if p in own and (unbuilt or p not in inline)], [] if unbuilt else [p for p in inline if p in own]


def first_versions(store, t, now_tree):
    """{path: its entry when task `t` began} for its files that were committed by hand: they are still its work."""
    old, done = tree_entries(store.repo, t["start_tree"]), committed_since(store, t)
    changed = [p for _, p in tree_changes(store.repo, t["start_tree"], now_tree) if p in done] if done else []
    return {p: old.get(p) for p in set(changed) - set(not_of_task(store, t, changed))}


def put_aside(store, t):
    """Take the unfinished files of parked task `t` out of the working tree. What can be the human's stays: files outside
    its scope and, unless its scope names them, documents, notes, logs and untracked files from before the task. Returns
    lines to print."""
    repo, cfg, lc = store.repo, store.cfg, t.get("last_check") or {}
    tree = snapshot(repo, cfg)[0]
    base, old = unfinished(store, t, tree), tree_entries(repo, t["start_tree"])
    tracked, before = tracked_set(repo), set(t.get("preexisting_untracked") or [])
    theirs = set(not_of_task(store, t, sorted(base))) | set(
        p for p in base if not match_any(p, t["scope"]) and not is_test(p, cfg) and (is_doc(p, cfg) or (
            p not in tracked and (p in before or LOOSE_TEXT_RE.match(p) or LEFTOVER_RE.search(p)))))
    early, stay = committed_early(store, t, tree)
    if not set(base) - theirs and lc.get("ok") and lc.get("tree") == tree:
        early = []  # all of it is in the commits, and passes
    base.update((p, old.get(p)) for p in early)
    mine = sorted(set(base) - theirs | set(early))
    t["parked"] = {"tree": tree, "base": base, "aside": mine, "first": first_versions(store, t, tree), "early": early,
                   "stay": stay}
    if not mine:
        return []
    set_ref(repo, t["id"] + "/parked", tree, "sci %s parked" % t["id"])
    store.save()  # first the record, then the files
    write_files(repo, tree_with(repo, tree, {p: base[p] for p in mine}), [p for p in mine if base[p]],
                [p for p in mine if not base[p]])
    return ["  Put aside until %s starts again (its unfinished files): %s%s" % (t["id"], few(mine), (
        ". %s in the commits already, so git shows a change there: leave it." % (few(early) + (" is" if len(early) == 1 else " are"))
        if early else ""))]


def keep_aside(store, t, tree):
    """Git shows a test that put_aside took out as deleted when a commit holds it, so somebody may bring it back (`git
    checkout .`), and the suite would fail on it: put it aside again, unless task `t` works on it (its scope, its check or
    its locks name it) or a finished task needs it like this. Returns (tree, lines)."""
    repo, st, lines = store.repo, store.st, []
    waiting = [o for o in st["tasks"] if (o.get("parked") or {}).get("early")]
    if not waiting:
        return tree, lines
    now, used = tree_entries(repo, tree), set()
    if t:
        used = set(t.get("locked") or {}) | named_by_check(store, t, tree)
    for o in waiting:
        base, kept = o["parked"]["base"], tree_entries(repo, o["parked"]["tree"])
        back = [p for p in o["parked"]["early"] if p in now and now[p] == kept.get(p) and p not in used
                and not (t and match_any(p, t["scope"]))
                and (st.get("protected") or {}).get(p, {}).get("sha") != file_sha(repo.root / p)]
        if back:
            write_files(repo, tree_with(repo, tree, {p: base[p] for p in back if base[p]}), [p for p in back if base[p]],
                        [p for p in back if not base[p]])
            lines.append("note: %s belongs to %s, which waits for an answer, and was back in the folder. sci put it aside "
                         "again: it returns when %s goes on." % (few(back), o["id"], o["id"]))
    return snapshot(repo, store.cfg)[0] if lines else tree, lines


def tests_that_wait(store, failing):
    """{failing test: its task} for those of `failing` that a parked task wrote inside a source file which somebody
    committed by hand. They cannot be put aside without the code, and no other task has to make them pass."""
    res = {}
    for o in store.st["tasks"] if failing else []:
        for p in (o.get("parked") or {}).get("stay") or []:
            module = re.sub(r"^(?:.*/)?src/|(?:^|/)(?:mod|lib|main)\.rs$|\.rs$", "", p).replace("/", "::")
            now, old = (test_region_text(p, x) for x in (read_text(store.repo.root / p), blob_text(store.repo, o["start_tree"], p)))
            for f in failing:
                fn = re.compile(r"\bfn\s+%s\b" % re.escape(f.rsplit("::", 1)[-1]))
                if (not module or f.startswith(module + "::")) and fn.search(now) and not fn.search(old):
                    res[f] = o["id"]
    return res


def split_failures(store, failing):
    """(known failures of the baseline, {unfinished tests of parked tasks: task}, the new ones among `failing`)."""
    known = set((store.st.get("baseline") or {}).get("failures") or [])
    wait = tests_that_wait(store, [f for f in failing if f not in known])
    return known, wait, [f for f in failing if f not in known and f not in wait]


def still_aside(st, now):
    """The files of parked tasks that are in the working tree as put_aside left them. Git shows a change where somebody had
    committed them by hand."""
    return [p for o in st["tasks"] if o.get("parked") for p in o["parked"]["aside"]
            if tuple((now.get(p) or ())[:2]) == tuple((o["parked"]["base"].get(p) or ())[:2])]


def bring_back(store, t, now_tree):
    """Undo put_aside for task `t` on the files as they are now. Returns lines to print."""
    repo, parked = store.repo, t["parked"]
    now, kept = tree_entries(repo, now_tree), tree_entries(repo, parked["tree"])
    write, gone, clash = [], [], []
    for p in parked["aside"]:
        cur, mine, base = (tuple(x[:2]) if x else None for x in (now.get(p), kept.get(p), parked["base"].get(p)))
        if cur == mine:
            continue
        if cur == base:
            (write if mine else gone).append(p)
        elif not (cur and mine and base and cur[0] == mine[0] != "120000" and merge_file(repo, p, base[1], mine[1])):
            clash.append(p)
    write_files(repo, parked["tree"], write, gone)
    lines = ["  Back from before the break: " + few(parked["aside"])] if parked["aside"] else []
    for some, how in (([p for p in clash if kept.get(p)], "had changed there does not merge. See its version with `git show "
                       "refs/sci/%s/parked:%s` and put the missing part back by hand."),
                      ([p for p in clash if not kept.get(p)], "had done was to delete that. Still right? Then delete it again.")):
        if some:
            lines.append("  WARNING: %s changed meanwhile, and what %s %s" % (
                few(some), t["id"], how % (t["id"], shlex.quote(some[0])) if "%" in how else how))
    return lines


def aside_text(t):
    """What to add to a task in a list: that no full verify has covered it, or where the unfinished files of a parked task
    are, if they are not in the working tree."""
    files = (t.get("parked") or {}).get("aside")
    return " NOT VERIFIED" if unproven({"tasks": [t]}) else (
        " (its unfinished files are put aside; they come back when it starts again: %s)" % few(files) if files else "")


def unproven_text(t):
    u = t.get("unverified")
    return "%s (not run: %s)" % (u["why"], ", ".join(u["not_run"])) if u else "sci has no verify of it on record"


def merge_file(repo, path, base, other):
    """Merge into the file `path` what changed from blob `base` to blob `other`; False (file untouched) on a conflict."""
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        names = []
        for i, sha in enumerate((base, other)):
            names.append(os.path.join(d, str(i)))
            with open(names[-1], "wb") as f:  # as a checkout would write it (line endings)
                if subprocess.run(["git", "cat-file", "--filters", "--path=" + path, sha], cwd=str(repo.root), stdout=f,
                                  stderr=subprocess.DEVNULL).returncode:
                    return False
        p = subprocess.run(["git", "merge-file", "-p", str(repo.root / path)] + names, cwd=str(repo.root),
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if p.returncode:
            return False
        with open(str(repo.root / path), "wb") as f:
            f.write(p.stdout)
        return True


def few(paths, n=6):
    return ", ".join(paths[:n]) + (" and %d more" % (len(paths) - n) if len(paths) > n else "")


def begin_task(store, t):
    """Make `t` the active task on the files as they are now. A task that was parked goes on: what it changed before
    still belongs to it, and what it locked stays locked. Returns the lines to print."""
    st, cfg, repo = store.st, store.cfg, store.repo
    aside = []
    for other in st["tasks"]:
        if other is not t and other["status"] in ("blocked", "todo") and other.get("parked") == {}:
            aside += put_aside(store, other)
    resumed = t.get("start_tree") and (t.get("parked") is not None or t["status"] == "blocked")
    tree, _ = snapshot(repo, cfg)
    untracked, dirty, base = untracked_list(repo, cfg), dirty_tracked(repo, cfg) if head_sha(repo) else [], {}
    dirty = sorted(set(dirty) - set(still_aside(st, tree_entries(repo, tree))))
    if resumed:
        parked = t.get("parked") or {"tree": tree, "base": unfinished(store, t, tree), "aside": [],
                                     "first": first_versions(store, t, tree)}
        now, kept = tree_entries(repo, tree), tree_entries(repo, parked["tree"])
        # Changes that stayed in the working tree and are still there count from before the task.
        base = {p: e for p, e in parked["base"].items() if p not in parked["aside"] and now.get(p) == kept.get(p)}
        same = set(still_aside({"tasks": [t]}, now)) | set(p for p in kept if p not in parked["aside"] and now.get(p) == kept[p])
        first = {p: e for p, e in (parked.get("first") or {}).items() if p in same}
        if parked["aside"]:
            aside += bring_back(store, t, tree)
        elif base:
            aside.append("  Goes on with its changes from before the break: " + few(sorted(base)))
        untracked = sorted(set(untracked) - (set(base) - set(t.get("preexisting_untracked") or [])))
        dirty = sorted(set(dirty) - (set(base) - set(t.get("preexisting_dirty") or [])))
        tree = tree_with(repo, tree, dict(base, **first))
    if t["status"] == "blocked":
        store.log("TASK_UNBLOCK", task=t["id"], msg="started")
    if not resumed:
        t.update({"was_locked": [], "locked": {}, "lock_none": None, "unlocked": [], "locked_regions": {}, "red": False,
                  "ran": {}, "large_said": 0})
    t.update({"status": "active", "started": now_iso(), "start_tree": tree,
              "start_head": t.get("start_head") if resumed else head_sha(repo),
              "preexisting_untracked": untracked, "strikes": 0, "stop": None, "stop_cycles": 0, "resets": 0,
              "last_check": None, "verified_tree": None, "verified_full": False, "last_green_tree": None,
              "pending": None, "uncompiled": [], "left_out": [], "not_run": [], "parked": None, "rewrote": {}, "red_tree": None})
    st["active"] = t["id"]
    st["violations"] = []
    notes = unignore_scoped(store, t)
    if not resumed and notes and any("no longer ignores" in n for n in notes):
        tree, _ = snapshot(repo, cfg)
        t.update({"start_tree": tree, "preexisting_untracked": untracked_list(repo, cfg)})
    set_ref(repo, t["id"] + "/start", tree, "sci %s start" % t["id"])
    t["preexisting_dirty"] = dirty
    store.log("TASK_START", task=t["id"], msg=t["title"], tree=tree)
    lines = task_card(t) + aside + notes
    if t["preexisting_dirty"]:
        lines.append("  WARNING: uncommitted changes from before this task: %s. Avoid editing them; `.sci/sci done` "
                     "commits whole files." % ", ".join(t["preexisting_dirty"][:6]))
    refuted = hyps_for(st, None, "refuted")
    if refuted:
        lines.append("  Ruled out earlier (tested and false; do not re-test): " +
                     "; ".join(trunc(h["text"], 60) for h in refuted[-4:]))
    return lines


def untouched(store, t):
    """Whether nothing happened in active task `t` since it started: no check, no lock, no changed file."""
    return not t.get("last_check") and not is_locked(t) and bool(t.get("start_tree")) and not tree_changes(
        store.repo, t["start_tree"], snapshot(store.repo, store.cfg)[0])


def cmd_task_start(args):
    store = load_store()
    with locked(store) as (st, cfg):
        cur = active_task(st)
        t = need_task(st, args.id) if args.id else (cur or next_eligible(st))
        if t is None:
            refuse("No eligible task to start.", ".sci/sci task list  (add tasks with .sci/sci task add, or unblock one)")
        if cur and cur["id"] == t["id"]:
            out(task_card(t))
            print("Already active.")
            footer(store)
            return 0
        if t["status"] == "done":
            refuse("%s is already done." % t["id"], ".sci/sci task list")
        missing = [d for d in t["deps"] if find_task(st, d)["status"] != "done"]
        if missing:
            refuse("%s depends on unfinished %s." % (t["id"], ", ".join(missing)), "Start %s first." % missing[0])
        if cur and untouched(store, cur):
            cur.update({"status": "todo", "start_tree": None})  # started by `done`, and nothing happened in it
            drop_refs(store.repo, cur["id"])
        elif cur:
            refuse("%s is already active. One task at a time." % cur["id"],
                   "Finish it (.sci/sci done -m ...) or park it: .sci/sci task block %s --reason \"...\"" % cur["id"])
        lines = begin_task(store, t)
        store.save()
    out(lines)
    footer(store)
    return 0


def save_attempt_patch(repo, t, a, b, label):
    d = repo.dir / "attempts"
    d.mkdir(parents=True, exist_ok=True)
    path = d / ("%s-%s.patch" % (t["id"], label))
    try:  # git writes the file itself: as text it would lose bytes that are not UTF-8, and then not apply
        git(repo.root, ["diff", "--binary", "--no-color", "--no-ext-diff", "--output=%s" % path, a, b])
        if not path.stat().st_size:
            path.unlink()
            return None
    except (Refuse, OSError):
        return None
    pats = sorted(d.glob(t["id"] + "-*.patch"), key=lambda p: p.stat().st_mtime)
    for stale in pats[:-25]:
        with contextlib.suppress(OSError):
            stale.unlink()
    return path


def cmd_task_block(args):
    store = load_store()
    repo = store.repo
    with locked(store) as (st, cfg):
        t = need_task(st, args.id) if args.id else require_active(st)
        if t["status"] == "done":
            refuse("%s is done; nothing to block." % t["id"])
        if st.get("active") == t["id"]:
            tree, _ = snapshot(repo, cfg)
            p = save_attempt_patch(repo, t, t["start_tree"], tree, "parked-%d" % int(time.time()))
            if p:
                print("Its changes stay in the working tree until another task starts. Then sci puts them aside, and brings "
                      "them back when %s starts again. A copy: %s" % (t["id"], repo.rel(p)))
            st["active"], t["parked"] = None, {}
        t["status"] = "blocked"
        t["block_reason"] = args.reason
        store.log("TASK_BLOCK", task=t["id"], msg=args.reason)
        store.save()
    print("%s blocked: %s" % (t["id"], args.reason))
    print("Ask the human this question in your reply. Meanwhile continue with another eligible task if there is one.")
    footer(store)
    return 0


def cmd_task_unblock(args):
    store = load_store()
    with locked(store) as (st, _):
        t = need_task(st, args.id)
        if t["status"] != "blocked":
            refuse("%s is not blocked." % t["id"])
        t["status"] = "todo"
        if args.answer:
            st["notes"].append({"id": st["next_note"], "t": now_iso(), "kind": "decision", "task": t["id"],
                                "text": "Answer to '%s': %s" % (trunc(t.get("block_reason", ""), 80), args.answer)})
            st["next_note"] += 1
        store.log("TASK_UNBLOCK", task=t["id"], msg=args.answer or "")
        store.save()
    print("%s unblocked." % t["id"])
    footer(store)
    return 0


def cmd_task_amend(args):
    store = load_store()
    if not args.reason or len(args.reason.strip()) < 4:
        refuse("Amending a task needs --reason.",
               ".sci/sci task amend %s ... --reason \"<why>\"" % (args.id or store.st.get("active") or "<ID>"))
    changes = []
    with locked(store) as (st, _):
        t = need_task(st, args.id) if args.id else require_active(st)
        if args.title:
            changes.append("title")
            t["title"] = args.title
        if args.verify:
            args.verify, given = bare_cmd(args.verify.strip()), args.verify
            same = canon(args.verify) == canon(t["verify"])
            changes.append("%s -> %s" % ("same verify command" if same else "verify: " + t["verify"], args.verify))
            t["verify"] = args.verify
        if args.inv:
            changes.append("invariants added: " + "; ".join(args.inv))
            t["invariants"] += args.inv
        if args.drop_inv:
            for i in args.drop_inv:
                if i in t["invariants"]:
                    t["invariants"].remove(i)
                    changes.append("invariant dropped: " + i)
        notes = []
        if args.scope:
            t["scope"] += [s for s in split_scope(args.scope) if s not in t["scope"]]
            changes.append("scope += " + ", ".join(split_scope(args.scope)))
            if t["status"] == "active":
                notes = unignore_scoped(store, t)
        if args.dep:
            for d in args.dep:
                did = need_task(st, d)["id"]
                if did not in t["deps"] and did != t["id"]:
                    t["deps"].append(did)
            changes.append("deps = " + ", ".join(t["deps"]))
        if not changes:
            refuse("Nothing to amend.", "Pass --title/--verify/--inv/--drop-inv/--scope/--dep")
        spec_changed = any(c.startswith(("verify", "invariant", "title")) for c in changes)
        t["spec_hash"] = spec_hash(t)
        if args.verify and t["status"] == "active" and not same:
            # What the old command showed says nothing about the new one.
            t.update({"last_check": None, "verified_tree": None, "verified_full": False, "red": False})
        if spec_changed and (t["status"] in ("active", "done") or t.get("last_check")):
            add_review(st, t["id"], "spec-change", "; ".join(changes) + " | reason: " + args.reason)
        if st.get("violations"):
            st["violations"] = [v for v in st["violations"] if not fmt_viol(v).startswith("SPEC CHANGED")]
        store.log("TASK_AMEND", task=t["id"], msg=args.reason, changes=changes, spec_hash=t["spec_hash"])
        store.save()
    print("Amended %s: %s" % (t["id"], "; ".join(changes)))
    if args.verify:
        print_trimmed(given)
    out(notes)
    footer(store)
    return 0


def split_scope(items):
    """Scope globs from repeated or comma-separated arguments (`--scope a.py,b.py` is two entries); `.` is everything."""
    out = []
    for x in (x.strip() for s in items or [] for x in s.split(",")):
        x = "**" if x in (".", "./", "/") else x
        if x and x not in out:
            out.append(x)
    return out


def cmd_task_scope(args):
    store = load_store()
    globs = split_scope(args.globs + (args.scope or []))
    with locked(store) as (st, _):
        t = require_active(st)
        if globs and re.match(r"[Tt]?\d+\Z", globs[0]) and find_task(st, globs[0].upper()):
            if globs[0].upper() != t["id"]:
                refuse("`task scope` widens the active task (%s)." % t["id"],
                       ".sci/sci task amend %s --scope <path> --reason \"<why>\"" % globs[0].upper())
            globs = globs[1:]
        if not globs:
            refuse("Which files?", ".sci/sci task scope <path or glob>...")
        added = [s for s in globs if s not in t["scope"]]
        t["scope"] += added
        store.log("TASK_SCOPE", task=t["id"], msg=", ".join(added))
        if added and t.get("last_check"):
            add_review(st, t["id"], "scope", "scope widened mid-task: " + ", ".join(added))
        notes = unignore_scoped(store, t) if added else []
        store.save()
    print("%s scope: %s" % (t["id"], ", ".join(t["scope"])))
    out(notes)
    footer(store)
    return 0


SRC_EXT_RE = re.compile(r"\.(?:py|pyx|jl|[rR]|m|sh|bash|c|cc|cpp|cxx|h|hpp|cu|f|for|f90|F90|f95|rs|go|js|mjs|cjs|"
                        r"jsx|ts|tsx|mts|cts|vue|svelte|java|kt|kts|scala|cs|fs|swift|dart|php|ex|exs|hs|ml|zig|rb|"
                        r"pl|lua|ipynb|bats|ps1|groovy|clj|cljs|erl|nim|cr)$")
RUNNER_RE = re.compile(r"(?:^|[\s;&|(/])(?:pytest|py\.test|unittest|nose2|nosetests|tox|nox|ctest|jest|vitest|mocha|"
                       r"rspec|phpunit|runtests|testthat|go\s+test|cargo\s+(?:test|nextest)|make\s+(?:test|check)|"
                       r"(?:npm|yarn|pnpm)\s+(?:run\s+)?test|meson\s+test|dotnet\s+test|mvnw?\s+test|gradlew?\s+test|"
                       r"(?:bun|deno|swift|mix|cabal|stack)\s+test|zig\s+build\s+test|dune\s+(?:test|runtest))\b")


def verify_tokens(cmd):
    """Shell words of a command, with quoted sub-commands (sh -c "...") split one level further."""
    if WINDOWS:
        cmd = cmd.replace("\\", "/")  # tests\test_x.py; shlex would read the backslashes as escapes
    try:
        toks = shlex.split(cmd)
    except ValueError:
        toks = cmd.split()
    res = []
    for tok in toks:
        if any(ch.isspace() for ch in tok):
            try:
                res += shlex.split(tok)
            except ValueError:
                res += tok.split()
        else:
            res.append(tok)
    return res


def named_by_check(store, t, tree):
    """The test files that the verify command of task `t` names one by one, not those of a folder it names."""
    return set(lock_candidates(store.repo, store.cfg, dict(t, start_tree=None), tree, folders=False)[0])


def lock_candidates(repo, cfg, t, cur_tree, folders=True):
    """Files that define the task's acceptance. Returns (files, missing).
    files: test files named in the verify command or inside directories it names, tests changed in this task,
    and non-test scripts it names that lie outside a non-empty task scope. Files the task is meant to change
    (in scope, not tests), untracked files (interpreters, venvs) and ignored files are never locked.
    missing: files the verify command names that do not exist yet."""
    changed = [p for s_, p in tree_changes(repo, t["start_tree"], cur_tree) if s_ != "D"] if t.get("start_tree") else []
    allowed = tracked_set(repo) | set(changed)
    cands, missing, prev, folder = [], [], "", "."
    for raw in verify_tokens(t["verify"]):
        tok, after_cd, prev = raw.split("::")[0], prev.lstrip("(") == "cd", raw
        if after_cd:
            folder = inside_repo(repo.root, folder, tok.rstrip(";")) or "."
            continue
        if "[" in tok and not (repo.root / folder / tok).exists():
            tok = tok.split("[")[0]
        if not tok or tok.startswith("-"):
            continue
        if folder != "." and not (repo.root / folder / tok).exists() and (repo.root / tok).exists():
            folder = "."  # `(cd web && npm test); pytest tests/x.py`: this word is about the repository root again
        dotted = bool(re.match(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+$", tok)) and not (repo.root / folder / tok).exists()
        if dotted:
            parts = tok.split(".")
            for k in range(len(parts), 0, -1):
                mod = "/".join(parts[:k]) + ".py"
                if (repo.root / folder / mod).is_file():
                    tok = mod
                    break
        rel = inside_repo(repo.root, folder, tok)
        if rel is None or os.path.isabs(tok) and not (repo.root / rel).exists():
            continue
        p = repo.root / rel
        if p.is_file():
            if rel not in allowed or match_any(rel, cfg.get("ignore_globs")):
                continue
            if is_test(rel, cfg) or (t["scope"] and not match_any(rel, t["scope"])):
                cands.append(rel)
        elif p.is_dir():
            if not folders:
                continue
            inside = [c for c in changed if c.startswith(rel.rstrip("/") + "/") and is_test(c, cfg)]
            if not inside:
                inside = [x for x in git(repo.root, ["ls-files", "-z", "--", rel]).stdout.split("\0")
                          if x and is_test(x, cfg)][:60]
            cands += inside
        elif dotted and (repo.root / folder / tok.split(".")[0]).is_dir():
            missing.append(tok)
        elif re.match(r"^[\w.+-]+(?:/[\w.+-]+)+$", tok) or (re.match(r"^[\w.+-]+$", tok) and SRC_EXT_RE.search(tok)):
            missing.append(rel)
    cands += [c for c in changed if is_test(c, cfg)]
    cands += rust_lock_candidates(repo, cfg, t, changed)
    seen, res = set(), []
    for c in cands:
        if c not in seen and (repo.root / c).is_file():
            seen.add(c)
            res.append(c)
    return res, missing


RS_MOD_RE = re.compile(r"\bmod\s+(?:r#)?(\w+)")
RS_QUOTED_RE = re.compile(r"\"(?:[^\"\n]*/)?([^\"/\n]+\.rs)\"")


def uncompiled_modules(repo, paths):
    """The Rust source files among `paths` that no `mod` line (or #[path], include!, Cargo.toml) of their crate
    names: cargo never compiles them, so their tests never run and their errors never show."""
    res, crates = [], {}
    for p in paths:
        if not p.endswith(".rs") or "/src/" not in "/" + p:
            continue
        cut = ("/" + p).rfind("/src/")
        crate, rel = p[:max(cut - 1, 0)], p[cut:]
        if (rel in ("src/lib.rs", "src/main.rs") or re.match(r"src/bin/(?:[^/]+\.rs|[^/]+/main\.rs)$", rel)
                or not (repo.root / crate / "Cargo.toml").is_file()):
            continue
        if crate not in crates:
            named = (set(), set())
            g = git(repo.root, ["grep", "-I", "-h", "--untracked", "--no-color", "-E", r"mod[[:space:]]|\.rs\"", "--",
                                ":(glob)%s**/*.rs" % (crate + "/" if crate else ""),
                                ":(literal)%sCargo.toml" % (crate + "/" if crate else "")], check=False)
            for ln in g.stdout.splitlines():
                named[0].update(RS_MOD_RE.findall(ln.split("//", 1)[0]))
                named[1].update(RS_QUOTED_RE.findall(ln))
            crates[crate] = named
        base = rel.rsplit("/", 1)[-1]
        name = base[:-3] if base != "mod.rs" else rel.split("/")[-2]
        if name not in crates[crate][0] and base not in crates[crate][1]:
            res.append(p)
    return res


def region_lockable(repo, cfg, p):
    """Whether `p` is source code with tests inside (Rust): lock its tests, not the whole file."""
    return has_inline_tests(p) and not is_test(p, cfg) and bool(test_region_text(p, read_text(repo.root / p)))


def rust_lock_candidates(repo, cfg, t, changed):
    """Rust files whose tests define a task's acceptance: source files whose inline tests changed in this task,
    integration tests named by `cargo test --test NAME`, and the module files a test-name filter names
    (`cargo test parser::tests::roundtrip` -> src/parser.rs or src/parser/mod.rs)."""
    cmd = simple_cmd(t.get("verify") or "")
    prog, rest = _runner_word(list(cmd.words) if cmd else cmd_words(t.get("verify") or "") or [])
    res = []
    for p in changed:
        if has_inline_tests(p) and not is_test(p, cfg):
            old = test_region_text(p, blob_text(repo, t["start_tree"], p)) if t.get("start_tree") else ""
            if test_region_text(p, read_text(repo.root / p)) not in ("", old):
                res.append(p)
    if prog != "cargo" or rest[:1] not in (["test"], ["nextest"]):
        return res
    known = tracked_set(repo) | set(changed)
    crates = cargo_manifests(repo.root, ".", known)
    # `cd crates/a && cargo test ...` and `cargo test -p a ...` are about that crate only.
    dirs = [os.path.dirname(crates[n][0]) for n in (cargo_args(rest[1:]) or {}).get("pkgs") or [] if n in crates] or [
        cmd.dir if cmd and cmd.dir != "." else ""]
    files = sorted(x for x in known if x.endswith(".rs") and any(not d or x.startswith(d + "/") for d in dirs))
    root_files = [os.path.join(d, f).replace("\\", "/") for d in dirs for f in ("src/lib.rs", "src/main.rs")]
    filters, i = [], 1
    while i < len(rest):
        w = rest[i]
        if w in ("--test", "--bin", "--example", "--bench", "-p", "--package", "--features", "-F", "--manifest-path",
                 "-j", "--jobs", "--target", "--profile", "--exclude", "--skip") and i + 1 < len(rest):
            if w == "--test":
                res += [f for f in files if re.search(r"(?:^|/)tests/%s(?:\.rs|/main\.rs)$" % re.escape(rest[i + 1]), f)]
            i += 2
            continue
        if not w.startswith("-"):
            filters.append(w)
        i += 1
    for f in filters:
        parts = [x for x in f.split("::") if x]
        mods = parts[:parts.index("tests")] if "tests" in parts else parts[:-1]
        if not mods:
            if parts[:1] == ["tests"]:  # tests::x: the crate root's own tests
                res += [x for x in files if x in root_files]
            continue
        tail = "/".join(mods)
        res += [x for x in files if x.endswith("/" + tail + ".rs") or x.endswith("/" + tail + "/mod.rs")
                or (x in ("src/%s.rs" % tail, "src/%s/mod.rs" % tail))]
    return res


def lock_tests(store, t, paths=None, none_reason=None):
    """Freeze the task's acceptance tests: `paths`, or what its verify command and its changes name. Refuses when it
    cannot tell, for a guarded test that changed, and for an older test that this task made weaker: from the lock on, the
    guard compares a file only with its locked version. Returns the lines to print."""
    repo, st, cfg, lines, weaker, tree = store.repo, store.st, store.cfg, [], [], None
    if paths is None and not none_reason:
        tree, lines = keep_aside(store, t, snapshot(repo, cfg)[0])
        paths, missing = lock_candidates(repo, cfg, t, tree)
        if not paths and missing:
            refuse("The verify command names files that do not exist yet: %s" % ", ".join(missing[:5]),
                   "Write the acceptance test first and `.sci/sci check` it (FAIL expected), then `.sci/sci lock`. "
                   "If other files hold the tests, name them: .sci/sci lock <files>")
        if not paths and RUNNER_RE.search(" " + t["verify"]):
            refuse("The verify command runs tests, but no test file was found in it or among this task's changes.",
                   "Name the files that hold the acceptance tests: .sci/sci lock tests/test_x.py [more]. If the task "
                   "adds no test (e.g. a refactor guarded by existing tests): .sci/sci lock --none \"<why>\"")
        if not paths:
            none_reason = "verify command names no test file"
    tree = tree or (snapshot(repo, cfg)[0] if paths else None)

    def edited(base):
        """Those of `paths` that differ from snapshot `base` and that no unlock has explained to the human."""
        with contextlib.suppress(Refuse):  # git no longer has that snapshot
            return [p for s_, p in tree_changes(repo, base, tree) if s_ == "M" and p in paths and p not in t["unlocked"]]
        return []
    for p in edited(t["start_tree"]) if paths and t.get("start_tree") else []:
        if not guarded_version(st, t, p):
            weaker += [viol("EXISTING TEST WEAKENED", p, x) for x in weakened_tests(repo, cfg, t["start_tree"], tree, p)]
    if weaker:
        refuse("%s made an existing test weaker, and a lock would hide that. %s"
               % (t["id"], "; ".join(fmt_viol(v) for v in weaker[:4])), guard_fix_hint(weaker) + " Then repeat this command.")
    for p in edited(t["red_tree"]) if paths and t.get("red_tree") else []:
        easier = weakened_tests(repo, cfg, t["red_tree"], tree, p) if not guarded_version(st, t, p) else []
        if easier:
            add_review(st, t["id"], "test-change", "%s was changed after it had failed, before it was locked: %s"
                       % (p, "; ".join(easier[:3])))
    for p in paths or []:
        if not (repo.root / p).is_file():
            refuse("Not a file: %s" % p)
        hit = next((g for g in cfg.get("ignore_globs") or [] if match_any(p, [g])), None)
        if hit:
            refuse("sci ignores %s (ignore_globs %s), so a lock on it would not hold." % (p, hit),
                   ".sci/sci config remove ignore_globs %s, then .sci/sci lock %s" % (shlex.quote(hit), p))
        was = guarded_version(st, t, p)
        if was:
            old, text = read_text(protected_copy_path(repo, was[0])), read_text(repo.root / p)
            issues = guard_issues(p, old, test_region_text(p, text) if was[1] else text) if old is not None else []
            if issues:
                refuse("%s is already locked by %s and its tests changed since (%s). Locking it again would hide "
                       "that." % (p, was[2], "; ".join(issues[:3])),
                       "Undo it: .sci/sci restore --paths %s. If the test itself is wrong or must follow an "
                       "intended change: .sci/sci unlock %s --reason \"<why>\", then .sci/sci lock %s" % (p, p, p))
        if region_lockable(repo, cfg, p):
            region = test_region_text(p, read_text(repo.root / p))
            t["locked_regions"][p] = sha256_text(region)
            store_protected_text(repo, region)
        else:
            t["locked"][p] = file_sha(repo.root / p)
            store_protected_copy(repo, repo.root / p, t["locked"][p])
        if p in t["unlocked"]:
            t["unlocked"].remove(p)
    if paths:
        t["lock_none"] = None
    if none_reason and not (t["locked"] or t["locked_regions"]):
        t["lock_none"] = none_reason
        add_review(st, t["id"], "no-lock", "nothing locked (%s); acceptance rests on `%s` alone"
                   % (none_reason, t["verify"]))
    lc = t.get("last_check")
    t["red"] = bool(t.get("red") or (lc and not lc.get("ok") and not lc.get("empty")))
    store.log("LOCK", task=t["id"], msg=", ".join(paths or []) or "(none: %s)" % none_reason)
    if not paths:
        L = ["Nothing to lock for %s: %s. The verify command `%s` is the acceptance check; changing it needs "
             "`.sci/sci task amend` (flagged for review)." % (t["id"], none_reason, trunc(t["verify"], 100))]
        if t["scope"]:
            L.append("Files in the task scope (%s) are what the task changes, so they are never locked."
                     % trunc(", ".join(t["scope"]), 80))
        return lines + L
    return lines + ["Locked for %s: %s" % (t["id"], lock_desc(t))]


def cmd_lock(args):
    store = load_store()
    with locked(store) as (st, _):
        t = require_active(st)
        if args.none and len(args.none.strip()) < 10:
            refuse("`--none` needs a real reason (it is shown to the human).",
                   ".sci/sci lock --none \"<why this task has no test file to lock>\"")
        paths = [norm_rel(store.repo.root, p) for p in args.paths] if args.paths else None
        lines = lock_tests(store, t, None if args.none else paths, args.none.strip() if args.none else None)
        store.save()
    out(lines)
    if t["locked"] or t["locked_regions"]:
        if t["locked_regions"]:
            print("In %s only the tests (#[cfg(test)] modules, #[test] functions) are locked; edit the code around "
                  "them freely. New tests may be added." % ", ".join(sorted(t["locked_regions"])))
        print("Do not edit locked tests. Implement in small steps and run `.sci/sci check` after each.")
    if not t["red"]:
        print("  note: no failing check was seen before locking. For a behavior change the new test should FAIL "
              "first (RED); for a refactor PASS is expected.")
    footer(store)
    return 0


def cmd_unlock(args):
    store = load_store()
    repo = store.repo
    if not args.reason or len(args.reason.strip()) < 10:
        refuse("Unlocking needs a real --reason (it is shown to the human).",
               ".sci/sci unlock <file> --reason \"<why the test itself is wrong>\"")
    with locked(store) as (st, _):
        t = active_task(st)
        paths = [norm_rel(repo.root, p) for p in args.paths] if args.paths else (
            sorted(set(t["locked"]) | set(t.get("locked_regions") or {})) if t else [])
        if not paths:
            refuse("Nothing to unlock.", ".sci/sci unlock <file> --reason \"...\"")
        done_paths, relock = [], []
        for p in paths:
            cur = file_sha(repo.root / p)
            if t:
                # Open for this task, before or after the edit: the guard skips the file until `done`, which then
                # guards whatever the file holds.
                for k in ("locked", "locked_regions"):
                    if p in (t.get(k) or {}):
                        del t[k][p]
                        relock.append(p)
                        if p not in t.setdefault("was_locked", []):
                            t["was_locked"].append(p)  # `done` guards it again from its final version
                if p not in t["unlocked"]:
                    t["unlocked"].append(p)
            else:
                # No task is active: accept the file as it is now.
                if p in st["protected"] and cur:
                    st["protected"][p]["sha"] = cur
                    store_protected_copy(repo, repo.root / p, cur)
                if p in st["protected_regions"]:
                    region = test_region_text(p, read_text(repo.root / p))
                    if region:
                        st["protected_regions"][p]["sha"] = sha256_text(region)
                        store_protected_text(repo, region)
                if cur:
                    st["acks"][p] = cur
            done_paths.append(p)
        add_review(st, t["id"] if t else None, "test-change", "%s: %s" % (", ".join(done_paths), args.reason))
        st["violations"] = []
        store.log("UNLOCK", task=t["id"] if t else None, msg=args.reason, paths=done_paths)
        store.save()
    print("Unlocked: %s (flagged for human review)." % ", ".join(done_paths))
    if t:
        print("Change %s as %s needs; checks accept its changes until `done`, which guards the new version."
              % ("them" if len(done_paths) > 1 else "it", t["id"]))
    if relock:
        print("It held this task's acceptance tests: when they are right, lock them again: .sci/sci lock %s"
              % " ".join(sorted(set(relock))))
    footer(store)
    return 0


def store_protected_text(repo, text):
    for d in (repo.dir, repo.backup_dir):
        dst = d / "protected" / sha256_text(text)
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(dst, text, sync=False)


def store_protected_copy(repo, src, sha):
    for d in (repo.dir, repo.backup_dir):
        dst = d / "protected" / sha
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(str(src), str(dst))


def build_needed(store, cur_tree):
    """The build command if compiled sources changed since the last successful build, else None."""
    repo, st, cfg = store.repo, store.st, store.cfg
    cmd = (cfg.get("build_cmd") or "").strip()
    last = st.get("last_build_tree")
    if not cmd:
        return None
    if st.get("last_build_cmd") not in (None, cmd):
        return cmd  # a different build (new flags, another target): its output is not what was tested
    if last == cur_tree:
        return None
    if last and not any(match_any(p, cfg.get("build_globs")) for _, p in tree_changes(repo, last, cur_tree)):
        return None
    return cmd


def run_build(store, cmd, timeout=None):
    job_step("build", 0, 0, (store.st.get("durations") or {}).get("build:" + cmd))
    r = run_cmd(store, cmd, "build", store.st.get("active"), int(timeout or store.cfg["verify_timeout"]))
    return r, report_run(store.repo, store.cfg, r, "build", quiet_pass=True)


UNBUILT_RE = re.compile(r"^error: could not compile |\[build failed\]$")  # cargo, go


def how_it_failed(run):
    """One line about a failed run: the first failing test and the first error in the output."""
    err = next((re.sub(r"^E\s+", "", ln.strip()) for ln in run.lines[1:]
                if KEY_RE.search(ln) and not ln.lstrip().startswith("Traceback")), "")
    first = run.failing[0] if run.failing else ""
    return trunc(": ".join(x for x in (first, "" if err and first and err in first else err) if x)
                 or "exit %s" % run.rc, 200)


def record_attempt(store, t, ok, tree, run, guard_only=False, broke=""):
    """Update strikes. Once the tests are locked, a failure is a strike when the code changed since the last attempt,
    unless only the guard failed (`guard_only`: the tests passed) or no test ran. `broke`: the earlier check that
    this change broke. Returns lines to print."""
    repo, st = store.repo, store.st
    msgs = []
    prev = t.get("last_check")
    changed = prev is not None and prev.get("tree") != tree
    if t.get("stop") and changed:
        t["stop_edits"] = int(t.get("stop_edits") or 0) + 1
        store.log("STOP_EDIT", task=t["id"], msg="code changed while STOP was on")
        msgs.append("note: the code changed while STOP was on (%d time(s) in %s); `.sci/sci report` lists it for the "
                    "human." % (t["stop_edits"], t["id"]))
    if ok:
        t["strikes"] = 0
        t["last_green_tree"] = tree
        set_ref(repo, t["id"] + "/green", tree, "sci %s green" % t["id"])
        if t.get("stop"):
            t["stop"] = None
            store.log("STOP_CLEARED", task=t["id"], msg="check passed")
            msgs.append("STOP cleared: the check passes now.")
    elif is_locked(t) and changed and not guard_only and not (run and run.empty):
        t["strikes"] = int(t.get("strikes") or 0) + 1
        base = t.get("last_green_tree") or t["start_tree"]
        p = save_attempt_patch(repo, t, base, tree, "strike%d-%d" % (t["strikes"], int(time.time())))
        if p:
            msgs.append("Attempt saved: %s" % repo.rel(p))
        if t["strikes"] >= 3 and not t.get("stop"):
            t["stop"] = {"since_hyp": st["next_hyp"], "runs": 0, "t": now_iso()}
            store.log("STOP", task=t["id"], msg="%d failed attempts" % t["strikes"])
    if not ok:
        t["verified_tree"] = None  # an earlier verify PASS does not outlive a failing check
        if not is_locked(t) and not guard_only:
            t["red_tree"] = tree  # what the tests were when they failed: see lock_tests
        why = "its own check passed, but it broke the " + broke if broke else (
            how_it_failed(run) if run and not run.ok and not run.empty else "")
        if why and is_locked(t) and changed and why not in (t.get("failed_with") or []):
            t["failed_with"] = ((t.get("failed_with") or []) + [why])[-6:]
    t["last_check"] = {"ok": ok, "tree": tree, "t": now_iso(), "run": run.n if run else None, "broke": broke,
                       "failing": (run.failing[:20] if run else []), "empty": bool(run and run.empty),
                       "unbuilt": bool(run and not run.ok and any(UNBUILT_RE.search(ln) for ln in run.lines))}
    return msgs


STOP_BANNER = ("!!! STOP: 3 failed fix attempts in a row. Do NOT edit code now.\n"
               "!!! 1) .sci/sci hyp add \"<specific, testable cause>\"  (at least 2 hypotheses)\n"
               "!!! 2) test each with a tiny experiment, not a code fix: .sci/sci run \"python3 .sci/scratch/probe.py\"\n"
               "!!! 3) .sci/sci hyp refute H<n> \"<evidence>\"  or  .sci/sci hyp confirm H<n> \"<evidence>\"\n"
               "!!! Then fix only the confirmed cause. Undo bad edits with: .sci/sci restore")


# Files that a change in scope makes tools (or good order) change too: lock files of package managers, ignore lists.
COMPANION_RE = re.compile(r"(?:^|/)(?:Cargo\.lock|package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|yarn\.lock|"
                          r"bun\.lockb?|deno\.lock|poetry\.lock|uv\.lock|pdm\.lock|Pipfile\.lock|go\.sum|go\.work\.sum|"
                          r"Gemfile\.lock|composer\.lock|flake\.lock|\.gitignore|\.gitattributes)$")


# What programs leave behind. Untracked and outside the scope, such a file is no part of a task: `done` leaves it out.
LEFTOVER_RE = re.compile(r"\.(?:log|tmp|pid|bak|orig|rej|sw[op])$|~$|(?:^|/)(?:nohup\.out|a\.out|\.DS_Store|Thumbs\.db)$")


def not_of_task(store, t, paths):
    """Those of `paths` that are outside the task's scope: neither its files, nor tests or companion files."""
    return [p for p in paths if t["scope"] and not is_test(p, store.cfg) and not match_any(p, t["scope"])
            and not COMPANION_RE.search(p)]


def out_of_scope(store, t, paths):
    """The changed `paths` that are outside the task's scope and still end up in its commit: no untracked file that was
    there before the task (the human's notes), and no untracked log."""
    left, before = not_of_task(store, t, paths), set(t.get("preexisting_untracked") or [])
    maybe = set(p for p in left if p in before or LEFTOVER_RE.search(p))
    tracked = tracked_set(store.repo) if maybe else set()
    return [p for p in left if p not in maybe or p in tracked]


WROTE_FIX = ("If the check writes it: `.sci/sci task scope %(f)s` when it belongs to this change, otherwise "
             "`.sci/sci config add ignore_globs %(f)s`. If you edited it by mistake: `.sci/sci restore --paths %(f)s`.")


def paths_arg(paths):
    """The paths as arguments of a command, ready to copy; a placeholder when there are many."""
    return " ".join(shlex.quote(p) for p in paths) if len(paths) <= 6 else "<file>"


def check_wrote(t, paths):
    """Those of `paths` that changed while a check of this task ran: probably its output, so reverting them would
    not last. Source code is left out: more likely somebody edited it meanwhile."""
    return [p for p in paths if p in (t.get("rewrote") or {}) and not SRC_EXT_RE.search(p)]


def scope_warnings(store, t, cur_tree):
    repo, cfg = store.repo, store.cfg
    if not t.get("start_tree"):
        return []
    ns = tree_numstat(repo, t["start_tree"], cur_tree)
    w = []
    total = sum(a + d for a, d in ns.values())
    limit = int(cfg.get("max_diff_lines") or 400) * 2 ** int(t.get("large_said") or 0)
    if total > limit:  # said once, and again each time the change has doubled
        while total > limit:
            t["large_said"], limit = int(t.get("large_said") or 0) + 1, limit * 2
        w.append("DIFF LARGE: %d changed lines in %d files. If part of it works on its own, finish that first "
                 "(`.sci/sci done`) and put the rest into a new task." % (total, len(ns)))
    outside = [p for p in out_of_scope(store, t, list(ns)) if not is_doc(p, cfg)]
    wrote = check_wrote(t, outside)
    rest = [p for p in outside if p not in wrote]
    if rest:
        w.append("OUT OF SCOPE: %s. Your mistake? `.sci/sci restore --paths %s`. Needed for %s? `.sci/sci task scope %s`. "
                 "Not your edit? Leave it." % (", ".join(rest[:6]), paths_arg(rest), t["id"], paths_arg(rest)))
    if wrote:
        w.append("OUT OF SCOPE: %s, changed while a check ran. %s" % (", ".join(wrote[:6]), WROTE_FIX % {"f": paths_arg(wrote)}))
    new_rs = [p for p in ns if p.endswith(".rs")]
    t["uncompiled"] = uncompiled_modules(
        repo, [p for s_, p in tree_changes(repo, t["start_tree"], cur_tree) if s_ == "A"]) if new_rs else []
    if t["uncompiled"]:
        w.append(uncompiled_text(t["uncompiled"]))
    return w


def uncompiled_text(paths):
    p = paths[0]
    name = p.rsplit("/", 2)[-2] if p.endswith("/mod.rs") else p.rsplit("/", 1)[-1][:-3]
    return ("NOT COMPILED: no `mod` line names %s, so cargo skips it: its tests never run and its errors never show. "
            "Declare it (`mod %s;` in the file above it, such as src/lib.rs), then `.sci/sci check`."
            % (", ".join(paths[:4]), name))


def run_changes(repo, cfg, tree):
    """What changed while a command ran, from snapshot `tree`: (edited, outputs). edited: code that existed when it
    started and was edited or deleted meanwhile (tracked files and untracked source files; new files and
    documentation do not count). outputs: untracked files other than source code and test snapshots that the
    command created or rewrote (logs, reports, artifacts). rewritten: the outputs that existed before."""
    after, _ = snapshot(repo, cfg)
    if after == tree:
        return [], [], []
    tracked = tracked_set(repo)
    edited, outputs, rewritten = [], [], []
    for s, p in tree_changes(repo, tree, after):
        if p in tracked or SRC_EXT_RE.search(p):
            if s != "A" and not is_doc(p, cfg):
                edited.append(p)
        elif s != "D" and not SNAPSHOT_RE.search(p) and (s != "A" or not is_test(p, cfg)):
            # A new file in a test directory may be an expected-output file the test writes once; it counts as
            # output only when a later run rewrites it.
            outputs.append(p)
            if s == "M":
                rewritten.append(p)
    return edited, outputs, rewritten


def rewritten_text(t, rewritten):
    """A note when a run rewrote files of the task's scope: `done` commits the version it then sees, and a file
    that changes on every run never matches the verified one."""
    mine = [p for p in rewritten if t and match_any(p, t.get("scope") or [])]
    if not mine:
        return []
    return ["note: the command rewrote %s, which is in %s's scope. If every run changes it (a timestamp, a random "
            "value), `done` never sees the verified version: make its content repeatable." % (", ".join(mine[:4]), t["id"])]


def guarded_paths(st, t):
    """Files whose tests sci guards: protected by finished tasks or locked by task `t` (whole files and Rust
    files whose tests are guarded)."""
    return (set(st.get("protected") or {}) | set(st.get("protected_regions") or {}) |
            set((t or {}).get("locked") or {}) | set((t or {}).get("locked_regions") or {}))


def ignore_outputs(store, t, outputs):
    """Ignore from now on the untracked files a check wrote, unless the task's scope names them. Otherwise every run
    changes the files sci compares, `done` never sees the files it verified, and the files get committed.

    A folder of 5 or more such files is ignored as `folder/**`, but only when it holds no tracked file, no guarded
    test and is no test folder: an ignored file is invisible to the guard, so a pattern must never cover a test.
    A guarded file the check itself rewrites is output, not a test: its guard is dropped and listed for review.
    Returns (globs added to ignore_globs, guarded files dropped)."""
    cfg, st, repo = store.cfg, store.st, store.repo
    scope = (t or {}).get("scope") or []
    new = [p for p in outputs if not match_any(p, scope)]
    if not new:
        return [], []
    guarded = guarded_paths(st, t)
    by_dir = {}
    for p in new:
        by_dir.setdefault(p.rsplit("/", 1)[0] if "/" in p else "", []).append(p)
    pats, keep = [], None
    for d, ps in sorted(by_dir.items()):
        whole = bool(d) and len(ps) >= 5 and not TEST_DIR_RE.search(d + "/") and not any(
            match_any(d + "/x", [x]) or norm_glob(x).startswith(d + "/") for x in scope)
        if whole:
            if keep is None:
                keep = tracked_set(repo) | guarded
            whole = not any(q.startswith(d + "/") for q in keep)
        pats += [d + "/**"] if whole else sorted(ps)
    cur = list(cfg.get("ignore_globs") or [])
    add = [x for x in pats if x not in cur][:50]
    dropped = []
    if add:
        cfg["ignore_globs"] = cur + add
        auto = st.setdefault("auto_ignored", [])
        auto += [x for x in add if x not in auto]
        for p in [q for q in (st.get("protected") or {}) if match_any(q, add)]:
            del st["protected"][p]
            dropped.append(p)
        for p in [q for q in ((t or {}).get("locked") or {}) if match_any(q, add)]:
            del t["locked"][p]
            dropped.append(p)
        if dropped:
            add_review(st, t["id"] if t else None, "ignored-test",
                       "every check rewrites %s, so sci treats it as output and no longer guards it"
                       % ", ".join(sorted(set(dropped))[:8]))
    return add, sorted(set(dropped))


def ignored_text(add, dropped=()):
    msg = ("note: the command wrote %s (untracked, not source code); sci ignores %s from now on, so it is never "
           "compared or committed. Undo: .sci/sci config remove ignore_globs %s"
           % (", ".join(add[:4]), "it" if len(add) == 1 else "them", add[0]))
    if dropped:
        msg += ("\nnote: %s was guarded as a test, but the check rewrites it on every run, so it is output: no longer "
                "guarded (listed for human review). If the task has no other test file: .sci/sci lock --none \"<why>\""
                % ", ".join(dropped[:4]))
    return msg


def norm_glob(g):
    g = (g or "").strip()
    return g[2:] if g.startswith("./") else g


def unignore_scoped(store, t):
    """Outputs sci ignored on its own that task `t`'s scope names are files the task makes: sci sees them again.
    Returns lines to print (also a hint when a file the scope names matches an ignore glob the human set)."""
    cfg, st = store.cfg, store.st
    scope = [norm_glob(x) for x in (t or {}).get("scope") or [] if norm_glob(x)]
    if not scope:
        return []
    cur = list(cfg.get("ignore_globs") or [])
    auto = st.get("auto_ignored") or []
    lits = [x for x in scope if not any(c in x for c in "*?[")]
    back = [e for e in cur if e in auto and (match_any(norm_glob(e), scope) or any(match_any(x, [e]) for x in lits))]
    lines = []
    if back:
        cfg["ignore_globs"] = [e for e in cur if e not in back]
        st["auto_ignored"] = [e for e in auto if e not in back]
        lines.append("note: %s is in the scope of %s, so sci no longer ignores it: %s" % (
            ", ".join(back[:4]), t["id"], "the task can change and commit it."))
    for x in lits:
        hit = [e for e in cfg.get("ignore_globs") or [] if match_any(x, [e])]
        if hit:
            lines.append("note: %s matches ignore_globs %s, so sci does not see it. If %s changes it: "
                         ".sci/sci config remove ignore_globs %s" % (x, hit[0], t["id"], hit[0]))
    return lines


def edited_text(what, paths, t=None):
    text = "FILES EDITED WHILE %s RAN: %s. Its result does not count." % (what, ", ".join(paths[:6]))
    return text if t else text + (" Run it again and do not edit files until it finishes. (If the command itself "
                                  "rewrites them: `.sci/sci config add ignore_globs <glob>`.)")  # with a task, NEXT says it


def note_rewrote(t, edited):
    """Count for each tracked file in how many runs in a row it changed: a formatter or a lock file settles after
    one run, a report with a timestamp never does."""
    seen = t.get("rewrote") or {}
    t["rewrote"] = dict([(p, 0) for p in seen][-20:] + [(p, int(seen.get(p) or 0) + 1) for p in edited[:20]])


def rewrote_next(t, cfg):
    """The next step when tracked files changed during the last run, so that it does not count; None if none did."""
    runs = t.get("rewrote") or {}
    now = [p for p in runs if runs[p]]
    left = [p for p in now if not match_any(p, cfg.get("ignore_globs") or [])]
    if not left:
        return "Run `.sci/sci check` again." if now else None
    again = [p for p in left if runs[p] > 1]
    if not again:
        return ("%s changed while the command ran, so that run does not count. Run `.sci/sci check` again, and edit nothing "
                "until it has finished." % ", ".join(left[:3]))
    if any(SRC_EXT_RE.search(p) or is_test(p, cfg) or COMPANION_RE.search(p) for p in again):
        fix = "take that part out of it (`.sci/sci task amend %s --verify \"...\" --reason \"...\"`)" % t["id"]
    else:
        fix = "`.sci/sci config add ignore_globs %s`" % shlex.quote(",".join(again))
    return ("%s changed during the last %d runs, so none of them counts. If you did not edit it, the command itself writes "
            "it: %s, then `.sci/sci check`." % (", ".join(again[:3]), max(runs[p] for p in again), fix))


def cmd_check(args):
    store = load_store()
    repo = store.repo
    with state_lock(repo):
        st, cfg = store.load()
        t = require_active(st)
        tid, cmd = t["id"], args.cmd or t["verify"]
        cur_tree, big = snapshot(repo, cfg)
        cur_tree, lines = keep_aside(store, t, cur_tree)
        cmd_fp = step_fp(store, cur_tree, cmd)
        env = env_stamp(repo.root, cmd)
        viol = run_guard(repo, st, cfg, t, cur_tree)
        build = build_needed(store, cur_tree)
        pend = None if args.cmd else t.get("pending")
        if pend and pend["kind"] == "golden" and pend.get("name") not in st["goldens"]:
            pend = None
        if pend:
            pfp, penv = step_fp(store, cur_tree, pend["full"]), env_stamp(repo.root, pend["full"])
    # The command runs without the state lock, so note/hyp/now keep working meanwhile.
    r, built, ok_b, ref, p_ok, ran = None, None, True, cur_tree, None, []
    if build:
        built, blines = run_build(store, build)
        ok_b = built.ok
        lines += blines
        ref = snapshot(repo, cfg)[0]  # what the build writes is not an edit
    if not ok_b:
        lines.append("Build failed; fix the build first.")
    else:
        job_step("check " + tid, 1, 2 if pend else 1, (st.get("durations") or {}).get(cmd_key(cmd)))
        r = run_cmd(store, cmd, "check", tid, int(cfg["check_timeout"]))
        lines += report_run(repo, cfg, r, "check " + tid)
        if pend and r.ok:
            job_step(pend["label"], 2, 2, (st.get("durations") or {}).get(pend["key"]))
            p_ok, plines, p_last, p_secs, p_whole = run_pending(store, pend, tid)
            lines += plines
        todo = quick_steps(store, t, cur_tree, pend and pend["key"]) if (
            r.ok and p_ok is not False and not viol and not args.cmd) else []
        limit = max(int(3 * float(cfg.get("check_budget") or 0)), 1)
        for i, s in enumerate(todo, 1):
            job_step(s["label"], i, len(todo), s["est"], sum(x["est"] for x in todo[i:]))
            ran.append((s,) + run_step(store, s, tid, limit))
            if not ran[-1][1]:
                break
    # Slower than last time (a longer compile, a busy machine) is no failure: such a step waits for `done`.
    slow = ran[-1] if ran and not ran[-1][1] and (ran[-1][4].timed_out if ran[-1][4] else ran[-1][5].get("timed_out")) else None
    broke = ran[-1] if ran and not ran[-1][1] and not slow else None
    if broke:
        lines += broke[2]
    elif ran:
        good = [x for x in ran if x[1]]
        if good:
            lines.append("PASS, run early because they are quick: %s (%.1fs). `done` reuses them." % (
                ", ".join(x[0]["label"] for x in good), sum(x[3] for x in good)))
        if slow:
            ran[-1] = slow[:5] + (None,)  # only its duration is saved
            lines.append("note: %s took longer than %ds this time, so it waits for `done`." % (slow[0]["label"], limit))
    edited, outs, rewrote = run_changes(repo, cfg, ref) if r is not None else ([], [], [])
    with state_lock(repo):
        st, cfg = store.load()
        t = need_task(st, tid)
        ignored, dropped = ignore_outputs(store, t, outs)
        if ignored and not edited:
            # The ignored files are out of the snapshot from now on: compare later checks with that tree.
            cur_tree = snapshot(repo, cfg)[0]
            cmd_fp = step_fp(store, cur_tree, cmd)
            if pend:
                pfp = step_fp(store, cur_tree, pend["full"])
            for x in ran:
                x[0]["fp"] = step_fp(store, cur_tree, x[0]["cmd"])
            viol = run_guard(repo, st, cfg, t, cur_tree) if dropped else viol
        if built is not None:
            note_result(st, "build:" + build, None, built.ok, built.secs)
            if built.ok:
                st["last_build_tree"], st["last_build_cmd"] = cur_tree, build
        if r is not None and not edited:
            note_result(st, cmd_key(cmd), cmd_fp, r.ok, r.secs, env)
        if p_ok is not None and not edited:
            cur = t.get("pending")
            if cur and cur.get("key") == pend["key"]:
                cur["passed_tree"], cur["fails"] = (cur_tree, 0) if p_ok else (None, int(cur.get("fails") or 0) + 1)
                if p_whole:
                    cur.update(cmd=cur["full"], narrow=False, whole=True)
            if p_last is not None and pend["name"] in st["goldens"]:
                st["goldens"][pend["name"]]["last"] = p_last
            if p_ok and pend["kind"] != "golden" and not pend["narrow"]:
                note_result(st, pend["key"], pfp, True, p_secs, penv)
        lines += save_steps(st, t, ran) if not edited else []
        st["violations"] = viol
        ok = bool(r is not None and r.ok) and p_ok is not False and not viol and not edited and not broke
        if viol and r is not None and r.ok:
            lines.append("CHECK COUNTS AS FAIL: the tests pass, but protected/locked tests were changed (see GUARD).")
        if not args.cmd:
            note_rewrote(t, edited)
        if edited:
            lines.append(edited_text("THE CHECK", edited, None if args.cmd else t))
        elif args.cmd and args.cmd.strip() != t["verify"].strip():
            # Another command answers a question; it is not the task's check: no strike, no restore point, and its
            # PASS neither clears STOP nor stands for the task's.
            lines.append("note: this was `--cmd`, for diagnosis: it does not count as %s's check. That is `.sci/sci "
                         "check` (`%s`)." % (tid, trunc(t["verify"], 100)))
        else:
            early = bool(broke) or p_ok is False and bool(pend.get("early"))
            lines += record_attempt(store, t, ok, cur_tree, r, broke=(broke[0] if broke else pend)["label"] if early else "",
                                    guard_only=r is not None and r.ok and (p_ok is not False or early))
            t["last_check"]["pending_failed"] = p_ok is False
            if broke:
                lines += set_pending(store, t, broke[0], cur_tree, early=True)
            if r is not None and ok:
                lines += note_ran(st, t, cmd_key(cmd), r)
        warn = scope_warnings(store, t, cur_tree)
        store.log("CHECK", task=tid, msg="PASS" if ok else "FAIL", run=r.n if r else None, cmd=cmd,
                  strikes=t["strikes"])
        store.save(cur_tree)
    if t.get("stop"):
        print("!!! STOP is active for %s (details at the end of this output)." % tid)
    out(lines)
    for v in viol:
        print("GUARD: " + fmt_viol(v))
    if viol:
        print("GUARD FIX: " + guard_fix_hint(viol))
    for w in warn:
        print("WARNING: " + w)
    if ignored:
        print(ignored_text(ignored, dropped))
    out(rewritten_text(t, rewrote))
    if not is_locked(t) and r is not None:
        print("Not locked yet: when the acceptance test is right, run `.sci/sci lock`.")
    if t.get("stop"):
        print(STOP_BANNER)
    footer(store)
    return 0 if ok else 1


def verify_plan(store, t, tree, args, suite=True):
    """The steps of a verify in order, each marked with a reusable PASS if one exists: the task's check, earlier
    tasks' checks (cheap ones first), goldens, the suite. A check whose tests another step runs anyway gets no step
    of its own: it is listed in that step's `covers` as (task id, test files, names). Returns (steps, deferred)."""
    st, cfg = store.st, store.cfg
    steps, late = [], []
    durs = st.get("durations") or {}

    def step(label, kind, cmd, key, **more):
        est = next((durs[k] for k in (key, "cmd:" + cmd, "baseline:" + cmd if kind == "suite" else "") if k in durs), None)
        return dict({"label": label, "kind": kind, "cmd": cmd, "key": key, "covers": [], "est": est}, **more)
    if t:
        steps.append(step("task " + t["id"], "task", t["verify"], cmd_key(t["verify"]), tid=t["id"]))
    if not args.quick:
        files = tree_entries(store.repo, tree)
        known = (st.get("baseline") or {}).get("failures") or []
        suite_cmd = (cfg.get("regress_cmd") or "").strip() if suite else ""
        suite = step("regression suite", "suite", suite_cmd, "suite:%s|%s" % (
            suite_cmd, sha256_text(json.dumps(sorted(known)))[:12])) if suite_cmd else None
        checks = [step("regression " + d["id"], "done", d["verify"], cmd_key(d["verify"]), tid=d["id"])
                  for d in st["tasks"] if d["status"] == "done" and d.get("verify")]
        for i, s in enumerate(checks):  # oldest first: of two checks that run the same, the newer one stays
            for by in ([suite] if suite else []) + steps[:1] + checks[i + 1:] + checks[:i]:
                if by.get("dropped"):
                    continue
                hit = covers(by["cmd"], s["cmd"], files, known if by is suite else ())
                if hit:
                    by["covers"] += [(s["tid"],) + hit] + s["covers"]
                    s["dropped"] = True
                    break
        checks = sorted((s for s in checks if not s.get("dropped")), key=lambda s: s["est"] or 0)
        steps += checks
        for name in sorted(st["goldens"]):
            steps.append(step("golden " + name, "golden", st["goldens"][name].get("cmd") or "",
                              golden_key(store.repo, name), name=name))
        steps += [suite] if suite else []
    for s in steps:
        s["fp"], s["env"] = step_fp(store, tree, s["cmd"]), env_stamp(store.repo.root, s["cmd"])
        s["cached"] = (None if args.fresh or not cacheable(s["cmd"])
                       else cached_pass(st, s["key"], s["fp"], s["env"]))
    if t and not args.quick and not args.fresh:
        late = defer_slow(store, t, steps, tree)
        steps = [s for s in steps if s not in late]
    return steps, late


def cmd_key(cmd):
    """The name under which sci remembers a check's last PASS, duration and number of tests."""
    return "cmd:" + canon(cmd)


def task_files(store, d):
    """The files other than documentation that finished task `d` changed."""
    if d.get("files") is None:  # done by an older version: what its commit shows
        names = git(store.repo.root, ["diff-tree", "--no-commit-id", "--name-only", "-r", "-z", d["commit"]],
                    check=False).stdout.split("\0") if d.get("commit") else []
        d["files"] = [p for p in names if p and not is_doc(p, store.cfg)][:2000]
    return set(d["files"])


DEFER_MAX = 3  # finished tasks after which a check that was left out runs again


def defer_slow(store, t, steps, tree):
    """Earlier tasks' checks that this verify leaves for later, the slowest first, until those that may wait are
    estimated to fit `verify_budget` seconds together. May not wait: a check that takes under 10 s, one whose task
    changed a file that this task changes, and one that waited for DEFER_MAX tasks. The final verify runs them all."""
    budget = float(store.cfg.get("verify_budget") or 0)
    checks = [s for s in steps if s["kind"] == "done" and not s["cached"] and (s["est"] or 0) >= 10]
    if not budget or sum(s["est"] for s in checks) <= budget:
        return []
    mine = set(p for _, p in tree_changes(store.repo, t["start_tree"], tree))
    owners = {s["tid"]: [find_task(store.st, x) for x in [s["tid"]] + [c[0] for c in s["covers"]]] for s in checks}
    checks = [s for s in checks if not any(int(d.get("deferred") or 0) >= DEFER_MAX or mine & task_files(store, d)
                                           for d in owners[s["tid"]] if d)]
    total, late = sum(s["est"] for s in checks), []
    for s in sorted(checks, key=lambda s: -s["est"]):
        if total <= budget:
            break
        late.append(s)
        total -= s["est"]
    return late


def crashed(rc):
    """The exit code of a process killed by a signal (bash reports 128+n) or of a crash on Windows."""
    return rc < 0 or 128 < rc < 160 or rc > 255


# The options that make a JavaScript runner go on after a failure, whatever its npm script or its config file says.
JS_GO_ON = {"jest": "--bail=0", "vitest": "--bail=0", "mocha": "--no-bail"}
JS_BAIL_RE = re.compile(r"(?:-b|--(?:no-)?bail(?:=.*)?)\Z")
STOP_RUNNERS = {"rspec": {"--fail-fast"},
                "go": {"-failfast", "-failfast=true"}, "ctest": {"--stop-on-failure"}, "phpunit": {"--stop-on-failure",
                "--stop-on-error", "--stop-on-defect"}}


def _runner_word(words):
    """The test runner a command starts (through npx, yarn, pnpm, bunx, uv run ...), or None."""
    w = [x for x in words or () if not re.match(r"^\w+=", x)]
    while w and w[0].rsplit("/", 1)[-1] in ("npx", "bunx", "yarn", "pnpm", "uv", "poetry", "pipenv", "pdm", "rye",
                                             "hatch", "pixi", "exec", "run", "bundle", "env"):
        w = w[1:]
    return (w[0].rsplit("/", 1)[-1].lower(), w[1:]) if w else (None, [])


def js_command(cmd, folder="."):
    """(jest, vitest or mocha, its arguments, the environment it gets from its npm script) when `cmd` starts one of them,
    also through `npm test`; else (None, [], "")."""
    s = simple_cmd(cmd)
    s = script_cmd(s._replace(dir=folder)) if s else None
    prog, rest = _runner_word(s.words if s else [])
    if prog not in JS_GO_ON:
        return None, [], ""
    args = []
    for a in rest:
        if a.isdigit() and args[-1:] in (["--bail"], ["-b"]):
            args[-1] = "--bail=" + a
        else:
            args.append(a)
    return prog, args, "".join("%s=%s " % (k, shlex.quote(v)) for k, v in s.env)


def mocha_bails(folder):
    """Whether mocha's config file makes it stop at the first failure: its output does not say that it did."""
    root = Path(_ROOT[0]) / folder if _ROOT else None
    return any(re.search(r"\bbail[\"']?\s*:\s*true\b", read_text(root / name) or "") for name in (
        "package.json", ".mocharc.json", ".mocharc.jsonc", ".mocharc.yml", ".mocharc.yaml", ".mocharc.js",
        ".mocharc.cjs")) if root else False


def stops_early(cmd):
    """Whether suite `cmd` stops at its first failing test, file or target, so tests after a known failure never
    run and a new failure among them would go unseen."""
    _, cmd, folder = cmd_core(cmd)
    spec = parse_test_cmd(cmd)
    if spec:
        return spec["stop"]
    js, rest, _ = js_command(cmd, folder)
    if js:
        bail = [a for a in rest if JS_BAIL_RE.match(a)][-1:]  # the last one counts
        return bail[0] not in ("--no-bail", "--bail=0", "--bail=false") if bail else js == "mocha" and mocha_bails(folder)
    words = cmd_words(cmd) or []
    prog, rest = _runner_word(words)
    if prog == "cargo" and rest[:1] in (["test"], ["nextest"]):
        if "--no-fail-fast" in rest:
            return False
        one_target = rest[:1] == ["test"] and any(a in ("--lib", "--doc", "--test", "--bin", "--example", "--bench")
                                                  or a.startswith(("--test=", "--bin=")) for a in rest)
        # `--lib` in a workspace means one lib target per crate, and cargo stops at the first failing crate.
        one_package = any(a in ("-p", "--package") or a.startswith("--package=") for a in rest) or not (
            any(a in ("--workspace", "--all") for a in rest) or cargo_virtual_workspace(folder=folder))
        return not (one_target and one_package)
    if prog in ("mvn", "mvnw", "./mvnw"):
        return not any(a in ("-fae", "--fail-at-end", "-fn", "--fail-never") for a in rest)
    if prog in ("gradle", "gradlew", "./gradlew", "gradlew.bat"):
        return "--continue" not in rest
    flags = STOP_RUNNERS.get(prog)
    if flags is not None:
        return any(a.split("=", 1)[0] in flags or a in flags for a in rest)
    return False


_ROOT = []  # the repository root of this command, once the store is loaded


def cargo_virtual_workspace(root=None, folder="."):
    """Whether the Cargo.toml in `folder` is a workspace without a package: plain `cargo test` covers every crate."""
    root = root or (_ROOT[0] if _ROOT else None)
    if root is None:
        return False
    text = read_text(Path(root) / folder / "Cargo.toml") or ""
    return bool(re.search(r"^\s*\[workspace\]", text, re.M)) and not re.search(r"^\s*\[package\]", text, re.M)


# What pytest prints when it gives up: an option in its config file can make it stop, and unless told to go on it runs no
# test at all once it cannot load one of the test files. jest and vitest only count the files that they did not get to.
PYTEST_GAVE_UP_RE = re.compile(r"^!{3,} (Interrupted: .+|stopping after \d+ failures?|KeyboardInterrupt|"
                               r"_pytest\.outcomes\.Exit: .+) !{3,}$")
JS_FILES_RE = re.compile(r"^Test (?:Suites: (?P<jest>.*?)(?P<ran>\d+) of (?P<all>\d+) total|Files\s+(?P<vitest>.+) \((?P<of>\d+)\))$")


def gave_up(r):
    """How the test runner itself says that it ended before all tests ran, or ""."""
    said = []
    for ln in r.lines:
        m = PYTEST_GAVE_UP_RE.match(ln.strip())
        if m:
            said.append(m.group(1))
        m = JS_FILES_RE.match(ln.strip())
        if m:
            total = int(m.group("all") or m.group("of"))
            ran = int(m.group("ran")) + sum(map(int, re.findall(r"(\d+) skipped", m.group("jest")))) if m.group("ran") else (
                sum(map(int, re.findall(r"\d+", m.group("vitest")))))
            if ran < total:
                said.append("%d of %d test files" % (ran, total))
    return "; ".join(said)


def left_out_tests(r):
    """Why the failing suite run `r` did not run all tests, so that a new failure among them is not seen, or None."""
    said = gave_up(r)
    if "during collection" in said:
        return "pytest could not load a test file and then ran no test at all"
    if stops_early(r.cmd):
        return "the suite stops at its first failure, so the tests after it never ran"
    return "the test runner gave up early (%s), so the other tests never ran" % said if said else None


def no_stop_variant(cmd, said=""):
    """`cmd` changed to run every test after a failure, or None when sci cannot build that. `said`: how its runner said
    that it gave up (gave_up), for what `cmd` alone does not show."""
    if not stops_early(cmd) and not said:
        return None
    prefix, core, folder = cmd_core(cmd)
    js, rest, env = js_command(core, folder)
    if js:
        words = cmd_words(core)
        at = next((i for i, w in enumerate(words) if w.rsplit("/", 1)[-1] == js), None)
        res = prefix + env + join_words((["npx", js] if at is None else words[:at + 1]) + [a for a in rest if not JS_BAIL_RE.match(a)])
        return res + " " + JS_GO_ON[js] if said or stops_early(res) else res
    if prefix:
        res = no_stop_variant(core, said)
        return prefix + res if res else None
    extra = [o for o, sign in (("--maxfail=0", "stopping after"), ("--continue-on-collection-errors", "during collection"))
             if sign in said]
    words = cmd_words(cmd) or []
    spec = parse_test_cmd(cmd)
    out, skip = [], False
    if spec:
        drop = ("-x", "--exitfirst", "--sw", "--stepwise") if spec["kind"] == "pytest" else ("-f", "--failfast")
        for w in words:
            if skip:
                skip = False
                continue
            if w in drop or w.startswith("--maxfail="):
                continue
            if w == "--maxfail" and spec["kind"] == "pytest":
                skip = True
                continue
            out.append(w)
        out += [o for o in extra if o not in out and not (o == "--maxfail=0" and spec["stop"])]
    elif said:  # the runner is inside: make test, tox, a script
        return "PYTEST_ADDOPTS=%s %s" % (shlex.quote(" ".join(extra)), cmd.strip()) if words and extra else None
    else:
        prog, rest = _runner_word(words)
        if prog == "cargo" and rest[:1] in (["test"], ["nextest"]):
            cut = words.index("--") if "--" in words else len(words)
            out = words[:cut] + ["--no-fail-fast"] + words[cut:]
        elif prog in ("mvn", "mvnw", "./mvnw"):
            out = words + ["--fail-at-end"]
        elif prog in ("gradle", "gradlew", "./gradlew", "gradlew.bat"):
            out = words + ["--continue"]
        elif prog in STOP_RUNNERS:
            out = [w for w in words if w.split("=", 1)[0] not in STOP_RUNNERS[prog]]
        else:
            return None
    res = " ".join(shlex.quote(w) for w in out)
    return res if res != " ".join(shlex.quote(w) for w in words) and not stops_early(res) else None


def suite_doubts(st, r, wait=0):
    """Why a failing suite run whose named failures are all known still does not pass. `wait`: how many of them are
    unfinished tests of parked tasks."""
    b = st.get("baseline") or {"failed_n": 0}
    why = []
    if crashed(r.rc):
        why.append("the suite was killed (exit %d), so the tests after that point never ran" % r.rc)
    if left_out_tests(r):
        why.append(left_out_tests(r))
    n0, n = b.get("failed_n"), failure_count(r.lines)
    n = n - wait if n is not None else None
    if b.get("summary") and not r.summary:
        why.append("the suite ended without its summary line (it aborted or crashed)")
    elif n0 is not None and n is not None and n > n0:
        why.append("%d tests fail now, %d in the baseline: the runner names files or suites, not each test, so "
                   "new failures hide behind the known ones" % (n, n0))
    return why


def gate_sig(st, cfg):
    """What a full verify checks besides the tasks' own commands: suite, build, goldens and baseline."""
    gold = sorted((k, g.get("cmd"), g.get("sha")) for k, g in (st.get("goldens") or {}).items())
    return sha256_text(json.dumps([cfg.get("regress_cmd"), cfg.get("build_cmd"), gold,
                                   sorted((st.get("baseline") or {}).get("failures") or [])]))[:16]


def run_suite(store, cmd, kind, tid, timeout):
    """Run the regression suite. When it stops early and names only known failures, the tests after them never ran, so it
    runs once more in the variant that runs them all."""
    r = run_cmd(store, cmd, kind, tid, timeout)
    why = left_out_tests(r) if not r.ok and not r.timed_out and r.failing and not split_failures(store, r.failing)[2] else None
    variant = no_stop_variant(cmd, gave_up(r)) if why else None
    if variant:
        full = run_cmd(store, variant, kind, tid, timeout)
        full.secs += r.secs
        if full.ok or full.failing or full.timed_out:  # else the variant itself does not work
            full.note = "note: it failed as in the baseline, but %s. So sci ran every test: %s" % (why, variant)
            return full
    return r


def suite_had(st):
    """How many tests the whole suite ran before, as text; "" when nothing shows that it ran any."""
    b = st.get("baseline") or {}
    n = max([n for k, n in (st.get("ran") or {}).items() if k.startswith("suite:")] + [
        b.get("ran") or len(b.get("failures") or [])])
    return "%d test%s" % (n, "s"[:n != 1]) if n else "tests" if b.get("empty") is False else ""


def judge_suite(store, r, covered):
    """(ok, lines) for a regression-suite run: known baseline failures pass, new ones fail and are traced back to
    the earlier task whose tests they are."""
    repo, st, cfg = store.repo, store.st, store.cfg
    said = [r.note] if r.note else []
    if r.empty:
        # A new project has no test yet, and many runners exit with an error then: no failure of the task's code. A suite
        # that ran some before has lost them.
        r.had = suite_had(st)
        if not r.had:
            return True, said + ["PASS regression suite: no test ran in it%s, so only the tasks' own checks count | log %s"
                                 % (left_out(r), repo.rel(r.log))]
        r.ok = False
    if r.ok:
        return True, said + report_run(repo, cfg, r, "regression suite", quiet_pass=True)[:1]
    _, wait, new = split_failures(store, r.failing)
    excused = r.failing and not new and (st.get("baseline") or len(wait) == len(r.failing)) and not r.timed_out
    doubts = suite_doubts(st, r, len(wait)) if excused else []
    if excused and not doubts:
        old = len(r.failing) - len(wait)
        return True, said + ["PASS regression suite: only %s | log %s" % (" and ".join(x for x in (
            "the %d known pre-existing failures (baseline)" % old if old else "",
            "the unfinished tests of %s, which waits for an answer (%s)" % (", ".join(sorted(set(wait.values()))), few(sorted(wait)))
            if wait else "") if x), repo.rel(r.log))]
    lines = said + report_run(repo, cfg, r, "regression suite")
    if doubts:
        lines.append("NOT ONLY KNOWN FAILURES: the failing tests it names are all in the baseline, but %s."
                     % "; and ".join(doubts))
        if left_out_tests(r):
            lines.append("Set a suite command that runs every test, whatever fails (pytest: --maxfail=0 "
                         "--continue-on-collection-errors; jest, vitest: --bail=0): .sci/sci config set regress_cmd \"<command>\"")
        else:
            lines.append("Read the log (.sci/sci out %d --grep \"FAIL|Error|panicked\") and fix what your change "
                         "broke." % r.n)
    elif new:
        lines.append("NEW FAILURES (not in baseline): " + ", ".join(new[:12]))
        if said:
            lines.append("The baseline never saw these tests, because the suite stopped early then, too. One can be older "
                         "than this task: look at it before you change code for it.")
        elif not st.get("baseline"):
            lines.append("No baseline was recorded before the work, so one of them can be older than your change: look at it. If "
                         "so: `.sci/sci baseline --force` records what fails now as known, and the human reads the list.")
        for tid, fails in blame_tasks(covered, new):
            lines.append("REGRESSION: your change broke %s's tests (%s). Fix the code. Change %s's tests only if "
                         "they must follow an intended change of this task (`.sci/sci unlock <file> --reason "
                         "\"...\"`)." % (tid, ", ".join(fails[:4]), tid))
    elif not st.get("baseline"):
        lines.append("No baseline recorded. If these failures existed before your work, record them "
                     "on a clean checkout with `.sci/sci baseline` (ask the human if unsure).")
    else:
        lines.append("Could not attribute the failure to known baseline tests; treat it as yours.")
    return False, lines


def set_pending(store, t, s, tree, early=False):
    """Remember the step that failed (an earlier task's check, a golden or the suite) so that `check` reruns it
    until it passes. A failing suite is rerun as just its failing tests when narrow_suite can select them,
    unless those passed alone on this very code: then they depend on other tests and only the whole suite tells.
    `early`: `check` found it on the way, perhaps in the middle of a larger change, so it is no failed fix until a
    verify fails on it too. Returns lines to print."""
    if s["kind"] == "task":
        return []
    prev = t.get("pending") or {}
    same = prev.get("key") == s["key"]
    whole = s["kind"] == "suite" and same and bool(prev.get("whole") or (prev.get("narrow")
                                                                         and prev.get("passed_tree") == tree))
    narrow = None
    if s["kind"] == "suite" and not whole:
        narrow = narrow_suite(s["cmd"], s.get("new") or [], tree_entries(store.repo, tree))
    t["pending"] = {"key": s["key"], "kind": s["kind"], "label": s["label"], "name": s.get("name"),
                    "cmd": narrow or s["cmd"], "full": s["cmd"], "narrow": bool(narrow), "whole": whole,
                    "tree": tree, "passed_tree": None, "early": early, "fails": 1}
    if whole and not prev.get("whole"):
        return ["The failing tests pass when they run alone but fail in the full suite, so they depend on other "
                "tests (shared state, files or processes left behind). `.sci/sci check` now reruns the whole suite."]
    return []


def run_pending(store, p, tid):
    """Rerun the step that failed (set_pending). Returns (ok, lines, golden record or None, seconds, whole):
    `whole` is True when a narrowed rerun failed without naming a test, so only the whole suite can tell."""
    if p["kind"] == "golden":
        return golden_check_one(store, p["name"]) + (False,)
    run = run_suite if p["kind"] == "suite" and not p["narrow"] else run_cmd
    r = run(store, p["cmd"], "check", tid, int(store.cfg["verify_timeout"]))
    if p["narrow"] and not r.ok and not r.failing:
        return False, report_run(store.repo, store.cfg, r, p["label"] + " (only the tests that failed)") + [
            "The rerun of just the failing tests failed without naming a test, so `.sci/sci check` reruns the "
            "whole suite from now on."], None, r.secs, True
    if p["kind"] == "suite" and not p["narrow"]:
        ok, lines = judge_suite(store, r, [])
    else:
        label = p["label"] + (" (only the tests that failed)" if p["narrow"] else "")
        ok, lines = r.ok, report_run(store.repo, store.cfg, r, label, quiet_pass=True)
        if not ok and p["kind"] == "done":
            lines.append("REGRESSION: your change still breaks %s." % p["label"].split()[-1])
    return ok, lines, None, r.secs, False


def regression_text(st, s):
    """What to say when an earlier task's check fails: which task, what may have broken it, what may change."""
    d = find_task(st, s["tid"]) or {}
    also = [c[0] for c in s.get("covers") or []]
    L = "REGRESSION: your change broke %s's check%s. Fix the code. Change %s's tests only if they must follow an " \
        "intended change of this task (`.sci/sci unlock <file> --reason \"...\"`)." % (
            s["tid"], " (%s run%s the same tests)" % (", ".join(also), "s" if len(also) == 1 else "") if also else "", s["tid"])
    if d.get("deferred"):
        last = [x["id"] for x in st["tasks"] if s["tid"] in (x.get("left_out") or []) and x["status"] == "done"]
        L += " It was left out of the verify of %s, so one of those may have broken it: `git log` shows their commits." \
             % ", ".join(last[-DEFER_MAX:])
    return L


def run_step(store, s, tid, timeout):
    """Run one step of a verify: (passed, lines to print, seconds, its run or None, what to save for a golden)."""
    st, repo, cfg = store.st, store.repo, store.cfg
    if s["kind"] == "golden":
        ok, lines, last, secs = golden_check_one(store, s["name"], timeout=timeout)
        return ok, lines, secs, None, last
    r = run_suite(store, s["cmd"], "regress", tid, timeout) if s["kind"] == "suite" else run_cmd(
        store, s["cmd"], "verify", tid, timeout)
    ok = r.ok
    if s["kind"] == "suite":
        ok, lines = judge_suite(store, r, s["covers"])
        known, wait, s["new"] = split_failures(store, r.failing)
        if ok and known:
            n = failure_count(r.lines)
            s["known_left"] = [sorted(known & set(r.failing)), 0 if r.ok else n - len(wait) if n is not None else None]
    elif ok:
        lines = report_run(repo, cfg, r, s["label"], quiet_pass=True)[:1]
        blocker = reuse_blocker(s["cmd"]) if r.secs >= 10 else None
        if blocker:
            lines.append("  note: runs every time, even on unchanged code: `%s` is outside the repository." % trunc(blocker, 80))
    else:
        lines = report_run(repo, cfg, r, s["label"]) + ([regression_text(st, s)] if s["kind"] == "done" else [])
    return ok, lines, r.secs, r, None


def save_steps(st, t, ran):
    """Save what steps of a verify showed: [(step, passed, lines, seconds, run, golden record)]. Lines to print."""
    lines = []
    for s, ok, _, secs, r, last in ran:
        note_result(st, s["key"], None if r and r.empty else s["fp"], ok, secs, s["env"])
        if last is not None and s["name"] in st["goldens"]:
            st["goldens"][s["name"]]["last"] = last
        if not ok:
            continue
        fewer = note_ran(st, t, s["key"], r, s["label"]) if r else []
        lines += fewer
        if fewer and t and not t.get("unlocked"):  # an unlock already tells the human about the tests
            add_review(st, t["id"], "fewer-tests", fewer[0].split(". If you", 1)[0].split(": ", 1)[1])
        if s.get("known_left") and t:
            t["known_left"] = s["known_left"]
        for tid in [s.get("tid")] + [c[0] for c in s["covers"]]:
            d = find_task(st, tid) if tid else None
            if d and d.get("deferred"):
                d["deferred"] = 0
    return lines


def quick_steps(store, t, tree, skip=None):
    """The steps of the full verify that `check` runs right after a PASS, because a mistake is easiest to find when it
    was just made: those that fit `check_budget` seconds together, as long as they took last time. The checks of
    tasks whose files this task changed come first, then the suite. `done` reuses their PASS on the same code."""
    budget = float(store.cfg.get("check_budget") or 0)
    if not budget or not t.get("start_tree") or tree == t["start_tree"]:
        return []
    args = argparse.Namespace(quick=False, fresh=False)
    steps = verify_plan(store, t, tree, args)[0]
    if steps[-1]["kind"] == "suite" and not steps[-1]["cached"] and (steps[-1]["est"] is None or steps[-1]["est"] > budget):
        steps = verify_plan(store, t, tree, args, suite=False)[0]  # checks that a slow suite covers can be quick alone
    mine = set(p for _, p in tree_changes(store.repo, t["start_tree"], tree))

    def rank(s):
        owners = [find_task(store.st, x) for x in [s.get("tid")] + [c[0] for c in s["covers"]] if x]
        return (0 if s["kind"] == "done" and any(d and mine & task_files(store, d) for d in owners) else
                1 if s["kind"] == "suite" else 2), s["est"]
    left, res = budget, []
    for s in sorted((s for s in steps[1:] if not s["cached"] and s["est"] is not None and s["key"] != skip), key=rank):
        if s["est"] <= left:
            left -= s["est"]
            res.append(s)
    return res


RUSH_SECS = 120  # how long the verify of `done --unverified` may take
LONG_SECS = 600  # from here on sci says what to do without the time for a full verify


def cmd_verify(args):
    """With `args.limit` (seconds, for `done --unverified`) what does not finish in that time is no failure: the task's
    `not_run` names it, and `verified_full` stays False."""
    limit = getattr(args, "limit", None)
    store = load_store()
    repo = store.repo
    with state_lock(repo):
        st, cfg = store.load()
        t = active_task(st)
        tid = t["id"] if t else None
        spec0 = spec_hash(t) if t else None
        cur_tree, big = snapshot(repo, cfg)
        cur_tree, noted = keep_aside(store, t, cur_tree)
        fp, sig = code_fp(store, cur_tree), gate_sig(st, cfg)
        viol = run_guard(repo, st, cfg, t, cur_tree)
        build = (cfg.get("build_cmd") or "").strip() if args.fresh else build_needed(store, cur_tree)
        steps, late = verify_plan(store, t, cur_tree, args)
        covered = [c for s in steps if s["kind"] == "suite" for c in s["covers"]]

    t0 = time.time()

    # Steps run without the state lock and print as they finish (a background job relays them live).
    def say(ls):
        for ln in ls:
            print(ln, flush=True)

    say(noted)
    ok, results, built, ref = not viol, [], None, cur_tree
    edited, outs, rewrote, not_run = [], [], [], []
    secs = sum(s["est"] or 0 for s in steps if not s["cached"])
    if ok and secs >= 60 and not limit:
        say(["This takes about %s, if it takes as long as last time.%s" % (fmt_secs(secs), (
            " Only if there is no time for that (a session or a key ends before): `.sci/sci cancel`, then `.sci/sci done -m "
            "\"...\" --unverified \"<why>\"`. sci then commits %s and lists it as NOT VERIFIED until a full verify passes." % tid)
            if t and secs >= LONG_SECS else "")])
    if viol:
        say(["FAIL guard: " + fmt_viol(v) for v in viol] + ["GUARD FIX: " + guard_fix_hint(viol)])
    if ok and build:
        built, blines = run_build(store, build, limit)
        ok = built.ok
        if limit and built.timed_out:
            ok, not_run = True, [("build", "did not finish")] + [(s["label"], "needs the build") for s in steps]
        else:
            say(blines)
        ref = snapshot(repo, cfg)[0]
    if ok and covered and not limit:
        say(["note: the regression suite runs the tests of %s, so their checks do not run separately."
             % ", ".join(c[0] for c in covered)])
    for s in steps if ok else []:
        if s["covers"] and s["kind"] != "suite":
            say(["note: %s's check runs the tests of %s too, so they get no run of their own."
                 % (s["tid"], ", ".join(c[0] for c in s["covers"]))])
    if ok and late:
        say(["LATER: %s (about %s) waits: this task changed none of its files, and earlier checks together take longer "
             "than verify_budget (%s). It runs after at most %d tasks and in the final verify."
             % (", ".join(s["label"] for s in late), fmt_secs(sum(s["est"] or 0 for s in late)),
                fmt_secs(float(cfg.get("verify_budget") or 0)), DEFER_MAX)])
    for i, s in enumerate(steps if ok and not not_run else [], 1):
        if s["cached"]:
            say(["PASS %s: reused (passed on identical code %s)" % (s["label"], ago(s["cached"].get("t")))])
            continue
        left = int(limit - (time.time() - t0)) if limit else None
        if limit and (left < 1 or s["kind"] != "task" and (s["est"] or 0) > left):
            not_run.append((s["label"], "takes about " + fmt_secs(s["est"]) if s["est"] else "no time left"))
            continue
        job_step(s["label"], i, len(steps), s["est"], sum(x["est"] or 0 for x in steps[i:] if not x["cached"]))
        res = run_step(store, s, tid, left or int(cfg["verify_timeout"]))
        if limit and not res[0] and (res[3].timed_out if res[3] else res[4].get("timed_out")):
            not_run.append((s["label"], "did not finish in " + fmt_secs(left)))
            continue
        say(res[1])
        results.append((s,) + res)
        if not res[0]:
            ok = False
            break
        if res[2] >= 5 and i < len(steps):
            edited, outs, rewrote = run_changes(repo, cfg, ref)
            if edited:
                break  # nothing after this can count: say so now, not when the slowest step is done
    if results and not edited:
        edited, outs, rewrote = run_changes(repo, cfg, ref)
    lines = []
    with state_lock(repo):
        st, cfg = store.load()
        t = find_task(st, tid) if tid else None
        ignored, dropped = ignore_outputs(store, t, outs)
        if ignored:
            lines.append(ignored_text(ignored, dropped))
            if not edited:
                # Verified are the files without the ignored ones: what `done` and later commands see.
                cur_tree = snapshot(repo, cfg)[0]
                fp = code_fp(store, cur_tree)
                for x in results:
                    x[0]["fp"] = step_fp(store, cur_tree, x[0]["cmd"])
        lines += rewritten_text(t, rewrote)
        if built is not None and not (limit and built.timed_out):
            note_result(st, "build:" + build, None, built.ok, built.secs)
            if built.ok:
                st["last_build_tree"], st["last_build_cmd"] = cur_tree, build
        if not edited:
            lines += save_steps(st, t, results)
        if t:
            note_rewrote(t, edited)
        if edited:
            ok = False
            lines.append(edited_text("VERIFY", edited, t))
        if t and spec_hash(t) != spec0:
            ok = False
            lines.append("%s's verify command changed while verify ran. Run `.sci/sci verify` again." % tid)
        st["violations"] = viol
        if t:
            if ok:
                skipped = [x[0] for x in not_run]
                t.update({"verified_tree": cur_tree, "verified_fp": fp, "verified_full": not args.quick and not not_run,
                          "verified_at": now_iso(), "verified_sig": sig, "not_run": skipped,
                          "left_out": [x for s in late + [s for s in steps if s["kind"] == "done" and s["label"] in skipped]
                                       for x in [s["tid"]] + [c[0] for c in s["covers"]]]})
                if t["verified_full"]:
                    t["pending"] = None
                lc = t.get("last_check")
                if (not lc or lc.get("tree") != cur_tree or not lc.get("ok")) and "task " + tid not in skipped:
                    record_attempt(store, t, True, cur_tree, None)
            else:
                t["verified_tree"] = None
                run = results[-1][4] if results else None
                lines += record_attempt(store, t, False, cur_tree, run if run and run.empty else None) \
                    if not viol and not edited else []
                if results and not results[-1][1] and not viol and not edited:
                    lines += set_pending(store, t, results[-1][0], cur_tree)
                    t["last_check"]["by_verify"] = True
        st["last_verify"] = {"t": now_iso(), "ok": ok, "task": tid, "quick": bool(args.quick or not_run), "tree": cur_tree,
                             "fp": fp, "sig": sig, "no_tests": any(x[0]["kind"] == "suite" and x[4].empty for x in results)}
        if ok and not args.quick and not not_run:  # it ran every task's check, so it makes up for those that had none
            for d in unproven(st):
                if d["id"] not in (t["left_out"] if t else []):
                    d["verified_full"] = True
                    d.pop("unverified", None)
        elif not ok and not edited and (results and not results[-1][1] or built is not None and not built.ok):
            bad = results[-1][0] if results else {"label": "build", "kind": "build", "cmd": build}
            only = narrow_suite(bad["cmd"], bad.get("new") or [], tree_entries(repo, cur_tree)) if bad["kind"] == "suite" else None
            st["last_verify"]["failed"] = {"label": bad["label"], "kind": bad["kind"], "name": bad.get("name"),
                                           "cmd": only if only and len(only) <= 140 else bad["cmd"]}
            if unproven(st) and bad["kind"] != "task":
                lines.append("note: %s got committed without a full verify, so this failure may come from there: `git log` shows "
                             "the commits." % ids(unproven(st)))
        store.log("VERIFY", task=tid, msg="FAIL" if not ok else "NOT COMPLETE" if not_run else "PASS", quick=bool(args.quick),
                  reused=len([s for s in steps if s["cached"]]), later=[s["tid"] for s in late],
                  covered=[c[0] for s in steps for c in s["covers"]], secs=round(time.time() - t0, 1))
        warn = scope_warnings(store, t, cur_tree) if t else []
        store.save(cur_tree)
    out(lines)
    for w in warn:
        print("WARNING: " + w)
    if big:
        print("note: large untracked files are not tracked by sci snapshots: " +
              ", ".join("%s (%.1f MB)" % (p, s / 1e6) for p, s in big[:4]))
    if ok and not_run:
        print("VERIFY NOT COMPLETE: what ran has passed. Not run: %s." % ", ".join("%s (%s)" % x for x in not_run))
    else:
        print("VERIFY %s%s" % ("PASS" if ok else "FAIL", " (quick: earlier tasks, goldens and regression suite skipped)"
                               if args.quick else ""))
    if t and t.get("stop"):
        print(STOP_BANNER)
    if not getattr(args, "inside_done", False):
        footer(store)
    return 0 if ok else 1


DEBUG_RE = re.compile(r"\bbreakpoint\(\)|\bpdb\.set_trace\(|\bipdb\.set_trace\(|^\s*import\s+i?pdb\b|"
                      r"\bdebugger;|\bbinding\.pry\b")
PRINT_RE = re.compile(r"^\s*(?:print\(|console\.log\(|println!\(|fmt\.Print|std::cout|write\s*\(\s*\*\s*,\s*\*\s*\)|"
                      r"print\s*\*\s*,)")


SECRET_RE = re.compile(
    r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----|\b(?:sk-(?=[\w-]*\d)(?=[\w-]*[A-Z])[\w-]{24,}|[a-z]{2,4}_sk_\w{16,}|"
    r"gh[pousr]_\w{30,}|github_pat_\w{40,}|glpat-[\w-]{20,}|xox[abprs]-[\w-]{20,}|(?:AKIA|ASIA)[0-9A-Z]{16}|"
    r"AIza[\w-]{35}|hf_[A-Za-z]{30,}|npm_\w{36}|[sr]k_live_\w{20,})")
NOT_SECRET_RE = re.compile(r"(?i)example|dummy|fake|placeholder|redacted|x{4}|0{6}|1234567|abcdefg")


# A line that says itself that something is missing. Agents write such lines, move on, and the human finds the gap. A
# bare `raise NotImplementedError` does not count: it is how abstract methods look.
GAP_RE = re.compile(
    r"\btodo!\(|\bunimplemented!\(|"
    r"\bNotImplementedError\(\s*[rf]*[\"'](?!.*(?i:subclass|overrid|abstract|must implement|derived))|"
    r"(?i:\b(?:not|never|isn't|aren't) (?:yet )?(?:been )?(?:implemented|ported)\b|\bnot (?:yet supported|supported yet)\b)|"
    r"(?://|#|/\*|<!--|\*)\s*(?:TODO|FIXME)\b|(?://|#|/\*)\s*(?i:placeholder|stub|dummy)\b|"
    r"(?://|#|\*).*(?i:\bfor now\b|\bin (?:a|the) (?:real|full|production) (?:implementation|version|system|app)\b|"
    r"\bsimplified (?:version|implementation)\b)")
VENDORED_RE = re.compile(r"(?:^|/)(?:\.?vendor(?:ed)?|third[_-]?party|node_modules)/")


def open_gaps(repo, st):
    """The recorded lines that say something is missing and are still in the code."""
    texts = {}
    for g in st.get("gaps") or []:
        if g["p"] not in texts:
            texts[g["p"]] = set(ln.strip() for ln in (read_text(repo.root / g["p"]) or "").splitlines())
    return [g for g in st.get("gaps") or [] if g["text"] in texts[g["p"]]]


def gap_lines(gaps, n=6):
    return ["  %s: %s" % (g["p"], trunc(g["text"], 140)) for g in gaps[:n]] + (
        ["  ... %d more (`.sci/sci report`)" % (len(gaps) - n)] if len(gaps) > n else [])


def secrets_in(text):
    """The key-like strings in `text`: by the formats of providers, so an ordinary identifier is none."""
    return [m.group(0) for m in SECRET_RE.finditer(text or "") if not NOT_SECRET_RE.search(m.group(0))]


IMPORT_LINE_RE = re.compile(r"^\s*(?:from|import|export|use|(?:pub(?:\([^)]*\))? )?mod|using|source|#\s*include)\b|"
                            r"\b(?:require|import)\s*\(")


def not_in_git(lines, kept_out, tracked):
    """The untracked files that the new code names: a data file by its name, a module in an import. They stay out of the
    commit, so the code works here and nowhere else."""
    names, mods = set(), set()
    for ln in lines:
        names.update(re.findall(r"[\w@+][\w.@+-]*", ln))
        if IMPORT_LINE_RE.search(ln):
            mods.update(re.findall(r"\w+", ln))
    have, named = set(p.rsplit("/", 1)[-1] for p in tracked), []
    for p in kept_out:
        base = p.rsplit("/", 1)[-1]
        stem = base.rpartition(".")[0]
        if stem and base not in have and (base in names or stem in mods and SRC_EXT_RE.search(base)):
            named.append(p)
    return named


def take_large(store, t, big, args):
    """New files above snapshot_max_kb are in no snapshot, so the commit would lack them. Once staged they are in both: that
    happens to those that `--add` names. About others of the task `done` asks, before its verify. Whether any got staged."""
    repo, cfg = store.repo, store.cfg
    named, old = [norm_rel(repo.root, a) for a in args.add or []], set(t.get("preexisting_untracked") or [])
    ask = [(p, "%s (%.1f MB)" % (p, n / 1e6)) for p, n in big if p not in old and p not in named
           and not LEFTOVER_RE.search(p) and (match_any(p, t["scope"]) or is_test(p, cfg))]
    if ask:
        done = ".sci/sci done" + (" -m " + json.dumps(args.message, ensure_ascii=False) if args.message else "")
        refuse("The commit would lack %s: sci leaves new files above %d KB out." % (
            few([x[1] for x in ask]), int(cfg.get("snapshot_max_kb", 512))),
               "Does the project need it? `%s --add %s`. Did a program write it? Put it in .gitignore, then `%s`."
               % (done, " --add ".join(shlex.quote(x[0]) for x in ask[:6]), done))
    take = [p for p, _ in big if p in named]
    if take:
        git(repo.root, ["--literal-pathspecs", "add", "--"] + take)
    return bool(take)


def ready_to_commit(args):
    """Run what `done` still needs, the lock and the verify, instead of naming the commands: an agent that lost its
    context does not know which of them it had done. None when the task can be committed, else the exit code.
    With --unverified the verify gets RUSH_SECS; a short one is over by then, and the task is verified like any other."""
    if args.unverified is not None and len(args.unverified.strip()) < 10:
        refuse("--unverified needs the reason; the human reads it.",
               ".sci/sci done -m \"...\" --unverified \"<why there is no time for the full verify>\"")
    store = load_store()
    with locked(store) as (st, cfg):
        t = require_active(st)
        lines = []
        tree, big = snapshot(store.repo, cfg)
        if big and cfg.get("commit", True) and not args.no_commit and take_large(store, t, big, args):
            tree = snapshot(store.repo, cfg)[0]
        ready = t.get("verified_full") and verified_changes_since(store, t, tree) is not None
        p = t.get("pending")
        if args.unverified and not ready and p and p.get("passed_tree") != tree:
            refuse("%s is not just unverified: the %s failed the last time it ran, and nothing shows that this is fixed."
                   % (t["id"], p["label"]), "Fix it, then `.sci/sci check`, which reruns what failed. No time for that? Leave "
                   "%s active and write down what is missing: `.sci/sci now \"<what still fails>\"`." % t["id"])
        if not is_locked(t) and not args.no_lock:
            lines = lock_tests(store, t)
            store.save()
    out(lines)
    if ready:
        return None
    rc = cmd_verify(argparse.Namespace(quick=False, fresh=False, inside_done=True, limit=args.unverified and RUSH_SECS))
    if rc:
        print("NOT COMMITTED: %s is not done until its verify passes." % t["id"])
        footer(load_store())
    return rc or None


def git_commit(repo, args, paths):
    return git(repo.root, ["--literal-pathspecs", "commit", "-q"] + args + ["--"] + paths, check=False, timeout=900)


def after_hooks(store, t, tree, paths):
    """What the project's commit hooks made of `paths`, which `done` has just committed from snapshot `tree`. Returns (the
    files that now differ from the commit, whether the verify still holds, notes to print)."""
    repo = store.repo

    def differ(*a):
        return [x for x in git(repo.root, ["--literal-pathspecs", "diff", "--name-only", "-z"] + list(a) + ["--"] + paths,
                               check=False).stdout.split("\0") if x]
    left, made = differ("HEAD"), differ(tree, "HEAD")
    if not left and not made:
        return [], True, []
    names = few(sorted(set(left + made)))
    same = verified_changes_since(store, t, snapshot(repo, store.cfg)[0]) is not None
    if left and same:  # a formatter that does not add its changes: they belong to the commit that sci has just made
        git_commit(repo, ["--amend", "--no-edit"], left)
        left = differ("HEAD")
    # A hook gets a copy of the index. Without this the real one keeps the text from before the hook, and the next plain
    # `git commit` brings that back.
    for chunk in chunked(differ("--cached", "HEAD"), 200):
        git(repo.root, ["--literal-pathspecs", "reset", "-q", "HEAD", "--"] + chunk, check=False)
    if left:
        return left, False, ["Hooks changed files after commit: %s. Run .sci/sci verify." % ", ".join(left)]
    return [], same, ["A commit hook changed %s." % (
        "the layout of %s; the verification still holds" % names if same else
        "the code of %s after the verify; the next verify tests it as it is now" % names)]


def cmd_done(args):
    rc = ready_to_commit(args)
    if rc:
        return rc
    store = load_store()
    repo, begun = store.repo, []
    with locked(store) as (st, cfg):
        t = require_active(st)
        cur_tree, big = snapshot(repo, cfg)
        doc_only = verified_changes_since(store, t, cur_tree)
        if doc_only is None:
            refuse("%s is not verified on the current files." % t["id"],
                   "Run `.sci/sci verify` (it must PASS on exactly these files), then `.sci/sci done -m \"...\"`.")
        not_run = [] if t.get("verified_full") else (t.get("not_run") or []) if args.unverified else None
        if not_run is None:
            refuse("Only a part of the verify ran.", "Run the full `.sci/sci verify` first.")
        own_ran = "task " + t["id"] not in not_run
        if not own_ran and not (t.get("last_check") or {"ok": True})["ok"]:
            refuse("%s's own check failed the last time it ran to its end, and it did not finish now: nothing shows that %s "
                   "works." % (t["id"], t["id"]), "Run `.sci/sci check` to its end. No time for that? Leave %s active and write "
                   "down what is missing: `.sci/sci now \"<what is left to do>\"`." % t["id"])
        if not is_locked(t) and not args.no_lock:
            refuse("Nothing is locked for %s, so its acceptance could change silently." % t["id"],
                   "Run `.sci/sci lock` (it also handles tasks with nothing to lock), then `.sci/sci verify` again.")
        changes = tree_changes(repo, t["start_tree"], cur_tree)
        tracked = tracked_set(repo)
        pre_untracked = set(t.get("preexisting_untracked") or [])
        added_list = [norm_rel(repo.root, a) for a in args.add or []]
        # Untracked files to commit: new ones, and ones that existed before but are in the task's scope.
        new_untracked = [p for s, p in changes if s != "D" and p not in tracked and (
            (s == "A" and p not in pre_untracked and (is_test(p, cfg) or not LEFTOVER_RE.search(p)))
            or match_any(p, t["scope"]) or p in added_list)]
        untracked = untracked_list(repo, cfg)
        for a in added_list[:]:  # also a file that is as it was when the task began
            more = [p for p in untracked if p == a or p.startswith(a + "/")]
            if not more and a not in tracked:
                refuse("`--add %s`: there is no such untracked file." % a, "Is the path right? If git ignores the file and the "
                       "project needs it: `git add -f %s`, then `.sci/sci done` without this --add." % paths_arg([a]))
            added_list += more
            new_untracked += [p for p in more if p not in new_untracked]
        junk = [p for p in new_untracked if not (match_any(p, t["scope"]) or is_test(p, cfg) or p in added_list
                                                 or COMPANION_RE.search(p))]
        if junk:
            refuse("Untracked files created during %s are not in its scope: %s" % (t["id"], ", ".join(junk[:10])),
                   "Needed? `.sci/sci task scope %s`, then `.sci/sci done`. Not needed? Delete them; scratch work belongs in "
                   ".sci/scratch/." % paths_arg(junk))
        added = set(p for s, p in changes if s == "A")
        outside = [p for p in out_of_scope(store, t, [p for _, p in changes]) if p not in added_list
                   and (p in added or not is_doc(p, cfg))]
        if outside and not args.allow_outside:
            wrote = len(check_wrote(t, outside)) == len(outside)
            refuse("Changes outside %s's scope: %s%s" % (t["id"], ", ".join(outside[:10]),
                                                         ", changed while a check ran." if wrote else ""),
                   WROTE_FIX % {"f": paths_arg(outside)} + " Then `.sci/sci done`." if wrote else
                   "Your mistake? `.sci/sci restore --paths %s`, then `.sci/sci done`. Needed, or not your edit? `.sci/sci done "
                   "-m \"...\" --allow-outside \"<why>\"` commits them too, and the human reads why." % paths_arg(outside))
        notes, sig = [], gate_sig(st, cfg)
        if doc_only:
            notes.append("Only documentation, comments or layout changed since verify (%s); the verification "
                         "still holds."
                         % ", ".join(doc_only[:5]))
        dbg, prints, keys, gaps, old_tests, new_lines = [], [], [], [], {}, []
        for s, p in changes:
            if s == "D":
                continue
            own = not is_test(p, cfg) and not is_doc(p, cfg) and not VENDORED_RE.search(p)
            before = None
            for h in parse_hunks(tree_diff_text(repo, t["start_tree"], cur_tree, p)):
                if h["rem"] and is_test(p, cfg):
                    old_tests[p] = old_tests.get(p, 0) + len(h["rem"])
                new_lines += h["add"] if not is_doc(p, cfg) else []
                for ln in h["add"]:
                    if DEBUG_RE.search(ln):
                        dbg.append("%s: %s" % (p, trunc(ln.strip(), 80)))
                    elif PRINT_RE.search(ln) and not is_test(p, cfg):
                        prints.append(p)
                    keys += ["%s (%s...)" % (p, k[:7]) for k in secrets_in(ln)]
                    if own and GAP_RE.search(ln):
                        if before is None:
                            before = set(x.strip() for x in (blob_text(repo, t["start_tree"], p) or "").splitlines())
                        if ln.strip() not in before:  # not just moved
                            gaps.append({"p": p, "text": ln.strip()[:400], "task": t["id"]})
        if dbg:
            refuse("Debugger statements left in the change: " + "; ".join(dbg[:5]), "Remove them, then .sci/sci done.")
        if keys and not args.allow_secret:
            refuse("This looks like a key or password: %s. A commit keeps it in the history for good."
                   % ", ".join(sorted(set(keys))[:4]),
                   "Read it from an environment variable or an ignored file instead, then .sci/sci done. If it is no real "
                   "secret: .sci/sci done --allow-secret \"<why>\"")
        if keys:
            add_review(st, t["id"], "secret", "%s: %s" % (", ".join(sorted(set(keys))[:4]), args.allow_secret))
        if args.allow_outside and outside:
            add_review(st, t["id"], "outside-scope", "%s: %s" % (", ".join(outside), args.allow_outside))
        if args.no_lock and not is_locked(t):
            add_review(st, t["id"], "no-lock", args.no_lock)
        commit, left, same = None, [], True
        # A file that is gone from the snapshot but still there was only ignored during the task.
        paths = sorted(set(p for s, p in changes if s != "D" or not os.path.lexists(str(repo.root / p))) | set(new_untracked))
        if paths and cfg.get("commit", True) and not args.no_commit:
            only_here = not_in_git(new_lines, [p for p in untracked if p not in new_untracked], tracked)
            if only_here:
                notes.append("The new code names %s, which git does not have, so it works only here. Needed? `git add %s`, then "
                             "`git commit -m \"Add %s\"`." % (few(only_here), paths_arg(only_here), few(only_here)))
            for chunk in chunked(new_untracked, 200):
                git(repo.root, ["--literal-pathspecs", "add", "--"] + chunk)
            to_commit = set(git(repo.root, ["--literal-pathspecs", "diff", "--name-only", "-z", "HEAD", "--"] + paths,
                                check=False)
                            .stdout.split("\0")) - {""} if head_sha(repo) else set(paths)
            to_commit |= set(new_untracked)
            to_commit = sorted(p for p in paths if p in to_commit)
            pre_dirty = [p for p in to_commit if p in set(t.get("preexisting_dirty") or [])]
            if pre_dirty:
                notes.append("Committed files that already had uncommitted edits before the task: " + ", ".join(pre_dirty))
                add_review(st, t["id"], "earlier-edits", "%s had uncommitted edits before %s began; its commit has them too"
                           % (few(pre_dirty), t["id"]))
            if to_commit:
                msg = (args.message or t["title"]).strip()
                if "[%s]" % t["id"] not in msg:
                    msg += " [%s]" % t["id"]
                body = ["", "Task %s: %s" % (t["id"], t["title"]), "Verified: %s" % t["verify"]]
                n_reg = len([d for d in st["tasks"] if d["status"] == "done" and d.get("verify")])
                body.append("Regression: %d earlier task checks%s, %d goldens%s" % (
                    n_reg, " (%s later)" % ", ".join(t["left_out"]) if t.get("left_out") else "", len(st["goldens"]),
                    ", regression suite" if cfg.get("regress_cmd") else ""))
                if not_run:
                    body[2:] = ["Not verified yet: " + args.unverified.strip()] + (
                        ["Its own check passed: " + t["verify"]] if own_ran else []) + ["Not run: " + ", ".join(not_run)]
                revs = [r for r in st["review"] if r.get("task") == t["id"]]
                if revs:
                    body.append("Needs review: " + "; ".join("%s: %s" % (r["kind"], trunc(r["msg"], 120)) for r in revs))
                p = git_commit(repo, ["-m", msg + "\n" + "\n".join(body)], to_commit)
                if p.returncode != 0:
                    # The pre-commit framework formats the files and stops the commit, so that a human can look at them.
                    tidy = snapshot(repo, cfg)[0]
                    if tidy != cur_tree and verified_changes_since(store, t, tidy) is not None:
                        p = git_commit(repo, ["-m", msg + "\n" + "\n".join(body)], to_commit)
                if p.returncode != 0:
                    for chunk in chunked(new_untracked, 200):  # leave the user's index as it was
                        git(repo.root, ["--literal-pathspecs", "rm", "-q", "--cached", "--ignore-unmatch", "--"] + chunk,
                            check=False)
                    if re.search(r"(?i)tell me who you are|empty ident name|unable to auto-detect email", p.stdout + p.stderr):
                        refuse("git does not know whose commits these are (no user.name or user.email here).",
                               "Ask the human which name and e-mail to use, then: git config user.name \"<name>\" && git "
                               "config user.email \"<e-mail>\" && .sci/sci done")
                    refuse("git commit failed (pre-commit hook?):\n" + trunc((p.stdout + p.stderr)[-1500:], 1500),
                           "Fix what the hook reports, then `.sci/sci done` again: it runs the verify when code changed.")
                left, same, by_hook = after_hooks(store, t, cur_tree, to_commit)
                commit = head_sha(repo)
                notes += by_hook
            else:
                commit = head_sha(repo)
                notes.append("Changes were already committed; recorded HEAD.")
        elif paths:
            pp = save_attempt_patch(repo, t, t["start_tree"], cur_tree, "done")
            if pp:
                dst = repo.dir / "patches" / ("%s.patch" % t["id"])
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(pp), str(dst))
                notes.append("Not committed (commit disabled). Patch: %s" % repo.rel(dst))
        left_failing, b = t.pop("known_left", None), st.get("baseline") or {}
        pass_now = sorted(set(b.get("failures") or []) - set(left_failing[0])) if left_failing else []
        if pass_now:
            b["failures"], b["failed_n"] = left_failing
            atomic_write(repo.dir / "baseline.txt", "\n".join(b["failures"]) + ("\n" if b["failures"] else ""))
            notes.append("These failed before the work began and pass now, so from here on a failure counts: "
                         + ", ".join(pass_now[:6]) + (" ..." if len(pass_now) > 6 else ""))
        # Tests unlocked in this task are guarded again from their final version on; the review item says why.
        was = set(t.get("was_locked") or [])
        for p in t.get("unlocked") or []:
            cur = file_sha(repo.root / p)
            st["acks"].pop(p, None)
            if p in was and p not in st["protected"] and p not in st["protected_regions"]:
                # This task locked it, then unlocked it to change it: it guards later tasks like its other tests.
                if has_inline_tests(p) and not is_test(p, cfg):
                    st["protected_regions"][p] = {"sha": "", "task": t["id"]}
                else:
                    st["protected"][p] = {"sha": "", "task": t["id"]}
            if p in st["protected"]:
                if cur:
                    st["protected"][p] = {"sha": cur, "task": t["id"]}
                    store_protected_copy(repo, repo.root / p, cur)
                else:
                    del st["protected"][p]
            if p in st["protected_regions"]:
                region = test_region_text(p, read_text(repo.root / p))
                if region:
                    st["protected_regions"][p] = {"sha": sha256_text(region), "task": t["id"]}
                    store_protected_text(repo, region)
                else:
                    del st["protected_regions"][p]
        # Locked files and test files created by this task guard every later task.
        guarded = sorted(set(t.get("locked") or {}) | set(p for s, p in changes if s == "A" and is_test(p, cfg)))
        protected_now = []
        for p in guarded:
            cur = file_sha(repo.root / p)
            if cur:
                st["protected"][p] = {"sha": cur, "task": t["id"]}
                store_protected_copy(repo, repo.root / p, cur)
                protected_now.append(p)
        # Tests inside source files (Rust) that this task locked or wrote guard every later task too.
        for p in sorted(set(t.get("locked_regions") or {}) | set(
                p for s, p in changes if s != "D" and has_inline_tests(p) and not is_test(p, cfg))):
            region = test_region_text(p, read_text(repo.root / p))
            old = test_region_text(p, blob_text(repo, t["start_tree"], p)) if p not in t.get("locked_regions", {}) else None
            if region and region != old:
                st["protected_regions"][p] = {"sha": sha256_text(region), "task": t["id"]}
                store_protected_text(repo, region)
                protected_now.append(p + " (tests)")
        t.update({"status": "done", "done_at": now_iso(), "commit": commit, "done_tree": cur_tree, "deferred": 0,
                  "files": [p for p in paths if not is_doc(p, cfg)][:2000], "old_tests": old_tests})
        if not_run:
            t["unverified"] = {"why": args.unverified.strip(), "not_run": not_run, "t": now_iso()}
        for x in t.get("left_out") or []:
            d = find_task(st, x)
            if d:
                d["deferred"] = int(d.get("deferred") or 0) + 1
        keep_ran(st.setdefault("ran", {}), t.pop("ran", None) or {})
        t["preexisting_untracked"] = []  # only needed while the task is active, and long in some repositories
        final = (all(x["status"] == "done" for x in st["tasks"]) and t.get("verified_full") and not t.get("left_out")
                 and t.get("verified_sig") == sig and same)
        if final:
            # The last task's full verify ran every task's check, the goldens and the suite on these files: it is
            # the final verify, and running it again would only reuse every step.
            st["last_verify"] = {"t": now_iso(), "ok": True, "task": None, "quick": False, "tree": cur_tree,
                                 "fp": code_fp(store, cur_tree), "sig": gate_sig(st, cfg), "by_done": t["id"],
                                 "no_tests": (st.get("last_verify") or {}).get("no_tests")}
        notes += suite_hint(store, paths) + scratch_hint(store)
        st["gaps"] = open_gaps(repo, st) + gaps
        for p, why in sorted(_KEPT_OUT.items()):
            said = "%s %s. sci keeps it out of its snapshots and commits" % (p, why)
            if all(x["msg"] != said for x in st["review"] + (st.get("review_seen") or [])):
                add_review(st, None, "secret", said)
                notes.append(said + ".")
        st["active"] = None
        st["violations"] = []
        drop_refs(repo, t["id"])
        if st.get("now") and st["now"].get("task") == t["id"]:
            st["now"] = None
        store.log("DONE", task=t["id"], msg=args.message or t["title"], commit=commit, files=paths, not_run=not_run)
        nxt = next_eligible(st) if not left else None
        if nxt:  # work done between two tasks belongs to none: nothing checks it and no commit has it
            begun = ["Started the next task:"] + begin_task(store, nxt)
        store.save()
    print("DONE %s: %s%s%s" % (t["id"], t["title"], (" | commit %s" % commit[:10]) if commit else "",
                              " | NOT VERIFIED until a full verify passes" if not_run else ""))
    print("  files: " + (", ".join(paths[:12]) + (" ..." if len(paths) > 12 else "") if paths else "(no changes)"))
    if protected_now:
        print("  protected tests (later tasks must not change them): " + ", ".join(protected_now[:8]) +
              (" ..." if len(protected_now) > 8 else ""))
    if prints:
        print("  note: added print/console output in %s; keep only if intended." % ", ".join(sorted(set(prints))[:5]))
    for n in notes:
        print("  note: " + n)
    if big:
        print("  note: large untracked files remain: " + ", ".join(p for p, _ in big[:5]))
    if gaps:
        print("UNFINISHED? The new code says itself that something is missing. If the human asked for it, add a task for it "
              "now (`.sci/sci task add`), before it is forgotten:")
        out(gap_lines(gaps))
    out(begun)
    if not left:
        out(request_lines(repo, store.st))
    footer(store)
    return 0


def locked_targets(st, t):
    """{path: sha} that must hold exactly their locked content: active locks plus protected files."""
    m = {p: info["sha"] for p, info in (st.get("protected") or {}).items()}
    if t:
        m.update(t.get("locked") or {})
        for p in t.get("unlocked") or []:
            m.pop(p, None)
    return m


def tried_lines(st, t):
    """What a fresh start must not repeat: the causes already ruled out, and how each attempt ended."""
    L = ["  %s was tested and is false: %s (%s)" % (h["id"], trunc(h["text"], 110), trunc(h.get("evidence", ""), 90))
         for h in hyps_for(st, t["id"], "refuted")[-5:]]
    L += ["  %s is confirmed: %s" % (h["id"], trunc(h["text"], 140)) for h in hyps_for(st, t["id"], "confirmed")[-3:]]
    fails = t.get("failed_with") or []
    if fails:
        L.append("  The attempts so far ended with: " + " | ".join(trunc(x, 120) for x in fails[-4:]))
    return ["What is known from the attempts so far (do not repeat them):"] + L if L else []


def restore_guarded(store, paths):
    """`restore --paths` with no active task, for a final verify that finds a test changed which a finished task locked: the
    locked content goes back. Returns the lines to print."""
    repo, st, now = store.repo, store.st, snapshot(store.repo, store.cfg)[0]
    paths, back, lines = [norm_rel(repo.root, p) for p in paths or []], [], []
    for p in paths:
        whole, part = st["protected"].get(p), st["protected_regions"].get(p)
        copy = protected_copy_path(repo, (whole or part)["sha"]) if whole or part else None
        if not copy or not copy.exists():
            continue
        if whole:
            (repo.root / p).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(str(copy), str(repo.root / p))
        else:
            new = splice_regions(p, read_text(repo.root / p) or "", read_text(copy) or "")
            if new is None:
                continue
            with open(str(repo.root / p), "w", encoding="utf-8", newline="") as f:
                f.write(new)
        back.append(p)
    if not back:
        refuse("No active task, and no locked test of a finished task to put back%s." % (": " + few(paths) if paths else ""),
               "Undo it with git, or start a task: `.sci/sci task start`.")
    patch = save_attempt_patch(repo, {"id": "final"}, snapshot(repo, store.cfg)[0], now, "attempt%d" % int(time.time()))
    st["violations"] = []
    store.log("RESTORE", msg="locked tests", locked=back)
    lines.append("Restored locked content: " + few(back))
    if patch:
        lines.append("Your previous version is saved: %s (re-apply: git apply %s)" % (repo.rel(patch), repo.rel(patch)))
    return lines


def cmd_restore(args):
    store = load_store()
    repo = store.repo
    with locked(store) as (st, cfg):
        t = active_task(st)
        if t is None:
            out(restore_guarded(store, args.paths))
            store.save()
            footer(store)
            return 0
        to = args.to or ("green" if t.get("last_green_tree") else "start")
        target = t.get("last_green_tree") if to == "green" else t.get("start_tree")
        if to == "green" and not target:
            print("No green state yet for %s; restoring to the task start." % t["id"])
            to, target = "start", t.get("start_tree")
        if not target:
            refuse("No restore point recorded for %s." % t["id"])
        cur_tree, big = snapshot(repo, cfg)
        paths = [norm_rel(repo.root, p) for p in args.paths] if args.paths else None
        locks = locked_targets(st, t)
        # Locked/protected files always go back to their exact locked content.
        lock_fix = [p for p in (paths if paths is not None else sorted(locks))
                    if p in locks and file_sha(repo.root / p) != locks[p]]
        region_fix, whole = {}, []
        if paths is not None:
            rlocks = {q: info["sha"] for q, info in (st.get("protected_regions") or {}).items()}
            rlocks.update(t.get("locked_regions") or {})
            for p in paths:
                if p in rlocks and p not in (t.get("unlocked") or []):
                    text, want = read_text(repo.root / p), read_text(protected_copy_path(repo, rlocks[p]))
                    if text is not None and want is not None and sha256_text(test_region_text(p, text)) != rlocks[p]:
                        new = splice_regions(p, text, want)
                        if new is not None:
                            region_fix[p] = new
                        else:
                            whole.append(p)  # a test was added or removed: only the whole file can go back
        other = [p for p in paths if p not in locks and p not in region_fix] if paths is not None else None
        changes, foreign = [], []
        if other is None or other:
            changes = [(s_, p) for s_, p in tree_changes(repo, target, cur_tree, other and [":(literal)" + p for p in other])
                       if p not in locks]
        if paths is None and not args.all:  # edits outside the task can be the human's, made while the agent worked
            foreign = not_of_task(store, t, [p for _, p in changes])
            changes = [(s_, p) for s_, p in changes if p not in foreign]
        far, since = [], []
        if other and to == "green":
            since = [(s_, p) for s_, p in tree_changes(repo, t["start_tree"], cur_tree, [":(literal)" + p for p in other])
                     if p not in locks]
        if since and not args.to:
            # A file outside the scope, named on purpose: the last PASS may already hold the edit, so back to the start.
            out_there = not_of_task(store, t, sorted(set(p for _, p in changes + since)))
            far = [(s_, p) for s_, p in since if p in out_there]
            changes = [(s_, p) for s_, p in changes if p not in out_there]
        where = "the last PASS" if to == "green" else "the start"
        if not changes and not far and not lock_fix and not region_fix:
            print("Nothing to restore: files already match %s of %s%s." % (where, t["id"], " for those paths" if paths else ""))
            if since:
                print("To undo all that %s changed in them: .sci/sci restore --to start --paths %s"
                      % (t["id"], paths_arg([p for _, p in since])))
            if foreign:
                print("Changed outside this task's scope, and left alone: %s. Undo them too: .sci/sci restore --all"
                      % ", ".join(foreign[:8]))
            if to == "start" and not paths and (t.get("strikes") or t.get("stop")):
                t.update({"strikes": 0, "stop": None, "resets": int(t.get("resets") or 0) + 1})
                if t.get("last_check"):
                    t["last_check"]["tree"] = cur_tree  # as after a restore: the confirming check is no attempt
                store.save()
                print("Strikes reset: this is a fresh start. Write down the new approach before coding: "
                      ".sci/sci note \"<approach and why the last one failed>\" --kind decision")
            footer(store)
            return 0
        t["attempts"] = int(t.get("attempts") or 0) + 1
        n = t["attempts"]
        set_ref(repo, "%s/attempt-%d" % (t["id"], n), cur_tree, "sci %s attempt %d" % (t["id"], n))
        for tree, part in ((target, changes), (t.get("start_tree"), far)):
            write_files(repo, tree, [p for s_, p in part if s_ != "A"], [p for s_, p in part if s_ == "A"])
        for p, new in sorted(region_fix.items()):
            with open(str(repo.root / p), "w", encoding="utf-8", newline="") as f:
                f.write(new)
        unrecoverable = []
        for p in lock_fix:
            src = protected_copy_path(repo, locks[p])
            if src.exists():
                (repo.root / p).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(str(src), str(repo.root / p))
            else:
                unrecoverable.append(p)
        st["violations"] = []
        t["verified_tree"] = None
        after = snapshot(repo, cfg)[0]
        patch = save_attempt_patch(repo, t, after, cur_tree, "attempt%d" % n)  # just what was undone, so it applies again
        if t.get("last_check"):
            # Restoring is not a fix attempt: the check that confirms the restored files compares with them.
            t["last_check"].update(tree=after, restored=True)
        fresh = to == "start" and not paths and (t.get("strikes") or t.get("stop"))
        if fresh:  # back to the start: a new approach, so strikes count from zero (stop_cycles stays)
            t.update({"strikes": 0, "stop": None, "resets": int(t.get("resets") or 0) + 1})
        store.log("RESTORE", task=t["id"], msg=to, files=len(changes), locked=lock_fix, attempt=n)
        store.save()
    for part, text in ((changes, where + " of"), (far, "how they were before")):
        names = [p for s_, p in part if s_ != "A"] + ["%s (removed)" % p for s_, p in part if s_ == "A"]
        if names:
            print("Restored %d file(s) to %s %s: %s" % (
                len(names), text, t["id"], ", ".join(names[:12]) + (" ..." if len(names) > 12 else "")))
    if foreign:
        print("Left alone, because %s outside this task's scope: %s. Yours too? .sci/sci restore --all"
              % ("they are" if len(foreign) > 1 else "it is", ", ".join(foreign[:8]) + (", ..." if len(foreign) > 8 else "")))
    fixed = [p for p in lock_fix if p not in unrecoverable]
    if fixed:
        print("Restored locked content: %s" % ", ".join(fixed))
    if region_fix:
        print("Restored the locked tests in %s; the code around them is unchanged." % ", ".join(sorted(region_fix)))
    if unrecoverable:
        print("WARNING: no saved locked copy for %s; restore it by hand from git." % ", ".join(unrecoverable))
    if whole and changes:
        print("WARNING: the tests in %s no longer line up with the locked ones (a test was added or removed), so the "
              "whole file was restored, code included. Your version is in %s: copy your code changes back from it, "
              "and leave the tests as they are now." % (", ".join(whole), repo.rel(patch) if patch else "the patch"))
    if patch:
        print("Your previous version is saved: %s (re-apply: git apply %s)" % (repo.rel(patch), repo.rel(patch)))
    else:
        print("Your previous version is saved in git: refs/sci/%s/attempt-%d" % (t["id"], n))
    if to == "start" and not paths:
        out(tried_lines(st, t))
    if fresh:
        print("Strikes reset: this is a fresh start. Write down the new approach before coding: "
              ".sci/sci note \"<approach and why the last one failed>\" --kind decision")
    print("Next: run `.sci/sci check` to confirm the state, then try a different approach.")
    footer(store)
    return 0


def cmd_run(args):
    store = load_store()
    repo, st, cfg = store.repo, store.st, store.cfg
    t = active_task(st)
    tid = t["id"] if t else None
    cmd = " ".join(args.command).strip()
    if not cmd:
        refuse("Nothing to run.", '.sci/sci run "python3 .sci/scratch/probe.py"')
    extra = [str(repo.root)] + ([str(repo.root / "src")] if (repo.root / "src").is_dir() else [])
    old = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = os.pathsep.join(extra + ([old] if old else []))
    try:
        job_step("run", 1, 1, (st.get("durations") or {}).get("run:" + cmd))
        r = run_cmd(store, cmd, "run", tid, int(args.timeout or cfg["check_timeout"]))
        with state_lock(repo):
            st, cfg = store.load()
            t = find_task(st, tid) if tid else None
            note_result(st, "run:" + cmd, None, r.ok, r.secs)
            st["tried"] = sha256_text("\n".join([cmd, str(r.rc)] + r.lines[1:]))[:16]
            store.log("RUN", task=tid, msg=cmd, run=r.n, rc=r.rc)
            msg = None
            if t and t.get("stop"):
                t["stop"]["runs"] = int(t["stop"].get("runs") or 0) + 1
                msg = maybe_clear_stop(store, t)
            store.save()
    finally:
        if old is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = old
    head = "run %d: exit %d in %.1fs | log %s" % (r.n, r.rc, r.secs, repo.rel(r.log))
    body = [ln.replace(str(repo.root.resolve()) + os.sep, "") for ln in r.lines[1:]]
    while body and not body[-1].strip():
        body.pop()
    n = args.tail or 40
    print(head)
    if len(body) > n:
        print("  ... %d earlier lines (.sci/sci out %d --grep <pattern>)" % (len(body) - n, r.n))
    for ln in body[-n:]:
        print("  | " + trunc(ln, 240))
    print("Cite it as evidence: .sci/sci hyp confirm|refute H<n> \"run %d: <what it showed>\"" % r.n)
    if msg:
        print(msg)
    return 0 if r.ok else 1


def maybe_clear_stop(store, t):
    st = store.st
    if not t or not t.get("stop"):
        return None
    since = t["stop"].get("since_hyp", 0)
    mine = [h for h in st["hyps"] if h.get("task") == t["id"] and int(h["id"][1:]) >= since]
    resolved = [h for h in mine if h["status"] != "open"]
    ran = int(t["stop"].get("runs") or 0) > 0  # evidence must come from an experiment, not just a written verdict
    if len(mine) >= 2 and resolved and ran:
        t["stop"] = None
        t["strikes"] = 0
        t["stop_cycles"] = int(t.get("stop_cycles") or 0) + 1
        store.log("STOP_CLEARED", task=t["id"], msg="hypotheses tested")
        return ("STOP cleared: strikes reset. Fix only what the evidence supports%s." %
                (" (confirmed: %s)" % ", ".join(h["id"] for h in resolved if h["status"] == "confirmed")
                 if any(h["status"] == "confirmed" for h in resolved) else ""))
    need = []
    if len(mine) < 2:
        need.append("%d more hypothesis(es)" % (2 - len(mine)))
    if not ran:
        need.append("an experiment (`.sci/sci run \"<probe>\"`)")
    if not resolved:
        need.append("refute or confirm at least one")
    return "STOP still active: need " + ", ".join(need[:-1]) + (" and " if len(need) > 1 else "") + need[-1] + "."


def cmd_hyp(args):
    store = load_store()
    action = args.action
    rest = args.rest or []
    msg = None
    with locked(store) as (st, _):
        t = active_task(st)
        if action == "add":
            text = " ".join(rest).strip()
            if not text:
                refuse("Empty hypothesis.", '.sci/sci hyp add "<specific, testable cause>" [--test "<cmd>"]')
            hid = "H%d" % st["next_hyp"]
            st["next_hyp"] += 1
            st["hyps"].append({"id": hid, "task": t["id"] if t else None, "text": text, "test": args.test or "",
                               "status": "open", "t": now_iso()})
            store.log("HYP_ADD", task=t["id"] if t else None, msg=text, id=hid)
            print("Added %s: %s" % (hid, text))
            print("Test it with a small experiment (probe/print/script in .sci/scratch), then: .sci/sci hyp refute|confirm %s \"<evidence>\"" % hid)
        elif action in ("refute", "confirm"):
            if not rest:
                refuse("Which hypothesis?", ".sci/sci hyp %s H1 \"<evidence>\"" % action)
            hid = rest[0].upper()
            if not hid.startswith("H"):
                hid = "H" + hid
            ev = " ".join(rest[1:]).strip() or (args.evidence or "")
            if not ev:
                refuse("Evidence is required.", ".sci/sci hyp %s %s \"<what you ran and saw>\"" % (action, hid))
            h = next((x for x in st["hyps"] if x["id"] == hid), None)
            if h is None:
                refuse("No hypothesis %s." % hid, ".sci/sci hyp list")
            stop = t["stop"] if t and t.get("stop") and h.get("task") == t["id"] else None
            if stop and not stop.get("runs") and int(hid[1:]) >= stop.get("since_hyp", 0):
                refuse("No experiment has run since STOP began, so a verdict on %s would be a guess." % hid,
                       "`.sci/sci run \"<probe>\"`, then .sci/sci hyp %s %s \"<what it showed>\". Did you run one without sci? "
                       "Run it again with `.sci/sci run`: its output then stays in the log." % (action, hid))
            if t and h.get("task") and h["task"] != t["id"]:
                mine = [x["id"] for x in st["hyps"] if x.get("task") == t["id"] and x["status"] == "open"]
                refuse("%s belongs to %s, not to the active task %s. Check the ID." % (hid, h["task"], t["id"]),
                       "Open hypotheses of %s: %s" % (t["id"], ", ".join(mine)) if mine else
                       ".sci/sci hyp add \"<cause>\" adds one for %s" % t["id"])
            if h["status"] != "open" and not args.revise:
                refuse("%s is already %s (evidence: %s). Check the ID: .sci/sci hyp list" % (
                    hid, h["status"], trunc(h.get("evidence", ""), 120)),
                       "Only to change the verdict on new evidence: .sci/sci hyp %s %s \"<evidence>\" --revise"
                       % (action, hid))
            if h["status"] != "open":
                h.setdefault("history", []).append({"status": h["status"], "evidence": h.get("evidence", ""),
                                                    "t": h.get("resolved")})
            h["status"] = "refuted" if action == "refute" else "confirmed"
            h["evidence"] = ev
            h["resolved"] = now_iso()
            store.log("HYP_" + action.upper(), task=h.get("task"), msg=ev, id=hid)
            print("%s %s." % (hid, h["status"]))
        elif action == "list":
            hs = st["hyps"] if args.all else [h for h in st["hyps"] if not t or h.get("task") == t["id"]]
            for h in hs:
                print("%s [%s] (%s) %s%s" % (h["id"], h["status"], h.get("task") or "-", h["text"],
                                             (" -- " + h["evidence"]) if h.get("evidence") else ""))
            if not hs:
                print("No hypotheses.")
        else:
            refuse("Unknown hyp action %s." % action, ".sci/sci hyp add|refute|confirm|list")
        if action != "list":
            msg = maybe_clear_stop(store, t)
            store.save()
    if msg:
        print(msg)
    footer(store)
    return 0


def cmd_request(args):
    store = load_store()
    repo, words = store.repo, args.text or []
    if words == ["-"]:
        if sys.stdin is None or sys.stdin.isatty():
            refuse("`request -` reads the message from standard input, and there is none.", SAVE_REQUEST)
        words = [sys.stdin.read()]
    if not words or all(re.match(r"(?i)r\d+$", w) for w in words):
        reqs = [q for q in load_requests(repo) if not words or q["id"] in [w.upper() for w in words]]
        for q in reqs:
            i, text = max(args.start - 1, 0) if words else 0, q["text"]
            end = i + REQUEST_PART
            print("%s [%s%s] %s" % (q["id"], q["last"][:10], ", said %d times" % q["times"] if q["times"] > 1 else "",
                                    text[i:end] if words else digest(text, 400)))
            if words and end < len(text):
                print("[characters %d to %d of %d; go on: .sci/sci request %s --from %d]" % (i + 1, end, len(text), q["id"], end + 1))
        if not reqs:
            print("No such request." if words else "Nothing saved yet. Save each message of the human that asks for "
                  "something: " + SAVE_REQUEST)
        return 0
    if not add_request(repo, " ".join(words), "agent"):
        refuse("This asks for nothing (empty, or a word like \"continue\").",
               "Save the human's request as they wrote it: %s An answer to a question of yours? Save both: `.sci/sci note "
               "\"<question>: <answer>\" --kind decision`." % SAVE_REQUEST)
    with locked(store):
        store.log("REQUEST", msg=trunc(" ".join(words), 200))
        store.save()
    if len(" ".join(words)) > REQUEST_MAX:
        print("note: only its first %d and last %d characters were kept. Is it a file? Then name its path in a request."
              % (REQUEST_MAX * 3 // 4, REQUEST_MAX // 4))
    print("Saved. `.sci/sci resume` shows it from now on, also after a summary.")
    footer(store)
    return 0


def cmd_note(args):
    store = load_store()
    with locked(store) as (st, _):
        t = active_task(st)
        if args.list:
            for n in st["notes"]:
                if not n.get("dropped") or args.all:
                    print("N%s [%s]%s %s" % (n["id"], n["kind"], " (dropped)" if n.get("dropped") else "", n["text"]))
            if not st["notes"]:
                print("No notes.")
            return 0
        if args.drop:
            nid = str(args.drop).upper()
            nid = nid[1:] if nid.startswith("N") else nid
            n = next((x for x in st["notes"] if str(x["id"]).upper() == nid), None)
            if n is None:
                refuse("No note N%s." % nid, ".sci/sci note --list")
            n["dropped"] = now_iso()
            store.log("NOTE_DROP", msg=n["text"], id=nid)
            store.save()
            print("Dropped N%s." % nid)
            return 0
        text = " ".join(args.text or []).strip()
        if not text:
            refuse("Empty note.", '.sci/sci note "<fact worth keeping>" --kind units|code|derivation|decision|env|gotcha|perf')
        kind = (args.kind or "code").lower()
        if kind not in NOTE_KINDS:
            refuse("Unknown kind %s." % kind, "Use one of: " + ", ".join(NOTE_KINDS))
        nid = st["next_note"]
        st["next_note"] += 1
        st["notes"].append({"id": nid, "t": now_iso(), "kind": kind, "task": t["id"] if t else None, "text": text})
        store.log("NOTE", task=t["id"] if t else None, msg=text, kind=kind, id=nid)
        store.save()
    print("Noted N%d [%s]." % (nid, kind))
    footer(store)
    return 0


def cmd_now(args):
    store = load_store()
    text = " ".join(args.text or []).strip()
    if not text:
        refuse("Empty.", '.sci/sci now "<what you are doing and the next command you will run>"')
    with locked(store) as (st, _):
        t = active_task(st)
        st["now"] = {"t": now_iso(), "task": t["id"] if t else None, "text": text}
        store.log("NOW", task=t["id"] if t else None, msg=text)
        store.save()
    footer(store)
    return 0


GOLD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def cmd_golden(args):
    store = load_store()
    repo, st, cfg = store.repo, store.st, store.cfg
    a = args.action
    args.names = ([args.name] if args.name else []) + args.names
    if a == "list":
        if not st["goldens"]:
            print("No goldens. Add one: .sci/sci golden add <name> --cmd \"<command that prints key numbers>\"")
        for name, g in sorted(st["goldens"].items()):
            last = g.get("last") or {}
            print("%s: n=%d rtol=%g atol=%g | last: %s" % (name, g.get("n", 0), g["rtol"], g["atol"],
                                                          ("OK " if last.get("ok") else "FAIL ") + ago(last.get("t"))
                                                          if last else "never"))
        return 0
    if a == "check":
        names = args.names or sorted(st["goldens"])
        if not names:
            print("No goldens defined.")
            return 0
        for name in names:
            if name not in st["goldens"]:
                refuse("No golden %s." % name, ".sci/sci golden list")
        allok, lasts, took = True, {}, {}
        for i, name in enumerate(names, 1):
            job_step("golden " + name, i, len(names), None)
            ok, lines, lasts[name], took[name] = golden_check_one(store, name)
            out(lines)
            allok = allok and ok
        with state_lock(repo):
            st, cfg = store.load()
            t, lv = active_task(st), st.get("last_verify") or {}
            for name, last in lasts.items():
                if name not in st["goldens"]:
                    continue
                st["goldens"][name]["last"] = last
                if not last["ok"]:  # what passed earlier, on the same files, no longer counts
                    note_result(st, golden_key(repo, name), None, False, took[name])
                    if t:
                        t["verified_tree"] = None
                    elif lv:
                        lv.update(ok=False, failed={"label": "golden " + name, "kind": "golden", "name": name,
                                                    "cmd": st["goldens"][name].get("cmd") or ""})
                elif (lv.get("failed") or {}).get("name") == name:
                    del lv["failed"]
            store.log("GOLDEN_CHECK", msg="PASS" if allok else "FAIL", names=names)
            store.save()
        footer(store)
        return 0 if allok else 1
    if not args.names:
        refuse("Missing golden name.", ".sci/sci golden %s <name> ..." % a)
    name = args.names[0]
    if not GOLD_NAME_RE.match(name):
        refuse("Bad golden name %r (letters, digits, _ . - only)." % name)
    if any(v is not None and not 0 <= v < math.inf for v in (args.rtol, args.atol)):
        refuse("A tolerance is a finite number from 0 up. With `inf` every change passes.")
    if a in ("add", "update"):
        if a == "add" and name in st["goldens"]:
            refuse("Golden %s exists." % name, "To re-record (flagged for review): .sci/sci golden update %s --reason \"...\"" % name)
        if a == "update" and name not in st["goldens"]:
            refuse("No golden %s." % name, ".sci/sci golden add %s --cmd \"...\"" % name)
        if a == "update" and (not args.reason or len(args.reason) < 10):
            refuse("Re-recording a golden needs --reason (shown to the human).")
        old = {}
        if a == "update":
            old = store.st["goldens"].get(name) or {}  # its command and tolerances, if the file is lost
            with contextlib.suppress(OSError, ValueError, TypeError):
                old = json.loads(read_text(golden_path(repo, name)))
        cmd = args.cmd or old.get("cmd")
        if not cmd:
            refuse("Missing --cmd.", ".sci/sci golden add %s --cmd \"python examples/run.py --steps 50\"" % name)
        rtol = args.rtol if args.rtol is not None else float(old.get("rtol", 1e-12))
        atol = args.atol if args.atol is not None else float(old.get("atol", 0.0))
        filt = args.filter if args.filter is not None else old.get("filter")
        if filt:
            try:
                re.compile(filt)
            except re.error as e:
                refuse("Bad --filter regex: %s" % e)
        job_step("golden %s %s" % (a, name), 1, 2, None)
        r = run_cmd(store, cmd, "golden-" + name, None, int(args.timeout or cfg["verify_timeout"]))
        if not r.ok:
            out(report_run(repo, cfg, r, "golden %s" % a))
            refuse("The golden command failed; nothing recorded.")
        vals = parse_numbers(r.lines[1:], filt)
        if not vals:
            refuse("The command printed no numbers%s." % (" matching --filter" if filt else ""),
                   "Print the key outputs (energies, norms, residuals) one per line.")
        job_step("golden %s %s (repeat)" % (a, name), 2, 2, None)
        r2 = run_cmd(store, cmd, "golden-" + name, None, int(args.timeout or cfg["verify_timeout"]))
        vals2 = parse_numbers(r2.lines[1:], filt) if r2.ok else []
        det_ok, det_msg, _ = compare_numbers(vals, vals2, rtol, atol)
        if not det_ok:
            refuse("Output is not reproducible run-to-run within rtol=%g atol=%g (%s)." % (rtol, atol, det_msg),
                   "Fix seeds/threads, filter out timings with --filter, or choose a tolerance justified by a "
                   "script (see references/scientific-verification.md).")
        dirty = bool(head_sha(repo) and dirty_tracked(repo, cfg))
        with state_lock(repo):
            st, cfg = store.load()
            rec = {"name": name, "cmd": cmd, "rtol": rtol, "atol": atol, "filter": filt,
                   "values": [repr(v) for v in vals], "n": len(vals), "recorded_at": now_iso(), "head": head_sha(repo),
                   "dirty_tree": dirty, "timeout": args.timeout}
            st["goldens"][name] = {"rtol": rtol, "atol": atol, "n": len(vals), "cmd": cmd,
                                   "sha": save_golden(repo, name, rec),
                                   "last": {"ok": True, "t": now_iso()}}
            note_result(st, golden_key(repo, name), None, True, r.secs)
            if a == "update":
                add_review(st, st.get("active"), "golden-update", "%s re-recorded: %s" % (name, args.reason))
            store.log("GOLDEN_" + a.upper(), task=st.get("active"), msg=name, n=len(vals), reason=args.reason or "")
            store.save()
        print("Golden %s %s: %d numbers, rtol=%g atol=%g (reproducible across 2 runs)." % (
            name, "recorded" if a == "add" else "re-recorded", len(vals), rtol, atol))
        zeros = sum(1 for v in vals if v == 0.0)
        if zeros and atol == 0.0:
            print("  note: %d of the numbers are exactly 0, and with atol=0 any round-off there (1e-17) fails. If "
                  "round-off is expected, record again with an --atol on the scale of the other numbers." % zeros)
        odd = sum(1 for v in vals if math.isnan(v) or math.isinf(v))
        if odd:
            print("  WARNING: %d of the numbers are NaN or infinite. The golden accepts exactly that again, so a broken "
                  "result keeps passing. Unless they are intended, fix the code first and record again." % odd)
        if dirty and a == "add":
            print("  note: recorded with uncommitted changes in the tree. Goldens should capture known-good "
                  "behavior (usually recorded before you change numerical code).")
        footer(store)
        return 0
    with state_lock(repo):
        st, cfg = store.load()
        if a == "retol":
            if name not in st["goldens"]:
                refuse("No golden %s." % name)
            if not args.reason or len(args.reason) < 10:
                refuse("Changing a tolerance needs --reason (shown to the human).")
            out(undo_golden_edit(store, name))
            rec = json.loads(read_text(golden_path(repo, name)) or "{}")
            o_r, o_a = float(rec["rtol"]), float(rec["atol"])
            n_r = args.rtol if args.rtol is not None else o_r
            n_a = args.atol if args.atol is not None else o_a
            rec["rtol"], rec["atol"] = n_r, n_a
            st["goldens"][name].update({"rtol": n_r, "atol": n_a, "sha": save_golden(repo, name, rec)})
            looser = n_r > o_r or n_a > o_a
            if looser:
                add_review(st, st.get("active"), "tolerance-loosened",
                           "%s rtol %g->%g atol %g->%g: %s" % (name, o_r, n_r, o_a, n_a, args.reason))
            store.log("GOLDEN_RETOL", msg=name, rtol=n_r, atol=n_a, reason=args.reason)
            store.save()
            print("Golden %s tolerance: rtol %g -> %g, atol %g -> %g%s" % (
                name, o_r, n_r, o_a, n_a, " (LOOSENED: flagged for human review)" if looser else ""))
        elif a == "rm":
            if name not in st["goldens"]:
                refuse("No golden %s." % name)
            if not args.reason or len(args.reason) < 10:
                refuse("Removing a golden needs --reason (shown to the human).")
            del st["goldens"][name]
            for x in st["tasks"]:
                if (x.get("pending") or {}).get("name") == name:
                    x["pending"] = None
            with contextlib.suppress(OSError):
                golden_path(repo, name).rename(golden_path(repo, name).with_suffix(".removed.json"))
            add_review(st, st.get("active"), "golden-removed", "%s: %s" % (name, args.reason))
            store.log("GOLDEN_RM", msg=name, reason=args.reason)
            store.save()
            print("Removed golden %s (flagged for review)." % name)
        else:
            refuse("Unknown golden action %s." % a)
    footer(store)
    return 0


def cmd_order(args):
    if args.n and args.h:
        refuse("Give either --h or --n, not both.")
    if any(not 0 < x < math.inf for x in (args.h or []) + (args.n or []) + (args.err or [])):
        refuse("Resolutions and errors must be finite numbers above 0.")
    hs = args.h or ([1.0 / n for n in args.n] if args.n else None)
    if not hs or not args.err or len(hs) != len(args.err) or len(hs) < 2:
        refuse("Need matching lists with >= 2 entries.", ".sci/sci order --h 0.1 0.05 0.025 --err 1e-2 2.6e-3 6.4e-4 --expect 2")
    pairs = sorted(zip(hs, args.err), key=lambda he: -he[0])  # coarse to fine, whatever order they were given in
    hs, errs = [h for h, _ in pairs], [e for _, e in pairs]
    rows, ps = [], []
    for i in range(len(hs) - 1):
        h1, h2, e1, e2 = hs[i], hs[i + 1], errs[i], errs[i + 1]
        if h1 == h2:
            refuse("The resolutions must differ.")
        p = math.log(e1 / e2) / math.log(h1 / h2)
        ps.append(p)
        rows.append("  h %.4g -> %.4g | err %.4g -> %.4g | observed order p = %.3f" % (h1, h2, e1, e2, p))
    out(rows)
    mono = all(errs[i + 1] < errs[i] for i in range(len(errs) - 1))
    if not mono:
        print("WARNING: error does not decrease monotonically with refinement (pre-asymptotic, round-off floor, or bug).")
    if args.expect is not None:
        p = ps[-1]
        if p >= args.expect - args.tol and p <= args.expect + 1.0:
            print("PASS: finest-pair order %.3f vs expected %g (tol %g)." % (p, args.expect, args.tol))
            return 0
        if p > args.expect + 1.0:
            print("CHECK: order %.3f is much higher than expected %g (superconvergence, cancellation, or "
                  "the error is at round-off level). Investigate before trusting it." % (p, args.expect))
            return 1
        print("FAIL: finest-pair order %.3f < expected %g - %g." % (p, args.expect, args.tol))
        return 1
    return 0


def cmd_find(args):
    repo = Repo(find_root())
    sym = args.symbol
    gargs = ["grep", "-n", "-I", "--no-color", "--untracked"]
    if args.ignore_case:
        gargs.append("-i")
    if args.regex:
        gargs += ["-E", "-e", sym]
    else:
        gargs += ["-F", "-w", "-e", sym]
    gargs += ["--"] + (args.path or ["."]) + [":(exclude)" + SD]
    p = git(repo.root, gargs, check=False)
    hits = []
    for ln in p.stdout.splitlines():
        m = re.match(r"^(.*?):(\d+):(.*)$", ln)
        if m:
            hits.append((m.group(1), int(m.group(2)), m.group(3)))
    if not hits:
        print("No matches for %r%s." % (sym, " in " + ", ".join(args.path) if args.path else ""))
        return 1
    cfg = dict(DEFAULT_CONFIG)
    with contextlib.suppress(Exception):
        cfg.update(json.loads(read_text(repo.dir / "config.json") or "{}"))
    defs = []
    if not args.regex:
        pats = def_patterns(sym)
        for f, n, txt in hits:
            if any(rx.search(txt) for rx in pats):
                defs.append((f, n, txt))
    files = {}
    for f, n, txt in hits:
        files.setdefault(f, []).append(n)
    print("%d matches for %r in %d files." % (len(hits), sym, len(files)))
    if defs:
        print("DEFINITIONS (likely):")
        for f, n, txt in defs[:10]:
            print("  %s:%d: %s" % (f, n, trunc(txt.strip(), 140)))
        if len(defs) > 10:
            print("  ... %d more" % (len(defs) - 10))
    print("USAGES by file (most first):")
    ranked = sorted(files.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    for f, ns in ranked[:args.max]:
        print("  %s (%d)%s: lines %s%s" % (f, len(ns), " [test]" if is_test(f, cfg) else "",
                                          ", ".join(str(x) for x in ns[:8]), " ..." if len(ns) > 8 else ""))
    if len(ranked) > args.max:
        print("  ... %d more files. Narrow with: .sci/sci find %s --path <dir>" % (len(ranked) - args.max, sym))
    print("Read only the relevant ranges (about 80 lines around each line number), not whole files.")
    return 0


def cmd_map(args):
    repo = Repo(find_root())
    lines = repo_map(repo)
    if repo.dir.is_dir():
        atomic_write(repo.dir / "map.txt", "\n".join(lines) + "\n")
    out(lines)
    return 0


def cmd_out(args):
    repo = Repo(find_root())
    runs = sorted((repo.dir / "runs").glob("*.log"))
    if not runs:
        refuse("No saved runs yet.")
    if args.run in (None, "last"):
        path = runs[-1]
    else:
        want = "%04d-" % int(args.run)
        cand = [p for p in runs if p.name.startswith(want)]
        if not cand:
            refuse("No run %s (kept: %s..%s)." % (args.run, runs[0].name[:4], runs[-1].name[:4]))
        path = cand[0]
    lines = read_log_lines(path)
    print("== %s (%d lines) ==" % (repo.rel(path), len(lines)))
    sel = []
    if args.grep:
        rx = re.compile(args.grep, re.I)
        for i, ln in enumerate(lines, 1):
            if rx.search(ln):
                lo = max(1, i - args.context)
                for j in range(lo, min(len(lines), i + args.context) + 1):
                    sel.append(j)
        seen, ordered = set(), []
        for j in sel:
            if j not in seen:
                seen.add(j)
                ordered.append(j)
        sel = ordered[:args.max]
    elif args.head:
        sel = list(range(1, min(len(lines), args.head) + 1))
    elif args.lines:
        a, _, b = args.lines.partition(":")
        sel = list(range(max(1, int(a)), min(len(lines), int(b or a)) + 1))[:args.max]
    else:
        n = args.tail or 60
        sel = list(range(max(1, len(lines) - n + 1), len(lines) + 1))
    for j in sel:
        print("%6d| %s" % (j, trunc(lines[j - 1], 300) if lines[j - 1] else ""))
    if args.grep and not sel:
        print("(no lines match %r)" % args.grep)
    return 0


def cmd_baseline(args):
    store = load_store()
    repo, st, cfg = store.repo, store.st, store.cfg
    cmd = args.cmd or cfg.get("regress_cmd") or cfg.get("test_cmd")
    if not cmd:
        refuse("No command to run.", ".sci/sci config set regress_cmd \"<suite cmd>\"  (or pass --cmd)")
    if active_task(st) and not args.force:
        refuse("A task is active; a baseline must describe the code before your changes.",
               "Record it between tasks, or pass --force if the active task has no changes yet.")
    job_step("baseline", 1, 1, (st.get("durations") or {}).get("baseline:" + cmd))
    r = run_cmd(store, cmd, "baseline", None, int(cfg["verify_timeout"]))
    switched, why = None, None if r.ok or r.empty else left_out_tests(r)
    if why:
        # Tests that never ran cannot be told from known failures later.
        variant = no_stop_variant(cmd, gave_up(r))
        if variant:
            print("%s. Running every test: %s" % (why[0].upper() + why[1:], variant), flush=True)
            job_step("baseline (every test)", 1, 1, (st.get("durations") or {}).get("baseline:" + variant))
            full = run_cmd(store, variant, "baseline", None, int(cfg["verify_timeout"]))
            if full.ok or full.failing or not r.failing:  # else the variant itself does not work
                switched, cmd, r = cmd, variant, full
                why = None if r.ok else left_out_tests(r)
    with state_lock(repo):
        st, cfg = store.load()
        note_result(st, "baseline:" + cmd, None, r.ok, r.secs)
        before, was = (st.get("baseline") or {}).get("failures"), cfg.get("regress_cmd")
        excused = [f for f in r.failing if f not in before] if before is not None and st["tasks"] else []
        if excused:
            add_review(st, st.get("active"), "baseline", "recorded again after work had begun, with %d more known failure(s): "
                       "%s" % (len(excused), ", ".join(excused[:8])))
        elif before is None and r.failing and any(x.get("started") for x in st["tasks"]):
            add_review(st, st.get("active"), "baseline", "recorded for the first time after work had begun, with %d known "
                       "failure(s): %s" % (len(r.failing), ", ".join(r.failing[:8])))
        if r.empty and suite_had(st):
            add_review(st, st.get("active"), "baseline", "recorded again: the suite ran %s before, and now none" % suite_had(st))
            st["ran"] = {k: n for k, n in st["ran"].items() if not k.startswith("suite:")}
        st["baseline"] = {"t": now_iso(), "cmd": cmd, "rc": r.rc, "failures": r.failing, "head": head_sha(repo),
                          "failed_n": failure_count(r.lines), "summary": bool(r.summary), "empty": r.empty,
                          "ran": r.ran[0] if r.ran else None}
        enrolled = args.cmd or not cfg.get("regress_cmd") or switched
        if enrolled:
            store.cfg["regress_cmd"] = cmd  # the suite the baseline describes is the one verify reruns
            if not switched:
                review_suite_change(st, "regress_cmd", was, cmd)
        atomic_write(repo.dir / "baseline.txt", "\n".join(r.failing) + ("\n" if r.failing else ""))
        store.log("BASELINE", msg=cmd, rc=r.rc, failures=len(r.failing))
        store.save()
    if r.empty:
        print("NO TEST RAN: `%s` found none%s. Does the project have tests? Then set the command that runs them: .sci/sci "
              "baseline --cmd \"<command>\". Has it none yet? Fine: the tests that the tasks add run with it from now on. | "
              "log %s"
              % (cmd, left_out(r), repo.rel(r.log)))
    else:
        out(report_run(repo, cfg, r, "baseline", quiet_pass=True))
    if r.empty:
        pass
    elif r.ok:
        print("Baseline is green: any failure of this suite later is a regression.")
    elif r.failing:
        print("Recorded %d pre-existing failures (.sci/baseline.txt). They are not your job unless a task says so; "
              "only NEW failures block verify." % len(r.failing))
    else:
        print("WARNING: the suite failed (exit %d) but no failing test names could be parsed. verify will treat ANY "
              "failure of this suite as a regression. Ask the human whether the suite is expected to pass." % r.rc)
    if why:
        print("WARNING: %s, and verify cannot pass while a known failure remains. Use a command that runs every test: "
              ".sci/sci baseline --cmd \"<suite without the stop option>\"" % why)
    if switched:
        print("Recorded with `%s` instead of `%s`, so every test ran." % (cmd, switched))
    if enrolled:
        print("`.sci/sci verify` reruns this suite from now on (it took %.0fs). Too slow? Pick a narrower one: "
              ".sci/sci baseline --cmd \"<subset>\"" % r.secs)
    footer(store)
    return 0


def review_suite_change(st, key, old, new):
    """The suite decides which tests every task must pass, so the human sees each change of it once work has begun."""
    if old and st["tasks"] and canon(old) != canon(new or ""):
        add_review(st, st.get("active"), "suite", "%s changed from `%s` to `%s`" % (key, trunc(old, 80), trunc(new or "", 80)))
        print("note: listed for human review, because the suite decides which tests every task must pass.")


def review_ignored_tests(st, cfg, key, old):
    """Ignored files are not guarded, so ignoring a locked or protected test is listed for the human. So is a
    narrower test_globs: existing tests it no longer names are no longer checked for weakening."""
    if key in ("regress_cmd", "test_cmd"):
        review_suite_change(st, key, old, cfg.get(key))
    if key == "test_globs":
        gone = [g for g in old or [] if g not in (cfg.get("test_globs") or [])]
        if gone:
            t = active_task(st)
            add_review(st, t["id"] if t else None, "test-globs", "test_globs no longer has: %s" % ", ".join(gone[:8]))
            print("note: files matching only %s no longer count as tests; listed for human review." % ", ".join(gone[:4]))
        return
    if key != "ignore_globs":
        return
    t = active_task(st)
    guarded = set(st.get("protected") or {}) | set(st.get("protected_regions") or {}) | set(
        ((t or {}).get("locked") or {})) | set(((t or {}).get("locked_regions") or {}))
    hit = sorted(p for p in guarded if match_any(p, cfg.get("ignore_globs")) and not match_any(p, old or []))
    if hit:
        add_review(st, t["id"] if t else None, "ignored-test",
                   "ignore_globs now covers guarded tests: %s" % ", ".join(hit[:8]))
        print("note: %s no longer guarded (ignored); listed for human review." % ", ".join(hit[:4]))


def cmd_config(args):
    store = load_store()
    cfg = store.cfg
    if args.action in ("add", "remove"):
        if not isinstance(DEFAULT_CONFIG.get(args.key), list):
            refuse("%s is not a list setting." % args.key, "List settings: " + ", ".join(
                sorted(k for k, v in DEFAULT_CONFIG.items() if isinstance(v, list))))
        items = split_scope([" ".join(args.value)])
        with locked(store) as (st, cfg):
            cur = list(cfg.get(args.key) or [])
            new = cur + [x for x in items if x not in cur] if args.action == "add" else [x for x in cur if x not in items]
            cfg[args.key] = new
            review_ignored_tests(st, cfg, args.key, cur)
            store.log("CONFIG", msg="%s %s %s" % (args.key, args.action, ", ".join(items)))
            store.save()
        print("%s = %s" % (args.key, json.dumps(new)))
        return 0
    if args.action == "set":
        if args.key not in DEFAULT_CONFIG:
            refuse("Unknown config key %s." % args.key, "Keys: " + ", ".join(sorted(DEFAULT_CONFIG)))
        raw = " ".join(args.value)
        default = DEFAULT_CONFIG[args.key]
        if isinstance(default, bool):
            val = raw.strip().lower() in ("1", "true", "yes", "on")
        elif isinstance(default, int):
            try:
                val = int(raw)
            except ValueError:
                refuse("%s needs an integer." % args.key)
        elif isinstance(default, list):
            try:
                val = json.loads(raw)
                assert isinstance(val, list)
            except (ValueError, AssertionError):
                val = [x.strip() for x in raw.split(",") if x.strip()]
        else:
            val = raw
        with locked(store) as (st, cfg):
            old = cfg.get(args.key)
            cfg[args.key] = val
            if args.key == "test_cmd":
                st.pop("suite_said", None)
            review_ignored_tests(st, cfg, args.key, old)
            store.log("CONFIG", msg="%s=%s" % (args.key, val))
            store.save()
        print("%s = %s" % (args.key, json.dumps(val)))
        return 0
    for k in sorted(cfg):
        v = cfg[k]
        if isinstance(v, list) and len(v) > 6 and not args.all:
            v = v[:6] + ["... (%d total; --all)" % len(cfg[k])]
        print("%s = %s" % (k, json.dumps(v)))
    return 0


def cmd_review(args):
    store = load_store()
    st = store.st
    if args.clear:
        if not args.yes:
            refuse("HUMAN ONLY: clearing review items hides them from the human (a human adds --yes).",
                   "Do not clear them. Leave them for the human to read in `.sci/sci report`.")
        with locked(store) as (st, _):
            n = len(st["review"])
            st["review_seen"] = ((st.get("review_seen") or []) + [dict(x, cleared=now_iso()) for x in st["review"]])[-200:]
            st["review"] = []
            store.log("REVIEW_CLEAR", msg="%d items" % n)
            store.save()
        print("Cleared %d review items." % n)
        return 0
    if not st["review"]:
        print("Nothing needs human review.")
    for r in st["review"]:
        print("[%s] %s %s: %s" % (r["kind"], r.get("task") or "-", r["t"], r["msg"]))
    return 0


def vanished(store):
    """The review items that were added since the list was last cleared and are no longer on it."""
    added = {}
    for ln in (read_text(store.events_path) or "").splitlines():
        if '"REVIEW' in ln:
            with contextlib.suppress(ValueError):
                e = json.loads(ln)
                if e.get("ev") == "REVIEW_CLEAR":
                    added = {}
                elif e.get("ev") == "REVIEW":
                    r = {"task": e.get("task"), "kind": (e.get("data") or {}).get("kind"), "msg": e.get("msg")}
                    added[review_key(r)] = r
    for r in store.st["review"]:
        added.pop(review_key(r), None)
    return list(added.values())


def cmd_report(args):
    store = load_store()
    st, repo = store.st, store.repo
    c = task_counts(st)
    asked = load_requests(repo)
    L = ["# .sci/sci report", "", "Objective: " + (st.get("objective") or "(not set)"),
         "Tasks: %d/%d done%s, %d blocked, %d todo" % (
             c["done"], len(st["tasks"]), " (%d of them NOT VERIFIED)" % len(unproven(st)) if unproven(st) else "",
             c["blocked"], c["todo"]), ""]
    for t in st["tasks"]:
        L.append("- %s [%s] %s%s" % (t["id"], t["status"], t["title"],
                                     (" (commit %s)" % t["commit"][:10]) if t.get("commit") else
                                     (" -- blocked: " + t.get("block_reason", "")) if t["status"] == "blocked" else "")
                 + aside_text(t))
    if unproven(st):
        L += ["", "NOT VERIFIED: done according to the agent, but no full test run (`.sci/sci verify`) has covered it:"] + [
            "- %s: %s" % (t["id"], unproven_text(t)) for t in unproven(st)]
    if asked:
        end = max(t.get("done_at") or "" for t in st["tasks"]) if st["tasks"] and c["done"] == len(st["tasks"]) else ""
        L += ["", "What you asked for (the agent: say for each what was done, and what was not):"] + [
            '- %s%s: "%s"' % (q["id"], " (said after the last task was done)" if end and q["last"] > end else "",
                              digest(q["text"], 400)) for q in asked]
    lv = st.get("last_verify")
    if lv:
        L += ["", "Last verify: %s %s%s" % ("PASS" if lv["ok"] else "FAIL", ago(lv["t"]), " (quick)" if lv.get("quick") else "")]
        tree = snapshot(repo, store.cfg)[0]
        if lv["ok"] and lv.get("tree") and not last_verify_holds(store, tree):
            files = [p for _, p in tree_changes(repo, lv["tree"], tree)]
            files = [p for p in files if not is_doc(p, store.cfg)] or (files if lv.get("sig") in (None, gate_sig(st, store.cfg))
                                                                       else [])
            L.append("%s. To do that: .sci/sci verify" % (
                "Files changed since then, and no verify has covered them: " + few(files) if files else "What a verify runs "
                "(the suite, the build, a reference output) was changed since then, and no verify ran with it"))
        late = [t for t in st["tasks"] if t.get("deferred")]
        if late:
            L.append("It left the check%s of %s for the final verify, which has not run yet: .sci/sci verify" % (
                "s"[:len(late) != 1], ids(late)))
        if lv.get("no_tests"):
            L.append("The test suite ran no test: only the tasks' own checks show that this works.")
        if not store.cfg.get("regress_cmd"):
            suite = unused_suite(st, store.cfg)
            L += ["The whole test suite never ran with the verify, only the tasks' own checks did. To run it: %s, then .sci/sci "
                  "verify" % set_suite(suite) if suite else
                  "No command that runs all tests is set: only the tasks' own checks ran."]
    if st["goldens"]:
        L += ["Goldens: " + ", ".join("%s %s" % (k, "OK" if (g.get("last") or {}).get("ok") else "not OK")
                                      for k, g in sorted(st["goldens"].items()))]
    conf = hyps_for(st, None, "confirmed")
    if conf:
        L += ["", "Root causes found:"] + ["- %s: %s (%s)" % (h["id"], h["text"], h.get("evidence", "")) for h in conf]
    dec = [n for n in st["notes"] if n["kind"] == "decision" and not n.get("dropped")]
    if dec:
        L += ["", "Decisions:"] + ["- " + n["text"] for n in dec]
    gaps = open_gaps(repo, st)
    if gaps:
        L += ["", "NOT FINISHED, in the code's own words:"] + ["- %s (%s): %s" % (g["p"], g["task"], trunc(g["text"], 200))
                                                              for g in gaps]
    if st["review"]:
        L += ["", "NEEDS YOUR REVIEW:"] + ["- [%s] %s: %s" % (r["kind"], r.get("task") or "-", r["msg"]) for r in st["review"]]
    gone = vanished(store)
    if gone:
        L += ["", "Was on the review list and disappeared from the list without `review --clear` (sci never removes one):"] + [
            "- [%s] %s: %s" % (e["kind"], e["task"] or "-", e["msg"]) for e in gone[-30:]]
    seen = st.get("review_seen") or []
    if seen:
        L += ["", "Marked as reviewed earlier (last %s; not you? then read them):" % ago(seen[-1].get("cleared"))] + [
            "- [%s] %s: %s" % (x["kind"], x.get("task") or "-", trunc(x["msg"], 160)) for x in seen[-30:]]
    old_tests = [t for t in st["tasks"] if t.get("old_tests") and t["status"] == "done"]
    if old_tests:
        L += ["", "Older tests that were edited (lines changed or removed):"] + [
            "- %s: %s" % (t["id"], few(["%s (%d line%s)" % (p, n, "s"[:n != 1]) for p, n in sorted(t["old_tests"].items())]))
            for t in old_tests]
    stop = [t for t in st["tasks"] if t.get("stop_edits")]
    if stop:
        L += ["", "Code changed while STOP was on (STOP asks for tested hypotheses before more fixes):"] + [
            "- %s: %d time(s)" % (t["id"], t["stop_edits"]) for t in stop]
    blocked = [t for t in st["tasks"] if t["status"] == "blocked"]
    if blocked:
        L += ["", "Open questions:"] + ["- %s: %s" % (t["id"], t.get("block_reason", "")) for t in blocked]
    least = int(store.cfg.get("scratch_warn_mb") or 0) * 10 ** 6
    used = scratch_use(store, least)[1] if least else ""
    if used:
        L += ["", "Temporary files: " + used]
    out(L)
    return 0


def cmd_log(args):
    repo = Repo(find_root())
    path = repo.dir / "events.jsonl"
    lines = (read_text(path) or "").splitlines()[-args.n:]
    for ln in lines:
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        print("%s %-14s %-4s %s" % (e.get("t", ""), e.get("ev", ""), e.get("task") or "", trunc(e.get("msg", ""), 120)))
    return 0


def cmd_pause(args, value=True):
    store = load_store()
    with locked(store) as (st, _):
        st["paused"] = value
        store.log("PAUSE" if value else "UNPAUSE")
        store.save()
    print("sci %s." % ("paused (hooks stay quiet)" if value else "resumed"))
    return 0


def cmd_purge(args):
    repo = Repo(find_root())
    if not args.yes:
        refuse("HUMAN ONLY: purge deletes .sci/ and all sci refs and backups in this repo (a human adds --yes).",
               "Do not purge. If the human asked for it, ask them to run it themselves.")
    with run_lock(repo):  # refuses while a job runs; released first, since Windows cannot delete an open file
        store = Store(repo)
        with contextlib.suppress(Refuse, OSError, ValueError, KeyError):
            store.load()
        for t in [t for t in (store.st or {}).get("tasks") or [] if (t.get("parked") or {}).get("aside")]:
            lines = bring_back(store, t, snapshot(repo, store.cfg)[0])  # the only copy of a parked task's work
            out(lines)
            if any("WARNING" in x for x in lines):
                refuse("Not purged: that would delete the only copy of it.")
            t["parked"] = {}
            store.save()
        drop_refs(repo, "")
    shutil.rmtree(str(repo.backup_dir), ignore_errors=True)
    for _ in range(20):  # a worker that just finished may still be exiting
        shutil.rmtree(str(repo.dir), ignore_errors=True)
        if not repo.dir.exists():
            break
        time.sleep(0.25)
    else:
        print("Could not remove all of .sci/ (a file in it is in use). Close what uses it and run purge again.")
        return 1
    print("Removed .sci/, refs/sci/* and the backup in the git directory.")
    return 0


HELP = """sci %s - keeps long coding tasks on track. State lives in .sci/; run it as .sci/sci <command>.

START / RECOVER
  resume                          live briefing + NEXT (run after any compaction or when unsure)
  init --objective "..."          once per repo (from the skill: %s <skill>/scripts/sci.py init)
PLAN
  request - <<'END_REQUEST'       save what the human asks for, word for word (stdin); alone: list; R3: show one,
                                  a long one in parts (R3 --from 10001)
  objective "..."                 set the overall goal
  task add "title" --verify "cmd" [--scope GLOB]... [--inv "invariant"]... [--dep T1]... [--why "..."]
  task list | task show [ID] | task start [ID]
  task block ID --reason "question for the human"    park a task: its unfinished files are put aside while others
                                  run, and come back, still locked, when it starts again
  task unblock ID [--answer "..."]
  task amend [ID] [--verify ..] [--title ..] [--inv ..] [--drop-inv ..] [--scope ..] [--dep ..] --reason "..."
  task scope GLOB...              widen the active task's scope (logged)
UNDERSTAND
  map                             repo overview (also saved in .sci/map.txt)
  find SYMBOL [--path DIR]...     definitions + usages by file, capped output
  note "fact" [--kind units|code|derivation|decision|env|gotcha|perf]    | note --list | note --drop N
  now "what I am doing + next command"
WORK
  check [--cmd "narrower cmd"]    run the active task's verify command and what failed last; after a PASS also the
                                  quick checks of earlier tasks (check_budget, 10 s; `done` reuses them)
  lock [FILES] | lock --none "why"   lock the acceptance tests (after RED); --none: task has no test file.
                                  In Rust source files only the tests (#[cfg(test)], #[test]) are locked
  verify [--quick] [--fresh]      full gate: task + earlier tasks + goldens + regression suite. Reuses a step
                                  that passed on identical code (docs no test reads do not count); --fresh reruns
                                  all, also the build. An earlier task's tests that the suite runs anyway run only there
  wait [JOB] [--secs N]           output of the background check/verify/run (they return after wait_secs
                                  with STILL RUNNING; their result is saved when they finish) | cancel
  done -m "summary"               lock and verify if that is still missing, commit, start the next task
                                  [--add FILE]: also a file that sci leaves out (large, or older than the task)
                                  [--allow-outside "why"] [--allow-secret "why"] [--no-lock "why"] [--no-commit]
                                  [--unverified "why"]: no time for a full verify: at most 2 minutes of it, then
                                  commit; the task is listed as NOT VERIFIED until a full verify passes
  restore [--to green|start] [--paths P]... [--all]    undo this task's changes safely (saved as a patch first);
                                  --to start after STOP is a fresh start: strikes reset; --all: also files
                                  outside the task's scope
  unlock [FILES] --reason "..."   before or after editing: a test that is wrong or must follow an intended
                                  change; open until `done`, which guards the new version (human reviews it)
DEBUG (required after STOP)
  run "cmd" [--tail N]            run an experiment from the repo root (PYTHONPATH includes the repo), logged
  hyp add "cause" [--test "cmd"] | hyp refute H1 "evidence" | hyp confirm H1 "evidence" | hyp list [--all]
                                  (--revise changes the verdict of an already resolved hypothesis)
NUMBERS
  golden add NAME --cmd "cmd that prints key numbers" [--rtol 1e-12] [--atol 0] [--filter REGEX]
  golden check [NAME] | golden list | golden update NAME --reason ".." | golden retol NAME --rtol X --reason ".."
  order --h H1 H2 H3 --err E1 E2 E3 [--expect P]   (or --n N1 N2 N3) observed convergence order
INSPECT
  out [RUN] [--grep PAT] [--tail N] [--lines A:B]   read a saved log
  log [-n N] | review | report | baseline [--cmd ..] | pause | unpause
  config [set KEY VALUE | add KEY ITEM | remove KEY ITEM]   e.g. config add ignore_globs "build/**";
                                  config set autopilot true: with sci's hooks, go on until the final verify passes
""" % (VERSION, PY_HINT)


def cmd_help(args):
    """`help`: everything; `help golden`: the lines about that command."""
    entries = [e for e in re.split(r"\n(?=\S|  \S)", HELP) if e.startswith("  ")]
    hit = [e for e in entries if args.topic and re.search(r"(?:^  |\| )%s\b" % re.escape(args.topic[0]), e)]
    print("\n".join(hit) or HELP)
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="sci", add_help=True, description="Keeps long coding tasks on track.")
    p.add_argument("--version", action="version", version="sci " + VERSION)
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("help")
    s.add_argument("topic", nargs="*")
    s.set_defaults(fn=cmd_help)
    s = sub.add_parser("init")
    s.add_argument("--objective", default="")
    s.add_argument("--test-cmd", default="")
    s.add_argument("--regress-cmd", default="")
    s.add_argument("--adopt", action="store_true")
    s.set_defaults(fn=cmd_init)
    s = sub.add_parser("resume", aliases=["status"])
    s.add_argument("--brief", action="store_true")
    s.set_defaults(fn=cmd_resume)
    s = sub.add_parser("objective")
    s.add_argument("text")
    s.set_defaults(fn=cmd_objective)

    tk = sub.add_parser("task")
    tsub = tk.add_subparsers(dest="tcmd")
    tk.set_defaults(fn=cmd_task_list)
    s = tsub.add_parser("add")
    s.add_argument("title", nargs="?")
    s.add_argument("--title", "--name", dest="title_opt")
    s.add_argument("--verify", "--verify-cmd", dest="verify")
    s.add_argument("--scope", action="append")
    s.add_argument("--inv", "--invariant", dest="inv", action="append")
    s.add_argument("--dep", "--deps", dest="dep", action="append")
    s.add_argument("--why", "--desc", dest="why")
    s.set_defaults(fn=cmd_task_add)
    s = tsub.add_parser("list")
    s.set_defaults(fn=cmd_task_list)
    s = tsub.add_parser("show")
    s.add_argument("id", nargs="?")
    s.set_defaults(fn=cmd_task_show)
    s = tsub.add_parser("start")
    s.add_argument("id", nargs="?")
    s.set_defaults(fn=cmd_task_start)
    s = tsub.add_parser("block")
    s.add_argument("id", nargs="?")
    s.add_argument("--reason", required=True)
    s.set_defaults(fn=cmd_task_block)
    s = tsub.add_parser("unblock")
    s.add_argument("id")
    s.add_argument("--answer")
    s.set_defaults(fn=cmd_task_unblock)
    s = tsub.add_parser("amend")
    s.add_argument("id", nargs="?")
    s.add_argument("--title")
    s.add_argument("--verify")
    s.add_argument("--inv", action="append")
    s.add_argument("--drop-inv", action="append")
    s.add_argument("--scope", action="append")
    s.add_argument("--dep", action="append")
    s.add_argument("--reason")
    s.set_defaults(fn=cmd_task_amend)
    s = tsub.add_parser("scope")
    s.add_argument("globs", nargs="*")
    s.add_argument("--scope", action="append")
    s.set_defaults(fn=cmd_task_scope)

    s = sub.add_parser("lock")
    s.add_argument("paths", nargs="*")
    s.add_argument("--none", metavar="REASON")
    s.set_defaults(fn=cmd_lock)
    s = sub.add_parser("unlock")
    s.add_argument("paths", nargs="*")
    s.add_argument("--reason")
    s.set_defaults(fn=cmd_unlock)
    s = sub.add_parser("check")
    s.add_argument("task_id", nargs="?")
    s.add_argument("--cmd")
    s.add_argument("--wait", type=int, metavar="SECS")
    s.set_defaults(fn=cmd_check)
    s = sub.add_parser("verify")
    s.add_argument("task_id", nargs="?")
    s.add_argument("--quick", action="store_true")
    s.add_argument("--fresh", action="store_true")
    s.add_argument("--wait", type=int, metavar="SECS")
    s.set_defaults(fn=cmd_verify)
    s = sub.add_parser("wait")
    s.add_argument("job", nargs="?")
    s.add_argument("--secs", type=int)
    s.set_defaults(fn=cmd_wait)
    s = sub.add_parser("cancel")
    s.set_defaults(fn=cmd_cancel)
    s = sub.add_parser("done")
    s.add_argument("task_id", nargs="?")
    s.add_argument("-m", "--message", default="")
    s.add_argument("--add", action="append")
    s.add_argument("--allow-outside")
    s.add_argument("--unverified")
    s.add_argument("--allow-secret")
    s.add_argument("--no-lock")
    s.add_argument("--no-commit", action="store_true")
    s.set_defaults(fn=cmd_done)
    s = sub.add_parser("restore")
    s.add_argument("--to", choices=["green", "start"])
    s.add_argument("--paths", nargs="+")
    s.add_argument("--all", action="store_true")
    s.set_defaults(fn=cmd_restore)

    s = sub.add_parser("run")
    s.add_argument("--timeout", type=int)
    s.add_argument("--tail", type=int)
    s.add_argument("--wait", type=int, metavar="SECS")
    s.add_argument("command", nargs=argparse.REMAINDER)
    s.set_defaults(fn=cmd_run)
    s = sub.add_parser("hyp")
    s.add_argument("action", choices=["add", "refute", "confirm", "list"])
    s.add_argument("rest", nargs="*")
    s.add_argument("--test")
    s.add_argument("--evidence")
    s.add_argument("--all", action="store_true")
    s.add_argument("--revise", action="store_true")
    s.set_defaults(fn=cmd_hyp)
    s = sub.add_parser("request", aliases=["requests"])
    s.add_argument("text", nargs="*")
    s.add_argument("--from", type=int, default=1, dest="start")
    s.set_defaults(fn=cmd_request)
    s = sub.add_parser("note")
    s.add_argument("text", nargs="*")
    s.add_argument("--kind")
    s.add_argument("--list", action="store_true")
    s.add_argument("--all", action="store_true")
    s.add_argument("--drop")
    s.set_defaults(fn=cmd_note)
    s = sub.add_parser("now")
    s.add_argument("text", nargs="*")
    s.set_defaults(fn=cmd_now)

    s = sub.add_parser("golden")
    s.add_argument("action", choices=["add", "check", "list", "update", "retol", "rm"])
    s.add_argument("names", nargs="*")
    s.add_argument("--name")
    s.add_argument("--cmd")
    s.add_argument("--rtol", type=float)
    s.add_argument("--atol", type=float)
    s.add_argument("--filter")
    s.add_argument("--timeout", type=int)
    s.add_argument("--reason")
    s.add_argument("--wait", type=int, metavar="SECS")
    s.set_defaults(fn=cmd_golden)
    s = sub.add_parser("order")
    s.add_argument("--h", type=float, nargs="+")
    s.add_argument("--n", type=float, nargs="+")
    s.add_argument("--err", type=float, nargs="+")
    s.add_argument("--expect", type=float)
    s.add_argument("--tol", type=float, default=0.2)
    s.set_defaults(fn=cmd_order)

    s = sub.add_parser("find")
    s.add_argument("symbol")
    s.add_argument("--path", action="append")
    s.add_argument("--regex", action="store_true")
    s.add_argument("-i", "--ignore-case", action="store_true")
    s.add_argument("--max", type=int, default=15)
    s.set_defaults(fn=cmd_find)
    s = sub.add_parser("map")
    s.set_defaults(fn=cmd_map)
    s = sub.add_parser("out")
    s.add_argument("run", nargs="?")
    s.add_argument("--grep")
    s.add_argument("--context", type=int, default=2)
    s.add_argument("--tail", type=int)
    s.add_argument("--head", type=int)
    s.add_argument("--lines")
    s.add_argument("--max", type=int, default=150)
    s.set_defaults(fn=cmd_out)
    s = sub.add_parser("baseline")
    s.add_argument("--cmd")
    s.add_argument("--force", action="store_true")
    s.add_argument("--wait", type=int, metavar="SECS")
    s.set_defaults(fn=cmd_baseline)
    s = sub.add_parser("config")
    s.add_argument("action", nargs="?", choices=["show", "set", "add", "remove"], default="show")
    s.add_argument("key", nargs="?")
    s.add_argument("value", nargs="*")
    s.add_argument("--all", action="store_true")
    s.set_defaults(fn=cmd_config)
    s = sub.add_parser("review")
    s.add_argument("--clear", action="store_true")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_review)
    s = sub.add_parser("report")
    s.set_defaults(fn=cmd_report)
    s = sub.add_parser("log")
    s.add_argument("-n", type=int, default=25)
    s.set_defaults(fn=cmd_log)
    s = sub.add_parser("pause")
    s.set_defaults(fn=lambda a: cmd_pause(a, True))
    s = sub.add_parser("unpause")
    s.set_defaults(fn=lambda a: cmd_pause(a, False))
    s = sub.add_parser("purge")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_purge)
    return p


def command_name(args):
    """The subcommand, from its handler (`args.cmd` can be the --cmd option of check/golden/baseline)."""
    return {cmd_check: "check", cmd_verify: "verify", cmd_run: "run", cmd_baseline: "baseline",
            cmd_golden: "golden", cmd_done: "done", cmd_restore: "restore", cmd_lock: "lock", cmd_unlock: "unlock",
            cmd_purge: "purge", cmd_task_start: "task start", cmd_task_block: "task block",
            cmd_config: "config"}.get(getattr(args, "fn", None), "")


def is_runner(args):
    """Commands that run project commands: they go to a background worker and hold the run lock."""
    c = command_name(args)
    return c in ("check", "verify", "done", "run", "baseline") or (
        c == "golden" and args.action in ("add", "update", "check"))


def needs_run_lock(args):
    return is_runner(args) or command_name(args) in ("restore", "lock", "unlock", "task start", "task block")


def split_run_options(args):
    """`.sci/sci run "python3 probe.py" --tail 20`: options after a quoted command are sci's, not the command's
    (argparse hands everything after the command to it)."""
    words = list(args.command or [])
    if words[:1] == ["--"]:
        words = args.command = words[1:]
    if len(words) < 2 or not any(ch.isspace() for ch in words[0]):
        return
    keep, i = [words[0]], 1
    while i < len(words):
        key, eq, val = words[i].partition("=")
        if key in ("--tail", "--timeout", "--wait"):
            v = val if eq else (words[i + 1] if i + 1 < len(words) else "")
            if v.isdigit():
                setattr(args, key[2:], int(v))
                i += 1 if eq else 2
                continue
        keep.append(words[i])
        i += 1
    args.command = keep


def right_task(args):
    """`check T3`, `verify T3`, `done T3` (or `done "feat: x"`): they work on the active task; refuses another one."""
    want = args.task_id
    if command_name(args) == "done" and not re.match(r"[Tt]\d+\Z", want):
        args.message, args.task_id = args.message or want, None
        return
    st = load_store().st
    x, t = need_task(st, want), active_task(st)
    if not t or t["id"] != x["id"]:
        refuse("%s is %s, and this command works on the active task (%s)." % (x["id"], x["status"], t["id"] if t else "none"),
               "Its test alone: .sci/sci run \"%s\"" % trunc(x["verify"], 160) if x["status"] == "done" or t else
               ".sci/sci task start " + x["id"])


def dispatch(argv):
    args = build_parser().parse_args(argv or ["help"])
    if command_name(args) == "run":
        split_run_options(args)
    if command_name(args) == "config" and args.action in ("set", "add", "remove") and (
            not args.key or not args.value):
        print("REFUSED: usage: .sci/sci config %s KEY VALUE" % args.action)
        return 2
    _COMMAND.append(True)
    try:
        if getattr(args, "task_id", None):
            right_task(args)
        if is_runner(args) and not JOB:
            bg = background_cfg()
            if bg and bg[0]:
                return run_in_background(argv, args, bg[1])
        if needs_run_lock(args):
            with run_lock(Repo(find_root())):
                return int(args.fn(args) or 0)
        return int(args.fn(args) or 0)
    except Refuse as e:
        print("REFUSED: %s" % e)
        return 2
    except KeyboardInterrupt:
        print("Interrupted.")
        return 130
    finally:
        _COMMAND.pop()


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError, OSError):
            stream.reconfigure(encoding="utf-8", errors="replace")  # Windows pipes default to the ANSI code page
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_spawn"] and len(argv) > 1:
        return spawn_worker(int(argv[1]), argv[2:])
    if argv[:1] == ["_job"] and len(argv) > 1:
        return job_worker(int(argv[1]), argv[2:])
    return dispatch(argv)


if __name__ == "__main__":
    sys.exit(main())
