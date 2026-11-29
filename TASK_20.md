# TASK_20 — Synchronise the composition-still mailbox

Prerequisite: TASK_19e. Scope: StillWorker request/take/cancellation in ui/render_worker.py.

## Change

Use a small lock around publishing, taking and clearing the pending request and cancellation token. Do not hold it during decode or queued signal delivery. At most one active and one latest pending request; cancel superseded work, including a request cleared before launch. Leave UI result acceptance to 20b.

## Acceptance

- Barrier interleaves worker take and concurrent replacement: newest request is not erased and cancelled work cannot monopolise the queue.
- Flood requests while a fake decode is blocked; bounded pending state, active cancellation observed, releasing worker runs latest request only.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_still_mailbox.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_still_mailbox.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
