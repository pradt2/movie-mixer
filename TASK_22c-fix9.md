# TASK_22c-fix9 — Establish the small-project resource baseline first

Prerequisite: TASK_22c-fix8.
Scope: scripts/desktop_checks/long_project.py only.

## Change

Currently run() installs the 843-clip project, exercises responsiveness,
then check_caches_and_footprint measures long before installing small.
A persistent worker leak from the long workload could therefore contaminate
the small baseline. Move the existing footprint comparison ahead of the
first long-project installation. Install and measure the existing 30-clip
subset first, then install and measure the full project in the same window.
Leave the full document in place for responsiveness, render and persistence
checks. Constructing the pure long Project in memory before measuring small
is fine; installing or exercising it in the window is not.

Retain the matched viewport, active/settled observations, existing allowance
derived from subprocess reader concurrency, and all existing checks. Make
the printed order and clip counts explicit. Do not add another benchmark,
change app worker policy or reinstate the absolute 16-thread limit.

## Acceptance

- Actual log shows small active/settled measurements before the first
  installation of the long project, then long active/settled measurements.
  The measured growth is within the existing justified allowance.
- The same long-project script performs its remaining checks on the full
  project and exits 0. If growth is unexplained or a check fails, report
  BLOCKED rather than choosing a different baseline or tolerance.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/long_project_check.py` once and lint changed Python. Record evidence and commit. No repeat of TASK_22c-verify2.
