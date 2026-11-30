# AGENTS.md — Python video editor

## Mission

Build a small, usable, non-destructive desktop video editor. The motivating workflow is to combine audio and video from different editions of a film, whose timings, cuts, ordering and quality may differ. First make this possible entirely by manual editing. Only afterwards introduce content-aware assistance. This is not a full professional NLE, a dubbing-only utility, or a batch synchronisation script.

All media assets and their streams are peers. No asset is inherently the reference, the best picture or the correct soundtrack. The output has its own timeline and may incorporate any portion of any asset. Audio and picture can be chosen and edited independently; multiple audio tracks can contribute simultaneously. Do not infer a preferred source from resolution, filename, language or import order.

## Agent workflow — one task, one commit

Each task is a separate assignment, a separate worker context and a separate
commit. The task's **Acceptance** section defines the verification obligation;
it is not an invitation to audit the rest of the system. The existing product
contracts remain in force.

### Coordinator (batch execution)

Use one fresh subagent for each task, **strictly sequentially**. The local
inference engine cannot efficiently service competing requests. Delegation is
for context isolation, not parallel throughput.

- Before dispatch, check HEAD, worktree cleanliness and the next assignment in
  TASK_PLAN.md. Give the worker that task ID and instruct it to follow AGENTS.md.
  Never launch multiple workers or ask a worker to delegate further.
- After dispatch, wait for the worker to finish and become inactive. While it
  runs, do not implement, investigate, run tests, review its evolving files,
  launch another agent, or repeatedly poll. Use a blocking completion wait; if
  the harness cannot wait without running concurrent requests, return control
  and resume on completion. A timeout or interim message is not completion;
  do not start a replacement while the first worker may still be running.
- On completion, confirm the reported commit actually exists at HEAD, has the
  previous HEAD as its sole parent, names the assigned task, and leaves a clean
  worktree. Read the relevant diff, acceptance tests and progress entry. Check
  that each behavioral claim has corresponding evidence and that tests assert
  the promised result (including error paths), not merely that a command passed.
  For example, False-return coverage does not establish exception safety, and
  measurements after exposure to a larger workload are not a clean small-workload
  baseline. Review the actual branch or observation order, not just the summary.
  Check actual exit statuses of every named required command. A nonzero
  diagnostic exit is not DONE merely because the worker believes its
  failure is "only measurement"; require the explicit reviewer-approved
  distinction below. Do not rerun the worker's checks or implement.
- If evidence is missing or the commit is absent/wrong, resume the same worker
  for the specific missing work if possible (or use one fresh worker), only
  after confirming the first is inactive.
  Never silently mark the task done, duplicate work or overwrite uncommitted
  edits. A correction to the current task must amend its task commit if it exists and
  has not been published; otherwise pause for reviewer direction. If blocked,
  stop the batch and report the evidence. Only dispatch the next task after
  the current task has a verified completion commit.

### Implementer (one task)

Do not spawn subagents, start the next task, or revise the roadmap.

1. **Identify the boundary.** Read this file, TASK_PLAN.md for the next
   assignment, and that assignment. Inspect the named code and existing tests.
   State the outcome and intended checks in a short progress update.
   Paths named in a task include its explicitly named new test files. Read
   additional code only as needed to understand the change. If changing an
   existing interface/contract, do a targeted search for its consumers and
   test doubles before editing. Required mechanical compatibility updates
   belong to the change, not to unrelated cleanup. Include the smallest
   directly affected existing check; if a consumer needs a larger redesign,
   stop for a reviewer decision.
2. **Implement the named change.** Prefer the smallest coherent change that
   preserves the existing behaviour outside the task. Reuse existing code and
   tests. For a defect, add or adapt a focused regression that demonstrates the
   defect and has an independently justified expectation. Use real synthetic
   media where the task requires media correctness. Do not build a second
   implementation, test harness, abstraction or diagnostic programme merely
   to provide additional reassurance.
   Start with the closest existing test and its fixtures. Adapt or parameterise
   it; extract a small reusable helper only for genuinely repeated mechanics
   (e.g. an existing barrier or subprocess wait). Do not build a dedicated
   framework, parallel oracle, extensive fixture hierarchy or exhaustive
   permutation matrix for each assignment. Each acceptance item needs enough
   evidence to distinguish its promised behaviour, not the largest possible
   test. Prefer directly asserting the relevant result over restating the
   implementation in a fake. Keep necessary concurrency/media assertions;
   do not weaken a regression merely to shorten it. Do not rewrite earlier
   test files wholesale as a side project.
