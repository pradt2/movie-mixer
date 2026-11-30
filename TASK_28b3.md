# TASK_28b3 — Attach prepared audio storage to the existing preview lifecycle

Prerequisite: TASK_28b2.
Scope: MainWindow preview creation, Free Cache and successful owner shutdown.

## Change

Create one private PreparedAudioCache per window, pass it to
prepare_preview in the existing composition preview request path. Only
the existing preview worker prepares/reads audio; no GUI-thread decoding,
new worker, new playback path or new generation logic. Composition
completion remains gated by the existing session/request generation.
The cache stores only checked content keys, not session/viewer state:
edits and New/Open cannot reuse changed inputs. Keeping unchanged
content across requests is intentional; no cross-window sharing.

Free Cache retires prepared entries with 28b-clear (after voiding
the current preview request); do not wait on the GUI thread. Close
prepared storage in _release_owned_media_and_cache only after the
existing owners joined. Do not delete leased files or treat
VIDEO_EDITOR_KEEP_PREVIEWS as permission to adopt prepared files.
Preserve existing PreviewCache/viewer contracts; TASK_32 owns their pins.

## Acceptance

- Reuse existing GUI preview test doubles: two requests receive the same
  store; Free Cache withdraws the request and retires its data without
  deleting leased/in-progress paths during use. A real window shutdown
  regression checks prepared storage closes after the preview owner
  releases; unrelated/user files survive, existing stale completion gate
  preserved. No new concurrency harness.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_preview_gui.py tests/test_preview_generation.py tests/test_window_shutdown.py` and lint changed Python. Commit and stop.
