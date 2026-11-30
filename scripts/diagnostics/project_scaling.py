#!/usr/bin/env python3
"""Seeded scaling fixtures plus the core, render-plan and Qt baselines
(TASK_24, TASK_24-core, TASK_24a).

Importable builder for the 1k/5k/10k-clip projects that the later scaling
tasks (TASK_24-core onward) measure. Generation is deliberately *not* done by
applying edit commands: constructing ten thousand AddClipCommands is a
quadratic workload of its own, and generation/validation is never the timed
part of those baselines. Valid immutable records are built directly here.
Importing this module pulls in no Qt and starts no subprocess; the Qt leg is
entered only by ``--ui``, and nothing in ``src/`` is instrumented by it.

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

``--ui`` runs a different leg on the same fixtures: offscreen Qt paint, one
still-frame decode and one short preview render per size, over generated
synthetic media. It is documented in the ``Qt leg`` section below and reported
separately, because its numbers are window/decoder numbers, not core numbers.

    PYTHONPATH=src QT_QPA_PLATFORM=offscreen \\
        python scripts/diagnostics/project_scaling.py --ui > scaling-ui.log
"""

from __future__ import annotations

import argparse
import gc
import os
import platform
import random
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction as F
from pathlib import Path

import video_editor
from video_editor.core.model import Clip, Project, StreamSource, Track, TrackKind
from video_editor.media.assets import Asset
from video_editor.media.ffprobe import probe_file
from video_editor.project.document import EditorDocument
from video_editor.render.cache import render_fingerprint
from video_editor.render.exporter import probe_duration
from video_editor.render.graph import PREVIEW_H264_FAST
from video_editor.render.plan import _peak_level, build_plan
from video_editor.ui.format import format_time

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


def environment_lines(seed: int, section: str, ui: bool = False) -> list[str]:
    """What the numbers were produced on - part of the report, not a guess.

    ``ui`` marks the TASK_24a leg, where FFmpeg really is invoked: the line about
    media tools has to say what this run does, so it is swapped, and the repeat
    count is the paint stage's own rather than the core sections'.
    """
    cpu = "unknown"
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    except OSError:  # pragma: no cover - /proc is there on Linux
        pass
    tools = ("media tools   ffmpeg/ffprobe are invoked for real by the still decode and "
             "the preview render (see the versions below)" if ui else
             "media tools   none invoked: this baseline probes, plans and fingerprints only")
    repeats = (f"repeats       {UI_PAINT_REPEATS} per paint stage; the still and the "
               "preview are one request each" if ui else
               f"repeats       {REPEATS} per workload; the median is shown, best and "
               "worst beside it")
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
        tools,
        repeats,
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


# ----------------------------------------------------------------------- Qt leg
#
# TASK_24a measures the same fixtures inside a real ``MainWindow`` on the
# offscreen Qt platform. Three costs are kept apart, because a user feels them
# separately:
#
# ``enqueue``
#     what the GUI thread spends to *ask* for the work: ``Timeline.set_view`` for
#     a repaint, the playhead move for a still frame, the viewer's render button
#     for a preview. The paint rows show that no painting happened inside those
#     timed calls (the observer's count does not move).
# ``actual``
#     the work itself: the timeline's own paint execution, seen as a real
#     ``QEvent::Paint`` delivered to the visible viewport, and separately as a
#     synchronous ``viewport().grab()`` repaint; for a still or a preview, the
#     real FFmpeg child that ran for it, read out of ``/proc``.
# ``completion``
#     request until the answer is delivered back on the GUI thread. It is only
#     counted when that answer is real: a decoded picture for the clip the plan
#     named, and a rendered preview file whose length ffprobe agrees with. A
#     request that was never executed, an answer served from a cache and a job
#     that produced no media are each reported as *not* observed.
#
# As in the core sections no timing is called good or bad. What this leg does
# check is that the measured job ran at all, since a number for work that never
# happened would be worthless. Nothing in ``src/`` is instrumented: the
# observation devices are one ``QObject`` event filter on the timeline viewport
# and a sampler of the desktop checks' ``/proc`` child listing.

#: where the desktop-check driver, report and child sampler live
DESKTOP_CHECKS = Path(__file__).resolve().parents[1] / "desktop_checks"

#: one fixed viewport and one fixed probe per size, identical at every size
UI_VIEW_OFFSET = F(3600)
UI_VIEW_PPS = F(40)
UI_STILL_TIME = F(3600)
UI_PREVIEW_RANGE = (F(3600), F(3615))
UI_PREVIEW_SCALE_TEXT = "1:2"

