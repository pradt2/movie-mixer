"""FFmpeg single-stream preview extraction (used when Qt cannot address a stream).

Two halves.  The real-tool tests below extract real fixtures and check which
stream and which window came back, because those must not move.  The fake-child
section at the end drives a hand-written child instead, because what is under
test there is the *handling of a child* (TASK_17c): what answer the caller gets,
which file it leaves behind and which process survives when the child floods its
stderr, stalls silently and is then stopped.
"""

import logging
import os
import sys
import threading
import time
from fractions import Fraction
from pathlib import Path

import pytest

from media_fixtures import HAS_FFMPEG, make_mixed
from video_editor.media.extractor import (
    StreamPreview,
    StreamPreviewCancelled,
    extract_stream_window,
)
from video_editor.media.ffprobe import probe_file

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="requires ffmpeg")

F = Fraction
TOL = Fraction(1, 4)


def test_audio_stream_preview_contains_only_that_stream(tmp_path):
    source = make_mixed(tmp_path)  # video + eng 440 Hz + fre 880 Hz
    preview = extract_stream_window(
        source, 2, kind="audio", start=F(0), duration=F(4), out_dir=tmp_path
    )
    assert preview is not None
    result = probe_file(preview.path)
    assert result.ok, result.error
    kinds = [s.kind.value for s in result.metadata.streams]
    assert kinds == ["audio"], "preview must contain exactly the selected stream"
    lang = result.metadata.streams[0].language
    assert lang == "fre"
    duration = result.metadata.streams[0].duration or result.metadata.container_duration
    assert duration is not None and abs(duration - F(4)) <= TOL
    assert preview.window_start == F(0)


def test_video_stream_preview_window_offset(tmp_path):
    source = make_mixed(tmp_path)
    preview = extract_stream_window(
        source, 0, kind="video", start=F(2), duration=F(3), out_dir=tmp_path
    )
    assert preview is not None
    result = probe_file(preview.path)
    assert result.ok, result.error
    kinds = [s.kind.value for s in result.metadata.streams]
    assert kinds == ["video"]
    assert preview.window_start == F(2)
    assert preview.covers(F(3))
    assert not preview.covers(F(5))  # half-open window


def test_missing_source_returns_none(tmp_path):
    assert (
        extract_stream_window(tmp_path / "nope.mkv", 0, kind="audio", start=F(0), duration=F(5))
        is None
    )


# ------------------------------------- what happens to the child and the file it owns
#
# Bounds come from the environment facts measured for ``media/process.py``: a Linux
# pipe holds **65 536** bytes before its writer blocks, and the runner polls the cancel
# Event every 0.02 s, so the worst honest path for a child that obeys ``SIGTERM`` is
# ~0.024 s and the 1 s bound below is ~40x that.  The fake sleeps for a whole minute -
# exactly what the old uncancellable call sat through - and every wait here is bounded,
# so the defect this task removes fails with a message instead of hanging the suite.

#: measured Linux pipe capacity
PIPE_FULL_BYTES = 65_536
#: more than one pipe-full: a caller that does not drain stderr never gets past this
FLOOD_BYTES = PIPE_FULL_BYTES + 8_192
#: cancelling a fake child must answer within this
CANCEL_BOUND_SECONDS = 1.0
#: the fake's own sleep: what a caller with no Event sits through
HANG_SECONDS = 60
#: how long a test waits for the fake child to report that it is ready
READY_SECONDS = 20.0
#: how long a test waits for the extraction call itself to come back
JOIN_SECONDS = 30.0
#: what the fake leaves at its output path: what a stopped extraction must remove
PARTIAL_MARK = b"partial preview bytes, never a complete container\n"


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
"""Stand-in for ffmpeg: a half-written output file, a flood of stderr, silence."""
import os
import sys
import time

work = os.environ["FAKE_WORK"]
flood_bytes = int(os.environ.get("FAKE_FLOOD_BYTES", "73728"))
sleep_seconds = float(os.environ.get("FAKE_SLEEP", "60"))
exit_status = int(os.environ.get("FAKE_STATUS", "0"))
failure = os.environ.get("FAKE_FAILURE", "")

# ffmpeg names its output last, and that path is the only file this child may write
output = sys.argv[-1]
with open(os.path.join(work, "ffmpeg.calls"), "a") as handle:
    handle.write("%d %s\n" % (os.getpid(), output))

# what an extraction leaves behind when it is stopped mid-write
with open(output, "wb") as handle:
    handle.write(b"partial preview bytes, never a complete container\n")

written = 0
index = 0
while written < flood_bytes:
    line = ("e%06d %s\n" % (index, "x" * 24)).encode()
    sys.stderr.buffer.write(line)
    sys.stderr.buffer.flush()
    written += len(line)
    index += 1
if failure:
    sys.stderr.write(failure + "\n")
    sys.stderr.flush()
with open(os.path.join(work, "ffmpeg.ready"), "w") as handle:
    handle.write("ready %d %d\n" % (os.getpid(), written))
