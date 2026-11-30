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

TASK_28b1 wires that into the **exporter's chunk path**: one job, several chunks, and
a clip several chunks read is prepared exactly once, as the longest prefix those
chunks need, with each chunk taking its own piece of it by byte offset. Measured here
on a real forced-chunk export: one preparation, its exact sample count and byte size,
its samples equal to the contiguous lossless render of the same range, no progress
attributed to it, no leftovers when the job is cancelled or refused, and a refusal
before anything is prepared when the disk cannot hold the slices.

TASK_28b2 puts that work **between two independent preview requests**, in a window's
``PreparedAudioCache``. Everything counted below is a real invocation of the real
preparation helper or a real FFmpeg child, captured by wrapping them without changing
what they do:

* two separate late preview requests over one 120 s retimed lossy clip, same store and
  different ranges, make **one** complete preparation; the second request reads the
  stored bytes at its own offset with no source input and no tempo, fade, resample or
  gain in the graph, and both preview files hold exactly the samples an independent
  contiguous ``FLOAT_PCM`` render makes for those ranges;
* the store is consulted only when the range discards a *substantial* late prefix: a
  relevant edit or a changed asset names a different clip and is never served the old
  bytes, while an early range, a range whose prefix is mostly used, and a range under
  30 s all prepare nothing at all;
* a store with no room, or a preparation that was cancelled, leaves no entry, no
  partial and no lease; the render either falls back to the ordinary exact path and
  says so in its warnings (never as a hit) or ends as a cancellation;
* a source replaced mid-job is refused at publication even though the project recorded
  no identity for it, and the complete entry that had already been committed survives
  that failed render with its lease given back;
* a chunked preview fed from the store reads the stored clip in every piece and still
  prepares a clip the store did not resolve **job-locally**, so the two mechanisms
  coexist in one job.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from array import array
from collections.abc import Callable
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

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
from video_editor.core.commands import AddClipCommand, SetFadesCommand, SetGainCommand
from video_editor.core.model import Project, StreamSource, Track, TrackKind
from video_editor.fs.identity import Identity
from video_editor.render import exporter, prepared_audio
from video_editor.render.cache import PreviewCache
from video_editor.render.exporter import (
    TEMP_MARGIN_BYTES,
    RenderCancelled,
    RenderError,
    RenderRequest,
    estimate_intermediate_bytes,
    render,
)
from video_editor.render.graph import (
    LOSSLESS_INTERMEDIATE,
    RenderConfigError,
    build_audio_prefix_job,
    build_job,
)
from video_editor.render.plan import build_plan
from video_editor.render.prepared_audio import (
    PreparedAudio,
    PreparedAudioCache,
    prepare_clip_audio,
)
from video_editor.render.preview import prepare_preview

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


# ------------------------------------------------------- one chunked export job

#: the rendered range stops inside clip ``a`` (which runs to 1.92 s of output), so the
#: prefix several pieces need is a **prefix**, not the whole clip
CHUNK_RANGE = (F(0), F(3, 2))
#: one item per piece: the two short clips put cuts at 0.6 s and 1.2 s
CHUNK_ITEM_LIMIT = 1
#: the longest piece of clip ``a`` any piece needs — its end, at 1.5 s of output —
#: and the size of the stream that holds it (mono, 4 bytes per sample)
CHUNK_SLICE_SAMPLES = 72_000
CHUNK_SLICE_BYTES = CHUNK_SLICE_SAMPLES * 4
#: where each piece starts reading that stream, in output samples
PIECE_STARTS = (0, 28_800, 57_600)


def chunked_retimed_case(tmp_path: Path) -> tuple[Project, dict[str, Path]]:
    """The faded, retimed lossy clip, with two short clips to cut chunks inside it.

    ``a`` spans 0…1.92 s on one track; ``b`` and ``c`` sit back to back on a second
    track and end at 0.6 s and 1.2 s, so those are the cut points and ``a`` is the only
    clip more than one piece reads. The picture is 720p black rather than the 64x64 of
    ``one_clip_project`` so that a chunk encode is really still running when a
    cancellation is asked for.
    """
    project, paths = faded_retimed_case(tmp_path)
    source = next(s for s in project.sources if s.asset_id == "src")
    project = project.with_tracks((*project.tracks, Track("b", TrackKind.AUDIO, "A2")))
    for clip_id, start in (("b", F(0)), ("c", F(6, 10))):
        project = AddClipCommand(
            "src", source.stream_index, "b", start,
            source_in=source.origin + start,
            source_out=source.origin + start + F(6, 10), clip_id=clip_id,
        ).apply(project)
    return replace(project, output=replace(project.output, width=1280, height=720)), paths


def chunked_request(project: Project, paths: dict[str, Path], destination: Path):
    """The same export, forced into chunks and written with the lossless preset.

    The chunk codecs are untouched: the delivery preset is simply the lossless
    intermediate as well, so the produced file and the single-pass reference are both
    FFV1 + PCM16 and their samples can be compared one by one.
    """
    return RenderRequest(
        project=project, asset_paths=paths, destination=destination,
        out_start=CHUNK_RANGE[0], out_end=CHUNK_RANGE[1],
        preset=LOSSLESS_INTERMEDIATE, chunk_item_limit=CHUNK_ITEM_LIMIT,
    )