#: repaints sampled per paint stage; still and preview are one request each
UI_PAINT_REPEATS = 5

#: waits that bound a failure rather than a measurement
UI_PAINT_WAIT_S = 20.0
UI_STILL_WAIT_S = 300.0
UI_PREVIEW_WAIT_S = 900.0
UI_SETTLE_WAIT_S = 300.0

#: the seeded fixture addresses source times up to ``CATALOGUE_END`` (9000 s), so
#: the synthetic editions that back it are longer still: a still or a preview then
#: decodes real frames at the address the project names, which is what makes
#: "the job really completed" observable rather than assumed.
UI_BASE_SECONDS = 60
UI_EDITION_LOOPS = 151  # 151 x 60 s = 9060 s, one minute past CATALOGUE_END
UI_PICTURE = "1280x720"
UI_SAMPLE_RATE = 48_000


@dataclass(frozen=True)
class UiEdition:
    """How to build one synthetic edition, and what the fixture claims about it."""

    asset_id: str
    name: str
    frame_rate: str
    gop: int
    tone_hz: int
    #: ``-output_ts_offset``: the container offset the catalogue's origin implies
    container_offset: str


#: the two editions of ``source_catalogue()`` as files: filmA at 25 fps from zero,
#: filmB at 24000/1001 carrying a half-second container offset, like an edition
#: whose stream starts late. ``ui_media_checks`` compares what ffprobe says about
#: each file against what the seeded fixture claims about it.
UI_EDITIONS = (
    UiEdition("filmA", "filmA_edition.mkv", "25", 25, 440, "0"),
    UiEdition("filmB", "filmB_edition.mkv", "24000/1001", 24, 660, "0.5"),
)

#: the loops this leg sits on, read from the called code
UI_HOT_PATHS = (
    "  Timeline.set_view -> ClipDecorations.request: one scan of project.clips per view "
    "change, which is what the enqueue row measures (its growth is clip-linear)",
    "  Timeline._paint_track_row: project.clips is scanned once per track row, so one "
    "paint costs tracks x clips rect tests however small the viewport is; the measured "
    "paint row grows far less than those tests do, so at these sizes a paint is spent on "
    "drawing what is on screen, not on rejecting what is not",
    "  MainWindow._request_still: _missing_asset_names scans every clip per request (one "
    "file stat per asset), then one bounded FFmpeg picture decode on a worker",
    "  prepare_preview: render_fingerprint formats one part per clip, then the range's "
    "plan is built, both on the GUI thread before the hand-off; the render itself runs "
    "on a worker",
    "  ClipDecorations: one thumbnail/waveform child per visible clip, bounded by the "
    "decoration budgets, settled before every paint row here",
)


def _run_ffmpeg(args: list[str], destination: Path, timeout: float = 900.0) -> None:
    """One ffmpeg call writing to *destination*; a non-zero exit says so, quoting it."""
    proc = subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args, str(destination)],
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffmpeg exited {proc.returncode} for {destination.name}: "
            f"{proc.stderr.decode(errors='replace').strip()[-300:]}"
        )


def make_ui_media(directory: Path) -> list[tuple[UiEdition, Path, bool]]:
    """Generate - or reuse - the two long editions: ``(edition, path, generated)``.

    A 60-second testsrc/sine clip is encoded once and then loop-copied, so the
    long files are ordinary containers of real H.264 and FLAC frames at the rates
    the fixture claims, at a fraction of the encode time a single 2.5-hour pass
    would cost. A file that is already there is used as it stands, and its size
    and mtime are re-read, so a re-run measures the same media.
    """
    directory.mkdir(parents=True, exist_ok=True)
    built: list[tuple[UiEdition, Path, bool]] = []
    for edition in UI_EDITIONS:
        path = directory / edition.name
        if path.is_file():
            built.append((edition, path, False))
            continue
        base = directory / f"{edition.asset_id}_base.mkv"
        _run_ffmpeg(
            [
                "-f", "lavfi", "-i",
                f"testsrc=size={UI_PICTURE}:rate={edition.frame_rate}"
                f":duration={UI_BASE_SECONDS}",
                "-f", "lavfi", "-t", str(UI_BASE_SECONDS), "-i",
                f"sine=frequency={edition.tone_hz}:duration={UI_BASE_SECONDS}"
                f":sample_rate={UI_SAMPLE_RATE}",
                "-map", "0:v", "-map", "1:a", "-ac", "2",
                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "fastdecode",
                "-crf", "32", "-pix_fmt", "yuv420p", "-g", str(edition.gop),
                "-c:a", "flac",
            ],
            base,
        )
        _run_ffmpeg(
            [
                "-stream_loop", str(UI_EDITION_LOOPS - 1), "-i", str(base),
                "-c", "copy", "-output_ts_offset", edition.container_offset,
            ],
            path,
        )
        base.unlink()
        built.append((edition, path, True))
    return built


