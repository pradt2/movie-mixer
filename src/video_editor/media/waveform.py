"""Peak envelopes of an audio stream, for the timeline only.

An envelope belongs to one *asset stream* on the asset-local time axis. The
timeline places it from the clip's own in-point, rate and output start, so the
shape a clip shows is the shape of the material that clip actually uses: trim
it, retime it or move it and the same samples are drawn differently. Nothing
here participates in rendering, gain or fades — this is a picture of the sound.

The measurement is done by FFmpeg (``asetnsamples`` regroups the stream into
exactly ``bucket``-sized frames and ``astats`` reports each frame's peak), so
peaks are real sample peaks at the stream's own rate, and a request costs a
line of text per bucket rather than a copy of the audio. The number of buckets
is bounded, and only the requested window is ever decoded: a two-hour film
zoomed out to an overview costs one pass over the visible part.

When a caller asks for an overview so wide that decoding the native rate would
be wasteful, it may pass ``sample_rate`` to decode a decimated copy instead.
That low-pass filters the material, so very short peaks can be missed; the
envelope records the rate it was measured at, and the timeline says which. If
the material cannot be decoded at all, extraction raises and the timeline draws
the clip without a waveform: a waveform is never invented, and measured silence
is drawn as silence because it was measured.

The measurement is one child, and it belongs to
:func:`video_editor.media.process.run_process` (TASK_17b2), which owns both of
its pipes: it drains them on their own threads, so a child whose stderr passes
one pipe-full cannot block, and it terminates and reaps on every early outcome.
stdout is kept **strictly** at :data:`METADATA_LIMIT` and is parsed only once the
child has exited 0, so no pass that was cancelled, failed or printed past its
bucket cap can hand back a peak list that stops short of the clip it is drawn on.
A stopped request answers :class:`Cancelled`, which is its own outcome and never
a claim about the audio; everything else that went wrong answers
:class:`WaveformError`. A caller's ``cancel`` :class:`threading.Event` is read
before launching and while waiting, independent of any output, so a child that
says nothing cannot hide a stop request.
"""

from __future__ import annotations

import math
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

#: buckets per request, so a strip stays a picture rather than a dataset
MAX_BUCKETS = 1200
#: one extraction pass covers at most this much material
MAX_WINDOW_SECONDS = 30 * 60
#: linear peaks at or below this count as measured silence
SILENCE = 1e-4
#: FFmpeg's metadata answer for one pass, kept strictly. The payload is one
#: ``frame:`` line plus one ``Peak_level`` line per bucket: measured on this very
#: filter chain (a 2 s and a 10 s window of a 48 kHz tone) as at most 37 B and 43
#: B, so 80 B per bucket, and the largest legal answer is
#: MAX_BUCKETS x 80 B = 1200 x 80 B = 96 000 B. 512 KiB is 524 288 B: over five
#: times that ceiling, so a legal measurement is never cut short, and only a child
#: that keeps printing past its bucket cap reaches it — which is refused by name,
#: never parsed short
METADATA_LIMIT = 512 << 10
#: one pass's FFmpeg log, kept as the tail where FFmpeg's own error line is: it is
#: a diagnostic, so one measured pipe-full is kept and nothing larger is ever
#: held, with what fell out reported rather than silently cut
DIAGNOSTIC_LIMIT = DEFAULT_CAPTURE_LIMIT

PEAK_KEY = "lavfi.astats.Overall.Peak_level"
PTS_KEY = "lavfi.astats.Overall.pts_time"


class WaveformError(Exception):
    """No envelope could be produced; the message says why."""


class Cancelled(Exception):
    """The caller asked for this extraction to stop."""


