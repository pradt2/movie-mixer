#!/usr/bin/env python3
"""Seeded scaling fixtures plus the core/render-plan baseline (TASK_24, TASK_24-core).

Importable builder for the 1k/5k/10k-clip projects that the later scaling
tasks (TASK_24-core onward) measure. Generation is deliberately *not* done by
applying edit commands: constructing ten thousand AddClipCommands is a
quadratic workload of its own, and generation/validation is never the timed
part of those baselines. Valid immutable records are built directly here.
No media generation, no Qt and no optimisation belong in this module.

Shape of every fixture (fixed by the task):

* exactly ``SIZES[name]`` clips, spread over several video and audio tracks;
* the composition ends at exactly two hours: every track's last clip closes
  its own timeline at ``TWO_HOURS`` exactly (exact rationals throughout);
* one small shared catalogue: two "editions" with one video and one audio
  stream each; ``filmB`` starts at asset-local 1/2, like an edition whose
  container carries an offset;
* mixed rational rates (identity, pull-down pairs, 2x, half speed);
* positive gaps inside every track; overlap only across tracks - clips on one
  track advance a monotonic cursor and can never collide on it;
* every random choice comes from ``random.Random(seed)`` and ids are
  positional, so the same seed rebuilds an equal project exactly.

The measurements added by TASK_24-core use *exactly* those fixtures and call
the production functions themselves - no second implementation, no mock and no
instrumentation inside ``src/``. One run prints one report:

``--section ids``
    stable-id lookups: ``Project.clip`` (hit and miss), ``track``, ``source``,
    ``clips_on_track`` and ``linked_clips``;
``--section queries``
    timeline point and range queries: ``video_clip_at``, ``audio_clips_at``,
    ``clips_in_interval`` (plain and track-filtered) and ``output_end``;
``--section plan``
    ``render.plan.build_plan`` over fixed output ranges;
``--section audio-warnings``
    ``render.plan._peak_level``, the audio-overlap warning evaluator that
    ``build_plan`` calls, timed over already-built items only;
fingerprinting (always reported; not one of the four named ``--section`` ids)
    ``render.cache.render_fingerprint`` over the whole composition, keyed on
    two small stable temporary files as the asset identity - no media decode;
memory (always reported; not one of the four named ``--section`` ids)
    whole-process RSS after each fixture and after each size's sections, plus
    the process peak for the run. ``VmHWM`` is a process-wide high-water mark:
    it belongs to the whole run and is never attributed to a section.

What the baseline promises:

* the workload is fixed and identical at every size - the same probe times,
  the same output ranges, the same positional clip-id rule - so a cost
  difference is a cost difference and not a different question;
* fixture construction, and plan construction for the warning evaluator, sit
  outside every timed call;
* no thresholds and no pass/fail: no number here is called good or bad;
* every section is timed on its own, so the report says which one costs.

Limits of the fixture, stated rather than hidden: the seeded projects have no
``link_group`` (so ``linked_clips`` measures its no-group path only), no fades
or gain (so the warning evaluator's fade breakpoints are never created) and no
muted or disabled tracks (so the track filters' rejections are never taken).
Whole-composition ``build_plan``/``_peak_level`` are timed for 1k only: the
measured cost of one fixed window grows with clips-in-range times total clips,
so a two-hour 5k/10k plan is a multi-minute wait rather than a baseline.

Usage:

    PYTHONPATH=src python scripts/diagnostics/project_scaling.py
    PYTHONPATH=src python scripts/diagnostics/project_scaling.py --section plan
    PYTHONPATH=src python scripts/diagnostics/project_scaling.py > scaling.log
"""

from __future__ import annotations

import argparse
import gc
import os
import platform
import random
import shlex
import statistics
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction as F
from pathlib import Path

import video_editor
from video_editor.core.model import Clip, Project, StreamSource, Track, TrackKind
from video_editor.render.cache import render_fingerprint
from video_editor.render.graph import PREVIEW_H264_FAST
from video_editor.render.plan import _peak_level, build_plan

ZERO = F(0)
TWO_HOURS = F(7200)

#: the fixture sizes this builder promises to the later scaling tasks
SIZES = {"1k": 1_000, "5k": 5_000, "10k": 10_000}

