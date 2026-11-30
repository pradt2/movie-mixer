# Current corrective roadmap — from the paused TASK_12 to manual-editor readiness

Starting code: `52f586e9e14dfed721460eaf14fee539c5e853d0`.
TASK_00–08 originally delivered the manual editor, TASK_09–11 were reported complete, and TASK_12 was deliberately paused with ten failing picture-identity tests. Preserve their code and documentation unless an assigned correction requires changes. The old TASK_13–15 are superseded by this sequence; their exact original specifications remain in Git history at `378d1ea`. This plan changes no implementation and adds no features beyond the original readiness goal.

Read AGENTS.md and only the next assigned task. TASK_17b–19's pilot is
complete at `ac3d852bdb0c5bb77d5d3673d083c703ca066d78`. This revision extends the
one-task/one-commit method to every remaining assignment; serial delegation
and evidence-linked acceptance are mandatory. The new suffixes are ordered
by the list below, not numeric sorting. Earlier completed task files are
historical specifications and do not impose new obligations.

Start at **TASK_28a-fix1**. TASK_22c-verify2 passed at `04e15b6`;
fix8/fix9 and the next 16-task batch through TASK_28a are complete
at `fbbcf6b`. TASK_27b's required product renders succeeded but its
optional live-child measurement gate exited 1; this is explicitly
corrected by fix2, not retrospectively reported as green. The reviewer
reproduced a small range-dependent float mix discrepancy (fix1).
No rerun of the old lifecycle checkpoint or previous audio diagnostics.

**Next batch ends after TASK_28b4**, including its commit. TASK_28/28a
show exact joins with clip-start processing, but source-local cutting
changes PCM and repeated late ranges redo the prefix. Use the approved
prepared-audio strategy below. This is a handover for measured cold/warm
preview evidence, not another full-suite verification. Stop earlier if
BLOCKED. The remaining roadmap stays queued for authorisation. The
tracker is the commit log and docs/progress.md; do not revise this plan
as tasks finish. Group D's full automated checks remain TASK_35b/37.

| Group | Scope | Current sequence (in order) | Exit criterion |
|---|---|---|---|
| A | Unfinished TASK_12 (complete) | 12b–12n | Truthful picture and source navigation |
| B (complete pilot) | Former TASK_13 | 13–17, 17b, 17b2, 17c, 18, 18b, 19 | Bounded media primitives and individual jobs |
| B | Remaining former TASK_13 | 19b, 19c, 19d, 19e, 20, 20b, 20c, 20d, 21, 21b, 21c, 21d, 22, 22a1, 22a2, 22a3, 22a4, 22a5, 22a6, 22a7, 22b, 22b2, 22c (attempted), 22c-fix3, 22c-fix4, 22c-fix5, 22c-fix6, 22c-fix7, 22c-verify2, 22c-fix8, 22c-fix9, 23, 23b | Reliable cancellation, session isolation and teardown; monotonic progress |
| C | Former TASK_14 | 24, 24-core, 24a, 24b, 25, 25b, 26, 26b, 27, 27b, 28, 28a, 28a-fix1, 28a-fix2, 28b, 28b-read, 28b1, 28b-key, 28b-cache, 28b-clear, 28b2, 28b3, 28b4, **review**, 28c, 28d, 29, 29a, 29b, 30, 30a, 30b, 31, 31b, 32, 32b, 32c, 32d | Measured scaling and bounded resource policy; verified joins and safe cache |
| D | Former TASK_15 | 33, 34, 34b, 35, 35b, 36, 36b, 36c, 37, 37b, 37c, 37d | Small orchestration seam, stale-safe edit proposals, recovery, successful full-film mix and human approval |

## Reviewer decisions carried across the assignments

