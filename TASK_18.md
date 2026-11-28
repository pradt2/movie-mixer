# TASK_18 — Pass cancellation to a relink probe

Prerequisite: TASK_17c. Scope: `media/relink.py` and
`tests/test_project_relink.py`.

## Change

Give `probe_replacement` an optional cancellation Event and pass it to
`probe_file`, which already owns the cancellable child. Treat cancellation
(the existing ffprobe cancellation result, or a set token) as a distinct
exception (`RelinkCancelled`, a subclass of RelinkError), not an asset
carrying an ordinary probe error. No
changes to replacement validation, RelinkPlan, stream addressing or the
document command. Existing synchronous callers continue to work.

This is just the adapter needed by TASK_18b; do not move the GUI call yet.

## Acceptance

One adapter test supplies a fake probe that observes the same Event and
returns the existing cancelled result. Verify that no replacement Asset or
RelinkPlan is returned and cancellation is distinguishable from an invalid
replacement. Existing relink validation and undo tests pass.

Run only `python -m pytest -q tests/test_project_relink.py` and lint changed
Python files. No separate subprocess test: its cancellation is already tested.
Record and commit before TASK_18b.