#: (video tracks, audio tracks) per size: more than one of each kind, so
#: stacking winners and cross-track overlap are always exercised
TRACK_PLAN = {"1k": (2, 3), "5k": (3, 6), "10k": (4, 10)}

#: source seconds per output second, deliberately exact rationals
RATES: tuple[F, ...] = (
    F(1), F(25, 24), F(24, 25), F(1000, 1001), F(1001, 1000), F(1, 2), F(2),
)

DEFAULT_SEED = 24

#: every catalogue stream covers more than the composition, so any slice of
#: any fixture fits and no clip can be built out of bounds
CATALOGUE_END = F(9000)


def source_catalogue() -> tuple[StreamSource, ...]:
    """Two "editions", each with one video and one audio stream."""
    return (
        StreamSource("filmA", 0, TrackKind.VIDEO, ZERO, CATALOGUE_END,
                     frame_rate=F(25), width=1280, height=720, stream_position=0),
        StreamSource("filmB", 0, TrackKind.VIDEO, F(1, 2), CATALOGUE_END,
                     frame_rate=F(24000, 1001), width=1280, height=720,
                     stream_position=0, input_start=F(1, 2)),
        StreamSource("filmA", 1, TrackKind.AUDIO, ZERO, CATALOGUE_END,
                     sample_rate=48_000, channel_layout="stereo", stream_position=0),
        StreamSource("filmB", 1, TrackKind.AUDIO, F(1, 2), CATALOGUE_END,
                     sample_rate=48_000, channel_layout="stereo",
                     stream_position=0, input_start=F(1, 2)),
    )


def _track_clips(
    rng: random.Random,
    track: Track,
    count: int,
    material: tuple[StreamSource, ...],
    first_id: int,
) -> list[Clip]:
    """``count`` clips covering ``[0, TWO_HOURS)`` on one track, in time order.

    Each clip takes a share of its slot as picture and the rest as a positive
    gap; the last clip fills its slot, closing the track at TWO_HOURS exactly.
    """
    budget = TWO_HOURS / count
    clips: list[Clip] = []
    cursor = ZERO
    for n in range(count):
        percent = 100 if n == count - 1 else rng.randrange(55, 96)
        length = budget * F(percent, 100)
        rate = rng.choice(RATES)
        stream = rng.choice(material)
        source_len = length * rate
        room = stream.end - stream.origin - source_len
        if room <= 0:  # pragma: no cover - the catalogue rules this out
            raise AssertionError(f"catalogue stream {stream.key} too short for {source_len}")
        source_in = stream.origin + room * F(rng.randrange(1, 1000), 1000)
        clips.append(Clip(
            id=f"c{first_id + n:05d}",
            asset_id=stream.asset_id,
            stream_index=stream.stream_index,
            track_id=track.id,
            source_in=source_in,
            source_out=source_in + source_len,
            output_start=cursor,
            rate=rate,
        ))
        cursor += budget  # picture plus gap: exactly one slot
    return clips


def build_project(size: str = "10k", seed: int = DEFAULT_SEED) -> Project:
    """One deterministic fixture of ``SIZES[size]`` clips over two hours."""
    if size not in SIZES:
        raise KeyError(f"unknown fixture size {size!r}; known: {', '.join(SIZES)}")
    total = SIZES[size]
    video_tracks, audio_tracks = TRACK_PLAN[size]
    tracks = tuple(
        [Track(f"v{i + 1}", TrackKind.VIDEO, f"V{i + 1}") for i in range(video_tracks)]
        + [Track(f"a{i + 1}", TrackKind.AUDIO, f"A{i + 1}") for i in range(audio_tracks)]
    )
    sources = source_catalogue()
    material = {
        kind: tuple(s for s in sources if s.kind is kind) for kind in TrackKind
    }
    base, extra = divmod(total, len(tracks))
    counts = [base + (1 if i < extra else 0) for i in range(len(tracks))]
    rng = random.Random(seed)
    clips: list[Clip] = []
    next_id = 0
    for track, count in zip(tracks, counts, strict=True):
        clips.extend(_track_clips(rng, track, count, material[track.kind], next_id))
        next_id += count
    return Project(sources=sources, tracks=tracks, clips=tuple(clips))


def build_all(seed: int = DEFAULT_SEED) -> dict[str, Project]:
    """All three sizes from one seed: what a scaling report iterates over."""
    return {size: build_project(size, seed) for size in SIZES}


