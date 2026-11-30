# TASK_30b — Refuse insufficient staging space and clean up ENOSPC

Prerequisite: TASK_30a. Scope: exporter disk policy and publication failure handling.

## Change

Use 30a estimate before staging and between pieces; check remaining work and free space on actual staging and destination filesystems, combining requirements when they share a filesystem. Do not double-count intermediates or prepared-preview entries already on disk. Keep the prepared store's independent reservation/free-space policy; handle ENOSPC safely if concurrent jobs consume capacity. Handle exhausted disk with actionable diagnostic, cleanup all owned intermediate/slice files and preserve existing destination. Safe refusal for insufficient capacity is the chosen policy in this task; do not add streaming or change codec/join behavior. If TASK_30a shows an ordinary feature-length 4K mix cannot fit the agreed budget, record it as a readiness blocker and request a narrow bounded-staging corrective assignment, rather than claiming that refusal fulfils the project goal.

## Acceptance

- Fake insufficient budgets before start and between pieces, plus simulated ENOSPC: refusal/failure before publication, original destination identical, owned files gone.
- Short real forced-chunk render with adequate capacity decodes with unchanged frame/sample counts.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_disk_policy.py tests/test_render_exporter.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_disk_policy.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
