"""Integration tests: real FFmpeg envelope extraction (no user films).

Two halves.  The real-tool tests below measure real fixtures and check the peaks,
times and bounds, because those must not move.  The section at the end drives a
hand-written child instead, because what is under test there is the *handling of a
child* (TASK_17b2): what answer the caller gets and what process is left behind
when the child floods, stalls and is then stopped.
"""

import os
import sys
import threading
import time
from fractions import Fraction
from pathlib import Path

import pytest

from media_fixtures import (
    HAS_FFMPEG,
    make_garbage,
    make_silent_and_tone_streams,
    make_tone,
    make_tone_window,
    source_from_probe,
)
from video_editor.core.model import StreamSource, TrackKind
from video_editor.media.waveform import (
    MAX_BUCKETS,
    MAX_WINDOW_SECONDS,
    METADATA_LIMIT,
    Cancelled,
    WaveformError,
    audio_envelope,
    bucket_samples_for,
)

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg required")

F = Fraction

#: one output frame per bucket: fine enough to place a cut by eye
BUCKET = F(1, 25)
#: these synthetic tones sit around -18 dBFS, so "loud" is relative to that
LOUD = 0.05
QUIET = 1e-3


def test_a_tone_measures_loud_and_silence_is_a_measurement_too(tmp_path):
    """Loud where the tone is, quiet where it is not, at the right asset-local time."""
    path = make_tone_window(tmp_path, "gap.mkv", 660, start=2, end=4, total=6)
    source = source_from_probe(path, stream_index=1)
    assert source.kind is TrackKind.AUDIO

    envelope = audio_envelope(path, source, start=F(0), duration=F(6), bucket=BUCKET)
    assert envelope.source_key == (source.asset_id, source.stream_index)
    assert envelope.start == F(0)
    # the bucket is what was actually measured, as an exact rational of the rate
    assert envelope.bucket == Fraction(bucket_samples_for(envelope.sample_rate, BUCKET),
                                       envelope.sample_rate)
    assert abs(envelope.bucket - BUCKET) <= Fraction(1, envelope.sample_rate)
    assert envelope.count == pytest.approx(6 / envelope.bucket, abs=2)

    loud = [at for at in (F(9, 4), F(5, 2), F(7, 2), F(15, 4)) if envelope.peak_at(at) > LOUD]
    quiet = [at for at in (F(1, 4), F(1), F(5), F(11, 2)) if envelope.peak_at(at) < QUIET]
    assert len(loud) == 4, [str(at) for at in loud]
    assert len(quiet) == 4, [str(at) for at in quiet]
    assert not envelope.is_silent
    assert envelope.peak_level / QUIET > 50


def test_the_edge_of_the_sound_sits_where_the_media_says_it_does(tmp_path):
    """Bucket index times bucket width recovers the tone's start, exactly."""
    path = make_tone_window(tmp_path, "edge.mkv", 440, start=2, end=4, total=6)
    source = source_from_probe(path, stream_index=1)
    envelope = audio_envelope(path, source, start=F(0), duration=F(6), bucket=BUCKET)

    first_loud = next(i for i, peak in enumerate(envelope.peaks) if peak > LOUD)
    onset = envelope.start + first_loud * envelope.bucket
    assert abs(onset - F(2)) <= envelope.bucket, f"onset {onset}, bucket {envelope.bucket}"
    last_loud = max(i for i, peak in enumerate(envelope.peaks) if peak > LOUD)
    offset = envelope.start + (last_loud + 1) * envelope.bucket
    assert abs(offset - F(4)) <= 2 * envelope.bucket