# ------------------------------------------------------------------- workload
#
# The fixed questions. Every size is asked exactly these, because all three
# fixtures span the same [0, TWO_HOURS) and share one catalogue: the probe
# *times* are literally identical and the id probes are one positional rule.
# Nothing here depends on a size or on the seed.

#: the sections ``--section`` selects; the default ``all`` runs these four.
#: Fingerprinting and the memory readings are separate measurements and run
#: whatever is selected, because neither is one of the four named ids.
SECTIONS = ("ids", "queries", "plan", "audio-warnings")

#: how many times each fixed workload is repeated per size (median reported)
REPEATS = 5

#: the fixed point probes: the covered start, just inside it, mid-composition,
#: an exact hour, just past an exact hour, the last probe inside the
#: composition, the exact end (a miss under the half-open rule) and past the end
PROBE_TIMES: tuple[F, ...] = (
    ZERO,
    F(1, 1000),
    F(1800),
    F(3600),
    F(3600) + F(1, 1000),
    TWO_HOURS - F(1, 1000),
    TWO_HOURS,
    F(9000),
)

#: the fixed range queries. The zero-width window stays in on purpose: TASK_24
#: recorded that ``clips_in_interval`` answers a zero-width window as a point
#: probe, and this baseline measures that contract instead of changing it.
RANGE_WINDOWS: tuple[tuple[F, F], ...] = (
    (ZERO, F(1)),
    (ZERO, ZERO),
    (F(3600), F(3660)),
    (F(1200), F(1800)),
    (F(6900), TWO_HOURS),
    (F(8000), F(8100)),
)

#: the output ranges handed to ``build_plan`` and to the warning evaluator:
#: fixed seconds at every size, so what scales inside each window is the clip
#: density - the same question a preview range asks
PLAN_WINDOWS: tuple[tuple[F, F], ...] = (
    (ZERO, F(60)),
    (F(3600), F(3660)),
    (F(6900), TWO_HOURS),
)

#: the whole two-hour composition, timed only for the sizes listed: see the
#: module docstring for why 5k/10k are left out of the run instead of guessed
RANGE_WHOLE = (ZERO, TWO_HOURS)
WHOLE_RANGE_SIZES = ("1k",)

#: delivery geometry, so a plan row is the plan an export would build
PLAN_SCALE = F(1)

#: the preview path's range, scale and preset, because the preview path is the
#: caller that produces fingerprints
FINGERPRINT_RANGE = RANGE_WHOLE
FINGERPRINT_SCALE = F(1, 2)

#: the positional rule for the clip-id probes: first, quarter, half,
#: three-quarter and last clip of ``project.clips``
CLIP_ID_POSITIONS: tuple[F, ...] = (F(0), F(1, 4), F(1, 2), F(3, 4), F(1))

#: the two ids every fixture is guaranteed not to contain, so a lookup miss is
#: a full scan of the whole tuple at every size
MISSING_CLIP_IDS = ("c99999", "c99998")

#: small stable stand-ins for resolved media: fixed bytes and a fixed mtime, so
#: the size + mtime_ns that ``render_fingerprint`` folds into its key is the
#: same in every run and the printed keys are reproducible. They are never
#: opened by a renderer and never decoded.
FINGERPRINT_FILES = (("filmA", "filmA.mp4"), ("filmB", "filmB.mkv"))
FINGERPRINT_CONTENT = b"scaling baseline input: not media, never decoded\n"
FINGERPRINT_MTIME_NS = 1_700_000_000_000_000_000


# ------------------------------------------------------------------ reporting


@dataclass(frozen=True)
class Row:
    """One timed measurement plus the operation counts it performed."""

    name: str
    median: float
    best: float
    worst: float
    repeats: int
    ops: int
    detail: str


def measure(name: str, ops: int, work: Callable[[], str], repeats: int = REPEATS) -> Row:
    """Time ``work`` ``repeats`` times; ``work`` returns the counts to report.

    The counts come from the same call that is timed, so a detail line cannot
    describe a different run from the timing printed beside it.
    """
    samples: list[float] = []
    detail = ""
    for _ in range(repeats):
        started = time.perf_counter()
        detail = work()
        samples.append(time.perf_counter() - started)
    return Row(
        name=name,
        median=statistics.median(samples),
        best=min(samples),
        worst=max(samples),
        repeats=repeats,
        ops=ops,
        detail=detail,
    )


