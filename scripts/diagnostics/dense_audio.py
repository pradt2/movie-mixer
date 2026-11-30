#!/usr/bin/env python3
"""TASK_24b — dense audio graph baseline: many short clips, gaps, dense overlap.

One seeded fixture, one report, no thresholds and no product change. The question
this prices is the audio side of a render: how many FFmpeg inputs and filter-graph
branches a dense mix needs, how long the resulting command line is, and what one
real short render of it costs in time and memory. Nothing here encodes a two-hour
film: the fixture is a short composition, so both the whole-composition plan and a
real bounded render are affordable measurements.

The fixture
-----------
* ``AUDIO_TRACKS`` audio tracks with ``CLIPS_PER_TRACK`` clips each: 132 clips, all
  short (about 0.7-1.3 s of output here), over ``COMPOSITION_END`` seconds;
* positive gaps inside every track (a clip takes 55-95 % of its slot) and overlap
  only across tracks, with a seeded per-track phase offset so clip boundaries
  interleave instead of lining up; every track still closes at
  ``COMPOSITION_END`` exactly, so ``output_end`` is a fixed rational;
* two shared generated editions named as the scaling catalogue names them (``filmA``
  from zero, ``filmB`` carrying a 0.5 s container offset, like an edition whose
  stream starts late), and the same mixed rational rates as
  ``project_scaling.RATES``, so a chained ``atempo`` stage is part of the workload
  rather than an absent path;
* the catalogue records are read from ``ffprobe`` for the files that were actually
  generated, so the bounds the planner validates against are the media's own and no
  clip can be built past a real stream end;
* every random choice comes from ``random.Random(seed)`` and ids are positional, so
  the same seed rebuilds an equal project.

There is no video track on purpose: with no picture items the graph's picture side is
its single black ``color`` source, so what is priced is the audio graph and its mix,
not a picture decode. The sound fixtures are distinguishable on purpose (440 Hz
against 660 Hz), as every media fixture in this project is.

What is measured
----------------
plan/graph rows - ``render.plan.build_plan`` and ``render.graph.build_job`` called
directly on production records, n=REPEATS medians, with the counts of the graph that
call produced: distinct ``-i`` inputs, ``;``-separated filter chains (the graph's
branches), the ``amix`` fan-in, how many chains exist only to place a contribution in
time or pad it out, the graph text in bytes and the whole argv in bytes (every
argument plus its NUL, i.e. the block ``execve`` is handed).

render rows - the exporter's own ``render()`` for one bounded window (n=3) and for the
whole composition (n=1): wall clock from request to published file, the chunks the
exporter chose, the sample and frame counts of the produced file as the product itself
measured them, and, when the concurrent ``/proc`` sampler happens to be looking while
one runs, the command line of a live ``-filter_complex`` child. Both ranges are
supported, so a refusal or a failed render of either is a failed check and the script
exits non-zero. The live-child figures are optional telemetry: when the sampler misses
the child they are printed as unavailable, never as zero bytes or zero memory, and the
built argv of the graph rows stays the measurement.

memory lines - whole-process ``VmRSS``/``VmHWM`` (the same ``/proc/self/status``
reading the scaling report uses), the kernel's high-water mark for waited-for children
(``RUSAGE_CHILDREN.ru_maxrss``: the largest waited-for child over the whole run, which
no single graph of this run owns), and the highest ``VmHWM`` seen for a sampled FFmpeg
child. A sampled child value says it is a sample; an unobserved one says unavailable.

What is not measured, stated rather than left to be inferred
------------------------------------------------------------
* no feature-length render: the two-hour question is the scaling baseline's and the
  late-range audio question is TASK_28a's;
* the whole-composition single-pass argv is *built* and sized, but never executed:
  132 items is past ``MAX_ITEMS_PER_GRAPH``, so the product renders that range as
  lossless chunks plus one join, and the measured whole-range render is that chunked
  path with its child count reported;
* no wall-time scaling claim and no extrapolation anywhere in the report: the density
  line is a statement about this fixture, not a prediction;
* no verification of decoded sound content (which tone is loud where): that is what
  ``scripts/desktop_checks/editions.py`` and the render timing tests already do.

Usage
-----
    PYTHONPATH=src python scripts/diagnostics/dense_audio.py > dense-audio.log

The scratch area (generated editions, rendered files) is outside the repository and is
reused between runs; ``VIDEO_EDITOR_DENSE_AUDIO_DIR`` moves it.
"""

from __future__ import annotations

import argparse
import gc
import os
import platform
import random
import re
import resource
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from fractions import Fraction as F
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# the seeded fixture's own module: it holds the builder conventions this reuses
import project_scaling as scaling

from video_editor.core.model import (
    Clip,
    OutputSettings,
    Project,
    StreamSource,
    Track,
    TrackKind,
)
from video_editor.diagnostics import check_media_tools
from video_editor.fs.identity import Identity
from video_editor.media.assets import StreamKind
from video_editor.media.ffprobe import probe_file
from video_editor.render.exporter import (
    AUDIO_PADDING_SECONDS,
    MAX_ITEMS_PER_GRAPH,
    RenderError,
    RenderRequest,
    RenderResult,
    probe_duration,
    render,
)
from video_editor.render.graph import MP4_H264_AAC, build_job
from video_editor.render.plan import RenderPlan, build_plan

