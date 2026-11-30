#!/usr/bin/env python3
"""TASK_28 — how faithful is an audio range join, measured on decoded samples.

The question this prices is a join. A long composition is rendered in chunks and
the chunks are concatenated, and a preview of a few seconds is the same kind of
range render, so the sound of a chunk boundary has to equal the sound of one
pass over the same range. Today the graph builds every clip **in full from its
own start** and cuts the range out afterwards (``render/graph.py``
``_processed_clip_audio``), so each chunk re-reads the source from the clip's
first sample. TASK_28b is deciding whether that per-clip re-read can be replaced
by a range-local read of only the samples each range presents. This script
measures what each of those two joins costs in samples, for lossless and lossy
sources and for three tempos, and changes nothing in the renderer.

The two joins measured
---------------------
``chunk`` — today's product path: one project, two ``build_plan``/``build_job``
range renders of the *same* whole clip (``[0, split)`` and ``[split, end)``),
decoded and concatenated. The input ``-ss`` of both ranges is the clip's own
``source_in``, so any difference can only come from the range cut itself.

``source-cut`` — the join TASK_28b would create: each range gets its own clip,
cut at the source time the boundary maps to (``split x rate``), so each range
seeks straight to the samples it presents. The ranges are ordinary projects
built with the ordinary commands, not a modified renderer.

The fixture, and why its positions are known
--------------------------------------------
One 6 s 48 kHz mono signal written by this script in pure Python — no FFmpeg
filter involved, so every event position below is arithmetic, not a measurement:
three 2 s tone sections (330, 660, 990 Hz, amplitude 0.25, phase restarting at
each section) and five single-sample impulses at samples 4 800, 96 000, 144 000,
192 000 and 283 200. It is written as 16-bit PCM, then transcoded to the three
input codecs under test, all three in Matroska so the container stays constant:
``pcm_s16le``, ``aac`` and ``ac3`` at 192 kbit/s. The self-check decodes each
variant and reports where the impulses really landed and how many samples the
file decodes to — that is the priming/offset baseline, and if those positions
are not where they were written the script says so and fails.

What every row records
----------------------
sample counts (the plan's, the single pass's, the joined ranges'), the worst and
RMS sample deviation against the single pass (with the signal's own RMS beside
it), the worst deviation inside +/-480 samples of the join, the integer sample
shift that best aligns the tail with the single pass (an offset or a hole shows
up here), the longest run of exact zeros in each rendering, the largest
sample-to-sample step across the join (the click a listener would hear), and
which tone is loudest just after the join (wrong content, not just wrong phase).

What ``--late`` measures (TASK_28a)
-----------------------------------
Cost, not fidelity: what one short range at the *start* of a long clip and one at
its *end* actually make FFmpeg do. The fixture is 120 s of the same synthetic
signal, transcoded to the same three codecs; both output ranges are 2 s, so the
question is whether a late preview costs a preview or costs a pass over the whole
clip. Today's graph opens each clip at its own ``source_in``
(``render/graph.py::_processed_clip_audio``) and cuts the render range out at the
*end* of the chain, so the question the counters answer is how much material
before a 2 s range the child still has to read and process, and what a sequence of
such ranges pays for it.

A command's ``-ss``/``-t`` and its ``atrim`` bounds are *bounds*: they say what
was asked for, not what was decoded. Two counts of what actually happened come
from inserting ``ashowinfo`` — a pass-through filter that logs one line per audio
frame — into the chain ``build_job`` produced: samples that entered the graph, and
samples that reached the chain's final range cut. Everything else in the command
is untouched, so the counts belong to the product's own work.

Repeated work is measured as the product does it: the identical late command run
again (separate children, nothing carried between them), and a sequence of
adjacent short ranges over the late area, which is what a chunked export or a
sequence of preview ranges becomes. A bare decode of the same material at the
product's bounds and at range-local bounds prices the codec layer alone; it
implements nothing.

Existing tolerances, quoted rather than invented
------------------------------------------------
* ``CHUNK_JOIN_EXACT = 0.0`` — the chunk-boundary tolerance asserted by
  ``tests/test_render_audio_timing.py::test_a_retimed_clip_across_a_chunk_boundary_stays_within_tolerance``
  and ``...::test_a_range_cut_inside_a_fade_continues_the_ramp``;
* ``1e-6`` — the per-sample fade tolerance of the same file;
* ``exporter.AUDIO_PADDING_SECONDS`` (2048 samples at 48 kHz) with the
  ``validate_output`` rule *at most* that far over and never more than one
  sample short — the exporter's own sample-count allowance;
* 2^-15 — the grid of the ``pcm_s16le`` intermediate the exporter actually
  encodes its chunks with: a deviation under one step of that grid cannot be
  seen in the product path at all, which is why this measurement renders to
  ``pcm_f32le`` instead.

Nothing here is a new tolerance. A row beyond ``0.0`` is printed as a measured
finding and left red; the reviewer decides what it means.

Exit status
-----------
``0`` — every measurement in the requested sections was made. A red deviation
does **not** change it: the task says a red lossy comparison is a finding, not a
failed script. ``1`` — a measurement could not be made (no FFmpeg, a fixture
that does not decode to the positions it was written at, a render that failed).

Usage
-----
    PYTHONPATH=src python scripts/diagnostics/audio_ranges.py --joins
    PYTHONPATH=src python scripts/diagnostics/audio_ranges.py --late

``--joins`` runs the join table and ``--late`` the cost table; without either only
the fixture self-check runs. The scratch area (fixture files and rendered ranges)
is outside the repository and is reused between runs;
``VIDEO_EDITOR_AUDIO_RANGES_DIR`` moves it.
"""

from __future__ import annotations

import argparse
import array
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from dataclasses import dataclass, replace
from fractions import Fraction as F
from pathlib import Path

from video_editor.core.commands import AddClipCommand, RegisterSourceCommand, SetFadesCommand
from video_editor.core.model import OutputSettings, Project, StreamSource, Track, TrackKind
from video_editor.diagnostics import check_media_tools
from video_editor.media.ffprobe import probe_file
from video_editor.render.exporter import AUDIO_PADDING_SECONDS
from video_editor.render.graph import (
    AUDIO_READ_OVERREAD,
    LOSSLESS_INTERMEDIATE,
    build_job,
    decimal,
)
from video_editor.render.plan import build_plan

# --------------------------------------------------------------------- settings

ZERO = F(0)
SAMPLE_RATE = 48_000

#: the three tones, and where each one starts and stops, in source samples
SECTIONS = ((0, 96_000, 330), (96_000, 192_000, 660), (192_000, 288_000, 990))
TONE_AMPLITUDE = 0.25
#: single-sample impulses, at sample indices this script chose itself
IMPULSES = (4_800, 96_000, 144_000, 192_000, 283_200)
IMPULSE_AMPLITUDE = 0.5
SOURCE_SECONDS = 6
MASTER_SAMPLES = SAMPLE_RATE * SOURCE_SECONDS

#: the tempos under test: identity and the two film-rate conversions
RATES = (F(1), F(25, 24), F(24, 25))

#: the codecs of the *input* stream; all three go in Matroska so the container is
#: the same for every row and only the codec varies
CODECS = (("pcm", "pcm_s16le", ()), ("aac", "aac", ("-b:a", "192k")),
          ("ac3", "ac3", ("-b:a", "192k")))

#: the join point, in output seconds. At 48 kHz output it is sample 115 200, and
#: at each of the three rates it maps to a whole number of source samples
#: (115 200, 120 000 and 110 592), so no case in the table is quantisation-bound.
SPLIT = F(12, 5)

#: fade in / fade out for the fade case, in output seconds: the join at 2.4 s
#: falls inside the 3 s ramp, which is the case the chunk path promises to keep
FADE_IN, FADE_OUT = F(3), F(1)

#: the source window used to align a decoded file with the master: clear of both
#: edges, where a codec's own priming and tail padding live
COMPARE_HEAD, COMPARE_TAIL = 6_000, 282_000

#: how far the tail-alignment search looks, in samples
MAX_ALIGN_SHIFT = 64
#: the window used to decide that shift, and the window counted as "at the join"
JOIN_WINDOW = 2_400
JOIN_LOCAL = 480

