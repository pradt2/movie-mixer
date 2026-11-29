"""Bounded FFmpeg-generated previews for a single stream.

Qt Multimedia plays whole files and chooses elementary streams itself. When
the user selects a specific stream that the playback backend cannot address
directly (e.g. a second audio track), we extract a short window of exactly
that stream instead of silently playing something else.

The extraction is one child, and it belongs to
:func:`video_editor.media.process.run_process` (TASK_17c), which owns both of
its pipes: it drains them on their own threads, so a child whose stderr passes
one pipe-full cannot block, and it terminates and reaps on every early outcome.
The preview is a file on disk and never a pipe payload, so none of stdout is
retained (limit 0: it is still drained, so the child cannot block on it) while
stderr is kept only as one measured pipe-full tail, with what fell out named in
the log rather than silently cut.  The output path is this request's own,
claimed by an exclusive create before the child starts: one fixed name inside a
caller-supplied directory met two requests for one stream with a single file
and ffmpeg overwrote whatever was already there.  A stopped request answers
:class:`StreamPreviewCancelled` (TASK_19 catches it); everything else that goes
wrong answers ``None`` and records the bounded reason in the log.  Only a
completed preview is ever returned, and a cancelled or failed request removes
the file it made and nothing else.

Ownership is stated, not guessed (TASK_19e).  A request that is handed no
directory makes its own unique ``ve_preview_*`` one and says so on its answer
(:attr:`~StreamPreview.owned_dir`); a request that works inside a caller-supplied
``out_dir`` says nothing of the kind, because that directory is not its own.
:func:`release_preview` is how an answer stops being needed: it removes the
output this request claimed and, only where this request made the directory
holding it and nothing is left inside, that directory too.  Nothing is retained
or pruned by age or count: a preview someone is still playing survives until its
owner releases it, and a directory this tool was handed is never removed.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from .process import (
    DEFAULT_CAPTURE_LIMIT,
    CapturePolicy,
    ProcessCancelled,
    ProcessError,
    ProcessLaunchError,
    ProcessTimeout,
    run_process,
)

log = logging.getLogger(__name__)

MAX_WINDOW_SECONDS = 60
#: one pass's FFmpeg log, kept as the tail where FFmpeg's own error line is: it is
#: a diagnostic, so one measured pipe-full is kept and nothing larger is ever
#: held, with what fell out reported rather than silently cut
DIAGNOSTIC_LIMIT = DEFAULT_CAPTURE_LIMIT


@dataclass(frozen=True)
class StreamPreview:
    path: Path
    #: asset-local time at which the extracted window starts
    window_start: Fraction
    duration: Fraction
    owned: bool = True
    #: the directory this request created for itself, and the only directory its release
    #: may remove; None when the caller supplied the directory, which stays put (TASK_19e)
    owned_dir: Path | None = None

    def covers(self, asset_local_time: Fraction) -> bool:
        return self.window_start <= asset_local_time < self.window_start + self.duration


class StreamPreviewCancelled(Exception):
    """The caller no longer wants this preview, so there is nothing to report.

    Its own outcome and never a ``None`` that would read as "FFmpeg cannot
    preview this stream": a stopped request says nothing about the stream, and
    leaves no half-written file behind for someone to play.
    """


def extract_stream_window(
    asset_path: Path,
    stream_index: int,
    *,
    kind: str,  # "video" | "audio"
    start: Fraction,
    duration: Fraction,
    out_dir: Path | None = None,
    cancel: threading.Event | None = None,
    timeout: float = 120,
) -> StreamPreview | None:
    """Extract ``[start, start+duration)`` (asset-local) of one stream.

    Returns None when ffmpeg cannot produce the preview; callers must then
    report the limitation instead of substituting different media.  A ``cancel``
    :class:`threading.Event` is read before launching and while waiting,
    independent of any output, and such a stopped request raises
    :class:`StreamPreviewCancelled` instead.  Either way the output this call
    made is gone again — its file and, when this call made the directory holding
    it, that directory too: only a completed preview is returned.
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return None
    duration = min(duration, Fraction(MAX_WINDOW_SECONDS))
    if duration <= 0:
        return None
    if out_dir is None:
        # This request's own directory: unique, made here, and therefore this call's to
        # remove once it holds nothing. Naming it here, rather than recognising it later
        # by its ``ve_preview_`` prefix, is what keeps a directory handed in by a caller
        # out of reach of every cleanup path below.
        directory = Path(tempfile.mkdtemp(prefix="ve_preview_"))
        owned_dir: Path | None = directory
    else:
        # Somebody else's directory: this request may put its own file in it and take
        # that file away again, and nothing else.
        directory = out_dir
        owned_dir = None
    if kind == "audio":
        suffix = ".mka"
        codec_args = ["-vn", "-c:a", "pcm_s16le"]
    else:
        suffix = ".mp4"
        codec_args = ["-an", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"]
    # This request's own output name, claimed before the child starts.  One fixed
    # name inside a caller-supplied directory met two requests for the same stream
    # with the same file, and ffmpeg's `-y` overwrote whatever was already there, so
    # one pass could destroy a preview another request owned.  An exclusive create
    # cannot land on an existing file, so `-y` below only ever meets the empty file
    # this call just made.
    try:
        out_path = Path(_claim_output(directory, stream_index, suffix))
    except OSError as exc:
        log.warning("cannot claim a preview file in %s: %s", directory, exc)
        _release_directory(owned_dir)
        return None
    start_f = float(start)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{start_f:.6f}",
        "-i",
        str(asset_path),
        "-t",
        f"{float(duration):.6f}",
        "-map",
        f"0:{stream_index}",
        *codec_args,
        str(out_path),
    ]
    # The answer is the file on disk, not this pipe, so none of stdout is kept; it is
    # still drained, so a child that prints cannot block on it.  The log is only ever
    # a diagnostic, so it keeps its tail, which is where FFmpeg's own error line is.
    try:
        proc = run_process(
            cmd,
            timeout=timeout,
            cancel=cancel,
            capture=CapturePolicy(stdout_limit=0, stderr_limit=DIAGNOSTIC_LIMIT),
        )
    except ProcessCancelled as exc:
        _discard(out_path, owned_dir)
        raise StreamPreviewCancelled(
            f"preview of stream {stream_index} was cancelled: {exc}"
        ) from exc
    except (ProcessLaunchError, ProcessTimeout, ProcessError) as exc:
        _discard(out_path, owned_dir)
        log.warning(
            "no preview of stream %s of %s: %s%s",
            stream_index,
            asset_path,
            exc,
            _stderr_note(exc.stderr, exc.stderr_dropped),
        )
        return None
    if proc.returncode != 0 or not out_path.is_file():
        _discard(out_path, owned_dir)
        log.warning(
            "no preview of stream %s of %s (ffmpeg exited %s)%s",
            stream_index,
            asset_path,
            proc.returncode,
            _stderr_note(proc.stderr, proc.stderr_dropped),
        )
        return None
    return StreamPreview(
        path=out_path,
        window_start=start,
        duration=duration,
        owned=True,
        owned_dir=owned_dir,
    )


