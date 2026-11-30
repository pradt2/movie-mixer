"""A prepared processed-audio prefix is the clip's own samples, cut at N (TASK_28b).

Two claims are measured here, on real media and on a real child process:

* the bytes a prepared prefix holds are **the same floats** the same composition
  renders contiguously for the same output samples — same lossy source, same retime,
  same fade — with no header and the exact byte count, so a later reader can slice it
  by offset and get the clip's own samples rather than a re-derived approximation;
* cancelling preparation leaves **nothing usable behind**: no descriptor, no partial
  file, no child, and the source untouched.

The fixture and the measurement helpers are the ones
``tests/test_render_audio_timing.py`` already uses (``sectioned_source``,
``audio_source``, ``one_clip_project``, ``render_exact``, ``audio_samples``, ``rms``
and the ``FLOAT_PCM`` preset), so the reference is the lossless float render of the
same plan rather than a second measurement path. The cancellation gate reuses
``Canceller`` and ``assert_reaped`` from ``tests/test_render_cancellation.py``, which
is how the rest of the render package proves a cancel reached a live child.

Why the prefix stops **part-way down the fade-out**, and why that is the case to
compare: the ramp is anchored to the clip's end, so a prefix built with the clip's
whole-clip counts is still mid-ramp at the cut, while one built as if the prefix
*were* the clip has reached the bottom of its ramp there. Those differ at every sample
of the ramp — which is exactly what a preview of a range inside a fade would hear.

TASK_28b-read extends this file to the **reading** side: a late, non-frame-aligned
range of a prepared *stereo* stream must come back through the real graph as the
same floats in the same channel order as an independent slice of the contiguous
render, opened with exactly ``-skip_initial_bytes pre_samples * channels * 4`` and
no source input or tempo/fade chain behind it — and a descriptor that does not
describe the job, a stream shorter than the descriptor promises, or a slice past
the stream's end must stop the build rather than pad the composition.
"""

from __future__ import annotations

import subprocess
import sys
import time
from array import array
from collections.abc import Callable
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from media_fixtures import HAS_FFMPEG
from test_render_audio_timing import (
    FLOAT_PCM,
    audio_samples,
    audio_source,
    goertzel,
    one_clip_project,
    render_exact,
    rms,
    run,
    sectioned_source,
)
from test_render_cancellation import Canceller, assert_reaped, live_runner_threads
from video_editor.core.commands import SetFadesCommand
from video_editor.core.model import Project, StreamSource
from video_editor.fs.identity import Identity
from video_editor.render.exporter import RenderCancelled
from video_editor.render.graph import RenderConfigError, build_audio_prefix_job, build_job
from video_editor.render.plan import build_plan
from video_editor.render.prepared_audio import PreparedAudio, prepare_clip_audio

F = Fraction
SOURCE_RATE = 44_100
OUT_RATE = 48_000
RATE = F(25, 24)
#: 1 s of fade-out on a 1.92 s clip, so the ramp covers output samples 44 160 … 92 160
FADE_IN = F(1, 2)
FADE_OUT = F(1)
#: part-way down that ramp, and short of the clip's own last sample
PREFIX_SAMPLES = 60_000
#: where neither fade is ramping, for the level comparison
STEADY = (30_000, 30_480)

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="requires ffmpeg fixtures")


@pytest.fixture(autouse=True)
def _nothing_outlives_the_preparation():
    """No drain thread may outlive a preparation, cancelled or not.

    Same check tests/test_render_cancellation.py holds over every render child.
    """
    yield
    assert live_runner_threads() == [], "a subprocess runner thread outlived its job"


def lossy_sectioned_source(tmp_path: Path, rate: int = SOURCE_RATE) -> Path:
    """The three-tone fixture re-encoded as AAC: a real lossy input, delay included.

    PCM would let this pass for the wrong reason: a lossy stream is where a
    range-local read was measured to break, so it is what the prepared prefix has to
    agree with.
    """
    wav = sectioned_source(tmp_path, rate)
    out = tmp_path / f"sections_aac_{rate}.m4a"
    run(["-i", str(wav), "-c:a", "aac", "-b:a", "192k", str(out)])
    return out


