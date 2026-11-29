# TASK_34b — Demonstrate the proposal seam with the actual renderer

Prerequisite: TASK_34. Scope: small end-to-end seam test and usage documentation.

## Change

Add actual API example to architecture docs: capture immutable snapshot, construct standard move/split command, apply if current, then preview applied document through existing renderer. No UI feature or future matching interface. Verify session replacement through existing GUI transaction route.

## Acceptance

- Test current proposal produces expected rendered range with distinguishable output, undo restores document, stale proposal from prior session rejected; no alternate edit/render path.
- Example calls actual implemented APIs.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_proposal_preview.py tests/test_ui_document_edits.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_proposal_preview.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
