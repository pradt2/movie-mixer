"""Detection and version reporting for external media tools.

The application must stay usable when ``ffmpeg``/``ffprobe`` are missing;
every consumer of these executables goes through this module so that the
same clear diagnostic is produced everywhere.

The two ``-version`` children belong to
:func:`video_editor.media.process.run_process` (TASK_21d replaced the raw
``subprocess.run`` here, which had no bound on what a tool could answer): each
probe has a stated deadline, a stated capture limit, ``SIGTERM``-then-``SIGKILL``
and a reap on every path.  Measured with ffmpeg/ffprobe 8.1.3, ``ffmpeg -version``
answers in 0.096 s with 3 171 bytes of stdout, so ``VERSION_TIMEOUT_SECONDS`` is
over 50x the answer and ``VERSION_BANNER_LIMIT_BYTES`` over 80x it; a tool that
hangs is answered at its deadline instead of holding the caller — the window's
startup path or ``video-editor doctor`` — for the whole wait.  No ``cancel`` token
is offered: no caller has one to hand, because these probes run once, while the CLI
command or the main window is being built.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass

from .media.process import (
    DEFAULT_CAPTURE_LIMIT,
    CapturePolicy,
    Keep,
    ProcessError,
    ProcessLaunchError,
    ProcessOverflow,
    ProcessResult,
    ProcessTimeout,
    run_process,
)


@dataclass(frozen=True)
class ToolStatus:
    """Availability and version of one external executable."""

    name: str
    path: str | None
    version: str | None
    error: str | None = None

    @property
    def available(self) -> bool:
        return self.path is not None and self.error is None


@dataclass(frozen=True)
class MediaToolStatus:
    """Combined status of the FFmpeg backend."""

    ffmpeg: ToolStatus
    ffprobe: ToolStatus

    @property
    def available(self) -> bool:
        return self.ffmpeg.available and self.ffprobe.available

    def diagnostic(self) -> str:
        """One-line human readable message suitable for a status bar."""
        if self.available:
            return f"FFmpeg backend: ffmpeg {self.ffmpeg.version}, ffprobe {self.ffprobe.version}"
        problems = []
        for tool in (self.ffmpeg, self.ffprobe):
            if tool.path is None:
                problems.append(f"{tool.name} executable not found")
            elif tool.error:
                problems.append(f"{tool.name}: {tool.error}")
        return (
            "Media backend unavailable — "
            + "; ".join(problems)
            + ". Install ffmpeg (e.g. 'sudo dnf install ffmpeg' or 'sudo apt install ffmpeg')."
        )


_VERSION_RE = re.compile(r"(\d+\.\d+(?:\.\d+)?)")

#: measured 0.096 s for one ``-version`` answer (ffmpeg/ffprobe 8.1.3 on this machine),
#: so this deadline is over 50x the answer.  Whoever asked is the window's startup path
#: or ``video-editor doctor``, and a hung tool must not occupy either for longer.
VERSION_TIMEOUT_SECONDS = 5.0

#: measured 3 171 bytes for that same answer, so this is over 80x it.  The version is on
#: the **first** line, so the head of stdout is kept and a longer answer is refused by
#: name rather than accumulated: the ceiling ``render/graph.py`` also states for the
#: encoder list.
VERSION_BANNER_LIMIT_BYTES = 256 * 1024


def _failure(result: ProcessResult) -> str:
    """A non-zero exit plus the tool's own last line, where its reason is.

    "exited with status 3" on its own gives a user nothing to act on.  And a non-zero
    exit is never parsed for a version: whatever the child printed on stdout came with a
    failure, so it is not an answer about that tool.
    """
    lines = result.stderr_text.strip().splitlines()
    status = f"exited with status {result.returncode}"
    return f"{status}: {lines[-1]}" if lines else status


def _probe_tool(name: str) -> ToolStatus:
    """One ``-version`` child, owned by the runner, always answered as a ``ToolStatus``.

    A non-zero exit is returned, not raised: the caller says what it means.  The runner's
    typed failures are the other ways this probe can end, and each keeps its own words, so
    "not there", "there but would not start", "hung", "would not behave" and "could not be
    read" stay different facts in ``diagnostic()``.
    """
    path = shutil.which(name)
    if path is None:
        return ToolStatus(name=name, path=None, version=None, error=f"{name} not found on PATH")
    try:
        result = run_process(
            [path, "-version"],
            timeout=VERSION_TIMEOUT_SECONDS,
            capture=CapturePolicy(
                stdout_limit=VERSION_BANNER_LIMIT_BYTES,
                stdout_keep=Keep.STRICT,
                stderr_limit=DEFAULT_CAPTURE_LIMIT,
                stderr_keep=Keep.TAIL,
            ),
        )
    except ProcessLaunchError as exc:
        return ToolStatus(name=name, path=path, version=None, error=f"could not run: {exc}")
    except ProcessTimeout as exc:
        return ToolStatus(name=name, path=path, version=None, error=f"timed out: {exc}")
    except ProcessOverflow as exc:
        return ToolStatus(name=name, path=path, version=None, error=f"answered too much: {exc}")
    except ProcessError as exc:  # a stream cut short, or a child that survived SIGKILL
        return ToolStatus(name=name, path=path, version=None, error=f"could not be checked: {exc}")
    if not result.succeeded:
        return ToolStatus(name=name, path=path, version=None, error=_failure(result))
    lines = result.stdout_text.splitlines()
    match = _VERSION_RE.search(lines[0]) if lines else None
    version = match.group(1) if match else "unknown"
    return ToolStatus(name=name, path=path, version=version)


def check_media_tools() -> MediaToolStatus:
    """Probe ffmpeg and ffprobe. Never raises; callers use ``diagnostic()``."""
    return MediaToolStatus(ffmpeg=_probe_tool("ffmpeg"), ffprobe=_probe_tool("ffprobe"))