# the tolerances this reports *against*; all four already exist elsewhere and
# none of them was chosen here
CHUNK_JOIN_EXACT = 0.0  # tests/test_render_audio_timing.py
FADE_SAMPLE_TOLERANCE = 1e-6  # tests/test_render_audio_timing.py
INTERMEDIATE_STEP = 2.0 ** -15  # one step of the pcm_s16le chunk intermediate
PADDING_SAMPLES = int(AUDIO_PADDING_SECONDS * SAMPLE_RATE)  # exporter, 2048

#: the measurement renders to float PCM: the exporter's chunk intermediate is
#: 16-bit, and a 2^-15 grid would hide exactly the small deviations asked about
MEASURE_PRESET = replace(LOSSLESS_INTERMEDIATE, audio_codec="pcm_f32le")


def scratch_root() -> Path:
    """Scratch area for the fixture and the rendered ranges.

    Refuses a location inside the repository: this script writes media.
    """
    root = Path(os.environ.get(
        "VIDEO_EDITOR_AUDIO_RANGES_DIR") or Path(tempfile.gettempdir())
        / "video_editor_audio_ranges").resolve()
    repo = Path(__file__).resolve().parents[2]
    if root == repo or root in repo.parents:
        raise RuntimeError(f"refusing to write media inside the repository ({root})")
    root.mkdir(parents=True, exist_ok=True)
    return root


class Report:
    """Lines, plus the one distinction that decides the exit status.

    A *finding* is a measured result the reviewer has to read (a join that is
    not sample-exact). A *failure* is this script failing to measure something,
    which is the only thing that makes the run non-zero.
    """

    def __init__(self) -> None:
        self.failures = 0
        self.findings = 0
        #: product refusals seen while measuring, counted and printed once each
        self.refusals: dict[str, int] = {}

    def line(self, text: str = "") -> None:
        print(text)

    def refusal(self, text: str) -> None:
        self.refusals[text] = self.refusals.get(text, 0) + 1

    def check(self, ok: bool, label: str, detail: str) -> None:
        print(f"{'ok  ' if ok else 'FAIL'} {label}: {detail}")
        if not ok:
            self.failures += 1

    def finding(self, text: str) -> None:
        print(f"FINDING {text}")
        self.findings += 1


# ---------------------------------------------------------------------- fixture


def write_master(path: Path) -> None:
    """The reference signal, sample by sample, as 16-bit PCM.

    Written here rather than by an FFmpeg filter so the event positions the
    table quotes are the ones this file chose, and the self-check can fail if
    the file on disk does not hold them.
    """
    values = [0.0] * MASTER_SAMPLES
    for start, end, frequency in SECTIONS:
        step = 2 * math.pi * frequency / SAMPLE_RATE
        for index in range(start, end):
            values[index] = TONE_AMPLITUDE * math.sin(step * (index - start))
    for mark in IMPULSES:
        values[mark] += IMPULSE_AMPLITUDE
    frames = array.array("h", (round(v * 32767) for v in values))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(frames.tobytes())


def run_ffmpeg(args: list[str], report: Report, why: str) -> bool:
    """One FFmpeg child, argv list only, stderr kept for the report."""
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
                          capture_output=True, timeout=600, check=False)
    if proc.returncode != 0:
        report.check(False, why, f"ffmpeg exited {proc.returncode}: "
                                 f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
        return False
    return True


def build_inputs(directory: Path, report: Report) -> list[tuple[str, Path]]:
    """The master plus one Matroska file per input codec. ``(codec, path)`` each."""
    master = directory / "master.wav"
    write_master(master)
    built: list[tuple[str, Path]] = []
    for name, codec, extra in CODECS:
        path = directory / f"source_{name}.mkv"
        if not path.is_file() and not run_ffmpeg(
                ["-i", str(master), "-vn", "-c:a", codec, *extra, str(path)],
                report, f"generate the {name} fixture"):
            continue
        built.append((name, path))
    return built


def audio_source(path: Path, report: Report, asset_id: str = "src") -> StreamSource | None:
    """The catalogue record the application would register for this stream."""
    result = probe_file(path)
    if not result.ok or result.metadata is None:
        report.check(False, f"probe {path.name}", str(result.error))
        return None
    meta = result.metadata
    audio = next((stream for stream in meta.streams if stream.kind.value == "audio"), None)
    if audio is None:
        report.check(False, f"probe {path.name}", "no audio stream")
        return None
    return StreamSource(
        asset_id=asset_id, stream_index=audio.stream_index, kind=TrackKind.AUDIO,
        origin=audio.origin, end=audio.end_time,
        conservative_end=audio.bounds_are_conservative, sample_rate=audio.sample_rate,
        channel_layout=audio.channel_layout,
        stream_position=meta.position_of(audio.stream_index),
        input_start=meta.container_start or ZERO,
    )


# --------------------------------------------------------------------- decoding


def decode_samples(path: Path) -> list[float]:
    """Every sample the file decodes to, mono at 48 kHz.

    Read whole, never with an input ``-ss``: a seek would land on the nearest
    seek point and measure the wrong window.
    """
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-vn", "-ac", "1",
         "-ar", str(SAMPLE_RATE), "-f", "f32le", "-"],
        capture_output=True, timeout=600, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"could not decode {path.name}: "
                           f"{proc.stderr.decode(errors='replace').strip()[-200:]}")
    return array.array("f", proc.stdout).tolist()


def goertzel(samples: list[float], frequency: float) -> float:
    """Normalised magnitude at one frequency."""
    if not samples:
        return 0.0
    omega = 2 * math.pi * frequency / SAMPLE_RATE
    coeff = 2 * math.cos(omega)
    previous = before = 0.0
    for sample in samples:
        current = sample + coeff * previous - before
        previous, before = current, previous
    return math.sqrt(max(0.0, previous * previous + before * before
                         - coeff * previous * before)) / len(samples)


def loudest_tone(samples: list[float]) -> tuple[int, float]:
    scored = {frequency: goertzel(samples, float(frequency))
              for _start, _end, frequency in SECTIONS}
    best = max(scored, key=lambda key: scored[key])
    return best, scored[best]


def rms(samples: list[float]) -> float:
    return math.sqrt(sum(value * value for value in samples) / len(samples)) if samples else 0.0


# ------------------------------------------------------------------- comparison


@dataclass(frozen=True)
class Join:
    """One single-pass rendering against one joined rendering of the same range."""

    plan_samples: int
    single_samples: int
    joined_samples: int
    head_samples: int
    tail_samples: int
    worst: float
    rms_deviation: float
    signal_rms: float
    join_worst: float
    shift: int
    shift_rms: float
    zero_run_single: tuple[int, int]
    zero_run_joined: tuple[int, int]
    join_step_single: float
    join_step_joined: float
    tone_single: int
    tone_joined: int
    tone_magnitude: float

    @property
    def count_delta(self) -> int:
        return self.joined_samples - self.plan_samples

    @property
    def relative_db(self) -> float:
        if self.signal_rms <= 0 or self.rms_deviation <= 0:
            return float("-inf")
        return 20 * math.log10(self.rms_deviation / self.signal_rms)

    def exact(self) -> bool:
        return self.worst <= CHUNK_JOIN_EXACT


def longest_zero_run(samples: list[float]) -> tuple[int, int]:
    """``(length, start)`` of the longest run of exactly-zero samples."""
    best = (0, 0)
    run = 0
    for index, value in enumerate(samples):
        run = run + 1 if value == 0.0 else 0
        if run > best[0]:
            best = (run, index - run + 1)
    return best


def step_at(samples: list[float], index: int) -> float:
    """Largest sample-to-sample step across ``index`` (a click's signature)."""
    return max((abs(samples[position + 1] - samples[position])
                for position in range(max(0, index - 1), min(len(samples) - 1, index + 1))),
               default=0.0)


