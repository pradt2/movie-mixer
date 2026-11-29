"""Small pictures for the timeline: one bounded FFmpeg pass per requested strip.

A strip is a row of thumbnails sampled on a regular grid of *asset-local* time:
frame *i* stands for the picture in effect at ``start + i * interval``. The
timeline places it with the clip's own in-point, rate and output start, so a
trimmed or retimed clip shows the material it actually uses, and the grid
spacing follows the current zoom rather than the source frame rate — a two-hour
film at a glance is a few dozen pictures, not two hundred thousand.

Each frame is a real decoded picture. FFmpeg's ``fps`` filter chooses the source
frame in effect at each grid point, which on variable-frame-rate material is not
exactly on the grid; the strip reports the grid, and the timeline is a
navigation aid, not a frame-accurate viewer (that is what still-frame stepping
is for). Nothing is drawn for a stream that cannot be decoded, and a strip that
runs out early says so instead of repeating the last picture.

The decode is one child, and it belongs to
:func:`video_editor.media.process.run_process` (TASK_17b), which owns both of its
pipes: it drains them on their own threads, so a child whose stderr passes one
pipe-full cannot block, and it terminates and reaps on every early outcome.
stdout is kept **strictly** up to :data:`MAX_BYTES`, so a strip running past its
size budget is refused by name instead of being decoded further or parsed short,
and stderr is kept only as a bounded tail because it is a diagnostic and never
the payload. A caller's ``cancel`` :class:`threading.Event` is read before
launching and while waiting, independent of any output, and a stopped request
answers :class:`Cancelled`: no strip, and no failure claimed about media nobody
wants decoded any more.  An unsuccessful pass answers in the other direction: **any**
non-zero exit is a :class:`ThumbnailError` quoting FFmpeg's own last line, even when
its stdout already holds whole pictures, because the frames a failed decode reached
stop short in the middle of the window it was asked to cover.
"""

from __future__ import annotations

import shutil
import threading
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from ..core.model import StreamSource, TrackKind
from ..core.timeutils import ZERO
from .framegrab import decimal
from .process import (
    DEFAULT_CAPTURE_LIMIT,
    CapturePolicy,
    Keep,
    ProcessCancelled,
    ProcessError,
    ProcessLaunchError,
    ProcessOverflow,
    ProcessResult,
    ProcessTimeout,
    run_process,
)
from .waveform import Cancelled

#: a strip is a handful of small pictures, never a frame dump
MAX_FRAMES = 120
MAX_BYTES = 6 << 20
#: thumbnail boxes stay small whatever the timeline is wide
MAX_WIDTH = 240
MAX_HEIGHT = 135
#: one pass's FFmpeg log, kept as the tail where FFmpeg's own error line is: it is
#: a diagnostic, so one measured pipe-full is kept and nothing larger is ever
#: held, with what fell out reported rather than silently cut
DIAGNOSTIC_LIMIT = DEFAULT_CAPTURE_LIMIT

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"


class ThumbnailError(Exception):
    """No strip could be produced; the message says why."""