def duration(seconds: float) -> str:
    """Width-stable duration, unit chosen by magnitude."""
    if seconds < 1e-3:
        return f"{seconds * 1e6:8.1f} us"
    if seconds < 1.0:
        return f"{seconds * 1e3:8.2f} ms"
    return f"{seconds:8.3f} s"


def window(start: F, end: F) -> str:
    return f"[{start}..{end})"


def row_line(row: Row) -> str:
    return (
        f"  {row.name:<34}{duration(row.median)}  n={row.repeats} ops={row.ops} "
        f"(best {duration(row.best)}, worst {duration(row.worst)})  {row.detail}"
    )


def memory_reading() -> tuple[float, float] | None:
    """``(current RSS MiB, peak RSS MiB)`` for this process, or ``None``.

    Both are whole-process readings from ``/proc/self/status``. ``VmHWM`` is a
    high-water mark for the process, so the report keeps it away from the
    section timings and nobody reads it as the cost of one section.
    """
    try:
        lines = Path("/proc/self/status").read_text().splitlines()
    except OSError:
        return None
    found: dict[str, int] = {}
    for line in lines:
        name, _, value = line.partition(":")
        if name in ("VmRSS", "VmHWM") and value.split():
            found[name] = int(value.split()[0])
    if not ("VmRSS" in found and "VmHWM" in found):
        return None
    return found["VmRSS"] / 1024, found["VmHWM"] / 1024


def environment_lines(seed: int, section: str) -> list[str]:
    """What the numbers were produced on - part of the report, not a guess."""
    cpu = "unknown"
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    except OSError:  # pragma: no cover - /proc is there on Linux
        pass
    return [
        f"command       PYTHONPATH={os.environ.get('PYTHONPATH', '<unset>')} "
        f"{shlex.join([sys.executable, *sys.argv])}",
        f"settings      seed {seed}, section {section}, sizes {'/'.join(SIZES)}, "
        f"track plan {TRACK_PLAN}",
        f"interpreter   {sys.executable}",
        f"python        {platform.python_version()}, -O{sys.flags.optimize}, "
        f"asserts {'on' if sys.flags.optimize < 2 else 'off'}, "
        f"gc {'on' if gc.isenabled() else 'off'}",
        f"package       {Path(video_editor.__file__).parent} (version {video_editor.__version__})",
        f"platform      {platform.system()} {platform.release()} {platform.machine()}",
        f"cpu           {cpu}, logical CPUs {os.cpu_count()}",
        "media tools   none invoked: this baseline probes, plans and fingerprints only",
        f"repeats       {REPEATS} per workload; the median is shown, best and worst beside it",
    ]


def workload_lines() -> list[str]:
    """The fixed workload, printed so a later run can prove it asked the same."""
    return [
        "fixed workload (identical at every size; the seed only places the clips):",
        f"  id lookups   {len(CLIP_ID_POSITIONS)} clip ids at positions "
        f"{', '.join(str(position) for position in CLIP_ID_POSITIONS)} of n, "
        f"{len(MISSING_CLIP_IDS)} absent ids, 3 track ids + 1 absent id, "
        f"{len(source_catalogue())} catalogue streams + 1 absent, "
        "2 track groups + 1 absent, 2 linked_clips",
        f"  point probes {len(PROBE_TIMES)} output times: "
        + ", ".join(str(time_) for time_ in PROBE_TIMES),
        f"  range probes {len(RANGE_WINDOWS)} half-open windows (one zero-width, kept as "
        "the point-probe contract), 2 of them also track-filtered, output_end x1",
        f"  plan ranges  {len(PLAN_WINDOWS)} fixed output ranges: "
        + ", ".join(window(*pair) for pair in PLAN_WINDOWS)
        + f"; whole composition {window(*RANGE_WHOLE)} for {'/'.join(WHOLE_RANGE_SIZES)} only",
        f"  fingerprint  {window(*FINGERPRINT_RANGE)} x{REPEATS} per size, "
        f"scale {FINGERPRINT_SCALE}, preset {PREVIEW_H264_FAST.name!r}",
        "  exclusion    fixture construction is timed only to be reported beside the "
        "sections, never inside one",
    ]


# ------------------------------------------------------------------- sections