def owned_temps(tmp_path: Path) -> dict[str, int]:
    """Every temporary this render owns, by name, with its size right now.

    The staging file, the chunk intermediates, the concat list and the prepared slices
    are all named from the staging file, so one pattern finds all of them.
    """
    found: dict[str, int] = {}
    for path in tmp_path.glob("*.partial*"):
        try:
            found[path.name] = path.stat().st_size
        except OSError:  # the job took it away between listing and stat
            continue
    return found


def slice_and_piece(tmp_path: Path) -> dict[str, int]:
    """The job's temporaries once a prepared slice and a chunk both exist, else none.

    Both existing is the cancellation gate: the preparation has finished and an encode
    is under way, so the token is set over a job that owns each kind of file.
    ``wait_for`` needs a live/paused answer, hence the empty dict.
    """
    found = owned_temps(tmp_path)
    pieces = [size for name, size in found.items() if ".chunk" in name]
    slices = [name for name in found if name.endswith(".f32")]
    if not slices or not pieces or min(pieces) <= 0:
        return {}
    return found


def test_a_chunked_export_prepares_a_shared_clip_once(tmp_path, monkeypatch):
    """Three chunks, one preparation, and samples that match the contiguous render."""
    project, paths = chunked_retimed_case(tmp_path)
    source_identity = Identity.of(paths["src"])
    plan = build_plan(project, *CHUNK_RANGE)
    # the premise: one clip spans every piece, the two short ones each span one
    assert [(i.clip.id, i.pre_samples, i.samples) for i in plan.audio_items] == [
        ("a", 0, 72_000), ("b", 0, 28_800), ("c", 0, 28_800),
    ]
    assert plan.audio_items[0].clip_samples == 92_160 > CHUNK_SLICE_SAMPLES

    calls: list[tuple[str, int]] = []
    slice_sizes: list[int] = []
    progress: list[float] = []
    events_around_preparation: list[tuple[int, int]] = []
    chunk_args: list[list[str]] = []
    real_prepare = prepared_audio.prepare_clip_audio
    real_build_job = exporter.build_job

    def count_preparation(job_plan, clip_id, prefix_samples, *args, **kwargs):
        # the exporter looks this up on its module when it needs it, so the wrapper
        # counts the real call and still runs the real child
        calls.append((clip_id, prefix_samples))
        before = len(progress)
        result = real_prepare(job_plan, clip_id, prefix_samples, *args, **kwargs)
        events_around_preparation.append((before, len(progress)))
        slice_sizes.append(result.path.stat().st_size)
        return result

    def count_job(*args, **kwargs):
        job = real_build_job(*args, **kwargs)
        chunk_args.append(job.args)
        return job

    monkeypatch.setattr(prepared_audio, "prepare_clip_audio", count_preparation)
    monkeypatch.setattr(exporter, "build_job", count_job)

    out = tmp_path / "chunked.mkv"
    started = time.monotonic()
    result = render(chunked_request(project, paths, out), on_progress=progress.append)
    elapsed = time.monotonic() - started
    # recorded for the task: what this job actually cost
    print(
        f"chunked export: {result.chunks} pieces, {len(calls)} preparation of "
        f"{slice_sizes[0]} bytes, {elapsed:.2f} s",
        flush=True,
    )

    assert result.chunks == 3, result
    assert elapsed < 30.0, f"{elapsed:.2f} s for a 1.5 s export: what did it spend?"
    # exactly one preparation, for the one shared clip, of the longest prefix needed
    assert calls == [("a", CHUNK_SLICE_SAMPLES)], calls
    assert slice_sizes == [CHUNK_SLICE_BYTES], slice_sizes
    # it belongs to no stage: nothing was reported before it and nothing during it
    assert events_around_preparation == [(0, 0)], events_around_preparation
    assert progress and progress[-1] == 1.0

    # and each piece reads its own piece of those bytes
    assert len(chunk_args) == 3, chunk_args
    offsets = [args[args.index("-skip_initial_bytes") + 1] for args in chunk_args]
    assert offsets == [str(start * 4) for start in PIECE_STARTS], offsets
    last = chunk_args[-1]
    assert last.count("-i") == 1 and "-ss" not in last, (
        f"the third piece opened something besides the prepared stream: {last}"
    )
    assert str(paths["src"]) not in last, f"the third piece re-decoded the source: {last}"

    # the same range, one pass, same preset: the samples must be identical
    reference = render_exact(
        project, paths, tmp_path / "contiguous.mkv", CHUNK_RANGE[0], CHUNK_RANGE[1]
    )
    produced = audio_samples(out, 0, plan.total_samples, OUT_RATE)
    want = audio_samples(reference, 0, plan.total_samples, OUT_RATE)
    assert len(produced) == len(want) == plan.total_samples
    worst = max(abs(a - b) for a, b in zip(produced, want, strict=True))
    assert worst == 0.0, (
        f"the chunked export differs from the contiguous render by {worst:.3e} over "
        f"{plan.total_samples} samples: a chunk re-processed the clip or read the "
        "wrong offset"
    )
    assert not owned_temps(tmp_path), "the job kept a slice or a piece"

    # non-vacuity: the window that matched is mid-ramp of a fade anchored past the
    # rendered end — a range-local envelope would have been at the bottom of its own
    # ramp there, and no envelope at all at full level — and the last piece still
    # carries the tone of the source section the clip selects
    steady = rms(produced[30_000:30_480])
    at_end = rms(produced[plan.total_samples - 480 : plan.total_samples])
    assert steady > 0.05, f"no steady level to compare against ({steady:.5f})"
    assert steady * 0.3 < at_end < steady * 0.55, (
        f"level at the end is {at_end:.5f} against a steady {steady:.5f}: not the "
        "clip's own ramp at 1.5 s of it"
    )
    tail = produced[plan.total_samples - 480 :]
    assert goertzel(tail, 660.0, OUT_RATE) > 4 * goertzel(tail, 990.0, OUT_RATE), (
        "the last piece is not the sound of the source slice the clip selects"
    )
    assert Identity.of(paths["src"]) == source_identity


