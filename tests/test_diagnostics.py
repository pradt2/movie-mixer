"""The ffmpeg/ffprobe version probe is a bounded child, not a raw ``subprocess`` call.

``diagnostics.check_media_tools()`` is the first thing the application does — the CLI
``doctor`` command, ``MainWindow.__init__`` and the startup scripts all call it — and it
promises never to raise.  Before TASK_21d its two children were
``subprocess.run(capture_output=True, text=True, timeout=15)``: what the child answered had
no size limit at all, one hung tool occupied the caller for the whole 15 s, the tool's own
reason for failing was thrown away, and a banner that the locale could not decode raised
straight out of the call.  Both probes now run on ``media/process.py::run_process``
(TASK_13), the runner every other media child uses: a stated deadline, a stated capture
limit, SIGTERM-then-SIGKILL and a reap on every path.  What must not change is the **output
contract**: ``ToolStatus`` carrying path, version and an actionable error, and
``MediaToolStatus.diagnostic()`` as one line for a status bar.

Why these fixtures and these numbers:

* measured on this machine with ffmpeg/ffprobe 8.1.3: ``ffmpeg -version`` answers in
  **0.096 s** with **3 171 bytes** of stdout, so a 5 s deadline is over 50x the answer and
  a 256 KiB banner limit is over 80x it (the same ceiling ``render/graph.py`` states for the
  encoder list);
* the timeout bound is **7 s** for a child that obeys ``SIGTERM`` — 5 s deadline +
  ``POLL_INTERVAL`` 0.02 s + the measured 1.3 ms to death + millisecond drain-thread joins,
  as derived in ``tests/test_render_cancellation.py``.  It sits deliberately below the 15 s
  the replaced call sat through, which is the point of the change;
* the fake's own sleep is 600 s: what a caller with no deadline of its own would sit
  through, and what proves the answer came from the deadline rather than the child;
* the two fakes bake **different** versions (ffmpeg 6.5.4, ffprobe 6.5.5), so a probe that
  mixed the two answers or read the wrong banner is caught by the equality checks;
* "nothing survived" is asserted from the child's own recorded pid with ``os.kill`` and
  from ``threading.enumerate()`` for any ``process-runner-*`` thread.

The real tools are never used here: the fake bin goes in front of ``PATH``, so every
child in this file is one of these scripts.  What the real tools have to keep is asserted
by ``tests/test_imports.py::test_diagnostics_never_raises``, which is not this file.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from video_editor import diagnostics

FAKE_BIN = "fake-bin"
REPORT = "tool-report"

#: baked into the two copies of the fake, different on purpose (see the docstring)
FAKE_FFMPEG_VERSION = "6.5.4"
FAKE_FFPROBE_VERSION = "6.5.5"

#: what a caller with no deadline of its own would sit through
HANG_SECONDS = 600

#: bound for a hung child, derived in the module docstring; below the old 15 s
TIMEOUT_BOUND_SECONDS = 7.0

#: stdout over the module's stated banner limit
FLOOD_BYTES = 512 * 1024


def live_runner_threads() -> list[str]:
    return sorted(
        thread.name for thread in threading.enumerate() if thread.name.startswith("process-runner-")
    )


def assert_reaped(pid: int) -> None:
    """Gone entirely: an unreaped child stays a zombie that ``os.kill`` answers to."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    pytest.fail(f"pid {pid} is still there: a live process or an unreaped zombie was left")


# ------------------------------------------------------------------- fake children

