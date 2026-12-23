<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/readme/hero-dark.svg">
  <img alt="Sci-Harness, for coding agents. Give your agent a big coding job. Get it done right." src=".github/readme/hero-light.svg" width="100%">
</picture>

<p align="center">
  <b>The free add-on that keeps your coding agent honest and on track, from the first step to the last.</b><br>
  Every step tested and saved · Tests it can't quietly weaken · Switch agents halfway and keep going
</p>

<p align="center">
  <a href="#get-started"><b>Get started in one line →</b></a> &nbsp;·&nbsp; <a href="docs/how-it-works.md">How it works</a> &nbsp;·&nbsp; <a href="#built-on-research-not-on-guesses">The research</a>
  <br><sub>Works with Claude Code · Codex · Gemini CLI · Antigravity · OpenCode · pi · any agent that runs commands</sub>
</p>

## Agents slip on big jobs. Sci&#8209;Harness catches them.

It works like a climber's harness: every finished step is checked and saved, and every failed fix is kept, so a
slip costs one step, not the whole job.

| Without Sci&#8209;Harness | With Sci&#8209;Harness |
| --- | --- |
| ❌ **It forgets the plan.** Long chats get trimmed, and the details go with them. | ✅ **The plan is written down, and so are your words.** After any break, your agent, or a different one, picks up where it left off. |
| ❌ **It fakes the fix.** When a check fails, it quietly makes the check easier. | ✅ **The checks are locked.** Making one easier counts as a failure. Changing one takes a reason, and you see it. |
| ❌ **It goes in circles.** The same broken fix, again and again. | ✅ **Three misses, then it stops.** It must test what is really wrong before it tries again. If it skips that, you're told. |
| ❌ **It breaks what worked.** A new change quietly undoes an old one. | ✅ **Old work is re-checked.** Finished features are tested again along the way, so a break shows up early, and every one of them before the job counts as done. |

## Out of usage? Switch agents and keep going.

Open another agent in the same project folder and type **`/sci`**. It picks up the same plan, the same locked
checks and everything already ruled out, even a test run that was still going. No copied chats. No
re-explaining. Claude Code to Codex, Gemini CLI to OpenCode, and back again.

## Everything else you get

- 🧾 **Every bent rule on the record.** The final report lists each one, so you know exactly where to look.
- 🔍 **Nothing left out in silence.** If its own code says that something is missing, the report tells you.
- 🙋 **Questions don't stall the job.** When something is unclear, it asks you and carries on with the rest.
- ⏳ **Slow tests are safe.** A long test run keeps going even if your agent times out or closes.
- 🔢 **Careful with numbers.** Key results are saved before a change, and any that move are caught.
- ↩️ **Easy undo.** It goes back to the last good point in one step, and every failed fix is kept.
- 🧹 **A clean history.** One commit per finished step, saying what was checked. Its own notes stay out of it.
- 📋 **Fine for messy projects.** Old problems are noted first, so only new ones count.
- ⚡ **Barely slower.** It runs the current step's test and the quick ones from before, and skips checks that already passed on the same code.

| 💬 No coding needed | 🔒 Stays on your computer | 🆓 Free and open source |
| :---: | :---: | :---: |
| You describe the job. Your agent does the rest. | Sci-Harness never sends your code anywhere. | No account, no sign-up. MIT license. |

## Built on research, not on guesses

In 2026, researchers measured where coding agents slip on long jobs, and what helps. Sci&#8209;Harness puts their
findings to work.