def test_a_source_only_a_slice_read_is_rechecked_before_publication(
    tmp_path, monkeypatch
):
    """A file replaced after the preparation is refused, though nothing recorded it.

    The project supplied no identity for this asset, so only the measure taken as the
    slices were made can catch the replacement — and it has to, or the published file
    would splice two encodes together without anyone saying so.
    """
    project, paths = chunked_retimed_case(tmp_path)
    other = tmp_path / "different-encode.m4a"
    run([
        "-f", "lavfi", "-i", f"sine=frequency=1234:duration=6:sample_rate={SOURCE_RATE}",
        "-c:a", "aac", str(other),
    ])
    assert other.stat().st_size != paths["src"].stat().st_size
    real_build_job = exporter.build_job
    built: list[int] = []

    def build_then_replace(*args, **kwargs):
        job = real_build_job(*args, **kwargs)
        built.append(1)
        if len(built) == 2:
            # mid-job: the first piece is already encoded from the original file and
            # the next would be encoded from this one, and nothing else in this render
            # has looked at the source's identity since the preparation
            paths["src"].write_bytes(other.read_bytes())
        return job

    monkeypatch.setattr(exporter, "build_job", build_then_replace)
    out = tmp_path / "chunked.mkv"
    with pytest.raises(RenderError) as refused:
        render(chunked_request(project, paths, out))
    assert len(built) == 3, "the swap did not land inside the chunk encodes"
    assert "cannot be used after rendering [changed]" in str(refused.value), refused.value
    assert not out.exists(), "a job whose source was swapped published a file anyway"
    assert not owned_temps(tmp_path), "the refused job kept a slice or a piece"


def test_a_chunked_export_refuses_the_space_before_it_prepares_anything(
    tmp_path, monkeypatch
):
    """The slices are counted up front: a full disk is a refusal, not a half-written job."""
    project, paths = chunked_retimed_case(tmp_path)
    needed = estimate_intermediate_bytes(build_plan(project, *CHUNK_RANGE))
    # room for the intermediates, not for the slices: only a preflight that counts the
    # prepared bytes can refuse this one, and it must do so before making any
    free = needed + TEMP_MARGIN_BYTES + CHUNK_SLICE_BYTES // 2
    assert (
        needed + TEMP_MARGIN_BYTES < free
        < needed + TEMP_MARGIN_BYTES + CHUNK_SLICE_BYTES
    )
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=free))
    called: list[str] = []
    real_prepare = prepared_audio.prepare_clip_audio

    def count_preparation(job_plan, clip_id, prefix_samples, *args, **kwargs):
        called.append(clip_id)
        return real_prepare(job_plan, clip_id, prefix_samples, *args, **kwargs)

    monkeypatch.setattr(prepared_audio, "prepare_clip_audio", count_preparation)
    out = tmp_path / "chunked.mkv"
    with pytest.raises(RenderError, match="temporary space"):
        render(chunked_request(project, paths, out))
    assert called == [], f"space was checked after preparing: {called}"
    assert not out.exists()
    assert not owned_temps(tmp_path), "the refusal left a registered temporary behind"


def test_cancelling_a_chunked_export_removes_its_pieces_and_its_slices(tmp_path):
    """A cancel once a slice exists takes the slice and every piece with it."""
    project, paths = chunked_retimed_case(tmp_path)
    before = Identity.of(paths["src"])
    seen: dict[str, int] = {}

    def ready() -> None:
        wait_for(lambda: bool(slice_and_piece(tmp_path)))
        seen.update(slice_and_piece(tmp_path))

    canceller = Canceller(ready)
    canceller.start()
    out = tmp_path / "chunked.mkv"
    try:
        with pytest.raises(RenderCancelled):
            render(chunked_request(project, paths, out), cancel_event=canceller.event)
    finally:
        canceller.join()

    slices = {name: size for name, size in seen.items() if name.endswith(".f32")}
    assert slices and all(size == CHUNK_SLICE_BYTES for size in slices.values()), seen
    assert any(".chunk" in name for name in seen), seen
    assert owned_temps(tmp_path) == {}, (
        f"a cancelled chunked export kept: {sorted(owned_temps(tmp_path))}"
    )
    assert not out.exists()
    assert Identity.of(paths["src"]) == before, "the render changed its own source"