- Keep exact rational clip times. Render range/clip boundaries use the ceil lattice; playhead inspection has a distinct floor rule. A source frame is not a resampled composition frame.
- Keep last legal decoded source picture at/before the mapped time; edge hold only where the legal slice genuinely contains a picture. A backend tie tolerance must be quantified and must never excuse still/range/full disagreement. No invented measured PTS, no new per-frame logs in normal exports; instrumentation is diagnostic.
- Separate actual decoded source navigation from output rendering. Mark In uses visible verified PTS, Mark Out uses it as exclusive boundary. Unsupported HDR/interlaced processing is refused explicitly, without a speculative colour-management feature.
- Establish simple correct reference behaviour on small fixtures before optimising. A bounded/explicitly refused pathological workload is better than a wrong result or invisible full-film decode.
- Keep one persistent document/session transaction boundary. Never introduce a preferred movie edition.
- End at the same gate as former TASK_15: the human must still try representative real films. No assisted matching just because tests are green.

## Approved processed-audio strategy (TASK_28 series)

- Preserve existing processing phase, gain/fades, exact sample counts and
  zero join deviation. Do not shorten source preroll speculatively.
- Job-owned prefix: prepare only a clip's maximum needed output-sample
  prefix once when repeated across chunks. Complete reusable clip: on a
  substantial late independent preview miss, prepare the whole processed
  clip once for future seeks. Early misses stay demand-bounded/direct.
- Headerless interleaved float32 PCM permits an exact byte-offset read;
  descriptive metadata and checked source identity are part of the
  prepared entry, not guessed from its filename. No intermediate lossy
  encode. Cache reuse changes only audio preparation, not composition.
- Preview store is private to a window, bounded by bytes/count including
  reservations, and protected by leases. Content key excludes requested
  range and unrelated edits, includes source identity and clip-wide audio
  processing context. No persistent adoption or global cache; current
  composition-preview and still-cache work in TASK_31/32 remains separate.
- First late preview still has a cold preparation cost. TASK_28b4 must
  measure it on a film-length audio fixture, as well as warm reuse, and
  report actual storage. The provisional cache cap is not a claim about
  the user's available disk budget. Ordinary case refusal or excessive
  cold latency is a readiness blocker, not a successful optimisation.

## Concrete manual-editor readiness target

The goal is not to accept a collection of components in isolation. A human
must be able to assemble and verify a feature-length film by manually mixing
arbitrary picture and sound streams from two editions, regardless of which
edition supplies picture or sound. A representative baseline is a roughly
90–120 minute timeline, 3840×2160 progressive SDR output, a 4K picture source
and a DVD-quality alternate edition, with a real cut/offset and a 24/25
rate discrepancy. The actual editions and output settings are chosen by the
human, not inferred by the program.

Normal supported clips spanning much of a film must remain inspectable and
previewable near their end. A refusal is appropriate for pathological
workloads, unsupported formats or genuinely insufficient disk, but is not
evidence that this baseline workflow works. Assess measured latency, peak
staging space and export time against the user's actual workstation and
agreed resource budget. If a normal case fails, record the precise blocker
and request a small corrective assignment; never silently lower resolution,
change timeline/stream choices or relax timing and media safety.

Some formats (e.g. HDR picture, interlaced picture) are explicitly unsupported
after TASK_12l. If the chosen editions need such picture processing, the
human readiness gate remains blocked until a separately scoped correction
or an explicitly approved, validated preparation workflow meets the need.
An unused unsupported stream need not block a valid audio-only use. Merely
documenting a refusal, or replacing the representative films with easier
ones, does not establish readiness for the intended films.

TASK_37c verifies the manual workflow on real editions. TASK_37d requires an
actual full-duration 4K export of the representative project and human
approval of the resulting file, responsiveness and resource use. No such
long encode is required in ordinary tests or CI. If the real media or human
is unavailable, mark PENDING HUMAN and stop; synthetic success is not a
substitute. No matching or alignment assistance until both gates pass.

## Exact assignment list

### A — Picture correctness