3. **Handle discoveries by scope.** If a discovery is necessary to meet the
   current acceptance criteria, address it within the assigned boundary. If
   unrelated, append a one- or two-line deferred finding in docs/progress.md:
   observed symptom, location/evidence, and existing follow-up task if known.
   Continue without investigating, reproducing, benchmarking, assigning a
   root cause, writing tests for or fixing that finding. Do not create tasks
   or expand acceptance. If the finding actually blocks an acceptance check
   and a fix would exceed scope, record the failing check and the reason it
   blocks completion; stop and request a reviewer decision. Do not silently
   relax a contract or hide a failing test.
4. **Verify once against the named acceptance.** Run the specified focused
   checks after the change and rerun an affected check only when needed to
   establish that a relevant fix worked. A focused red baseline is useful for
   a defect; do not run an entire named suite just to establish the red.
   Run ruff check on changed Python files. After a passing run, formatting,
   comment or progress-note edits do not require another test run.
   Each acceptance item needs a specific assertion or explicit observed
   measurement. A regression must distinguish the broken behavior from the
   corrected behavior: for example nonzero subprocess exit with valid partial
   stdout must test the error, not just empty stdout. Use existing
   fixtures/barriers, not sleep-based races or a new harness unless named.
   A named required check exiting nonzero means BLOCKED unless the task
   explicitly specifies that red outcome as a diagnostic result. Do not
   reclassify a failed gate as optional after running it. An unrelated
   finding outside the named checks is deferred, not investigated. Do not run the full suite, extra suites, duplicate
   independent measurements, mutation experiments, repeated green runs or
   desktop scripts unless the assignment explicitly calls for them or a
   reviewer requests them. Full-suite and integration verification belong to
   the designated checkpoints. If an unexpected relevant failure cannot be
   resolved within scope, follow the blocker procedure instead of widening it.

   **Diagnostic assignments:** Follow the specified fixture, invocation
   and measurements. First use existing scripts/test helpers and direct
   observations (built argv, sample/frame counts, wall time, file sizes,
   existing process counters). One run per distinct named case unless a
   repeat is explicitly requested. A short scratch script plus documented
   commands is sufficient for one-off evidence; only persist a small
   reusable script when the task needs repeatability. Do not add process
   samplers, counters, instrumentation layers, CLI frameworks, extensive
   report objects or independent simulators unless explicitly required.
   Bounds are not measured work; state exactly what was observed.
   Required observations must be present; optional telemetry may be
   unavailable and labelled as such, never fabricated as zero. Separate
   a measured product red baseline (diagnosis can succeed if explicitly
   allowed) from a failed measurement or required acceptance command.
   Stop on the latter if not resolvable within scope.

5. **Finish.** Append one compact progress entry in docs/progress.md,
   using this structure:
   - Outcome: what changed (and why, if not obvious).
   - Acceptance: one line per check with test node/measurement/log reference.
   - Commands/results: actual exit, counts/skips, elapsed time where available.
   - Deferred: observed symptom and location, if any. DONE or BLOCKED.
   The diff and tests already document implementation detail; do not narrate
   each function, repeat tracebacks, write a second test specification, or copy
   the same explanation into docstrings, progress and commit messages. A log
   reference is enough. Add technical explanation only where needed to
   understand a non-obvious invariant or reviewer decision.
   Diagnostic tasks may explicitly report an observed red baseline as specified;
   this is not evidence that the underlying product behavior passes. Update
   architecture/README only if their existing statements would be incorrect.
   Give a short completion update and **commit immediately**, with subject
   `TASK_<id>: <one outcome>` and a short body referencing the progress
   entry and acceptance outcome (no duplicated report). One completed task per
   commit: never combine assignments into a single commit or start the next task before committing the current one.
   Do not continue improving or checking a completed task. For a blocked task,
   record BLOCKED, commit the progress note (not a knowingly broken fix),
   preserve unfinished work separately, and wait for a reviewer; never mark it
   complete. Return actual commit SHA and stop; the coordinator checks it.

