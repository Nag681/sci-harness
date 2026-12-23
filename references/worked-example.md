# Worked example: a Verlet integrator, start to finish

A real session, recorded with sci 3.5.0. `...` marks what was cut: long test output and most of the
`[sci] ... NEXT:` lines. The repository is a toy: `orbit/integrators.py` has `euler()` and `run()` for the harmonic
oscillator x'' = -x. Copy the pattern, not the numbers.

## 1. Start

```
$ python3 ~/.local/share/agent-skills/sci/scripts/sci.py resume
REFUSED: sci is not set up in /home/me/orbit yet.
DO: python3 ~/.local/share/agent-skills/sci/scripts/sci.py init --objective "<the user's request, in their own words>"

$ python3 ~/.local/share/agent-skills/sci/scripts/sci.py init --objective "Add a velocity Verlet integrator that conserves energy; keep Euler results unchanged"
sci 3.5.0 initialized in /home/me/orbit
  ...
  test_cmd: .venv/bin/python -m pytest -q
  ...

$ .sci/sci request - <<'END_REQUEST'
Add a velocity Verlet integrator next to euler(). Energy error below 1e-4 after 10000 steps at dt=0.01.
The Euler results must not change. Then show the Verlet energies in energy_demo.py too.
END_REQUEST
Saved. `.sci/sci resume` shows it from now on, also after a summary.
```

## 2. Plan: look around, write facts down, capture today's numbers

```
$ .sci/sci find run
5 matches for 'run' in 3 files.
DEFINITIONS (likely):
  orbit/integrators.py:8: def run(step, x, v, dt, n):
USAGES by file (most first):
  energy_demo.py (2): lines 1, 4
  tests/test_euler.py (2) [test]: lines 2, 6
  orbit/integrators.py (1): lines 8
Read only the relevant ranges (about 80 lines around each line number), not whole files.

$ .sci/sci note "integrators: orbit/integrators.py; step(x, v, dt) -> (x, v); run() loops n steps" --kind code
$ .sci/sci note "nondimensional: omega = 1, energy = 0.5*(x^2 + v^2)" --kind units
```

"The Euler results must not change": a golden output holds them. Its command calls only the Euler code, which no task
will edit. Then the baseline: which tests fail already?

```
$ .sci/sci golden add euler_energy --cmd ".venv/bin/python -c 'from orbit.integrators import euler, run; x, v = run(euler, 1.0, 0.0, 0.01, 1000); print(x, v, 0.5 * (x * x + v * v))'"
Golden euler_energy recorded: 3 numbers, rtol=1e-12 atol=0 (reproducible across 2 runs).

$ .sci/sci baseline
PASS baseline: exit 0 in 0.1s | log .sci/runs/0003-baseline.log
...
Baseline is green: any failure of this suite later is a regression.
```

Two small tasks cover the whole request. Each has a check of its own (one test file), a scope, and invariants that are
numbers, not wishes:

```
$ .sci/sci task add "Add velocity Verlet step" --verify ".venv/bin/python -m pytest -q tests/test_verlet.py" --scope orbit/integrators.py --scope tests/test_verlet.py --inv "energy error < 1e-4 after 10000 steps at dt=0.01" --inv "2nd order in dt"
$ .sci/sci task add "Report Verlet energies in energy_demo.py" --verify ".venv/bin/python -m pytest -q tests/test_energy_demo.py" --scope energy_demo.py --scope tests/test_energy_demo.py --dep T1
$ .sci/sci task start
T1 [active] Add velocity Verlet step
  ...
```

## 3. The acceptance test first, then lock it

`tests/test_verlet.py` turns both invariants into assertions:

```python
def test_energy_bounded():
    x, v = run(verlet, 1.0, 0.0, 0.01, 10000)
    assert abs(energy(x, v) - 0.5) < 1e-4


def test_second_order():
    errs = [abs(run(verlet, 1.0, 0.0, 1.0 / n, n)[0] - math.cos(1.0)) for n in (50, 100)]
    p = math.log(errs[0] / errs[1]) / math.log(2.0)
    assert p > 1.8
```