@dataclass(frozen=True)
class Envelope:
    """Absolute peak per bucket across ``[start, start + duration)``."""

    #: asset-local time of the first bucket
    start: Fraction
    #: what the envelope actually covers (may be shorter than requested)
    duration: Fraction
    #: exact bucket width: ``bucket_samples / sample_rate``
    bucket: Fraction
    #: the rate the material was measured at (native unless decimated on request)
    sample_rate: int
    #: linear peaks (0..1 for full-scale material; may exceed 1 if it is hot)
    peaks: tuple[float, ...]
    #: (asset id, stream index) — what this picture is a picture *of*
    source_key: tuple[str, int]
    #: True when peaks come from a decimated copy and can miss short transients
    decimated: bool = False

    @property
    def count(self) -> int:
        return len(self.peaks)

    @property
    def end(self) -> Fraction:
        return self.start + self.duration

    @property
    def is_silent(self) -> bool:
        """Measured silence (a reading, not a missing waveform)."""
        return all(peak <= SILENCE for peak in self.peaks)

    @property
    def peak_level(self) -> float:
        return max(self.peaks, default=0.0)

    @property
    def nbytes(self) -> int:
        return len(self.peaks) * 8 + 192

    def peak_at(self, at: Fraction) -> float | None:
        """Peak of the bucket covering an asset-local time, None if outside."""
        if self.bucket <= 0 or not self.start <= at < self.end:
            return None
        index = int((at - self.start) // self.bucket)
        return self.peaks[index] if index < len(self.peaks) else None


def bucket_samples_for(rate: int, bucket: Fraction) -> int:
    """Whole samples per bucket at ``rate`` (the bucket is then exact)."""
    if rate <= 0:
        raise WaveformError("measuring needs a sample rate")
    if bucket <= 0:
        raise WaveformError("an envelope needs a positive bucket width")
    samples = max(1, round(rate * bucket))
    if samples > rate * 60:
        raise WaveformError("a bucket may not span more than a minute of audio")
    return samples


def audio_envelope(
    path: Path,
    source: StreamSource,
    *,
    start: Fraction,
    duration: Fraction,
    bucket: Fraction,
    sample_rate: int | None = None,
    cancel: threading.Event | None = None,
    timeout: float = 180.0,
) -> Envelope:
    """Measure the peak envelope of ``[start, start + duration)`` of a stream.

    Raises :class:`WaveformError` when the request lies outside the stream's
    known material, is too large, or cannot be decoded, and :class:`Cancelled`
    when the ``cancel`` Event says the caller no longer wants the result.  A
    cancelled, failed or over-large pass produces no envelope at all: a peak list
    that stops short would be drawn as if it covered the whole clip.
    """
    if source.kind is not TrackKind.AUDIO:
        raise WaveformError(
            f"stream {source.stream_index} of {source.asset_id} is not an audio stream"
        )
    if source.stream_position is None:
        raise WaveformError(
            f"stream {source.stream_index} of {source.asset_id} has no recorded position "
            "in its container; refusing to address a different stream"
        )
    if duration <= 0:
        raise WaveformError("an envelope needs a positive duration")
    if bucket <= 0:
        raise WaveformError("an envelope needs a positive bucket width")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise WaveformError("ffmpeg is not available")

    window_start = max(ZERO, source.origin, start)
    window_end = window_start + duration
    if source.end is not None:
        window_end = min(window_end, source.end)
    if window_end <= window_start:
        raise WaveformError(
            f"[{start}, {start + duration}) of stream {source.stream_index} lies outside "
            f"its material [{source.origin}, {source.end})"
        )
    window = window_end - window_start
    if window > MAX_WINDOW_SECONDS:
        raise WaveformError(
            f"{window} s exceeds the {MAX_WINDOW_SECONDS} s window of one extraction"
        )

    native = source.sample_rate or 0
    rate = sample_rate or native
    if rate <= 0:
        raise WaveformError(
            f"stream {source.stream_index} of {source.asset_id} has no known sample rate"
        )
    decimated = bool(sample_rate and native and sample_rate != native)
    samples = bucket_samples_for(rate, bucket)
    exact_bucket = Fraction(samples, rate)
    wanted_buckets = -(-window // exact_bucket)  # ceiling division
    if wanted_buckets > MAX_BUCKETS:
        raise WaveformError(
            f"{wanted_buckets} buckets exceeds the limit of {MAX_BUCKETS}; "
            "widen the bucket or shorten the window"
        )

    # FFmpeg's input -ss is relative to the container's own start, not to 0
    input_seek = max(window_start - source.input_start, ZERO)
    # an overview's decimation belongs *inside* the chain: as an output option it
    # would be applied after the measurement and the recorded rate would lie
    stages: list[str] = []
    if decimated:
        stages.append(f"aresample={rate}")
    stages.append(f"asetnsamples=n={samples}:p=0")
    stages.append("astats=metadata=1:reset=1")
    stages.append(f"ametadata=mode=print:key={PEAK_KEY}:file=-")
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-ss", decimal(input_seek),
        "-i", str(path),
        "-t", decimal(window),
        "-map", f"0:a:{source.stream_position}",
        "-vn", "-ac", "1",
        "-af", ",".join(stages),
        "-f", "null", "-",
    ]

    # the metadata answer is the whole payload and it is small, so it is kept
    # strictly: a pass that prints past its buckets is refused by name rather
    # than captured short and read as a shorter envelope; the log is only ever a
    # diagnostic, so it keeps its tail
    try:
        proc = run_process(
            command,
            timeout=timeout,
            cancel=cancel,
            capture=CapturePolicy(
                stdout_limit=METADATA_LIMIT,
                stdout_keep=Keep.STRICT,
                stderr_limit=DIAGNOSTIC_LIMIT,
                stderr_keep=Keep.TAIL,
            ),
        )
    except ProcessCancelled as exc:
        # its own answer, never a decode failure: the caller stopped this request,
        # so there is nothing to report about the audio it no longer wants measured
        raise Cancelled(f"envelope extraction cancelled: {exc}") from exc
    except ProcessOverflow as exc:
        raise WaveformError(
            f"the measurement passed its {METADATA_LIMIT} byte budget; refusing to "
            "keep decoding"
        ) from exc
    except (ProcessLaunchError, ProcessTimeout, ProcessError) as exc:
        raise WaveformError(f"could not measure the audio: {exc}") from exc

    # nothing is parsed until the child is over and known to have succeeded
    if proc.returncode != 0:
        raise WaveformError(
            f"ffmpeg could not decode stream {source.stream_index} of {source.asset_id}"
            + _stderr_note(proc)
        )
    starts, peaks = _measurement(proc.stdout)
    if not peaks:
        raise WaveformError(
            f"no audio was measured for [{window_start}, {window_end}) of stream "
            f"{source.stream_index}"
        )
    # the envelope's place on the timeline is what FFmpeg says it measured, not
    # what the request assumed
    covered = len(peaks) * exact_bucket
    measured_starts = [value for value in starts if value is not None]
    if measured_starts and len(measured_starts) == len(peaks):
        if measured_starts[0] > exact_bucket:
            raise WaveformError(
                f"measurement started at {measured_starts[0]} s, not at the start of the "
                "window; the envelope cannot be placed where the timeline expects"
            )
        covered = measured_starts[-1] + exact_bucket
    return Envelope(
        start=window_start,
        duration=min(window, covered),
        bucket=exact_bucket,
        sample_rate=rate,
        peaks=tuple(peaks),
        source_key=(source.asset_id, source.stream_index),
        decimated=decimated,
    )


def _measurement(stdout: bytes) -> tuple[list[Fraction | None], list[float]]:
    """The ``frame:`` and peak lines of a pass that exited 0.

    The only reader of the metadata answer, and it is reached only after that
    exit.  Both lists are capped by :data:`MAX_BUCKETS`: an answer with more
    buckets than this request was allowed for is refused here and is not parsed
    any further, which is the reading loop's old mid-stream guard, now applied to
    a child that is already stopped and reaped.
    """
    starts: list[Fraction | None] = []
    peaks: list[float] = []
    for line in stdout.decode("utf-8", "replace").splitlines():
        if line.startswith(PEAK_KEY):
            peaks.append(_peak(line))
        elif line.startswith("frame:"):
            starts.append(_frame_time(line))
        else:
            continue
        if len(peaks) > MAX_BUCKETS or len(starts) > MAX_BUCKETS:
            raise WaveformError(
                f"more than {MAX_BUCKETS} buckets arrived; refusing to parse them"
            )
    return starts, peaks


def _frame_time(line: str) -> Fraction | None:
    """The ``pts_time`` of a printed frame, as an exact rational."""
    for part in line.split():
        if part.startswith("pts_time:"):
            text = part.split(":", 1)[1]
            try:
                return Fraction(text)
            except ValueError:
                return None  # 'N/A'
    return None


def _peak(line: str) -> float:
    """astats peak in dB, converted to a linear magnitude ('-inf' is silence)."""
    text = line.split("=", 1)[1].strip()
    try:
        decibels = float(text)
    except ValueError:
        return 0.0  # '-inf' / 'nan': nothing was measured in that bucket
    if math.isnan(decibels) or decibels == float("-inf"):
        return 0.0
    return 10.0 ** (decibels / 20.0)


def _stderr_note(proc: ProcessResult) -> str:
    """FFmpeg's own last words, bounded, and how much of its log fell out."""
    text = proc.stderr_text.strip()[-300:]
    note = f": {text}" if text else ""
    if proc.stderr_dropped:
        note += f" ({proc.stderr_dropped} bytes of its log were dropped)"
    return note
