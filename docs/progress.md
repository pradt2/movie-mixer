# Progress

Task status, deviations and outstanding checks. Verification is only claimed
when actually executed.

Environment used for development: Fedora 44 (Workstation), Python 3.14.10,
PySide6 6.12.0, ffmpeg/ffprobe 8.1.3, pytest 9.2.0, ruff 0.17.6.

## TASK_00 — Bootstrap a runnable project — DONE

Implemented:

- `pyproject.toml` (hatchling, `src/` layout, `video-editor` console script,
  `dev` extra with pytest + ruff), package `video_editor`, README,
  docs/architecture.md, docs/progress.md.
- `video_editor.app`: Qt main window with title, empty central tab area,
  File > Quit, Help > About, status bar startup diagnostic, global
  excepthook logging. No media controls.
- `video_editor.diagnostics`: ffmpeg/ffprobe availability + version parsing;
  never raises; actionable install hint when missing.
- `video_editor.cli`: `video-editor`, `python -m video_editor`,
  `video-editor doctor`.
- Tests: pure import test, offscreen GUI smoke test (launch, Quit action,
  missing-FFmpeg diagnostic), doctor test.

Verified:

- `pip install -e ".[dev]"` succeeds in a fresh venv (uv, Python 3.14).
- `pytest` passes (see task notes below for run output summary).
- `ruff check .` passes.
- `python -m video_editor doctor` reports ffmpeg 8.1.3 / ffprobe 8.1.3 on PATH.
- Offscreen smoke test executed; both `python -m video_editor` and the
  `video-editor` console script additionally launched under `QT_QPA_PLATFORM=xcb`
  on the desktop session (ran until a 4 s `timeout` killed them; exit 124,
  no crash). Result: 5 passed, ruff clean.

## TASK_01 — Import and inspect media — DONE

Implemented:

- `media/assets.py`: `Asset` (stable uuid, path, size+mtime identity, probe
  metadata), `StreamMetadata` (container stream index, kind, codec, language,
  exact rational frame rates, dimensions, sample rate/channels/layout,
  start/duration/time_base/nb_frames, conservative `end_horizon`),
  editability flags and notes.
- `media/ffprobe.py`: JSON adapter, defensive parsing, exact Fraction
  parsing, duration derivation rules, never raises for bad media.
- `media/importer.py`: per-file threads, per-job/global cancellation via
  subprocess kill, duplicate-safe bookkeeping left to the UI controller.
- `ui/media_bin.py`: `MediaBinController` (Qt-signal bridge from worker
  threads → main thread; duplicate detection; stable IDs) + `MediaBin`
  tree (asset → expandable streams, details, muted styling + tooltips for
  uneditable/conservative streams).
- `ui/main_window.py` (window moved to `ui/`; `app.py` re-exports):
  Import Media… (Ctrl+I), Cancel Import, status-bar progress/errors.
- `ui/format.py`: exact-rational time/rate formatting at the UI boundary.
- `tests/media_fixtures.py`: ffmpeg lavfi fixtures — multiplexed 3-colour
  video + 2 audio streams (eng/fre), audio-only WAV, video-only MP4 @
  24000/1001, whole-asset +2.5 s origin offset (mkv `-output_ts_offset`),
  per-stream +1.0 s audio offset (mkv `-itsoffset`), garbage file.

Verified (`pytest`, offscreen GUI where relevant): 31 passed, ruff clean.

- Parser unit tests: missing fields, `0/0` rates, nonzero `start_time`,
  `N/A`, malformed JSON/structs, derived durations, unknown-vs-horizon
  bounds, `und` language.
- Integration tests against real ffprobe 8.1.3 fixtures: stream kinds and
  indices, languages eng/fre on separate audio streams, exact
  `24000/1001` rate, whole-asset origin ≈2.5 s, audio stream origin
  ≈1.0 s with end ≈3 s, WAV editable with origin 0, garbage → error.
- Importer tests: valid+invalid batch keeps successes, missing file,
  cancellation (killed probe → "cancelled"), three parallel imports each
  complete exactly once with distinct IDs.
- Offscreen GUI test: two-level tree populated, 3 stream children,
  duplicate import rejected with message, failed import reported.

Fixes made during the task (regression-tested): `Fraction` has no `to_int`
(use exact floor+half-up in `format_time`); `wait_imports` must drain queued
signals before asserting.

Notes / deviations:

- MKV/TS containers report no per-stream durations → introduced the
  documented *container horizon* upper bound (see architecture.md) instead
  of disabling editing for every mkv film; UI labels it conservative.
- ffmpeg 8.1.3 reports MKV `nb_frames`/`nb_samples` as absent; the horizon
  path covers this.

## TASK_02 — Non-destructive timeline domain and commands — DONE

Implemented (`core/`, standard library only):

- `core/model.py`: `Project`, `OutputSettings`, `Track`, `Clip`,
  `StreamSource`, `envelope_gain()`, query APIs (video stacking topmost-wins,
  audio contributions at time, interval intersections, output extent,
  exact resolved stream time via `Clip.source_time_at` /
  `output_time_for_source`).
- `core/commands.py`: register source; add/remove/reorder/rename track;
  enable/mute; add/remove/duplicate/move clip (with compatible track
  changes); split; trim (in/out within bounds); set rate/gain/fades;
  link/unlink; atomic `ImportGroupCommand` preserving stream offsets;
  `validate_project()`. All atomic — failures raise `CommandError` with no
  state change. Fade-aware split/trim rejection (no silent envelope jumps).
- `core/history.py`: `ProjectSession` with snapshot undo/redo, redo
  invalidation, no-op skipping, dirty-vs-saved tracking, external-mutation
  guard.
- `core/timeutils.py`: exact parse ("24000/1001"), half-open overlap.

Verified: 104 tests pass (`pytest`), ruff clean. New core coverage (51 core
tests): exact 24000/1001 split/trim/rate math, ~2 h frame accumulation with
zero drift, half-open boundary rules (split at edges rejected, touching
clips allowed), nonzero stream origins (source_in before origin rejected),
gap preservation on move/delete (no ripple), invalid overlaps incl. atomic
rollback identity checks, linked move/split/rate all-or-nothing, linked
trim/split eligibility rejection, unlink independence, fade fit/cut-through
rules, grouped import offsets (incl. audio origin 1.5 s and anchoring at
minimum origin), muted/disabled duration stability, undo/redo round trips
with stable ids, redo invalidation, dirty tracking through undo, external
mutation refusal, track removal cascade + undo, and a picture-A/sound-B
composition edited independently end-to-end.

Notes / decisions (see architecture.md): trim may extend within known
stream bounds; linked trims are inward-only; fade edits are rejected rather
than partially reshaped; history snapshots (not inverse commands).

## TASK_03 — Source viewer and timeline navigation — DONE

Implemented:

- Layout: media bin dock, viewer (Source/Output modes with explicit mode
  combo + provenance labels) above the timeline (QSplitter), inspector dock.
- `ui/viewer.py`: `SourceViewer` (Qt Multimedia play/pause/seek/step, slider,
  exact asset-local readout; stream-specific playback via FFmpeg preview;
  honest backend labels; approximate frame-step labelled as such; backend
  errors reported with the preview fallback suggested). `OutputViewer` is a
  truthful placeholder showing output-time playhead only.
- `media/extractor.py`: bounded (≤60 s) single-stream FFmpeg preview
  extraction; returns None on failure — callers never substitute media.
- `ui/timeline.py`: ruler with adaptive nice-step ticks, headers with
  kind/state text + E/M toggle buttons, viewport-culled clip painting,
  playhead, Ctrl+wheel zoom-at-cursor, wheel scroll, keyboard nudge, exact
  Fraction pixel↔time conversion, selection (Ctrl-click additive),
  clip/track hit testing.
- `ui/inspector.py`: read-only clip/track/asset details incl. exact
  rational rate with its `Fraction` form.
- Placement `Ctrl+G`, `Go to Time…` (accepts `H:MM:SS.mmm`, plain seconds,
  or rationals like `24000/1001`), fit/zoom, add track, remove-empty-track,
  split at playhead (S), delete (Delete), undo/redo actions. `ui/format.py`
  `parse_time_text` for precise entry.

Verified: 125 tests pass, ruff clean.

- New tests: exact pixel↔time roundtrips incl. fractional pps and 2 h
  offsets; zoom centring; zoom clamps; fit; hit testing incl. gaps; ruler
  click sets playhead; selection signals; culling contract with 300 clips;
  mode switching (`viewer_stack` page changes), placeholder honesty text,
  asset-local provenance label; inspector rows; grouped placement preserving
  ~1.0 s stream offset from a real `-itsoffset` fixture; two-asset placement
  to separate tracks with full undo; overlapping placement creating an
  extra track with `validate_project()` clean; extractor tests proving the
  preview contains *only* the selected stream (language `fre` survives),
  window offsets, half-open `covers`, missing source → None.
- Manual desktop checks (`QT_QPA_PLATFORM=xcb`, real session): Qt Multimedia
  (FFmpeg backend) played the 3-stream mkv fixture — PlayingState, 82
  position updates in 4 s, zero errors; full editor window launched with
  Import/Place/Undo actions present.

Notes:

- Source frame stepping is deliberately labelled approximate until the
  preview decoder exists (TASK_06); no VFR PTS stepping claimed yet.
- A placement can create one extra "register source" history entry before
  the clip command; undoing a placement may therefore need 2 undos. Cosmetic
  history granularity issue, safe by LIFO ordering (documented above).

Limitations / notes:

- GUI playback not exercised by tests (offscreen platform has no media
  backend); manual checks happen when a viewer exists (TASK_03+).
- Not a git repository commit workflow: nothing committed (AGENTS.md: do not
  commit unless asked).

## TASK_04 — Manual editing interactions — DONE

Implemented:

- `ui/gestures.py` (pure, widget-free): `snap_candidates`, `snap_time`,
  `drag_delta_from_pixels`, `trim_source_time`, public `SNAP_TOLERANCE_PX = 8`.
- `ui/timeline.py` gesture state machine: press on clip body = move drag,
  press within `EDGE_ZONE_PX` (7) of an edge = trim drag, `DRAG_START_PX` (3)
  threshold so click-to-select never creates an edit, dashed ghost geometry +
  snap marker while dragging, `Esc` cancels, release emits exactly one
  `clipMoveRequested` / `clipTrimRequested`. Track-under-cursor changes are
  limited to same-kind tracks. Hover cursors: `SizeAllCursor` (move),
  `SizeHorCursor` (trim), `ClosedHandCursor` while dragging.
- Snapping: 8 **pixel** tolerance through the rational zoom (constant reach on
  screen), attracts to playhead and to boundaries of clips outside the dragged
  group; on by default, toggled from the Timeline menu; gestures only.
- `core/commands.py`: `DuplicateClipsCommand` (block copy by uniform delta,
  links inside the block regrouped, atomic placement validation) and
  `InsertClipCommand` (explicit ripple on the target track for clips starting
  at/after the insert point, linked mates shifted as a block, insert *inside*
  an existing clip refused with an explanation).
- `ui/inspector.py` is now editable: exact source in/out, output start,
  rational rate, gain (dB), fades, Apply; link/unlink buttons; track rename +
  move up/down. All non-empty fields are parsed before anything is applied;
  invalid input is marked in place and applies nothing.
- `ui/main_window.py`: gesture signals → single core commands; `Ctrl+D`
  duplicate with numeric destination; `Ctrl+Shift+G` ripple insert; snapping
  toggle; track rename/reorder; selection sanitised after every history
  operation (stale clip ids dropped).
- Bug fixes found by the new tests:
  - Negative destinations/positions raised the model's `ValueError` instead of
    `CommandError` in `AddClipCommand`, `InsertClipCommand`,
    `DuplicateClipCommand`, `DuplicateClipsCommand` — the UI's single
    `except CommandError` would have crashed. Guarded + regression tested.
  - `test_placement` depended on `bin_controller.assets` order, which is
    import-completion (thread) order. Now assets are looked up by path.

Verified: 169 tests pass, `ruff check .` clean.

- New pure tests (`tests/test_gestures.py`): candidate exclusion, pixel-defined
  tolerance at two very different zooms, disabled snapping, nearest-candidate
  choice, exact pixel→time delta at `24000/1001`, trim source math with rate 2.
- New core tests (`tests/test_core_commands.py`): block duplicate (uniform
  shift, fresh ids, originals untouched, link regrouping, cross-track
  preservation), bad destinations, ripple confined to one track, fractional
  ripple length at `24000/1001`, insert-inside-clip rejection, linked-mate
  shifting and post-shift conflict aborting the whole insert, kind/bounds
  rejection, and `CommandError`-not-`ValueError` for negative positions.
- New GUI tests (`tests/test_editing_gui.py`, 23 tests): drag move commits one
  command and is one undo step; drag to another compatible track (+undo);
  same-track overlap refused with unchanged project and a status message;
  Escape cancels; snapping lands exactly on a clip boundary; linked pair moves
  together; right/left trim drags give exact source values (+undo); inspector
  populate/apply, exact rate and dB gain, invalid input refused with red field,
  link/unlink; duplicate block with destination and refused overlap; ripple
  insert incl. linked mates; selection survival across undo and track removal;
  gestures driven through **real Qt events** (`QTest` mouse/key), hover cursor
  shapes, snapping toggle changes the landing time, track rename/reorder with
  out-of-range refusal, and a 483-clip / 2-hour project that repaints 10×
  within 3 s while a far-end drag stays exactly `+5 s`.

Manual desktop checks (`QT_QPA_PLATFORM=xcb`, `DISPLAY=:0`, real editor
window, 3-stream `mixed.mkv` synthetic fixture, gestures driven through the
real Qt event pipeline with `QTest`; 18/18 checks passed, no failures):

- Import → place video stream 0 at t=0 and French audio stream 2 at t=2;
  output intervals shown as exact fractions.
- `Esc` during a drag cancels and leaves the project unchanged.
- Drag with snapping on: released 2 px short of the audio clip's start, landed
  **exactly** on it (`output_start == 2`).
- Trim-right drag shortened the clip, kept `output_start`, produced exact
  fractions (`[2, 73/10)` output, `src 0–53/10`).
- Undo of trim = one step, undo of drag = one step, redo restores the drag.
- Inspector: `0:00:07.375` applied as `59/8`; `25 fps` refused with the field
  marked and no edit; `24000/1001` applied with the exact rational output
  duration.
- Dragging the audio clip over the video **row** does not change its track
  (the widget only offers kind-compatible drop targets); the clip moved in
  time only.
- Placing a second video clip on the same track, then dragging it onto the
  first: refused with "Overlaps clip … clips on one track must not overlap
  (use separate tracks)", clip unmoved, nothing added to history.

## TASK_05 — Composition rendering and export — DONE

Implemented:

- `render/plan.py` — pure plan from an immutable `Project` snapshot + half-open
  output interval. `Quantisation` (global frame/sample indices, `round_half_up`,
  item lengths as index differences), `VideoItem`/`AudioItem`, stacking
  resolution (topmost enabled wins), explicit black and silence, per-item source
  ranges with rate, fade anchors in output time, conservative-end warnings, and
  a worst-case peak-level warning for summed audio. No Qt, no FFmpeg.
- `render/graph.py` — plan → one FFmpeg invocation: `[in:v:N]`/`[in:a:N]`
  stream addressing, `-ss` relative to the container's own start, exact
  `trim=end_frame` / `apad`+`atrim=end_sample` counts, aspect-preserving
  scale + pad + `setsar` + `format`, chained `atempo`, `volume=eval=frame`
  envelopes matching `core.model.envelope_gain`, `amix=normalize=0`,
  `normalise_layout()` (refuses layouts outside the documented set),
  `encoder_available()`, presets `MP4_H264_AAC` and `LOSSLESS_INTERMEDIATE`.
- `render/exporter.py` — staging file + rename on success, non-overwrite guard,
  post-render ffprobe duration check against the plan
  (1 frame + 2048/48000 s tolerance), progress from `-progress pipe:1`,
  cancellation that terminates FFmpeg and deletes owned temp files, chunked
  rendering for plans above 96 items (sequential lossless chunks joined by the
  concat demuxer into a single lossy encode) with a disk-space preflight.
- `StreamSource` grew `stream_position` and `input_start` (see
  docs/architecture.md): FFmpeg addresses streams by type + position and measures
  input `-ss` from the container's start, neither of which is the container
  stream index used as domain identity. `media.assets.AssetMetadata.position_of()`
  derives the position, `ui.main_window.core_source_for()` records both, and the
  renderer refuses rather than guessing when they are missing.
- `ui/export_dialog.py` — destination + browse, format, whole/playhead/custom
  range with exact time parsing, live plan summary (duration, frame/sample
  counts, item and black counts, geometry, colour limits, planner warnings),
  invalid range disables Start with the reason in place.
- `ui/render_worker.py` — `QThread` subclass running the render off the UI
  thread, queued progress/finished/failed/cancelled signals, cancel, `__del__`
  safety, `wait_finished()` that pumps the event loop for shutdown/tests.
- `ui/main_window.py` — File ▸ Export Composition… (`Ctrl+E`), Cancel Export,
  status-bar progress bar, overwrite confirmation, plan warnings surfaced in the
  status bar and log, export disabled with a message when ffmpeg is missing, the
  composition is empty, or an asset is missing on disk, closeEvent asks before
  abandoning a running export.

Verified: 298 tests pass (0 skipped), `ruff check .` clean.

- New pure planner tests (`tests/test_render_plan.py`, 26): half-up rounding on
  the frame and sample grids, non-frame-aligned boundaries resolved once by
  global index, stacking/black/silence, ranges, fades anchored absolutely,
  fractional rates (`24000/1001`, `25/24`), conservative ends, kind mismatch,
  unregistered streams, 2-hour plans.
- New graph tests (`tests/test_render_graph.py`, 21): argv shape, exact
  `trim`/`atrim` counts, `fps` normalisation, chained atempo staying in range
  with exact product, envelope expression vs `envelope_gain` at sampled times,
  `amix=normalize=0`, layout refusal, seek relative to container start,
  type+position addressing, refusal when position is unknown, black fill.
- New exporter unit tests (`tests/test_render_exporter.py`, 22): chunk ranges
  contiguous with exact frame/sample totals (picture-heavy and audio-heavy),
  per-chunk item bound, input deduplication bounded by items, missing
  ffmpeg/encoder/asset/directory guards, non-overwrite, temp-space preflight,
  `probe_duration` exact rational parsing and its failure paths, 2-hour planning.
- New FFmpeg integration tests (`tests/test_render_export.py`, 10 and
  `tests/test_render_ffmpeg_features.py`, 7): exports are **decoded back** and
  measured — frame colours at exact frame indices (index-selected, not seeked,
  which measured the neighbouring frame), spectral magnitude of each tone via
  Goertzel over sample-accurately trimmed windows, silence in gaps, fade level
  ramp, half-gain contribution, output stream parameters, render-range exports,
  chunked export frame-for-frame identical to single-pass, cancellation leaving
  no file and no temp files, non-overwrite protection, container-offset
  (`start_time 2.5 s`) and stream-offset fixtures, jittered/irregular PTS
  (VFR-like) sources rebased to constant output rate, a `24000/1001` source at
  25 fps output, and selecting the second audio stream of a 3-stream file with
  resampling from 44.1 kHz.
- **Corrected during TASK_08 validation.** The "fade level ramp" check above only
  covered a clip beginning at the render range start, where FFmpeg's filter clock
  and composition output time agree. A fade on a clip placed anywhere else
  rendered with **no fade at all**: the envelope was applied to the contribution
  *before* the leading silence that positions it, so the clock it was written in
  restarted at 0 and the anchors were never reached. Fixed in `render/graph.py`
  (the envelope is now applied to the positioned stream), measured in a rendered
  file by `test_fades_are_anchored_to_output_time_not_to_the_clip_local_stream`,
  pinned at graph level by `test_the_envelope_is_applied_to_the_positioned_contribution`,
  and old cached previews are invalidated by `render/cache.SEMANTICS_VERSION`.
  Discovered by the two-edition workflow check (`scripts/ab_workflow_check.py`),
  which fades a clip starting at output 2 s.
- New GUI tests (`tests/test_export_gui.py`, 26): dialog plan summary, range
  modes incl. playhead, invalid/unparseable ranges disabling Start and
  re-enabling on correction, missing directory, existing destination warning,
  planner warnings shown, preset extension; worker success/failure/cancel/
  progress signals (deterministic via a fake render), one render at a time,
  render never on the GUI thread; window wiring — modal dialog path, overwrite
  confirmation required before replacement, snapshot stability while editing,
  progress/cancel UI state, failure and cancellation messages, refusals for
  missing ffmpeg, empty composition and missing assets, and a real export
  through the controller writing a real MP4.
- `SetOutputSettingsCommand` (core) and the inspector's **Output (composition)**
  group: width, height, rational frame rate, sample rate and channel layout are
  project state, changed by one undoable edit and never inferred from an asset.
  The core rejects non-positive/empty values and no-ops; encodability is decided
  in the render layer (`normalise_layout` refuses layouts outside the documented
  set) and the inspector offers only those layouts. Field parsing is
  all-or-nothing with the offending field marked.
  (`tests/test_output_settings.py`, 16 tests, including that a settings change
  retimes no clip and that the export summary follows the current settings.)

Manual desktop check — **unattended**, `QT_QPA_PLATFORM=offscreen` (no windows on
the desktop, no human clicks; every modal dialog is located through
`QApplication.activeModalWidget` and answered by the script). Script:
`scripts/desktop_checks/export_check.py`. **53/53 checks passed, 0 failures.**
(The same script run from its scratch location and then from the repository copy
gave the identical 53/53 result.)
Fixtures generated for the run: a 4×1 s colour-block mkv (1440×1080, all-intra,
whose video stream has no container-reported duration → conservative end) and a
2 s 660 Hz stereo wav.

- Import: both files went through the real bin import queue; both reported
  editable streams.
- Composition built purely by UI interaction: Ctrl+G at playhead 1 s (picture)
  and 0 s (sound) → 2 clips on 2 different tracks.
- Output settings (1280×720, 25 fps, 48 kHz, stereo) applied through the
  inspector, i.e. chosen by the project and not inherited from the 1440×1080
  source.
- `ExportDialog` validated by driving it directly: summary said
  "Duration: 5.000s (125 frames @ 25/1 fps, 240000 samples @ 48000 Hz)",
  "Geometry: 1280x720, stereo, aspect preserved with padding, yuv420p",
  "Picture: 2 item(s), 1 black", the plain-sum mix policy and the colour
  non-conversion statement; a reversed range disabled Start with "Render range
  end is before its start"; unparseable input disabled it with the Fraction
  error; a valid custom range re-enabled it.
- Real modal export flow: Ctrl+E → dialog shown and Start clicked by the script
  → existing destination produced the "Replace existing file?" question, answered
  only then → progress reached 1.0 → `RenderResult.duration == 5` → status bar
  "Exported composition.mp4 (5.00s output)" together with the planner's
  conservative-end warning. No failure/cancellation signals, no unexpected modal
  dialogs, no `.partial.`/`.chunk` files left behind.
- Produced file measured: ffprobe reports h264 + aac, 1280×720, 48000 Hz, 2
  channels, `r_frame_rate=25/1`, duration 5.000 s (within 1 frame + AAC padding).
  Frames decoded and sampled by index: frame 0 black (no picture before 1 s),
  frame 25 = source red, 50 = green, 100 = magenta (source palette sampled the
  same way), and the 4:3 source is letterboxed inside the 16:9 frame (black side
  bar at x=40, coloured at x=700). Audio decoded and measured: 660 Hz energy
  share 0.707 while its clip runs, 0.000 in the gap after it, rms 0.088.
- Live gestures and keyboard: click selects the clip; ←/→ move the playhead and
  leave the project object unchanged; the inspector placed the clip at exactly
  7/5 s as one undoable edit; keyboard Undo then Redo worked; body drag moved the
  audio clip (0,2) → (7/2,11/2) with its length preserved and undo restored it;
  dropping an audio clip on the video track left it on its own track with the
  project unchanged; an edge drag trimmed (source_in increased, output end
  unchanged); a right-edge trim released 3 px from the playhead snapped exactly
  to 3/2 s.
- Disabling the picture track did not change the output duration (still 5 s).
- VLC played the result with dummy video/audio outputs at `--verbose 2`: its own
  `mp4 demux` module, "codec (h264) started", reached end of stream/playlist, and
  reported no corrupt/decode errors. **No human eyeballed the frames**; colour
  and audio correctness are asserted by the decoded-frame and spectral
  measurements above. Re-run with `QT_QPA_PLATFORM=xcb … show` to look yourself.

Findings recorded while writing that check (all now covered by tests):

- Keyboard shortcuts only fire for the window that Qt considers active; after a
  modal closes under the offscreen platform `QApplication.activeWindow()` is
  `None`, so the driver re-activates the window before keyboard checks. A real
  desktop does this by itself.
- Binding `Ctrl+Z` *and* `QKeySequence.StandardKey.Undo` (identical on Linux)
  yields "QAction::event: Ambiguous shortcut overload: Ctrl+Z" and Qt then
  triggers **neither** — undo died silently. Undo now has one binding, and redo
  carries both the documented `Ctrl+Shift+Z` and the platform standard (`Ctrl+Y`),
  which the README previously overstated.
- A drag that should trim must start *inside* the clip's rectangle: pressing at
  or past the boundary pixel finds no clip, so no gesture starts. The 7 px trim
  zone is measured inward from the edge.

## TASK_06 — Composition preview and precise inspection — DONE

Implemented:

- `render/plan.py` — `plan_geometry(project, scale)` plus
  `RenderRequest.geometry_scale`, so a preview is the same plan at a smaller
  picture; `Quantisation.frame_count(seconds)` (**round up**: how many whole
  output frames an output interval presents) deliberately distinct from
  `frame_index()` (the half-up *name* of the frame covering a time).
- `render/graph.py` — `PREVIEW_H264_FAST`: same container, codecs, pixel format
  and picture chain as export, encoder options tuned for speed only.
- `render/cache.py` — `render_fingerprint(project, asset_paths, start, end, scale,
  preset)`; `PreviewCache` (owns its directory, adopts pre-existing files by key,
  LRU bounded by entries and bytes, writes `…​.partial.mp4` and renames on
  success, `close()`/`prune_orphans()` delete only files it owns); `FrameCache`
  and `FrameTimesCache` bound decoded frames and probed PTS lists.
- `render/preview.py` — `preview_range()` (window around the playhead, snapped to
  whole output frames with the planner's own quantisation, clamped and walked
  back at the end, at least 2 frames, refused above the preview limit with
  "export that range instead"), `prepare_preview()` (cache hit → reused job, no
  render) and `PreviewJob`.
- `media/framegrab.py` — `extract_composition_still()` (one-frame plan, the
  exporter's picture chain and stream addressing), `still_plan_for()`,
  `picture_filter_chain()`, `source_frame_times()` (times rebuilt as integer
  `pts × time_base + start_time`, never from ffprobe's truncated `pts_time`),
  `frames_around()`/`nearest_frame()`/`presented_frame()`, and `StillFrame`
  carrying output frame index, exact output time, black flag, clip/asset/stream,
  planned `source_pts` and the real `decoded_source_pts`.
- `ui/render_worker.py` — `PreviewController` (one preview at a time, generation
  tags, a superseding request cancels and waits for the previous FFmpeg,
  `wait_finished()`); `StillWorker` + `StillController` + `WorkerThread` (a
  mailbox worker on its own `exec()` event loop, `QMetaObject.invokeMethod` to
  wake it, newest request wins, superseded results dropped, `wait_idle()`,
  `shutdown()`).
- `ui/viewer.py` — preview panel in the **Output** viewer (range fields, picture
  size 1:1…1:8, Render/Cancel/Free preview cache, Play preview, output-frame and
  source-frame stepping, Set clip in/out), three separate lines so
  preview status, inspected frame and provenance never overwrite each other, and
  explicit rendering / current / STALE / pending / failed / cancelled states.
- `ui/main_window.py` — Preview menu (Render Output Preview `Ctrl+R`, Cancel
  Pre&view, Step Output Frame ◀/▶ `Ctrl+←`/`Ctrl+→`, Free Preview Cache),
  fingerprint-based staleness marking, still requests on playhead moves, source
  stepping by real PTS, source-edge marking as ordinary trims, playback of the
  cached preview with preview-relative → output-time mapping (`playback_offset()`:
  playback starts at the playhead, moving the playhead while playing seeks the
  file instead of decoding stills, a playhead outside the rendered range is stated
  rather than silently mis-played), cache freed on
  close unless `VIDEO_EDITOR_KEEP_PREVIEWS=1`, `closeEvent` stopping render and
  decode threads, and `_invalidate_stills()` on every composition or asset change
  (the viewer cannot keep showing a picture the composition no longer makes).

Verified: 388 tests pass (0 skipped), `ruff check .` clean. The unattended desktop
check (`scripts/desktop_checks/export_check.py`, offscreen, every dialog answered by
the script) reports **80/80**, which includes all TASK_05 checks re-run on top of the
preview/still/cache checks listed below.

- New cache tests (`tests/test_render_cache.py`, 29): fingerprint sensitivity to
  timeline values, range, scale, preset and asset identity (and that a track
  rename does *not* change it), staged commit, budget eviction deleting only owned
  files, adoption of stray files, refusal to delete files it does not own,
  `close()`/`prune_orphans()`, frame cache byte budget, the cache handing back the
  caller's own frame object, `clear()` dropping everything, and PTS-list reuse.
- New preview tests (`tests/test_render_preview.py`, 15): range snapping to whole
  frames, default window around the playhead, walking back at the end, minimum 2
  frames and sub-frame compositions, `playback_offset()` mapping output time into
  the rendered range exactly (half-open end, 24000/1001-style grids), refusal on
  empty/over-long ranges, gaps
  counting towards the preview length, `prepare_preview` cache reuse (render
  skipped entirely) and a *different* key after an edit, preview request carrying
  the reduced geometry with untouched timing/frame counts, chunked previews,
  cache files never landing next to a user export and budgets being enforced,
  planning a request without rendering it, and the acceptance comparison: a preview
  of output 1–7 s (spanning the rate-2 overlay's cut, the end of the picture and
  the silent tail) is decoded back and its frames at indices 12/24/25/62/112 match
  the named source colours **in both files**, 137/149 are black in both, and its
  measured audio matches the export window by window (660 Hz present early with 990
  absent, both contributing later at the documented half-gain ratio, tail silent).
- New frame-inspection tests (`tests/test_framegrab.py`, 21), measured against
  real FFmpeg output: a still's sampled colour equals the frame the **exporter**
  writes at the same index across eight output times, frame index equals the
  full-range planner's `frame_index`, reduced `geometry_scale` changes pixels but
  not time, black gaps produce real black without a decoder, oversized geometry
  refused, missing/unregistered assets and unreadable streams reported rather than
  substituted, the second video stream addressed by position, `presented_frame`
  exact-vs-next behaviour, and on a VFR fixture (8 s @25 fps + 4 s @12 fps,
  Matroska `time_base=1/1000`) that 248 real PTS values are recovered, that
  8.4 s is **not** a frame time while 8.333 s and 8.417 s are, that stepping
  offers the real neighbouring frames on either side (and direction 0 returns the
  frame sitting exactly on the time), and that the reported source PTS is the frame
  the decoder really produces. An offset fixture (whole presentation starting at 2.5 s) pins
  that packet timestamps are already asset-local: 50 frames from 2.5 s with
  `1/25` steps, neighbours of 3.02 s being 2.98 s and 3.06 s, and a still of that
  asset reporting `source_pts == decoded_source_pts == 127/50`.
- New GUI tests (`tests/test_preview_gui.py`, 22): range fields track the
  composition until typed over, reversed/unparseable ranges refused without
  rendering, render/cancel/failure messages, cache reuse producing no second
  render, staleness after an edit vs after a rename, playback mapping preview-
  relative time to output time, playback **starting at the playhead** and a
  playhead move seeking the file instead of decoding stills (with a pause ending
  the seeking and an out-of-range playhead being reported), the playhead decoding
  the exact output frame
  (frame 8 at 0.3 s ⇒ source PTS 8/25), decoded-frame reuse instead of a second
  decode, source stepping by real PTS with `Set clip in/out` producing ordinary
  trims, stepping stopping at the end of a stream, black frames offering no source
  stepping, obsolete results dropped during rapid scrubbing, cache freeing deleting
  only cache files, the decoded-frame cache staying inside its RAM budget, and
  shutdown leaving no running thread.
- Unattended desktop check extended (see below): `Ctrl+R` renders the typed range
  at 1:2 into the cache; ffprobe reports h264 + aac at 640×360, `r_frame_rate=25/1`
  and a 2 s duration; sampled preview frames equal the source colours and equal
  the **exported** file's picture at the same output time ((0,127,0) both); the
  660 Hz tone is in the preview mix; moving the playhead decodes frame 50 whose
  centre pixel equals the export's frame 50; `Ctrl+→` moves exactly 1/25 s and
  decodes frame 51; source stepping 26/25 → 27/25 lands on a real probed frame and
  leaves the output frame unchanged; a track rename keeps the preview current
  while a clip move marks it STALE and disables playback; undo + re-render reuses
  the cached file with **zero** new renders; a 1:1 whole-composition request is
  cancelled mid-render, reports the cancellation, and leaves no `.partial.` file;
  Free preview cache deletes every cached file the run created.

Findings recorded while building this (all now covered by tests):

- PySide6 `QThread` has **no public `wake()`**, and a moved-in worker receives
  nothing unless `run()` enters an event loop: the still worker uses `exec()` plus
  `QMetaObject.invokeMethod(..., QueuedConnection)`.
- PySide silently **truncates** signal arguments when the slot declares fewer
  parameters: connecting `failed = Signal(int, str)` to `def _on_preview_failed(
  message)` passed the *generation* as the message, so failures displayed "FAILED —
  1". Every preview/still handler now takes the full argument list.
- Emitting a signal through a helper (`signal.emit(*args)`) raises
  `TypeError: progress(int,double) needs 2 argument(s), 1 given!`; each signal is
  emitted explicitly with the generation bound as a default argument.
- `timeline.set_playhead()` used to emit `playheadChanged` only for
  user-initiated moves, so programmatic moves (and the still frame under them)
  went unnoticed. The signal now always fires; `from_user` only records *how* the
  playhead moved for status messages.
- A still request made before the first asset import (or before any edit) means a
  window whose playhead sits at 0 shows nothing at all; composition changes and
  completed imports now refresh the decoded frames.
- Reporting `at_or_after` (the *next* frame) as the frame a seek produces was an
  off-by-one: `presented_frame()` prefers the frame exactly at the planned time and
  only falls back to the next one, which the VFR fixture shows is 8.417 s for a
  planned 8.4 s.
- Cancelling a preview leaves nothing behind only if the FFmpeg process has really
  exited first (`_terminate()` waits), and the desktop check now clears its own
  scratch cache directory first so an earlier crashed run's debris cannot be
  mistaken for a leak.
- **Real PTS are already asset-local.** An earlier revision computed them as
  `pts × time_base + start_time`, which double-counted the offset: a file whose
  whole presentation starts at 2.5 s reported its first frame at 5 s, so source
  stepping offered times with no frame at them and an edge marked from one was
  seconds away from the picture on screen. Measured on Matroska and MP4 with both
  whole-asset and per-stream offsets, the fix is `pts × time_base` alone, with a
  regression test on the offset fixture (frame at 2.54 s, neighbours of 3.02 s are
  2.98 s and 3.06 s).
- A test session that leaves a window open leaves its still-frame thread running,
  and Qt aborts the interpreter at exit ("QThread: Destroyed while thread is still
  running", then a core dump) *after* printing the results, which made an otherwise
  green run look broken. `tests/conftest.py` now closes leftover windows and stops
  their render/decode workers at session end, and the suite exits cleanly.

Measured latency (this machine, system FFmpeg 8.1.3, CPU decode; not a benchmark,
so the UI can be judged honestly — note Qt Multimedia logs its own bundled FFmpeg
9.0.1, which is not the copy used for renders): one composition still costs about
**0.40 s** at 128×96 output and **0.47–0.51 s** at 1280×720 (1:1 or 1:2) —
dominated by starting a decoder process, not by pixel count. Listing a stream's
real PTS costs about **0.24 s** for 100 packets (cached per stream, so stepping
after the first step is immediate). Still decodes are asynchronous and
newest-wins, so scrubbing stays responsive; each decode is one frame, never a
range.

Limitations, stated rather than hidden:

- Preview playback is a rendered range through Qt Multimedia, not real-time NLE
  playback: starting a preview costs a full render of that range, seeking inside
  it is the media backend's seek, and the picture is deliberately lower
  resolution. The default window is short and the range is capped; longer ranges
  should be exported.
- A decoded still is one frame at a time; there is no continuous output-mode
  playback of the composition and no timeline scrubbing preview.
- Still frames are decoded with the exporter's picture chain, so the same colour
  handling limitations apply (no colour space/transfer conversion, no HDR).
- `Set clip in/out` writes the *planned* asset-local time (the model is
  continuous); the viewer states the real frame the decoder produced alongside it.
- Preview cache files are ordinary MP4/H.264/AAC files owned by the application and
  are deleted only by eviction, Free preview cache, or window close.

## TASK_07 — Project files, recovery and relinking — DONE

Implemented:

- `project/serialize.py` — the versioned document schema (documented in the
  module docstring and README), exact `"num/den"` rational encoding, strict
  decoding that **refuses unknown fields and unknown versions** with diagnostics
  naming the field/version, duplicate-id detection, and the migration policy
  (`SCHEMA_VERSION`, `MIGRATIONS`). `Navigation` (playhead/zoom/scroll/selection)
  is optional, clamped on load and never part of dirty tracking.
- `project/storage.py` — `build_document` / `decode_payload` / `save_document` /
  `load_document`; `relative_reference` (relative only when it stays inside the
  project directory); atomic write (sibling `.tmp`, `flush`+`fsync`,
  `os.replace`, no debris on failure); `AssetState` (`online`/`missing`/
  `changed`) from recorded size + `mtime_ns`; validation that combines schema,
  cross-references, `validate_project` and non-fatal warnings when saved clip
  intervals no longer fit the recorded stream bounds or the frame rate differs.
- `project/recovery.py` — `RecoveryStore` (app-owned directory
  `$VIDEO_EDITOR_RECOVERY_DIR` else XDG, session key = hash of the project path
  or `unsaved`, headers, pruning, corrupt-snapshot skipping, `discard()` that
  removes only its own files), `disk_ahead_of_snapshot()`, `describe_snapshot()`.
- `media/serialization.py` — asset/`StreamMetadata`/`StreamSource` records,
  encoded and decoded with the same strictness, so recorded probe metadata is
  preserved exactly and a project can be inspected offline.
- `media/relink.py` — `probe_replacement` + `validate_replacement` +
  `relink_asset`: same index/kind, bounds covering every clip interval, same
  frame/sample rate, picture size unless knowingly accepted, notes for
  renumbered streams and shifted container start.
- `core/commands.RelinkAssetCommand` — atomic replacement of an asset's
  registered sources; refuses a partial relink or one that would leave a clip
  outside its stream; undoable like any other edit.
- `ui/main_window.py` — Project menu (New/Open/Save/Save As, Media Status…,
  Relink Missing or Changed Asset…, Recovery Snapshots…), dirty-state title with
  `*`, `_confirm_replace`/`_confirm_quit` unsaved-work prompts, `_write_project`
  (atomic, then dirty baseline + snapshot), relink offer/dialog/refusal, offline
  rendering refusal naming asset + state + path, autosave timer
  (`VIDEO_EDITOR_AUTOSAVE_SECONDS`, default 120 s, `0` off), snapshot-on-close
  for unsaved work, startup restore/discard **only** from `run_app`, restore
  refused when the project file is newer, `_missing_asset_names()` made precise.
- `ui/media_bin.py` — `reset`/`add_external`/`reindex`/`rebuild`/`refresh_asset`
  so the bin follows a loaded project and a relink.
- `ui/viewer.py` — `clear_preview_state()` (a preview belongs to one project).
- `ui/timeline.py` — `BASE_PPS` so a saved zoom means the same thing next time.

Verified as closed: `pytest -q` under `QT_QPA_PLATFORM=offscreen` — **517 passed,
0 failed, 0 skipped** in 139 s, repeated three times with the process exiting
cleanly each time; `ruff check .` clean. The unattended desktop
acceptance run passed **126/126** checks (`exit=0`, no crash at exit): import
queue, gestures, export dialog and overwrite consent, measured export frames and
tones, composition preview and still-frame inspection, cache lifetime, then the
project legs — save over an existing file with and without consent, reopen in a
second window and re-export comparing frames/tones, relative references after a
move, missing-asset detection, offline save, relink, refusal of an incompatible
replacement, recovery snapshot → restore → refuse-when-disk-is-ahead → discard,
the unsaved-work quit prompt, and VLC playback. The suites written for this task
are 83 tests: `tests/test_project_storage.py` 36,
`tests/test_project_relink.py` 10, `tests/test_project_save_gui.py` 26 and
`tests/test_core_history.py` 11 (the last two cover the dirty-baseline rules this
task added).

- Storage tests cover: round-trip of every domain value (odd fractions, rates,
  link groups, fades, gains, muted/hidden tracks, unknown stream end staying
  `None`), exact string rationals on disk, optional+clamped navigation, relative
  references only inside the project directory, a moved project+media pair
  resolving again, absolute references staying absolute, missing/changed/probe-
  failed asset states, "recorded metadata is the baseline" (nothing re-probed or
  adopted), warnings when clips no longer fit, future schema refusal naming the
  version and keys and promising the file was not modified, unknown-field refusal,
  missing-version refusal, no-migration refusal for older versions, corrupt/
  truncated/binary/directory inputs, decimal times rejected as inexact, domain
  invariant validation on load, duplicate ids, and atomicity: `os.replace`
  failing leaves the old file byte-identical with no `.*tmp*` debris, a missing
  directory is reported, three successive saves leave exactly one file.
- Relink tests cover: stable asset id and label preserved, timing untouched,
  missing/kind-swapped stream refused with the replacement's actual stream list,
  material the replacement cannot supply refused with the exact clip interval,
  different frame rate refused as a different timing base, picture size needing
  explicit acceptance, renumbered streams reported and used for addressing,
  unprobeable replacement refused, container offset reported without changing
  source times, and the command's atomicity/undo plus its refusals.
- GUI tests cover: save → reopen in a second window with exact project equality
  (ids, order, fractions) plus navigation restore and clean/undo-free state,
  dirty tracking through save/undo/redo, navigation never dirtying the project,
  Save As rewiring references, the overwrite confirmation on both paths, five
  kinds of unreadable document leaving the current work intact, future-schema
  files not rewritten, New/quit unsaved prompts (Cancel keeps the work),
  a failed save leaving the file byte-identical and the session still dirty,
  relative paths after moving the folder, offline load → refusal → save → relink
  → undo → refusal of an incompatible replacement → a relink whose streams match
  exactly completing as a media change without an edit, media status listing,
  autosave firing on a timer (once, not repeatedly) and restore bringing back the
  exact composition + playhead as **unsaved** work, restore refused when the disk
  file is newer, and startup recovery never interrupting a plain window.

Findings recorded while building this (all now covered by tests or documented):

- **The overwrite consent prompt was inverted.** `_confirm_save_target` returned
  `not (path.exists() and self._confirm_overwrite(path))`, which *refused* the
  write when the user answered "Yes" and *performed* it when they answered "No".
  Reading the test result for the "No" case (`_save_project` returned True) is
  what exposed it. Now: proceed unless the file exists and the user refused.
- **Message-box buttons must be named, never counted.** Qt lays a `QMessageBox`
  out by role and platform style, so a Save/Discard/Cancel box really orders as
  Save…, Cancel, Discard. Code that mapped the clicked button to a position in
  `box.buttons()` therefore read "Cancel" as "Discard" — pressing Cancel on the
  unsaved-work prompt destroyed the work. `_ask` now matches the clicked button
  to the *caller's own* button list by label and returns that index; the GUI
  tests and the desktop check answer dialogs by label for the same reason. A
  suppressed or Escape-closed prompt returns "no choice", which every caller
  treats as a refusal, never as consent.
- **`replace_project(keep_dirty=True)` could not make a new session dirty**,
  because the baseline had already been copied from the incoming content at
  construction. Recovered work therefore looked saved, so closing the window or
  starting a New project would drop it without a word. The baseline is now
  `None` when nothing is behind the content (`ProjectSession(saved=False)`),
  and `is_dirty` is true until the first write.
- **A QTimer interval of 0 means "as fast as possible", not "off".** The
  documented `VIDEO_EDITOR_AUTOSAVE_SECONDS=0` produced a continuous snapshot
  loop; in a test session it also let a window left open by one test write into
  another test's recovery directory. The timer is simply not started for 0.
- **The first save wrote absolute media references** because the document was
  built from `self.project_path` (still `None`) instead of the destination that
  was handed to the save. Relative references are now resolved against the
  directory the file will really live in.
- **Opening an unreadable file used to ask you to discard unsaved work before
  reading it**, so a bad click cost the work and then failed anyway. The file is
  now read and validated first; the unsaved-work prompt only appears when the
  work is genuinely about to be replaced.
- `decode_project` is given the **whole document**, so its "unknown field" set
  must include the sections other decoders own (`schema_version`, `application`,
  `assets`, `navigation`); otherwise every real file is rejected as if it were
  from a newer schema. Caught by the round-trip test, not by inspection.
- The unsaved-work prompt turned every existing GUI test that closes a window
  after an edit into a modal that nobody answers — the suite blocked instead of
  reporting. The prompt is therefore gated by `MainWindow.quit_confirm_required`
  (on for `run_app` and for the desktop check, which answers it; off in the test
  fixture), and tests that want the real prompt provoke it deliberately. A
  blocking offscreen `QMessageBox` does not time out: it just hangs.
- Faking a modal in tests cannot be done by replacing `clickedButton` (Shiboken
  ignores a Python attribute of that name) — the chosen button has to be
  `click()`ed, which is also what a user does. And `QMessageBox.exec` has to be
  replaced with a plain function in the class dict, so Qt passes the box it
  opened; a bound method would be handed back unbound and receive no box.
- Recovery snapshots must be keyed **per project** and scanned for both the
  project's key and `unsaved`; a snapshot with no project path still has to be
  findable after a crash, which is the whole point.
- Dirty tracking is value equality against the saved baseline, so undoing back to
  saved content clears the mark — the title's `*` is honest in both directions.
  The title was also not being refreshed on history changes at all, so the mark
  appeared only after a save; `_refresh_history_actions` now refreshes it.
- **A relink to a file whose streams match the recorded ones exactly was reported
  as a failure.** `_relink_asset_to` ran the composition half through `_apply`,
  which returns "the project did not change" — and the window treated that as a
  refused edit, so the media half (bin row, recorded path) was never updated and
  nothing was said. A replacement is allowed to change no stream information at
  all: the relink now completes, states that the composition is unchanged, and
  leaves undo history alone, because a no-op is not an edit. Found while
  connecting the TASK_08 decoration layer to a relink, and covered by
  `test_a_relink_to_an_identical_file_changes_the_media_not_the_composition`.
- **Recovery discovery was keyed so narrowly that it could not do its job.**
  Snapshots are stored per project, and a window only looked under *its own* key
  plus the never-saved one — but after an abnormal exit the application starts
  with no project open, so the snapshot of the film you were editing sat in the
  recovery directory invisible. A window with no project now finds them (and
  restoring reclaims the project file they belong to), while a window that does
  have a project open still sees only its own work and the unsaved one. Pinned by
  `test_a_start_up_window_finds_the_snapshot_of_the_project_that_was_open` and
  `test_an_open_project_is_not_off_another_project_s_recovery_work`.
- **`StandardKey.Redo` is not always Ctrl+Y.** Under a Wayland/Gtk theme it
  resolves to Ctrl+Shift+Z — the same chord the README documents — so the Redo
  action claimed one chord twice, Qt reported "Ambiguous shortcut overload" and
  the shortcut silently stopped working. It looked fine in the offscreen test run
  and failed on the desktop. The chords are now de-duplicated by their text (what
  Qt compares) and Ctrl+Y is listed explicitly, so both documented chords work on
  either platform; the desktop check additionally fails loudly if any two actions
  claim one chord.

The acceptance harness needed fixing too — each of these was found by *running*
it unattended, not by reading it:

- **The documented "headless" invocation was not headless.** It inherited the
  desktop platform, so the run opened a real window on the user's screen and sat
  in front of a modal asking for a click. The script now forces
  `QT_QPA_PLATFORM=offscreen` unless a desktop run was asked for (`show`) or the
  platform was set explicitly.
- **Answered dialogs were remembered by `id()`.** CPython reuses an address as
  soon as the closed dialog is collected, so the *second* identical prompt (the
  second "replace this project file?") looked already handled and was never
  answered — the run blocked waiting for a human. Dialogs are now remembered as
  objects.
- **A step read `assets[].reference` where the document writes `assets[].path`,**
  a `KeyError` that aborted the project leg precisely where it had never
  previously reached. It is fixed, and the legs behind it are now exercised.
- **Teardown closed windows through the same unsaved-work prompt the legs were
  testing,** so a refused close left a window open and every later leg inherited
  the mess. Teardown now states its own decision instead of asking.
- **A dialog the poller cannot see would hang forever.** There is now a watchdog
  that prints which dialog was blocking and exits non-zero: an unattended check
  must fail loudly rather than wait for someone to click.
- **A green suite was also aborting the process.** After printing "517 passed",
  pytest sometimes died with a segfault or "pure virtual method called" (only
  when stdout was a pipe, so it looked intermittent). Cause: tests that drop a
  `MainWindow` without closing it leave its preview/still/render threads and the
  TASK_08 decoration worker alive while the C++ `QApplication` is torn down first
  — and destroying a running `QThread` aborts the process. The session fixture
  now closes every open window through the window's real shutdown path and stops
  any remaining extraction thread (`decorations.shutdown_all()`, backed by a weak
  registry so a forgotten layer is still reachable). Three consecutive full runs
  now finish `exit=0`; the crash was timing-dependent, so one clean run was not
  evidence.

Limitations, stated rather than hidden:

- Recovery is a snapshot safety net, not a session journal: it restores
  composition + navigation, not undo history, selection of docks, or which
  viewer was open.
- Asset identity is `size + mtime_ns` (no content hashing of films), so a
  replacement with the same size *and* mtime is indistinguishable; relinking
  probes and validates instead of trusting identity alone.
- A relink never adjusts clip timing, so a genuinely different edition needs
  manual re-cutting (which is the product's purpose, not a bug) — it will refuse
  rather than silently retimes.
- Project files are readable JSON but not hand-edited-friendly at film scale
  (one asset record per file, full probe metadata); no compression is applied.

## TASK_08 — Manual editor completion and realistic workflow validation — DONE

Implemented:

- `media/waveform.py` — `audio_envelope(path, stream, start, duration, buckets)`:
  peak buckets for one stream over an asset-local range through FFmpeg
  (`asetnsamples` → `astats` → `ametadata=print`), reading only the requested
  window, refusing (`WaveformError`) on a bad range, an unknown stream, more
  buckets than `MAX_BUCKETS`, or output that cannot be parsed. No Qt, no
  fabricated peaks.
- `media/thumbnails.py` — `video_strip(...)`: one `image2pipe`/MJPEG contact
  strip per clip range at the requested granularity (`MAX_FRAMES` cap), with the
  frame times it actually produced, so a decoration can be placed by real PTS.
- `ui/decorations.py` — `ClipDecorations`: plans what the **visible interval**
  needs, on a fixed granularity ladder (`ladder_step`, `thumb_box`), caches per
  asset + stream + **file identity** in byte budgets (`ENVELOPE_BUDGET` 2 MB,
  `STRIP_BUDGET` 6 MB, LRU), queues at most `MAX_QUEUED_JOBS` 32 jobs on **one**
  worker thread per window, delivers by signal, remembers failures
  (`MAX_TRACKED_FAILURES`) instead of retrying every repaint, and has a real
  `shutdown()` (a live `QThread` must never be dropped). `shutdown_all()` exists
  for test/process teardown.
- `ui/timeline.py` — paints delivered envelopes/strips inside the clip shape,
  always draws geometry/labels/selection/playhead, schedules decorations on view,
  selection and project changes, and declares `WIDGET_KEYS` (its own chords)
  beside the handler. Clips narrower than `MIN_CLIP_PIXELS` and clips outside the
  view are not scheduled at all.
- `ui/main_window.py` — `decoration_material()` (asset + stream + resolved file
  for each clip, `None` for material that cannot be read),
  `refresh_decorations()`, `_forget_decorations()` on project/relink changes, and
  decoration failures surfaced in the status bar rather than hidden.
- Help ▸ Keyboard and Workflow… (`help_action`, `_chord_rows()`, `_help_text()`,
  `WORKFLOW_STEPS`): the chord list is read from the live actions, the
  application states its own manual workflow, and About now points there instead
  of carrying a second hand-kept list.
- `ui/viewer.py` — the preview range fields are labelled as the **output interval
  under review** (`preview_range_hint`), and the render button's own label states
  which range clicking it would render.
- `scripts/make_ab_editions.py` — generates the two synthetic editions and prints
  the manual recipe (clip, track, source file/stream, source in/out, output start,
  rate, gain, fade) plus the properties the result must show, all derived from the
  fixture table rather than prose. Refuses to overwrite without `--force`.
- `scripts/ab_workflow_check.py` + `scripts/desktop_checks/editions.py` — the
  A/B acceptance harness: one table (`PICTURE`, `UNDERNEATH`, `SOUND`) both builds
  the composition and states what the rendered file must contain.
- `docs/ab-workflow.md` — the manual recipe a person follows (fixture table, the
  14 clips with exact times, what must and must not appear) and what the automated
  run measures instead.
- `scripts/long_project_check.py` + `scripts/desktop_checks/long_project.py` — the
  long-timeline profile.

Bugs found by this task's validation and fixed, each with a regression test:

- **Fade envelopes were never applied to a clip that did not start at the render
  range start.** `render/graph.py` put `volume=…:eval=frame` on the clip's own
  sliced stream, before the leading silence that positions the clip inside the
  range, while the expression is written in time relative to the range start: the
  filter clock restarted at 0 and the anchors were never reached, so the export
  contained no fade at all. The envelope is now applied to the positioned stream.
  The earlier export test passed because its clip starts at 0, where both clocks
  agree. Measured in a rendered file by
  `test_fades_are_anchored_to_output_time_not_to_the_clip_local_stream`, pinned at
  graph level by `test_the_envelope_is_applied_to_the_positioned_contribution`, and
  `render/cache.SEMANTICS_VERSION` (now 2) stops an old preview being served as
  current. Found by the A/B check, which fades a clip placed at output 2 s.
- **Every playhead move re-stat-ed a file once per clip.**
  `MainWindow._missing_asset_names()` looped over clips and called `is_file()` for
  each, ~5 ms per move at 843 clips pointing at two files; it is a guard on the
  still-frame path, so it ran constantly. Now checked once per asset — playhead
  moves over a 2 h timeline measured **1191 ms per 200 moves before, 38 ms after**.
  Pinned by `test_a_long_timeline_checks_each_asset_once_not_once_per_clip`
  (counts the reads, not the timing).
- **Decoration scheduling consulted every clip in the project** — file check and
  plan arithmetic included — 9 ms per view change at 843 clips. The visible
  interval is now tested first, and the scan costs a comparison per hidden clip.
  Pinned by `test_only_clips_inside_the_view_are_consulted`.
- **The exporter's missing-source message named no file** (`Asset 6ed750c5… is
  missing on disk`): an asset id is not something a user can act on. It now names
  the recorded path, separately for "no path recorded" and "path not readable".
- Two harness defects in the A/B check itself: `Project.output_end` read as a
  property (it is a method, and a truthy bound method made the check pass while
  asserting nothing), and bin assets looked up by filename after a leg had renamed
  the file (now keyed by resolved path). A check that prints a constant detail on a
  PASS was also made honest.

Verified: `pytest -q` under `QT_QPA_PLATFORM=offscreen` — **537 passed, 0 failed,
0 skipped**, process exit 0; `ruff check .` clean. The three unattended desktop
checks each pass with **0 failed checks**: the window acceptance run (**133/133**),
`scripts/ab_workflow_check.py` (**197 checks**) and
`scripts/long_project_check.py`. Results are reported from single runs; where a
result is intermittent it is recorded as an open defect below rather than settled by
repetition.

Measured on this machine by one run of the long-project profile (2 h output,
843 clips, 3 tracks, mixed rates, 128×96, 25 fps):

- whole-timeline planning: 180 150 output frames, 721 picture + 482 sound items
  in **0.77 s**; a 10 s window in the middle of the same timeline in **5.1 ms**
  (3 items — the window does not pay for the timeline);
- a still frame decoded 1.5 h into the timeline: **0.37 s**;
- timeline repaint (median of 3 grabs within that run): **30.9 ms** with the whole
  2 h in view at 0.25 px/s, 16.3 ms at 1 px/s, **10.0 ms** at 50 px/s; **5 child
  widgets for 843 clips**, so the timeline is painted rather than populated;
- 154 clip hit-tests in 88.7 ms; 200 playhead moves in **36.9 ms**; an edit plus
  its undo across 843 clips in 17.6 ms;
- decoration caches after refreshing a long view: **146 kB held against an 8 MB
  budget**, 24 jobs queued against the cap of 32; 15 OS threads in the process
  (one decoration worker, the rest Qt's); peak RSS for the whole check
  **150 MiB**; at most **2** FFmpeg child processes during a render;
- a 290 kB project saved in 0.01 s and read back in 0.03 s with all 843 clips.

These are single-run figures; the checks assert budgets (a repaint under 500 ms, a
cache inside its budget), not these numbers, because timings depend on the machine
and what else is running on it.

What the A/B check measures (12 s output, 128×96, 24 fps, 4 tracks, 14 clips):
the colour on screen at every output frame against the intended cut (including
that covered material on a lower track is never seen and B's white frame never
appears); each tone's presence and level through Goertzel windows, including the
summed 550 Hz/770 Hz region measured as a 0.50/0.50 share, the half-gain clip at
ratio 0.499, the fade-out ramp measured **inside** the ramp, and silence in the
9-10 s gap; a 5-7 s interval rendered on its own and measured; a range outside the
composition refused; a cancelled render leaving no output and no `.partial.`
temporary; rendering refused after a source was moved, then accepted after
relinking; and the saved project reopened with the same composition.

Findings recorded while building this (all now covered by tests or documented):

- **The decoration layer was reporting failures nobody listened to.** It emits
  `complained` with the reason a clip has no picture or waveform, and the timeline
  writes that reason on a wide enough clip, but the window never connected the
  signal — while the documentation promised the status bar would say so. The
  connection and `_on_decoration_failure` now exist, tested by
  `test_a_decoration_failure_is_stated_not_hidden`.
- **OPEN DEFECT — the suite (and possibly the application) can abort during exit
  teardown.** Symptom: the run prints its result and *then* the process dies —
  `Segmentation fault`, `Bus error`, or `QThread: Destroyed while thread
  'clip-decorations' is still running` followed by a core dump — with the failure
  varying between runs of identical code. Cause: a window that is only **closed**
  stays alive, so its threads, media players and child widgets are destroyed while
  PySide6 is already running its own `destroyQCoreApplication()` cleanup at
  interpreter exit, and that ordering is not safe. It reproduced reliably in
  isolation (8 of 8 runs of `tests/test_viewer.py`, which holds three windows,
  while each test in it was clean alone: 0 of 8) and intermittently for the whole
  suite. What was changed: `MainWindow._shutdown_preview()` is idempotent and
  releases the media sources it held; `ClipDecorations.__del__` stops its thread
  even when the worker is unreachable; `run_app()` and the test session fixture now
  destroy the window (`deleteLater()` + processing events) while `QApplication` is
  still alive. Regression tests added for the two window-level guarantees
  (`test_shutting_a_window_down_twice_is_safe`,
  `test_a_layer_dropped_without_shutdown_does_not_take_the_process_with_it`).
  **Status: not proven eliminated.** It has not been reproduced since those
  changes, but a defect that depends on teardown order and object lifetimes cannot
  be declared fixed by the runs that happened to be performed, so it stays listed
  under *Outstanding environment checks* rather than being closed here. Repeating
  the suite was used only to reproduce and then bound the problem during diagnosis;
  it is **not** this project's verification method, and a task is now closed on a
  single reported run with its exit code. Records above that mention three
  consecutive runs describe what was done at the time, not the standing practice.
- A check that only reads back *structure* hides real defects: the fade bug lived
  behind a passing export test because that test's fixture happened to place the
  faded clip at the range start. Fixture tables should state expected **media**,
  and the measurement should be taken somewhere the bug could hide.
- The A/B fixtures need no attenuation for the mix warning to be meaningful:
  lavfi `sine` peaks ≈0.124 (−18 dBFS), so two overlapping contributions measured
  0.2488 after the plain sum — the plan's "can sum to 2.00× full scale" is a
  conservative gain bound, not observed clipping.
- `threading.enumerate()` cannot see Qt worker threads, so a thread-count check
  written against it asserts nothing; the long-project check counts the process's
  own `/proc/self/task` entries instead.
- The timeline's own chords (`+`/`-`, `Home`, arrows, `Esc`, Ctrl+wheel) are not
  `QAction` shortcuts, so a generated chord inventory needs them declared
  explicitly — and an old module docstring claiming `Ctrl+Plus` was wrong.

Limitations, stated rather than hidden:

- Decorations are validated by measurement (bucket counts, byte budgets, PTS
  placement, "nothing painted before delivery") and by the window check confirming
  something arrives; nobody has judged on screen whether a strip is *useful* at a
  given zoom ladder rung. That is a human judgement left for the review.
- The long-project profile uses two 2-minute synthetic sources reused across 843
  clips. It measures timeline scaling, not decode cost of a real feature-length
  file; still-frame seek latency on long-GOP real sources remains unmeasured.
- No full-length render was performed: full-duration *planning* and selected
  windows are what TASK_08 requires, and the chunked path is exercised in tests.
- The real-film smoke-test procedure (README, *Real-film smoke test*) has not been
  carried out: no copyrighted media is bundled and none was used. Perceptual
  checks — glitches at cuts, drift over minutes, how a preview or thumbnail looks
  and sounds — still need a human with real films.

## TASK_09 — Protect source media and enforce asset identity — DONE

Corrective milestone on the review of `0c6b8f1`. No new editing feature.

Findings confirmed against the code, and their fixes:

| Finding (baseline) | Fix |
| --- | --- |
| `RenderRequest.resolve_tools` accepted destination == an imported media path when `overwrite=True`, and `render()` ended in `staging.replace(destination)`; the UI's overwrite prompt claimed imported assets are never modified | `fs.protection.DestinationGuard` is checked in `resolve_tools()`, again before publication, and in `save_document`; a collision raises before anything is staged, regardless of `overwrite` |
| Save As accepted an arbitrary existing filename; `save_document` replaced it | `save_document(..., protected=..., consent=...)`; media collision refused, replacement needs a consent captured from that exact file |
| Existence checked, identity not: a different encode at the same path was used with stale bounds/indexes during a session | `fs.identity` states `ONLINE/MISSING/CHANGED/UNREADABLE`; `MainWindow._availability()` re-checks per asset and feeds media status, stills, stream previews, decorations and render preflight |
| Preflight/validation happened long before publication; an unconditional replace could clobber a file created meanwhile; a cancel after the last progress event could still publish | `fs.protection.publish` (no-clobber `os.link` / consented `os.replace`), `Consent.capture` at preflight re-checked immediately before publishing, and a cancellation check after verification |
| Identity/availability existed only in `project/storage.py`; the UI used `is_file()` | One policy in `video_editor/fs/`, asset helpers in `media/availability.py`, `storage.AssetState` now an alias of `fs.identity.AssetStatus` |

Design notes:

- New lowest package `video_editor/fs/` (stdlib only, imports nothing from this
  project) so `media`, `render`, `project` and `ui` share one rule set; the
  asset-typed layer is `media/availability.py`. Dependency edges added:
  `render → fs`, `project → fs`.
- Scope is honest in both directions: source checks cover the assets the
  rendered **range** reads (`RenderRequest.assets_used(plans)` →
  `check_sources`), destination protection covers **every** asset of the
  catalogue including unplaced/muted ones, plus the project file for renders.
- Sources are validated before decoding **and** again before publication, and
  per asset rather than per clip (the decoration layer likewise: the
  `Job` carries the *recorded* identity and re-checks it at decode time, so a
  file swapped after scheduling cannot be drawn as this project's media).
- Identity is size + mtime_ns — the same policy the project format has always
  written. A file rewritten with an identical size *and* mtime is not
  detectable and the docs say so; what is caught is a re-encode, a replacement
  or a truncated copy.
- Publication rules: nothing there → `os.link` (an `EEXIST` race is a refusal,
  not an overwrite); something there → `Consent.capture`d identity re-verified,
  else refuse; cache-owned destinations → `Consent.as_owner`, allowed only after
  `PreviewCache.owns()`. The previous file is never removed before a successful
  publish; staging leftovers are always cleaned.
- Wording changes users will see: MISSING now says "…is not there: it was moved,
  renamed or is on a volume that is not mounted", CHANGED says "…is not the file
  recorded here: it was X, it is now Y… may be a different encode". Tests that
  asserted the old sentences were updated deliberately.

Verified (single runs):

- `pytest -q` offscreen: **580 passed, 0 failed, 0 skipped**, exit 0
  (537 before this task: 43 new tests in `tests/test_media_protection.py` and
  `tests/test_ui_source_safety.py`, plus additions to the storage, exporter,
  export and framegrab test modules).
- `ruff check .`: clean.
- Unattended desktop checks after the change, each one run: window acceptance
  **133/133** (`exit=0`), two-edition A/B workflow **197 checks / 0 failed**
  (`exit=0`), long-project profile **21 checks / 0 failed** (`exit=0`).
  The A/B check initially failed on this task: it asserts that a moved-source
  refusal *names the state and the file*, and the new wording had dropped the
  state word. The exporter message now carries it
  (`… cannot be used before rendering [missing]: edition_b.mkv (…) is not
  there…`), which is what the check — and the user — needs.

Regression tests added (all with synthetic files, never user media):

- `tests/test_media_protection.py`: identity states (including a directory and
  an uninspectable path as UNREADABLE, and "no recorded identity claims
  nothing"); guard by path, relative alias, symlink, hard link and an
  *outgoing* symlinked directory; `publish` no-clobber, consented replacement,
  changed-after-consent refusal, vanished-then-recreated refusal, protected
  media refused despite consent, owner-authorised cache replacement, directory
  destination.
- `tests/test_render_exporter.py`: export onto an asset (overwrite=True) refused
  with the bytes unchanged and nothing staged; symlink/hard-link aliases;
  an **unused** asset still protected; a destination that appears mid-render
  survives byte-identical; a destination replaced after consent is refused; a
  source swapped mid-render is refused **before publication**; a cancel set
  after the last progress event publishes nothing. Range scoping: an offline
  asset the range never reads does not block the render.
- `tests/test_project_storage.py`: Save onto an asset refused (message names the
  asset, no temporary debris, media bytes unchanged), symlink/hard-link targets
  refused, a document created after the consent is never clobbered, and the two
  existing atomic-save tests now carry the consent they imply.
- `tests/test_framegrab.py`: a still of a replaced source is refused by the
  identity check (proven by decoding the *same bytes* when no identity is
  recorded).
- `tests/test_ui_source_safety.py` (window-level, prompts recorded not shown):
  CHANGED vs MISSING wording; 42 clips cost 3 availability checks; export onto
  imported media refused with the film byte-identical; hard/symlink alias and
  unused-asset protection; export onto the project's own `.vep` refused; Save As
  onto media refused with no debris; saving the project document still works;
  timeline pictures withheld for a changed asset and restored by a validated
  relink; relink refuses an unreadable target and changes nothing.

Deliberate deviations: none. Requirement 3's "do not stat every clip on every
paint" is enforced by the once-per-asset catalogue check and asserted by
`test_availability_is_checked_once_per_asset_not_per_clip`.

## TASK_10 — One transactional project document and usable linked editing — DONE

Corrective milestone on the review of `2205d37`. No new editing feature: the
editing was already there, but its *bookkeeping* was split in two, and that
split was observable as data risk (unsaved imports, half-restored relinks) and
as unusable linked editing (a split left all four halves glued together).

Findings confirmed against the code, and their fixes:

| Finding (baseline) | Fix |
| --- | --- |
| `ProjectSession` tracked only `core.Project`; `_project_document()` serialized a separate mutable `bin_controller.assets`, so an import with no clip changed the saved document without setting dirty (and Save / New / Close then behaved as if nothing had happened) | `project/document.py:EditorDocument` (composition **plus** catalogue) is the snapshot; `DocumentSession` holds the single saved baseline, so import, relink and placement all dirty, undo and autosave together |
| `_relink_asset_to` applied stream changes through history but patched the bin record separately: undo could pair old streams with the new file, and an identical-stream relink left the document un-dirtied while `test_a_relink_to_an_identical_file_changes_the_media_not_the_composition` accepted that | `RelinkDocumentCommand` = `ReplaceAssetCommand` + `RelinkAssetCommand` in one transaction; the test's *distinction* (composition unchanged, media moved) is preserved and its document-level expectation reversed: that relink is dirty and undone as one step |
| `_ensure_sources` applied several commands per gesture and `_find_free_track` added a track *before* placing the clip, so one drop made several history entries and left orphan tracks/registrations when the clip was refused | `PlaceStreamsCommand` + `StreamPlacement` + `TrackChoice` compute the whole result on a candidate and publish once; `group_placements()` is the single group-offset rule shared with `ImportGroupCommand` |
| `SplitClipCommand` gave every member's both halves the **same** `link_group`, so all four stayed linked: moving the right half moved the left, and a second split could be refused | left pieces keep the original id, all right pieces share one new id, a one-member group normalizes to unlinked; `validate_project` reports a lone group member |
| `validate_project` checked clip ids but not duplicate track ids / source keys, or whether a registered stream had a catalogue record; an invalid loaded state became a history baseline | `validate_project` extended; new `validate_document` cross-check; run at **load** (`storage.decode_payload`) and at **commit** (`EditHistory.check` hook) |

Design notes:

- History became generic (`EditHistory[S]`, `SnapshotCommand[S]`) instead of the
  document being special-cased, so the composition commands were reused as they
  are through `EditComposition(...)`. `ProjectSession` stays as a core-level
  convenience; the application never uses it.
- What stays **outside** the document, deliberately: playhead, zoom, scroll,
  selection, import jobs in flight, and disk availability. `check_asset` re-reads
  identity after undo/redo, so an undone relink cannot inherit the other file's
  state word.
- `AddAssetCommand` refuses a second record for a file the project already has —
  same asset id, same resolved path, or the same file under another name (TASK_09
  `same_file`), with wording that names the existing entry.
- Placement never *re-describes* a stream that is already registered: the
  project's own record wins, and the refusal tells the user to relink if the
  file really has changed. Re-description would silently invalidate bounds that
  existing clips were validated against.
- `TrackChoice.ALLOCATE` reuses the topmost free compatible lane (so a long film
  does not gain a track per clip); `FRESH` always adds one and is what whole-file
  import uses, so each imported edition keeps its own lanes.
- The bin is a projection (`MediaBinController.assets` reads the document,
  `MediaBin.sync` redraws). The "already imported" path index is resynced from
  the document on every accepted change (`MainWindow._sync_bin`), so undoing an
  import frees the file for import again and an undone relink re-claims the old
  path; `MediaBinController.reindex` (a manual patch of one entry) is gone, and
  `finalize_finished` no longer claims a path the document might refuse.
- Availability is recomputed at that same moment — one `stat` per asset, never
  per clip — so an undone relink cannot inherit the state word of the file it no
  longer points at. `_media_records` is refreshed by `_sync_bin`, which runs on
  install, import, relink, undo and redo.
- Recovery snapshots and autosave therefore cover the media list as well; a
  project with imported-but-unplaced media is offered as unsaved work at startup.
- **Schema v1 unchanged** — the format already held both halves, so no migration
  was needed. What changed is that the loader no longer accepts the two halves
  disagreeing, and a snapshot with registered streams but no asset record is
  refused instead of warned about.

Wording/behaviour changes users and tests will see (tests updated deliberately):

- A project file whose registered streams name an asset it does not record is
  **refused**: `streams 0, 1 of asset X are registered, but that asset is not in
  the media catalogue`. It used to load with a warning and produce clips that
  could never render.
- A command whose result would be structurally unsound is refused with
  `the edit would leave an invalid project: …` rather than becoming a baseline.
- History refuses a session whose document was replaced outside it:
  `Document changed outside history; undo unavailable`.
- Re-importing a file the project already has says `… is already imported as
  '…'` and records nothing.
- Duplicate-id/key breaks are named at the field level by the decoder
  (`tracks[4].id 'vtop' is duplicated in this file`) before the validator's
  broader `invalid project` report gets a chance.
- The old `test_linked_split_splits_all_members_atomic` expectation (one group
  for all four halves) was **rewritten**, because it asserted the bug.

Verified (single runs):

- `pytest -q` offscreen: **622 passed, 0 failed, 0 skipped**, exit 0 (580 before
  this task: 42 new tests in `tests/test_document_session.py`,
  `tests/test_ui_document_edits.py` and the new corrupt-file cases in
  `tests/test_project_storage.py`).
- `ruff check .`: clean.
- Unattended desktop checks, each one run after the change: window acceptance
  **134/134** (`exit=0`, one check added — see below), two-edition A/B workflow
  **197 checks / 0 failed** (`exit=0`), long-project profile **21 checks / 0
  failed** (`exit=0`).
- The cost of validating the whole document at commit is measured, not assumed:
  an edit plus its undo on the 843-clip / two-hour project stays at
  **25.6 ms** in the long-project check, and the whole-timeline plan, repaint and
  playhead budgets are unchanged.
- Two desktop-check expectations were **rewritten because they encoded the old
  behaviour**: `export_check.py` asserted that after undoing a relink the asset
  still pointed at the relinked file (exactly the half-restored state TASK_10
  removes). It now asserts the opposite and new — undo puts back the path *and*
  the recorded identity, which makes that asset **missing** again, and a
  *refused* relink leaves that untouched. One check was added for it.
- Nothing in the suite may open or block on a window. One new test did exactly
  that during development: the unsaved-work prompt answered "Save…" reached a
  real `QFileDialog.getSaveFileName` and hung the run. Diagnosed with a
  `SIGABRT` faulthandler dump of the wedged pytest, then fixed in the test
  fixture (see *Regression / acceptance tests added*): no modal path in these
  tests is left real.

Regression / acceptance tests added:

- `tests/test_document_session.py` (pure, no Qt, no FFmpeg): import with nothing
  placed is undoable, dirtying, stable-id-preserving work; a failed import
  dirties nothing; duplicate id / same path / hard-link alias refused; relink
  with **changed** stream metadata restores path + identity + bounds together on
  undo, and a path-only relink is dirty while `project` compares equal;
  `PlaceStreamsCommand` registers + allocates + creates as one entry and a
  refused placement leaves no registration, no lane, no history entry; a group
  keeps the container's own offsets (picture starting 2 s into the file);
  `ImportGroupCommand` and `group_placements` agree exactly;
  `CompositeDocumentCommand` publishes once or not at all (the seam a later
  assisted edit will use); `validate_document` names duplicate asset/track/
  source/clip ids, overlaps, out-of-bounds intervals and lone link-group
  members; offline media is **not** a structural problem.
- `tests/test_ui_document_edits.py` (window, generated media, prompts recorded):
  import-only project is dirty, Save-able, undone/redone, autosaved, prompted
  for at New, written by the "Save…" answer, and reopened as media; a garbage
  import does not dirty; one undo reverses a whole placement (clip + lane +
  registration) and redo restores the same clip id; a refused insert leaves no
  lane and no registration; a group placement is one action; a linked split
  leaves two independently movable and re-splittable pairs with three group
  ids, and undo restores the original one; a relink of identical streams is
  dirty, saves, reopens and undoes with path **and** recorded identity; saving
  after history navigation writes what history selected; a file naming
  unrecorded media, an unknown schema version and a non-JSON file are each
  refused without touching the open document.
- `tests/test_project_storage.py`: eight parametrised corrupt-file cases
  (duplicate track/clip/source, unknown stream, bounds beyond the stream,
  source before origin, kind mismatch, missing track), the unrecorded-catalogue
  refusal, and that offline-only media still loads.
- `tests/gui_helpers.py`: the supported way for a fixture to give a window a
  document (`install_document`, `media_record`, `offline_asset`, `import_file`),
  replacing the old "poke the session and append to the bin" pattern that could
  manufacture a state the application itself cannot reach.

Deliberate deviations: none. The task's "retain the current project schema if
possible" is met by keeping v1 unchanged; the task's "reuse `ImportGroupCommand`
where practical" is met by sharing its offset rule rather than routing the UI
through the older command, so the UI gets the candidate-then-publish behaviour.

## TASK_11 — Exact audio slicing, sample-rate conversion, fades and output validation — DONE

Corrective milestone on the review of `6a09c8b`. No new user feature: what audio
was asked for was already in the project, but the render path never *stated* the
slice it would produce, fades were applied at filter-frame resolution rather than
sample resolution, and a finished export was judged by nothing but its container
duration. Everything below is measured on decoded samples or counted packets, on
synthetic fixtures with distinct tones per second.

| Finding (baseline `6a09c8b`) | Fix |
| --- | --- |
| one `atrim …:end_sample=<output samples>` cap, written at a point in the chain where the samples being counted were whatever rate FFmpeg had negotiated there; the input was also read to the end of the file (`-ss` with no `-t`) | `AudioItem` states the whole contract (source slice in exact source seconds, `clip_samples`, range-clipped `start_sample`/`samples`/`pre_samples`, fades in output samples); the graph converts rate and layout **before** any counting, bounds the input with `-ss`/`-t`, and caps the read in **source** samples (`_source_sample_cap`) |
| fades as `volume=expr:eval=frame`, recomputed once per filter frame, and written in render-range time | `afade=t=in\|out:curve=tri:start_sample=…:nb_samples=N` over the whole clip, anchored to the clip rather than the range, then the range is cut |
| no bound on what a contribution could read, no statement of which axis a count belonged to | the chain order in `docs/architecture.md`; `_check_source_slice` refuses a clip reaching past a recorded stream end |
| an export was accepted when `format.duration` was close enough | frames counted per stream (`-count_packets`) and compared exactly with `plan.total_frames`; sound decoded and measured (`measure_decoded_span`) and compared with `plan.total_samples`; sample rate and channel count checked; a produced file with no packets or an undecodable stream is refused |
| a source whose container overstates its own end produced invented silence at the end of a clip and nobody said so | `RenderRequest.check_source_tails`: the last 2 s of the sound a clip presents up to its recorded end is decoded before encoding; more than `SOURCE_TAIL_TOLERANCE` (1/24 s) short → refused, less → warned, unmeasurable → warned |
| `normalise_layout("5.1(side)") == "5.1"` — side speakers renamed to rear speakers | `SIDE_LAYOUTS` refused with the reason; `plan._check_layout` warns where a remap is a guess (unrecorded layout or `…(side)` source into a surround output) |

Measured on FFmpeg 8.1.3 (all of it re-runnable through the tests named below):

- **Old fades did not exist at audio resolution.** A 40 ms fade-in of a constant
  0.5 signal came out as exactly two levels — `0.0`, then `0.5` from sample 4096
  — a worst per-sample error of **0.42656** of full scale against
  `core.model.envelope_gain`. With `afade` the same ramp is right to **< 1e-6**
  per sample (measured with `pcm_f32le`: `pcm_s16le` quantises at 1/65536, the
  same size as the error under test).
- **The old extent happened to be right, and that is not a pass.** The review
  described a 4 s item at 44.1→48 kHz requesting 192 000 *input* samples. That
  exact shape was rendered through `6a09c8b` (an 8 s stream of 2 s sections at
  330/660/990/1320 Hz, selection `[1, 5)`): the result held 330→660→990 in the
  right places, exactly 4 s, with silence after the clip rather than the 1320 Hz
  block, and 44.1→48, 96→44.1 and 48→48 two-second selections behaved the same.
  FFmpeg auto-inserts `aresample` before the old `atrim` when `aformat` is the
  only rate hint, so the promise belonged to negotiation rather than to the graph.
  It is now written out and locked by `test_a_selection_is_heard_throughout_its_whole_extent`
  (12 cases: 44.1/48/96 kHz sources × 44.1/48 kHz output × rates 1 and 25/24,
  measured at the first, middle and last quarter of the contribution) and
  `test_nothing_outside_the_selection_leaks_into_the_following_gap`.
- **Chunk and preview joins are exact for lossless material.** Rendering
  `[0, x)` + `[x, end)` and concatenating the decoded samples differs from one
  render by exactly **0.0** at rates 1, 25/24 and 24/25, including a boundary in
  the middle of a 1 s fade and inside a 12 s retimed clip (`CHUNK_JOIN_EXACT`).
- **`atrim` time options are broken here**: `end_time`/`end_duration` returned 0
  or 42 samples for a 2 s window, while `end_sample=100000` cut an AAC source at
  an exact sample mid-frame. Only whole-sample addressing is used.
- **A PTS rebase was needed after the range cut**: measured before it, exporting
  output `[2, 6)` produced a container of **3.0 s for a 2.0 s plan**, because
  `atrim` keeps the timestamps of what it keeps.
- **Packet sizes are a container detail, not a codec constant.** PCM in Matroska
  writes multi-sample blocks — 25 packets for a 96 000-sample render, i.e. 3840
  samples each — while AAC writes 1024. The first version of the output check multiplied packets by a per-preset
  constant and therefore refused a perfect lossless render ("25 samples at
  48 000 Hz, but the plan calls for 96 000"). Replaced by measurement: decoded
  audio is **+0 samples** for the lossless intermediate, **+256 samples at
  48 kHz** and **+888 at 44.1 kHz** for AAC (allowed slack `2048/48000` s).
  Picture frames are counted exactly: 50 packets for 50 planned frames at
  2 s/25 fps, single-pass and chunked.
- **A truncated file does admit nothing.** A Matroska rendered whole and then cut
  to 70 % of its bytes still reports `duration 6.000000` per stream and per
  format (Cues are written at the end, so the copy lost its index too); decoding
  `-ss 4 -t 2` from it yields **1.81167 s**. That is refused by
  `check_source_tails`; the same cut applied to our *own* MP4 output is refused by
  `verify_output`, even though `probe_duration` on it still returns a nonzero
  duration.

Verified (single runs, `QT_QPA_PLATFORM=offscreen`, nothing left to repeat):

- `pytest -q`: **672 passed, 0 failed, 0 skipped**, exit 0 in a single run
  (622 before this task: 50 new tests, 21 of them the real-FFmpeg measurements in
  `tests/test_render_audio_timing.py`). `ruff check .`: clean.
- Unattended desktop checks, each re-run after the final change: window
  acceptance **134/134**, two-edition A/B workflow **0 failed**, long-project
  profile **0 failed** (peak memory 150 MiB, 843-clip project 290 023 bytes).
- No new delivery codec was added: the delivery preset, the preview preset and
  the lossless chunk intermediate are the same three as before; only the graph
  and the checks around them changed.
- `render/cache.SEMANTICS_VERSION` is now `"3"`, so preview files made by the old
  chain are never reused.

Regression / acceptance tests added or deliberately rewritten:

- `tests/test_render_audio_timing.py` (new, 21 FFmpeg cases): selection heard
  through its whole extent across sample rates and clip rates; nothing outside
  the selection leaking into the following gap; fade-in and fade-out straight
  lines at sample resolution; a range cut *inside* a fade continuing the ramp
  (three rates); a retimed clip across a chunk boundary staying within the
  documented (measured zero) deviation while staying free of holes; two tracks
  from 44.1 kHz and 96 kHz streams, one of them a stream that starts at 1 s,
  placed at `1/3 s` with a 20 ms fade, `1/5` and `2/5` gains — checked for
  silence before the first clip, both tones present in the overlap at the gain
  ratio, the surviving tone after the other clip ends, and silence after the
  timeline.
- `tests/test_render_graph.py`: `test_fades_are_sample_accurate_afade_stages`
  and `test_fades_are_anchored_to_the_clip_then_cut_to_the_range` **replace**
  `test_fades_become_frame_evaluated_volume_envelopes` and
  `test_the_envelope_is_applied_to_the_positioned_contribution`, which asserted
  the frame-stepped envelope and its range-relative clock — those assertions
  encoded the defect. New: `test_the_source_slice_is_bounded_on_the_streams_own_axis`
  (input `-t`, source-sample cap before `aresample`, output count after),
  `test_a_range_inside_a_clip_still_builds_the_whole_clip` (including the PTS
  rebase), `test_side_speakers_are_not_treated_as_rear_speakers`.
- `tests/test_render_exporter.py`: the tail measurement (complete / 20 ms short /
  a whole second short / unmeasurable), that a clip which never reaches its
  stream's end pays no probe, `probe_source_material` against a real file, and
  the output-validation rules one at a time — missing stream, wrong geometry,
  missing frames, empty sound stream, wrong sample rate, wrong channel count,
  undecodable/short/long measured sound — plus the encoder-padding edges.
- `tests/test_render_export.py`: counted frames and measured samples for a range
  render, for a chunked render, and for the lossless intermediate (which must
  measure exactly the plan, the case packet arithmetic got wrong); a truncated
  output refused although it reports a duration; a source shorter than its own
  header refused rather than padded, and a clip that stops short of the damaged
  end rendering normally.
- `tests/test_output_settings.py`: the `5.1(side)` expectation **reversed** — the
  core still stores whatever the file said, the render layer refuses.
- `tests/media_fixtures.py:make_truncated_audio` — a lossless Matroska written
  whole and cut short, whose container still claims its full length.

Deliberate deviations: two, both recorded rather than quietly taken.

1. The task asks for an audio tolerance "derived from sample rate and codec" when
   validating the output. The first implementation did exactly that — a per-preset
   `audio_frame_samples` multiplied by counted packets — and it was wrong in
   practice: PCM in Matroska writes 3840-sample packets, so a perfect lossless
   render was refused as holding 25 samples. The check now *measures* the decoded
   sound and allows a time-based slack (`AUDIO_PADDING_SECONDS`) that the measured
   encoder padding (+256 samples at 48 kHz, +888 at 44.1 kHz) sits inside. A codec
   constant is not needed and the `audio_frame_samples` field was removed.
2. The task allows "bounded preroll/overlap" to keep tempo phase across chunks.
   Chosen instead: each range rebuilds the clip from that clip's own start and cuts
   the range afterwards, which is the "render contiguous tempo-processed slices
   once" option and measured as a zero difference. No preroll or overlap window
   exists, so there is nothing extra to tune; the remaining limit (lossy sources
   seek to their own boundaries) is listed under *Outstanding environment checks*.

Notes in the spirit of recording rather than hiding: the first output-validation
implementation in this very task used packet arithmetic and was replaced after
being measured wrong (PCM in Matroska), which is why both the measurement and its
regression test are in the suite; and the tail probe is a guard rather than a
proof — on a file whose index was itself destroyed the measured window can start
earlier than asked (the truncated Matroska above measured 1.81167 s rather than
the true 0.2 s), though still short enough to be refused.

## TASK_12 — Truthful frame inspection and a common picture sampling contract — IN PROGRESS, NOT ACCEPTED

Corrective milestone on the review of `0c6b8f1`. Work was **deliberately paused
with failures standing** so the reviewer can rule on two questions that change
what the composition promises (`TASK_12.md` §2 and §5). The full record — decisions,
measured tables, the defects found, the failing test names and the process lessons —
is `TASK_12.md` §1–§8; the binding decisions are in `docs/architecture.md`
▸ *Truthful frame inspection and one picture sampling contract (TASK_12)*.
Nothing in this section was verified through a real GUI window
(`QT_QPA_PLATFORM=offscreen` only).

| Finding (baseline `0c6b8f1`) | State at this commit |
| --- | --- |
| source stepping changed `source_pts` while keeping the old picture, and a cut was then trimmed with that timestamp | asynchronous source stepping (`ui/render_worker.SourceStepController`): newest request wins, rapid clicks accumulate, stale completions are discarded, `Mark In`/`Mark Out` are disabled while a frame is pending, and the cut uses the *measured* PTS of the picture on screen |
| every packet PTS probed synchronously on the GUI thread, a full `SourceFrame` list rebuilt per click | `media/frameindex.FrameIndex`: bounded 20 s windows, ≤4 probes per question, ≤6 cached windows, `bisect` neighbours; the cost is asserted in `tests/test_frame_index.py` (one question, one probe) |
| `extract_composition_still` inferred a decoded timestamp from neighbouring *packet* timestamps after a separate decode | `showinfo` taps the still decode itself, before resampling; `StillFrame.decoded_source_pts` is measured from that decode and snapped to the container's tick grid, `None` (with a stated reason) when it cannot be measured |
| a fresh one-frame plan at an unquantised time; `fps` restarted at each seek, so stills, short ranges and whole exports could disagree at the same output index | one ceil lattice (`Quantisation.frame_index == frame_count == ceil(t·rate)`) and one `PictureSampling` contract (grid, tick-aligned seek, read bound, head/tail holds); one `picture_filter_chain` shared by export, chunks, preview and stills; `SEMANTICS_VERSION` → `"4"` |
| the picture chain did not implement its own stated rule | `fps=round=up`, chosen by measurement (777/2410 frames wrong with the previous `round=near`, 26/2410 now); the 26 are a documented residual awaiting a reviewer decision |
| rounding could sample outside `[clip.source_in, clip.source_out)`; edge policy implicit | sampling clamped to the legal slice; where the lattice asks for material the slice lacks, `tpad` clones the nearest legal picture; a still at/after `project.output_end()` is refused by name while export ranges keep the TASK_05 explicit-black rule; `prepare_preview` refuses a zero-frame range |
| SAR reset without a display-aspect contract; anamorphic/interlaced/HDR unaddressed | **open**: the anamorphic case is now tested and fails (black borders from a 16:9-DAR source into a 16:9 output, cause not established); interlaced and HDR still have no refusal and no fixture |

Measured at this commit:

* `ruff check .` clean. `tests/test_frame_index.py` + `tests/test_framegrab.py`
  **26 passed in 20.62 s**. Render/cache/exporter scope
  (`test_render_graph`, `test_render_plan`, `test_render_preview`,
  `test_render_export`, `test_frame_index`, `test_render_cache`,
  `test_render_exporter`) **180 passed in 68.9 s**.
* `tests/test_picture_identity.py` (the acceptance suite for this task, new
  identity-colour fixtures: constant rate, B-frames, nonzero start, VFR,
  anamorphic): **9 passed / 10 failed in 186.13 s**. The failures are listed by
  name in `TASK_12.md` §6; one was investigated and is a genuine chain question,
  nine are undiagnosed.
* Three defects found and fixed while chasing a test that never finished — an
  infinite loop in `FrameIndex._search` that presented itself as a hung export,
  a `frames_in` lower bound of a whole second, and `ffprobe -read_intervals`
  answering past-the-end requests with the stream's tail
  (`tests/test_frame_index.py` is the regression net). Separately, the
  `showinfo` parser matched nothing at all, so **no** path had ever measured a
  source position, and no test had noticed because the expectations asserted the
  implementation's `None` (`TASK_12.md` §5).
* The anamorphic fixture itself was wrong — `-vf setsar=64:45` is parsed as two
  options, so the file carried SAR `45:1` / DAR `225:4` (measured with
  `ffprobe`). Corrected to `setsar=64/45`; the test still fails, now for a real
  reason (`TASK_12.md` §6).

Not run before this commit, and therefore unverified: the whole suite,
`scripts/desktop_checks/export_check.py`, `scripts/ab_workflow_check.py`,
`scripts/long_project_check.py`, and the acceptance item "measure navigation
responsiveness on a long synthetic source" beyond the bounded-cost tests above.
The GUI-thread `ffprobe`/`ffmpeg` calls in `_probe_asset` and
`extract_stream_window` are still there by design: cancellation, bounded
executors and shutdown hardening are TASK_13's scope.



## TASK_12b — Repair the picture acceptance tests and their fixtures — DIAGNOSTIC

Scope was the test and its fixtures only: no production file, no tolerance, no skip.
Baseline and final runs are `/tmp/opencode/12b_baseline.log` (9 passed / 10 failed,
169.15 s) and `/tmp/opencode/12b_final.log`; commands and numbers below.

- **Observation.** Eight of the ten red tests were red because the test itself was
  wrong (two CommandErrors from confusing source frame numbers with seconds, the
  missing `RenderPlan.total_frames` member, and five wrong bounds or arithmetic); the
  other two were genuine production defects, and repairing the still/export test
  exposed a third defect that its `AttributeError` had been hiding. The oracle was also
  circular: `planned()` asked `picture_sampling`/
  `Quantisation` what the plan intended and compared the render to that. Measured
  specifics: the fast-forward
  bound said "at least 40" for a composition of `ceil(125/4)` = 32 frames; the cut test
  placed clip B at source `[100, 102)` **seconds** of a 6 s stream (a `CommandError`,
  frames confused with seconds) and the gap test did the same with `[50, 51)` of a 4 s
  stream; the VFR test sliced `[3, 9)` of a stream whose last picture is at 8083/1000 s;
  the nonzero-origin test sliced `[3.5, 7.5)` where the pictures end at 6.5 s exclusive;
  the past-the-end test expected 60 frames, first picture 37, where `ceil(1.5·25) = 38`
  and `ceil(3·25) = 75` give 37 frames; the tail test asserted a forced last picture 49
  for a grid that stops at 1.95 s; `quant.total_frames` does not exist (`RenderPlan`).
  The fixture measured as containing **no B-frames** at all: `-qp 0 -bf 2` is x264
  lossless and its census is 33 I + 67 P. Two failures were genuine production defects
  (the range join, the display aspect), and repairing the still/export test exposed a
  third that its `AttributeError` had been hiding.
- **Change.** Expectation rebuilt as hand arithmetic in the test: integer global output
  frame index → `index/frame_rate` → the clip whose output interval covers it → source
  time → `bisect` over the fixture's measured decoded PTS. New
  `media_fixtures.picture_facts()` measures each fixture once per file (path+size+mtime):
  PTS from `best_effort_timestamp × time_base` as integers, `pict_type` census, SAR/DAR,
  declared vs decoded frame count, gaps, and the identity colour of every decoded frame,
  decoded with `-fps_mode passthrough` (without it `rawvideo`'s 25 fps duplicates a VFR
  stream's frames: 204 outputs for 150 pictures). `make_identity_bframes` now encodes
  `-crf 4 -g 5 -x264-params bframes=3:b-adapt=0`, measured 22 I + 40 B + 38 P with every
  identity read back exactly. Bounded residual checks (`allow_one_frame`, budgets 0 and
  24) are unchanged; the corrected slice for the origin case is `[7/2, 13/2)`, the VFR
  slice `[3, 8)`, the cut `[4, 6)` at output 2 s, the gap B `[2, 3)` at output 2 s, and
  the tail sampling case keeps its exact table `[40, 41, 42, 43, 45, 46, 47, 48]` with a
  new separate held-last-frame case `[48, 48, 49, 49]`.
- **Evidence.** Fixture facts as measured (FFmpeg/ffprobe 8.1.3): 150/100/50-frame
  fixtures decode to exactly that many pictures at 1/25 s with identities read back
  0..n-1 and frame 0 at (8,8,8) (not black); the offset fixture runs 5/2 … 323/50 s;
  the VFR fixture is 150 pictures with gaps 1/25, 83/1000, 21/250 and last picture
  8083/1000 s (container 8.166 s), and ffprobe still calls it 25/1 nominal *and*
  average; the anamorphic fixture is 720×576 SAR 64:45 DAR 16:9. With the independent
  oracle, the documented residual reproduces exactly: the 1000/1001 case differs from
  the arithmetic in 24 frames, all of them one picture, so the existing budget of 24 is
  confirmed rather than stretched, and every other tempo is 0. The per-frame `ffprobe`
  calls removed from the oracle took the file from 169 s to 26 s.
- **Remaining problem (red, and legitimately so).** `test_a_range_render_shows_exactly_
  the_frames_of_the_whole_render`: joined ranges and whole render disagree at output 87,
  111, 135 (98/123/148 against 99/124/149); the ranges agree with the arithmetic there.
  `test_a_still_is_the_frame_the_export_writes_at_that_index`: the last frame of the
  composition (output 119, sampling 143/24 s) raises `StillError` because the still
  path's one-frame window decodes nothing ("Output file is empty"), while the export
  writes that frame. `test_anamorphic_picture_is_placed_by_its_display_aspect`: the
  16:9-DAR source is scaled to 900×720 inside a 1280×720 output — the lit row spans
  columns 190..1089 — so the recorded display aspect is ignored. None of the three was
  touched here. Separately recorded and not fixed: this fixture's container claims an
  end at 9 s (`start_time` 2.5 plus `duration` 6.5) for 4 s of pictures — TASK_12e.
- **Status: DIAGNOSTIC.** `tests/test_picture_identity.py` 17 passed / 3 failed in
  26.35 s, `ruff check .` clean, `test_framegrab.py` + `test_frame_index.py` still
  26 passed in 19.48 s. No file under `src/` was modified.


## TASK_12c — Correct square-pixel display geometry — DONE

- **Observation.** Measured on FFmpeg 8.1.3 (the reviewer reproduced it on 7.1.5):
  `scale=W:H:force_original_aspect_ratio=decrease` on 720×576 SAR 64:45 yields
  900×720 **with SAR still 64:45**, and the chain's next stage `setsar=1` then
  destroyed the display shape, after which `pad` added 190-px side bars. So a
  16:9 display-aspect source lit only columns 190..1089 of a 1280×720 output, and
  a marker box painted 256×256 in the source decoded as **226×320** — the picture
  was being squashed, not merely bordered.
- **Change.** `render/graph.picture_scale_fit()` computes the fitted size from the
  **display** ratio:
  `scale=w='trunc(min(OW,OH*dar)/2)*2':h='trunc(min(OH,OW/dar)/2)*2',setsar=1,pad=OW:OH:(ow-iw)/2:(oh-ih)/2`.
  `dar` was verified to be the *input display* aspect by making `scale` print it as
  a coded width: 1777 for SAR 64:45, 1333 for SAR 16:15, 1000 when the container
  records no SAR. A `max(2, …)` clamp is in the expression because a computed `0`
  is not an error to `scale` — it means "use the input size" (measured: 3×2000 came
  back 3×720, shape inherited from the file); `plan_geometry` guarantees the output
  box is even and ≥16 px, so the clamp can never exceed the box.
  `render/cache.SEMANTICS_VERSION` `"4"` → `"5"` (the pixels change).
- **Evidence** (decoded pixels, composition still and lossless FFV1 render agree in
  every case; output `ffprobe` SAR 1:1 / DAR 16:9 throughout): 720×576 SAR 64:45 →
  fills 1280×720, all four corners content, marker 320×320; SAR 16:15 → 960×720 with
  symmetric 160-px bars; 1280×600 → 60 rows letterboxed; square-pixel 1280×720 fills;
  640×480 → 160-px bars; 8 exact-fit cases land on the box and never 2 px inside; a
  source carrying its **own** painted borders keeps them exactly ((16,16,16) inside
  the picture, (0,0,0) in the bars) with nothing cropped or stretched. Test-the-test:
  reverting only the chain line makes the new geometry tests fail (6 failed / 3
  passed), so they test the change and not each other.
- **Runs.** Baseline 3 failed / 77 passed (26.22 s) → final **2 failed / 85 passed**
  (40.44 s, re-run independently by the orchestrator) over
  `tests/test_picture_identity.py` + `test_render_graph.py` (28 passed) +
  `test_render_plan.py` (33 passed); `ruff check .` clean. Logs under
  `/tmp/opencode/m12c/`.
- **Remaining problem** (unchanged in kind and value, deliberately still red):
  `test_a_range_render_shows_exactly_the_frames_of_the_whole_render` — 3 of 136
  frames differ between joined ranges and the whole render: (87, 98 vs 99),
  (111, 123 vs 124), (135, 148 vs 149); and
  `test_a_still_is_the_frame_the_export_writes_at_that_index` — the last frame of a
  clip whose slice ends at the stream end raises `StillError`. These belong to
  TASK_12j and TASK_12k.
- **Logged, not fixed** (outside the assigned boundary):
  `media/thumbnails.py` builds its own `scale=box_w:box_h` with no SAR handling and
  no pad, so media-bin thumbnails of anamorphic sources are still stretched; at the
  `plan_geometry` floor (a 16-px-tall box) `scale` writes a compensating output SAR
  that `setsar=1` then flattens (~12 % vertical squash, pre-existing, reachable only
  at `geometry_scale` ≈ 1/80); and a clamped 2-px-wide strip sits one column apart
  between the RGB still and the 4:2:0 export, because 2 px leaves no room for
  symmetric chroma.



## TASK_12d — Playhead inspection separated from render-range quantisation — DONE

- **Observation.** One ceil helper was answering two different questions. The still
  path used the render-range boundary, so a playhead at `0.001` s asked for frame 1
  — footage 39 ms in the future. The UI then keyed its still cache with a **third**
  rounding, half-up `int((t·R·2+1)//2)` (`ui/main_window.py`), while frames are
  stored under the still's own `frame_index`: at a 0.3 s playhead the lookup asked
  for `(8, 0)` and the stored frame was `(7, 0)`, so every repeat inspection
  re-decoded, and a still decoded while a *later* playhead was showing could be
  served at an earlier one.
- **Change.** `Quantisation.render_range_frames(a, b)` (renamed from `frame_span`;
  half-open ceil bounds `ceil(a·R)` … `ceil(b·R)-1`) and a new
  `Quantisation.frame_at_playhead(t)` (`floor(t·R)`) in `render/plan.py`, each
  documented as answering exactly one question. `still_plan_for` takes
  `i = frame_at_playhead(t)` and builds the plan over that frame's **own lattice
  interval** `[i/R, (i+1)/R)`, refusing at/after the horizon and naming the last
  frame the composition has. `preview_range` computes its window in global frame
  indices capped to the horizon; `prepare_preview` refuses a subrange containing no
  frame, in index terms. `MainWindow._still_cache_index` now uses the floor helper,
  so lookup meets the store. `SEMANTICS_VERSION` `"5"` → `"6"`.
- **Evidence** (25 fps, measured): `[0, 0.01)` → index 0; `[0.001, 0.02)` → no
  frame; `[1.5, 3)` → 38…74 (37 frames); a cut at `1/3` s switches at index 9;
  playhead `0.039` → 0, `0.04` → 1, `0.079` in a `0.08` s composition → 1, and `0.08`
  refused: `no output frame at 0.080000s: the composition ends at 0.080000s; the last
  frame it has is at 0.040000s`. A clip under a higher enabled clip never wins a
  frame; disabled-track and gap cases are asserted index-exactly. The cache-key fix
  is tested both ways: revisiting a playhead does not re-request a decode
  (`generation` unchanged, `len(_stills) == 2`), and a 0.3 s playhead is never served
  the still keyed `(8, 0)`.
- **Runs.** `test_render_plan.py` 33 → 38, `test_render_preview.py` 15 → 18,
  `test_framegrab.py` 21 → 24 (80 passed), `test_render_cache.py` 30, and
  `test_render_audio_timing.py` + `test_render_graph.py` + `test_render_exporter.py`
  130 passed unchanged — the audio lattice and the picture chain did not move.
  Test-the-test: rewriting the still test's probe table to hand-worked floor
  expectations moved its failure from a rule disagreement
  (`expected frame 1, the viewer chose 0` at `t = 0.001` s) to the real defect at the
  twelfth probe (frame 119, sampling `143/24` = 5.958333 s, empty decode).
  Orchestrator re-runs: 110 passed (plan+preview+framegrab+cache) in 34.21 s; then
  `test_preview_gui.py` 3 failed / 22 passed, and picture-identity plus the three
  suites 104 passed / 2 failed in 75.94 s; `ruff` clean.
- **Remaining problem.** The two named picture failures stay red (TASK_12j,
  TASK_12k). Three GUI stepping failures in `tests/test_preview_gui.py` are
  pre-existing at `52f586e` (measured in an isolated worktree) and are assigned to
  TASK_12h: the test calls `MainWindow._timestamps_for`, which the window no longer
  has; a refused out-of-horizon playhead leaves `_source_shown` as `None`; and
  stepping is blocked with "This picture's source position could not be measured…".
  Also logged: `still_plan_for`'s refusal for an **empty** composition says "the last
  frame it has is at 0.000000s" when there is no frame at all (pre-existing wording).


## TASK_12e — Truthful source bounds for nonzero-origin video — DONE

- **Observation** (raw `ffprobe` JSON plus decoded frames, in `/tmp/opencode/m12e/`):
  the Matroska offset fixture reports `start_time 2.5`, container `duration 6.5` and a
  per-track `DURATION` tag of 6.5, and its last real picture starts at `323/50` with a
  duration of `1/25` — material ends at `13/2` s. The parser recorded **9 s**
  (`start + duration`), inventing 2.5 s. MP4 measures differently: `-itsoffset 2.5`
  gives stream `start_time 2.52` and an exact `duration 4.0`; the `-c copy` variant
  starts at exactly 2.5. Per-stream offsets (video and audio offset apart) give
  container 1.0/6.52 with tags 6.52 and 5.0 against measured `163/25` and `4999/1000`.
  A Matroska with 45 % of its tail bytes cut still claims 6.5 s while only 54 frames
  decode (to `233/50`) — which is why an upper bound must stay an upper bound.
- **Change.** `media/ffprobe.py` now treats a Matroska/WebM container `Duration` as an
  **end on the asset-local axis**, takes the tighter of container and per-track tag,
  and keeps `start_time + duration` for every other family (never tighter, no
  universal subtraction). Container-derived bounds are marked
  `bounds_are_conservative`; nothing promotes them to exact. `render/plan.py` refuses a
  clip reaching past a proven end (`Source out (15/2) exceeds the stream end (13/2)`;
  `Clip late needs 1.000000s past the end of asset off stream 0 …`), with **zero**
  tolerance for picture and TASK_11's one sample for audio. New
  `RenderRequest.check_picture_tails` probes a bounded window either side of the last
  sampled source time per stream and refuses a shortage larger than one output frame
  (`Asset cut stream 0 stops 1.800s before the 6.46s its clip v samples: the last
  picture that really decodes starts at 4.62s and runs to 4.66s…`), warns within it,
  warns when the tail cannot be measured, and refuses an empty window. No project
  format change; `SEMANTICS_VERSION` stays `"6"` because the preview key already
  carries the end and the conservative marker.
- **Evidence.** `[3.5, 6.5)` is legal and renders 75 frames with no tail warning;
  `[3.5, 7.5)` is refused before publication. Probe cost measured at 0.23–0.26 s per
  picture stream, 0.50 s for 60 s of 1280×720 H.264 with a 10 s GOP, and zero for a
  clip that never reaches its stream's end. An old project still loads with its loose
  9 s record and is refused at render time; relinking re-probes to `5/2 → 13/2`, and
  refuses if a clip still reads past the corrected end (`clip v uses source 5/2-9s,
  which the replacement does not contain…`).
- **Runs.** Per file: `test_probe_parse.py` 11 → 18, `test_probe_integration.py` 6 → 12,
  `test_importer.py` 4 → 5, `test_placement.py` 5 → 6, `test_core_commands.py` 62 → 63,
  `test_render_plan.py` 38 → 40, `test_render_export.py` 19 → 22,
  `test_render_exporter.py` 51 → 60, `test_render_audio_timing.py` 21 unchanged.
  Orchestrator re-run: **225 passed in 39.89 s** across probe/importer/placement/core/
  plan/exporter/audio-timing; `tests/test_picture_identity.py` unchanged at
  **2 failed / 24 passed** in 41.07 s; `ruff check .` clean. A full-suite run was made
  as extra evidence: **6 failed / 744 passed** in 320.2 s.
- **Remaining problem.** The two designated picture failures stay red (TASK_12j/12k),
  as do the three pre-existing GUI stepping failures (TASK_12h). The autosave GUI test
  is load-sensitive (see *Outstanding environment checks*). Matroska's per-track
  `DURATION` remains an upper bound (audio tag 5 s vs data 4.999 s; truncated file
  overstates by 1.84 s) — deliberately never promoted to exact.


## TASK_12f — A bounded index of actual decoded presentation timestamps — DONE

- **Observation.** The index answered from **packet** PTS, which is a seek hint.
  Measurement falsified the working assumption that a bounded probe covers what it
  was asked for: a read seeks to the preceding keyframe (preroll pictures come back),
  stops **1–2 pictures short of `to_time`** on B-frame/VFR material (0.08 s of
  reorder: asking `colour_steps` 1.92→3.92 s never reported 3.88 s), and can run
  **past** `to_time` across a short hole (`hole.mkv` asked 4–6 s also returned 7.92 s).
  Decisive: `longhole.mkv` (pictures 0–3.96 s, then 40.04–44 s) answered windows at
  10–12, 20–22 and 38–40 s with only 3.00–3.96 s — byte-identical in shape to a
  past-the-end read — so a tail-only read proves nothing about what lies beyond.
- **Change.** New `media/frameprobe.py` (`decoded_picture_times` requires both
  bounds; `PictureWindow.enumerated(claimed_end)`; `declared_end`; pure
  `picture_stamps`) and a rebuilt `media/frameindex.py` answering
  `FOUND / NO_PICTURE / UNKNOWN`. A span is trusted only to its last decoded picture;
  reads overlap by 1 s so spans join; absence is licensed only by the asset-axis
  origin (earlier) or a read asked past the container's declared end (later); the axis
  floor is the axis origin, not a declared stream start, so a misreporting container
  cannot buy a false absence. A search ends when a read enumerates no ground farther
  in the searched direction; windows are never re-asked; unanswered questions are
  cached (`MAX_UNKNOWN_ANSWERS = 32`, cleared by any read). `DEFAULT_WINDOW` is 10 s
  because width is nearly free (see cost below). Callers unchanged: `at_or_after`,
  `at_or_before`, `step`, `frames_in`, plus `answer_*` variants exposing the status.
- **Evidence.** Side-by-side old/new on CFR, real B-frame, VFR, offset, hole,
  truncated and 15-minute fixtures: **every returned timestamp identical**; only the
  claim changes (`longhole` at 20 s: old `None` in 1 probe → new `UNKNOWN` in 3).
  A span query: old 4 identical probes, 500 of 1500 stamps, no statement → new 4
  probes, 925 stamps, `complete=False`, coverage `(100.0, 136.96)`. Cost: decoded read
  0.23–0.29 s at any width 2–20 s on the 15-minute title (packet 0.20–0.22 s); cold
  single-frame question 0.36–0.44 s vs 0.33 s; warm 0.15–0.18 s vs 0.22 s; 2000
  sequential steps 1.53 s in 10 probes; export anchoring unchanged (3–4 reads, same
  first frames). New fixture `make_presentation_hole` (202 pictures, 44 s with a 36 s
  break) plus 15 new index tests and 8 probe tests driven by fake probe results
  (preroll, partial coverage, eviction, budget/termination, identity invalidation,
  distinct windows).
- **Runs.** `test_frame_index.py` 5 → 20 and `test_framegrab.py` 24 → 32:
  **52 passed in 45.98 s** (orchestrator re-run) / 52 in 48.9 s (task run); caller
  suites 5 failed / 128 passed, unchanged in name and value; full suite (unloaded)
  **5 failed / 768 passed, 0 skipped** in 333.2 s; `ruff check .` clean.
- **Remaining problem.** The five designated reds stand. `ui/` still consumes the
  plain `at_or_after`, which collapses `NO_PICTURE` and `UNKNOWN`, so the GUI words an
  unread gap as "no neighbouring source frame" — the distinction is available via
  `answer_at_or_after` and belongs to TASK_12h. Probe cancellation/timeout stays
  TASK_17.


## TASK_12g — Decode one source picture with its own actual timestamp — DONE

- **Observation.** `extract_source_still` built a **composition still plan** to read a
  source picture: an `fps`-resampled path with a pre-`fps` `showinfo` tap and a looked-up
  guess about which picture resampling had chosen. Measured, the reconstruction rule that
  path relied on is unsound: without `-copyts` the tap's stamps are relative to a rebase
  point FFmpeg reaches by rounding the seek text through microseconds *and* the stream
  grid, and the containers round differently — a 9-decimal seek text just under half a
  tick below a frame was stamped **one tick late** on the MP4 fixture (`time_base`
  1/12800) while Matroska (1/1000) stamped `0`.
- **Change.** Source inspection decodes directly: accurate input seek placed just above
  the wanted grid point (`+ min(1/100000, tick/4)`), **`-copyts`**, one frame
  (`-frames:v 1`, verified by exact byte count), geometry only
  (`picture_scale_fit` → `setsar=1` → pad → `format=rgb24`), no `fps`/`setpts`/`tpad`/
  `trim` and no composition horizon check — the stream's own bounds decide. A stamp is
  accepted only on the container tick grid and ≥ the request; otherwise the picture is
  returned and `decoded_source_pts` is `None` with `grid_exact=False`. Requests outside
  the stream are refused (`… is outside asset src stream 0 (which runs 2.500000s to
  6.500000s on its own axis)`); a request inside the bounds with no decodable material
  says so (`… holds no picture at or after 6.490000s asset-local …`); times past the
  clip's cut but inside the stream are allowed by design.
- **Evidence** (cross-checked against `media_fixtures.picture_facts`, never against the
  code under test): exact PTS and identity on the real-B-frame MP4 (including
  half-tick-past-a-frame: `25601/25600` → picture `26/25`), asset-local PTS on the
  offset stream (`151/50`, `323/50`), in-between landings on VFR (`4.002` → `4083/1000`),
  and **byte-identical** pictures for source PTS 47/25 through clips at rates 1, 25/24, 4
  and 1/4 (9216 bytes, same hash). Three crafted unreadable taps (no `showinfo` line,
  `pts: N/A`, no `config in time_base`) return the picture with an unknown position,
  while the normal fixture returns a verified PTS with byte-equal centre pixels.
  Measured semantics change to state plainly: for a source frame, `output_time`/
  `frame_index` label the playhead's floor frame **whether or not the composition covers
  it** — the old "no output frame at …" refusal no longer applies to source inspection.
- **Runs.** `tests/test_framegrab.py` 32 → **42 passed**;
  `tests/test_frame_index.py` 20 passed; the four caller files together
  **190 passed / 5 failed** (orchestrator re-run: framegrab+index+preview_gui
  84 passed / 3 failed in 84.13 s; picture-identity 2 failed / 24 passed in 41.84 s);
  `ruff check .` clean. The five failures are byte-identical to baseline.
- **Remaining problem.** The two designated picture failures stand (the composition
  still at a slice's last frame — `picture_preroll`/head-preroll at the stream end is the
  suspect — and the range-join lag at frames 87/111/135, TASK_12j/12k). The three
  `test_preview_gui.py` stepping failures are untouched (TASK_12h): the test calls
  `MainWindow._timestamps_for`, which no longer exists, and the UI's wording for an
  unmeasurable position differs from what the test expects.


## TASK_12h — Source stepping and marking made truthful in the UI — DONE

- **Observation.** The three tests red since `52f586e` were red for three different
  real reasons: one called `MainWindow._timestamps_for`, an internal of the
  composition-resampled stepping path TASK_12g had removed; one fabricated a
  `StillFrame` with no measured PTS — a state the viewer cannot be in any more — and
  expected wording the code never produced; one asserted on
  `win._source_shown.black` at a playhead past the composition, where the still is
  *refused* and nothing is shown, so the `AttributeError` was the honest symptom.
- **Change** (`ui/main_window.py`, `ui/render_worker.py`, `ui/viewer.py` only). One
  function answers "is this a visible, verified source frame?"
  (`_source_position_block`: shown, not a truthful black frame, names a clip/stream,
  position measured from that decode, on the container's own tick grid), and stepping,
  both cut buttons and the viewer's state derive from it, so they cannot disagree.
  Requested target and displayed picture are stored apart, so rapid steps accumulate in
  order and one decode serves them (a net-zero burst decodes nothing). Every delivery —
  picture **or** failure — passes `_accept_source_delivery` (this window's outstanding
  request, controller's newest, clip still exists with the same asset/stream, the
  asset's recorded path *and* identity unchanged). The worker now carries a structured
  `SourceStepProblem` instead of a string, so a proven absence and an unread stretch
  stay separate to the status bar. Mark Out is labelled
  "Set clip out (before this frame)" and the exclusion is stated after the edit.
- **Evidence.** `tests/test_preview_gui.py` 22 passed / **3 failed** → **30 passed / 0
  failed**; `tests/test_viewer.py` 5 → 6 (the viewer's own gating contract, no media).
  Deterministic mocking: a `ParkedStepWorker` on latches (never sleeps) plus a scripted
  index, exercising +3/−1 accumulation, a cancelled burst, a stale success, a stale
  failure, a **relinked** asset dropping a decode made against the old file, `UNKNOWN`
  neighbours, an unmeasured position and an off-grid position. Mark In / exclusive Mark
  Out are checked numerically through undo (the clip compares equal to its exact prior
  `Clip`; the other clip stays byte-identical), including the documented way to include
  a picture: step next, then mark out. Real fixtures: a 2× retimed VFR clip stepping by
  `83/1000` (not `1/25`, not one output frame), and `big_hole.mkv` where the next real
  picture is past the probe budget and the message says "not read far enough … not a
  proven end" while marking stays refused.
- **Runs.** Eight suites in fixed order: **2 failed / 181 passed in 177.10 s**
  (orchestrator-confirmed), the two failures being the designated picture defects with
  unchanged names and values; `ruff check .` clean.
- **Disclosed test change.** `test_source_stepping_stops_at_the_end_of_a_stream` was
  removed and replaced by
  `test_a_proven_edge_says_there_is_no_neighbouring_source_frame`, which walks both real
  edges with decoded pictures and asserts each wording *excludes* the other's phrase.
  The old test could only pass by lying. No other test name was dropped; nothing was
  skipped or loosened.
- **Remaining problem.** The two designated picture failures stand (TASK_12j/12k).
  A superseded source-step decode still runs to completion — only its delivery is gated
  — because real cancellation is TASK_13/17. `media/framegrab.py` still carries a stale
  docstring claim that the stepping worker passes `first_frame` (it no longer does);
  `media/**` was out of this task's boundary. The `grid_exact=False` refusal is
  exercised by a mocked decode only — no fixture in this repo produces an unreadable
  time base on a source step.


## TASK_12i — A slow independent picture reference and a phase diagnostic — DIAGNOSTIC

- **Observation.** The oracle for the TASK_12i contract (`t = i/R`,
  `wanted = source_in + (t - output_start) * rate`, last decoded PTS `<= wanted`
  inside `[source_in, source_out)`) was written from the decoded PTS list and exact
  `Fraction` arithmetic only, and production then disagrees with it in two distinct
  ways: the fixed-origin render itself answers some global indices one picture late,
  and an independently sought sub-range loses its **own last** output frame. Those
  are different defects, and the reviewer's two red tests mix them.
- **Change** (tests and a developer diagnostic only; nothing under `src/`).
  `tests/picture_reference.py`: the contract as a stdlib-only oracle
  (`Fraction`, `bisect`; it never imports `render/`, `picture_sampling`, the graph or
  FFmpeg's `fps`). `tests/test_picture_reference.py`: 16 hand-worked checks of the
  oracle itself (rate 4, 25/24, tail, held tail, fractional head, gap→black,
  nonzero origin, VFR, empty slice, overlap refusal, classification).
  `scripts/diagnostics/picture_phase.py`: measures *oracle* against **A** (one render
  from the clip origin, read by global index) and **B** (independently sought ranges
  mapped back to the same global indices by the oracle's own `ceil` lattice), over 18
  cases on 5 reused fixtures (rates 1, 25/24, 24/25, 1000/1001, 4, 1/4, fractional
  in/out, B-frame MP4, VFR, nonzero origin). `tests/test_picture_identity.py` is
  byte-identical (sha256 `26ebcfaa…`); no assertion was weakened or skipped.
- **Evidence.** 18 cases, 1,727 output frames, 108 renders: clean in 8 cases.
  A deviates in two: `cfr-1000_1001` at indices 1..24 of 126 and
  `cfr-frac-25_24` (`[1/3, 6)` at 25/24) at 15, 39, 63, 87, 111, 135 of 136 — always
  exactly one picture late, tie distance exactly `1/600` s. B loses its own last
  frame in 7 cases (13 frames, one short, or four short at rate 4) and answers
  10 mid-range frames differently from A. Plan frame counts equal the `ceil` lattice
  everywhere, and no head hold is wrong, so neither the lattice nor the edge rule is
  the problem. `--showinfo` measures the mechanism: `setpts=PTS/<rate>` carries the
  retiming only at the source tick (1000/1001 stamps enter `fps` as
  0, 40, …, 960, 1001 instead of 0.04004 steps; 25/24 as 39/38 ticks, not 38.4), and
  the seek is rounded (`-ss 0.334` for `1/3`, graph compensating with
  `start_time=-0.000640000`) — every range that shares that seek repeats the same
  wrong frames, ranges with other seeks do not.
- **Reviewer question answered.** A stable origin plus global-index trim removes the
  *inconsistency between ranges* (A equals the oracle at every index in 16 of 18
  cases) but does not remove the mismatches overall: at 87/111/135 of the reviewer's
  case the whole render writes 99/124/149 where the contract's arithmetic gives
  98/123/148, and the independently sought range gives 98/123/148. Ties were
  quantified by timestamp distance only (never by failed-frame counts): the 1000/1001
  deviations sit `1/25025`..`24/25025` s from a real frame timestamp (0.04-0.96 of
  that container's tick), the 25/24 ones `1/600` s (1.67 ticks). TASK_12i's permitted
  residual additionally requires all production paths to pick the **same** frame at a
  global index, which is measurably false at every deviating index, so no residual
  applies.
- **Runs.** `pytest -p no:randomly -o faulthandler_timeout=180
  tests/test_picture_reference.py -q` → 16 passed, exit 0. Same flags over
  `tests/test_picture_identity.py tests/test_framegrab.py tests/test_frame_index.py`
  → **2 failed / 86 passed in 99.87 s**, exit 1, the two failures unchanged in name
  and value from the `52f586e` baseline (2 failed / 24 passed in 40.22 s).
  `python scripts/diagnostics/picture_phase.py --case all --stills` → exit 0, 65.1 s.
  `ruff check .` clean. Logs under `/tmp/opencode/m12i/`.
- **Remaining problem (not fixed here, by design).** `render/plan.py` +
  `render/graph.py` express the grid at container-tick resolution and round the seek,
  which is TASK_12j; `media/framegrab.py` raises `StillError` at the composition's
  **last** frame in 9 of 89 still probes at exactly the index where the export writes
  a picture, which is TASK_12k. `black-vs-picture` was not exercised because every
  case here is one clip with no uncovered output region (the oracle covers gaps).
- **Orchestrator check.** Independent re-run: `ruff check .` clean;
  `tests/test_picture_reference.py tests/test_picture_identity.py
  tests/test_framegrab.py tests/test_frame_index.py` → **2 failed / 102 passed in
  109.20 s** (the two designated failures only). Re-ran
  `picture_phase.py --case cfr-frac-25_24 --brief` (exit 0, 2.8 s) and confirmed by
  hand arithmetic that the oracle, not the render, is right: at global index 87 with
  `source_in = 1/3`, rate 25/24, `wanted = 1/3 + 87/24 = 95/24 = 3.958333 s`, the real
  stamps either side are `98/25 = 3.92` and `99/25 = 3.96`, so the contract answer is
  **98** at a tie distance of `1/600 s`, while the fixed-origin render writes 99. Join
  mismatches reproduced at 63/87/111/135. `git status` plus mtimes confirm nothing under
  `src/` was touched (newest `src/` mtime 15:21:41, from TASK_12h; this task ran
  15:31–15:56) and `tests/test_picture_identity.py` is byte-identical
  (sha256 `26ebcfaa…`). This milestone wrote its own record above, which the
  orchestrator verified against the logs instead of rewriting.


## TASK_12j — Whole renders and independently sought ranges choose the same pictures — DONE

- **Observation.** TASK_12i's measurement located the defect in how the plan *states*
  the grid: `setpts=PTS/<decimal rate>` carries retiming only at the source tick (a
  1000/1001 slowdown fed `fps` the stamps 0, 40, …, 960, 1001 instead of 40.04 steps),
  and the grid phase rode on `fps=…:start_time=<decimal>`, which FFmpeg rounds onto the
  output grid — with a rounded seek (`-ss 0.334` for a `1/3` slice edge compensated by
  `start_time=-0.000640000`) that displaces the whole grid by ~1/1500 s, so every range
  sharing a seek was wrong at the same indices. Separately, sub-ranges lost their own
  **last** frame because input `-t` is packet-granular.
- **Change.** `render/plan.py` proves, per picture item, a filter `tick` on which every
  retimed timestamp and the grid's first sampling time are whole numbers
  (`picture_tick`, `MAX_PICTURE_TICK`/`MAX_PICTURE_TICK_PRODUCT` refusals) plus the grid
  `phase`; `render/graph.py` writes
  `settb=expr=1/25000, select='lt(pts,141650)', setpts=PTS*24/25+16,
  fps=round=up:fps=25/1:start_time=0, tpad=…stop, setpts=PTS-STARTPTS, …,
  trim=start_frame=0:end_frame=N`, so FFmpeg's choice becomes integer equality and the
  phase — not a rounded `start_time` — places the grid. Reviewer's join case before →
  after: whole `setpts=PTS/1.041666667,fps=…:start_time=-0.000640000` →
  `settb=expr=1/25000,select='lt(pts,141650)',setpts=PTS*24/25+16,…:start_time=0`;
  half 2 `…start_time=0.240640000` → `…select='lt(pts,77100)',setpts=PTS*24/25-6016`.
  The half-open slice is enforced on the **source axis** by `select`, off-grid edges
  written as ceiling integer ticks (`[1/3, 19/3)` → `lt(pts,149984)` — a fractional
  bound used to be emitted), the trim to the promised count happens after the pick, and
  head `tpad` is gone on this path. Read windows now come from decoded-picture evidence
  (`previous_frame` replaces the nominal preroll); the tick-size refusal measures the
  slice edge, not only the reading window. `SEMANTICS_VERSION` `"6" → "7"` because the
  pixels themselves change.
- **Evidence.** The referee (`scripts/diagnostics/picture_phase.py --case all --stills`,
  exit 0, ~65 s) goes from 8/18 defective to **18/18 `identical / identical / 0`, "no
  mismatch of any class"**, with all 89 still probes decoding; reviewer reproduction at
  global indices 87/111/135 now writes **98/123/148 on every path**. Two bugs were found
  by writing the new tests rather than loosening any: the fractional `select` bound above,
  and the tick refusal ignoring the slice edge. Ties: exact chain error **zero**
  (integer equality); the fallback's worst error is a whole container tick (1 ms on a
  1/1000 stream vs 40 ms spacing) and is *reported* via `RenderJob.inexact_picture` plus
  an export warning, never silently applied. Long-title cost measured on a 15 min
  1280×720 title (10 s GOPs, 539 MB): a 100-frame range at output `[858,862)` renders in
  **0.45–0.52 s** against **64.19 s** for the whole 21,600-frame composition; decode-only
  medians 0.218 s bare / 0.222 s nominal preroll / 0.216 s measured evidence / 0.148 s
  seek floor, and the cold frame-index probe costs 0.775 s (0.000 s warm) — the evidence
  window pays while scrubbing, not on one cold render.
- **Runs.** Orchestrator-confirmed: `ruff check .` clean;
  `tests/test_picture_identity.py` alone **27 passed in 42.47 s** (was 2 failed / 24
  passed — both designated defects now green, assertions untouched); render suites
  (plan, graph, preview, export, cache, audio_timing, exporter, ffmpeg_features)
  **241 passed in 106.02 s**; GUI (`test_preview_gui.py`, `test_viewer.py`,
  `test_export_gui.py`) **62 passed in 52.97 s**; picture+oracle+frame suites
  **105 passed**. Referee files are byte-identical to TASK_12i
  (sha256 `f44e22a8` / `78a92d51` / `14ae5db9`). One existing graph assertion was
  re-expressed from `start_time=<grid_start>` onto `settb`/phase/`start_time=0` — the
  same behavioural claim stated on the new mechanism, plus
  `job.inexact_picture == frozenset()`.
- **Remaining problem.** The still path's *claim* is still not honest: `_decode_picture`
  treats a `showinfo` stamp taken upstream of `fps` as identifying the returned picture,
  which TASK_12k's decision calls a false association (TASK_12k). `FrameIndex._answer`
  can answer `UNKNOWN` for a question its own read just answered when a span lies further
  left (repro in `/tmp/opencode/m12j/NOTES.md`), so an export item far from the clip edge
  uses nominal preroll — correct pictures, ~10 extra decoded pictures per item.
  Interactive GUI playback has still not been verified by hand, only offscreen tests.


## TASK_12k — Composition stills agree with the render and their source timestamp is honest — DONE

- **Observation.** `_decode_picture` read `showinfo` stamps from a tap placed *upstream*
  of `settb`/`select`/`setpts`/`fps` and claimed the greatest stamp ≤ the sampling instant
  identified the returned picture — a false association, with an unbounded
  `absolute[0]` fallback. Measured on a fine-timescale fixture (identity MP4 with
  `-video_track_timescale 50000000`, so `picture_tick` refuses an exact tick and the chain
  takes its container-quantised fallback): frame 26 shows picture #50 whose real PTS is
  `2`, reported `100000001/50000000` = 2.00000002 s; frame 124 shows #148 at `148/25`,
  reported `296000047/50000000` = 5.92000094 s. **Neither value is any picture's
  timestamp** — a truncated chain makes every such claim wrong by up to a container tick.
- **Change.** `_decoded_timestamps` is gone. `_shown_picture_stamp` carries each measured
  arrival through *this item's own chain arithmetic in integers*: tap counter × the base
  that tap reported (usable only if `-ss`'s text re-reads exactly as the requested seek) →
  arrival must be a whole number of `settb` ticks → must satisfy the same `select`
  bounds the graph writes → shown picture is the kept arrival with greatest `PTS`
  satisfying `PTS*b <= phase*a` (integer comparison, no rounding), or the first kept
  arrival for the documented head hold; the stamp is `sampling.seek_source + offset`,
  exactly. It returns `None` — and the UI says so — when there is no exact tick/phase,
  the item is unanchored, the tap's base contradicts the container grid, an arrival is
  not a whole tick, or nothing survives the slice. `source_pts` stays as the plan's
  **prediction**, now labelled that way: viewer reads `· source {pts}s measured` or
  `· source position not measured (asks for {prediction}s)`, and the window status names
  the missing exact filter tick rather than "container time base unreadable". Gaps decode
  nothing. `SEMANTICS_VERSION` stays `"7"` deliberately: that key fingerprints rendered
  preview media, stills are never written to it, and 12k changed only what a still *says*.
- **Evidence.** Orchestrator-confirmed: **168 passed in 191.15 s** across
  `test_picture_identity.py` (27 → 31), `test_framegrab.py` (42 → 44),
  `test_picture_reference.py` (16), `test_frame_index.py` (20), `test_render_preview.py`
  (19), `test_viewer.py` (6 → 7), `test_preview_gui.py` (30 → 31); `ruff check .` clean;
  the referee re-run unchanged at **18/18 `identical / identical / 0`, "no mismatch of any
  class"**, with 0 of its still probes newly reporting `None`. The reviewer's rate case is
  pinned: at 1000/1001, global index 2 shows picture **#26** and reports **`26/25`**
  (measured), prediction `1081/1001` — #26 is never labelled 1 s. Agreement was checked
  four independent ways at **57** global indices (still pixels → identity, lossless export
  at the same index, referee identity+PTS, the shown picture's own decoded PTS) plus
  **792** index-by-index probes over 8 diagnostic cases including 9 held frames: 0
  disagreements. Gap proof: a subprocess recorder that raises on any call records
  `calls == []` while the black still is returned with `clip_id is None`.
- **Two defect reports refuted during verification** (recorded so they are not chased
  again): harnesses claimed the new rule answers the *sampling instant* for held frames;
  an independent index-by-index audit of all 792 frames shows the reported PTS equals the
  **held picture's own** timestamp in every held row — the harnesses were comparing against
  `pick.pts`/the prediction column and one lacked a `still.frame_index == index` assertion.
  No production change resulted.
- **Named production defect, reproduced by the orchestrator, not fixed (out of boundary).**
  On a fine-timescale stream the picture chain takes its approximate fallback, and a
  **tail hold on a one-frame item emits nothing**: clip `[1, 6)` rate 1000/1001 on a
  50 MHz-timescale MP4 gives 126 output frames, the lossless export writes them ending at
  #149, but the still for global index 125 (sample instant `6001/1001`) raises
  `StillError`, and the same happens with the association rule stubbed out — so it is
  pre-existing at `5b55c87`, not caused by 12k. Cause: the fallback chain is
  `setpts=PTS/0.999000999,fps=round=up:fps=25/1:start_time=0.250250015,tpad=…stop=1`, the
  tap sees 6 arrivals all strictly before that decimal `start_time`, FFmpeg emits
  `frame=0`, so `tpad` has nothing to clone. Repro `/tmp/opencode/m12k/fine_tail.py`
  (orchestrator run: exit 0, export 126 frames ending `[147, 148, 149]`, still 123/124
  honestly `None`, still 125 raises). Needs a small corrective task: an exact tick for
  fine-timescale streams, or a fallback chain whose hold survives a one-frame item. No
  test in the suite covers it today.
- **Unverified observation, logged.** A source-stepping survey (a TASK_12n direction, not a
  task that exists) reported 0 of 300 single-frame seeks landing on a frame the index could
  name, with 14 of 300 in a gap, and stopped for review rather than proceeding. It is not
  corroborated by anything in the suite — TASK_12g's 44 `test_framegrab.py` tests cross-check
  real single-frame seeks against independently decoded PTS on B-frame, VFR and offset
  fixtures — so the survey's own mapping is suspect, but the claim is recorded because if it
  were real it would be serious. Nothing under `media/` was changed.


## TASK_12l — Interlaced and HDR input handled explicitly — DONE

- **Observation** (raw `ffprobe` JSON + `-show_frames`, in `/tmp/opencode/m12l/`): the
  pipeline claimed nothing about HDR/interlaced and would happily write SDR `yuv420p` code
  values. Measured fixture shapes disagree with each other, so a single rule is wrong:
  `-x264-params tff=1` leaves the container `field_order: progressive` while **8 decoded
  frames report `interlaced_frame=1`**; `-field_order tt` on a progressive file tags a file
  that is not field-coded (frames say progressive) and must *not* refuse; x265's
  `max-cll` appears only as frame side data `Content light level metadata`, while its MDCV
  record surfaces as the generic `H.26[45] User Data Unregistered SEI message` that **every**
  x264/x265 file carries; MPEG-2 records no `bits_per_raw_sample`; `-color_trc`/
  `-color_primaries` on the command line do not reach `ffprobe` for H.264/HEVC in
  MKV/MP4/TS (bitstream values do).
- **Change.** New `media/capability.py`: one shared preflight
  (`check_picture_capabilities`) called by `exporter.render` before any chunk or `.partial`
  exists, by `preview.prepare_preview` **before** `cache.lookup`, and by
  `extract_composition_still` after the explicit-black return, each re-raising as
  `RenderError`/`PreviewError`/`StillError` with byte-identical text. Refuses
  `field_order ∈ {tt,bb,tb,bt}` **or** any sampled picture reporting `interlaced_frame=1`;
  refuses `color_transfer` `smpte2084`/`arib-std-b67` and named HDR side data; warns and
  renders otherwise (10-bit alone is not HDR; absent/unspecified flags say what is unknown,
  and the colour warning is suppressed for ordinary 8-bit non-BT.2020 media). Import is
  never blocked; the bin shows the caveat on the stream row and dims a row **only** for a
  stream that cannot be placed at all. Preflight re-probes the file it will decode — schema
  v1 stores none of these fields, so absent must not mean "progressive SDR" — and v1 stays
  v1 with seven optional additive stream keys decoding as unknown. `SEMANTICS_VERSION` stays
  `"7"` (the refusal runs before any lookup).
- **Regression found by the acceptance run, then fixed at the cause.** The first pass broke
  six pre-existing tests (`test_missing_asset_is_reported_not_substituted`,
  `test_garbage_source_fails_rather_than_showing_something_else`, four
  `test_render_exporter.py` destination/mid-render/cancellation tests): a *probe failure* was
  being reported as a capability refusal, overwriting messages that already owned those cases
  (`'is not there'` → `'cannot read the picture format of gone.mkv: …'`). One change: a stream
  that cannot be measured at all is an unknown-format warning, never a refusal, so the
  existing resolution/decode error survives — pinned by
  `test_a_file_that_cannot_be_probed_keeps_the_error_that_names_the_problem`.
- **Evidence.** Orchestrator-confirmed: new suites **92 passed in 60.14 s** with **0 skips**
  (mpeg2video and libx265 both present, so all five refusal shapes ran end to end);
  probe/import/bin/storage/relink/settings **117 passed in 13.90 s**; picture group
  **168 passed in 213.81 s** (baseline 168 in 191.15 s — +24 s is the two bounded probes per
  range, and `test_stepping_the_playhead_does_not_probe_every_frame` pins one probe set per
  range, not per frame); render group **222 passed in 88.27 s**; the referee re-run is still
  **18/18 `identical / identical / 0`**; `ruff check .` clean. Refusal texts quoted in
  `docs/architecture.md`/the task report; three paths assert identical strings. Ordinary SDR
  (`identity.mkv`, `progressive_sdr.mkv`, `identity.mp4`) and anamorphic
  `identity_720x576.mkv` render unchanged (50 frames, no capability message, stills keep their
  measured PTS). Reopen proved both ways: a document written by this build round-trips every
  value, and one with all seven keys deleted reopens with each coming back unknown.
- **Not proven end to end (authoring limits, recorded not faked):** DOVI side data
  (`-dovi_profile 5` → `Unrecognized option`), HDR10+ (`-x265-params dhdr10-info=…` aborts
  inside x265, 0-byte output) and a *named* `Mastering display metadata` record — those rules
  are covered by name-level tests only. Also logged: `-read_intervals "<t>%+#N"` misbehaves on
  MPEG-PES/TS (start ignored or empty), so the head window is the trusted one there; and a
  BT.709-tagged fixture decodes with a limited→full-range lift (painted 8 read 26), so the
  renderability tests compare against the source file's own decoded centres (tolerance 8 codes,
  measured worst 3, against a 51-code step) — that reference cannot detect a systematic
  colour-range shift, and colour handling remains out of scope.
- **Untouched, proved by mtime and grep:** `render/graph.py` (16:52), `render/plan.py`
  (16:53), `render/cache.py` (16:23), `media/frameindex.py` (14:10),
  `media/frameprobe.py` (14:05), `core/**`, `ui/timeline.py`, and both referee files. Still
  open and not fixed here: the fine-timescale one-frame tail hold, and `FrameIndex._answer`'s
  false `UNKNOWN`.


## TASK_12m — Picture correctness checkpoint — DONE (run by the orchestrator, verification only)

Environment: FFmpeg/ffprobe 8.1.3, Python 3.14.10, pytest 9.2.0, `QT_QPA_PLATFORM=offscreen`,
`-p no:randomly -o faulthandler_timeout=180`. Logs and drivers under `/tmp/opencode/m12m/`
(`checkpoint.log` holds every step's exit code and wall time). No real film was used
anywhere: every number below comes from generated synthetic fixtures in disposable
scratch. No interactive desktop session was driven by hand — the desktop checks are
unattended offscreen runs, so "the GUI works" is still not a claim.

- **Full suite: 926 passed, 0 failed, 0 skipped in 506.31 s** (exit 0) — the first green
  full run in this roadmap. `ruff check .` clean. The two picture defects that group A
  started with are gone, and no test was skipped or weakened to get there. The
  load-sensitive autosave test
  (`tests/test_project_save_gui.py::test_autosave_snapshots_unsaved_work_and_restore_brings_it_back`)
  passed unloaded, consistent with the flake record above.
- **Unattended workflows.** `scripts/ab_workflow_check.py`: **exit 0, 35 s, "OK: 0 failed
  check(s)"**. `scripts/desktop_checks/export_check.py`: first run **aborted (exit 134)**
  with `AttributeError: 'MainWindow' object has no attribute '_timestamps_for'` at
  `export_check.py:259` — the script still called an internal that TASK_12g removed, the
  same stale coupling that made the deleted `test_preview_gui` test lie. Fixed **the script**
  (product untouched): the source-stepping check now compares the shown picture's **measured**
  PTS against the frames this check authored itself (100 pictures at exactly `1/25`, every
  one a keyframe) and waits for delivery with `source_step_controller.wait_idle` instead of a
  guessed 200 ms pump. Two runs then: **134/134 checks, exit 0** (60–61 s), e.g.
  `source stepping shows a real source picture and states its own measured PTS [26/25 ->
  27/25 grid_exact=True]`. The `QThread: Destroyed while thread is still running` abort
  disappeared with the exception, so it was a consequence, not the teardown defect.
- **Not green, and not papered over:** `scripts/long_project_check.py` is **flaky on one
  check** — "rendering uses a bounded number of FFmpeg processes" (`<= 2`): peak 3 →
  **exit 1** in the checkpoint run and in a rerun, peak 2 → **exit 0** in another (10–11 s
  each, everything else passing: 843 clips, 7206 s timeline, planning 0.76 s whole / 5.0 ms
  for a 250-frame window, repaint medians 9.4–30.1 ms, 152 MiB peak). Instrumenting the
  counter to record *which* children were alive
  (`/tmp/opencode/m12m/child_probe.py`) shows the concurrency is the encode overlapping
  incidental background work — a thumbnail `-ss … -t 25` decode, `ffmpeg -encoders`,
  a capability `-show_streams` probe, an index `-show_frames` probe — not one process per
  clip. So the bound is measuring scheduling luck, not a leak. Reviewer decision requested:
  restate it as "at most one encode process plus a bounded number of background probes", or
  assign it to group B/C. Not changed here, because loosening a threshold to fit a run is
  exactly what the roadmap forbids.
- **Measured long-source navigation** (15 min 25 fps 1280×720 H.264, 539 MB, container end
  900 s recorded as *conservative*, `time_base 1/1000`; probe window 10 s, ≤4 probes per
  question, ≤6 cached windows; `/tmp/opencode/m12m/navigation.py`): first question near the
  end **0.360 s in 1 probe**, the same question again **0.1 ms**, a neighbour question
  **0.1 ms**, **300 single-frame steps over 11.96 s of ground in 0.379 s (1.26 ms/step) using
  1 additional probe**. `preview_range` planning **0.05 ms**, preview-cache lookup **0.07 ms
  (miss) / 0.01 ms (hit)**; encoding that 250-frame window near the end takes **3.51 s**, so
  an uncached window is not scrub-speed — recorded as latency, not claimed as responsive.
  Total read for every question above: at most 2 index reads × 10 s = 20 s, **2.2% of the
  title**, which is the whole-film-scan check.
- **Named unresolved items handed to the next group.** (1) The fine-timescale picture-chain
  fallback cannot tail-hold a one-frame item — `StillError` where the export writes the
  picture (repro `/tmp/opencode/m12k/fine_tail.py`); no test covers it, no task owns it.
  (2) The long-project child-process bound above. (3) **A GUI-thread subprocess scan still
  exists**: `ui/viewer.py:217` calls `extract_stream_window(...)` synchronously with
  `duration = stream.end_time - origin`, i.e. potentially the whole stream, on the UI thread
  (TASK_12 §6 item 6, still TASK_13's scope — not solved, not claimed solved). (4)
  `FrameIndex._answer`'s false `UNKNOWN` (group C). (5) A validation gap found by my own
  measurement script: `render/plan.ceil_to_time_base(Fraction, float)` dies with
  `AttributeError: 'float' object has no attribute 'numerator'` rather than refusing a float
  by name — the domain rule is exact rationals, so the rejection should say so (a
  `core`/`render` validation item, found while calling it with `duration - 4 - 1/25`).
- **Disclosed changes made by the checkpoint itself:** `scripts/desktop_checks/export_check.py`
  only (two checks: the stale internal, the async wait). No `src/`, `tests/`, `docs/` or
  `README.md` file was changed by this task beyond the records being written now, and the
  picture referee (`tests/picture_reference.py`, `scripts/diagnostics/picture_phase.py`) is
  byte-identical to TASK_12i.


- **Post-checkpoint decisions (orchestrator, same day).** (1) `scripts/desktop_checks/long_project.py`'s
  child-process assertion was **restated rather than loosened**: it now counts children by
  role, asserting the invariant that mattered — **one process writes a render, however many
  clips it spans** (measured peak 1) — plus a small constant cap on the total (measured peak
  2) and naming the tools in the report. Matching is on the destination **stem**, because a
  render writes `name.<token>.partial.<ext>` before publishing. Three consecutive runs of the
  identical scenario: **exit 0 each** (10 s), no FAIL lines. The old `<= 2` total-count
  assertion measured scheduling luck (peak 2 or 3 depending on which background probe
  overlapped), which is why it flaked. (2) **TASK_12n.md was written** for the
  fine-timescale tail-hold defect and added to `TASK_PLAN.md` group A, marked as added at this
  checkpoint from the defect it named; `TASK_PLAN.md`'s next-assignment line now points at it.
  (3) Group A was committed as a single commit, at the reviewer's instruction.


## TASK_12n — Fine-timescale picture gets an exact tempo proved from real stamps, or a refusal by name — DONE

Environment as before (FFmpeg/ffprobe 8.1.3, Python 3.14.10, pytest 9.2.0, offscreen,
`-p no:randomly -o faulthandler_timeout=180`). The task's own runs and measurement
scripts are under `/tmp/opencode/m12c2/`; the orchestrator's verification runs,
independent harnesses and the `37f4f39` comparison worktree are under
`/tmp/opencode/m12n_verify/`. Synthetic fixtures only; no real film; no hand-driven
desktop session.

**Process fault, recorded so it is not repeated.** The first 12n worker was cut short by
a transport error *while editing*, and its `before_*` logs for `test_preview_gui.py` and
`test_picture_capability.py` were taken during that edit, so they show 15 and 6 failures
of the form `PictureSampling.__init__() got an unexpected keyword argument 'tick'` — its
own half-applied change, not pre-existing red. Those logs were discarded as baselines;
the checkpoint numbers measured at `37f4f39` (preview_gui 31, probe+picture capability
92, full suite 926) stand as the clean baseline, and every number below was taken with
all edits finished.

**What was actually wrong.** 12m's item (a) is the visible half: on a fine-timescale
stream the tail-hold *still* failed outright — at `37f4f39`, `clip [1, 6)` at tempo
`1000/1001` on a `1/50000000` MP4 gave `StillError: cannot decode the frame … at
asset-local 5.995005s` at output index 125, and indices 123/124 answered the right
picture with `decoded_source_pts=None, grid_exact=False` (re-measured by the
orchestrator, `/tmp/opencode/m12n_verify/still_vs_head.py`, with picture identity read
back from pixels of a colour-coded fixture and the expected pictures worked out by hand:
`n <= 25 + 1000k/1001`, so k=123/124/125 → 147/148/149). Cause: 12j's tick rule assumed a
tick exact for *any* stamp, which on that container at that tempo wants 50 000 000 000
filter ticks per second — past `MAX_PICTURE_TICK` and past an `AVRational` denominator —
so the item fell to the decimal fallback, whose first grid point can sit past the reach
of its own arrivals (`setpts=PTS/0.999000999,fps=…:start_time=0.250250015` → `frame=0`).
Separately, `-ss` carries whole microseconds: a seek to `5.74500498` s on that container
rebases by `5.745004` s (49 container ticks), so a grid could be placed where the chain's
own seek cannot put it, while on a `1/12800` container the same truncation is harmless.

**What is now true.** `plan.picture_tempo` returns one item's exact retiming or a reason
that names the numbers, and the chain spells it in one of two exact ways
(`PictureTempo`): the factored `setpts=PTS*1001/1000-3` when every stamp is already a
whole multiple of the tempo's numerator — the rule provable without knowing the stream's
stamps, which is why an ordinary stream's chain text does not move one character — or the
combined `setpts=(PTS*1001-3003)/1000`, where only the difference between a picture and a
grid point has to divide. The combined rule is tried **only** with measured stamps
(`window_pictures`, from the exporter's existing `FrameIndex.answer_frames_in` when the
span is complete, and from one bounded `frameprobe.decoded_picture_times` read in the
still path, and only when the stamp-free rule found nothing): on the fine MP4 the
stamp-free rule needs 5e10 ticks/s while every stamp of the window is already exact on
the container's own tick. The reading window is decided once, in
`plan.picture_read_window`, which also moves the seek back to a point both the microsecond
and container grids can state (`seek_is_reproducible`, `seek_granularity`) or marks the
item unanchored. Two shapes are now refused before any media is written, with the numbers
in the message: a window the stream leaves empty, and (approximate chain only) a first
grid point out of reach of its own arrivals — the threshold `5/8` sits inside a measured
transition, 7 pictures at `+0.62` output frame periods past the last arrival and **0** at
`+0.63`. `media/frameindex.py` is unchanged; `render/cache.SEMANTICS_VERSION` is `"8"`
because the fallback shifts stamps by up to a container tick, which decides a tie.

**Measured before/after** (the task's own logs; the composition sizes are theirs):
a 1 000 000-frame `25/1001` stream at tempo `1000/1001`, 25 fps out — whole render
640/640 against 639/640 at `37f4f39`; tail window `[625, 640)` 15/15 against 14/15;
one-frame range 1/1 against `RenderError: … expected 1 picture, produced 0`.

**Verification actually run at the finished tree** (`/tmp/opencode/m12n_verify/`):
full suite **940 passed, 0 failed, 0 skipped in 531.61 s** (exit 0), `ruff check .` clean;
focused groups — picture group
(identity 34 + framegrab 46 + frame index 20 + picture reference 16) **116 passed**,
render group **250 passed**, `test_preview_gui.py` + `test_viewer.py` **38 passed**,
probe+picture capability **92 passed**, probe/import/bin/storage **93 passed**, all exit 0.
`ruff check .` clean. The independent pixel referee
(`scripts/diagnostics/picture_phase.py --case all --stills`) answers **18/18
`identical / identical / 0`**, "no mismatch of any class in the cases that ran", with all
108 renders freshly written by that run. A separate harness written for this check
(`fine_independent.py`, colour-coded fixture, expectations from hand arithmetic, pictures
identified by nearest match against the *decoded source* palette) confirms **151/126-frame
wholes, one-frame and three-frame ranges, and the exact source picture each output frame
shows** through the exporter and through `build_job` with the application's lookups.
Chain text at `37f4f39` for the same item reads `fps=round=up:fps=25/1:start_time=0.035040020`;
through this code `…:start_time=0.035041001` — the 981 ns (49 container ticks) the seek
rule now removes.

**Evidence stated honestly.** The export short-write above was measured by the task's run
and is **not** reproduced by the orchestrator's own shapes: on the same fixture builder
(`make_identity_fine_timescale`, 150 pictures) at `37f4f39` the export wrote 151/1/126/1
pictures where the plan promised 151/1/126/1 for four shapes, none short. What the
orchestrator reproduced independently is the *still* failure and the missing
`decoded_source_pts` at 123/124 (above). Two of the three new picture-identity tests are
red at `37f4f39` because of the new API (`build_job() got an unexpected keyword argument
'window_pictures_of'`), not because of a media assertion, so their red-at-HEAD is
API-shaped; the third (`test_a_fine_timescale_stream_without_stream_measurements_is_reported_not_silent`)
fails at HEAD on its chain-text assertion for a real reason.
`tests/picture_reference.py` and `scripts/diagnostics/picture_phase.py` are unmodified.

**New tests (14).** `test_render_plan.py`: `test_a_fine_container_tick_is_proved_from_the_pictures_the_window_really_holds`
(factored tempo for 25/24, `1/50000000` tick and `offset=3003` for the fine case, refusal
quoting `1/50050000000` for 1001/1000), `test_the_ordinary_chain_text_does_not_move_when_the_window_is_measured`,
`test_a_fine_timescale_stream_is_retimed_by_one_exact_division`, `test_an_item_whose_grid_cannot_reach_a_picture_is_refused_by_name`,
`test_an_item_whose_reading_window_the_stream_leaves_empty_is_refused_by_name`,
`test_a_seek_is_moved_to_a_point_ffmpeg_puts_the_timestamps_back_on`,
`test_the_reading_window_of_a_fine_stream_starts_where_the_stamps_land`,
`test_the_approximate_chain_is_refused_only_past_its_measured_reach`.
`test_picture_identity.py`: `test_a_fine_timescale_stream_holds_its_last_picture`
(126 pictures, picks 25/25/26/147/148/149), `test_a_one_frame_range_of_a_fine_timescale_stream_writes_that_one_frame`,
`test_a_fine_timescale_stream_without_stream_measurements_is_reported_not_silent`.
`test_framegrab.py`: `test_the_last_frame_of_a_fine_timescale_stream_reports_the_picture_it_holds`,
`test_a_slice_the_stream_leaves_empty_is_refused_with_its_reason`.
Existing tests were re-expressed, not loosened: the honesty test
`test_a_stream_without_an_exact_tick_keeps_its_picture_and_loses_its_claim` moved from
tempo 25/24 (which this code now proves exact, so it no longer demonstrates the fallback)
to 1001/1000, and gained assertions that measuring the window does not rescue that tempo,
that the reason quotes `1/50050000000` and "expanded 1001 times", and a measured stamp
table (`419580` against an exact `419580.419580`) for why no position may be claimed.

**Left open, by name.** (1) For a fine-timescale stream the probe's declared end exceeds
the last measured picture by more than one container tick, so the plan believes `4/25` s
of material exists past the last picture and builds a tail hold, and `inexact_picture`
then says "sampled inexactly" when the chain sampled exactly. Fixing the metadata would
shorten the composition, so this needs one cross-group decision (probe/plan/UX) rather
than a local patch — put to the group C/D review. (2) The still and preview paths read a
window's picture stamps per item, which that run describes as roughly three times the
picture decode work per window; not measured by the orchestrator, and belongs to the
cache/scaling group (TASK_24–32) where the decode-cost budget lives.

---

## TASK_13 — One cancellable subprocess runner, no callers moved — DONE

**Single outcome:** `src/video_editor/media/process.py` (new, stdlib only) plus
`tests/test_process_runner.py` (new). No caller was migrated, no tracked file changed,
`SEMANTICS_VERSION` stays `"8"`. Group B starts here.

**What the primitive guarantees** (each rule in the module docstring is tied to a number
measured for it): synchronous `run_process(argv, *, timeout, cancel, on_stdout_line,
capture, terminate_grace)`, callable from a worker thread; a command string is refused by
name; exactly two drain threads per job (`process-runner-stdout`/`-stderr`), both joined
before it returns; the wait loop only ever polls, so cancellation and the deadline behave
identically for a silent child and for one flooding both pipes; capture bounded by default
to one measured pipe-full (65 536 bytes) per stream with `Keep.TAIL` (keep the end, count
drops — where an FFmpeg failure message lives) or `Keep.STRICT` (refuse the job as soon
as an explicit limit is passed, because half a JSON probe answer or half a JPEG is worse
than a named failure); a line callback sees complete lines in stream order plus a final
line with no newline, and a stream with no newline is cut at `MAX_LINE_BYTES` rather than
accumulated; termination is `SIGTERM` → bounded grace → `SIGKILL` → `wait()` on every
path; one terminal outcome — a `ProcessResult` (a non-zero exit is an answer) or one of
`ProcessCancelled(launched=…)`, `ProcessTimeout`, `ProcessOverflow`,
`ProcessCallbackFailed(callback_error=…)`, `ProcessLaunchError`, `ProcessError`. It owns
the process and its two pipes and nothing else: caller staging files and destinations stay
the caller's.

**Measured basis** (`/tmp/opencode/m13/pipe_probe.log`, `term_probe.log`): Linux pipe
capacity 65 536 bytes (`select.PIPE_BUF` is 4 096 and is not the limit); a plain child
dies 1.3 ms after `SIGTERM`, a handling child answers in 3.3 ms, a child that ignores
`SIGTERM` is killed 501.8 ms after the stop request with status `-9`.

**A flake found and fixed at the cause, not with a bigger number.** One of four early
runs reported `-15` where `-9` was expected. Diagnosis: the test fixture wrote its
pid-ready marker *before* installing `SIG_IGN`, so a cancellation landing in that
sub-millisecond window reached a child that still had `SIGTERM`'s default disposition.
Proven by a separate probe (`/tmp/opencode/m13/fixture_order_probe.log`): with that
ordering and the window widened to 60 ms the result is `-15` in 10/10 runs; with the
disposition installed first it is `-9` in 10/10 runs even with the widened window. The
fixture now installs the disposition before reporting its pid (the handler-based test had
the same latent race).

**Runs.** Task's own: 14 passed, exit 0, 2.43 s, 5 clean repeats plus 3 concurrent
runs, `ruff` clean (`/tmp/opencode/m13/`). Orchestrator's own repeats of the same file:
**14 passed in 2.08 / 2.09 / 2.03 s**, all exit 0, and `.venv/bin/ruff check .` clean
(`/tmp/opencode/m13_verify/test_run{1,2,3}.log`). Independently re-measured with a
harness written from outside the task's tests (`/tmp/opencode/m13_verify/independent_runner.py`,
log `independent.log`): cancel of a silent 30 s sleeper returns in **0.307 s** with
`-15`; **300 KiB on stderr with stdout idle** returns in 0.042 s, stdout intact
(`b"late\n"`), stderr kept at exactly 65 536 bytes with `dropped == 234 464` matching the
arithmetic; a `SIGTERM`-ignoring child with `terminate_grace=0.3` dies with `-9` after
**0.506 s**; a callback raising at the third line preserves `RuntimeError('independent
boom')` as `callback_error`, delivered exactly `line-0..line-2`, and reaped the child
(`-15`); cancellation before launch leaves no marker file and `launched is False`; a
0.4 s deadline on a silent child fires at **0.402 s** with `-15`; no `process-runner-*`
thread and no leftover child after any of it.

**Not run** (per the task's acceptance): the rest of the suite, the desktop checks and the
diagnostics — this task changes no behaviour any existing test observes. Note also that
`pytest-randomly` is **not installed** in this venv (verified with `find_spec`), so
`-p no:randomly` is a no-op guard and collection order is the default; the earlier
roadmap's "fixed order" runs were fixed order for that reason.

---

## TASK_14 — Media imports are bounded and genuinely cancellable — DONE

**Single outcome:** `media/importer.py` and the probe adapter `media/ffprobe.py` (plus one
minimal UI adjustment recorded as a scope exception) and a new `tests/test_import_jobs.py`.
`media/process.py` was not touched, nothing in `render/` changed, `SEMANTICS_VERSION`
stays `"8"`.

**Observation.** One daemon thread was started per file with no bound, `ImportJob.process`
was declared but **never assigned**, so `cancel()` had no process to kill: cancellation was
a flag the probe never looked at, and a hung `ffprobe` held a worker forever. The registry
also kept finished jobs, so `pending_count()` counted work that was already over.

**Change.** A bounded pool — **2 workers, 64 waiting, capacity 66** per controller, stated
in the module docstring — on a single `Condition` guarding the registry, the pending queue
and the hand-off, so "is this job still queued?" and "is it still in the queue?" cannot
disagree. Each job owns a `threading.Event` handed to `probe_file(..., cancel=...)` and
from there to `run_process`, which checks it before launching and while waiting and then
terminates and reaps the child. Queued cancellation removes the job and completes it in the
same call, so no probe starts for it. `import_paths` now returns
`ImportSubmission(accepted, refused)`: work past the capacity is **refused by name** and
starts nothing. `_finish` flips `settled` and pops the registry in one critical section and
returns True for exactly one caller, so a job emits exactly one completion (success,
failure or cancelled) and the registry always holds only live jobs. A worker catches every
fault of its job, and the loop catches anything else, so a broken job cannot strand the
queue. `wait(timeout)` is the owner's join. A probe result is published only when it is
complete **and** error-free; `Keep.STRICT` on a 4 MiB JSON ceiling means an over-long
ffprobe answer is refused by name rather than parsed from truncated bytes (measured: 5 501
bytes for this project's three-stream fixture, ~1.8 kB per stream).

**Scope exception, recorded.** `ui/media_bin.py::request_import` did
`zip(jobs, fresh, strict=True)`, which raises the moment a submission is refused, and left
an "already imported" placeholder for a path nothing would ever report on. 18 lines now
record accepted jobs by `job.path`, release the placeholders of refused paths and emit one
status message naming the limit. `tests/test_media_bin.py` + `tests/test_ui_document_edits.py`
cover the rest unchanged.

**Runs.** The task's own: 117 passed in 22.59 s (its canonical run over the final source),
its new file 16 passed ×5 with a 2.786–2.809 s spread, real-ffprobe cancel 0.005–0.018 s,
stubborn-child cancel 2.008–2.020 s (`/tmp/opencode/m14/`). Orchestrator's own affected
suites (`/tmp/opencode/m14_verify/`): imports (jobs, importer, imports, probe parse, probe
integration, probe capability, process runner) **117 passed / 23 s**; UI
(media bin, document edits, decorations ×2, smoke, editing, preview, viewer) **114 passed /
97 s**; picture group **116 passed / 157 s** — unchanged from TASK_12n, so the probe change
moved no picture behaviour; render group **250 passed / 121 s**; storage **93 passed /
15 s**; **full suite 970 passed / 0 failed / 0 skipped in 556.98 s** (exit 0); `ruff`
clean; the independent pixel referee **18/18 cases with "no mismatch of any class"**
(68.6 s).

**Independently re-measured** with a harness outside the task's tests
(`/tmp/opencode/m14_verify/independent_imports.py`): with `max_workers=1, max_pending=2` a
submission of 5 real files accepts exactly 3 and refuses exactly 2 **by name**; each
accepted job gets exactly one completion, all with metadata; the registry is empty after
`wait()`; `cancel()` on a finished or unknown id answers `False` and emits nothing;
cancelling a **queued** job completes in **0.0000 s** with no asset and releases its budget
so a later submission fits; `cancel_all()` + `wait()` drains with one completion per job;
and cancelling a **real ffprobe** child reading a FIFO nobody writes to answers `cancelled`
in **0.409 s** with `metadata is None` and no surviving `ffprobe` process — a case no
cancellation checked between stdout lines could ever pass.

**Checked rather than assumed.** `probe_file` now fails where `metadata` and `error` are
both set; that cannot happen — `parse_probe_output` returns either no metadata with an
error, or metadata with `error=None` — so the tightening is not a regression. Stdout is now
decoded UTF-8 with `replace` instead of the locale's `text=True` decoding; no test or
caller depends on the old behaviour.

**Left open, by name.** Worker threads are daemon threads parked on the queue: `wait()`
drains **jobs**, not threads, so every controller that has imported keeps 2 live
`import-worker-*` threads (a full-suite run accumulates ~23 across controllers; the
independent harness reproduced 2 with the names both called `import-worker-1`). Their
stop/join contract is TASK_22's. Ten of the eleven named `subprocess.run` sites are still
unmigrated (TASK_16/17/17c), as are the `thumbnails`/`waveform` kill-without-reap defects
(TASK_17b). `MediaBinController._job_paths` is now written and popped but never read
(removed in TASK_15).

---

## TASK_15 — Import completions belong to the project session that asked for them — DONE

**Single outcome:** `ui/media_bin.py` plus two wiring lines in `ui/main_window.py`, and one
new test file. Nothing in `media/`, `render/`, `core/` or `project/` changed;
`SEMANTICS_VERSION` stays `"8"`.

**Observation.** `MediaBinController.reset()` cancelled in-flight probes and cleared the
path index, but a completion already travelling through the Qt queued signal was still
applied to whatever document the window held when it landed: a probe started by the
previous project could add an asset to a project the user had just opened. Placeholders
also lived in the same `_by_path` map as asset truth, keyed only by resolved path, so an
old job's completion could unclaim a file the new session was busy probing.

**Change.** The bin owns a **session epoch** (`session_epoch`), incremented only by
`_advance_epoch()`, which is reached from `reset()` (New, Open, restore, recovery) and the
new `close_session()` (window release). `_advance_epoch` orders three steps deliberately:
move the epoch first, then release the placeholders of exactly the jobs that were live
(each placeholder is keyed by its **owning job id**, so a same-path reimport in the new
session cannot be unclaimed by the old job), and only then `importer.cancel_all()` —
because a queued job's cancellation completes synchronously on the cancelling thread, so
that completion must already be stale when it arrives. Every job is registered as
`_ImportReference(job_id, epoch, path)`, and `finalize_finished` — the only mutation
point — returns `(None, None, None)` unless the id is registered **in the current epoch**,
so unknown, cancelled and late jobs touch neither catalogue, history, dirty flag nor a
path. Asset truth now lives alone in `_by_path` (maintained only by `index()`), which is
why `index()` can no longer disturb a live probe, and the written-but-never-read
`_job_paths` bookkeeping recorded as dead in TASK_14 is gone. All of it is transient: a
saved project document names assets, never jobs.

**Wiring.** Two call sites only: `MainWindow._apply_fresh_session` (reached by New, Open
and recovery restore — the only places the session object is replaced after construction)
and `MainWindow._shutdown_preview` (inside the existing `_media_released` idempotence
guard, so a double close bumps once).

**Runs.** The task's own: acceptance 69 passed / 42.72 s, three repeats of the changed
surface at 40.57 / 40.83 / 40.38 s, GUI smoke + editing 30 passed, `ruff` clean
(`/tmp/opencode/m15/`). Orchestrator's own (`/tmp/opencode/m15_verify/`): the isolation and
import surface **74 passed / 45 s**; the whole GUI surface (smoke, editing, export,
preview, viewer, decorations ×2, help, source safety, project save) **173 passed / 122 s**;
storage **82 passed / 6 s**; **full suite 985 passed / 0 failed / 0 skipped in 541.29 s**
(exit 0); `scripts/ab_workflow_check.py` **exit 0, 39 s, "OK: 0 failed check(s)"**;
`scripts/desktop_checks/export_check.py` and `ruff` reported below.

**Independently re-measured** with a harness outside the task's tests
(`/tmp/opencode/m15_verify/independent_epoch.py`), delivering completions by calling the
bin's own worker callback so nothing sleeps or races: after `reset()`, an old session's
**success** returns `(None, None, None)` and leaves nothing registered; a same-path
reimport's placeholder is owned by the **new** job id and an old job's late success and
late cancellation leave it intact; the current job still publishes its asset and releases
only its own placeholder; a duplicate request while a probe is pending starts no new probe,
says why, and leaves the placeholder with the first job; an unknown id is inert; and after
`close_session()` a delivered success is dropped, the closed session's placeholders are
gone and its probes were cancelled.

**Left open, by name.** `job_started` is not epoch-gated: `MainWindow._refresh_import_actions`
still reacts to a superseded session's start/finish signals, which can only re-enable the
"Cancel imports" action from `pending_imports` — no document mutation — so it was left as
the minimal change and belongs with the worker stop/join contract (TASK_22), where the
parked `import-worker-*` threads are closed too. `finalize_finished` still compares the
literal `"cancelled"` rather than `media.ffprobe.CANCELLED_MESSAGE` (pre-existing). A
completion for a job that was never registered releases nothing, which with the real
controller cannot happen but a foreign controller could produce.

---

## TASK_16 — Every child the render job starts is the runner's child — DONE

**Single outcome:** `render/exporter.py` and the one subprocess helper in
`render/graph.py`, plus `tests/test_render_cancellation.py` (new, 19 tests). `media/`
(including `media/process.py`), `render/plan.py`, `render/cache.py`, `core/`, `project/`
and `ui/` are untouched, `SEMANTICS_VERSION` stays `"8"`, no filter-graph text, frame
count, duration rule or progress percentage moved.

**Observation (the defect, confirmed by reading HEAD).** `exporter._run` started
`subprocess.Popen` and read `proc.stdout` line by line with the cancel check *inside*
that loop, and only touched `proc.stderr` after `proc.wait()`. A child writing more than
one pipe-full (65 536 bytes, measured in TASK_13) to stderr while stdout stayed idle
blocked in `write` forever, and a cancel request was never looked at again; its
`_terminate` waited a fixed 5 s + 5 s whether or not the child was listening. Five other
sites in the same module used `subprocess.run(..., capture_output=True, timeout=…)` with
no token and no size bound, and `measure_decoded_span` buffered a whole film's
`-progress` text in one string to split it afterwards.

**Change.** All of it goes through `media/process.py::run_process` — encoder, lossless
chunk encodes, the concat join, `encoder_available`, the source-tail measurement
(`measure_decoded_span`), `probe_duration`, `probe_streams` and `verify_output` — with
`_check_cancelled` honouring the same token between the non-child steps. The token
travels from `render(..., cancel_event=)` into `resolve_tools`, `check_source_tails`,
`check_picture_tails`, the four graph measurement lookups (closed over the event by
`_StreamMeasureLookups`, since `build_job` takes plain callables), every encode and the
join, then the duration probe and the final verification. Cancelled and failed stay
different answers: `ProcessCancelled` → `RenderCancelled`, a non-zero exit, an
over-deadline child or a cut-short capture → `RenderError` carrying a bounded diagnostic
that now says how much stderr the limit dropped. A **cancelled probe never degrades into
"could not be measured"**: `measure_decoded_span` raises `RenderCancelled` rather than
returning `None`, and a cancelled capability probe is re-read as a cancellation instead of
answering "this FFmpeg cannot encode libx264". Stated bounds, all justified by measurement
in `/tmp/opencode/m16/speed_probe.log`: encode deadline `max(600 s, 20 s per output
second)` (whole exports measured at 0.17–0.66 s per output second), probe deadlines named
at their previous values, ffprobe JSON ceiling 4 MiB **STRICT** (measured 1 939 bytes for
the two-stream fixture), encoder list 256 KiB STRICT (measured real answer 14 085 bytes —
strict because a list missing its head would deny an encoder that exists). Progress stdout
is `stdout_limit=0`: drained, counted, streamed to the callback, never kept.
`_terminate` is gone; `import subprocess` is gone from both modules.

**Preserved, and re-quoted in the record:** `finally: for path in owned:
path.unlink(missing_ok=True)` with `staging` in `owned` from the start; the final
`if cancel_event.is_set(): raise RenderCancelled("render cancelled before the file was
written")` before `publish(...)`; consent, `check_destination()`, `check_sources(...,
when="after rendering")` and the identity guard unchanged; progress rule (an `out_time_us`
line ÷ planned duration, capped at 1.0) unchanged.

**The old defect, proved to have been real (negative control).**
`/tmp/opencode/m16/old_run_probe.py` runs `_run`/`_terminate` extracted verbatim from
`git show HEAD` against the same child shapes: stderr flood with stdout idle → *still
running after 15 s with the child alive*; a cancel set while a silent child runs →
*returned only after the child's own 20 s*; a flooding hang → *still running after 15 s*.
I re-ran the same shape in my own harness (`/tmp/opencode/m16_verify/independent_render.py`,
block A): the token really was set at 2 s (`TOKEN-SET` observed), the loop never reached
the check, and the child had still not finished its flood when killed.

**Runs.** The task's own (`/tmp/opencode/m16/`): new file 19 passed, three repeats at
9.30 / 9.21 / 9.11 s (spread 0.19 s), the six pre-existing render files 161 passed both
before (95.96 s) and after (97.37 s) its edits, combined 180 passed, affected consumers 99
passed, `ruff` clean. Orchestrator's own (`/tmp/opencode/m16_verify/`): new file **19
passed / 9 s**; render group **250 passed / 116 s** (unchanged); picture group **116
passed / 153 s** (unchanged from TASK_12n — no picture behaviour moved); capability 42;
export/preview GUI + viewer 64; storage 82; **full suite 1 004 passed / 0 failed / 0
skipped in 533.95 s** (exit 0); `ruff` clean; the independent pixel referee **18/18 cases,
"no mismatch of any class"**; `ab_workflow_check.py` exit 0; `desktop_checks/export_check.py`
**134/134**. `scripts/long_project_check.py` exits 1 on one check — see the next section:
it is a TASK_14 regression, reproduced identically without TASK_16.

**Independently re-measured** with a harness written outside the task's tests
(`/tmp/opencode/m16_verify/independent_render.py`, 25 checks, all OK, log
`independent.log`): 268 910 bytes of stderr with stdout idle are drained in **0.144 s**;
the failing child's message keeps my fixture's last stderr line *and* states
"203374 earlier stderr bytes were dropped", which is exactly my own byte count minus one
measured pipe-full (268 910 − 65 536); a silent 60 s sleeper is cancelled in **0.310 s**
and `os.kill(pid, 0)` says it is gone; a 1 s deadline on a hung child fires at **1.005 s**
and is reported as a failure with "did not finish within", not as a cancellation, child
reaped; a real FFmpeg encode cancelled from its first progress line leaves in **0.263 s**;
the progress rule still answers `[0.5, 1.0, 1.0]` for `out_time_us=2000000` and
`out_time_us=9000000` on a 4 s job (hand arithmetic: 2/4, then capped); a hanging
capability probe answers `False` in 0.308 s while real FFmpeg still reports libx264; a
token set before the call starts no child at all; a 4 249 589-byte probe answer is refused
naming the 4 194 304-byte limit rather than parsed; a cancelled tail measurement raises
`RenderCancelled` instead of returning `None`; and a **real export** cancelled mid-encode
publishes nothing, leaves no `*.partial.*`, and leaves a neighbouring user file
byte-identical — with no `process-runner-*` thread and no child process surviving.

**Regression named, not fixed here — introduced by TASK_14, not TASK_16.**
`scripts/long_project_check.py` now fails one check: "background work does not grow one
thread per clip or per track" measures 18 OS threads against the bound of 16, and names
the two extra as `import-worker-1`/`import-worker-2`. Proven by running the same script in
worktrees over two revisions with `PYTHONPATH` pointed at each (`/tmp/opencode/m16_verify/
long_pre14_{1,2}.log`, `long_at14_{1,2}.log`): at `6ae4e10` (before TASK_14) 16 OS threads,
**0** Python threads, exit 0, twice; at `ea87f54` (TASK_14) 18 with the two parked import
workers, exit 1, twice. The bound was calibrated when the import path spawned a thread per
file and none stayed; the bounded pool parks two per controller forever. The fix is the
stop/join (or idle-exit) contract that TASK_22 owns — **the bound has not been widened** to
make the check pass. Everything else in that script still passes (peak 1 render process,
peak 2 background children, cache and queue budgets, repaint latency).

**Left open, by name.** (1) `media/framegrab.py` (`tail_picture_extent` and its two
`-f rawvideo` reads), `media/frameindex.py`'s index probe and `media/capability.py` still
run their own `subprocess.run` children with no token: the exporter honours the token
*between* those calls, so a picture-tail decode already in flight is only bounded by its
own deadline (TASK_17). (2) `RenderRequest.stream_index_for` calls `resolve_tools()` per
stream, so `ffmpeg -encoders` runs once per stream — the background-children noise already
recorded; the peak stayed at 2 against a bound of 4. (3) A silent encode is bounded only
by a generous wall clock (20 s per output second); an idle-progress watchdog would need
runner support. (4) `docs/*` were not touched by the task, so this record and the
architecture note are the orchestrator's.

---

## TASK_17 — Still decodes, decoded-PTS probes and index reads are cancellable — DONE

**Single outcome:** `media/framegrab.py`, `media/frameindex.py`, `media/frameprobe.py`
(`cancel` pass-through only), the two render call sites that use them, the still and
source-step workers' active-token signalling, `tests/test_framegrab.py` (seam migration)
and `tests/test_picture_cancellation.py` (new, 17 tests). `media/process.py`,
`render/plan.py`, `render/cache.py`, `core/`, `project/`, `docs/*`, both referee files
untouched; **`SEMANTICS_VERSION` stays `"8"`**.

**Observation.** Every still decode, timing probe, packet-list read, decoded-window read
and tail read ran through `subprocess.run(capture_output=True)`: uncancellable, unbounded
(a whole film's `-show_packets` JSON or a rawvideo pipe kept in memory), and a superseded
viewer request or a worker stop could only wait out the deadline. The still and step
workers already dropped a superseded result by generation, but the child kept running.

**Change.** All of it is now `run_process`-owned. `cancel: threading.Event | None` threads
through `stream_timing`, `stream_position_of`, `source_frame_times`, `tail_picture_extent`,
`decoded_picture_times`, `declared_end`, `_picture_stream`, `_window_pictures`,
`_decode_picture`, `_source_picture_decode` and both public still entry points;
`FrameIndex` gains a `cancel` **and** `set_cancel`, because a cached index outlives the
request that built it, so the token must follow the question being asked now. New
`StillCancelled(StillError)`: it is re-raised before any path that turns `StillError` into
"not measured", a warning or a picture, so a stopped request never becomes a finding about
the media (the same class of bug TASK_16 removed in the render path). Capture is bounded
everywhere, each limit measured against real answers at `dd99cf2`
(`/tmp/opencode/m17/measure_head.log`): a raw still decode to **exactly
`width × height × 3`** of the already-validated geometry (9 216 B for 64×48, `Keep.STRICT`,
so an over-long answer is refused by name rather than truncated); window probe 8 MiB
(measured 19 998 B, 133 B/record); packet list 32 MiB (measured 50 B/record ≈ 670 000
records ≈ 7.5 h of picture); metadata 1 MiB (measured 1 041 B and 91 B); decode log 4 MiB
(measured at most 4 564 B). New honesty rule: **if the decode log reached its limit, the
decoded position is answered unknown** (`decoded_source_pts=None`, `grid_exact=False`)
rather than paired from a `showinfo` tap whose earliest lines were cut away. The workers
own an `_active` token set per request; a newer request or `stop()` sets it, and
`StillCancelled` delivers nothing — no picture and no failure message for what the user
caused themselves.

**A worker session died mid-task and that is recorded here.** Its last run left
`cancel=None,  # MUTATION-A` in two places in `framegrab.py` (the deliberate mutation
control it was running). I restored the file from its own
`/tmp/opencode/m17/framegrab.final.py` snapshot after checking that the **only** difference
was those two lines, confirmed zero mutation markers remained, and re-ran everything below
against the restored tree. Its logs are labelled by state: `new_run1.log` (17 passed,
clean) versus `mutation_a_nocancel.log` (**9 failed / 8 passed** with `cancel=cancel`
replaced by `cancel=None`) — the mutation control proves the new tests detect propagation,
not just presence.

**Picture behaviour did not move — proved value by value, not by green tests.** A capture
harness (`/tmp/opencode/m17/capture_picture.py`, a recorder with no expectations) was run
against a worktree at `dd99cf2` before any edit (framegrab md5-identical to that commit)
and again against the finished tree: **758 records each, 757 identical**; the single
differing line is the recorded module path
(`/tmp/opencode/m17/base-tree/src/...` vs `/home/p/.../src/...`). The records are decoded
picture identities (560), decoded PTSes, geometry, index answers (42), spans, tail answers,
packets, timing, declared ends, plan values and error texts over seven fixture kinds —
identity, offset, VFR, fine-timescale, B-frames, colour steps and whole-asset offset. The
recorder is deterministic: a second run at the same tree gave 758 records with **0**
differing. Independent arithmetic quoted rather than read from code: at `3/10 s` the
identity fixture's picture is frame 7 (`floor(0.3 × 25)`) and the first grid point at or
after it is `8/25`.

**Orchestrator's own runs** (`/tmp/opencode/m17_verify/`): new file **17 passed** three
times at 5.47 / 5.51 / 5.52 s; the focused set (cancellation, framegrab, frame index,
picture identity, viewer, preview GUI, render cancellation) **174 passed / 211 s**; picture
group **116 passed / 160 s** (unchanged); capability 42 / 53 s; render group **250 / 119 s**
(unchanged); GUI group 173 / 114 s; **full suite 1 021 passed / 0 failed / 0 skipped in
543.25 s** (exit 0); `ruff` clean; the independent pixel referee **18/18 cases identical /
identical / 0 with "no mismatch of any class"**; `ab_workflow_check.py` exit 0;
`desktop_checks/export_check.py` 134/134. `scripts/long_project_check.py` still exits 1 on
the one known TASK_14 thread-budget check (18 OS threads against 16) — same count as at
TASK_16, so this task neither caused nor fixed it.

**Independently re-measured** with a harness written outside the task's tests
(`/tmp/opencode/m17_verify/independent_picture.py`, **26 checks, 0 failures**): a hanging
still-decode child is cancelled in **0.266 s** and `os.kill(pid, 0)` says it is gone; 300 KB
of stderr with stdout idle drains in 0.286 s and, because that is *inside* the 4 MiB log
limit, the honest stamp survives (`decoded_source_pts = 9/25`, `grid_exact` true — the
correct answer, which is why my first expectation was wrong); a **5 MB** log is drained in
0.270 s, the picture is still 9 216 real bytes, and the position is `None` with
`grid_exact=False`; a child answering 4 MB of rawvideo for a 64×48 still is refused naming
"9216", not truncated; a cancelled index read raises `StillCancelled` in 0.264 s rather
than becoming `FrameIndexError` or `UNKNOWN`, and a token that is already set stops the
needed read in **0.0003 s** with `probes` unchanged; a question that needs no read is still
answered correctly with the token set (148/25 = 5.92, the first `k/25 ≥ 5.9`) — cancellation
stops reads, never proved answers; the same token stops a packet-list read; and a **real
export** cancelled while its probes run leaves `RenderCancelled`, no destination and no
`*.partial.*`, with no runner thread or child process surviving.

**Left open, by name.** (1) The capability preflight a still goes through is still
`media/capability.py`'s own `subprocess.run`, so a still's cancellation lands before that
preflight, not inside it (named in the entry point's own docstring; TASK_17b/17c territory).
(2) `thumbnails.py`, `waveform.py`, `extractor.py` and `diagnostics.py` remain unmigrated
(TASK_17b/17c). (3) `StillWorker._supersede()`/`SourceStepWorker._supersede()` read
`self._active` from the GUI thread while only the worker thread assigns it, so a supersede
racing a token assignment may miss that one decode; the controller's generation check still
decides what reaches the screen, so the worst case is one wasted decode, never a wrong
picture. (4) Worker threads still have no stop/join contract (TASK_22), which is also what
keeps `long_project_check.py`'s thread check red.

---

## TASK_17b — The thumbnail pass belongs to the runner — DONE

**Single outcome.** `media/thumbnails.py` (its own `Popen`/read/`_stop` loop replaced by
`media.process.run_process`), the thumbnail call site in `ui/decorations.py`,
`tests/test_media_thumbnails.py` (five new child regressions plus the existing
immediate-cancellation test moved onto the Event API) and one sentence of
`docs/architecture.md`. `media/process.py`, `media/waveform.py`, `media/extractor.py`,
`core/`, `render/`, the decoration cache and the rest of `ui/` untouched, no project
format change, FFmpeg command / caps / grid logic / result types unchanged.

**Observation.** `video_strip` owned its own child: it read only stdout, so a child that
wrote more than one pipe-full (65 536 bytes) of stderr while stdout was idle was never
drained, stayed blocked in `write`, and the cancel check between `stdout.read()` calls
was never reached. `_stop` did `terminate(); wait(timeout=2)` then `kill()` **with no
following `wait()`**, so a killed child survived as a zombie until the `Popen` object
happened to be collected, and stderr was then read in full with no byte bound.

**Change.** The runner owns the child. `cancel` is a `threading.Event` read before launch
and while waiting, independent of output, and the decoration worker now passes its
stopping Event instead of its bound `is_set` method; the `CancelCheck` callback type is
no longer imported here. stdout is `Keep.STRICT` at `MAX_BYTES`, so a strip past its size
budget is refused with the same message as before and half a JPEG payload is never drawn;
stderr keeps the tail at one measured pipe-full (`DEFAULT_CAPTURE_LIMIT`) with the dropped
count named in the message. The `MAX_FRAMES` guard and the SOI/EOI parsing keep their
meaning: complete pictures are parsed from the capture, the list is cut at `MAX_FRAMES`,
a partial payload at the end still sets `truncated`, and more pictures than the grid
asked for still answer `truncated=True`. `ProcessCancelled` → `Cancelled`, its own
answer and never a `ThumbnailError`; launch/timeout/other runner failures →
`ThumbnailError`; a non-zero exit with no usable frames still quotes FFmpeg's last line.
`_stop` and `_has_more` are deleted (nothing else used them).

**Checks** (`-p no:randomly`, offscreen, wrapped in `timeout 600`/`900`; one run each):

- the task's own command — `pytest -q tests/test_media_thumbnails.py
  tests/test_ui_decorations.py::test_thumbnails_arrive_from_the_background` —
  **17 passed / 0 failed / 0 skipped in 6.25 s**, exit 0: all ten measured colour, grid,
  size and bound tests unmodified in expectation, the background-delivery test with the
  new Event call site, the cancellation test adapted to the Event API, and five new
  regressions.
- wider decoration/runner set (`tests/test_media_thumbnails.py`,
  `tests/test_media_waveform.py`, `tests/test_ui_decorations.py`,
  `tests/test_ui_decoration_wiring.py`, `tests/test_process_runner.py`):
  **73 passed / 0 failed / 0 skipped in 19.15 s**; `tests/test_timeline.py
  tests/test_gui_smoke.py`: **12 passed in 0.85 s**.
- `ruff check` clean on the three changed Python files; `git diff` limited to them plus
  the two doc lines.

**Measured process state** (`/tmp/opencode/m17b/measure_children.py`, which drives the
test module's own fake and helpers and reads the kernel's direct-child list
`/proc/self/task/*/children`): flood-then-silent child **0 children → 1 during → 0
after**, its pid answers `ProcessLookupError`, `Cancelled` 0.002 s after the Event was
set and no `process-runner-*` thread survives; 8 whole JPEGs for a six-point grid →
`ThumbStrip(count=8, truncated=True)`, 0 children left, 0.022 s; 125 JPEGs → `count=120`
(`MAX_FRAMES`) with `truncated=True`, 0 left, 0.042 s; 70 × 100 KB (7 MB) →
`ThumbnailError("thumbnails exceeded 6291456 bytes…")`, child gone, 0 left, 0.047 s;
failing child → `ThumbnailError` quoting `FAKE-CHILD-FAILURE`, child gone, 0 left. The
flood regression cannot pass without draining: the fake writes its "ready" marker only
after 73 728 bytes of stderr, which a caller that leaves one pipe-full unread can never
let happen, and all its waits are bounded (20 s readiness, 1 s cancel, 30 s join), so the
old defect answers with a named failure instead of hanging.

**Left open, by name.** (1) `media/waveform.py` still owns its `Popen` with the same
kill-without-`wait` `_stop` (TASK_17b2). (2) A strip child is no longer interrupted at
`MAX_FRAMES` mid-decode: the cap is now applied to the captured answer while the run
itself is bounded by `MAX_BYTES` and the call's deadline — measured above (125 → 120,
child reaped). (3) `media/thumbnails.py` still stretches anamorphic material with its own
`scale=w:h`; that logged architecture defect is untouched here.

**Independent verification (coordinator, after the commit).** A second harness written
without reading `tests/test_media_thumbnails.py`
(`/tmp/opencode/m17c_verify/independent_thumbnails.py`, 10 checks, children counted from
`/proc` so the measurement starts no process of its own): **10/10 at `c4e0e4a`**. The
answer, not only the exit, was re-measured on a real synthetic clip (6 s, 25 fps): six
pictures at the hand-computed grid times 0…5, `end = 6`, `truncated=False`, six distinct
payloads, and a 0.4 s window yielding exactly one picture; a child that writes one JPEG,
then 196 608 bytes of stderr (three pipe-fulls) and sleeps for 120 s answers `Cancelled`
**0.07 s** after the Event with no strip, and is reaped 0.012 s later; an already-cancelled
request starts no child; a 130-picture child is cut to `count=120`, `truncated=True`, with
no child left; a 7 MB payload is refused naming `6291456`. The same harness on the
pre-task tree `e860494` answers **7/10**, and the three failures are exactly the reported
defect: an Event raises `TypeError` (the old API wanted a callable), the flood child is
still alive after 10 s, and an already-cancelled request **leaves a live child behind**
(pid recorded). An earlier variant of the same harness, driving the old callable API, did
not return at all within 500 s against a silent child.

---

## TASK_17b2 — The envelope pass belongs to the runner — DONE

**Single outcome.** `media/waveform.py` (its own `Popen`/line-read/`_stop` loop
replaced by `media.process.run_process`), the envelope call site in
`ui/decorations.py`, `tests/test_media_waveform.py` (both cancellation tests moved
onto the Event API, one fake-child in-flight regression, two capture-bound
regressions) and one paragraph of `docs/architecture.md`. `media/process.py`,
`media/thumbnails.py`, `media/extractor.py`, `core/`, `render/`, the decoration
cache and the rest of `ui/` untouched; no project format change; the FFmpeg argv,
filter chain, window/bucket/rate bounds and `Envelope` semantics unchanged.

**Observation.** `audio_envelope` owned its own child and read only stdout. A child
writing more than one pipe-full (65 536 B) of stderr stayed blocked in `write`
while the caller blocked on stdout, so the `cancel()` test between stdout reads
was never reached; `_stop` did `terminate(); wait(timeout=2)` then `kill()` **with
no following `wait()`**, leaving the child as a zombie until the `Popen` object
happened to be collected; stderr was then read in full with no byte bound. A
stronger case than the reported one: a child that neither exits nor prints to
stdout never reached `wait(timeout=10)` at all — the `for line in process.stdout`
loop blocks forever, so the old timeout could not fire and `kill()` was never
reached either.

**Change.** The runner owns the child. `cancel` is a `threading.Event` read before
launch and while waiting, independent of output; the decoration worker now passes
its stopping Event instead of its bound `is_set`, and the `CancelCheck` callback
type is gone (nothing else used it). stdout is `Keep.STRICT` at a new
`METADATA_LIMIT = 512 << 10`: measured on this very filter chain, one `frame:` line
is at most 37 B and one `Peak_level` line 43 B, so 80 B per bucket and the largest
legal answer is `1200 × 80 B = 96 000 B` — over five times headroom, so a legal
measurement is never cut short. Nothing is parsed until the child has exited 0;
`_measurement` is the only reader and caps both the frame and peak lists at
`MAX_BUCKETS`. stderr keeps the tail at one measured pipe-full with the dropped
byte count named in the message. `ProcessCancelled` → `Cancelled`, its own answer
and never a `WaveformError`; overflow names the byte budget; launch/timeout/other
runner failures → `WaveformError`; a non-zero exit still quotes FFmpeg's last line.
`_stop` is deleted.

**Checks** (`-p no:randomly`, offscreen, wrapped in `timeout 900`; one run each):

- the task's own command — `pytest -q tests/test_media_waveform.py
  tests/test_ui_decorations.py::test_a_waveform_arrives_from_the_background` —
  **18 passed / 0 failed / 0 skipped in 4.85 s**, exit 0: the twelve measured
  stream, silence/peak, bucket, duration and bound tests unmodified in
  expectation, both cancellation tests on the Event API, the background-delivery
  test with the new Event call site, and three fake-child regressions.
- `ruff check` clean on the three changed Python files; `git diff` limited to them
  plus the two doc paragraphs.

**Independent verification (coordinator, own harness).**
`/tmp/opencode/m17b2_verify/independent_waveform.py`, 14 checks, written without
reading the task's test file, its expectations taken from the tool rather than the
code: peaks must equal FFmpeg's own `Peak_level` converted to linear (this build
reports `-18.063656 dB` for a full-scale s16 sine, so the old "0 dBFS" assumption
in this harness was wrong, not the code), the `volume=0.1` stream must measure
exactly the dB gap FFmpeg prints, and a 1 s window must keep FFmpeg's own bucket
count (26) and `duration = min(window, last_pts + bucket)`. Children counted from
`/proc`, so the measurement starts nothing. **14/14 here, 11/14 on the pre-task
tree `0a39832`**, and the three baseline failures are exactly the defect: an Event
raises `TypeError` (the old API wanted a callable), the flood-then-silent child is
**still alive after 10 s**, and an already-cancelled request **leaves a live child
behind** (pid recorded). After: `Cancelled` **0.06 s** after the Event with no
envelope, child reaped **0.013 s** later, a 6 000-bucket answer refused naming the
bucket bound, a late first timestamp refused rather than misplaced, and a
well-behaved child still yielding 20 buckets at the printed peak (0.7071 for
-3.0103 dB, measured against the harness's own conversion).

**Process note, recorded because it matters.** Three implementation sessions were
dispatched for this task before any of them had ended, and all three wrote into
this working tree at once: one stopped at `OSError: [Errno 28] No space left on
device` while generating 11 MB fixtures, and two reported commit hashes (`d712a7e`,
`259a313`) that were never created here — `git cat-file -t` answers "Not a valid
object name" for both and `HEAD` stayed at `0a39832` throughout. They also observed
each other's writes in the same files. The tree was left half-migrated and one
test module had an orphaned fake-child branch. The coordinator stopped all three,
repaired the test module, removed an unused bound constant, re-ran the acceptance
and its own harness, wrote this record and made the commit. Consequence for later
tasks: one implementation session at a time per tree, and a reported hash is only
evidence once `git log` in the receiving tree shows it.

**Left open, by name.** (1) `media/extractor.py`, `media/capability.py` and
`diagnostics.py` still own their `subprocess` calls (TASK_17c, TASK_23). (2) The
decoration worker's stop/join contract is unchanged: its Event now reaches the
runner, but nothing joins the worker — TASK_22. (3) A `MAX_BUCKETS` overflow cannot
be produced through real media, because the request-size pre-check rejects such a
request first; the guard is therefore tested through a fake child only.

---

## TASK_17c — Source-window extraction belongs to the runner — DONE

**Single outcome.** `media/extractor.py` (its `subprocess.run(capture_output=True)`
replaced by `media.process.run_process`, plus one unique owned output path per request
and removal of that request's own partial file), `tests/test_extractor.py` (four new
fake-child / output-ownership tests; the three existing extraction tests unmodified)
and one sentence of `docs/architecture.md`. `media/process.py`, the other media
modules, `ui/viewer.py` (its call stays synchronous), the preview caches and every
preview file the viewer already made are untouched; `StreamPreview`'s fields,
`covers()`, the `-map 0:<index>` selection, the `-ss`/`-t` interval arguments, both
codec chains and the 60 s `MAX_WINDOW_SECONDS` cap are unchanged.

**Observation.** `extract_stream_window` wrote a **name fixed for the whole
directory** — `stream_<index>_preview.mka` / `.mp4` — with ffmpeg's `-y`, so two
requests for one stream shared one file and either one overwrote whatever was already
there, including a file that was never its own. The child ran under
`subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)`: no cancellation
at all and no byte bound on either pipe. A cancelled or failed pass left its partial
output in the caller's directory, and FFmpeg's answer was discarded — every failure
path was a bare `return None` with nothing recorded.

**Change.** The runner owns the child. `cancel` is a `threading.Event` read before
launch and while waiting, independent of output, and `ProcessCancelled` becomes the new
`StreamPreviewCancelled` — its own outcome for TASK_19 to catch, never a `None` that
would read as "FFmpeg cannot preview this stream". The output path is claimed by
`tempfile.mkstemp` (prefix `stream_<index>_`, container suffix last because that is how
ffmpeg chooses the muxer) before the child starts, so it cannot land on an existing file
and `-y` only ever meets the empty file this call just made. Capture reflects where the
answer actually is: the preview is the file on disk, not a pipe payload, so
`stdout_limit=0` — drained, so a printing child can never block on it, and nothing of it
kept — while the log keeps its tail at one measured pipe-full
(`DIAGNOSTIC_LIMIT = DEFAULT_CAPTURE_LIMIT`), as in `thumbnails.py` and `waveform.py`.
Ordinary failure still answers `None`, and now records why: a warning on
`video_editor.media.extractor` carrying FFmpeg's bounded last 300 characters and how
many bytes of its log were dropped (`_stderr_note`, the same note `waveform.py` builds,
built from the capture a result, a timeout and a launch failure all carry).
`_discard` removes only the path this call created — on cancellation, on a
launch/timeout/runner failure and on a non-zero exit or missing file — and never the
caller's directory.

**Checks** (`-p no:randomly`, offscreen, wrapped in `timeout 600`; one run):

- the task's own command — `pytest -q tests/test_extractor.py` — **7 passed / 0 failed /
  0 skipped in 2.61 s**, exit 0: the audio-only, video-window-offset and missing-source
  tests unmodified in expectation, plus cancellation-and-reap of a flooding silent
  child, ordinary failure leaving nothing and recording the reason, a pre-existing file
  in the caller's directory surviving with its bytes, and two requests for one stream
  owning distinct output paths.
- `ruff check` clean on the two changed Python files; `git status` limited to them plus
  the doc lines.

**Measured process state** (`/tmp/opencode/m17c/measure_children.py`, which drives the
test module's own fake and helpers and reads the kernel's direct-child list
`/proc/self/task/*/children`): the fake child writes 50 bytes at the output path it was
given, then **73 755 B** of stderr (past one pipe-full of 65 536 B), then sleeps for
60 s. **0 children before → 1 during (its pid present) → 0 after**, `os.kill(pid, 0)`
answers `ProcessLookupError`, the call answers `StreamPreviewCancelled` **0.012 s** after
the Event was set (against the test's 1 s bound, ~40x the measured worst honest path for
a child that obeys `SIGTERM`), that request's partial file is gone, the sibling file in
the same directory is byte-identical, no `process-runner-*` thread survives and exactly
one child was started. The flood regression cannot pass without draining: the fake
writes its "ready" marker only after its whole stderr flood, which a caller that leaves
one pipe-full unread can never let happen, and every wait is bounded (20 s readiness,
30 s join, 1 s cancel), so the old defect answers with a named failure instead of
hanging the suite.

**Left open, by name.** (1) `ui/viewer.py` still calls `extract_stream_window`
synchronously on the GUI thread, sized to the whole stream when its end is known, and
nothing catches `StreamPreviewCancelled` yet: the Event, the worker and the cancellation
are TASK_19. (2) These previews have no retention policy: with one unique name per
request, a caller-supplied `out_dir` now accumulates one file per extraction instead of
reusing one name per stream, and the per-call `tempfile.mkdtemp` directory used when
`out_dir` is `None` is still never pruned. Defining that policy is out of this task's
stated boundary (no new preview policy, no cleanup of existing viewer files). (3)
`media/capability.py` and `diagnostics.py` still own their `subprocess.run` calls
(TASK_23).

---

## TASK_18 — A cancelled relink probe is its own outcome — DONE

**Single outcome.** `media/relink.py` (`probe_replacement` now takes an optional
cancellation `threading.Event` and hands it to `probe_file`; new `RelinkCancelled`, a
`RelinkError` subclass) and `tests/test_project_relink.py` (one adapter test).
`media/ffprobe.py`, `media/process.py`, `media/extractor.py`, the importer, `ui/`,
`core/`, `render/` and `project/` are untouched; `relink_asset`'s validation, the
`RelinkPlan` shape, stream addressing and `RelinkAssetCommand` are unchanged.

**Observation.** `probe_replacement(path)` called `probe_file(path)` with no token, so a
relink probe could not be stopped at all — an `ffprobe` child started for a relink runs
to its own `PROBE_TIMEOUT_SECONDS = 120` deadline. And when a probe *did* answer as
cancelled, the adapter returned an ordinary carrier `Asset` with `metadata=None` and
`probe_error="cancelled"`, exactly the shape of an unreadable file: `validate_replacement`
then turns it into "…could not be probed (cancelled); nothing can be verified about it",
a refusal **of the file**, indistinguishable from "this encode cannot serve these clips".
A late completion arriving in a later session would therefore read as a validation
refusal, and the caller cannot tell the user "the file is unreadable" from "you stopped
asking".

**Change.** `probe_replacement(path, *, cancel=None)` passes the Event straight to
`probe_file`, which already owns the cancellable child. Cancellation is now its own
outcome: `RelinkCancelled` is raised when the probe answered with
`ffprobe.CANCELLED_MESSAGE` (the one string meaning "this probe was cancelled"), or when
the token is set and the probe brought back no metadata — so a stopped request returns
**no asset**, and `relink_asset` builds no plan from it. An ordinary probe failure keeps
today's answer exactly (a carrier asset carrying `probe_error`, which validation then
refuses in its own words), because "cannot read this file" and "the user stopped asking"
are different things for a caller to report. Existing synchronous callers are unchanged:
`cancel` defaults to `None`, which is what `probe_file` already treats as no token, and a
caller that passes `replacement=` explicitly never reaches this function.

**Checks** (`-p no:randomly`, offscreen, wrapped in `timeout 600`; one run):

- the task's own command — `pytest -q tests/test_project_relink.py` — **11 passed /
  0 failed / 0 skipped in 0.26 s**, exit 0: the ten existing validation, rejection and
  undo tests unmodified in expectation, plus one adapter test that installs a fake
  `probe_file` as `media.relink` sees it, records the object it is handed (identical to
  the caller's Event, `is_set` present, and its state read at call time: unset on the
  first call, set on the stopped one) and asserts `RelinkCancelled` for both cancellation
  paths with no asset and no `RelinkPlan` returned, that the exception is still a
  `RelinkError` so existing callers catch it, that its message is not dressed as a
  validation refusal, and that an ordinary bad-file probe still yields a carrier whose
  `probe_error` validation refuses as plain `RelinkError`, not as `RelinkCancelled`. No
  subprocess-level test: probe cancellation is covered by the runner/probe tests.
- `ruff check` clean on the two changed Python files; `git status` limited to them plus
  this record.

**Left open, by name.** (1) `ui/main_window.py::_probe_asset` (line 840) still probes
synchronously on the GUI thread with no token, and nothing catches `RelinkCancelled` yet
— the Event, the worker and the message are TASK_18b. (2) `relink_asset` takes no token
itself; TASK_18b decides whether it forwards one or probes first and passes
`replacement=`.

---

## TASK_18b — A relink is probed off the window thread and cannot land in a stale session — DONE

**Single outcome.** `ui/relink_worker.py` (new: the `RelinkJob` snapshot, a
`RelinkWorker` that probes and validates, a `RelinkProbeThread`, and a
`RelinkController` that runs one request at a time for its window), the relink path
of `ui/main_window.py`, `tests/test_relink_async.py` (new, 5 tests), and the
terminal-outcome awaits at the existing relink call sites in
`tests/test_project_save_gui.py`, `tests/test_ui_document_edits.py`,
`tests/test_ui_decoration_wiring.py`, `tests/test_ui_source_safety.py` and
`scripts/desktop_checks/export_check.py`. `media/relink.py`, `media/ffprobe.py`,
`media/process.py`, `media/availability.py`, `core/`, `project/`, `render/`,
`ui/media_bin.py` and every other controller are untouched: relink validation, the
`RelinkPlan` shape, `RelinkDocumentCommand`, the availability policy and the refusal
wording for an incompatible replacement are exactly as before, and no general task
framework was added. `MainWindow._probe_asset` is gone — the GUI thread no longer
probes at all.

**Observation (the defect, confirmed by reading `0da2c07`).** `_relink_asset_to`
probed, validated and applied in one synchronous call: `_probe_asset` →
`probe_replacement(path)` **on the GUI thread**, so choosing a replacement froze the
window for the whole `ffprobe` run, and nothing that happened during it — New, Open,
a close, a timeline edit, the file being rewritten — could be noticed before the
answer had already been applied. TASK_18's cancellation token existed but no caller
handed one over, so `RelinkCancelled` had no path to be an outcome at all.

**Change.** The file chooser submits a **request**. Captured at submission: the bin's
**session epoch** that asked (TASK_15's, read not re-invented), the whole
`EditorDocument` the plan is validated against, the asset record from that document,
the chosen path, the sharing note, and a per-request `threading.Event`
(`_RelinkRequest` on the window, `RelinkJob` for the worker). `RelinkWorker.run`
does `probe_replacement(new_path, cancel=token)` then
`relink_asset(..., replacement=candidate)` on a `RelinkProbeThread` — the
`RenderThread` shape (a `QThread` subclass running in `run()`), so there is no event
loop on the worker, it touches no widget, and it needs no GUI callback to finish.
Applying is GUI-thread only: `_on_relink_finished` drops a completion whose request
is no longer registered **or** whose epoch is not the live one (outcome
`discarded`, no prompt, no status), refuses one whose captured document is no longer
the one on screen — conservative retry, outcome `refused` — refuses one whose
replacement no longer matches its probed identity, using the existing
`check(new_path, Identity(plan.asset.size_bytes, plan.asset.mtime_ns), name)`, and
only then runs the existing `RelinkDocumentCommand` and the existing refresh and
refusal tail. A `RelinkCancelled` from the worker is its own completion: one status
line, no prompt, and no wording that reads as a judgement about the file.
`_apply_fresh_session` (New, Open, restore) and `_shutdown_preview` (close) clear
the registration and set that request's token; close also reaps the thread, so no
probe thread outlives the window. One request per window: a second choice while one
is probing is refused in the status bar and **takes no submission identity**, so it
cannot become "the last request" a driver awaits (see the defect below). The
contract pair is `_relink_asset_to`
returning **accepted** plus `_await_relink_outcome()` returning
`applied`/`refused`/`cancelled`/`discarded`; that helper exists for tests and the
desktop driver, pumps the window's own loop with the bounded `time.sleep(0.005)`
shape `RenderController.wait_finished` and `StillController.wait_idle` already use,
and contains no nested `QEventLoop`.

**Determinism** (`tests/test_relink_async.py`, following
`tests/test_import_session_isolation.py`): the seam is the one name the worker
calls — `relink_worker.probe_replacement` — replaced by a `GatedProbe` that still
runs the **real** probe on real generated media and produces a real `RelinkPlan`,
wrapped in four `threading.Event`s (`entered`, `gate`, `probed`, `hold`). A test
releases one gate and waits on the next handshake, so the order of events is written
in the test rather than inferred from a schedule: **there is no `time.sleep` in that
file and no assertion depends on a duration** — every `wait(60)` returns the instant
the other side reaches the point, and the pump-turn cap is a hang guard, never an
expectation. The heartbeat test pumps the loop until a 5 ms `QTimer` has ticked
**4** times with the gate still shut and asserts the request is still registered
with no outcome — the run was green, so 4 ticks were delivered while the probe was
pending, and the loop stopped at its 4-tick condition rather than at the cap; it
also asserts the token the probe received *is* the window's request token. The
session test lets one probe genuinely succeed, then calls `_new_project()` (epoch
+1, token set) and only then releases the answer: a **success** is discarded, and
the new session's document, `can_undo`/`can_redo`, dirty mark and empty asset
tuple compare equal to what New left behind, with no prompt. The stale-document
test moves the clip between submission and completion and asserts the retry
refusal, the original path still recorded, and the move as the only transaction in
history. The changed-file test rewrites the replacement after `probed` and asserts
the identity refusal with nothing applied. The stopped-probe test asserts zero
prompts and a status line that does not say "refused".

**Defect found while verifying, then fixed (the 6th test).** The first independent
driver submitted a relink, then tried a second choice while the first was still
probing — the documented busy refusal. The running request then **never settled**:
20 000 loop turns and no outcome, while the asset itself had in fact been
repointed. Cause: the busy path ran after `self._relink_submission += 1`, so a
request that never started became "the last submission", and
`_record_relink_outcome` ignores every other id — the running request's real answer
was recorded under an id nobody was waiting for. The busy refusal now happens
*before* an identity is taken, so it leaves the running request as the one
`_await_relink_outcome` watches. Before the fix the same driver printed
`NEVER SETTLED for the running request` with `outcome=(2, 'refused')`; after it,
`settled after 3635 turns: (1, 'applied')` and the outcome is `applied`. The
regression `test_a_declined_second_choice_does_not_hide_the_running_request` pins
all of it: the second choice is declined, the running request is still registered,
`_relink_outcome` is still `None`, the answer then lands as `applied`, and undoing
once returns the original path with nothing left to undo — so the declined choice
also entered no history.

**Checks** (`-p no:randomly`, offscreen, wrapped in `timeout 900`):

- the task's own command — `pytest -q tests/test_relink_async.py
  tests/test_project_save_gui.py tests/test_ui_document_edits.py
  tests/test_ui_decoration_wiring.py tests/test_ui_source_safety.py -k 'relink or
  incompatible_replacement or saving_after_history_navigation'` — **14 passed /
  0 failed / 0 skipped, 52 deselected, 15.63 s, exit 0**: the 6 new checks plus the 8
  existing real-fixture relink, incompatible-replacement refusal, whole-document
  undo and decoration-invalidation checks, each now awaiting the terminal outcome
  rather than reading "the request was accepted" as "the relink happened". The first
  run of this same command, before the regression below existed, was **13 passed in
  15.32 s**; the only difference is the added test.
- `ruff check` clean (exit 0) on the seven changed/new Python files.
- **Coordinator verification, independent of this file** (its own driver,
  `/tmp/opencode/m18b_verify/independent_relink_window.py`: 7 scenarios, its own
  counters, real `ffprobe` through the same `probe_replacement` seam): **7 passed in
  4.65 s**, measuring while a probe was pending a **4-tick 2 ms heartbeat in 239
  loop turns**; a success delivered after `_apply_fresh_session` answered
  `discarded` with **0** prompts and the new session's document untouched; a clip
  added while probing answered `refused` with **1** prompt naming the change; a
  replacement appended to after `probed` answered `refused` with the original path
  still recorded; a set token answered `cancelled` with **0** prompts. A separate
  driver (`twice_in_a_row.py`) measured that the controller is released the moment a
  completion lands (0 loop turns) and a second relink then applies, with no relink
  thread left alive at teardown.
- Not run: the desktop harness (see Left open). No real film was used anywhere.

**Left open, by name.** (1) Worker stop/join generalisation is TASK_22's: this
thread is per-request and reaped on window close, but there is no "Cancel relink"
affordance, so the token is set only by New/Open/close and the live-request
`cancelled` branch is reached today through the worker's own pre-flight check and
`probe_replacement`; the user-facing cancel and the parked-thread budget belong with
TASK_22. (2) The desktop harness was **not run** (the task defers it to a
checkpoint): `scripts/desktop_checks/export_check.py` was only adapted to the new
contract and lint-checked. (3) `ui/viewer.py` still builds a stream preview with a
synchronous `extract_stream_window` on the GUI thread — unchanged, and still
TASK_19's.

---

## TASK_19 — The selected-stream preview is extracted off the window thread — DONE

**Single outcome.** `ui/preview_worker.py` (new: the `StreamPreviewJob` snapshot, a
`StreamPreviewWorker` that extracts, a `StreamPreviewThread`, and a
`StreamPreviewController` that runs one pass at a time for its viewer with one waiting
slot), `ui/viewer.py` (the `SourceViewer` now submits a request, applies it on the GUI
thread, and owns at most one preview file), the two invalidation hooks in
`ui/main_window.py` (`_apply_fresh_session`, `_shutdown_preview`),
`tests/test_source_preview_async.py` (new, 8 tests), one item of `docs/architecture.md`
and the outstanding-checks bullet that named this scan. `media/extractor.py`,
`media/process.py`, `media/ffprobe.py`, `media/availability.py`, `fs/identity.py`,
`core/`, `render/`, `project/` and `OutputViewer`'s composition-preview and still
scheduling are untouched: `StreamPreview`'s fields, the `-map 0:<index>` addressing, the
`-ss`/`-t` interval (still the whole stream when its end is known, still capped by
`MAX_WINDOW_SECONDS`), both codec chains, the provenance wording, the failure wording and
the player transport are exactly as before, and no general worker framework was added.

**Observation.** `_make_stream_preview` (viewer.py:209 at `3a8a35a`) called
`extract_stream_window(...)` **on the GUI thread** (viewer.py:217) with the whole stream
as its interval: the button froze the window for the length of the FFmpeg pass, and
nothing during it — a stream switch, whole-file playback, New, a close — could be noticed
before the file had already been written and put into the player, with nothing catching
`StreamPreviewCancelled` at all (TASK_17c's finding). Ownership was worse: `set_source`
(149) and `_play_whole_file` (196) only set `self.preview = None`, leaving the file the
player was showing on disk, and `stop()` (306) stopped the player while the extraction
stayed in flight.

**Change.** The button submits a **request**. Captured at submission: the asset id, the
path, the identity `check_asset` records (`recorded_identity`), the stream index and kind,
the interval exactly as the synchronous call computed it, a request **generation** and the
request's own `threading.Event` (`StreamPreviewJob`). `StreamPreviewWorker.run` makes the
`extract_stream_window(path, stream_index, kind=…, start=…, duration=…, cancel=token)`
call on a `StreamPreviewThread` — the `RenderThread`/`RelinkProbeThread` shape, so no
event loop on the worker, no widget, no GUI callback — and answers `finished`/`failed`/
`cancelled` tagged with its generation. At most one pass runs per viewer: a request
arriving while one runs takes the controller's **waiting slot** and stops the pass in
flight, and starts only once that thread has ended, so two FFmpeg passes for one viewer
never compete and only the newest request can be answered. Applying is GUI-thread only:
`_on_preview_finished` drops an answer whose generation is not the newest, whose asset id
or stream is no longer on screen, or whose source file no longer matches the identity
captured (`check(request.path, request.identity, name)`, refused in
`_source_is_usable`'s existing words), and only then touches the player. Ownership is
explicit: `_release_player_preview` stops the player, clears its source and only then
removes the preview it was showing; `_attach_preview` releases the older preview before a
newer one lands; `_discard_answer` removes an obsolete answer's own output and refuses to
remove the path the viewer is currently showing. `set_source`, `_play_whole_file`, `stop`,
`_apply_fresh_session` (New/Open/restore) and `_shutdown_preview` (close) drop the request
and set its token, and close also reaps the thread so no extraction outlives the window.
`StreamPreviewCancelled` is its own outcome: a stopped pass says nothing about the file
and never uses the "FFmpeg could not extract" report, the separation TASK_18b set for
`RelinkCancelled`.

**Determinism** (`tests/test_source_preview_async.py`, following
`tests/test_relink_async.py` and `tests/test_import_session_isolation.py`): the seam is
the one name this path uses to reach FFmpeg — `preview_worker.extract_stream_window` —
replaced by a `GatedExtraction` with `entered`/`gate`/`done` Events around it. It runs the
**real** extractor on real generated media (real `ffmpeg`, real `mkstemp`-claimed output,
real `StreamPreview`) for the heartbeat check, and fabricates a real file at the same
exclusively-created name plus a real `StreamPreview` record where the check is about
*files* rather than codecs; `answer="none"` is the ordinary failure. **No test in that
file depends on a duration and there is no `time.sleep` in it** — every `wait(60)` returns
the instant the other side reaches the point, and the 20 000-turn pump cap is a hang
guard, never an expectation. The heartbeat test measured **4 ticks of a 5 ms `QTimer` in
569 `processEvents()` turns** while the real extraction was still inside it (measured by
the acceptance run itself and written through the file's measurement knob so the number is
quoted without running the check twice); during those turns the player's source and
`viewer.preview` had not moved. The ownership checks assert file existence: a stream
switch removes the discarded answer's owned file, the player is observed on every loop
turn never to have pointed at it, and the follow-up request's file survives; whole-file
playback removes the late answer's file *and* the preview it replaced and leaves
`_current_window_start()` at 0; `stop()` removes the pending request's file and keeps the
one the player was showing; a failure leaves the existing sentence, the previous source
and the previous window and creates no output at all; a second successful preview removes
the first one's file; New mid-extraction sets that request's token, discards its success,
removes its file, keeps the file the player is showing, and leaves the new session's
document, dirty mark and history untouched; and a source file re-encoded between
submission and completion is refused in `check`'s own words and never reaches the player.

**Checks** (`-p no:randomly`, offscreen, wrapped in `timeout 900`, output captured to a
file and the exit status echoed separately):

- the task's own command — `pytest -q tests/test_source_preview_async.py
  tests/test_extractor.py tests/test_viewer.py` — **22 passed / 0 failed / 0 skipped in
  9.94 s, `EXIT=0`**: the 8 new checks, the 7 real-media stream-selection, interval and
  output-ownership checks of `tests/test_extractor.py`, and the 7 viewer checks of
  `tests/test_viewer.py`. Neither existing file was edited: their contracts (stream
  addressing, interval correctness, the existing viewer controls and provenance) did not
  change, and no call site needed adapting.
- `ruff check` clean (exit 0) on the four changed or new Python files
  (`ui/preview_worker.py`, `ui/viewer.py`, `ui/main_window.py`,
  `tests/test_source_preview_async.py`).
- The **first** run of that command was 1 failed / 21 passed: the stop check drove the
  viewer's Stop *button*, which is created disabled and never enabled, so the click did
  nothing. The check now calls `viewer.stop()` — the method the viewer-mode switch and
  window shutdown actually call — and the dead button is recorded below rather than
  enabled by this task. The run quoted above is the green one that followed.
- Not run: the full suite, the desktop harness, any real film.
- **Coordinator verification, independent of this file** (its own driver,
  `/tmp/opencode/m19_verify/independent_preview.py`: 10 scenarios, 22 checks, its own
  counters, real `ffmpeg` through whichever `ui` module currently holds the extractor
  name, and file existence judged at the extractor's own `ve_preview_*` paths).
  Measured **12/22 at `3a8a35a`** (exit 1) and **22/22 at `ce6c17b`** (exit 0, 6.72 s).
  The failures it found before the change were exactly the assigned ones: the
  extractor ran on the GUI thread with `answered=True` the instant the click returned
  and the preview already attached and announced before the loop was pumped; three
  clicks while busy started **3** FFmpeg passes; and a superseded, a cancelled and a
  session-replaced request each left their owned file on disk, one of them still held
  as the new session's `viewer.preview`. After the change it measures: no extraction on
  the GUI thread, 4 heartbeat ticks in 209 loop turns with `preview is None` and no
  status emitted, three clicks → **2** passes with the newest (audio) request's file
  attached, obsolete owned files gone while the player is never pointed at them, the
  file the player is showing surviving every discard path, and no
  `stream-preview`/`relink-probe` thread alive after completion. Two of its checks
  first failed for the harness's own reasons — waiting on the seam rather than on the
  queued completion, and patching `ui.viewer` for a call that had moved — and were
  corrected before the number above was taken.
- The coordinator also confirmed both deferred findings are **pre-existing**, not
  introduced here: the same disabled `stop_button` and the same
  `errorChanged.connect(self._on_error)` with a one-parameter handler exist at
  `3a8a35a:src/video_editor/ui/viewer.py:105-106,120,285`. Direct introspection in this
  build reports `errorChanged` with `parameterCount() == 0` while `errorOccurred` has
  **2** (`error`, `string`) — the signal that actually carries a backend error.

**Deferred findings, recorded not fixed** (both pre-existing in `ui/viewer.py`, surfaced
by the new tests): (1) `stop_button` is disabled at viewer.py:115-116 and
`_update_buttons` never enables it, so the Stop control is dead in the interface and
`SourceViewer.stop()` is reachable today only through the viewer-mode switch and window
shutdown. (2) This PySide6 build declares `QMediaPlayer.errorChanged` with **no
parameter** (`QMediaPlayer().metaObject()` prints `errorChanged()`), so the connection at
viewer.py:130 to `_on_error(self, error)` raises
`TypeError: SourceViewer._on_error() missing 1 required positional argument: 'error'` on
every backend error — twice in the acceptance run's captured stderr — and the viewer's
"Playback backend cannot play …" message never reaches the user.

**Left open, by name.** (1) Worker stop/join generalisation is still TASK_22–22c: this
thread is per-request and reaped on window close, but there is no "Cancel preview"
affordance, so the token is set only by a switch, whole-file playback, stop, New/Open and
close, and the parked-thread budget is untouched. (2) Preview-directory retention is still
undefined: each pass still gets its own `tempfile.mkdtemp` (`out_dir=None`), so removing
an obsolete **file** leaves an empty `ve_preview_*` directory behind, and a
caller-supplied `out_dir` accumulates one name per request; a retention/pruning policy for
these was outside this task's stated boundary. (3) These offscreen checks do **not**
demonstrate perceptual playback quality — nobody has watched or listened to a stream
preview on real hardware, and the fabricated files the ownership checks use are not
playable media at all.

---

## TASK_19b — Reject an incomplete thumbnail decode — DONE

**Single outcome.** `media/thumbnails.py` (one decision in `video_strip` plus its
module docstring) and `tests/test_media_thumbnails.py` (one new child regression, one
new behaviour of the module's own `FakeFFmpeg`, one accessor on that fake to report the
frames it wrote). `media/process.py`, `media/waveform.py`, `ui/decorations.py`, the
FFmpeg command, the caps, the grid logic, `ThumbStrip` and every other failure and
cancellation path in this module are untouched; `docs/architecture.md` and README say
nothing about a partial strip, so neither needed a change.

**Observation.** `video_strip` raised for a non-zero exit only `if ... and not frames`,
so a decode that wrote whole JPEGs and then failed answered a `ThumbStrip` **as success**
— a picture list that stops short inside the clip, which is exactly what this module's
own docstring promises never to hand the timeline. (`media/waveform.py:272` already
refuses on any non-zero exit; the thumbnail pass was the outlier left by TASK_17b, whose
report worded the rule as "a non-zero exit with no usable frames".)

**Change.** `if proc.returncode != 0:` — one unsuccessful pass, one answer: the existing
`ThumbnailError` naming the stream and quoting FFmpeg's last bounded stderr line, with
the frames that did arrive dropped rather than returned. Cancellation stays its own
outcome (`ProcessCancelled` → `Cancelled`, before launch and while waiting), the
`MAX_BYTES` strict-capture refusal keeps its own message, the "no pictures were decoded"
report still covers an exit-0 pass that produced nothing, and parsing, the `MAX_FRAMES`
cut, `truncated` and the SOI→EOI frame order are unchanged.

**Checks** (the task's own command only, offscreen, one red run to demonstrate the
defect and one green run after the fix):

- before the fix: `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q
  tests/test_media_thumbnails.py` → **1 failed / 16 passed / 0 skipped in 5.84 s,
  exit 1**, the failure being `test_unsuccessful_exit_with_whole_frames_is_a_failure_not_a_short_strip`
  with `Failed: DID NOT RAISE ThumbnailError` — the five whole frames came back as a
  strip, which is the defect.
- after the fix: the same command → **17 passed / 0 failed / 0 skipped in 5.64 s,
  exit 0**.
- `ruff check src/video_editor/media/thumbnails.py tests/test_media_thumbnails.py` →
  `All checks passed!`, exit 0.
- Not run: the full suite, any other test file, the desktop harness, any real film.

**Acceptance → evidence.** (1) *Fake runner returns at least one valid frame and a
non-zero exit; assert the documented failure outcome, no partial strip* —
`tests/test_media_thumbnails.py::test_unsuccessful_exit_with_whole_frames_is_a_failure_not_a_short_strip`:
the child writes 5 whole SOI/EOI payloads (proved by its own `ffmpeg.frames` report, so
the test cannot pass on an empty payload), exits 1 and writes `FAKE-DECODE-STOPPED`; the
call must raise `ThumbnailError`, must not be a `Cancelled`, and the message must carry
both FFmpeg's own last line and the stream it failed on. `pytest.raises` is the
broken/corrected discriminator: at the old line the call returned a strip instead.
(2) *Existing successful and cancelled decode tests still pass* — unchanged and green in
the 17: the real-media checks `test_a_strip_shows_the_pictures_at_their_asset_local_times`
(colour order per grid point), `test_a_strip_that_starts_inside_the_stream_starts_there`,
`test_the_grid_follows_the_zoom_not_the_frame_rate`, `test_thumbnails_stay_small_whatever_the_request`,
`test_every_frame_is_a_real_picture`; the successful hand-written-child checks
`test_a_strip_past_its_grid_reports_itself_truncated` (8 frames, in order, `truncated`),
`test_the_frame_cap_still_cuts_the_strip_and_reaps_the_child`,
`test_a_strip_past_its_byte_budget_is_refused_by_name`; and the cancellation checks
`test_cancelling_the_extraction_immediately_never_starts_a_child` and
`test_a_flooding_then_silent_child_is_cancelled_and_reaped` (`Cancelled`, never a
`ThumbnailError`, child reaped, no drain thread left).

**Deferred findings, recorded not fixed:** none new. Nothing outside this decision was
touched or measured, and the one nearby asymmetry noticed while reading
(`media/waveform.py` already had the corrected rule) is the model this task matched, not
a defect.

DONE

---

## TASK_19c — Make the visible Source Viewer Stop button work — DONE

**Single outcome.** `src/video_editor/ui/viewer.py` (the `SourceViewer` Stop control:
when it is offered, what its click runs, and putting it back when the operation ends) and
`tests/test_source_preview_async.py` (two checks that press that button, one stale comment
in the existing stop check, and one clause in that file's "what is asserted" header). The
extraction worker and controller, `media/extractor.py`, the ownership and generation
rules, the whole-file and preview playback paths, and the `OutputViewer` transport are
untouched; README and `docs/architecture.md` say nothing about this control, so neither
needed a change.

**Observation.** `stop_button` was created `setEnabled(False)` and `_update_buttons` never
enabled it, and its `clicked` was wired to `self.player.stop` alone — so the Stop the user
sees could never be pressed, and even a programmatic press could not reach
`SourceViewer.stop()` and its extraction invalidation. That is deferred finding (1) of the
TASK_19 record, which is why the existing stop check drove `viewer.stop()` instead. The
method behind the button was correct; the control was not connected to it.

**Change.** One rule in one place, `_update_stop_button()`: Stop is offered while this
viewer holds an extraction that has not answered (`self._preview_request is not None`) or
the transport has not reached `StoppedState`. It is called where the state actually
changes — `_update_buttons` (a selection), `_submit_stream_preview` (the pass is live),
`invalidate_pending_preview` (the request is abandoned), `_on_preview_failed`,
`_on_preview_cancelled` and the replaced-file refusal branch of `_on_preview_finished`
(each an operation that ends with nothing attached), and `_on_state` (every transport
transition, so the Play/Pause label and Stop follow the backend together). The button's
`clicked` now connects to `self.stop` — the same stop the viewer-mode switch and window
shutdown call, so the visible control ends the extraction in flight as well as the
transport, and the existing generation/ownership discard path handles the late answer.
One tooltip says what Stop ends. No transport redesign: same buttons, same labels, same
layout, same `stop()` semantics.

**Checks** (the task's own command only, offscreen, wrapped in `timeout 900`, output
captured to a file and the exit status echoed separately; one red baseline to demonstrate
the defect, one green run after the fix):

- red baseline — the new checks against the pre-change `viewer.py` (that file only, with
  `git stash push --`): `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q
  tests/test_source_preview_async.py tests/test_viewer.py` → **2 failed / 15 passed / 0
  skipped in 16.23 s, exit 1**, the failures being `Stop stayed disabled while the
  extraction was pending, so the button a user presses cannot end it` and `Stop was
  disabled while this source was playing` — the dead control, which is the defect.
- after the fix: the same command → **17 passed / 0 failed / 0 skipped in 16.29 s,
  exit 0** (the 10 checks in `tests/test_source_preview_async.py`, including the 2 new
  ones, and the 7 unchanged `tests/test_viewer.py` checks).
- `ruff check src/video_editor/ui/viewer.py tests/test_source_preview_async.py` →
  `All checks passed!`, exit 0.
- Not run: the full suite, any other test file, the desktop harness, any real film.

**Acceptance → evidence.** (1) *Deterministic delayed extraction; click the actual enabled
Stop button; assert the cancellation token is set, the late result is not attached, and
owned output is removed* —
`tests/test_source_preview_async.py::test_the_stop_button_ends_a_pending_extraction_and_removes_its_output`:
the delay is the file's existing `GatedExtraction` seam held at its own `gate` (no sleep,
no new harness), Stop is asserted **enabled** while the pass sits inside the seam, the
assertion is on that request's own token (`seam.tokens[-1].is_set()`) after
`viewer.stop_button.click()` — the button, not the method — and the gate is then released
so the answer comes back successfully and late; what is asserted about that answer is
`viewer.preview is None` (never attached), the player's local-file source observed on
every loop turn never equal to the late path, the owned output removed (`not
late.exists()` and `preview_files(seam.out_dir) == []`), the player's source unchanged,
`_current_window_start()` still 0, and Stop back to disabled both immediately after its
own click and after the discard. `QPushButton.click()` does nothing to a disabled button,
which is the broken/corrected discriminator the red run failed on. (2) *Click Stop during
playback using the existing viewer fixture; player stops, and no active action remains
enabled* —
`tests/test_source_preview_async.py::test_the_stop_button_stops_playback_and_leaves_nothing_active_enabled`:
the existing `preview_window` fixture with the real three-stream film, whole-file
playback through the real Qt Multimedia backend, the file's existing `settle` barrier to
`PlayingState` (a pump-until-predicate loop, never a fixed wait), Stop asserted enabled
while playing, the button pressed, `settle` to `StoppedState` and asserted again
("the player kept running"); then nothing active left enabled — Stop disabled,
`viewer._preview_request is None`, `viewer.stream_preview_controller.running` false, the
Play button back to "Play" and still usable, and the whole-file source still what the
player holds (stop is not a replacement).

**Deferred findings, recorded not fixed.** This task **closes** TASK_19 deferred finding
(1), the dead `stop_button`. Deferred finding (2) stands untouched and is TASK_19d's: this
PySide6 build declares `QMediaPlayer.errorChanged` with no parameter, so the connection at
`ui/viewer.py:135` to `_on_error(self, error)` raises `TypeError` on every backend error;
neither new check hands an unplayable file to the backend, so that error did not appear in
either run's captured output. Nothing else outside the assigned boundary was noticed.

DONE

---

## TASK_19d — Connect playback errors to the correct Qt signal — DONE

**Single outcome.** `src/video_editor/ui/viewer.py` (the `SourceViewer` error connection and
its handler) and `tests/test_viewer.py` (two new checks, one in-file pump-until-predicate
barrier, the file's header paragraph and its imports). The extraction worker and
controller, `media/extractor.py`, the ownership and generation rules, the Stop-control
behaviour of TASK_19c, the whole-file and preview playback paths and the `OutputViewer`
are untouched; `ui/main_window.py` was not changed. README and `docs/architecture.md` say
nothing about this signal, so neither needed a change.

**Observation.** This PySide6 6.12.0 build declares the two error signals differently:
`QMediaPlayer.errorChanged` is the property-notify signal with **no parameter**
(`errorChanged()`), while `errorOccurred(QMediaPlayer::Error, QString)` is the one that
carries the error and the backend's explanation. The connection at `ui/viewer.py:135`
handed the no-parameter signal to `_on_error(self, error)`, so every backend error raised
`TypeError: SourceViewer._on_error() missing 1 required positional argument: 'error'`
inside the emission. Qt swallows that: the message is printed to stderr, the emission
carries on, and the user sees **no status line at all** — which the red run below shows.

**Change.** `self.player.errorOccurred.connect(self._on_error)`, and
`_on_error(self, error, message)` now states the refusal with the explanation that came
**with** the signal, falling back to `player.errorString()` so the status line can never
announce a refusal and then nothing about why. The words the user sees are unchanged
("Playback backend cannot play *this source*: *backend's words*. Try 'Play selected
stream (FFmpeg preview)'."), as is the `NoError` guard and the "only while a source is
selected" condition. No other signal, handler or transport behaviour was touched.

**Checks** (the task's own command only, offscreen, wrapped in `timeout 900`, output
captured to a file and the exit status echoed separately; one red baseline to demonstrate
the defect, one green run after the fix):

- red baseline — the new checks against the pre-change `viewer.py` (that file only, with
  `git stash push --`): `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q
  tests/test_viewer.py` → **1 failed / 8 passed / 0 skipped in 2.80 s, exit 1**. The
  failure is `test_a_refused_file_is_reported_through_the_players_error_signal`, and its
  assertion output carries the defect itself: the captured stderr of that same call ends
  `TypeError: SourceViewer._on_error() missing 1 required positional argument: 'error'`,
  with no status message ever emitted.
- after the fix: the same command → **9 passed / 0 failed / 0 skipped in 2.66 s, exit 0**
  (the 7 unchanged checks plus the 2 new ones), and `grep -c TypeError` over that run's
  captured output → **0**.
- `ruff check src/video_editor/ui/viewer.py tests/test_viewer.py` → `All checks passed!`,
  exit 0.
- Not run: the full suite, any other test file, the desktop harness, any real film.

**Acceptance → evidence.** (1) *Deliver a player error via the actual connected Qt signal;
assert useful visible status and no slot-signature exception* —
`tests/test_viewer.py::test_a_refused_file_is_reported_through_the_players_error_signal`:
a real file no demuxer can identify (`\x00` × 4096, recorded through `gui_helpers.
media_record` so its catalogue identity is valid and the refusal is the backend's, not the
viewer's availability check) is handed to the **real** backend by
`viewer.whole_file_button.click()`, and the error is waited for with the file's
pump-until-predicate barrier on `player.error() != QMediaPlayer.NoError` (no sleep, no
fixed wait; the observed answer is `Error.FormatError` / "Could not open file"). Nothing
calls `_on_error` by hand. Two assertions on `capfd` stderr (`"TypeError" not in` and
`"_on_error" not in`) pin the slot-signature path — that is the assertion the red run
failed — and the visible status is asserted on the messages this viewer emits: the refusal
wording, the file's own name, the backend's non-empty `errorString()` reproduced verbatim
inside the message (so the explanation survived the signal), and the FFmpeg-preview hint.
(2) *A successful playback transition does not produce a failure status* —
`tests/test_viewer.py::test_a_successful_playback_transition_produces_no_failure_status`:
the real `make_mixed` film through the same button, barrier to
`playbackState() == PlayingState` (179 loop turns observed in an equivalent run), then
`player.error() == QMediaPlayer.NoError`, `seen == []` (the success path emits no status
message at all, so a handler made over-eager — e.g. the no-argument `errorChanged` route
without its `NoError` guard — fails here), and no `TypeError` in that test's stderr.

**Deferred findings, recorded not fixed.** This task **closes** the TASK_19 deferred
finding (2), carried into TASK_19c: the `errorChanged`-to-`_on_error(self, error)`
arity mismatch in `SourceViewer`. Adjacent and deliberately not fixed:
`ui/main_window.py:2317` connects the same no-parameter `errorChanged` to
`_on_preview_playback_error(self, *_args)`, which reports "the playback backend cannot
play the generated preview" without ever checking `preview_player.error()`, so a property
change back to `NoError` would be reported as a failure — same signal-arity family, no
check here exercises it.

DONE

---

## TASK_19e — Release owned selected-stream extraction directories — DONE

**Single outcome.** `src/video_editor/media/extractor.py` (ownership stated on the answer,
one release path, and the directory a request made removed once it is empty again) and
`src/video_editor/ui/viewer.py` (its two ownership points call that release instead of
un-linking one path each). `ui/preview_worker.py`'s request, generation and cancellation
wiring, `ui/main_window.py`, `media/process.py`, the FFmpeg command, the capture policy and
every other failure and cancellation path in the extractor are untouched.
`docs/architecture.md`'s "the per-request `ve_preview_*` directory … has no retention
policy" clause would have read as "nothing cleans it up", so that one clause was corrected;
README says nothing about this.

**Observation.** A request handed no `out_dir` claimed a unique `ve_preview_*` directory and
this tool never removed it: every pass, every cancelled or failed attempt, and every preview
the viewer let go left an empty `ve_preview_*` behind. Measured on the pre-change extractor
(`94a23d6` in a throw-away `git worktree`: one failed extraction of a missing input,
`tempfile.tempdir` pointed at a counted root) → `ve_preview_* directories left:
['ve_preview_v99gc8h_']`, and that directory's `contents: []` — the file was already gone,
the directory was not. The same measurement against the changed `src/` →
`ve_preview_* directories left: []`.

**Change.** A request handed no `out_dir` makes its own unique `ve_preview_*` directory and
states that on its answer (`StreamPreview.owned_dir`); a request working inside a supplied
`out_dir` states `None`, because that directory is not its own. `release_preview(preview)`
is the one release — both viewer ownership points now call it in place of their own
one-path unlink — and it removes the output that request claimed and then, through
`Path.rmdir`, the directory it made if nothing is left inside: `rmdir`'s own refusal is what
protects a supplied directory and a directory holding anything else, rather than a listing
this call could be wrong about. The cancelled, failed and non-zero-exit paths inside
`extract_stream_window` pass that same owned directory to `_discard`, and a failure to claim
an output name releases the owned directory this call made and left empty. Nothing counts,
ages or prunes previews: a preview a player is still showing is left alone until its owner
releases it.

**Checks** (the task's own command only, offscreen, wrapped in `timeout 900`, output
captured to a file and the exit status echoed separately; the one defect baseline above, one
green run after the change):

- after the change: `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
  tests/test_extractor.py tests/test_source_preview_async.py` → **22 passed / 0 failed / 0
  skipped in 10.49 s, exit 0** (11 in `test_extractor.py`, 11 in
  `test_source_preview_async.py`, the 5 new checks included and none skipped).
- `.venv/bin/python -m ruff check src/video_editor/media/extractor.py
  src/video_editor/ui/viewer.py tests/test_extractor.py tests/test_source_preview_async.py`
  → `All checks passed!`, exit 0.
- Not run: the full suite, any other test file, the desktop harness, any real film.

**Acceptance → evidence.** (1) *Successful replacement, obsolete completion and
cancelled/failed extraction remove only owned temporary files **and** now-empty owned
directories*:

- successful replacement, window level —
  `tests/test_source_preview_async.py::test_a_replacement_and_an_obsolete_answer_release_only_what_they_own`:
  once the second preview is attached, `not first.exists()` **and** `not first_dir.exists()`,
  while `second.is_file() and second_dir.is_dir()` and the player still points at `second`;
- successful replacement, extractor level, real FFmpeg on real media —
  `tests/test_extractor.py::test_a_released_preview_takes_its_own_directory_with_it`:
  `release_preview(first)` then `not first.path.exists()`, `not first.owned_dir.exists()`
  and `owned_dirs(temp_root) == [second.owned_dir.name]`;
- obsolete completion — the window test's next step: after `viewer.stop()` the late answer's
  file and directory are both removed (`settle` on `not late.exists() and not late_dir.exists()`),
  which is `_discard_answer` → `release_preview`;
- cancelled extraction — `tests/test_extractor.py::test_a_cancelled_extraction_removes_the_directory_it_made`:
  the fake child reports its **own** output path, so the directory is named by that child
  (`made.name.startswith("ve_preview_")`), and after the token is set the answer is
  `StreamPreviewCancelled` with `not partial.exists()`, `not made.exists()` and
  `owned_dirs(temp_root) == []`;
- failed extraction — `tests/test_extractor.py::test_a_failed_extraction_removes_the_directory_it_made`:
  child exit 1 → `result is None`, `not failed_output.exists()`, `not made.exists()`,
  `owned_dirs(temp_root) == []`.

(2) *The current player source survives until release; a caller-supplied directory, a
sentinel file inside it, and imported media all survive*:

- survives until release — the window test asserts `second.is_file() and second_dir.is_dir()`
  and `viewer.player.source().toLocalFile() == str(second)` **after** Stop and after the
  obsolete answer lands, and only the release that follows (`whole_file_button.click()`,
  which is `_release_player_preview`) removes them; the TASK_19 checks that name the same
  survival pass unchanged beside it
  (`test_stopping_the_player_cancels_the_pending_request_and_keeps_the_preview`,
  `test_a_failed_extraction_says_so_and_plays_nothing_in_its_place`,
  `test_a_replaced_session_drops_the_pending_answer_and_keeps_the_current_preview`);
- caller-supplied directory and its sentinel —
  `tests/test_extractor.py::test_a_supplied_directory_and_its_sentinel_survive_everything`:
  a supplied `out_dir` is recorded as **not** owned (`preview.owned_dir is None`), and after
  `release_preview` its own output is gone while `supplied.is_dir()`,
  `[path.name for path in supplied.iterdir()] == ["sentinel.mka"]` and the sentinel's bytes
  are exactly what was written; at window level `seam.out_dir.is_dir()` with `caller-file.txt`
  read back unchanged, and `list(seam.out_dir.glob("ve_preview_*")) == []`;
- things in the temporary root that no request made — `assert_temp_root_untouched`, asserted
  in the release, cancelled and failed checks: the seeded `not-ours.txt` still reads as
  written, and `someone-elses-previews/stream_2_previous.mka` still exists with its original
  bytes (so a cleanup that reached past its own directory fails as a missing sentinel);
- imported media — `source.stat().st_size == source_size` in both real-media extractor
  checks and `film.stat().st_size == film_size` in the window check.

**Deferred findings, recorded not fixed.** Window shutdown is not one of this task's three
paths and releases nothing: the close path (`ui/main_window.py:3019` → `source_viewer.stop()`,
then `_release_media_playback`) only stops the player and clears its source, never
`_release_player_preview`, so the extraction that player was showing keeps its file **and**
its directory — observed in the green run above as exactly one new
`/tmp/ve_preview_brtsy93c` holding a 530 KB `stream_2_*.mka` (the `answer="real"` heartbeat
check's preview, still on the player when `preview_window` closes the window); the same file
leaked at `94a23d6`, so this is not new here. Also open by design: a caller-supplied
`out_dir` still accumulates one claimed name per request, because this task states no
retention or eviction policy — the TASK_19 open item (2) is half closed (the empty owned
directory), half deliberately left.

DONE

---

## TASK_20 — Synchronise the composition-still mailbox — DONE

**Single outcome.** `src/video_editor/ui/render_worker.py` (`StillWorker`'s mailbox: one
small lock around publishing, taking and clearing the pending request and the active
cancellation token) and `tests/test_still_mailbox.py` (new: two checks, a fake decode that
reports on itself, and a mailbox slot the test can pause inside a take). `StillController`'s
generation gating, `busy` and `wait_idle` are untouched — result acceptance is TASK_20b,
so the obsolete picture the unsynchronised worker emitted is still dropped only by that
gating here — and `SourceStepWorker`, `RenderWorker`, `PreviewController`,
`media/framegrab.py` and every decode path are untouched. README and
`docs/architecture.md` say nothing about the mailbox's locking, so neither needed a change.

**Observation.** The mailbox was two multi-step acts on two threads with nothing between
them: a take *reads* the pending slot and then *clears* it, and only afterwards claims the
token its decode will be cancellable by; a publish *supersedes* the running decode and then
*stores* the new request. Interleaved, a replacement that lands inside a take is erased by
that take's clear, and the decode the take launches was never handed to anyone, so nothing
can stop it. Measured on the pre-change `render_worker.py` (the new test file only, before
any source edit) → the failing assertion carries both symptoms: `the replacement published
during the take set nothing: the obsolete decode ran to completion and took the worker
(decoded: [Fraction(1, 4)])` — the superseded request's token was never set within the
bound, and the newest request (`3/4` s) never reached a decoder at all.

**Change.** `StillWorker._mailbox = threading.Lock()` guards the pending slot and the
active token, and nothing else: `request()` stores the request and supersedes the running
decode in one step; `stop()` sets `_stopping` and then clears the slot and supersedes in one
step; `process_request()` reads the slot, clears it, checks `_stopping` and claims
`self._active = token` as one step, and the `finally` releases that token under the same
lock. The lock is released before `extract_composition_still` is called and before any
`finished`/`failed` emission, so it protects the mailbox and never the decoding. So a
publish either lands before a take (that take takes *it*, and the request it supersedes is
never decoded) or after it (and finds the token to set, including a request the take had
already cleared but not yet launched). Which generation is current and what reaches the
screen stay the controller's decisions.

**Checks** (the task's own command only, offscreen, wrapped in `timeout 900`, output
captured to a file and the exit status echoed separately; one red baseline to demonstrate
the defect, one green run after the fix):

- red baseline — the new checks against the pre-change `render_worker.py` →
  `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
  tests/test_still_mailbox.py` → **1 failed / 1 passed / 0 skipped in 2.26 s, exit 1**,
  the failure being `test_a_replacement_offered_during_a_take_survives_it_and_stops_the_superseded_decode`
  with the defect quoted above.
- after the change: the same command → **2 passed / 0 failed / 0 skipped in 2.25 s, exit 0**
  (no skips: the decode is faked, so no FFmpeg case is involved).
- `.venv/bin/python -m ruff check src/video_editor/ui/render_worker.py
  tests/test_still_mailbox.py` → `All checks passed!`, exit 0.
- Not run: the full suite, any other test file, the desktop harness, any real film.

**Acceptance → evidence.** (1) *Barrier interleaves worker take and concurrent replacement:
newest request is not erased and cancelled work cannot monopolise the queue* —
`tests/test_still_mailbox.py::test_a_replacement_offered_during_a_take_survives_it_and_stops_the_superseded_decode`.
Nothing lies between a take's read of the slot and its write of `None`, so the slot is held
in a descriptor (`_TakePausable`) that stops the **worker** thread the first time it clears
a slot that still holds a request, and `slot.taking` is the barrier's rendezvous (asserted,
so the interleave is a fact rather than a coin toss); the replacement is published from
another thread at that moment, and the take is released only once that publish has been
offered. Unsynchronised the publish is complete and then erased; synchronised the publisher
cannot enter the mailbox until the take is over — the test waits for that difference but
asserts nothing on it. Assertions, each red pre-fix where marked: the decode that take
launched is for the request it took (`decode.entered` → `1/4`); **that decode's own token is
set** (`decode.tokens[0].wait(2 s)` — the monopolising symptom, red: never set) and it ends
as `("cancelled", 1/4)` rather than delivering a picture; **the newest request survived**
(the next decode entered is `3/4` s, red: `decode.started` stayed `[Fraction(1, 4)]`, i.e.
erased and never decoded); `decode.started == [1/4, 3/4]` (nothing else ran),
`not worker.pending`, and the worker emitted exactly one thing for the whole exchange,
`("finished", 2)` — the replacement's picture.
(2) *Flood requests while a fake decode is blocked; bounded pending state, active
cancellation observed, releasing the worker runs the latest request only* —
`tests/test_still_mailbox.py::test_flooding_a_blocked_still_decode_keeps_one_request_and_runs_only_the_newest`.
41 requests are asked for while the first request's decode sits at a gate. Observed after
the flood: every publish had returned while that decode was **still running**
(`decode.started == [Fraction(1, 4)]` — no second decode, and the mailbox is not held across
a decode) and exactly one request was queued (`worker.pending`); the running decode's token
was set within 2 s and it ended `("cancelled", 1/4)` — active cancellation, not a finished
decode; once the gate opened, 41 requests had produced exactly two decodes,
`decode.started == [1/4, 13/20]`, the second being the newest request, and it alone
completed (`settled == ("completed", 13/20)`), with `not worker.pending` and one worker
emission, `("finished", 41)`. This check was green in the red run as well (it pins the
bounded, latest-only behaviour the change must preserve, and the flood's publishes land
between takes rather than inside one); (1) is the check that demonstrates the defect.

**Deferred findings, recorded not fixed.** `SourceStepWorker` in the same file has the same
unsynchronised mailbox — `request` → `self._supersede(); self._pending = (…)` and
`process_request` → read, clear, `self._active = token`, released in the `finally`
(`src/video_editor/ui/render_worker.py:614-657` and `:687-739` at this HEAD), observed while
reading it for this task and deliberately untouched: its synchronisation is TASK_20c.

DONE

---

## TASK_20b — Gate composition stills by the current request — DONE

**Single outcome.** `src/video_editor/ui/main_window.py` now keeps the identity of the
composition still it is waiting for (`_still_request`, `_void_still_request`,
`_accept_still_delivery`, applied in `_request_still`, `_invalidate_stills`,
`_on_still_finished`, `_on_still_failed`, `_on_viewer_mode` and `_shutdown_preview`), the
worker half of the same decision in `src/video_editor/ui/render_worker.py`
(`StillWorker.invalidate`, `StillController.invalidate`), and `tests/test_still_generation.py`
(new: nine checks on a real window with `extract_composition_still` replaced by a decode
that reports on itself). Untouched: TASK_20's mailbox locking,
`StillController.generation`'s meaning, `SourceStepWorker`/`SourceStepController`
(TASK_20c), `media/framegrab.py`. No second scheduler, thread, timer or harness — every
invalidation goes through the same `_mailbox` lock TASK_20 introduced.

**Observation.** `still_controller.generation` counts the decodes that were **asked for**,
and this window stops wanting a picture without asking for a decode: a playhead landing on
a frame already in `_stills`, a composition `_preview_state_ok` refuses for want of a usable
source, a viewer mode switch, a replaced document, a closing window. In every one of those
the decode already running still holds the newest generation, so the old
`if generation != self.still_controller.generation: return` let its answer through — the
picture, the failure, and the measured source position a cut is taken from. Measured on the
pre-change source, new file only, before any source edit → 6 of 9 checks failed. In the
cached-frame case the viewer went from `Frame 50 · output 0:00:02.000 · …` to A's picture of
frame 25, or to `Still frame failed: no picture could be decoded for the output frame at
1s` with `_source_shown` cleared to `None` and `_source_block` set; the New / mode /
empty-selection / close cases shared the symptom
`the ignored answer's frame was cached under 25 as if it had been the one asked for`.

**Change.** `MainWindow._still_request` is the generation of the request this window is
waiting for, `None` when nothing is outstanding, and `_request_still` moves it on **every**
path: voided when `_preview_state_ok()` refuses the composition (no request exists to answer),
voided on a cache hit (the answer came from `_stills`, not from a decode), and set to what
`still_controller.request` returns on the request path. `_accept_still_delivery(generation)`
admits an answer only when it carries *this* request's identity **and** the controller still
regards it as the newest decode; it is deliberately an identity, not a comparison, so an
answer is refused even when the project snapshot it was planned from compares equal to the
one on screen — the cached-frame check is exactly that state. Both result hooks use it, and a
refused success is not cached under the frame index it names either, because that entry would
be handed to the next playhead as this one's frame; both clear `_still_request` once they
accept. `_void_still_request()` is the withdrawal: `_invalidate_stills` (timeline edits,
relink applied, New/Open, media and document changes), leaving output mode, and the first act
of `_shutdown_preview` — before the relink and stream-preview waits that pump the event loop.
`StillWorker.invalidate()` performs the same one-step mailbox change as `request`/`stop`
(drop the queued request, set the running decode's token) without `_stopping`, so the next
request is still served and an obsolete FFmpeg child is terminated rather than finishing;
`StillController.invalidate()` pairs it with `_settled = True`, since a stopped decode answers
nothing and nothing else would clear `busy`. `generation` is **not** bumped: it stays the
count of decodes asked for, which is what
`tests/test_preview_gui.py::test_inspecting_the_same_playhead_twice_reuses_the_decoded_frame`
asserts on a cache hit. Entering output mode asks for the frame under its playhead, so the
current decode lands.

**Checks** (the task's own command, offscreen, wrapped in `timeout`, output captured to a
file with the exit status echoed separately; one red baseline, one green run):

- red baseline — the new file against the pre-change source
  (`.venv/bin/python -m pytest -q tests/test_still_generation.py`,
  `/tmp/opencode/still_red3.txt`) → **6 failed / 3 passed / 0 skipped in 4.36 s, exit 1**:
  both `[frame]` and `[fail]`, plus `[new]`, `[mode]`, `[empty-selection]` and `[close]`.
  The three that were already green — `[edit]`, `[relink]`, `[open]` — are the
  invalidations that issue a *newer* request, where TASK_20-era generation gating already
  dropped the stale answer; they are kept as the acceptance-mandated coverage that the
  current decode is accepted, and are green before and after, not red demonstrations.
- after the change, the task's own command —
  `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
  tests/test_still_generation.py tests/test_framegrab.py` → **55 passed / 0 failed /
  0 skipped in 49.43 s, exit 0** (9 new checks + 46 in `tests/test_framegrab.py`; no skips,
  ffmpeg 8.1.3 and ffprobe present).
- `.venv/bin/python -m ruff check src/video_editor/ui/render_worker.py
  src/video_editor/ui/main_window.py tests/test_still_generation.py` → `All checks passed!`,
  exit 0.
- one affected check outside the task's list, run once to establish the change did not alter
  the window's still behaviour elsewhere (that file asserts the cache hit leaves
  `still_controller.generation` alone and drives mode switching and shutdown):
  `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
  tests/test_preview_gui.py` → **31 passed / 0 failed / 0 skipped in 43.47 s, exit 0**.
- Not run: the full suite, any other suite, the desktop harness, any real film.

**Acceptance → evidence.**

1. *Delayed A then cached B: late success and failure from A do not replace B or its status* —
   `test_a_late_answer_does_not_replace_the_frame_the_cache_already_answered[frame]` and
   `[fail]`. `_GatedDecode` answers **whether or not its cancellation token is set**, so what
   is tested is an answer already on its way when the window stopped waiting (a cancelled
   decode delivering nothing is TASK_20's behaviour, measured in
   `tests/test_still_mailbox.py`). A is the 1 s decode, still inside the extractor; the
   playhead then moves to 2 s, which this window answers from its own `_stills`, and the
   check asserts `still_controller.generation == generation_a` — A is still the newest decode,
   which is exactly what generation gating cannot see — and no edit happens, so A's snapshot
   compares equal to the one on screen. When A answers late, with a `StillFrame` or with a
   `StillError`, the five things this window presents are asserted unchanged (the viewer's
   frame line, its state line, the status bar, `_source_shown`, `_source_block`),
   `_source_shown is frame_b` keeps B's verified metadata under the cut buttons, and nothing
   is cached under A's key `(25, 0)`. Both parameters red pre-fix.
2. *Parameterized invalidation for edit/relink, New/Open, mode/empty selection and close:
   old result ignored, current decode accepted* —
   `test_an_invalidation_drops_the_outstanding_answer_and_accepts_the_current_decode` with
   `edit` (`MoveClipCommand`), `relink` (`_relink_asset_to` driven to `RELINK_APPLIED`),
   `new` (`_new_project`), `open` (`_save_project(path=…)` then `_open_project`), `mode`
   (output mode, then out of it), `empty-selection` (`RemoveClipsCommand` over every clip)
   and `close` (release A, then `window.close()` with nothing pumping the loop in between, so
   the answer is demonstrably still queued to this window's thread). Each asserts
   `not call_a.returned.is_set()` — the invalidation refused the answer instead of waiting for
   the decode — that A's frame is not cached under its index, that what is presented is
   exactly what the invalidation left behind, and `prompts == []`: none of this is done by
   asking the user. Then the current request: for `edit`/`relink`/`open`/`mode` a 2 s decode
   lands and is both the picture and the label (`_source_shown is call_b.frame`,
   `Frame 50 …`); for `new`/`empty-selection` no picture is claimed for a composition that has
   none and moving the playhead asks for no decode; for `close`
   `still_controller._thread.isRunning()` is false.

**Deferred findings, recorded not fixed.** Nothing new was observed while making this
change. Already recorded and deliberately untouched: the no-parameter `errorChanged`
connection for the window's own preview player (`src/video_editor/ui/main_window.py:2330`
at this HEAD, raised in TASK_19d), `ui/viewer.py` still building a stream preview on the GUI
thread (TASK_19), and `SourceStepWorker`'s unsynchronised mailbox (TASK_20c).

DONE

---

## TASK_20c — Synchronise the source-step mailbox — DONE

**Single outcome.** `src/video_editor/ui/render_worker.py` (`SourceStepWorker`'s mailbox:
one small lock around publishing, taking and clearing the pending step and the active
cancellation token — the same rule TASK_20 stated for `StillWorker`, applied here
independently) and `tests/test_source_step_mailbox.py` (new: four checks, a picture decode
that reports on itself, a mailbox slot the test can pause inside a take, and **real**
bounded frame-index reads over real fixtures so every expected picture is measured rather
than invented). Untouched: `StillWorker`/`StillController` and TASK_20/20b's locking and
invalidation, `SourceStepController`'s generations, `busy` and `wait_idle`,
`SourceStepWorker._advance` and every other part of source frame selection,
`media/frameindex.py`, `media/framegrab.py`, `ui/main_window.py`. No second scheduler, no
worker base class, no shared lock: the two workers have the shape of the rule in common and
nothing else. README says nothing about either mailbox and `docs/architecture.md` says
nothing about their locking, so neither needed a change (see the recorded finding below).

**Observation.** The step mailbox was the same two multi-step acts on two threads with
nothing between them: a take *reads* the pending slot and then *clears* it, and only
afterwards claims the token its index read and decode will be cancellable by; a publish
*supersedes* the running step and then *stores* the new request. Interleaved, an
accumulated step that lands inside a take is erased by that take's clear, and the step the
take launches owns the worker with a token nobody holds — its bounded index read and its
decode both run to completion for a picture nobody is waiting for. Measured on the
pre-change `render_worker.py` (the new test file only, before any source edit) → both
failures carry the two symptoms together: `the accumulated step published during the take
set nothing: the obsolete step read and decoded to completion and took the worker (steps:
[('c_va', Fraction(41, 25)), ('c_va', Fraction(41, 25))])` and the same for the
forward-and-back case with `[('c_va', Fraction(39, 4)), ('c_va', Fraction(39, 4))]` — the
running step's token was never set, and the accumulated intent (`43/25` s, `9833/1000` s)
never reached a decoder at all. An earlier draft of the burst check also raced the take of
its first press and reported `the burst left nothing queued` (1 failed / 2 passed in
6.81 s, exit 1, pre-fix); that red was the test's own race, not the defect, so the check
was rewritten to wait for the first press to reach a decode before the rest are offered —
recorded so the baseline below is not misread.

**Change.** `SourceStepWorker._mailbox = threading.Lock()` guards the pending slot and the
active token, and nothing else: `request()` stores the request whole — its own clip, its
own `from_pts` and its own signed frame count, never merged with anything already there —
and supersedes the running step in one step; `stop()` sets `_stopping` and then clears the
slot and supersedes in one step; `process_request()` reads the slot, clears it, checks
`_stopping` and claims `self._active = token` as one step, and the `finally` releases that
token under the same lock. The lock is released before `_index_for`/`_advance` read the
stream, before `extract_source_still`, and before any `finished`/`failed` emission, so it
protects the mailbox and never the walking or the picture; `_index_for` still points the
cached per-file index at `self._active`, which is now demonstrably the token claimed for
this request, so a superseded **index read** as well as a superseded decode is stopped
through the same token. One consequence worth stating: because the token is claimed at the
take, a step superseded while its clip or file is being looked up now stops at its index
read and delivers nothing (TASK_20's contract for stopped work) instead of reporting a
failure for a step nobody is waiting for; the "clip is no longer in the project" and "no
file recorded" answers themselves are unchanged. So a publish either lands before a take
(that take takes *it*, and the step it supersedes is never read or decoded) or after it
(and finds the token to set). Which generation is current and what reaches the viewer stay
the controller's and the window's decisions.

**Checks** (the task's own command only, offscreen, wrapped in `timeout`, output captured
to a file and the exit status echoed separately; one red baseline to demonstrate the defect,
one green run after the change):

- red baseline — the new file against the pre-change `render_worker.py`
  (`PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
  tests/test_source_step_mailbox.py`, `/tmp/opencode/step_red3.txt`) →
  **2 failed / 2 passed / 0 skipped in 9.90 s, exit 1**:
  `test_a_step_offered_during_a_take_survives_it_and_cancels_the_superseded_step` and
  `test_a_rapid_forward_and_back_sequence_decides_the_frame_even_inside_a_take`, with the
  defect quoted above.
- after the change, the task's own command —
  `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
  tests/test_source_step_mailbox.py tests/test_frame_index.py` → **24 passed / 0 failed /
  0 skipped in 35.68 s, exit 0** (4 new checks + the 20 in `tests/test_frame_index.py`, all
  green before and after; ffmpeg 8.1.3 and ffprobe present, so no case was skipped).
- `.venv/bin/python -m ruff check src/video_editor/ui/render_worker.py
  tests/test_source_step_mailbox.py` → `All checks passed!`, exit 0.
- Not run: the full suite, any other test file, any other suite, the desktop harness, any
  real film.

**Acceptance → evidence.**

1. *Barrier take/replace proves the newest intent survives and superseded active work is
   cancelled* —
   `test_a_step_offered_during_a_take_survives_it_and_cancels_the_superseded_step`.
   `_TakePausable` stops the **worker** thread the first time it clears a slot that still
   holds a step, and `slot.taking` is the rendezvous (asserted, so the interleave is a fact
   rather than a coin toss); the accumulated `+3` request is offered from another thread at
   that moment and the test waits `CANCEL_BOUND_SECONDS` for that publish to return — which
   post-fix it cannot, because the mailbox is held by the take. Assertions, each red
   pre-fix where marked: the step the take launched is the one it took
   (`decode.entered == ("c_va", 41/25)`); the bounded index read that served it is pointed
   at **that step's own token** (`len(worker._indexes) == 1` and
   `index.cancel is decode.tokens[1]` — the cancellation reaches the window work, not only
   the picture); **that token is set** (`token.wait(2 s)` — the monopolising symptom, red:
   never set) and the step ends `("cancelled", ("c_va", 41/25))` instead of handing over a
   frame; **the newest intent survived** (the next step to enter a decode is `43/25` s —
   red: `decode.started` stayed `[41/25, 41/25]`, erased and never decoded);
   `decode.started == [41/25, 41/25, 43/25]` (nothing else ran), `not worker.pending`, and
   exactly one worker emission for the whole exchange, `("finished", stale + 1)`. All the
   PTS expectations are `picture_facts` measurements of the FFV1 identity fixture.
2. *Rapid same-source forward/back requests land on the same actual frame as the equivalent
   legal sequential navigation; a new source does not inherit the old step count* —
   `test_a_rapid_forward_and_back_sequence_decides_the_frame_even_inside_a_take` (red
   pre-fix), `test_rapid_forward_and_back_steps_land_on_the_frame_stepping_one_at_a_time_reaches`
   and `test_stepping_onto_another_source_carries_only_its_own_frame_count` (both already
   green in the red baseline: they pin the accumulated intent, the actual-decoded-PTS
   navigation and the per-request step count that the change must **preserve**, and their
   publishes land between takes rather than inside one).
   - The first of these puts the same four presses `(+1, +2, +3, +2)` through the barrier:
     the last three are offered while the take of the first is paused, and the picture that
     arrives must be the **two-frame** one. Red pre-fix: the one-frame step the take had
     launched ran to completion twice-over (`steps: [39/4, 39/4]`) and `9833/1000` was never
     asked for. Post-fix: the superseded one-frame step's token is set within 2 s and it
     ends `("cancelled", ("c_va", 39/4))`; the step that then runs is
     `("c_va", 9833/1000)` — asserted different from the erased intent's `39/4` s, and both
     measured stamps of this VFR fixture — with one emission, `("finished", newest)`.
   - The second measures the equivalence directly on `make_vfr`: asked one at a time, each
     delivered through `SourceStepController.wait_idle`, `+1, +1, +1, -1` walks
     `pictures[221], [222], [223], [222]`; asked as a burst with the first press
     demonstrably running (`decode.entered`) and the other three published at its gate, one
     decode produces exactly `sequential[-1] == F(9833, 1000)`. The target is not
     guessable from a rate: the spacing at that base is measured as `F(83, 1000)` and the
     25 fps grid answer `9747/1000` is asserted **not** to be a picture of this stream.
     Measured alongside: `worker.pending` for the presses that did not start, exactly one
     step running (`len(decode.started) == running_at + 1`), the running step's token set
     within 2 s and ending `("cancelled", …)`, `decode.completed[completed_at:] == [landed]`
     (four presses, one decode), the worker's single index for this file still at
     `probes == 1` (the walk and the burst cost one bounded read), `not worker.pending`, one
     emission `("finished", newest)`.
   - The third answers the second clause: while a **three-frame** step on the VFR clip is
     running (`decode.entered == ("c_va", 9917/1000)`), a **one-frame** step on a clip of a
     different file is asked. The old step's token is set within the bound and it ends
     cancelled; what lands is `("c_vb", 61/25)` — that stream's own next picture — asserted
     explicitly not to be the `64/25` an inherited count would give, and
     `decode.files[("c_vb", 61/25)]` is the second file. Every recorded target is checked to
     be a decoded picture of the file its own call addressed (`stamps_by_file`), so no
     answer is a blend of two sources; `not worker.pending`, and one emission,
     `("finished", newest)`, none for the superseded generation.

**Deferred findings, recorded not fixed.** (1) `SourceStepController` has no
`invalidate()` counterpart to TASK_20b's `StillController.invalidate()`:
`MainWindow._void_source_step()` (`src/video_editor/ui/main_window.py:2551` at this HEAD)
withdraws the window's wait without emptying the step mailbox, so an abandoned step still
pays for its index read and decode — refused at the window's gate, so no wrong picture, but
unneeded work; belongs with TASK_20d (gate source-step image and marking state). (2)
`docs/architecture.md:378` still says of the still worker that "A decode already in
flight cannot be interrupted", which TASK_20's cancellation token made untrue; observed
while checking whether this task owed a documentation change, left alone because that
sentence is not about the mailboxes' locking. Closed from TASK_20: "`SourceStepWorker` …
has the same unsynchronised mailbox … its synchronisation is TASK_20c."

DONE

---

## TASK_20d — Gate the source-step image and marking state — DONE

**Single outcome.** `src/video_editor/ui/render_worker.py` (`SourceStepWorker.invalidate()`
and `SourceStepController.invalidate()` — TASK_20b's "the caller has stopped waiting" half,
independently for this worker, through TASK_20c's mailbox lock) and
`src/video_editor/ui/main_window.py` (`_void_source_step()` now carries that worker half, and
the two paths that never withdrew the step at all — leaving the composition viewer, and a
bin **source/stream** selection — withdraw it, as does window shutdown) and
`tests/test_source_step_generation.py` (new: 22 checks; the picture decode reports on itself,
the frame on screen and its measured PTS come from the product's own still decodes, and every
expected target PTS is a `picture_facts` measurement of the fixture) and
`tests/test_preview_gui.py` (its two source-step checks adapted to the corrected contract: an
abandoned step is stopped rather than merely refused, so it produces no picture and no
failure at all — see the consequence note below). Untouched:
`StillWorker`/`StillController`, TASK_20/20b/20c's locking and cancellation,
`SourceStepWorker._advance`, `_accept_source_delivery`, the viewer's own source-step hooks
(`source_step_pending`/`_failed`/`_abandoned`, `_update_source_buttons`) and TASK_12h's
marking semantics, `media/framegrab.py`, `media/frameindex.py`.

**Observation.** Two halves of the same gap, both measured on the pre-change tree.
(1) Every path that *did* withdraw the window's wait — edit, relink, New, Open, cache freed —
left the step in the worker's mailbox: red as
`the queued step is still in the worker's mailbox, so it will be read and decoded for a
picture nobody is waiting for (pending=True)` and as
`_edit left the controller holding generation 1 as an unanswered request` (10 of the 16
late-answer cases failed this way, for both a late picture and a late failure). The obsolete
step paid for its bounded index read and its decode and kept the one step thread busy.
(2) Three paths never withdrew it at all — leaving the composition viewer, selecting another
source or stream, closing — and there the late answer really was applied:
`a late finished answer for generation 1 (('vid', Fraction(26, 25))) reached what this window
presents: ('Decoding the source frame 1 frame(s) later …', …, (128, 96, '#007f00', '#007f00'),
Fraction(1, 1), …)` and the same with `a late failed answer`: the viewer's pixels, its frame
line, the PTS a cut would use and the state of the two cut buttons were replaced by a step
that had been abandoned. Red baseline for the new file alone, before any source edit (the
task's own command, one file): **19 failed / 3 passed / 0 skipped in 32.31 s, exit 1**. Two
earlier runs of the same file while the checks were still being shaped (20 failed / 2 passed
in 30.72 s; 19 failed / 3 passed in 92.42 s) carried two defects of the **test**, not the
product — one case asserted the window's own slot state without pumping the queued delivery,
and the close trigger opened the decode's gate before the test had chosen the answer kind, so
a `fail` case answered with a picture and then waited out a 60 s rendezvous; both were
corrected before the baseline above, so that baseline is not to be misread as a product claim.

**Change.** `SourceStepWorker.invalidate()` empties the mailbox and supersedes the running
step in one step under `_mailbox` — exactly `stop()`'s shape without `_stopping`, so the
thread keeps serving; `SourceStepController.invalidate()` clears `_settled` (a stopped step
answers nothing, so nothing would otherwise clear it) and calls it. `MainWindow._void_source_step()`
drops the request identity and the accumulated target as before and then calls
`source_step_controller.invalidate()` (guarded for a window whose preview panel is not built),
so every existing caller — `_invalidate_stills` (composition edits, relink, New, Open, undo),
`_free_preview_cache`, `_show_still`, and a burst that nets back to the frame already shown —
now stops the work as well as refusing its answer. Two callers were added where no withdrawal
happened at all: `_on_viewer_mode` leaving output mode (next to TASK_20b's
`_void_still_request`) and `_on_bin_selection` selecting another source or stream (the same
event that abandons a source extraction, TASK_19); `_shutdown_preview` withdraws the step
first, before the relink and stream-preview waits pump the loop, and the worker's own
`shutdown()` stays the last line. New requests and step supersession keep invalidating through
the controller's own `request()` (generation plus token), which is unchanged. Nothing in the
viewer or in the marking rules moved: while a step is outstanding the cut buttons stay
disabled and the window refuses the edit, and the frame a mark acts on is still the visible
verified one.

**Checks** (the task's own command, then `tests/test_preview_gui.py` — first the two
existing checks whose assertions this change invalidated, then that file whole — offscreen,
wrapped in `{ time … }`, output captured to a file and the exit status echoed separately):

- red baseline — the new file alone against the pre-change tree:
  `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
  tests/test_source_step_generation.py` → **19 failed / 3 passed / 0 skipped in 32.31 s,
  exit 1** (`/tmp/opencode/t20d_red4.txt`), the three green being the checks that pin the
  behaviour the change must preserve. `tests/test_viewer.py` before the change:
  9 passed / 0 failed / 0 skipped in 2.78 s, exit 0.
- after the change, the task's own command —
  `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
  tests/test_source_step_generation.py tests/test_viewer.py` → **31 passed / 0 failed /
  0 skipped in 40.44 s, exit 0** (22 new checks + the 9 in `tests/test_viewer.py`). ffmpeg
  8.1.3 and ffprobe 8.1.3 present, PySide6 6.12.0 / pytest 9.2.0 from `.venv`, so no case
  was skipped.
- `.venv/bin/python -m ruff check src/video_editor/ui/render_worker.py
  src/video_editor/ui/main_window.py tests/test_source_step_generation.py` →
  `All checks passed!`, exit 0.
- The two existing checks whose assertions this change invalidated, run before adapting them
  (reviewer follow-up) — `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m
  pytest -q tests/test_preview_gui.py::test_rapid_source_steps_accumulate_and_only_the_newest_lands
  tests/test_preview_gui.py::test_a_late_step_result_never_replaces_a_changed_clip` →
  **2 failed / 0 passed / 0 skipped in 4.36 s, exit 1** (`/tmp/opencode/t20d_pg_red.txt`:
  `assert [Fraction(2, 25)] == [Fraction(2, 25), Fraction(3, 25)]` and
  `assert [] == [Fraction(1, 25)]`), and the same command after adapting them →
  **2 passed / 0 failed / 0 skipped in 5.50 s, exit 0**.
- `.venv/bin/python -m ruff check tests/test_preview_gui.py` → `All checks passed!`, exit 0.
- `tests/test_preview_gui.py` then run whole, so the adapted checks and the new
  `ParkedStepWorker.left` event are not left unexamined —
  `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
  tests/test_preview_gui.py` → **31 passed / 0 failed / 0 skipped in 43.17 s, exit 0**
  (`/tmp/opencode/t20d_pg_full.txt`; 31 tests collected, none skipped, no warnings). No
  other check in that file carried the superseded expectation, and no unrelated failure
  appeared — so nothing in it was deferred as an unrelated finding.
- Not run: the full suite, any other test file, any other suite, the desktop harness, any
  real film.

**Acceptance → evidence.**

1. *Delayed old steps (success **and** failure) cannot change the visible image, status or
   PTS after each representative invalidation* —
   `test_a_late_step_answer_cannot_change_the_picture_status_or_cutting_position`, 16 checks:
   `{frame, fail} × {edit, relink, new, open, mode, source-stream, free-cache, close}` (all
   red pre-fix). Each asks one step, waits for it to be **inside** the decoder
   (`decode.entered == ("vid", 26/25)` — a target measured from this file by the real bounded
   index read), invalidates, then releases the decoder with `honours_token = False` so the
   answer is handed over whether or not its token was set; the answer's departure from the
   worker is proved on the **worker's** signals and handed to the window's thread by
   `DELIVERY_TURNS` event-loop turns. Nothing may have moved afterwards: the two status lines,
   the actual pixels of the pixmap (`_pixels`: real fixture green `#007f00` before the answer,
   the step's own marker bytes if it leaked), the PTS the viewer would cut at, the shown
   frame's stamp, `_source_block`, `_source_mark_block()` and both cut buttons — asserted
   against the snapshot taken after the invalidation, plus `window._source_shown is
   shown_after`. Two more claims are read *before* anything is pumped: the controller no
   longer holds the withdrawn generation as an unanswered request, and this window no longer
   waits for it. The abandoned-step half is
   `test_an_invalidation_stops_the_step_in_flight_and_drops_the_queued_one[edit]`, `[mode]`,
   `[source-stream]` (all red pre-fix): one step demonstrably inside the decoder and a second
   press demonstrably queued (`worker.pending`), then after the invalidation — `not
   worker.pending`, the running step's token set within `CANCEL_BOUND_SECONDS`,
   `not controller.busy`, the released step settling `("cancelled", ("vid", 26/25))` rather
   than completed, a bounded wait proving the dropped step never reached a decoder
   (`decode.started == [running]`), and zero emissions to the controller.
   `test_a_superseding_step_replaces_the_one_in_flight_and_only_the_newest_lands` (green
   pre-fix, pinned so this change cannot disturb it) measures the newest-request invalidation
   at the window: the first step's token set and `("cancelled", 26/25)`, the accumulated move
   running once at `27/25` s — the fixture's own picture — one emission `("finished", newest)`,
   and the viewer moved exactly once.
2. *The current step completes with a verified PTS; the actual Mark In/Out controls stay safe
   while pending and mark the visible frame on completion* —
   `test_the_current_step_lands_on_a_measured_frame_and_its_cut_buttons_act_on_it[in]` and
   `[out]` (green pre-fix: they pin the semantics this change must keep). Both start on a
   product-decoded frame at `facts.pictures[25] == 1s` with the buttons enabled and
   `_source_mark_block() is None`; after one click, while the step is inside the decoder,
   `mark_in_button`/`mark_out_button` are asserted disabled with "not the one" in the tooltip
   and "still being decoded" in the window's block, both buttons are clicked and the keyboard
   route is called, and the project must be **unchanged** in every case; the landed frame must
   carry `decoded_source_pts == facts.pictures[26]` with `source_only and grid_exact and not
   black` and the viewer's `shown_source_pts()` agreeing. Then the real button is clicked and
   TASK_12h's semantics are asserted on the model: `source_in == 26/25` with
   `source_in <= 26/25 < source_out` ("first frame"), or `source_out == 26/25` with
   `not (source_in <= 26/25 < source_out)` ("**excludes** the picture on screen"), the clip
   identified as the same clip, one clip in the project, and the edit undone as one
   transaction.

**Consequence of this change, corrected in the same commit (reviewer follow-up).** Two
existing assertions in `tests/test_preview_gui.py` encoded the superseded "an abandoned step
still pays for its decode" behaviour and were red against it:
`test_rapid_source_steps_accumulate_and_only_the_newest_lands` (`assert calls ==
[facts.pictures[2], facts.pictures[3]]`, "expected the landed step plus the cancelled one")
and `test_a_late_step_result_never_replaces_a_changed_clip` (`assert calls ==
[facts.pictures[1]], "the worker never produced the stale picture"`). Both park the step
*before* the mailbox take, so the withdrawal now empties `_pending` and the parked call
returns without an index read or a decode. They now assert the corrected contract and were
run to that end:

- `test_rapid_source_steps_accumulate_and_only_the_newest_lands` still measures the
  accumulation intent unchanged (three forward clicks plus one back = `_source_step_target
  == 2`, one decode at `facts.pictures[2]`, that picture and only it on screen, no cut while
  outstanding) and now asserts `calls == [facts.pictures[2]]` — "the step this window
  stopped waiting for paid for a decode" — with `not worker.pending`, plus that the shown
  frame is still the one the Mark Out cut asked for.
- `test_a_late_step_result_never_replaces_a_changed_clip` keeps its user-visible intent in
  every phase (no picture of a removed clip, no re-captioning or disabling by an obsolete
  failure, no picture from the file a relink left behind, the document unchanged) and now
  also asserts `calls == []` / `calls == [facts.pictures[2]]` for those withdrawn steps.
- Determinism for both: `ParkedStepWorker` gained a third event, `left`, set once the parked
  call has returned from the mailbox take, so "nothing was decoded" is read off the worker
  instead of being a race with a thread that has not been released yet (a check that a
  parked-but-unreleased step produced nothing would prove nothing). Purely additive: the
  other checks in that file, all of which pass (the whole-file run below), only ever read
  `entered`/`release`.
- Because the mailbox now empties first, the *window's identity gate* — refusing an answer
  that carries the still-current generation for a clip or file that is gone — is no longer
  reached through this parked worker. That half is measured deliberately in
  `tests/test_source_step_generation.py`, whose decode answers whether or not its token was
  set (`honours_token = False`) for both a picture and a failure across eight triggers; each
  adapted docstring names that file so neither half reads as if it were untested here.

**Deferred findings, recorded not fixed.**

1. `OutputViewer` keeps its step-in-flight wording after a withdrawal that does not re-request
   a still: on a bin source/stream selection or a mode switch the frame line still reads
   "Decoding the source frame N frame(s) later …" and `_pending_step` stays True, so the cut
   buttons stay disabled with "A source frame is being decoded" until the next still or step
   re-captioned it. Conservative (it never enables an unsafe cut — the window's own gate is
   what protects the cut), unchanged by this task because the viewer's source-step hooks are
   deliberately left alone; observed while wiring `_on_bin_selection`, no existing task names it.
2. The TASK_20c finding that `docs/architecture.md:378` still says "A decode already in flight
   cannot be interrupted" is untouched (explicitly not this task's to fix) and now understates
   the source-step worker as well. Closed from TASK_20c: "`SourceStepController` has no
   `invalidate()` counterpart … belongs with TASK_20d."

DONE

---

## TASK_21 — Make composition-preview completion session-safe — DONE

**Single outcome.** `src/video_editor/ui/render_worker.py` (`PreviewController` now keeps
**one active render and one latest request** — a request made while a render is running takes
a waiting slot instead of blocking the window thread in `start()` — plus `invalidate()`,
`pending`, and a re-check of the request's identity in `_start_waiting` **before any FFmpeg is
started for it**) and `src/video_editor/ui/main_window.py` (a frozen `_PreviewRequest` record
holding the request's generation **and the session epoch that submitted it**, gating progress,
success, failure and cancellation; `_void_preview_request()` wired into every path that stops
waiting; `_discard_obsolete_output()` for the output of an answer that is refused) and
`tests/test_preview_generation.py` (new: 23 checks, of which 18 are the late-answer ×
invalidation matrix). Untouched: `render/exporter.py`, `render/preview.py`, `render/cache.py`
(`PreviewCache.discard` already existed and is ownership-checked; this task gives it its first
application caller), the viewers' own preview hooks (`preview_started`/`progress`/`ready`/
`reused`/`cancelled`/`failed`, no new viewer methods), `StillWorker`/`StillController`,
`SourceStepWorker`/`SourceStepController`, and the `_preview` 6-tuple shape
`tests/test_preview_gui.py` unpacks.

**Observation.** The controller could only ever answer "which generation is newest", and a
window stops waiting for a preview **without** asking for a new one: an accepted edit, a
relink, New or Open, a viewer mode switch out of the composition viewer, a composition with
no usable source, and a range answered from the cache. In each of those states the render in
flight still carries the newest generation, so the old gates (`generation != self._preview[5]`
for progress and success, `preview_controller.generation` for failure, no gate at all for
cancellation) accepted its answer, and `mark_preview_stale` returned early while a render was
in flight (`self._preview[4] is None`). Measured on the pre-change tree: all 18 matrix cases
red as `AssertionError: _edit left the render in flight: its cancellation token was never set`
(and the same for `_relink`, `_new_project`, `_open_saved`, `_mode_switch` and
`_empty_composition`) — none of those triggers set the render's token, and none of them left
this window with no request outstanding, which is the next assertion in the same check. The
three other product checks were red the same way (`an accepted edit left the render in flight
running`, `a cached answer left the superseded render running`, and — from one isolated run of
that single real-media check on the unchanged tree, 1 failed in 2.65 s — `the edit left the
published render's token unset`). The consequence those assertions describe — a late success,
failure or progress report replacing the viewer's state line, the status message, the progress
bar and the file the player is pointed at, and an obsolete file staying registered in the
preview cache — was **not** reached by the baseline run, because it fails earlier; it is stated
here as the reason for the rule, and after the change it is the behaviour the 18 cases and the
real-media check assert directly. Red baseline for the task's own command, before any source
edit: **23 failed / 19 passed / 0 skipped in 67.36 s, exit 1** (all 23 of the new file; the 19
passes are `tests/test_render_preview.py`, which does not exercise this path).

Two failures in that baseline were defects of the **new checks**, not of the product, and are
reported as they were seen: `test_an_invalidated_pending_render_never_starts` and
`test_a_superseding_request_keeps_one_active_render_and_only_the_newest_lands` failed as
`AttributeError: 'PreviewController' object has no attribute 'pending'` — a request to a record
the pre-change controller did not keep — and the real-media check failed as
`FileNotFoundError: …/previews/video-editor-previews/my-export.mp4`, its own precondition
(a foreign file beside the cache's) not yet creatable because nothing had made that directory.
They were rewritten to read defensively, so a product gap names the difference it describes
rather than raising; the 18 matrix cases and the other four standalone checks all failed on
their product assertions in the run above, so no claim here depends on those three.

The other half of the boundary is the controller's queue, and it was also missing: the
pre-change `start()` ran `cancel(); _settle(10_000)` **on the window's own thread**, so a
request made while a render was inside `render()` had to wait out that settle before its job
could be planned, and there was no waiting slot for it — which is why two of the new checks
could not even state their expectation until `pending` existed. The task names the required
shape (one active render, one latest pending request); the mailbox implements it.

**Change.** `PreviewController.start()` no longer calls `cancel(); _settle(10_000)` on the
window thread: the superseded pass is stopped through its token and the new job takes
`self._waiting`, and `_start_waiting()` (on the render thread's `finished`) re-checks
`waiting[0] == self._generation` before `_begin()` — so a withdrawn range is never decoded, a
superseded middle request never renders at all, and two FFmpeg passes never compete, without
the window ever waiting on a render it has given up on. `invalidate()` empties the waiting
slot and sets the running worker's token: it is the half a caller asks for when it has
**stopped** wanting an answer, as opposed to `start()`'s "want a different one". A dropped
answer also loses its file: `_deliver_finished` calls `_discard_output()` for a superseded
generation, which refuses the newest request's own destination and otherwise goes through
`PreviewCache.discard()`. On the window side, `_current_preview_request(generation)` requires
this window to still hold the request, its generation to match, **and** its epoch to equal
`bin_controller.session_epoch` — TASK_15's identity rule, so an answer submitted by a replaced
document can no longer attach. `_void_preview_request()` drops the record, calls
`preview_controller.invalidate()`, re-disables the cancel action, hides the progress bar and
re-states what is true in the viewer (`preview_ready` for an attached preview still current,
otherwise `preview_cancelled`); it runs at the top of `mark_preview_stale` (so every accepted
edit, undo/redo, relink and Open path), in `_apply_fresh_session` **before**
`preview_cache.prune_orphans()`, in `_free_preview_cache`, when leaving the composition
viewer, in `_shutdown_preview` before its loop-pumping waits, and on both non-rendering
request paths — a cache hit and a composition with no usable source. A refusal about *this*
range (a bad range) deliberately does **not** void a request that is still renderable.
`_on_preview_finished` clears the record when it accepts, and on a refused success removes the
published file through `_discard_obsolete_output`, which never touches the file this window
holds as current and cannot reach a path this cache did not create.

**Acceptance and evidence.**
1. *Stale success, failure and progress cannot attach, pollute the cache or change status;
   the superseded token is set* — the 18 cases of
   `test_a_stale_preview_answer_cannot_attach_a_status_or_the_cache`
   (`{success, failure, progress} × {edit, relink, new, open, mode, no-source}`): after the
   trigger, `call.token.is_set()` and no request is outstanding; then after
   `preview_controller.wait_finished`, the nine-field `_preview_shown()` snapshot (the
   window's `_preview` and request record, the viewer state line and play button, the status
   bar, the progress bar's value **and** visibility, the cancel action, and the file the player
   is pointed at) is identical field for field, and for a published stale success its
   destination is gone, absent from `preview_cache.entries()` and the entry set unchanged. All 18 pass;
   `prompts == []` in every one, so withdrawal is never done by asking the user. The
   identity-not-key rule is separated out by
   `test_a_media_neutral_edit_still_withdraws_the_render_in_flight` (a rename that leaves an
   attached preview current still withdraws an in-flight render), the cache-hit case by
   `test_a_preview_served_from_the_cache_withdraws_the_render_in_flight`, and the
   one-active/one-latest-pending rule by
   `test_a_superseding_request_keeps_one_active_render_and_only_the_newest_lands` (three
   clicks: the middle request never reaches the renderer — `renderer.names()` stays
   `['preview-…a']` until A's thread ends — and only C lands) and at controller level by
   `test_an_invalidated_pending_render_never_starts`.
2. *The correct latest result plays; the obsolete owned output is removed and the current
   output survives* — `test_the_newest_preview_is_the_one_that_plays_and_the_obsolete_output_is_gone`
   uses the product's own exporter through `_RealRender`, parked after publication so the
   refused render really wrote and committed a real file first: after an edit invalidates it,
   that output is gone and unregistered, nothing is attached, a foreign `my-export.mp4` beside
   it still reads `b"precious"` and both imported sources keep their sizes; the next request
   renders, is attached, is presented as "Preview is current", is probed with `ffprobe` to
   `2 s ± (1 frame + 2048 samples + 10 ms)` for the 1–3 s range, and
   `output_viewer.play_button.click()` points `preview_player` at exactly that file.
   `test_a_superseding_request_…` and the cache-hit case repeat the "obsolete gone / current
   survives" pair with the newest request's own destination and a pre-seeded cached file.

**Checks.** `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
tests/test_preview_generation.py tests/test_render_preview.py` — red baseline 23 failed / 19
passed in 67.36 s (exit 1), then **42 passed / 0 failed / 0 skipped in 52.48 s** (exit 0) after
the change. One intermediate run of the same command was 41 passed / 1 failed in 110.97 s, the
failure being a defect of the new real-media check (it never released the second render's gate,
so the render was never started); fixed before the green run above. The real-media case alone
was also run once in isolation (1 passed in 4.18 s) to confirm that fix.
`.venv/bin/python -m ruff check src/video_editor/ui/render_worker.py
src/video_editor/ui/main_window.py tests/test_preview_generation.py` → All checks passed
(exit 0). No other suite, no desktop scripts. Nothing here is a claim about real-film
playback: the media is synthetic (colour-step video + 660 Hz tone), and preview watching by
eye remains the outstanding desktop check.

**Deferred findings (recorded, not investigated or fixed).**
1. `render/cache.py::PreviewCache.discard` ends with two consecutive `return True` statements
   (lines 248–249), so the second is unreachable; behaviour is unaffected and no existing task
   names it. Now observable because this task gives `discard` its first application caller
   (`_discard_obsolete_output`, `_deliver_finished`), exercised by
   `test_the_newest_preview_is_the_one_that_plays_and_the_obsolete_output_is_gone`.
2. `MainWindow._preview_fingerprint` is written (by `_accept_preview`, `_apply_fresh_session`)
   and never read, so it cannot participate in the acceptance rule; left as it is, since no
   named task asks for it.
3. `_apply_fresh_session` calls `preview_cache.prune_orphans()` while a render from the
   previous session may still be encoding (this task withdraws that render first, so the new
   checks never reach it); whether such a pass then fails or reports oddly was not observed.
   Related to TASK_21's mailbox, not closed by it.
4. The TASK_20c finding that `docs/architecture.md:378` still says "A decode already in flight
   cannot be interrupted" (explicitly not this task's to fix) is now also understated for
   preview renders, which are cancellable through their token and are stopped by
   `invalidate()`.
5. Range-local reuse — taking a still-useful part of an earlier render when the composition
   changed — is not attempted here: an answer is refused or accepted whole, by the request's
   identity. That is TASK_32c's scope, not this task's, and nothing here precludes it.

DONE

---

## TASK_21b — Make decoration requests and completions session-safe — DONE

**Single outcome.** `src/video_editor/ui/decorations.py` (the decoration queue now lives in
`DecorationWorker` behind one mailbox lock — at most one decode in flight, `submit()` applying
one scheduling pass's new keys *and* the keys it replaced in a single step, `invalidate()`
refusing everything queued and setting the running decode's token, a **per-job** cancellation
token handed to `audio_envelope` / `video_strip` instead of the worker's shutdown event, and an
answer emitted only while that token is still unset — plus `ClipDecorations.clear_pending()`,
`invalidate()` reaching the worker, and a pending-identity gate in `_take_ready` /
`_take_failure`) and `src/video_editor/ui/timeline.py` (`set_decoration_source` stops a replaced
provider owing work to this timeline; `_schedule_decorations` turns "no material" into a stop
request instead of returning silently). Tests: `tests/test_ui_decorations.py` (+6 checks),
`tests/test_ui_decoration_wiring.py` (+2 checks), and `ParkedDecoding` /
`parked_decoration_decoding` added to `tests/gui_helpers.py` because both named files need the
same gated extraction. Untouched: the cache classes and their budgets, `plan()` and the key
shape, `MAX_QUEUED_JOBS`, the `changed` / `complained` signals, and `media/thumbnails.py` /
`media/waveform.py` (they already honoured a `cancel` Event — they are now handed a real one).

**Observation.** The worker had one cancellation, its own shutdown event, and nothing else ever
set it; `invalidate()` cleared the caches, `_queued` and `_abandoned` but left the queue
untouched. So a decode scheduled by a replaced document, a relinked file or a view that had
scrolled away still ran, and its answer was filed unconditionally: `_take_ready` put it in the
cache and repainted the clip, and `_take_failure` recorded a reason and marked the plan abandoned
for whichever view was current when it happened. There was also no bound tying the outstanding
work to the current view: every key an earlier pass queued stayed pending until it answered.
Measured on the pre-change tree with this task's own command: **8 failed / 29 passed / 0 skipped
in 18.24 s (exit 1)**, all 8 being the new checks and each failing on its product assertion —
`the decode nobody waits for was never told to stop` (`assert False … is_set()`), `a failure for
the replaced session was reported` (`assert ['stream 1: c…'] == []`), `the worker delivered an
answer it should have dropped` (`assert 200 == 0` cached bytes), `6 jobs outstanding for a view
wanting 3` (`assert 6 == 3` pending), `5 jobs the invalidated pass left behind were still
decoded` (`assert 9 == 4` started decodes), `work for a view with no material is still
outstanding`, `the replaced session's decoration work is still owed` (`assert 2 == 0`), and for
the relink `the replaced file's measurement survived the relink` (the old file's envelope key
present in `_envelopes.entries`). The two negative controls inside the new checks — a
re-request for the same key leaves the running decode alone, and the current view's own answer
does arrive — were already green and stay green.

**Change.** `DecorationWorker` keeps `_jobs` (ordered, keyed by the plan key) and `_active` (the
running job and its token) under `_mailbox`, the shape of TASK_20/20c: `submit(jobs, stale)`
publishes a pass and drops the keys it replaced in one step, setting the token only when the
running job's key is among them; `_take()` claims a job and its token in one step, so a job
refused by `submit` or `invalidate` never starts — a decode that *begins* after the file was
replaced cannot be undone by refusing its answer; `_handle()` re-checks the token before emitting
success, failure or the file-identity refusal, so a decode that answers late for a superseded
pass says nothing at all. The extractors now receive that per-job token, which is what
TASK_17b/17b2 already listened for and the worker previously never set; `stop()` sets it as well
as `_stopping`. On the layer side `request()` collects the keys this pass wants, subtracts the
ones it no longer does from `_queued` and hands both halves to the worker; a pass that hits the
queue cap did not see every visible clip, so it drops nothing and the cap alone bounds it (the
existing scan-cost behaviour and `test_the_request_queue_is_capped` are unchanged).
`_take_ready` / `_take_failure` accept an answer only while its key is still pending — the half
that covers an emission already on its way when the view or the file changed — which also stops a
stale failure adding to `_abandoned`, where it would keep the new file's clips drawn as shapes
for the old file's reason. `invalidate()` (relink, Open, and New / restore through the timeline's
empty-material path) now reaches the worker; `clear_pending()` is the narrower call for "nothing
here is decodable any more", which keeps what is already decoded. `decorations.py`'s module
docstring was extended where it described the queue as merely capped.

**Acceptance and evidence.**
1. *A delayed decoration for an old session or a changed clip/key after relink / track change
   cannot repopulate the current cache or timeline; a stale failure is likewise ignored* —
   `test_a_late_decoration_for_a_replaced_session_never_repopulates_the_cache` (invalidate with a
   decode parked: its token is set, and because that decode answers anyway the refusal is
   measured end to end — `cached_bytes == 0`, no `changed` repaint, no `complained`,
   `reason_for(…) is None`);
   `test_a_stale_failure_does_not_mark_the_current_view_undecodable` (the same park answering as a
   `WaveformError`: nothing reported, `reason_for` still None, and the plan is re-requestable
   rather than abandoned); `test_an_answer_the_layer_no_longer_waits_for_is_refused` (the
   scheduling half on its own: an answer and a failure delivered for a key that is no longer
   pending are both refused, and the key is not marked abandoned);
   `test_a_relink_refuses_the_old_file_s_answer_and_shows_the_new_file_s` (real window, relink
   while the first strip is parked: the queued old-file envelope is dropped — `started_for(tone)
   == 0` before and after the release — its key never appears in `_envelopes.entries`, and the
   relinked file's own envelope arrives through `envelope_for`); and
   `test_a_replaced_document_stops_the_previous_document_s_extractions` (New/Open: pending 0, the
   parked token set, the late failure leaves the cache empty with `complained` empty and no
   "Timeline picture unavailable" in the status bar).
2. *Repeated requests and clear/replacement leave only current bounded pending work; a cancelled
   worker sees its token and the latest valid result appears* —
   `test_a_view_that_moved_on_cancels_the_decode_it_left_behind` (three keys for the first view; a
   re-request for those same keys leaves the running decode's token unset; after scrolling to a
   disjoint view `pending == 3` not 6, the left-behind token is set, and the only clips whose
   decorations land are `c10`–`c12`);
   `test_an_invalidation_starts_no_queued_work_and_the_replacement_lands` (the two queued-but-
   unstarted jobs of an invalidated pass never start: `len(gate.calls) == 4` rather than 9, and
   the cache ends holding exactly the replacement's 3 entries);
   `test_a_view_with_nothing_to_decode_leaves_nothing_outstanding` (`set_decoration_source(layer,
   {})`: pending 0, the parked decode's token set, cache still empty). The token asserted in those
   three checks is the one the media layer honours, captured by `ParkedDecoding.__call__` from its
   `cancel=` argument.

**Checks.** Red baseline for the task's own command before any source edit: 8 failed / 29 passed /
0 skipped in 18.24 s (exit 1). After the change, one intermediate run of the same command was 35
passed / 2 failed in 39.23 s; both failures were defects of the new checks, not of the product —
one read `gate.token(1)` before the replacement pass's decode had started (IndexError inside the
helper) and one waited for a parked decode to answer without first waiting for it to be started,
so the invalidated queue had correctly dropped it — fixed by adding the missing `gate.wait_for(…)`
waits. Final run of `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
tests/test_ui_decorations.py tests/test_ui_decoration_wiring.py`: **37 passed / 0 failed / 0
skipped in 9.26 s** (exit 0). No existing expectation in either named file needed adapting: all 29
pre-existing checks pass unchanged, including the real-FFmpeg delivery checks and the capped-queue
check. `.venv/bin/python -m ruff check src/video_editor/ui/decorations.py
src/video_editor/ui/timeline.py tests/gui_helpers.py tests/test_ui_decorations.py
tests/test_ui_decoration_wiring.py` → All checks passed (exit 0). No other suite and no desktop
scripts were run. Nothing here is a claim about real-film playback: the media is the synthetic
colour-step and 660/440 Hz tone fixtures, and the gated decodes use the product's own call shapes.

**Deferred findings (recorded, not investigated or fixed).**
1. `ClipDecorations.shutdown()` and `__del__` stop the worker and then `wait(5_000)`; if a decode
   is still inside the worker when that expires, the `QThread` is destroyed while running and the
   process aborts. Observed in the first pre-change run of this task's command (exit 134,
   `QThread: Destroyed while thread 'clip-decorations' is still running`) with a decode that never
   returns; not reproduced against real FFmpeg, whose passes now take a token that `stop()` sets.
   Belongs to TASK_22a7 (an explicit stop/join contract for `ClipDecorations`).
2. `MainWindow._apply_fresh_session` (New / restore) does not call `_forget_decorations()`, so a
   replaced document's already-**cached** decorations (keyed by asset + stream + file identity)
   survive until a relink or Open clears them; the outstanding work is cancelled here through the
   timeline's empty-material path, and no check in this task depends on those entries being gone.
   Not fixed: `main_window.py` is outside this task's named scope and no acceptance item needs it.

DONE

---

## TASK_21c — Cancel the remaining picture capability probe — DONE

**Single outcome.** `src/video_editor/media/capability.py` runs its two probe children on
the TASK_13 runner: `_run` now calls `media/process.py::run_process` (stdout kept
`Keep.STRICT` up to the new `PROBE_JSON_LIMIT`, ffprobe's log kept as a
`DIAGNOSTIC_LIMIT` tail, the existing `PROBE_TIMEOUT_SECONDS` deadline unchanged) and takes
an optional `cancel` token, which `probe_picture_format`, `_cached_probe` and
`check_picture_capabilities` now accept and pass down; a **stopped** read leaves as
`ProcessCancelled` — it is never converted into the "could not be checked" warning, never
a refusal, and nothing is filed in `_PROBED` from it. Call sites: `render/exporter.py::render`
hands the preflight the job's `cancel_event` and answers a stopped probe as
`RenderCancelled`; `media/framegrab.py::extract_composition_still` hands it the still
request's `cancel` and answers it as `StillCancelled`. Tests:
`tests/test_picture_cancellation.py` (+3 checks). Untouched: every unsupported-format
decision and refusal message, the sampling windows and bucketing, `_PROBED`'s key shape and
budget, `render/preview.py` (see deferred finding 1), and `diagnostics.py`.

**Observation.** The preflight still owned its own `subprocess.run(args, capture_output=True,
timeout=30)` child: no token, no reap guarantee and no bound on the answer. So a still step
or an export stopped while that read ran sat through its whole 30 s deadline, and the only
answer the read could then give was the "could not be checked" warning — a statement about
the file, produced by a read that never finished — after which the request carried on into
the work that came next (for the still, a decode of a frame nobody wanted). Measured on the
pre-change tree with these checks: the still check reported
`cancel answered in 29.979 s` and the export check `cancel answered in 29.991 s` against the
file's existing 1 s bound; the direct preflight check could not even start the child, because
`check_picture_capabilities` had no `cancel` parameter at all.

**Change.** `_run` returns the runner's `ProcessResult` and reads `stdout_text` /
`stderr_text` where it used to read the decoded pipes; `ProcessTimeout`,
`ProcessLaunchError`, `ProcessOverflow` and `ProcessError` keep the existing
`cannot {what}: {exc}` shape, while `ProcessCancelled` is re-raised untouched so the caller
answers with the stop it asked for. `PROBE_JSON_LIMIT` is 8 MiB, `Keep.STRICT` because half
a `frames` list would be read as a shorter look at the stream than the one that was made:
measured with this module's own option lists over the picture-capability fixtures, the
largest header answer is 2 111 B (interlaced MPEG-TS) and the largest single 8-picture
window 5 015 B (HDR-metadata H.265), so the ceiling is over a thousand times anything asked
for here and matches the 8 MiB the other bounded ffprobe reads in this package use.
`_cached_probe` files only a measurement that was made, so a cancelled read cannot leave the
next request with an answer it never measured. Two probe-count checks
(`tests/test_probe_capability.py::test_a_stream_is_measured_once_per_sampling_window`,
`tests/test_picture_capability.py::test_stepping_the_playhead_does_not_probe_every_frame`)
were re-pointed from `capability.subprocess.run` to `capability.run_process`: they count the
same thing — one child per probe — because that is the call the children now go through.
`docs/architecture.md`'s "Still on their own `subprocess` calls: `media/capability.py` and
`diagnostics.py`" is corrected to name only `diagnostics.py`, and `framegrab`'s still
docstring no longer says the preflight is off the token.

**Acceptance and evidence.**
1. *A blocked fake probe sees cancellation and returns promptly as cancellation, not
   unsupported media; the next identical query can succeed* —
   `test_a_blocked_capability_probe_answers_as_a_cancellation_not_an_unknown_format` (the fake
   `cap_streams` header child is hung; setting the token answers in under the 1 s bound, the
   child is reaped, no `process-runner-*` thread survives, the answer is `ProcessCancelled`,
   **not** a `PictureCapabilityError` and never carries "could not be checked",
   `capability._PROBED` is still empty, and the identical query asked again returns `()` — no
   refusal, no warning — having run its own `cap_streams` (2) and `cap_frames` (1) probes);
   `test_a_cancelled_capability_probe_stops_the_still_before_it_decodes` (same child, driven
   through `extract_composition_still(cancel=token)`: `StillCancelled`, within the bound,
   child reaped, and `call_count("decode") == 0` — a stopped preflight never decodes);
   `test_a_blocked_capability_probe_cancels_an_export_as_a_cancellation` (the same child
   inside `render(..., cancel_event=token)`: `RenderCancelled` and not `RenderError` — a
   stopped probe is not a format this build cannot draw — within the bound, child reaped, no
   destination and no `*.partial.*` file left).
2. *Existing HDR/interlaced capability accept/refuse checks remain unchanged* — no rule,
   threshold or message line in `capability.py` was edited (the diff touches only `_run`, the
   `cancel` parameters, docstrings and comments), and the refusal/accept checks pass
   unchanged: `test_export_refuses_and_says_why`, `test_a_chunked_render_refuses_before_any_chunk`,
   `test_preview_refuses_the_same_way` and `test_a_still_frame_refuses_the_same_way` over all
   five `REFUSING` shapes (field-coded H.264, interlaced MPEG-2, HDR10-PQ, HLG, HDR-static
   metadata), `test_the_three_paths_say_exactly_the_same_thing` (export/preview/still text
   byte-identical, so the new `except` clauses did not disturb the wording), the four
   `RENDERABLE` renders plus `test_a_format_that_is_not_stated_is_warned_about_and_rendered`
   and `test_ordinary_picture_produces_no_capability_message`, and `test_probe_capability.py`'s
   `SHAPES` probe rows and decision-rule checks. None skipped on this machine.

**Checks.** Red baseline before any source edit (this task's new nodes plus the two
probe-count checks, `src/` reverted): **5 failed / 0 passed in 91.45 s (exit 1)** —
`the 'cap_streams' child never started within 30.0 s` (no `cancel` parameter existed),
`cancel answered in 29.979 s`, `cancel answered in 29.991 s`, and
`module 'video_editor.media.capability' has no attribute 'run_process'` × 2. No new check was
green pre-change. After the change, one run of
`PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
tests/test_picture_cancellation.py tests/test_picture_capability.py tests/test_probe_capability.py`
→ **112 passed / 0 failed / 0 skipped in 71.87 s (exit 0)** (20 + 42 + 50 collected across the
three named files; per-file counts from `--collect-only`). No intermediate red run was needed.
`.venv/bin/python -m ruff check src/video_editor/media/capability.py
src/video_editor/media/framegrab.py src/video_editor/render/exporter.py
tests/test_picture_cancellation.py tests/test_picture_capability.py tests/test_probe_capability.py`
→ All checks passed (exit 0). No other suite, no full-suite run and no desktop scripts were
run. The bound measurements above are in `/tmp/opencode/m21c/measure.py` with the two pytest
logs beside it. Nothing here is a claim about real-film playback: the children are the fake
tool plus the product's own real-tool fixture checks that were already in these files.

**Deferred findings (recorded, not investigated or fixed).**
1. `render/preview.py::prepare_preview` still calls the preflight with no token — it runs
   synchronously on the UI thread from `MainWindow._on_preview_requested` (before any render
   request, and so before any preview token, exists) — so a blocked capability probe occupies
   the window for its full 30 s deadline. Not fixed: there is no existing token to thread and
   no acceptance item covers the preview path.
2. The fake tool in `tests/test_picture_cancellation.py` has no role for `ffmpeg -encoders`,
   so an export-path check there cannot use the fake `ffmpeg` at all: `resolve_tools` answers
   "this FFmpeg cannot encode libx264" first. The new export check therefore passes the real
   `ffmpeg` (used only for the encoder list) while the child under test stays the fake
   `ffprobe` probe.

DONE

---

## TASK_21d — Bound command-line media diagnostics — DONE

**Single outcome.** `src/video_editor/diagnostics.py::_probe_tool` puts its two `-version`
children on the TASK_13 runner: it now calls `media/process.py::run_process` (stdout kept
`Keep.STRICT` up to the new `VERSION_BANNER_LIMIT_BYTES` = 256 KiB because the version is on
the **first** line, stderr kept as a `DEFAULT_CAPTURE_LIMIT` tail, and the new
`VERSION_TIMEOUT_SECONDS` = 5.0 deadline in place of the old `subprocess.run(timeout=15)`),
and every typed runner outcome stays a `ToolStatus.error` in words a user can act on:
`ProcessLaunchError` → `could not run: …`, `ProcessTimeout` → `timed out: …`,
`ProcessOverflow` → `answered too much: …`, any other `ProcessError` → `could not be
checked: …`. A non-zero exit is still returned, not raised, and now carries the tool's own
last stderr line through the new `_failure` helper (`exited with status 3: <reason>`), while
still never being parsed for a version. stdout is read through `ProcessResult.stdout_text`,
so a banner with bytes the locale cannot decode is no longer an exception. No `cancel`
parameter was added: no existing caller has a token to hand (`cli.py::_doctor`,
`ui/main_window.py:331`, `app.py` and the startup scripts all call `check_media_tools()` once
while the command or window is being built), so nothing here is cancellable and no GUI owner
was touched. Untouched: `ToolStatus`/`MediaToolStatus` fields, `available`, the whole
`diagnostic()` wording, `check_media_tools()`'s signature and every call site. Tests:
**new** `tests/test_diagnostics.py` (+7 checks). The diagnostics checks that already existed
elsewhere were neither run nor rewritten: `tests/test_imports.py::test_diagnostics_never_raises`
(drives the **real** tools) and the `ToolStatus`/`MediaToolStatus` construction in
`tests/test_export_gui.py` and `tests/test_gui_smoke.py`, which consume the unchanged dataclass
shape. `docs/architecture.md`'s "Still on its own `subprocess` calls: `diagnostics.py`" is
corrected to name no remaining call site (verified: after this change the only
`subprocess.Popen`/`subprocess.run` left in `src/` is inside `media/process.py`).

**Observation.** Before this change the version probe owned its own
`subprocess.run(capture_output=True, text=True, timeout=15)` child: no bound at all on what the
child could answer, a hung tool occupied whoever asked for the whole 15 s, the tool's own
failure reason on stderr was thrown away, and stdout was decoded strictly — so a banner with
undecodable bytes raised straight out of `check_media_tools()`, the one call the module
docstring promises never raises. Measured on the pre-change tree: `the hung probe answered in
15.042 s`; `the tool's own reason was dropped: exited with status 3`; a fake answering 512 KiB
was `reported as working` with `available=True, error=None`; and
`UnicodeDecodeError: 'utf-8' codec can't decode byte 0xff in position 21` escaped the call from
`subprocess._translate_newlines`.

**Change.** Only `_probe_tool`, two new constants with their measured justification, the
`_failure` helper, the module docstring and the imports (`subprocess` is gone;
`media/process.py` supplies everything). The bounds are stated against measurement, as
elsewhere in this package: `ffmpeg -version` on this machine (ffmpeg/ffprobe 8.1.3) answers in
**0.096 s** with **3 171 bytes** of stdout, so 5 s is over 50x and 256 KiB over 80x (the same
ceiling `render/graph.py::ENCODER_LIST_LIMIT_BYTES` states for the encoder list).

**Acceptance and evidence.**
1. *Missing executable, timeout and non-zero exit each produce an actionable diagnostic,
   without hanging and without an unreaped child* —
   `test_a_missing_executable_is_named_and_nothing_is_started` (empty `PATH`: `path is None`,
   `error == "ffmpeg not found on PATH"` and the ffprobe equivalent, `diagnostic()` says
   `ffmpeg executable not found` and `ffprobe executable not found` and names how to install,
   and the answer arrives in under 1 s);
   `test_a_tool_that_cannot_be_executed_is_a_path_that_failed` (a `#!/nonexistent/interpreter`
   script that `shutil.which` does find: `path` is that file, its error names the file and
   `No such file or directory`, and does **not** claim `not found on PATH` — the two facts stay
   distinguishable);
   `test_a_hanging_version_probe_answers_at_its_deadline_and_leaves_no_child` (fake `ffmpeg`
   prints a banner then sleeps 600 s: `check_media_tools()` comes back just after its 5 s
   deadline — asserted `> VERSION_TIMEOUT_SECONDS - 0.2`, so the deadline and not the child ended
   it, and `< 7.0`, the derived bound for a SIGTERM-obeying child (5 s + `POLL_INTERVAL` 0.02 s +
   the measured 1.3 ms to death + millisecond joins), which the old 15.042 s answer fails; the
   error carries `did not finish within 5 seconds`, the child's recorded pid raises
   `ProcessLookupError` from `os.kill`, `live_runner_threads() == []`, and the other tool still
   answers 6.5.5 — one hung probe is not two);
   `test_a_nonzero_exit_reports_its_status_and_the_tools_own_reason` (banner on stdout **plus**
   `FAKE-VERSION-FAILURE` on stderr **plus** exit 3, so the check is the error path and not empty
   stdout: `exited with status 3: FAKE-VERSION-FAILURE`, `version is None` — a plausible banner
   from a failing probe is never reported as a version — `diagnostic()` carries
   `ffmpeg: exited with status 3`, child reaped, no drain thread survives).
   The two other bounded answers the runner makes possible are checked the same way:
   `test_a_version_banner_past_the_stated_limit_is_refused_and_reaped` (512 KiB of stdout is
   refused naming `limit of 262144`, answers in under 2 s rather than at the deadline, child
   reaped) and `test_a_banner_that_is_not_valid_text_is_answered_instead_of_raising` (a banner
   with `0xff 0xfe 0x80` still gives version 6.5.4 and raises nothing).
2. *A successful mock version probe keeps the expected version/availability result* —
   `test_a_successful_version_probe_keeps_its_version_and_availability` (the two fakes bake
   **different** versions and record their arguments: `-version` asked of each, `available`
   True, `path` is each fake, `version` is 6.5.4 / 6.5.5 with no cross-talk, and `diagnostic()`
   is exactly `FFmpeg backend: ffmpeg 6.5.4, ffprobe 6.5.5`; both children reaped, no
   `process-runner-*` thread survives). This check was **green before the change as well** — it
   is the contract being preserved, not a new behaviour. Already-green pre-change and asserted
   again after: the missing-executable and cannot-exec checks, and the reap / no-thread-survives
   assertions in the timeout case (POSIX `subprocess.run` already killed and waited its own
   child), so the red part of that check was the 15 s wait, not an orphan.

**Checks.** Red baseline before any source edit:
`PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_diagnostics.py`
→ **4 failed / 3 passed in 15.63 s (exit 1)** — those four failures are the measurements quoted
under *Observation*; a second run with `--tb=line -k "hanging or nonzero"` (**2 failed / 5
deselected in 15.34 s, exit 1**) was made only because the first run's console output was
truncated and their exact numbers had to be recorded. After the change, one run of the same
command → **7 passed / 0 failed / 0 skipped in 5.63 s (exit 0)**, so the file's own elapsed fell
from 15.63 s to 5.63 s with the stated deadline doing it. No intermediate red run, no rerun of a
green check, no other test file, no full-suite run, no extra suite and no desktop script.
`.venv/bin/python -m ruff check src/video_editor/diagnostics.py tests/test_diagnostics.py`
→ All checks passed (exit 0). Environment: `.venv/bin/python` 3.14.10, pytest 9.2.0, ruff 0.17.6,
`QT_QPA_PLATFORM=offscreen`; ffmpeg/ffprobe 8.1.3 on `PATH` were used only for the one direct
0.096 s / 3 171 byte measurement that sizes the two constants — every child in the new file is a
fake script placed in front of `PATH`, so nothing in it depends on real media and nothing was
skipped. Nothing here is a claim about real-film playback, or about what the status bar says on
a machine with a broken FFmpeg build.

**Deferred findings (recorded, not investigated or fixed).**
1. `ui/main_window.py:331` still calls `check_media_tools()` synchronously on the UI thread while
   the window is built, and `check_media_tools()` probes the two tools one after the other, so
   two hung tools block startup for up to 2 × `VERSION_TIMEOUT_SECONDS` (10 s, was up to 30 s).
   Not fixed: no acceptance item covers moving the probe off the thread, there is no token to
   hand it, and `main_window.py` is outside this task's named scope.

DONE

---

## TASK_22 — Give ImportController an explicit stop/join contract — DONE

**Single outcome.** `media/importer.py::ImportController` now has a shutdown contract an
owner can actually use. `request_stop() -> None` is idempotent, never waits, and is
one-way: from that instant `import_paths()` refuses **every** path by name (no job, no
completion, and no worker started to handle it) and every live job is asked to stop — the
token of each live job is set **inside** the guard, so a queued job can never be handed to
a worker after the request, and the queued ones are completed once on the requesting
thread exactly as `cancel()` already did. `join(timeout_ms: int) -> bool` implies that
request and then plain-joins the worker threads this controller started — no
`processEvents` loop, no Qt object destroyed, nothing dependent on GUI event delivery —
and answers `True` only once every such thread has exited **and** the job registry is
empty, which means every accepted job has already emitted its one completion and the
runner has already terminated and reaped its children; a timeout answers `False` and
retains the live thread and its job unchanged, so the owner may ask again. Workers now
exit their loop instead of parking on the queue (`_next_job` takes nothing once stopping,
`_worker_loop` returns on that), so a joined controller owns no thread at all. A
non-integer or negative `timeout_ms` is refused with `ValueError`, as the constructor's
two bounds are.

**Owner API recorded for TASK_22b** (no owner was changed here): `request_stop()` and
`join(timeout_ms)`. Untouched and still used by the existing callers: `import_paths`,
`cancel`, `cancel_all` (the user's "cancel these imports" — the jobs stop, the pool stays
running for the next submission), `pending_count`, `wait`, `capacity`, `max_workers`,
`max_pending`. `ui/media_bin.py::MediaBinController` still uses only `import_paths`, `cancel_all` and
`capacity`, and `tests/test_import_session_isolation.py::FakeImportController` stands in
for the real thing with only `import_paths`, `cancel_all`, `pending_count` and
`capacity`, so both need the two new methods when TASK_22b wires window close.

**Observation.** Before the change the pool could not be stopped: `wait()` drained **jobs**
and the two `import-worker-*` daemon threads stayed parked on the queue for the life of the
process, so nothing an owner did released them (the environment item "the import pool's
parked threads break the long-project thread budget" — 18 OS threads against a bound of 16,
the extra two named `import-worker-1`/`import-worker-2`). Red baseline for the new file,
measured on the pre-change tree: every check stopped at `AttributeError: 'ImportController'
object has no attribute 'request_stop'`.

**Change.** `importer.py` only: the `_stopping` flag, the refusal at the top of
`import_paths`, the two new methods, the stopping exits in `_next_job`/`_worker_loop`, and
the module/method docstrings that promised TASK_22. No cancellation token, outcome,
budget or callback rule was altered — `request_stop()` reuses `cancel()` and `_finish`, so
"one job, one completion" is the same critical section, and no child handling was added:
the running job's token is the existing one the TASK_13 runner already honours.
`docs/architecture.md`'s "`wait()` drains jobs; the worker threads' own stop/join contract
belongs to TASK_22" is corrected to state the contract. Tests: **new**
`tests/test_import_stop.py` (+5 checks), reusing `tests/test_import_jobs.py`'s `Harness`,
`files`, `child_body`/`child_probe`/`read_reported_pid`/`assert_reaped` fixtures rather than
adding a second harness; none of that file's 16 expectations needed adapting.

**Acceptance and evidence.**
1. *Barrier-controlled blocked worker: `request_stop()` returns without waiting, a new
   submission is rejected, active cancellation is observed, a short `join()` reports
   `False` and the worker remains owned* —
   `test_request_stop_never_waits_and_a_short_join_reports_false` (one worker, three
   accepted jobs, the fake probe held at a gate only the test opens: `request_stop()`
   returned in **< 0.5 s** while the probe was still inside (`probe.live == 1`), the running
   job's own `cancel_event` is set and the parked call *on the worker thread* recorded
   seeing it, and the probe was handed exactly that Event object; the two queued jobs were
   each completed **once** as `(None, CANCELLED_MESSAGE)` with no probe started for them;
   `join(200)` answered `False` after waiting its own ~0.2 s timeout, with
   `pending_count() == 1`, the job still `ImportState.RUNNING` and exactly one of this
   controller's threads still alive);
   `test_a_stopped_controller_refuses_new_work_and_starts_no_thread` (both workers held
   inside the fake with `max_pending=0`: a 3-path submission after the stop answers
   `accepted == ()` naming all three paths in `refused`, no probe for them,
   `completion_count() == 0`, still exactly 2 `import-worker-*` threads, and after the
   successful join a further submission is refused again and still starts no thread);
   `test_a_controller_that_never_probed_joins_at_once_and_stays_shut` (the pool starts
   lazily, so a controller that never imported joins immediately: two `request_stop()`
   calls, `join(0) is True`, no thread ever appeared, and later work is refused by name with
   `join(0)` still `True`).
2. *Release the barrier: `join()` returns `True`, no owned child/thread remains, repeated
   stop/join is safe; accepted active/pending jobs have at most one terminal notification,
   exactly one where the public API promises it* —
   `test_join_after_the_barrier_is_true_and_each_accepted_job_answered_once` (6 accepted on
   2 workers, `request_stop()` asked twice — idempotent, every accepted job's token set —
   gate opened: `join(15_000) is True` and `join(0) is True` again; **no** `import-worker-*`
   thread that was absent when the test started is left in `threading.enumerate()`;
   `pending_count() == 0`; only 2 probes were ever started for the 6 jobs;
   `assert_exactly_one_each` over all 6 — one completion each, all
   `(None, CANCELLED_MESSAGE)`, every job `FINISHED`);
   `test_join_stops_and_reaps_real_children_and_leaves_no_thread` (two **real** children that
   ignore `SIGTERM`, 4 accepted jobs so 2 are queued: both children's own reported pids are
   alive after `request_stop()`, `join(100)` is `False` and both pids are **still** alive
   after it with both workers still retained — the runner's 2.0 s `DEFAULT_TERMINATE_GRACE`,
   measured 2.008–2.020 s end-to-end in `tests/test_import_jobs.py`, is what makes 100 ms
   deterministically false — then `join(30_000) is True`, both pids answer
   `ProcessLookupError` to `os.kill(pid, 0)` (killed **and** reaped, no zombie), no owned
   thread remains, exactly 2 children were started for 4 accepted jobs, and all 4 answered
   once as cancelled). The "at most one" half is pinned from the other side by the refusal
   checks of item 1: a refused path emits nothing at all.

**Checks.** Red baseline before any source edit —
`PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_import_stop.py tests/test_import_jobs.py`
→ **5 failed / 16 passed / 0 skipped in 2.89 s**, with 18 further errors: the five new checks
all failed at the `AttributeError` quoted above, and those 18 errors are the two files'
identical drain-thread guards firing at *teardown* on the children and threads the five red
checks had just left behind (16 in `tests/test_import_jobs.py`, 2 in the new file — the
real-child check's unreaped children also made the next check in the same file error) — its
16 checks themselves passed. After the
change, the same command → **21 passed / 0 failed / 0 skipped in 4.82 s**; it was run once more
with `set -o pipefail` solely to capture the status the first run's pipe had masked:
**21 passed in 4.82 s, exit 0**. No other test file, no full suite, no extra suite, no desktop
script, no mutation runs.
`.venv/bin/python -m ruff check src/video_editor/media/importer.py tests/test_import_stop.py`
→ All checks passed (exit 0). Environment: `.venv/bin/python` 3.14.10, pytest 9.2.0,
ruff 0.17.6, `QT_QPA_PLATFORM=offscreen`; ffmpeg/ffprobe 8.1.3 on `PATH` were not needed by
the new file, whose children are `sys.executable` scripts through the TASK_13 runner, so
nothing was skipped. The 18-vs-16 `scripts/long_project_check.py` thread budget was **not**
run or attempted here (TASK_22c), and none of this is a claim about a real window closing.

**Deferred findings (recorded, not investigated or fixed).**
1. No owner calls the new contract yet: `ui/media_bin.py:172` and `:210` still use
   `importer.cancel_all()` (and nothing calls `request_stop`/`join` anywhere in `src/`), so a
   window's controller keeps its 2 parked `import-worker-*` threads until the process exits and
   `scripts/long_project_check.py` still measures 18 threads against 16. Belongs to TASK_22b
   (owner wiring) and TASK_22c (the shutdown proof); this task's brief forbids touching owners.
2. `ImportController.cancel()` — and so `request_stop()` — emits a queued job's completion on
   the **calling** thread, and `_finish` does not catch a callback fault there (only
   `_worker_loop` does, for worker-emitted completions): a completion callback that raises
   propagates out of `request_stop()` and leaves the jobs after it in the list un-cancelled, so
   a following `join()` reports `False` instead of a stopped pool. Existing coverage
   (`tests/test_import_jobs.py::test_a_completion_callback_that_raises_does_not_kill_the_worker`)
   only exercises the worker-emitted path. Not fixed: no acceptance item covers an owner
   callback that raises, and the bin's callback only emits a Qt signal.

DONE

---

## TASK_22a1 — Give RenderController an explicit stop/join contract — DONE

**Single outcome.** `ui/render_worker.py::RenderController` now answers the same shutdown
pair an owner was given for imports in TASK_22, and it still never destroys a running
`QThread`. `request_stop() -> None` is idempotent, never waits, and is one-way: from that
instant `start()` refuses every request **before** anything is built (no worker, no thread,
no signal) and the live export is asked to stop through the very `threading.Event` `cancel()`
already uses — the token the exporter honours before each child, inside each wait and again
before publication, so setting it is what actually terminates FFmpeg and no outcome is
invented here. There is no queued work to complete on the requesting thread, because this
controller never accepted a second job while one was live (`start()` returned `False` then,
unchanged): the one live job's single terminal notification is the one its own worker emits.
`join(timeout_ms: int) -> bool` implies that request and then plain-`QThread.wait`s the thread
this controller started — no `processEvents` loop, no Qt object destroyed, nothing dependent
on GUI event delivery — and answers `True` only once that thread has exited, which is also the
child half of the contract: the TASK_13 runner terminates and reaps every child *before*
`render()` returns, so a thread that has ended owns no FFmpeg process; only then does the
controller let go of thread and worker. A timeout answers `False` and keeps the thread, worker
and child exactly as they were, so the owner may ask again. A non-integer, boolean or negative
`timeout_ms` is refused with `ValueError` before anything is asked to stop, as in
`ImportController.join`. One `threading.Lock` now guards which export is live plus the one-way
flag (and `_cleared`), so a stop request can never be raced by a submission that starts a
thread anyway: the thread is started inside the same critical section that records it.

**Owner API recorded for TASK_22b** (no owner was changed here): `request_stop()` and
`join(timeout_ms)`. `join` proves the work stopped; it does **not** deliver the job's terminal
signal, which is queued like every other signal from that thread — an owner that wants the
answer still needs its event loop, and `join` never waits for that. Untouched and still used
by the existing callers: `start`, `cancel` (the user's "stop this export": the export stops and
the controller may take another — `ui/main_window.py:1355` wires it to *Cancel Export*),
`running`, `wait_finished` and the `__del__` guard. `RenderWorker`/`RenderThread` are shared
with `PreviewController`, so they were deliberately left exactly as they are — the new contract
needed nothing in them, only the existing token. `StillController`, `SourceStepController` and
`PreviewController`'s request gating are untouched (TASK_22a2–22a4).

**Observation.** Before the change an owner had no way to stop this controller for good:
`cancel()` only set one job's token and left `start()` accepting another, and the only wait,
`wait_finished()`, is an event-pumping loop, so it could not be used as a shutdown join and its
answer said nothing about the child the render still owned. Red baseline for the new file,
measured on the pre-change tree: every check stopped at `AttributeError: 'RenderController'
object has no attribute 'request_stop'` (the `timeout_ms` check at `'join'`).

**Change.** `RenderController` in `ui/render_worker.py` only: the `_guard` lock, the `_stopping`
flag, the refusal in `start`, the two new methods, `_cleared` under the guard, and the
docstrings. No cancellation token, outcome, signal or publication rule was altered — the stop
request reuses `RenderWorker.cancel()`, so pre-publication cancellation, old-destination
protection and "no late success after cancellation" are still the exporter's own gates
(TASK_16), now asserted from the controller for a real child as well. No child registry was
added: the runner already owns each child and reaps it before returning. `docs/architecture.md`
needed no correction (its "`wait_finished()` pumps the event loop for shutdown/test use" is
still true of that method). Tests: **new** `tests/test_render_stop.py` (+6 checks), reusing
`tests/test_render_cancellation.py`'s `FakeTools`, `request_for`, `staging_files`,
`live_children`, `live_runner_threads` and `assert_reaped` rather than adding a second harness;
none of that file's 19 expectations needed adapting.

**Acceptance and evidence.**
1. *Barrier-controlled blocked worker: `request_stop()` returns without waiting, a new
   submission is rejected, active cancellation is observed, a short `join()` reports `False`
   and the worker remains owned* —
   `test_request_stop_never_waits_and_a_short_join_reports_false`: the export is held inside a
   gated render at an event only the test opens; `request_stop()` returned in **< 1 s** while
   that gate was still closed and `QThread.isRunning()` was still true (the gated render sits
   at the gate for up to 60 s, so no waiting implementation can pass this bound), the token
   that live call was handed was set (`tokens[0].is_set()`), `start()` then returned `False`
   with `len(gate.tokens) == 1` (no second render call), and `join(200)` returned `False` with
   `controller.running` still `True`, the owned thread still running, no outcome from the gate
   and nothing delivered.
   `test_a_controller_that_never_rendered_joins_at_once_and_stays_shut`: two `request_stop()`
   calls are idempotent, `join(0) is True` with nothing ever started, a later `start()` is
   refused with no render call, `join(0)` is `True` again and `threading.enumerate()` is
   unchanged. `test_join_refuses_an_unusable_timeout_before_it_stops_anything`: `-1`, `True`,
   `False`, `1.5`, `"1000"` and `None` each raise `ValueError` and leave the controller
   accepting work (the next `start()` is accepted and its token is set by a following stop).
2. *Release the barrier: `join()` returns `True`, no owned child/thread remains, repeated
   stop/join is safe; accepted active/pending jobs get at most one terminal notification,
   exactly one where the public API promises it* —
   `test_join_after_the_barrier_is_true_and_the_job_answers_exactly_once`: `join(200)` is
   `False` while the barrier holds the worker, the gate opens, `join(30_000) is True`, then
   `request_stop()` twice and `join(0) is True` twice; the job recorded exactly **one** outcome
   and it is `cancelled` (no late success); `owned.isRunning()` is false on the retained
   `QThread`, `live_runner_threads() == []` and `live_children() == set()`; after 5
   `processEvents()` pumps the controller emitted exactly `["cancelled"]` — no `finished`, no
   `failed`; nothing was published and no `*.partial.*` temporary was left.
   `test_a_stopped_controller_reaps_the_real_child_and_publishes_nothing` measures the same
   against a **real** hanging fake encoder driven by the real exporter: the child's own
   reported pid answers `os.kill` while the render runs, `join(30_000)` is `True`, and that pid
   then answers `ProcessLookupError` (terminated **and** reaped, not a zombie) with
   `/proc/self/task/*/children` empty and no runner thread left; the thread is not running and
   `join(0)` is still `True`; the destination held the user's bytes with `overwrite=True` and is
   **byte-identical** afterwards, no staging temporary remains, the chunk-join child was never
   started, and exactly one `cancelled` is delivered. `test_a_refused_submission_starts_no_render_and_answers_nothing`
   pins "at most one" from the other side: the submission refused while a job was live and the
   one refused after the stop together started no render (`len(gate.tokens) == 1`) and delivered
   nothing, while the single accepted job delivered exactly one `cancelled`.

**Checks.** Red baseline before any source edit —
`PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_render_stop.py tests/test_render_cancellation.py`
→ **6 failed / 19 passed / 6 errors in 9.71 s (exit 1)**: all six new checks were red (five at
the `AttributeError` quoted above, the `timeout_ms` one at `'join'`) — none was already green —
and the six teardown errors are both files' identical `live_runner_threads()` guard firing on
the two runner threads and the 60 s fake encoder the red real-child check had just left behind
(1 in the new file, 5 in `tests/test_render_cancellation.py`, whose own 19 checks all passed).
After the change the same command → **25 passed / 0 failed / 0 skipped in 10.11 s (exit 0)**;
it was run twice more, both times only after edits to the **new test file** (import order and
one unused name for ruff, then one docstring rewording) → **25 passed / 0 failed / 0 skipped in
10.05 s** and, on the tree as committed, **25 passed / 0 failed / 0 skipped in 10.18 s (exit
0)**. No other test file, no full suite, no extra suite, no
desktop script, no mutation runs.
`.venv/bin/python -m ruff check src/video_editor/ui/render_worker.py tests/test_render_stop.py`
→ All checks passed (exit 0). Environment: `.venv/bin/python` 3.14.10, pytest 9.2.0, ruff
0.17.6, `QT_QPA_PLATFORM=offscreen`; ffmpeg/ffprobe 8.1.3 on `PATH` were not needed, because
every child here is the `sys.executable` fake from `tests/test_render_cancellation.py`, so
nothing was skipped. `QThread`'s thread is a native Qt thread and never appears in
`threading.enumerate()`, which is why thread liveness is asserted with `QThread.isRunning()` on
the object the fixture keeps while `threading.enumerate()` carries the runner-thread claim. The
18-vs-16 `scripts/long_project_check.py` thread budget was **not** run (TASK_22c), and none of
this is a claim about a real window closing.

**Deferred findings (recorded, not investigated or fixed).**
1. No owner calls the new contract yet: `ui/main_window.py:3239-3240` still shuts the export
   down with `render_controller.cancel()` + `wait_finished(5000)`, an event-pumping wait, and
   nothing in `src/` calls `RenderController.request_stop`/`join`. Belongs to TASK_22b (owner
   wiring) and TASK_22c; this task's brief forbids touching owners.

DONE

---

## TASK_22a2 — Give PreviewController an explicit stop/join contract — DONE

**Single outcome.** `ui/render_worker.py::PreviewController` now answers the same shutdown
pair its owner was given for imports (TASK_22) and exports (TASK_22a1), and it still never
destroys a running `QThread`. `request_stop() -> None` is idempotent, never waits, and is
one-way: from that instant `start()` refuses every request **before** anything is built (no
job, no worker, no thread, no signal), the request in the waiting slot is refused and never
starts, and the render that is live is asked to stop through the very `threading.Event`
`cancel()` already uses — the token the exporter honours before each child, inside each wait
and again before publication, so setting it terminates FFmpeg rather than merely ignoring it,
and no outcome is invented here. Flag, waiting slot and token change in one critical section
(one `threading.Lock` now guards which render is live, the one waiting request and the
one-way flag, exactly as in `RenderController`), so a request can never be handed a thread
after the stop was made, and `_start_waiting` starts nothing once stopping.
`join(timeout_ms: int) -> bool` implies that request and then plain-`QThread.wait`s the thread
this controller started — no `processEvents` loop, no Qt object destroyed, nothing dependent
on GUI event delivery — and answers `True` only once that thread has exited, which is also the
child half of the contract: the TASK_13 runner terminates and reaps every child *before*
`render()` returns, so a thread that has ended owns no FFmpeg process; only then does the
controller let go of thread and worker. A timeout answers `False` and keeps the thread, worker
and child exactly as they were, so the owner may ask again. A non-integer, boolean or negative
`timeout_ms` is refused with `ValueError` before anything is asked to stop.

What the stop drops is also what it releases. `generation` is deliberately left alone — the
render still winding down keeps the identity its one `cancelled` notification depends on, and
TASK_21's result gating is untouched — while an answer whose job is to *hand something over*
(a rendered file, a failure, a progress line) is refused once the controller is going away, and
the file such a render had published is released: at once by `request_stop()` if publication
had already happened, otherwise when the refused answer would have been delivered. Only output
the request's own `PreviewCache` owns is ever released (`PreviewCache.discard` refuses a path
it did not create), the newest accepted request's destination is still never touched, and the
dropped waiting request has nothing to release because it never started and so wrote nothing.

**Owner API recorded for TASK_22b** (no owner was changed here): `request_stop()` and
`join(timeout_ms)`; `stopping` tells an owner whether anything will still be accepted. A
submission refused after the stop returns **`0`**, which is never a request identity (the
first accepted request of a controller is `1`), and a refusal leaves `generation` alone so it
cannot silently invalidate the request that is still winding down. `join` proves the work
stopped; it does **not** deliver the job's queued terminal signal — an owner that wants the
answer still needs its event loop, and `join` never waits for that. Notification contract:
the render the stop cancels still gets exactly one `cancelled` (its only emission point), and
a submission that was refused or dropped gets none. Untouched and still used by the existing
callers: `start` (supersede into the one waiting slot), `cancel` (the user's "stop this
preview", leaves the controller able to take another — `ui/main_window.py:1487`, `:2400`),
`invalidate` (`ui/main_window.py:2542`), `running`, `pending`, `generation`, `wait_finished`,
and `stop()` — which is now `request_stop()` + `join(10_000)` and therefore one-way, so
`MainWindow.closeEvent`'s `preview_controller.stop()` (`ui/main_window.py:3287`) keeps working
and now also releases the dropped render's owned output; the private `_settle` it used, which
let go of a thread that had not stopped, is gone. `StillController`, `SourceStepController`,
`RenderController` and `RenderWorker`/`RenderThread` are untouched (22a1, 22a3, 22a4).

**Observation.** Before the change an owner had no way to stop this controller for good:
`cancel()` only set one render's token and left `start()` accepting another, `invalidate()`
emptied the mailbox but kept the controller open, and the only waits were `wait_finished()`
(an event-pumping loop, not a shutdown join) and `stop()` → `_settle`, which cleared
`_thread`/`_worker` **even when the wait timed out**, abandoning a running `QThread` and
saying nothing about whether the render stopped. Red baseline for the new file, measured on
the pre-change tree: **9 failed / 23 passed / 5 errors in 25.13 s** — every one of the nine
new checks was red, each at its first call into the missing contract (`request_stop`, `join`
or `stopping`), the observed form being
`AttributeError: 'PreviewController' object has no attribute 'request_stop'` (quoted from the
real-child check) and `... has no attribute 'join'` (quoted from the old-`stop()` check, which
failed after `stop()` had already returned); the five errors come from
this file's own `at_gate` teardown, which calls that missing `request_stop`, and from the
child/thread guard reporting what the red checks had just left behind.
`tests/test_preview_generation.py`'s 23 checks all passed there and none of its expectations
needed adapting.

**Change.** `PreviewController` in `ui/render_worker.py` only: the `_guard` lock, the
`_stopping` flag and the `stopping` property, the refusal in `start` (returning `0`), the two
new methods, the `_release_output` helper, the stopping checks in the four `_deliver_*` gates
and in `_start_waiting`, `_discard_output` taking the request (and reading the waiting slot
under the guard), `stop()` expressed as the pair, `_settle` removed, and the docstrings. No
cancellation token, generation rule, signal or publication rule was altered — the stop reuses
`RenderWorker.cancel()`, so pre-publication cancellation, old-destination protection and "no
late success after cancellation" stay the exporter's own gates (TASK_16). No child registry
was added: the runner already owns each child and reaps it before returning.
`docs/architecture.md` needed no correction (its "`wait_finished()` pumps the event loop for
shutdown/test use" is still true of that method, and it makes no statement about the preview
controller's shutdown). Tests: **new** `tests/test_preview_stop.py` (+9 checks), reusing
`tests/test_preview_generation.py`'s `_GatedRender`, `_await_render` and `_stub_job` and
`tests/test_render_cancellation.py`'s `FakeTools`, `request_for`, `live_children`,
`live_runner_threads`, `assert_reaped` and `staging_files` rather than adding a second harness.

**Acceptance and evidence.**
1. *Barrier-controlled blocked worker: `request_stop()` returns without waiting, a new
   submission is rejected, active cancellation is observed, a short `join()` reports `False`
   and the worker remains owned* —
   `test_request_stop_never_waits_and_a_short_join_reports_false`: the render is held inside
   the gated fake at an event only this file opens; `request_stop()` returned in **< 1 s**
   while that gate was still closed (`gate.calls[0].gate.is_set()` false) and
   `owned.isRunning()` was still true (the gate would be held for up to 60 s, so no waiting
   implementation can pass this bound), the token that live call was handed was set
   (`calls[0].token.is_set()`), `start()` then returned `0` with `len(gate.calls) == 1` (no
   second render) and `controller.generation` unchanged (the refusal does not re-number the
   live request), and `join(200)` returned `False` with `controller.running` still `True`, the
   owned `QThread` still running, the gated call's `returned` event unset, and nothing
   delivered (`notes == []`);
   `test_a_controller_that_never_rendered_joins_at_once_and_stays_shut` (two `request_stop()`
   calls are idempotent, `join(0) is True` with nothing ever started, a later `start()` is
   refused with no render call, `join(0)` is `True` again and `threading.enumerate()` is
   byte-for-byte the same list as before);
   `test_join_refuses_an_unusable_timeout_before_it_stops_anything` (`-1`, `True`, `False`,
   `1.5`, `"1000"` and `None` each raise `ValueError` and leave `stopping` false, so the next
   `start()` is accepted and a following stop sets that render's token).
2. *Release the barrier: `join()` returns `True`, no owned child/thread remains, repeated
   stop/join is safe; accepted active/pending jobs get at most one terminal notification, with
   exactly one where the public API promises it* —
   `test_join_after_the_barrier_is_true_and_the_job_answers_exactly_once`: `join(200)` is
   `False` while the barrier holds the worker, the gate opens, `join(30_000) is True`, then
   `request_stop()` twice and `join(0) is True` twice; `owned.isRunning()` is false on the
   retained `QThread`, `live_runner_threads() == []` and `live_children() == set()`; `notes`
   was **still empty** after the `True` join (join delivered nothing itself), and after 5
   `processEvents()` pumps exactly `[("cancelled", generation)]` — one terminal notification,
   no `finished`, no `failed`, no second `cancelled`; nothing was published.
   `test_a_stopped_controller_terminates_and_reaps_the_real_child_it_owns` measures the same
   against a **real** hanging fake encoder driven by the real exporter: the child's own
   reported pid answers `os.kill` while the render runs, `join(30_000)` is `True`, and that pid
   then answers `ProcessLookupError` (terminated **and** reaped, not a zombie), with
   `/proc/self/task/*/children` empty and no `process-runner-*` thread left; the thread is not
   running, `join(0)` is still `True`, no destination file and no `*.partial.*` temporary of
   the cache's exist, and exactly one `cancelled` is delivered.
   `test_a_dropped_pending_request_and_a_refusal_answer_nothing` pins the "at most one" half:
   a request that had taken the waiting slot is cleared by the stop (`pending` false) and never
   starts — `gate.names() == ["preview.mp4"]`, no file for its destination — and the submission
   made after the stop is refused with `0` and no render call; after the barrier opens and
   `join(30_000)` is `True`, **nothing at all** is delivered (`notes == []`), because the render
   that was live had been superseded by the waiting request and TASK_21's identity gating,
   which the stop leaves working, drops that answer.
   *Clear pending, cancel active, release only owned output* —
   `test_a_stopped_controller_releases_its_dropped_output_and_keeps_everything_else`: render A
   is published, answered and accepted (the preview its owner holds and plays, still registered
   in the cache); render B, already past publication when the stop reaches it
   (`honours_token = False`, the honest race TASK_21 gates), is the dropped one. `request_stop()`
   removes B's file and its cache entry at once, before any event delivery, while A's file is
   byte-identical and still registered, and `my-export.mp4` in the same cache directory keeps
   its bytes with `cache.owns(...) is False` and `cache.discard(...) is False`; `join(30_000)`
   is then `True` and pumping delivers still only A's one `finished`.
   `test_a_stopped_controller_lets_a_file_it_never_own_outlive_the_stop`: a published output
   with no cache recorded keeps its bytes at the stop, after the `True` join and after the
   refused answer is finally delivered, and leaves no temporary behind.
   `test_the_ordinary_stop_call_still_ends_the_render_it_is_handed` covers the old caller:
   `stop()` ends the render thread, `join(0)` is `True`, and the controller afterwards refuses
   work (`start()` → `0`) and delivers exactly one `cancelled`.

**Checks.** Red baseline before any source edit —
`PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_preview_stop.py tests/test_preview_generation.py`
→ **9 failed / 23 passed / 0 skipped / 5 errors in 25.13 s** (counts and reasons above). After
the change the same command → **32 passed / 0 failed / 0 skipped in 25.73 s**; it was run twice
more, once after an edit to the **new test file only** (an unused import and an unused helper
argument removed for ruff) → **32 passed / 0 failed / 0 skipped in 25.01 s**, and once on the
tree as committed (after a docstring reformat of `_begin`) → **32 passed / 0 failed / 0 skipped
in 25.73 s, exit 0**. No other test file, no full suite, no extra suite, no desktop script, no
mutation runs. `.venv/bin/python -m ruff check src/video_editor/ui/render_worker.py
tests/test_preview_stop.py` → All checks passed (exit 0). Environment: `.venv/bin/python`
3.14.10, pytest 9.2.0, ruff 0.17.6, `QT_QPA_PLATFORM=offscreen`; ffmpeg/ffprobe 8.1.3 on `PATH`
were present and nothing was skipped — the real-exporter check drives the `sys.executable` fake
tools of `tests/test_render_cancellation.py`, and the remaining checks use the gated fake
render. `QThread`'s thread is a native Qt thread and never appears in `threading.enumerate()`,
which is why thread liveness is asserted with `QThread.isRunning()` on the object the fixture
keeps while `threading.enumerate()` carries the runner-thread claim. The 18-vs-16
`scripts/long_project_check.py` thread budget was **not** run (TASK_22c), and none of this is a
claim about a real window closing.

**Deferred findings (recorded, not investigated or fixed).**
1. No owner calls the new pair yet: `ui/main_window.py:3287` still shuts the preview down with
   `preview_controller.stop()`, whose `join` answer nobody reads, and nothing in `src/` calls
   `PreviewController.request_stop`/`join`. Belongs to TASK_22b (owner wiring) and TASK_22c;
   this task's brief forbids touching owners.
2. `MainWindow._shutdown_preview` keeps closing after that `stop()` whether or not its 10 s
   wait timed out, and then runs `preview_cache.close()`/`prune_orphans()`
   (`ui/main_window.py:3294-3295`): a render still live at that point could still publish into
   a directory the window has just freed. Observed from reading the sequence, not reproduced;
   the owner-side ordering belongs to TASK_22b/22c.

DONE

---

## TASK_22a3 — Give StillController an explicit stop/join contract — DONE

**Single outcome.** `ui/render_worker.py::StillController` now answers the same shutdown pair its
owner was given for imports (TASK_22), exports (TASK_22a1) and composition previews (TASK_22a2),
and it still never destroys a running `QThread`. `request_stop() -> None` is idempotent, never
waits, and is one-way: from that instant `request()` refuses every request **before** anything is
queued (no mailbox entry, no wake-up of the worker's loop, no decode and no thread) and hands back
`0`, which is never a request identity, leaving `generation` alone so the decode still winding down
keeps the identity its answer depends on; what the worker had queued is closed and the decode that
is running is asked to stop through the very `threading.Event` its cancellation token already is -
the token `extract_composition_still` honours inside TASK_13/TASK_17's runner - so setting it ends
the FFmpeg child instead of merely ignoring it, and no outcome is invented here. Flag, mailbox and
token change in one step (one small `threading.Lock` guards the one-way flag together with the
refusal in `request()`; the mailbox itself stays guarded by TASK_20's `_mailbox` lock, which is what
makes "which decode is running" a fact). This worker's thread is **persistent** - it is started
once, outlives every request and parks in `exec()` - so emptying the mailbox cannot end it:
`request_stop()` also calls `QThread.quit()`, the wake-up that makes the parked loop leave without
interrupting a decode that is winding down, and a stop that arrives before the loop ever started is
remembered by Qt and ends it when it starts. `busy` is cleared by the stop because nothing else
would ever clear it. `join(timeout_ms: int) -> bool` implies that request and then
plain-`QThread.wait`s the thread on the calling thread - no `processEvents` loop, no Qt object
destroyed, nothing dependent on GUI event delivery - and answers `True` only once that thread has
exited, which is also the child half of the contract: the runner terminates and reaps every child
**before** the decode returns, so a thread that has ended owns no FFmpeg process. A timeout answers
`False` and keeps the thread, the worker and the child it owns exactly as they were, so the owner
may ask again; a running `QThread` is never let go of. A non-integer, boolean or negative
`timeout_ms` is refused with `ValueError` before anything is asked to stop, as in
`ImportController.join`.

**Owner API recorded for TASK_22b** (no owner was changed here): `request_stop()`,
`join(timeout_ms)` and the `stopping` property. `join` proves the work stopped; it does **not**
deliver the request's queued answer - an owner that wants that answer still needs its event loop,
and `join` never waits for it. Notification contract: a decode the stop cancelled answers **nothing**
(no picture, no failure - the promise the still path already makes), a queued request the stop
closes answers nothing, a request refused after the stop answers nothing, and an accepted request
that is not superseded or stopped gets exactly one answer. `shutdown()` - what `MainWindow.closeEvent`
still calls (`ui/main_window.py:3288`) - is now `request_stop()` + `join(5_000)`, so it keeps
working, is one-way, and no longer lets go of a thread that had not stopped. Untouched and still
used by the existing callers: `request`, `invalidate`, `generation`, `busy`, `wait_idle`, the
`finished`/`failed` signals and the `__del__` guard; `StillController` has no `cancel`/`stop`/
`running` members and none was removed. `StillWorker` (mailbox, `invalidate`, `stop`, token) and
`WorkerThread` were left exactly as they are - the new contract needed nothing in them, only the
existing token and lock. `SourceStepController`, `RenderController`, `PreviewController` and
`MainWindow` are untouched (22a1, 22a2, 22a4, 22b).

**Observation.** Before the change an owner had no way to stop this controller for good:
`invalidate()` emptied the mailbox but kept the controller open, `shutdown()` neither refused later
requests nor said whether its 5 s wait had ended the thread, and `wait_idle()` is an event-pumping
loop that could not be used as a shutdown join. Red baseline for the new file, measured on the
pre-change tree: **8 failed / 2 passed / 6 errors in 2.73 s (exit 1)** - all eight new checks were
red at their first call into the missing contract, seven at
`AttributeError: 'StillController' object has no attribute 'request_stop'` and the timeout check at
`... has no attribute 'join'`; **none was already green**. The six errors are this file's own
`at_gate` teardown calling that missing `request_stop`, plus the real-child check's guard reporting
what the red check left behind (`['process-runner-stderr', 'process-runner-stdout']` and the 60 s
fake tool). `tests/test_still_mailbox.py`'s 2 checks passed there and none of its expectations
needed adapting. (The first baseline run of the new file was invalid because of a bug in the new
fixture itself - `_next()` applied twice, giving `'Fraction' object has no attribute 'get'` - so the
test file was corrected and the red baseline re-measured; the numbers above are the corrected
measurement.)

**Change.** `StillController` in `ui/render_worker.py` only: the `_guard` lock, the `_stopping` flag
and the `stopping` property, the refusal in `request()` (returning `0` under the guard),
`request_stop()`, `join()`, `shutdown()` expressed as the pair, and the docstrings. No mailbox rule,
generation rule, cancellation token, signal or delivery rule was altered - the stop reuses
`StillWorker.stop()`, so TASK_20's one-active-one-latest mailbox and TASK_17's "a stopped decode
answers nothing" stay the worker's own gates, now asserted from the controller. No child registry
was added: the runner already owns each child and reaps it before returning. `docs/architecture.md`
needed no correction (its still-frame paragraph's mailbox/`exec()` description and its TASK_22
importer paragraph's `request_stop`/`join` statement are both still true as written). Tests: **new**
`tests/test_still_stop.py` (+8 checks), reusing `tests/test_still_mailbox.py`'s `_BlockingDecode`,
`_record`, `_next`, `_delivered` and `PROJECT` and `tests/test_picture_cancellation.py`'s
`FakeTools`, `placeholder`, `pid_alive`, `wait_until_gone`, `assert_reaped`, `live_children` and
`live_runner_threads` rather than adding a second harness.

**Acceptance and evidence.**
1. *Barrier-controlled blocked worker: `request_stop()` returns without waiting, a new submission is
   rejected, active cancellation is observed, a short `join()` reports `False` and the worker remains
   owned* —
   `test_request_stop_never_waits_and_a_short_join_reports_false`: the decode is held inside the fake
   at a gate only this file opens; `request_stop()` returned in **< 1 s** while that gate was still
   closed (`decode.gate.is_set()` false) and `QThread.isRunning()` was still true (the gate is held
   for as long as the file likes, so no waiting implementation can pass this bound), the token that
   live decode was handed was already set (`decode.tokens[0].is_set()`, without waiting), `stopping`
   was true and `busy` false; `request()` then returned `0` with `worker.pending is False`,
   `generation` unchanged, `decode.started == [1/4]` (no new decode) and `controller._thread is
   owned` (no new thread); `join(200)` returned `False` with the owned thread still running,
   `controller._thread is owned`, the decode's `settled` queue empty and nothing delivered.
   `test_join_refuses_an_unusable_timeout_before_it_stops_anything`: `-1`, `True`, `False`, `1.5`,
   `"1000"` and `None` each raise `ValueError` and leave `stopping` false and the thread running, so
   the next `request()` is accepted and a following stop sets that decode's token.
   `test_a_controller_that_never_decoded_still_joins_its_thread`: two `request_stop()` calls are
   idempotent, `join(30_000)` is `True` for a thread that was never given work, `isFinished()` is
   true, a later `request()` returns `0` with `decode.started == []` and the thread neither running
   nor restarted, `generation` is still `0`, `busy` false, `live_runner_threads() == []`,
   `live_children() == set()` and `threading.enumerate()` is the same list as before.
2. *Release the barrier: `join()` returns `True`, no owned child/thread remains, repeated stop/join is
   safe; accepted active/pending jobs get at most one terminal notification, with exactly one where
   the public API promises it* —
   `test_join_after_the_barrier_is_true_and_leaves_nothing_owned`: `join(200)` is `False` while the
   barrier holds the decode, the gate opens, `join(30_000)` is `True` with `generation` unchanged,
   then `request_stop()` twice and `join(0)` is `True` twice; `owned.isRunning()` is false and
   `owned.isFinished()` true on the retained `QThread`, `live_runner_threads() == []`,
   `live_children() == set()` and `threading.enumerate()` the same list as at the start; the decode
   came back as `("cancelled", 1/4)` and was the only decode ever run; a request refused after the
   join woke nothing, restarted nothing and reached no decoder; after 5 `processEvents()` pumps the
   controller emitted **nothing** - no picture and no failure for a stop its owner asked for, and
   `join` had delivered nothing itself.
   `test_a_stopped_controller_terminates_and_reaps_the_real_child_it_owns` measures the same against
   a **real** `extract_composition_still` driven by the hanging fake `ffmpeg` of
   `tests/test_picture_cancellation.py`: the child's own reported pid answers `os.kill` while the
   decode runs, `request_stop()` returned in **< 1 s** with the thread still running, that pid was
   gone within the runner's own 1 s bound (`wait_until_gone`), `join(30_000)` is `True`, and the pid
   then answers `ProcessLookupError` (`assert_reaped`: terminated **and** reaped, not a zombie) with
   `/proc/self/task/*/children` empty and no `process-runner-*` thread left; the thread is not
   running, `join(0)` is still `True`, exactly one decode child was ever started, and pumping
   delivered nothing.
   `test_a_stop_closes_the_queued_request_and_it_never_decodes` pins the "at most one" half for the
   pending job: a request that had taken the mailbox's one slot (`worker.pending` true, no second
   decode) is closed by the stop (`worker.pending` false, `generation` left at that request), the
   submission made after the stop is refused with `0`, and after the barrier opens and
   `join(30_000)` is `True` that queued request never decoded (`decode.started == [1/4]`,
   `decode.cancelled == [1/4]`, `decode.completed == []`) and **nothing at all** was delivered.
   `test_an_answer_accepted_before_the_stop_is_delivered_exactly_once` is the "exactly one where the
   public API promises it" case: the accepted request answered before its owner asked to stop, so
   exactly `[("finished", generation)]` arrived, and after `request_stop()`, `join(30_000) is True`,
   a second `request_stop()` and `join(0) is True` another pump delivered nothing more.
   `test_the_ordinary_shutdown_call_still_ends_the_decode_it_is_handed` covers the old caller: the
   gate opens only when that decode's token is set, i.e. `shutdown()` is handed a decode that is
   still running, and it returns with `isRunning()` false and `isFinished()` true, `join(0) is True`,
   `stopping` true, the request refused with `0`, the decode recorded as cancelled, and nothing
   delivered.

**Checks.** Red baseline before any source edit —
`PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_still_stop.py tests/test_still_mailbox.py`
→ **8 failed / 2 passed / 0 skipped / 6 errors in 2.73 s (exit 1)** (counts and reasons above).
After the change the same command → **10 passed / 0 failed / 0 skipped in 2.99 s (exit 0)**, and
again on the tree as it now stands after the new file's ruff fixes and two added assertions →
**10 passed / 0 failed / 0 skipped in 2.99 s (exit 0)**. Because that command was not stable across
processes it was repeated: **9 runs of the identical command gave 5 green (10 passed, ~3 s) and 4
"1 failed / 9 passed" (~31 s), and in each of those 4 the only failure was the pre-existing mailbox
check of deferred finding 1 - this task's 8 checks passed in all 9 runs.** Isolating that:
`tests/test_still_mailbox.py` alone was run 8 times with this change and 8 times with the source
change stashed → **8/8 green (2 passed in ~2.25 s) both ways**, so this change does not destabilise
it. No other test file was run as part of verification, no full suite, no extra suite, no desktop
script, no mutation runs; the two extra files named in deferred finding 1 were run only as the
control that identifies that pre-existing failure as not this task's.
`.venv/bin/python -m ruff check src/video_editor/ui/render_worker.py tests/test_still_stop.py`
→ All checks passed (exit 0). Environment: `.venv/bin/python` 3.14.10, pytest 9.2.0, ruff 0.17.6,
`QT_QPA_PLATFORM=offscreen`; ffmpeg/ffprobe 8.1.3 were on `PATH` and nothing was skipped - the
real-child check drives the `sys.executable` fake tool, so its children are measured rather than
emulated. `QThread`'s thread is a native Qt thread and never appears in `threading.enumerate()`,
which is why thread liveness is asserted with `isRunning()`/`isFinished()` on the object the fixture
keeps while `threading.enumerate()` carries the runner-thread claim. The 18-vs-16
`scripts/long_project_check.py` thread budget was **not** run (TASK_22c), and none of this is a claim
about a real window closing.

**Deferred findings (recorded, not investigated or fixed).**
1. **Pre-existing, order-dependent failure in `tests/test_still_mailbox.py`** (TASK_20's file, not
   this task's): `test_a_replacement_offered_during_a_take_survives_it_and_stops_the_superseded_decode`
   fails `assert slot.taking.wait(MEET_TIMEOUT)` at `tests/test_still_mailbox.py:205` ("the take
   never reached the clearing of the slot") after a 30 s stall when another still test file has run
   before it in the same process. Measured at pure HEAD (`8264546`, working tree unchanged):
   `pytest -q tests/test_still_generation.py tests/test_still_mailbox.py` → **2 of 6 runs failed that
   way (34.4 s)**, while that mailbox file alone passed 8/8 there and 8/8 with this change. Symptom
   and evidence only: the test arms its `_TakePausable` trap two statements after `request()` has
   already posted the queued turn, with no barrier between the wake-up and the arming, so a worker
   thread that completes the take first leaves the trap unarmed. Fixing that ordering belongs to
   TASK_20's file / a reviewer decision, not here; this task changed no mailbox expectation.
2. No owner calls the new pair yet: `ui/main_window.py:3288` still shuts the stills down with
   `still_controller.shutdown()`, whose `join` answer nobody reads, and nothing in `src/` calls
   `StillController.request_stop`/`join`. Belongs to TASK_22b (owner wiring) and TASK_22c; this
   task's brief forbids touching owners.
3. `StillController._deliver` (`ui/render_worker.py`) is gated on generation only, so an answer a
   decode produced **before** a stop can still be handed over after it; what refuses such an answer is
   the window's own request identity (TASK_20b, `ui/main_window.py:2804`), and owner-side
   disconnection is TASK_22b's. Reading of the sequence, not reproduced; no delivery rule was changed
   here.

DONE

---

## TASK_22a4 — Give SourceStepController an explicit stop/join contract — DONE

**Single outcome.** `ui/render_worker.py::SourceStepController` now answers the same shutdown
pair its owner was given for imports (TASK_22), exports (TASK_22a1), composition previews
(TASK_22a2) and still frames (TASK_22a3), and it still never destroys a running `QThread`.
`request_stop() -> None` is idempotent, never waits, and is one-way: from that instant
`request()` refuses every request **before** anything is queued (no mailbox entry, no wake-up
of the worker's loop, no index read, no decode and no thread) and hands back `0`, which is
never a request identity, leaving `generation` and `busy` alone so the step still winding down
keeps the identity its answer depends on; the newest step intent the worker had queued is
discarded and the step that is running is asked to stop through the very `threading.Event` its
cancellation token already is — the token `FrameIndex` honours for its bounded window read
(TASK_20c's `set_cancel`) and `extract_source_still` honours inside the runner (TASK_17), so
setting it ends those children instead of merely ignoring them, and no outcome is invented
here. Flag, mailbox and token change in one step (one small `threading.Lock` guards the one-way
flag together with the refusal in `request()`; the mailbox itself stays guarded by TASK_20c's
`_mailbox` lock, which is what makes "which step is running" a fact), so a request can never
slip a queued wake-up past the stop. This worker's thread is **persistent** — started once,
parking in `exec()` between steps — so emptying the mailbox cannot end it: `request_stop()`
also calls `QThread.quit()`, the wake-up that makes the parked loop leave without interrupting
a step that is winding down, and a stop arriving before the loop started is remembered by Qt.
`busy` is cleared by the stop because nothing else would ever clear it.
`join(timeout_ms: int) -> bool` validates first (a non-integer, boolean or negative
`timeout_ms` is refused with `ValueError` before anything is asked to stop, as in
`ImportController.join`), implies that request, then plain-`QThread.wait`s the thread on the
calling thread — no `processEvents` loop, no Qt object destroyed, nothing dependent on GUI
event delivery — and answers `True` only once that thread has exited, which is also the child
half of the contract: the runner terminates and reaps every child **before** the index read or
the decode returns, so a thread that has ended owns no FFmpeg process. A timeout answers
`False` and keeps the thread, the worker and the child it owns exactly as they were, so the
owner may ask again; a running `QThread` is never let go of.

**Owner API recorded for TASK_22b** (no owner was changed here): `request_stop()`,
`join(timeout_ms)` and the `stopping` property. `join` proves the work stopped; it does **not**
deliver the request's queued answer — an owner that wants that answer still needs its event
loop, and `join` never waits for it. Notification contract: a step the stop cancelled answers
**nothing** (no picture and no `SourceStepProblem` — the promise the source-step path already
makes), a queued intent the stop discards answers nothing, a request refused after the stop
answers nothing, and an accepted request that is not superseded or stopped gets exactly one
answer. `shutdown()` — what `MainWindow.closeEvent` still calls (`ui/main_window.py:3289`) — is
now `request_stop()` + `join(5_000)`, so it keeps working, is one-way, and no longer lets go of
a thread that had not stopped; its old caller in `_shutdown_preview` and the window's
`_void_source_step()` withdrawal (`ui/main_window.py:2736`) are untouched. Untouched and still
used by the existing callers: `request`, `invalidate`, `generation`, `busy`, `wait_idle`, the
`finished`/`failed` signals and the `__del__` guard. `SourceStepWorker` (mailbox, `invalidate`,
`stop`, token, index cache) and `WorkerThread` were left exactly as they are — the new contract
needed nothing in them, only the existing token and lock. `MainWindow`, `StillController`,
`PreviewController`, `RenderController` and `StreamPreviewController` are untouched.

**Observation.** Before the change an owner had no way to stop this controller for good:
`invalidate()` emptied the mailbox but kept the controller open, `shutdown()` neither refused
later requests nor said whether its 5 s wait had ended the thread (it skipped the wait
entirely when the thread looked idle), and `wait_idle()` is an event-pumping loop that could
not be used as a shutdown join. Red baseline for the new file, measured on the pre-change tree:
**8 failed / 4 passed / 0 skipped / 6 errors in 13.62 s (exit 1)** — all eight new checks were
red at their first call into the missing contract and **none was already green**: six at
`AttributeError: 'SourceStepController' object has no attribute 'request_stop'` and the
timeout check and the `shutdown()` check at `... has no attribute 'join'` (that one after the
old bounded-wait path had already returned). The six errors are at teardown: five are the
`at_gate` fixture's own cleanup calling that missing `request_stop`, the sixth is the child and
thread guard reporting what a red check left behind.
`tests/test_source_step_mailbox.py`'s 4 checks passed there and none of its expectations needed
adapting — this change touches no mailbox rule.

**Change.** `SourceStepController` in `ui/render_worker.py` only: the `_guard` lock, the
`_stopping` flag and the `stopping` property, the refusal in `request()` (returning `0` under
the guard), `request_stop()`, `join()`, `shutdown()` expressed as the pair, and the docstrings.
No mailbox rule, generation rule, cancellation token, index cache, signal or delivery rule was
altered — the stop reuses `SourceStepWorker.stop()`, so TASK_20c's one-active-one-latest
mailbox and "a stopped step answers nothing" stay the worker's own gates, now asserted from the
controller. No child registry was added: the runner already owns each child and reaps it before
returning. `docs/architecture.md` needed no correction (it makes no statement about the
source-step controller's shutdown; its TASK_22 `request_stop`/`join` paragraph is about
`media/importer.py` and is still true as written). Tests: **new** `tests/test_source_step_stop.py`
(+8 checks), reusing `tests/test_source_step_mailbox.py`'s `_BlockedStepDecode`, `_record`,
`_next`, `_delivered` and `_stepping_project` and `tests/test_picture_cancellation.py`'s
`FakeTools`, `placeholder`, `pid_alive`, `wait_until_gone`, `assert_reaped`, `live_children` and
`live_runner_threads` rather than adding a second harness.

**Acceptance and evidence.**
1. *Barrier-controlled blocked worker: `request_stop()` returns without waiting, a new
   submission is rejected, active cancellation is observed, a short `join()` reports `False`
   and the worker remains owned* —
   `test_request_stop_never_waits_and_a_short_join_reports_false`: one step held inside the
   fake decoder at a gate only this file opens (the request it named, `(c_va, 3/25)`, comes from
   a real `FrameIndex` read of a real fixture); `request_stop()` returned in **< 1 s** while
   that gate was still closed (`decode.gate.is_set()` false) and `QThread.isRunning()` was still
   true (the gate is held for as long as the file likes, so no waiting implementation can pass
   this bound), the token that live step was handed was already set (`decode.tokens[0].is_set()`,
   without waiting), `stopping` was true and `busy` false; `request()` then returned `0` with
   `worker.pending is False`, `generation` unchanged, `decode.started == [(c_va, 3/25)]` (no new
   step) and `controller._thread is owned` (no second thread, and the persistent one was neither
   woken nor restarted); `join(200)` returned `False` with the owned thread still running,
   `controller._thread is owned`, the gated step's `settled` queue empty and nothing delivered.
   `test_join_refuses_an_unusable_timeout_before_it_stops_anything`: `-1`, `True`, `False`,
   `1.5`, `"1000"` and `None` each raise `ValueError` and leave `stopping` false and the thread
   running, so the next `request()` is accepted and a following stop sets that step's token.
   `test_a_controller_that_never_stepped_still_joins_its_thread`: two `request_stop()` calls are
   idempotent, `join(30_000)` is `True` for a thread that was never given work, `isFinished()` is
   true, a later `request()` returns `0` with `decode.started == []` and the thread neither
   running nor restarted, `generation` is still `0`, `busy` false, `live_runner_threads() == []`,
   `live_children() == set()` and no thread name was added to `threading.enumerate()`.
2. *Release the barrier: `join()` returns `True`, no owned child/thread remains, repeated
   stop/join is safe; accepted active/pending jobs get at most one terminal notification, with
   exactly one where the public API promises it* —
   `test_join_after_the_barrier_is_true_and_leaves_nothing_owned`: `join(200)` is `False` while
   the barrier holds the step, the gate opens, `join(30_000)` is `True` with `generation`
   unchanged, then `request_stop()` twice and `join(0)` is `True` twice; `owned.isRunning()` is
   false and `owned.isFinished()` true on the retained `QThread`, `live_runner_threads() == []`,
   `live_children() == set()`, no thread name outlived the join and no PySide `Dummy-*` entry
   (the worker thread's own entry in `threading.enumerate()`, present while it runs Python)
   remained; the step came back as `("cancelled", (c_va, 3/25))` and was the only step ever
   run; a request refused after the join woke nothing, restarted nothing and reached no decoder;
   after 5 `processEvents()` pumps the controller emitted **nothing** — no picture and no failure
   for a stop its owner asked for, and `join` had delivered nothing itself.
   `test_a_stopped_controller_terminates_and_reaps_the_real_child_it_owns` measures the same
   against a **real** source step whose bounded index read runs on the hanging fake `ffmpeg` of
   `tests/test_picture_cancellation.py`: the child's own reported pid answers `os.kill` while the
   step runs, `request_stop()` returned in **< 1 s** with the thread still running, that pid was
   gone within the runner's own 1 s bound (`wait_until_gone`), `join(30_000)` is `True`, and the
   pid then answers `ProcessLookupError` (`assert_reaped`: terminated **and** reaped, not a
   zombie) with `/proc/self/task/*/children` empty and no `process-runner-*` thread left; the
   thread is not running, `join(0)` is still `True`, no decode child was ever started
   (`call_count("decode") == 0`), and pumping delivered nothing.
   `test_a_stop_drops_the_queued_step_and_it_never_decodes` pins the "at most one" half for the
   pending intent: a request that had taken the mailbox's one slot (`worker.pending` true, no
   second step) is discarded by the stop (`worker.pending` false, `generation` left at that
   request), the submission made after the stop is refused with `0`, and after the barrier opens
   and `join(30_000)` is `True` that queued intent never stepped (`decode.started == [asked]`,
   `decode.cancelled == [asked]`, `decode.completed == []`) and **nothing at all** was delivered.
   `test_an_answer_accepted_before_the_stop_is_delivered_exactly_once` is the "exactly one where
   the public API promises it" case: the accepted request answered before its owner asked to
   stop, so exactly `[("finished", generation)]` arrived, and after `request_stop()`,
   `join(30_000) is True`, a second `request_stop()` and `join(0) is True` another pump delivered
   nothing more.
   `test_the_ordinary_shutdown_call_still_ends_the_step_it_is_handed` covers the old caller: the
   gate opens only when that step's token is set, i.e. `shutdown()` is handed a step that is
   still running, and it returns with `isRunning()` false and `isFinished()` true,
   `join(0) is True`, `stopping` true, the next request refused with `0`, the step recorded as
   cancelled, and nothing delivered.

**Checks.** Red baseline before any source edit —
`PYTHONPATH=src:tests QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
tests/test_source_step_stop.py tests/test_source_step_mailbox.py` → **8 failed / 4 passed /
0 skipped / 6 errors in 13.62 s (exit 1)** (counts and reasons above; `tests/` is already on
`sys.path` through pytest's own rootdir insertion, so the named `PYTHONPATH=src` form imports
the same modules). After the change, the command exactly as named in the task —
`PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
tests/test_source_step_stop.py tests/test_source_step_mailbox.py` → **12 passed / 0 failed /
0 skipped in 14.33 s (exit 0)**; the one run before that was **1 failed / 11 passed**, and the
failure was this file's own thread-name assertion, which assumed a PySide `Dummy-*` entry
would still be present in `threading.enumerate()` after the join — measured in a throwaway probe
that that entry exists only while Python code runs on the worker thread — so the check was
corrected to "no thread name this controller could have started outlived the join, and no
worker thread entry remains", and the pair was rerun to establish the check passes. On the tree
as committed, after one cosmetic rename of an unused unpacked name in the new file, the same
named command → **12 passed / 0 failed / 0 skipped in 14.05 s (exit 0)**. No other
test file, no full suite, no extra suite, no desktop script, no mutation runs, no repeated green
runs. `.venv/bin/python -m ruff check src/video_editor/ui/render_worker.py
tests/test_source_step_stop.py` → All checks passed (exit 0). Environment: `.venv/bin/python`
3.14.10, pytest 9.2.0, ruff 0.17.6, `QT_QPA_PLATFORM=offscreen`; ffmpeg/ffprobe 8.1.3 on `PATH`
were used (the eight new checks drive a real `FrameIndex` over a real FFV1 fixture, and one
drives the fake `ffmpeg` child), and nothing was skipped. `QThread`'s thread is a native Qt
thread, which is why thread liveness is asserted with `isRunning()`/`isFinished()` on the object
the fixture keeps, while `threading.enumerate()` and `/proc/self/task/*/children` carry the
runner-thread and child claims. The known `tests/test_still_mailbox.py:205` take-pause race
(recorded at TASK_22a3, same shape in TASK_20c's file) did **not** fire in this run: all four
`tests/test_source_step_mailbox.py` checks passed. The 18-vs-16 `scripts/long_project_check.py`
thread budget was **not** run (TASK_22c), and none of this is a claim about a real window
closing.

**Deferred findings (recorded, not investigated or fixed).**
1. No owner calls the new pair yet: `ui/main_window.py:3289` still shuts the source steps down
   with `source_step_controller.shutdown()`, whose `join` answer nobody reads, and nothing in
   `src/` calls `SourceStepController.request_stop`/`join`. Belongs to TASK_22b (owner wiring)
   and TASK_22c; this task's brief forbids touching owners.
2. `SourceStepController.__del__` (and `StillController.__del__`, same shape) waits 5 s and then
   lets the `WorkerThread` wrapper go, so a step that outlives that wait leaves a running
   `QThread` with no owner (`ui/render_worker.py`, the two `__del__` guards). Reading of the
   sequence, not reproduced; no `__del__` path was changed here, and owner-side shutdown ordering
   is TASK_22b/22c.

DONE

---

## TASK_22a5 — Give RelinkController an explicit stop/join contract — DONE

**Single outcome.** `ui/relink_worker.py::RelinkController` now answers the same shutdown pair
its owner was given for imports (TASK_22), exports (TASK_22a1), composition previews (TASK_22a2),
still frames (TASK_22a3) and source steps (TASK_22a4), and it still never destroys a running
`QThread`. `request_stop() -> None` is idempotent, never waits, and is one-way: from that instant
`start()` refuses every request **before** anything is queued or started (no worker, no thread,
no signal) and the probe that is live is asked to stop through the very `threading.Event` its
cancellation token already is — the token `media.ffprobe.probe_file` hands to the TASK_13/TASK_14
runner, which checks it **before launching a child** and again while waiting, so setting it ends
the `ffprobe` child instead of merely ignoring it, and a request stopped before it read the file
starts no child at all. Nothing is invented: the stopped probe's answer is the existing
`RelinkCancelled` → `cancelled` emission, and the worker holds no session, no document and no
history, so no part of a stopped relink can reach either. There is no waiting list to complete on
the calling thread, because this controller never accepted a second request while one was live:
the pending intent the stop discards is a request whose thread had started **without reaching the
file yet**, and the same token closes it (`RelinkWorker.run` re-checks the token, and
`run_process` refuses to launch for a set token). Flag, live worker and the thread being started
change in one critical section (one `threading.Lock` guards them together with the refusal in
`start()`), so a stop can never be raced by a submission that starts a thread anyway.
`join(timeout_ms: int) -> bool` validates first (a non-integer, boolean or negative `timeout_ms`
is refused with `ValueError` before anything is asked to stop, as in `ImportController.join`),
implies that request, then plain-`QThread.wait`s the thread on the calling thread — no
`processEvents` loop, no Qt object destroyed, nothing dependent on GUI event delivery — and
answers `True` only once that thread has exited, which is also the child half of the contract: the
runner terminates and reaps every child **before** the probe call returns, so a thread that has
ended owns no `ffprobe` process, and only then does the controller let go of thread and worker. A
timeout answers `False` and keeps the thread, worker and child exactly as they were, so the owner
may ask again; a running `QThread` is never let go of. Unlike the still and source-step workers,
this thread belongs to one request, so a controller that was never given one owns no thread and
joins immediately.

**Owner API recorded for TASK_22b** (no owner was changed here): `request_stop()`,
`join(timeout_ms)` and the `stopping` property. `join` proves the work stopped; it does **not**
deliver the request's queued answer — an owner that wants that answer still needs its event loop,
and `join` never waits for it. Notification contract: the probe the stop cancels gets exactly one
`cancelled` (its only emission point, unchanged since TASK_18b), a submission refused because
another is live or because the controller has stopped gets none, and an accepted probe that is not
stopped gets exactly one `finished` — which is the only route by which a relink ever changes a
document. Untouched and still used by the existing callers: `start` (still `False` while one is in
flight), `cancel` (the New/Open/close withdrawal, `ui/main_window.py:956`, leaves the controller
able to take another), `running` (`ui/main_window.py:869`, `:984`), `wait_finished(5_000)`
(`ui/main_window.py:3280`), the three signals and the `__del__` guard. `RelinkJob`,
`RelinkWorker` and `RelinkProbeThread` are unchanged — the contract needed nothing in them, only
the existing token.

**Observation.** Before the change an owner had no way to stop this controller for good:
`cancel()` only set one request's token and left `start()` accepting another, and the only wait,
`wait_finished()`, is an event-pumping loop whose answer says nothing about the child the probe
still owns; its docstring also claimed "The token is set first", which that method never does —
the caller does — so that wording is corrected here and its behaviour is not. Red baseline for the
new file, measured on the pre-change tree: **9 failed / 6 passed / 0 skipped / 0 errors in 7.12 s
(exit 1)** — all nine new checks were red at their first call into the missing contract and
**none was already green**: six at `AttributeError: 'RelinkController' object has no attribute
'request_stop'` and three at `... has no attribute 'join'` (the blocked-`join` check at its
`join(200)`, the timeout check at its first `join(bad)`, and the accepted-probe control check at
its final `join(0)`, i.e. after its old-API expectations had run green there). `tests/test_relink_async.py`'s 6 checks passed there and none
of its expectations needed adapting — this change touches no relink outcome or delivery rule.
(The first baseline run of the new file was invalid: its own teardown abandoned a running
`QThread`, and Qt aborted the process instead of reporting failures; the teardown was restated on
the existing `cancel()` + `wait_finished()` pair and the red baseline re-measured.)

**Change.** `RelinkController` in `ui/relink_worker.py` only: the `_guard` lock, the `_stopping`
flag and the `stopping` property, the refusal in `start()`, `request_stop()`, `join()`, `_cleared`
under the guard, and the docstrings. No cancellation token, signal, outcome kind or delivery rule
was altered — the stop reuses `RelinkWorker.cancel()`, so TASK_18's "a stopped probe is its own
outcome" and TASK_18b's session/epoch/document gating stay exactly where they were, now asserted
from the controller. No child registry was added: the runner already owns each child and reaps it
before returning. `docs/architecture.md` needed no correction (it makes no statement about the
relink controller's shutdown; its `request_stop`/`join` paragraph is about `media/importer.py` and
is still true as written). Tests: **new** `tests/test_relink_stop.py` (+9 checks), reusing
`tests/test_relink_async.py`'s `GatedProbe` and `composition` (the gate wrapped only by a call log,
because one entry Event and one token cannot count refusals) and
`tests/test_picture_cancellation.py`'s `FakeTools`, `pid_alive`, `wait_until_gone`, `assert_reaped`,
`live_children` and `live_runner_threads` rather than adding a second harness.

**Acceptance and evidence.**
1. *Barrier-controlled blocked worker: `request_stop()` returns without waiting, a new submission
   is rejected, active cancellation is observed, a short `join()` reports `False` and the worker
   remains owned* —
   `test_request_stop_never_waits_and_a_short_join_reports_false`: the probe is held inside the
   TASK_18b gate at an event only this file opens; `request_stop()` returned in **< 1 s** with the
   gate still closed (`gate.gate.is_set()` false) and `QThread.isRunning()` still true (that gate
   is held for as long as this file likes, up to 60 s, so no waiting implementation can pass this
   bound); the token that live call was handed **is** the owner's own token and it was set
   (`gate.calls == [(replacement, token)]`, `token.is_set()`), `stopping` was true; no `ffprobe`
   child existed (`tools.call_count("other") == 0` with that role hanging, so a launched child
   would have recorded its pid); a further `start()` returned `False` with `len(gate.calls) == 1`
   and `controller._thread is owned` (nothing queued, no new thread); `join(200)` returned `False`
   with `running` still `True`, the owned thread still running, nothing delivered and still no
   child.
   `test_a_join_implies_the_stop_and_delivers_nothing`: the same blocked request with no explicit
   stop first — `join(200)` is `False`, that `join` set the request's own token, the request is
   still owned, and it delivered nothing itself.
   `test_join_refuses_an_unusable_timeout_before_it_stops_anything`: `-1`, `True`, `False`, `1.5`,
   `"1000"` and `None` each raise `ValueError` and leave `stopping` false, `running` false and no
   probe started, so the next `start()` is accepted and a following `request_stop()` sets that
   probe's token, ending with exactly one `cancelled`.
   `test_a_controller_that_never_probed_joins_at_once_and_stays_shut`: two `request_stop()` calls
   are idempotent, `join(0) is True` with nothing ever started, a later `start()` is refused with
   no probe call and no delivery, `join(0)` is `True` again, `live_runner_threads() == []`,
   `live_children() == set()` and no new name in `threading.enumerate()`.
2. *Release the barrier: `join()` returns `True`, no owned child/thread remains, repeated stop/join
   is safe; accepted active/pending jobs have at most one terminal notification, with exactly one
   where the public API promises it* —
   `test_join_after_the_barrier_is_true_and_the_job_answers_exactly_once`: `join(200)` is `False`
   while the barrier holds the probe, the gate opens, `join(30_000) is True`, then
   `request_stop()` twice and `join(0) is True` twice; `owned.isRunning()` is false on the retained
   `QThread`, `live_runner_threads() == []` and `live_children() == set()`; exactly one probe call
   ever happened and it was the accepted request's, with **no** child launched for a request
   stopped before it read the file; after 5 `processEvents()` pumps the controller emitted exactly
   `["cancelled"]` — one terminal notification, no `finished`, no `refused`, no second
   `cancelled`, and `join` itself delivered nothing.
   `test_a_stopped_controller_terminates_and_reaps_the_real_probe_child` measures the same against
   a **real** `probe_replacement` over a real fixture: the hanging child's own reported pid answers
   `os.kill` while the probe runs, `request_stop()` returned in **< 1 s** with the thread still
   running, that pid was gone within the runner's own 1 s bound (`wait_until_gone`),
   `join(30_000) is True`, and the pid then answers `ProcessLookupError` (`assert_reaped`:
   terminated **and** reaped, not a zombie) with `/proc/self/task/*/children` empty and no
   `process-runner-*` thread left; the thread is not running, `join(0)` is still `True`, exactly
   one child was started for the one accepted request, both films keep their SHA-256, and pumping
   delivered exactly one `cancelled`.
   `test_a_refused_submission_starts_no_probe_and_answers_nothing` pins the "at most one" half: the
   submission refused while one was live and the one refused after the stop together started no
   probe (`len(gate.calls) == 1`) and no child, and once the barrier opens and `join(30_000) is
   True` the single accepted request has answered exactly once, `["cancelled"]`.
   `test_a_stopped_relink_leaves_the_document_and_its_history_untouched` is the document half: with
   the window's own publishing route live (`RelinkDocumentCommand` applied to a real
   `DocumentSession`), the stopped request leaves `session.document` equal, `saved_bytes()`
   **byte-for-byte equal** (the JSON a project file would hold), the catalogue still naming the
   original film, and `(can_undo, can_redo, is_dirty)` unchanged; one undo still lands on the state
   before the only prior transaction and leaves nothing further to undo, and redo restores exactly
   that history state. Both media files keep their digest and still exist.
   `test_an_accepted_probe_answers_once_and_is_exactly_one_undoable_edit` is the "exactly one where
   the public API promises it" case, with nothing gated: the real probe of the real replacement
   delivers exactly `["finished"]`, that answer becomes exactly one transaction (undo lands back on
   the original document with nothing left to undo), a **successful** relink still leaves both
   films' bytes unchanged, and afterwards `join(0) is True`.

**Checks.** Red baseline before any source edit —
`PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_relink_stop.py tests/test_relink_async.py`
→ **9 failed / 6 passed / 0 skipped / 0 errors in 7.12 s (exit 1)**; the same command captured
again with `--tb=line` for the quoted error forms → the same **9 failed / 6 passed in 6.90 s**.
After the change the named command → **15 passed / 0 failed / 0 skipped in 7.51 s (exit 0)**, and
once more on the tree as committed → **15 passed / 0 failed / 0 skipped in 7.39 s (exit 0)**. No
other test file, no full suite, no extra suite, no desktop script, no mutation runs.
`.venv/bin/python -m ruff check src/video_editor/ui/relink_worker.py tests/test_relink_stop.py` →
All checks passed (exit 0). Environment: `.venv/bin/python` 3.14.10, pytest 9.2.0, ruff 0.17.6,
`QT_QPA_PLATFORM=offscreen`; ffmpeg/ffprobe 8.1.3 on `PATH` **were** used — every check builds two
real 6 s fixtures and the real-child and accepted-probe checks drive the real `ffprobe`, so nothing
was skipped. A `QThread`'s thread is a native Qt thread, so thread liveness is asserted with
`isRunning()` on the object the fixture keeps, while `threading.enumerate()` and
`/proc/self/task/*/children` carry the runner-thread and child claims. The known
`tests/test_still_mailbox.py:205` take-pause shape did not appear (that file was not run). The
18-vs-16 `scripts/long_project_check.py` thread budget was **not** run (TASK_22c), and none of this
is a claim about a real window closing.

**Deferred findings (recorded, not investigated or fixed).**
1. No owner calls the new pair yet: `ui/main_window.py:3279-3280` still shuts the relink down with
   `_invalidate_relink_request()` (→ `relink_controller.cancel()`) followed by
   `relink_controller.wait_finished(5_000)`, whose answer nobody reads, and nothing in `src/` calls
   `RelinkController.request_stop`/`join`. Belongs to TASK_22b (owner wiring) and TASK_22c; this
   task's brief forbids touching owners.
2. `MainWindow._relink_asset_to` ignores `start()`'s answer (`ui/main_window.py:926`, having
   checked `running` at `:869`) and then shows "Probing …" at `:928`, so a choice made after an
   owner stopped the controller would be reported as started although the new refusal means nothing
   was. Reading of the sequence, not reproduced; the owner-side decision is TASK_22b's.
3. `RelinkController.__del__` (`ui/relink_worker.py`) waits 10 s and then lets the
   `RelinkProbeThread` go whether or not that wait ended it — the shape already deferred for
   `StillController.__del__`/`SourceStepController.__del__` at TASK_22a4. Reading of the sequence,
   not reproduced; no `__del__` path was changed here.

DONE

---

## TASK_22a6 — Give StreamPreviewController an explicit stop/join contract — DONE

**Single outcome.** `ui/preview_worker.py::StreamPreviewController` now answers the same
shutdown pair its owner was given for imports (TASK_22), exports (TASK_22a1), composition
previews (TASK_22a2), still frames (TASK_22a3), source steps (TASK_22a4) and relink probes
(TASK_22a5), and it still never destroys a running `QThread`. `request_stop() -> None` is
idempotent, never waits, and is one-way: from that instant `start()` refuses every request
**before** anything is queued or started (no worker, no thread, no signal) and answers `False`,
the request waiting its turn is dropped — it had not begun, so it owns nothing and owes no
notification — and the pass in flight is asked to stop through the very `threading.Event` its
`StreamPreviewJob` token already is: `extract_stream_window` hands that token to the
TASK_13/TASK_17c runner, which checks it before launching a child and again while waiting, so
setting it ends the `ffmpeg` child instead of merely ignoring it, and `StreamPreviewCancelled`
stays that pass's own outcome — no outcome kind is invented. Flag, waiting slot, live worker and
the thread being started change in one critical section (one `threading.Lock` now guards them
together, the refusal in `start()`, `_begin` and `_start_waiting`), so a stop can never be raced
by a submission that starts a thread anyway. `join(timeout_ms: int) -> bool` validates first (a
non-integer, boolean or negative `timeout_ms` is refused with `ValueError` before anything is
asked to stop, as in `ImportController.join`), implies that request, then plain-`QThread.wait`s
the thread on the calling thread — no `processEvents` loop, no Qt object destroyed, nothing
dependent on GUI event delivery — and answers `True` only once that thread has exited, which is
also the child half of the contract: the runner terminates and reaps every child **before** the
extraction returns, so a thread that has ended owns no `ffmpeg` process; only then does the
controller let go of thread and worker. A timeout answers `False` and keeps thread, worker, child
and whatever output it may still produce exactly as they were, so the owner may ask again; a
running `QThread` is never let go of. A controller that was never given a request owns nothing and
joins immediately.

This is the one member of that family whose answer **is a file**, so the stop also settles what
happens to it, and that decision is made on the extraction thread rather than at delivery: the
worker's `finished` is connected to `_hand_over` with `Qt.ConnectionType.DirectConnection`, so
before that thread may end the controller either relays the answer (controller open — the ordinary
handover, delivered to the viewer's slot exactly as the plain signal relay delivered it) or, once
stopping, refuses it and releases through the established TASK_19e path
`media.extractor.release_preview` — the output this request claimed and, when this request made
the directory holding it and it is empty again, that directory too. Nothing else is in its reach:
never a directory the extractor was handed, and never another request's file — each request
claims its own exclusively-created name, so the answer refused here is never the preview a player
is showing. The notification that refused job then gets is `cancelled`, the one terminal
notification the public API already gives a request its owner stopped, so an accepted job is
announced at most once and never twice.

**Owner API recorded for TASK_22b** (no owner was changed here): `request_stop()`,
`join(timeout_ms)`, the `stopping` property, and `start(job)`, which now answers `True`/`False`
(`False` = refused before anything was built; `True` = accepted, either started or taking the one
waiting slot). `join` proves the work stopped; it does **not** deliver the request's queued answer
and never waits for that delivery — an owner that wants the answer still needs its event loop.
Notification contract: a pass stopped through its token gets exactly one `cancelled` (its single
existing emission point), a pass whose late answer the stop refused gets exactly one `cancelled`
from the handover gate, a request dropped from the waiting slot and a submission refused after
the stop get none, and an answer handed over while the controller was open gets exactly one
`finished` and keeps its file, which is that owner's to release. Untouched and still used by the
existing callers: `start` (still newest-request-wins supersede into the one waiting slot,
`ui/viewer.py:296`), `cancel`/`cancel_all` (the viewer's withdrawal, `ui/viewer.py:310`, which
stays open for the next request), `running` (only in-tree read is
`tests/test_source_preview_async.py:746`), `wait_finished(5_000)` (`ui/main_window.py:3286` — still
an event-pumping wait that leaves the controller open; its docstring's claim that "the token is
set first" is corrected to say the **caller** sets it, which is what that call site does), the
three signals and the `__del__` guard. `StreamPreviewJob`, `StreamPreviewWorker` and
`StreamPreviewThread` are unchanged apart from that one connection: the contract needed nothing in
them, only the existing token. `SourceViewer`, `MainWindow` and every other owner are untouched.

**Observation.** Before the change an owner had no way to stop this controller for good:
`cancel()`/`cancel_all()` set one request's token and cleared the waiting slot but left `start()`
accepting another, `start()` answered `None` so a refusal was not even observable, and the only
wait, `wait_finished()`, is an event-pumping loop whose answer says nothing about the child or the
output file that pass still owns. Red baseline for the new file, measured on the pre-change tree:
**10 failed / 11 passed / 0 skipped / 0 errors in 10.68 s (exit 1)** — all ten new checks were red
at their first call into the new contract and **none was already green**: four at
`AttributeError: 'StreamPreviewController' object has no attribute 'request_stop'`, two at
`... has no attribute 'join'`, and four at `start()`'s old `None` (`assert None is True`, plus one
"the follow-up request was refused"). (The first two baseline runs of the new file were invalid and
are not counted: a fixture that starts a thread raised at setup, so the cleanup fixtures named
later in the signature were never set up, a pass stayed parked at a closed gate, and Qt aborted the
process (`qFatal` in `QObject`'s destructor → `QThread` destructor) after printing results instead
of reporting failures; the fixtures were restated — `at_gate` depends on the stop-and-wait cleanup
fixture, and `preview_gate` opens its own gate as a last resort — and the red baseline was
re-measured.) `tests/test_source_preview_async.py`'s 11 checks passed there and none of its
expectations needed adapting: the change touches no submission, supersede, generation, attachment
or viewer-side release rule.

**Change.** `StreamPreviewController` in `ui/preview_worker.py` only: the `_guard` lock, the
`_stopping` flag and the `stopping` property, the refusal in `start()` (now answering `True`/`False`),
`request_stop()`, `join()`, the `_hand_over` gate and its direct connection, the guard in
`start`/`cancel`/`cancel_all`/`_start_waiting`/`running`/`wait_finished`, and the docstrings. No
cancellation token, generation rule, outcome kind, viewer-side ownership rule or delivery rule was
altered — the stop reuses the request's own token, so TASK_17c's "a stopped pass terminates its
child and leaves no half-written file" and TASK_19/19e's "only that request's own output, and never
the file the player is showing" stay exactly where they were, now asserted from the controller. No
child registry and no second release path were added: the runner owns each child and
`release_preview` is the one release. `docs/architecture.md` needed no correction (its
`request_stop`/`join` paragraph is about `media/importer.py`, and its TASK_19/19e statement about
the source preview stays true as written). Tests: **new** `tests/test_stream_preview_stop.py`
(+10 checks), reusing `tests/test_source_preview_async.py`'s `GatedExtraction`, `composition`,
`probed_asset`, `attach_one`, `settle` and `preview_files` and
`tests/test_picture_cancellation.py`'s `FakeTools`, `pid_alive`, `wait_until_gone`, `assert_reaped`,
`live_children` and `live_runner_threads` rather than adding a second harness.

**Acceptance and evidence.**
1. *Barrier-controlled blocked worker: `request_stop()` returns without waiting, a new submission
   is rejected, active cancellation is observed, a short `join()` reports `False` and the worker
   remains owned* —
   `test_request_stop_never_waits_and_a_short_join_reports_false`: one extraction held inside the
   TASK_19 seam at a gate only this file opens; `request_stop()` returned in **0.0 ms** (measured;
   the bound is 1 s and that gate is held for as long as this file likes, up to 60 s, so no waiting
   implementation can pass it) with `seam.gate.is_set()` false and `QThread.isRunning()` still true;
   the token the seam was handed **is** the request's own and it was set
   (`seam.tokens == [job.token]`, `token.is_set()`), and `stopping` was true; `start(second)` then
   returned `False` with `seam.tokens` still one entry, `controller._waiting is None` and
   `controller._thread is owned` (nothing queued, no second thread); `join(200)` returned `False`
   with `running` still `True`, the owned thread still running, `seam.created == []` and nothing
   delivered.
   `test_a_join_implies_the_stop_and_delivers_nothing`: the same blocked pass with no explicit stop
   first — `join(200)` is `False`, that join set the request's own token, the pass is still owned,
   and it delivered nothing itself.
   `test_join_refuses_an_unusable_timeout_before_it_stops_anything`: `-1`, `True`, `False`, `1.5`,
   `"1000"` and `None` each raise `ValueError` and leave `stopping` false, `running` false and no
   extraction started, so the next `start()` is accepted and a following `request_stop()` sets that
   pass's own token, ending with exactly one `cancelled`.
   `test_a_controller_that_never_extracted_joins_at_once_and_stays_shut`: two `request_stop()` calls
   are idempotent, `join(0) is True` with nothing ever started, a later `start()` is refused with no
   call into the extractor, `join(0)` is `True` again, `live_runner_threads() == []`,
   `live_children() == set()` and no name appears in `threading.enumerate()`.
2. *Release the barrier: `join()` returns `True`, no owned child/thread remains, repeated stop/join
   is safe; accepted active/pending jobs get at most one terminal notification, with exactly one
   where the public API promises it* —
   `test_join_after_the_barrier_is_true_and_the_late_answer_releases_what_it_owns`: `join(200)` is
   `False` while the barrier holds the pass, the gate opens, `join(30_000) is True`, then
   `request_stop()` twice and `join(0) is True` twice; `owned.isRunning()` is false and
   `isFinished()` true on the retained `QThread`, `live_runner_threads() == []` and
   `live_children() == set()`; that pass answered **successfully after** the stop, so its answer was
   refused on its own thread and **both** its file and its `ve_preview_*` directory are gone with no
   event loop pumped since the stop; `join` delivered nothing, and after 5 `processEvents()` pumps
   exactly `["cancelled:1"]` — one terminal notification, no `finished`, no second `cancelled`.
   `test_a_stopped_controller_terminates_and_reaps_the_real_child_it_owns` measures the same against
   the **real** extractor over a real fixture with the hanging fake `ffmpeg` of
   `tests/test_picture_cancellation.py` on `PATH` (role `ffmpeg_other`): the child's own reported
   pid answers `os.kill` while the pass runs, `request_stop()` returned in **< 1 s** with the thread
   still running, that pid was gone **15.5 ms** after the stop (`wait_until_gone`, bound 1 s),
   `join(30_000) is True` and the pid then answers `ProcessLookupError` (`assert_reaped`: terminated
   **and** reaped, not a zombie) with `/proc/self/task/*/children` empty and no `process-runner-*`
   thread left; exactly one child for the one accepted request, the one `ve_preview_*` directory
   that existed while the child ran is **gone** after the join, the film's SHA-256 is unchanged, and
   pumping delivers exactly one `cancelled`.
   `test_a_dropped_pending_request_and_a_refusal_answer_nothing` pins the "at most one" half: the
   request that had taken the waiting slot is cleared by the stop (`_waiting is None`) and never
   starts — not while the pass runs, not after the barrier opens, not after the thread ended and 5
   pumps (`seam.tokens` still the single entry, one output file ever produced); the submission made
   after the stop is refused with `False` and reaches no extractor; after `join(30_000) is True` the
   one accepted live request has answered exactly once, `["cancelled:1"]`.
   `test_the_preview_the_player_is_showing_survives_the_stop` is the filesystem invariant through a
   real window, a real `QMediaPlayer` and a real three-stream fixture: the stale owned `ve_preview_*`
   file **and** its owned directory are gone after the `True` join, while the preview the player is
   still showing keeps its file **and** its directory and is still the player's source; the
   caller-supplied `out_dir` survives with its sentinel file byte-identical, exactly one `stream_*`
   file remains anywhere under that directory (the one being played), no other `ve_preview_*`
   directory is left, and the imported film keeps its size and SHA-256; the stopped request still
   reaches the viewer's own handling of a stopped request once, and a later `start()` is refused with
   no third call into the extractor.
   `test_an_answer_handed_over_before_the_stop_is_delivered_exactly_once_and_keeps_its_file` is the
   "exactly one where the public API promises it" case: an extraction that answered while the
   controller was open delivers exactly `["finished:1"]`, and after `request_stop()`,
   `join(30_000) is True`, another `request_stop()` and `join(0) is True`, its file and directory are
   still there — the stop never releases output its owner has already been handed.
   `test_the_ordinary_cancel_and_cancel_all_still_leave_the_controller_open` keeps the old callers'
   meaning: `cancel()` + `cancel_all()` set that request's token, clear the waiting slot and leave
   `stopping` false, so the next two requests are accepted and each is delivered exactly once
   (`["finished:1", "finished:2"]`, two extractions ever run); only `request_stop()` is one-way, and
   the request after it is refused without reaching the extractor.

**Checks.** Red baseline before any source edit —
`PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_stream_preview_stop.py tests/test_source_preview_async.py`
→ **10 failed / 11 passed / 0 skipped / 0 errors in 10.68 s (exit 1)**; the new file alone with
`--tb=line`, to capture the quoted error forms → **10 failed in 3.26 s (exit 1)**. After the change
the command exactly as named in the task → **1 failed / 20 passed / 0 skipped in 11.50 s (exit 1)**,
the one failure being this new file's own expectation `preview_files(seam.out_dir) == [...]`, which
was wrong rather than the code: with `owns_dir` on the surviving preview lives *inside* its owned
`ve_preview_*` directory and that helper globs one level, so the check was restated as
`preview_files(shown_dir) == [shown.name]` plus a recursive listing of the caller-supplied
directory, and the pair rerun → **21 passed / 0 failed / 0 skipped in 11.46 s (exit 0)**. The two
measuring checks were run once more with `-s` solely to write down the quoted timings →
**2 passed in 1.09 s**. No other test file, no full suite, no extra suite, no desktop script, no
mutation runs, no further repeated green runs.
`.venv/bin/python -m ruff check src/video_editor/ui/preview_worker.py tests/test_stream_preview_stop.py`
→ All checks passed (exit 0). Environment: `.venv/bin/python` 3.14.10, pytest 9.2.0, ruff 0.17.6,
`QT_QPA_PLATFORM=offscreen`; ffmpeg/ffprobe 8.1.3 on `PATH` **were** used — every check builds a
real 6 s three-stream fixture, the real-child check drives the real extractor against the hanging
fake `ffmpeg`, and the window check plays a real preview file through the real multimedia backend,
so nothing was skipped. A `QThread`'s thread is a native Qt thread, so thread liveness is asserted
with `isRunning()`/`isFinished()` on the object the fixtures keep, while `threading.enumerate()` and
`/proc/self/task/*/children` carry the runner-thread and child claims. The known
`tests/test_still_mailbox.py:205` take-pause shape did not appear (neither named file contains it).
The 18-vs-16 `scripts/long_project_check.py` thread budget was **not** run (TASK_22c), and none of
this is a claim about a real window closing.

**Deferred findings (recorded, not investigated or fixed).**
1. No owner calls the new pair yet: `ui/main_window.py:3282-3286` still shuts the source preview
   down with `source_viewer.stop()` (which deliberately keeps the current preview) followed by
   `stream_preview_controller.wait_finished(5_000)`, whose answer nobody reads, and nothing in
   `src/` calls `StreamPreviewController.request_stop`/`join` — so a preview handed over before a
   stop keeps its owned file and `ve_preview_*` directory across window close. That is the
   close-path item already recorded for TASK_19e/22a5 and belongs to TASK_22b/22c; this task's
   brief forbids touching owners.
2. `SourceViewer._submit_stream_preview` ignores `start()`'s new answer (`ui/viewer.py:296`), so
   after an owner has stopped this controller a preview click still records
   `viewer._preview_request` and enables Stop although the refusal means nothing was submitted — the
   same shape as the deferred `MainWindow._relink_asset_to` item; the owner-side decision is
   TASK_22b's. Reading of the sequence, not reproduced.
3. `StreamPreviewController.__del__` waits 10 s and then lets the `StreamPreviewThread` go whether
   or not that wait ended it — the shape already deferred for `StillController`,
   `SourceStepController` (`ui/render_worker.py`) and `RelinkController` at TASK_22a4/22a5. Reading
   of the sequence, not reproduced; no `__del__` path was changed here.

DONE

---

## TASK_22a7 — Give ClipDecorations an explicit stop/join contract — DONE

**Single outcome.** `ui/decorations.py::ClipDecorations` now answers the same shutdown pair its
owner was given for imports (TASK_22), exports (TASK_22a1), composition previews (TASK_22a2),
still frames (TASK_22a3), source steps (TASK_22a4), relink probes (TASK_22a5) and selected-stream
extraction (TASK_22a6), and it never destroys a running `QThread`. `request_stop() -> None` is
idempotent, never waits, and is one-way: from that instant `request()` refuses every scheduling
pass **before** anything is queued — no key listed in `_queued`, no job published to the worker, no
wake-up of its loop, no decode and no thread — and answers `0`; the worker's mailbox is closed
(`DecorationWorker.submit` now refuses a stopped worker; `DecorationWorker.stop()` drops what was
queued) and the per-job token of the decoration running on that thread is set — the very
`threading.Event` that `media/thumbnails.video_strip` and `media/waveform.audio_envelope` hand to
the TASK_13 runner (TASK_17b, TASK_17b2), so setting it terminates the FFmpeg child instead of
merely ignoring its answer. Flag, mailbox and pending keys change in one critical section (one
`threading.Lock` guards them together with the refusal in `request`), so a stop can neither be raced
by a pass already in progress nor miss one queued a moment earlier. This thread is **persistent and
started in the constructor**, and the worker's polling loop is the body that the thread's `exec()`
follows, so stopping means closing the mailbox, setting the token, waking the loop (`_wake`) **and**
`QThread.quit()`; `join(timeout_ms: int) -> bool` validates first (a non-integer, boolean or
negative `timeout_ms` is refused with `ValueError` before anything is asked to stop, as in
`ImportController.join`), implies that request, then plain-`QThread.wait`s on the calling thread —
no `processEvents` loop, no Qt object destroyed, nothing dependent on GUI event delivery — and
answers `True` only once that thread has exited, which is also the child half of the contract: the
runner terminates and reaps every child **before** the extraction returns, so a thread that has
ended owns no `ffmpeg`/`ffprobe` process. A timeout answers `False` and keeps thread, worker, child
and everything already decoded exactly as they were; a running `QThread` is never let go of.

**The defect this closes (the finding TASK_21b deferred).** `shutdown()` and `__del__` used to
`wait(5_000)` and then let go of the `QThread` whether or not that wait had ended it, so a decode
still inside when that expired left a running thread being destroyed. Reproduced on the pre-change
tree by this task's own subprocess check: stderr carried `QThread: Destroyed while thread
'clip-decorations' is still running` and the process died. Now `shutdown()` is `request_stop()`
followed by `join(5_000)`, and `__del__` makes the same bounded stop-and-wait and, when it has
**not** ended the thread, parks that thread and its worker in the module list `_STILL_RUNNING`
instead of destroying them — a leak of a layer nobody uses rather than a dead application.
`_STILL_RUNNING` is deliberately never drained: it is bounded by how many layers are dropped with a
decode still inside. Observation made while choosing the mechanism (a throwaway probe, not a test):
a `quit()` issued before that thread's loop is entered is remembered and ends it when it does start
(`wait(2000)` → `True`), which is why no extra interruption polling was added.

**Owner API recorded for TASK_22b** (no owner was changed here): `request_stop()`,
`join(timeout_ms)`, the `stopping` property, and `request(...)`, which now answers `0` for a stopped
layer. `join` proves the work stopped; it does **not** deliver that thread's queued answers and
never waits for the delivery. Notification contract: a job whose token the stop set, a job dropped
from the closed mailbox and a pass refused after the stop together answer **nothing** — no
`changed`, no `complained`, and no cache entry even when the extraction answers successfully
afterwards — while a decoration delivered while the layer was open is announced exactly once and
keeps its entry; `join` itself delivers nothing. Cache ownership is unchanged: `request_stop`
clears only `_queued`, `invalidate()` stays the call that discards decoded bytes, and no new
retention or eviction rule was introduced. Untouched and still used by the existing callers:
`request` (`ui/timeline.py:160`), `clear_pending` (`ui/timeline.py:157`), `invalidate`
(`ui/main_window.py:1665`), `shutdown` (`ui/main_window.py:3290`, still returns `None`),
`envelope_for`/`strip_for` (`ui/timeline.py:461`, `:464`), `plan`, `pending`, `cached_bytes`,
`reason_for`, the `changed`/`complained` signals, `shutdown_all()` (whose docstring now says what a
timed-out wait leaves behind) and the `__del__` guard. `DecorationWorker` gained only the
closed-mailbox refusal in `submit`; `_DecorationThread`, the ladder, the planning arithmetic, the
caches and the TASK_21b delivery gating are unchanged. `docs/architecture.md` needed no correction:
its decoration section and the "A window owns its background work" invariant stay true as written.

**Observation.** Before the change an owner had no way to stop this layer for good:
`shutdown()` closed the mailbox and waited a fixed 5 s without saying whether the thread had ended,
there was no way to refuse a later pass, and the destructor let go of a running thread. Red baseline
for the new file, measured on the pre-change tree —
`PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_decoration_stop.py tests/test_ui_decorations.py`
→ **12 failed / 27 passed / 0 skipped / 12 errors in 7.70 s (exit 1)**; all twelve new checks were
red and **none was already green**: eleven at their first call into the missing contract
(`AttributeError: 'ClipDecorations' object has no attribute 'request_stop'` or `… has no attribute
'join'`, the errors all from this file's own fixture teardown calling `request_stop()`), and the
hazard check red at the symptom itself — `AssertionError: dropping the layer destroyed a running
QThread: QThread: Destroyed while thread 'clip-decorations' is still running`. The 12 errors are the
teardown of those same checks, not extra cases. `tests/test_ui_decorations.py`'s 27 checks passed
there and **none of its expectations needed adapting**: this change touches no planning, cache,
identity or delivery rule, and only one of its assertions was ever at risk (`layer.pending` after a
superseding pass, which TASK_21b already defines — that expectation was corrected **in the new
file**, not in theirs).

**Change.** `ClipDecorations` and its own worker in `ui/decorations.py` only: the `_guard` lock, the
`_stopping` flag and the `stopping` property, the refusal in `request` (its body now runs inside
that critical section, unchanged otherwise), `request_stop()`, `join()`, `shutdown()` restated on
the pair, `__del__` retaining a still-running thread instead of destroying it, `_STILL_RUNNING`, and
the closed-mailbox refusal plus docstrings. No cancellation token, generation rule, cache policy or
delivery rule was altered — the stop reuses the job's own token, so TASK_17b/17b2's "a stopped
extraction terminates and reaps its child" and TASK_21b's "an answer nobody waits for is refused"
stay exactly where they were, now asserted from the owner. No child registry was added: the runner
owns each child and reaps it before returning. Tests: **new** `tests/test_decoration_stop.py`
(+12 checks), reusing `tests/gui_helpers.py`'s `parked_decoration_decoding`/`ParkedDecoding` as the
barrier, `tests/test_ui_decorations.py`'s `audio_project`/`spaced_clips`/`wait_for`, and
`tests/test_picture_cancellation.py`'s `FakeTools`, `pid_alive`, `wait_until_gone`, `assert_reaped`,
`live_children` and `live_runner_threads`, rather than adding a second harness. No owner, and no
other file under `src/`, was touched.

**Acceptance and evidence.**
1. *Barrier-controlled blocked worker: `request_stop()` returns without waiting, a new submission is
   rejected, active cancellation is observed, a short `join()` reports `False` and the worker remains
   owned* —
   `test_request_stop_never_waits_and_a_short_join_reports_false`: one decoration held inside the
   TASK_21b barrier at a gate only this file opens; `request_stop()` returned inside the **1 s**
   bound with that gate still closed (`gate.release.is_set()` false) and `QThread.isRunning()` still
   true (the barrier is held for as long as this file likes, so no waiting implementation can pass
   that bound); the worker's claimed job and the token the extractor was handed are the same object
   (`layer._worker._active[1] is gate.token(0)`, `clip_id == "a1"`) and that token **was set**,
   `stopping` was true; `request()` then returned `0` with `pending == 0`, `_queued == set()`,
   `len(gate.calls) == 1` and `layer._thread is owned` (nothing queued, no new thread);
   `join(200)` returned `False` with the owned thread still running and still owned,
   `gate.answered == 0`, `cached_bytes == 0` and, after 5 pumps, no `changed` and no `complained`.
   `test_a_join_implies_the_stop_and_keeps_the_thread_owned`: the same blocked pass with no explicit
   stop first — `join(200)` is `False`, that join set the pass's own token, `stopping` true, the
   thread still owned and running, nothing queued, nothing delivered.
   `test_join_refuses_an_unusable_timeout_before_it_stops_anything`: `-1`, `True`, `False`, `1.5`,
   `"1000"` and `None` each raise `ValueError` and leave `stopping` false, the thread running and no
   extraction started, so the next `request()` is accepted and a following `request_stop()` sets that
   pass's own token and ends it (`join(30_000) is True`, `isFinished()`).
   `test_a_layer_with_no_decode_joins_at_once_and_stays_shut`: two `request_stop()` calls are
   idempotent, `join(30_000) is True` for a thread that was never given work, `isFinished()` true, a
   later `request()` is refused with no call into an extractor (`gate.calls == []`), `join(0)` is
   `True` again, the thread stays finished, `live_runner_threads() == []`, `live_children() == set()`
   and `threading.enumerate()` gains no name (a `QThread`'s thread is native; that claim is carried
   by `isRunning()`/`isFinished()` on the retained object).
2. *Release the barrier: `join()` returns `True`, no owned child/thread remains, repeated stop/join
   is safe; accepted active/pending jobs have at most one terminal notification, with exactly one
   where the public API promises it* —
   `test_join_after_the_barrier_is_true_and_leaves_nothing_owned`: `join(200)` is `False` while the
   barrier holds the pass, the gate opens, `join(30_000) is True`, then `request_stop()` twice and
   `join(0) is True` twice; `owned.isRunning()` is false and `isFinished()` true on the retained
   `QThread`, `live_runner_threads() == []`, `live_children() == set()` and `threading.enumerate()`
   unchanged; that pass answered **successfully after** the stop, so it left no half-written entry
   (`cached_bytes == 0`, `pending == 0`) and no later request reached an extractor (`len(gate.calls)`
   still 1, thread still finished); after 5 pumps `changed == []` and `complained == []`.
   `test_a_dropped_queued_job_and_a_refusal_answer_nothing` pins the "at most one" half over four
   accepted keys: with one decode in flight and three jobs queued (`pending == 3`, the superseded
   key already dropped by TASK_21b), the stop closes the mailbox (`pending == 0`), sets the live
   token, refuses the next pass, and after `join(30_000) is True` exactly **one** extraction ever
   started and nothing was reported or cached for the other three.
   `test_the_stop_ends_a_parked_decode_that_honours_its_token` measures the join terminating a
   decode that is still inside at stop time: the barrier is **never** opened
   (`gate.release.is_set()` false), `join(30_000) is True`, `gate.answered == 1`, the thread is
   finished and nothing was cached.
   `test_a_stopped_layer_terminates_and_reaps_the_real_child_it_owns` measures the same against a
   **real** `audio_envelope` with the hanging fake `ffmpeg` of `tests/test_picture_cancellation.py`
   on `PATH` (role `ffmpeg_other`): that child's own recorded pid answers `os.kill` while the decode
   runs, `request_stop()` returned inside the **1 s** bound with the thread still running, the pid
   was gone inside the shared **1.0 s** runner bound (`wait_until_gone`), `join(30_000) is True` and
   the pid then answers `ProcessLookupError` (`assert_reaped`: terminated **and** reaped, not a
   zombie), with `/proc/self/task/*/children` empty, no `process-runner-*` thread left and
   `tools.call_count("ffmpeg_other") == 1`; after pumping, no `changed`, no `complained` and no
   cached entry.
   `test_dropping_the_layer_while_a_decode_is_parked_does_not_abort_the_process` is the hazard
   itself, measured on captured stderr in a child process running only the pre-task public API: with
   a token-ignoring decode parked for 8 s, the program reaches `PARKED`, `DROPPED` and `DONE` and
   exits **0** with no `QThread: Destroyed while thread` in its stderr, where the same program on the
   pre-change tree aborted with exactly that message.
   `test_an_answer_delivered_before_the_stop_arrives_exactly_once` is the "exactly one where the
   public API promises it" case: the pass answers while the layer is open, so exactly one `changed`
   (`["a1"]`) and one cache entry arrive; after `request_stop()`, `join(30_000) is True`, another
   `request_stop()` and `join(0) is True`, five more pumps add nothing (`changed` is still `["a1"]`,
   `complained == []`) and the entry the owner already holds is still cached — the stop discards no
   decoration its owner was given.
   `test_the_ordinary_shutdown_call_still_ends_the_decode_it_is_handed` and
   `test_invalidate_and_clear_pending_still_work_after_a_stop` keep the old callers honest:
   `shutdown()` handed a decode that is still running stops it through its token, returns with the
   thread finished, leaves `join(0) is True` and `stopping` true and refuses the next pass;
   `invalidate()` and `clear_pending()` after a `True` join change nothing that is owned, wake
   nothing and report nothing.

**Checks.** Red baseline before any source edit — the command exactly as named → **12 failed / 27
passed / 0 skipped / 12 errors in 7.70 s (exit 1)**; the new file alone with `--tb=line`, to capture
the quoted error forms → the same 12 failures (6.3 s wall). After the change, the named command →
**39 passed / 0 failed / 0 skipped in 15.97 s**, and once more with the exit status captured →
**39 passed / 0 failed / 0 skipped in 15.71 s (exit 0)**. No other test file, no
full suite, no extra suite, no desktop script, no mutation runs, no further repeated green runs.
`.venv/bin/python -m ruff check src/video_editor/ui/decorations.py tests/test_decoration_stop.py` →
All checks passed (exit 0). Environment: `.venv/bin/python` 3.14.10, pytest 9.2.0, ruff 0.17.6,
`QT_QPA_PLATFORM=offscreen`; ffmpeg/ffprobe 8.1.3 on `PATH` **were** used — the real-child check
drives the real extractor against the hanging fake `ffmpeg` and the subprocess check runs the real
layer in a second process, so nothing was skipped. A `QThread`'s thread is a native Qt thread, so
thread liveness is asserted with `isRunning()`/`isFinished()` on the object the fixtures keep, while
`threading.enumerate()` and `/proc/self/task/*/children` carry the Python-thread and child claims.
The known `tests/test_still_mailbox.py:205` take-pause shape did not appear (neither named file
contains it). The 18-vs-16 `scripts/long_project_check.py` thread budget was **not** run (TASK_22c),
and none of this is a claim about a real window closing.

**Deferred findings (recorded, not investigated or fixed).**
1. No owner calls the new pair yet: `ui/main_window.py:3290` still shuts the decorations down with
   `decorations.shutdown()`, whose bounded wait nobody reads the answer of, and nothing in `src/`
   calls `ClipDecorations.request_stop`/`join` — so a window that drops its decoration layer without
   closing it still relies on the destructor's retention. Belongs to TASK_22b (owner wiring) and
   TASK_22c; this task's brief forbids touching owners.
2. `ui/timeline.py:157-160` ignores `request()`'s answer, so after an owner has stopped this layer a
   repaint still calls it and the new refusal (`0`) is indistinguishable there from "this view needs
   nothing" — the same shape as the deferred `SourceViewer._submit_stream_preview` item recorded at
   TASK_22a6. Reading of the sequence, not reproduced; the owner-side decision is TASK_22b's.

DONE

---

## TASK_22b — Assemble the window's close path on the owners' stop/join contract — DONE

**Single outcome.** `MainWindow` now closes through one **order** built on the pair every owner
already answers, and no longer through a chain of event-pumping waits. The first close request does
the prompt, the unsaved-work snapshot and the shutdown's first pass only; that pass (a) withdraws
every request identity this window holds — the composition still, the source step, the composition
preview, the bin session epoch, the relink probe and the viewer's stream extraction — and stops the
autosave timer, (b) calls `request_stop()` on **all eight** owners it owns, and only then (c) calls
`join(SHUTDOWN_JOIN_MS)` on each and reads the answer. A window whose owners have not all joined is
**not destroyed**: `closeEvent` accepts the close only when that pass returns `True`, otherwise it
`event.ignore()`s, leaves threads, players and owned cache files exactly where they are, and arms one
single-shot `QTimer` (`SHUTDOWN_RETRY_MS = 50 ms`) on the window, which re-runs the pass — stops are
never re-issued, identities are never re-withdrawn — and when it succeeds performs the release and
grants the deferred close through the ordinary path. Nothing in the close path pumps the event loop;
the longest wait in it is one owner's own bounded join (`SHUTDOWN_JOIN_MS = 2 000 ms`). Release is
strictly after the last join and in one order: the two players
(`_release_media_playback`: `stop()` then `setSource(QUrl())` on `preview_player` and
`source_viewer.player`), then the viewer's own held stream preview (`SourceViewer.release_current_preview()`,
the TASK_19e release path for its file *and* its owned `ve_preview_*` directory), then this cache's
files (`preview_cache.close()` unless `VIDEO_EDITOR_KEEP_PREVIEWS=1`) and its
`prune_orphans()` leftover sweep. `_shutdown_preview()` keeps the name every driver, the session
fixture and `tests/test_preview_gui.py` call, and now returns the bool; `run_app` reads it —
after `app.exec()` it sets `_quit_app_when_released`, and when the first pass says an owner is still
winding down it re-enters `app.exec()` under a `SHUTDOWN_WATCHDOG_MS = 30 000 ms` one-shot
`app.quit`, so the release still happens while `QCoreApplication` is in charge of the order, and
`window.deleteLater()` runs only once `_media_released`.

**The defects this closes** (all recorded as deferred TASK_22a1-a7 owner-side findings): shutdown
waited owner-by-owner with `wait_finished()`, which pumps the event loop, so a still, a source step,
a relink, an extraction or a preview answer could be delivered *in the middle of the window's own
teardown*, and the answer of no wait was read at all (`relink_controller.wait_finished(5_000)`,
`source_viewer.stream_preview_controller.wait_finished(5_000)`, `preview_controller.stop()`,
`still_controller.shutdown()`, `source_step_controller.shutdown()`, `decorations.shutdown()` - all
removed from this path); an export was cancelled and then pumped for 5 s inside `closeEvent`; the
viewer's current stream preview was never released, so its file and the `ve_preview_*` directory that
request made outlived the window; the preview cache was closed and pruned whether or not the render
writing into it had stopped; and an owner's refusal was ignored - a window that had stopped its
background work still reported a relink as "Probing ..." while recording nothing to await, still
recorded and offered Stop for an extraction that never started, and still asked a stopped decoration
layer for work on every repaint.

**Refusal honesty, the three named sites.** `_relink_asset_to` now branches on
`relink_controller.start(job)`: on refusal it clears `_relink_token`, records the terminal outcome
`RELINK_REFUSED` for `_await_relink_outcome` (so an awaiting driver cannot wait forever on a probe
that never existed), says "Relink of *file* was not started: this window's background work has
stopped." and returns `False` - no `request` recorded and no "Probing ..." claim.
`SourceViewer._submit_stream_preview` branches on `stream_preview_controller.start(request)`: on
refusal it drops `_preview_request`, emits "No stream preview was started: this window's background
work has stopped." and leaves Stop as it was. `Timeline._schedule_decorations` returns before asking
when `self._decorations.stopping`, so a `0` from a stopped layer is never read as "this view needs
nothing" and what is already decoded is still drawn from the layer's cache.

**Change.** `ui/main_window.py` (the close state machine: `closeEvent`, `_shutdown_owners`,
`_begin_window_shutdown`, `_invalidate_shutdown_requests`, `_retry_window_shutdown`,
`_release_owned_media_and_cache`, `_shutdown_preview`, the `_closing`/`_close_requested`/
`_media_released`/`_shutdown_outstanding` state and `SHUTDOWN_JOIN_MS`/`SHUTDOWN_RETRY_MS`/
`SHUTDOWN_WATCHDOG_MS`, the `run_app` quit path, and the relink refusal), `ui/viewer.py` (the
extraction refusal and the new `release_current_preview()`), `ui/timeline.py` (the `stopping` guard),
docs. No owner, no core/model rule, no cache or extractor rule and no cancellation-token or
generation rule was altered; the withdrawal calls are the existing TASK_15/18b/19/20b/20d/21 voiding
calls, now taken before any stop instead of interleaved with waits. `docs/architecture.md:292` was
corrected where it would otherwise have become wrong: `wait_finished()` pumps the event loop for
**test/driver use only - a window's close path never calls it**. The "A window owns its background
work" and "Closing a window is not finished until it is destroyed" invariants stand as written.

**Acceptance and evidence** (`tests/test_window_shutdown.py`, **new**, 10 checks; its eight owners are
barrier stand-ins that record `request_stop`/`join` and the withdrawal calls into one trace and answer
`join` like the real contract - waiting the caller's own timeout on a gate only the test opens and
answering `False` while it is closed - and every `join` records, at the moment of that join, whether
the cache entry, the staging leftover and the stream-preview file still exist):

1. *Identities withdrawn and every owner signalled before any join; a repeated close stops nothing
   twice; the window is not destroyed while an owner runs* -
   `test_closing_signals_every_owner_before_it_waits_for_any_of_them` (all eight `request_stop()`
   calls, one per owner, `stopping` true for each; `min(join index) > max(stop index)`; the five
   withdrawal calls - `cancel_all` on imports and on the stream-preview controller, `invalidate` on
   the still and source-step controllers, `cancel` on relink - all before the first stop; the autosave
   `recovery_timer` stopped; joins, then players, then `cache close`, then `cache prune` in that
   order);
   `test_the_close_is_refused_until_a_slow_owner_joins_and_a_timer_grants_it` (one owner gated at
   `SHUTDOWN_JOIN_MS = 200`: `win.close()` is **`False`**, that join answered `False`, no player was
   released and no cache call was made, all four owned files still on disk, the window's
   `_shutdown_retry_timer` armed; opening the gate lets the **timer** finish the release with no
   second `close()` - one `request_stop()` per owner across both passes, the slow owner re-joined with
   `True`, and the cache entry, the `.partial.` leftover, the preview file and its `ve_preview_*`
   directory all really deleted);
   `test_repeated_close_requests_stop_nothing_and_release_nothing_twice` (three refused closes: one
   stop per owner, each withdrawal exactly once, no release; after the gate opens exactly one
   `cache close` and one `cache prune`; a further close after release appends **nothing** to the
   trace).
2. *Nothing this window owns is released before the owner that made it has joined; no late answer
   reaches the viewer; New/Open does not stop a reusable owner* -
   `test_nothing_owned_is_removed_before_the_owner_that_made_it_has_joined` (every one of the eight
   `join` traces carries `cache entry=True, leftover=True, preview=True`, then the completed close
   deletes all four);
   `test_a_still_that_arrives_after_the_close_never_reaches_the_viewer` (a real outstanding still
   generation, close, then the answer delivered anyway: `_still_request` `None`, `_source_shown`
   `None`, `output_viewer.shown_source_pts()` `None`);
   `test_a_decoration_decode_still_running_keeps_the_window_alive` - **real** `ClipDecorations` and
   its **real** `QThread`, parked inside a decode by `gui_helpers.parked_decoration_decoding` with
   `honours_token=False`: `close()` is `False`, `thread.isRunning()` still true (nothing destroyed
   it), and after the decode is released the retry timer completes the release with the thread
   finished and `cached_bytes == 0`;
   `test_new_and_open_invalidate_the_old_requests_without_stopping_the_owners` (against the **real**
   controllers: still/preview/relink/source-step identities all cleared, the bin epoch advanced,
   `_closing`/`_media_released` still false, `stopping is False` on the six owners that report it and
   `render_controller.running` false with `importer.pending_count() == 0`, and the new session's
   fresh still request is accepted with a higher generation).
3. *A refused submission is reported as not started* -
   `test_a_refused_relink_is_reported_as_not_started` (`_relink_asset_to` returns `False`, the status
   line contains "was not started" and not "Probing", `_relink_request` and `_relink_token` are
   `None`, `_relink_outcome == (submission, RELINK_REFUSED)`),
   `test_a_refused_stream_preview_starts_nothing_and_offers_no_stop` (`_preview_request` `None`,
   `stop_button` disabled, the honest `statusMessage` emitted),
   `test_the_timeline_stops_asking_a_decoration_layer_that_has_stopped` (the live view does reach
   `request()` once; after `request_stop()` neither `_schedule_decorations()` nor a `set_view()`
   repaint calls it again, `pending == 0`).

**Checks.** Red baseline before any source edit, the named command →
**9 failed / 20 passed / 0 skipped in 0.85 s (exit 1)** - nine of the ten new checks red, and honestly
**one new check already green**: `test_a_still_that_arrives_after_the_close_never_reaches_the_viewer`,
because TASK_20b/20d/21 already voided that identity *before* the pumping waits, which is exactly the
half the old path got right. The new file alone with `--tb=line`, to capture the quoted forms →
**9 failed / 1 passed in 0.69 s**: six red at the first call into the window seam that did not exist -
`AttributeError: 'MainWindow' object has no attribute '_shutdown_owners'` (the owner set the fixture
swaps its barriers into), `AttributeError: <class '…MainWindow'> has no attribute 'SHUTDOWN_JOIN_MS'`
and `AttributeError: 'MainWindow' object has no attribute '_closing'` - and three red at the behaviour
itself, which is the part that matters: `_relink_asset_to` answered **`True`** for a probe that a
stopped controller had refused (`assert True is False`, with "Probing replacement.mkv …" on the status
line), `viewer._preview_request` still held the submitted `StreamPreviewJob` after its controller had
been stopped, and `a repaint asked a stopped layer for work: [0, 0, 0]`.
`tests/test_document_session.py`'s 19 checks
passed on both trees and needed no adapting (the named pure-model half; no window code involved).
After the change, the same command → **29 passed / 0 failed / 0 skipped in 1.96 s (exit 0)**. No other
test file, no full suite, no extra suite, no desktop script, no repeated green runs, no mutation
experiments. `.venv/bin/python -m ruff check src/video_editor/ui/main_window.py
src/video_editor/ui/viewer.py src/video_editor/ui/timeline.py tests/test_window_shutdown.py` →
All checks passed (exit 0). Environment: `.venv/bin/python` 3.14.10, pytest 9.2.0, ruff 0.17.6,
`QT_QPA_PLATFORM=offscreen`; these windows are built with `MediaToolStatus` reporting ffmpeg/ffprobe
absent on purpose - the shutdown **order** is what is measured, and a window that could reach a
renderer would start one on every document change, so no check here waits on or cleans up a child
process and nothing was skipped. Test-mechanics observation worth recording for the next GUI task:
the decoration barrier must be installed **before** the document is installed, because a decoration
plan attempted against a non-media stub file is answered once by the real extractor, fails, and leaves
the plan abandoned (`request()` then queues nothing). The 18-vs-16 `scripts/long_project_check.py`
thread budget was not run (TASK_22c), and nothing here is a claim about real-film playback or about a
real process quitting cleanly.

**Deferred findings (recorded, not investigated or fixed).**

1. Two of the eight owners report no public `stopping` property: `RenderController`
   (`ui/render_worker.py:109`, which has `_stopping` internally but exposes only `running`) and
   `ImportController` (`media/importer.py:114`). The window does not need it - it calls
   `request_stop()`/`join()` and reads the join - but the New/Open check above had to measure those
   two with `running`/`pending_count()` instead, so the owner contract the seven TASK_22a* tasks
   recorded is not quite uniform. Observed while writing that check; not fixed, as this task changes
   no owner.
2. `tests/conftest.py:73-75` calls `_shutdown_preview()` and **ignores its new bool**, then closes and
   `deleteLater()`s the widget. Under the new contract that means a test widget whose owner had not
   joined would still be deleted; no current check blocks an owner at that teardown (the new file's
   own fixture stops and joins the owners it replaced, asserting `join(10_000) is True`), so this is a
   latent harness gap rather than an observed failure. Left visible for TASK_22c, which owns the
   process-level teardown proof.

DONE

## TASK_22b2 — Prove the close path against the eight owners the window really has — DONE

**Single outcome.** `tests/test_window_shutdown.py` now closes a real `MainWindow` while each of its
eight owners has work provably in flight, and nothing in `src/` had to change to make that pass:
**no check exposed a TASK_22b wiring defect, so no wiring repair was made.** The nine new checks
invert TASK_22b's fixture. There, the eight owners were barrier stand-ins whose `join` answer this
file wrote; here the owners are the window's own controllers - `bin_controller`/importer,
`render_controller`, `preview_controller`, `still_controller`, `source_step_controller`,
`relink_controller`, `source_viewer.stream_preview_controller` and `decorations` - with their real
worker `QThread`s, their real `threading.Event` cancellation tokens, their real queued answers and
their real epoch/generation staleness rules, and the **work** is what is stood in for: each owner at
the one name through which it reaches FFmpeg, with the gate that owner's own TASK_22a* stop test
already established (`media/importer.py::probe_file` → `test_import_stop.BarrierProbe`;
`ui/relink_worker.py::probe_replacement` → `test_relink_async.GatedProbe`;
`ui/preview_worker.py::extract_stream_window` → `GatedExtraction`;
`ui/render_worker.py::extract_composition_still` → `_BlockingDecode`;
`ui/render_worker.py::extract_source_still` → `_BlockedStepDecode`;
`ui/render_worker.py::render` → `test_preview_generation._GatedRender` and
`test_render_stop.GatedRender`; `ui/decorations.py::video_strip`/`audio_envelope` →
`gui_helpers.ParkedDecoding`). Every job is started through the production entry point a person uses
- `bin_controller.request_import`, `_relink_asset_to`, the viewer's own Preview button, the document
install's own playhead still, `output_viewer.source_fwd_button.click()`,
`_on_preview_requested`, `_export_composition` (with the export dialog answered by its own suggested
destination and the "Export in progress" prompt recorded as asked and answered Yes), and the
decoration pass the document install triggers. `OwnerCalls` wraps `request_stop`/`join` **on the
real object**, returns the controller's own answer untouched, and records the trace entry
`("join", name, answer, (cache entry, leftover, preview file all still there *inside* that join))`;
`joined_now(0)` then re-asks the real owner with no timeout after the close.

**Acceptance and evidence** (same named file, same named command; `SHUTDOWN_JOIN_MS = 200` per check;
no `processEvents()` inside any shutdown path - every wait is on a gate this file owns, on `join`'s
own timeout, or on the window's own retry timer through the ordinary loop):

1. *Per job: the job starts, the close requests its cancellation, releasing the barrier yields a
   granted close with that owner stopped, no stale answer moves the UI, and owned output is removed
   only after release* - one check per case, all nine assertions in
   `test_closing_during_a_live_job_closes_only_after_that_owner_joined[import]`, `[relink]`,
   `[extraction]`, `[still]`, `[source step]`, `[composition preview]`, `[export]`, `[decoration]`:
   `win.close() is **False**`, `_media_released` false, `_shutdown_outstanding == [that owner]`
   (the real pass, so this is the controllers' own answer, not a scripted one), the live job's **own
   token** `is_set()`; all eight owners in the join trace, that owner's joins all `False` while this
   file holds the gate and the other seven all `True`, exactly one stop *asked by this window* per
   owner with every explicit ask before the first join (stops recorded inside joins are the owners'
   own `join`-implies-stop contract, not a second ask), every join carrying
   `owned files = (True, True, True)`, the owner's terminal signals silent before its join, the
   retry timer armed; then the barrier opens and **the window's own timer** completes it -
   `_media_released` true, `not win.isVisible()`, that owner re-joined `True`, and `joined_now(0) is
   True` for all eight (nothing of theirs still runs); then all four owned paths (the cache's entry,
   its `.partial.` leftover, the viewer's `ve_preview_*` file and directory) really gone; then the
   UI witness compared across ten further event pumps; then each case's own case-specific claim -
   the stopped import answers `[(None, CANCELLED_MESSAGE)]` and publishes nothing into the document
   or the bin, the stopped relink leaves `document.assets[0].path` at the old file with both films'
   SHA-256 digests unchanged, the refused extraction's file *and* its owned directory are deleted
   and `source_viewer.preview is None` with `cancelled` (not a verdict on the stream) as the job's
   answer, the stopped still leaves `_source_shown is None`, the stopped step leaves the frame that
   had landed still on screen, the stopped preview never publishes `call.destination` and clears
   `_preview`, the cancelled export reports exactly "Export cancelled; no file was written." and
   writes no destination, and the parked decoration decode files nothing (`cached_bytes == 0`) and
   emits no `changed`/`complained` to a closed window. Teardown in every builder opens its gate,
   asserts `_shutdown_preview() is **True**` (the bool TASK_22b added) before `deleteLater()`, and an
   autouse guard reused from `tests/test_render_cancellation.py` asserts
   `live_runner_threads() == []` and `live_children() == set()`.
 2. *At least one slow job defers the close until released* -
   `test_a_slow_export_defers_the_close_until_its_barrier_opens`: with the encoder held at its gate,
   `win.close()` is `False` and the window's own retry timer re-runs the pass until **four** joins of
   `export` are recorded, all of them `False`; meanwhile `isVisible()` still true,
   `_media_released` false, `_shutdown_outstanding == ["export"]`, `render_controller.running` true,
   the viewer still holding its stream preview, and all four owned paths still on disk; releasing the
   gate then completes the same close, the window is hidden, `source_viewer.preview` is `None` and
   every owned path is gone. Nothing in this check is a claim about playback on a device.

**Change.** `tests/test_window_shutdown.py` only (module docstring extended with the real-owner half;
new seam table, `OwnerCalls`, `Scene`, eight `@contextlib.contextmanager` case builders, the
indirectly parametrized check and the deferral check; `tools_are_here()` supplies a
`MediaToolStatus` naming the `PATH` tools instead of paying the synchronous startup scan the deferred
TASK_21d finding records). **No file under `src/` was edited** - no repair was justified. No owner,
core/model, cache, extractor or cancellation-token rule was touched; no conftest change; no imported
media touched (only this window's own, released, output).

**Checks.** Named command throughout: `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m
pytest -q tests/test_window_shutdown.py`. Red baseline for the new checks as first written
(`--tb=line`) → **7 failed / 10 passed / 6 errors in 43.48 s (exit 1)**: the 10 passed are TASK_22b's
ten existing checks, **none of the nine new checks was green on its first run**, and the quoted
first-run forms are `AssertionError: the decode in flight was asked for 0` (the `[still]` scene raced
the window's *own* document-install request, so the scene was rewritten to park that request instead
of issuing a second), `AttributeError: 'GatedRender' object has no attribute 'calls'` (the export
destination is now read from the dialog the window really opened), `AssertionError: imports was
asked to stop 2 times` (see deferred finding 1) and, at teardown, `AssertionError: a subprocess
runner thread outlived the window` (an unimpeded decoration decode put a second real `ffmpeg` child
in a "one busy owner" scene). **Every one of those was this file's own fixture shape or a
mis-specified expectation: not one was a defect in the window's close path, so no wiring repair was
made and none is claimed.** Rerun after those corrections → 1 failed / 18 passed in 8.54 s, `[extraction]`
red at `imports joined while this window's owned files were gone: ('imports', True, (True, True,
False))` - the scene planted the viewer's `StreamPreview` *before* `set_source()`, and switching
source is exactly when a viewer gives up the preview its previous source held, so that file was no
longer owned output; the builder now chooses the source and clicks Preview before planting and
instrumenting. Rerun → 1 failed / 18 passed in 8.54 s, `[extraction]` red at `stream preview emitted
['cancelled'], its contract promises ('finished',)`; re-reading `StreamPreviewController.request_stop`
and `_hand_over`, a pass that answers after the stop is refused, what that request owns is released,
and the job keeps its own `cancelled` outcome, so the expectation was corrected to the contract
TASK_22a6 records. Final, the named command on the committed file → **19 passed / 0 failed / 0
skipped in 8.62 s (exit 0)**
(10 existing + 9 new); the run before the last three case-specific claims were added was also green
(19 passed in 8.59 s), so those claims are the only delta between two green runs of this file. No
other test
file, no full suite, no extra suite, no desktop script, no repeated green runs beyond the two reruns
named above, no mutation experiments. `.venv/bin/python -m ruff check tests/test_window_shutdown.py`
→ All checks passed (exit 0). Environment: `.venv/bin/python` 3.14.10, pytest 9.2.0, ruff 0.17.6,
`QT_QPA_PLATFORM=offscreen`; `ffmpeg`/`ffprobe` 8.1.3 on `PATH`, so nothing was skipped and the six
cases that generate real fixture media ran for real. The 18-vs-16 `scripts/long_project_check.py`
thread budget was not run (TASK_22c), and nothing here is a claim about real-film playback or a
process quitting cleanly.

**Deferred findings (recorded, not investigated or fixed).**

1. `join()` **implies** `request_stop()` on all eight owners (`render_worker.py:214`,
   `importer.py:543`, `decorations.py:488`, and the same sentence in the other five), so a shutdown
   trace records a stop per owner *inside every join pass* as well as the window's own ask: "this
   window asked each owner to stop once" is not readable from a raw call count. Observed at
   `AssertionError: imports was asked to stop 2 times`; the new spy separates the two
   (`OwnerCalls.asked_to_stop`, `("stop", name, implied)`). Not a defect - it is each owner's stated
   contract - but TASK_22c will read the same kind of trace at process level.
2. A real window with a composition document installed is live on **two** owners by itself: the
   playhead still request and a source-viewer stream extraction, both real `ffmpeg` work, plus the
   timeline's decoration pass. A "exactly one busy owner" scene must therefore let the work it is not
   testing reach an answer (`_composition_window` installs `parked_decoration_decoding` with its
   barrier already open, TASK_22b's pattern) or it measures two owners at once and leaves extra child
   processes. Observed while writing `[still]`/`[export]`; recorded because it is easy to
   misattribute a refusal in a future GUI shutdown check.

DONE

## TASK_22c — Prove repeated shutdown exits cleanly — BLOCKED

**Boundary.** The lifecycle checkpoint: verification only. One new file, `scripts/shutdown_check.py`
(plus this note). Nothing under `src/` or `tests/` was touched and no product behaviour, thread
budget or test expectation was changed to turn anything green. Two of the named checks are red, so
per the checkpoint procedure the batch stops here rather than continuing into TASK_23.

**Change — `scripts/shutdown_check.py` (new).** A Qt-free parent plus a `--worker` mode in one file,
following the conventions of the other unattended checks (`scripts/desktop_checks/driver.py` for the
window, pumps and `ModalAnswerer`; `editions.Report` for the PASS/FAIL lines; `/proc` scanning as
`long_project.child_commands` does). The parent builds the synthetic fixtures once
(`shut_picture.mkv`: 60 s, 640×360 `testsrc2`, keyframe every 10 s, 440 Hz tone; `shut_tone.wav`:
20 s of 660 Hz — distinguishable picture and sound, so a decode has real work to do) and then runs
`--iterations` (default 24) **independent subprocesses**, cycling nine scenarios and two teardowns.
Each child: the real `MainWindow`, both files imported through the real bin queue, picture and sound
placed with Ctrl+G, a `MoveClipCommand` and its `undo` through the window's own command path, then
one owner given accepted work — six queued imports (copies in that run's own directory, because the
bin refuses the same path twice), a composition preview of 20–26 s through `preview_action`, a still
at 57 s, a 4-frame source step from the delivered picture, a real export render of 20–26 s, a relink
to a *copy* of the fixture, a selected-stream extraction of the video stream through the viewer's
own button, or a decoration pass at `BASE_PPS * 4` — one 40 ms pump, and then `win.close()`: the real
`closeEvent` → `_begin_window_shutdown()` path, with the check pumping only so that **the window's
own retry timer** can grant a deferred close. Afterwards the child asks each of the eight owners its
own `join(0)`, counts its own live children from `/proc`, and reports Qt's own
`QThread: Destroyed while thread` warnings through a `qInstallMessageHandler` it installs. Teardown
alternates `deleteLater()` with leaving the window to interpreter shutdown — the configuration the
recorded symptom came from. Closing over a live export really asks *"An export is still running.
Cancel it and quit?"*, so that prompt is answered `Yes` by the driver's `ModalAnswerer` as the other
checks answer their dialogs, and a modal the check had not arranged for is itself a failure. What
the parent decides per process: exit code with any fatal signal named, its own 150 s timeout plus
the worker's 90 s Qt deadline, per-process logs, an orphan scan (`/proc` cmdlines naming this run's
own scratch) after each child is gone, a crash-text scan, and a `RESULT {json}` line per child
collected into a machine-readable `SUMMARY {json}` and `summary.json`.

**Acceptance item 1 — every `shutdown_check` subprocess exits zero: MET.**
Command (once, exactly as named): `VIDEO_EDITOR_CHECK_DIR=/tmp/opencode/m22c/accept PYTHONPATH=src
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/shutdown_check.py` → **exit 0**; 24 iterations,
24/24 `RESULT` reports, sum of per-worker elapsed 149.9 s. Parent log
`/tmp/opencode/m22c/shutdown_check.log`; per-process logs
`/tmp/opencode/m22c/accept/shutdown_run/logs/run-NN-<scenario>-<teardown>.log`; summary
`/tmp/opencode/m22c/accept/shutdown_run/summary.json`.

1. *Exit codes, individual, iteration order:* `0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
   0, 0, 0, 0, 0, 0, 0` — 24 zeros; `nonzero_exits: 0`, `signals: []`, `timeouts: 0`. Per-iteration
   elapsed 6.13–7.48 s. Scenario counts: bare 3, import 3, preview 3, still 3, step 3, export 3,
   relink 2, extract 2, decorations 2; teardown `delete` 12 and `exit` 12.
2. *Which owner was live at each close* (`live_at_close_by_iteration`, the owners' own observation
   properties, measured just before `close()`): `[]`, `[imports]`, `[composition preview]`,
   `[composition still]`, `[source step]`, `[export]`, `[relink]`, `[stream preview]`,
   `[decorations]`, repeating — every one of the eight owners was in flight at the close at least
   twice (`bare` starts none by design). The three export iterations each answered the real
   "Export in progress" modal once (`answered_modals: {"Export in progress": 1}`).
3. *No running-`QThread` destruction:* `qt_qthread_reports: 0` in all 24 (51 Qt messages in total,
   all of them platform/backend notices such as `Using Qt multimedia with FFmpeg version 9.0.1` and
   `This plugin does not support propagateSizeHints()`); the parent's crash-text scan of all 24 logs
   (`Segmentation fault`, `bus error`, `core dumped`, `terminate called`, `double free`, `pure
   virtual method`, `QThread: Destroyed while thread`) hit **0** logs; Python threads at exit were
   `['MainThread']` in every one of the 24.
4. *No leaked child:* `children_after_close` and `children_at_exit` are 0 in all 24 (the child's own
   `/proc` scan, after the `deleteLater`/interpreter-shutdown teardown as well as before it), the
   parent's post-exit orphan scan found `orphans: 0`, and `ffmpeg_processes_alive_now: 0` at the end
   of the run.
5. *The close itself was clean:* `close_granted` true and `_shutdown_outstanding` `[]` in all 24,
   and each owner answered its own `join(0)` with `true` after the close in all 24 (all eight names,
   from `win._shutdown_owners()`).
   **Limitation recorded, not glossed:** `close_first_pass` is `true` in all 24 — every owner joined
   inside its own bounded `SHUTDOWN_JOIN_MS` wait — so the *deferred* close completed by the window's
   retry timer is **not** exercised at process level by this script; that remains the claim
   `tests/test_window_shutdown.py` makes at TASK_22b2.

**Acceptance item 2a — `scripts/long_project_check.py` passes its existing thread budget: NOT MET —
checkpoint failure.** Command (once, exactly as named):
`VIDEO_EDITOR_CHECK_DIR=/tmp/opencode/m22c/accept PYTHONPATH=src QT_QPA_PLATFORM=offscreen
.venv/bin/python scripts/long_project_check.py` → **exit 1**, 25 checks run: **24 pass, 1 fails**
(log `/tmp/opencode/m22c/long_project_check.log`; elapsed not captured — the run finished inside its
own 1800 s watchdog). The limit was **not** raised. The failing assertion, verbatim:

```
  FAIL  background work does not grow one thread per clip or per track  [20 OS threads in this
  process (6 of them Python threads: ['import-worker-1', 'import-worker-2', 'Dummy-1', 'Dummy-2',
  'process-runner-stdout', 'process-runner-stderr'])]
```

The recorded finding measured **18** against the bound of **16** and named only
`import-worker-1`/`import-worker-2`. This checkpoint measures **20**, so the gap is **4**, and two
new names appear: the subprocess runner's two reader threads (`process-runner-stdout`,
`process-runner-stderr`, with one decoration `ffmpeg` child still live at that instant — the
neighbouring check reports `1 child process(es): ['ffmpeg']`) and two unnamed Qt threads
(`Dummy-1`, `Dummy-2`). Why TASK_22/22b's close wiring cannot move this number: the count is taken
in `check_caches_and_footprint` (`scripts/desktop_checks/long_project.py:310`), which `run()` calls
at `long_project.py:354`, while `G.close_window()` is reached only at `long_project.py:371` — at the
measurement point the import pool is parked but has never been asked to stop, because only window
close calls `request_stop()`/`join()`. Reproducer: the same command, deterministically, in the same
leg. Not investigated further and not fixed: the alternatives are the import pool's **idle-exit**
contract (the option AGENTS/TASK_22 always allowed alongside stop/join) or restating where the
budget is measured, and both are outside this task's verification-only boundary. **Reviewer decision
required.**

**Acceptance item 2b — full pytest exit zero: NOT MET — checkpoint failure.** Command (once, exactly
as named): `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q` →
**exit 139**, reported by the shell as `Segmentation fault (core dumped)`, *after* printing
**`2 failed, 1220 passed, 15 errors in 674.22s (0:11:14)`** (log `/tmp/opencode/m22c/pytest.log`).
**Skips: 0** — the word "skipped" appears nowhere in the log, `ffmpeg`/`ffprobe` 8.1.3 are on `PATH`,
so every dependency-sensitive case ran for real and no case was excused. Two independent reds:

1. *15 errors and 2 failures, one cause:* `AttributeError: 'FakeImportController' object has no
   attribute 'request_stop'` at `src/video_editor/ui/main_window.py:3362`, and the same object
   missing `join` at `:3365`. `tests/test_import_session_isolation.py:124` `FakeImportController`
   does not implement the TASK_22 owner pair that `MainWindow._begin_window_shutdown` now calls on
   all eight owners (TASK_22b's wiring). 14 errors are *teardown* errors of
   `tests/test_import_session_isolation.py` cases, two of which also FAIL in the call:
   `test_closing_the_window_ends_the_session_so_a_late_import_publishes_nothing` and
   `test_the_epoch_moves_at_new_open_and_close_and_nowhere_else`. The 15th error is the
   session-scoped fixture `tests/conftest.py:75` `_no_window_outlives_the_session` meeting the same
   `AttributeError` on a window that an earlier one of those errors had already left unclosed, and
   it is reported against
   `tests/test_window_shutdown.py::test_a_slow_export_defers_the_close_until_its_barrier_opens`.
   This is a test-double gap left by TASK_22b; it is not repaired here.
2. *the exit-time abort, observed again:* the process died of **SIGSEGV with a core dump** after the
   summary line had printed — the symptom of the still-open "exit-time abort in GUI runs" item, at
   this checkpoint. The observed sequence, in order: the conftest session fixture raised
   `AttributeError` **inside** its loop over `qapp_instance.topLevelWidgets()` (`tests/conftest.py:75`),
   so the windows after that one were never shut down; then the abort followed the printed summary.
   `QThread: Destroyed while thread` appears **0** times in the log. Whether the escaped
   `AttributeError` caused the abort or merely preceded it is **not established** — nothing was run
   to isolate it, and this task must not fix it.
   The known flake `tests/test_still_mailbox.py::test_a_replacement_offered_during_a_take_survives_it_and_stops_the_superseded_decode`
   did **not** fire in this run. That is one observation, not a pass, and no rerun was done: the two
   reds above are deterministic `AttributeError`s and a fatal signal, not that timing trap, so a
   rerun would not have distinguished anything.

**Acceptance item 2c — `ruff check .`: MET.** Command (once): `.venv/bin/python -m ruff check .` →
**exit 0**, `All checks passed!`, 0.056 s. `scripts/shutdown_check.py` was also linted on its own
while it was being written (same result).

**Optional desktop shutdown run: RUN.** A display is present (a live GNOME/Wayland session with
`Xwayland :0`; `QT_QPA_PLATFORM=xcb .venv/bin/python -c "…QApplication([])…"` reports
`xcb platform reachable: xcb`, exit 0). So the optional run was done:
`VIDEO_EDITOR_CHECK_DIR=/tmp/opencode/m22c/xcb QT_QPA_PLATFORM=xcb PYTHONPATH=src
.venv/bin/python scripts/shutdown_check.py --iterations 2` → **exit 0**, both processes exit 0
(`bare`/`delete` 6.6 s, `import`/`exit` 6.3 s), 0 orphans, 0 Qt running-thread reports
(log `/tmp/opencode/m22c/shutdown_check_xcb.log`, platform reported as `xcb`). Two iterations only:
these windows appear on the reviewer's real desktop, so this is evidence that a real xcb session
starts and quits cleanly, not a 24-iteration desktop soak.

**Script development runs, stated because they were run.** Before the 24-iteration acceptance run,
`scripts/shutdown_check.py` was exercised on itself: `--iterations 2` (both exit 0) and
`--iterations 9` (one per scenario) → **exit 1** with run-05 `[export]` red at `exit 3`, "no RESULT
line": the real window shows the modal "Export in progress" when closed over a live export and
nothing answered it, so the worker hit its own 90 s deadline. That was the *script's* missing modal
answer, not a product defect, so the script was given the `ModalAnswerer` answer the other checks
use; two direct `--worker --scenario export` runs (both exit 0, export live at close, modal answered
once) confirmed the fix, and the acceptance run then ran 24 green. After the acceptance run, a
reporting bug in the script was found and fixed (the parent printed *its own* `QT_QPA_PLATFORM`
instead of the one the children inherited, so a first "desktop" attempt had silently run offscreen);
that is the xcb run above. No product check was rerun because of either script fix, and the 24
acceptance iterations were not rerun.

**Environment.** `.venv/bin/python` 3.14.10, PySide6 6.12.0 (Qt multimedia's own FFmpeg 9.0.1
backend), pytest 9.2.0, ruff 0.17.6, system `ffmpeg`/`ffprobe` 8.1.3 on `PATH`, Linux,
`QT_QPA_PLATFORM=offscreen` for all four named commands; scratch under `/tmp/opencode/m22c/`
(`VIDEO_EDITOR_CHECK_DIR`), nothing written inside the repository and no imported media modified.

**Still unverified after this checkpoint.** Everything the acceptance can only claim for synthetic
fixtures: no real film, no real playback judged by eye or ear, no long interactive session, no
multi-window session at process level, no crash-and-restart of a real process, nothing on Windows or
macOS. Specifically not exercised here: `run_app`'s own quit tail (`_quit_app_when_released`, the
second `app.exec()`, its `deleteLater`) — the script closes windows and lets the process exit rather
than driving a Ctrl+Q through `run_app`; and the deferred/retry-timer close at process level (see
item 1's limitation). The full-suite SIGSEGV's cause is unknown, and the thread-budget gap is
measured, not explained.

**Deferred findings (recorded, not investigated or fixed).**

1. Any check that closes a window while an export is running must answer the "Export in progress"
   `QMessageBox` first: `driver.ModalAnswerer` rejects an unarranged-for modal, so the close is
   refused and the run sits until its deadline. Observed as this script's own red baseline
   (`--iterations 9`, run-05 `[export]`, exit 3 at 90 s). `export_check.py` and
   `long_project_check.py` never close over a live export, so nothing else hits it today.
2. `scripts/long_project_check.py`'s child-process bounds are unchanged and passed this time
   (`background children stay bounded however long the timeline is` → peak 2;
   `background FFmpeg work stays a small constant` → 1), while the recorded history for that same
   bound is 3/2/3 across identical runs. Still scheduling luck, still the open item, no action.
3. `docs/progress.md`'s outstanding thread-budget item now needs a new measurement: 20 versus 16,
   and the measurement point precedes `close_window`. Updated in place there.

**BLOCKED.** Acceptance item 1 and `ruff` are green; the long-project thread budget (20 against an
unchanged 16) and the full-suite exit (2 failed / 15 errors, then SIGSEGV with core dump) are red.
No product or test file was changed to turn either one green and none will be without a reviewer
decision. `scripts/shutdown_check.py` is committed as the verification tool this checkpoint created.

### TASK_22c follow-up 1 — harness owner contract — DONE

**Boundary and cause.** Reviewer decision on TASK_22c item 2b: repair the harness, change no product
code. `tests/test_import_session_isolation.py::FakeImportController` (line 124 before this change) was
still the pre-TASK_22 double — `import_paths`, `cancel_all`, `pending_count`, `capacity` — while
`MainWindow._begin_window_shutdown` calls `request_stop()` (`src/video_editor/ui/main_window.py:3362`)
and then `join(SHUTDOWN_JOIN_MS)` (`:3365`) on all eight owners. Every case in that file therefore
raised `AttributeError` at its close and left its window open for `tests/conftest.py`'s session
fixture to meet a second time.

**Change 1 — `tests/test_import_session_isolation.py` (the fake, plus two checks).**
`FakeImportController` now carries the owner pair and the `stopping` property, matching the contract
recorded under "## TASK_22":

- `request_stop()`: one-way flag, idempotent, never waits, and it puts every live job through the
  fake's own cancel path — the new `_finish`, which is what `cancel_all`'s `report_on_cancel` and the
  test's `deliver` already used — landing it once as `CANCELLED_MESSAGE` on the calling thread, so
  afterwards `pending_count()` is 0 and each accepted job has exactly one terminal state.
- `join(timeout_ms)`: `ValueError` for a non-int, a `bool` or a negative value, in the same wording as
  the real `ImportController.join`; implies `request_stop()`; answers `True` only while it owns no
  live job. A stop that stopped nothing would therefore leave the window's close **deferred**, and the
  two named checks would report a failure rather than pass quietly.
- `import_paths` after the stop returns `ImportSubmission((), tuple(requested))` — every path refused
  by name, no job created and nothing to answer.
- `_finish` is factored out of `deliver`, and `deliver` stays callable after a cancellation on
  purpose: putting a late success/failure/cancel report into the file is what this file exists to do.
- Two existing checks were strengthened, not relaxed:
  `test_closing_the_window_ends_the_session_so_a_late_import_publishes_nothing` now asserts
  `win._shutdown_preview() is True`, `fake.stopping is True`, `fake.pending_count() == 0` and
  `fake.outcomes_of(old_job) == ["cancelled"]` before the late report is placed;
  `test_the_epoch_moves_at_new_open_and_close_and_nowhere_else` asserts the shutdown answer is `True`
  and that the owner is left stopped with nothing live. Nothing was skipped, xfailed or removed.

**Change 2 — `tests/conftest.py` (the session teardown is honest about the bool).**
`_no_window_outlives_the_session` reads `_shutdown_preview()`'s answer instead of discarding it. The
order is unchanged (cancel a running render → `_shutdown_preview()` → `close()` → `shutdown_all()` →
`deleteLater()`/`processEvents()` → `gc.collect()`), but a window whose shutdown answers `False` is
not closed, not scheduled for deletion and not counted as released: it is collected together with its
`_shutdown_outstanding` owner names, the other windows are still shut down first so one bad window
cannot abandon the rest into Qt's exit teardown, and the fixture then raises `RuntimeError` naming
that window and those owners. Consequence for the checkpoint: a test that leaves a window in a
legitimately deferred shutdown at session end now surfaces as that fixture error instead of being
closed over.

**Red baseline, captured before any edit.** `PYTHONPATH=src QT_QPA_PLATFORM=offscreen
.venv/bin/python -m pytest -q tests/test_import_session_isolation.py` → **2 failed, 13 passed,
15 errors in 5.98 s**, exit **134** (the process then aborted, core dumped, after printing
`QThread: Destroyed while thread '' is still running`); 0 skipped. All 15 cases error at teardown, at
the fixture's own `win.close()` (`tests/test_import_session_isolation.py:238`), and the two named
cases also fail in the call:

```
test_closing_the_window_ends_the_session_so_a_late_import_publishes_nothing  (…:470)
E   AttributeError: 'FakeImportController' object has no attribute 'request_stop'
src/video_editor/ui/main_window.py:3362: AttributeError

test_the_epoch_moves_at_new_open_and_close_and_nowhere_else                  (…:499)
E   AttributeError: 'FakeImportController' object has no attribute 'request_stop'
src/video_editor/ui/main_window.py:3362: AttributeError
```

and their teardown passes reach the same object missing `join` at `src/video_editor/ui/main_window.py:3365`.

**Acceptance and evidence** (each named command run once; `.venv/bin/python` 3.14.10, pytest 9.2.0,
ruff 0.17.6, `QT_QPA_PLATFORM=offscreen`; **0 skips in every run**, so nothing was excused):

1. `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
   tests/test_import_session_isolation.py` → **15 passed / 0 failed / 0 errors / 0 skipped in 5.24 s,
   exit 0**, process exited normally. Both named nodes pass —
   `test_closing_the_window_ends_the_session_so_a_late_import_publishes_nothing`,
   `test_the_epoch_moves_at_new_open_and_close_and_nowhere_else` — and no teardown cascade remains in
   the file.
2. `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_import_stop.py
   tests/test_window_shutdown.py` → **24 passed / 0 failed / 0 skipped in 10.91 s** (24 collected: the
   file's 5 and 12 checks, the latter parametrised to 19). Run once more only to capture the exit
   status the first run's redirect had masked: **24 passed in 10.78 s, exit 0**. Neither file was
   edited, so the real owner contract and the real-window shutdown checks are the same checks as at
   TASK_22/22b/22c.
3. `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_imports.py
   tests/test_media_bin.py` → **6 passed / 0 failed / 0 skipped in 7.03 s, exit 0** (2 + 4 cases):
   ordinary GUI and import teardown still releases its windows under the changed fixture.
4. `.venv/bin/python -m ruff check tests/test_import_session_isolation.py tests/conftest.py` →
   **All checks passed!, exit 0**.

**Not run** (the checkpoint owns them): the full suite, `scripts/long_project_check.py`,
`scripts/shutdown_check.py`, any other test file and the desktop scripts. TASK_22c's thread-budget red
(20 against 16) and the exit-time abort are untouched here and stay open.

**Deferred findings (recorded, not investigated or fixed).**

1. The exit-time abort item is independent of this harness gap: the red baseline above aborted with a
   core dump (`QThread: Destroyed while thread '' is still running`, exit 134) from one file alone —
   the same "session fixture raised inside its loop over `topLevelWidgets()`" sequence TASK_22c
   recorded at suite level, but a different signal than the suite's SIGSEGV. The same file now exits
   0, so this trigger is gone while the item itself remains open.
2. `tests/test_import_session_isolation.py`'s fake and `media/importer.py::ImportController` are now
   two independent statements of the same owner contract, with nothing mechanical tying them together;
   a future change to the real `request_stop`/`join` semantics can still drift from the fake unnoticed
   (this is how this defect arrived). No existing task covers that.

DONE

## TASK_22c-fix2 — the import pool retires its idle workers — BLOCKED

**Boundary.** The reviewer's decision on the open thread-budget item, taken on the product side:
`src/video_editor/media/importer.py` (`ImportController` and its own workers only), one new check in
`tests/test_import_stop.py`, one clause of `docs/architecture.md` whose sentence this change makes
differently-true, and this note. Nothing under `scripts/` was touched: the 16-thread bound is
unchanged, the measurement point is unchanged, and no other owner's threads (the Qt worker threads,
the runner's reader threads) were touched.

**Change — the retirement rule (`media/importer.py`).**

- New module bound `WORKER_IDLE_EXIT_SECONDS = 2.0`: a worker parked on an **empty** queue for that
  long exits its loop and removes itself from `_workers`, in the same critical section that hands jobs
  out (`_next_job` now answers `(job, keep_working)`; `(None, False)` means "this worker ends"). That
  answer is reached from `self._stopping` or from the idle timeout **only after re-reading `_pending`
  as empty** — a submission can take the guard between the wait timing out and that line, and a
  worker must never walk away from a queued job. A controller that is not importing now owns no
  thread at all.
- Retirement never drops accepted work. It leaves only an empty queue, so no job loses the worker that
  promised to run it; every accepted job still reaches exactly one terminal state through the
  unchanged `cancel`/`_finish` critical section; `request_stop()` is still one-way, idempotent and
  nonblocking (tokens set inside the guard, queued jobs completed on the requesting thread); and
  `join(timeout_ms)` keeps its exact semantics — `ValueError` for a non-int/`bool`/negative argument,
  `True` only when nothing owned remains, plain joins, never `processEvents`, never a destroyed
  running thread — because a retired worker has already left the owned list, which cannot turn a
  `True` join into a `False` one.
- The pool restarts on demand and stays bounded. `import_paths` still calls `_start_workers_locked`,
  whose `len(self._workers) < max_workers` test now counts **live** workers, so a submission replaces
  only what retired and `max_workers` still bounds the pool. Worker names come from a spawn counter
  (`import-worker-1`, `import-worker-2`, then `import-worker-3` for a replacement): a replacement can
  appear while another worker of the same pool is still running, and reusing a name slot would give
  two live threads the same name.
- Why this is not per-job churn worse than the pool: inside one burst the queue is never empty long
  enough to retire — the bin hands over a whole batch in one `import_paths` call and the gap between
  two jobs of a burst is one probe — so the rule costs at most one `Thread` creation per idle gap,
  against the `ffprobe` child every job already costs. The new check asserts the observed retirement
  latency is not below the stated bound (less a documented 0.5 s measurement slack), so an
  implementation that spawned and dropped a thread per job would fail it.
- Public surface unchanged: `import_paths`, `cancel`, `cancel_all`, `pending_count`, `wait`,
  `capacity`, `max_workers`, `max_pending`, `request_stop` and `join` behave as before; only
  docstring wording that said the pool "stays running" was corrected (`wait`, and the module's
  bounds/shutdown sections now state the retirement rule).

**Red baseline, captured before the product edit.** `PYTHONPATH=src QT_QPA_PLATFORM=offscreen
.venv/bin/python -m pytest -q tests/test_import_stop.py tests/test_import_jobs.py` → **1 failed /
21 passed / 0 skipped in 24.92 s, exit 1** (log `/tmp/opencode/m22d/red_baseline.log`). The single red
is the new node, and it fails on behaviour, naming the parked threads:

```
AssertionError: the idle pool still owns ['import-worker-1', 'import-worker-2'] 20.0 s after its
last job finished: nothing retires a worker that has nothing to do
```

**Acceptance and evidence** (each named command run once; `.venv/bin/python` 3.14.10, pytest 9.2.0,
ruff 0.17.6, `ffmpeg`/`ffprobe` 8.1.3 on `PATH`, `QT_QPA_PLATFORM=offscreen`; **0 skips in every
pytest run**, the word "skipped" appears nowhere in the logs):

1. `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_import_stop.py
   tests/test_import_jobs.py` → **22 passed / 0 failed / 0 skipped in 6.91 s, exit 0**
   (`/tmp/opencode/m22d/item1_green.log`). The new node is
   `tests/test_import_stop.py::test_an_idle_pool_retires_its_workers_and_a_later_submission_restarts_it`:
   it records the thread each fake probe call ran on (4 accepted jobs → exactly 2 `import-worker-*`
   threads), then waits only in order to *observe* and asserts `pool.alive()` — read from
   `threading.enumerate()`, never from elapsed time — is `[]`, and that those two burst `Thread`
   objects answer `is_alive() is False`; it asserts the disappearance was not seen before
   `WORKER_IDLE_EXIT_SECONDS − 0.5 s`, which is the anti-per-job-churn half; then a later 2-path
   submission is accepted, runs on **new** pool threads (`restarted.isdisjoint(burst_threads)`, no more
   than `max_workers` of them) and publishes a real `Asset` with `error is None`, with
   `Harness.assert_exactly_one_each` over all 6 jobs and `pending_count() == 0` still holding. The
   file's five existing checks are unedited and green with their exactly-one-terminal-notification
   assertions intact — `test_request_stop_never_waits_and_a_short_join_reports_false`,
   `test_a_stopped_controller_refuses_new_work_and_starts_no_thread`,
   `test_join_after_the_barrier_is_true_and_each_accepted_job_answered_once`,
   `test_join_stops_and_reaps_real_children_and_leaves_no_thread`,
   `test_a_controller_that_never_probed_joins_at_once_and_stays_shut` — as are all 16 checks of
   `tests/test_import_jobs.py`.
2. `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_imports.py
   tests/test_import_session_isolation.py` → **17 passed / 0 failed / 0 skipped in 5.56 s, exit 0**
   (2 + 15).
3. `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/long_project_check.py` — run
   **once**, log `/tmp/opencode/m22d/long_project.log`, **exit 1**; 22 reported checks: **21 pass, 1
   fails**; ~10.8 s wall clock read from the run's own file timestamps (started 18:52:26.75, exit
   status written 18:52:37.54); scratch `/tmp/video_editor_desktop_check/long_run` (the script's own
   default; nothing written inside the repository). The thread line, verbatim:

```
  FAIL  background work does not grow one thread per clip or per track  [18 OS threads in this
  process (4 of them Python threads: ['Dummy-1', 'Dummy-2', 'process-runner-stdout',
  'process-runner-stderr'])]
```

   **The retirement is proven to have removed the import pool's two threads:** the same line read **20**
   OS threads and named `import-worker-1`/`import-worker-2` at the TASK_22c checkpoint; both names are
   now absent and the count is **18**. **The check is still red — 18 against the unchanged 16 — so this
   task is BLOCKED**, and no other owner was refactored and no bound or measurement point moved to
   make it green. What the remaining threads belong to, each named:
   - `Dummy-1`, `Dummy-2` — the two **persistent Qt worker threads** given stop/join contracts in
     TASK_22a3 and TASK_22a4: `ui/render_worker.py::StillController` (its `WorkerThread` created and
     `start()`ed at `:799`/`:805`) and `SourceStepController` (`:1315`/`:1323`). Each is a
     `QThread` parked in `exec()` from window construction until window close, which this check only
     reaches at `scripts/desktop_checks/long_project.py:371`, after the count at `:311`; PySide shows
     such a Qt thread in `threading.enumerate()` as `Dummy-*`. (Recorded honestly: `threading` keeps a
     dummy entry even after the foreign thread ends, so the two names identify those owners but are not
     by themselves proof that both OS threads were live at that instant — the 18-versus-16 OS count is
     the measurement, and it did not include the import pool's two.)
   - `process-runner-stdout`, `process-runner-stderr` — the TASK_13 runner's per-child reader pair, and
     **a child was live at the measurement**: the neighbouring check reads
     `1 child process(es): ['ffmpeg']`, a decoration decode started by `win.refresh_decorations()` at
     `long_project.py:294`.
   - the check's own main thread, which that `python_threads` list excludes by construction
     (`t is not threading.main_thread()`), plus **13 further OS threads** that are native/Qt-created and
     invisible to `threading.enumerate()` — exactly the situation the check's own comment at
     `long_project.py:304-306` describes. Which Qt facilities own those 13 was not investigated: it is
     outside this boundary.

   So the import pool's contribution to that reading is now zero, and the 2 still over the bound belong
   to those persistent Qt owners (or to where the budget is measured). Whether to release them earlier
   or restate the measurement point is a reviewer decision.

4. `.venv/bin/python -m ruff check src/video_editor/media/importer.py tests/test_import_stop.py` →
   **All checks passed!, exit 0**.

**Not run** (the checkpoint owns them): the full pytest suite, any other test file,
`scripts/shutdown_check.py` and every other desktop script.

**Deferred findings (recorded, not investigated or fixed).**

1. `docs/architecture.md`'s invariants list still carries the older bullet "Import: one background
   thread per file (`media.importer`)", untrue since TASK_14's bounded pool; only the current-contract
   paragraph, whose `wait()` sentence this change made false, was corrected here.
2. That thread-count line is scheduling-dependent where it is taken: the `process-runner-*` pair
   exists only while a decoration child is alive, so the same scenario can legitimately read a count
   2 threads apart. Related to the existing "brittle resource bound" item for this script; no action.

**BLOCKED.** The product change is in and its own acceptance (items 1, 2, 4) is green, and item 3 shows
the import pool now releases both of its threads at the measurement point; the long-project thread
budget still fails at 18 against 16 for threads this boundary does not own.

### TASK_22c re-verification after fix1 + fix2 — BLOCKED

**Boundary.** Verification-only closure pass of the TASK_22c lifecycle checkpoint, run by a separate
worker at HEAD `56d49fdaecb179651d1c2565eb8e867f447ea484` (branch `master`, worktree clean before the
first command and after the last). **No file under `src/`, `tests/` or `scripts/` was changed**, no
bound or measurement point was moved, no expectation was edited, and each of the four named commands
was run **once**. Logs, exit statuses and wall-clock timings are saved under `/tmp/opencode/m22e/`.
Nothing here is a fix, a root cause or a restatement of any acceptance line as passed; the one red
check is recorded as red.

**Environment.** `.venv/bin/python` 3.14.10, PySide6 6.12.0, pytest 9.2.0, ruff 0.17.6, system
`ffmpeg`/`ffprobe` 8.1.3 on `PATH` (Qt multimedia's own backend reports FFmpeg 9.0.1 in the scripts'
banner), Linux 7.3.6-200.fc44.x86_64, `QT_QPA_PLATFORM=offscreen` for all four commands. Each command
was run exactly as named, so `VIDEO_EDITOR_CHECK_DIR` was **not** set and scripts 1 and 2 used their
own default scratch, `/tmp/video_editor_desktop_check/` — different from the TASK_22c checkpoint,
which redirected it to `/tmp/opencode/m22c/accept`. Nothing was written inside the repository and no
imported media was modified.

**1 — `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/shutdown_check.py` → exit 0**,
wall clock 158.89 s (2 m 38.885 s; log `/tmp/opencode/m22e/01_shutdown_check.log`, scratch
`/tmp/video_editor_desktop_check/shutdown_run`, machine-readable
`…/shutdown_run/summary.json`). Default 24 independent worker processes, cycling the nine scenarios
and both teardowns, offscreen, parent per-process timeout 150 s, worker Qt deadline 90 s. Banner
verbatim: `python: 3.14.10  platform: offscreen` and `media tools: FFmpeg backend: ffmpeg 8.1.3,
ffprobe 8.1.3`.

1. *Every subprocess exit code* (`SUMMARY.exit_codes`, in iteration order 00–23): `0, 0, 0, 0, 0, 0, 0,
   0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0` — 24 zeros, with `nonzero_exits: 0`,
   `signals: []`, `timeouts: 0`, `failed_iterations: []`. Each per-run line names its own exit code,
   e.g. `run-05 [export/exit] exit 0 in 6.1 s; live at close: ['export']; problems: none`. Per-run
   elapsed 6.08–7.48 s. Scenario mix: bare 3, import 3, preview 3, still 3, step 3, export 3, relink 2,
   extract 2, decorations 2; teardown `delete` 12 / `exit` 12.
2. *What was in flight at each close:* `live_at_close_by_iteration` cycles `[]`, `[imports]`,
   `[composition preview]`, `[composition still]`, `[source step]`, `[export]`, `[relink]`,
   `[stream preview]`, `[decorations]`, so all eight owners were live at a close at least twice
   (`bare` starts none by design).
3. *Counts alongside the exit codes:* `qthread_reports: 0`, `crash_text_hits: 0` (parent's scan of all
   24 logs for `Segmentation fault`, `bus error`, `core dumped`, `terminate called`, `double free`,
   `pure virtual method`, `QThread: Destroyed while thread`), `orphans: 0`, `children_at_exit: 0`,
   `ffmpeg_processes_alive_now: 0`.
4. *Limitation carried forward unchanged:* `close_first_pass_by_iteration` is `true` in all 24, so
   every owner joined inside its own bounded `SHUTDOWN_JOIN_MS` wait and the **deferred** close via the
   window's retry timer is still not exercised at process level by this script.

**2 — `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/long_project_check.py` →
exit 1**, wall clock 10.291 s (log `/tmp/opencode/m22e/02_long_project.log`, scratch
`/tmp/video_editor_desktop_check/long_run`). Reported checks: **21 pass, 1 fail** (`FAILED: 1 failed
check(s)`), 843 clips / 3 tracks / 7206 s. The thread-budget line, verbatim and unchanged from
TASK_22c-fix2:

```
  FAIL  background work does not grow one thread per clip or per track  [18 OS threads in this
  process (4 of them Python threads: ['Dummy-1', 'Dummy-2', 'process-runner-stdout',
  'process-runner-stderr'])]
```

**This is the checkpoint's red: 18 OS threads against the unchanged bound of 16.** `import-worker-*`
remains absent from the list, consistent with fix2's idle-exit. It is recorded, not investigated and
not fixed: the remaining threads belong to owners this pass does not own, and the reviewer decision
about releasing them earlier or restating the measurement point is still open. The script's
process-count checks passed in this run (`background children stay bounded however long the timeline
is` → `peak 2 child process(es): ['ffmpeg', 'ffmpeg']`; `background FFmpeg work stays a small
constant` → `1 child process(es): ['ffmpeg']`) — the recorded scheduling-luck item for those bounds
is unchanged.

**3 — `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q` → exit 0**, wrapper
wall clock 674.89 s (11 m 14.886 s), pytest's own timing in the summary line below (log
`/tmp/opencode/m22e/03_pytest.log`, exit status `/tmp/opencode/m22e/03_pytest.exit`). Summary line,
verbatim:

```
1223 passed in 673.54s (0:11:13)
```

0 failed, 0 errors, **0 skipped** — the words `skipped`, `failed` and `error`/`ERROR` appear 0 times in
the log, so no dependency-sensitive case was excused and `ffmpeg`/`ffprobe` 8.1.3 were used for real.
The 15 teardown errors and 2 failures recorded at TASK_22c item 2b (`FakeImportController` missing the
owner pair) are not present in this run's log, which is what follow-up 1 predicted; that is an
observation about this run, not a re-audit of what those tests assert.

*The process survived its own exit this time.* Exit status **0**, and the crash-text scan of the log
finds 0 hits for `Segmentation fault`, `core dumped`, `bus error`, `terminate called`, `double free`,
`pure virtual method` and `QThread: Destroyed while thread`. So the exit-time abort **did not
reproduce in this run** — one observation, and per the open item it is still not proven gone. Nothing
was run to establish why it did not reproduce, and no second suite run was done. The exit-status
plumbing was checked separately against a stub that exits 139 through the same redirect-plus-`time`
wrapper (it recorded 139), so the recorded 0 is the process's own status and not an artifact of the
redirect.

The known flake `tests/test_still_mailbox.py::test_a_replacement_offered_during_a_take_survives_it_and_stops_the_superseded_decode`
**did not fire**. No rerun of the suite was performed: there was no red to separate from that timing
trap, so a second run would have distinguished nothing.

**4 — `.venv/bin/python -m ruff check .` → exit 0**, `All checks passed!`, 0.036 s (log
`/tmp/opencode/m22e/04_ruff.log`). Repository-wide, not limited to changed files.

**Checkpoint state after this pass.** Commands 1, 3 and 4 completed with exit 0 as recorded above;
command 2 is **red at 18 against the unchanged 16**, so the lifecycle checkpoint does not close green
and the batch remains gated on the reviewer decision already recorded under TASK_22/22c/22c-fix2. The
exit-time abort remains open as a reviewer-deferred item: this run did not show it, and this pass does
not claim it is fixed.

**What this does NOT verify.**

- It does not make the thread budget pass, explain it or settle it. The 18-versus-16 reading is taken
  in `check_caches_and_footprint`, before `G.close_window()`, at the unchanged measurement point
  recorded under TASK_22c and TASK_22c-fix2; which facilities own the 13 native/Qt threads invisible
  to `threading.enumerate()` was not investigated, and the reading is scheduling-dependent (the
  `process-runner-*` pair exists only while a decoration child is alive), so it is not a steady-state
  thread count for a real editing session.
- The 24 `shutdown_check` processes are synthetic-fixture, offscreen, single-window runs on two small
  generated files. Not verified: real films, real playback judged by eye or ear, long or interactive
  sessions, multi-window sessions at process level, a real desktop quit through `run_app`'s own tail
  (`_quit_app_when_released` and its second `app.exec()`), crash-and-restart of a real process, and
  anything on Windows or macOS. With `close_first_pass` true in all 24, the deferred/retry-timer close
  is still unexercised at process level.
- One green full-suite exit at 0 is not evidence that the exit-time abort is gone; the open item says
  it has never been proven gone, and this pass neither reproduced nor retired it. A rerun was not done,
  so nothing here measures how often the abort occurs.
- Nothing was verified about media or perceptual quality beyond what these scripts already measure on
  synthetic fixtures, and nothing here touches assisted alignment, real-film correspondence or the
  human readiness gates (TASK_37c/37d).
- This pass re-ran the checkpoint's commands only. It did not re-audit existing tests for whether they
  assert the right behaviour, and it changes no claim made by the TASK_22c, follow-up 1 or
  TASK_22c-fix2 records except that the suite and shutdown checks were measured again at this HEAD.

BLOCKED

## Outstanding environment checks

- **Group A (TASK_12b–12n) is complete; TASK_12 as such remains unaccepted.** The picture
  baseline is now green: `tests/test_picture_identity.py` 34 passed, the whole suite
  **940 passed / 0 failed / 0 skipped in 531.61 s**, `ruff` clean, and the two unattended
  workflows that were green stayed green (`ab_workflow_check.py` exit 0;
  `desktop_checks/export_check.py` 134/134 after the *script* was updated off a removed
  internal). `long_project_check.py` is flaky on its child-process bound — see the item at
  the end of this list. Interlaced and HDR now have explicit refusals and fixtures
  (TASK_12l). See `TASK_12.md` §6–§8 for the historical record of what the unaccepted
  commit left behind.
- **Two named follow-ups from TASK_12n, deliberately not fixed there.** (1) On a
  fine-timescale stream the probe's declared end can exceed the last measured picture by
  more than one container tick (measured: 150 pictures ending at `149/25` in a stream
  declared `6` s), so the plan builds a tail hold over material that is not there and
  then reports that item as sampled inexactly. Correcting the metadata shortens the
  composition, so this needs one decision across probe, plan and UI rather than a local
  patch — raised at the group C/D review. (2) The still and preview paths read a reading
  window's picture stamps per item, described in that task's report as roughly three
  times the picture decode work per window; not re-measured by the orchestrator, and it
  belongs with the cache/scaling budget of TASK_24–32.
- **Named subprocess defects that TASK_13's runner now exists to remove** (confirmed by
  reading the code, deliberately not fixed in TASK_13 because it was primitive-only).
  Migrated so far: `media/ffprobe.py` (TASK_14); all of `render/exporter.py` plus
  `render/graph.py::encoder_available` (TASK_16), which removed the worst of them —
  `exporter._run` could only notice cancellation **inside** `for line in proc.stdout` and
  never read `proc.stderr` until after `proc.wait()`, so a child whose stderr exceeded
  65 536 bytes while stdout was idle blocked forever and a cancel request was never seen;
  and `media/framegrab.py`, `media/frameindex.py` and `media/frameprobe.py` (TASK_17),
  which also bounded the rawvideo still decodes to exactly `width × height × 3` and made a
  cancelled picture read an answer of its own.
  Still standing: (1) `media/waveform.py::_stop` does
  `terminate(); wait(timeout=2)` then `kill()` with **no `wait()` after `kill()`**, so the
  child is reaped only when the `Popen` object is collected (TASK_17b2); the identical
  `media/thumbnails.py::_stop` was removed in TASK_17b when that pass moved onto the runner.
  (2) Two
  `subprocess.run(..., capture_output=True, timeout=…)` sites — `media/capability.py:293`
  (the picture-capability preflight a still and an export both go
  through, so a cancellation there is still noticed only between steps) and
  `diagnostics.py:68` — have no cancellation and no size bound; `media/extractor.py` was
  moved onto the runner in TASK_17c.
- **Open: the import pool's parked threads break the long-project thread budget.**
  `scripts/long_project_check.py` fails "background work does not grow one thread per clip
  or per track": 18 OS threads against a bound of 16, the extra two named
  `import-worker-1`/`import-worker-2`. Measured in worktrees with `PYTHONPATH` per
  revision: `6ae4e10` (before TASK_14) 16 threads / 0 Python threads / exit 0 twice;
  `ea87f54` (TASK_14) 18 threads / exit 1 twice; identical at TASK_16's HEAD, so the
  render migration neither caused nor hides it. The bound predates the bounded pool, which
  parks two daemon threads per controller forever (a full-suite run accumulates ~23 across
  controllers). TASK_22 owns the stop/join or idle-exit contract; the bound has **not**
  been widened to make the check pass.
  `media/ffprobe.py` was the first site moved onto the runner (TASK_14).
  **Measured again at the TASK_22c checkpoint (red there, limit unchanged): 20 OS threads against
  the same 16**, naming `import-worker-1`/`import-worker-2` *plus* `process-runner-stdout`/
  `process-runner-stderr` (one decoration `ffmpeg` child still live at that instant) and two unnamed
  Qt threads `Dummy-1`/`Dummy-2`. TASK_22/22b's close wiring cannot change this reading: the count
  is taken in `check_caches_and_footprint` (`scripts/desktop_checks/long_project.py:310`, called at
  `:354`) and `G.close_window()` only runs at `:371`, so the pool is parked-but-unstopped at the
  measurement point. Needs one decision — the import pool's idle-exit, or where the budget is
  measured — held for the reviewer.
  **Measured again at TASK_22c-fix2, which implemented the import pool's idle-exit: 18 OS
  threads against the same unchanged 16, exit 1.** `import-worker-*` is **gone** from that
  list: the four Python threads named are now `Dummy-1`/`Dummy-2` (the persistent Qt workers
  wired in TASK_22a3/22a4) and `process-runner-stdout`/`process-runner-stderr` (the TASK_13
  runner's reader pair for the one decoration `ffmpeg` child live at that instant). The
  import pool no longer contributes to this reading; the remaining 2 over the bound belong to
  those other owners, and whether they should be released earlier or the measurement point
  restated is still a reviewer decision. See the TASK_22c-fix2 record.
- **Resolved in TASK_12h: the three GUI stepping tests that were red at `52f586e`.**
  `tests/test_preview_gui.py` is now green (30 passed). They were: the stale
  `MainWindow._timestamps_for` call, a wording expectation for an unmeasurable position
  that could only be met by lying, and an `AttributeError` on a refused out-of-horizon
  playhead. Recorded because the unaccepted TASK_12 commit shipped them red — it never
  ran the full suite — and they sat unnoticed for six milestones.
- **Open: one autosave GUI test is load-sensitive.**
  `tests/test_project_save_gui.py::test_autosave_snapshots_unsaved_work_and_restore_brings_it_back`
  failed in both full-suite runs the 12e worker made (`assert 10 == 1` snapshots after a
  2 s pump at a 0.05 s interval) and passed when the file is run alone — measured
  27 passed in 24.80 s in this tree and 27 passed in 24.33 s in a clean worktree at
  `52f586e`. It has also failed under concurrent benchmark load in a TASK_12f run
  (`assert 4 == 1`) and passed in the unloaded full suite (5 failed / 768 passed), so it
  is a timing-dependent test, not a regression from 12b–12f, but it will pollute every
  future full-suite checkpoint. It needs a fake clock or an explicit pump rather than a
  longer sleep; that belongs with TASK_12m (the first checkpoint that runs the whole
  suite) or TASK_35's CI work.
- **Open: `scripts/long_project_check.py` has a brittle resource bound.** "rendering uses a
  bounded number of FFmpeg processes" asserts `peak_children <= 2`; measured across three
  runs of the identical scenario: peak 3 (fail), peak 2 (pass), peak 3 (fail), everything
  else passing each time. Instrumenting the counter
  (`/tmp/opencode/m12m/child_probe.py`) shows the peak is the encode overlapping *incidental*
  background children — a thumbnail decode, `ffmpeg -encoders`, a capability
  `-show_streams` probe, an index `-show_frames` probe — so it measures scheduling luck, not
  a process leak. Needs restating as "one encode process at a time plus a bounded number of
  background probes", or folding into the group B/C lifecycle work. Left as-is at the
  checkpoint rather than widened to fit a run. Distinct from the current failure in the same
  script, which is the import pool's two parked threads against a 16-thread budget (see the
  thread-budget item above); at TASK_16 every process check in this script passes.
- **Closed for the source preview by TASK_19: the GUI-thread subprocess scan.**
  `ui/viewer.py` now submits `extract_stream_window(...)` to `ui/preview_worker.py` and
  applies the answer on the window thread instead of running it on that thread, sized to
  the whole stream (`end - origin`) as before. What remains of the item is the interval
  itself (still the whole stream when its end is known) and the per-request `ve_preview_*`
  directory, which still has no retention policy — see the TASK_19 record.
- **Open: a float reaching the rational core dies late.**
  `render/plan.ceil_to_time_base(Fraction, float)` raises
  `AttributeError: 'float' object has no attribute 'numerator'`. The domain rule is exact
  rationals, so a float should be refused by name at the boundary; found by the checkpoint's
  own measurement script (`duration - 4 - 1/25`), not by a test.
- **Open: the repository is not `ruff format`-clean.** `ruff format --check` would
  reformat 63 pre-existing files. Tasks so far keep `ruff check` clean and match
  surrounding style; deciding whether to make formatting enforced (and in CI, TASK_35)
  is a reviewer call, not something to slip into a corrective task.
- **Open: the audio path has never been *heard*.** TASK_11 measured slice extent,
  resampling, fades, chunk joins and mix levels on decoded samples, and the
  desktop checks measure tones and levels in the rendered file; nobody has
  listened to a resampled or retimed clip on real speakers. What only a human can
  judge is whether FFmpeg's resampler and `atempo` sound acceptable on speech and
  music (as opposed to on sine tones), and whether a 44.1 kHz source inside a
  48 kHz mix is audibly worse than an ordinary resample.
- **Open: chunk joins are proven for lossless material only.** The measured
  zero-deviation result covers PCM sources; a *lossy* source (AC3/AAC/DTS) read
  from two chunks seeks to a keyframe/priming boundary, and that difference has
  never been measured. The documented promise is a bounded tolerance, and no test
  asserts it for a lossy source.
- **Open: the new output checks are timed only on short fixtures.** Decoding the
  produced sound and the two-second source-tail probes are cheap here; the cost on
  a feature-length export (and on many clips that each end at their stream's end)
  is unmeasured.
- **Open: exit-time abort in GUI runs.** A test run (and, on the same code path, a
  real quit) can die *after* its result is known: SIGSEGV, bus error, or
  `QThread: Destroyed while thread 'clip-decorations' is still running` followed by
  a core dump, while destroying Qt objects during interpreter shutdown. It was
  reproducible at will in one configuration and intermittent elsewhere; the shutdown
  paths were made idempotent, media sources released on close, and windows destroyed
  while `QApplication` is still alive (see TASK_08 findings). It has not been seen
  since, and it has not been proven gone: nothing in this project repeatedly runs the
  suite to hunt for it, so treat it as unresolved. What would settle it is a
  deterministic teardown — windows destroyed by the code that created them, no
  QObject outliving its owner — rather than a teardown order that happens to work.
  **Seen again at the TASK_22c checkpoint:** the full suite printed
  `2 failed, 1220 passed, 15 errors in 674.22s` and the process then died of SIGSEGV with a core
  dump (exit 139), with `QThread: Destroyed while thread` appearing 0 times in the log. Immediately
  before that, the session teardown fixture `tests/conftest.py:75` had raised `AttributeError`
  *inside* its loop over `topLevelWidgets()` (`FakeImportController` lacks the TASK_22 owner pair),
  so the windows after that one were never shut down — causation not established. See the TASK_22c
  record. Separately, that record now measures the repeated-shutdown case directly: 24 fresh
  real-window processes closed and quit offscreen with 0 such reports, 0 leaked children and 0 fatal
  signals, plus 2 more under real xcb.
- The two-edition workflow (TASK_08) has been validated on synthetic editions
  only: the fixtures are measurable, but nobody has yet run the recipe on two real
  cuts of one film. The procedure for that is README ▸ *Real-film smoke test*;
  the perceptual judgements it asks for (glitches at cuts, drift over minutes,
  whether a thumbnail or envelope is readable at a given zoom) cannot be automated
  away. See the TASK_08 limitations above.
- Preview and still-frame correctness was verified by measurement (container
  parameters, index-selected frame colours compared with the export, spectral
  audio share, playback position mapping in tests). What has **not** been verified
  is perceptual: the checks run with dummy video/audio outputs, so nobody has
  watched or listened to a preview on real speakers, and the visual quality of the
  speed-tuned preview preset and Qt Multimedia's seeking inside a preview file are
  unverified by eye and ear. Run
  `QT_QPA_PLATFORM=xcb DISPLAY=:0 python scripts/desktop_checks/export_check.py show`
  on a desktop to do that.
- The still-frame latency figures above come from short synthetic fixtures. A real
  feature-length source with long GOPs can force a longer decode before the
  requested frame (input `-ss` decodes and discards from the previous keyframe);
  that cost has not been measured on real films.
- Preview cache budgets were exercised in tests with small budgets, not by a long
  editing session over real films.
- Qt Multimedia's FFmpeg playback backend was verified manually in TASK_04
  (source mode: PlayingState, position updates, no errors). What has *not* been
  verified is long-form real-film playback or seeking under load.
- Export was verified end-to-end (GUI → worker → FFmpeg → VLC). Not yet
  exercised on real feature-length films, HDR sources, or >2-channel output;
  those remain untested and are expected to fail clearly rather than work.
- Chunked rendering is exercised by tests with a low item limit, not by a real
  feature-length export that exceeds the 96-item graph bound.
- Project save/reopen, relinking and recovery are verified on synthetic fixtures
  and in the unattended desktop check (including a second window reopening a
  saved project and re-exporting it). Not yet exercised: a multi-hour session over
  real films with several discs/paths, a project file on a network share or
  removable volume (where `mtime_ns` granularity and `os.replace` semantics can
  differ), and Windows path handling (`relpath` across drives is coded to fall
  back to absolute references but has never been run there).
- Recovery after an *actual* crash (SIGKILL, power loss) has not been simulated
  end-to-end; the tests write snapshots through the same code path the timer
  uses, and the restore path is exercised in-window, but no test has killed the
  process and restarted the application.

## TASK_22c-fix3 — Actually destroy released test windows before QApplication — DONE

- Outcome: the session cleanup path is now callable directly, releases each targeted
  window first, schedules deletion only for released windows, and explicitly delivers
  `DeferredDelete` while `QApplication` lives. Windows whose shutdown answer is false are
  returned with their owners and remain valid.
- Acceptance:
  - `test_released_windows_are_destroyed_before_qapp` creates two real `MainWindow`s, calls
    the actual fixture cleanup, and asserts `shiboken6.isValid` is false for both. With the
    original process-events-only path it failed red: "the released window survived the
    cleanup".
  - `test_one_failed_release_is_reported_without_destroying_another_window` injects one false
    shutdown, verifies its owner is reported and its C++ object remains valid while the other
    window is destroyed, then restores the failure and safely releases it. It failed red for
    the same unverified-deletion defect before the fix.
- Commands/results:
  - red baseline (process-events-only cleanup): two focused new tests, 2 failed, exit 1.
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_gui_smoke.py tests/test_import_session_isolation.py`
    -> 20 passed, 0 failed, 0 skipped, exit 0, 9.53 s.
  - `ruff check tests/conftest.py tests/test_gui_smoke.py` -> All checks passed!, exit 0.
- Deferred: none.

## TASK_22c-fix4 — Destroy the actual application window before Qt exits — DONE

- Outcome: after `run_app` establishes that every owner is released, it schedules
  `MainWindow.deleteLater()` and explicitly delivers `DeferredDelete` before returning.
  The deferred-close and watchdog paths still leave an unreleased window live.
- Acceptance:
  - `test_run_app_destroys_its_window_before_qapp_exits` captures the real `MainWindow`
    created by `run_app`, schedules a normal close with `QTimer`, confines recovery/cache
    directories to `tmp_path`, and asserts `shiboken6.isValid` is false after `run_app`
    returns. Red baseline before the product fix: the test failed with "run_app returned
    while its MainWindow was still alive".
  - Existing deferred-close/owner shutdown regressions remain green and no owner window is
    force-deleted before release.
- Commands/results:
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_gui_smoke.py tests/test_window_shutdown.py`
    -> 25 passed, 0 failed, 0 skipped, exit 0, 13.24 s.
  - `ruff check src/video_editor/ui/main_window.py tests/test_gui_smoke.py`
    -> All checks passed!, exit 0.
- Deferred: none.

## TASK_22c-fix5 — Make shutdown-check deletion evidence truthful — DONE

- Outcome: `driver.close_window()` now reads the owner-release result, waits through the
  window's own bounded retry path, closes and schedules deletion only for a released
  window, explicitly delivers `DeferredDelete`, verifies the C++ object is invalid, and
  keeps the wrapper owned if any step fails. `shutdown_check`'s delete mode does the same
  and reports actual destruction; exit mode explicitly states that it leaves the stopped
  window for interpreter shutdown and does not claim prior deletion.

- Acceptance:
  - The one-iteration `bare/delete` worker run reports `window_destroyed=true`, zero worker
    failures, and parent exit 0. Its summary labels the mode as "explicit DeferredDelete
    delivered and actual C++ destruction checked".
  - `scripts/ab_workflow_check.py` completes the close/reopen persistence legs and exits 0;
    the driver did not discard a live window or worker at close.

- Commands/results:
  - `VIDEO_EDITOR_CHECK_DIR=/tmp/opencode/m22f-fix5 PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/shutdown_check.py --iterations 1`
    -> 1/1 process passed, exit codes `[0]`, `window_destroyed_by_iteration=[true]`, exit 0,
    worker elapsed 7.23 s.
  - `VIDEO_EDITOR_CHECK_DIR=/tmp/opencode/m22f-fix5 PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/ab_workflow_check.py`
    -> `OK: 0 failed check(s)`, exit 0.
  - `ruff check scripts/shutdown_check.py scripts/desktop_checks/driver.py`
    -> All checks passed!, exit 0.

- Deferred: none.

## TASK_22c-fix6 — Test bounded resource growth rather than a fixed OS thread count — DONE

- Outcome: `check_caches_and_footprint` now measures the long project and a 30-clip
  project built with `dataclasses.replace` from it using the same tracks, sources, output
  settings, timeline view and bounded decoration request. It samples active and settled
  states, reports `/proc` OS-thread and child counts, runner-thread names, unaccounted
  native threads, decoration queue/cache bounds, and compares matched active/settled
  states. The old absolute 16-thread reading remains telemetry only.
- Allowance: each active child process can own two subprocess reader threads
  (`process-runner-stdout` and `process-runner-stderr`). The growth gate allows the
  observed child-count difference multiplied by two, with a minimum one pair. It is not
  selected from the final thread totals.
- Observed actual comparison (`/tmp/opencode/m22f-fix6b/run.log`):
  - long: 843 clips, peak active 4 queued decoration jobs, 2 active child processes,
    peak active 20 OS threads, settled 16 OS threads.
  - small: 30 clips, peak active 4 queued decoration jobs, 1 active child process,
    peak active 18 OS threads, settled 16 OS threads.
  - active child difference 1, growth 2 threads, allowance 2 threads. Historical
    telemetry: long peak 20, small peak 18, old gate 16.
- Retained checks: decoration byte budgets, queue bounds, child cap, one render per
  window, long planning responsiveness, hit testing/playhead/edit/undo, save/read and
  persistence all completed and passed.
- Commands/results:
  - `VIDEO_EDITOR_CHECK_DIR=/tmp/opencode/m22f-fix6b PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/long_project_check.py`
    -> `OK: 0 failed check(s)`, exit 0.
  - `ruff check scripts/desktop_checks/long_project.py` -> All checks passed!, exit 0.
- Deferred: none.

## TASK_22c-fix7 — Remove the known still-mailbox test timing trap — DONE

- Outcome: `_TakePausable` is armed before `StillController.request()` publishes the
  obsolete request. The worker can therefore never take and clear the slot before the
  rendezvous is observing it. No product scheduling or fake barrier was changed.
- Acceptance:
  - The barrier necessarily observes the intended take before the test offers the
    replacement; the existing assertions still require the old decode's token to cancel
    and the newest request to run afterwards.
  - `tests/test_still_mailbox.py` -> 2 passed, 0 failed, 0 skipped, exit 0, 2.39 s.
- Command/result:
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_still_mailbox.py`
    -> exit 0.
  - `ruff check tests/test_still_mailbox.py` -> All checks passed!, exit 0.
- Deferred: none.

## TASK_22c-verify2 — Close the corrected lifecycle checkpoint — DONE

Verification-only re-run after fix3–fix7, starting from clean `78b4b64`. No product or
test file was changed in this task.

- Shutdown checkpoint:
  - `PYTHONFAULTHANDLER=1 PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/shutdown_check.py`
    -> exit 0, `/tmp/opencode/m22e-verify2/shutdown.log`.
  - 24 independent processes; exit codes all 0; 0 timeouts, signals, crash-text hits,
    orphans, children at exit, or running-QThread-destruction reports.
  - All nine scenarios were represented. 12 delete-mode iterations report
    `window_destroyed=true`; their note is "explicit DeferredDelete delivered and actual
    C++ destruction checked". 12 exit-mode iterations report `window_destroyed=null` and
    are labelled "stopped owners retained for interpreter shutdown; no actual deletion
    claimed".
- Long-project resource checkpoint:
  - `PYTHONFAULTHANDLER=1 PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/long_project_check.py`
    -> exit 0, `/tmp/opencode/m22e-verify2/long_project.log`, `OK: 0 failed check(s)`.
  - Long: 843 clips, active pending peak 4, child peak 2, active OS-thread peak 20,
    settled 16 OS threads and 0 children.
  - Small: 30 clips, active pending peak 4, child peak 1, active OS-thread peak 18,
    settled 16 OS threads and 0 children.
  - Growth is 2 OS threads, allowance is 2 (one child difference × two subprocess reader
    threads). Historical absolute 16 reading remains telemetry, not a gate.
- Full suite:
  - `PYTHONFAULTHANDLER=1 PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q`
    -> exit 0, `1226 passed in 735.54s (0:12:15)`, 0 failed/errors/skipped. No crash or
    post-summary teardown abort was observed.
- Ruff:
  - `PYTHONFAULTHANDLER=1 timeout 600 .venv/bin/python -m ruff check .`
    -> exit 0, "All checks passed!".
- Environment observed: Python 3.14.10, offscreen Qt platform, ffmpeg/ffprobe 8.1.3; the
  project environment reports PySide6 6.12.0 and pytest 9.2.0.
- No native SIGSEGV occurred during this checkpoint, so no faulthandler traceback or
  native backtrace was produced. The historical crash is not claimed to be causally
  explained; this run proves the corrected lifecycle checks pass. The checkpoint is now
  green.

## TASK_22c-fix8 — Isolate an exception during test-window release — DONE

- Outcome: in `_destroy_released_windows` the render cancel/wait and `_shutdown_preview()`
  of each window now run inside one per-window `try`. An ordinary exception keeps that
  window and records `(widget, outstanding owners, "RuntimeError: <message>")` instead of
  propagating, so the windows after it still get `close()`, `deleteLater()` and the
  explicit `DeferredDelete` delivery. A `False` return is recorded the same way with
  `None` for the exception, so every failure entry is a three-tuple and the session
  fixture's final report now also names a raised exception. No retry, force-delete or
  suppression of the failure, and no production shutdown change.
- Acceptance:
  - `test_one_failed_release_is_reported_without_destroying_another_window` is
    parametrised `[returned_false]`/`[raised]` over the same two real windows. Each case
    asserts exactly one failure identifying `failed` and `("injected owner",)`, plus
    `RuntimeError: injected release failure` when raised; that the other window's C++
    object is destroyed; and that the failed window is still valid. The `finally` restores
    the real `_shutdown_preview`, requires it to return `True`, and cleans that window up.
  - Red baseline (previous conftest, same test): `[raised]` aborted at `conftest.py:87`
    with `RuntimeError: injected release failure`, 1 failed, exit 1 — so the new case
    distinguishes propagation from isolation rather than restating the `False` path.
- Commands/results:
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_gui_smoke.py`
    -> exit 0, `7 passed in 3.28 s`, 0 failed/errors/skipped
    (`/tmp/opencode/task22c-fix8-green.log`); process exit verified, not only the summary.
  - `ruff check tests/conftest.py tests/test_gui_smoke.py` -> All checks passed!, exit 0.
- Deferred: environment only — `.venv/bin/python` dangles at the removed
  `/usr/bin/python3.14`, so the named command ran under uv's CPython 3.12.13 with the
  existing `.venv/lib/python3.14/site-packages` on `PYTHONPATH`; no repo file changed.

## TASK_22c-fix9 — Measure the small resource baseline before the long install — DONE

- Outcome: in `scripts/desktop_checks/long_project.py`, `check_caches_and_footprint` now
  installs and measures the 30-clip subset first, then installs the full project and
  measures it in the same window, and leaves the full document installed. `run()` calls
  that check before any window installation of the long composition — until then it is
  only a value built by `AddClipCommand` in memory — so planning, responsiveness, render
  and persistence run after it on the installed 843-clip document. A worker left by the
  long workload can therefore no longer raise the baseline it is compared against. The
  matched view (`FOOTPRINT_VIEW_OFFSET`/`FOOTPRINT_VIEW_PPS`), the active/settled sampling,
  the allowance still derived from subprocess reader concurrency
  (`FOOTPRINT_READER_THREADS_PER_CHILD` × child-count difference) and every earlier check
  are unchanged. Measurement labels now say which measurement ran when, each footprint
  line prints its clip count, and the install points are printed; one added check asserts
  the full project is the document left installed for the checks that follow. No extra
  benchmark, no app worker-policy change and no absolute thread gate.
- Acceptance:
  - Order in the actual log (`/tmp/opencode/task22c-fix9/long_project.log`): line 13
    `installed 1 of 2 in the window: 30 clips`, lines 14-19
    `small (measured first) peak active [30 clips]: 20 OS threads` (child peak 1, pending
    peak 4 per line 14) and `small (measured first) settled [30 clips]: 16 OS threads,
    0 children, decoration queue=0`, then lines 20-21 `installing 2 of 2: the full
    843 clip project, for the first time` / `installed 2 of 2 in the window: 843 clips`,
    lines 22-27 `long (measured second) peak active [843 clips]: 18 OS threads` (child
    peak 1) and `long (measured second) settled [843 clips]: 16 OS threads, 0 children`.
  - Growth (log line 28): peak active 20 → 18, settled 16 → 16, so growth `0` against the
    existing allowance `2` (child-count difference `0` × `2` reader threads, floored at 1).
    The small baseline is the conservative side: its active window still held
    `import-worker-1`/`import-worker-2` from the media import, i.e. nothing from the long
    workload. No unexplained growth, no tolerance or baseline was changed.
  - Same run, remaining checks on the full project all pass (log lines 31-57): full-document
    check, whole-timeline planning 0.62 s, mid-timeline window plan 4.2 ms, still at 5400 s,
    5 child widgets for 843 clips, repaints 24.4/11.4/7.4 ms, hit-test 58.7 ms, 200 playhead
    moves 54.6 ms, edit+undo 25.1 ms, 10.000 s window from one writer process, peak 3 children,
    save/reload 843 clips. `OK: 0 failed check(s)`.
- Commands/results:
  - `PYTHONFAULTHANDLER=1 PYTHONPATH=src:$PWD/.venv/lib/python3.14/site-packages
    QT_QPA_PLATFORM=offscreen <uv cpython-3.12.13>/bin/python3.12 scripts/long_project_check.py`
    -> exit 0 (`exit=0` recorded in the log), 0 failed checks, nothing skipped; background run,
    wall clock not captured.
  - `.venv/bin/ruff check scripts/desktop_checks/long_project.py` -> `All checks passed!`, exit 0.
- Deferred: environment only — `.venv/bin/python` still dangles at the removed
  `/usr/bin/python3.14`, so the named command ran under uv's CPython 3.12.13 with the existing
  `.venv/lib/python3.14/site-packages` on `PYTHONPATH`; no repo file changed. DONE.

## TASK_23 — Make render progress monotonic until publication — DONE

- Outcome: `render/exporter.py` now keeps `_run`'s numbers local to one FFmpeg
  invocation and composes them at the render-job boundary in `_ProgressAccount`, with a
  fixed staged policy: all lossless chunk encodes together share `0..0.45`
  (`ENCODE_CHUNKS_STAGE_END`) in proportion to each chunk plan's own `total_frames`, the
  chunk join — or a single-pass encode — runs to `0.90` (`ENCODE_STAGE_END`), and the
  remaining `0.10` is left for the checks and publication instead of an invented
  validation estimate. One high-water mark per job drops a repeated or backward
  `out_time_us` stamp instead of pushing it at the caller, and `report(1.0)` happens only
  after verification, publication and the cache commit. `_scaled_progress`, which gave
  every chunk the whole remaining range and let the join reach 1.0 before the file was
  even probed, is gone. No graph, plan or UI change.
- Acceptance:
  - Unequal chunks + backward/duplicate reports + successful join through the real
    accounting path, with hand-calculated weights:
    `tests/test_render_exporter.py::test_chunked_progress_is_weighted_and_only_reaches_one_at_publish`
    — clips of 1 s/2 s/4 s give chunk plans of 25/50/100 of 175 frames and each fake
    child reports `(0.5, 0.4, 0.5, 1.0)`, so the emitted sequence must be
    `0.45*25/175/2, 0.45*25/175, 0.45*50/175, 0.45*75/175, 0.45*125/175, 0.45, 0.675,
    0.9, 1.0`; monotonicity is asserted (`values == sorted(values)`), and because every
    report also records whether the destination existed, the two reports at or above 0.89
    are proved to be (no file, 0.9 from the finished join) then (file present, 1.0).
  - Progress stays below 1 while the destination is untouched:
    `tests/test_render_cancellation.py::test_cancelling_the_final_verification_publishes_nothing`
    extended — that encode runs to its own completion and the stream-verification child is
    then cancelled, so `seen` is non-empty, `all(value < 1.0)` and `max(seen) == 0.9`; the
    existing byte-for-byte check on the user's file is unchanged.
  - Chunked real-FFmpeg job ends at 1 with its output assertions intact:
    `tests/test_render_export.py::test_a_chunked_render_reports_exact_counts` extended
    with `seen[-1] == approx(1.0)`, `seen == sorted(seen)` and
    `all(0.0 <= value < 1.0 for value in seen[:-1])`; frame/sample assertions unchanged.
  - Red baseline for exactly this change: with only `src/video_editor/render/exporter.py`
    stashed, the two focused nodes fail — the weighted sequence, and
    `assert all(fraction < 1.0 ...)` with `AssertionError: [1.0]` (the old join/encode
    completion claimed the job was done).
- Commands/results:
  - `PYTHONPATH=src:.venv/lib/python3.14/site-packages QT_QPA_PLATFORM=offscreen
    <uv cpython-3.12>/bin/python3.12 -m pytest -q tests/test_render_exporter.py
    tests/test_render_cancellation.py
    tests/test_render_export.py::test_a_chunked_render_reports_exact_counts` -> exit 0,
    81 passed, 15.49 s, no skips.
  - Node-restricted re-run of the new exporter node after the ruff Yoda-condition fix:
    1 passed, 0.60 s.
  - `.venv/bin/ruff check src/video_editor/render/exporter.py tests/test_render_exporter.py
    tests/test_render_cancellation.py tests/test_render_export.py` -> `All checks passed!`,
    exit 0.
- Deferred: environment only — `.venv/bin/python` still dangles at the removed
  `/usr/bin/python3.14`, so the named command ran under uv's CPython 3.12 with
  `.venv/lib/python3.14/site-packages` on `PYTHONPATH`; these three files need no Qt, and
  no repo or venv file was changed. DONE.

## TASK_23b — Report truthful render progress in the window — DONE

- Outcome: the window's export and preview status surfaces already consume the TASK_23
  contract through their controllers — `_on_export_progress`/`_on_preview_progress` show only
  what the render reports (no UI-side arithmetic), the viewer line is driven by the same
  fraction, and the completion/cancellation/failure wording comes only from the controller's
  `finished`/`cancelled`/`failed`, which the exporter emits after publication. What was
  missing was evidence that status and progress agree with the terminal outcome, so the six
  drives below start the window's **own** `RenderController`/`PreviewController` (only the
  FFmpeg call underneath is replaced) and park that call at the exporter's own stage
  boundaries, inspecting the window while everything is encoded and nothing is published.
  `tests/gui_helpers.py` gains `pump_until` (queued worker signals only arrive while this
  thread runs its loop, as the product's own `wait_finished` does). No product code changed;
  in the preview cancel test the "nothing left behind" glob now names the cache directory
  `previews/video-editor-previews` instead of its parent, where it could not fail.
- Acceptance (the exporter's stages are the bar's 450/900/1000 because the bar is 0..1000;
  every history below is the `QProgressBar`'s own `valueChanged` record):
  - Deterministic progress + successful completion, export:
    `tests/test_export_gui.py::test_window_export_reaches_completion_only_when_the_file_is_published`
    — parked at `ENCODE_STAGE_END` the bar reads 900 with `1000 not in seen`, the status line
    is still "Exporting to …", Export is disabled and Cancel enabled, and no destination
    exists; after the drive publishes, `seen == [450, 900, 1000]`, the status starts
    "Exported", the bar is hidden, the actions are restored and `dialogs == []`.
  - Cancellation, export:
    `…::test_window_export_cancellation_is_a_distinct_outcome_below_completion` —
    `cancel_export_action.trigger()` sets the render's own token (the fake raises
    `RenderCancelled` only on that token), giving `seen == [450, 900]`, a status line naming
    "cancelled" with no "failed", `dialogs == []`, and no destination file.
  - Validation error, export:
    `…::test_window_export_validation_error_is_a_distinct_outcome_below_completion` — the same
    progress drive ended by `RenderConfigError` says "Export failed" with the reason in the
    status line and in the prompt (`shown == [reason]`), never "cancelled", and `seen` stops
    at `[450, 900]`.
  - Successful completion, preview:
    `tests/test_preview_gui.py::test_window_preview_progress_agrees_with_the_published_preview`
    — while parked the viewer line is "Rendering preview …: 90%" (busy, no "current"), the
    bar is visible at 900, `win._preview[4] is None` and the cache destination does not exist;
    after publication `seen == [450, 900, 1000]`, the line is "Preview is current for this
    composition.", the status starts "Preview ready", the file is the attached preview and the
    Play/Cancel buttons follow the render.
  - Validation refusal, preview:
    `…::test_a_preview_refusal_is_reported_as_a_failure_not_a_cancellation` — the line starts
    "FAILED — this composition cannot be expressed", says no "cancelled", the status starts
    "Preview failed", `seen == [450, 900]` and the bar is hidden.
  - Cancellation, preview (existing check extended):
    `…::test_cancelling_a_preview_leaves_no_file_and_clears_the_state` — the viewer's own
    Cancel button reaches the render's token; "Preview cancelled" with no "FAILED",
    `_preview is None`, `seen == [450, 900]` and no `preview-*` file in the cache directory.
  - The three export drives and the three preview drives report the **same** `[450, 900]`
    progress and differ only in the terminal outcome, so a surface that filled the bar on a
    stop, or hid completion on a success, or merged cancel into failure fails its pair; no
    mutation/red-baseline run is claimed, because this task verifies existing behaviour.
- Commands/results:
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
    tests/test_export_gui.py tests/test_preview_gui.py` -> exit 0, 62 passed (29 export +
    33 preview), no skips, 70.90 s.
  - `.venv/bin/ruff check tests/test_export_gui.py tests/test_preview_gui.py
    tests/gui_helpers.py` -> `All checks passed!`, exit 0.
  - Interim runs of the new nodes before the venv repair (uv cpython-3.12 with
    `.venv/lib/python3.14/site-packages`) passed 3 + 3 and are superseded by the run above
    rather than relied on; one interim mutation run under that interpreter was interrupted
    and yielded no evidence, and it was not replaced because the acceptance items are the
    drives themselves.
- Deferred: environment only — `.venv/bin/python` dangled at the removed `/usr/bin/python3.14`
  when this task started and was repaired during it (now 3.15.2 / pytest 9.2.0); no repo file
  changed for that. DONE.

## TASK_24 — Repeatable scaling fixtures and independent query references — DONE

- Outcome: `scripts/diagnostics/project_scaling.py` is an importable seeded builder
  (`build_project(size, seed)`, `build_all`, CLI `main`) for 1k/5k/10k-clip projects
  built as immutable records directly — no 10k edit commands, since generation is
  not the timed workload of the later scaling tasks. Each track takes an exact
  rational slot budget over two hours (picture + positive gap; the last clip fills
  its slot, so every track closes at exactly 7200 s), one shared 4-stream catalogue
  (`filmB` has asset-local origin and `input_start` 1/2), seven mixed rational
  rates, and overlap only across tracks. `tests/test_query_reference.py` adds
  independent linear references for track/clip/source lookup, `video_clip_at`,
  `audio_clips_at` and `clips_in_interval` — plain scans with explicit half-open
  comparisons, sharing no helper with production — plus the hand-checked ten-clip
  fixture whose known expected ids pin both sides.
- Acceptance:
  - Sizes, duration, valid non-overlapping same-track clips:
    `test_fixture_size_duration_and_nonoverlapping_same_track_clips[1k|5k|10k]` —
    clip count vs `SIZES`, `output_end() == F(7200)`, every clip's stream matches
    its track kind and sits inside registered bounds, and the same-track overlap
    audit is one `sorted()` per track plus `itertools.pairwise` neighbour checks
    (no quadratic scan). No timing assertion anywhere in the file.
  - Deterministic seed: `test_fixture_seed_is_deterministic` — same seed gives an
    equal `Project` (ids included); seed+1 gives different clips.
  - Current queries vs the references with known expected results:
    `test_id_lookups_match_references`,
    `test_video_point_winner_at_boundaries_gaps_and_stacks`,
    `test_audio_clips_at_point_preserve_original_project_order`,
    `test_interval_hits_boundaries_empty_ranges_and_track_filter` — production ==
    reference == hand-computed ids at covered start/excluded end, gap silence,
    topmost-enabled-track wins over overlapping lower tracks, original project
    tuple order (not time order) for `audio_clips_at` and `clips_in_interval`,
    muted/disabled/orphan clip treatment, exact touches, and missing ids.
- Commands/results:
  - `PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_query_reference.py`
    -> exit 0, 8 passed, no skips, 0.64 s.
  - `.venv/bin/ruff check scripts/diagnostics/project_scaling.py
    tests/test_query_reference.py` -> `All checks passed!`, exit 0.
- Deferred (semantic observations found while hand-checking, recorded and
  preserved by the tests, production contracts unchanged; both are stated in the
  test module docstring): (1) `clips_in_interval` with a zero-width or reversed
  window is a point probe (`clip_start < end and start < clip_end`), not an empty
  match — the first red run was the hand expectation, corrected to the observed
  contract; (2) a clip whose `track_id` names no track is excluded by
  `audio_clips_at` (track lookup fails) but returned by `clips_in_interval`
  (no track resolution at all); `RemoveTrackCommand` cascades, so the command
  path cannot create that state today. TASK_24-core must keep both. DONE.

## TASK_24-core — Core and render-plan scaling baseline measured — DONE

- Outcome: `scripts/diagnostics/project_scaling.py` keeps TASK_24's builder unchanged
  (`git diff -U0` touches only the docstring's first line and the old `main` print) and adds
  the `--section {ids,queries,plan,audio-warnings}` selector (default `all`) plus two
  always-reported measurements of their own: fingerprinting and whole-process memory.
  Nothing in `src/` was instrumented and no second implementation was written: the sections
  call `Project.clip/track/source/clips_on_track/linked_clips`, `video_clip_at`,
  `audio_clips_at`, `clips_in_interval`, `output_end`, `render.plan.build_plan`,
  `render.plan._peak_level` (the evaluator `build_plan` calls for the >1 mix warning — not
  public API, deliberately called rather than approximated) and
  `render.cache.render_fingerprint`. Fingerprint inputs are two 49-byte temporary files with
  a fixed `mtime_ns` (1700000000000000000), so the size + stat identity inside the key is
  fixed and no media is opened or decoded. The four `--section` ids are exactly the ones the
  task names; fingerprinting and memory are separate measurements that always run, which is
  why they are not ids. Fixed workload, identical at every size and echoed by the report:
  8 point-probe times (0 … 9000 s, including the exact end and past it), 6 half-open windows
  (one zero-width, kept as the recorded point-probe contract) plus 2 track-filtered,
  `output_end` ×1, 5 positional clip ids (first, ¼, ½, ¾, last) plus 2 absent ids, 3 track ids
  plus 1 absent, the 4 catalogue streams plus 1 absent, 2 `clips_on_track` plus 1 absent,
  2 `linked_clips`; plan/warning ranges `[0..60) [3600..3660) [6900..7200)` with the whole
  composition at 1k only. Fixture construction is timed only to be reported beside the
  sections, and plan construction for the warning rows sits outside the timed call.
- Baseline (seed 24, median of 5 per workload, best/worst beside it in the log; full stdout
  `/tmp/opencode/task24-core/scaling.log`, 16.0 s). Each row is one whole fixed workload, not
  one operation:
  - ids (`Project.clip` 5 hits / 2 misses, `track` 4, `source` 5, `clips_on_track` 4,
    `linked_clips` 2): 1k 53.4 / 43.4 / 2.9 / 3.9 µs, 351.9 µs, 22.8 µs · 5k 296.7 / 224.8 /
    2.9 / 3.4 µs, 1.17 ms, 123.3 µs · 10k 605.0 / 519.1 / 2.9 / 3.4 µs, 1.82 ms, 263.0 µs
  - queries (8 `video_clip_at`, 8 `audio_clips_at`, 6 `clips_in_interval`, 2 track-filtered,
    `output_end`): 1k 3.52 / 9.16 / 15.04 / 0.98 / 2.28 ms · 5k 14.38 / 55.59 / 80.76 / 2.99 /
    12.37 ms · 10k 25.26 / 121.41 / 161.50 / 4.08 / 24.55 ms
  - plan (`build_plan` over the three fixed ranges, then the whole 2 h at 1k only): 1k 5.91 /
    8.52 / 28.93 / 495.51 ms · 5k 36.89 / 59.92 / 327.32 ms · 10k 80.53 / 141.64 / 779.24 ms
  - audio warnings (`_peak_level` over 6/6/27, 30/34/138 and 60/60/300 items; peak level
    3/6/10, so the mix warning is genuinely emitted): 1k 0.17 / 0.18 / 0.96 ms and 174.60 ms
    for the whole range (600 items, n=1) · 5k 1.28 / 1.86 / 14.34 ms · 10k 2.00 / 2.10 /
    20.07 ms
  - fingerprint (`render_fingerprint` over the whole composition, preview scale ½,
    `PREVIEW_H264_FAST`): 1k 9.20 ms key `0be3e1de9b51807763ef7af9` · 5k 47.17 ms
    `e367203a01f13f110f2ba0fe` · 10k 94.73 ms `7fd4e7819baf960425790f36`
  - memory, whole process only (`VmRSS`/`VmHWM` from `/proc/self/status`, never a section row):
    RSS after the fixture 24.2 / 26.7 / 29.3 MiB; after that size's sections and a gc 25.4 /
    27.6 / 30.1 MiB; run peak `VmHWM` 34.2 MiB, final RSS 30.1 MiB
  - growth 1k→10k, printed by the report: `Project.clip` 11.3× (miss 12.0×), `output_end` 10.8×
    and the fingerprint 10.3× — one scan per call each, i.e. linear; `audio_clips_at` 13.3×
    (clips × a `Project.track` scan); `video_clip_at` 7.2×, sub-linear because it returns the
    first winner; `build_plan [3600..3660)` 16.6× and `[6900..7200)` 26.9× (boundary windows ×
    clips); `_peak_level [6900..7200)` 20.9× (items × change-points).
- Acceptance:
  - One reproducible report with per-size measured values: the single run's stdout is the
    baseline; every row carries its median, best and worst and the operation counts that same
    run produced (`n=`, `ops=`, per-window and per-probe hit counts, plan frames/items, peak
    level).
  - Fixed query workload: `PROBE_TIMES`, `RANGE_WINDOWS`, `PLAN_WINDOWS`, `CLIP_ID_POSITIONS`
    and `MISSING_CLIP_IDS` are size- and seed-independent constants, echoed in the header, so a
    later run can prove it asked the same questions. Key reproducibility rests on the seeded
    fixture (TASK_24's determinism test) plus the fixed file bytes and fixed `mtime_ns`; a
    second full run of the script was not taken.
  - Environment/settings and command: the header prints the exact command with `PYTHONPATH`,
    the interpreter path, `-O`/asserts/gc state, package path and version, platform, CPU model
    and logical CPU count, repeats, seed, section and per-size track plan.
  - Identified measured hot paths: the `measured growth` block plus the `HOT_PATHS` lines name
    the loops measured — `core/model.py` (`clip`/`clips_in_interval`/`output_end` one scan,
    `audio_clips_at` clips × track scan, `video_clip_at` clips × enabled video tracks),
    `render/plan.py` (`_plan_video` one `video_clip_at` per picture-boundary window,
    `_peak_level` items × change-points) and `render/cache.py` (one formatted part per record,
    then one sha256 over the whole string).
  - Process peak versus per-section: every memory line is labelled "whole process, not a
    section"; `VmHWM` appears only there and in the final run-peak line, never in a timed row.
  - No thresholds: no `assert` and no performance verdict anywhere; the only numeric
    comparisons in the script are the interpreter-flag display and the
    `first.median <= 0` division guard in the growth block.
- Commands/results:
  - `PYTHONPATH=src .venv/bin/python scripts/diagnostics/project_scaling.py` → exit 0,
    15.99 s real, full stdout in `/tmp/opencode/task24-core/scaling.log` (the one baseline run).
  - `.venv/bin/ruff check scripts/diagnostics/project_scaling.py` → `All checks passed!`, exit 0.
- Deferred: (1) whole-composition `build_plan`/`_peak_level` are measured at 1k only
  (495.51 ms / 174.60 ms); the fixed-window rows grow super-linearly (16.6×–26.9× for 10×
  clips), so a 5k/10k two-hour plan is a minutes-long wait rather than a baseline — TASK_26 and
  TASK_26b own that work. (2) `render_fingerprint` costs 94.73 ms at 10k and the preview path
  recomputes it twice per accepted render (`ui/main_window.py:2664` and `:2682`); TASK_31 owns
  fingerprint scope. (3) the fixtures contain no link groups, fades or muted/disabled tracks, so
  `linked_clips`, fade change-points and track-filter rejections are measured only on their cheap
  paths; stated in the module docstring rather than worked around. DONE.

## TASK_24a — Offscreen Qt paint, still-frame and preview latency baselined — DONE

- Outcome: scripts/diagnostics/project_scaling.py gained a --ui leg that runs TASK_24's
  seeded 1k/5k/10k fixtures inside one real MainWindow on QT_QPA_PLATFORM=offscreen and
  reports, per size, timeline repaint, one still-frame decode and one short preview
  render, keeping *enqueue*, *actual work* and *completion* as separate rows. Only that
  script changed (git diff --stat: 1 file, +792/-8): nothing in src/ is instrumented, no
  product behaviour was added and nothing was optimised. The observation devices are one
  QObject event filter installed on timeline.viewport() (it counts delivered
  QEvent::Paint, so an asked-for repaint and an executed one are distinguishable) and the
  desktop checks' own /proc child-command sampler (long_project.child_commands). Reused
  rather than duplicated: driver.window/pump/output_mode/close_window, editions.Report,
  long_project.child_commands, video_editor.diagnostics media-tool status, and this
  script's own Row/row_line/duration/memory_reading/environment_lines, so the Qt table
  reads in the same form as the TASK_24-core table. The builder is untouched and the core
  sections are unchanged: --ui with a non-default --section is refused (exit 2), and Qt
  or subprocess imports live only inside the Qt leg.
- Media: the fixture addresses source times up to 9000 s, so two 9060-s editions are
  generated once (a 60 s testsrc/sine encode, then -stream_loop 150 -c copy, filmB with a
  0.5 s -output_ts_offset) and reused from the scratch area afterwards; each file is
  probed and compared against the catalogue record (kind, origin, end, frame rate, sample
  rate, channel layout, picture size) before anything is timed, so a decode that later
  "completes" is known to be decoding what the project claims to hold.
- Acceptance — reproducible 1k/5k/10k table: one run, seed 24, sizes 1k/5k/10k, the same
  fixed probe at every size (view offset 3600 s at 40 px/s over a 1098x427 px viewport,
  one still at output 3600 s, one 15 s preview [3600..3615) at 1:2), echoed in the header
  together with the exact command, PySide6 6.12.0 and ffmpeg/ffprobe 9.0.2, and the media
  lines with their mtime_ns and 'reused from an earlier run'. Medians (1k / 5k / 10k):
  set_view enqueue only 5.05 ms / 27.31 ms / 52.92 ms (5.4x, 10.5x); request -> paint
  started 282.8 / 294.5 / 302.9 us; paint execution 24.36 / 60.39 / 72.20 ms (2.5x, 3.0x);
  request -> paint delivered 24.61 / 60.69 / 72.50 ms; synchronous grab() 26.32 / 59.47 /
  71.86 ms; still enqueue 439.1 / 569.5 / 701.8 us; still decode -> delivered 915.78 ms /
  923.73 ms / 992.24 ms; preview enqueue 16.28 ms / 86.50 ms / 1.052 s (5.3x, 64.6x);
  preview render -> delivered 3.245 s / 3.345 s / 6.246 s. Document install (synchronous
  part only) 9.56 / 101.89 / 122.45 ms. Growth block and hot-path lines:
  scaling-ui.log:118-133.
- Acceptance — real paint completion per size: log:40-42, 68-70, 96-98 — 5 of 5 repaint
  requests answered by a delivered paint event at each size (13 / 26 / 39 paints seen by
  the filter), 0 paint events executed inside the timed set_view calls (so the enqueue row
  is enqueue only), and 5 paint events for 5 viewport().grab() calls (each grab really
  repaints). Nothing here counts a request that was never painted.
- Acceptance — real still completion per size: log:44-48, 72-76, 100-104 — the fixed probe
  has a picture to decode (winner c00100/c00278/c00357), a real FFmpeg picture child ran
  (command line quoted, e.g. -ss 8019.097 -t 0.042 -i filmA_edition.mkv -map 0:v:0
  -frames:v 1), the answer is a 1920x1080 non-black StillFrame for exactly that clip with
  a measured source PTS, and the composition viewer went on to show that same frame
  object. The still cache is cleared first, so the answer cannot be a frame decoded for a
  smaller fixture.
- Acceptance — real short preview completion per size: log:49-51, 77-79, 105-107 — the
  PreviewController's finished signal fired with 3 progress lines, 2 FFmpeg children named
  a file under this window's own preview cache, and ffprobe on the produced file agrees
  with the request (15.000 s for the 15 s asked; 375 picture frames and 720000 samples per
  channel at each size). A cache hit instead of a render is reported as not measured
  rather than as a completion.
- Acceptance — completion is not assumed: the rows for a still and a preview are emitted
  only after the delivered signal, and every claim above is a Report.check on an observed
  signal, child process, frame property or probed file; the leg exits 1 if any of them
  does not hold. This run observed all of them (log:142 'COMPLETE: 0 completion evidence
  check(s) did not hold', exit 0), so the failure branches themselves were not exercised.
- Acceptance — memory: RSS 165.8 -> 178.6 MiB (1k), 187.5 -> 208.4 MiB (5k), 232.8 ->
  247.2 MiB (10k), each labelled "whole process, not a row"; run peak VmHWM 247.2 MiB
  (log:39, 61, 67, 89, 95, 117, 140). No VmHWM appears inside a timed row.
- Acceptance — clear synthetic/offscreen limits: the printed 'what this leg is not' block
  (log:134-139) states the offscreen platform (shown window, real paintEvent, no screen,
  compositor or vsync; grab() paints into an image), the synthetic testsrc/sine media at
  1280x720 H.264 crf 32 with a 25-frame GOP and FLAC sound (real frames that really decode,
  but not a real film's bitrate or GOP), one viewport/zoom, one still and one 15 s preview
  per size with n=1 on those rows, a settled (not scrubbing) decoration state with the
  settle counts printed beside every size, and one run per size in one process with no
  threshold anywhere.
- Commands/results:
  - PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python
    scripts/diagnostics/project_scaling.py --ui -> exit 0, 36.56 s real (media reused),
    146 lines in /tmp/opencode/task24a/scaling-ui.log; the run that generated the media is
    /tmp/opencode/task24a/scaling-ui.generated-media.log. Scratch area
    /tmp/video_editor_scaling_ui (839 MB: two ~419 MiB editions plus this run's preview
    files) is outside the repository and no repo media was touched.
  - .venv/bin/ruff check scripts/diagnostics/project_scaling.py -> 'All checks passed!',
    exit 0.
  - Smallest affected existing check: .venv/bin/python -m pytest tests/test_query_reference.py -q
    -> 8 passed (it imports the builder, which is unchanged). Core leg still runs:
    --section ids -> exit 0 (/tmp/opencode/task24a/scaling-core-ids.log); --ui --section
    plan -> argparse error, exit 2.
- Deferred: (1) prepare_preview costs 1.052 s of GUI-thread work at 10k before the render
  hand-off (64.6x for 10x clips) while the render itself runs 6.246 s on a worker, so a
  10k preview request blocks the window for about a second first; render_fingerprint is
  computed twice per accepted request (ui/main_window.py:2664 and :2682) — TASK_31 owns
  fingerprint scope and TASK_37b compares against this baseline. (2) The set_view enqueue
  row is one scan of project.clips per view change (ClipDecorations.request,
  ui/decorations.py:637) and is 52.92 ms at 10k, but the delivered paint grows only 3.0x
  while its tracks x clips rect tests grow 28x (5000 -> 140000), so at these sizes a paint
  is spent drawing the clips on screen rather than rejecting the ones that are not —
  relevant before interval indexing (TASK_25/25b) is prioritised for repaint cost.
  (3) Still wall time is near size-independent (915.78 / 923.73 / 992.24 ms) and dominated
  by the single -frames:v 1 child seeking a 9060-s file with a 25-frame GOP, a property of
  this synthetic media rather than a product cost curve. DONE.

## TASK_24b — Dense audio graph baseline measured — DONE

- Outcome: new `scripts/diagnostics/dense_audio.py` (only file added; nothing in `src/` changed) builds
  one seeded dense-audio fixture and prices it three ways: as a plan, as an FFmpeg filter graph, and as
  real short renders through `exporter.render`. It reuses the scaling fixture's module rather than
  restating it (`Row`/`measure`/`sample_row`/`row_line`/`duration`/`window`/`memory_reading`, `REPEATS`,
  `DEFAULT_SEED`, `RATES`), so its table reads like the TASK_24-core one, and it calls the production
  functions directly (`build_plan`, `build_job`, `RenderRequest`, `render`, `probe_duration`) with no
  second implementation and no instrumentation. Graph shape is counted from the argv itself — distinct
  `-i` inputs, `;`-separated chains (branches), the `amix` fan-in, the positioned-silence/placement
  chains, graph text bytes and argv bytes (each argument plus its NUL). A `/proc` child sampler
  (`/proc/self/task/*/children`, 20 ms, own `VmHWM` kept per pid) supplies the command line and memory of
  the child that *really executed*, so those numbers are not predictions; a repeat whose child fell
  between two samples prints that instead of a zero. The scratch area
  `/tmp/video_editor_dense_audio` (5.7 MB, `VIDEO_EDITOR_DENSE_AUDIO_DIR` moves it) is outside the
  repository and refuses a path inside it; no repository media is read or written.
- Fixture, in full so TASK_27b can repeat it: seed 24; 6 audio tracks × 22 clips = 132 clips (ids
  `d0000`-`d0131`) over output `[0..30)`; each track has one slot of `(30 - offset)/22` per clip with a
  seeded `offset` up to 0.4 slot so the tracks interleave, a clip filling 55-95 % of the slot (mean
  1.020 s) and the rest a positive gap, every track closing at exactly 30 s; overlap only across tracks,
  6 clips sounding at the busiest instant; rates from `project_scaling.RATES`; 1920x1080 @ 25,
  48 kHz stereo, no video track (the picture is the graph's black `color` source), no fades or gain.
  Media: two 120 s FLAC/Matroska stereo editions generated once and reused — `filmA_audio.mkv`
  440 Hz `[0..120)` container start 0, `filmB_audio.mkv` 660 Hz `[1/2..241/2)` container start 1/2 —
  and the catalogue records are read back from `ffprobe` rather than asserted, with `stream_position`
  and `input_start` filled in.
- Baseline (measured, seed 24, log `/tmp/opencode/task24b/dense-audio.log`; ffmpeg/ffprobe 9.0.2):
  - plan/graph rows (n=5 medians, best/worst in the log): `build_plan [0..30)` 42.70 ms (42.42/42.85)
    → 132 audio items, 1 black video item, 750 frames, 1,440,000 samples, 1 warning; `build_job
    [0..30)` 2.70 ms → **132 inputs, 530 graph branches, amix sums 132**, 132 silence + 132 placement
    chains, graph 61,475 B, **argv 73,298 B** (labelled "built here, never executed", because 132 items
    is past `MAX_ITEMS_PER_GRAPH` = 96); `build_plan [8..20)` 12.72 ms → 58 items, 576,000 samples;
    `build_job [8..20)` 1.20 ms → **58 inputs, 226 branches**, 54 silence + 54 placement chains, graph
    26,812 B, argv 32,176 B.
  - real render of the bounded window `[8..20)` ×3: median **2.267 s** (best 2.264, worst 2.274),
    `chunks 1`, published 310 KiB, ffprobe 12.000 s for the 12.000 s planned, **576,000 samples per
    channel** decoded out of the produced file (exactly the planned count, +0) and 300/300 picture
    frames; the child that really ran carried **argv 32,189 B** (22 B more than the built one: the
    staging name `<file>.<token>.partial.mp4`), sampled in 2 of the 3 requests, with that child's own
    peak VmHWM **812.2 MiB**.
  - real render of the whole 30 s composition ×1: **7.582 s**, `chunks 2` (the exporter re-plans per
    chunk), published 774 KiB, ffprobe 30.002 s for the 30.000 s planned, **1,440,099 samples per
    channel** (+99 = +2.06 ms of AAC priming and tail, inside `validate_output`'s own +2048/-1
    allowance) and 750/750 frames. This run's sampler caught the 36-input chunk graph (146 branches,
    argv 20,133 B, peak VmHWM 193.0 MiB); an earlier run of the same script caught both chunk graphs —
    96 inputs / 386 branches / argv 53,327 B at 283.1 MiB and 36 inputs / 146 / 20,133 B at 192.7 MiB —
    and the chunk-join child at 818.9 MiB (`dense-audio.prev.log:55,60-61`).
  - memory (whole-process lines, never a row): Python RSS 26.3 → 26.9 MiB, run `VmHWM` 26.9 MiB, so
    planning and graph-building cost no measurable memory at this size; the kernel's high-water for
    waited-for children (`RUSAGE_CHILDREN.ru_maxrss`) reached **815.6 MiB**, 748.4 MiB above its 67.2 MiB
    mark before the renders, which agrees with the sampled 812 MiB graph child. Other children of the
    same job: encoder-list probes 33-60 MiB, span decode 69.6 MiB.
- Acceptance:
  - actual successful short render with sample count and measured baseline: the window and whole-range
    rows above, each with its own n, plus the per-request evidence lines (`dense-audio.log:35-37, 41-44,
    47-49, 55-59`) — the published file probes to its range, its decoded sample count is inside
    `exporter.validate_output`'s own allowance (window +0, whole +99 samples), its progress ends at
    exactly 1.0, and at least one FFmpeg child running that range's `-filter_complex` was sampled
    (window 2 of 3, whole 1 of 1). Final line `COMPLETE: 0 completion evidence check(s) did not hold`.
  - repeatable command, FFmpeg version and settings: `dense-audio.log:2` prints the exact command with
    `PYTHONPATH`; `:3-4` the seed, track plan, output span, render window, clip-fill range, rates,
    preset `MP4 H.264/AAC`, 1920x1080/25, geometry scale 1 and the 96-item limit; `:9` `FFmpeg backend:
    ffmpeg 9.0.2, ffprobe 9.0.2`; `:12-15` the fixture files with size, `mtime_ns` and
    "reused from an earlier run". Re-running the same command reproduces the plan/graph rows (seeded
    records) and re-renders the same ranges.
  - measured versus extrapolated: every number in the report comes from a call, a child or a probe; the
    one graph that never ran is labelled "built here, never executed"; the density block
    (`:19-23`) is labelled "computed from the fixture's records … no cost is claimed"; `limits_lines`
    (`:64-70`) states no two-hour render, no picture decode (black source), no fades or gain, the sampled
    nature of the child numbers, and "no thresholds and no verdict … no extrapolation is offered". No
    extrapolated figure appears anywhere.
- Commands/results:
  - `PYTHONPATH=src .venv/bin/python scripts/diagnostics/dense_audio.py` → exit 0, 73 lines, ~40 s real
    with the editions reused (full stdout `/tmp/opencode/task24b/dense-audio.log`; this is the recorded
    baseline). Two earlier runs of the same script are kept as `dense-audio.prev.log` and
    `dense-audio.prev2.log`, which is where the 96-input chunk graph and the chunk-join memory come from.
  - `.venv/bin/ruff check scripts/diagnostics/dense_audio.py` → `All checks passed!`, exit 0.
- Deferred: (1) `exporter.validate_output` refused a 6.000 s (288,000-sample) whole render of a reduced
  8-clip variant of this fixture: `measure_decoded_span` answers from `-progress` microseconds, it read
  5.999979 s = 1.008 samples short, and the check allows only `-1` sample while it allows +2048 samples
  of AAC padding, so a legitimate render can be refused as "missing material"
  (`src/video_editor/render/exporter.py`, `validate_output`/`measure_decoded_span`;
  `/tmp/opencode/task24b/short-range-refusal.log:43`). The committed fixture's two ranges did not trip
  it, so it is recorded and not chased. (2) Sampled graph-child memory does not follow inputs × range
  length: 58 inputs over 12 s peaked at 812 MiB while 96 inputs over one chunk of the 30 s range peaked
  at 283 MiB (`dense-audio.log:34,53`; `dense-audio.prev.log:55,60`); the per-contribution
  `apad`+`atrim` padding is the obvious candidate and TASK_27b's graph work owns that, it is not
  investigated here. DONE.

## TASK_25 — Stable-id lookups answered from a per-snapshot index — DONE

- Outcome: `core/model.py` gained `_IdIndex`, five maps built from one snapshot's own record
  tuples (tracks by id, clips by id, sources by `(asset_id, stream_index)`, clips by track in
  output order, clips by link group in project order), cached on `Project` by a
  `functools.cached_property` (`_id_index`) and used by `clip`, `track`, `source`,
  `clips_on_track` and `linked_clips`: built on that snapshot's first id lookup, reused after
  it. The interval/point queries (`output_end`, `video_clip_at`, `audio_clips_at`,
  `clips_in_interval`) are untouched scans — TASK_25b. Each map keeps the *first* record of a
  repeated id/key, which is what the scan returned, and its values are references to the
  records that snapshot carries. The index is not a dataclass field, so `Project` equality,
  hashing and document serialization are unchanged and `replace()`/`with_clips` give every new
  snapshot an index of its own; nothing is cached outside or above the snapshot.
- Acceptance:
  - Id lookup equals the independent linear reference, present and missing: the existing
    `tests/test_query_reference.py::test_id_lookups_match_references` plus new
    `test_clips_on_track_and_link_lookups_match_references` (hand-listed expected ids,
    including `clips_on_track("gone")` finding the orphan clip and an empty answer for an
    unknown track), and at fixture scale
    `test_indexed_id_lookups_answer_with_the_snapshot_own_records[1k/5k/10k]`, which compares
    the five positional hits and both `MISSING_CLIP_IDS` with `ref_clip` **by identity** (`is`),
    every track's tuple with `ref_clips_on_track`, every catalogue stream with `ref_source`, and
    `linked_clips` with the new `ref_linked_clips`, plus the same lookups on ids
    (`gone`, `filmZ#0`) no fixture contains. A map could also change *which* record a repeated
    id answers, so `test_repeated_ids_answer_with_the_first_record` pins the scan's first-wins
    answer for all three id maps.
  - An edit, a relink and an undo cannot return another snapshot's record:
    `test_edit_relink_and_undo_never_return_another_snapshot_record` applies `LinkClipsCommand`,
    `MoveClipCommand` and `RelinkAssetCommand` through `ProjectSession` and asserts in all four
    snapshots that `clip`/`track`/`source`/`clips_on_track` answer `is` that snapshot's own
    `clips`/`sources` entry, that the old snapshot still answers unlinked
    (`base.linked_clips("c1") == (base.clips[0],)`) while the linked one gives the group in
    project order, that `moved`'s registered stream ends at 100 s while `relinked`'s ends at
    200 s, and that after two undos `session.project is moved` then `is linked`, with
    `linked.clip("c1") is not moved.clip("c1")` and `relinked.clip("c1") is relinked.clips[0]`.
  - Id portion of the TASK_24 benchmark repeated (seed 24, median of 5; each row is one whole
    fixed workload, not one operation). Before → after at 10k clips: `Project.clip (hit)`
    605.0 → 2.4 µs, `Project.clip (miss)` 519.1 → 1.9 µs, `Project.track` 2.9 → 2.4 µs,
    `Project.source` 3.4 → 3.4 µs, `Project.clips_on_track` 1.82 ms → 2.4 µs,
    `Project.linked_clips` 263.0 → 2.0 µs. At 1k 53.4/43.4/2.9/3.9/351.9/22.8 µs →
    2.8/1.9/2.4/3.8/2.4/2.0 µs; at 5k 296.7/224.8/2.9/3.4 µs, 1.17 ms, 123.3 µs →
    2.4/2.0/2.4/3.8/2.0/2.4 µs. The report's growth block now reads 0.9×–1.2× for 10× clips on
    all six rows (it read 11.3×, 12.0×, 1.0×, 0.9×, 5.2×, 11.5×). The work is now one index
    build per snapshot: the first timed repeat of the first id row absorbs it
    (`worst` 658.5 µs at 1k, 2.94 ms at 5k, 6.36 ms at 10k) while the medians are indexed.
- Commands/results:
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
    tests/test_core_model.py tests/test_core_history.py tests/test_query_reference.py` → exit 0,
    39 passed in 1.09 s (`/tmp/opencode/task25/pytest.log`). `tests/test_query_reference.py` had
    8 tests before this task and has 14 now (3 new cases + one parametrized over the three sizes).
  - `PYTHONPATH=src .venv/bin/python scripts/diagnostics/project_scaling.py --section ids` →
    exit 0, one run, full stdout `/tmp/opencode/task25/scaling-ids.log`. Whole-process memory
    (never attributed to a section): RSS after each fixture 27.3/29.5/32.2 MiB vs the
    TASK_24-core 24.2/26.7/29.3; after that size's sections and a gc 27.6/29.5/31.1 vs
    25.4/27.6/30.1 (that baseline ran all sections); run peak `VmHWM` 36.4 MiB vs 34.2. The
    ~3 MiB offset is already there at 1k and is read before any index exists, so it is not
    attributed to the index. `render_fingerprint` is unchanged within noise
    (9.38/48.57/97.05 ms vs 9.20/47.17/94.73 ms) — it reads the fields, not the lookups.
  - `.venv/bin/ruff check src/video_editor/core/model.py tests/test_query_reference.py` →
    `All checks passed!`, exit 0.
- Deferred: (1) `scripts/diagnostics/project_scaling.py` still prints the pre-index wording for
    these rows — the `section_ids` docstring's "every one of these walks `project.clips` today"
    (`:456`), its row details "a full scan and a sort each time", and `HOT_PATHS`' first two
    entries (`:656-659`) — so the log's wording lags the code; the script is outside this
    task's scope and its workload is unchanged, so the numbers above stay comparable.
    (2) This run's fingerprint keys (1k `36b3f6a92efca30a32368d37`, 10k
    `d711c2d50280b533cea311ff`) differ from the TASK_24-core log's
    (`0be3e1de9b51807763ef7af9`, `7fd4e7819baf960425790f36`) for identical fixtures, range, scale
    and preset: `render/cache.py:_asset_identity` folds the resolved *path* into the key and the
    script writes its stand-in files into a fresh temp dir, so the script's "the fingerprint keys
    below repeat run to run" note and TASK_24-core's key-reproducibility claim are not accurate
    (`scaling-ids.log:19-20`). DONE.

## TASK_25b — Half-open timeline queries answered from the snapshot's interval view — DONE

- Outcome: `core/model.py` gained `_TrackIntervals`, one per track: that track's clips
  sorted by `(output_start, position in project.clips)` with parallel `starts`, `ends`
  and `max_ends` (running maximum) plus each entry's position in `project.clips`.
  `_IdIndex` builds it in the same pass that already grouped clips by track, and it
  replaces `clips_by_track`, whose order it reproduces exactly, so a snapshot still owns
  one lazily built snapshot-local view (`_id_index`) and `replace()`/`with_clips` still
  give every new snapshot a fresh one. `video_clip_at` bisects each enabled video track
  in `tracks` order and takes the project-first covering entry; `audio_clips_at` walks
  the track groups, resolving each through `tracks_by_id` — so the *first* record with an
  id decides mute/enable and an orphan `track_id` still makes no sound — and sorts hits by
  project position; `clips_in_interval` bisects one group or all of them and sorts the
  same way, keeping project order, muted/disabled/orphan inclusion and the zero-width
  point probe. `covering` bisects right while `overlapping` bisects left on purpose: a clip
  starting exactly at the probe covers the point but is not matched by the zero-width
  window, which is the pinned asymmetry. The walk steps back only while `max_ends` reaches,
  so it is exact for an overlapping (invalid) track too. `output_end` stays a max scan;
  `render/plan.py`'s own sweep is untouched.
- Acceptance:
  - Seeded batch against the independent linear references, compared **by identity**:
    new `tests/test_query_index.py` builds 24 valid compositions from seed 25 (233 clips,
    97 tracks, `validate_project` `== []` on every one) and reuses the
    `tests/test_query_reference.py` references rather than rewriting them.
    `test_seeded_batch_point_queries_match_the_references` — 1 429 point probes, each
    checked for `video_clip_at` and `audio_clips_at`;
    `test_seeded_batch_range_queries_match_the_references` — 27 045 `clips_in_interval`
    comparisons (4 165 windows, each asked unfiltered, with every track of that project
    and with an unknown id);
    `test_seeded_batch_track_order_and_output_end_match_the_references` — `clips_on_track`
    order from the new arrays plus `output_end`.
    `test_seeded_batch_is_valid_and_exercises_the_states_under_test` pins the batch's own
    counts (18 muted and 19 disabled tracks, 213 stacked-video probes, 133 multi-track
    audio probes, 117 black probes, all four catalogue streams used, one edition at
    origin 1/2), so the comparison cannot pass on an empty fixture.
  - Targeted boundaries with hand-pinned ids:
    `test_overlapping_and_tied_clips_on_one_track_answer_in_project_order` (one track, a
    later start listed second, and equal starts: the project-first clip wins, where a bare
    bisect answers the other; the overlap is still reported by `validate_project`),
    `test_hits_come_back_in_project_order_not_output_order` (a track's hits would come back
    in start order without the position sort),
    `test_exact_fractional_edges_are_both_point_and_range_boundaries` (a 24/25 clip ends at
    125/12: inside at −1/1000, outside at the exact edge, for both probes and windows),
    `test_zero_width_and_reversed_windows_stay_point_probes`,
    `test_track_state_asymmetry_survives_indexing` (orphan clip silent but returned by the
    range; two `Track` records sharing an id, the first one's mute decides),
    `test_empty_compositions_and_unknown_filters_answer_empty`.
  - Edit/relink/undo answer for the current immutable snapshot:
    `test_queries_answer_for_the_current_snapshot_after_edit_relink_and_undo` moves a clip,
    mutes a track, relinks an asset and removes a clip through `ProjectSession`; each of
    the five snapshots is checked against the reference of *its own* tuples (4 times ×
    2 windows × 4 track filters, plus both point queries), with
    `moved.video_clip_at(F(5)) is None` while `base.video_clip_at(F(5)) is base.clips[0]`,
    `relinked.clips is moved.clips` with the fresh index borrowing those records, and
    undos returning `relinked`, `muted` and `moved` still answering their own questions.
  - Query portion of the TASK_24 benchmark re-run once (seed 24, median of 5, each row is
    the whole fixed workload; `/tmp/opencode/task25b/scaling-queries.log`). Before → after
    at 10k: `video_clip_at` 25.26 ms → 75.0 µs, `audio_clips_at` 121.41 ms → 416.7 µs,
    `clips_in_interval` 161.50 ms → 1.72 ms, `clips_in_interval(track)` 4.08 ms → 12.1 µs,
    `output_end` 24.55 → 24.45 ms (still a scan). At 1k 3.52/9.16/15.04/0.98 ms and 2.28 ms
    → 44.1/113.6/254.7/10.7 µs and 2.26 ms; at 5k 14.38/55.59/80.76/2.99 ms and 12.37 ms →
    60.3/246.9/915.3/12.3 µs and 12.01 ms. The growth block for 1k→10k now reads
    1.7×/3.7×/6.8×/1.1× (it read 7.2×/13.3× for the two point rows): `audio_clips_at`
    follows the track count (3→10 audio tracks) instead of the clip count, and
    `clips_in_interval` follows hits (840 clips in `[1200..1800)`) instead of total clips.
- Commands/results:
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
    tests/test_core_model.py tests/test_timeline.py tests/test_query_reference.py
    tests/test_query_index.py` → exit 0, 48 passed in 1.63 s
    (`/tmp/opencode/task25b/pytest.log`): 14 + 9 + 14 existing plus 11 new, no skips.
  - `PYTHONPATH=src .venv/bin/python scripts/diagnostics/project_scaling.py --section queries`
    → exit 0, one run, full stdout `/tmp/opencode/task25b/scaling-queries.log`. The one
    index build per snapshot is absorbed by the first timed repeat of the first row
    (`worst` 3.54 ms at 1k, 19.54 ms at 5k, 38.09 ms at 10k against TASK_25's 6.36 ms for
    the id maps alone): the interval arrays compute each clip's `output_end` once per
    snapshot, which is 10 000 rational divisions, instead of per query. Whole-process memory
    (never a section row): RSS after each fixture 27.3/29.5/32.3 MiB — read before any
    index exists — after that size's sections and a gc 27.7/31.3/33.6 MiB, run peak `VmHWM`
    39.0 MiB; that run covers a different section set than TASK_24-core (34.2 MiB) and
    TASK_25 (36.4 MiB), so none of it is attributed to the interval view.
  - `.venv/bin/ruff check src/video_editor/core/model.py tests/test_query_index.py` →
    `All checks passed!`, exit 0.
- Deferred: (1) the scaling script's wording still describes the scans for these rows —
    the `video_clip_at` and `audio_clips_at` row details (`:513-514`, `:521`) and
    `HOT_PATHS` (`:656-661`) — extending TASK_25's Deferred (1); the workload is unchanged,
    so the numbers above stay comparable. (2) `Project.output_end()` remains a max scan and
    is now the dominant query row at 10k (24.45 ms, 10.8× for 10× clips); the task allows
    leaving it and no task owns indexing it. DONE.

## TASK_26 — Video items produced by one boundary sweep instead of a rescan per window — DONE

- Outcome: `render/plan.py::_plan_video` no longer resolves a point query per boundary
  window. Each enabled video clip reaching into the range now contributes one start and
  one end event, clipped to the range; sorted, those events are the same partition on
  video clip edges as before, and the walk between them carries the winner. The active
  clips live in a min-heap keyed by `(track rank, position in project.clips)` — that one
  key is the stacking rule, so the smallest live entry is the topmost enabled track's
  project-first clip, which is what `Project.video_clip_at` answered for a point strictly
  inside the segment. Ended entries are dropped from a `live` set and skipped when they
  reach the heap top, so a removal never searches the heap and a stale clip can never win
  a later frame. `_video_track_ranks` decides each track id from the *first* `Track`
  record carrying it, the same rule `Project.track` uses.
  Untouched by design: the one global lattice (`Quantisation.frame_index` = ceil at every
  boundary), `start_frame`/`end_frame` as index differences, the skip of a segment whose
  two edges snap to the same index, and `_merge_video_items`. `VideoItem` construction is
  the same code with `source_start/source_end` written `ZERO` for a black item, so the
  quantisation and merging could not move. An end event sorts before a start event at a
  shared instant (`_END = 0`, `_START = 1`); in this representation both are applied
  before the segment is judged and each entry is unique, so the tie order is stated for
  the half-open rule rather than being separately observable — the hand-worked hand-over
  test below is what pins the observable half-open behaviour.
  One behaviour difference, on an invalid composition only: with duplicate track ids where
  the first record for an id is not an enabled video track, the old code left the clip out
  of the boundary list but its point query could still make it win a window. The first
  record now decides both, so such an id neither cuts nor shows picture
  (`test_the_first_record_with_a_track_id_decides_picture_and_boundary_together`).
  `validate_project` reports duplicate track ids either way.
- Acceptance:
  - Seeded differential against an independent brute-force plan: the new
    `tests/test_render_plan.py::ref_video_items` answers every **output frame** of the
    render range with `tests/test_query_reference.py::ref_video_clip_at` (linear scan,
    explicit half-open comparisons, no index, no midpoint probe) at that frame's own
    lattice time, then coalesces runs of frames into items with `source_start`/
    `source_end` recomputed from the clip's own fields rather than
    `Clip.source_time_at`. `assert_picture_plan_matches_reference` compares the **full
    `VideoItem` sequence** (frozen-dataclass equality, so every field) plus contiguity,
    non-empty frames, per-item `output_start/output_end` against the lattice, and that no
    neighbours are left unmerged. Nodes:
    `test_the_seeded_small_projects_match_the_frame_by_frame_picture_plan[0..5]` (six
    seeded 12-clip compositions on two enabled and one disabled video track, rates from
    `project_scaling.RATES`, both editions, slot edges at fractions with denominators up
    to 100 so most edges are frame-unaligned, clip 1 filling its slot so some edges are
    shared instants; each case also asserts black items exist, ≥3 winners, a `vmid` clip
    lying under a `vtop` one, `vmid` winning somewhere, and the deliberate 1/1000 s clip
    winning nothing);
    `test_a_window_of_the_seeded_scaling_fixture_matches_the_picture_reference[window0..2]`
    (the TASK_24 seed-24 1k fixture over `[1200..1220) [3600..3640) [6900..6930)`, which
    that run shows as 2/3/3 video items with black items and 1/2/2 items where a `v1` clip
    wins while a `v2` clip also covers);
    `test_a_partial_range_of_a_seeded_project_matches_the_picture_reference` (four ranges:
    from the start, starting mid-clip, a short middle range, and one ending past the
    composition).
  - Zero-frame ranges and equal endpoints:
    `test_two_edges_inside_one_frame_and_steal_no_frame` hand-works
    `ceil(1/3·25) = ceil((1/3+1/1000)·25) = 9`, pins the single `wide` item
    `(0, 25)` and requires the reference to agree, so the frameless clip neither becomes
    an item nor holds the frame past its own end; endpoint equality is the contiguity and
    lattice assertions in the shared helper.
  - Tie/hand-over: `test_clips_that_meet_at_one_instant_hand_over_at_exactly_that_frame`
    pins `[("under",0,25), ("over",25,50), ("after",75,50)]` for clips touching at 2 s
    (frame 50) under a top-track clip. `test_overlapping_clips_on_one_track_keep_the_
    project_first_winner` pins the project-order half of the heap key.
  - Differential is load-bearing (red baseline): inverting the rank in
    `_video_track_ranks` (bottom track wins) failed 11 of the 14 new tests, and the run
    was repeated after reverting; the mutation was never committed.
  - Picture-identity regression unchanged: `tests/test_picture_identity.py` was not
    touched (`git diff --stat` = `render/plan.py` + `tests/test_render_plan.py`) and all
    34 of its tests pass inside the named run.
  - Plan-section scaling against the TASK_24-core baseline, medians of 5 (operation
    counts from the same rows: video items 5/4/21 at 1k, 12/10/63 at 5k, 18/18/88 at 10k;
    audio items 6/6/27, 30/34/138, 60/60/300; `ops=` in a row is the clip count):
    10k `[0..60)` 80.53 → 34.21 ms, `[3600..3660)` 141.64 → 36.06 ms,
    `[6900..7200)` 779.24 → 67.85 ms; 5k 36.89/59.92/327.32 → 16.99/19.08/37.97 ms;
    1k 5.91/8.52/28.93 → 3.12/3.44/5.57 ms and the whole composition 495.51 → 213.14 ms
    (180 000 frames, 488 video items). Growth 1k→10k is now 11.0×/10.5×/12.2× for 10×
    clips, where TASK_24-core printed 16.6× and 26.9× for the last two.
- Commands/results:
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
    tests/test_render_plan.py tests/test_picture_identity.py` → exit 0, **100 passed in
    97.66 s** (`/tmp/opencode/task26/pytest.log`): 66 in `test_render_plan.py` (52
    existing + 14 new, no skips) and 34 unchanged picture-identity tests.
  - `PYTHONPATH=src .venv/bin/python scripts/diagnostics/project_scaling.py --section plan`
    → exit 0, one run, full stdout `/tmp/opencode/task26/scaling-plan.log` (fingerprint and
    whole-process memory rows come with the section: keys `7ecc5909…`/`48ada8bb…`/
    `4ae81c45…`, 9.57/49.13/100.25 ms; run peak `VmHWM` 38.3 MiB). The whole-composition
    row is still 1k-only (`WHOLE_RANGE_SIZES`), so nothing self-reported at 5k/10k.
    Attribution for the reviewer: that baseline predates TASK_25b's interval view, whose
    queries `build_plan` also calls (`_check_sources` → `clips_in_interval`, and the old
    picture pass → `video_clip_at` per window), so the before/after delta covers both
    changes; what this task removes is the per-window clip scan in the picture pass. What
    is left inside the 67.85 ms `[6900..7200)` row at 10k is largely not picture work:
    TASK_24-core priced `_peak_level` alone at 20.07 ms for that same window and item
    count.
  - `.venv/bin/ruff check src/video_editor/render/plan.py tests/test_render_plan.py` →
    `All checks passed!`, exit 0.
- Deferred: (1) `scripts/diagnostics/project_scaling.py` `HOT_PATHS` (`:662-663`) still
    states "`_plan_video`: one `video_clip_at` per picture-boundary window … boundary
    windows × clips", which this change makes stale; extends TASK_25b Deferred (1) about
    the same block. (2) The remaining super-linear plan growth at fixed windows
    (11.0×/10.5×/12.2× for 10× clips) sits outside the picture sweep: `_plan_audio` is one
    linear `project.clips` pass and `_peak_level` is items × change-points
    (`render/plan.py:1499`); TASK_26b owns the warning evaluator. (3) Whole-composition
    `build_plan` at 5k/10k remains unmeasured — the script deliberately limits that row to
    1k, and the 1k figure moved from 495.51 ms to 213.14 ms. DONE.


## TASK_26b — Audio warning breakpoints swept once instead of rescanned per point — DONE

- Outcome: measure-first came out "demonstrated", so `render/plan.py::_peak_level` was
  swept. Baseline (HEAD `8e43662`, taken before any edit): the evaluator alone was
  **20.06 ms** for the 10k `[6900..7200)` window against the **67.85 ms** TASK_26 measured
  for `build_plan` on that same window and commit (30% of the plan), and **173.87 ms** for
  the 1k whole composition against that run's **213.14 ms** whole-range `build_plan` row
  (82%); its growth was **20.8× for 10× clips** where the plan's linear rows grow ~10×, so
  items × change-points was the last quadratic term left in the plan. The sampling rule is
  untouched — start, `start + 1 ms` (never past the clip end), `clip.output_start +
  fade_in`, `clip.output_end - fade_out`, half-open `[item.output_start,
  item.output_end)` inclusion — only its evaluation changed: the points are sorted once and
  each contribution is carried between them by its own start/end event, so an item enters
  and leaves the sum once instead of being tested at every point. A start at the point is
  applied and an end at the point is applied (the same two comparisons the scan made) and a
  contribution's level still comes from `AudioItem.level_at`/`envelope_gain`, so no other
  peak or discontinuity criterion was substituted and there is no discrepancy to record.
  `_covers` had no other caller and is folded into the sweep. No filter-graph change
  (`git diff --stat` = `render/plan.py` plus `tests/test_render_plan.py` only).
- Acceptance:
  - Independent brute-force agreement on warning/peak decisions: the new
    `tests/test_render_plan.py::ref_peak_level` walks every sampling point against every
    contribution again, with the half-open interval and the fade ramp written out there (no
    `level_at`, no `envelope_gain`, nothing shared with production), and
    `assert_mix_peak_matches_reference` compares the peak, the warning decision
    (`bool(warned) == (peak > 1)`) and the peak quoted inside the message, after pinning
    that each item lies inside its own clip.
    `test_the_seeded_audio_projects_match_the_brute_force_mix_peak[0..5]` — six seeded
    15-clip mixes on two live audio tracks plus one muted and one disabled track, gains
    `0..3/2`, fades `0, 1/1000, 1/3, 2/7`, rates from `project_scaling.RATES`, both
    editions, neighbours sharing endpoints, four ranges each (whole, one starting inside the
    clips, a short middle range, one ending past the composition); each case also asserts
    that only `a1`/`a2` contribute, that the summed overlap is cross-track, that gains
    differ from 1, that both fade kinds occur and that an equal-endpoint pair exists.
    `test_a_window_of_the_scaling_fixture_matches_the_brute_force_mix_peak` — the measured
    workload itself: the 1k fixture's three `PLAN_WINDOWS` (6/6/27 items).
  - Equal endpoints:
    `test_two_contributions_do_not_both_count_at_the_instant_they_touch` pins the peak at
    `3/2` for `before` `[0,2)` and `after` `[2,4)` meeting at 2 s, which is itself a
    sampling point — a closed interval would make it `5/2` — and cross-checks that instant
    through the plan's own sample-level query (`peak_audio_level(2) == 3/2`,
    `peak_audio_level(1999/1000) == 1`).
  - The preserved `start + 1 ms` point is what fires the warning, not some equivalent
    interior sample: `test_a_point_one_millisecond_inside_a_start_is_still_a_peak_point`
    pins the peak at `501/500` while the rule's other two points there (`0` and the fade
    edge `1/2`) each sum to `1`, so only that point puts the mix over full scale.
  - Warning decision boundary: `test_a_mix_at_exactly_full_scale_warns_only_once_it_is_over`
    — a peak of exactly `1` emits no warning, `101/100` emits the single
    `1.01x full scale` warning; both agree with the reference.
  - Measured before/after work (one run of the named section per state): 10k `[0..60)`
    1.99 → 1.75 ms, `[3600..3660)` 2.07 → 1.74 ms, `[6900..7200)` **20.06 → 8.68 ms**; 5k
    1.28 → 1.06, 1.85 → 1.50, **14.49 → 5.88 ms**; 1k 168.9 → 169.5 µs and 168.6 → 178.4 µs
    (6 items each: nothing worth saving at that size), 965.9 → 778.6 µs, and the 1k whole
    composition **173.87 → 18.98 ms** (9.2×, 600 items, still a 1-repetition row). Growth
    for 10× clips is now 10.3×/9.7×/**11.2×** where it was 11.8×/12.3×/20.8×, so the dense
    window scales with items-in-range like the rest of the plan instead of quadratically.
- Commands/results:
  - `PYTHONPATH=src .venv/bin/python scripts/diagnostics/project_scaling.py --section
    audio-warnings` twice, once per state, exit 0 each: baseline
    `/tmp/opencode/task26b/scaling-audio-warnings-before.log` (before the production edit),
    after `/tmp/opencode/task26b/scaling-audio-warnings-after.log`. The rows print the same
    peak levels in both runs (3/6/10 across the fixtures, 3 for the whole-1k row), so the
    decisions did not move. The section brings its fingerprint and whole-process rows
    (run peak `VmHWM` 38.4 → 39.9 MiB — process-wide, not attributed to this section).
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
    tests/test_render_plan.py` → exit 0, **76 passed in 1.74 s**, no skips
    (`/tmp/opencode/task26b/pytest.log`): 66 collected before the change plus 10 new, and
    `test_overload_is_reported_not_hidden` and `test_muted_track_excluded_but_length_kept`
    still pass through the swept evaluator.
  - `.venv/bin/ruff check src/video_editor/render/plan.py tests/test_render_plan.py` →
    `All checks passed!`, exit 0.
- Deferred: (1) `scripts/diagnostics/project_scaling.py` still describes the old form — the
    `section_audio_warnings` docstring (`:595-599`, "rescans every item at every
    level-change point, so its real comparison count is items x change-points") and
    `HOT_PATHS` (`:665`); this extends TASK_25b/TASK_26 Deferred (1) about the same block,
    and the rows' `ops=` (item count) stays honest either way. (2) The work left in the
    swept 10k `[6900..7200)` row (8.68 ms) is one `level_at` per concurrent contribution at
    each of ~600 points, i.e. exact-rational arithmetic in `core.model.envelope_gain`,
    outside this task's boundary; the named section does not price it separately, and the
    `plan` section was not re-run here, so no knock-on to the `build_plan` rows is claimed.
    DONE.

## TASK_27 — Processed clip audio separated from range placement — DONE

- Outcome: `render/graph.py::_audio_item` no longer both processes a clip and places it.
  `_processed_clip_audio` now owns the contribution chain — stream validation, the exact
  source read, the source-axis sample cap, rate/layout conversion before any counting,
  whole-clip tempo and length, fades, gain, the range's `atrim` and its timestamp rebase —
  and answers one `as`-labelled stream. What is left in `_audio_item` is placement only:
  exact leading silence when the clip starts inside the range, then the tail pad that makes
  every contribution as long as the range. The point of the seam is that placement receives
  a contribution whose extent is already what the plan asked, which is what TASK_27b will
  concatenate per track instead of padding it out only to cut the padding away again. Mix
  strategy (`amix=normalize=0:duration=longest`, cut once) is untouched, and no abstraction
  was added beyond the one helper.
- Acceptance:
  - Existing graph checks pass with no assertion edited: all 39 `tests/test_render_graph.py`
    tests, including the three that pin audio chain order and counts
    (`test_fades_are_anchored_to_the_clip_then_cut_to_the_range`,
    `test_the_source_slice_is_bounded_on_the_streams_own_axis`,
    `test_a_range_inside_a_clip_still_builds_the_whole_clip`) and
    `test_offset_contribution_gets_exact_leading_silence` for the placement side.
  - "Same behaviour and graph order" measured, not assumed: argv plus `-filter_complex` for
    9 configurations (no clip at all; one 48 kHz clip; five ranges of a 96 kHz clip — whole
    clip inside the range, range starting mid-clip, range both starting and ending inside the
    clip, range wider than the clip on the right; fades+gain in a mid-chunk; two clips)
    generated against `HEAD`'s `graph.py` copied aside and against the edited one: 12975
    bytes each, `diff` empty (`/tmp/opencode/t27/{old,new}.txt`).
  - Selected decoded-audio timing on rendered PCM:
    `test_a_range_cut_inside_a_fade_continues_the_ramp` (3 rates) and
    `test_a_retimed_clip_across_a_chunk_boundary_stays_within_tolerance` pass unmodified.
  - New seam check `test_the_sliced_contribution_is_cut_to_the_range_before_it_is_placed`:
    for a plan whose item is `pre_samples=48000`, `samples=144000` in a `total_samples=240000`
    range, the `as` part ends with
    `atrim=start_sample=48000:end_sample=192000,asetpts=PTS-STARTPTS[asN]` (extent
    `192000-48000 == item.samples`), `240000` appears nowhere in that part, and the single
    stage consuming that label is exactly `[asN]apad,atrim=start_sample=0:end_sample=240000`.
    So the requested sample extent is proven before placement, not after the pad.
- Commands/results:
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
    tests/test_render_graph.py
    tests/test_render_audio_timing.py::test_a_range_cut_inside_a_fade_continues_the_ramp
    tests/test_render_audio_timing.py::test_a_retimed_clip_across_a_chunk_boundary_stays_within_tolerance`
    → exit 0, **43 passed in 13.23 s**, no skips (`/tmp/opencode/t27/pytest.log`: 39 graph
    tests, 3 fade-cut rate parameters, 1 retime; Python 3.15.2).
  - `.venv/bin/ruff check src/video_editor/render/graph.py tests/test_render_graph.py` →
    `All checks passed!`, exit 0.
- Deferred: none observed inside this boundary. DONE.

## TASK_27b — Audio assembled from range-local per-track streams — DONE

- Outcome: `render/graph.py::build_audio` no longer anchors and mixes every
  contribution. `_track_streams` groups the plan's `AudioItem`s by `clip.track_id`
  (first-clip order, so the mix's input order is fixed) and `_track_audio` builds one
  stream per track: that track's `_processed_clip_audio` contributions — reused
  unchanged — concatenated in `start_sample` order with an `anullsrc` run of exactly
  `next.start_sample - previous.end_sample` samples for the leading and every interior
  gap (integer sample arithmetic, never a rounded duration), then the existing
  `_pad_tail` to the whole range, so every track stream spans exactly the range before
  `amix=inputs=<tracks>:normalize=0`. Clips of different tracks are never concatenated.
  `_audio_item` is gone; its silence chain became `_silence`, which `_pure_silence` now
  shares. Chunk planning, pre-processing, gain/tempo/fades, sample format, layout and
  clipping semantics are untouched. One new refusal: a snapshot whose same-track items
  overlap in sample space cannot be concatenated without playing the later clip early,
  so it is refused by clip id and sample (`AddClipCommand` rejects such a placement and
  `validate_project` reports it, but the planner still lists both items).
- Acceptance:
  - short varied fixture keeps its exact sample count and PCM: `varied_mix`
    (2 tracks, 3 clips: 1/3 s stagger + 25/24 retime + 20 ms fade-in + 1/5 gain from
    44.1 kHz; same track's second clip at output 5 s with a 131 840-sample interior gap
    and a 40 ms fade-out; other track a 96 kHz stream whose own timeline starts at 1 s,
    2/5 gain, overlapping across tracks and ending 3 s before the composition). Plan
    promises and the decoded `pcm_f32le` file answers **288 000** samples before and
    after; decoded float PCM compared sample for sample: **worst difference exactly
    0.0, 0 of 288 000 samples differ** (`/tmp/opencode/task27b/pcm-compare.log` against
    `/tmp/opencode/task27b/baseline-capture.log` captured from `HEAD`'s graph). The
    documented tolerance was therefore never used — the change is sample-identical here,
    inside `CHUNK_JOIN_EXACT = 0.0` and the `1e-6` fade-measurement tolerance. Fixture
    graph: 14 → 12 chains, `amix=inputs=3` (3 clips) → `inputs=2` (2 tracks), pads to
    the range 3 → 2, concats `n=2`×3 → `n=4` + `n=2`, graph 1737 → 1650 B.
    Baseline data is scratch only, as the task allows.
  - independent timing/fade assertions: new
    `tests/test_render_audio_timing.py::test_a_tracks_own_gaps_are_exact_silence_at_sample_resolution`
    asserts the plan's own integers (`(start_sample, samples)` = (16000, 92160),
    (240000, 48000), (48000, 96000)), `decoded_sample_count == plan.total_samples ==
    288000`, exact-zero leading silence `[0,16000)`, exact-zero output over
    `[144000,240000)` with material on the samples either side of both boundaries,
    A1's 330 Hz tone gone in the 480 samples after its end while B1's 660 Hz carries on
    across it, the two gains summing at 1:2 in the overlap, and the fade-out full at
    `end-2400..end-1920` and under a quarter at `end-480..end`. It **passed against
    `HEAD`'s graph too** (`/tmp/opencode/task27b/pre-change-timing.log`: 2 passed), so
    these expectations are not a description of the new placement.
  - final `amix` branch count follows active tracks, unit level: new
    `test_a_tracks_clips_are_concatenated_with_the_gaps_of_that_track` (5 clips / 3
    tracks → one mix, `amix=inputs=3`, exactly 3 pads to `end_sample=192000`, per-track
    piece counts [1, 2, 4] with the 4-piece track holding 3 contributions + 1 silence,
    every `as` label consumed exactly once by a track stream) and
    `test_the_mix_follows_active_tracks_when_clips_are_dense` (30 clips / 6 tracks →
    `amix=inputs=6` and 6 range pads; muting 2 tracks → 20 items, `amix=inputs=4`, 4
    pads). Both, plus `test_clips_overlapping_on_one_track_are_refused_not_shifted`,
    failed against `HEAD` (`/tmp/opencode/task27b/pre-change-focused.log`: 4 failed) —
    they distinguish the old per-clip anchoring from the new placement.
  - dense fixture measured through the product (seed 24, 132 clips / 6 audio tracks),
    TASK_24b baseline → after, both from the same script and fixture
    (`/tmp/opencode/task24b/dense-audio.log` → `/tmp/opencode/task27b/dense-audio.log`):
    `build_job [8..20)` 58 inputs / **226 branches** / amix sums **58** / 54 placement
    chains / graph 26,812 B / argv 32,176 B → 58 inputs / **126 branches** / amix sums
    **6** / 0 per-clip placement chains / graph 22,162 B / argv **27,526 B**;
    `build_job [0..30)` 132 inputs / 530 branches / amix 132 / graph 61,475 B / argv
    73,298 B → 132 inputs / 278 branches / amix **6** / graph 49,699 B / argv 61,522 B.
    Real renders: window median **2.267 s → 1.951 s** (best 1.949, worst 1.991, chunks 1
    both), whole 30 s **7.582 s → 6.319 s** (chunks 2 both); published files unchanged:
    576,000 samples per channel (+0) and 1,440,099 (+99 AAC), 300/300 and 750/750 frames,
    progress ending at 1.0. Memory: largest waited-for child (`RUSAGE_CHILDREN`)
    **815.6 → 816.0 MiB** (748.9 MiB above the 67.2 MiB pre-render mark), process RSS
    26.9 → 27.0 MiB — that high-water did **not** move, while branches halved; the
    sampled per-child graph figure the baseline had (812.2 MiB, argv 32,189 B) is
    missing from this run, see Deferred. No threshold claimed, per the task.
- Commands/results:
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
    tests/test_render_graph.py tests/test_render_audio_timing.py` → exit 0, **64 passed
    in 29.69 s**, no skips (`/tmp/opencode/task27b/pytest.log`: 42 graph, 22 audio
    timing; Python 3.15.2, ffmpeg/ffprobe 9.0.2).
  - `PYTHONPATH=src .venv/bin/python scripts/diagnostics/dense_audio.py` once →
    **exit 1**, 72 lines (`/tmp/opencode/task27b/dense-audio.log`): every product check
    printed `observed` (range probe, decoded sample count inside the exporter's own
    allowance, progress 1.0) but its own *sampling* check reported `NOT OBSERVED` for
    both ranges, so the script exits non-zero — see Deferred.
  - `.venv/bin/ruff check src/video_editor/render/graph.py tests/test_render_graph.py
    tests/test_render_audio_timing.py` → `All checks passed!`, exit 0.
- Deferred: (1) `scripts/diagnostics/dense_audio.py`'s `/proc` sampler caught **no**
  `-filter_complex` child in this run (0 of 3 window renders, 0 of 1 whole render;
  `dense-audio.log:38,44,50,52,58,60`), so the live-child branch/argv/`VmHWM` rows are
  absent and the comparison above rests on the built argv plus the whole-run children
  high-water; the sampler has missed these children before (`task24b/dense-audio.log:50`
  one of three, `task24b/dense-audio.prev.log:51` all three). (2) TASK_24b's deferred
  memory observation is still open after this change: the largest child's high-water is
  816.0 MiB against 815.6 MiB even though the per-contribution `apad`+`atrim` copies are
  gone (530 → 278 branches), so that peak is not the per-clip padding
  (`/tmp/opencode/task27b/dense-audio.log:62`). DONE.

## TASK_28 — PCM and lossy-source join fidelity measured — DONE

- Outcome: new `scripts/diagnostics/audio_ranges.py` (diagnostic only — no renderer,
  planner, graph or test contract was touched) measures an audio **range join** on decoded
  samples in two shapes. `chunk` is today's product path: two range renders of one whole
  clip joined, which is what the chunk planner cuts (`_processed_clip_audio` opens the
  input at the clip's own `source_in`, so each chunk re-reads from the clip start).
  `source-cut` is the join TASK_28b would create: each range gets its own clip cut at the
  source time the boundary maps to, so each range seeks to its own samples; those are
  ordinary projects built with the ordinary commands. Fixture is written by the script in
  pure Python — 48 kHz mono 6 s, 330/660/990 Hz over [0,96000)/[96000,192000)/
  [192000,288000) plus single-sample impulses at samples 4800, 96000, 144000, 192000,
  283200 — then transcoded to `pcm_s16le`, `aac` 192k and `ac3` 192k, all three in
  Matroska so only the codec varies. Join at 12/5 s = output sample 115200, which maps to
  whole source samples at every rate under test (115200, 120000, 110592), so no row is
  quantisation-bound. Rates 1, 25/24, 24/25; cases plain and fade (3 s in / 1 s out, so
  the join falls inside the ramp). Ranges render through `build_plan`/`build_job` with
  `pcm_f32le`, so the 16-bit chunk grid cannot hide a deviation.
- Acceptance — "reproducible table for codec/rate cases; positions independently known,
  sample counts and deviations reported; deviations against existing tolerances, codec and
  tempo effects separately":
  - positions independently known: the script checks its own fixture. The master
    round-trips (288000 samples, all five impulse values 0.5); each codec file decodes
    with all five impulses at offsets [0, 0, 0, 0, 0] (spread 0 samples). Priming/tail per
    codec: aac decodes to 288768 (+768 over the written 288000), ac3 to 288000, pcm to
    288000; the codec's own round trip against the master (context only, it cancels in a
    join) is rms 3.002e-04 / worst 8.484e-03 for aac and rms 6.411e-04 / worst 7.695e-02
    for ac3, exact for pcm (`joins-run1.log:10-19`).
  - the measured table (27 rows: 3 codecs x 3 rates x {chunk plain, chunk fade} plus
    source-cut plain; columns explained in `joins-run1.log:64`):
```
strategy   codec rate   case      plan/samp     worst       rms      dB join+-480 shift   zeros len@start      step at join     tone         vs 0.0
chunk      pcm  1      plain 288000/288000  0.00e+00  0.00e+00    -inf  0.00e+00    +0      1@0/1@0      2.2e-02/2.2e-02 660/660 exact
source-cut pcm  1      plain 288000/288000  0.00e+00  0.00e+00    -inf  0.00e+00    +0      1@0/1@0      2.2e-02/2.2e-02 660/660 exact
chunk      pcm  1      fade  288000/288000  0.00e+00  0.00e+00    -inf  0.00e+00    +0      1@0/1@0      1.7e-02/1.7e-02 660/660 exact
chunk      pcm  25/24  plain 276480/276480  0.00e+00  0.00e+00    -inf  0.00e+00    +0 33@276447/33@276447 1.8e-02/1.8e-02 660/660 exact
source-cut pcm  25/24  plain 276480/276480  7.30e-01  1.28e-01    -2.8  2.50e-01    -4 33@276447/66@115135 1.8e-02/2.2e-02 660/660 BELOW TOLERANCE
chunk      pcm  25/24  fade  276480/276480  0.00e+00  0.00e+00    -inf  0.00e+00    +0 33@276447/33@276447 1.4e-02/1.4e-02 660/660 exact
chunk      pcm  24/25  plain 300000/300000  0.00e+00  0.00e+00    -inf  0.00e+00    +0 98@299902/98@299902 2.0e-02/2.0e-02 660/660 exact
source-cut pcm  24/25  plain 300000/300000  7.40e-01  2.02e-01     1.2  4.87e-01   +17 98@299902/104@115096 2.0e-02/1.9e-01 660/660 BELOW TOLERANCE
chunk      pcm  24/25  fade  300000/300000  0.00e+00  0.00e+00    -inf  0.00e+00    +0 98@299902/98@299902 1.6e-02/1.6e-02 660/660 exact
chunk      aac  1      plain 288000/288000  0.00e+00  0.00e+00    -inf  0.00e+00    +0 832@287168/832@287168 1.9e-02/1.9e-02 660/660 exact
source-cut aac  1      plain 288000/288000  5.71e-01  3.80e-02   -13.3  4.72e-02    -1 832@287168/0@0      1.9e-02/5.8e-02 660/660 BELOW TOLERANCE
chunk      aac  1      fade  288000/288000  0.00e+00  0.00e+00    -inf  0.00e+00    +0 832@287168/832@287168 1.5e-02/1.5e-02 660/660 exact
chunk      aac  25/24  plain 276480/276480  0.00e+00  0.00e+00    -inf  0.00e+00    +0 793@275687/793@275687 2.1e-02/2.1e-02 660/660 exact
source-cut aac  25/24  plain 276480/276480  7.32e-01  1.77e-01     0.0  2.49e-01    -5 793@275687/65@115135 2.1e-02/1.6e-01 660/660 BELOW TOLERANCE
chunk      aac  25/24  fade  276480/276480  0.00e+00  0.00e+00    -inf  0.00e+00    +0 793@275687/793@275687 1.7e-02/1.7e-02 660/660 exact
chunk      aac  24/25  plain 300000/300000  0.00e+00  0.00e+00    -inf  0.00e+00    +0 1000@299000/1000@299000 1.6e-02/1.6e-02 660/660 exact
source-cut aac  24/25  plain 300000/300000  6.86e-01  2.62e-01     3.4  4.59e-01   +14 1000@299000/102@115098 1.6e-02/2.5e-01 660/660 BELOW TOLERANCE
chunk      aac  24/25  fade  300000/300000  0.00e+00  0.00e+00    -inf  0.00e+00    +0 1000@299000/1000@299000 1.3e-02/1.3e-02 660/660 exact
chunk      ac3  1      plain 288000/288000  0.00e+00  0.00e+00    -inf  0.00e+00    +0 1536@286464/1536@286464 1.6e-02/1.6e-02 660/660 exact
source-cut ac3  1      plain 288000/288000  6.51e-01  1.85e-01     0.4  1.84e-01    +4 1536@286464/0@0      1.6e-02/1.5e-01 660/660 BELOW TOLERANCE
chunk      ac3  1      fade  288000/288000  0.00e+00  0.00e+00    -inf  0.00e+00    +0 1536@286464/1536@286464 1.3e-02/1.3e-02 660/660 exact
chunk      ac3  25/24  plain 276480/276480  0.00e+00  0.00e+00    -inf  0.00e+00    +0 1544@274936/1544@274936 2.2e-02/2.2e-02 660/660 exact
source-cut ac3  25/24  plain 276480/276480  4.81e-01  2.43e-02   -17.2  2.50e-01    +1 1544@274936/65@115135 2.2e-02/2.2e-02 660/660 BELOW TOLERANCE
chunk      ac3  25/24  fade  276480/276480  0.00e+00  0.00e+00    -inf  0.00e+00    +0 1544@274936/1544@274936 1.7e-02/1.7e-02 660/660 exact
chunk      ac3  24/25  plain 300000/300000  0.00e+00  0.00e+00    -inf  0.00e+00    +0 1704@298296/1704@298296 1.2e-02/1.2e-02 660/660 exact
source-cut ac3  24/25  plain 300000/300000  6.49e-01  2.51e-01     3.1  4.99e-01   +49 1704@298296/102@115098 1.2e-02/1.9e-01 660/660 BELOW TOLERANCE
chunk      ac3  24/25  fade  300000/300000  0.00e+00  0.00e+00    -inf  0.00e+00    +0 1704@298296/1704@298296 9.8e-03/9.8e-03 660/660 exact
```

  - sample counts: in all 27 rows the joined ranges decode to exactly the plan's sample
    count (difference 0), well inside the exporter's existing `+2048 samples / -1` rule
    (`exporter.AUDIO_PADDING_SECONDS`, `validate_output`). No row lost or invented samples.
  - **PCM joins stay sample-exact, and so does every join the product makes today**: all
    18 `chunk` rows — 3 codecs x 3 rates x plain and fade — report worst deviation
    `0.00e+00`, RMS 0, shift +0 and count difference 0. The existing
    `CHUNK_JOIN_EXACT = 0.0` promise therefore holds for AAC and AC3 sources too, because
    each chunk re-reads its clip from that clip's own start. The fade/boundary case is
    exact there as well (9 fade rows, `join+-480` 0.00e+00).
  - codec effect, isolated at rate 1 where the graph contains no `atempo` stage
    (source-cut join): pcm `0.000e+00`; aac worst `5.715e-01`, rms `3.801e-02`, alignment
    shift -1 sample; ac3 worst `6.509e-01`, rms `1.848e-01`, shift +4 samples. So a
    range-local seek into a lossy stream is not sample-neutral even with no tempo.
  - tempo-state effect, isolated on a pcm source where there is no codec at all
    (source-cut join): rate 25/24 worst `7.296e-01`, rms `1.276e-01`, shift -4, 66 samples
    of exact silence at the join (starts 115135); rate 24/25 worst `7.404e-01`, rms
    `2.024e-01`, shift +17, 104 silent samples at 115096; against `0.000e+00` for the same
    pcm source-cut join at rate 1. The step across the join grows from 2.0e-02 (one pass)
    to 1.9e-01 (joined) at 24/25, i.e. the join clicks.
  - combined rows and the multipliers against the existing tolerances are printed per row
    (`joins-run1.log:54-61`): rms is 24320x-261939x the `1e-6` per-sample tolerance and
    797x-8583x one step of the `pcm_s16le` chunk intermediate; the tone after the join is
    the expected one in 9/9 source-cut rows, so the content is right and the phase is not.
  - the fade case cannot be measured for the source-cut shape at all: 9 of 9 cells are
    refused by `SetFadesCommand` — "Fade durations exceed the clip" — because a fade that
    straddles a range-local cut does not fit either half (`joins-run1.log:62`).
  - the table reproduced byte-identically on a second run (`diff` of the table region
    between `joins-run1.log` and `joins-run2.log` printed nothing).
- Commands/results:
  - `PYTHONPATH=src .venv/bin/python scripts/diagnostics/audio_ranges.py --joins` →
    **exit 0**, 93 lines (`/tmp/opencode/task28/joins-run1.log`): 27 join rows in 27.2 s,
    11 printed findings (8 red source-cut rows, the 9-cell fade refusal, and the aac/ac3
    rate-1 offsets). Exit status is the script's measurement-completeness signal only —
    the red rows are printed as findings, per the task's diagnostic scope; a fixture that
    does not decode to its written positions, a failed render or a missing FFmpeg would
    make it exit 1.
  - second run, same scratch area (fixtures reused) → exit 0, table identical
    (`/tmp/opencode/task28/joins-run2.log`).
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
    tests/test_render_audio_timing.py::test_a_retimed_clip_across_a_chunk_boundary_stays_within_tolerance`
    → exit 0, **1 passed in 9.46 s**, no skips (`/tmp/opencode/task28/pytest.log`); that
    test and `CHUNK_JOIN_EXACT` were not modified.
  - `.venv/bin/ruff check scripts/diagnostics/audio_ranges.py` → `All checks passed!`,
    exit 0.
- Proposed tolerances — **for reviewer decision, applied nowhere in this task**:
  - No new tolerance is needed for the product's current join: 0.0 held for PCM, AAC and
    AC3 at rates 1, 25/24 and 24/25, with and without a fade across the boundary. Recommend
    `CHUNK_JOIN_EXACT = 0.0` stays exactly as it is.
  - If TASK_28b makes joins range-local, **no sample-level tolerance can be honestly
    chosen**: the measurements would require a worst-case tolerance of at least 0.740 of
    full scale and an RMS tolerance of at least 0.262 (8583x one step of the chunk
    intermediate), which would license almost any output. What did hold is only positional:
    counts exact (0 difference, inside +2048/-1), alignment shift within 49 samples
    overall and within 4 samples for a lossy seek at rate 1, expected tone preserved — but
    with 65-104 samples of digital silence appearing right at the join of a range-local
    retime. Read as a design signal rather than a threshold: keep the sample-level promise
    at 0.0 by carrying tempo state (prepared audio) instead of tolerating a deviation.
- Deferred (observed, not investigated): (1) the single-pass renders end with a run of
  exactly-zero samples *inside* the plan's own sample count — 832 at sample 287168 for the
  AAC source at rate 1, 1536 at 286464 for AC3 at rate 1, 33 at 276447 for PCM at 25/24 and
  98 at 299902 for PCM at 24/25 — identical in the single pass and in the chunk join, so it
  is not a join effect; the tail sits after `atempo`/`apad` in
  `render/graph.py::_processed_clip_audio` (`joins-run1.log`, `zeros len@start` column).
  (2) `ffprobe` reports the AC3 fixture's stream end as 1201/200 s for a file that decodes
  to 288000 samples (`conservative end True`); the 6 s clip slice was accepted
  (`joins-run1.log:18`). DONE.

## TASK_28a — Late-range audio work measured, per range not per clip — DONE

- Outcome: `scripts/diagnostics/audio_ranges.py` gains `--late` (diagnostic only — no
  renderer, planner, graph, exporter, cache or test contract was touched). The fixture is
  120 s of the TASK_28 signal, written by the script in 2 s blocks and transcoded to the
  same three codecs in Matroska; the **output** ranges stay 2 s (no full-film encode): one
  at the start of a clip, one at its end, plus a clip starting at 90 s as the seek axis
  (rate 1 only, so no `atempo` stage) and a sequence of four adjacent late ranges.
  Extent is measured, not inferred: the command's `-ss`, `-t` and `atrim start:end`
  numbers are printed as **bounds**, and what actually moved is counted by inserting
  `ashowinfo` — a filter that logs one line per audio frame and forwards frames
  unchanged — twice into the chain `build_job` produced: at the chain input ("graph in")
  and immediately before the chain's final range cut ("at cut"). A probe run differs from
  the measured render only in `-loglevel info` and those two counters.
- Acceptance — "record actual early/late/repeated work and cost, with fixture, commands,
  format/rate and measured fidelity from 28; identify where repeated work occurs; no
  speculative implementation":
  - early vs late on one clip `[0,120)`, all 9 pairs with identical bounds
    `-ss 0.000000000 -t 120.250000000` (`late-run.log:76-86`); decoded/processed extent
    is **clip start → range end**, not the range's length (29 rows, `late-run.log:43-72`):
```
codec rate   decoded into graph (early → late)  processed at cut (early → late)   read s            wall s
pcm   1            102 400 → 5 760 000                102 400 → 5 760 000         2.133 → 120.000   0.150 → 0.167
pcm   25/24        110 592 → 5 760 000                102 232 → 5 529 600         2.304 → 120.000   0.137 → 0.281
pcm   24/25        102 400 → 5 760 000                102 408 → 6 000 000         2.133 → 120.000   0.136 → 0.319
aac   1             97 280 → 5 758 976                 97 280 → 5 760 000         2.027 → 119.979   0.148 → 0.213
aac   25/24        104 448 → 5 758 976                 97 317 → 5 529 600         2.176 → 119.979   0.149 → 0.342
aac   24/25         95 232 → 5 758 976                 97 097 → 6 000 000         1.984 → 119.979   0.140 → 0.324
ac3   1             98 048 → 5 758 208                 98 048 → 5 760 000         2.043 → 119.963   0.140 → 0.207
ac3   25/24        105 728 → 5 758 208                 98 579 → 5 529 600         2.203 → 119.963   0.144 → 0.332
ac3   24/25         98 048 → 5 758 208                 98 933 → 6 000 000         2.043 → 119.963   0.145 → 0.331
```
    The bounds inside the chain are what moves: `cut 0:96000` early against
    `5664000:5760000` late, and the late range discards 5 664 000 of the 5 760 000
    samples it processed — 98.3 % of the processed audio is thrown away by that cut
    (`late-run.log:87-117`).
  - seek axis, clip `[90,120)` at rate 1, early → late decoded: pcm 103 680 → 1 440 000
    (0.139 → 0.139 s), aac 97 528 → 1 439 992 (0.141 → 0.149 s), ac3 98 816 → 1 439 744
    (0.140 → 0.156 s); the read never exceeds the clip's own slice (over-read 0 samples)
    and the late range still reads the whole clip it belongs to
    (`late-run.log:127-131`).
  - repeated work, located in the product path: `_processed_clip_audio`
    (`render/graph.py:1006-1011`) opens every contribution at `clip.source_in` with
    `read = clip.source_duration + AUDIO_READ_OVERREAD` and caps it at `clip_samples`,
    with the range cut last in the chain, so every range render re-decodes and
    re-processes `[clip start, range end)`; `_render_chunked`/`_chunk_ranges`
    (`render/exporter.py:1023-1120`) runs one FFmpeg child per chunk and
    `render_fingerprint` keys the preview cache on `range=` (`render/cache.py:122`), so a
    new chunk or a new preview range repeats the whole prefix. Measured: the identical
    late argv run 3× = 0.166 / 0.151 / 0.146 s with nothing carried between children, and
    four adjacent 2 s late ranges as separate children decode and process 22 479 872
    samples for 384 000 samples of output (per chunk 5 476 352 / 5 574 656 / 5 668 864 /
    5 760 000 — the prefix is re-read every time) against 5 760 000 for one pass over the
    same `[112,120)`: **3.90×** the work for the same audio, growing with the number of
    ranges (`late-run.log:25-30`, `68-72`).
  - codec seek cost against tempo-state cost, stated separately. Codec read alone (rate
    1, so the chain has no `atempo`): pcm 0.167 s / 5 760 000 samples, aac 0.213 s
    (+0.046) / 5 758 976, ac3 0.207 s (+0.040) / 5 758 208 — same bounds, extent differing
    only by priming. Tempo state alone (pcm source, same clip, same late range): decoded
    extent is unchanged at 5 760 000 at all three rates, while what reaches the range cut
    is 5 760 000 / 5 529 600 / 6 000 000 and the wall clock 0.167 / 0.281 (+0.114) /
    0.319 s (+0.152) at 1, 25/24, 24/25 (`late-run.log:118-126`).
  - read reference (bare decode, no composition, nothing implemented): the same 2 s read
    at range-local bounds costs 96 008 (pcm), 95 992 (aac) and 95 744 (ac3) samples in
    0.134 / 0.134 / 0.162 s, against 5 760 000 / 5 758 976 / 5 758 208 samples in
    0.170 / 0.215 / 0.191 s at the bounds the product asks for; reading the clip head
    (108 000 / 106 984 / 106 464 in 0.140 / 0.132 / 0.132 s) separates "read less" from
    "seek later", and only AC3 shows a visible seek penalty (+0.030 s) (`late-run.log:32-41`).
  - commands and bounds were captured verbatim for every measured render and read
    reference (`late-run.log:140-216`), with the bounds/measurement distinction printed
    with the table (`late-run.log:74`). Where an extent **cannot** be observed it is said
    rather than guessed: frames an input seek decoded and discarded sit upstream of every
    counter, so only the `-ss` value is known for them; an `atempo` stage's internal
    windowing work appears only as wall time, not as a sample count; no per-process byte
    or IO sampling is done (`late-run.log:132-139`).
  - fidelity context from TASK_28, quoted not re-measured: all 18 `chunk` joins
    (product path) were sample-exact at 0.00e+00 worst, which is precisely because each
    chunk re-derives the same clip-wide processed stream, while the range-local
    `source-cut` shape was 4.81e-01–7.40e-01 worst with 65–104 samples of silence at a
    retimed join (`docs/progress.md` TASK_28). This task implements nothing: the diff is
    one diagnostic script.
- Commands/results:
  - `PYTHONPATH=src .venv/bin/python scripts/diagnostics/audio_ranges.py --late` →
    **exit 0**, 221 lines, 29 late rows in 24.3 s, 0 findings, 0 failed measurements
    (`/tmp/opencode/task28a/late-run.log:218-221`). The fixture self-check of the 6 s
    fixture ran as always and passed (pcm/aac/ac3 impulses all at offset 0). Wall times
    are small at 120 s of mono audio (0.13–0.34 s per render, start-up included); the
    sample extents are the load-bearing numbers.
  - `.venv/bin/ruff check scripts/diagnostics/audio_ranges.py` → `All checks passed!`
- Deferred (observed, not investigated): (1) an early range's read is bounded by demand,
  not by the command: with `-ss 0 -t 120.25` the 2 s early range decoded only 102 400
  samples (2.133 s) because the final `atrim` ends the graph and stops the pull — so any
  change to the chain shape for late ranges must not turn an early preview into a
  whole-clip read (`late-run.log:44-48`, `render/graph.py::_processed_clip_audio`).
  (2) the probe of the 6 s PCM Matroska fixture reports `channel_layout None`
  (`late-run.log:12`); pre-existing probe behaviour, unrelated here.
- Recommended bounded strategy (one, evidence-based, implemented nowhere in this task):
  **slice a prepared clip instead of rebuilding it per range.** When a range starts inside
  a clip (`pre_samples > 0`) or a job renders more than one range of the same clip, build
  that clip's processed audio (the same `asetpts`/`atrim`-cap/`aresample`/`aformat`/`atempo`
  /`apad`/`atrim`-to-`clip_samples` prefix it already builds today) **once per job, only up
  to the furthest range end that job needs**, into a lossless intermediate, and take each
  range from it with the plan's existing `pre_samples`/`samples` counts. Evidence: the
  prefix work is the cost (98.3 % of a late range's processed audio is discarded; four
  adjacent ranges cost 3.90× one pass, 22 479 872 vs 5 760 000 samples); the decoded
  extent of a late range is the whole prefix in every codec (5.76 M samples for 2 s out);
  the sampled audio sliced from a prepared stream is bit-identical to what each chunk
  recomputes today, which is exactly why TASK_28 measured every product chunk join at
  0.00e+00, so `CHUNK_JOIN_EXACT = 0.0` stays intact; and a *codec-level* range-local
  read must not be used to get the same saving — it is cheap (96 008 vs 5 760 000 samples)
  but TASK_28 measured it sample-incorrect (0.481–0.740 worst, silence at retime joins).
  The bound that keeps early previews unregressed is the "only up to the furthest needed
  range end" clause plus leaving a range that starts at its clip's own `source_in` on
  today's demand-bounded read (deferred finding 1). DONE.

## TASK_28a-fix1 — Audio tracks summed in one range-invariant order — DONE

- Outcome: `render/graph.py::_track_streams` fans the `amix` branches in by ascending
  `clip.track_id` (`sorted(by_track)`) instead of in first-clip order. The plan lists items
  by `(start_sample, clip.id)` **within the render range**, so with staggered clips the
  order a range first meets its tracks in is not a property of the composition; a plain
  float sum is not associative, so a whole render and an independent render of one of its
  intervals were summing the same samples in different orders. Per-track concatenation,
  gains, fades, pads and the mix itself are untouched, and `CHUNK_JOIN_EXACT` stays `0.0`.
  `render/cache.SEMANTICS_VERSION` "8" → "9" so a preview written with the range-local order
  cannot be served as the corrected sum; the `docs/architecture.md` version-history sentence
  is corrected to match. Rule recorded in the module docstring and in `_track_streams`.
- Acceptance - one real three-track regression,
  `tests/test_render_audio_timing.py::test_staggered_tracks_sum_in_the_same_order_whatever_the_range`,
  on `FLOAT_PCM` through the existing `render_exact`/`audio_samples`/`decoded_sample_count`:
  - fixture honesty before any comparison: the three mono 16-bit constant sources decode to
    exactly +0.5, -0.5 and 1/32768, and the pure-Python `f32` assert states that those three
    terms really do separate the two summation orders
    (`f32(f32(0.5+small)-0.5) == 0.0 < f32(f32(0.5-0.5)+small)`);
  - counts: plans 144000 (whole) and 96000 (`[1,3)`) samples, both files decode to exactly
    those, and both compared windows are 96000 samples;
  - samples: every float of the whole render's `[1,3)` equals the independent `[1,3)`
    render's (`worst <= CHUNK_JOIN_EXACT`, i.e. 0.0), plus a non-vacuity assert that the
    small term is present in the window rather than summed away everywhere;
  - order: `mixed_assets` walks each `amix` branch label down through the pad and any
    leading-silence `concat` to the `[n:a:0]` input label and maps it through the `-i`
    groups, so both jobs must fan in `["a", "b", "c"]` - the same active tracks in the same
    order, independent of any FFmpeg build's rounding.
- Red baseline before the graph change (same node): failed on the order assertion - the
  whole render fans in `['a', 'c', 'b']`, the `[1,3)` range `['a', 'b', 'c']`. The sample
  difference reproduces on this FFmpeg 9.0.2 too: for this composition the whole render's
  window is 0.0 at every one of the 96000 samples while the independent range's is
  1.4901153200241879e-08 (scratch run `/tmp/opencode/where_did_it_go.py`), the reviewer's
  7.1.5 magnitude. Non-obvious cause recorded because it is what makes order matter at all:
  `_aformat()` pins every track stream to `fltp`, so `amix` sums in float32; mixed as `dbl`
  inputs (lavfi straight into `amix`, no `aformat`) the same constants come out 2^-26 in
  every order.
- Commands/results:
  - red baseline: `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
    "tests/test_render_audio_timing.py::test_staggered_tracks_sum_in_the_same_order_whatever_the_range"`
    → exit 1, "1 failed in 2.38s", failing at the order assertion after the fixture and
    count asserts had passed;
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
    tests/test_render_audio_timing.py tests/test_render_graph.py tests/test_render_cache.py`
    → **exit 0**, 95 passed, 0 skipped, 31.30 s (`/tmp/opencode/fix1_named_suite.log`);
  - `.venv/bin/ruff check src/video_editor/render/graph.py src/video_editor/render/cache.py
    tests/test_render_audio_timing.py` → `All checks passed!`, exit 0.
- Deferred: none observed within this task's checks. DONE.

## TASK_28a-fix2 — Live-child sampling is optional telemetry, required renders are gates — DONE

- Outcome: `scripts/diagnostics/dense_audio.py` only; its `/proc` sampler is untouched. What
  changed is what a miss costs. The live `-filter_complex` observations (branch/input/argv
  counts, child `VmHWM`) are reported through a new `Evidence.optional`, which prints
  `unavailable` and never increments `failures`, so the per-render lines and the timed row
  now say unavailable where they used to print `0.0 MiB`, an empty `graph argv bytes ,` or a
  `same argv on every repeat` claim over no samples. The opposite kind of observation is now
  a gate: `render_rows` counts the exporter's refusal of a supported range as a failed
  `evidence.check` (it was only a `FOUND` note before), so a required render that publishes
  nothing exits 1 again; `Evidence.note`/`notes` had no other user and went with it.
  `RUSAGE_CHILDREN.ru_maxrss` is printed as one whole-run figure - "largest waited-for child
  over the run … not attributed to any graph" - and the docstrings and the limits list now
  separate required evidence from optional telemetry. Fixture, settings, product and
  validation tolerances unchanged.
- Acceptance:
  - required real renders pass and the command exits 0 while live-child data is unavailable
    (`/tmp/opencode/task28a-fix2/dense-audio.log`): all 12 product checks printed `observed`
    (both ranges probe inside the exporter's own 0.083 s tolerance; decoded 576 000 / +0 and
    1 440 099 / +99 samples inside `exporter.validate_output`'s +2048/-1; progress ends at
    1.0), the sampler again caught no `-filter_complex` child (0 of 3 window, 0 of 1 whole)
    and the run ends `COMPLETE: 0 completion evidence check(s) did not hold`;
  - missing-observation branch: `render_rows`'s `else` of `if seen.graph_counts:`
    (dense_audio.py:751-755), `evidence.optional` (:771-777, printed at log:52,60), the
    `graph_hwm` guard (:759-760, "graph children peak VmHWM unavailable", log:39,45,51,59)
    and the `spread`/`graph_peak`/`other_peak` guards (:778-785, "live-child argv
    unavailable", log:53,61); `Evidence.optional` (:814-816) does not touch `failures`;
  - refusal/failed-output branch: `if seen.error is not None:` → `evidence.check(…, False, …)`
    at :710-720, next to the existing crash path `except Exception` at :698-700; both feed
    `return 1 if evidence.failures else 0` (:977). Not exercised by this run (both supported
    ranges rendered); the counted-failure → exit 1 mechanism itself is what TASK_27b's
    `dense-audio.log:52,60,72` showed.
  - before/after, same script and fixture, TASK_27b log → this log: built graph rows
    identical - `build_job [8..20)` 58 inputs / 126 branches / `amix` 6 / 54 silence sources
    / 22 162 B graph / 27 526 B argv, `build_job [0..30)` 132 / 278 / 6 / 132 / 49 699 B /
    61 522 B; every product-measured output figure identical - 12.000 s and 30.002 s probe,
    576 000 and 1 440 099 decoded samples, 300/300 and 750/750 frames, chunks 1 and 2.
    Rows that moved: window render median 1.951 → 2.635 s (best 2.555, worst 2.760), whole
    6.319 → 6.673 s, largest waited-for child 816.0 → 815.9 MiB (748.8 MiB above the 67.2
    MiB pre-render mark), process RSS 27.0 → 27.0 MiB. Exit 1 → exit 0.
- Commands/results:
  - `PYTHONPATH=src .venv/bin/python scripts/diagnostics/dense_audio.py` once → **exit 0**,
    72 lines, empty stderr, Python 3.15.2 with ffmpeg/ffprobe 9.0.2
    (`/tmp/opencode/task28a-fix2/dense-audio.log`);
  - `.venv/bin/ruff check scripts/diagnostics/dense_audio.py` → `All checks passed!`, exit 0.
- Deferred: (1) against a byte-identical built argv the window render median is 35 % above
  TASK_27b's run (1.951 → 2.635 s) and `build_plan` moved too (17.61 → 28.49 ms whole; the
  window render also reported 4 progress values where that run reported 3)
  (`task28a-fix2/dense-audio.log:27,29,53` vs `task27b/dense-audio.log:27,29,53`); no product
  code changed in this task and the cause was not investigated - the post-TASK_28b4 range-cost
  review owns it. (2) The sampler missed every live `-filter_complex` child for the third
  consecutive log; unchanged by design ("do not enhance the sampler"), so those rows stay
  unavailable. DONE.

## TASK_28b — Prepare a seekable, lossless processed audio prefix — DONE

- Outcome: `render/graph.py` opens the clip-processing seam — `GraphBuilder.processed_clip_audio`
  (the existing `_processed_clip_audio`, now with a named second consumer),
  `clip_audio_prefix_item` (re-anchors a contribution at sample 0 with `pre_samples` 0 and
  `samples=N`, leaving `clip_samples`, both fade counts, gain and the source slice exactly as
  the plan wrote them; refuses anything outside `0 < N <= clip_samples`) and
  `build_audio_prefix_job`, one **audio-only** FFmpeg job over that same chain: same input
  `-ss`/`-t`, source-sample cap, `aresample`, `aformat`, `atempo` stages, whole-clip
  `apad`/`atrim`, fades and gain, final `atrim` at N, `-map` of that one label and
  `-f f32le`. `RenderJob.duration` is the whole processed clip (`clip_samples / rate`), so
  `exporter._encode_deadline` is stated for the material the child actually decodes and
  processes, never for the short range that asked for the prefix. No picture is drawn or encoded.
  New `render/prepared_audio.py`: `PreparedAudio` (owned path, samples per channel, output rate,
  canonical layout, channel count, plus derived `byte_size`/`duration`) and
  `prepare_clip_audio(plan, clip_id, N, asset_paths, sources, partial, ffmpeg, *,
  recorded_identities, cancel)`. Contract: the caller hands an explicit **partial** path that must
  not exist; the job runs through `exporter._run` with the caller's token; a descriptor exists only
  after exit 0 **and** the token still clear **and** the source identity re-checked **and** the file
  being exactly `N * channels * 4` bytes; every failure path unlinks the partial, so nothing
  unusable outlives the call. Channel count comes from `normalise_layout` + `LAYOUT_CHANNELS`, so
  an unsupported layout is refused rather than silently down-mixed. No chunk loop, cache or UI.
- Acceptance:
  - sample-exact prefix (`test_a_prepared_prefix_is_the_clips_own_processed_samples`): real 44.1 kHz
    **AAC** source (three-tone fixture re-encoded at 192 k), clip starting at `origin + 2 s`, tempo
    25/24, output 48 kHz mono, fades 0.5 s in / 1 s out → `clip_samples` 92 160,
    `fade_out_start_sample` 44 160, prefix `N = 60 000` inside that ramp; every one of the 60 000
    prepared floats equals the `FLOAT_PCM` contiguous render of the same plan
    (`worst == 0.0`), counts equal (prepared 60 000 samples, reference decodes to 92 160), file size
    exactly 240 000 bytes with no header. Non-vacuity: level over the last 480 prepared samples sits
    between 0.5× and 0.85× the steady level, and the reference's own last 480 samples are below 10 %
    of that, so the compared window really is mid-ramp anchored to the clip's end.
    Red baseline for that claim (one mutation, `clip_samples=N` in the prefix item): same node
    failed with worst deviation **8.382e-02** over the 60 000 samples, exit 1; reverted.
  - cancellation (`test_cancelling_preparation_leaves_no_descriptor_and_no_partial`): the existing
    `Canceller` and `assert_reaped` from `tests/test_render_cancellation.py` with a fake ffmpeg that
    opens the output it was asked for and then never finishes. The gate is the partial existing
    (8 192 bytes observed), so the token is set mid-write: `RenderCancelled`, `clip_a.f32` is gone
    afterwards, the source's `Identity` (size + mtime_ns) is unchanged, the child's pid is
    reaped, and no `process-runner-*` thread outlives the call (the same autouse check
    `tests/test_render_cancellation.py` holds over every render child).
- Commands/results:
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_audio_slice_reuse.py`
    → **exit 0**, 2 passed in 3.70 s, 0 skipped (ffmpeg/ffprobe 9.0.2 present); the mutation run
    above was the only other execution of this file: exit 1, "1 failed, 1 passed in 3.70s";
  - `.venv/bin/ruff check src/video_editor/render/graph.py src/video_editor/render/prepared_audio.py
    tests/test_audio_slice_reuse.py` → `All checks passed!`, exit 0.
- Deferred: (1) `exporter.estimate_intermediate_bytes` (render/exporter.py:223) sizes sound with
  `{"mono": 1, "stereo": 2}.get(layout, 6)` instead of `LAYOUT_CHANNELS`, so a 5.0/7.0/7.1 estimate
  is under the truth — capacity work, existing follow-up TASK_30a. (2) The supported-layout set and
  the channel-count table are kept twice (`graph.SUPPORTED_LAYOUTS`, `exporter.LAYOUT_CHANNELS`) and
  prepared audio now depends on them agreeing; not investigated. DONE.

## TASK_28b-read — Read prepared clip samples at exact byte offsets — DONE

- Outcome: `GraphBuilder` takes an optional `{clip id: PreparedAudio}` map, passed through
  `build_job`'s new optional `prepared_audio` argument (no caller wiring yet). When an `AudioItem`'s
  own clip is listed, `_processed_clip_audio` branches to `_prepared_clip_audio`: a raw
  `-f f32le -ar <rate> -ch_layout <layout> -skip_initial_bytes <pre_samples * channels * 4> -i <path>`
  input (plain integer arithmetic, correct beyond 2 GiB), then `atrim` to `item.samples`,
  `asetpts=PTS-STARTPTS` and the same `_aformat()`; no second tempo/fade/gain/resample, and the
  concat/pad/mix assembly is untouched. `_check_prepared` refuses rate/layout/channel-count
  disagreement with the job, a file whose size disagrees with the descriptor, and any slice outside
  `pre_samples >= 0 and pre_samples + samples <= descriptor.samples` — never a padded composition.
  `LAYOUT_CHANNELS` moved from `exporter` to `graph` (beside `SUPPORTED_LAYOUTS`, which settles the
  doubled-table finding deferred by TASK_28b) and `BYTES_PER_SAMPLE` from `prepared_audio` to
  `graph`; both modules import them, so the writer's size and the reader's offset stay one number.
- Acceptance:
  - late stereo slice read (`test_a_late_range_is_read_from_the_prepared_bytes`): real 44.1 kHz
    stereo PCM source, left 330/660/990 Hz vs right 440/880/1320 Hz, tempo 25/24 + fades →
    92 160 processed samples, prepared in full through `prepare_clip_audio`; window samples
    77 777..83 332 (not a multiple of 1024, of 480 or of the channel count). The actual argv has
    exactly one `-i`, preceded by `-f f32le -ar 48000 -ch_layout stereo
    -skip_initial_bytes 622216` (= 77 777 x 2 x 4); the source path and any `-ss` are absent and
    the graph contains no `atempo`/`afade`/`aresample`/`volume=`. The rendered range equals an
    independent slice of the `FLOAT_PCM` contiguous render: 11 110 interleaved floats each,
    worst difference `0.0`. Channel order is non-vacuous: Goertzel at 660 Hz exceeds 880 Hz by >4x
    on the even floats and the reverse on the odd ones, and the window is mid-fade
    (first-960 rms > 1.4x last-960 rms).
  - refusals (`test_mismatched_or_truncated_prepared_descriptors_are_refused`): a slice ending
    exactly at the stream end builds; one sample further raises `RenderConfigError`
    ("run past the end"); rate 44 100, layout "mono" and channels 1 each raise; a preparation
    truncated by 8 bytes, and one deleted, are refused ("promises … holds"). All refusals happen
    at build time — no child is started.
  - ordinary path unchanged (`test_items_without_a_descriptor_keep_the_existing_graph`): `build_job`
    argv is byte-identical with no map, an empty map, or a map naming a different clip, and that
    graph still carries `atempo`/`afade`/`aresample` and opens its source; the 42 existing
    `tests/test_render_graph.py` argv/graph assertions pass untouched.
- Commands/results:
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_audio_slice_reuse.py tests/test_render_graph.py`
    → **exit 0**, 47 passed in 6.63 s, 0 skipped (first run: 3 failed, 44 passed — the fixture
    guard expected a probe channel layout that ffprobe 9.0.2 does not record for PCM; guard fixed,
    the named files rerun once);
  - `.venv/bin/ruff check src/video_editor/render/graph.py src/video_editor/render/prepared_audio.py
    src/video_editor/render/exporter.py tests/test_audio_slice_reuse.py` → `All checks passed!`, exit 0.
- Deferred: none new. DONE.

## TASK_28b1 — Chunks of one job read one prepared clip prefix — DONE

- Outcome: `_render_chunked` now plans every piece before encoding (a shared clip has to be
  recognised before the first encode), and `_shared_clip_audio` collects the clips more than
  one piece reads with the **longest** `pre_samples + samples` those pieces need — a prefix,
  not the whole clip. `_prepare_shared_clip_audio` prepares each once through
  `prepare_clip_audio` into `<staging stem>.audioNNN.f32` before any chunk is encoded and hands
  the `{clip id: PreparedAudio}` map to every piece's `build_job`; a clip in one piece, and an
  ordinary single-pass job, prepare nothing. Slices are named from the staging file and put in
  *owned* before they are written, so success, failure and cancellation remove them with the
  pieces. `check_temp_space` takes one optional `extra_bytes` and is now called inside the chunk
  path with the exact slice total (samples x channels x 4) before any of it is written; the
  fuller staging policy stays TASK_30a/30b. Preparation carries the job's token and reports no
  progress. `check_sources` takes an optional `identities` mapping: the chunk path measures each
  source it decodes for a project that recorded none, and the pre-publication check compares
  against that. In `tests/test_render_cancellation.py` the fake tools grew a `prepare` role and
  now classify by the **output** format, because a chunk graph opens its prepared input with
  `-f f32le` long before its muxer flag (mechanical compatibility for the new child).
- Acceptance:
  - one preparation, exact counts (`test_a_chunked_export_prepares_a_shared_clip_once`): the
    lossy 44.1 kHz mono case re-timed 25/24 with fades (92 160 processed samples), range
    `[0, 1.5)` forced into **3 pieces** (`chunk_item_limit=1`, cuts at 0.6 s and 1.2 s from two
    short clips on a second track, so only clip `a` spans several). A wrapper around
    `prepare_clip_audio` that delegates to the real function counted exactly **1** call —
    clip `a`, **72 000 samples**, file on disk **288 000 bytes**, i.e. short of the clip's own
    92 160. The three chunk argvs open that stream with `-skip_initial_bytes` 0 / 115 200 /
    230 400 (= `pre_samples` x 1 channel x 4); the third piece opens one input only, with no
    `-ss` and no source path.
  - PCM equivalence: 72 000 samples of the export equal the single-pass render of the same
    range, both FFV1 + `pcm_s16le` (the request's delivery preset is the lossless intermediate;
    the chunk codecs are untouched) — worst difference **0.0**. Non-vacuity: level over the last
    480 samples sits at 0.42x the steady level (mid the clip's own ramp, not the bottom of a
    piece-local one), and the Goertzel at 660 Hz there exceeds 990 Hz by >4x.
  - recorded cost of this case (printed by the node): `chunked export: 3 pieces, 1 preparation
    of 288000 bytes, 2.66 s`.
  - progress contract: progress events around the single preparation were `(0, 0)` — none before
    it and none during it — and the job still reports 1.0 only after publication.
  - cancellation: `test_cancelling_a_chunked_export_removes_its_pieces_and_its_slices` (same
    file, the existing `Canceller`/`wait_for` pattern, real media) sets the token once a `.f32`
    of exactly 288 000 bytes and a non-empty `.chunk` piece both exist → `RenderCancelled`, the
    `*.partial*` set (slice, pieces, concat list, staging) is empty afterwards, no destination,
    source `Identity` unchanged. Deterministic companion in
    `test_a_hanging_join_after_lossless_chunks_is_cancelled_and_its_files_removed`: `prepare`
    called **once** for the clip both chunks read, a `.f32` listed while the join hangs, all
    temporaries gone, still 2 chunk encodes.
  - space refusal before preparation (`test_a_chunked_export_refuses_the_space_before_it_prepares_anything`):
    free space placed strictly between `estimate + TEMP_MARGIN_BYTES` and that plus the 288 000
    slice bytes → `RenderError` "temporary space" with **0** preparation calls and no temporary
    left, so the refusal is attributable to the slices being counted.
  - captured identity (`test_a_source_only_a_slice_read_is_rechecked_before_publication`): a
    different encode written over the source between the second and third chunk jobs (the first
    piece is already encoded from the original) → `RenderError` naming
    `cannot be used after rendering [changed]`, nothing published, temporaries gone. The project
    recorded no identity, so without the measured one `check` would have answered ONLINE.
- Commands/results:
  - `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_audio_slice_reuse.py tests/test_render_cancellation.py tests/test_render_exporter.py::test_chunked_render_refuses_when_the_disk_is_full`
    → **exit 0**, 29 passed in 26.84 s, 0 skipped (Python 3.15.2, FFmpeg 9.0.2). An earlier run of
    the same node set exited 1 with 3 failures — a module-constant clash with that file's own
    `SLICE_SAMPLES`, and the fake tools reading the *first* `-f` and so classifying chunk
    encodes as preparations — both fixed, then rerun once; one `-s` run of the single export node
    captured the measurement above.
  - `.venv/bin/ruff check src/video_editor/render/exporter.py tests/test_audio_slice_reuse.py
    tests/test_render_cancellation.py` → `All checks passed!`, exit 0.
- Deferred: none new. (The space preflight now runs after the pieces are planned — planning is
  pure, no child and no write — which is what lets it count the exact slice bytes; and
  `estimate_intermediate_bytes` still sizes sound from `{"mono", "stereo"}.get(layout, 6)`, the
  TASK_28b finding already recorded with follow-up TASK_30a.) DONE.

## TASK_28b-key — Complete processed clips have one frozen identity key — DONE

- Outcome: `render/prepared_audio.py` gained `PreparedClipKey` and `prepared_clip_key()` — a
  plain frozen record usable directly as a dict key, with no serialization or hashing scheme of
  its own. **In**: the `Clip` and resolved `StreamSource` records whole (conservative: an
  omitted field serves wrong samples, an extra one costs one preparation), the resolved asset
  path, `recorded_identity` when the project recorded one **plus** the `actual_identity`
  `fs.identity.check` measured while the key was made, output `sample_rate` and canonical
  `channel_layout`, the whole-clip `clip_samples`/`fade_in_samples`/`fade_out_samples`, and
  `semantics_version`. **Out**: range-local `start_sample`/`pre_samples`/`samples`, picture
  geometry and preset, other tracks/clips and the document revision — a clip's processed branch
  is built from the clip alone (the mix sums branches afterwards), so the full-clip context is
  carried rather than inferred from the requested range. Key creation never decodes: two dict
  lookups, plan counts already computed and one `stat()`; a clip with no contribution, an
  unregistered stream, or a missing/changed/unreadable asset raises `RenderError` instead of
  naming an entry. With no recorded identity the asset is still keyed — by the identity measured
  now — so a file swapped at the same path either refuses (recorded, `CHANGED`) or yields a
  different key; the old key cannot cover it.
  Two reviewer decisions are recorded in the docstrings. *Position*: `output_start` and
  `track_id` are part of the `Clip` record, so moving or re-tracking a clip conservatively
  invalidates its entry — deliberately not excluded, because reading a stale stream back for a
  moved contribution would silently serve a different composition. *Semantics version*:
  `cache.SEMANTICS_VERSION` is reused rather than adding a prepared-audio constant, because a
  change to what the graph/plan does to samples always raises it and a second constant would be
  a rule to remember twice in exactly the case where forgetting it serves wrong sound; the
  accepted cost is that a picture-only bump discards still-valid prepared audio (one
  re-preparation). *Prefix vs complete clip*: the key names only the complete clip, and
  `PreparedClipKey.holds_the_complete_clip(PreparedAudio)` requires
  `samples == clip_samples` and matching rate/layout, so a TASK_28b1 job-local prefix (shorter
  by construction) can never answer a full-clip lookup; `prepare_clip_audio` and the exporter's
  chunk path are untouched, and no store exists yet to connect them.
- Acceptance (`tests/test_prepared_audio_cache.py`, 16 nodes, no ffmpeg or media encode — assets
  are small `tmp_path` files whose size/mtime carry the identity):
  - shared key (`test_only_the_clips_processing_inputs_identify_a_prepared_clip`, cases
    `same`): a later range of the same clip (`[2,3)` -> `pre_samples` 96 000, `samples` 48 000
    against 0/192 000 whole) and an added clip `b` later on the same track (plan now holds 2
    audio items) both keep the key, as does `geometry_scale=1/2`; the non-vacuity of the slice
    and whole-clip counts is asserted in the case itself;
  - differ/refuse (same node, cases `differ`/`refuses`): tempo 25/24 (clip_samples 184 320),
    source slice `1..5`, gain 1/2, fades 1 s/2 s (48 000/96 000 samples), output 44.1 kHz
    (clip_samples 176 400), layout `5.1`, relink to another file with its identity re-recorded,
    and a re-encode at the same path with nothing recorded all produce a different key; a
    re-encode against a recorded identity raises `RenderError` "not the file recorded", a deleted
    asset "is not there", and a directory "not a regular file";
  - swapped identity cannot be accepted under the old key
    (`test_a_swapped_asset_cannot_be_found_under_the_key_that_named_the_old_file`): the key is
    deterministic and works as a dict key, and after the in-place swap `after != old`,
    `after.actual_identity == Identity.of(path)` while `old.actual_identity` still names the
    file it was made for — clip, source and path unchanged;
  - prefix namespace (`test_a_job_local_prefix_is_not_the_complete_clip_a_key_names`): a
    96 000-sample `PreparedAudio` is refused against a 192 000-sample key, as are a matching
    count at 44.1 kHz or in `mono`; the whole-clip descriptor is accepted;
  - the key carries the live `cache.SEMANTICS_VERSION` (asserted against the constant, so a
    hardcoded version would fail).
- Commands/results: `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
  tests/test_prepared_audio_cache.py` -> **exit 0**, 16 passed in 0.44 s, 0 skipped (Python
  3.15.2); `.venv/bin/ruff check src/video_editor/render/prepared_audio.py
  tests/test_prepared_audio_cache.py` -> `All checks passed!`, exit 0.
- Deferred: none new. DONE.

## TASK_28b-cache — Complete prepared clips are stored, leased and bounded per window — DONE

- Outcome: `render/prepared_audio.py` gained `PreparedAudioCache` with its records
  (`PreparedEntry`, `PreparedLease`, `PreparedReservation`, `PreparedAudioRefused`, a
  `RenderError` subclass) and provisional budgets `DEFAULT_PREPARED_BYTES` = 16 GiB /
  `DEFAULT_PREPARED_ENTRIES` = 64, both constructor arguments (the user-facing disk budget
  stays TASK_30a/37d). **Model**: one directory the store creates for a window's lifetime and
  never scans, so an earlier run's files are neither adopted nor deleted; entries keyed by
  `PreparedClipKey`. A lookup answers with a **lease** tied to that entry instance —
  `release` takes the object, never a key, is idempotent, and while any lease is held the
  file is neither evicted nor removed. A writer **reserves** before decoding: the cost is exact
  from the key (`clip_samples x channels x 4`), LRU *unleased* complete entries are retired to
  make room, the volume's actual free space is measured with the exporter's existing
  `TEMP_MARGIN_BYTES` **after** that eviction, and only then is a fresh unique
  `prepared-<uuid4>.partial.f32` path issued and charged; every refusal writes and charges
  nothing and never evicts what is in use. `commit` publishes only that reservation's own file,
  after re-checking the complete sample count, rate, layout/channel count, the actual on-disk
  byte count and the source's `fs.identity`, and hands the writer a lease so a competitor
  cannot evict what it just paid for; `abort` returns the charge and removes only that partial.
  Bytes **and** slots are charged for reservations as well as entries, which is what makes a
  refusal decidable before any work. The lock is reentrant and covers the maps plus the store's
  own deletions — never a preparation — so a busy key is a refusal, not a wait: no worker and
  no queue. Clear/close and retiring entries a running job still holds stay TASK_28b-clear's;
  `PreviewCache` is untouched.
- Acceptance (`tests/test_prepared_audio_cache.py`, 18 new nodes; the "writer" only writes the
  exact byte count a preparation promises, no encode):
  - reserve/commit/acquire/release with in-progress charge
    (`test_a_reservation_is_paid_for_before_anything_is_decoded`): the charge is exactly
    1 536 000 bytes (192 000 x 2 x 4) while no file exists yet, a second reserve for one key
    raises with no second file, publishing moves the charge from reserved to stored, `commit`
    returns a pin (`leases_of` 1 -> 2 after `acquire`, one release gives 1, re-releasing the
    same lease gives nothing), a finished reservation can neither publish again nor take the
    entry's file, and an entry cut short underneath the store stops answering lookups and
    returns its charge;
  - LRU eviction (`test_eviction_drops_the_least_recently_used_unleased_entry`,
    `test_the_byte_cap_evicts_before_it_refuses`): after touching `a`, `reserve(c)` removes
    only `b`'s file and `keys()` runs (a,b) -> (b,a) -> (a) -> (a,c); the count cap and the
    byte cap give the same accounting, 2 slots / 2 x entry with 1 still reserved;
  - pins (`test_pinned_entries_survive_a_competing_request_and_all_pinned_refuses`): with both
    entries leased `reserve` raises "no room in this store" and neither the directory listing
    nor (2, 2x, 0) changes; after one release exactly the unleased entry is evicted and the
    leased file stays;
  - filesystem capacity
    (`test_reserving_checks_the_volume_for_the_exact_bytes_plus_the_usual_margin`,
    `test_the_room_eviction_gives_back_is_measured_before_the_volume_is`): with
    `shutil.disk_usage` faked, `free = bytes + TEMP_MARGIN_BYTES - 1` raises
    `PreparedAudioRefused` (asserted to be a `RenderError`) leaving no file and (0, 0, 0),
    exactly `bytes + TEMP_MARGIN_BYTES` is allowed — the same boundary as `check_temp_space` —
    and a volume whose free space counts what is on disk proves eviction is measured first,
    since only then does a byte-full store fit one more entry;
  - abort (`test_abort_frees_the_reservation_and_removes_only_its_own_partial`): its own
    partial and charge go, a second abort changes nothing, and another store's reservation
    gives up neither this store's charge nor its file and cannot publish through it;
  - invalid results (`test_a_result_that_is_not_the_complete_clip_can_never_become_a_hit`,
    8 cases): on-disk truncation ("holds 1535996 bytes"), a shorter-than-clip sample count,
    wrong rate, wrong layout, bytes produced at another path, nothing written, the source
    re-encoded while preparing, and an already-aborted reservation — each raises with its own
    reason, the lookup then misses, accounting is back to (0, 0, 0), the store's own partial is
    gone and a foreign file inside the store's directory is untouched;
  - ownership and no adoption (`test_only_the_files_this_store_created_are_removed`,
    `test_a_second_store_over_the_same_directory_adopts_nothing`): a user `keep-me.f32` and a
    stray file with exactly the store's own name shape survive refusal, eviction and a failed
    publication, `owned_paths()` is exactly the live entries at each step, and a second store
    over the same directory starts at (0, 0, 0), misses the earlier key, does not own its path
    and leaves that file alone;
  - budgets (`test_the_provisional_budgets_are_defaults_and_are_configurable`): defaults are
    the provisional 16 GiB / 64, overridable, non-positive budgets rejected.
- Commands/results: `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
  tests/test_prepared_audio_cache.py` -> **exit 0**, 34 passed in 0.61 s, 0 skipped (Python
  3.15.2: 16 existing key nodes + 18 new store nodes); `.venv/bin/ruff check
  src/video_editor/render/prepared_audio.py tests/test_prepared_audio_cache.py` ->
  `All checks passed!`, exit 0.
- Deferred: `src/video_editor/render/cache.py:256-257` — `PreviewCache.discard` ends with a
  second unreachable `return True` (dead statement only, no observed behaviour; PreviewCache is
  TASK_32's to change). DONE.

## TASK_28b-clear — Prepared entries are retired safely by clear and close — DONE

- Outcome: `PreparedAudioCache` gained `clear()` and `close()`, plus the two maps that make
  retirement safe while work is in flight: `_withdrawn` (a reservation `clear` took off the key
  map while its byte charge, slot and partial stay with the writer until that writer finishes)
  and `_pinned` (an entry that eviction or `clear` unregistered while a reader still held its
  file, so the last `release()` — never the retirement — removes it). `_retire` parks a leased
  entry in `_pinned` instead of disowning its path; `release()` also handles a lease whose entry
  is gone and touches only that one path; `commit()` refuses a withdrawn reservation's result
  ("a cleared store publishes nothing") while still returning its charge and removing its own
  partial; `abort()` still owns a withdrawn reservation; `reserve()` refuses once closed and
  counts withdrawn slots in both budgets (`entry_count` and the `reserve`/`_make_room` capacity
  tests). `close()` refuses new work, clears, and takes back the partials of writers whose
  children have finished, so it is only called after the owning preview controller has joined.
  Clear/close/release/abort are idempotent; nothing adopts or sweeps a directory this store did
  not create. No consumer calls these yet (TASK_28b3 wires the window lifecycle).
- Acceptance (`tests/test_prepared_audio_cache.py`, 2 new nodes; one deterministic interleaving
  in a single thread with no spawned threads, the writer only leaving the promised bytes):
  - clear with a reader and two writers in flight
    (`test_clear_makes_old_keys_miss_while_what_is_in_use_finishes`): from acquire(entry) +
    `reserve` x2 with partials on disk — (3, 3x, 2x) — `clear(); clear()` empties `keys()` and
    every old key answers None, while all three files are still on disk and still named by
    `owns()`/`owned_paths()`, and accounting is (2, 2x, 2x): the two unfinished writers stay
    charged, the merely-read entry's capacity returns, and the user sentinel is untouched;
  - the old writer cannot register a hit: its `commit` raises `PreparedAudioRefused`
    ("cleared"), the lookup for that key still misses, only that partial is removed and its
    charge returns (1, x, x), and a second `abort` of it changes nothing; `abort` of the other
    writer returns (0, 0, 0) with only its own partial gone;
  - a reservation made after the clear is independent: its path differs from all three retired
    paths, the old readers' releases then remove exactly the old file — the first of two leaves
    it, the last removes it — and leave its charge (1, x, x) and ownership alone; it then commits
    normally (1, x, 0) and the directory holds only that entry and the sentinel;
  - close (`test_close_takes_no_new_work_and_removes_only_what_nothing_holds`): with one
    unleased entry, one leased entry and one finished writer, `close(); close()` removes the
    unleased entry and the writer's partial, keeps the leased file (the only `owned_paths()`
    member) and recharges to (0, 0, 0); `reserve` raises "closed", `commit` raises "not a live
    reservation", both lookups miss, those attempts write and charge nothing, and `clear` and
    `abort` after the close change nothing; the late `release` removes the retired file, and the
    root still contains exactly the byte-identical user `keep-me.f32` and the foreign
    `prepared-<0…0>.partial.f32`.
- Commands/results: `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
  tests/test_prepared_audio_cache.py` -> **exit 0**, 36 passed in 0.66 s, 0 skipped (Python
  3.15.2: 34 existing nodes + 2 new lifecycle nodes); `.venv/bin/ruff check
  src/video_editor/render/prepared_audio.py tests/test_prepared_audio_cache.py` ->
  `All checks passed!`, exit 0.
- Deferred: a store directory abandoned by a killed process keeps every file it held — nothing
  here adopts or cleans a directory it did not create (documented in the `PreparedAudioCache`
  docstring and in `close()`). No existing task reclaims those; `PreviewCache.prune_orphans`
  runs over the preview cache's own root, not the prepared store's. DONE.

## TASK_28b2 — Separate preview requests reuse one window's complete processed clips — DONE

- Outcome: `RenderRequest` gained `prepared_store` and `prepare_preview` gained the
  matching argument, so a preview window can share complete processed clips and an
  export cannot (it names no store and stays on the TASK_28b1 job-local prefixes).
  `render()` now calls `_resolve_prepared_clips` after the existing source checks and
  before any encode: for each `AudioItem` it builds the `PreparedClipKey` (which re-checks
  the asset identity), `acquire`s a complete entry or, on a miss, prepares the **whole**
  clip into the store only when `_prepared_prefix_pays_for_itself` says the range discards
  a substantial prefix — `pre_samples >= PREPARED_CLIP_MIN_PREFIX_SECONDS` (30 s of output)
  **and** `>= PREPARED_CLIP_MIN_PREFIX_RATIO` (4x) `item.samples`, the provisional policy
  from the 28a sample counts, not a timing threshold. One map feeds the single-pass encode
  and every chunk; `_shared_clip_audio` now skips those clips, so a clip the store did not
  resolve still gets its job-local prefix in the same job. Every lease is released in
  `render()`'s `finally`, and the identity captured for the bytes actually read joins
  `prepared_identities` so the pre-publication source check answers for a project that
  recorded none. A refused reservation or a failed preparation aborts the reservation and
  appends "clip X is processed for this range instead of from stored audio: <reason>" to
  the render's warnings; the clip then takes the unchanged exact path, and a cancellation
  propagates with the reservation aborted and the lease never taken.
- Acceptance (`tests/test_audio_slice_reuse.py` +7 nodes, `tests/test_render_preview.py`
  +1; counts come from wrapping the real `prepare_clip_audio` and the real `build_job`,
  both of which call through, so each count is a real child invocation and each argv
  assertion is the argv that really ran):
  - two requests, one preparation (`test_two_late_previews_share_one_preparation_and_both_are_exact`):
    two separate `prepare_preview` requests over one 120 s retimed AAC clip, ranges
    `[50,55)` and `[76,81)` (pre 2 400 000 / 3 648 000 >= 1 440 000 and >= 4x the 240 000
    each keeps), same store: `calls == [("a", 5_529_600)]` after **both** renders, written
    inside `store.root`, `entry_count` 1 / `reserved_bytes` 0 / `leases_of` 0; both jobs
    open exactly one input (`-f f32le -ar 48000 -ch_layout mono -skip_initial_bytes N`),
    at 9 600 000 and 14 592 000 bytes of the one stored file, with no source path, no `-ss`
    and no `atempo`/`afade`/`aresample`/`volume=` in the graph; each preview equals the
    independent contiguous `FLOAT_PCM` render over its range, worst difference exactly
    `0.0` over 240 000 samples each, and the two windows really are different thirds of the
    stream (660 Hz against 990 Hz, >4x). `reused` is False for both, the preview cache ends
    with 2 entries, and the source is untouched;
  - no hit after an edit or a changed file, and no preparation for an early range
    (`test_a_relevant_edit_or_changed_asset_cannot_read_the_old_stored_clip`,
    `test_an_early_or_short_or_used_prefix_prepares_nothing`): a gain change makes a second
    preparation and a second key (store at 2 entries, old key still addressable) and the
    new job reads only the new path at 1 728 000 x 4 with the old path absent from argv; a
    re-encode at the same path against a recorded identity is refused
    `cannot be used before rendering [changed]` with no third preparation; ranges `[0,3)`
    (pre 0), `[10,12)` (480 000 < 30 s) and `[31,41)` (1 488 000 but only 3.1x the 480 000
    it keeps) prepare nothing at all (`calls == []`), leave the store directory empty, and
    keep the full `atempo`/`afade`/`aresample` chain reading its own source;
  - cancellation and refused capacity (`test_a_cancelled_preparation_leaves_no_entry_no_partial_and_no_lease`,
    `test_a_store_with_no_room_falls_back_to_the_exact_path_and_says_so`): with an FFmpeg
    shim that hangs only on the `f32le` preparation, a cancel once the store's own
    `.partial.f32` has bytes in it ends in `RenderCancelled` with `keys() == ()`,
    `(entry_count, total_bytes, reserved_bytes) == (0, 0, 0)`, `owned_paths()` empty, no
    `.f32` left in the store directory (only the child's own pid file, and that child is
    reaped), no destination and no job temporary; a store with `max_bytes = bytes-1` refuses
    before decoding (`calls == []`, nothing charged or written) and the render succeeds with
    exactly one warning, "clip a is processed for this range instead of from stored
    audio: … no room in this store …" — asserted to contain no "hit"/"cached"/"reused" —
    while its samples are sample-exact against the contiguous render (worst `0.0`);
  - identity mid-job (`test_a_source_swapped_mid_job_is_refused_though_nothing_was_recorded`):
    the request recorded no identity, the source is replaced after the preparation and
    before the encode, and the job is refused `cannot be used after rendering [changed]`,
    publishes nothing and leaves no temporary, while the entry committed earlier survives
    (`entry_count` 1, `owned_paths()` exactly that file) with its lease given back;
  - one map for a chunked job (`test_a_chunked_preview_shares_the_stored_clip_and_still_prepares_the_rest`):
    a forced 2-piece late preview prepares `[("a", 2_073_600) in the store, ("z", 384_000)
    job-local]` — `z` spans the cut but starts too near the range to pass the rule — the
    store owns only `a`, both pieces read `a` (6 912 000 / 7 488 000) and `z` (576 000 /
    1 152 000) by offset, the single-piece clip `w` keeps its ordinary source chain in the
    piece that holds it, and the joined preview is sample-exact against the single-pass
    render of the same range (worst `0.0`);
  - request wiring (`test_only_a_preview_that_opts_in_carries_a_prepared_store`): a
    non-opting preview and a plain `RenderRequest` carry no store, opting in does not
    change the preview fingerprint (`key` equal), a prepared hit is never `reused`, the
    store directory stays empty for a range that does not use it, and the cached file is
    still what a repeat request reuses.
- Commands/results: `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
  tests/test_audio_slice_reuse.py tests/test_prepared_audio_cache.py
  tests/test_render_preview.py` -> **exit 0**, 72 passed in 94.03 s, 0 skipped (Python
  3.15.2: 64 existing nodes + 8 new); `.venv/bin/ruff check` on
  `src/video_editor/render/exporter.py src/video_editor/render/preview.py
  tests/test_audio_slice_reuse.py tests/test_render_preview.py` -> `All checks passed!`,
  exit 0. No new long-workload diagnostic.
- Deferred: a chunked render stages every piece through `LOSSLESS_INTERMEDIATE`
  (`pcm_s16le`), so a chunked preview asked for a float delivery preset stays 16-bit
  quantised — observed worst `|delta|` 1.53e-05 against the single-pass `FLOAT_PCM` render
  of the same range (`render/exporter.py:1429`), which is why the chunked case above
  compares as TASK_28b1's does. No existing task covers float staging; it belongs with
  TASK_28b4's warm/cold preview measurement. DONE.

## TASK_28b3 — One window's previews share its own prepared-audio store — DONE

- Outcome: `_build_preview_ui` now creates a second window-private cache beside the preview
  cache, `self._prepared_audio = PreparedAudioCache(<preview dir>/video-editor-prepared-audio)`,
  so `VIDEO_EDITOR_PREVIEW_DIR` relocates both, and `_on_preview_requested` passes it as
  `prepare_preview`'s `prepared_store`. That is the one composition-preview request path, so
  only the existing preview worker ever touches the store: no new worker, no new playback
  path, no second generation, and nothing decodes on the GUI thread. Composition completion
  stays gated by the existing session/request generation. `_free_preview_cache` retires the
  store with `clear()` after the existing `_void_preview_request()` and the PreviewCache
  close/prune, which never waits. `_release_owned_media_and_cache` calls `close()` in the
  same place as the preview cache's release — hence only after the existing owners joined —
  and **outside** the `VIDEO_EDITOR_KEEP_PREVIEWS` branch: sparing rendered previews is not
  consent to adopt prepared files. Nothing clears or rebuilds the store on an edit, New or
  Open, because reuse is what the content keys decide; unchanged content surviving requests is
  intended. `PreviewCache` and the viewer contracts (TASK_32's pins) are untouched.
- Acceptance:
  - one store per window, shared by its requests
    (`tests/test_preview_gui.py::test_every_preview_of_one_window_reads_the_same_store`): two
    real render-button requests (0–2 s, then 1–3 s) record `request.prepared_store` inside the
    fake renderer; both are non-`None`, `stores[0] is stores[1] is win._prepared_audio`, and
    that object is a `PreparedAudioCache`. After an entry is stored for clip `aud`, a
    `MoveClipCommand` on the *video* clip leaves the store object identical and
    `keys() == (key,)`, i.e. no per-request or per-edit regeneration. A second window opened
    over the same preview directory gets a different store whose `root` is the same directory
    and whose `keys() == ()`: no sharing, and nothing adopted from that directory;
  - Free Cache mid-render
    (`tests/test_preview_gui.py::test_freeing_the_cache_retires_prepared_audio_without_cutting_a_render_short`):
    a second sound clip is added through `AddClipCommand` so the render in flight really is
    in both states — it `acquire`s the complete entry for `aud` and `reserve`s a partial for
    `aud2` and parks until its own token is set. The store's `clear` records
    `(win._preview_request, token.is_set()) == (None, True)`, so the request was withdrawn and
    that render's cancellation token set before any entry was retired. Afterwards
    `keys() == ()` and `acquire` misses for both keys, while the leased entry and the writer's
    partial are both still on disk and a foreign `keep-me.f32` in the same root is byte-intact;
    once the render gives its lease back and aborts its reservation, exactly those two files
    are gone, `total_bytes == 0`, no render is running and Stop and the progress bar are gone.
    The pre-existing `test_freeing_the_cache_deletes_only_its_own_files` still passes unchanged;
  - shutdown order (`tests/test_window_shutdown.py::test_prepared_audio_closes_only_after_the_preview_owner_that_made_it_joined`,
    driven by the existing real-owner `preview_case`: the gated `_GatedRender`, `SHUTDOWN_JOIN_MS`
    200, no new barrier) with `VIDEO_EDITOR_KEEP_PREVIEWS=1` and the store holding one unleased
    complete entry, one writer's partial and a foreign file. The refused first pass answers
    `close() is False`, `_shutdown_outstanding == ["composition preview"]`,
    `_preview_request is None`, and both prepared files are still there with
    `keys() == (keys[0],)` — it neither cleared nor closed the store. After the barrier opens
    and the window's own retry timer completes the release: both files gone, `keys() == ()`,
    and a fresh `reserve` raises `PreparedAudioRefused` matching "closed" (closed, not merely
    cleared), while the foreign file is unchanged and `cache_entry` survives — the previews
    KEEP_PREVIEWS spares, the prepared audio it does not. The stale-completion gate is re-read
    from the case's own `_preview_claim`: one render, `returned` and nothing published, its
    destination absent, no request and no attached preview, plus `late == ("cancelled",)` and
    ten event pumps leaving `witness()` identical.
- Commands/results: `PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
  tests/test_preview_gui.py tests/test_preview_generation.py tests/test_window_shutdown.py`
  -> **exit 0**, 78 passed in 105.90 s, 0 skipped (Python 3.15.2: 75 existing nodes + 3 new);
  the three new nodes alone -> 3 passed in 3.73–6.53 s. `.venv/bin/ruff check
  src/video_editor/ui/main_window.py tests/test_preview_gui.py tests/test_window_shutdown.py`
  -> `All checks passed!`, exit 0.
- Deferred: none observed in this boundary. Note for TASK_28b4's measurement only: the store's
  root exists from window construction onwards, and TASK_28b-clear's finding still stands — an
  abandoned prepared directory is never pruned (`PreviewCache.prune_orphans` covers only the
  preview cache's own root). DONE.

## TASK_28b4 — Observe cold and warm late-film preview cost — DONE; cold latency left for review

- Outcome: measurement only, no product change. A one-off scratch script
  (`/tmp/opencode/task28b4/late_preview_cost.py`, untracked; log `/tmp/opencode/task28b4/late-run.log`)
  drives the actual preview path — `preview_range` → `prepare_preview(..., preset=FLOAT_PCM,
  prepared_store=…)` → `exporter.render` — against a disposable `PreparedAudioCache` at TASK_28b3's
  location (`<preview dir>/video-editor-prepared-audio`). Fixture: one 5400 s mono 44.1 kHz AAC stream
  (six 900 s tones, 192 kbit/s, 91 092 217 bytes) and one faded clip over the whole stream retimed
  25/24, so the clip is 5184 s of output / 248 832 000 samples at 48 kHz and one complete entry is
  995 328 000 bytes. Picture: 64x64 at 25 fps output with no picture source, i.e. black by the
  uncovered-is-black rule and nothing encoded — the same shape as TASK_28b2's `late_case` — so **no
  picture cost is in these numbers**. Counts come from the existing wrappers (`watch_prepared_work`,
  `prepared_reads`) plus one pass-through around `exporter.run_process` that times each child, so a
  verification read is named as itself rather than folded into a case. One invocation per case; the
  cancellation cases of 28b2/28b3 were not rerun.
- Acceptance:
  - early, cold and warm actually complete on the ordinary long clip (`late-run.log:8,16,26`): ranges
    [0,10), [4194,4204), [4401,4411) output seconds with `pre_samples` 0 / 201 312 000 / 211 248 000;
    all four requests had `reused == False`, `warnings == ()` and `produced_audio_samples == 480 000 ==
    plan.total_samples` (`late-run.log:122,201,264,328`);
  - warm equals the independent reference in decoded count and values, reading only prepared PCM
    (`late-run.log:47`): the reference is the same range with `prepared_store=None` into a **fresh**
    `PreviewCache` root (cache B holds 1 entry, cache A 3 — `late-run.log:45`), so it really rendered
    rather than being served the warm file; 480 000 decoded samples each, worst per-sample difference
    0.000e+00 over 480 000 compared samples. Non-vacuity: the cold window's first 0.1 s is the 880 Hz
    section and the warm/reference windows' is 990 Hz (`late-run.log:49-51`), so an offset taken from
    the other request would have matched neither;
  - the warm read's actual input arguments (`late-run.log:26-33`): exactly one input — the store's own
    file at `-skip_initial_bytes 844 992 000` (= 211 248 000 samples × 1 channel × 4 bytes) — with the
    source path and any `-ss` absent and the graph's audio stages only `aformat`, `apad`, `atrim`; that
    child ran 0.162 s. The literal flag form of that input is asserted verbatim by TASK_28b-read/28b2,
    so it is not re-quoted here;
  - early miss stays direct (`late-run.log:8-15`): no preparation at all, one input which is the source
    with the full chain (`afade`, `atempo`, `aresample`, `atrim`) and no `-skip_initial_bytes`, child
    0.203 s. Its `-t` bound is the clip's whole source extent (5400.25 s) — a bound, not measured work;
  - exactly one complete entry is reused, within the configured budget, with owned paths released on
    close (`late-run.log:42-44,52`): one preparation of 248 832 000 samples = 995 328 000 bytes at a
    path under the store's own root; after both late requests `entries 1`, `total_bytes 995 328 000`,
    `reserved 0` against `DEFAULT_PREPARED_BYTES` 17 179 869 184 bytes / 64 entries, and
    `leases_of(key) == 0` for every key; after `close()` `owned_paths() == ()` and that file is gone;
  - separate reads, labelled as such: each request also ran two ffprobe passes (staging duration,
    stream facts) and one `ffmpeg -f null` decode of the **staged preview** (`measure_decoded_span`),
    0.14–0.18 s each. No source-tail read appeared in any case, because a late mid-clip range never
    presents the stream's end (`exporter.check_source_tails` skips it), so no tail cost is inside the
    cold/warm figures.
- Commands/results: `T28B4_DIR=/tmp/opencode/task28b4/fixture .venv/bin/python
  /tmp/opencode/task28b4/late_preview_cost.py > /tmp/opencode/task28b4/late-run.log 2>&1` → **exit 0**,
  `RESULT: PASS (failures 0)`, 5 m 02.5 s wall overall — 2.7 s to write the wav, 272.6 s to encode the
  AAC, and the four preview cases are the 25.3 s below. A 300 s smoke run of the same script (a script
  check, exit 0) preceded it; its numbers are not the fixture's. No tracked Python changed, so no lint
  run. Machine: Fedora Linux 7.3.6, 16 CPUs, Python 3.15.2, ffmpeg 9.0.2, scratch on tmpfs `/tmp` with
  29 GB free, so these reads never contend with a real disk.

  | case | range (output s) | wall s | preparations | stored bytes | what the render child opened | fidelity |
  |---|---|---:|---:|---:|---|---|
  | early | 0–10 | 0.996 | 0 | — | source + full chain, 0.203 s | — |
  | cold (first late miss) | 4194–4204 | 13.088 | 1 | 995 328 000 | whole-clip pass 12.129 s, then the same job reads at `-skip_initial_bytes 805 248 000` in 0.182 s | — |
  | warm (reuse) | 4401–4411 | 0.976 | 0 | entry reused | `-skip_initial_bytes 844 992 000` in 0.162 s, no source input | 0.0 over 480 000 samples |
  | reference (store off, fresh cache) | 4401–4411 | 10.226 | 0 | — | source + full chain, 9.392 s | — |

  Cold cost as measured, not as warm latency: the first late miss pays one whole-clip pass — 12.129 s
  to decode 90 min of mono AAC, resample 44.1→48 kHz, run the 25/24 tempo and fades and write
  995 328 000 bytes — so that request took **13.09 s**, slightly *more* than the same range on the
  ordinary exact path (10.23 s), while the next late range answered in **0.98 s**. Bounds, not
  measurements: `prepared_audio.py:379-383` prices 120 min of this format at 2.58 GiB stereo and
  7.72 GiB in 5.1, so the 0.93 GiB measured here is the small end, and no picture work is included.
  Whether a ~13 s first late preview (and a real film's larger equivalent) is acceptable for the
  intended workflow is a reviewer decision, not something this warm result settles.
- Deferred: `PreviewCache.path_for` names every entry `.mp4` whatever the request's preset
  (`render/cache.py:226`), so these `FLOAT_PCM` previews were staged as `.partial.mkv` and published as
  `preview-….mp4`; observed while measuring, not investigated, and unreachable today because the product
  preview preset is `PREVIEW_H264_FAST`. Scratch media deleted after the run (the fixture directory was
  `/tmp/opencode/task28b4/fixture`; script and logs kept). DONE — cold-latency acceptability is left for
  review before TASK_28c.