def faded_retimed_case(tmp_path: Path) -> tuple[Project, dict[str, Path]]:
    """One retimed, faded clip starting 2 s into a lossy 44.1 kHz stream."""
    media = lossy_sectioned_source(tmp_path)
    source = audio_source(media)
    assert source.sample_rate == SOURCE_RATE, "the case needs a sample-rate change too"
    project = one_clip_project(
        source, OUT_RATE, source.origin + F(2), source.origin + F(4), F(0), rate=RATE
    )
    project = SetFadesCommand("a", FADE_IN, FADE_OUT).apply(project)
    return project, {"src": media}


def sources_of(project: Project) -> dict[tuple[str, int], StreamSource]:
    return {(s.asset_id, s.stream_index): s for s in project.sources}


def prepared_floats(prepared: PreparedAudio) -> list[float]:
    """Every float the prepared file holds, in the interleaved order it holds them."""
    count = prepared.samples * prepared.channels
    data = array("f")
    with prepared.path.open("rb") as handle:
        data.fromfile(handle, count)
    assert len(data) == count, (
        f"{prepared.path} gave back {len(data)} float(s) for a descriptor claiming "
        f"{count}: the byte count and the descriptor disagree"
    )
    return list(data)


def test_a_prepared_prefix_is_the_clips_own_processed_samples(tmp_path: Path):
    """Prepared prefix == the contiguous lossless float render of the same plan."""
    project, paths = faded_retimed_case(tmp_path)
    plan = build_plan(project)
    item = plan.audio_items[0]
    want = PREFIX_SAMPLES
    # the arithmetic the comparison rests on, stated rather than assumed
    assert item.clip_samples == 92_160  # 2 source seconds at 25/24, at 48 kHz
    assert (item.fade_in_samples, item.fade_out_samples) == (24_000, 48_000)
    assert item.fade_out_start_sample == 44_160 < want < item.clip_samples
    assert item.pre_samples == 0 and plan.total_samples == item.clip_samples

    # the job before it runs: one input, no picture in the graph or the encoders,
    # raw float output, and a deadline stated for the whole processed clip
    probe = build_audio_prefix_job(
        plan, paths, sources_of(project), tmp_path / "never-written.f32", "ffmpeg",
        item, want,
    )
    graph = probe.args[probe.args.index("-filter_complex") + 1]
    assert probe.args.count("-i") == 1, f"one input was expected: {probe.args}"
    assert probe.args[-3:-1] == ["-f", "f32le"]
    assert "-c:v" not in probe.args
    assert "scale=" not in graph and "color=" not in graph, "the job drew picture"
    assert probe.duration == Fraction(item.clip_samples, OUT_RATE)
    assert probe.duration > Fraction(want, OUT_RATE)

    partial = tmp_path / "clip_a.f32"
    prepared = prepare_clip_audio(
        plan, "a", want, paths, sources_of(project), partial, "ffmpeg"
    )
    assert prepared.path == partial
    assert (prepared.samples, prepared.sample_rate) == (want, OUT_RATE)
    assert (prepared.channel_layout, prepared.channels) == ("mono", 1)
    assert prepared.duration == Fraction(want, OUT_RATE)
    assert prepared.byte_size == want * 4
    assert partial.stat().st_size == prepared.byte_size, (
        "the file is not exactly samples x channels x 4 bytes: a container header or "
        "padding found its way in"
    )
    prefix = prepared_floats(prepared)

    # the reference: the same plan, one contiguous render, lossless float PCM
    reference = tmp_path / "contiguous.mkv"
    render_exact(project, paths, reference, preset=FLOAT_PCM)
    contiguous = audio_samples(reference, 0, item.clip_samples, OUT_RATE)
    assert len(contiguous) == item.clip_samples

    assert len(prefix) == want
    worst = max(abs(a - b) for a, b in zip(prefix, contiguous[:want], strict=True))
    assert worst == 0.0, (
        f"the prepared prefix differs from the contiguous render by {worst:.3e} over "
        f"{want} samples: those are not the clip's own samples"
    )

    # non-vacuity: the window that just matched really is mid-ramp, and the ramp
    # really belongs to the clip's end rather than to the prefix's
    steady = rms(prefix[STEADY[0] : STEADY[1]])
    at_cut = rms(prefix[want - 480 : want])
    assert steady > 0.05, f"no steady signal to compare against ({steady:.5f})"
    assert steady * 0.5 < at_cut < steady * 0.85, (
        f"level at the cut is {at_cut:.5f} against a steady {steady:.5f}: the fade is "
        "not the clip's own ramp at the clip's own position"
    )
    end = rms(contiguous[item.clip_samples - 480 : item.clip_samples])
    assert end < at_cut * 0.1, (
        f"the reference's last samples ({end:.5f}) are not quieter than the cut "
        f"({at_cut:.5f}): nothing here ramps down at the clip's end"
    )