ZERO = F(0)

# ------------------------------------------------------------------------ fixture

#: the dense-audio fixture: 6 * 22 = 132 clips, past the 100 the task names and past
#: ``MAX_ITEMS_PER_GRAPH`` (96), which is what makes the whole-range render a chunked
#: one and is itself part of what this baseline records
AUDIO_TRACKS = 6
CLIPS_PER_TRACK = 22
CLIP_COUNT = AUDIO_TRACKS * CLIPS_PER_TRACK

#: a short composition, so the whole range can really be rendered
COMPOSITION_END = F(30)

#: a clip fills this percentage of its track slot; the rest is a positive gap
CLIP_FILL_MIN, CLIP_FILL_MAX = 55, 95

#: the same seven exact rational rates the scaling fixture uses
RATES = scaling.RATES

#: the two editions, by the names the scaling catalogue uses for them:
#: ``(asset id, file, tone Hz, container offset)``
EDITIONS = (
    ("filmA", "filmA_audio.mkv", 440, "0"),
    ("filmB", "filmB_audio.mkv", 660, "0.5"),
)
SOURCE_SECONDS = 120
SAMPLE_RATE = 48_000

#: the bounded render range: 12 s in the middle of the composition, dense and under
#: the single-graph item limit, so one child really executes one dense graph
RENDER_RANGE = (F(8), F(20))
RANGE_WHOLE = (ZERO, COMPOSITION_END)

#: timing repeats for the plan/graph rows; the bounded window is rendered
#: ``RENDER_REPEATS`` times because a wall-clock baseline that TASK_27b has to compare
#: against needs a spread rather than one number, and the whole composition once
REPEATS = scaling.REPEATS
RENDER_REPEATS = 3

DEFAULT_SEED = scaling.DEFAULT_SEED

#: how often the child sampler looks; a child shorter than this is not seen, which is
#: why the render's own result, not the sampler, is what proves a render happened
SAMPLE_INTERVAL_S = 0.02


def scratch_root() -> Path:
    """Scratch area for the generated editions and the rendered files.

    Refuses a location inside the repository: this script writes media, and the rule
    that it never writes near the project's own files is worth stating.
    """
    root = Path(os.environ.get(
        "VIDEO_EDITOR_DENSE_AUDIO_DIR") or Path(tempfile.gettempdir())
        / "video_editor_dense_audio").resolve()
    repo = Path(__file__).resolve().parents[2]
    if root == repo or root in repo.parents:
        raise RuntimeError(f"refusing to write media inside the repository ({root})")
    root.mkdir(parents=True, exist_ok=True)
    return root


def make_editions(directory: Path) -> list[tuple[str, Path, bool]]:
    """Generate - or reuse - the two audio editions: ``(asset id, path, generated)``.

    Audio-only FLAC in Matroska at 48 kHz stereo, one stream per file: the fixture has
    no picture, so nothing would ever be decoded from one. ``filmB`` is written with
    ``-output_ts_offset`` so its container really does start late, the way an edition
    with a stream offset does - the case the render path subtracts ``input_start`` for.
    A file that is already there is used as it stands and re-probed.
    """
    built: list[tuple[str, Path, bool]] = []
    directory.mkdir(parents=True, exist_ok=True)
    for asset_id, name, tone_hz, offset in EDITIONS:
        path = directory / name
        if path.is_file():
            built.append((asset_id, path, False))
            continue
        args = [
            "-f", "lavfi", "-t", str(SOURCE_SECONDS), "-i",
            f"sine=frequency={tone_hz}:duration={SOURCE_SECONDS}"
            f":sample_rate={SAMPLE_RATE}",
            "-ac", "2", "-c:a", "flac",
        ]
        if offset != "0":
            args += ["-output_ts_offset", offset]
        proc = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args, str(path)],
            capture_output=True,
            timeout=600,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"ffmpeg exited {proc.returncode} generating {name}: "
                f"{proc.stderr.decode(errors='replace').strip()[-300:]}"
            )
        built.append((asset_id, path, True))
    return built


def catalogue_of(built: list[tuple[str, Path, bool]]) -> tuple[StreamSource, ...]:
    """Catalogue records read from what ffprobe says about the generated files.

    The same field mapping the application uses when a probed stream becomes a
    ``StreamSource`` (``ui.main_window.core_source_for``), applied to the audio streams
    of these two files: origin, end, sample rate, layout, the container's own start and
    the position among streams of the same kind that the filtergraph addresses.
    Deriving them from the probe means the bounds the planner validates against are the
    media's own, so a clip can never be built past a real end.
    """
    records: list[StreamSource] = []
    for asset_id, path, _generated in built:
        result = probe_file(path)
        if not result.ok or result.metadata is None:
            raise RuntimeError(f"ffprobe could not read the generated {path.name}: "
                               f"{result.error}")
        meta = result.metadata
        for stream in meta.streams:
            if stream.kind is not StreamKind.AUDIO or not stream.bounds_known:
                continue
            records.append(StreamSource(
                asset_id=asset_id,
                stream_index=stream.stream_index,
                kind=TrackKind.AUDIO,
                origin=stream.origin,
                end=stream.end_time,
                conservative_end=stream.bounds_are_conservative,
                sample_rate=stream.sample_rate,
                channel_layout=stream.channel_layout,
                input_start=meta.container_start or ZERO,
                stream_position=meta.position_of(stream.stream_index),
            ))
    if not records:
        raise RuntimeError("the generated editions offer no audio stream to place")
    return tuple(records)


