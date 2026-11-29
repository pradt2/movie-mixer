"""FFmpeg single-stream preview extraction (used when Qt cannot address a stream).

Three halves.  The real-tool tests below extract real fixtures and check which
stream and which window came back, because those must not move.  The fake-child
section drives a hand-written child instead, because what is under test there is
the *handling of a child* (TASK_17c): what answer the caller gets, which file it
leaves behind and which process survives when the child floods its stderr, stalls
silently and is then stopped.  The section at the end is about the **directory** a
request makes when it is handed none: what it owns is stated on the answer, and it
comes back with the preview when that preview is released, superseded, cancelled
or failed (TASK_19e) — while a directory somebody supplied, and everything inside
it, stays.
"""

import logging
import os
import sys
import tempfile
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
    release_preview,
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


# ------------------------------------- the directory a request makes when handed none
#
# Handed no ``out_dir``, a request claims a unique ``ve_preview_*`` directory of its own.
# Removing the **file** used to leave that directory on disk forever, one per request and
# one per cancelled or failed attempt (the gap TASK_19e closes). Ownership is now stated
# on the answer — ``StreamPreview.owned_dir`` is the directory this request made, None for
# a request that worked inside a supplied ``out_dir`` — and release removes the file plus
# an owned directory that has become empty again.
#
# ``tempfile.tempdir`` is the standard library's own knob for where ``mkdtemp`` works, so
# pointing it at this test's directory puts every directory this tool makes somewhere a
# test can count. Each check seeds that root with a sentinel file and a directory of
# someone else's; those surviving is what "only what it owned" means in numbers.

#: a file in the temporary root that is nobody's preview
TEMP_SENTINEL = "not-a-preview.txt"
#: a directory, with a file in it, that no extraction here made or was asked to touch
SOMEONE_ELSES = "someone-elses-previews"
SOMEONE_ELSES_FILE = "stream_2_previous.mka"
SOMEONE_ELSES_BYTES = b"a preview another request owns\n"


@pytest.fixture()
def temp_root(tmp_path, monkeypatch) -> Path:
    """The temporary root this test's extractions make their directories in.

    Seeded with a file and a directory that no request owns, so a cleanup that reaches
    past what it made is visible as a missing sentinel rather than as a passing test.
    """
    root = tmp_path / "temp-root"
    root.mkdir()
    (root / TEMP_SENTINEL).write_text("a file that is not a preview\n", encoding="utf-8")
    someone_elses = root / SOMEONE_ELSES
    someone_elses.mkdir()
    (someone_elses / SOMEONE_ELSES_FILE).write_bytes(SOMEONE_ELSES_BYTES)
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def owned_dirs(root: Path) -> list[str]:
    """The ``ve_preview_*`` directories still under *root*, by name."""
    return sorted(path.name for path in root.glob("ve_preview_*") if path.is_dir())


def assert_temp_root_untouched(root: Path) -> None:
    """The seeded file and the seeded directory are exactly as they were left."""
    assert (root / TEMP_SENTINEL).read_text(encoding="utf-8") == (
        "a file that is not a preview\n"
    ), "a preview release removed a file in the temporary root that it did not own"
    kept = root / SOMEONE_ELSES / SOMEONE_ELSES_FILE
    assert kept.is_file(), "a preview release removed a directory it did not make"
    assert kept.read_bytes() == SOMEONE_ELSES_BYTES, (
        "a preview release changed a file inside a directory it did not make"
    )


def test_a_released_preview_takes_its_own_directory_with_it(tmp_path, temp_root):
    """The replacement that matters: the released preview leaves nothing of its own.

    Real FFmpeg, real fixture, one real preview replaced by another. The released
    preview's file and the empty directory it made both go; the preview that replaced it
    keeps its file **and** its directory; the imported film and everything this test
    seeded are untouched.
    """
    source = make_mixed(tmp_path)
    source_size = source.stat().st_size

    first = extract_stream_window(source, 2, kind="audio", start=F(0), duration=F(3))
    assert first is not None
    assert first.owned_dir is not None, "a request that made its own directory claims no ownership"
    assert first.owned_dir.name.startswith("ve_preview_")
    assert first.owned_dir.parent == temp_root
    assert first.path.parent == first.owned_dir, "the answer is not inside the directory it owns"

    second = extract_stream_window(source, 2, kind="audio", start=F(1), duration=F(3))
    assert second is not None
    assert second.owned_dir is not None and second.owned_dir != first.owned_dir, (
        "two requests for one stream were told they share a directory"
    )
    assert owned_dirs(temp_root) == sorted([first.owned_dir.name, second.owned_dir.name])

    release_preview(first)  # the replacement: what the first request owned is let go
    assert not first.path.exists(), "the replaced preview's output survived its release"
    assert not first.owned_dir.exists(), (
        "the now-empty ve_preview_* directory this request made survived its release"
    )
    assert second.path.is_file() and second.owned_dir.is_dir(), (
        "releasing one preview took something away from the preview that replaced it"
    )
    assert owned_dirs(temp_root) == [second.owned_dir.name]
    assert source.is_file() and source.stat().st_size == source_size, (
        "the imported media changed while its previews were managed"
    )
    assert_temp_root_untouched(temp_root)