CHILD_SOURCE = r'''
"""Stand-in for ffmpeg/ffprobe: this copy answers ``-version`` however its role says."""
import json
import os
import sys
import time

KIND = os.environ["FAKE_KIND"]  # baked into each copy of this script
VERSION = os.environ["FAKE_VERSION"]  # likewise: the two tools answer differently
roles = json.loads(os.environ["FAKE_DIAG_ROLES"])
role = roles.get(KIND, "version")
report = os.environ["FAKE_DIAG_REPORT"]
FLOOD = int(os.environ.get("FAKE_DIAG_FLOOD_BYTES", "524288"))
HANG = int(os.environ.get("FAKE_DIAG_HANG_SECONDS", "600"))

# every call records its own pid and the arguments it was given
with open(os.path.join(report, KIND + ".calls"), "a") as handle:
    handle.write("%d %s\n" % (os.getpid(), " ".join(sys.argv[1:])))


def banner():
    sys.stdout.write("%s version %s Copyright (c) 2000-2026 the FFmpeg developers\n"
                     % (KIND, VERSION))
    sys.stdout.write("built with gcc 15 (GCC)\nconfiguration: --prefix=/usr\n")
    sys.stdout.flush()


if role == "version":
    banner()
    raise SystemExit(0)

if role == "hang":
    # answers something, then stops answering: a wait tied to output would never end
    banner()
    time.sleep(HANG)
    raise SystemExit(0)

if role == "fail":
    # a plausible banner on stdout, its own reason on stderr, and a non-zero status
    banner()
    sys.stderr.write("FAKE-VERSION-FAILURE\n")
    sys.stderr.flush()
    raise SystemExit(3)

if role == "flood":
    banner()
    chunk = "x" * 65536
    written = 0
    while written < FLOOD:
        sys.stdout.write(chunk)
        sys.stdout.flush()
        written += len(chunk)
    raise SystemExit(0)

if role == "bad-bytes":
    sys.stdout.buffer.write(
        b"%s version %s \xff\xfe\x80 built with gcc 15 (GCC)\n" % (KIND.encode(), VERSION.encode())
    )
    sys.stdout.buffer.flush()
    raise SystemExit(0)

sys.stderr.write("this fake tool has no role\n")
raise SystemExit(2)
'''


class FakeVersionTools:
    """Fake ``ffmpeg``/``ffprobe`` put in front of ``PATH``, plus where they report to.

    One script answers ``-version`` for both tools; the kind and the version it claims are
    baked into each copy, because a child inherits its parent's environment and one variable
    could not tell the two tools apart.  Each call appends its pid and arguments, which is
    how a test proves which child ran and reaps the one it is done with.
    """

    def __init__(self, tmp_path: Path) -> None:
        self.bindir = tmp_path / FAKE_BIN
        self.bindir.mkdir()
        self.report = tmp_path / REPORT
        self.report.mkdir()
        self.ffmpeg = str(self._write("ffmpeg", FAKE_FFMPEG_VERSION))
        self.ffprobe = str(self._write("ffprobe", FAKE_FFPROBE_VERSION))

    def _write(self, name: str, version: str) -> Path:
        script = self.bindir / name
        script.write_text(
            f"#!{sys.executable}\nimport os\n"
            f"os.environ['FAKE_KIND'] = {name!r}\n"
            f"os.environ['FAKE_VERSION'] = {version!r}\n"
            f"{CHILD_SOURCE}",
            encoding="utf-8",
        )
        script.chmod(0o755)
        return script

    def install(self, monkeypatch, roles: dict[str, str]) -> None:
        """Roles not named here answer a normal version banner and exit 0."""
        monkeypatch.setenv("FAKE_DIAG_REPORT", str(self.report))
        monkeypatch.setenv("FAKE_DIAG_ROLES", json.dumps(roles))
        monkeypatch.setenv("FAKE_DIAG_FLOOD_BYTES", str(FLOOD_BYTES))
        monkeypatch.setenv("FAKE_DIAG_HANG_SECONDS", str(HANG_SECONDS))
        monkeypatch.setenv("PATH", os.pathsep.join([str(self.bindir), os.environ["PATH"]]))

    def calls(self, kind: str) -> list[tuple[int, str]]:
        try:
            lines = (self.report / f"{kind}.calls").read_text().splitlines()
        except OSError:
            return []
        recorded: list[tuple[int, str]] = []
        for line in lines:
            if line.strip():
                pid, _, arguments = line.partition(" ")
                recorded.append((int(pid), arguments))
        return recorded

    def wait_for_call(self, kind: str, within: float = 30.0) -> tuple[int, str]:
        """The ``(pid, arguments)`` of that tool's newest child, once it has started."""
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            calls = self.calls(kind)
            if calls:
                return calls[-1]
            time.sleep(0.01)
        raise AssertionError(f"the {kind!r} child never started within {within} s")


# ------------------------------------------------------------- the tool is not there


def test_a_missing_executable_is_named_and_nothing_is_started(tmp_path, monkeypatch):
    """Already the behaviour, and it has to stay: a missing tool is a named gap."""
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    started = time.monotonic()
    status = diagnostics.check_media_tools()
    elapsed = time.monotonic() - started

    assert elapsed < 1.0, f"looking for a missing tool took {elapsed:.3f} s"
    assert not status.available
    assert status.ffmpeg.path is None, "no executable means no path to report"
    assert status.ffmpeg.version is None
    assert status.ffmpeg.error == "ffmpeg not found on PATH"
    assert status.ffprobe.error == "ffprobe not found on PATH"
    message = status.diagnostic()
    assert "ffmpeg executable not found" in message, message
    assert "ffprobe executable not found" in message, message
    assert "Install ffmpeg" in message, message