def catalogue_lines(sources: tuple[StreamSource, ...],
                    built: list[tuple[str, Path, bool]]) -> list[str]:
    """The media and the records read from it, printed so a later run can match them."""
    lines = ["shared generated editions, and the catalogue records read from them:"]
    for (asset_id, path, generated), source in zip(built, sources, strict=True):
        stat = path.stat()
        reused = "reused from an earlier run" if not generated else "generated this run"
        lines.append(
            f"  {asset_id}: {path.name} {stat.st_size / 1_048_576:.1f} MiB, mtime_ns "
            f"{stat.st_mtime_ns}, {reused}"
        )
        lines.append(
            f"      stream {source.stream_index} audio [{source.origin}..{source.end}) "
            f"asset-local, container starts {source.input_start}, "
            f"{source.sample_rate} Hz {source.channel_layout}, stream_position "
            f"{source.stream_position}, conservative end {source.conservative_end}"
        )
    return lines


def _track_clips(
    rng: random.Random,
    track: Track,
    sources: tuple[StreamSource, ...],
    offset: F,
    first_id: int,
) -> list[Clip]:
    """``CLIPS_PER_TRACK`` short clips on one track, closing at COMPOSITION_END.

    One slot per clip: a seeded share of it is sound, the rest is a positive gap; the
    last clip fills its slot, so the track ends at exactly ``COMPOSITION_END``.
    ``offset`` moves this track's whole slot grid, which is what makes the cross-track
    overlaps uneven rather than a lattice.
    """
    budget = (COMPOSITION_END - offset) / CLIPS_PER_TRACK
    clips: list[Clip] = []
    cursor = offset
    for n in range(CLIPS_PER_TRACK):
        percent = (100 if n == CLIPS_PER_TRACK - 1
                   else rng.randrange(CLIP_FILL_MIN, CLIP_FILL_MAX))
        length = budget * F(percent, 100)
        rate = rng.choice(RATES)
        stream = rng.choice(sources)
        source_len = length * rate
        room = stream.end - stream.origin - source_len
        if room <= 0:  # pragma: no cover - the editions are far longer than a clip
            raise AssertionError(f"stream {stream.key} too short for {source_len}")
        source_in = stream.origin + room * F(rng.randrange(1, 1000), 1000)
        clips.append(Clip(
            id=f"d{first_id + n:04d}",
            asset_id=stream.asset_id,
            stream_index=stream.stream_index,
            track_id=track.id,
            source_in=source_in,
            source_out=source_in + source_len,
            output_start=cursor,
            rate=rate,
        ))
        cursor += budget
    return clips


def build_dense_project(sources: tuple[StreamSource, ...], seed: int) -> Project:
    """One deterministic dense audio fixture: 132 short clips over 30 seconds."""
    tracks = tuple(Track(f"a{i + 1}", TrackKind.AUDIO, f"A{i + 1}")
                   for i in range(AUDIO_TRACKS))
    rng = random.Random(seed)
    slot = COMPOSITION_END / CLIPS_PER_TRACK
    clips: list[Clip] = []
    for index, track in enumerate(tracks):
        # a seeded fraction of one slot, so the tracks' clip boundaries interleave
        offset = slot * F(rng.randrange(0, 400), 1000)
        clips.extend(_track_clips(rng, track, sources, offset, index * CLIPS_PER_TRACK))
    return Project(
        output=OutputSettings(width=1920, height=1080, frame_rate=F(25),
                              sample_rate=SAMPLE_RATE, channel_layout="stereo"),
        sources=sources,
        tracks=tracks,
        clips=tuple(clips),
    )


def density_lines(project: Project, plan: RenderPlan) -> list[str]:
    """How dense the fixture is, read off its own records - not a measurement."""
    spans = [(clip.output_start, clip.output_end) for clip in project.clips]
    events = sorted([(start, 1) for start, _ in spans] + [(end, -1) for _, end in spans])
    running = peak = 0
    for _time, delta in events:
        running += delta
        peak = max(peak, running)
    seconds = float(COMPOSITION_END)
    mean_length = sum(float(end - start) for start, end in spans) / len(spans)
    return [
        "fixture density (computed from the fixture's records; nothing below is a "
        "measurement or a forecast):",
        f"  {len(project.clips)} clips over {seconds:.0f} s of output: "
        f"{len(project.clips) / seconds:.2f} clips per output second, "
        f"{mean_length:.3f} s mean clip length, {AUDIO_TRACKS} tracks",
        f"  {peak} clips sounding at the busiest output instant (that is what the mix "
        f"warning is about), peak level {peak} for a plain sum",
        f"  same density over two hours would be "
        f"{round(len(project.clips) / seconds * 7200)} clips: that sentence is about "
        "this fixture's density only, and no cost is claimed for it",
        f"  plan warnings for the whole composition: {list(plan.warnings) or 'none'}",
    ]