def ui_scratch() -> tuple[Path, Path]:
    """Scratch area for this leg, with the preview cache kept inside it.

    The application writes real rendered files into its preview directory, so a
    location outside this run's scratch area is refused rather than written into
    (the same guard ``scripts/desktop_checks/export_check.py`` sets). The two
    variables are set before ``driver`` is imported, which reads the first at
    import time, and before the window is built, which reads the second.
    """
    root = Path(os.environ.get("VIDEO_EDITOR_SCALING_DIR")
                or Path(tempfile.gettempdir()) / "video_editor_scaling_ui")
    root.mkdir(parents=True, exist_ok=True)
    previews = Path(os.environ.get("VIDEO_EDITOR_PREVIEW_DIR") or root / "previews")
    os.environ.setdefault("VIDEO_EDITOR_CHECK_DIR", str(root / "check"))
    os.environ["VIDEO_EDITOR_PREVIEW_DIR"] = str(previews)
    resolved_root, resolved_previews = root.resolve(), previews.resolve()
    if resolved_previews != resolved_root and resolved_root not in resolved_previews.parents:
        raise RuntimeError(
            f"refusing to run: VIDEO_EDITOR_PREVIEW_DIR={resolved_previews} is outside "
            f"the scratch area {resolved_root}"
        )
    return root, previews


def ui_media_lines(built: list[tuple[UiEdition, Path, bool]]) -> list[str]:
    """The media this leg decodes, named and sized, generated or reused."""
    lines = ["synthetic editions backing the seeded catalogue:"]
    for edition, path, generated in built:
        stat = path.stat()
        lines.append(
            f"  {edition.asset_id}: {path.name} {stat.st_size / 1_048_576:.1f} MiB, "
            f"mtime_ns {stat.st_mtime_ns}, testsrc {UI_PICTURE} at {edition.frame_rate} fps "
            f"with a {edition.tone_hz} Hz tone, GOP {edition.gop}, container offset "
            f"{edition.container_offset} s, "
            f"{'generated this run' if generated else 'reused from an earlier run'}"
        )
    return lines


def ui_media_checks(project_sources: tuple[StreamSource, ...],
                    paths: dict[str, Path]) -> list[tuple[bool, str]]:
    """Does each real file back what the seeded catalogue claims about its streams?

    The fixture is a set of records, so "the media really holds what the project
    says it holds" has to be established before a decode can count as decoding
    the composition. Every stream the fixture registers is compared with what
    ffprobe says about the file behind it, and the covered range is checked as
    ``file end >= claimed end``: the claims may be conservative, never bolder
    than the file.
    """
    checks: list[tuple[bool, str]] = []
    metadata: dict[str, object] = {}
    for edition in UI_EDITIONS:
        path = paths[edition.asset_id]
        result = probe_file(path)
        checks.append((
            result.ok,
            f"{edition.asset_id} ({path.name}): ffprobe read it"
            + ("" if result.ok else f" - {result.error}"),
        ))
        if result.ok:
            metadata[edition.asset_id] = result.metadata
            offset = F(edition.container_offset)
            container = result.metadata.container_start
            checks.append((
                container == offset,
                f"{edition.asset_id}: the container starts at {container} s, exactly what the "
                f"record claims{' - an edition with an offset really has one' if offset else ''}",
            ))
    for source in project_sources:
        meta = metadata.get(source.asset_id)
        if meta is None:  # pragma: no cover - the probe check above already failed
            checks.append((False, f"{source.asset_id} stream {source.stream_index}: "
                                  "no probe to compare the record with"))
            continue
        stream = meta.stream(source.stream_index)
        if stream is None:
            checks.append((False, f"{source.asset_id} stream {source.stream_index}: "
                                  "the file holds no such stream"))
            continue
        wanted = "video" if source.kind is TrackKind.VIDEO else "audio"
        problems: list[str] = []
        if stream.kind.value != wanted:
            problems.append(f"it is {stream.kind.value}")
        if stream.origin != source.origin:
            problems.append(f"origin {stream.origin}, not the claimed {source.origin}")
        if stream.end_time is None or stream.end_time < source.end:
            problems.append(f"end {stream.end_time} does not reach the claimed {source.end}")
        if source.frame_rate is not None and stream.frame_rate != source.frame_rate:
            problems.append(f"frame rate {stream.frame_rate}, not {source.frame_rate}")
        if source.sample_rate is not None and stream.sample_rate != source.sample_rate:
            problems.append(f"sample rate {stream.sample_rate}, not {source.sample_rate}")
        if (source.channel_layout is not None
                and stream.channel_layout != source.channel_layout):
            problems.append(
                f"channel layout {stream.channel_layout}, not {source.channel_layout}")
        if (source.width is not None
                and (stream.width, stream.height) != (source.width, source.height)):
            problems.append(
                f"picture {stream.width}x{stream.height}, not "
                f"{source.width}x{source.height}")
        checks.append((
            not problems,
            f"{source.asset_id} stream {source.stream_index} ({wanted}) really backs the "
            f"record [{source.origin}..{source.end}): the file says "
            f"[{stream.origin}..{stream.end_time}]"
            + ("" if not problems else " - " + "; ".join(problems)),
        ))
    return checks


