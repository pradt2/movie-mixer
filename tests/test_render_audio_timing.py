"""Audio slice extent, resampling and fades, measured on decoded PCM (TASK_11).

Every expectation here is measured on the *decoded output samples*, at both ends
of a contribution, because container duration cannot tell a full two seconds of
sound from one second of sound plus one second of silence. It also cannot tell a
promise the graph states from a promise FFmpeg's format negotiation happens to
keep, which is what the previous chain depended on (see
``tests/test_render_graph.py``).

Sources are lossless PCM (no encoder delay, no codec padding); the delivery path
(AAC) is measured separately with an explicit, documented tolerance.
"""

from __future__ import annotations

import math
import re
import subprocess
from array import array
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from media_fixtures import HAS_FFMPEG
from video_editor.core.commands import (
    AddClipCommand,
    RegisterSourceCommand,
    SetFadesCommand,
    SetGainCommand,
)
from video_editor.core.model import OutputSettings, Project, StreamSource, Track, TrackKind
from video_editor.media.ffprobe import probe_file
from video_editor.render.graph import (
    LOSSLESS_INTERMEDIATE,
    CodecPreset,
    build_job,
)
from video_editor.render.plan import build_plan

F = Fraction
FPS = F(25)
#: The lossless intermediate again, but with 32-bit float sound: measured through
#: 16-bit samples every level sits on a 1/65536 grid, which is the same size as
#: the fade error being asked about, so the question would be unanswerable.
FLOAT_PCM = replace(LOSSLESS_INTERMEDIATE, audio_codec="pcm_f32le")
# three 2-second blocks, each a distinct tone: "before", "inside", "after" the
# interval a clip selects, so both the extent and any leak are measurable
SECTIONS = (330, 660, 990)
SECTION_SECONDS = F(2)
TOTAL_SECONDS = SECTION_SECONDS * len(SECTIONS)

#: How far a chunked render may deviate from a single one. Each chunk rebuilds a
#: clip from that clip's own start and cuts the range afterwards, so for lossless
#: PCM sources the joined samples are identical: the measured worst difference at
#: rates 1, 25/24 and 24/25 is exactly 0. A lossy source can differ at a seek
#: point, which is why the *documented* promise in docs/architecture.md is a
#: bounded tolerance rather than bit-exactness.
CHUNK_JOIN_EXACT = 0.0

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="requires ffmpeg fixtures")


def run(args: list[str]) -> subprocess.CompletedProcess:
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", *args],
                          capture_output=True, timeout=180)
    assert proc.returncode == 0, proc.stderr.decode()[:800]
    return proc


# ---------------------------------------------------------------- fixtures


def sectioned_source(tmp_path: Path, rate: int, name: str | None = None) -> Path:
    """Lossless PCM: 330 Hz, then 660 Hz, then 990 Hz, two seconds each."""
    out = tmp_path / (name or f"sections_{rate}.wav")
    args: list[str] = []
    for frequency in SECTIONS:
        args += ["-f", "lavfi",
                 "-i", f"sine=frequency={frequency}:duration=2:sample_rate={rate}"]
    args += [
        "-filter_complex",
        f"[0:a][1:a][2:a]concat=n=3:v=0:a=1,aresample={rate}[a]",
        "-map", "[a]", "-c:a", "pcm_s16le", str(out),
    ]
    run(args)
    return out


def audio_source(path: Path, asset_id: str = "src") -> StreamSource:
    """The stream record the UI would register after probing this file."""
    result = probe_file(path)
    assert result.ok, result.error
    metadata = result.metadata
    assert metadata is not None
    audio = next(stream for stream in metadata.streams if stream.kind.value == "audio")
    assert audio.bounds_known, "fixture must have reliable bounds"
    # the same translation the window performs when a stream is placed
    return StreamSource(
        asset_id=asset_id, stream_index=audio.stream_index, kind=TrackKind.AUDIO,
        origin=audio.origin, end=audio.end_time,
        conservative_end=audio.bounds_are_conservative, sample_rate=audio.sample_rate,
        channel_layout=audio.channel_layout,
        stream_position=metadata.position_of(audio.stream_index),
        input_start=metadata.container_start or F(0),
    )


def one_clip_project(
    source: StreamSource, out_rate: int, source_in: F, source_out: F, at: F,
    rate: F | None = None, layout: str = "mono",
) -> Project:
    """One audio clip, placed at ``at``, selecting [source_in, source_out)."""
    rate = F(1) if rate is None else rate
    project = Project(output=OutputSettings(64, 64, FPS, out_rate, layout))
    project = RegisterSourceCommand(source).apply(project)
    project = project.with_tracks((Track("a", TrackKind.AUDIO, "A1"),))
    return AddClipCommand(
        source.asset_id, source.stream_index, "a", at, source_in=source_in,
        source_out=source_out, rate=rate, clip_id="a",
    ).apply(project)


