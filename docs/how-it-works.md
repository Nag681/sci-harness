# How Sci-Harness works

The [README](../README.md) says what Sci-Harness does for you. This guide shows how it does it: the rules the
agent works under, and the full reference.

**Contents:** [How it works](#how-it-works) · [Built for real projects](#built-for-real-projects) · [FAQ](#faq) ·
[Reference](#reference)

The skill is called `sci`. Your agent runs its tool, `.sci/sci`, in your repository; you never need to.
[`SKILL.md`](../SKILL.md) is what the agent reads.

## How it works

| Part | Its job |
| --- | --- |
| **Notebook** · `.sci/` | What you asked for in your own words, the tasks, every result, every ruled-out cause. Survives any compaction. |
| **Referee** · `.sci/sci` | Runs your tests, refuses shortcuts and names the next step: `NEXT:`. |
| **Rulebook** · [`SKILL.md`](../SKILL.md) | Trust the referee over memory, never weaken a test, stop guessing after 3 misses. |

```mermaid
flowchart LR
    S["start a task"] --> T["write the test<br>check: must FAIL"]
    T --> L["lock"]
    L --> E["edit code"]
    E --> C{"check"}
    C -- "FAIL" --> K["strike<br>(attempt saved)"]
    K -- "1 or 2" --> E
    K -- "3" --> H["STOP<br>guess, experiment"]
    H --> E
    C -- "PASS" --> V{"done:<br>verify everything"}
    V -- "FAIL" --> E
    V -- "PASS" --> D["one commit"]
    D --> S
```

sci never edits your code. It checks, records and, when asked, undoes; what it undoes is saved first.

<details>
<summary><b>The rules in detail</b></summary>

| Rule | What it means |
| --- | --- |
| **Your words** | The agent saves what you ask for, word for word, and `resume` shows it after every compaction. With the [hooks](#optional-hooks) this happens by itself. A correction stays next to what it corrects, even when it changes a single sign. The plan is only finished when the agent has compared the work with all of it. |
| **Test first** | For new behavior the first `check` must FAIL. For a refactor it must PASS. |
| **A PASS that proves nothing** | A check that ran no test never passes (`NO TEST RAN`), and is no failed fix either. A check also fails when its output reports failed tests while its exit code says success, as after `\| tail`, `\|\| true` or a later command. A suite that gives up at a failure from before the work (`-x`, `--bail`, a test file pytest cannot load) runs again without the early stop, so it cannot hide a new one. A suite that ran tests before and now runs none fails, too. A new Rust file that no `mod` line names is reported: cargo never compiles it. |
| **Lock** | `lock` records the acceptance tests (in Rust, just the tests inside a source file) and refuses an older test that this task made weaker. From then on any change to them fails every check. A test that must follow an intended change is freed with `unlock --reason`, and the reason goes on your review list. |
| **Guard** | Every check also confirms that no finished task's test changed and no test was weakened: a new skip or `#[ignore]`, a deleted assert, `assert True`, a looser tolerance, a changed expected number. The report names every older test that a task edited, whatever the change. |
| **Strikes** | A failed check after a code change, once the test is locked. Reruns of unchanged code, guard-only failures and early warnings are not strikes. |
| **STOP** | After 3 strikes the agent writes at least 2 hypotheses and runs an experiment through sci before it may judge one of them and edit code. After 6, it starts over a different way or asks you. Ruled-out causes stay listed for later tasks. Code changed while STOP is on is not blocked, but `report` counts it for you. |
| **Hand edits** | `.sci/state.json` and `.sci/config.json` change only through sci commands. When either was edited by hand, or by a script that calls sci's own code, sci puts the changed fields (`T2.strikes`, `ignore_globs`) on your review list. The report names items that disappeared from that list. An edited reference output is put back. |
| **The bar itself** | A changed test suite, a baseline recorded late or again with more known failures and a loosened tolerance go on your review list. A verify counts only for the suite, the build and the reference outputs it ran with. A test that failed before the work began is excused only until it passes. |
| **Verify** | The guard, the build, this task's test, every finished task's test, saved reference outputs and your whole suite. Only failures that are not in the baseline count. As long as your whole suite has not run, the agent hears it at the end and the report says it. Steps that passed on identical code are reused, and one run serves two tasks whose checks run the same tests. |
| **Early warning** | When this task's test passes, `check` also runs the quick part of the full verify (10 seconds, `check_budget`), first the tests of finished tasks whose files this change touches. So a broken feature shows at the step that broke it, and a restore point is a state where those tests passed too. It counts as a failed fix only once `done` fails on it as well. On unchanged code `done` reuses these runs. |
| **Slow checks** | When checks of earlier tasks would add more than `verify_budget` (10 minutes) to one verify, the slowest wait, unless this task touched their files. They run after at most 3 tasks, and all of them in the final verify. |
| **No time left** | A full verify can take longer than the session or the key lasts. `done --unverified "why"` then runs at most 2 minutes of it and commits, unless something fails. The task is called NOT VERIFIED, in the commit, after every summary and in the report, until a full verify passes. |
| **Rerun what failed** | After a failed verify, `check` reruns just the failing tests (pytest, unittest, cargo, jest, vitest, `node --test`). |
| **Done** | Locks the tests and runs the full verify if either is still missing, commits only the task's files, as `[T1]`, and starts the next task. Without a PASS on exactly these files there is no commit, except the marked one above. It refuses debugger statements, files outside the scope and anything that looks like a key. It asks about a new file above 512 KB, and names files that the new code uses and git does not have: without them it works only on this machine. Stray logs and backup copies stay out of it. A commit hook that only formats the code needs no second round. |
| **Undo** | `restore` takes back what this task changed, to the last PASS or to its start, and saves it as a patch first. Changes outside the task's scope can be yours, so they stay. |
| **Questions** | An agent that needs an answer from you parks the task (`task block`) and goes on with the next one. The parked task's unfinished files are put aside, so its half-written test cannot fail the next task, and they come back, still locked, when it starts again. That holds for a test the agent committed by hand, too. What can be yours (documents, notes, logs, files outside the task's scope) stays where it is. |
| **Unfinished code** | New lines that say themselves that something is missing (`todo!()`, `is not implemented yet`, `// placeholder`) are named at once, again at the end of the plan, and in the report. |
| **Full disk** | Builds, downloads and old runs pile up in `.sci/scratch`, which git ignores, so nobody sees it grow. From `scratch_warn_mb` (5 GB) on, `done` and the report name its largest folders, how old they are and what still uses them. sci deletes nothing there. A disk with less than 1 GB left is named with every answer, because the failures it causes look like bugs. On WSL that includes the Windows drive C:, where Linux's disk and swap are files. |
| **Long runs** | Commands keep running in the background; `.sci/sci wait` collects them, so a tool timeout or a new session loses nothing. |

</details>

## Built for real projects

- **Rust, Python, JavaScript/TypeScript first.** Rust unit tests inside `src/*.rs` are locked on their own, so
  the code around them stays editable. jest, vitest and `node --test` failures are read per test. Python test
  code is checked for early returns, swallowed asserts and dead branches.
- **Any language with a test command.** Failing tests are read from pytest, unittest, cargo, nextest, go,
  ctest, jest, vitest, TAP, Maven, Gradle, dotnet, RSpec and PHPUnit.
- **Already-failing tests are fine.** `baseline` records them; only new failures count.
- **Big repositories.** About 0.6 s of overhead per check on 60,000 files.
- **Slow suites.** Runs continue in the background, say how long is left, and nothing that passed on identical code
  runs twice. When time runs out, finished work is committed and stays marked as not verified until a full run passes.
- **Projects inside projects.** `init` also finds the tests of `rust/Cargo.toml` or `web/package.json` in a subfolder.
- **Small models.** One clear `NEXT:` step after each piece of work, so a small model always knows what to do. What it
  tends to forget, sci does itself or says at the moment it matters.

## FAQ

<details>
<summary><b>Will it slow my agent down?</b></summary>

Rarely. A check runs the task's own test and, when that passes, up to 10 seconds of the checks of earlier tasks, which
`done` then need not repeat. Passing steps on unchanged code are reused, a test can be unlocked for an intended change
at no strike, and edits to docs or comments after a verify need no new one.

</details>

<details>
<summary><b>My project already has failing tests. Can I use it?</b></summary>

Yes. `baseline` records the failures that exist before the work starts. `verify` fails only on new ones.

</details>

<details>
<summary><b>Is it only for small models?</b></summary>

No. Small models gain the most because they lose the plan soonest, but every model drifts on a long enough task.

</details>

<details>
<summary><b>Is it only for scientific code?</b></summary>

No. It is a software-engineering skill: features, bug fixes, refactors, migrations and performance work. For
numerical code it adds saved reference outputs and a convergence-order check, which stay out of the way
otherwise.

</details>

<details>
<summary><b>Does anything leave my machine?</b></summary>

No. sci is a local script with no network access. Only the installer downloads this repository from GitHub.

</details>

<details>
<summary><b>What does it do with git?</b></summary>

When a task is done, sci commits that task's files (`.sci/sci config set commit false` writes a patch instead).
Restore points live under `refs/sci/`. Untracked files that hold keys (`.env`, `id_rsa`, a text file with a key in
it) go into neither. sci never pushes.

</details>

<details>
<summary><b>Can it work through the night?</b></summary>

Yes. Install the [hooks](#optional-hooks) and tell your agent to run `.sci/sci config set autopilot true`. When it wants
to stop before all tasks are done and the final verify has passed, it is told the next step and goes on. After two stops
without a new result or changed code it is left alone, so it cannot spend the night on one failing test. To end it,
interrupt the agent, or tell it to switch `autopilot` off.
In pi it also tries again after a failed request, such as a usage limit or a lost connection, for about ten hours.

</details>

<details>
<summary><b>What do I do while it works?</b></summary>

Nothing, unless it asks. When a requirement is unclear, the agent parks that task with a question and carries
on with the others. At the end it gives you the report.

</details>

<details>
<summary><b>How do I update or uninstall?</b></summary>

Run the install command again, then restart your agent. Each project keeps its own copy of the tool in `.sci/`;
the agent's first command of a session brings it up to date and keeps the plan. To remove everything, run the
installer with `--uninstall`.

</details>

<details>
<summary><b>My agent runs in a sandbox or container. Does it work there?</b></summary>

Yes. Mount the installed folder, `~/.local/share/agent-skills/sci`, where the agent looks for skills, for example at
`~/.agents/skills/sci` (read-only is enough). An update then reaches the agent while it runs, and `resume` says when a
project still has an older copy. With the [hooks](#optional-hooks) on, mount it at its own path as well: they start from
there. The plan is in the project folder, so you can look at it from outside at any time: `.sci/sci status`.

</details>

<details>
<summary><b>What if a repository I cloned already has a <code>.sci/</code> folder?</b></summary>

sci does not trust it. The plan and the tool in it came from someone else, so the agent is told to start its own
plan and the folder is set aside in your git directory. Hooks never read a plan that this machine did not write.
`init --adopt` keeps a folder you brought over yourself, for example from another computer.

</details>

## Reference

<details>
<summary><b>Commands</b></summary>

Your agent runs these from the repository root as `.sci/sci <command>`; `.sci/sci help` lists every option.

| Command | What it does |
| --- | --- |
| `resume` | the goal, your words, the tasks, the active task and its changed files, ruled-out causes, notes and `NEXT:` |
| `init --objective "..."` | sets up `.sci/` (run once, as `python3 <skill folder>/scripts/sci.py init`) |
| `request -`, `request`, `request R1` | saves what you asked for, from standard input; lists it; shows one message in full |
| `task add "title" --verify "cmd" --scope PATH` | adds a task; `--inv`, `--dep` and `--why` add invariants, dependencies and context |
| `task start [ID]`, `task scope GLOB` | starts a task; widens its files |
| `task block ID --reason "..."`, `task unblock ID --answer "..."` | parks a task with a question for you; takes it up again with your answer |
| `map`, `find NAME` | a repository overview; definitions and uses of a name |
| `note "fact" --kind code`, `now "..."` | saves what the agent learned; what it is doing right now |
| `check` | runs the task's test and what failed last; after a PASS also the quick checks of earlier tasks; counts strikes |
| `lock`, `unlock FILE --reason "..."` | freezes the acceptance tests; frees one, for your review |
| `verify` | the full gate (`--quick`: guard, build and the task's test; `--fresh`: build again and reuse nothing) |
| `done -m "summary"` | locks and verifies if needed, commits the task's files, protects its tests, starts the next task; `--add FILE` takes a file that sci leaves out; `--unverified "why"` commits without a full verify, marked as such |
| `restore` | undoes this task's changes: to the last PASS, `--to start`, or `--paths FILE`; `--all` includes files outside its scope |
| `run "cmd"`, `hyp add/refute/confirm` | an experiment logged as evidence; a guess and its verdict |
| `wait`, `cancel` | collects or stops a background run |
| `golden add NAME --cmd "cmd"`, `golden check`, `order` | saves a reference output; compares with it; convergence order of numerical code |
| `baseline` | records which tests fail before the work starts |
| `out RUN --grep PATTERN`, `log` | reads a saved log; recent events |
| `review`, `report` | what needs your review; the final summary |
| `pause`, `unpause`, `config` | switches sci off and on; shows or changes settings |

</details>

<details>
<summary><b>Settings</b></summary>

`.sci/sci config` shows them; `config set KEY VALUE`, `config add` and `config remove` change them.

| Setting | Default | What it does |
| --- | --- | --- |
| `test_cmd` | detected by `init`, also in subfolders | the project's test command |
| `regress_cmd` | set by `baseline` | the suite that `verify` reruns |
| `build_cmd` | none | rebuilds when a file matching `build_globs` changes (e.g. `maturin develop`) |
| `background`, `wait_secs` | `true`, `100` | background runs; seconds before `STILL RUNNING` |
| `check_timeout`, `verify_timeout` | `900`, `3600` | seconds before a run is stopped |
| `check_budget` | `10` | seconds of the full verify that `check` runs early after a PASS, as long as they took last time; `done` reuses them. `0`: none |
| `verify_budget` | `600` | seconds that slow checks of earlier tasks may add to one verify; the slowest one beyond that waits, unless this task touched its files. It runs after at most 3 tasks and in the final verify. `0`: no limit |
| `scratch_warn_mb` | `5000` | size of `.sci/scratch` from which `done` and the report name its largest folders. `0`: never |
| `commit` | `true` | `done` commits; `false` writes a patch instead |
| `shell` | bash (Git Bash on Windows) | the shell for task commands: a path, `cmd`, `powershell` or `pwsh` |
| `test_globs`, `doc_globs`, `build_globs`, `ignore_globs` | many | which files are tests, docs and build inputs, and which sci ignores |
| `autopilot` | `false` | with the hooks, the agent goes on until all tasks are done and the final verify has passed |

</details>

<a id="install-options"></a>
<details>
<summary><b>Install options</b></summary>

**Command Prompt:**

```bat
curl -fsSLo %TEMP%\sci.ps1 https://raw.githubusercontent.com/Nag681/sci-harness/main/install.ps1 && powershell -NoProfile -ExecutionPolicy Bypass -File %TEMP%\sci.ps1
```

| Option | Effect |
| --- | --- |
| `--hooks` | adds the [optional hooks](#optional-hooks) (each config file is backed up first) |
| `--remove-hooks` | removes the hooks and keeps the skill |
| `--status` | shows what is installed where |
| `--uninstall` | removes everything the installer added |
| `--only claude,codex` | installs for these agents only |
| `--copy` | copies instead of linking |
| `--project <repo>` | puts the skill into a repository for the whole team |
| `--target <dir>` | also installs into another skills folder |
| `--dry-run` | shows the changes and makes none |

```bash
curl -fsSL https://raw.githubusercontent.com/Nag681/sci-harness/main/install.sh | sh -s -- --hooks
```

```powershell
$env:SCI_ARGS = "--hooks"; irm https://raw.githubusercontent.com/Nag681/sci-harness/main/install.ps1 | iex
```

In the Command Prompt, add options after `%TEMP%\sci.ps1`. To install a tagged version, set `SCI_REF` to one of
the [tags](https://github.com/Nag681/sci-harness/tags). From a clone: `python3 install.py <options>`.

</details>

<details>
<summary><b>Where it installs</b></summary>

The skill lives in `~/.local/share/agent-skills/sci`, and each agent gets a link to it:

| Agent | Skill folder | Hooks (optional) |
| --- | --- | --- |
| Claude Code | `~/.claude/skills/` | `~/.claude/settings.json` |
| Codex CLI | `~/.agents/skills/` | `~/.codex/hooks.json` ¹ |
| Gemini CLI | `~/.agents/skills/` | `~/.gemini/settings.json` |
| Antigravity | `~/.gemini/config/plugins/sci/` | the plugin's `hooks.json` |
| OpenCode | `~/.agents/skills/` | the plugin `~/.config/opencode/plugins/sci.js` ² |
| pi | `~/.agents/skills/` | the extension `~/.pi/agent/extensions/sci.js` |
| anything else | `--target <dir>` | |

Anything in the way that the installer did not put there is moved to `~/.local/share/agent-skills/backups/`,
never deleted. Restart running agents after installing.

¹ Codex (0.129 and newer) skips a hook until you have trusted it: start `codex`, type `/hooks` and trust the ones that run
`sci_hook.py`. They also stay off while its `config.toml` has `[features] hooks = false`; old versions need `hooks = true`.

² OpenCode has plugins and pi has extensions instead of hook commands. The file imports `scripts/opencode_plugin.mjs` or
`scripts/pi_extension.mjs` from the installed skill. The plugin works with OpenCode 1.18.29 and newer, including 2.x.
Restart OpenCode (on 2.x: `opencode service restart`) after turning the hooks on or off.

</details>

<a id="optional-hooks"></a>
<details>
<summary><b>Optional hooks</b></summary>

Off unless you install with `--hooks`, and inactive outside repositories that use sci.

| When | What happens |
| --- | --- |
| a session starts (Antigravity: also after a summary) | the agent is told where the plan is and what to do next |
| the context was summarized (Claude Code, Codex, OpenCode, pi) | the agent gets the whole state of the work, as `resume` prints it, before it does anything else |
| you send a message | your words are saved (not in Antigravity). Claude Code, Codex and Gemini CLI also give the agent a one-line reminder: goal, progress, active task, last check, next step (Antigravity: at each step) |
| before a shell command | commands that destroy work, such as `git reset --hard` and `git clean`, are blocked (the agent is told why and what to use instead) |
| after 40 tool calls (OpenCode, pi) | one line, only when files changed without a check or without an active task |
| the agent wants to stop | with `autopilot` on, it is told the next step and goes on until the final verify has passed |

The hooks never approve anything on their own; your agent's permission settings still apply.

</details>

<details>
<summary><b>What's in <code>.sci/</code></b></summary>

| Path | Holds |
| --- | --- |
| `sci`, `sci.py`, `run.py` | the referee, copied in by `init`, and what starts it |
| `state.json`, `config.json` | the plan (goal, tasks, locks, guesses, notes) and the settings |
| `HANDOFF.md` | a readable summary, rewritten after every change |
| `events.jsonl` | a diary of everything that happened |
| `runs/`, `jobs/` | the full output of every command; background runs |
| `attempts/` | failed and undone attempts, as patches |
| `golden/`, `scratch/` | saved reference outputs; the agent's experiments |

`.sci/` is listed in `.git/info/exclude`, so it is never committed. A backup of the plan, what you asked for,
and copies of the locked tests and reference outputs live inside `.git/`, so they outlast a deleted `.sci/`.

</details>

<details>
<summary><b>Windows notes</b></summary>

- Install Python from python.org or with `winget install Python.Python.3.12`.
- Without Developer Mode, agents get copies instead of links; run the installer again after updating.
- Check and verify commands run in Git Bash, so use forward slashes (`tests/test_x.py`), or
  `.sci/sci config set shell pwsh`.
- The tool is `.sci/sci` in PowerShell and Git Bash, `.sci\sci` in the Command Prompt.

</details>

<details>
<summary><b>Development</b></summary>

```bash
python3 -m unittest discover -s tests
python3 .github/readme/build.py   # redraws the README pictures
```

CI runs the tests on Linux, macOS and Windows and the install commands on every push. `SCI_SOURCE=<folder or
archive>` makes the installers work offline. Changes are listed in [CHANGELOG.md](../CHANGELOG.md).

</details>