def ui_assets(paths: dict[str, Path]) -> tuple[Asset, ...]:
    """Catalogue records for the real files, keyed by the fixture's own asset ids.

    This is the shape a saved project comes back in: an asset record whose
    recorded size and mtime are what the file says now, so the window's
    availability check finds it online and resolves the project's clips to it.
    """
    records = []
    for asset_id, path in paths.items():
        stat = path.stat()
        records.append(Asset(id=asset_id, path=path, size_bytes=stat.st_size,
                             mtime_ns=stat.st_mtime_ns, metadata=None))
    return tuple(records)


def sample_row(name: str, ops: int, samples: list[float], detail: str) -> Row:
    """One :class:`Row` from explicit timing samples, in the core report's form."""
    return Row(
        name=name,
        median=statistics.median(samples),
        best=min(samples),
        worst=max(samples),
        repeats=len(samples),
        ops=ops,
        detail=detail,
    )


class ChildLog:
    """The distinct child processes seen while a job runs, from ``/proc``.

    ``sample`` is the desktop checks' own listing. "A real FFmpeg child ran for
    this job" is then an observation: an unexecuted request, an answer taken from
    a cache, or a stubbed decoder cannot produce one.
    """

    def __init__(self, sample: Callable[[], list[str]]) -> None:
        self._sample = sample
        self.seen: list[str] = []

    def reset(self) -> None:
        self.seen.clear()

    def poll(self) -> None:
        for command in self._sample():
            if command not in self.seen:
                self.seen.append(command)

    def matching(self, *needles: str) -> list[str]:
        return [command for command in self.seen
                if all(needle in command for needle in needles)]


def _paint_observer():
    """A Qt event filter that counts real paint deliveries. Imported on this leg only.

    ``QEvent::Paint`` is what the widget itself painted, so the count separates a
    repaint that was asked for from one that actually ran, without changing or
    wrapping the timeline's own ``paintEvent``.
    """
    from PySide6.QtCore import QEvent, QObject

    class PaintObserver(QObject):
        def __init__(self) -> None:
            super().__init__()
            self.count = 0
            self.arrived_at: float | None = None

        def eventFilter(self, watched, event) -> bool:
            if event.type() == QEvent.Type.Paint:
                self.count += 1
                self.arrived_at = time.perf_counter()
            return False

    return PaintObserver()


def ui_settle(win, pump: Callable[[int], None], label: str) -> str:
    """Let the window's own background work finish, and say what it was.

    Thumbnails and waveforms are decoded for the clips that are visible, and a
    freshly installed document also asks for the still under its playhead. Those
    jobs are real work and are left to finish before a paint or a probe is timed;
    the returned line states what was running, so nobody reads a settled paint
    number as the cost of a decode, or the other way round.
    """
    deadline = time.monotonic() + UI_SETTLE_WAIT_S
    peak_pending = win.decorations.pending
    while time.monotonic() < deadline and win.decorations.pending:
        pump(50)
        peak_pending = max(peak_pending, win.decorations.pending)
    still_idle = win.still_controller.wait_idle(int(UI_SETTLE_WAIT_S * 1000))
    return (
        f"{label}: decoration jobs peaked at {peak_pending} pending, "
        f"{win.decorations.cached_bytes} bytes of strips/envelopes cached, still worker "
        f"idle after waiting: {still_idle}, {len(win.preview_cache.entries())} preview "
        "file(s) in this window's cache"
    )


