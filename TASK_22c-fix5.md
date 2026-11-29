# TASK_22c-fix5 — Make existing shutdown-check deletion evidence truthful

Prerequisite: TASK_22c-fix4. Scope: scripts/shutdown_check.py and scripts/desktop_checks/driver.py close helper; no product changes.

## Change

The checkpoint's delete mode uses win.deleteLater() followed by G.pump(), whose implementation only calls processEvents(). That does not guarantee actual destruction (fix3/fix4). The shared driver.close_window also ignores the window's bool shutdown result. Use the established release-before-delete ordering, explicitly deliver DeferredDelete to successfully released windows, and check actual destruction. In the driver, keep a window owned and report a failed release rather than dropping it; use existing bounded event-loop wait/retry mechanism if required.

Keep shutdown_check's separate historical exit mode, which deliberately leaves stopped windows for interpreter teardown; report it honestly, not as proof of earlier destruction. Do not change the scenario mix, resource limits, timeout or exit-status semantics. No new harness.

## Acceptance

- A direct shutdown_check delete-mode worker run confirms actual destruction and exits 0 after the real owners have stopped; failed release cannot be reported as destruction.
- One existing unattended check that closes/reopens a window proves the driver still works; no running worker or child is discarded at close.

Run `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/shutdown_check.py --iterations 1` (the parent prepares the fixture and executes the bare/delete scenario) and `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/ab_workflow_check.py` once. Lint changed Python. The repeated shutdown and full suite belong to verify2.