# ------------------------------------------------------------------- graph counts


@dataclass(frozen=True)
class GraphCounts:
    """The shape of one FFmpeg invocation, counted from its own argv block."""

    inputs: int
    #: one chain is one branch of the graph: FFmpeg separates chains with ``;``
    chains: int
    #: how many positioned contributions the mix sums
    mix_inputs: int
    #: chains that exist only to place a contribution in time or to pad it out
    silence_sources: int
    placements: int
    graph_bytes: int
    argv_bytes: int

    @classmethod
    def of_argv(cls, argv: list[str]) -> GraphCounts:
        blocks = [arg.encode() for arg in argv]
        return cls._of(blocks, sum(len(block) + 1 for block in blocks))

    @classmethod
    def of_child(cls, raw: bytes) -> GraphCounts:
        """Counts for a child that really ran, read from its ``/proc`` argv block."""
        return cls._of(raw.split(b"\0"), len(raw))

    @classmethod
    def _of(cls, blocks: list[bytes], argv_bytes: int) -> GraphCounts:
        graph = b""
        for index, block in enumerate(blocks):
            if block == b"-filter_complex" and index + 1 < len(blocks):
                graph = blocks[index + 1]
                break
        mix = re.search(rb"amix=inputs=(\d+)", graph)
        return cls(
            inputs=sum(1 for block in blocks if block == b"-i"),
            chains=graph.count(b";") + 1 if graph else 0,
            mix_inputs=int(mix.group(1)) if mix else 0,
            silence_sources=graph.count(b"anullsrc="),
            placements=graph.count(b"concat=n=2:v=0:a=1"),
            graph_bytes=len(graph),
            argv_bytes=argv_bytes,
        )

    def detail(self, note: str) -> str:
        return (
            f"{self.inputs} inputs, {self.chains} graph branches, amix sums "
            f"{self.mix_inputs}, {self.silence_sources} silence sources, "
            f"{self.placements} placements, graph {self.graph_bytes} B, argv "
            f"{self.argv_bytes} B - {note}"
        )


def graph_rows(project: Project, paths: dict[str, Path], start: F, end: F,
               destination: Path, ffmpeg: str) -> tuple[list[scaling.Row], RenderPlan]:
    """Timed ``build_plan`` and ``build_job`` for one range, with graph counts.

    ``build_job`` is the function the exporter itself calls, so calling it here
    measures the graph it produces instead of a description of it, and it is given the
    same ffmpeg path the exporter resolves; the only difference from the command line a
    real child carries is the staging file name the exporter writes
    (``<name>.<token>.partial.mp4``). Planning sits outside the timed job call, and the
    render row's chunk count says whether this one graph ran or the exporter planned per
    chunk: past ``MAX_ITEMS_PER_GRAPH`` items it re-plans and re-builds for each chunk
    instead of running this one. A live child's own argv is the direct comparison with
    this text, when the sampler catches that child.
    """
    sources = {(source.asset_id, source.stream_index): source for source in project.sources}
    window = scaling.window(start, end)
    plan = build_plan(project, start, end)

    def plan_work() -> str:
        fresh = build_plan(project, start, end)
        return (f"frames {fresh.total_frames}, samples {fresh.total_samples}, video "
                f"items {len(fresh.video_items)}, audio items {len(fresh.audio_items)}, "
                f"warnings {len(fresh.warnings)}")

    def job_work() -> str:
        job = build_job(plan, paths, sources, destination, ffmpeg, MP4_H264_AAC)
        return GraphCounts.of_argv(job.args).detail("built here, never executed")

    rows = [
        scaling.measure(f"build_plan {window}", len(project.clips), plan_work,
                        repeats=REPEATS),
        scaling.measure(f"build_job {window}", len(plan.audio_items), job_work,
                        repeats=REPEATS),
    ]
    return rows, plan


# ------------------------------------------------------------------ child sampler