def ui_paint_rows(win, project: Project, observer, process: Callable[[], None],
                  report) -> list[Row]:
    """One fixed viewport, painted: enqueue, paint execution, delivered repaint."""
    timeline = win.timeline
    viewport = timeline.viewport()
    scans = len(project.tracks) * len(project.clips)
    start, end = timeline.view_range()
    in_view = sum(1 for clip in project.clips
                  if clip.output_start < end and start < clip.output_end)
    where = (f"view [{start}..{end}) at {UI_VIEW_PPS} px/s over "
             f"{viewport.width()}x{viewport.height()} px, {in_view} clips meet it, "
             f"{scans} track x clip tests per paint")

    enqueue: list[float] = []
    queue_wait: list[float] = []
    execution: list[float] = []
    delivered: list[float] = []
    paints_in_enqueue = 0
    for _ in range(UI_PAINT_REPEATS):
        before = observer.count
        began = time.perf_counter()
        timeline.set_view(UI_VIEW_OFFSET, UI_VIEW_PPS)
        enqueue.append(time.perf_counter() - began)
        paints_in_enqueue += observer.count - before
        seen = observer.count
        requested = time.perf_counter()
        viewport.update()
        deadline = time.monotonic() + UI_PAINT_WAIT_S
        while time.monotonic() < deadline and observer.count == seen:
            process()
        if observer.count == seen:
            break  # nothing was painted for that request: the rows below say so
        arrived = observer.arrived_at
        finished = time.perf_counter()
        queue_wait.append(arrived - requested)
        execution.append(finished - arrived)
        delivered.append(finished - requested)

    grab: list[float] = []
    paints_in_grab = 0
    for _ in range(UI_PAINT_REPEATS):
        before = observer.count
        began = time.perf_counter()
        viewport.grab()
        grab.append(time.perf_counter() - began)
        paints_in_grab += observer.count - before

    report.check("a repaint request really reached the timeline's paintEvent",
                 len(delivered) == UI_PAINT_REPEATS,
                 f"{len(delivered)} of {UI_PAINT_REPEATS} requests were answered by a "
                 f"paint event, {observer.count} paints counted in total")
    report.check("the timed enqueue performed no painting itself",
                 paints_in_enqueue == 0,
                 f"{paints_in_enqueue} paint events executed inside the timed "
                 "set_view calls")
    report.check("each synchronous grab() executed exactly one real paint",
                 paints_in_grab == UI_PAINT_REPEATS,
                 f"{paints_in_grab} paint events for {UI_PAINT_REPEATS} grab() calls")
    rows = [
        sample_row("set_view (enqueue only)", scans, enqueue, where),
        sample_row("request -> paint started", scans, queue_wait,
                   "queued repaint waiting for the event loop, "
                   f"{observer.count} paints seen by the filter"),
        sample_row("paint execution (delivered)", scans, execution,
                   "inside the delivered QEvent::Paint, " + where),
        sample_row("request -> paint delivered", scans, delivered,
                   "the whole repaint a user would wait for, " + where),
        sample_row("synchronous repaint grab()", scans, grab,
                   "viewport().grab(): a full paint into an image, " + where),
    ]
    return rows