# ------------------------------------------------------------------ cancellation

FAKE_FFMPEG = '''
"""Stand-in for ffmpeg: opens the output it was asked for, then never finishes."""
import os
import sys
import time

out = sys.argv[-1]
with open(out, "wb") as handle:
    handle.write(b"x" * 8192)
with open(os.path.join(os.path.dirname(out), "fake-ffmpeg.pid"), "w") as handle:
    handle.write(str(os.getpid()))
time.sleep(60)
'''


def wait_for(live: Callable[[], bool], within: float = 30.0) -> None:
    """Poll until *live* is true, the way ``FakeTools.wait_for_call`` does."""
    deadline = time.monotonic() + within
    while not live():
        if time.monotonic() > deadline:
            raise AssertionError("the child never reached the point to cancel at")
        time.sleep(0.01)


def test_cancelling_preparation_leaves_no_descriptor_and_no_partial(tmp_path: Path):
    """A cancel mid-child ends the job and removes the stream it had started."""
    project, paths = faded_retimed_case(tmp_path)
    plan = build_plan(project)
    before = Identity.of(paths["src"])
    fake = tmp_path / "fake-ffmpeg"
    fake.write_text(f"#!{sys.executable}\n{FAKE_FFMPEG}", encoding="utf-8")
    fake.chmod(0o755)
    partial = tmp_path / "clip_a.f32"
    pid_file = tmp_path / "fake-ffmpeg.pid"

    written: list[int] = []

    def ready() -> None:
        # the gate is the child having opened its output, so this cancels a
        # preparation that is really mid-write rather than one that never started
        wait_for(partial.is_file)
        written.append(partial.stat().st_size)

    canceller = Canceller(ready)
    canceller.start()
    with pytest.raises(RenderCancelled):
        prepare_clip_audio(
            plan, "a", PREFIX_SAMPLES, paths, sources_of(project), partial, str(fake),
            cancel=canceller.event,
        )
    canceller.join()

    assert written and written[0] > 0, "the child never got as far as a partial file"
    assert not partial.exists(), (
        "a cancelled preparation left its partial file behind: a later reader would "
        "take 8192 bytes of nothing for prepared audio"
    )
    assert Identity.of(paths["src"]) == before, "the source file was changed"
    assert_reaped(int(pid_file.read_text(encoding="utf-8")))


# ------------------------------------------------------------------ reading back

#: distinct tone per channel, same three 2-second sections as the mono fixture:
#: an offset computed per float instead of per stereo frame is invisible in mono
STEREO_LEFT = (330, 660, 990)
STEREO_RIGHT = (440, 880, 1320)
#: late, and on no boundary anything else in the chain aligns to: not a multiple
#: of an AAC packet (1024 source samples), an output frame (480) or the channels
PRE_SAMPLES = 77_777
SLICE_SAMPLES = 5_555


def stereo_sectioned_source(tmp_path: Path, rate: int = SOURCE_RATE) -> Path:
    """6 s stereo PCM: 330/660/990 Hz left, 440/880/1320 Hz right, 2 s each."""
    out = tmp_path / f"sections_stereo_{rate}.wav"
    args: list[str] = []
    for frequency in (*STEREO_LEFT, *STEREO_RIGHT):
        args += ["-f", "lavfi",
                 "-i", f"sine=frequency={frequency}:duration=2:sample_rate={rate}"]
    args += [
        "-filter_complex",
        "[0:a][1:a][2:a]concat=n=3:v=0:a=1[l];"
        "[3:a][4:a][5:a]concat=n=3:v=0:a=1[r];"
        f"[l][r]amerge=inputs=2,aresample={rate}[a]",
        "-map", "[a]", "-c:a", "pcm_s16le", str(out),
    ]
    run(args)
    return out