@dataclass(frozen=True)
class ThumbStrip:
    """JPEG payloads sampled on ``start + i * interval``."""

    #: asset-local time the first thumbnail represents
    start: Fraction
    #: exact grid spacing
    interval: Fraction
    width: int
    height: int
    frames: tuple[bytes, ...]
    #: True when the grid continued but extraction stopped at a limit
    truncated: bool
    source_key: tuple[str, int]

    @property
    def count(self) -> int:
        return len(self.frames)

    @property
    def end(self) -> Fraction:
        """Asset-local time covered by the frames that really arrived."""
        return self.start + self.count * self.interval

    @property
    def nbytes(self) -> int:
        return sum(len(frame) for frame in self.frames) + 128

    def time_at(self, index: int) -> Fraction:
        return self.start + index * self.interval

    def frame_at(self, at: Fraction) -> bytes | None:
        """Thumbnail representing an asset-local time, None if outside."""
        if not self.frames or self.interval <= 0 or not self.start <= at < self.end:
            return None
        index = int((at - self.start) // self.interval)
        return self.frames[index] if index < len(self.frames) else None


def video_strip(
    path: Path,
    source: StreamSource,
    *,
    start: Fraction,
    duration: Fraction,
    interval: Fraction,
    width: int,
    height: int,
    cancel: threading.Event | None = None,
    timeout: float = 120.0,
) -> ThumbStrip:
    """Decode thumbnails of ``[start, start + duration)`` on an ``interval`` grid.

    Raises :class:`WaveformError`-style :class:`ThumbnailError` when the request
    is outside the stream's known material or FFmpeg cannot decode it, and
    :class:`Cancelled` when ``cancel`` reports that the caller no longer wants the
    result.  A cancelled or refused pass produces no strip at all: a strip whose
    picture list was cut short would be drawn as if it covered the whole clip.
    """
    if source.kind is not TrackKind.VIDEO:
        raise ThumbnailError(
            f"stream {source.stream_index} of {source.asset_id} is not a video stream"
        )
    if source.stream_position is None:
        raise ThumbnailError(
            f"stream {source.stream_index} of {source.asset_id} has no recorded position "
            "in its container; refusing to address a different stream"
        )
    if duration <= 0 or interval <= 0:
        raise ThumbnailError("a strip needs a positive duration and interval")
    if width <= 0 or height <= 0:
        raise ThumbnailError("a strip needs a positive picture size")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise ThumbnailError("ffmpeg is not available")

    window_start = max(ZERO, source.origin, start)
    window_end = window_start + duration
    if source.end is not None:
        window_end = min(window_end, source.end)
    if window_end <= window_start:
        raise ThumbnailError(
            f"[{start}, {start + duration}) of stream {source.stream_index} lies outside "
            f"its material [{source.origin}, {source.end})"
        )
    window = window_end - window_start
    wanted = -(-window // interval)  # ceiling division
    if wanted > MAX_FRAMES:
        raise ThumbnailError(
            f"{wanted} thumbnails exceeds the limit of {MAX_FRAMES}; "
            "widen the interval or shorten the window"
        )

    box_w = max(1, min(MAX_WIDTH, width))
    box_h = max(1, min(MAX_HEIGHT, height))
    # FFmpeg's input -ss is relative to the container's own start, not to 0
    input_seek = max(window_start - source.input_start, ZERO)
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-ss", decimal(input_seek),
        "-i", str(path),
        "-t", decimal(window),
        "-map", f"0:v:{source.stream_position}",
        "-an",
        "-vf", f"fps={_rate_text(interval)},scale={box_w}:{box_h}",
        "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "6", "-",
    ]
    # stdout is bounded by this request's own byte budget, strictly: the frames are
    # the answer, so half a payload is refused by name rather than kept short.
    try:
        proc = run_process(
            command,
            timeout=timeout,
            cancel=cancel,
            capture=CapturePolicy(
                stdout_limit=MAX_BYTES,
                stdout_keep=Keep.STRICT,
                stderr_limit=DIAGNOSTIC_LIMIT,
                stderr_keep=Keep.TAIL,
            ),
        )
    except ProcessCancelled as exc:
        # its own answer, never a decode failure: the caller stopped this request, so
        # there is nothing to report about the stream it no longer wants decoded
        raise Cancelled(f"thumbnail extraction cancelled: {exc}") from exc
    except ProcessOverflow as exc:
        raise ThumbnailError(
            f"thumbnails exceeded {MAX_BYTES} bytes; refusing to keep decoding"
        ) from exc
    except (ProcessLaunchError, ProcessTimeout, ProcessError) as exc:
        raise ThumbnailError(f"could not decode the pictures: {exc}") from exc

    frames = _complete_jpegs(proc.stdout)
    truncated = False
    if len(frames) >= MAX_FRAMES:
        # the grid asked for at most MAX_FRAMES; more than that is the child running on
        truncated = len(frames) > wanted
        frames = frames[:MAX_FRAMES]
    if _tail(proc.stdout).strip():
        truncated = True  # a partial picture at the limit was dropped
    if proc.returncode != 0:
        # an unsuccessful decode is a failure whatever it managed to write: complete
        # pictures from a pass that stopped part-way would be drawn as if they covered
        # the whole window, so the answer is the reason, never the partial strip
        raise ThumbnailError(
            f"ffmpeg could not decode stream {source.stream_index} of {source.asset_id}"
            + _stderr_note(proc)
        )
    if not frames:
        raise ThumbnailError(
            f"no pictures were decoded for [{window_start}, {window_end}) of stream "
            f"{source.stream_index}"
        )
    return ThumbStrip(
        start=window_start,
        interval=interval,
        width=box_w,
        height=box_h,
        frames=tuple(frames),
        truncated=truncated,
        source_key=(source.asset_id, source.stream_index),
    )


def _rate_text(interval: Fraction) -> str:
    """``fps=`` filter value: one sample per ``interval`` seconds, exactly."""
    rate = Fraction(1) / interval
    return f"{rate.numerator}/{rate.denominator}"


def _stderr_note(proc: ProcessResult) -> str:
    """FFmpeg's own last words, bounded, and how much of its log fell out."""
    text = proc.stderr_text.strip()[-300:]
    note = f": {text}" if text else ""
    if proc.stderr_dropped:
        note += f" ({proc.stderr_dropped} bytes of its log were dropped)"
    return note


def _complete_jpegs(buffer: bytes) -> list[bytes]:
    """Every whole JPEG in *buffer*, in order."""
    found: list[bytes] = []
    position = buffer.find(SOI)
    while position != -1:
        end = buffer.find(EOI, position)
        if end == -1:
            break
        found.append(buffer[position:end + len(EOI)])
        position = buffer.find(SOI, end + len(EOI))
    return found


def _tail(buffer: bytes) -> bytes:
    """Keep only what could still become a frame."""
    if not buffer:
        return b""
    last_start = buffer.rfind(SOI)
    last_end = buffer.rfind(EOI)
    if last_end != -1 and (last_start == -1 or last_end > last_start):
        return b""
    if last_start != -1:
        return buffer[last_start:]
    return b""
