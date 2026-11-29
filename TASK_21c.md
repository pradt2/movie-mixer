# TASK_21c — Cancel the remaining picture capability probe

Prerequisite: TASK_21b. Scope: media/capability.py and render/still capability call sites.

## Change

Use the TASK_13 process runner for the outstanding capability subprocess. Thread existing cancellation token through preflight without changing unsupported-format decisions or messages. Don't cache a cancellation as capability refusal.

## Acceptance

- Blocked fake probe sees cancellation and returns promptly as cancellation, not unsupported media; next same query can succeed.
- Existing HDR/interlaced capability accept/refuse checks remain unchanged.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_picture_cancellation.py tests/test_picture_capability.py tests/test_probe_capability.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