def ui_still_rows(win, project: Project, children: ChildLog, pump: Callable[[int], None],
                  report) -> list[Row]:
    """The one still-frame probe, through the playhead path the user takes."""
    expected = project.video_clip_at(UI_STILL_TIME)
    report.check(
        f"the fixed still probe (output {UI_STILL_TIME} s) has a picture to decode",
        expected is not None,
        f"the winning clip there is {expected.id} of {expected.asset_id}, so answering this "
        "means really decoding it"
        if expected is not None else
        "no enabled video track covers that output time, so the still path would answer a "
        "truthful black frame without touching a decoder and nothing would be measured",
    )
    if expected is None:
        return []
    # The window is reused from size to size and the still cache is keyed by output
    # frame index alone. The product already drops those frames on a document swap
    # (_refresh_timeline -> _invalidate_stills), but clearing here keeps the rule
    # that this size's answer came from this size's decoder independent of the
    # window's own bookkeeping; the child-process check below proves it.
    win._stills.clear()
    answers: list[object] = []
    failures: list[str] = []
    win.still_controller.finished.connect(lambda _gen, frame: answers.append(frame))
    win.still_controller.failed.connect(lambda _gen, message: failures.append(message))
    children.reset()
    began = time.perf_counter()
    win.timeline.set_playhead(UI_STILL_TIME, from_user=True)
    enqueue = time.perf_counter() - began
    deadline = time.monotonic() + UI_STILL_WAIT_S
    while time.monotonic() < deadline and not answers and not failures:
        children.poll()
        pump(50)
    completion = time.perf_counter() - began
    decode_children = children.matching("-frames:v 1")
    if not answers:
        detail = (f"the request failed: {failures[0][:200]}" if failures
                  else f"nothing arrived within {UI_STILL_WAIT_S} s")
    else:
        detail = f"{len(decode_children)} FFmpeg picture child(ren) seen while it ran"
    report.check("the still request was answered by a decoded picture",
                 bool(answers) and not failures, detail)
    report.check("that picture came from a real FFmpeg decode of the media",
                 bool(decode_children),
                 decode_children[0][:200] if decode_children
                 else f"no -frames:v 1 child seen; children seen were {children.seen[:2]}")
    rows = [
        sample_row("still request (enqueue)", len(project.clips), [enqueue],
                   f"playhead move to {UI_STILL_TIME} s: availability scan over "
                   f"{len(project.clips)} clips plus the worker hand-off"),
    ]
    if answers:
        frame = answers[-1]
        shown = getattr(win.output_viewer, "_frame", None)
        report.check(
            "the decoded picture is the clip the plan named, and not a filler",
            (frame.clip_id == expected.id and frame.asset_id == expected.asset_id
             and not frame.black and len(frame.rgb) == frame.width * frame.height * 3),
            f"clip {frame.clip_id} of {frame.asset_id}, {frame.width}x{frame.height}, "
            f"{len(frame.rgb)} bytes, black={frame.black}; the winner at "
            f"{UI_STILL_TIME} s is {expected.id} of {expected.asset_id}")
        report.check("that picture was the one the composition viewer went on to show",
                     shown is frame, f"viewer holds {getattr(shown, 'clip_id', None)}")
        rows.append(sample_row("still decode -> delivered", 1, [completion],
                               f"clip {frame.clip_id} source {frame.source_pts} s, measured "
                               f"PTS {frame.decoded_source_pts} s, grid exact "
                               f"{frame.grid_exact}, {len(decode_children)} child(ren)"))
    return rows


def ui_preview_rows(win, children: ChildLog, pump: Callable[[int], None],
                    report) -> list[Row]:
    """The one short preview, through the viewer's own range fields and button."""
    start, end = UI_PREVIEW_RANGE
    viewer = win.output_viewer
    answers: list[object] = []
    failures: list[str] = []
    ticks: list[float] = []
    win.preview_controller.finished.connect(lambda _gen, result: answers.append(result))
    win.preview_controller.failed.connect(lambda _gen, message: failures.append(message))
    win.preview_controller.progress.connect(lambda _gen, value: ticks.append(value))
    viewer.range_start.setText(format_time(start))
    viewer.range_end.setText(format_time(end))
    viewer.scale_box.setCurrentIndex(viewer.scale_box.findText(UI_PREVIEW_SCALE_TEXT))
    pump(100)
    children.reset()
    began = time.perf_counter()
    viewer.render_button.click()
    enqueue = time.perf_counter() - began
    deadline = time.monotonic() + UI_PREVIEW_WAIT_S
    while time.monotonic() < deadline and not answers and not failures:
        children.poll()
        pump(100)
    completion = time.perf_counter() - began
    cache_root = str(win.preview_cache.root)
    ffmpeg_path = shutil.which("ffmpeg") or "ffmpeg"
    naming_cache = children.matching(cache_root)
    renders = [command for command in naming_cache if command.startswith(ffmpeg_path)]
    other_children = [command for command in naming_cache
                      if not command.startswith(ffmpeg_path)]
    reused = "reused from cache" in viewer.state.text()
    if not answers:
        if failures:
            detail = f"the request failed: {failures[0][:200]}"
        elif reused:
            detail = ("the viewer answered from the cache, so no render ran for this "
                      "request and nothing here is measured")
        else:
            detail = f"nothing arrived within {UI_PREVIEW_WAIT_S} s"
    else:
        detail = (f"{len(ticks)} progress line(s) and {len(renders)} FFmpeg child(ren) "
                  "writing into this window's preview cache")
    report.check("the preview request was answered by a finished render",
                 bool(answers) and not failures, detail)
    report.check("a real FFmpeg render wrote into this window's preview cache",
                 bool(renders),
                 f"{len(renders)} ffmpeg and {len(other_children)} other child(ren) named a "
                 f"file under {cache_root}: " + (renders[0][:200] if renders else "none"))
    rows = [
        sample_row("preview request (enqueue)", len(win.session.project.clips), [enqueue],
                   f"range {start}..{end} at {UI_PREVIEW_SCALE_TEXT}: fingerprint, "
                   "cache lookup and the render hand-off"),
    ]
    if answers:
        result = answers[-1]
        path = Path(result.path)
        ffprobe = shutil.which("ffprobe")
        produced = probe_duration(ffprobe, path) if ffprobe else None
        wanted = end - start
        report.check("the rendered preview file is the range that was asked for",
                     path.is_file() and path.stat().st_size > 0 and produced is not None
                     and abs(produced - wanted) < F(1, 4),
                     f"{path.name}, {path.stat().st_size // 1024} KiB, ffprobe says "
                     f"{float(produced):.3f} s for {float(wanted)} s asked, the render "
                     f"reported {result.produced_frames} picture frames and "
                     f"{result.produced_audio_samples} samples per channel")
        rows.append(sample_row("preview render -> delivered", 1, [completion],
                               f"{path.name}, {path.stat().st_size // 1024} KiB, "
                               f"{len(ticks)} progress line(s), {len(renders)} render "
                               f"child(ren), warnings {list(result.warnings)}"))
    return rows


