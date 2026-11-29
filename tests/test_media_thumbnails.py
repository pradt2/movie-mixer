"""Integration tests: real FFmpeg thumbnail strips (no user films).

Two halves.  The real-tool tests below decode real fixtures and check the strip's
colours, grid and sizes, because those must not move.  The section at the end
drives hand-written children instead, because what is under test there is the
*handling of a child* (TASK_17b): what answer the caller gets and what process is
left behind when the child floods, stalls, over-answers or fails.
"""

import os
import subprocess
import sys
import threading
import time
from fractions import Fraction
from pathlib import Path

import pytest

from media_fixtures import (
    HAS_FFMPEG,
    make_colour_steps,
    make_garbage,
    make_long_video,
    source_from_probe,
)
from video_editor.core.model import StreamSource, TrackKind
from video_editor.media.thumbnails import (
    MAX_BYTES,
    MAX_FRAMES,
    MAX_HEIGHT,
    MAX_WIDTH,
    Cancelled,
    ThumbnailError,
    video_strip,
)

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg required")

F = Fraction

#: the fixture's own order, one solid colour per second
ORDER = ("red", "green", "blue", "magenta", "yellow", "cyan")


def average_colour(frame: bytes) -> tuple[int, int, int]:
    """What the thumbnail really shows: one RGB sample averaged from the frame."""
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
         "-vf", "scale=1:1", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        input=frame, capture_output=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.decode()[-300:]
    assert len(proc.stdout) >= 3, proc.stderr.decode()[-300:]
    return (proc.stdout[0], proc.stdout[1], proc.stdout[2])


#: the colours the fixture is built from, as FFmpeg renders them
PALETTE = {
    "red": (255, 0, 0),
    "green": (0, 128, 0),
    "blue": (0, 0, 255),
    "magenta": (255, 0, 255),
    "yellow": (255, 255, 0),
    "cyan": (0, 255, 255),
}


def name_colour(rgb: tuple[int, int, int]) -> str:
    """The palette colour a thumbnail is nearest to (lossy JPEG drifts a little)."""
    return min(PALETTE, key=lambda name: sum(
        (a - b) ** 2 for a, b in zip(rgb, PALETTE[name], strict=True)
    ))


def frame_size(frame: bytes, tmp_path: Path) -> tuple[int, int]:
    path = tmp_path / "frame.jpg"
    path.write_bytes(frame)
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path)],
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.strip()
    width, height = proc.stdout.strip().split("x")
    return int(width), int(height)


def test_a_strip_shows_the_pictures_at_their_asset_local_times(tmp_path):
    path = make_colour_steps(tmp_path)
    source = source_from_probe(path, stream_index=0)
    assert source.kind is TrackKind.VIDEO

    strip = video_strip(path, source, start=F(0), duration=F(6), interval=F(1),
                        width=64, height=48)
    assert strip.start == F(0)
    assert strip.interval == F(1)
    assert strip.count == 6, f"{strip.count} frames, truncated={strip.truncated}"
    assert not strip.truncated
    assert [name_colour(average_colour(frame)) for frame in strip.frames] == list(ORDER)


def test_a_strip_that_starts_inside_the_stream_starts_there(tmp_path):
    """The grid is the requested one, so frame 0 is the picture at ``start``."""
    path = make_colour_steps(tmp_path)
    source = source_from_probe(path, stream_index=0)
    strip = video_strip(path, source, start=F(2), duration=F(3), interval=F(1),
                        width=64, height=48)
    assert strip.start == F(2)
    assert strip.time_at(0) == F(2) and strip.time_at(2) == F(4)
    assert strip.count == 3
    assert [name_colour(average_colour(frame)) for frame in strip.frames] == [
        "blue", "magenta", "yellow",
    ]
    assert name_colour(average_colour(strip.frame_at(F(4)))) == "yellow"
    assert strip.frame_at(F(1)) is None  # outside the strip, not guessed
    assert strip.frame_at(strip.end) is None


def test_the_grid_follows_the_zoom_not_the_frame_rate(tmp_path):
    path = make_colour_steps(tmp_path)
    source = source_from_probe(path, stream_index=0)
    strip = video_strip(path, source, start=F(0), duration=F(1), interval=F(1, 5),
                        width=48, height=36)
    assert strip.interval == F(1, 5)
    assert strip.count == 5, f"{strip.count} frames at 5 per second"
    # 25 source frames, five samples: a strip is a picture of the shot, not a frame dump
    assert {name_colour(average_colour(frame)) for frame in strip.frames} == {"red"}


