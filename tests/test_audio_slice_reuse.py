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
"""

from __future__ import annotations

import sys
import time
from array import array
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path

import pytest

from media_fixtures import HAS_FFMPEG
from test_render_audio_timing import (
    FLOAT_PCM,
    audio_samples,
    audio_source,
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
from video_editor.render.graph import build_audio_prefix_job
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