def test_extraction_addresses_the_stream_by_position_not_by_guess(tmp_path):
    """A file with a loud stream and a silent one: each position measures its own."""
    path = make_silent_and_tone_streams(tmp_path, "two_audio.mkv", frequency=880)
    loud = source_from_probe(path, stream_index=1)
    silent = source_from_probe(path, stream_index=2)
    assert (loud.stream_position, silent.stream_position) == (0, 1)

    loud_envelope = audio_envelope(path, loud, start=F(0), duration=F(4), bucket=BUCKET)
    silent_envelope = audio_envelope(path, silent, start=F(0), duration=F(4), bucket=BUCKET)
    assert loud_envelope.peak_level > LOUD
    assert silent_envelope.is_silent, silent_envelope.peaks[:10]
    assert loud_envelope.source_key != silent_envelope.source_key


def test_measured_material_is_clipped_to_the_stream_itself(tmp_path):
    """Asking past the end of the stream shortens the window; it never invents it."""
    path = make_tone(tmp_path, "tone.wav", 660, seconds=3)
    source = source_from_probe(path, stream_index=0)
    envelope = audio_envelope(path, source, start=F(2), duration=F(10), bucket=BUCKET)
    assert envelope.duration <= source.end - F(2) + BUCKET
    assert envelope.end <= source.end + BUCKET


def test_a_decimated_overview_says_it_is_decimated(tmp_path):
    """An overview may be measured on a decimated copy — and records that it was."""
    path = make_tone_window(tmp_path, "gap2.mkv", 660, start=2, end=4, total=6)
    source = source_from_probe(path, stream_index=1)
    envelope = audio_envelope(
        path, source, start=F(0), duration=F(6), bucket=F(1, 10), sample_rate=4000
    )
    assert envelope.sample_rate == 4000
    assert envelope.decimated
    assert envelope.bucket == F(1, 10)
    assert envelope.peak_at(F(3)) > LOUD and envelope.peak_at(F(1)) < QUIET


def test_a_video_stream_is_refused_rather_than_guessed(tmp_path):
    path = make_tone_window(tmp_path, "gap.mkv", 660, start=1, end=2, total=3)
    video = source_from_probe(path, stream_index=0)
    with pytest.raises(WaveformError, match="not an audio stream"):
        audio_envelope(path, video, start=F(0), duration=F(1), bucket=BUCKET)


def test_an_unrecorded_stream_position_is_refused(tmp_path):
    """Addressing has to be known: guessing could measure a different soundtrack."""
    path = make_tone(tmp_path, "tone.wav", 660, seconds=3)
    source = source_from_probe(path, stream_index=0)
    unknown = StreamSource(**{
        **{name: getattr(source, name) for name in source.__dataclass_fields__},
        "stream_position": None,
    })
    with pytest.raises(WaveformError, match="no recorded position"):
        audio_envelope(path, unknown, start=F(0), duration=F(1), bucket=BUCKET)


def test_material_that_is_not_there_is_refused(tmp_path):
    path = make_tone(tmp_path, "tone.wav", 660, seconds=3)
    source = source_from_probe(path, stream_index=0)
    with pytest.raises(WaveformError, match="outside"):
        audio_envelope(path, source, start=source.end + F(1), duration=F(1), bucket=BUCKET)


