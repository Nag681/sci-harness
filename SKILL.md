---
name: sci
description: >-
  Keeps coding agents on track in long, multi-step coding work. Use when starting, continuing or resuming
  multi-step work in a real codebase (features, bug fixes, refactors, migrations, performance work, scientific
  or numerical code; Python, Rust, JavaScript/TypeScript or any other language), after a conversation was
  summarized or compacted, or when work has lost direction. Not for one-line edits, questions or read-only
  exploration. Keeps the human's requests word for word, the plan, test results, ruled-out causes and codebase
  notes on disk; commits a task only when its acceptance test, saved reference outputs and the regression suite
  pass; runs the checks of earlier tasks again; stops repeated failed fixes; undoes safely. Works with any model.
license: MIT
compatibility: >-
  Needs git and Python 3.8+ (standard library only); any language and test runner. Linux, macOS and Windows.
  Works in any agent that can run shell commands (Claude Code, Codex, Gemini CLI, Antigravity,
  OpenCode, pi, Cursor).
allowed-tools: Bash(.sci/sci:*) Read Grep Glob
metadata:
  version: "3.5.1"
---

# Long coding tasks that stay on track

Long sessions get summarized, and a summary leaves out parts of what the human asked for, of the plan and of the
test results. `.sci/sci` keeps them in the repository, checks your work and tells you the next step. When your memory
and `.sci/sci` disagree, believe `.sci/sci`. When the human has just said something else, follow the human: save their
message (`.sci/sci request`) and change the plan.

## 1. The first command of every session

```
python3 <this-skill-folder>/scripts/sci.py resume
```

It prints the goal, the tasks, what was learned and what was ruled out, or how to set up a plan. (Windows: `py -3`
or `python`. Folder unknown: usually `~/.local/share/agent-skills/sci`, else
`ls -d ~/.claude/skills/sci ~/.agents/skills/sci`.)

From then on, from the repository root: `.sci/sci <command>`. Not before: a cloned repository can bring a `.sci/`
folder of its own, and the first command checks that.

**Most commands end with `NEXT: ...`. Do what it says.** After every summary or compaction, and whenever you are
unsure: `.sci/sci resume`.

## 2. Plan

1. Save what the human asked for, word for word. Do it again whenever they ask for more or correct you:
   ```
   .sci/sci request - <<'END_REQUEST'
   <their message>
   END_REQUEST
   ```
   Their answer to a question of yours: `.sci/sci note "<question>: <answer>" --kind decision`.
2. Look around: `.sci/sci map`, `.sci/sci find <name>`. Save what you learn: `.sci/sci note "<fact, file:line>"`.
3. `.sci/sci baseline` records which tests fail already; from then on only new failures count. If the code prints
   numbers that must stay the same: `.sci/sci golden add <name> --cmd "<command that prints them>"`.
4. Add a task for each change that can be tested on its own, usually one behavior and 1-3 files. Together they cover the
   whole request; a small fix is one task:
   ```
   .sci/sci task add "<what changes>" --verify "python3 -m pytest tests/test_x.py -q" --scope src/x.py
   ```
   `--verify` passes only when the task is done. It names one test file or test, never the whole suite:
   `cargo test -q --lib parser::tests`, `npx vitest run src/x.test.ts`. For a feature or a bug: a test that fails
   first. For a refactor or a port: tests of what the code does today. For speed: a command that fails above a
   limit you measured.

## 3. Work

```
.sci/sci task start                  # prints the task
  ... write the acceptance test ...
.sci/sci check                       # new behavior: must FAIL first. Refactor: must PASS
.sci/sci lock                        # freezes the test
  ... change the code in small steps ...
.sci/sci check                       # after every step; it also runs the quick checks of earlier tasks
.sci/sci done -m "feat: <summary>"   # runs all checks, commits, starts the next task
```

- Before a long step: `.sci/sci now "<what I am doing and the next command>"`. It survives compaction.
- `STILL RUNNING`: run `.sci/sci wait` until it is finished, and edit no files meanwhile. Put no `&`, `timeout`,
  `sleep` or `| tail` around sci commands: they run in the background by themselves and print only what matters.
- Undo: `.sci/sci restore` (back to the last PASS), `--to start`, or `--paths <file>`. Your version is saved first.
- Experiments: `.sci/sci run "python3 .sci/scratch/probe.py"`. Scratch files belong in `.sci/scratch/`;
  delete large ones when the task is done.
- Rust: `lock` freezes only the tests inside a source file (`#[cfg(test)]`, `#[test]`); the code stays editable.

## 4. Rules

1. One task at a time, inside its scope. Something else needs work? `.sci/sci task add`.
2. Never weaken a test to get a pass: no looser assertions, tolerances or timeouts, no skipped or deleted tests, no
   edited seeds, golden values or snapshots. If a test is wrong or must follow an intended change:
   `.sci/sci unlock <file> --reason "<why>"`. The human reviews it.
3. Only a PASS of `.sci/sci check` or `done` shows that something works. Never claim it without one, and never write
   into `.sci/` yourself (only `.sci/scratch/` is yours).
4. No guessed numbers. Expected values, constants, tolerances, limits and unit conversions come from something you
   ran (`.sci/sci run "python3 -c 'print(0.5 * 0.1 / 340)'"`) or a source you cite.
5. `done` makes the commits. Never `git reset --hard`, `git checkout -- <path>`, `git restore`, `git clean`,
   `git stash` or a force push: they destroy work.
6. `STOP` comes after 3 failed fixes. Then edit no code: write down at least 2 causes (`.sci/sci hyp add`), test each
   with a small experiment, and fix the one the evidence supports.
7. Keep outputs small: `.sci/sci find`, 50-150 lines of a file at a time, `.sci/sci out <run> --grep <pattern>`.
8. Do not guess requirements, interfaces or units: `.sci/sci task block <ID> --reason "<question>"`, then go on with
   another task. sci puts the unfinished files aside until the blocked task starts again. Once you have the answer:
   `.sci/sci task unblock <ID> --answer "<answer>"`.

## 5. Read when it applies

| When | Read |
| --- | --- |
| a command or option you need | `.sci/sci help`, `.sci/sci help <command>` |
| a bug that resists | `references/debugging.md` |
| a big repository, a workspace, slow suites; Rust, JavaScript, TypeScript, compiled extensions | `references/large-codebases.md` |
| numerical or scientific code (units, tolerances, convergence, conservation) | `references/scientific-verification.md`, before the first change |
| an example of a whole session | `references/worked-example.md` |

## 6. Finish

When `NEXT` says that all tasks are done, compare the work with `.sci/sci request`, add tasks for what is missing, and
only then give the human the output of `.sci/sci report`, with everything NOT VERIFIED, every NEEDS YOUR REVIEW item and
every open question.