class ChildSampler(threading.Thread):
    """The children a render starts, sampled from ``/proc`` while it runs.

    The same ``/proc/self/task/*/children`` listing the desktop checks use, kept in a
    thread because ``render()`` runs on the calling thread here. Each child that is
    still alive is re-read at every sample and its ``VmHWM`` high-water kept, so the
    figure for a child is the largest seen for it rather than the value at the instant
    it was first noticed - which matters, because a graph child's peak comes later than
    its start. Its argv block is kept exactly as the kernel holds it, so a byte count
    on a render row is the size of a command line that really existed. This is a
    *sampled* view: a child that starts and finishes between two samples is absent, and
    an absent child is reported as absent.
    """

    def __init__(self, interval: float = SAMPLE_INTERVAL_S) -> None:
        super().__init__(daemon=True)
        self.interval = interval
        self._stop = threading.Event()
        #: pid -> (argv block as the kernel holds it, highest VmHWM KiB seen)
        self.children: dict[int, tuple[bytes, int]] = {}
        self.max_observed = 0

    def run(self) -> None:
        while not self._stop.is_set():
            self._observe()
            self._stop.wait(self.interval)

    def halt(self) -> None:
        self._stop.set()

    def _observe(self) -> None:
        found: set[int] = set()
        try:
            threads = list(Path("/proc/self/task").iterdir())
        except OSError:  # pragma: no cover - /proc is there on Linux
            return
        for thread in threads:
            try:
                found.update(int(pid) for pid in (thread / "children").read_text().split())
            except (OSError, ValueError):
                continue
        self.max_observed = max(self.max_observed, len(found))
        for pid in found:
            try:
                raw = Path(f"/proc/{pid}/cmdline").read_bytes()
                status = Path(f"/proc/{pid}/status").read_text()
            except OSError:
                continue  # the child is gone already; a stale pid is not a child
            high = 0
            for line in status.splitlines():
                if line.startswith("VmHWM:"):
                    high = int(line.split()[1])
            known = self.children.get(pid)
            # the same pid with a different argv is a different process: it starts over
            if known is not None and known[0] == raw:
                high = max(high, known[1])
            self.children[pid] = (raw, high)

    def ffmpeg_children(self, ffmpeg: str) -> list[tuple[bytes, int]]:
        """Every recorded child that is this FFmpeg build, in pid order."""
        prefix = ffmpeg.encode() + b"\0"
        return [value for _pid, value in sorted(self.children.items())
                if value[0].startswith(prefix)]

    def child_peaks(self, ffmpeg: str, limit: int = 4) -> tuple[tuple[str, int], ...]:
        """The FFmpeg children that used the most memory, as ``(role, peak KiB)``.

        The role is read off the child's own argv, because a render job starts
        several different children and their costs mean different things: a graph
        child is the mix, a ``-f null`` child measures a decoded span, ``-encoders``
        asks what the build can encode. The peak is that child's own ``VmHWM``, seen
        at a sample.
        """
        roles = []
        for raw, high in self.ffmpeg_children(ffmpeg):
            if b"-filter_complex" in raw:
                role = "graph"
            elif b".concat.txt" in raw:
                role = "chunk join"
            elif b"null" in raw:
                role = "span decode"
            elif b"-encoders" in raw:
                role = "encoder list"
            else:
                role = "other"
            roles.append((role, high, raw))
        roles.sort(key=lambda item: item[1], reverse=True)
        return tuple((role, high) for role, high, _raw in roles[:limit])

    def graph_children(self, ffmpeg: str, stem: str) -> list[tuple[bytes, int]]:
        """FFmpeg children that ran a filter graph writing to *stem*.

        The render job starts other FFmpeg children too - the encoder-availability
        probe, the source-tail decode, the read-back that verifies the output - and
        those have no ``-filter_complex`` at all. Counting them as graph work would
        measure the job's bookkeeping rather than the mix, so they are separated and
        reported as such.
        """
        return [value for value in self.ffmpeg_children(ffmpeg)
                if b"-filter_complex" in value[0] and stem.encode() in value[0]]


# ---------------------------------------------------------------------- rendering


def render_once(project: Project, paths: dict[str, Path], start: F, end: F,
                destination: Path) -> tuple[float, list[float], RenderResult]:
    """One production ``exporter.render()`` call: wall clock, progress, result."""
    request = RenderRequest(
        project=project,
        asset_paths=paths,
        destination=destination,
        out_start=start,
        out_end=end,
        preset=MP4_H264_AAC,
        overwrite=True,
        asset_identities={asset_id: Identity.of(path)
                          for asset_id, path in paths.items()},
    )
    ticks: list[float] = []
    began = time.perf_counter()
    result = render(request, on_progress=ticks.append)
    return time.perf_counter() - began, ticks, result


@dataclass(frozen=True)
class Observation:
    """What one render request did, as the product and the sampler reported it.

    ``error`` is the exporter's own refusal, kept so the report says what the product
    decided about that range; a supported range that refuses is a required result that
    did not happen, so it fails the run.
    """

    elapsed: float
    ticks: int
    last_progress: float
    chunks: int
    produced_samples: int
    produced_frames: int
    produced_duration: F
    probed_duration: F
    file_bytes: int
    graph_children: int
    busiest_children: int
    #: sampled live-graph children: one entry per FFmpeg child that ran a filter graph
    #: for this destination (one for a single-graph range, one per chunk when the
    #: exporter chunked it), empty when the sampler caught none - and then the two
    #: sampled child-memory fields below are 0 because nothing was seen, which the
    #: report prints as unavailable, never as a measured zero
    graph_counts: tuple[GraphCounts, ...]
    child_hwm_kib: int
    child_peaks: tuple[tuple[str, int], ...]
    warnings: tuple[str, ...]
    error: str | None = None