# ------------------------------------------- one store, several preview requests
# TASK_28b2: a window's PreparedAudioCache holds complete processed clips, and separate
# preview requests read them. Every count below comes from wrapping the real helper and
# the real build_job — both wrappers call through, so what is counted is an invocation of
# the real child, and what is asserted about a graph is the argv that really ran.

#: the acceptance fixture: 120 s of lossy audio, retimed 25/24, so the clip runs to
#: 115.2 s of output (5 529_600 samples at 48 kHz) and a range near its end discards
#: most of a hundred seconds of processed prefix — the shape TASK_28a measured
LONG_SECONDS = 120
LONG_CLIP_SAMPLES = 5_529_600
#: the same shape, shorter, for the cases whose point is a *second* preparation or none
SHORT_SECONDS = 45
SHORT_CLIP_SAMPLES = 2_073_600
#: the store's provisional policy: a complete clip is prepared only when the prefix the
#: range would discard is at least 30 s of output and at least four times what it keeps
MIN_PREFIX_SAMPLES = 30 * OUT_RATE
LATE_RANGES = ((F(50), F(55)), (F(76), F(81)))
#: late by the prefix rule (1 728 000 >= 1 440 000 and >= 4 x 240 000)
SHORT_LATE_RANGE = (F(36), F(41))
#: three misses: no prefix at all, a prefix long enough in ratio but under 30 s, and a
#: prefix over 30 s that this range mostly uses (so storing the rest buys nothing)
MISSING_RANGES = ((F(0), F(3)), (F(10), F(12)), (F(31), F(41)))
#: three distinguishable tones, one per third of the long fixture, so a range that read
#: the wrong byte range of a stored stream could not pass as one that read the right one
LONG_TONES = (330, 660, 990)

PREPARATION_SHIM = '''
"""Real FFmpeg for everything except a preparation, which writes and never finishes."""
import os
import sys
import time

args = sys.argv[1:]
if args[-3:-1] == ["-f", "f32le"]:
    out = args[-1]
    with open(out, "wb") as handle:
        handle.write(b"x" * 8192)
    with open(os.path.join(os.path.dirname(out), "shim.pid"), "w") as handle:
        handle.write(str(os.getpid()))
    time.sleep(60)
os.execvp("ffmpeg", ["ffmpeg", *args])
'''


def long_lossy_source(tmp_path: Path, seconds: int, rate: int = SOURCE_RATE) -> Path:
    """``seconds`` of AAC: three distinct tones, one per third of the stream."""
    each = F(seconds, 3)
    assert each.denominator == 1, "the tone sections are counted in whole seconds"
    wav = tmp_path / f"long_sections_{seconds}.wav"
    args: list[str] = []
    for frequency in LONG_TONES:
        args += ["-f", "lavfi",
                 "-i", f"sine=frequency={frequency}:duration={each}:sample_rate={rate}"]
    args += [
        "-filter_complex",
        f"[0:a][1:a][2:a]concat=n=3:v=0:a=1,aresample={rate}[a]",
        "-map", "[a]", "-c:a", "pcm_s16le", str(wav),
    ]
    run(args)
    out = tmp_path / f"long_sections_{seconds}_aac.m4a"
    run(["-i", str(wav), "-c:a", "aac", "-b:a", "192k", str(out)])
    return out


def late_case(
    tmp_path: Path, seconds: int = SHORT_SECONDS
) -> tuple[Project, dict[str, Path]]:
    """One faded, retimed clip over the **whole** of a long lossy stream.

    Because the clip starts at output 0 and selects the whole stream, ``pre_samples``
    for a range is exactly the output time that range starts at: the late ranges below
    discard everything the chain had to build to get there, which is the work the store
    is for.
    """
    media = long_lossy_source(tmp_path, seconds)
    source = audio_source(media)
    assert source.sample_rate == SOURCE_RATE, "the case needs a sample-rate change too"
    project = one_clip_project(
        source, OUT_RATE, source.origin, source.end, F(0), rate=RATE
    )
    project = SetFadesCommand("a", FADE_IN, FADE_OUT).apply(project)
    return project, {"src": media}


def chunked_late_case(tmp_path: Path) -> tuple[Project, dict[str, Path]]:
    """The short late case, plus two clips that force a cut inside the range.

    ``z`` (output 33-43 s, track A2) spans the cut but sits too close to the range to
    pass the prefix rule, so it must still be prepared **job-locally**; ``w`` (output
    37-39 s, track A3) is the clip whose end makes that cut and is only ever in one
    piece. ``a`` passes the rule and is served from the store.
    """
    project, paths = late_case(tmp_path)
    source = next(s for s in project.sources if s.asset_id == "src")
    project = project.with_tracks(
        (*project.tracks, Track("b", TrackKind.AUDIO, "A2"), Track("c", TrackKind.AUDIO, "A3"))
    )
    project = AddClipCommand(
        "src", source.stream_index, "b", F(33),
        source_in=source.origin + F(33), source_out=source.origin + F(43), clip_id="z",
    ).apply(project)
    project = AddClipCommand(
        "src", source.stream_index, "c", F(37),
        source_in=source.origin + F(37), source_out=source.origin + F(39), clip_id="w",
    ).apply(project)
    return project, paths