def test_a_tool_that_cannot_be_executed_is_a_path_that_failed(tmp_path, monkeypatch):
    """"not found on PATH" and "there it is, and it will not start" are different facts.

    ``shutil.which`` finds these scripts, so the diagnostic must name the file and say the
    exec failed, instead of claiming the tool is missing.
    """
    bindir = tmp_path / FAKE_BIN
    bindir.mkdir()
    for name in ("ffmpeg", "ffprobe"):
        broken = bindir / name
        broken.write_text("#!/nonexistent/interpreter\n", encoding="utf-8")
        broken.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bindir), os.environ["PATH"]]))

    status = diagnostics.check_media_tools()
    assert not status.available
    assert status.ffmpeg.path == str(bindir / "ffmpeg")
    assert status.ffmpeg.version is None
    assert status.ffmpeg.error is not None
    assert "not found on PATH" not in status.ffmpeg.error, status.ffmpeg.error
    assert str(bindir / "ffmpeg") in status.ffmpeg.error, status.ffmpeg.error
    assert "No such file or directory" in status.ffmpeg.error, status.ffmpeg.error
    message = status.diagnostic()
    assert "ffmpeg:" in message, message
    assert "Install ffmpeg" in message, message


# ---------------------------------------------------------------- the tool will not answer


def test_a_hanging_version_probe_answers_at_its_deadline_and_leaves_no_child(
    tmp_path, monkeypatch
):
    """The child sleeps 600 s; the caller must be answerable long before that.

    The replaced call waited its whole 15 s, so the status bar and the CLI sat there with
    a process nobody wanted — measured on the pre-change tree as
    ``the hung probe answered in 15.05 s``.  The deadline now stated by the module is what
    fires, the child is terminated and reaped, and the other tool still gets its answer.
    """
    tools = FakeVersionTools(tmp_path)
    tools.install(monkeypatch, {"ffmpeg": "hang", "ffprobe": "version"})

    started = time.monotonic()
    status = diagnostics.check_media_tools()
    elapsed = time.monotonic() - started

    assert elapsed < TIMEOUT_BOUND_SECONDS, (
        f"the hung probe answered in {elapsed:.3f} s: it sat through the old 15 s call "
        "instead of its own deadline"
    )
    assert elapsed > diagnostics.VERSION_TIMEOUT_SECONDS - 0.2, (
        f"answered in {elapsed:.3f} s, so the {diagnostics.VERSION_TIMEOUT_SECONDS:g} s "
        "deadline is not what ended it"
    )

    child, arguments = tools.wait_for_call("ffmpeg")
    assert arguments == "-version", arguments
    assert status.ffmpeg.path == tools.ffmpeg
    assert status.ffmpeg.version is None
    assert not status.ffmpeg.available
    deadline = diagnostics.VERSION_TIMEOUT_SECONDS
    assert f"did not finish within {deadline:g} seconds" in status.ffmpeg.error, (
        status.ffmpeg.error
    )
    # the other tool is unaffected: one hung probe is not two
    assert status.ffprobe.version == FAKE_FFPROBE_VERSION, status.ffprobe.error
    message = status.diagnostic()
    assert "ffprobe executable not found" not in message, message
    assert "ffmpeg:" in message, message
    assert "Install ffmpeg" in message, message

    assert_reaped(child)
    assert live_runner_threads() == [], "a drain thread outlived the timed-out probe"


# ------------------------------------------------------------- the tool says it failed


def test_a_nonzero_exit_reports_its_status_and_the_tools_own_reason(tmp_path, monkeypatch):
    """A plausible banner does not outvote a failing exit status.

    The child prints a real-looking ``-version`` banner on stdout, its own failure line on
    stderr, and exits 3.  The old code reported ``exited with status 3`` and threw stderr
    away, so the only thing a user could read was a number — measured on the pre-change
    tree as this assertion failing with ``'exited with status 3'`` alone.
    """
    tools = FakeVersionTools(tmp_path)
    tools.install(monkeypatch, {"ffmpeg": "fail", "ffprobe": "version"})

    status = diagnostics.check_media_tools()
    assert "exited with status 3" in (status.ffmpeg.error or ""), status.ffmpeg.error
    assert "FAKE-VERSION-FAILURE" in (status.ffmpeg.error or ""), (
        f"the tool's own reason was dropped: {status.ffmpeg.error}"
    )
    assert status.ffmpeg.version is None, (
        f"a probe that exited 3 reported a version: {status.ffmpeg.version}"
    )
    assert not status.available
    assert status.ffprobe.version == FAKE_FFPROBE_VERSION, status.ffprobe.error
    message = status.diagnostic()
    assert "ffmpeg: exited with status 3" in message, message
    assert "Install ffmpeg" in message, message

    assert_reaped(tools.wait_for_call("ffmpeg")[0])
    assert live_runner_threads() == []