def probe_clip_ids(project: Project) -> tuple[list[str], list[str]]:
    """The five positional probe ids, plus ids no seeded fixture can contain."""
    total = len(project.clips)
    hits = [
        project.clips[min(total - 1, int(total * position))].id
        for position in CLIP_ID_POSITIONS
    ]
    return hits, list(MISSING_CLIP_IDS)


def section_ids(project: Project) -> list[Row]:
    """Stable-id lookups: every one of these walks ``project.clips`` today."""
    hits, misses = probe_clip_ids(project)
    middle = len(project.tracks) // 2
    track_ids = [project.tracks[0].id, project.tracks[middle].id, project.tracks[-1].id]
    rows: list[Row] = []

    def clip_hits() -> str:
        found = sum(1 for clip_id in hits if project.clip(clip_id) is not None)
        return f"{len(hits)} lookups, {found} found; the last id sits at the end of the tuple"

    rows.append(measure("Project.clip (hit)", len(hits), clip_hits))

    def clip_misses() -> str:
        found = sum(1 for clip_id in misses if project.clip(clip_id) is not None)
        return f"{len(misses)} lookups, {found} found: a miss scans all {len(project.clips)}"

    rows.append(measure("Project.clip (miss)", len(misses), clip_misses))

    def tracks() -> str:
        wanted = [*track_ids, "v99"]
        found = sum(1 for track_id in wanted if project.track(track_id) is not None)
        return f"{len(wanted)} lookups, {found} found, tracks {len(project.tracks)}"

    rows.append(measure("Project.track", len(track_ids) + 1, tracks))

    def sources() -> str:
        wanted = [(source.asset_id, source.stream_index) for source in project.sources]
        wanted.append(("filmZ", 0))
        found = sum(1 for pair in wanted if project.source(*pair) is not None)
        return f"{len(wanted)} lookups, {found} found, catalogue {len(project.sources)}"

    rows.append(measure("Project.source", len(project.sources) + 1, sources))

    def clips_on_track() -> str:
        counts = [len(project.clips_on_track(track_id)) for track_id in track_ids]
        counts.append(len(project.clips_on_track("v99")))
        return (
            f"{len(counts)} lookups, clips per track {counts}: "
            "a full scan and a sort each time"
        )

    rows.append(measure("Project.clips_on_track", len(track_ids) + 1, clips_on_track))

    def linked() -> str:
        sizes = [len(project.linked_clips(clip_id)) for clip_id in (hits[0], hits[-1])]
        return f"{len(sizes)} lookups, group sizes {sizes}: these clips have no link group"

    rows.append(measure("Project.linked_clips", 2, linked))
    return rows


def section_queries(project: Project) -> list[Row]:
    """Timeline point and range queries over the whole composition."""

    def video_points() -> str:
        hits = sum(1 for time_ in PROBE_TIMES if project.video_clip_at(time_) is not None)
        return (
            f"{len(PROBE_TIMES)} probes, {hits} winners; each probe walks every clip of "
            "every enabled video track"
        )

    rows = [measure("Project.video_clip_at", len(PROBE_TIMES), video_points)]

    def audio_points() -> str:
        counts = [len(project.audio_clips_at(time_)) for time_ in PROBE_TIMES]
        return f"{len(counts)} probes, clips per probe {counts}; plus a track lookup per clip"

    rows.append(measure("Project.audio_clips_at", len(PROBE_TIMES), audio_points))

    def ranges() -> str:
        counts = [len(project.clips_in_interval(start, end)) for start, end in RANGE_WINDOWS]
        return f"{len(counts)} windows, clips per window {counts}"

    rows.append(measure("Project.clips_in_interval", len(RANGE_WINDOWS), ranges))

    def filtered_ranges() -> str:
        track_id = project.tracks[0].id
        counts = [
            len(project.clips_in_interval(start, end, track_id=track_id))
            for start, end in RANGE_WINDOWS[:2]
        ]
        return f"2 windows on {track_id}, clips per window {counts}"

    rows.append(measure("clips_in_interval(track)", 2, filtered_ranges))

    def end() -> str:
        return f"output_end {project.output_end()}: a max over {len(project.clips)} clips"

    rows.append(measure("Project.output_end", 1, end))
    return rows