def ui_environment_lines(seed: int, driver_module) -> list[str]:
    """What the Qt numbers were produced on, including the backend versions."""
    from PySide6.QtCore import __version__ as pyside_version

    from video_editor.diagnostics import check_media_tools

    return [
        f"platform       QT_QPA_PLATFORM={os.environ.get('QT_QPA_PLATFORM', '<unset>')}; "
        "the window is shown and its own paintEvent really runs, but there is no screen, "
        "compositor or vsync",
        f"qt             PySide6 {pyside_version}, desktop-check scratch "
        f"{driver_module.WORKDIR}",
        f"media tools    {check_media_tools().diagnostic()}",
        f"fixture        seed {seed}, sizes {'/'.join(SIZES)}, one view at "
        f"{UI_VIEW_OFFSET} s and {UI_VIEW_PPS} px/s, one still at {UI_STILL_TIME} s, one "
        f"preview {window(*UI_PREVIEW_RANGE)} at {UI_PREVIEW_SCALE_TEXT}",
        f"paint samples  {UI_PAINT_REPEATS} per stage; the still and the preview are one "
        "request each, so their rows carry n=1",
    ]


def ui_limits_lines() -> list[str]:
    """What this leg does not measure, stated instead of left to be assumed."""
    return [
        "what this leg is not:",
        "  it is the offscreen Qt platform: the window is shown and really painted, but "
        "there is no screen, no compositor and no vsync, and a grab() paints into an "
        "image rather than a window surface",
        "  the media is synthetic testsrc/sine at 1280x720, H.264 crf 32 with a 25-frame "
        "GOP and FLAC sound: real encoded frames that really decode, but not film-like "
        "motion, bitrate or GOP length, so a decode here is not a real film's decode",
        "  one viewport at one zoom, one still probe and one 15-second preview per size: "
        "these are single observations of fixed questions, not a distribution, and the "
        "seeded fixture has no link groups, fades, gain or muted/disabled tracks",
        "  decorations (thumbnails, waveforms) are allowed to finish before the paint "
        "rows, so those rows are a settled view, not a scrubbing view; the settle line "
        "says how much background work that was",
        "  one run of each size in one process, sizes measured in order 1k, 5k, 10k, and "
        "no number here is compared against a threshold",
    ]