def watch_prepared_work(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[tuple[str, int, Path]], list[list[str]]]:
    """Count real preparations and real built jobs, running both unchanged.

    Each entry of the first list is ``(clip id, prefix samples, where the bytes went)``,
    which is what separates one complete clip in the window's store from a job-local
    prefix under the staging name.
    """
    calls: list[tuple[str, int, Path]] = []
    jobs: list[list[str]] = []
    real_prepare = prepared_audio.prepare_clip_audio
    real_build_job = exporter.build_job

    def count_preparation(job_plan, clip_id, prefix_samples, *args, **kwargs):
        result = real_prepare(job_plan, clip_id, prefix_samples, *args, **kwargs)
        calls.append((clip_id, prefix_samples, result.path))
        return result

    def count_job(*args, **kwargs):
        job = real_build_job(*args, **kwargs)
        jobs.append(job.args)
        return job

    monkeypatch.setattr(prepared_audio, "prepare_clip_audio", count_preparation)
    monkeypatch.setattr(exporter, "build_job", count_job)
    return calls, jobs


def prepared_reads(args: list[str]) -> dict[str, int]:
    """Every prepared stream one job opens, with the byte offset it opens it at."""
    reads: dict[str, int] = {}
    for index, value in enumerate(args):
        if value == "-skip_initial_bytes":
            reads[args[index + 3]] = int(args[index + 1])
    return reads


def preview_request(
    project: Project, paths: dict[str, Path], start: F, end: F,
    cache: PreviewCache, store: PreparedAudioCache, **kwargs,
):
    """One real preview request through ``prepare_preview``, opting into ``store``."""
    return prepare_preview(
        project, paths, start, end, cache, preset=FLOAT_PCM, prepared_store=store, **kwargs
    )


def test_two_late_previews_share_one_preparation_and_both_are_exact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Two separate late preview requests, one complete preparation, exact sound."""
    project, paths = late_case(tmp_path, LONG_SECONDS)
    source_identity = Identity.of(paths["src"])
    whole = build_plan(project).audio_items[0]
    assert whole.clip_samples == LONG_CLIP_SAMPLES == F(LONG_SECONDS) / RATE * OUT_RATE
    for start, end in LATE_RANGES:
        piece = build_plan(project, start, end).audio_items[0]
        assert piece.pre_samples >= MIN_PREFIX_SAMPLES, (start, piece.pre_samples)
        assert piece.pre_samples >= 4 * piece.samples, (start, piece.samples)

    store = PreparedAudioCache(tmp_path / "window-store")
    cache = PreviewCache(tmp_path / "preview-cache")
    calls, jobs = watch_prepared_work(monkeypatch)

    first = preview_request(project, paths, *LATE_RANGES[0], cache, store)
    assert not first.reused, "prepared audio answered for the rendered preview file"
    first_result = render(first.request)
    assert [(c[0], c[1]) for c in calls] == [("a", LONG_CLIP_SAMPLES)], calls
    entry = calls[0][2]
    assert entry.parent == store.root, f"the complete clip is not the store's: {entry}"
    assert entry.stat().st_size == LONG_CLIP_SAMPLES * 4
    assert store.keys() and store.entry_count == 1 and store.reserved_bytes == 0
    assert store.leases_of(next(iter(store.keys()))) == 0, "the job kept its lease"
    assert not any("stored audio" in w for w in first_result.warnings), first_result.warnings

    second = preview_request(project, paths, *LATE_RANGES[1], cache, store)
    assert not second.reused, "the second range was served the first range's preview file"
    assert second.request.destination != first.request.destination
    second_result = render(second.request)
    # the acceptance count: ONE full preparation for two requests, and the second one
    # is a byte-offset read of those bytes rather than a second pass over the source
    assert len(calls) == 1, f"the second request prepared the clip again: {calls}"
    assert (store.entry_count, store.reserved_bytes) == (1, 0)
    assert store.owned_paths() == frozenset({entry})

    assert len(jobs) == 2, jobs
    offsets = [job[job.index("-skip_initial_bytes") + 1] for job in jobs]
    assert offsets == [str(2_400_000 * 4), str(3_648_000 * 4)], offsets
    for index, job in enumerate(jobs):
        at = job.index("-skip_initial_bytes")
        assert job.count("-i") == 1, f"the source was opened beside the stored clip: {job}"
        assert job[at - 6 : at + 4] == [
            "-f", "f32le", "-ar", str(OUT_RATE), "-ch_layout", "mono",
            "-skip_initial_bytes", offsets[index], "-i", str(entry),
        ], job[at - 6 : at + 4]
        assert str(paths["src"]) not in job and "-ss" not in job, job
        graph = job[job.index("-filter_complex") + 1]
        for second_dsp in ("atempo", "afade", "aresample", "volume="):
            assert second_dsp not in graph, f"the stored clip was re-processed: {second_dsp}"

    # both previews, measured against one independent contiguous render of the same
    # composition at the same sample rate
    reference = render_exact(
        project, paths, tmp_path / "contiguous_late.mkv",
        LATE_RANGES[0][0], LATE_RANGES[1][1], preset=FLOAT_PCM,
    )
    span = LATE_RANGES[1][0] - LATE_RANGES[0][0]
    assert span == F(26), span  # the two windows are 26 output seconds apart
    for (start, end), produced in zip(LATE_RANGES, (first_result, second_result), strict=True):
        plan = build_plan(project, start, end)
        got = audio_samples(produced.path, 0, plan.total_samples, OUT_RATE)
        want = audio_samples(
            reference, int((start - LATE_RANGES[0][0]) * OUT_RATE), plan.total_samples, OUT_RATE
        )
        assert len(got) == len(want) == plan.total_samples, (start, len(got), len(want))
        worst = max(abs(a - b) for a, b in zip(got, want, strict=True))
        assert worst == 0.0, (
            f"the preview of [{start},{end}) differs from the contiguous render by "
            f"{worst:.3e} over {len(want)} samples: wrong byte range, or re-processed"
        )
    # non-vacuity: the two ranges heard different parts of the stream, so an offset
    # taken from the other request would not have matched either reference
    early = audio_samples(first_result.path, 0, 4_800, OUT_RATE)
    assert goertzel(early, 660.0, OUT_RATE) > 4 * goertzel(early, 990.0, OUT_RATE), (
        "the first window is not the middle third of the stream"
    )
    late = audio_samples(second_result.path, 96_000, 4_800, OUT_RATE)
    assert goertzel(late, 990.0, OUT_RATE) > 4 * goertzel(late, 660.0, OUT_RATE), (
        "the second window is not the last third of the stream"
    )

    assert len(cache.entries()) == 2, "a prepared clip replaced the preview cache"
    assert not owned_temps(tmp_path), "a preview job kept a temporary of its own"
    assert Identity.of(paths["src"]) == source_identity, "the render changed its own source"


def test_an_early_or_short_or_used_prefix_prepares_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Three ranges that fail the prefix rule, and the store never writes a byte."""
    project, paths = late_case(tmp_path)
    store = PreparedAudioCache(tmp_path / "window-store")
    cache = PreviewCache(tmp_path / "preview-cache")
    calls, jobs = watch_prepared_work(monkeypatch)

    for start, end in MISSING_RANGES:
        item = build_plan(project, start, end).audio_items[0]
        assert not (
            item.pre_samples >= MIN_PREFIX_SAMPLES and item.pre_samples >= 4 * item.samples
        ), (start, end, item.pre_samples, item.samples)
        result = render(preview_request(project, paths, start, end, cache, store).request)
        assert result.produced_audio_samples == build_plan(project, start, end).total_samples
    assert calls == [], f"a range that keeps its own prefix paid for the whole clip: {calls}"
    assert store.keys() == () and (store.entry_count, store.total_bytes) == (0, 0)
    assert list(store.root.iterdir()) == [], "the store wrote for a range that did not use it"

    # and every one of those ranges really is the ordinary demand-bounded chain
    assert len(jobs) == len(MISSING_RANGES), jobs
    for args in jobs:
        assert "-skip_initial_bytes" not in args, args
        assert str(paths["src"]) in args, "the clip no longer reads its own source"
        graph = args[args.index("-filter_complex") + 1]
        for dsp in ("atempo", "afade", "aresample"):
            assert f"{dsp}=" in graph, f"the chain lost {dsp}: {graph[:400]}"