def stereo_retimed_case(tmp_path: Path) -> tuple[Project, dict[str, Path]]:
    """The faded, retimed one-clip case again, over a distinguishable stereo source.

    This ffprobe records no layout string for PCM streams, so stereo-ness is not
    asserted here - the measurements themselves prove it (interleaved counts and
    per-channel tones in the main test).
    """
    media = stereo_sectioned_source(tmp_path)
    source = audio_source(media)
    assert source.sample_rate == SOURCE_RATE, "the case needs a sample-rate change too"
    project = one_clip_project(
        source, OUT_RATE, source.origin + F(2), source.origin + F(4), F(0),
        rate=RATE, layout="stereo",
    )
    project = SetFadesCommand("a", FADE_IN, FADE_OUT).apply(project)
    return project, {"src": media}


def interleaved(path: Path, start_sample: int, count: int, rate: int) -> list[float]:
    """``count`` stereo output samples from ``start_sample``, interleaved L,R."""
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-vn",
         "-af", f"atrim=start_sample={start_sample}:end_sample={start_sample + count},"
                f"asetpts=PTS-STARTPTS",
         "-ar", str(rate), "-f", "f32le", "-"],
        capture_output=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr.decode()[:800]
    return list(array("f", proc.stdout))


def test_a_late_range_is_read_from_the_prepared_bytes(tmp_path: Path):
    """A prepared range equals an independent slice of the contiguous render."""
    project, paths = stereo_retimed_case(tmp_path)
    full = build_plan(project)
    whole = full.audio_items[0]
    assert (whole.pre_samples, whole.samples, whole.clip_samples) == (0, 92_160, 92_160)
    assert PRE_SAMPLES % 1024 and PRE_SAMPLES % 480, "the chosen index must not align"
    assert whole.clip_samples > PRE_SAMPLES + SLICE_SAMPLES

    partial = tmp_path / "clip_a_stereo.f32"
    prepared = prepare_clip_audio(
        full, "a", whole.clip_samples, paths, sources_of(project), partial, "ffmpeg"
    )
    assert (prepared.channel_layout, prepared.channels) == ("stereo", 2)
    assert prepared.byte_size == 92_160 * 2 * 4 == partial.stat().st_size

    window = build_plan(
        project, F(PRE_SAMPLES, OUT_RATE), F(PRE_SAMPLES + SLICE_SAMPLES, OUT_RATE)
    )
    item = window.audio_items[0]
    assert (item.pre_samples, item.samples) == (PRE_SAMPLES, SLICE_SAMPLES)

    destination = tmp_path / "prepared_range.mkv"
    job = build_job(
        window, paths, sources_of(project), destination, "ffmpeg",
        preset=FLOAT_PCM, prepared_audio={"a": prepared},
    )
    args = job.args
    assert args.count("-i") == 1, f"only the prepared stream may be opened: {args}"
    opened = args.index("-i")
    assert args[opened - 8 : opened] == [
        "-f", "f32le", "-ar", str(OUT_RATE), "-ch_layout", "stereo",
        "-skip_initial_bytes", str(PRE_SAMPLES * 2 * 4),
    ], f"the input must seek by pre_samples x channels x 4 = {PRE_SAMPLES * 8}"
    assert args[opened + 1] == str(partial)
    assert str(paths["src"]) not in args and "-ss" not in args, (
        "the original source was opened again beside the prepared stream"
    )
    graph = args[args.index("-filter_complex") + 1]
    assert "[0:a:0]atrim=start_sample=0:end_sample=" in graph, (
        "the contribution does not start from the raw prepared input"
    )
    for second_dsp in ("atempo", "afade", "aresample", "volume="):
        assert second_dsp not in graph, (
            f"prepared audio was re-processed: {second_dsp} ran again"
        )

    proc = subprocess.run(job.args, capture_output=True, timeout=300)
    assert proc.returncode == 0, proc.stderr.decode()[:800]

    reference = render_exact(
        project, paths, tmp_path / "contiguous_stereo.mkv", preset=FLOAT_PCM
    )
    want = interleaved(reference, PRE_SAMPLES, SLICE_SAMPLES, OUT_RATE)
    got = interleaved(destination, 0, SLICE_SAMPLES, OUT_RATE)
    assert len(got) == len(want) == SLICE_SAMPLES * 2, (
        "stereo floats, exactly the range's count: interleaving may be neither "
        "dropped nor doubled"
    )
    worst = max(abs(a - b) for a, b in zip(got, want, strict=True))
    assert worst == 0.0, (
        f"the prepared slice differs from the contiguous render by {worst:.3e}: "
        "wrong byte offset, wrong channel order, or re-processed audio"
    )

    # non-vacuity for the channel order: the slice sits in the source's middle
    # section, which is 660 Hz on the left and 880 Hz on the right
    left, right = got[0::2], got[1::2]
    assert goertzel(left, 660.0, OUT_RATE) > 4 * goertzel(left, 880.0, OUT_RATE)
    assert goertzel(right, 880.0, OUT_RATE) > 4 * goertzel(right, 660.0, OUT_RATE)
    # and it really is mid-fade, where a re-applied ramp would show up
    assert rms(want[:960]) > 1.4 * rms(want[-960:]), (
        "the compared window is not inside the fade-out"
    )