def test_a_supplied_directory_and_its_sentinel_survive_everything(tmp_path):
    """A directory handed to the extractor is never its own to remove.

    Same real extraction, same release: the file this request claimed goes, and the
    supplied directory, the file inside it and everything else in it stay exactly where
    they were. A request that was handed a directory also says so — ``owned_dir`` is None
    — which is what stops any later release from reaching for it.
    """
    source = make_mixed(tmp_path)
    source_size = source.stat().st_size
    supplied = tmp_path / "supplied-previews"
    supplied.mkdir()
    sentinel = supplied / "sentinel.mka"
    sentinel.write_bytes(b"a file the caller put here\n")

    preview = extract_stream_window(
        source, 2, kind="audio", start=F(0), duration=F(3), out_dir=supplied
    )
    assert preview is not None
    assert preview.owned_dir is None, "a supplied out_dir was recorded as this request's own"
    assert preview.path.parent == supplied
    assert preview.path.is_file()

    release_preview(preview)
    assert not preview.path.exists(), "the request's own output survived its release"
    assert supplied.is_dir(), "a caller-supplied directory was removed"
    assert [path.name for path in supplied.iterdir()] == ["sentinel.mka"], (
        "a release removed or added something in the supplied directory"
    )
    assert sentinel.read_bytes() == b"a file the caller put here\n", (
        "a release changed a file in the supplied directory"
    )
    assert source.is_file() and source.stat().st_size == source_size, (
        "the imported media changed while its preview was managed"
    )


def test_a_cancelled_extraction_removes_the_directory_it_made(tmp_path, monkeypatch, temp_root):
    """A stopped request leaves no file and no directory, and nothing else either."""
    tools = FakeFFmpeg(tmp_path)
    tools.install(monkeypatch)
    token = threading.Event()
    answers: list = []
    worker = ask_for_a_preview(placeholder(tmp_path), None, token, answers)
    child, _written, partial = tools.wait_for_ready()
    made = partial.parent
    assert made.name.startswith("ve_preview_"), (
        "a request handed no out_dir did not work in a directory of its own"
    )
    assert partial.is_file(), "the stopped child left no partial output to clean up"

    token.set()
    worker.join(timeout=JOIN_SECONDS)
    assert not worker.is_alive(), "the extraction request never came back from its child"
    assert len(answers) == 1, answers
    assert isinstance(answers[0], StreamPreviewCancelled), (
        f"a stopped request answered {answers[0]!r}"
    )
    assert not partial.exists(), "the cancelled request left its own partial output behind"
    assert not made.exists(), (
        "the cancelled request left the empty ve_preview_* directory it made behind"
    )
    assert owned_dirs(temp_root) == [], f"{owned_dirs(temp_root)} outlived the cancelled request"
    assert_temp_root_untouched(temp_root)
    assert_reaped(child)


def test_a_failed_extraction_removes_the_directory_it_made(tmp_path, monkeypatch, temp_root):
    """``None`` from FFmpeg is still an outcome that cleans up after itself."""
    tools = FakeFFmpeg(tmp_path)
    tools.install(monkeypatch, sleep=0.0, status=1, failure="FAKE-CHILD-FAILURE cannot mux")
    result = extract_stream_window(
        placeholder(tmp_path), 2, kind="audio", start=F(0), duration=F(4)
    )
    assert result is None, "a failed extraction returned a preview"
    _child, failed_output = tools.calls()[-1]
    made = failed_output.parent
    assert made.name.startswith("ve_preview_")
    assert not failed_output.exists(), "the failed request left its own output behind"
    assert not made.exists(), (
        "the failed request left the empty ve_preview_* directory it made behind"
    )
    assert owned_dirs(temp_root) == [], f"{owned_dirs(temp_root)} outlived the failed request"
    assert_temp_root_untouched(temp_root)