def test_a_relevant_edit_or_changed_asset_cannot_read_the_old_stored_clip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A gain change or a replaced file names a different clip, never the stored one."""
    project, paths = late_case(tmp_path)
    store = PreparedAudioCache(tmp_path / "window-store")
    cache = PreviewCache(tmp_path / "preview-cache")
    calls, jobs = watch_prepared_work(monkeypatch)

    render(preview_request(project, paths, *SHORT_LATE_RANGE, cache, store).request)
    assert [(c[0], c[1]) for c in calls] == [("a", SHORT_CLIP_SAMPLES)], calls
    old_path = calls[0][2]
    (old_key,) = store.keys()

    edited = SetGainCommand("a", F(1, 2)).apply(project)
    result = render(preview_request(edited, paths, *SHORT_LATE_RANGE, cache, store).request)
    assert len(calls) == 2, f"the edited clip was served the unchanged clip's samples: {calls}"
    assert calls[1][:2] == calls[0][:2], calls
    new_path = calls[1][2]
    assert new_path != old_path and new_path.parent == store.root
    assert store.entry_count == 2 and len(set(store.keys())) == 2
    assert next(iter(store.keys())) == old_key, "the old entry stopped being addressable"
    args = jobs[-1]
    assert prepared_reads(args) == {str(new_path): 1_728_000 * 4}, prepared_reads(args)
    assert str(old_path) not in args, "the stale entry was read for the edited clip"
    assert not any("stored audio" in w for w in result.warnings), result.warnings

    # a re-encode at the same path, with the project still holding the old record:
    # the source checks refuse before the store is consulted at all
    recorded = {"src": Identity.of(paths["src"])}
    other = tmp_path / "different-encode.m4a"
    run([
        "-f", "lavfi",
        "-i", f"sine=frequency=1234:duration={SHORT_SECONDS}:sample_rate={SOURCE_RATE}",
        "-c:a", "aac", "-b:a", "96k", str(other),
    ])
    assert other.stat().st_size != paths["src"].stat().st_size
    paths["src"].write_bytes(other.read_bytes())
    request = preview_request(
        project, paths, *SHORT_LATE_RANGE, cache, store, asset_identities=recorded
    ).request
    with pytest.raises(RenderError, match=r"cannot be used before rendering \[changed\]"):
        render(request)
    assert len(calls) == 2, "a changed asset was prepared under the old clip's name"
    assert store.entry_count == 2 and request.destination not in {c[2] for c in calls}


def test_a_store_with_no_room_falls_back_to_the_exact_path_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Refused capacity is a warning and the ordinary chain, never an approximation."""
    project, paths = late_case(tmp_path)
    budget = SHORT_CLIP_SAMPLES * 4
    store = PreparedAudioCache(tmp_path / "tight-store", max_bytes=budget - 1)
    assert store.max_bytes < budget, "the budget must be the thing that cannot hold this clip"
    cache = PreviewCache(tmp_path / "preview-cache")
    calls, jobs = watch_prepared_work(monkeypatch)

    plan = build_plan(project, *SHORT_LATE_RANGE)
    result = render(preview_request(project, paths, *SHORT_LATE_RANGE, cache, store).request)
    assert calls == [], f"a refused store still decoded the clip: {calls}"
    assert (store.keys(), store.entry_count, store.total_bytes, store.reserved_bytes) == (
        (), 0, 0, 0,
    )
    assert store.owned_paths() == frozenset() and list(store.root.iterdir()) == []

    refusal = [w for w in result.warnings if "stored audio" in w]
    assert len(refusal) == 1, result.warnings
    assert "clip a is processed for this range instead of from stored audio" in refusal[0]
    assert "no room in this store" in refusal[0], refusal[0]
    for claim in ("hit", "cached", "reused"):
        assert claim not in refusal[0], f"the fallback claimed a {claim}: {refusal[0]}"
    args = jobs[-1]
    assert "-skip_initial_bytes" not in args and str(paths["src"]) in args, args

    # exact, not approximate: the same samples the contiguous render makes
    reference = render_exact(
        project, paths, tmp_path / "fallback_reference.mkv", *SHORT_LATE_RANGE,
        preset=FLOAT_PCM,
    )
    got = audio_samples(result.path, 0, plan.total_samples, OUT_RATE)
    want = audio_samples(reference, 0, plan.total_samples, OUT_RATE)
    assert len(got) == len(want) == plan.total_samples
    worst = max(abs(a - b) for a, b in zip(got, want, strict=True))
    assert worst == 0.0, f"the fallback render is not the exact one: {worst:.3e}"


