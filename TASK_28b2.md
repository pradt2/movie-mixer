# TASK_28b2 — Bound independent late audio previews

Prerequisite: TASK_28b1. Scope: audio range preflight for independent previews.

## Change

Use 28a cost measurement; where existing exact processing is already bounded, document that path. Otherwise choose a simple explicit cost limit for the clip-start fallback and refuse expensive independent previews with actionable guidance. Only permit bounded preroll if 28 reference proves exact sample placement and numeric tolerance at supported rates/codecs. No cross-job processed-slice cache or new audio engine.

## Acceptance

- Cheap preview renders and matches contiguous reference; known costly case returns promptly with refusal or verified bounded processing (assert actual processed extent, not only elapsed time).
- A normal supported long film clip (including 24/25 or 25/24 rate correction and a lossy source) yields a correct short preview near the end, with measured processed extent and latency. Reuse or extend 28a's inexpensive long audio fixture; no long video encoding. Refusal for a normal case is BLOCKED, not acceptance; report cost and request a narrow strategy correction.
- Cancellation preserved; no silent approximation to fades or sync.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_audio_preview_bounds.py tests/test_render_preview.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_audio_preview_bounds.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
