"""Lazy, bounded clip decorations: timeline thumbnails and waveforms.

The timeline says which output range is on screen at the current zoom; this layer
works out what is worth decoding, decodes it in one background thread, caches it
by stream *and file identity*, and hands it back when it lands. It is
deliberately not authoritative: the clip's geometry is the edit, and a clip whose
thumbnail or waveform has not arrived, was refused, or belongs to a file that has
been replaced is still drawn as a shape with its real extent. Nothing here may
change what a clip means.

What gets decoded is bounded three ways. Granularity comes from a fixed ladder,
so two nearby zoom levels share one cache entry instead of decoding everything
again. Only the range the timeline is actually looking at is fetched (the window
the timeline passes already includes its own margin). And the caches hold a
limited number of bytes, evicting least recently used first. Requests are
deduplicated by key and the queue is capped, and one scheduling pass replaces the
outstanding work with the keys it is asking for now — what the view no longer
asks for is dropped, and a decode running for it is stopped — so scrubbing
through a two-hour film does not leave a backlog of obsolete decodes, and no
answer from a superseded pass or a superseded file is filed as if it were current.

The same :meth:`ClipDecorations.plan` computes both the request and the lookup,
which is what makes a hit possible: a decoration is asked for and drawn on
identical terms — same asset, same stream, same file identity, same anchored
grid, same step.

Shutdown is the same pair every other owner of background media work answers
(TASK_22, TASK_22a1-22a6): :meth:`ClipDecorations.request_stop` is one-way and
never waits, and :meth:`ClipDecorations.join` waits on the calling thread and
answers ``True`` only once the thread started in the constructor has actually
exited — which is also the child half of that answer, because the subprocess
runner terminates and reaps every FFmpeg child **before** the extraction returns
(TASK_13, TASK_17b, TASK_17b2). Nothing here destroys a running ``QThread``, which
is the one way this component can damage the application.
"""

from __future__ import annotations

import contextlib
import threading
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal, Slot

from ..core.model import Clip, Project, StreamSource, TrackKind
from ..fs.identity import Identity, check
from ..media.thumbnails import MAX_FRAMES, ThumbnailError, ThumbStrip, video_strip
from ..media.thumbnails import Cancelled as ExtractionCancelled
from ..media.waveform import MAX_BUCKETS, Envelope, WaveformError, audio_envelope
from ..media.waveform import Cancelled as MeasurementCancelled

#: Granularities a decoration may be decoded at. A ladder rather than an exact
#: per-pixel choice: nearby zoom levels land on the same rung and share a cache
#: entry, which is what keeps panning cheap on a long timeline.
BUCKET_LADDER: tuple[Fraction, ...] = (
    Fraction(1, 1000), Fraction(1, 250), Fraction(1, 100), Fraction(1, 50),
    Fraction(1, 25), Fraction(1, 10), Fraction(1, 5), Fraction(1),
    Fraction(2), Fraction(5), Fraction(15), Fraction(60), Fraction(240), Fraction(900),
)
#: how many horizontal pixels one decoded sample should cover
PIXELS_PER_SAMPLE = 4
#: clips narrower than this are not worth decoding
MIN_CLIP_PIXELS = 12
MAX_QUEUED_JOBS = 32
ENVELOPE_BUDGET = 2 << 20  # 2 MB of peak readings
STRIP_BUDGET = 6 << 20  # 6 MB of small pictures
MAX_TRACKED_FAILURES = 64

#: every layer whose thread is still running, so shutdown can be reached from
#: outside (application exit, test session) even if nobody kept a reference
_LIVE: weakref.WeakSet[ClipDecorations] = weakref.WeakSet()

#: a ``QThread`` and its worker that an owner dropped while the thread was still
#: running. Destroying a running ``QThread`` aborts the process, so an owner whose
#: bounded wait did not end its thread must keep it alive instead of letting it go:
#: this list holds the pair until the decode inside that thread finishes and the loop
#: leaves by itself. A layer nobody uses any more is a leak; a dead application is not.
_STILL_RUNNING: list[tuple[QThread, QObject]] = []


def shutdown_all() -> int:
    """Ask every running extraction thread to stop. Returns how many layers were.

    Destroying a live QThread aborts the process, and a decoration layer is
    easily forgotten: it is owned by a window nobody is holding any more. A layer
    whose wait timed out keeps its live thread rather than destroying it, exactly
    as :meth:`ClipDecorations.join` does (TASK_22a7).
    """
    stopped = 0
    for layer in list(_LIVE):
        layer.shutdown()
        stopped += 1
    return stopped


