# TASK_19e — Release owned selected-stream extraction directories

Prerequisite: TASK_19d. Scope: media/extractor.py and SourceViewer selected-preview ownership.

## Change

Remove unique tool-created ve_preview_* directories when no longer needed after release, cancellation or obsolete result. Track ownership explicitly; never remove a supplied out_dir or unrelated files. An extraction currently used by the player remains until its source is released. No general cache retention or eviction.

## Acceptance

- Successful replacement, obsolete completion and cancelled/failed extraction remove only owned temporary files and now-empty owned directories.
- Current player source survives until release; caller-supplied directory, sentinel file and imported media survive.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_extractor.py tests/test_source_preview_async.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