```
$ .sci/sci check
FAIL check T1: exit 2 in 0.2s | log .sci/runs/0004-check-T1.log
  ...
  | E ImportError: cannot import name 'verlet' from 'orbit.integrators' (orbit/integrators.py)
  ...
[sci] T1 "Add velocity Verlet step" | check FAIL 0s ago | strikes 0/3 | NEXT: If the check fails for the expected reason (feature missing, not a broken test), lock the acceptance tests: `.sci/sci lock`, then implement in small steps.

$ .sci/sci lock
Locked for T1: tests/test_verlet.py
```

It fails because `verlet` does not exist yet. That is the expected reason, so it can be locked.

## 4. Three failed fixes, then STOP

The first version updates the velocity as Euler does (`v_new = v + dt * a`). The next two were guesses:
`v + dt * (a + 0.0)` and `v + 0.5 * dt * a`.

```
$ .sci/sci check
!!! STOP is active for T1 (details at the end of this output).
FAIL check T1: exit 1 in 0.1s | log .sci/runs/0007-check-T1.log
  ...
  | E assert -0.015325831227916953 > 1.8
  ...
!!! STOP: 3 failed fix attempts in a row. Do NOT edit code now.
!!! 1) .sci/sci hyp add "<specific, testable cause>"  (at least 2 hypotheses)
!!! 2) test each with a tiny experiment, not a code fix: .sci/sci run "python3 .sci/scratch/probe.py"
!!! 3) .sci/sci hyp refute H<n> "<evidence>"  or  .sci/sci hyp confirm H<n> "<evidence>"
!!! Then fix only the confirmed cause. Undo bad edits with: .sci/sci restore
```

## 5. Two hypotheses, one experiment

Each hypothesis names a line of code and says what a measurement will show:

```
$ .sci/sci hyp add "velocity update ignores a(t+dt): should be v + 0.5*dt*(a(t) + a(t+dt))"
$ .sci/sci hyp add "position update has the wrong dt^2 coefficient"
```

One step with dt = 0.1 from x = 1, v = 0 tests both. `.sci/scratch/probe.py` prints each value next to the one that
velocity Verlet requires; the script computes it, no mental math:

```python
x1, v1 = verlet(x, v, dt)
a0, a1 = -x, -x1
print("x1", x1, "expected", x + dt * v + 0.5 * dt * dt * a0)
print("v1", v1, "expected", v + 0.5 * dt * (a0 + a1), "| using a(t) only:", v + 0.5 * dt * a0)
```

```
$ .sci/sci run ".venv/bin/python .sci/scratch/probe.py"
run 8: exit 0 in 0.0s | log .sci/runs/0008-run-T1.log
  | x1 0.995 expected 0.995
  | v1 -0.05 expected -0.09975 | using a(t) only: -0.05

$ .sci/sci hyp confirm H1 "run 8: v1 = -0.05 equals the a(t)-only value; Verlet needs -0.09975"
H1 confirmed.
STOP cleared: strikes reset. Fix only what the evidence supports (confirmed: H1).

$ .sci/sci hyp refute H2 "run 8: x1 = 0.995 matches x + dt*v + 0.5*dt^2*a"
H2 refuted.
[sci] T1 "Add velocity Verlet step" | check FAIL 0s ago | strikes 0/3 | NEXT: Fix the confirmed cause (H1: velocity update ignores a(t+dt): should be v + 0.5*dt*(a(t) + a(t+dt))), then `.sci/sci check`.
```

## 6. Fix the confirmed cause, then `done`

```python
    a_new = -x_new
    v_new = v + 0.5 * dt * (a + a_new)
```

```
$ .sci/sci check
PASS check T1: exit 0 in 0.1s | log .sci/runs/0009-check-T1.log
...
PASS, run early because they are quick: regression suite, golden euler_energy (0.1s). `done` reuses them.
...

$ .sci/sci done -m "feat(orbit): add velocity Verlet integrator"
PASS task T1: reused (passed on identical code 0s ago)
PASS golden euler_energy: reused (passed on identical code 0s ago)
PASS regression suite: reused (passed on identical code 0s ago)
VERIFY PASS
DONE T1: Add velocity Verlet step | commit bf37aeddb7
  files: orbit/integrators.py, tests/test_verlet.py
  protected tests (later tasks must not change them): tests/test_verlet.py
Started the next task:
T2 [active] Report Verlet energies in energy_demo.py
  ...
  Ruled out earlier (tested and false; do not re-test): position update has the wrong dt^2 coefficient
THE HUMAN ASKED (their own words; what they said last counts most):
  ...
```