def test_thumbnails_stay_small_whatever_the_request(tmp_path):
    path = make_colour_steps(tmp_path)
    source = source_from_probe(path, stream_index=0)
    strip = video_strip(path, source, start=F(0), duration=F(2), interval=F(1),
                        width=4000, height=3000)
    assert (strip.width, strip.height) == (MAX_WIDTH, MAX_HEIGHT)
    assert frame_size(strip.frames[0], tmp_path) == (MAX_WIDTH, MAX_HEIGHT)
    assert strip.nbytes < 6 << 20


def test_every_frame_is_a_real_picture(tmp_path):
    path = make_colour_steps(tmp_path)
    source = source_from_probe(path, stream_index=0)
    strip = video_strip(path, source, start=F(0), duration=F(2), interval=F(1),
                        width=32, height=24)
    for frame in strip.frames:
        assert frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9")


def test_an_audio_stream_is_refused_rather_than_guessed(tmp_path):
    path = make_colour_steps(tmp_path)
    source = StreamSource("steps", 0, TrackKind.AUDIO, F(0), F(6), stream_position=0)
    with pytest.raises(ThumbnailError, match="not a video stream"):
        video_strip(path, source, start=F(0), duration=F(1), interval=F(1),
                    width=32, height=24)


def test_an_unrecorded_stream_position_is_refused(tmp_path):
    path = make_colour_steps(tmp_path)
    source = source_from_probe(path, stream_index=0)
    unknown = StreamSource(**{
        **{name: getattr(source, name) for name in source.__dataclass_fields__},
        "stream_position": None,
    })
    with pytest.raises(ThumbnailError, match="no recorded position"):
        video_strip(path, unknown, start=F(0), duration=F(1), interval=F(1),
                    width=32, height=24)


def test_a_request_beyond_the_material_is_refused(tmp_path):
    path = make_colour_steps(tmp_path)
    source = source_from_probe(path, stream_index=0)
    with pytest.raises(ThumbnailError, match="outside"):
        video_strip(path, source, start=source.end + F(1), duration=F(1), interval=F(1),
                    width=32, height=24)