def ladder_step(target: Fraction) -> Fraction:
    """Smallest ladder rung that is at least ``target`` (never finer)."""
    for step in BUCKET_LADDER:
        if step >= target:
            return step
    return BUCKET_LADDER[-1]


def thumb_box(width: int, height: int) -> tuple[int, int]:
    """Thumbnail box for a row of ``height`` pixels, clamped to sane sizes."""
    return (max(16, min(240, width)), max(12, min(135, height)))


@dataclass(frozen=True)
class Decorations:
    """What a clip is made of: its source record plus the file it came from."""

    source: StreamSource
    path: Path
    #: file identity (size, mtime_ns) the material was read as, so a replaced
    #: file cannot be drawn with the old file's pictures
    identity: tuple[int, int]
    #: identity recorded in the asset record, if it has one. The worker re-checks
    #: the file against *this* before decoding: a decode that starts after the
    #: file was swapped must not produce thumbnails of a different encode.
    recorded: tuple[int, int] | None = None


@dataclass(frozen=True)
class Plan:
    """One decoration: what to decode, where it starts and how coarse it is."""

    kind: str  # "envelope" | "strip"
    key: tuple
    start: Fraction
    duration: Fraction
    step: Fraction


@dataclass(frozen=True)
class Job(Plan):
    clip_id: str
    source: StreamSource
    path: Path
    width: int
    height: int
    #: identity the asset record claims for this file (see Decorations.recorded)
    recorded: tuple[int, int] | None = None


class _Cache:
    """LRU of decoded decorations under a byte budget."""

    def __init__(self, budget: int) -> None:
        self.budget = budget
        self.entries: OrderedDict[tuple, object] = OrderedDict()
        self.used = 0

    def get(self, key: tuple):
        value = self.entries.get(key)
        if value is not None:
            self.entries.move_to_end(key)
        return value

    def put(self, key: tuple, value) -> None:
        self.entries[key] = value
        self.entries.move_to_end(key)
        self.used += value.nbytes
        while self.used > self.budget and len(self.entries) > 1:
            evicted_key, evicted = next(iter(self.entries.items()))
            del self.entries[evicted_key]
            self.used -= evicted.nbytes

    def clear(self) -> None:
        self.entries.clear()
        self.used = 0