def test_the_request_size_is_bounded(tmp_path):
    path = make_tone(tmp_path, "tone.wav", 660, seconds=6)
    source = source_from_probe(path, stream_index=0)
    tiny = Fraction(1, 4000)  # 24 000 buckets for six seconds
    assert -(-F(6) // tiny) > MAX_BUCKETS
    with pytest.raises(WaveformError, match="buckets exceeds the limit"):
        audio_envelope(path, source, start=F(0), duration=F(6), bucket=tiny)


def test_an_absurd_window_is_refused_before_anything_runs(tmp_path):
    """A stream with unknown end must not turn into a whole-film measurement."""
    source = StreamSource("unknown", 0, TrackKind.AUDIO, F(0), None,
                          sample_rate=48000, stream_position=0)
    nowhere = tmp_path / "never-read.wav"
    with pytest.raises(WaveformError, match="exceeds the"):
        audio_envelope(nowhere, source, start=F(0),
                       duration=F(MAX_WINDOW_SECONDS * 4), bucket=F(1))
    assert not nowhere.exists()


def test_a_bucket_spanning_minutes_is_refused():
    with pytest.raises(WaveformError, match="more than a minute"):
        bucket_samples_for(48000, F(600))


def test_a_file_that_is_not_media_is_reported(tmp_path):
    """Nothing is decoded: the failure is reported, an empty envelope is not."""
    path = make_garbage(tmp_path)
    source = StreamSource("broken", 0, TrackKind.AUDIO, F(0), F(10),
                          sample_rate=48000, stream_position=0)
    with pytest.raises(WaveformError, match=r"could not decode|no audio was measured"):
        audio_envelope(path, source, start=F(0), duration=F(1), bucket=BUCKET)


def test_cancelling_immediately_produces_nothing(tmp_path):
    """The Event API, with the old assertion and one more on top of it.

    The predicate API asked "does the caller still want this?" between stdout
    reads, so this test's point was that the predicate was consulted at all.  The
    runner reads the Event **before** it launches, so the same already-stopped
    request now answers :class:`Cancelled` *and* leaves no child to stop — which
    is what makes cancellation independent of whether the measurement produces
    output at all.
    """
    path = make_tone(tmp_path, "long.wav", 440, seconds=60)
    source = source_from_probe(path, stream_index=0)
    token = threading.Event()
    token.set()
    before = live_children()
    started = time.monotonic()
    with pytest.raises(Cancelled) as stopped:
        audio_envelope(path, source, start=F(0), duration=F(60), bucket=F(1, 10),
                       cancel=token)
    assert time.monotonic() - started < 1.0, "a cancelled request still did work"
    assert "before it was started" in str(stopped.value), str(stopped.value)
    assert live_children() == before, "a stopped request started a decoder anyway"


def test_cancelling_midway_stops_promptly(tmp_path):
    """A stop request landing on a real decode in flight is answered, not ignored.

    The old version counted predicate calls; an Event has no calls to count, so the
    strength moves to what that version could not show.  The child is watched in the
    kernel's own child list, so the Event is only set once a decode is genuinely
    running (measured: the child is visible ~1 ms after the call starts, against a
    decode of this window in ~250 ms), the answer is a cancellation rather than a
    half-measured envelope, it comes back in the same bounded wait the fake-child
    regression allows rather than the 20 s the old test tolerated, and the child the
    call started is gone again.
    """
    path = make_tone(tmp_path, "long2.wav", 440, seconds=120)
    source = source_from_probe(path, stream_index=0)
    token = threading.Event()
    answers: list = []
    before = live_children()
    worker = ask_for_an_envelope(path, source, token, answers, duration=F(120))
    child = wait_for_new_child(before)
    when = time.monotonic()
    token.set()
    worker.join(timeout=30)
    answered = time.monotonic() - when
    assert not worker.is_alive(), "the envelope request never came back from its decode"
    assert answered < CANCEL_BOUND_SECONDS, f"cancel answered in {answered:.3f} s"
    assert len(answers) == 1, answers
    assert isinstance(answers[0], Cancelled), f"a stopped request answered {answers[0]!r}"
    assert not isinstance(answers[0], WaveformError), "a stop was reported as a failure"
    assert_reaped(child)
    assert live_children() == before, "the stopped decode was left behind"


# --------------------------------------- what happens to the child this call owns
#
# Bounds below come from the environment facts measured for ``media/process.py``
# (``/tmp/opencode/m13/``): a Linux pipe holds **65 536** bytes before its writer
# blocks, and the runner polls the cancel Event every 0.02 s.  The worst honest path
# for a child that obeys ``SIGTERM`` is therefore ~0.024 s, so the 1 s bound is ~40x
# that.  The fake sleeps for a whole minute — exactly what a caller that cannot see
# the Event sits through — and every wait in these tests is bounded, so the defect
# this task removes fails with a message instead of hanging the suite.

#: measured Linux pipe capacity
PIPE_FULL_BYTES = 65_536
#: more than one pipe-full: a caller that does not drain stderr stays blocked here
FLOOD_BYTES = PIPE_FULL_BYTES + 8_192
#: cancelling a fake child must answer within this
CANCEL_BOUND_SECONDS = 1.0
#: the fake's own sleep: what an uncancellable caller sits through
HANG_SECONDS = 60
#: how long a test waits for the fake child to report that it is ready
READY_SECONDS = 20.0


def live_children() -> set[int]:
    """Direct children of this test process, from the kernel's own child list."""
    found: set[int] = set()
    for task in Path("/proc/self/task").iterdir():
        try:
            text = (task / "children").read_text()
        except OSError:  # a thread that ended between listing and reading
            continue
        found.update(int(field) for field in text.split())
    return found


def wait_for_new_child(before: set[int], within: float = READY_SECONDS) -> int:
    """A child this call started, once the kernel says it exists.

    Watching the child list is what makes "midway" mean something instead of being a
    guess about timing: the Event is set only once a decode is really running.
    """
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        new = live_children() - before
        if new:
            return max(new)
        time.sleep(0.001)
    raise AssertionError(f"no extraction child appeared within {within} s")


def assert_reaped(pid: int) -> None:
    """Gone entirely: an unreaped child stays a zombie that ``os.kill`` answers to."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    pytest.fail(f"pid {pid} is still there: a live process or an unreaped zombie was left")


def live_runner_threads() -> list[str]:
    """Runner drain threads still alive: none may outlive the call that started them."""
    return sorted(
        thread.name for thread in threading.enumerate()
        if thread.name.startswith("process-runner-")
    )


FAKE_FFMPEG = r'''
"""Stand-in for ffmpeg: a few buckets of astats answer, a flood of stderr, silence."""
import os
import sys
import time
from fractions import Fraction

work = os.environ["FAKE_WORK"]
buckets = int(os.environ.get("FAKE_BUCKETS", "5"))
bucket_seconds = float(os.environ.get("FAKE_BUCKET_SECONDS", "0.2"))
sample_rate = int(os.environ.get("FAKE_SAMPLE_RATE", "48000"))
flood_bytes = int(os.environ.get("FAKE_FLOOD_BYTES", "73728"))
sleep_seconds = float(os.environ.get("FAKE_SLEEP", "60"))

# every call records its own pid, which is what the test watches for life and death
with open(os.path.join(work, "ffmpeg.calls"), "a") as handle:
    handle.write(str(os.getpid()) + "\n")


def write(name, text):
    with open(os.path.join(work, name), "w") as handle:
        handle.write(text)


def print_bucket(index):
    """One bucket of ordinary ``ametadata`` output: a frame line and a peak line.

    Returns the bytes it put on stdout, so a caller can count its own answer.
    """
    stamp = Fraction(index) * Fraction(str(bucket_seconds))
    text = (
        "frame:%-4d pts:%-8d pts_time:%.6f\n"
        % (index, int(index * bucket_seconds * sample_rate), float(stamp))
    ) + "lavfi.astats.Overall.Peak_level=-18.063656\n"
    sys.stdout.write(text)
    sys.stdout.flush()
    return len(text)


for index in range(buckets):
    print_bucket(index)

written = 0
index = 0
while written < flood_bytes:
    line = ("e%06d %s\n" % (index, "x" * 24)).encode()
    sys.stderr.buffer.write(line)
    sys.stderr.buffer.flush()
    written += len(line)
    index += 1
write("ffmpeg.state", "wrote %d" % written)
write("ffmpeg.ready", "ready %d" % os.getpid())
time.sleep(sleep_seconds)
raise SystemExit(0)
'''


class FakeFFmpeg:
    """A fake ``ffmpeg`` put on ``PATH``, reporting its pid and its own progress.

    It goes on ``PATH`` rather than being handed in because ``audio_envelope``
    resolves the tool with ``shutil.which`` itself.  ``ffmpeg.calls`` holds each
    child's pid, so a test can check that exact process.  ``ffmpeg.state`` holds the
    child's own stderr byte count: a caller that does not drain stderr leaves the
    child blocked at one pipe-full, so a count past that is a readiness signal such a
    caller can never produce.
    """

    def __init__(self, tmp_path: Path) -> None:
        self.work = tmp_path / "fake-report"
        self.work.mkdir()
        self.bindir = tmp_path / "fake-bin"
        self.bindir.mkdir()
        script = self.bindir / "ffmpeg"
        script.write_text(f"#!{sys.executable}\n{FAKE_FFMPEG}", encoding="utf-8")
        script.chmod(0o755)

    def install(self, monkeypatch, buckets: int = 5, flood_bytes: int = FLOOD_BYTES,
                sleep: float = HANG_SECONDS) -> None:
        monkeypatch.setenv("FAKE_WORK", str(self.work))
        monkeypatch.setenv("FAKE_BUCKETS", str(buckets))
        monkeypatch.setenv("FAKE_FLOOD_BYTES", str(flood_bytes))
        monkeypatch.setenv("FAKE_SLEEP", str(sleep))
        monkeypatch.setenv(
            "PATH", os.pathsep.join([str(self.bindir), os.environ["PATH"]])
        )

    def call_count(self) -> int:
        try:
            lines = (self.work / "ffmpeg.calls").read_text().split()
        except OSError:
            return 0
        return len(lines)

    def wait_for_child(self, within: float = READY_SECONDS) -> int:
        """The pid of the newest fake child, once it has started."""
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            if self.call_count():
                return int((self.work / "ffmpeg.calls").read_text().split()[-1])
            time.sleep(0.01)
        raise AssertionError(f"the fake ffmpeg never started within {within} s")

    def wait_until_silent(self, within: float = READY_SECONDS) -> int:
        """Its stderr byte count, once it stopped writing and went to sleep.

        Only a caller that read every byte past a pipe-full can let the child get
        this far; the old one-pipe-at-a-time loop left it stuck in ``write``.
        """
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            try:
                if (self.work / "ffmpeg.ready").read_text().startswith("ready"):
                    return int((self.work / "ffmpeg.state").read_text().split()[1])
            except (OSError, IndexError, ValueError):
                pass  # not there yet
            time.sleep(0.01)
        raise AssertionError(
            f"the child never wrote {FLOOD_BYTES} bytes of stderr within {within} s: "
            "its stderr pipe was never drained"
        )


def fake_source() -> StreamSource:
    """The material the fake child is asked about; it never opens the file."""
    return StreamSource("fake", 0, TrackKind.AUDIO, F(0), F(30),
                        sample_rate=48000, stream_position=0)


def placeholder(tmp_path: Path) -> Path:
    path = tmp_path / "audio.wav"
    path.write_bytes(b"placeholder input, never read by these tests")
    return path


def ask_for_an_envelope(path: Path, source: StreamSource, token: threading.Event,
                        answers: list, duration: Fraction | None = None) -> threading.Thread:
    """Ask for an envelope on its own thread, so a stuck child fails a bounded wait.

    Whatever the call ends with goes into *answers*: an exception if it was cancelled
    or refused, an envelope if it was not — and a stopped request must put an
    exception there, never an envelope that could be cached and painted.
    """
    window = F(6) if duration is None else duration

    def ask() -> None:
        try:
            answers.append(audio_envelope(
                path, source, start=F(0), duration=window, bucket=F(1, 5),
                cancel=token,
            ))
        except Exception as exc:  # the answer, whatever it is, is what gets asserted
            answers.append(exc)

    worker = threading.Thread(target=ask, name="test-envelope-request", daemon=True)
    worker.start()
    return worker


def test_a_flooding_then_silent_child_is_cancelled_and_reaped(tmp_path, monkeypatch):
    """The defect this task removes, in one child.

    The child answers five buckets of ordinary astats output, writes more than a
    pipe-full of stderr and then sleeps silently with both pipes open.  The old loop
    read only stdout, so it sat waiting on stdout while the child was stuck in
    ``write`` and the cancel check between reads was never reached; ``_stop`` then
    terminated it, waited 2 s, ``kill()``ed it and never waited again, so the process
    stayed a zombie until the ``Popen`` object happened to be collected.  Now: the
    answer is ``Cancelled`` and not a measurement failure, no envelope comes back,
    and the child is gone.
    """
    tools = FakeFFmpeg(tmp_path)
    tools.install(monkeypatch)
    token = threading.Event()
    answers: list = []
    before = live_children()
    worker = ask_for_an_envelope(placeholder(tmp_path), fake_source(), token, answers)
    child = tools.wait_for_child()
    written = tools.wait_until_silent()
    assert written > PIPE_FULL_BYTES, f"only {written} bytes of stderr were drained"
    assert child in live_children(), "the fake child is not the one being watched"
    when = time.monotonic()
    token.set()
    worker.join(timeout=30)
    answered = time.monotonic() - when
    assert not worker.is_alive(), "the envelope request never came back from its silent child"
    assert answered < CANCEL_BOUND_SECONDS, f"cancel answered in {answered:.3f} s"
    assert len(answers) == 1, answers
    assert isinstance(answers[0], Cancelled), f"a stopped request answered {answers[0]!r}"
    assert not isinstance(answers[0], WaveformError), "a stop was reported as a failure"
    assert_reaped(child)
    left = live_children() - before
    assert not left, f"{len(left)} child(ren) outlived the cancelled measurement: {sorted(left)}"
    assert live_runner_threads() == [], "a drain thread outlived the cancelled read"
    assert tools.call_count() == 1, "the stopped request was retried"


def test_an_answer_past_the_bucket_cap_is_refused_not_parsed_short(tmp_path, monkeypatch):
    """The reading loop's old mid-stream guard, now applied to a finished child.

    The request is legal (30 buckets for 6 s at 0.2 s), but the child prints far
    more than the request was allowed for.  Cutting the list short would paint a
    waveform that stops in the middle of the clip, so the answer is refused by name.
    """
    tools = FakeFFmpeg(tmp_path)
    tools.install(monkeypatch, buckets=MAX_BUCKETS + 1, flood_bytes=0, sleep=0)
    before = live_children()
    with pytest.raises(WaveformError, match=rf"more than {MAX_BUCKETS} buckets"):
        audio_envelope(placeholder(tmp_path), fake_source(), start=F(0), duration=F(6),
                       bucket=F(1, 5))
    left = live_children() - before
    assert not left, f"{len(left)} child(ren) outlived the refused answer: {sorted(left)}"
    assert live_runner_threads() == [], "a drain thread outlived the refused answer"


def test_an_answer_past_the_capture_budget_is_refused_by_name(tmp_path, monkeypatch):
    """A child printing past the metadata budget is refused, not read short.

    One legal bucket is about 77 B of the fake's output, so this many buckets is
    well past ``METADATA_LIMIT``; the run is stopped while it is still writing and
    the caller is told which bound it passed.
    """
    tools = FakeFFmpeg(tmp_path)
    tools.install(monkeypatch, buckets=8000, flood_bytes=0, sleep=0)
    before = live_children()
    with pytest.raises(WaveformError, match=rf"{METADATA_LIMIT}"):
        audio_envelope(placeholder(tmp_path), fake_source(), start=F(0), duration=F(6),
                       bucket=F(1, 5))
    left = live_children() - before
    assert not left, f"{len(left)} child(ren) outlived the oversized answer: {sorted(left)}"
    assert live_runner_threads() == [], "a drain thread outlived the oversized answer"