def test_the_request_size_is_bounded(tmp_path):
    path = make_colour_steps(tmp_path)
    source = source_from_probe(path, stream_index=0)
    tiny = Fraction(1, 500)  # 3 000 thumbnails for six seconds
    assert -(-F(6) // tiny) > MAX_FRAMES
    with pytest.raises(ThumbnailError, match="thumbnails exceeds the limit"):
        video_strip(path, source, start=F(0), duration=F(6), interval=tiny,
                    width=32, height=24)


def test_a_file_that_is_not_media_produces_no_pictures(tmp_path):
    path = make_garbage(tmp_path)
    source = StreamSource("broken", 0, TrackKind.VIDEO, F(0), F(10), stream_position=0)
    with pytest.raises(ThumbnailError, match=r"could not decode|no pictures"):
        video_strip(path, source, start=F(0), duration=F(1), interval=F(1),
                    width=32, height=24)


def test_cancelling_the_extraction_immediately_never_starts_a_child(tmp_path):
    """The Event API, with the old assertion and one more on top of it.

    The predicate API asked "does the caller still want this?" between stdout
    reads, so this test's point was that the predicate was consulted at all.  The
    runner reads the Event **before** it launches, so the same already-stopped
    request now answers :class:`Cancelled` *and* leaves no child to stop — which
    is what makes cancellation independent of whether the decode produces output.
    """
    path = make_long_video(tmp_path, seconds=12)
    source = source_from_probe(path, stream_index=0)
    token = threading.Event()
    token.set()
    before = live_children()
    started = time.monotonic()
    with pytest.raises(Cancelled) as refused:
        video_strip(path, source, start=F(0), duration=F(12), interval=F(1),
                    width=64, height=48, cancel=token)
    assert time.monotonic() - started < 1.0, "a cancelled request still did work"
    assert "before it was started" in str(refused.value), str(refused.value)
    assert live_children() == before, "a stopped request started a decoder anyway"


# --------------------------------------- what happens to the child this call owns
#
# Bounds below come from the environment facts measured for ``media/process.py``
# (``/tmp/opencode/m13/``): a Linux pipe holds **65 536** bytes before its writer
# blocks, a plain child dies **1.3 ms** after ``SIGTERM``, and the runner polls the
# Event every 0.02 s.  The worst honest path for a child that obeys ``SIGTERM`` is
# therefore ~0.024 s, so the 1 s bound is ~40x that.  The fake sleeps for a whole
# minute — exactly what a caller that cannot see the Event sits through — and every
# wait in these tests is bounded, so the defect this task removes fails with a
# message instead of hanging the suite.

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
"""Stand-in for ffmpeg: whole JPEGs, a flood of stderr, then silence."""
import os
import sys
import time

work = os.environ["FAKE_WORK"]
behaviour = os.environ["FAKE_BEHAVIOUR"]
pictures = int(os.environ.get("FAKE_PICTURES", "8"))
frame_bytes = int(os.environ.get("FAKE_FRAME_BYTES", "600"))
flood_bytes = int(os.environ.get("FAKE_FLOOD_BYTES", "73728"))
sleep_seconds = float(os.environ.get("FAKE_SLEEP", "60"))

# every call records its own pid, which is what the test watches for life and death
with open(os.path.join(work, "ffmpeg.calls"), "a") as handle:
    handle.write(str(os.getpid()) + "\n")


def write(name, text):
    with open(os.path.join(work, name), "w") as handle:
        handle.write(text)


def jpeg(index):
    """A payload with JPEG's own markers, so the strip parser sees a whole frame."""
    return b"\xff\xd8" + ("f%05d " % index).encode() + b"\x2a" * frame_bytes + b"\xff\xd9"


def write_frames(count):
    for index in range(count):
        sys.stdout.buffer.write(jpeg(index))
        sys.stdout.buffer.flush()
    # its own account of the whole pictures it put on stdout, so a test can tell
    # "refused a payload it did receive" from "there was nothing to receive"
    write("ffmpeg.frames", str(count))


if behaviour == "flood-then-silence":
    write_frames(pictures)
    written = 0
    index = 0
    while written < flood_bytes:
        line = ("e%06d %s\n" % (index, "x" * 24)).encode()
        sys.stderr.buffer.write(line)
        sys.stderr.buffer.flush()
        written += len(line)
        index += 1
        if index % 100 == 0:
            write("ffmpeg.state", "wrote %d" % written)
    write("ffmpeg.state", "wrote %d" % written)
    write("ffmpeg.ready", "ready %d" % os.getpid())
    time.sleep(sleep_seconds)
    raise SystemExit(0)

if behaviour == "many-frames":
    write_frames(pictures)
    if os.environ.get("FAKE_PARTIAL", "1") == "1":
        sys.stdout.buffer.write(b"\xff\xd8" + b"\x2a" * 64)  # a picture cut short
        sys.stdout.buffer.flush()
    raise SystemExit(0)

if behaviour == "fail":
    sys.stderr.write("FAKE-CHILD-FAILURE\n")
    raise SystemExit(1)

if behaviour == "frames-then-fail":
    # whole pictures first, then FFmpeg's own error line and an unsuccessful exit:
    # a decode that stopped part-way through the window
    write_frames(pictures)
    sys.stderr.write("FAKE-DECODE-STOPPED\n")
    raise SystemExit(1)

raise SystemExit(2)
'''


class FakeFFmpeg:
    """A fake ``ffmpeg`` put on ``PATH``, reporting its pid and its own progress.

    It goes on ``PATH`` rather than being handed in because ``video_strip`` resolves
    the tool with ``shutil.which`` itself.  ``ffmpeg.calls`` holds each child's pid, so
    a test can check that exact process and prove that a stopped request started none.
    ``ffmpeg.state`` holds the child's own stderr byte count: a caller that does not
    drain stderr leaves the child blocked at one pipe-full, so a count past that is a
    readiness signal such a caller can never produce.
    """

    def __init__(self, tmp_path: Path) -> None:
        self.work = tmp_path / "fake-report"
        self.work.mkdir()
        self.bindir = tmp_path / "fake-bin"
        self.bindir.mkdir()
        script = self.bindir / "ffmpeg"
        script.write_text(f"#!{sys.executable}\n{FAKE_FFMPEG}", encoding="utf-8")
        script.chmod(0o755)

    def install(self, monkeypatch, behaviour: str, **sizes) -> None:
        monkeypatch.setenv("FAKE_WORK", str(self.work))
        monkeypatch.setenv("FAKE_BEHAVIOUR", behaviour)
        monkeypatch.setenv("FAKE_FLOOD_BYTES", str(FLOOD_BYTES))
        monkeypatch.setenv("FAKE_SLEEP", str(HANG_SECONDS))
        for name, value in sizes.items():
            monkeypatch.setenv(f"FAKE_{name.upper()}", str(value))
        monkeypatch.setenv(
            "PATH", os.pathsep.join([str(self.bindir), os.environ["PATH"]])
        )

    def call_count(self) -> int:
        try:
            lines = (self.work / "ffmpeg.calls").read_text().split()
        except OSError:
            return 0
        return len(lines)

    def frames_written(self) -> int:
        """Whole JPEGs the child put on stdout, by its own account."""
        try:
            return int((self.work / "ffmpeg.frames").read_text().split()[0])
        except (OSError, IndexError, ValueError):
            return 0  # it wrote none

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
    return StreamSource("fake", 0, TrackKind.VIDEO, F(0), F(30), stream_position=0)


def placeholder(tmp_path: Path) -> Path:
    path = tmp_path / "video.mkv"
    path.write_bytes(b"placeholder input, never read by these tests")
    return path


def ask_for_a_strip(path: Path, token: threading.Event, answers: list) -> threading.Thread:
    """Ask for a strip on its own thread, so a stuck child fails a bounded wait.

    Whatever the call ends with goes into *answers*: an exception if it was cancelled
    or refused, a strip if it was not — and a stopped request must put an exception
    there, never a strip that could be cached and painted.
    """

    def ask() -> None:
        try:
            answers.append(video_strip(
                path, fake_source(), start=F(0), duration=F(6), interval=F(1),
                width=64, height=48, cancel=token,
            ))
        except Exception as exc:  # the answer, whatever it is, is what gets asserted
            answers.append(exc)

    worker = threading.Thread(target=ask, name="test-strip-request", daemon=True)
    worker.start()
    return worker


def test_a_flooding_then_silent_child_is_cancelled_and_reaped(tmp_path, monkeypatch):
    """The defect this task removes, in one child.

    The child answers a few whole JPEGs, writes more than a pipe-full of stderr and
    then sleeps silently with both pipes open.  The old loop read only stdout, so it
    sat in ``stdout.read()`` while the child was stuck in ``write`` and the cancel
    check between reads was never reached; ``_stop`` then terminated it, waited 2 s,
    ``kill()``ed it and never waited again, so the process stayed a zombie until the
    ``Popen`` object happened to be collected.  Now: the answer is ``Cancelled`` and
    not a decode failure, no strip comes back, and the child is gone.
    """
    tools = FakeFFmpeg(tmp_path)
    tools.install(monkeypatch, "flood-then-silence")
    token = threading.Event()
    answers: list = []
    before = live_children()
    worker = ask_for_a_strip(placeholder(tmp_path), token, answers)
    child = tools.wait_for_child()
    written = tools.wait_until_silent()
    assert written > PIPE_FULL_BYTES, f"only {written} bytes of stderr were drained"
    assert child in live_children(), "the fake child is not the one being watched"
    when = time.monotonic()
    token.set()
    worker.join(timeout=30)
    answered = time.monotonic() - when
    assert not worker.is_alive(), "the strip request never came back from its silent child"
    assert answered < CANCEL_BOUND_SECONDS, f"cancel answered in {answered:.3f} s"
    assert len(answers) == 1, answers
    assert isinstance(answers[0], Cancelled), f"a stopped request answered {answers[0]!r}"
    assert not isinstance(answers[0], ThumbnailError), "a stop was reported as a failure"
    assert_reaped(child)
    left = live_children() - before
    assert not left, f"{len(left)} child(ren) outlived the cancelled strip: {sorted(left)}"
    assert live_runner_threads() == [], "a drain thread outlived the cancelled read"
    assert tools.call_count() == 1, "the stopped request was retried"


def test_a_strip_past_its_grid_reports_itself_truncated(tmp_path, monkeypatch):
    """``truncated`` still means "the grid continued", on a hand-counted child.

    Eight whole JPEGs for a six-point grid, then a picture cut short: every whole
    picture is kept (6 < 8 < MAX_FRAMES, so nothing is dropped here), the partial
    payload is not passed on as a frame, and the strip says it did not finish.  The
    child exits by itself and is waited for: the process count comes back.
    """
    tools = FakeFFmpeg(tmp_path)
    tools.install(monkeypatch, "many-frames", pictures=8, frame_bytes=600)
    before = live_children()
    started = time.monotonic()
    strip = video_strip(placeholder(tmp_path), fake_source(), start=F(0), duration=F(6),
                        interval=F(1), width=64, height=48)
    assert time.monotonic() - started < 10.0, "the child was waited for, not outlasted"
    assert strip.count == 8, f"{strip.count} frames for a six-point grid"
    assert strip.truncated, "a strip that ran past its grid claimed to be complete"
    assert all(frame.endswith(b"\xff\xd9") for frame in strip.frames), "a cut picture survived"
    assert_reaped(tools.wait_for_child())
    assert live_children() == before, "a child was left running after a capped strip"


def test_the_frame_cap_still_cuts_the_strip_and_reaps_the_child(tmp_path, monkeypatch):
    """MAX_FRAMES keeps its meaning: the cap is applied, and nothing is left behind."""
    tools = FakeFFmpeg(tmp_path)
    tools.install(monkeypatch, "many-frames", pictures=MAX_FRAMES + 5, frame_bytes=600)
    before = live_children()
    strip = video_strip(placeholder(tmp_path), fake_source(), start=F(0), duration=F(6),
                        interval=F(1), width=64, height=48)
    assert strip.count == MAX_FRAMES, f"{strip.count} frames past the cap of {MAX_FRAMES}"
    assert strip.truncated, "the cut was not reported"
    assert strip.nbytes <= MAX_BYTES, f"{strip.nbytes} bytes kept"
    assert_reaped(tools.wait_for_child())
    assert live_children() == before, "a child was left running after the frame cap"


def test_a_strip_past_its_byte_budget_is_refused_by_name(tmp_path, monkeypatch):
    """MAX_BYTES is a strict capture limit, and the child is stopped for reaching it.

    Seventy pictures of ~100 KB is 7 MB, past the 6 MiB budget.  No strip comes back:
    half a payload painted as a strip is exactly what the timeline must not show.  The
    child that kept writing is terminated **and** reaped, so the refusal does not cost
    a running decoder.
    """
    tools = FakeFFmpeg(tmp_path)
    tools.install(monkeypatch, "many-frames", pictures=70, frame_bytes=100_000)
    before = live_children()
    with pytest.raises(ThumbnailError) as refused:
        video_strip(placeholder(tmp_path), fake_source(), start=F(0), duration=F(6),
                    interval=F(1), width=64, height=48)
    message = str(refused.value)
    assert not isinstance(refused.value, Cancelled), type(refused.value)
    assert str(MAX_BYTES) in message, message
    assert_reaped(tools.wait_for_child())
    assert live_children() == before, "a child was left running past the byte cap"


def test_a_child_that_fails_is_a_failure_and_not_a_cancellation(tmp_path, monkeypatch):
    """The other side of the same rule: an ordinary unsuccessful child stays a failure.

    Bounding the log must not lose the reason, so FFmpeg's own last line is still in
    the message, and the child is waited for rather than left running.
    """
    tools = FakeFFmpeg(tmp_path)
    tools.install(monkeypatch, "fail")
    before = live_children()
    with pytest.raises(ThumbnailError) as refused:
        video_strip(placeholder(tmp_path), fake_source(), start=F(0), duration=F(6),
                    interval=F(1), width=64, height=48)
    assert not isinstance(refused.value, Cancelled), type(refused.value)
    assert "FAKE-CHILD-FAILURE" in str(refused.value), str(refused.value)
    assert_reaped(tools.wait_for_child())
    assert live_children() == before, "a failed child was left running"


def test_unsuccessful_exit_with_whole_frames_is_a_failure_not_a_short_strip(
    tmp_path, monkeypatch
):
    """A decode that failed is a failure whatever it managed to write (TASK_19b).

    Same payload shape as the capped-strip test — whole JPEGs on stdout — but this
    child ends with exit status **1** and FFmpeg's own reason on stderr.  TASK_17b
    treated a non-zero exit as a failure only when *no* frame arrived, so these five
    complete pictures came back as a 5-frame strip for a six-point grid: the timeline
    would draw a picture list that stops short inside the clip, which is the one thing
    this module promises never to hand it.  The frames themselves are proved to have
    been written by the child's own report, so the refusal is about the exit status and
    not about an empty payload.
    """
    tools = FakeFFmpeg(tmp_path)
    tools.install(monkeypatch, "frames-then-fail", pictures=5, frame_bytes=600)
    before = live_children()
    started = time.monotonic()
    with pytest.raises(ThumbnailError) as refused:
        video_strip(placeholder(tmp_path), fake_source(), start=F(0), duration=F(6),
                    interval=F(1), width=64, height=48)
    assert time.monotonic() - started < 10.0, "the child was waited for, not outlasted"
    assert not isinstance(refused.value, Cancelled), type(refused.value)
    assert tools.frames_written() == 5, "the child wrote no frames to be tempted by"
    message = str(refused.value)
    assert "FAKE-DECODE-STOPPED" in message, message  # FFmpeg's reason survives
    assert "stream 0" in message, message  # the stream it failed on is named
    assert_reaped(tools.wait_for_child())
    assert live_children() == before, "a failed child was left running"

