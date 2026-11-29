# TASK_35 — Define reproducible Linux verification in CI

Prerequisite: TASK_34b. Scope: CI configuration and local verification documentation only.

## Change

Add Linux GitHub Actions using supported Python >=3.12, PySide6 offscreen and FFmpeg/FFprobe, required codecs and version reporting. Specify pytest, ruff, short synthetic A/B and shutdown harness; no heavy benchmark/real-desktop requirements in CI. Explicit worktree PYTHONPATH=src, environment and dependencies. Capture logs/status, count skips, no broad xfail/skip.

## Acceptance

- Config calls documented commands and fails on failed process; print versions and preserve logs. Validate config syntax and locally run version/preflight commands.
- Do not claim CI is green absent actual runner outcome; full local command execution is 35b.

Run the documented environment preflight and a local YAML parse (or installed workflow validator), report actual results. Do not run full suite in this task.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