Follow each task’s stated acceptance criteria,
including explicitly scheduled full-suite and desktop checks. Do not run
unrequested extra suites. A successful command with missing dependencies or
skipped required cases is not evidence of those cases passing. For a
long-running required check, capture exit status and logs; do not busy-poll.
Report only what was observed, not inferred real-film/playback quality.

## Active corrective roadmap (after TASK_12)

TASK_12 was intentionally left unaccepted at `52f586e`; its remaining scope
was superseded by TASK_12b onward. TASK_PLAN.md defines the order. Do not read
old task instructions as additional requirements, revise the roadmap yourself
or implement future work. Record unrelated defects rather than solving them.

The lifecycle checkpoint passed at `04e15b6`; the next batch through
TASK_28a is complete at `fbbcf6b` (16 commits). Review found the
range-dependent floating-point audio sum and the dense benchmark's
overstrict optional sampling gate. TASK_28a-fix1 and fix2 are authorised
follow-ups; do not repeat the shutdown checkpoint or past diagnostics.

The measured audio evidence authorises prepared, lossless float PCM:
job-local prefixes across export chunks, plus a bounded window-owned
store of complete processed clips for independent preview jobs. Never
substitute range-local source seeking for the verified clip-wide phase,
or weaken sample tolerance. TASK_PLAN.md is authoritative for task order.

For this batch stop after TASK_28b4 and its commit, or earlier if BLOCKED.
Review the measured cold and warm late-film preview costs before proceeding
to picture optimisation. No full-suite run at this handover. Once authorised
resume one verified commit at a time. Stop at either human readiness gate
(TASK_37c or TASK_37d) until required human evidence is recorded; both must
pass before assisted alignment.

Preserve TASK_09–11 safety/document/audio behaviour and the picture contracts
completed in TASK_12b–12n. The comparative resource-growth criterion
from TASK_22c-fix6 remains in force with the corrected measurement order;
never simply raise the old absolute thread limit. The original SIGSEGV's exact native stack is not known. Never overwrite or delete imported media, or overwrite an
existing output without explicit consent. Use disposable synthetic fixtures.

## Proposed technical defaults (change only with rationale)

- Python >= 3.12, packaged with `pyproject.toml`, `src/` layout, `pytest` and `ruff`. Desktop UI: PySide6 (Qt Widgets). Media probing and export: system `ffprobe` and `ffmpeg`. Source preview: Qt Multimedia where reliable, with explicit unsupported-format errors. Output preview uses the actual composition renderer, initially via a cancellable temporary rendered preview; interactive still-frame seeking is added separately. Do not implement a custom codec or audio engine.
- Linux first; avoid gratuitously platform-specific paths or commands. No browser, server or cloud requirement. CPU decoding/rendering is the baseline; hardware acceleration is optional future work. No heavy ML or alignment libraries in the manual phase.
- Use subprocess argument lists, never shell strings. Check exit status and capture useful stderr. Long-running probe/decode/render operations must not block the GUI thread. Cancel subprocesses and clean up owned temporary files. Never log private media contents.

## Architecture and dependency direction

Use package `video_editor` (adapt names if an existing project already establishes them).

- `core/`: immutable or explicitly controlled domain records, timeline operations, command history, validation. Standard library only; no Qt, FFmpeg, filesystem-dependent editing logic or global application state.
- `media/`: asset probing, metadata, decoding, preview cache and FFmpeg adapter; no UI dependencies.
- `render/`: pure render-plan construction from a project snapshot, backend invocation, progress and cancellation. The preview and export paths share composition semantics.
- `project/`: project serialization, migrations and asset relinking; no GUI dependencies.
- `ui/`: Qt application, timeline, media bin, viewer, inspector and user actions. UI calls domain commands; it does not mutate clips directly or invent timeline semantics.
- `tests/`: pure unit tests, Qt tests where appropriate, FFmpeg integration tests with generated fixtures. Skip dependency-sensitive tests only with an explicit reason; never count skips as passes.