- [TASK_12b.md](TASK_12b.md) — Repair the picture acceptance tests, not the renderer
- [TASK_12c.md](TASK_12c.md) — Correct square-pixel display geometry
- [TASK_12d.md](TASK_12d.md) — Make inspecting a playhead distinct from quantising a render range
- [TASK_12e.md](TASK_12e.md) — Establish truthful source bounds for nonzero-origin video
- [TASK_12f.md](TASK_12f.md) — A bounded index of actual decoded presentation timestamps
- [TASK_12g.md](TASK_12g.md) — Decode one source picture with its own actual timestamp
- [TASK_12h.md](TASK_12h.md) — Make source stepping and marking truthful in the UI
- [TASK_12i.md](TASK_12i.md) — Build a slow, independent picture reference for diagnosis
- [TASK_12j.md](TASK_12j.md) — Make whole and independently rendered ranges choose the same pictures
- [TASK_12k.md](TASK_12k.md) — Composition stills agree with the real render
- [TASK_12l.md](TASK_12l.md) — Explicit handling of unimplemented interlaced and HDR inputs
- [TASK_12m.md](TASK_12m.md) — Picture correctness checkpoint
- [TASK_12n.md](TASK_12n.md) — Fine-timescale streams must not lose a held last picture *(added at the TASK_12m checkpoint from the defect it named; the checkpoint itself stayed verification-only)*

### B — Media jobs and lifecycle

- [TASK_13.md](TASK_13.md) — Build and test one cancellable subprocess primitive
- [TASK_14.md](TASK_14.md) — Bound and genuinely cancel media imports
- [TASK_15.md](TASK_15.md) — Isolate import completions to their originating project
- [TASK_16.md](TASK_16.md) — Make render subprocesses cancellable through validation and publication
- [TASK_17.md](TASK_17.md) — Make still and decoded-PTS probes cancellable
- [TASK_17b.md](TASK_17b.md) — Cancel thumbnail decoding
- [TASK_17b2.md](TASK_17b2.md) — Cancel waveform decoding
- [TASK_17c.md](TASK_17c.md) — Make source-window extraction cancellable
- [TASK_18.md](TASK_18.md) — Pass cancellation to a relink probe
- [TASK_18b.md](TASK_18b.md) — Relink without blocking the window
- [TASK_19.md](TASK_19.md) — Extract selected-stream preview off the GUI thread (pilot complete)

**Historical assignments (complete through 22b2; 22c attempted):**

### B — Remaining media jobs and lifecycle

- [TASK_19b.md](TASK_19b.md) — Reject an incomplete thumbnail decode
- [TASK_19c.md](TASK_19c.md) — Make the visible Source Viewer Stop button work
- [TASK_19d.md](TASK_19d.md) — Connect playback errors to the correct Qt signal
- [TASK_19e.md](TASK_19e.md) — Release owned selected-stream extraction directories
- [TASK_20.md](TASK_20.md) — Synchronise the composition-still mailbox
- [TASK_20b.md](TASK_20b.md) — Gate composition stills by the current request
- [TASK_20c.md](TASK_20c.md) — Synchronise source-step requests
- [TASK_20d.md](TASK_20d.md) — Gate source-step image and marking state
- [TASK_21.md](TASK_21.md) — Make composition preview completion session-safe
- [TASK_21b.md](TASK_21b.md) — Make decoration requests and completions session-safe
- [TASK_21c.md](TASK_21c.md) — Cancel the remaining picture capability probe
- [TASK_21d.md](TASK_21d.md) — Bound command-line media diagnostics
- [TASK_22.md](TASK_22.md) — Give ImportController an explicit stop/join contract
- [TASK_22a1.md](TASK_22a1.md) — Give RenderController an explicit stop/join contract
- [TASK_22a2.md](TASK_22a2.md) — Give PreviewController an explicit stop/join contract
- [TASK_22a3.md](TASK_22a3.md) — Give StillController an explicit stop/join contract
- [TASK_22a4.md](TASK_22a4.md) — Give SourceStepController an explicit stop/join contract
- [TASK_22a5.md](TASK_22a5.md) — Give RelinkController an explicit stop/join contract
- [TASK_22a6.md](TASK_22a6.md) — Give StreamPreviewController an explicit stop/join contract
- [TASK_22a7.md](TASK_22a7.md) — Give ClipDecorations an explicit stop/join contract
- [TASK_22b.md](TASK_22b.md) — Assemble nonblocking window shutdown
- [TASK_22b2.md](TASK_22b2.md) — Exercise window close against real owner wiring
- [TASK_22c.md](TASK_22c.md) — Original checkpoint (attempted; see 7ed1e76 and follow-ups; not to be re-executed)