def plan_work(project: Project, start: F, end: F) -> Callable[[], str]:
    """One timed ``build_plan`` and the counts it produced."""

    def work() -> str:
        plan = build_plan(project, start, end, PLAN_SCALE)
        return (
            f"frames {plan.total_frames}, samples {plan.total_samples}, "
            f"video items {len(plan.video_items)}, audio items {len(plan.audio_items)}, "
            f"warnings {len(plan.warnings)}"
        )

    return work


def section_plan(project: Project) -> list[Row]:
    """``build_plan`` for the fixed ranges, plus the whole composition at 1k."""
    ranges = list(PLAN_WINDOWS)
    if len(project.clips) in {SIZES[size] for size in WHOLE_RANGE_SIZES}:
        ranges.append(RANGE_WHOLE)
    return [
        measure(
            f"build_plan {window(start, end)}",
            len(project.clips),
            plan_work(project, start, end),
        )
        for start, end in ranges
    ]


def warning_work(items: tuple[object, ...]) -> Callable[[], str]:
    """One timed ``_peak_level`` over already-planned items and its answer."""

    def work() -> str:
        peak = _peak_level(items)
        return f"{len(items)} audio items, peak level {peak} (>1 is what emits the warning)"

    return work


def section_audio_warnings(project: Project) -> list[Row]:
    """The overlap warning evaluator alone, over items planned outside the timing.

    ``build_plan`` calls :func:`render.plan._peak_level` and turns a result above
    1 into the mix warning, so pricing that function is the only way to separate
    the warning's cost from the plan's. It is not public API, and nothing here
    reimplements it.

    The evaluator rescans every item at every level-change point, so its real
    comparison count is items x change-points. Change-points are not visible
    from outside the function, so the item count is what ``ops=`` can honestly
    state; these fixtures have no fades, so each item contributes two of them.
    """
    ranges = list(PLAN_WINDOWS)
    if len(project.clips) in {SIZES[size] for size in WHOLE_RANGE_SIZES}:
        ranges.append(RANGE_WHOLE)
    rows: list[Row] = []
    for start, end in ranges:
        items = build_plan(project, start, end, PLAN_SCALE).audio_items  # not timed here
        repeats = 1 if (start, end) == RANGE_WHOLE else REPEATS
        label = f"_peak_level {window(start, end)}"
        if repeats == 1:
            label += " (1k only)"
        rows.append(measure(label, len(items), warning_work(items), repeats=repeats))
    return rows


def section_fingerprint(project: Project, asset_paths: dict[str, Path]) -> list[Row]:
    """The cache key the preview path recomputes after every edit."""
    start, end = FINGERPRINT_RANGE
    ops = len(project.clips) + len(project.tracks) + len(project.sources) + len(asset_paths)

    def work() -> str:
        key = render_fingerprint(
            project, asset_paths, start, end, FINGERPRINT_SCALE, PREVIEW_H264_FAST
        )
        return (
            f"key {key} from {ops} formatted parts ({len(project.clips)} clips, "
            f"{len(project.tracks)} tracks, {len(project.sources)} streams, "
            f"{len(asset_paths)} asset identities)"
        )

    return [measure(f"render_fingerprint {window(start, end)}", ops, work)]


def fingerprint_inputs(directory: Path) -> dict[str, Path]:
    """Small stable stand-ins for resolved media, with a known stat identity."""
    paths: dict[str, Path] = {}
    for asset_id, name in FINGERPRINT_FILES:
        path = directory / name
        path.write_bytes(FINGERPRINT_CONTENT)
        os.utime(path, ns=(FINGERPRINT_MTIME_NS, FINGERPRINT_MTIME_NS))
        paths[asset_id] = path
    return paths


def identity_lines(asset_paths: dict[str, Path]) -> list[str]:
    lines: list[str] = []
    for asset_id, path in sorted(asset_paths.items()):
        stat = path.stat()
        lines.append(
            f"  {asset_id}: {path.name} {stat.st_size} bytes, mtime_ns {stat.st_mtime_ns} "
            "(fixed, so the fingerprint keys below repeat run to run)"
        )
    return lines