def test_a_cancelled_preparation_leaves_no_entry_no_partial_and_no_lease(
    tmp_path: Path,
):
    """The store never adopts work a stopped child left half-written."""
    project, paths = late_case(tmp_path)
    before = Identity.of(paths["src"])
    store = PreparedAudioCache(tmp_path / "window-store")
    cache = PreviewCache(tmp_path / "preview-cache")
    shim = tmp_path / "ffmpeg-shim"
    shim.write_text(f"#!{sys.executable}\n{PREPARATION_SHIM}", encoding="utf-8")
    shim.chmod(0o755)
    pid_file = store.root / "shim.pid"

    def half_written() -> bool:
        """The store's own partial, opened by the preparation child, with bytes in it."""

        def filled(path: Path) -> bool:
            try:
                return path.suffix == ".f32" and path.stat().st_size > 0
            except OSError:  # taken away underneath us: it is on its way out already
                return False

        return any(filled(path) for path in store.root.iterdir())

    canceller = Canceller(lambda: (wait_for(half_written), wait_for(pid_file.is_file)))
    canceller.start()
    request = preview_request(
        project, paths, *SHORT_LATE_RANGE, cache, store, ffmpeg=str(shim)
    ).request
    try:
        with pytest.raises(RenderCancelled):
            render(request, cancel_event=canceller.event)
    finally:
        canceller.join()

    assert store.keys() == (), "a cancelled preparation published an entry"
    assert (store.entry_count, store.total_bytes, store.reserved_bytes) == (0, 0, 0), (
        "the cancelled writer kept a slot or a byte charge"
    )
    assert store.owned_paths() == frozenset()
    assert not any(path.suffix == ".f32" for path in store.root.iterdir()), (
        f"a cancelled preparation left its partial: {sorted(store.root.iterdir())}"
    )
    assert not request.destination.exists()
    assert owned_temps(tmp_path) == {}, f"the job kept a temporary: {sorted(owned_temps(tmp_path))}"
    assert Identity.of(paths["src"]) == before, "the render changed its own source"
    assert_reaped(int(pid_file.read_text(encoding="utf-8")))