def test_mismatched_or_truncated_prepared_descriptors_are_refused(tmp_path: Path):
    """Only a descriptor that really describes this contribution builds a job."""
    project, paths = stereo_retimed_case(tmp_path)
    full = build_plan(project)
    partial = tmp_path / "clip_a_stereo.f32"
    prepared = prepare_clip_audio(
        full, "a", PRE_SAMPLES + SLICE_SAMPLES, paths, sources_of(project),
        partial, "ffmpeg",
    )
    window = build_plan(
        project, F(PRE_SAMPLES, OUT_RATE), F(PRE_SAMPLES + SLICE_SAMPLES, OUT_RATE)
    )

    def build(descriptor: PreparedAudio, extra: int = 0):
        plan = (
            window if extra == 0
            else build_plan(
                project, F(PRE_SAMPLES, OUT_RATE),
                F(PRE_SAMPLES + SLICE_SAMPLES + extra, OUT_RATE),
            )
        )
        return build_job(
            plan, paths, sources_of(project), tmp_path / "never-built.mkv",
            "ffmpeg", preset=FLOAT_PCM, prepared_audio={"a": descriptor},
        )

    # a slice ending exactly at the stream's last sample is on the boundary, not past it
    assert "-skip_initial_bytes" in build(prepared).args
    # one sample further is
    with pytest.raises(RenderConfigError, match="run past the end"):
        build(prepared, extra=1)
    # and the stream has to be the samples this job counts and mixes
    with pytest.raises(RenderConfigError, match="Hz"):
        build(replace(prepared, sample_rate=SOURCE_RATE))
    with pytest.raises(RenderConfigError, match="different signal"):
        build(replace(prepared, channel_layout="mono"))
    with pytest.raises(RenderConfigError, match="channel"):
        build(replace(prepared, channels=1))
    # a file that no longer holds what the descriptor promises (a truncated or
    # deleted preparation) must stop the build, not pad the composition
    with partial.open("r+b") as handle:
        handle.truncate(prepared.byte_size - 8)
    with pytest.raises(RenderConfigError, match="promises"):
        build(prepared)
    partial.unlink()
    with pytest.raises(RenderConfigError, match="promises"):
        build(prepared)


def test_items_without_a_descriptor_keep_the_existing_graph(tmp_path: Path):
    """A prepared map that does not name a clip changes nothing for that clip."""
    project, paths = stereo_retimed_case(tmp_path)
    window = build_plan(
        project, F(PRE_SAMPLES, OUT_RATE), F(PRE_SAMPLES + SLICE_SAMPLES, OUT_RATE)
    )
    sources = sources_of(project)

    def job(prepared_audio=None):
        return build_job(
            window, paths, sources, tmp_path / "x.mkv", "ffmpeg",
            preset=FLOAT_PCM, prepared_audio=prepared_audio,
        )

    unused = PreparedAudio(
        path=tmp_path / "never-consulted.f32", samples=1, sample_rate=OUT_RATE,
        channel_layout="stereo", channels=2,
    )
    unprepared = job()
    assert unprepared.args == job(prepared_audio={}).args
    assert unprepared.args == job(prepared_audio={"b": unused}).args
    graph = unprepared.args[unprepared.args.index("-filter_complex") + 1]
    assert "atempo=" in graph and "afade=" in graph and "aresample=" in graph, (
        "the unchanged item must still be the full processing chain, not something "
        "the prepared path quietly left out"
    )
    assert str(paths["src"]) in unprepared.args, "the ordinary item still opens its source"