#: the loops these measurements sit on, read from the called code
HOT_PATHS = (
    "  Project.clip/track/source/clips_in_interval/output_end: one scan of project.clips "
    "per call",
    "  Project.clips_on_track: a full scan plus a sort per call; Project.linked_clips: a "
    "scan per link group",
    "  Project.audio_clips_at: clips x a Project.track scan per probe; Project.video_clip_at: "
    "clips x enabled video tracks per probe",
    "  render.plan._plan_video: one video_clip_at per picture-boundary window, so a range "
    "costs boundary windows x clips",
    "  render.plan._plan_audio: clips x a track lookup per call, then per-item sample maths",
    "  render.plan._peak_level: every audio item rescanned at every level-change point "
    "(items x points)",
    "  render.cache.render_fingerprint: one formatted part per clip, track, stream and "
    "asset, then one sha256 over the whole string",
)


def hot_path_lines(results: dict[str, list[Row]]) -> list[str]:
    """The measured growth of each named workload, and where in the code it is."""
    lines = ["measured growth (from the medians above; no thresholds, no verdict):"]
    smallest = SIZES["1k"]
    for size in SIZES:
        if size == "1k":
            continue
        factor = SIZES[size] / smallest
        for first in results.get("1k", []):
            later = next((row for row in results.get(size, []) if row.name == first.name), None)
            if later is None or first.median <= 0:
                continue
            lines.append(
                f"  {first.name:<34} 1k {duration(first.median)} -> {size} "
                f"{duration(later.median)} = {later.median / first.median:5.1f}x "
                f"for {factor:4.1f}x clips"
            )
    lines.append("where that work happens (read from the called code, not inferred):")
    lines.extend(HOT_PATHS)
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "TASK_24 seeded scaling fixtures + TASK_24-core core/render-plan baseline "
            "(measurement only: no thresholds and no product change)"
        )
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument(
        "--section",
        default="all",
        choices=[*SECTIONS, "all"],
        help=(
            "which timed section to run; 'all' (the default) runs the four. Fingerprinting "
            "and the memory readings are separate measurements and always run."
        ),
    )
    args = parser.parse_args(argv)
    selected = SECTIONS if args.section == "all" else (args.section,)

    print("scaling baseline (TASK_24-core): per-size measured values, no pass/fail")
    for line in environment_lines(args.seed, args.section):
        print(line)
    for line in workload_lines():
        print(line)

    with tempfile.TemporaryDirectory(prefix="video-editor-scaling-") as temporary:
        asset_paths = fingerprint_inputs(Path(temporary))
        print("fingerprint inputs (small temporary files, never decoded):")
        for line in identity_lines(asset_paths):
            print(line)

        results: dict[str, list[Row]] = {}
        for size in SIZES:
            gc.collect()
            started = time.perf_counter()
            project = build_project(size, args.seed)
            built = time.perf_counter() - started
            after_build = memory_reading()
            print(
                f"\n== {size}: {len(project.clips)} clips on {len(project.tracks)} tracks, "
                f"{len(project.sources)} catalogue streams, "
                f"output end {project.output_end()} s, seed {args.seed}"
            )
            print(
                f"  fixture build {duration(built)} - excluded from every timed section; "
                f"first clip {project.clips[0].id}, last {project.clips[-1].id}"
            )
            if after_build is not None:
                print(
                    f"  memory (whole process, not a section): RSS {after_build[0]:.1f} MiB "
                    f"after the fixture, process peak so far {after_build[1]:.1f} MiB"
                )

            rows: list[Row] = []
            if "ids" in selected:
                rows += section_ids(project)
            if "queries" in selected:
                rows += section_queries(project)
            if "plan" in selected:
                rows += section_plan(project)
            if "audio-warnings" in selected:
                rows += section_audio_warnings(project)
            rows += section_fingerprint(project, asset_paths)
            for row in rows:
                print(row_line(row))
            results[size] = rows

            project = None  # let this size go before the next one is built
            gc.collect()
            after_sections = memory_reading()
            if after_sections is not None:
                print(
                    f"  memory (whole process, not a section): RSS {after_sections[0]:.1f} MiB "
                    f"after the {size} sections and a gc, "
                    f"process peak so far {after_sections[1]:.1f} MiB"
                )

        print()
        for line in hot_path_lines(results):
            print(line)
        peak = memory_reading()
        if peak is not None:
            print(
                f"\nprocess peak memory for the whole run: VmHWM {peak[1]:.1f} MiB, "
                f"current RSS {peak[0]:.1f} MiB (the three fixtures were built one at a "
                "time and released; this peak belongs to the process, not to a section)"
            )
        else:  # pragma: no cover - /proc is there on Linux
            print("\nprocess peak memory: unavailable on this platform")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