class DecorationWorker(QObject):
    """Decodes one decoration at a time, stopping work nobody waits for.

    The queue lives here, behind one lock (:attr:`_mailbox`) held only around
    publishing, taking and clearing — the shape the still and source-step mailboxes
    use (TASK_20, TASK_20c). So there is at most one decode in flight, every change
    to what is queued is one step, and a job that is no longer wanted is either
    dropped before it starts or has its token set, which is what
    :func:`~video_editor.media.thumbnails.video_strip` and
    :func:`~video_editor.media.waveform.audio_envelope` listen to. A job is validated
    when it is taken (it is taken only while it is still queued) and again before its
    answer is emitted, so a decode that answers late for a view that moved on says
    nothing. The lock is never held across a decode or a signal emission.
    """

    ready = Signal(str, object, object)  # clip id, key, Envelope | ThumbStrip
    failed = Signal(str, object, str)  # clip id, key, reason

    def __init__(self) -> None:
        super().__init__()
        #: guards the mailbox and nothing else: the queued jobs and the token of the
        #: job this thread is running
        self._mailbox = threading.Lock()
        self._jobs: OrderedDict[tuple, Job] = OrderedDict()
        #: the job running on this worker's thread and its cancellation token, None
        #: when none is; claimed and released under the mailbox lock, and a token a
        #: superseding request can set
        self._active: tuple[Job, threading.Event] | None = None
        self._stopping = threading.Event()
        self._wake = threading.Event()

    def submit(self, jobs: tuple[Job, ...], stale: frozenset[tuple]) -> None:
        """Publish one scheduling pass: what it asks for, and what it replaced.

        ``jobs`` are the keys this pass wants decoded; ``stale`` are the keys an
        earlier pass queued that this view no longer asks for. Applying both in one
        step is what keeps the outstanding work bounded by the current view: a queued
        job for a stale key is dropped here, and the decode running on a stale key
        has its token set, so a scroll does not leave a backlog of obsolete decodes
        behind it. A job whose key is still wanted is left running untouched.

        A worker whose owner has shut it down (:meth:`stop`) accepts nothing at all: its
        mailbox is closed, so a pass arriving afterwards is refused there rather than
        decoded into a cache nobody is waiting for.
        """
        with self._mailbox:
            if self._stopping.is_set():
                return  # the mailbox is closed: this worker's owner has stopped for good
            for job in jobs:
                self._jobs.pop(job.key, None)  # the newest ask for a key wins
                self._jobs[job.key] = job
            for key in stale:
                self._jobs.pop(key, None)
            self._supersede_if_stale(stale)
            if jobs:
                self._wake.set()

    def stop(self) -> None:
        """Close this worker down: no more jobs, and the running one is stopped.

        This is the mailbox half of :meth:`ClipDecorations.request_stop` (TASK_22a7):
        the queued jobs are dropped, the per-job token of the one running is set, and
        the parked loop is woken so it can see the closing and leave.  Ending the
        thread itself is that method's ``QThread.quit()``.
        """
        self._stopping.set()
        with self._mailbox:
            self._jobs.clear()
            self._supersede()
        self._wake.set()

    def invalidate(self) -> None:
        """Refuse everything queued and stop what is running; the thread keeps serving.

        This is the half a caller asks for when it has **stopped waiting** — a new
        document, a relinked file, a view with nothing decodable in it. Nothing here
        replaces :meth:`submit`'s "want something else": both end the obsolete decode
        rather than let it finish and be filed where nobody asked.
        """
        with self._mailbox:
            self._jobs.clear()
            self._supersede()

    def _supersede(self) -> None:
        """Tell the decode that is running that nobody wants its answer.

        Called with the mailbox lock held, which is what makes "which job is running"
        a fact: :meth:`_take` claims a token in the same step in which it clears the
        slot, so either this sees that token or the take sees this change.
        """
        active = self._active
        if active is not None:
            active[1].set()

    def _supersede_if_stale(self, stale: frozenset[tuple]) -> None:
        """As :meth:`_supersede`, but only for a key the new pass no longer wants."""
        active = self._active
        if active is not None and active[0].key in stale:
            active[1].set()

    def _take(self) -> tuple[Job, threading.Event] | None:
        """Claim the oldest queued job, or None when there is nothing to do.

        Reading the queue and claiming the token are one step, so a job that was
        dropped by :meth:`submit` or :meth:`invalidate` is never started: a decode
        that begins after the file was replaced, or after the document was, is the
        one case that cannot be undone by refusing its answer.
        """
        with self._mailbox:
            if self._stopping.is_set() or not self._jobs:
                return None
            _key, job = next(iter(self._jobs.items()))
            del self._jobs[job.key]
            token = threading.Event()
            self._active = (job, token)
            return job, token

    def _finish(self, token: threading.Event) -> None:
        """Release the active slot this decode held."""
        with self._mailbox:
            active = self._active
            if active is not None and active[1] is token:
                self._active = None

    def _wanted(self, token: threading.Event) -> bool:
        """Is this decode still the one somebody is waiting for?"""
        return not token.is_set() and not self._stopping.is_set()

    @Slot()
    def run(self) -> None:
        """Take jobs until shutdown. Woken by :meth:`submit`, polling as before."""
        while not self._stopping.is_set():
            self._wake.wait(0.2)
            with self._mailbox:
                self._wake.clear()
            while True:
                taken = self._take()
                if taken is None:
                    break
                self._handle(*taken)

    def _handle(self, job: Job, token: threading.Event) -> None:
        """Decode one claimed job and answer only if it is still wanted."""
        if job.recorded is not None:
            # the file may have been replaced between scheduling and this decode:
            # measuring a different encode and drawing it over these clips would
            # look exactly like a correct waveform
            entry = check(job.path, Identity(*job.recorded), job.path.name)
            if not entry.usable:
                self._finish(token)
                if self._wanted(token):
                    self.failed.emit(job.clip_id, job.key, entry.describe())
                return
        try:
            if job.kind == "envelope":
                value = audio_envelope(
                    job.path, job.source, start=job.start, duration=job.duration,
                    bucket=job.step, cancel=token,
                )
            else:
                value = video_strip(
                    job.path, job.source, start=job.start, duration=job.duration,
                    interval=job.step, width=job.width, height=job.height,
                    cancel=token,
                )
        except (MeasurementCancelled, ExtractionCancelled):
            self._finish(token)
            return  # superseded or shutting down: nothing happened, say so by silence
        except (WaveformError, ThumbnailError) as exc:
            self._finish(token)
            if self._wanted(token):
                self.failed.emit(job.clip_id, job.key, str(exc))
            return
        except Exception as exc:  # pragma: no cover - last-resort guard
            self._finish(token)
            if self._wanted(token):
                self.failed.emit(job.clip_id, job.key, f"decoration failed: {exc}")
            return
        self._finish(token)
        if not self._wanted(token):
            # the decode answered after the view moved on: its pictures are not what
            # the timeline is drawing, and filing them would make them reusable
            return
        self.ready.emit(job.clip_id, job.key, value)