def render_observed(project: Project, paths: dict[str, Path], start: F, end: F,
                    destination: Path, ffmpeg: str, ffprobe: str) -> Observation:
    """Render one range and collect what proves the render really ran.

    ``probed_duration`` is an independent read of the published file with the product's
    own probe helper: the exporter measured its own staging file, so this says the file
    that was actually published is the range that was asked for.
    """
    label = destination.stem
    sampler = ChildSampler()
    sampler.start()
    error: str | None = None
    try:
        try:
            elapsed, ticks, result = render_once(project, paths, start, end, destination)
        except RenderError as exc:
            # the exporter refused the range: that is a product outcome worth recording,
            # and the children it ran on the way are still this range's children
            elapsed, ticks, result, error = 0.0, [], None, str(exc)
    finally:
        sampler.halt()
        sampler.join(timeout=5.0)
    graphs = sampler.graph_children(ffmpeg, label)
    counts = [GraphCounts.of_child(raw) for raw, _high in graphs]
    return Observation(
        elapsed=elapsed,
        ticks=len(ticks),
        last_progress=ticks[-1] if ticks else -1.0,
        chunks=result.chunks if result else 0,
        produced_samples=result.produced_audio_samples if result else 0,
        produced_frames=result.produced_frames if result else 0,
        produced_duration=result.produced_duration if result else ZERO,
        probed_duration=probe_duration(ffprobe, destination) if destination.is_file()
        else ZERO,
        file_bytes=destination.stat().st_size if destination.is_file() else 0,
        graph_children=len(graphs),
        busiest_children=sampler.max_observed,
        graph_counts=tuple(counts),
        child_hwm_kib=max((high for _raw, high in graphs), default=0),
        child_peaks=sampler.child_peaks(ffmpeg),
        warnings=result.warnings if result else (),
        error=error,
    )


def render_rows(project: Project, plan: RenderPlan, paths: dict[str, Path], start: F,
                end: F, directory: Path, ffmpeg: str, ffprobe: str, label: str,
                repeats: int, evidence: Evidence) -> list[scaling.Row]:
    """Render one range *repeats* times through the product path and report it.

    Both ranges here are supported by the product, so a refusal or a failed render of
    either is a required result that did not happen and fails the run; it is also left
    out of the timed rows, because a number for a render that published nothing would be
    a number for nothing. Live-child sampling is the opposite kind of observation: a
    missed child is optional telemetry printed as unavailable.
    """
    window = scaling.window(start, end)
    tolerance = F(1) / plan.quantisation.frame_rate + AUDIO_PADDING_SECONDS
    rate = plan.quantisation.sample_rate
    allowance = int(AUDIO_PADDING_SECONDS * rate)
    samples: list[float] = []
    argv_sizes: list[int] = []
    graph_seen = 0
    graph_peak_kib = other_peak_kib = 0
    for attempt in range(repeats):
        destination = directory / f"{label}-{attempt}.mp4"
        gc.collect()
        try:
            seen = render_observed(project, paths, start, end, destination, ffmpeg,
                                   ffprobe)
        except Exception as exc:  # a crash here is reported, not hidden in a traceback
            evidence.check(f"{label}: the render request ran the product path", False,
                           f"render raised {type(exc).__name__}: {exc}")
            continue
        peaks = ", ".join(f"{role} {high / 1024:.1f} MiB" for role, high
                          in seen.child_peaks)
        if peaks:
            print(f"   FFmpeg children seen for {destination.name}: {peaks}")
        else:  # optional telemetry missing: say so instead of printing an empty list
            print(f"   FFmpeg children seen for {destination.name}: unavailable - the "
                  f"{SAMPLE_INTERVAL_S * 1000:.0f} ms sampler saw no child of this "
                  "render")
        if seen.error is not None:
            # this range is a supported one, so the exporter publishing it is required:
            # a refusal fails the run, where a missed sampler hit would not
            evidence.check(
                f"{label} {window}: the exporter rendered this required range instead "
                "of refusing it",
                False,
                f"{destination.name}: refused - {seen.error}; {seen.graph_children} "
                "graph child(ren) ran first",
            )
            continue
        evidence.check(
            f"{label}: the published file probes to the range that was asked for",
            seen.file_bytes > 0 and abs(seen.probed_duration - plan.duration) <= tolerance,
            f"{destination.name} {seen.file_bytes / 1024:.0f} KiB; ffprobe says "
            f"{float(seen.probed_duration):.3f} s for the "
            f"{float(plan.duration):.3f} s planned (the exporter's own tolerance "
            f"{float(tolerance):.3f} s)",
        )
        extra_samples = seen.produced_samples - plan.total_samples
        evidence.check(
            f"{label}: the published file's decoded sound matches the plan within the "
            "allowance the exporter itself uses (up to AAC padding, never more than "
            "one sample short)",
            -1 <= extra_samples <= allowance,
            f"{seen.produced_samples} samples per channel decoded out of the produced "
            f"file against {plan.total_samples} planned for {window}: "
            f"{extra_samples:+d} samples ({extra_samples / rate * 1000:+.2f} ms) of AAC "
            f"priming and tail; the same limits are enforced inside "
            f"exporter.validate_output (+{allowance} samples, -1)",
        )
        evidence.check(
            f"{label}: the render's own progress ended at 1.0",
            seen.last_progress == 1.0,
            f"{seen.ticks} progress value(s), last {seen.last_progress}",
        )
        if seen.graph_counts:
            graph_seen += 1
            for number, counts in enumerate(seen.graph_counts):
                print(f"   graph child {number + 1} of {destination.name}: "
                      f"{counts.detail('counted from the live child argv')}")
        else:  # the sampler is sampled: unavailable is the honest answer, not a zero
            print(f"   live -filter_complex child of {destination.name}: unavailable - "
                  f"none of this render's children was caught by the "
                  f"{SAMPLE_INTERVAL_S * 1000:.0f} ms sampler, so its command line and "
                  "memory are not in this run's numbers")
        graph_peak_kib = max([seen.child_hwm_kib, graph_peak_kib])
        other_peak_kib = max([seen.child_hwm_kib, other_peak_kib,
                              *(high for _role, high in seen.child_peaks)])
        graph_hwm = (f"{seen.child_hwm_kib / 1024:.1f} MiB" if seen.graph_counts
                     else "unavailable")
        print(f"   render {destination.name}: chunks {seen.chunks}, "
              f"{seen.produced_frames}/{plan.total_frames} picture frames, produced "
              f"{float(seen.produced_duration):.3f} s, {seen.busiest_children} child(ren) "
              "alive at the busiest sample, graph children peak VmHWM "
              f"{graph_hwm}, warnings "
              f"{list(seen.warnings) or 'none'}")
        samples.append(seen.elapsed)
        argv_sizes.extend(counts.argv_bytes for counts in seen.graph_counts)
    if not samples:
        return []
    evidence.optional(
        f"{label}: an FFmpeg child running this range's filter graph was sampled while "
        "it ran",
        graph_seen > 0,
        f"caught in {graph_seen} of {len(samples)} render(s) of {window}; "
        f"{len(argv_sizes)} graph command line(s) counted",
    )
    if argv_sizes:
        spread = ("live-child argv the same on every repeat"
                  if len(set(argv_sizes)) == 1
                  else "graph argv bytes " + ", ".join(str(size) for size in argv_sizes))
    else:
        spread = "live-child argv unavailable"
    graph_peak = f"{graph_peak_kib / 1024:.1f} MiB" if graph_seen else "unavailable"
    other_peak = f"{other_peak_kib / 1024:.1f} MiB" if other_peak_kib else "unavailable"
    row = scaling.sample_row(
        f"render {label} {window}", len(plan.audio_items), samples,
        f"{plan.total_samples} samples/channel planned, {spread}, peak sampled FFmpeg "
        f"child VmHWM {other_peak} ({graph_peak} of it in a graph child)",
    )
    return [row]