def test_a_version_banner_past_the_stated_limit_is_refused_and_reaped(tmp_path, monkeypatch):
    """Capture is bounded: a tool cannot make the probe hold what it likes.

    The old ``capture_output=True`` kept all 512 KiB and called the tool working (measured
    pre-change as ``available`` being ``True`` with no error at all).  Here the stated
    banner limit is named in the answer, and the child is stopped as soon as the limit
    passes rather than at the deadline.
    """
    tools = FakeVersionTools(tmp_path)
    tools.install(monkeypatch, {"ffmpeg": "flood", "ffprobe": "version"})

    started = time.monotonic()
    status = diagnostics.check_media_tools()
    elapsed = time.monotonic() - started

    assert not status.ffmpeg.available, (
        f"a tool that answers {FLOOD_BYTES} bytes to -version was reported as working"
    )
    assert elapsed < 2.0, f"the flooding probe took {elapsed:.3f} s"
    assert FLOOD_BYTES > diagnostics.VERSION_BANNER_LIMIT_BYTES, "the fixture is now too small"
    assert f"limit of {diagnostics.VERSION_BANNER_LIMIT_BYTES}" in (status.ffmpeg.error or ""), (
        status.ffmpeg.error
    )
    assert status.ffprobe.version == FAKE_FFPROBE_VERSION, status.ffprobe.error

    assert_reaped(tools.wait_for_call("ffmpeg")[0])
    assert live_runner_threads() == [], "a drain thread outlived the refused probe"


def test_a_banner_that_is_not_valid_text_is_answered_instead_of_raising(
    tmp_path, monkeypatch
):
    """``check_media_tools()`` never raises: undecodable bytes are still a version line.

    The replaced call decoded stdout strictly, so a banner with bytes the locale cannot
    decode raised ``UnicodeDecodeError`` out of the call — measured on the pre-change tree,
    and it took the window's whole startup path with it.
    """
    tools = FakeVersionTools(tmp_path)
    tools.install(monkeypatch, {"ffmpeg": "bad-bytes"})

    status = diagnostics.check_media_tools()
    assert status.ffmpeg.version == FAKE_FFMPEG_VERSION, status.ffmpeg.error
    assert status.available, status.diagnostic()
    assert_reaped(tools.wait_for_call("ffmpeg")[0])
    assert_reaped(tools.wait_for_call("ffprobe")[0])


# --------------------------------------------------------- a probe that works, unchanged


def test_a_successful_version_probe_keeps_its_version_and_availability(tmp_path, monkeypatch):
    """The output contract, pinned on mocks: two banners, two versions, one line.

    Nothing here is new — this is what the module already promised, and it is what the
    status bar and ``doctor`` print.  The versions differ per tool so a probe that read
    the wrong banner, or asked for anything but ``-version``, fails.
    """
    tools = FakeVersionTools(tmp_path)
    tools.install(monkeypatch, {})

    status = diagnostics.check_media_tools()

    ffmpeg_child, ffmpeg_args = tools.wait_for_call("ffmpeg")
    ffprobe_child, ffprobe_args = tools.wait_for_call("ffprobe")
    assert ffmpeg_args == "-version", ffmpeg_args
    assert ffprobe_args == "-version", ffprobe_args
    assert status.available, status.diagnostic()
    assert status.ffmpeg.path == tools.ffmpeg
    assert status.ffprobe.path == tools.ffprobe
    assert status.ffmpeg.version == FAKE_FFMPEG_VERSION
    assert status.ffprobe.version == FAKE_FFPROBE_VERSION
    assert (
        status.diagnostic()
        == f"FFmpeg backend: ffmpeg {FAKE_FFMPEG_VERSION}, ffprobe {FAKE_FFPROBE_VERSION}"
    )

    assert_reaped(ffmpeg_child)
    assert_reaped(ffprobe_child)
    assert live_runner_threads() == []