Avoid needless abstractions: concrete interfaces and dataclasses are sufficient until a second implementation is justified. Do not add a plugin framework, database, custom scripting language or distributed services.

## Domain model and invariants

- `Asset`: stable ID, path/reference, fingerprint or file stat identity, probe metadata. Asset may contain any number of video/audio streams; identify streams by actual container stream index. Keep language, channel count/layout, nominal frame rate, dimensions, start time and duration when known; do not fabricate missing data. Unsupported or uncertain metadata is reported explicitly.
- `Track`: stable ID, kind (video/audio), ordered stacking priority, name and enabled/mute state. Video: topmost enabled clip wins; uncovered areas are black. Audio: sum all unmuted active tracks with clip gain and fade envelopes; gaps are silent. No cross-track exclusivity. Initially reject overlapping clips on the same track; overlapping on different tracks is intentional. A/V links are editing conveniences, never a media restriction.
- `Clip`: stable ID, asset ID, stream index, track ID, source interval `[in,out)`, output start, positive rational playback rate (source seconds per output second), optional audio gain/fades, optional link-group ID. Output duration = source duration / rate. No implicit ripple, gap removal or changes to unrelated tracks. A/V linked edits must be explicit, atomic and preserve relative offsets. Independent editing is always possible via unlink.
- Use exact rational seconds (`fractions.Fraction`) in the core, including frame rates and rates such as 25/24 or 1001/1000; never accumulate floating point timestamps. Persist fractions as numerator/denominator. Half-open intervals. Source times use an explicitly documented asset-local presentation-time origin; preserve stream offsets relative to that origin. VFR frame access uses actual presentation timestamps, not frame number times average FPS. UI rounding and render quantisation occur only at their boundaries. Clip edits must respect available source stream bounds and nonnegative output time. Reject invalid commands atomically.
- The project owns media references, ordered tracks, clips and output settings (size, rational frame rate, audio sample rate, layout); playhead and zoom are UI state. Empty compositions and gaps are legitimate. Output end = maximum end of participating clips (including muted/disabled tracks so toggles do not shift duration); empty output has duration zero. The output settings are explicit, not permanently tied to any asset.
- All edits are transactions with undo/redo; selection/navigation do not enter edit history. Stable IDs survive serialization and undo/redo. A split produces two clips, one retaining the original ID; define link-group split behavior and test it. No negative duration or silent destructive source changes.

## UI and interaction

A familiar, compact editor: media bin, viewer, multitrack timeline and clip/track inspector. Avoid workflow wizards, alignment-only modes and forcing all work through a particular edition. Timeline has an explicit playhead, zoom, scroll, track labels, and independently selectable A/V clips. Provide precise numerical entry as an alternative to dragging. Show errors and unavailable assets clearly. Audio editing must not require selecting video.

Keyboard-accessible basic operations; documented shortcuts. Do not rely on colour alone to distinguish sources or state. Maintain usable behaviour at long-film durations; avoid creating a widget per frame or extracting every frame of a 4K movie. Display thumbnails/waveforms lazily if implemented. Keep background work cancellable and cache bounded.

## Scope boundary / later work

TASK_00–TASK_08 deliver the manual editor. Do not start automated matching until the human has reviewed the manual workflow on real films. Later assistance should be optional and scoped: establish correspondences between arbitrary source intervals/anchors, detect local discrepancies, propose transformations, verify and apply changes as ordinary undoable edits. Relationships must remain distinct from composition choices; no global reference asset or required chronological matching. Do not implement this future data model or algorithms now.

## Quality bar

Across the project, tests must cover fractional rates, nonzero stream origins, gaps, independent tracks, clipping boundaries, long timelines, invalid edits and failure/cancellation paths as relevant. Integration fixtures must have distinguishable video and audio so correctness is measurable (e.g. solid-colour sections and sine tones at different frequencies); testing only file existence is insufficient. For real-world format features not implemented, fail clearly rather than silently produce incorrect media. Avoid adding unrelated functionality.
