# TASK_22c-fix7 — Remove the known still-mailbox test timing trap

Prerequisite: TASK_22c-fix6. Scope: tests/test_still_mailbox.py only.

## Change

The checkpoint records an intermittent failure in test_a_replacement_offered_during_a_take_survives_it_and_stops_the_superseded_decode. Its _TakePausable rendezvous is currently armed after controller.request(), so a fast worker can take/clear before the test has armed the observation. Arm the existing rendezvous before publication, or otherwise establish this same interleave deterministically. Keep the actual lost-update/cancellation discriminator, not merely a wait with a longer timeout. Reuse the existing fake and barriers; do not change product scheduling or add another harness.

## Acceptance

- The barrier necessarily observes the intended take and replacement; the existing assertions still prove newest request survives and old decode cancels. Fix the test race, not the contract.
- Both existing mailbox checks exit 0. If a genuine mailbox failure is uncovered, record BLOCKED and request a separate product assignment.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_still_mailbox.py` and lint changed Python. No repeated soak or mutation run. Record concise evidence and commit.