def best_alignment(reference: list[float], other: list[float], head: int, tail: int,
                   estimate: int, search: int) -> tuple[int, float, float]:
    """Best integer shift of *other* onto *reference* over ``[head, tail)``.

    The window is compared at every shift within ``search`` samples of
    ``estimate``, so the search stays a measurement of a known event rather than a
    full cross-correlation of two six-second files.
    """
    best = (estimate, float("inf"), float("inf"))
    for shift in range(estimate - search, estimate + search + 1):
        left, right = head + shift, tail + shift
        if left < 0 or right > len(other):
            continue
        pairs = list(zip(reference[head:tail], other[left:right], strict=False))
        value = rms([a - b for a, b in pairs])
        if value < best[1]:
            best = (shift, value, max(abs(a - b) for a, b in pairs))
    return best


def compare_join(single: list[float], joined: list[float], join_at: int) -> Join:
    """Sample-for-sample comparison, plus the offset/hole/content readings."""
    overlap = min(len(single), len(joined))
    worst = max((abs(a - b) for a, b in zip(single[:overlap], joined[:overlap], strict=False)),
                default=0.0)
    deviation = rms([a - b for a, b in zip(single[:overlap], joined[:overlap], strict=False)])
    low, high = max(0, join_at - JOIN_WINDOW), min(overlap, join_at + JOIN_WINDOW)
    shift, shift_rms, _ = best_alignment(single, joined, low, high, 0, MAX_ALIGN_SHIFT)
    around = range(max(0, join_at - JOIN_LOCAL), min(overlap, join_at + JOIN_LOCAL))
    tone_single = loudest_tone(single[join_at:join_at + 4_800] or single[-4_800:])
    tone_joined = loudest_tone(joined[join_at:join_at + 4_800] or joined[-4_800:])
    return Join(
        plan_samples=0, single_samples=len(single), joined_samples=len(joined),
        head_samples=0, tail_samples=0,
        worst=worst, rms_deviation=deviation,
        signal_rms=rms(single[:overlap]),
        join_worst=max((abs(single[i] - joined[i]) for i in around), default=0.0),
        shift=shift, shift_rms=shift_rms,
        zero_run_single=longest_zero_run(single), zero_run_joined=longest_zero_run(joined),
        join_step_single=step_at(single, join_at), join_step_joined=step_at(joined, join_at),
        tone_single=tone_single[0], tone_joined=tone_joined[0],
        tone_magnitude=tone_joined[1],
    )


# --------------------------------------------------------------------- rendering


def project_for(source: StreamSource, source_in: F, source_out: F, rate: F,
                fades: bool) -> Project:
    """One audio track with one clip over ``[source_in, source_out)``."""
    project = Project(output=OutputSettings(64, 64, F(25), SAMPLE_RATE, "mono"))
    project = RegisterSourceCommand(source).apply(project)
    project = project.with_tracks((Track("a", TrackKind.AUDIO, "A1"),))
    project = AddClipCommand(
        source.asset_id, source.stream_index, "a", ZERO, source_in=source_in,
        source_out=source_out, rate=rate, clip_id="a",
    ).apply(project)
    if fades:
        project = SetFadesCommand("a", FADE_IN, FADE_OUT).apply(project)
    return project