# ------------------------------------------------------------------------- report


class Evidence:
    """Completion evidence: rows are only worth printing if the work really ran.

    A required result that did not happen - a refused or failed render, a published
    file that does not match the plan - is a failed *check* and makes the run exit
    non-zero. An observation that is only available when the sampling happens to catch
    it is *optional*: reporting it unavailable is a complete answer, not a failure.
    """

    def __init__(self) -> None:
        self.failures = 0

    def check(self, label: str, ok: bool, detail: str = "") -> None:
        print(f"{'observed  ' if ok else 'NOT OBSERVED'} {label}: {detail}")
        if not ok:
            self.failures += 1

    def optional(self, label: str, ok: bool, detail: str = "") -> None:
        """Report an optional observation; a missing one is never a failed check."""
        print(f"{'observed    ' if ok else 'unavailable'} {label}: {detail}")


def children_peak_kib() -> int:
    """Kernel high-water RSS of the largest waited-for child over the whole run, KiB.

    One number for the process's whole child history: the largest child that ran at any
    point between the two readings, never the memory of one particular graph.
    """
    return resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss


def environment_lines(seed: int) -> list[str]:
    """What these numbers were produced on, including the media tools."""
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
        f"settings      seed {seed}, {AUDIO_TRACKS} audio tracks x {CLIPS_PER_TRACK} "
        f"clips = {CLIP_COUNT} clips, output [0..{COMPOSITION_END}) s, bounded render "
        f"window {scaling.window(*RENDER_RANGE)}, clip fill {CLIP_FILL_MIN}-"
        f"{CLIP_FILL_MAX} % of a slot, rates {', '.join(str(r) for r in RATES)}",
        f"delivery      preset {MP4_H264_AAC.display}, one picture at 1920x1080/25 "
        f"(the graph's black source), geometry scale 1, single graph up to "
        f"{MAX_ITEMS_PER_GRAPH} items, past which the exporter renders lossless "
        "chunks and joins them",
        f"interpreter   {sys.executable}",
        f"python        {platform.python_version()}, -O{sys.flags.optimize}, asserts "
        f"{'on' if sys.flags.optimize < 2 else 'off'}, gc "
        f"{'on' if gc.isenabled() else 'off'}",
        f"platform      {platform.system()} {platform.release()} {platform.machine()}",
        f"cpu           {cpu}, logical CPUs {os.cpu_count()}",
        f"media tools   {check_media_tools().diagnostic()}",
        f"repeats       {REPEATS} per plan/graph workload (median shown, best and "
        f"worst beside it); renders are one request each, so the {RENDER_REPEATS} "
        "bounded-window rows and the single whole-composition row carry their own n",
    ]


