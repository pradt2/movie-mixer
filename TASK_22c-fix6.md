# TASK_22c-fix6 — Test bounded resource growth rather than a fixed OS thread count

Prerequisite: TASK_22c-fix5. Scope: scripts/desktop_checks/long_project.py footprint check only; no product changes.

## Problem and reviewer decision

The old check at check_caches_and_footprint says thread usage must not grow per clip/track but measures one instantaneous process-wide count <= 16. At 14e1535 the count was 18, with no import workers remaining; two process-runner reader threads were active. Qt/native backend threads are included and live work can move the count by two. This is not evidence of unbounded growth. Reviewer authorises replacing the incorrect acceptance metric, not increasing its limit from 16 to 18.

## Change

Reuse the existing long-project scene, one smaller valid project drawn from it and the same real window/source catalogue/track layout. Compare thread/process footprint at comparable warmed, active and settled states under the same bounded inspection/decoration workload, rather than a single sample taken during arbitrary work. Keep measurement simple using the existing /proc and child-count helpers; no native profiling framework.

Record per-size clip counts, observed total OS thread counts/peaks, live child counts and app-owned worker/queue bounds. Check that increasing clips by a large factor does not increase background work concurrency proportionally. Use matched-state differences with a small explicitly justified fixed allowance derived from actual owner/runner concurrency (e.g. two readers per active child), not chosen to fit the observed counts. Unknown native threads are reported as such, not attributed to a specific worker without evidence. Do not fake measurements when /proc is unavailable. If the comparison shows unexplained growth, mark BLOCKED.

Retain all existing queue/cache/child-process checks and meaningful render/persistence assertions. Keep the old absolute 16 and latest readings as historical telemetry, not a pass gate. Do not retire more workers or alter product scheduling in this task.

## Acceptance

- Actual small/long measurements in comparable states are reported (at least one observed active background job in each active phase, and settled samples taken before window close). Observed worker/child concurrency stays bounded by the fixed ownership policy, rather than scaling with clip count. Any difference allowance is explained independently of the observed totals.
- Existing long-project script still performs its full checks, exits 0 on successful corrected resource criterion, and does not hide a true resource violation.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/long_project_check.py` once and lint changed Python. Record succinct evidence and commit.
