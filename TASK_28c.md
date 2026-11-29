# TASK_28c — Measure late picture and still work

Prerequisite: TASK_28b2. Scope: diagnostics only; no sampling contract changes.

## Change

Extend existing picture diagnostics with long synthetic ordinary/long-GOP sources and VFR edge. At distant seeks measure actual decode/read extent, process count and time for render range and still, not just runtime. Compare identities with whole/short reference at exact global frame indices and legal/tail boundaries.

## Acceptance

- Record repeatable early/late measurement and identity comparisons. Say which existing paths are bounded, which require fallback/refusal and why. Red identity comparison is diagnostic and blocks optimisation without reviewer direction.

Create and run `PYTHONPATH=src python scripts/diagnostics/picture_ranges.py` once; lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
