# TASK_28c — Measure late picture and still work

Prerequisite: TASK_28b4 (reviewer has authorised resume). Scope: diagnostics only; no sampling contract changes.

## Change

Use existing picture_phase.py (showinfo_stamps/render_side and existing
picture reference fixture helpers). Add only the small reusable late-range
case needed by 28d. Generate one tiny-resolution ordinary long-GOP source
with distinguishable frames; compare an early/late render and corresponding
stills against known whole/short reference at global frame indices. Reuse
one existing VFR fixture for legal/tail boundary identity. Record wall time,
actual child/input seek/read bounds and decoded frame counts where obtainable
using the existing showinfo path. No new observer, profiler or matrix;
instrument only the single needed counter if not available already.
State separately inferred bounds and observed work; missing required
extent evidence is BLOCKED, not a bounded-decode claim. No long 4K encode.

## Acceptance

- Record repeatable early/late measurement and identity comparisons. Say which existing paths are bounded, which require fallback/refusal and why. Red identity comparison is diagnostic and blocks optimisation without reviewer direction.

Create and run `PYTHONPATH=src python scripts/diagnostics/picture_ranges.py` once; lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
