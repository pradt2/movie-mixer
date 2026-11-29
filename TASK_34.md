# TASK_34 — Capture and apply proposed edits through DocumentSession

Prerequisite: TASK_33. Scope: project/document.py and document-level tests.

## Change

Expose immutable EditorDocument snapshot with a session epoch and monotonically changing revision/token. Accept a proposed ordinary DocumentCommand only if both captured identity and revision still current, then apply through existing validation/history. Conservative invalidation for every edit/relink/undo/redo/New/Open, even equal snapshots. No matcher or correspondence storage.

## Acceptance

- Current move/split produces one existing undo entry and undo restores document; stale after edit/relink/undo/redo/session replacement (including equal snapshots) leaves history, document and dirty state unchanged.
- Invalid command leaves same state and reports existing validation error.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_document_session.py tests/test_core_commands.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