class _DecorationThread(QThread):
    """Event-loop thread, so the worker can be moved into it and stopped cleanly."""

    def run(self) -> None:  # runs on the worker thread
        self.exec()


class ClipDecorations(QObject):
    """Cache plus background extraction for timeline pictures and waveforms.

    ``changed`` fires when a decoration lands for a clip, so the timeline can
    repaint it. ``complained`` carries the reason a decoration could not be
    produced, which the window shows rather than hides: a missing waveform must
    be visible as missing, not silently drawn as something else.

    This layer owns the one thread it starts, and it answers the shutdown pair
    every other owner of media work answers: :meth:`request_stop` and
    :meth:`join` (TASK_22a7).
    """

    changed = Signal(str)  # clip id
    complained = Signal(str)  # why a decoration could not be produced

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        #: guards the one-way shutdown flag together with the refusal in
        #: :meth:`request`, so a stop can never be raced by a scheduling pass that
        #: queues and wakes the thread anyway, and a stop can never miss a pass that
        #: queued a moment earlier
        self._guard = threading.Lock()
        #: set once by :meth:`request_stop`: nothing further is queued, the worker's
        #: mailbox is closed, and this thread is asked to leave its loop
        self._stopping = False
        self._thread = _DecorationThread()
        self._worker = DecorationWorker()
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.ready.connect(self._take_ready)
        self._worker.failed.connect(self._take_failure)
        self._envelopes = _Cache(ENVELOPE_BUDGET)
        self._strips = _Cache(STRIP_BUDGET)
        #: keys this layer is still waiting for an answer to: what ``pending`` counts
        #: and what an arriving answer has to be listed in to be filed at all
        self._queued: set[tuple] = set()
        # plans known to have failed: a broken stream must not be decoded again
        # on every repaint of the clips that point at it
        self._abandoned: set[tuple] = set()
        self._failures: OrderedDict[str, str] = OrderedDict()
        self._thread.setObjectName("clip-decorations")
        self._thread.start()
        _LIVE.add(self)

    def __del__(self) -> None:  # pragma: no cover - interpreter teardown guard
        """Never let a running extraction thread outlive its owner.

        Destroying a QThread that is still running aborts the process — and a
        decoration layer is exactly the kind of object that can be dropped without
        anyone calling ``shutdown()`` first, because forgetting it is harmless
        everywhere except here. So this guard asks the worker to stop and waits the
        same bounded time ``shutdown()`` waits. If that wait has **not** ended the
        thread, nothing is let go of: the thread and its worker go to
        :data:`_STILL_RUNNING`, which keeps them alive until the decode inside them
        finishes and the loop leaves by itself. At interpreter teardown the worker may
        already be unreachable, so the thread is stopped on its own.
        """
        thread = getattr(self, "_thread", None)
        if thread is None:
            return
        try:
            if not thread.isRunning():
                return
            with contextlib.suppress(RuntimeError, AttributeError):
                self.request_stop()
            if not thread.wait(5_000):
                # still decoding: keep the live objects rather than abort the process
                _STILL_RUNNING.append((thread, getattr(self, "_worker", None)))
        except (RuntimeError, AttributeError):  # Qt objects already gone
            pass

    # ------------------------------------------------------------------ shutdown
    @property
    def stopping(self) -> bool:
        """True once this layer has been asked to stop for good (TASK_22a7)."""
        with self._guard:
            return self._stopping

    def request_stop(self) -> None:
        """Ask this layer to stop for good.  Idempotent, and it never waits.

        From this instant :meth:`request` refuses every pass **before** anything is
        queued (no job, no wake-up of the worker's loop, no decode and no thread), the
        worker's mailbox is closed - what it had queued is dropped rather than decoded
        into a cache nobody is waiting for - and the per-job token of the decoration
        running on that thread is set: the very ``threading.Event``
        :func:`~video_editor.media.thumbnails.video_strip` and
        :func:`~video_editor.media.waveform.audio_envelope` hand to the TASK_13 runner
        (TASK_17b, TASK_17b2), so setting it terminates the FFmpeg child instead of
        merely ignoring its answer.  Flag, mailbox and pending keys change in one step,
        so a scheduling pass can never slip a queued wake-up past this one.

        This layer's thread is **persistent**: it is started in the constructor and
        parks in the worker's polling loop, so closing the mailbox cannot end it.
        ``QThread.quit()`` is the wake-up that makes that parked loop leave; it never
        waits, and a stop that arrives before the loop ever began is remembered and
        ends it when it does start.

        The caches deliberately survive this: :meth:`invalidate` is the call that
        discards what has been decoded, and a layer keeps its decoration bytes until it
        is replaced or dropped.  What the stop does **not** do is wait for the thread or
        the decode; :meth:`join` is how the owner waits, and how it learns whether that
        succeeded.
        """
        with self._guard:
            self._stopping = True
            self._queued.clear()  # nothing will answer these keys now
            self._worker.stop()  # mailbox closed, active token set, parked loop woken
        thread = self._thread
        if thread is not None:
            thread.quit()  # idempotent, and it never waits for the loop to leave

    def join(self, timeout_ms: int) -> bool:
        """Wait for the decoration thread to end.  True only when this layer owns nothing.

        Implies :meth:`request_stop`, so a join is always a wait for a layer that is
        shutting down.  The wait is a plain ``QThread.wait`` on the calling thread: no
        ``processEvents`` loop, no Qt object destroyed, and nothing dependent on GUI
        event delivery.

        ``True`` means the thread this layer started in its constructor has exited, and
        that is also the child half of the contract: the subprocess runner terminates and
        reaps every child **before** the extraction returns (TASK_13, TASK_17b,
        TASK_17b2), so a thread that has ended owns no ``ffmpeg`` or ``ffprobe`` process.
        ``False`` means *timeout_ms* passed with a decode still winding down: the thread,
        the worker, the child it owns and everything already decoded are kept exactly as
        they were, so the owner may ask again - a running ``QThread`` is never simply let
        go of, from here or from ``__del__``.

        The answers of that thread are queued signals like every other one: a join proves
        the work stopped, it does not deliver them, and nothing it waits for depends on
        the delivery having happened.  A ``timeout_ms`` that is not a non-negative
        ``int`` is refused with ``ValueError`` before anything is asked to stop.
        """
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms < 0:
            message = f"timeout_ms must be a non-negative millisecond count, got {timeout_ms!r}"
            raise ValueError(message)
        self.request_stop()
        thread = self._thread
        deadline = time.monotonic() + timeout_ms / 1000.0
        while thread.isRunning():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False  # still decoding: thread, worker and its child are kept
            if not thread.wait(max(1, int(remaining * 1000))):
                continue  # re-read the clock and whether the thread is still there
        return True

    def shutdown(self) -> None:
        """Stop the worker and wake it so its thread can actually exit.

        The call ``MainWindow.closeEvent`` still makes, kept working while its owner is
        rewired (TASK_22b): it is now :meth:`request_stop` followed by :meth:`join`, so
        it also refuses anything later and closes the mailbox.  Unlike the bounded wait
        it replaces, a wait that times out keeps the live thread instead of letting go of
        a running ``QThread``; :meth:`join` is the call that answers whether the thread
        and its child are gone, and this one keeps its old ``None`` for the callers it
        already has.
        """
        _LIVE.discard(self)
        self.request_stop()
        self.join(5_000)

    # ---------------------------------------------------------------- planning
    def plan(
        self,
        clip: Clip,
        matter: Decorations,
        out_from: Fraction,
        out_to: Fraction,
        pixels_per_second: Fraction,
        box: tuple[int, int],
    ) -> Plan | None:
        """The decoration this clip needs for an output range, or None.

        ``None`` means there is nothing to ask for: the clip is not material this
        layer can read (no registered source or no container position), or the
        requested range does not touch it.
        """
        if pixels_per_second <= 0 or out_to <= out_from:
            return None
        low = max(out_from, clip.output_start)
        high = min(out_to, clip.output_end)
        if high <= low:
            return None
        start, end = self._source_times(clip, matter, low, high)
        if end <= start:
            return None
        step = self._step(clip, matter, pixels_per_second)
        grid = (start // step) * step  # anchored on asset-local time, not on the clip
        blocks = -(-(end - grid) // step)  # ceiling
        audio = matter.source.kind is TrackKind.AUDIO
        kind = "envelope" if audio else "strip"
        if audio:
            blocks = min(MAX_BUCKETS, blocks)
            key = (kind, clip.asset_id, clip.stream_index, matter.identity, grid, step)
        else:
            blocks = min(MAX_FRAMES, blocks)
            key = (kind, clip.asset_id, clip.stream_index, matter.identity, grid, step,
                   box[0], box[1])
        return Plan(kind=kind, key=key, start=grid, duration=blocks * step, step=step)

    def _source_times(
        self, clip: Clip, matter: Decorations, low: Fraction, high: Fraction
    ) -> tuple[Fraction, Fraction]:
        """Source times the clip shows under an output range, inside its material.

        The clip's own rate and in-point do this mapping: a retimed clip's
        waveform is stretched or compressed exactly as its sound is, and a clip
        cannot show material outside its registered stream.
        """
        start = clip.source_in + (low - clip.output_start) * clip.rate
        end = clip.source_in + (high - clip.output_start) * clip.rate
        if matter.source.end is not None:
            end = min(end, matter.source.end)
        start = max(start, matter.source.origin)
        return start, max(start, end)

    @staticmethod
    def _step(clip: Clip, matter: Decorations, pixels_per_second: Fraction) -> Fraction:
        """Ladder rung for the current zoom, in source seconds."""
        target = clip.rate * Fraction(PIXELS_PER_SAMPLE, 1) / pixels_per_second
        if target <= 0:
            target = BUCKET_LADDER[0]
        if matter.source.kind is TrackKind.VIDEO and matter.source.frame_rate:
            # sampling faster than the source's own pictures only repeats them
            target = max(target, Fraction(1) / matter.source.frame_rate)
        return ladder_step(target)

    # ------------------------------------------------------------- scheduling
    def request(
        self,
        project: Project,
        material: dict[tuple[str, int], Decorations],
        out_from: Fraction,
        out_to: Fraction,
        pixels_per_second: Fraction,
        box: tuple[int, int],
    ) -> int:
        """Queue whatever the visible clips need; returns how many were queued.

        One pass does two things. It asks for the keys the current view needs, and it
        replaces the outstanding work with them: a key an earlier pass queued that
        this view does not ask for is no longer pending, and if it is being decoded
        its token is set. So the work that can still land is bounded by what is on
        screen now — scrubbing across a film leaves no queue of obsolete decodes, and
        nothing that belongs to a superseded view can arrive afterwards.

        A pass that reaches the queue cap did not see every visible clip, so it drops
        nothing: the cap already bounds what is outstanding.

        A layer that has been asked to stop (:meth:`request_stop`) refuses the pass here,
        **before** anything is queued: no key is listed, no job is published, the
        worker's loop is not woken, and no decode or thread follows.  The flag and this
        submission change in one critical section, so a stop can neither be raced by a
        pass already in progress nor miss one queued a moment earlier.
        """
        with self._guard:
            if self._stopping:
                return 0  # refused before anything was queued or started
            queued = 0
            jobs: list[Job] = []
            wanted: set[tuple] = set()
            capped = False
            for clip in project.clips:
                # Cheap interval test first. A feature-length timeline has hundreds of
                # clips and only a handful are on screen; deciding that by comparison
                # costs nothing, whereas reaching the file-system check and the plan
                # arithmetic below for every clip in the project cost ~9 ms per view
                # change at 843 clips.
                if clip.output_end <= out_from or clip.output_start >= out_to:
                    continue
                if (clip.output_end - clip.output_start) * pixels_per_second < MIN_CLIP_PIXELS:
                    continue
                matter = material.get((clip.asset_id, clip.stream_index))
                if matter is None or matter.source.stream_position is None:
                    continue  # not readable material: the clip is drawn as a shape
                if not matter.path.is_file():
                    continue  # gone since the last refresh: there is nothing to decode
                planned = self.plan(clip, matter, out_from, out_to, pixels_per_second, box)
                if planned is None:
                    continue
                if planned.key in self._abandoned:
                    continue  # this plan already failed: not decoded again on a repaint
                if planned.key in self._queued:
                    # still wanted: the work already queued for this key keeps its place,
                    # and cancelling it would decode the same pictures all over again
                    wanted.add(planned.key)
                    continue
                if self._cache_for(planned.kind).get(planned.key) is not None:
                    continue
                if len(self._queued) >= MAX_QUEUED_JOBS:
                    capped = True
                    break  # the view keeps moving; a capped queue keeps it responsive
                self._queued.add(planned.key)
                wanted.add(planned.key)
                jobs.append(Job(
                    clip_id=clip.id, source=matter.source, path=matter.path,
                    width=box[0], height=box[1], recorded=matter.recorded, **{
                        "kind": planned.kind, "key": planned.key, "start": planned.start,
                        "duration": planned.duration, "step": planned.step,
                    },
                ))
                queued += 1
            stale = frozenset() if capped else frozenset(self._queued - wanted)
            self._queued -= stale
            self._worker.submit(tuple(jobs), stale)
            return queued

    def _cache_for(self, kind: str) -> _Cache:
        return self._envelopes if kind == "envelope" else self._strips

    # ----------------------------------------------------------------- delivery
    def envelope_for(self, clip: Clip, matter: Decorations, out_from: Fraction,
                     out_to: Fraction, pixels_per_second: Fraction) -> Envelope | None:
        planned = self.plan(clip, matter, out_from, out_to, pixels_per_second, (0, 0))
        if planned is None or planned.kind != "envelope":
            return None
        return self._envelopes.get(planned.key)

    def strip_for(self, clip: Clip, matter: Decorations, out_from: Fraction,
                  out_to: Fraction, pixels_per_second: Fraction,
                  box: tuple[int, int]) -> ThumbStrip | None:
        planned = self.plan(clip, matter, out_from, out_to, pixels_per_second, box)
        if planned is None or planned.kind != "strip":
            return None
        return self._strips.get(planned.key)

    def reason_for(self, clip_id: str) -> str | None:
        return self._failures.get(clip_id)

    @property
    def cached_bytes(self) -> int:
        return self._envelopes.used + self._strips.used

    @property
    def pending(self) -> int:
        return len(self._queued)

    def invalidate(self) -> None:
        """Forget everything: a different project, or a file that changed.

        The outstanding work goes with the caches: what is queued is refused and what
        is being decoded has its token set, so a decoration for the replaced session
        cannot arrive afterwards and repopulate this cache.
        """
        self._envelopes.clear()
        self._strips.clear()
        self._queued.clear()
        self._abandoned.clear()
        self._failures.clear()
        self._worker.invalidate()

    def clear_pending(self) -> None:
        """Stop the outstanding work and keep what is already decoded.

        The view moved somewhere with nothing to decode — no material, no provider, a
        layer the timeline no longer uses. Cancelling here is what stops those decodes
        being finished, and their answers filed, for a timeline that no longer asks.
        """
        self._queued.clear()
        self._worker.invalidate()

    @Slot(str, object, object)
    def _take_ready(self, clip_id: str, key: tuple, value) -> None:
        if key not in self._queued:
            # the pass that asked for this is no longer the current one: the worker
            # stops its own superseded decodes, and this is the answer that was
            # already on its way when the view or the file changed
            return
        self._queued.discard(key)
        self._cache_for(key[0]).put(key, value)
        self._failures.pop(clip_id, None)
        self.changed.emit(clip_id)

    @Slot(str, object, str)
    def _take_failure(self, clip_id: str, key: tuple, reason: str) -> None:
        if key not in self._queued:
            return  # a failure for a superseded pass says nothing about this view
        self._queued.discard(key)
        self._abandoned.add(key)
        if len(self._abandoned) > MAX_TRACKED_FAILURES * 8:
            self._abandoned.clear()  # bounded; an old plan may be tried again
        self._failures[clip_id] = reason
        while len(self._failures) > MAX_TRACKED_FAILURES:
            self._failures.popitem(last=False)
        self.complained.emit(reason)
        self.changed.emit(clip_id)