**Completed corrective assignments (04e15b6):**

- [TASK_22c-fix3.md](TASK_22c-fix3.md) — Actually destroy released test windows before QApplication
- [TASK_22c-fix4.md](TASK_22c-fix4.md) — Destroy the actual application window before Qt exits
- [TASK_22c-fix5.md](TASK_22c-fix5.md) — Make existing shutdown-check deletion evidence truthful
- [TASK_22c-fix6.md](TASK_22c-fix6.md) — Test bounded resource growth rather than a fixed OS thread count
- [TASK_22c-fix7.md](TASK_22c-fix7.md) — Remove the known still-mailbox test timing trap
- [TASK_22c-verify2.md](TASK_22c-verify2.md) — Close the corrected lifecycle checkpoint

**Completed progress and scaling assignments:**

- [TASK_22c-fix8.md](TASK_22c-fix8.md) — Isolate exceptions during test-window release
- [TASK_22c-fix9.md](TASK_22c-fix9.md) — Measure small resource baseline before loading long project
- [TASK_23.md](TASK_23.md) — Make render progress monotonic until publication
- [TASK_23b.md](TASK_23b.md) — Report truthful render progress in the window

### C — Scalability and cache safety

- [TASK_24.md](TASK_24.md) — Prepare scaling fixtures and independent query reference
- [TASK_24-core.md](TASK_24-core.md) — Measure core and render-plan scaling
- [TASK_24a.md](TASK_24a.md) — Baseline timeline paint and job latency
- [TASK_24b.md](TASK_24b.md) — Baseline dense audio graph work
- [TASK_25.md](TASK_25.md) — Index stable IDs within immutable snapshots
- [TASK_25b.md](TASK_25b.md) — Index half-open timeline queries
- [TASK_26.md](TASK_26.md) — Sweep video boundaries instead of rescanning clips
- [TASK_26b.md](TASK_26b.md) — Sweep audio warning breakpoints if measured useful
- [TASK_27.md](TASK_27.md) — Extract processed clip audio from range padding
- [TASK_27b.md](TASK_27b.md) — Assemble audio from range-local track streams
- [TASK_28.md](TASK_28.md) — Measure PCM and lossy-source join fidelity
- [TASK_28a.md](TASK_28a.md) — Measure late-range audio work

**Active remainder (start here):**

- [TASK_28a-fix1.md](TASK_28a-fix1.md) — Make mix order invariant across ranges
- [TASK_28a-fix2.md](TASK_28a-fix2.md) — Repair dense diagnostic acceptance
- [TASK_28b.md](TASK_28b.md) — Prepare one lossless processed audio prefix
- [TASK_28b-read.md](TASK_28b-read.md) — Read prepared clip samples by exact byte offset
- [TASK_28b1.md](TASK_28b1.md) — Reuse prepared audio across chunks in one job
- [TASK_28b-key.md](TASK_28b-key.md) — Identify complete processed clips
- [TASK_28b-cache.md](TASK_28b-cache.md) — Bound and own prepared audio entries
- [TASK_28b-clear.md](TASK_28b-clear.md) — Retire prepared entries safely
- [TASK_28b2.md](TASK_28b2.md) — Reuse audio across independent preview jobs
- [TASK_28b3.md](TASK_28b3.md) — Integrate prepared storage with window lifecycle
- [TASK_28b4.md](TASK_28b4.md) — Measure cold and warm late-film preview cost