time.sleep(sleep_seconds)
raise SystemExit(exit_status)
'''


class FakeFFmpeg:
    """A fake ``ffmpeg`` on ``PATH``, reporting its pid, its output path and its progress.

    It goes on ``PATH`` rather than being handed in because ``extract_stream_window``
    resolves the tool with ``shutil.which`` itself.  ``ffmpeg.calls`` holds each child's
    pid *and the output path it was given*, which is what turns "only that request's own
    partial file" into a measurable claim.  ``ffmpeg.ready`` appears only after the child
    has written its whole flood of stderr: a caller that leaves one pipe-full unread can
    never let the child get that far.
    """

    def __init__(self, tmp_path: Path) -> None:
        self.work = tmp_path / "fake-report"
        self.work.mkdir()
        self.bindir = tmp_path / "fake-bin"
        self.bindir.mkdir()
        script = self.bindir / "ffmpeg"
        script.write_text(f"#!{sys.executable}\n{FAKE_FFMPEG}", encoding="utf-8")
        script.chmod(0o755)

    def install(self, monkeypatch, flood_bytes: int = FLOOD_BYTES, sleep: float = HANG_SECONDS,
                status: int = 0, failure: str = "") -> None:
        monkeypatch.setenv("FAKE_WORK", str(self.work))
        monkeypatch.setenv("FAKE_FLOOD_BYTES", str(flood_bytes))
        monkeypatch.setenv("FAKE_SLEEP", str(sleep))
        monkeypatch.setenv("FAKE_STATUS", str(status))
        monkeypatch.setenv("FAKE_FAILURE", failure)
        monkeypatch.setenv(
            "PATH", os.pathsep.join([str(self.bindir), os.environ["PATH"]])
        )

    def calls(self) -> list[tuple[int, Path]]:
        """``(pid, output path)`` of every child that has started, in order."""
        try:
            lines = (self.work / "ffmpeg.calls").read_text().splitlines()
        except OSError:
            return []
        found: list[tuple[int, Path]] = []
        for line in lines:
            fields = line.split()
            if fields:
                found.append((int(fields[0]), Path(fields[1])))
        return found

    def wait_for_ready(self, within: float = READY_SECONDS) -> tuple[int, int, Path]:
        """The newest child's ``(pid, stderr bytes, output path)``, once it sleeps.

        Reaching the marker means its stderr was drained past one pipe-full, so this is
        a readiness signal the old undraining caller could not have produced.
        """
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            try:
                marker = (self.work / "ffmpeg.ready").read_text().split()
                child_pid, written = int(marker[1]), int(marker[2])
                pid, output = self.calls()[-1]
                if pid == child_pid:
                    return pid, written, output
            except (OSError, IndexError, ValueError):
                pass  # not there yet
            time.sleep(0.01)
        raise AssertionError(
            f"the fake ffmpeg never wrote {FLOOD_BYTES} bytes of stderr and went quiet "
            f"within {within} s: its stderr pipe was never drained"
        )


def placeholder(tmp_path: Path) -> Path:
    """The input the fake child is asked about; it never opens the file."""
    path = tmp_path / "input.mkv"
    path.write_bytes(b"placeholder input, never read by these tests")
    return path


def ask_for_a_preview(asset_path: Path, out_dir: Path, token: threading.Event,
                      answers: list) -> threading.Thread:
    """Ask for a preview on its own thread, so a stuck child fails a bounded wait.

    Whatever the call ends with goes into *answers*: an exception if it was cancelled or
    failed, a preview if it was not - and a stopped request must put an exception there,
    never a half-written file that could be played as if it were a preview.
    """

    def ask() -> None:
        try:
            answers.append(extract_stream_window(
                asset_path, 2, kind="audio", start=F(0), duration=F(4),
                out_dir=out_dir, cancel=token,
            ))
        except Exception as exc:  # the answer, whatever it is, is what gets asserted
            answers.append(exc)

    worker = threading.Thread(target=ask, name="test-preview-request", daemon=True)
    worker.start()
    return worker


def test_a_flooding_then_silent_child_is_cancelled_and_reaped(tmp_path, monkeypatch):
    """The defect this task removes, in one child.

    The old call was ``subprocess.run(cmd, capture_output=True, timeout=timeout)`` on a
    name fixed for the whole directory: it had no Event to look at at all, so this child
    - one partial file, more than a pipe-full of stderr, then a minute of silence - was
    sat through to its exit, and its half-written file stayed in the caller's directory
    for the next request to overwrite.  Now: the answer is ``StreamPreviewCancelled`` and
    not a ``None`` that would read as "FFmpeg cannot preview this stream", the child is
    terminated **and reaped**, and the only file that disappears is this request's own.
    """
    tools = FakeFFmpeg(tmp_path)
    tools.install(monkeypatch)
    previews = tmp_path / "previews"
    previews.mkdir()
    someone_elses = previews / "previous.mka"
    someone_elses.write_bytes(b"a file this request does not own\n")
    token = threading.Event()
    answers: list = []
    before = live_children()
    worker = ask_for_a_preview(placeholder(tmp_path), previews, token, answers)
    child, written, partial = tools.wait_for_ready()
    assert written > PIPE_FULL_BYTES, f"only {written} bytes of stderr were drained"
    assert child in live_children(), "the fake child is not the one being watched"
    assert partial.read_bytes() == PARTIAL_MARK, "the child left no partial output to stop"
    when = time.monotonic()
    token.set()
    worker.join(timeout=JOIN_SECONDS)
    answered = time.monotonic() - when
    assert not worker.is_alive(), "the extraction request never came back from its child"
    assert answered < CANCEL_BOUND_SECONDS, f"cancel answered in {answered:.3f} s"
    assert len(answers) == 1, answers
    stopped = answers[0]
    assert isinstance(stopped, StreamPreviewCancelled), f"a stopped request answered {stopped!r}"
    assert not isinstance(stopped, StreamPreview), "a stopped request returned a preview"
    assert not partial.exists(), "the cancelled request left its own partial output behind"
    assert someone_elses.read_bytes() == b"a file this request does not own\n", (
        "the cancelled request removed a file in the caller's directory that it did not own"
    )
    assert_reaped(child)
    left = live_children() - before
    assert not left, f"{len(left)} child(ren) outlived the cancelled extraction: {sorted(left)}"
    assert live_runner_threads() == [], "a drain thread outlived the cancelled extraction"
    assert len(tools.calls()) == 1, "the stopped request was retried"


def test_an_ordinary_failure_leaves_no_output_and_records_why(tmp_path, monkeypatch, caplog):
    """A child that simply fails: no preview, no leftovers, and a usable reason.

    ``None`` is still the answer the viewer understands, so the reason cannot live only
    in an exception nobody receives: FFmpeg's bounded last words and the number of bytes
    that fell out of the capture have to be recorded.
    """
    tools = FakeFFmpeg(tmp_path)
    tools.install(monkeypatch, sleep=0.0, status=1, failure="FAKE-CHILD-FAILURE cannot mux")
    previews = tmp_path / "previews"
    previews.mkdir()
    before = live_children()
    with caplog.at_level(logging.WARNING, logger="video_editor.media.extractor"):
        result = extract_stream_window(
            placeholder(tmp_path), 2, kind="audio", start=F(0), duration=F(4), out_dir=previews
        )
    assert result is None, "a failed extraction returned a preview"
    leftovers = sorted(path.name for path in previews.iterdir())
    assert not leftovers, f"a failed extraction left {leftovers} behind"
    left = live_children() - before
    assert not left, f"{len(left)} child(ren) outlived the failed extraction: {sorted(left)}"
    assert live_runner_threads() == [], "a drain thread outlived the failed extraction"
    note = "\n".join(record.getMessage() for record in caplog.records)
    assert "FAKE-CHILD-FAILURE" in note, f"the failure was swallowed: {note!r}"
    assert "bytes of its log were dropped" in note, f"the cut log was not reported: {note!r}"


def test_a_file_already_in_the_callers_directory_survives(tmp_path):
    """The old name, and the ``-y`` that went with it, used to overwrite this file."""
    source = make_mixed(tmp_path)
    previews = tmp_path / "previews"
    previews.mkdir()
    #: exactly the name the old code wrote, so this is the collision itself
    someone_elses = previews / "stream_2_preview.mka"
    original = b"a preview of something else, entirely\n"
    someone_elses.write_bytes(original)
    preview = extract_stream_window(
        source, 2, kind="audio", start=F(0), duration=F(4), out_dir=previews
    )
    assert preview is not None
    assert preview.path != someone_elses, "the extraction wrote over the caller's file"
    assert someone_elses.read_bytes() == original, "the caller's file was changed"
    result = probe_file(preview.path)
    assert result.ok, result.error
    assert [s.kind.value for s in result.metadata.streams] == ["audio"]


def test_two_requests_for_one_stream_own_distinct_output_paths(tmp_path):
    """Same stream, same directory: neither one can be the file the other writes."""
    source = make_mixed(tmp_path)
    previews = tmp_path / "previews"
    previews.mkdir()
    first = extract_stream_window(
        source, 2, kind="audio", start=F(0), duration=F(3), out_dir=previews
    )
    second = extract_stream_window(
        source, 2, kind="audio", start=F(1), duration=F(3), out_dir=previews
    )
    assert first is not None and second is not None
    assert first.path != second.path, "both requests were told they owned the same file"
    assert first.path.is_file() and second.path.is_file(), "the second request undid the first"
    for preview, start in ((first, F(0)), (second, F(1))):
        assert preview.window_start == start
        result = probe_file(preview.path)
        assert result.ok, result.error
        assert [s.kind.value for s in result.metadata.streams] == ["audio"]