def test_a_source_swapped_mid_job_is_refused_though_nothing_was_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The identity captured for the stored bytes is what the last check compares to."""
    project, paths = late_case(tmp_path)
    store = PreparedAudioCache(tmp_path / "window-store")
    cache = PreviewCache(tmp_path / "preview-cache")
    other = tmp_path / "different-encode.m4a"
    run([
        "-f", "lavfi",
        "-i", f"sine=frequency=1234:duration={SHORT_SECONDS}:sample_rate={SOURCE_RATE}",
        "-c:a", "aac", "-b:a", "96k", str(other),
    ])
    assert other.stat().st_size != paths["src"].stat().st_size

    real_build_job = exporter.build_job
    real_prepare = prepared_audio.prepare_clip_audio
    stored: list[Path] = []
    built: list[list[str]] = []

    def record_preparation(job_plan, clip_id, prefix_samples, *args, **kwargs):
        result = real_prepare(job_plan, clip_id, prefix_samples, *args, **kwargs)
        stored.append(result.path)
        return result

    def build_then_swap(*args, **kwargs):
        job = real_build_job(*args, **kwargs)
        built.append(job.args)
        if len(built) == 1:
            # the preparation has just read the original file and the encode is about to
            # run: nothing else in this job will look at that file again
            paths["src"].write_bytes(other.read_bytes())
        return job

    monkeypatch.setattr(prepared_audio, "prepare_clip_audio", record_preparation)
    monkeypatch.setattr(exporter, "build_job", build_then_swap)

    request = preview_request(project, paths, *SHORT_LATE_RANGE, cache, store).request
    assert not request.asset_identities, "the project recorded nothing for this asset"
    with pytest.raises(RenderError, match=r"cannot be used after rendering \[changed\]") as refused:
        render(request)
    assert "Asset src cannot be used after rendering" in str(refused.value), refused.value
    assert len(built) == 1 and len(stored) == 1, (built, stored)
    assert not request.destination.exists(), "a swapped source published a preview anyway"
    assert owned_temps(tmp_path) == {}, "the refused job kept a temporary"
    # the complete entry had already been committed before the swap, so it survives this
    # render — and the lease this job held on it came back
    assert store.entry_count == 1 and store.owned_paths() == frozenset({stored[0]})
    assert store.leases_of(next(iter(store.keys()))) == 0, "the failed render kept its lease"
    assert store.reserved_bytes == 0


def test_a_chunked_preview_shares_the_stored_clip_and_still_prepares_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """One job: ``a`` from the store in every piece, ``z`` job-local, ``w`` untouched."""
    project, paths = chunked_late_case(tmp_path)
    plan = build_plan(project, *SHORT_LATE_RANGE)
    contributions = {i.clip.id: (i.pre_samples, i.samples) for i in plan.audio_items}
    assert contributions == {
        "a": (1_728_000, 240_000), "z": (144_000, 240_000), "w": (0, 96_000),
    }, contributions
    assert next(i for i in plan.audio_items if i.clip.id == "z").clip_samples == 480_000, (
        "z must span the cut for the job-local path to matter here"
    )

    store = PreparedAudioCache(tmp_path / "window-store")
    cache = PreviewCache(tmp_path / "preview-cache")
    calls, jobs = watch_prepared_work(monkeypatch)

    request = preview_request(project, paths, *SHORT_LATE_RANGE, cache, store).request
    # the chunked path always stages through the 16-bit lossless intermediate, so the
    # delivery preset here is that same one: the comparison stays sample-exact, as it is
    # for the job-local chunk export in the TASK_28b1 case above
    result = render(replace(request, chunk_item_limit=1, preset=LOSSLESS_INTERMEDIATE))
    assert result.chunks == 2, result
    assert len(jobs) == 2, jobs

    # the store prepared only the clip the prefix rule names, and only once
    assert [(c[0], c[1]) for c in calls] == [("a", SHORT_CLIP_SAMPLES), ("z", 384_000)], calls
    entry, local = calls[0][2], calls[1][2]
    assert entry.parent == store.root, entry
    assert local.parent == cache.root and ".audio" in local.name and ".partial." in local.name, (
        f"the unresolved clip is not the job's own slice beside its staging file: {local}"
    )
    assert not store.owns(local), "the store took a job-local slice as its own"
    assert (store.entry_count, store.total_bytes) == (1, SHORT_CLIP_SAMPLES * 4)
    assert store.owned_paths() == frozenset({entry}), "the store took a job-local slice"

    # both pieces read the stored clip and the job-local slice, at their own offsets
    assert prepared_reads(jobs[0]) == {str(entry): 1_728_000 * 4, str(local): 144_000 * 4}
    assert prepared_reads(jobs[1]) == {str(entry): 1_872_000 * 4, str(local): 288_000 * 4}
    assert jobs[0].count("-i") == 3 and str(paths["src"]) in jobs[0], (
        "the clip in one piece only lost its ordinary chain"
    )
    assert jobs[1].count("-i") == 2 and str(paths["src"]) not in jobs[1], jobs[1]

    # and the whole two-piece preview is still the exact composition
    reference = render_exact(project, paths, tmp_path / "chunked_reference.mkv", *SHORT_LATE_RANGE)
    got = audio_samples(result.path, 0, plan.total_samples, OUT_RATE)
    want = audio_samples(reference, 0, plan.total_samples, OUT_RATE)
    assert len(got) == len(want) == plan.total_samples
    worst = max(abs(a - b) for a, b in zip(got, want, strict=True))
    assert worst == 0.0, f"the stored clip changed the composition: {worst:.3e}"
    assert not any("stored audio" in w for w in result.warnings), result.warnings
    leftovers = [p.name for p in cache.root.iterdir() if ".partial" in p.name]
    assert leftovers == [], f"the chunked preview kept a temporary: {leftovers}"
    assert not owned_temps(tmp_path), "the job kept its slice or its pieces"
    assert store.leases_of(next(iter(store.keys()))) == 0, "the chunked job kept its lease"