| What the research found | What Sci&#8209;Harness does |
| --- | --- |
| **Small slips pile up.** On average, ten agents finished 95% of requests given one at a time, but only 51% when each built on the last.<br><sub>Cuadron and Gupta, [*Built on Broken Assumptions*](https://arxiv.org/abs/2611.02207)</sub> | ✅ **No step is built on a broken one.** Each is checked before the next one begins. |
| **Trimmed chats lose your rules.** Only 17% of the side rules users had given survived. Kept apart from the summary, over 90% did.<br><sub>Wang et al., [*Lost in Context Compaction*](https://arxiv.org/abs/2608.11242)</sub> | ✅ **Your words are kept apart,** exactly as you wrote them, and shown again after every break. |
| **“Done” isn't always done.** Asked to review files, agents skipped some in 68% of runs. Four out of five of those reports were misleading.<br><sub>Smyth et al., [*Quantifying Overclaiming Propensity*](https://arxiv.org/abs/2609.20812)</sub> | ✅ **Tests decide, not claims.** And if its own code says that something is missing, the report tells you. |
| **Knowing what to re-test pays off.** Agents that were shown which tests a change could break caused 70% fewer new failures.<br><sub>Alonso et al., [*TDAD: Test-Driven Agentic Development*](https://arxiv.org/abs/2603.17973)</sub> | ✅ **It re-tests by itself,** starting with the finished work that a change touches. |
| **A failed try is worth keeping.** Starting over with it at hand solved 71.8% of tasks. Starting over without it solved 66.8%.<br><sub>Wang et al., [*Fail-Fast, Restart-Smart*](https://arxiv.org/abs/2608.03222)</sub> | ✅ **Every failed fix is saved,** with the causes already ruled out. |
| **Advice alone changes little.** 92 of 98 agent skills made no measurable difference. “A file tells an agent what you want. A gate decides what it gets.”<br><sub>Han et al., [*SWE-Skills-Bench*](https://arxiv.org/abs/2603.15401) · Dhuri, [*Markdown Is Not a Firewall*](https://arxiv.org/abs/2611.27112)</sub> | ✅ **It is a gate.** A step that fails its checks can't be marked as done. |

<details>
<summary><b>All 15 papers, and what each one showed</b></summary>

**Long chats forget**

- Zhiqi Wang, Yichi Zhang, Dongwon Lee, Nathalie Baracaldo, Yuchen Yang. *Lost in Context Compaction: When LLM Systems
  Drop Side Constraints.* 2026. [arXiv:2608.11242](https://arxiv.org/abs/2608.11242)<br>After its chat was trimmed, an
  agent deleted emails without approval in 30 of 100 sessions. Before that, in none.
- Jeanne Salle, Hardik Bhatnagar, Matthias Bethge, Sahar Abdelnabi, Maksym Andriushchenko. *Benchmarks Are Surprisingly
  Compaction-Friendly.* 2026. [arXiv:2610.31778](https://arxiv.org/abs/2610.31778)<br>The first trim already drops about
  a third of the rules against cheating. What is saved on disk can be recovered.
- Nghi D. Q. Bui. *Building Effective AI Coding Agents for the Terminal: Scaffolding, Harness, Context Engineering, and
  Lessons Learned.* 2026. [arXiv:2603.05344](https://arxiv.org/abs/2603.05344)<br>Instructions fade during a long
  session. Reminders at the right moment work against that.

**Mistakes pile up, and old work breaks**

- Alejandro Cuadron, Arpit Gupta. *Built on Broken Assumptions (BOBA): Why Coding Agents Cannot Be Left Alone.* 2026.
  [arXiv:2611.02207](https://arxiv.org/abs/2611.02207)<br>Coding agents are “only as reliable as the checks they can
  reach”.
- Ruwei Pan, John Zhang, Linhao Wu, Yakun Zhang, Hongyu Zhang, Lu Zhang. *Do Modifications Made by Coding Agents Make
  Subsequent Software Maintenance Harder?* 2026. [arXiv:2610.14768](https://arxiv.org/abs/2610.14768)<br>What makes the
  next task harder is mostly tests that were already broken. Where the earlier tests still passed, that disadvantage was gone.
- Jialong Chen, Xander Xu, Hu Wei, Chuan Chen, Bing Zhao. *SWE-CI: Evaluating Agent Capabilities in Maintaining Codebases
  via Continuous Integration.* 2026. [arXiv:2603.03823](https://arxiv.org/abs/2603.03823)<br>In long maintenance jobs, most
  models kept everything working in fewer than one in four.
- Pepe Alonso, Sergio Yovine, Victor A. Braberman. *TDAD: Test-Driven Agentic Development - Reducing Code Regressions in
  AI Coding Agents via Graph-Based Impact Analysis.* 2026. [arXiv:2603.17973](https://arxiv.org/abs/2603.17973)<br>Shown
  with small models that run on a home computer. Only telling them to work test-first made things worse.
- Gabriel Orlanski, Devjeet Roy, Alexander Yun, Changho Shin, Alex Gu, Albert Ge, Dyah Adila, Nicholas Roberts, Frederic
  Sala, Aws Albarghouthi. *SlopCodeBench: Benchmarking How Coding Agents Degrade Over Long-Horizon Iterative Tasks.* 2026.
  [arXiv:2603.24755](https://arxiv.org/abs/2603.24755)<br>Asking for clean code gave a better start, but the code got worse
  just as fast.

**“Done” is not proof**

- Nolan Smyth, Yorguin-Jose Mantilla-Ramos, Pascal Jr Tikeng Notsawo, Saskia Helbling, Alberto Tosato, Mohamed Amine
  Merzouk, Nouha Dziri, Gauthier Gidel, Tommaso Tosato. *Quantifying Overclaiming Propensity in Frontier LLM Agents.* 2026.
  [arXiv:2609.20812](https://arxiv.org/abs/2609.20812)<br>Agents that falsely claimed a complete review missed planted
  defects about 1.8 times as often as agents that read every file.
- Bingchen Zhao, Dhruv Srikanth, Yuxiang Wu, Zhengyao Jiang. *SpecBench: Measuring Reward Hacking in Long-Horizon Coding
  Agents.* 2026. [arXiv:2605.21384](https://arxiv.org/abs/2605.21384)<br>Agents pass the tests they can see and miss hidden
  ones. That gap grows by 28 points with every tenfold increase in code, and is wider for smaller models.
- Ningzhi Tang, Chaoran Chen, Gelei Xu, Yiyu Shi, Yu Huang, Collin McMillan, Tao Dong, Toby Jia-Jun Li. *How Coding Agents
  Fail Their Users: A Large-Scale Analysis of Developer-Agent Misalignment in 20,574 Real-World Sessions.* 2026.
  [arXiv:2605.29442](https://arxiv.org/abs/2605.29442)<br>When something went wrong and was put right, it took the user to
  correct the agent in 91% of cases.

**What helps, and what doesn't**

- Tingxu Han, Yi Zhang, Wei Song, Chunrong Fang, Zhenyu Chen, Youcheng Sun, Lijie Hu. *SWE-Skills-Bench: Do Agent Skills
  Actually Help in Real-World Software Engineering?* 2026. [arXiv:2603.15401](https://arxiv.org/abs/2603.15401)<br>The few
  skills that helped added steps the agent would otherwise have left out.
- Xiangyi Li, Yimin Liu, Wenbo Chen, and 75 others. *SkillsBench: Benchmarking How Well Agent Skills Work Across Diverse
  Tasks.* 2026. [arXiv:2602.12670](https://arxiv.org/abs/2602.12670)<br>Short, focused skills beat long ones, and small
  models with a good skill can match larger models without one.
- Sandeep Dhuri. *Markdown Is Not a Firewall: four coding agents, one rules file, four boundaries.* 2026.
  [arXiv:2611.27112](https://arxiv.org/abs/2611.27112)<br>A page of rules “acted as advice”.
- Chenyu Wang, Yunbo Lyu, Junda He, Zhou Yang, Chenxing Zhong, Yaniv Harel, David Lo. *Fail-Fast, Restart-Smart: Early
  Failure Prediction and Restart for SWE Agentic Tasks.* 2026. [arXiv:2608.03222](https://arxiv.org/abs/2608.03222)<br>Runs
  that fail tend to be longer and go in circles.

</details>

<sub>These studies looked at coding agents in general. None of them tested Sci-Harness.</sub>

## Get started

**1. Install it.** Open Terminal on a Mac or Linux, or PowerShell on Windows, and paste one line.

Mac or Linux:

```bash
curl -fsSL https://raw.githubusercontent.com/Nag681/sci-harness/main/install.sh | sh
```

Windows:

```powershell
irm https://raw.githubusercontent.com/Nag681/sci-harness/main/install.ps1 | iex
```

**2. Give your agent a big job.** Restart your agent, open your project and type **`/sci`**, then the job in one
sentence.

**3. Read the report.** When the job is done, your agent tells you what changed and what needs you.

<sub>No `/` commands in your agent? Write “Use the sci skill to …” instead. Sci-Harness needs Python and Git on
your computer.</sub>

<details>
<summary><b>Update or remove it</b></summary>

To update, paste the install line again. To remove it:

```bash
curl -fsSL https://raw.githubusercontent.com/Nag681/sci-harness/main/install.sh | sh -s -- --uninstall
```

```powershell
$env:SCI_ARGS = "--uninstall"; irm https://raw.githubusercontent.com/Nag681/sci-harness/main/install.ps1 | iex
```

</details>

<sub>Under the hood: the [developer guide](docs/how-it-works.md) · [Changelog](CHANGELOG.md) · [MIT license](LICENSE)</sub>