def run_ui(seed: int) -> int:
    """The TASK_24a leg: paint, still and preview latency for the seeded fixtures."""
    # The scratch area and the preview directory are chosen before driver is imported:
    # driver reads VIDEO_EDITOR_CHECK_DIR at import time and the window reads
    # VIDEO_EDITOR_PREVIEW_DIR when it builds its preview cache. driver, Report and the
    # /proc child sampler come from the desktop checks, and are imported here because
    # this is the only leg of this script that needs Qt or a subprocess.
    root, previews = ui_scratch()
    sys.path.insert(0, str(DESKTOP_CHECKS))
    import driver as G
    from editions import Report
    from long_project import child_commands

    media = root / "media"
    print("scaling baseline (TASK_24a, --ui): per-size measured values, and no time is "
          "called good or bad")
    for line in environment_lines(seed, "ui", ui=True):
        print(line)
    built = make_ui_media(media)
    for line in ui_media_lines(built):
        print(line)

    report = Report()
    paths = {edition.asset_id: path for edition, path, _generated in built}
    print("\nthe media really backs the seeded catalogue (ffprobe against the records):")
    for ok, text in ui_media_checks(source_catalogue(), paths):
        report.check(text, ok)
    for line in ui_environment_lines(seed, G):
        print(line)

    win = G.window()
    observer = _paint_observer()
    win.timeline.viewport().installEventFilter(observer)
    children = ChildLog(child_commands)
    print(f"\nwindow {win.width()}x{win.height()}, timeline viewport "
          f"{win.timeline.viewport().width()}x{win.timeline.viewport().height()} px, "
          f"preview cache {previews}")

    results: dict[str, list[Row]] = {}
    for size in SIZES:
        gc.collect()
        project = build_project(size, seed)
        began = time.perf_counter()
        win.install_document(EditorDocument(project=project, assets=ui_assets(paths)))
        install = time.perf_counter() - began
        G.pump(300)
        G.output_mode()  # the composition viewer: the mode that asks for stills
        G.pump(200)
        print(f"\n== {size}: {len(project.clips)} clips on {len(project.tracks)} tracks, "
              f"{len(project.sources)} catalogue streams, output end "
              f"{project.output_end()} s, seed {seed}")
        print(f"  document install {duration(install)} - the synchronous part only, the "
              "route Open uses; its background work is settled below, not timed here")
        print(f"  {ui_settle(win, G.pump, f'{size} after the install')}")
        win.timeline.set_view(UI_VIEW_OFFSET, UI_VIEW_PPS)
        G.pump(200)
        print(f"  {ui_settle(win, G.pump, f'{size} at the fixed view')}")
        after_install = memory_reading()
        if after_install is not None:
            print(f"  memory (whole process, not a row): RSS {after_install[0]:.1f} MiB "
                  f"after the install, process peak so far {after_install[1]:.1f} MiB")

        rows = ui_paint_rows(win, project, observer, G.app().processEvents, report)
        print(f"  {ui_settle(win, G.pump, f'{size} after the paint rows')}")
        rows += ui_still_rows(win, project, children, G.pump, report)
        rows += ui_preview_rows(win, children, G.pump, report)
        for row in rows:
            print(row_line(row))
        results[size] = rows

        after_leg = memory_reading()
        if after_leg is not None:
            print(f"  memory (whole process, not a row): RSS {after_leg[0]:.1f} MiB "
                  f"after the {size} leg, process peak so far {after_leg[1]:.1f} MiB")

    print()
    for line in ui_growth_lines(results):
        print(line)
    print()
    for line in ui_limits_lines():
        print(line)
    peak = memory_reading()
    if peak is not None:
        print(f"\nprocess peak memory for the whole Qt run: VmHWM {peak[1]:.1f} MiB, current "
              f"RSS {peak[0]:.1f} MiB (one fixture at a time in one window; this peak "
              "belongs to the process, not to a row)")
    closed = G.close_window()
    report.check("the window shut down with its background owners stopped", closed)
    from video_editor.ui.decorations import shutdown_all

    shutdown_all()
    print(f"\n{'NOT OBSERVED' if report.failures else 'COMPLETE'}: "
          f"{report.failures} completion evidence check(s) did not hold")
    return 1 if report.failures else 0


def ui_growth_lines(results: dict[str, list[Row]]) -> list[str]:
    """The measured growth of each Qt row, in the core report's form."""
    lines = ["measured growth 1k -> 5k -> 10k (from the medians above; no thresholds, "
             "no verdict):"]
    for first in results.get("1k", []):
        line = f"  {first.name:<34} 1k {duration(first.median)}"
        for size in ("5k", "10k"):
            later = next((row for row in results.get(size, []) if row.name == first.name),
                         None)
            if later is None:
                continue
            factor = later.median / first.median if first.median > 0 else 0.0
            line += f" -> {size} {duration(later.median)} = {factor:5.1f}x"
        lines.append(line)
    lines.append("where that work happens (read from the called code, not inferred):")
    lines.extend(UI_HOT_PATHS)
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "TASK_24 seeded scaling fixtures + TASK_24-core core/render-plan baseline + "
            "TASK_24a Qt paint/still/preview baseline (measurement only: no thresholds and "
            "no product change)"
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
    parser.add_argument(
        "--ui",
        action="store_true",
        help=(
            "run the TASK_24a Qt leg instead of the core sections: offscreen window paint, "
            "one still-frame decode and one short preview per size, on generated synthetic "
            "media. Fingerprinting, memory and the environment header are reported here too."
        ),
    )
    args = parser.parse_args(argv)
    if args.ui:
        if args.section != "all":
            parser.error("--ui runs the Qt leg; --section names a core section")
        return run_ui(args.seed)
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