def limits_lines() -> list[str]:
    """What this baseline does not say, stated instead of left to be assumed."""
    return [
        "what this baseline is not:",
        "  an audio-only composition: the picture side of every render here is the "
        "graph's single black color source at 1920x1080/25, so the measured wall time "
        "includes that encode and excludes any picture decode (the scaling --ui leg "
        "baselines picture decode)",
        "  synthetic sine sound (440 Hz against 660 Hz) as FLAC in Matroska: real "
        "frames that really decode, at the rates the records claim, but not a film's "
        "bitrate, packet layout or content, and no claim is made here about which tone "
        "is audible where (editions.py and the render timing tests verify content)",
        "  no fades and no clip gain, so no afade stage is in these graphs and the mix "
        "warning is the plan's own plain-sum level, quoted in the report",
        "  nothing two hours long is rendered; the whole-composition single-pass argv "
        "is built and sized but never executed, because that range is past the "
        "exporter's per-graph item limit and the product chunks it instead - the "
        "measured whole-range render is that chunked path, with its child count shown",
        f"  child command lines and child memory are optional /proc telemetry sampled "
        f"at {SAMPLE_INTERVAL_S * 1000:.0f} ms: a child that begins and ends between "
        "samples is not seen, and what depends on it then says unavailable instead of "
        "zero. Only the two required renders and what the product measured about their "
        "published files are completion evidence, and a refusal or failure of either "
        "makes this script exit non-zero; this process's VmRSS/VmHWM and the children's "
        "kernel high-water mark are whole-run numbers, never attributed to a row",
        "  no thresholds and no verdict: no number here is called good or bad, and no "
        "extrapolation is offered anywhere",
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "TASK_24b dense audio graph baseline: 132 short clips with gaps and dense "
            "cross-track overlap, measured as a plan, as a filter graph and as real "
            "short renders (measurement only)"
        )
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = parser.parse_args(argv)

    print("dense audio baseline (TASK_24b): measured values, no pass/fail")
    for line in environment_lines(args.seed):
        print(line)

    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if ffmpeg is None or ffprobe is None:
        print("NOT OBSERVED ffmpeg/ffprobe on PATH: nothing can be rendered")
        return 1

    root = scratch_root()
    built = make_editions(root / "media")
    sources = catalogue_of(built)
    for line in catalogue_lines(sources, built):
        print(line)
    paths = {asset_id: path for asset_id, path, _generated in built}

    project = build_dense_project(sources, args.seed)
    renders = root / "renders"
    renders.mkdir(parents=True, exist_ok=True)
    print(f"\nscratch {root}: generated editions and these rendered files; nothing in "
          "the repository is written or read")

    whole_rows, whole_plan = graph_rows(project, paths, *RANGE_WHOLE,
                                        renders / "whole-composition-argv-only.mp4",
                                        ffmpeg)
    window_rows, window_plan = graph_rows(project, paths, *RENDER_RANGE,
                                          renders / "window-argv-only.mp4", ffmpeg)
    print()
    for line in density_lines(project, whole_plan):
        print(line)
    print(f"\n== fixture: {len(project.clips)} clips on {len(project.tracks)} audio "
          f"tracks, {len(project.sources)} catalogue streams, output end "
          f"{project.output_end()} s, seed {args.seed}")
    print(f"   first clip {project.clips[0].id}, last {project.clips[-1].id}; "
          f"{len(whole_plan.audio_items)} audio items for "
          f"{scaling.window(*RANGE_WHOLE)}, {len(window_plan.audio_items)} for "
          f"{scaling.window(*RENDER_RANGE)} ({MAX_ITEMS_PER_GRAPH} is the "
          "single-graph item limit)")
    for row in [*whole_rows, *window_rows]:
        print(scaling.row_line(row))

    print(f"\n== renders (exporter.render, preset {MP4_H264_AAC.name}): each row is one "
          "request; the sample counts and warnings are the product's own")
    evidence = Evidence()
    before = scaling.memory_reading()
    children_before = children_peak_kib()
    if before is not None:
        print(f"   memory before the renders (whole process, not a row): RSS "
              f"{before[0]:.1f} MiB, process peak so far {before[1]:.1f} MiB")
    for label, window, repeats, plan in (
        ("window", RENDER_RANGE, RENDER_REPEATS, window_plan),
        ("whole", RANGE_WHOLE, 1, whole_plan),
    ):
        rows = render_rows(project, plan, paths, window[0], window[1], renders, ffmpeg,
                           ffprobe, label, repeats, evidence)
        for row in rows:
            print(scaling.row_line(row))
    after = scaling.memory_reading()
    children_after = children_peak_kib()
    if after is not None:
        largest_child = children_after / 1024
        growth = (children_after - children_before) / 1024
        print(f"   memory after the renders (whole process, not a row): RSS "
              f"{after[0]:.1f} MiB, process peak for the run {after[1]:.1f} MiB; the "
              f"largest waited-for child over the run "
              f"(RUSAGE_CHILDREN.ru_maxrss, one whole-run figure, not attributed to "
              f"any graph) reached {largest_child:.1f} MiB, {growth:.1f} MiB above its "
              f"{children_before / 1024:.1f} MiB mark from before the renders")

    print()
    for line in limits_lines():
        print(line)
    print(f"\n{'NOT OBSERVED' if evidence.failures else 'COMPLETE'}: "
          f"{evidence.failures} completion evidence check(s) did not hold")
    return 1 if evidence.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