def render_exact(
    project: Project, paths: dict[str, Path], destination: Path,
    start: Fraction | None = None, end: Fraction | None = None,
    preset: CodecPreset = LOSSLESS_INTERMEDIATE,
) -> Path:
    """Render losslessly, so samples can be counted exactly.

    FFV1 + PCM has no encoder delay and no tail padding: what the graph produced
    is what the file holds, which is what makes a sample-exact assertion
    meaningful. The delivery path is covered by the AAC tests in
    ``tests/test_render_ffmpeg_features.py``. Pass ``FLOAT_PCM`` when the
    measurement must not be limited by the intermediate's 16-bit sample grid.
    """
    plan = build_plan(project, start if start is not None else F(0), end)
    sources = {(s.asset_id, s.stream_index): s for s in project.sources}
    job = build_job(plan, paths, sources, destination, "ffmpeg", preset=preset)
    proc = subprocess.run(job.args, capture_output=True, timeout=300)
    assert proc.returncode == 0, proc.stderr.decode()[:800]
    return destination


# ------------------------------------------------------------------ measuring


def audio_samples(path: Path, start_sample: int, count: int, rate: int) -> list[float]:
    """Mono float samples ``[start_sample, start_sample+count)`` of the output.

    Selected by sample index after decoding: an input ``-ss`` would land on the
    nearest seek point and measure the wrong window.
    """
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-vn",
         "-af", f"atrim=start_sample={start_sample}:end_sample={start_sample + count},"
                f"asetpts=PTS-STARTPTS",
         "-ac", "1", "-ar", str(rate), "-f", "f32le", "-"],
        capture_output=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr.decode()[:800]
    return list(array("f", proc.stdout))


def goertzel(samples: list[float], frequency: float, rate: int) -> float:
    """Normalised magnitude at one frequency (pure Python, tolerance-driven)."""
    if not samples:
        return 0.0
    omega = 2 * math.pi * frequency / rate
    coeff = 2 * math.cos(omega)
    s1 = s2 = 0.0
    for sample in samples:
        s0 = sample + coeff * s1 - s2
        s1, s2 = s0, s1
    return math.sqrt(max(0.0, s1 * s1 + s2 * s2 - coeff * s1 * s2)) / len(samples)


def rms(samples: list[float]) -> float:
    if not samples:
        return 0.0
    return math.sqrt(sum(sample * sample for sample in samples) / len(samples))


def tone_here(samples: list[float], rate: int) -> tuple[int, float]:
    """Which section tone this window holds, and how strongly."""
    scored = {frequency: goertzel(samples, float(frequency), rate) for frequency in SECTIONS}
    best = max(scored, key=lambda key: scored[key])
    return best, scored[best]


def window(path: Path, rate: int, start_sample: int, count: int) -> tuple[int, float, float]:
    """(dominant tone, its magnitude, level) for one output window."""
    samples = audio_samples(path, start_sample, count, rate)
    tone, magnitude = tone_here(samples, rate)
    return tone, magnitude, rms(samples)


# --------------------------------------------------------------------- extent