def _claim_output(directory: Path, stream_index: int, suffix: str) -> str:
    """An output path this request owns, created exclusively so it is new.

    The suffix stays last, because that is how ffmpeg chooses the container.
    """
    handle, name = tempfile.mkstemp(
        dir=str(directory), prefix=f"stream_{stream_index}_", suffix=suffix
    )
    os.close(handle)
    return name


def release_preview(preview: StreamPreview) -> None:
    """Stop needing an extraction's answer, and remove what that request owned.

    Its own output file always goes.  Its directory goes only when that request
    made the directory — ``owned_dir`` says which ones did, and is None for a
    request that worked inside a caller-supplied ``out_dir`` — and only when it is
    empty again, which is :meth:`Path.rmdir`'s own answer rather than a listing
    this call could be wrong about.  So the directory a caller supplied, and
    anything in it, is never removed here, while the unique ``ve_preview_*`` one
    this tool made does not sit on disk after its preview has been let go.

    This is a release, not a policy about how many previews to keep: a preview a
    player is still showing is left exactly as it is until its owner releases it.
    """
    if not preview.owned:
        return
    _discard(preview.path, preview.owned_dir)


def _discard(out_path: Path, owned_dir: Path | None = None) -> None:
    """Remove this request's own output, and its own directory if it is now empty.

    That path came from this call's own exclusive create, so it is never a file
    the caller or another request already had.  ``owned_dir`` is None unless this
    call created the directory, and ``rmdir`` refuses one that still holds
    anything, so a directory this call does not own is never touched.
    """
    with contextlib.suppress(OSError):
        out_path.unlink(missing_ok=True)
    _release_directory(owned_dir)


def _release_directory(owned_dir: Path | None) -> None:
    """Remove a directory only if this call made it and nothing is left inside."""
    if owned_dir is None:
        return
    with contextlib.suppress(OSError):
        owned_dir.rmdir()


def _stderr_note(stderr: bytes, dropped: int) -> str:
    """FFmpeg's own last words, bounded, and how much of its log fell out.

    Built from the capture every outcome carries - a result, a timeout or a
    launch failure - so no path through this function loses the diagnostic.
    """
    text = stderr.decode("utf-8", "replace").strip()[-300:]
    note = f": {text}" if text else ""
    if dropped:
        note += f" ({dropped} bytes of its log were dropped)"
    return note