## 7. T2, interrupted by a compaction

The test for T2 was written, seen to fail and locked, and the plan saved:

```
$ .sci/sci now "test written and locked; next: add verlet lines to energy_demo.py, then check"
```

Here the conversation was summarized. The first command afterwards is always the same:

```
$ .sci/sci resume
=== .sci/sci resume | session 2 | main @ bf37aedd | 1 changed/untracked files | sci 3.5.0 ===
OBJECTIVE: Add a velocity Verlet integrator that conserves energy; keep Euler results unchanged
PROGRESS: 1/2 done, 0 blocked, 0 todo
  [x] T1 Add velocity Verlet step
  [>] T2 Report Verlet energies in energy_demo.py  <- ACTIVE
ACTIVE T2: Report Verlet energies in energy_demo.py
  verify: .venv/bin/python -m pytest -q tests/test_energy_demo.py
  scope : energy_demo.py, tests/test_energy_demo.py
  locked: tests/test_energy_demo.py
  changed since it began: tests/test_energy_demo.py
  last check: FAIL 1s ago | strikes 0/3 | verify: never
  failing: tests/test_energy_demo.py::test_demo_reports_verlet_energy
  doing (1s ago): test written and locked; next: add verlet lines to energy_demo.py, then check
NOTES (2; all in .sci/HANDOFF.md):
  N2 [units] nondimensional: omega = 1, energy = 0.5*(x^2 + v^2)
  N1 [code] integrators: orbit/integrators.py; step(x, v, dt) -> (x, v); run() loops n steps
GOLDENS: euler_energy OK
BASELINE: 0 known pre-existing failures (not your job unless a task says so)
THE HUMAN ASKED (their own words; what they said last counts most):
  R1 [12-23] "Add a velocity Verlet integrator next to euler(). Energy error below 1e-4 after 10000 steps at dt=0.01. The Euler results must not change. Then show the Verlet energies in energy_demo.py too."
NEXT: Fix the code (not the tests), then `.sci/sci check`. Strike 0/3.
```

The goal, the human's words, the task, the locked test, the failing test and the plan are all there. The rest is one
more edit:

```
$ .sci/sci check
PASS check T2: exit 0 in 0.1s | log .sci/runs/0013-check-T2.log
...
PASS, run early because they are quick: regression suite, golden euler_energy (0.1s). `done` reuses them.
...

$ .sci/sci done -m "feat(demo): report Verlet energies"
note: the regression suite runs the tests of T1, so their checks do not run separately.
PASS task T2: reused (passed on identical code 0s ago)
PASS golden euler_energy: reused (passed on identical code 0s ago)
PASS regression suite: reused (passed on identical code 0s ago)
VERIFY PASS
DONE T2: Report Verlet energies in energy_demo.py | commit cee6931c72
...
[sci] no active task | NEXT: All tasks done and the final verify passed. Is everything done that the human asked for (`.sci/sci request`)? If not: `.sci/sci task add`. If so: `.sci/sci report`, and give the human the report with every NEEDS YOUR REVIEW item.
```

## 8. Finish

Everything in R1 is done: the integrator, its energy error, unchanged Euler results, the demo. So the human gets the
report:

```
$ .sci/sci report
# .sci/sci report

Objective: Add a velocity Verlet integrator that conserves energy; keep Euler results unchanged
Tasks: 2/2 done, 0 blocked, 0 todo

- T1 [done] Add velocity Verlet step (commit bf37aeddb7)
- T2 [done] Report Verlet energies in energy_demo.py (commit cee6931c72)
...
Last verify: PASS 0s ago
Goldens: euler_energy OK
...
```