def render(project: Project, paths: dict[str, Path], destination: Path,
           start: F = ZERO, end: F | None = None) -> tuple[int, float]:
    """One lossless range render through the production planner and graph.

    Returns the plan's sample count and the child's wall clock. The intermediate
    is ``pcm_f32le``, so what decodes out is what the graph produced.
    """
    plan = build_plan(project, start, end)
    sources = {(item.asset_id, item.stream_index): item for item in project.sources}
    job = build_job(plan, paths, sources, destination, "ffmpeg", preset=MEASURE_PRESET)
    began = time.perf_counter()
    proc = subprocess.run(job.args, capture_output=True, timeout=600, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"render of {destination.name} exited {proc.returncode}: "
                           f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
    return plan.total_samples, time.perf_counter() - began


# ------------------------------------------------------------------- measuring


@dataclass(frozen=True)
class Row:
    """One measured join: a strategy, a codec, a tempo, a case, and the numbers."""

    strategy: str
    codec: str
    rate: F
    case: str
    join: Join


def measure_case(codec: str, media: Path, source: StreamSource, rate: F, fades: bool,
                 directory: Path, report: Report) -> list[Row]:
    """Single pass, chunk join, and (for the plain case) source-cut join."""
    end = source.origin + F(SOURCE_SECONDS)
    project = project_for(source, source.origin, end, rate, fades)
    plan = build_plan(project)
    single_file = directory / f"single_{codec}_{rate.numerator}_{rate.denominator}" \
                              f"_{int(fades)}.mkv"
    try:
        plan_samples, _ = render(project, {"src": media}, single_file)
        single = decode_samples(single_file)[:plan_samples]
        head_plan, _ = render(project, {"src": media}, single_file.with_name("head.mkv"),
                              ZERO, SPLIT)
        tail_plan, _ = render(project, {"src": media}, single_file.with_name("tail.mkv"),
                              SPLIT, plan.output_end)
        head = decode_samples(single_file.with_name("head.mkv"))[:head_plan]
        tail = decode_samples(single_file.with_name("tail.mkv"))[:tail_plan]
    except RuntimeError as exc:
        report.check(False, f"render the {codec} {rate} {'fade' if fades else 'plain'} case",
                      str(exc))
        return []

    rows: list[Row] = []
    joined = head + tail
    join = compare_join(single, joined, head_plan)
    join = replace(join, plan_samples=plan_samples, head_samples=head_plan,
                   tail_samples=tail_plan)
    rows.append(Row("chunk", codec, rate, "fade" if fades else "plain", join))

    if fades:
        # the alternative cannot even be built: a fade that straddles the cut does
        # not fit either half, so the refusal itself is the observation for this cell
        try:
            project_for(source, source.origin, source.origin + SPLIT * rate, rate, True)
        except Exception as exc:  # the refusal is the observation
            report.refusal("source-cut join with a fade across the boundary: "
                           f"{type(exc).__name__}: {exc}")
        return rows

    cut = source.origin + SPLIT * rate
    head_project = project_for(source, source.origin, cut, rate, False)
    tail_project = project_for(source, cut, end, rate, False)
    try:
        head_count, _ = render(head_project, {"src": media},
                               single_file.with_name("cut_head.mkv"))
        tail_count, _ = render(tail_project, {"src": media},
                               single_file.with_name("cut_tail.mkv"))
        cut_join = compare_join(single,
                                decode_samples(single_file.with_name("cut_head.mkv"))
                                [:head_count]
                                + decode_samples(single_file.with_name("cut_tail.mkv"))
                                [:tail_count],
                                head_count)
    except RuntimeError as exc:
        report.check(False, f"render the source-cut {codec} {rate} case", str(exc))
        return rows
    cut_join = replace(cut_join, plan_samples=plan_samples, head_samples=head_count,
                       tail_samples=tail_count)
    rows.append(Row("source-cut", codec, rate, "plain", cut_join))
    return rows


def row_line(row: Row) -> str:
    join = row.join
    single_zeros = f"{join.zero_run_single[0]}@{join.zero_run_single[1]}"
    joined_zeros = f"{join.zero_run_joined[0]}@{join.zero_run_joined[1]}"
    return (
        f"{row.strategy:<10} {row.codec:<4} {row.rate!s:<6} {row.case:<5} "
        f"{join.plan_samples:>6}/{join.joined_samples:<6} "
        f"{join.worst:>9.2e} {join.rms_deviation:>9.2e} {join.relative_db:>7.1f} "
        f"{join.join_worst:>9.2e} {join.shift:>+5} "
        f"{single_zeros:>8}/{joined_zeros:<8} "
        f"{join.join_step_single:>7.1e}/{join.join_step_joined:<7.1e} "
        f"{join.tone_single:>3}/{join.tone_joined:<3} "
        f"{'exact' if join.exact() else 'BELOW TOLERANCE'}"
    )


HEADER = (
    f"{'strategy':<10} {'codec':<4} {'rate':<6} {'case':<5} {'plan/samp':>13} "
    f"{'worst':>9} {'rms':>9} {'dB':>7} {'join+-480':>9} {'shift':>5} "
    f"{'zeros len@start':>17} "
    f"{'step at join':>17} {'tone':>8} {'vs 0.0':>14}"
)


def print_table(rows: list[Row], report: Report) -> None:
    report.line(HEADER)
    for row in rows:
        report.line(row_line(row))
    report.line()
    for row in rows:
        join = row.join
        if join.exact():
            continue
        report.finding(
            f"{row.strategy} join, {row.codec} source at rate {row.rate} "
            f"({row.case}): worst {join.worst:.3e} of full scale against the "
            f"chunk-boundary tolerance 0.0 asserted in tests/test_render_audio_timing.py; "
            f"rms {join.rms_deviation:.3e} is "
            f"{join.rms_deviation / FADE_SAMPLE_TOLERANCE:.0f}x the 1e-6 per-sample tolerance and "
            f"{join.rms_deviation / INTERMEDIATE_STEP:.0f}x one step of the pcm_s16le "
            f"chunk intermediate ({INTERMEDIATE_STEP:.2e}); best alignment shift "
            f"{join.shift:+d} samples leaves {join.shift_rms:.3e}; sample count "
            f"{join.joined_samples} vs {join.plan_samples} planned (the exporter allows "
            f"+{PADDING_SAMPLES}/-1)")


def attribute(rows: list[Row], report: Report) -> None:
    """Codec effect and tempo-state effect, stated separately, never merged."""
    by_key = {(row.strategy, row.codec, row.rate): row for row in rows}

    report.line("attribution - codec effect (rate 1, so no atempo stage is in the graph):")
    baseline = by_key.get(("source-cut", "pcm", F(1)))
    for codec, _codec_name, _extra in CODECS:
        row = by_key.get(("source-cut", codec, F(1)))
        if row is None:
            report.check(False, f"codec effect {codec}", "row not measured")
            continue
        excess = row.join.worst - (baseline.join.worst if baseline else 0.0)
        report.line(f"  {codec:<4} source-cut join at rate 1: worst {row.join.worst:.3e}, "
                    f"rms {row.join.rms_deviation:.3e}, shift {row.join.shift:+d} "
                    f"- against the same join from a PCM source: {excess:+.3e}")
        if row.join.shift != 0:
            report.finding(f"the {codec} source-cut join at rate 1 is offset by "
                           f"{row.join.shift:+d} samples")

    report.line()
    report.line("attribution - tempo-state effect (PCM source, so no codec seek effect):")
    for rate in RATES[1:]:
        row = by_key.get(("source-cut", "pcm", rate))
        if row is None:
            report.check(False, f"tempo effect {rate}", "row not measured")
            continue
        report.line(f"  rate {rate}: source-cut join worst {row.join.worst:.3e}, rms "
                    f"{row.join.rms_deviation:.3e}, shift {row.join.shift:+d}, tone after "
                    f"the join {row.join.tone_joined} Hz at magnitude "
                    f"{row.join.tone_magnitude:.3f}, step across the join "
                    f"{row.join.join_step_joined:.3e} against "
                    f"{row.join.join_step_single:.3e} in one pass, against the same join "
                    f"from the same PCM source at rate 1: "
                    f"{(baseline.join.worst if baseline else 0.0):.3e}")

    report.line()
    report.line("attribution - the product's own chunk path (every row, every codec):")
    chunk = [row for row in rows if row.strategy == "chunk"]
    worst = max((row.join.worst for row in chunk), default=0.0)
    shifted = [row for row in chunk if row.join.shift != 0]
    counts = {row.join.joined_samples - row.join.plan_samples for row in chunk}
    report.line(f"  {len(chunk)} chunk joins measured: worst sample deviation {worst:.3e}, "
                f"sample-count differences {sorted(counts)}, rows with an alignment shift "
                f"{len(shifted)}")
    if worst > CHUNK_JOIN_EXACT:
        report.finding(f"the product chunk path deviates by {worst:.3e}, which the named "
                       "test promises to be 0.0")

    report.line()
    report.line("what a range-local join would need said about it - measured here, quoted "
                "for review, and applied nowhere in this script:")
    cuts = [row for row in rows if row.strategy == "source-cut"]
    if cuts:
        need = max(cuts, key=lambda item: item.join.worst)
        loud = max(cuts, key=lambda item: item.join.rms_deviation)
        moved = max(cuts, key=lambda item: abs(item.join.shift))
        report.line(f"  a sample-level tolerance would have to be at least "
                    f"{need.join.worst:.3f} of full scale (worst row: {need.codec} at "
                    f"{need.rate}), with an RMS tolerance of at least "
                    f"{loud.join.rms_deviation:.3f} ({loud.codec} at {loud.rate}) - "
                    f"{loud.join.rms_deviation / INTERMEDIATE_STEP:.0f}x one step of the "
                    f"pcm_s16le intermediate, so it would not be a fidelity bound at all")
        report.line(f"  what does hold is positional: sample counts differ by "
                    f"{sorted({row.join.joined_samples - row.join.plan_samples for row in cuts})} "
                    f"(inside the exporter's +{PADDING_SAMPLES}/-1), the loudest tone after "
                    f"the join is the expected one in "
                    f"{sum(1 for row in cuts if row.join.tone_joined == row.join.tone_single)}"
                    f"/{len(cuts)} rows, and the best alignment shift is at most "
                    f"{abs(moved.join.shift)} samples ({moved.codec} at {moved.rate})")


def fixture_lines(codec: str, path: Path, source: StreamSource | None, master: list[float],
                  report: Report) -> None:
    """The fixture self-check: does the file hold the positions it was written with?"""
    try:
        decoded = decode_samples(path)
    except RuntimeError as exc:
        report.check(False, f"decode the {codec} fixture", str(exc))
        return
    offsets: list[int] = []
    for mark in IMPULSES:
        window = range(max(0, mark - 300), min(len(decoded), mark + 300))
        if not window:
            continue
        peak = max(window, key=lambda index: abs(decoded[index]))
        offsets.append(peak - mark)
    # the impulses are events with known positions. What makes a fixture bad is those
    # events disagreeing with each other; one offset shared by all of them is the
    # codec's own delay, which is a measurement, not a broken fixture.
    spread = max(offsets) - min(offsets) if offsets else 0
    estimate = sorted(offsets)[len(offsets) // 2] if offsets else 0
    shift, aligned_rms, worst = best_alignment(
        master, decoded, COMPARE_HEAD, COMPARE_TAIL, estimate, 16)
    report.check(bool(offsets) and spread <= 1 and worst < 1.0,
                 f"the {codec} fixture holds the impulse positions it was written at",
                 f"impulses {list(IMPULSES)} landed at offsets {offsets} samples "
                 f"(spread {spread}); decoded {len(decoded)} samples against the "
                 f"{MASTER_SAMPLES} written")
    if source is not None:
        report.line(f"  probe {codec}: origin {source.origin}, end {source.end}, "
                    f"conservative end {source.conservative_end}, "
                    f"{source.sample_rate} Hz {source.channel_layout}, container start "
                    f"{source.input_start}, stream position {source.stream_position}")
    report.line(f"  {codec}: impulse offsets {offsets}; aligned to the master at shift "
                f"{shift:+d} samples the round trip leaves rms {aligned_rms:.3e} and worst "
                f"{worst:.3e} - that is this codec's own coding loss, measured for context "
                "only: a join compares two decodings of the same lossy file, so this loss "
                "cancels except where the join changes what is decoded")


def limits_lines() -> list[str]:
    """What this measurement does not say."""
    return [
        "what this is not:",
        "  not a judgement about listening: every number is a decoded sample comparison "
        "on 6 s of synthetic tones and impulses, and no perceptual claim is made",
        "  not the exporter's delivery path: the ranges here are rendered straight "
        "through build_plan/build_job to a float intermediate, so no AAC encode of the "
        "output, no concat-demuxer join and no destination guarding is in these numbers "
        "(the exporter's own sample-count allowance of +2048/-1 is quoted, not exercised)",
        "  not a real chunked export: 'chunk' here means two range renders of one whole "
        "clip, which is what the chunk planner produces per chunk today; the source-cut "
        "rows are ordinary projects with the clip cut at the boundary, not a changed "
        "renderer",
        "  no fade case exists for the source-cut strategy: a fade spanning the boundary "
        "does not fit either half, and the refusal is reported where it was observed",
        "  no two-hour film, no picture stream, no multi-track mix: one audio track, one "
        "clip, 64x64/25 black picture, mono, 48 kHz in and out",
    ]


# ------------------------------------------------------------------- late work

#: The long fixture for the cost question: long enough for "where in the clip is
#: this range?" to be a real difference, short enough to stay a synthetic fixture
#: (the task asks for short *outputs*, not a full-film encode).
LATE_SECONDS = 120
#: both measured ranges are preview-sized, which is the case that has to stay cheap
LATE_RANGE = F(2)
#: the seek axis: a clip that starts this far into the source, measured at rate 1
#: so the graph has no atempo stage and any codec difference is the read alone
LATE_CLIP_IN = F(90)
#: how often the identical late command is run again, back to back
LATE_REPEATS = 3
#: how many adjacent short ranges make up the late chunk sequence
LATE_CHUNKS = 4

#: the observation points inserted into the real audio chain, in graph order
PROBE_POINTS = ("graph in", "at cut")
#: one logged frame of ``ashowinfo``, a filter that passes audio through untouched
ASHOWINFO = re.compile(
    r"\[Parsed_ashowinfo_(\d+) @[^]]*\] n:\d+ \S+ pts_time:(\S+).*nb_samples:(\d+)"
)
#: an audio chain in a built graph begins with its own input label
AUDIO_INPUT = re.compile(r"^\[\d+:a:\d+\]")


@dataclass(frozen=True)
class Extent:
    """What passed one point of a real filter graph, counted by FFmpeg itself.

    ``samples`` sums the ``nb_samples`` of every logged frame and ``span_seconds``
    is where those frames sit on the graph's own time axis, so where a read
    stopped is observed, not inferred from the command's ``-t``.
    """

    frames: int
    samples: int
    first_pts: float
    last_pts: float
    last_frame: int

    @property
    def span_seconds(self) -> float:
        return self.last_pts + self.last_frame / SAMPLE_RATE - self.first_pts


@dataclass
class LateRow:
    """One short range: the bounds the plan asked for, and the work that happened."""

    kind: str
    codec: str
    rate: F
    seek: F
    read: F | None
    #: text of the first and last ``atrim=start_sample=…`` in the chain: the
    #: input-side bound and the range cut, as sample counts, not filter text
    cap: str
    cut: str
    plan_samples: int
    produced: int
    graph_in: int
    at_cut: int
    read_seconds: float
    seconds: float


def slug(rate: F) -> str:
    """A rate as a file-name-safe string: ``25/24`` would open a directory."""
    return f"{rate.numerator}_{rate.denominator}"


def write_long_master(path: Path, seconds: int = LATE_SECONDS) -> int:
    """The long fixture, written in 2 s blocks so no giant list is held.

    Same signal idea as the 6 s fixture — alternating tones so the content at any
    position is identifiable, plus single-sample impulses — and every position is
    arithmetic, so "this file decodes to N samples" is checkable against what was
    written rather than taken on trust.
    """
    total = SAMPLE_RATE * seconds
    marks = frozenset(range(3 * SAMPLE_RATE, total, 6 * SAMPLE_RATE))
    cycle = tuple(frequency for _start, _end, frequency in SECTIONS)
    block_samples = 2 * SAMPLE_RATE
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        written = 0
        while written < total:
            stop = min(written + block_samples, total)
            frequency = cycle[(written // block_samples) % len(cycle)]
            step = 2 * math.pi * frequency / SAMPLE_RATE
            block = array.array("h")
            for index in range(written, stop):
                value = TONE_AMPLITUDE * math.sin(step * (index % block_samples))
                if index in marks:
                    value += IMPULSE_AMPLITUDE
                block.append(round(value * 32767))
            handle.writeframes(block.tobytes())
            written = stop
    return total


def long_master_complete(path: Path) -> bool:
    """Is the cached long fixture the whole signal, or an interrupted write?"""
    if not path.is_file():
        return False
    try:
        with wave.open(str(path)) as handle:
            return (handle.getnframes() == SAMPLE_RATE * LATE_SECONDS
                    and handle.getframerate() == SAMPLE_RATE
                    and handle.getnchannels() == 1)
    except (wave.Error, EOFError):
        return False


def build_long_inputs(directory: Path, report: Report) -> list[tuple[str, Path]]:
    """The long master plus one Matroska file per input codec."""
    master = directory / "long_master.wav"
    if not long_master_complete(master):
        write_long_master(master)
    built: list[tuple[str, Path]] = []
    for name, codec, extra in CODECS:
        path = directory / f"long_{name}.mkv"
        if not path.is_file() and not run_ffmpeg(
                ["-i", str(master), "-vn", "-c:a", codec, *extra, str(path)],
                report, f"generate the long {name} fixture"):
            continue
        built.append((name, path))
    return built


def audio_chain(args: list[str]) -> tuple[str, list[str], str] | None:
    """A built command's audio input label, its chain, and its output label."""
    graph = args[args.index("-filter_complex") + 1]
    for part in graph.split(";"):
        found = AUDIO_INPUT.match(part)
        if found is None:
            continue
        head, marker, tail = part.rpartition("[")
        if not marker or not tail.endswith("]"):
            return None
        label = part[:found.end()]
        body = head[len(label):]
        return label, body.split(",") if body else [], f"[{tail}"
    return None


def probe_command(args: list[str]) -> tuple[list[str] | None, str]:
    """The same command, with a pass-through counter at each observation point.

    Exactly two things change: ``-loglevel`` is raised so the counters are
    audible, and ``ashowinfo`` — which logs one line per audio frame and forwards
    the frames unchanged — is inserted into the chain the product graph built.
    The seek, the ``-t`` read bound, every ``atrim`` and every tempo stage are
    left exactly as ``build_job`` wrote them, so what the counters report is the
    work the product command actually did.
    """
    chain = audio_chain(args)
    if chain is None:
        return None, "no audio input chain was found in the graph"
    label, pieces, tail = chain
    if not pieces:
        return None, "the audio chain has no filters to observe"
    cut = max((index for index, piece in enumerate(pieces)
               if piece.startswith("atrim=start_sample=")), default=None)
    if cut is None:
        return None, "the audio chain has no range cut to observe before"
    probe = list(args)
    probe[probe.index("-loglevel") + 1] = "info"
    at = probe.index("-filter_complex")
    parts = probe[at + 1].split(";")
    inner = list(pieces)
    inner.insert(cut, "ashowinfo")
    inner.insert(0, "ashowinfo")
    for index, part in enumerate(parts):
        if AUDIO_INPUT.match(part):
            parts[index] = f"{label}{','.join(inner)}{tail}"
            break
    probe[at + 1] = ";".join(parts)
    return probe, ""


def observe(command: list[str], report: Report, why: str,
            points: list[str] | None = None) -> list[Extent]:
    """Run one probe command and return the extent at each observation point.

    ``ashowinfo`` logs under the instance it belongs to (``Parsed_ashowinfo_0``,
    ``_1``, …), created in chain order, so bucket *k* is the *k*-th point named in
    ``points``; the counts themselves are checked below against what came out of
    the render, and a missing bucket is reported as an extent that could not be
    observed.
    """
    where = points or list(PROBE_POINTS)
    proc = subprocess.run(command, capture_output=True, timeout=1800, check=False)
    if proc.returncode != 0:
        report.check(False, f"probe {why}",
                     f"ffmpeg exited {proc.returncode}: "
                     f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
        return []
    seen: dict[int, list[tuple[float, int]]] = {}
    for line in proc.stderr.decode(errors="replace").splitlines():
        found = ASHOWINFO.search(line)
        if found is None:
            continue
        instance, pts, samples = found.groups()
        try:
            seen.setdefault(int(instance), []).append((float(pts), int(samples)))
        except ValueError:
            continue
    extents: list[Extent] = []
    for instance in sorted(seen):
        rows = seen[instance]
        extents.append(Extent(frames=len(rows), samples=sum(row[1] for row in rows),
                              first_pts=rows[0][0], last_pts=rows[-1][0],
                              last_frame=rows[-1][1]))
    if len(extents) < len(where):
        missing = where[len(extents):]
        report.check(False, f"observe {why}",
                     f"only {len(extents)} of {len(where)} points logged audio; "
                     f"no extent can be reported for {', '.join(missing)}")
    return extents


def late_project(source: StreamSource, clip_in: F, clip_out: F, rate: F) -> Project:
    """One audio track with one clip over ``[clip_in, clip_out)`` of the source."""
    project = Project(output=OutputSettings(64, 64, F(25), SAMPLE_RATE, "mono"))
    project = RegisterSourceCommand(source).apply(project)
    project = project.with_tracks((Track("a", TrackKind.AUDIO, "A1"),))
    return AddClipCommand(
        source.asset_id, source.stream_index, "a", ZERO, source_in=clip_in,
        source_out=clip_out, rate=rate, clip_id="a",
    ).apply(project)


def measure_range(project: Project, media: Path, destination: Path, kind: str, codec: str,
                  rate: F, start: F, stop: F, report: Report,
                  commands: list[tuple[str, list[str]]]) -> LateRow | None:
    """One short range: the product command, its wall clock, and its two extents."""
    plan = build_plan(project, start, stop)
    sources = {(item.asset_id, item.stream_index): item for item in project.sources}
    job = build_job(plan, {"src": media}, sources, destination, "ffmpeg",
                    preset=MEASURE_PRESET)
    commands.append((f"{kind} {codec} {rate}", job.args))
    began = time.perf_counter()
    proc = subprocess.run(job.args, capture_output=True, timeout=1800, check=False)
    seconds = time.perf_counter() - began
    if proc.returncode != 0:
        report.check(False, f"render the {kind} {codec} {rate} range",
                     f"ffmpeg exited {proc.returncode}: "
                     f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
        return None
    try:
        produced = len(decode_samples(destination))
    except RuntimeError as exc:
        report.check(False, f"decode the {kind} {codec} {rate} range output", str(exc))
        return None
    row = LateRow(kind=kind, codec=codec, rate=rate, seek=F(job.args[job.args.index("-ss") + 1]),
                  read=F(job.args[job.args.index("-t") + 1]) if "-t" in job.args else None,
                  cap="-", cut="-", plan_samples=plan.total_samples, produced=produced,
                  graph_in=-1, at_cut=-1, read_seconds=float("nan"), seconds=seconds)
    chain = audio_chain(job.args)
    if chain is not None:
        trims = [piece for piece in chain[1] if piece.startswith("atrim=start_sample=")]
        if trims:
            row.cap = trims[0].partition("end_sample=")[2]
            head, _, tail = trims[-1].removeprefix("atrim=start_sample=").partition(
                ":end_sample=")
            row.cut = f"{head}:{tail}"
    probe, why = probe_command(job.args)
    if probe is None:
        report.check(False, f"probe the {kind} {codec} {rate} range", why)
        return row
    extents = observe(probe, report, f"{kind} {codec} {rate}")
    if len(extents) >= 1:
        row.graph_in = extents[0].samples
        row.read_seconds = extents[0].span_seconds
    if len(extents) >= 2:
        row.at_cut = extents[1].samples
    if row.at_cut >= 0 and row.at_cut < produced:
        report.finding(f"{kind} {codec} {rate}: only {row.at_cut} samples were observed "
                       f"upstream of the range cut but {produced} came out of the render, "
                       "so an observation point is not where it was put")
    return row


def read_reference(codec: str, media: Path, position: int, shapes: list[tuple[str, F, F]],
                   report: Report, commands: list[tuple[str, list[str]]]) -> None:
    """What reading *this much* of this file costs, with no composition in the way.

    Only the input bounds and one pass-through counter are involved: this prices
    the codec layer alone, so the same material can be read at the bounds the
    product asks for and at range-local bounds. It is not a product path — see
    ``limit_lines`` for what that would cost in fidelity.
    """
    for label, seek, read in shapes:
        command = ["ffmpeg", "-hide_banner", "-loglevel", "info", "-nostdin",
                   "-ss", decimal(seek), "-t", decimal(read), "-i", str(media),
                   "-filter_complex", f"[0:a:{position}]ashowinfo[a]", "-map", "[a]",
                   "-vn", "-f", "null", "-"]
        commands.append((f"read {label} {codec}", command))
        began = time.perf_counter()
        extents = observe(command, report, f"read {label} {codec}", ["decoded"])
        seconds = time.perf_counter() - began
        if not extents:
            continue
        report.line(f"  {codec:<4} {label:<16} -ss {decimal(seek)} -t {decimal(read)}: "
                    f"decoded {extents[0].samples} samples over "
                    f"{extents[0].span_seconds:.3f} s of the stream in {seconds:.3f} s")


def late_tables(rows: list[LateRow], report: Report) -> None:
    report.line(f"{'kind':<14} {'codec':<4} {'rate':<6} {'-ss':>9} {'-t':>9} "
                f"{'cap end':>9} {'cut start:end':>19} {'plan samp':>9} {'out samp':>8} "
                f"{'graph in':>9} {'at cut':>9} {'read s':>7} {'wall s':>7}")
    for row in rows:
        report.line(f"{row.kind:<14} {row.codec:<4} {row.rate!s:<6} "
                    f"{float(row.seek):>9.3f} "
                    f"{float(row.read) if row.read is not None else float('nan'):>9.3f} "
                    f"{row.cap:>9} {row.cut:>19} "
                    f"{row.plan_samples:>9} {row.produced:>8} {row.graph_in:>9} "
                    f"{row.at_cut:>9} {row.read_seconds:>7.3f} {row.seconds:>7.3f}")


LATE_HEADER_NOTES = (
    "columns: -ss/-t = the input bounds the product command asks for, and cap end / cut "
    "start:end = the sample bounds inside the chain: all four are bounds, not "
    "measurements; they say what was asked for, not what was decoded. plan samp = the "
    "plan's samples for the range; out samp = samples decoded out of the rendered range; "
    "graph in = samples the decoder delivered into the graph, counted by a pass-through "
    "counter at the chain input; at cut = samples that reached the chain's final range "
    "cut, i.e. what the resample/tempo stages processed, including any silence ``apad`` "
    "invented; read s = span of those decoded frames on the graph's own time axis; wall "
    "s = the unprefixed render's wall clock."
)


def late_attribution(rows: list[LateRow], report: Report) -> None:
    """Where the work comes from, stated one factor at a time."""
    by_key = {(row.kind, row.codec, row.rate): row for row in rows}

    report.line("attribution - the same clip and the same input bounds with the range "
                "moved: what the chain reads and processes is set by where the range cut "
                "sits, not by how long the range is:")
    for codec in [name for name, _codec, _extra in CODECS]:
        for rate in RATES:
            early = by_key.get(("whole early", codec, rate))
            late = by_key.get(("whole late", codec, rate))
            if early is None or late is None:
                report.check(False, f"early/late pair {codec} {rate}", "row not measured")
                continue
            report.line(f"  {codec:<4} rate {rate!s:<6} early range: {early.graph_in} "
                        f"samples in, {early.at_cut} processed, {early.seconds:.3f} s; "
                        f"late range: {late.graph_in} in, {late.at_cut} processed, "
                        f"{late.seconds:.3f} s; identical input bounds "
                        f"(-ss {decimal(early.seek)} -t {decimal(early.read or ZERO)}) in "
                        f"both commands: "
                        f"{early.seek == late.seek and early.read == late.read}")

    report.line()
    report.line("attribution - wasted work per short range (processed upstream of the "
                "range cut, then thrown away by it):")
    for row in rows:
        if row.at_cut < 0 or row.graph_in < 0:
            continue
        wasted = row.at_cut - row.produced
        report.line(f"  {row.kind:<14} {row.codec:<4} rate {row.rate!s:<6}: "
                    f"{row.at_cut} samples processed to produce {row.produced}, "
                    f"{wasted} discarded after processing "
                    f"({(wasted / row.at_cut * 100) if row.at_cut else 0:.1f}% of the "
                    f"processed audio; decoded extent {row.graph_in} samples = "
                    f"{row.read_seconds:.3f} s of the stream)")

    report.line()
    report.line("attribution - codec read, isolated at rate 1 with no atempo stage in "
                "the graph (same bounds, same range, only the codec differs):")
    baseline = by_key.get(("whole late", "pcm", F(1)))
    for codec, _codec_name, _extra in CODECS:
        row = by_key.get(("whole late", codec, F(1)))
        if row is None:
            report.check(False, f"read effect {codec}", "row not measured")
            continue
        report.line(f"  {codec:<4}: {row.graph_in} samples in {row.read_seconds:.3f} s of "
                    f"stream, {row.seconds:.3f} s wall; against pcm at the same bounds "
                    f"{(row.seconds - baseline.seconds) if baseline else float('nan'):+.3f} s")

    report.line()
    report.line("attribution - tempo state, isolated on the pcm source where there is no "
                "codec read to confuse it with (same clip, same late range):")
    identity = by_key.get(("whole late", "pcm", F(1)))
    for rate in RATES[1:]:
        row = by_key.get(("whole late", "pcm", rate))
        if row is None or identity is None:
            report.check(False, f"tempo effect {rate}", "row not measured")
            continue
        report.line(f"  rate {rate!s:<6}: decoded {row.graph_in} samples (rate 1 decoded "
                    f"{identity.graph_in}), {row.at_cut} processed through the tempo stages, "
                    f"{row.seconds:.3f} s wall against {identity.seconds:.3f} s at rate 1")

    report.line()
    report.line("attribution - a clip that starts late in the source (input seek is late, "
                "rate 1, no tempo stage):")
    for codec, _codec_name, _extra in CODECS:
        start = by_key.get(("clip@90 early", codec, F(1)))
        late = by_key.get(("clip@90 late", codec, F(1)))
        if start is None or late is None:
            report.check(False, f"seek pair {codec}", "rows not measured")
            continue
        slice_samples = int((LATE_SECONDS - LATE_CLIP_IN) * SAMPLE_RATE)
        report.line(f"  {codec:<4}: clip [{decimal(LATE_CLIP_IN)}, "
                    f"{LATE_SECONDS}) s, -ss {start.seek}: early range decoded "
                    f"{start.graph_in} samples in {start.read_seconds:.3f} s "
                    f"({start.seconds:.3f} s wall), late range decoded {late.graph_in} "
                    f"samples in {late.read_seconds:.3f} s ({late.seconds:.3f} s wall); "
                    f"the clip's own slice is {slice_samples} samples, so the read over "
                    f"it is {max(0, late.graph_in - slice_samples)} samples and the part "
                    f"the input seek discarded is not observable from the graph at all")


def late_limits(report: Report) -> None:
    for line in [
        "what this is not:",
        "  not a measurement of what an input seek decoded and threw away: the counter "
        "sits downstream of the seek, so frames FFmpeg discarded to land on ``-ss`` are "
        "invisible here and only the ``-ss`` value itself is known; that is why the read "
        "reference below prices whole-file and range-local reads separately",
        "  not a measurement of the tempo stage's internal work: what is counted is the "
        "audio that reaches the range cut, so an atempo stage's own windowing cost shows "
        "up as wall time, not as a sample count",
        "  not a measurement of bytes read or of decoder CPU per frame: no per-process IO "
        "sampling is done here, so a codec's seek granularity is only visible through the "
        "samples that came out and the wall clock",
        "  not the product's own repeated work, only its shape: the exporter chunks a "
        "plan only past MAX_ITEMS_PER_GRAPH and the preview cache keys on the range, so "
        "each chunk and each new preview range is a separate FFmpeg child; the chunk "
        "sequence below reproduces that by running separate children, it does not run the "
        "exporter or the preview cache",
        "  the read reference is a bare decode with the same input bounds and no "
        "composition, no resample, no tempo and no encode: it prices the codec layer "
        "alone and implements nothing",
        "  one audio track, one clip, 64x64/25 black picture, mono, 48 kHz in and out, "
        f"{LATE_SECONDS} s of synthetic source: no film, no picture stream, no "
        "multi-track mix",
    ]:
        report.line(line)


def measure_late(root: Path, report: Report) -> int:
    """The early/late/repeated cost of today's whole-clip audio build."""
    directory = root / "late"
    directory.mkdir(exist_ok=True)
    renders = directory / "renders"
    renders.mkdir(exist_ok=True)
    built = build_long_inputs(directory, report)
    if not built:
        report.check(False, "build the long input fixtures", "no codec file was produced")
        return 0
    report.line(f"long fixture  {SAMPLE_RATE} Hz mono, {LATE_SECONDS} s: 2 s tones cycling "
                f"{', '.join(str(frequency) for _s, _e, frequency in SECTIONS)} Hz, one "
                "impulse every 6 s from 3 s; ranges are "
                f"{decimal(LATE_RANGE)} s at the start and at the end of the clip")
    commands: list[tuple[str, list[str]]] = []
    rows: list[LateRow] = []
    positions: dict[str, int] = {}
    for codec, media in built:
        source = audio_source(media, report)
        if source is None:
            continue
        positions[codec] = source.stream_position
        clip_end = source.origin + LATE_SECONDS
        for rate in RATES:
            project = late_project(source, source.origin, clip_end, rate)
            full = build_plan(project).output_end
            for kind, (start, stop) in (("whole early", (ZERO, LATE_RANGE)),
                                        ("whole late", (full - LATE_RANGE, full))):
                row = measure_range(project, media,
                                    renders / f"{kind}_{codec}_{slug(rate)}.mkv",
                                    kind, codec, rate, start, stop, report, commands)
                if row is not None:
                    rows.append(row)
        # the seek axis, deliberately at rate 1: no atempo stage, so a difference
        # between codecs here can only be the codec's own read
        clip = late_project(source, source.origin + LATE_CLIP_IN, clip_end, F(1))
        full = build_plan(clip).output_end
        for kind, (start, stop) in (("clip@90 early", (ZERO, LATE_RANGE)),
                                    ("clip@90 late", (full - LATE_RANGE, full))):
            row = measure_range(clip, media, renders / f"{kind}_{codec}.mkv", kind, codec,
                                F(1), start, stop, report, commands)
            if row is not None:
                rows.append(row)

    report.line("\n== repeated work: the same late command again, and a late chunk sequence")
    pcm = next(((codec, media) for codec, media in built if codec == "pcm"), None)
    if pcm is None:
        report.check(False, "the pcm long fixture", "needed to separate read from tempo")
        return len(rows)
    codec, media = pcm
    source = audio_source(media, report)
    if source is None:
        return len(rows)
    project = late_project(source, source.origin, source.origin + LATE_SECONDS, F(1))
    full = build_plan(project).output_end
    start, stop = full - LATE_RANGE, full
    plan = build_plan(project, start, stop)
    sources = {(item.asset_id, item.stream_index): item for item in project.sources}
    job = build_job(plan, {"src": media}, sources, renders / "repeat.mkv", "ffmpeg",
                    preset=MEASURE_PRESET)
    times: list[float] = []
    for _ in range(LATE_REPEATS):
        began = time.perf_counter()
        proc = subprocess.run(job.args, capture_output=True, timeout=1800, check=False)
        seconds = time.perf_counter() - began
        if proc.returncode != 0:
            report.check(False, "re-render the late range",
                         f"ffmpeg exited {proc.returncode}: "
                         f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
            break
        times.append(seconds)
    report.line(f"  the identical late command (same argv, {decimal(LATE_RANGE)} s out of a "
                f"{LATE_SECONDS} s clip) run {len(times)} times in a row: "
                f"{', '.join(f'{value:.3f} s' for value in times)}; nothing in this path "
                "carries decoded or processed audio from one child to the next")

    edge = full - LATE_RANGE * LATE_CHUNKS
    span = measure_range(project, media, renders / "span.mkv", "span pass", codec, F(1),
                         edge, full, report, commands)
    if span is not None:
        rows.append(span)
    chunks: list[LateRow] = []
    for index in range(LATE_CHUNKS):
        piece_start = edge + LATE_RANGE * index
        row = measure_range(project, media, renders / f"chunk{index}.mkv",
                            f"chunk {index}", codec, F(1), piece_start,
                            piece_start + LATE_RANGE, report, commands)
        if row is not None:
            chunks.append(row)
    rows.extend(chunks)
    if chunks and span is not None:
        processed = sum(row.at_cut for row in chunks)
        decoded = sum(row.graph_in for row in chunks)
        report.line(f"  {len(chunks)} adjacent {decimal(LATE_RANGE)} s ranges covering "
                    f"[{decimal(edge)}, {decimal(full)}) rendered as separate children: "
                    f"{processed} samples processed and {decoded} decoded in total for "
                    f"{sum(row.produced for row in chunks)} samples of output, against "
                    f"{span.at_cut} processed and {span.graph_in} decoded for one pass over "
                    f"the same [{decimal(edge)}, {decimal(full)}) range")
        for row in chunks:
            report.line(f"    {row.kind}: -ss {decimal(row.seek)} "
                        f"-t {decimal(row.read) if row.read is not None else '-'}, "
                        f"{row.graph_in} decoded, {row.at_cut} processed, "
                        f"{row.produced} produced, {row.seconds:.3f} s")

    report.line("\n== read reference: the same material at the bounds the product asks "
                "for, and at range-local bounds (codec layer only, nothing implemented)")
    for codec_name, media in built:
        if codec_name not in positions:
            continue
        read_reference(codec_name, media, positions[codec_name], [
            (f"whole clip ({LATE_SECONDS} s)", ZERO, LATE_SECONDS + AUDIO_READ_OVERREAD),
            (f"clip head, {decimal(LATE_RANGE)} s", ZERO, LATE_RANGE + AUDIO_READ_OVERREAD),
            (f"range-local, {decimal(LATE_RANGE)} s", LATE_SECONDS - LATE_RANGE,
             LATE_RANGE + AUDIO_READ_OVERREAD),
        ], report, commands)

    report.line()
    late_tables(rows, report)
    report.line()
    report.line(LATE_HEADER_NOTES)
    report.line()
    late_attribution(rows, report)
    report.line()
    late_limits(report)
    report.line()
    report.line("commands actually run (the probe variants differ only in -loglevel and "
                "the inserted pass-through counters):")
    seen: set[str] = set()
    for kind, command in commands:
        text = " ".join(command)
        if text in seen:
            continue
        seen.add(text)
        report.line(f"  {kind}\n    {text}")
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "TASK_28 audio join fidelity (one pass against joined ranges) and TASK_28a "
            "late-range cost (what a short range actually decodes and processes), at "
            "rates 1, 25/24 and 24/25, for PCM, AAC and AC3 sources (measurement only)"
        )
    )
    parser.add_argument("--joins", action="store_true",
                        help="run the join-fidelity table (the fixture self-check always runs)")
    parser.add_argument("--late", action="store_true",
                        help="run the early/late/repeated cost table on the long fixture")
    parser.add_argument("--keep", action="store_true",
                        help="leave the rendered range files in the scratch area")
    args = parser.parse_args(argv)

    report = Report()
    report.line("TASK_28 audio join fidelity / TASK_28a late-range cost - measured "
                "values, no new tolerance")
    report.line(f"command       PYTHONPATH={os.environ.get('PYTHONPATH', '<unset>')} "
                f"{sys.executable} {' '.join(sys.argv)}")
    report.line(f"settings      {SAMPLE_RATE} Hz mono, 6 s fixture, join at {SPLIT} s "
                f"(output sample {int(SPLIT * SAMPLE_RATE)}), rates "
                f"{', '.join(str(rate) for rate in RATES)}, input codecs "
                f"{', '.join(name for name, _codec, _extra in CODECS)} in Matroska, "
                f"fade case {FADE_IN} in / {FADE_OUT} out, measurement preset "
                f"{MEASURE_PRESET.audio_codec}")
    report.line(f"interpreter   {platform.python_version()} on {sys.executable}")
    report.line(f"platform      {platform.system()} {platform.release()} "
                f"{platform.machine()}")
    report.line(f"media tools   {check_media_tools().diagnostic()}")

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        report.check(False, "ffmpeg/ffprobe on PATH", "nothing can be rendered")
        return 1

    root = scratch_root()
    report.line(f"\nscratch       {root} (fixture and range files; nothing in the "
                "repository is written)")
    built = build_inputs(root, report)
    if not built:
        report.check(False, "build the input fixtures", "no codec file was produced")
        return 1
    tones = ", ".join(f"{frequency} Hz over [{start}, {end})"
                      for start, end, frequency in SECTIONS)
    report.line(f"fixture       {MASTER_SAMPLES} samples written by this script: tones "
                f"{tones}, impulses at samples {list(IMPULSES)}")
    try:
        reference = decode_samples(root / "master.wav")
    except RuntimeError as exc:
        report.check(False, "decode the master fixture", str(exc))
        return 1
    report.check(len(reference) == MASTER_SAMPLES and
                 all(reference[mark] > IMPULSE_AMPLITUDE / 2 for mark in IMPULSES),
                 "the master fixture round-trips through its own file",
                 f"decoded {len(reference)} samples, impulse values "
                 f"{[round(reference[mark], 4) for mark in IMPULSES]}")

    for codec, path in built:
        fixture_lines(codec, path, audio_source(path, report), reference, report)

    if not (args.joins or args.late):
        report.line("\n(neither --joins nor --late: the join and cost tables were not run)")
        return 1 if report.failures else 0

    joins = 0
    if args.joins:
        rows: list[Row] = []
        renders = root / "ranges"
        renders.mkdir(exist_ok=True)
        report.line("\n== joins: one range render of the whole range against two range "
                    "renders joined, decoded sample for sample")
        began = time.perf_counter()
        for codec, path in built:
            source = audio_source(path, report)
            if source is None:
                continue
            for rate in RATES:
                for fades in (False, True):
                    rows.extend(measure_case(codec, path, source, rate, fades, renders,
                                             report))
        report.line(f"\n{len(rows)} join measurements in {time.perf_counter() - began:.1f} s")
        if not rows:
            report.check(False, "measure any join", "no row was produced")
            return 1
        joins = len(rows)

        report.line()
        print_table(rows, report)
        for text, count in sorted(report.refusals.items()):
            report.finding(f"{text} - observed in {count} cell(s) of the table, so that "
                           "cell has no joined-range measurement to report")
        report.line()
        report.line("columns: plan/samp = the plan's samples for the whole range and the "
                    "samples decoded out of the joined ranges; worst/rms = sample deviation "
                    "from the single pass over the whole overlap, dB against the signal's own "
                    f"rms; join+-480 = worst deviation within 480 samples of the join; shift = "
                    f"the integer sample shift (up to +-{MAX_ALIGN_SHIFT}) at which the joined "
                    "output best lines up with the single pass, so a seek offset shows up "
                    "here - with the sample counts equal, a nonzero shift means the samples "
                    "are not in the same place, not that samples were lost, and a lost or "
                    "invented run would show in plan/samp first; zeros len@start = longest "
                    "run of exactly-zero samples and where it starts, single pass / joined "
                    "(a codec's priming silence sits at 0, an invented silence in the middle "
                    "would lengthen the second number); step at join = largest sample-to-"
                    "sample step across the join sample, single/joined, which is what a "
                    "discontinuity clicks as; tone = the loudest tone in the 0.1 s after the "
                    "join, single/joined.")
        report.line(f"reference tolerances, all pre-existing: chunk-boundary "
                    f"{CHUNK_JOIN_EXACT} (tests/test_render_audio_timing.py), per-sample fade "
                    f"{FADE_SAMPLE_TOLERANCE}, exporter sample count +{PADDING_SAMPLES}/-1 "
                    f"(render/exporter.py), pcm_s16le intermediate step "
                    f"{INTERMEDIATE_STEP:.2e}")
        report.line()
        attribute(rows, report)
        report.line()
        for line in limits_lines():
            report.line(line)

    late = 0
    if args.late:
        report.line("\n== late work: what one short range at the start and at the end of a "
                    "long clip actually decodes and processes")
        began = time.perf_counter()
        late = measure_late(root, report)
        report.line(f"\n{late} late measurements in {time.perf_counter() - began:.1f} s")

    if not args.keep:
        for directory in (root / "ranges", root / "late" / "renders"):
            directory.mkdir(exist_ok=True)
            for path in directory.glob("*.mkv"):
                path.unlink(missing_ok=True)
    report.line(f"\nMEASURED: {joins} join rows, {late} late rows, {report.findings} "
                "finding(s) printed above; exit status measures whether the measurements "
                "ran, not what they said")
    return 1 if report.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