@pytest.mark.parametrize("source_rate", [44100, 48000, 96000])
@pytest.mark.parametrize("out_rate", [44100, 48000])
@pytest.mark.parametrize("rate", [F(1), F(25, 24)])
def test_a_selection_is_heard_throughout_its_whole_extent(
    tmp_path, source_rate, out_rate, rate
):
    """Every output sample of the clip must come from the selected source range.

    The previous chain wrote one sample-count cap and left it ambiguous *which*
    samples it counted — source-rate or output-rate — because it never stated
    where the sample-rate conversion happened. FFmpeg 8.1.3 happened to resample
    first for these PCM sources, so the extent was right (verified by rendering
    the same cases at ``6a09c8b``); this test locks the promise that the chunked
    exporter, the preview cache and every later task rely on, at the start,
    middle and end of the contribution rather than only in the middle.
    """
    media = sectioned_source(tmp_path, source_rate)
    source = audio_source(media)
    source_in, source_out = source.origin + F(2), source.origin + F(4)  # the 660 Hz block
    project = one_clip_project(source, out_rate, source_in, source_out, F(0), rate=rate)
    clip = project.clips[0]

    out = tmp_path / "exact.mkv"
    render_exact(project, {"src": media}, out)

    plan = build_plan(project)
    item = plan.audio_items[0]
    assert item.samples == int(clip.output_duration * out_rate)  # the plan promise

    quarter = max(1, item.samples // 4)
    for label, start in (
        ("first samples", 0),
        ("middle samples", item.samples // 2 - quarter // 2),
        ("last samples", item.samples - quarter),
    ):
        tone, magnitude, level = window(out, out_rate, start, quarter)
        assert tone == 660, f"{label}: expected the selected 660 Hz block, heard {tone} Hz"
        assert magnitude > 0.05, f"{label}: selected audio too quiet (magnitude {magnitude})"
        assert level > 0.05, f"{label}: no signal at all in {label} (rms {level})"


@pytest.mark.parametrize("source_rate", [44100, 96000])
def test_nothing_outside_the_selection_leaks_into_the_following_gap(
    tmp_path, source_rate
):
    """The material after ``source_out`` belongs to nobody; a gap stays silent.

    A contribution that reads past its own end does not just lengthen itself: it
    plays *over* the timeline after it, which is how the old graph behaved.
    """
    media = sectioned_source(tmp_path, source_rate)
    source = audio_source(media)
    source_in = source.origin + F(2)
    source_out = source.origin + F(3)  # half of the 660 Hz block
    project = one_clip_project(source, 48000, source_in, source_out, F(0))
    out = tmp_path / "gap.mkv"
    render_exact(project, {"src": media}, out)

    plan = build_plan(project)
    item = plan.audio_items[0]
    after = window(out, 48000, item.end_sample, 48000 // 2)  # the 0.5 s right after
    assert after[2] < 1e-3, f"material leaked past source_out: rms={after[2]:.6f} " \
                            f"(heard {after[0]} Hz)"
    before = window(out, 48000, item.end_sample + 48000 // 2, 48000 // 2)
    assert before[2] < 1e-3, f"leak continued: rms={before[2]:.6f}"


# ------------------------------------------------------- sample-accurate fades


def dc_source(tmp_path: Path, rate: int = 48000, seconds: int = 6) -> Path:
    """A constant signal of known value, so a fade's shape can be read per sample."""
    out = tmp_path / f"dc_{rate}.wav"
    run(["-f", "lavfi", "-i", f"aevalsrc=0.5:duration={seconds}:sample_rate={rate}",
         "-c:a", "pcm_f32le", str(out)])
    return out


def offset_source(tmp_path: Path, rate: int, offset: F) -> Path:
    """The sectioned tones on a timeline that starts at ``offset``, lossless."""
    base = sectioned_source(tmp_path, rate)
    out = tmp_path / f"offset_{rate}_{offset.numerator}_{offset.denominator}.mkv"
    run(["-itsoffset", str(float(offset)), "-i", str(base), "-c:a", "pcm_s24le", str(out)])
    return out


def decoded_sample_count(path: Path) -> int:
    """How many samples per channel the produced file really decodes to."""
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-vn", "-ac", "1",
         "-f", "f32le", "-"], capture_output=True, timeout=300)
    assert proc.returncode == 0, proc.stderr.decode()[:400]
    return len(array("f", proc.stdout))


def test_a_short_fade_is_a_straight_line_at_sample_resolution(tmp_path):
    """40 ms of fade-in is 1920 samples of ramp, not one step per filter frame.

    ``volume=…:eval=frame`` recomputed the level once per *filter frame* — a whole
    buffer of samples. Measured on the previous chain, a 40 ms fade of a constant
    signal came out as exactly two levels (0.0, then 0.5 from sample 4096), a
    worst per-sample error of 0.427 of full scale: the fade existed only as one
    step at a buffer boundary. The domain envelope (``core.model.envelope_gain``)
    says the k-th sample of a ramp of N is scaled by k/N, so that is what is
    asserted here, sample by sample.
    """
    media = dc_source(tmp_path)
    source = audio_source(media)
    project = one_clip_project(source, 48000, source.origin, source.origin + F(2), F(0))
    project = SetFadesCommand("a", F(2, 50), F(0)).apply(project)  # 40 ms in
    out = tmp_path / "fade_in.mkv"
    render_exact(project, {"src": media}, out, preset=FLOAT_PCM)

    item = build_plan(project).audio_items[0]
    assert item.fade_in_samples == 1920, "40 ms at 48 kHz is 1920 samples"
    head = audio_samples(out, 0, item.fade_in_samples + 240, 48000)
    worst = max(
        abs(sample - 0.5 * index / item.fade_in_samples)
        for index, sample in enumerate(head[: item.fade_in_samples])
    )
    assert worst < 1e-6, f"fade-in is not sample exact: worst error {worst:.8f}"
    assert head[0] == pytest.approx(0.0, abs=1e-9), "the clip's first sample is silent"
    assert head[item.fade_in_samples] == pytest.approx(0.5, abs=1e-6)


def test_a_fade_out_finishes_on_the_clips_last_sample(tmp_path):
    media = dc_source(tmp_path)
    source = audio_source(media)
    project = one_clip_project(source, 48000, source.origin, source.origin + F(2), F(0))
    project = SetFadesCommand("a", F(0), F(1, 50)).apply(project)  # 20 ms out
    out = tmp_path / "fade_out.mkv"
    render_exact(project, {"src": media}, out, preset=FLOAT_PCM)

    item = build_plan(project).audio_items[0]
    ramp, last = item.fade_out_samples, item.clip_samples
    assert ramp == 960
    samples = audio_samples(out, last - ramp - 1, ramp + 1, 48000)
    # samples[0] is the sample just before the ramp: still full level, because the
    # domain envelope only ramps once *remaining* is less than the fade length
    assert samples[0] == pytest.approx(0.5, abs=1e-6)
    worst = max(
        abs(sample - 0.5 * (ramp + 1 - index) / ramp)
        for index, sample in enumerate(samples[1:], start=1)
    )
    assert worst < 1e-6, f"fade-out is not sample exact: worst error {worst:.8f}"
    assert samples[-1] < 1e-3, "the clip's last sample must be at the bottom of the ramp"


@pytest.mark.parametrize("rate", [F(1), F(25, 24), F(24, 25)])
def test_a_range_cut_inside_a_fade_continues_the_ramp(tmp_path, rate):
    """Rendering two ranges and joining them must equal rendering one range.

    The chunked exporter and the preview cache both render sub-ranges, so a fade
    that restarted (or fell silent) at a range boundary would make a preview
    disagree with the export, and a long film's chunks disagree with each other.
    """
    media = dc_source(tmp_path)
    source = audio_source(media)
    project = one_clip_project(source, 48000, source.origin, source.origin + F(4), F(0),
                               rate=rate)
    project = SetFadesCommand("a", F(1), F(1)).apply(project)  # fades the range cuts
    plan = build_plan(project)
    total = plan.total_samples

    whole = tmp_path / "whole.mkv"
    render_exact(project, {"src": media}, whole)
    continuous = audio_samples(whole, 0, total, 48000)
    assert len(continuous) == total

    # a boundary at 0.4 s, in the middle of the 1 s fade-in
    split = F(2, 5)
    first, second = tmp_path / "first.mkv", tmp_path / "second.mkv"
    render_exact(project, {"src": media}, first, F(0), split)
    render_exact(project, {"src": media}, second, split, plan.output_end)
    joined = audio_samples(first, 0, build_plan(project, F(0), split).total_samples, 48000)
    joined += audio_samples(second, 0, build_plan(project, split, plan.output_end).total_samples,
                           48000)
    assert len(joined) == total, (
        f"the two ranges produced {len(joined)} samples for a {total} sample timeline"
    )
    worst = max(abs(a - b) for a, b in zip(continuous, joined, strict=True))
    assert worst <= CHUNK_JOIN_EXACT, (
        f"chunked audio differs from a single render by {worst:.8f} at rate {rate}"
    )


def test_a_retimed_clip_across_a_chunk_boundary_stays_within_tolerance(tmp_path):
    """Long retimed material is rendered in chunks; the joins must not add silence.

    ``atempo`` is stateful, so a chunk boundary in the middle of a retimed clip is
    the one place where sample-for-sample equality cannot be promised. The
    measured deviation is what the exporter documents, not an assumption.
    """
    media = sectioned_source(tmp_path, 96000)
    source = audio_source(media)
    project = one_clip_project(source, 48000, source.origin, source.origin + F(6), F(0),
                               rate=F(25, 24))
    plan = build_plan(project)
    whole = tmp_path / "whole.mkv"
    render_exact(project, {"src": media}, whole)
    continuous = audio_samples(whole, 0, plan.total_samples, 48000)

    boundary = F(1)  # well inside the retimed clip
    first, second = tmp_path / "first.mkv", tmp_path / "second.mkv"
    render_exact(project, {"src": media}, first, F(0), boundary)
    render_exact(project, {"src": media}, second, boundary, plan.output_end)
    first_plan = build_plan(project, F(0), boundary)
    second_plan = build_plan(project, boundary, plan.output_end)
    joined = audio_samples(first, 0, first_plan.total_samples, 48000)
    joined += audio_samples(second, 0, second_plan.total_samples, 48000)

    assert len(joined) == len(continuous), (
        f"chunking changed the sample count: {len(joined)} vs {len(continuous)}"
    )
    worst = max(abs(a - b) for a, b in zip(continuous, joined, strict=True))
    assert worst <= CHUNK_JOIN_EXACT, (
        f"chunked retime deviates by {worst:.8f}; document or fix"
    )
    # no silence anywhere: the whole thing is the 660 Hz block region
    for start in range(0, plan.total_samples - 4800, 4800):
        _tone, _magnitude, level = window(whole, 48000, start, 4800)
        assert level > 0.05, f"hole at {start / 48000:.3f}s in the retimed clip"


def test_staggered_clips_from_different_rates_mix_as_a_plain_sum(tmp_path):
    """The whole TASK_11 surface in one composition.

    Two tracks, source streams at 44.1 kHz and 96 kHz, a stream whose own
    timeline starts at 1 s, fractional placement, a retimed clip, a short fade
    and a half gain — and the checks are made at *both* edges of every
    contribution, on decoded samples.
    """
    a_media = sectioned_source(tmp_path, 44100)
    a = audio_source(a_media, "a")
    b_media = offset_source(tmp_path, 96000, F(1))
    b = audio_source(b_media, "b")
    assert b.origin == F(1), f"fixture needs a nonzero stream origin, got {b.origin}"

    project = Project(output=OutputSettings(64, 64, FPS, 48000, "stereo"))
    project = RegisterSourceCommand(a).apply(project)
    project = RegisterSourceCommand(b).apply(project)
    project = project.with_tracks(
        (Track("a", TrackKind.AUDIO, "A1"), Track("b", TrackKind.AUDIO, "B1"))
    )
    # A: starts at 1/3 s, retimed 25/24, 20 ms fade in, one fifth gain
    project = AddClipCommand(
        "a", a.stream_index, "a", F(1, 3), source_in=a.origin + F(1),
        source_out=a.origin + F(3), rate=F(25, 24), clip_id="a",
    ).apply(project)
    project = SetFadesCommand("a", F(1, 50), F(0)).apply(project)
    project = SetGainCommand("a", F(1, 5)).apply(project)
    # B: the 660 Hz block of a 96 kHz stream that itself starts at 1 s. The gains
    # are deliberately low: summed they stay under full scale, because a mix that
    # overloads is saturated by the sample format and no longer measures cleanly.
    project = AddClipCommand(
        "b", b.stream_index, "b", F(1), source_in=b.origin + F(2),
        source_out=b.origin + F(4), clip_id="b",
    ).apply(project)
    project = SetGainCommand("b", F(2, 5)).apply(project)

    plan = build_plan(project)
    out = tmp_path / "mixed.mkv"
    render_exact(project, {"a": a_media, "b": b_media}, out)
    assert decoded_sample_count(out) == plan.total_samples

    item_a = next(i for i in plan.audio_items if i.clip.id == "a")
    item_b = next(i for i in plan.audio_items if i.clip.id == "b")

    # before A: silence
    _tone, _mag, level = window(out, 48000, 0, 4800)
    assert level < 1e-3, f"something plays before the first clip: rms={level:.6f}"
    # A's first 20 ms: the fade, then the 330 Hz block at half the level
    _tone, _mag, fading = window(out, 48000, item_a.start_sample, 480)  # 10 ms
    _tone, _mag, steady = window(out, 48000, item_a.start_sample + 2400, 4800)
    assert fading < steady / 2, (
        f"A's 20 ms fade-in is not there: 10 ms rms {fading:.5f} vs steady {steady:.5f}"
    )
    tone_a, _mag_a, _level = window(out, 48000, item_a.start_sample + 4800, 4800)
    assert tone_a == 330, f"A should be hearing its 330 Hz block, heard {tone_a} Hz"
    # after A ends, only B's 660 Hz is left, and it is the full level
    _tone, mag_b, _level = window(out, 48000, item_b.end_sample - 4800, 4800)
    tone_after, mag_after, _level = window(out, 48000, item_a.end_sample + 240, 4800)
    assert tone_after == 660, f"B should carry on alone, heard {tone_after} Hz"
    assert mag_b > 0.01 and mag_after > 0.01, "B's contribution is too quiet to measure"
    # and after the last clip: silence, not the rest of either source
    _tone, _mag, tail = window(out, 48000, plan.total_samples, 4800)
    assert tail < 1e-3, f"material past the timeline's end: rms={tail:.6f}"

    # the mix is a plain sum and the clip gain is real: while both run, both
    # tones are present, and the one-fifth-gain clip sits at half the level of the
    # two-fifths one. The window is just after B starts, while A is still in its
    # 330 Hz block.
    overlap = audio_samples(out, item_b.start_sample + 4800, 4800, 48000)
    gained = goertzel(overlap, 330.0, 48000)
    full = goertzel(overlap, 660.0, 48000)
    assert gained > 0.005 and full > 0.005, "one of the two contributions is missing"
    ratio = gained / full
    assert 0.35 < ratio < 0.65, f"the half-gain clip contributes {ratio:.3f} of the other"


# ------------------------------------------------- one track's own sample timeline


def varied_mix(tmp_path: Path) -> tuple[Project, dict[str, Path]]:
    """One short composition holding every placement case at once.

    Track A1 carries **two** clips with a real gap between them, so that track needs
    leading, interior and trailing silence of its own; its first clip is staggered to
    1/3 s, retimed 25/24 and faded, from a 44.1 kHz stream. Track B1 is one clip from a
    96 kHz stream whose own timeline starts at 1 s, overlapping A1 across tracks, and
    closing 3 s before the composition does. Every clip edge lands on a whole number of
    48 kHz output samples, so each position below is an exact integer the clip records
    already state — the expectation is arithmetic, not a measurement of the graph.
    """
    a_media = sectioned_source(tmp_path, 44100)
    a = audio_source(a_media, "a")
    b_media = offset_source(tmp_path, 96000, F(1))
    b = audio_source(b_media, "b")
    assert b.origin == F(1), f"fixture needs a nonzero stream origin, got {b.origin}"

    project = Project(output=OutputSettings(64, 64, FPS, 48000, "stereo"))
    project = RegisterSourceCommand(a).apply(project)
    project = RegisterSourceCommand(b).apply(project)
    project = project.with_tracks(
        (Track("a", TrackKind.AUDIO, "A1"), Track("b", TrackKind.AUDIO, "B1"))
    )
    # A1 clip 1: the 330 Hz block, 2 source seconds -> 48/25 output seconds, so the
    # clip covers output [1/3, 169/75) = samples [16000, 108160)
    project = AddClipCommand(
        "a", a.stream_index, "a", F(1, 3), source_in=a.origin, source_out=a.origin + F(2),
        rate=F(25, 24), clip_id="a1",
    ).apply(project)
    project = SetFadesCommand("a1", F(1, 50), F(0)).apply(project)  # 20 ms in
    project = SetGainCommand("a1", F(1, 5)).apply(project)
    # A1 clip 2: the 990 Hz block at output [5, 6) = samples [240000, 288000), so the
    # same track has a gap of 131840 samples in front of it, and a 40 ms fade out
    # finishing on its last sample
    project = AddClipCommand(
        "a", a.stream_index, "a", F(5), source_in=a.origin + F(4),
        source_out=a.origin + F(5), clip_id="a2",
    ).apply(project)
    project = SetFadesCommand("a2", F(0), F(2, 50)).apply(project)
    # B1: the 660 Hz block of the offset 96 kHz stream at output [1, 3) = samples
    # [48000, 144000), overlapping A1; this track has 144000 samples of trailing silence
    project = AddClipCommand(
        "b", b.stream_index, "b", F(1), source_in=b.origin + F(2),
        source_out=b.origin + F(4), clip_id="b1",
    ).apply(project)
    project = SetGainCommand("b1", F(2, 5)).apply(project)
    return project, {"a": a_media, "b": b_media}


def test_a_tracks_own_gaps_are_exact_silence_at_sample_resolution(tmp_path):
    """Two clips on one track keep their gap; nothing leaks across it.

    The composition ends at 6 s, so the plan promises exactly 288 000 output samples,
    and the lossless intermediate gives back exactly that many. The windows checked
    below are the boundaries themselves: the sample after a clip ends is silent and
    the sample before it is still the clip's tone, which a mix of globally anchored
    copies and a concatenation of the track's own stream must both get right.
    """
    project, paths = varied_mix(tmp_path)
    plan = build_plan(project)
    out = tmp_path / "track_mix.mkv"
    render_exact(project, paths, out)

    items = {item.clip.id: item for item in plan.audio_items}
    assert len(items) == 3
    a1, a2, b1 = items["a1"], items["a2"], items["b1"]
    # the positions the clip records already state, at 48 kHz
    assert (a1.start_sample, a1.samples) == (16000, 92160)
    assert (a2.start_sample, a2.samples) == (240000, 48000)
    assert (b1.start_sample, b1.samples) == (48000, 96000)
    total = 288000
    assert plan.total_samples == total
    assert decoded_sample_count(out) == total
    samples = audio_samples(out, 0, total, 48000)
    assert len(samples) == total, "the rendered sound is not the length the plan promised"

    def level(start: int, end: int) -> float:
        return rms(samples[start:end])

    def at(start: int, end: int, frequency: float) -> float:
        return goertzel(samples[start:end], frequency, 48000)

    def loudest(start: int, end: int) -> int:
        return tone_here(samples[start:end], 48000)[0]

    def silent(start: int, end: int) -> bool:
        """Exactly zero samples — the lossless path invents no dither or tail."""
        return all(sample == 0.0 for sample in samples[start:end])

    # leading silence: the composition starts 1/3 s before the first clip, and the
    # material begins on that sample, not a frame or a buffer later
    assert silent(0, a1.start_sample)
    assert max(abs(s) for s in samples[a1.start_sample:a1.start_sample + 480]) > 0
    assert loudest(a1.start_sample + 2400, a1.start_sample + 7200) == 330
    # the 20 ms fade is there at the clip's own start, and it is not silence
    fading = level(a1.start_sample, a1.start_sample + 480)
    steady = level(a1.start_sample + 2400, a1.start_sample + 7200)
    assert fading > 0.001, "the clip's first 10 ms is silent: the fade never started"
    assert fading < steady * 0.6, f"no fade at the clip's start: {fading:.5f} vs {steady:.5f}"
    # cross-track overlap: both contributions are heard at the same output samples, at
    # their own gains (one fifth against two fifths)
    gained = at(b1.start_sample + 4800, b1.start_sample + 9600, 330.0)
    full = at(b1.start_sample + 4800, b1.start_sample + 9600, 660.0)
    assert gained > 0.005 and full > 0.005, "one of the two tracks is missing"
    assert 0.35 < gained / full < 0.65, f"gain ratio {gained / full:.3f} is not 1:2"

    # A1's first clip stops on its planned last sample: its tone is still there in the
    # 480 samples before the boundary and gone in the 480 after it, while B1 carries on
    # across it. That is what a track gap is, and a leak is not.
    inside = at(a1.end_sample - 480, a1.end_sample, 330.0)
    beyond = at(a1.end_sample, a1.end_sample + 480, 330.0)
    assert inside > 0.005, "A1's first clip stops before its planned last sample"
    assert beyond < inside / 4, f"A1 runs into its own gap: {beyond:.6f} vs {inside:.6f}"
    assert at(a1.end_sample, a1.end_sample + 480, 660.0) > 0.02, "B1 stopped early"

    # B1 ends at sample 144000 and A1's second clip starts at 240000: everything
    # between them is exactly silent - B1's trailing silence and A1's interior gap,
    # summed - and both boundaries land on the sample the plan names
    assert max(abs(s) for s in samples[b1.end_sample - 480:b1.end_sample]) > 0
    assert silent(b1.end_sample, a2.start_sample)
    assert max(abs(s) for s in samples[a2.start_sample:a2.start_sample + 480]) > 0

    # the second clip of A1, with its fade-out finishing inside the clip's own samples
    mid990 = level(a2.start_sample + 9600, a2.start_sample + 14400)
    assert loudest(a2.start_sample + 9600, a2.start_sample + 14400) == 990
    assert mid990 > 0.05, "the second clip of A1 does not sound at all"
    assert a2.fade_out_samples == 1920, "40 ms at 48 kHz is 1920 samples"
    assert level(a2.end_sample - 2400, a2.end_sample - 1920) > mid990 * 0.7, (
        "the clip is already ramping down before its fade-out starts"
    )
    assert level(a2.end_sample - 480, a2.end_sample) < mid990 * 0.25, (
        "the fade-out has not reached the bottom by the clip's last sample"
    )


# ---------------------------------------- one summation order, any render range


def f32(value: float) -> float:
    """The value as the ``fltp`` chains the graph writes would store it."""
    return array("f", [value])[0]


def constant_source(tmp_path: Path, expression: str, name: str, rate: int = 48000) -> Path:
    """Three seconds of lossless 16-bit PCM at one constant sample value.

    Written as an expression rather than as a rounded decimal, and checked below to
    hold exactly that value: the difference being looked for is one term's own
    magnitude, so it disappears entirely if a source is not the one named.
    """
    out = tmp_path / name
    run(["-f", "lavfi", "-i",
         f"aevalsrc=exprs={expression}:duration=3:sample_rate={rate}",
         "-c:a", "pcm_s16le", str(out)])
    return out


_HEAD_LABELS = re.compile(r"(?:\[[^\]]+\])+")


def _consumes(part: str) -> list[str]:
    """The labels a filter part reads, in the order it reads them."""
    head = _HEAD_LABELS.match(part)
    if head is None:  # a source filter (``anullsrc``, ``color``) reads no label
        return []
    return [label[1:-1] for label in re.findall(r"\[[^\]]+\]", head.group(0))]


def mixed_assets(job, paths: dict[str, Path]) -> list[str]:
    """The asset behind every ``amix`` input, in the order the mix fans them in."""
    args = job.args
    parts: dict[str, str] = {}
    for part in args[args.index("-filter_complex") + 1].split(";"):
        parts[part[part.rindex("[") + 1:-1]] = part
    mixes = [part for part in parts.values() if "amix=" in part]
    assert len(mixes) == 1, "the graph has exactly one mix"
    files = [args[i + 1] for i, arg in enumerate(args) if arg == "-i"]
    order: list[str] = []
    for branch in _consumes(mixes[0]):
        label = branch
        # one clip per track here, so a branch is its pad and, in front of that,
        # either the clip's own contribution or the track's concat of its leading
        # silence and that contribution: the last label of each stage leads down to
        # the ``[n:a:0]`` input label, and ``-i`` groups appear in ``n`` order
        while label in parts:
            upstream = _consumes(parts[label])
            assert upstream, f"mix branch {branch} reaches no input"
            label = upstream[-1]
        index = int(label.split(":")[0])
        order.append(next(a for a, p in paths.items() if str(p) == files[index]))
    return order


def audio_job(project: Project, start: Fraction, end: Fraction | None, paths: dict[str, Path]):
    """The job :func:`render_exact` would run, so its graph can be read as well."""
    plan = build_plan(project, start, end)
    sources = {(s.asset_id, s.stream_index): s for s in project.sources}
    return build_job(plan, paths, sources, Path("out.mkv"), "ffmpeg", preset=FLOAT_PCM)


def test_staggered_tracks_sum_in_the_same_order_whatever_the_range(tmp_path):
    """The same output interval must be one sequence of samples, not two.

    Three mono tracks start at 0, 1/2 and 1/4 s and all end at 3 s, so the plan of
    the whole composition meets them as a, c, b while the plan of [1, 3) meets them
    as a, b, c — meeting tracks by their first clip in this range is a property of
    the range, not of the composition. The contributions are chosen so that order
    shows up in the samples: tracks a and b hold the 16-bit constants +16384 and
    -16384 (so +0.5 and -0.5), and track c holds the smallest positive sample value,
    1, at a gain of 1/2048, contributing about 2^-26 — a quarter of one float32 step
    at 0.5. Mixing c while the ±0.5 pair is still apart rounds that pair back onto
    0.5 and the interval comes out exactly silent; mixing the pair first keeps its
    exact zero and the small term survives. Neither answer is "the" sum: the point is
    that one interval cannot be two different sequences of samples, which is what the
    chunked exporter and the preview cache both depend on.
    """
    paths: dict[str, Path] = {}
    streams: dict[str, StreamSource] = {}
    project = Project(output=OutputSettings(64, 64, FPS, 48000, "mono"))
    for asset_id, expression in (("a", "0.5"), ("b", "0-0.5"), ("c", "1/32768")):
        media = constant_source(tmp_path, expression, f"const_{asset_id}.wav")
        paths[asset_id] = media
        streams[asset_id] = audio_source(media, asset_id)
        project = RegisterSourceCommand(streams[asset_id]).apply(project)
    project = project.with_tracks((
        Track("a", TrackKind.AUDIO, "A1"),
        Track("b", TrackKind.AUDIO, "B1"),
        Track("c", TrackKind.AUDIO, "C1"),
    ))
    # every clip ends with the composition, at output 3 s
    for clip_id, track, start, seconds in (
        ("ca", "a", F(0), F(3)),
        ("cb", "b", F(1, 2), F(5, 2)),
        ("cc", "c", F(1, 4), F(11, 4)),
    ):
        source = streams[track]
        project = AddClipCommand(
            track, source.stream_index, track, start, source_in=source.origin,
            source_out=source.origin + seconds, clip_id=clip_id,
        ).apply(project)
    project = SetGainCommand("cc", F(1, 2048)).apply(project)

    for asset_id, expected in (("a", 0.5), ("b", -0.5), ("c", 1 / 32768)):
        held = audio_samples(paths[asset_id], 0, 2400, 48000)
        assert all(sample == expected for sample in held), (
            f"{asset_id} does not hold the constant {expected} the sum needs"
        )
    small = f32(f32(1 / 32768) * f32(1 / 2048))
    assert f32(f32(0.5 + small) - 0.5) == 0.0 < f32(f32(0.5 - 0.5) + small), (
        "these contributions no longer separate the two summation orders"
    )

    whole, part = tmp_path / "whole.mkv", tmp_path / "range.mkv"
    render_exact(project, paths, whole, F(0), None, preset=FLOAT_PCM)
    render_exact(project, paths, part, F(1), F(3), preset=FLOAT_PCM)
    assert build_plan(project).total_samples == 144000
    assert build_plan(project, F(1), F(3)).total_samples == 96000
    assert decoded_sample_count(whole) == 144000
    assert decoded_sample_count(part) == 96000

    # the order the mix actually fans in, read off the graph, is the same in both
    # renders of these same three active tracks: ascending track id, which a range
    # cannot move. Asserted apart from the samples so a FFmpeg build that happens to
    # sum without this rounding difference still cannot hide the reordering.
    whole_order = mixed_assets(audio_job(project, F(0), None, paths), paths)
    part_order = mixed_assets(audio_job(project, F(1), F(3), paths), paths)
    assert whole_order == part_order == ["a", "b", "c"], (
        f"a whole render mixes {whole_order}, the range renders {part_order}"
    )

    continuous = audio_samples(whole, 48000, 96000, 48000)
    independent = audio_samples(part, 0, 96000, 48000)
    assert len(continuous) == len(independent) == 96000
    worst = max(abs(x - y) for x, y in zip(continuous, independent, strict=True))
    assert worst <= CHUNK_JOIN_EXACT, (
        f"the same [1, 3) interval differs by {worst:.3e} between a whole render "
        "and an independent render of it"
    )
    assert all(sample != 0.0 for sample in independent), (
        "the third track's contribution is missing from both renders, so nothing "
        "above was actually measured"
    )