**Batch handover: stop after 28b4; resume below only after reviewer approval.**

- [TASK_28c.md](TASK_28c.md) — Measure late picture and still work
- [TASK_28d.md](TASK_28d.md) — Bound excessive picture-range work or refuse honestly
- [TASK_29.md](TASK_29.md) — Put candidate chunk cuts on the global frame lattice
- [TASK_29a.md](TASK_29a.md) — Preflight actual graph budget for each chunk
- [TASK_29b.md](TASK_29b.md) — Verify forced graph-budget chunk joins
- [TASK_30.md](TASK_30.md) — Measure lossless staging size
- [TASK_30a.md](TASK_30a.md) — Account for staging, prepared audio and final-output capacity
- [TASK_30b.md](TASK_30b.md) — Refuse insufficient staging space and clean up ENOSPC
- [TASK_31.md](TASK_31.md) — Fingerprint resolved content rather than the entire project
- [TASK_31b.md](TASK_31b.md) — Prove range-local cache reuse against decoded output
- [TASK_32.md](TASK_32.md) — Give PreviewCache bounded pin-aware eviction
- [TASK_32b.md](TASK_32b.md) — Pin composition preview through player lifetime
- [TASK_32c.md](TASK_32c.md) — Reuse composition previews after unaffected edits
- [TASK_32d.md](TASK_32d.md) — Reuse unchanged composition stills safely

### D — Architecture and acceptance

- [TASK_33.md](TASK_33.md) — Extract composition preview request coordination
- [TASK_34.md](TASK_34.md) — Capture and apply proposed edits through DocumentSession
- [TASK_34b.md](TASK_34b.md) — Demonstrate the proposal seam with the actual renderer
- [TASK_35.md](TASK_35.md) — Define reproducible Linux verification in CI
- [TASK_35b.md](TASK_35b.md) — Verify the documented continuous-integration commands
- [TASK_36.md](TASK_36.md) — Recover unsaved changes after actual process kill
- [TASK_36b.md](TASK_36b.md) — Recover unsaved import and relink transactions
- [TASK_36c.md](TASK_36c.md) — Handle discard and invalid recovery snapshots
- [TASK_37.md](TASK_37.md) — Run the final automated manual-editor gate
- [TASK_37b.md](TASK_37b.md) — Compare final scaling against the measured baseline
- [TASK_37c.md](TASK_37c.md) — Verify the manual workflow on real film editions
- [TASK_37d.md](TASK_37d.md) — Successfully export and review the full-length 4K mix

## Execution notes

- The known thumbnail partial-success error, disabled Stop button, SourceViewer
  error signal and temporary extraction-directory ownership get independent
  corrections (19b–19e). Do not reopen completed pilot tasks.
- The historical 18-vs-16 failure is not evidence of unbounded growth.
  TASK_22c-fix6 explicitly supersedes that absolute thread-count assertion
  with a comparative resource-growth check; preserve worker/child/queue
  safety and all meaningful render/persistence checks. Never pass by
  simply raising the old limit. The 22c-verify2 checkpoint passed; fix9
  corrects measurement order without reopening it.
- Reviewer reproduced the earlier test-double teardown abort (SIGABRT);
  the specific Fedora SIGSEGV stack is still unknown. Fix3–5 prove actual
  Qt object destruction. Record real signal and native trace if another
  crash occurs, not just the pytest summary.
- Later optimisations depend on measured baselines; if already bounded or not
  a measured bottleneck, retain the behavior and provide the named evidence.
  Refusal of an expensive workload is explicitly allowed where accurate,
  bounded processing is not established. No unproven shortcut to media correctness.
- TASK_37c and 37d are complementary human gates; no assisted matching until both pass and the user approves readiness.
