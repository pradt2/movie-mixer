# TASK_27 — Assemble audio from range-local track streams

Prerequisite: TASK_26b. Scope: audio graph construction only; preserve TASK_11 source processing.

## Change

Concatenate processed per-track clip contributions in time order and actual gaps/tail, then sum equal-span track streams. Use integer global output-sample positions and exact gaps/rebase; no one-full-duration padded stream per clip. Keep clip fades, tempo, gain and clipping warnings; capture short old-graph decoded PCM reference before changing graph, using same fixture. Do not touch chunk planning.

## Acceptance

- Real decoded PCM comparison covers stagger, silence, fades, overlap, different source sample rates, fractional position and retime: exact sample count and measured samples within existing documented tolerance.
- Graph test confirms 100+ clips do not each feed full-duration silence to amix; compare actual branch count/time/memory using dense_audio baseline.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_render_graph.py tests/test_render_audio_timing.py` and lint changed Python files. Run `PYTHONPATH=src python scripts/diagnostics/dense_audio.py` once after change.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
