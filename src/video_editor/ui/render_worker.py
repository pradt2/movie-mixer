"""Background render execution: Qt signals + a cancellable worker.

The GUI thread never runs FFmpeg. ``RenderThread`` is a ``QThread`` subclass
whose ``run()`` executes the render, because a plain ``QThread`` whose
``started`` signal is connected to a moved-in worker would sit in an event loop
that this render does not need (verified behaviour of PySide6). Progress,
completion, failure and cancellation arrive as **queued** signals, delivered by
the GUI thread's event loop. The plan is built from an immutable project
snapshot, so the user can keep editing while a render runs.

Cancellation is an ordinary ``threading.Event``: no Qt event loop is needed on
the render thread, and FFmpeg is terminated rather than merely abandoned.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import (
    QCoreApplication,
    QMetaObject,
    QObject,
    Qt,
    QThread,
    Signal,
    Slot,
)

from ..media.framegrab import (
    StillCancelled,
    StillError,
    extract_composition_still,
    extract_source_still,
)
from ..media.frameindex import AnswerStatus, FrameIndex
from ..render.exporter import (
    RenderCancelled,
    RenderError,
    RenderRequest,
    RenderResult,
    render,
)
from ..render.graph import RenderConfigError
from ..render.plan import RenderPlanError
from ..render.preview import PreviewJob

LOG = logging.getLogger(__name__)


class RenderWorker(QObject):
    """Runs one export; ``RenderThread.run`` calls it on the render thread."""

    progress = Signal(float)  # 0.0 .. 1.0
    finished = Signal(object)  # RenderResult
    failed = Signal(str)
    cancelled = Signal()
    done = Signal()  # always emitted last

    def __init__(self, request: RenderRequest) -> None:
        super().__init__()
        self.request = request
        self._cancel = threading.Event()
        self._last_reported = -1.0

    def cancel(self) -> None:
        """Safe to call from the GUI thread at any time."""
        self._cancel.set()

    def run(self) -> None:
        try:
            result = render(self.request, self._report, self._cancel)
            self.finished.emit(result)
        except RenderCancelled:
            LOG.info("export cancelled")
            self.cancelled.emit()
        except (RenderError, RenderConfigError, RenderPlanError) as exc:
            self.failed.emit(str(exc))
        except OSError as exc:  # pragma: no cover - environment specific
            self.failed.emit(f"export failed: {exc}")
        except Exception as exc:  # pragma: no cover - last-resort guard
            LOG.exception("unexpected export failure")
            self.failed.emit(f"export failed: {exc}")
        self.done.emit()

    def _report(self, fraction: float) -> None:
        # throttle: the GUI only needs a few dozen updates per second
        if fraction - self._last_reported >= 0.01 or fraction >= 1.0:
            self._last_reported = fraction
            self.progress.emit(fraction)


class RenderThread(QThread):
    """QThread subclass running the render directly in ``run``."""

    def __init__(self, worker: RenderWorker, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._worker = worker  # keep referenced: the C++ thread uses it

    def run(self) -> None:  # runs on the render thread
        self._worker.run()


class RenderController(QObject):
    """Start/cancel one export and re-export its signals for the window.

    One export at a time: ``start`` refuses a second request while one is live, so
    this controller owns at most one job, and there is no queue of accepted work of
    its own.  :meth:`cancel` is the user's "stop this export" and leaves the
    controller able to take another; an owner that is going away uses
    :meth:`request_stop` and :meth:`join` (TASK_22a1), the same pair
    ``media/importer.py`` gives its owner.
    """

    progress = Signal(float)
    finished = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        #: guards which export is live and the one-way shutdown flag, so a stop
        #: request can never be raced by a submission that starts a thread anyway
        self._guard = threading.Lock()
        self._thread: RenderThread | None = None
        self._worker: RenderWorker | None = None
        #: set once by :meth:`request_stop`: nothing further is accepted, no thread starts
        self._stopping = False

    def __del__(self) -> None:
        """Never destroy a running QThread (Qt aborts the process otherwise)."""
        thread = getattr(self, "_thread", None)
        if thread is not None:
            worker = getattr(self, "_worker", None)
            if worker is not None:
                worker.cancel()
            with contextlib.suppress(RuntimeError):  # pragma: no cover - shutdown
                thread.wait(10_000)
            self._thread = None
            self._worker = None

    @property
    def running(self) -> bool:
        with self._guard:
            return self._thread is not None

    def start(self, request: RenderRequest) -> bool:
        """Begin one export.  False while another is live, or once this one has stopped.

        A controller that has been asked to stop refuses **before** anything is
        built: no worker, no thread, no signal.  The thread is started inside the
        same critical section that records it, so a stop request either finds this
        job and sets its token or refuses it - never a thread its owner does not
        know about.
        """
        with self._guard:
            if self._stopping or self._thread is not None:
                return False
            worker = RenderWorker(request)
            thread = RenderThread(worker, self)
            worker.progress.connect(self.progress)
            worker.finished.connect(self.finished)
            worker.failed.connect(self.failed)
            worker.cancelled.connect(self.cancelled)
            thread.finished.connect(worker.deleteLater)
            thread.finished.connect(self._cleared)
            self._thread = thread
            self._worker = worker
            thread.start()
            return True

    def cancel(self) -> None:
        """Ask the running export to stop; this controller may be given more work.

        An owner that is going away wants :meth:`request_stop` and :meth:`join`.
        """
        with self._guard:
            worker = self._worker
        if worker is not None:
            worker.cancel()

    def request_stop(self) -> None:
        """Ask this controller to stop for good.  Idempotent, and it never waits.

        From this instant :meth:`start` refuses every request (no job, no worker and
        no thread), and the live export - if there is one - is asked to stop through
        the very ``threading.Event`` :meth:`cancel` uses.  That token is the one the
        exporter already honours: before each child, inside each wait and again
        before publication, so setting it is what stops FFmpeg rather than merely
        ignoring it, and no outcome is invented here.

        There is no queued work to complete on this thread, because this controller
        never accepted a second job while one was live: the one live job's single
        terminal notification is the one its own worker emits.

        It deliberately does not wait for a render that is still winding down;
        :meth:`join` is how the owner waits, and how it learns whether the wait
        succeeded.
        """
        with self._guard:
            self._stopping = True
            worker = self._worker
        if worker is not None:
            worker.cancel()

    def join(self, timeout_ms: int) -> bool:
        """Wait for the export to end.  True only when this controller owns nothing.

        Implies :meth:`request_stop`, so a join is always a wait for a controller
        that is shutting down.  The wait is a plain ``QThread.wait`` on the calling
        thread: no ``processEvents`` loop, no Qt object destroyed, and nothing
        dependent on GUI event delivery.

        ``True`` means the render thread this controller started has exited, and that
        is also the child half of the contract: the subprocess runner terminates and
        reaps every child **before** ``render()`` returns (TASK_13/TASK_16), so a
        thread that has ended owns no FFmpeg process, and the controller lets go of
        both.  ``False`` means *timeout_ms* passed with the render still running: the
        thread, the worker and the child it owns are kept exactly as they were, so the
        owner may ask again.

        The job's terminal signal is queued like every other signal from that thread:
        a join proves the work stopped, it does not deliver that signal, and nothing
        it waits for depends on the delivery having happened.  A ``timeout_ms`` that
        is not a non-negative ``int`` is refused with ``ValueError`` before anything
        is asked to stop.
        """
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms < 0:
            message = f"timeout_ms must be a non-negative millisecond count, got {timeout_ms!r}"
            raise ValueError(message)
        self.request_stop()
        with self._guard:
            thread = self._thread
        if thread is None:
            return True  # nothing was owned, or an earlier join already waited for it
        deadline = time.monotonic() + timeout_ms / 1000.0
        while thread.isRunning():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False  # still rendering: thread, worker and its child are kept
            if not thread.wait(max(1, int(remaining * 1000))):
                continue  # re-read the clock and whether the thread is still there
        with self._guard:
            if self._thread is thread:
                self._thread = None
                self._worker = None
        return True

    def wait_finished(self, timeout_ms: int = 10_000) -> bool:
        """Wait for the render thread and deliver its queued signals.

        Only for tests and shutdown: the normal GUI flow never blocks, the event
        loop delivers the signals on its own.
        """
        thread = self._thread
        if thread is None:
            return True
        deadline = time.monotonic() + timeout_ms / 1000
        while thread.isRunning() and time.monotonic() < deadline:
            _pump_events()
            time.sleep(0.005)
        finished = not thread.isRunning()
        if finished:
            for _ in range(5):  # let queued result signals reach their slots
                _pump_events()
        return finished

    def _cleared(self) -> None:
        """The render thread has ended (delivered on the owner's thread)."""
        with self._guard:
            self._thread = None
            self._worker = None


def _pump_events() -> None:
    """Let queued cross-thread signals reach their slots."""
    if QCoreApplication.instance() is not None:
        QCoreApplication.processEvents()


# ------------------------------------------------------------------ previews


class PreviewController(QObject):
    """Runs preview renders, one at a time, and tags every result.

    A preview request supersedes the one before it, and the controller keeps **one active
    render and one latest request**: a request made while a render is running takes the
    waiting slot instead of queueing behind it or starting a second FFmpeg beside it, and the
    pass in flight is stopped.  The waiting request starts when that render's thread has
    actually ended, so rapid scrubbing costs one render per range the user stops on, two
    FFmpeg renders never compete, and the window thread never waits for a render that is
    winding down.

    Results carry the *generation* they belong to and are dropped unless it is the current
    one, so an obsolete picture can never land in the viewer.  Dropping a **superseded**
    answer is this controller's decision; refusing an answer for a request the window has
    given up on — an edit, a relink, a replaced document, a mode switch, a range answered
    from the cache — is the window's, because only the window knows which request it is
    waiting for (TASK_21).  :meth:`invalidate` is the half the window asks for in that case:
    the waiting request is refused and the render in flight is stopped through its own token.

    What a dropped render wrote is removed with it, and only that: ``PreviewCache.discard``
    refuses a path this cache did not create, and the newest request's own destination is
    never touched.

    Shutdown is the same pair its owner was given for imports (TASK_22) and exports
    (TASK_22a1): :meth:`request_stop` is one-way and never waits, and :meth:`join` waits on
    the calling thread and answers ``True`` only once the render thread this controller
    started has actually ended, which is also the child half of that answer - the TASK_13
    runner terminates and reaps every FFmpeg child before ``render()`` returns.  A timeout
    answers ``False`` and keeps everything that is still live, so the owner may ask again.
    """

    progress = Signal(int, float)  # generation, 0.0..1.0
    finished = Signal(int, object)  # generation, RenderResult
    failed = Signal(int, str)
    cancelled = Signal(int)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        #: guards which render is live, the one waiting request and the one-way shutdown
        #: flag, so a stop request can never be raced by a submission that starts a thread
        #: anyway, and can never miss a request that was queued a moment earlier
        self._guard = threading.Lock()
        self._thread: RenderThread | None = None
        self._worker: RenderWorker | None = None
        #: the newest request that has not started yet; replaced, never appended to, so
        #: rapid requesting leaves one render and not one per click
        self._waiting: tuple[int, PreviewJob] | None = None
        self._generation = 0
        #: set once by :meth:`request_stop`: nothing further is accepted, no thread starts,
        #: and an answer that would hand something over is no longer wanted
        self._stopping = False

    def __del__(self) -> None:  # pragma: no cover - shutdown guard
        thread = getattr(self, "_thread", None)
        if thread is not None:
            worker = getattr(self, "_worker", None)
            if worker is not None:
                worker.cancel()
            with contextlib.suppress(RuntimeError):
                thread.wait(10_000)

    @property
    def running(self) -> bool:
        with self._guard:
            return self._thread is not None

    @property
    def pending(self) -> bool:
        """True while a request is waiting for the render in flight to end."""
        with self._guard:
            return self._waiting is not None

    @property
    def stopping(self) -> bool:
        """True once this controller has been asked to stop for good (TASK_22a2)."""
        with self._guard:
            return self._stopping

    @property
    def generation(self) -> int:
        """Identifies the request the viewer should accept results for."""
        with self._guard:
            return self._generation

    def start(self, job: PreviewJob) -> int:
        """Render *job*: anything running is stopped, anything waiting is replaced.

        A controller that has been asked to stop refuses the request **before** anything is
        built - no worker, no thread, no signal - and hands back ``0``, which is never a
        request identity (the first accepted request of a controller is ``1``), so it names
        nothing its caller could wait for.  Refusing leaves :attr:`generation` alone: the
        request that is still winding down keeps the identity its one terminal notification
        depends on, which a phantom number here would have taken away from it.
        """
        with self._guard:
            if self._stopping:
                return 0
            self._generation += 1
            generation = self._generation
            if self._thread is not None:
                # superseded: this job takes the waiting slot and the pass in flight is
                # stopped.  Its thread has to end before this one starts, so a second FFmpeg
                # never joins the first, and the window thread does not wait for the render
                # that is being given up on.
                self._waiting = (generation, job)
                self._worker.cancel()  # the token only: no callback, safe under the guard
                return generation
            self._begin(generation, job)
            return generation

    def _begin(self, generation: int, job: PreviewJob) -> None:
        """Start the render.

        Called with :attr:`_guard` held, by :meth:`start` and by :meth:`_start_waiting`, so
        the thread is started in the same critical section that records it: a stop request
        either finds this job and sets its token, or refuses it - never a thread its owner
        does not know about.
        """
        worker = RenderWorker(job.request)
        thread = RenderThread(worker, self)
        # explicit lambdas: PySide loses the argument tuple when a signal object is passed
        # through a generic helper, so each outcome is routed by hand to its own gate
        worker.progress.connect(
            lambda value, gen=generation: self._deliver_progress(gen, value)
        )
        worker.finished.connect(
            lambda result, gen=generation, job=job: self._deliver_finished(gen, job, result)
        )
        worker.failed.connect(
            lambda message, gen=generation: self._deliver_failed(gen, message)
        )
        worker.cancelled.connect(lambda gen=generation: self._deliver_cancelled(gen))
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(self._start_waiting)
        # explicit references, and the thread is parented to this controller: a
        # superseded render's objects must not be collected while its thread is
        # still winding down, or its signals would be lost
        self._thread = thread
        self._worker = worker
        thread.start()

    def _deliver_progress(self, generation: int, value: float) -> None:
        if generation == self._generation and not self._stopping:
            self.progress.emit(generation, value)

    def _deliver_finished(self, generation: int, job: PreviewJob, result: object) -> None:
        if generation != self._generation or self._stopping:
            # superseded, or this controller is going away: this answer will never be taken,
            # so neither should the file it published be left in the cache looking like a
            # preview of this composition
            self._discard_output(job.request, getattr(result, "path", None))
            return
        self.finished.emit(generation, result)

    def _deliver_failed(self, generation: int, message: str) -> None:
        if generation == self._generation and not self._stopping:
            self.failed.emit(generation, message)

    def _deliver_cancelled(self, generation: int) -> None:
        # the one notification the public API promises for a render this controller accepted
        # and then stopped: it lands whether or not the controller has since been asked to
        # shut down, and it lands exactly once, because this is the only place it is emitted
        if generation == self._generation:
            self.cancelled.emit(generation)

    def _discard_output(self, request: RenderRequest, path: object) -> None:
        """Remove the output of a render nobody will take, if this cache owns it."""
        cache = request.cache
        if cache is None or not isinstance(path, Path):
            return
        with self._guard:
            waiting = self._waiting[1] if self._waiting is not None else None
        if waiting is not None and Path(waiting.request.destination) == Path(path):
            return  # the newest request's own output: it is still wanted
        cache.discard(Path(path))

    def _release_output(self, request: RenderRequest) -> None:
        """Remove what a dropped render had **already** written, if this cache owns it.

        The stop reaches a render that may be past publication - publication is the
        exporter's own last step and a stopped render that had already published leaves a
        real file behind - and that file is output this application made inside its own
        cache.  ``PreviewCache.discard`` is the whole ownership rule here: it refuses a path
        this cache did not create, so a caller's destination and a user's export beside the
        cache survive, and a render that had not published yet has nothing to remove.
        """
        cache = request.cache
        if cache is None:
            return
        cache.discard(Path(request.destination))

    def cancel(self) -> None:
        """Ask the running preview to stop (obsolete request, or window closing)."""
        with self._guard:
            worker = self._worker
        if worker is not None:
            worker.cancel()

    def invalidate(self) -> None:
        """Refuse the waiting request and stop the render in flight; nothing more is wanted.

        This is what a caller that has **stopped waiting** asks for, without asking for
        another render: a composition edit, a relink, a replaced document, a viewer mode
        switch, a composition with no usable source, or a range answered from the cache.
        The request that has not started never starts, and the token of the render that has
        is set, so its FFmpeg child ends instead of publishing a picture of a composition
        that no longer exists.  What the window still accepts is the window's own decision:
        this generation is still the current one, so the window refuses that answer by
        identity (TASK_21), and a stopped render publishes nothing in the first place.
        """
        with self._guard:
            self._waiting = None
            worker = self._worker
        if worker is not None:
            worker.cancel()

    def request_stop(self) -> None:
        """Ask this controller to stop for good.  Idempotent, and it never waits.

        From this instant :meth:`start` refuses every request (no job, no worker, no thread
        and no signal), the request in the waiting slot is refused and never starts, and the
        render that is live is asked to stop through the very ``threading.Event``
        :meth:`cancel` uses - the token the exporter already honours before each child,
        inside each wait and again before publication, so setting it terminates FFmpeg
        instead of merely ignoring it, and no outcome is invented here.  Flag, waiting slot
        and token change in one critical section, so a request can never be handed a thread
        after this one was made.

        What the stop drops is also what it releases.  :attr:`generation` is deliberately
        left alone, so the render that is still winding down keeps the identity its one
        ``cancelled`` notification depends on and that notification still arrives, while an
        answer whose job is to **hand something over** - a rendered file, a failure, a
        progress line - is not wanted by a controller that is going away.  The file such a
        render had already published is released at once, here; one it publishes afterwards
        is released when its refused answer would have been delivered.  Only output this
        cache owns is ever released, and never the destination of a request that is still
        wanted, so a preview another owner is holding and playing survives.  The request
        that was waiting has nothing to release: it never started, so it wrote nothing.

        It deliberately does not wait for a render that is still winding down;
        :meth:`join` is how the owner waits, and how it learns whether the wait succeeded.
        """
        with self._guard:
            self._stopping = True
            self._waiting = None  # it never starts, so it never wrote anything
            worker = self._worker
            if worker is not None:
                worker.cancel()
        if worker is not None:
            self._release_output(worker.request)

    def join(self, timeout_ms: int) -> bool:
        """Wait for the preview render to end.  True only when this controller owns nothing.

        Implies :meth:`request_stop`, so a join is always a wait for a controller that is
        shutting down.  The wait is a plain ``QThread.wait`` on the calling thread: no
        ``processEvents`` loop, no Qt object destroyed, and nothing dependent on GUI event
        delivery.

        ``True`` means the render thread this controller started has exited, and that is also
        the child half of the contract: the subprocess runner terminates and reaps every child
        **before** ``render()`` returns (TASK_13/TASK_16), so a thread that has ended owns no
        FFmpeg process, and the controller lets go of both.  ``False`` means *timeout_ms*
        passed with the render still running: the thread, the worker and the child it owns are
        kept exactly as they were, so the owner may ask again - a running ``QThread`` is never
        simply let go of.

        The job's terminal signal is queued like every other signal from that thread: a join
        proves the work stopped, it does not deliver that signal, and nothing it waits for
        depends on the delivery having happened.  A ``timeout_ms`` that is not a non-negative
        ``int`` is refused with ``ValueError`` before anything is asked to stop.
        """
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms < 0:
            message = f"timeout_ms must be a non-negative millisecond count, got {timeout_ms!r}"
            raise ValueError(message)
        self.request_stop()
        with self._guard:
            thread = self._thread
        if thread is None:
            return True  # nothing was owned, or an earlier join already waited for it
        deadline = time.monotonic() + timeout_ms / 1000.0
        while thread.isRunning():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False  # still rendering: thread, worker and its child are kept
            if not thread.wait(max(1, int(remaining * 1000))):
                continue  # re-read the clock and whether the thread is still there
        with self._guard:
            if self._thread is thread:
                self._thread = None
                self._worker = None
        return True

    def stop(self) -> None:
        """Cancel, refuse anything further and wait, so no FFmpeg process outlives the window.

        The call ``MainWindow.closeEvent`` still makes, kept working while its owner is
        rewired (TASK_22b): it is now :meth:`request_stop` followed by :meth:`join`, so it
        also refuses the waiting request and releases the output the render it stopped had
        already written.  Unlike the wait it replaces, a wait that times out keeps the live
        thread and its job rather than letting go of a running ``QThread``.
        """
        self.request_stop()
        self.join(10_000)

    def wait_finished(self, timeout_ms: int = 30_000) -> bool:
        """Wait and deliver queued signals (tests and shutdown only)."""
        deadline = time.monotonic() + timeout_ms / 1000
        while self.running and time.monotonic() < deadline:
            _pump_events()
            time.sleep(0.005)
        for _ in range(5):
            _pump_events()
        return not self.running

    def _start_waiting(self) -> None:
        """The render in flight has ended; the newest waiting request takes its place.

        The request's identity is checked **again here**, before anything is decoded: a
        request that stopped belonging while it sat in the slot — dropped by
        :meth:`invalidate` or by :meth:`request_stop`, or overtaken by a newer one that
        replaced the slot — is never started, so nobody's abandoned range is ever rendered.
        Once the controller is stopping nothing starts at all: whatever is in the slot
        belongs to an owner that has gone away.
        """
        with self._guard:
            self._thread = None
            self._worker = None
            waiting, self._waiting = self._waiting, None
            if waiting is not None and waiting[0] == self._generation and not self._stopping:
                self._begin(*waiting)


# ------------------------------------------------------- still-frame inspection


class StillWorker(QObject):
    """Decodes one composition still per event-loop turn of its own thread.

    ``request`` is cheap: it stores the newest request and wakes the loop, so
    scrubbing never spawns a decoder per click — only the most recent request
    survives. A request superseded *before* its decode started is therefore never
    decoded at all. A decode that is already running owns a cancellation token
    (:attr:`_active`): a newer request, or :meth:`stop`, sets it, so the child is
    terminated and reaped rather than run to completion for a picture nobody is
    waiting for any more. Either way the controller's generation check still decides
    what reaches the screen, and a stopped decode delivers nothing: no picture, and
    no failure for what the user caused themselves.

    Both halves of that — which request is queued, which decode may be cancelled — are
    read and written from two threads, and each side acts in more than one step, so they
    are guarded by one small lock (:attr:`_mailbox`) held only around publishing, taking
    and clearing. There is therefore at most one active request and one latest pending
    request, never a lost one, and a request that is superseded *or cleared* before its
    decode launches still has a token that whoever superseded it can set. The lock is
    never held across a decode or across a signal emission: it protects the mailbox, not
    the decoding.
    """

    finished = Signal(int, object)  # generation, StillFrame
    failed = Signal(int, str)  # generation, message

    def __init__(self) -> None:
        super().__init__()
        #: guards the mailbox and nothing else: the pending slot and the active token
        self._mailbox = threading.Lock()
        self._pending: tuple | None = None
        self._stopping = threading.Event()
        #: token of the decode running on this worker's thread, None when none is;
        #: claimed and released under the mailbox lock, set under it from any thread
        self._active: threading.Event | None = None

    def request(
        self,
        generation: int,
        project,
        asset_paths: dict,
        output_time,
        asset_identities: dict | None = None,
    ) -> None:
        """Queue the newest request (the controller wakes the thread).

        Storing it and superseding the decode that is running are one step, so a take
        cannot clear this request away and cannot launch a decode this call has not
        been told about.
        """
        with self._mailbox:
            self._pending = (generation, project, asset_paths, output_time, asset_identities)
            self._supersede()

    def stop(self) -> None:
        """Refuse queued work and let the thread exit (shutdown)."""
        self._stopping.set()
        with self._mailbox:
            self._pending = None
            self._supersede()

    def invalidate(self) -> None:
        """Refuse the queued request and stop the running one; the thread keeps serving.

        This is what a caller that has **stopped waiting** asks for — no new request, just
        no more interest in the one in flight. Same mailbox, same one step as every other
        change to it: the queued request is dropped and the token of the decode that is
        running is set, so the obsolete child is terminated rather than finishing for a
        picture nobody will show. :meth:`stop` additionally closes the worker down, which
        this is not: the next request is still wanted.
        """
        with self._mailbox:
            self._pending = None
            self._supersede()

    def _supersede(self) -> None:
        """Tell a decode that is already running that it is no longer wanted.

        Called with the mailbox lock held, which is what makes "which decode is
        running" a fact: the take claims its token in the same step in which it clears
        the slot, so either this sees that token or the take sees this request. It
        changes nothing about which request is queued or which generation is current —
        that stays the controller's decision.
        """
        active = self._active
        if active is not None:
            active.set()

    @property
    def pending(self) -> bool:
        return self._pending is not None

    @Slot()
    def process_request(self) -> None:
        """Handle the newest queued request (invoked across threads).

        Reading the slot, clearing it and claiming the token for the decode that
        follows are one step under the mailbox lock: a request published while this is
        running is either taken by it, or lands after it and finds the token to set.
        The lock is released before anything decodes.
        """
        with self._mailbox:
            pending = self._pending
            self._pending = None
            stopping = self._stopping.is_set()
            if pending is None or stopping:
                return
            generation, project, asset_paths, output_time, identities = pending
            token = threading.Event()
            self._active = token
        try:
            frame = extract_composition_still(
                project, asset_paths, output_time, asset_identities=identities,
                cancel=token,
            )
        except StillCancelled:
            # The user's own action stopped this: a newer request, or the worker
            # closing. It is not a decode failure, and there is no picture to
            # hand over — the next request delivers, or nobody is listening.
            LOG.info("still decode stopped before it produced a picture")
            return
        except StillError as exc:
            self.failed.emit(generation, str(exc))
            return
        except Exception as exc:  # pragma: no cover - last-resort guard
            LOG.exception("unexpected still-frame failure")
            self.failed.emit(generation, f"still frame failed: {exc}")
            return
        finally:
            with self._mailbox:
                if self._active is token:
                    self._active = None
        self.finished.emit(generation, frame)


class WorkerThread(QThread):
    """A ``QThread`` that actually runs an event loop (unlike ``RenderThread``).

    ``QThread.start()`` alone does not process queued signals: without ``exec()``
    a moved-in worker would never receive anything, so this is what lets a mailbox
    worker (still-frame decoding) pick up requests.
    """

    def run(self) -> None:  # runs on the worker thread
        self.exec()


class StillController(QObject):
    """Frame-accurate paused inspection: asynchronous, de-duplicated, ordered.

    Each request gets a generation number and only the newest one is delivered, so
    a rapidly scrubbing user gets the frame they stopped on rather than whichever
    decode happened to finish first. That is the newest *decode*, which is not the same
    as the answer a window still wants: a caller can stop waiting without asking for a
    decode at all, and :meth:`invalidate` is the worker half of that. Which request
    identity an answer has to belong to is decided by the window (TASK_20b).

    Shutdown is the same pair its owner was given for imports (TASK_22), exports
    (TASK_22a1) and composition previews (TASK_22a2): :meth:`request_stop` is one-way and
    never waits, and :meth:`join` waits on the calling thread and answers ``True`` only once
    the worker thread has actually exited - which is also the child half of that answer,
    because the runner terminates and reaps every FFmpeg child **before** the decode returns
    (TASK_13/TASK_17). What makes this controller different from those three is that its
    thread is **persistent**: it is started once, outlives every request and parks in
    ``exec()`` between them, so stopping it means closing the mailbox *and* waking that loop,
    and a wait that times out has to keep a thread that is still winding down instead of
    letting go of a running ``QThread``.
    """

    finished = Signal(int, object)
    failed = Signal(int, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thread = WorkerThread(self)
        self._worker = StillWorker()
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.process_request)
        self._worker.finished.connect(self._deliver)
        self._worker.failed.connect(self._deliver)
        self._thread.start()
        self._generation = 0
        self._settled = True  # nothing asked for yet
        #: guards the one-way shutdown flag together with the refusal in :meth:`request`, so
        #: a stop request can never be raced by a request that queues and wakes the thread
        #: anyway, and a stop can never miss a request queued a moment earlier
        self._guard = threading.Lock()
        #: set once by :meth:`request_stop`: nothing further is queued, nothing wakes the
        #: loop, and the persistent thread is asked to exit
        self._stopping = False

    def __del__(self) -> None:  # pragma: no cover - shutdown guard
        worker = getattr(self, "_worker", None)
        if worker is not None:
            worker.stop()
        thread = getattr(self, "_thread", None)
        if thread is not None:
            with contextlib.suppress(RuntimeError):
                thread.quit()
                thread.wait(5_000)

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def stopping(self) -> bool:
        """True once this controller has been asked to stop for good (TASK_22a3)."""
        with self._guard:
            return self._stopping

    @property
    def busy(self) -> bool:
        """True while the newest request has not been delivered yet.

        Delivery lands in the GUI thread through a queued signal, so "the worker
        is no longer holding a request" is not the same as "the picture arrived":
        waiting for the latter is what a caller inspecting a still frame needs.
        """
        return not self._settled

    def request(
        self, project, asset_paths: dict, output_time, asset_identities: dict | None = None
    ) -> int:
        """Ask for the composition still at ``output_time``.

        ``QMetaObject.invokeMethod`` posts the call to the worker's own event loop:
        no thread is spawned per request (and PySide6 exposes no ``QThread.wake``).
        *asset_identities* travels with the request so the decode can refuse a file
        that is no longer the one the project recorded.

        A controller that has been asked to stop refuses the request **before** anything
        is queued: no mailbox entry, no wake-up of the worker's loop, no decode and no
        thread. It hands back ``0``, which is never a request identity (the first accepted
        request of a controller is ``1``), so it names nothing its caller could wait for,
        and it leaves :attr:`generation` alone: the decode that is still winding down keeps
        the identity its answer depends on, which a phantom number here would take away.
        """
        with self._guard:
            if self._stopping:
                return 0
            self._generation += 1
            self._settled = False
            self._worker.request(
                self._generation, project, asset_paths, output_time, asset_identities
            )
            QMetaObject.invokeMethod(
                self._worker, "process_request", Qt.ConnectionType.QueuedConnection
            )
            return self._generation

    def invalidate(self) -> None:
        """Nobody is waiting for what this worker was asked for any more.

        :attr:`generation` counts the decodes that were **asked for**, and a caller can
        stop waiting without asking for one: a playhead answered from its own frame cache,
        a composition with no usable source, a viewer mode switch, a closing window. There
        the newest generation is still the decode that is running, so generation equality
        cannot tell that its answer is stale — the window keeps the identity of the request
        it is waiting for and refuses the answer there (TASK_20b). What belongs here is the
        worker half of the same decision: the mailbox is emptied and a running decode is
        stopped through TASK_20's lock, and :attr:`busy` is cleared again because nothing is
        coming to clear it — a stopped decode answers nothing.
        """
        self._settled = True
        self._worker.invalidate()

    def request_stop(self) -> None:
        """Ask this controller to stop for good.  Idempotent, and it never waits.

        From this instant :meth:`request` refuses every request **before** anything is queued
        (no mailbox entry, no wake-up of the worker's loop, no decode and no thread), what the
        worker had queued is closed, and the decode that is running is asked to stop through
        the very ``threading.Event`` its cancellation token already is - the token
        :func:`extract_composition_still` honours inside the runner (TASK_17), so setting it
        ends the FFmpeg child instead of merely ignoring it, and no outcome is invented here.
        Flag, mailbox and token change in one step, so a request can never slip a queued
        wake-up past this one.

        This worker's thread is **persistent**: it parks in ``exec()`` between requests, so
        emptying the mailbox cannot end it.  ``QThread.quit()`` is the wake-up that makes that
        parked loop leave.  It does not interrupt a decode that is winding down - that one
        comes back through its own cancellation, and the loop exits afterwards - and a stop
        that arrives before the loop ever started is remembered by Qt and ends it when it does
        start, so an owner never waits on a thread it cannot see.

        :attr:`busy` is cleared here because nothing is coming to clear it: a stopped decode
        answers nothing.  What the stop deliberately does **not** do is wait for the thread or
        the decode; :meth:`join` is how the owner waits, and how it learns whether it succeeded.
        """
        with self._guard:
            self._stopping = True
            self._settled = True
            self._worker.stop()  # the mailbox lock: queued entry closed, active token set
        thread = self._thread
        if thread is not None:
            thread.quit()  # idempotent, and it never waits for the loop to leave

    def join(self, timeout_ms: int) -> bool:
        """Wait for the still thread to end.  True only when this controller owns nothing.

        Implies :meth:`request_stop`, so a join is always a wait for a controller that is
        shutting down.  The wait is a plain ``QThread.wait`` on the calling thread: no
        ``processEvents`` loop, no Qt object destroyed, and nothing dependent on GUI event
        delivery.

        ``True`` means the worker thread this controller started has exited, and that is also
        the child half of the contract: the subprocess runner terminates and reaps every child
        **before** the decode returns (TASK_13/TASK_17), so a thread that has ended owns no
        FFmpeg process.  ``False`` means *timeout_ms* passed with a decode still winding down:
        the thread, the worker and the child it owns are kept exactly as they were, so the
        owner may ask again - a running ``QThread`` is never simply let go of.

        The request's answer is queued like every other signal from that thread: a join proves
        the work stopped, it does not deliver that answer, and nothing it waits for depends on
        the delivery having happened.  A ``timeout_ms`` that is not a non-negative ``int`` is
        refused with ``ValueError`` before anything is asked to stop.
        """
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms < 0:
            message = f"timeout_ms must be a non-negative millisecond count, got {timeout_ms!r}"
            raise ValueError(message)
        self.request_stop()
        thread = self._thread
        if thread is None:
            return True  # nothing was ever owned, or an earlier join already waited for it
        deadline = time.monotonic() + timeout_ms / 1000.0
        while thread.isRunning():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False  # still decoding: thread, worker and its child are kept
            if not thread.wait(max(1, int(remaining * 1000))):
                continue  # re-read the clock and whether the thread is still there
        return True

    def _deliver(self, generation: int, payload: object) -> None:
        if generation != self._generation:
            return  # superseded while decoding: not what the user is looking at
        self._settled = True
        if isinstance(payload, str):
            self.failed.emit(generation, payload)
        else:
            self.finished.emit(generation, payload)

    def wait_idle(self, timeout_ms: int = 20_000) -> bool:
        """Wait until the worker has caught up (tests and shutdown only)."""
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            _pump_events()
            if not self.busy:
                for _ in range(3):  # let the queued result signal arrive
                    _pump_events()
                return True
            time.sleep(0.005)
        return not self.busy

    def shutdown(self) -> None:
        """Stop the worker thread; call from ``closeEvent``.

        The call ``MainWindow.closeEvent`` still makes, kept working while its owner is
        rewired (TASK_22b): it is now :meth:`request_stop` followed by :meth:`join`, so it also
        refuses anything later and closes the mailbox through TASK_20's lock.  Unlike the
        bounded wait it replaces, a wait that times out keeps the live thread instead of
        letting go of a running ``QThread``; :meth:`join` is the call that answers whether the
        thread and its child are gone, and this one keeps its old ``None`` for the callers it
        already has.
        """
        self.request_stop()
        self.join(5_000)


@dataclass(frozen=True)
class SourceStepProblem:
    """A source step that produced no picture, and what the index could prove.

    This is a **structured** failure, not a sentence, because the difference
    between the two ways a step runs out is a fact the interface must not merge:

    * :attr:`AnswerStatus.NO_PICTURE` - the stream really has no picture that way.
      The index enumerated up to a limit beyond which nothing can exist (the start
      of its timeline, or past the end this container claims for its content);
    * :attr:`AnswerStatus.UNKNOWN` - the index did not read far enough to know.
      Saying "the stream ends here" from this would be an invention.

    The window words both; the worker only reports which one happened, how far it
    got and what had been read.
    """

    #: NO_PICTURE (proven absence) or UNKNOWN (not read far enough)
    status: AnswerStatus
    #: True when the step was looking later in the stream, False when earlier
    forward: bool
    #: the real picture the step moved from when it met the wall
    from_pts: Fraction
    #: the signed frame count that was asked for
    steps: int
    #: frames actually moved before the wall (0 when the very first step failed)
    moved: int
    #: the span of the stream that had been enumerated when the answer was given
    coverage: tuple[Fraction, Fraction] | None = None
    #: what this container claims about where its content stops (a claim, not a
    #: measurement: it is reported because it is the licence for ``NO_PICTURE``)
    declared_end: Fraction | None = None


class SourceStepWorker(QObject):
    """Finds and decodes one neighbouring *source* picture, off the GUI thread.

    Two things belong here and not in the interface: reading the stream's real
    picture timestamps (a bounded, decoded :class:`FrameIndex` read of one window)
    and decoding the picture. The index is kept per file identity and stream, so a
    run of steps across hundreds of frames costs one probe, and a file replaced on
    disk gets a fresh one instead of timestamps from the old encode.

    A step moves to the neighbouring **actual decoded presentation timestamp** of
    this stream: nothing in this path consults the output frame rate, the clip's
    tempo or the composition's extent, and the picture for the target is decoded
    directly from the source stream (:func:`extract_source_still`), so the bytes
    and the timestamp shown are the same picture's.

    Like the still worker, only the newest request survives: rapid stepping does
    not queue a decode per click, and a request that arrives while a step is
    running sets that step's token, so its index read or decode is terminated and
    reaped instead of finished for a picture nobody is waiting for. The
    controller's generation check still decides what is displayed, and a stopped
    step delivers nothing: no picture, and no failure for the user's own keystroke.
    What the caller accumulates is a signed frame count from the last picture it
    actually showed, and that count travels whole with the request: a step asked of
    another source carries that source's picture and its own count, never the other
    one's.

    The same two pieces of state are shared here — the pending step and the token of
    the step this worker's thread is running — and each side acts in more than one
    step, so the mailbox has the same guard as :class:`StillWorker`'s: one lock
    (:attr:`_mailbox`) held only around publishing, taking and clearing. There is
    therefore at most one active step and one latest pending step, a step superseded
    before its index read launches still has a token that whoever superseded it can
    set, and the two workers stay independent: nothing here is shared with the still
    worker but the shape of the rule. The lock is never held across an index read, a
    decode or a signal emission.
    """

    finished = Signal(int, object)  # generation, StillFrame
    #: generation, either a :class:`SourceStepProblem` (no picture that way) or
    #: already-in-words text (a probe or decode that failed for some other reason)
    failed = Signal(int, object)

    #: how many streams keep a probed window cache (each is a few thousand
    #: timestamps at most; stepping between two sources must not evict either)
    MAX_INDEXES = 4

    def __init__(self) -> None:
        super().__init__()
        #: guards the mailbox and nothing else: the pending slot and the active token
        self._mailbox = threading.Lock()
        self._pending: tuple | None = None
        self._stopping = threading.Event()
        self._indexes: dict[tuple, FrameIndex] = {}
        #: token of the step running on this worker's thread, None when none is;
        #: claimed and released under the mailbox lock, set under it from any thread
        self._active: threading.Event | None = None

    def request(
        self,
        generation: int,
        project,
        asset_paths: dict,
        clip_id: str,
        from_pts,
        steps: int,
        output_time,
        asset_identities: dict | None = None,
    ) -> None:
        """Queue the newest step (the controller wakes the thread).

        ``steps`` is a signed count of *real source frames* to move from
        ``from_pts``: clicks made while a decode is running add up instead of being
        lost or decoded one by one. A step that is already running is told to stop:
        its index read or decode is a child of this request, and this request is now
        the one the user is waiting for.

        Storing the request (whole: its own clip, its own picture and its own frame
        count) and superseding the step that is running are one step, so a take
        cannot clear this request away and cannot launch a step this call has not
        been told about.
        """
        with self._mailbox:
            self._pending = (
                generation,
                project,
                asset_paths,
                clip_id,
                from_pts,
                steps,
                output_time,
                asset_identities,
            )
            self._supersede()

    def stop(self) -> None:
        self._stopping.set()
        with self._mailbox:
            self._pending = None
            self._supersede()

    def invalidate(self) -> None:
        """Refuse the queued step and stop the running one; the thread keeps serving.

        This is what a caller that has **stopped waiting** asks for — no new step, just no
        more interest in the one in flight. Same mailbox, same one step as every other
        change to it: the queued step is dropped and the token of the step that is running
        is set, so the obsolete bounded index read and the obsolete decode are ended rather
        than finished for a picture no caller will show. :meth:`stop` additionally closes the
        worker down, which this is not: the next step is still wanted.
        """
        with self._mailbox:
            self._pending = None
            self._supersede()

    def _supersede(self) -> None:
        """Tell a step that is already running that it is no longer wanted.

        Called with the mailbox lock held, which is what makes "which step is
        running" a fact: the take claims its token in the same step in which it
        clears the slot, so either this sees that token or the take sees this
        request. It changes nothing about which request is queued or which
        generation is current — that stays the controller's decision.
        """
        active = self._active
        if active is not None:
            active.set()

    @property
    def pending(self) -> bool:
        return self._pending is not None

    def _index_for(self, path: Path, stream_index: int) -> FrameIndex:
        """Cached bounded frame index for this exact file and stream.

        The cache outlives the request - that is what makes a run of steps over
        hundreds of frames cost one probe - so a cached index is pointed at the token
        of the request that is asking **now** (:meth:`FrameIndex.set_cancel`): an index
        must never carry a stale token that a later step would then be cancelled by,
        nor a token nobody can set. :attr:`_active` is that token, claimed by
        ``process_request`` under the mailbox lock before it asks anything, so a
        superseding request either finds it or is the one that runs next.
        """
        stat = path.stat()
        key = (str(path), stat.st_size, stat.st_mtime_ns, stream_index)
        index = self._indexes.get(key)
        if index is None:
            index = FrameIndex(path, stream_index)
            if len(self._indexes) >= self.MAX_INDEXES:
                self._indexes.pop(next(iter(self._indexes)))
            self._indexes[key] = index
        index.set_cancel(self._active)
        return index

    @Slot()
    def process_request(self) -> None:
        """Handle the newest queued step (invoked across threads).

        Reading the slot, clearing it and claiming the token for the step that follows
        are one step under the mailbox lock: a request published while this is running
        is either taken by it, or lands after it and finds the token to set. The lock
        is released before the stream is read or the picture decoded, so it protects
        the mailbox and never the walking.
        """
        with self._mailbox:
            pending = self._pending
            self._pending = None
            stopping = self._stopping.is_set()
            if pending is None or stopping:
                return
            (generation, project, asset_paths, clip_id, from_pts, steps,
             output_time, identities) = pending
            token = threading.Event()
            self._active = token
        try:
            clip = next((c for c in project.clips if c.id == clip_id), None)
            if clip is None:
                self.failed.emit(generation, f"clip {clip_id} is no longer in the project")
                return
            path = asset_paths.get(clip.asset_id)
            if path is None:
                self.failed.emit(
                    generation, f"asset {clip.asset_id} has no file recorded; relink it"
                )
                return
            index = self._index_for(Path(path), clip.stream_index)
            target, _moved, problem = self._advance(index, from_pts, steps)
            if target is None:
                # no invented picture and no invented edge: the interface is told
                # which kind of non-answer this is and decides what to claim
                self.failed.emit(generation, problem)
                return
            frame = extract_source_still(
                project,
                asset_paths,
                clip_id,
                target,
                output_time,
                asset_identities=identities,
                cancel=token,
            )
        except StillCancelled:
            # stopped by this worker's own token: no picture, and no failure to put
            # on screen for a step the user superseded or a worker that is closing
            LOG.info("source step stopped before it produced a picture")
            return
        except (StillError, OSError) as exc:
            self.failed.emit(generation, str(exc))
            return
        except Exception as exc:  # pragma: no cover - last-resort guard
            LOG.exception("unexpected source-step failure")
            self.failed.emit(generation, f"source step failed: {exc}")
            return
        finally:
            with self._mailbox:
                if self._active is token:
                    self._active = None
        self.finished.emit(generation, frame)

    @staticmethod
    def _advance(index: FrameIndex, from_pts, steps: int):
        """Move ``steps`` real frames either side of ``from_pts``.

        Returns ``(target, moved, problem)``. Every move asks
        :meth:`FrameIndex.answer_step`, which answers from **decoded pictures** and
        says what it can support: ``FOUND`` is a real neighbour, ``NO_PICTURE`` is
        a proven edge of the stream, and ``UNKNOWN`` is ground the index was not
        allowed to read. The last two are reported apart, because one is "this
        stream has nothing there" and the other is "I have not looked that far";
        the plain :meth:`FrameIndex.step` merges them, and a caller that tells a
        user where their film ends must not.

        ``target`` is None when the walk could not reach the requested count;
        ``problem`` then carries the status, how far the walk did get and what had
        been enumerated.
        """
        if not steps:
            return None, 0, None
        step = 1 if steps > 0 else -1
        current = from_pts
        for moved in range(1, abs(steps) + 1):
            answer = index.answer_step(current, step)
            if answer.status is AnswerStatus.FOUND:
                current = answer.pts
                continue
            return None, moved - 1, SourceStepProblem(
                status=answer.status,
                forward=step > 0,
                from_pts=current,
                steps=steps,
                moved=moved - 1,
                coverage=answer.coverage,
                declared_end=index.declared_end.end,
            )
        return current, abs(steps), None


class SourceStepController(QObject):
    """Source-frame navigation: asynchronous, newest-request-wins, cancellable.

    Every request carries a generation and only the newest one is delivered, so a
    rapidly stepping user gets the frame they stopped on. That is only half of the
    decision, though: the window also has to know **which request it is still
    waiting for**, because a result for a clip or file that is no longer being
    inspected is worthless even when its generation is current. The window keeps
    that identity alongside the generation (``MainWindow._SourceStepRequest``), and
    :meth:`invalidate` is the worker half of a window that has stopped waiting.

    Shutdown is the same pair its owner was given for imports (TASK_22), exports
    (TASK_22a1), composition previews (TASK_22a2) and still frames (TASK_22a3):
    :meth:`request_stop` is one-way and never waits, and :meth:`join` waits on the calling
    thread and answers ``True`` only once the worker thread has actually exited - which is
    also the child half of that answer, because the runner terminates and reaps every FFmpeg
    child **before** the step returns (TASK_13/TASK_17). Like the still controller, and
    unlike the render and preview ones, this thread is **persistent**: it is started once,
    parks in ``exec()`` between steps, so stopping it means closing the mailbox *and* waking
    that loop, and a wait that times out has to keep a thread that is still winding down
    instead of letting go of a running ``QThread``.
    """

    finished = Signal(int, object)
    #: generation, either a :class:`SourceStepProblem` (no picture that way) or
    #: already-in-words text (a probe or decode that failed for another reason)
    failed = Signal(int, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thread = WorkerThread(self)
        self._worker = SourceStepWorker()
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.process_request)
        # the two outcomes stay separate: a picture is a picture, and a
        # no-picture answer carries what it proved (SourceStepProblem)
        self._worker.finished.connect(self._deliver_picture)
        self._worker.failed.connect(self._deliver_problem)
        self._thread.start()
        self._generation = 0
        self._settled = True
        #: guards the one-way shutdown flag together with the refusal in :meth:`request`, so
        #: a stop request can never be raced by a request that queues and wakes the loop
        #: anyway, and a stop can never miss a step queued a moment earlier
        self._guard = threading.Lock()
        #: set once by :meth:`request_stop`: nothing further is queued, nothing wakes the
        #: loop, and the persistent thread is asked to exit
        self._stopping = False

    def __del__(self) -> None:  # pragma: no cover - shutdown guard
        worker = getattr(self, "_worker", None)
        if worker is not None:
            worker.stop()
        thread = getattr(self, "_thread", None)
        if thread is not None:
            with contextlib.suppress(RuntimeError):
                thread.quit()
                thread.wait(5_000)

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def stopping(self) -> bool:
        """True once this controller has been asked to stop for good (TASK_22a4)."""
        with self._guard:
            return self._stopping

    @property
    def busy(self) -> bool:
        """True until the newest request's picture has actually arrived."""
        return not self._settled

    def request(
        self,
        project,
        asset_paths: dict,
        clip_id: str,
        from_pts,
        steps: int,
        output_time,
        asset_identities: dict | None = None,
    ) -> int:
        """Ask for the source picture *steps* frames from ``from_pts``.

        ``QMetaObject.invokeMethod`` posts the call to the worker's own event loop: no thread
        is spawned per request (and PySide6 exposes no ``QThread.wake``).  *asset_identities*
        travels with the request so the step can refuse a file that is no longer the one the
        project recorded.

        A controller that has been asked to stop refuses the request **before** anything is
        queued: no mailbox entry, no wake-up of the worker's loop, no index read, no decode
        and no thread.  It hands back ``0``, which is never a request identity (the first
        accepted request of a controller is ``1``), so it names nothing its caller could wait
        for, and it leaves :attr:`generation` and :attr:`busy` alone: the step that is still
        winding down keeps the identity its answer depends on, which a phantom number here
        would take away from it.
        """
        with self._guard:
            if self._stopping:
                return 0
            self._generation += 1
            self._settled = False
            self._worker.request(
                self._generation, project, asset_paths, clip_id, from_pts, steps,
                output_time, asset_identities,
            )
            QMetaObject.invokeMethod(
                self._worker, "process_request", Qt.ConnectionType.QueuedConnection
            )
            return self._generation

    def invalidate(self) -> None:
        """Nobody is waiting for the step this worker was asked for any more.

        :attr:`generation` counts the steps that were **asked for**, and a caller can stop
        waiting without asking for one: a composition edit, a relink, a replaced document, a
        viewer mode switch, another source or stream selected, a closing window. There the
        newest generation is still the step that is running, so generation equality cannot
        tell that its answer is stale — the window keeps the identity of the request it is
        waiting for and refuses the answer there. What belongs here is the worker half of the
        same decision: the mailbox is emptied and a running step is stopped through
        TASK_20c's lock, and :attr:`busy` is cleared again because nothing is coming to clear
        it — a stopped step answers nothing. Without this the abandoned step still pays for
        its index read and its decode, and holds the one worker thread while doing it.
        """
        self._settled = True
        self._worker.invalidate()

    def request_stop(self) -> None:
        """Ask this controller to stop for good.  Idempotent, and it never waits.

        From this instant :meth:`request` refuses every request **before** anything is queued
        (no mailbox entry, no wake-up of the worker's loop, no index read, no decode and no
        thread), what the worker had queued as the newest step intent is discarded, and the
        step that is running is asked to stop through the very ``threading.Event`` its
        cancellation token already is - the token :class:`FrameIndex` and
        :func:`extract_source_still` honour inside the runner (TASK_17/TASK_20c), so setting it
        ends their children instead of merely ignoring them, and no outcome is invented here.
        Flag, mailbox and token change in one step, so a request can never slip a queued
        wake-up past this one.

        This worker's thread is **persistent**: it parks in ``exec()`` between steps, so
        emptying the mailbox cannot end it.  ``QThread.quit()`` is the wake-up that makes that
        parked loop leave.  It does not interrupt a step that is winding down - that one comes
        back through its own cancellation, and the loop exits afterwards - and a stop that
        arrives before the loop ever started is remembered by Qt and ends it when it does
        start, so an owner never waits on a thread it cannot see.

        :attr:`busy` is cleared here because nothing is coming to clear it: a stopped step
        answers nothing.  What the stop deliberately does **not** do is wait for the thread or
        the step; :meth:`join` is how the owner waits, and how it learns whether it succeeded.
        """
        with self._guard:
            self._stopping = True
            self._settled = True
            self._worker.stop()  # the mailbox lock: queued intent closed, active token set
        thread = self._thread
        if thread is not None:
            thread.quit()  # idempotent, and it never waits for the loop to leave

    def join(self, timeout_ms: int) -> bool:
        """Wait for the source-step thread to end.  True only when this controller owns nothing.

        Implies :meth:`request_stop`, so a join is always a wait for a controller that is
        shutting down.  The wait is a plain ``QThread.wait`` on the calling thread: no
        ``processEvents`` loop, no Qt object destroyed, and nothing dependent on GUI event
        delivery.

        ``True`` means the worker thread this controller started has exited, and that is also
        the child half of the contract: the subprocess runner terminates and reaps every child
        **before** the index read or the decode returns (TASK_13/TASK_17), so a thread that has
        ended owns no FFmpeg process.  ``False`` means *timeout_ms* passed with a step still
        winding down: the thread, the worker and the child it owns are kept exactly as they
        were, so the owner may ask again - a running ``QThread`` is never simply let go of.

        The request's answer is queued like every other signal from that thread: a join proves
        the work stopped, it does not deliver that answer, and nothing it waits for depends on
        the delivery having happened.  A ``timeout_ms`` that is not a non-negative ``int`` is
        refused with ``ValueError`` before anything is asked to stop.
        """
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms < 0:
            message = f"timeout_ms must be a non-negative millisecond count, got {timeout_ms!r}"
            raise ValueError(message)
        self.request_stop()
        thread = self._thread
        if thread is None:
            return True  # nothing was ever owned, or an earlier join already waited for it
        deadline = time.monotonic() + timeout_ms / 1000.0
        while thread.isRunning():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False  # still stepping: thread, worker and its child are kept
            if not thread.wait(max(1, int(remaining * 1000))):
                continue  # re-read the clock and whether the thread is still there
        return True

    def _deliver_picture(self, generation: int, frame: object) -> None:
        if generation != self._generation:
            return  # superseded while decoding: not what the user is looking at now
        self._settled = True
        self.finished.emit(generation, frame)

    def _deliver_problem(self, generation: int, problem: object) -> None:
        if generation != self._generation:
            return  # superseded: the user has since asked for somewhere else
        self._settled = True
        self.failed.emit(generation, problem)

    def shutdown(self) -> None:
        """Stop the worker thread; call from ``closeEvent``.

        The call ``MainWindow.closeEvent`` still makes, kept working while its owner is
        rewired (TASK_22b): it is now :meth:`request_stop` followed by :meth:`join`, so it also
        refuses anything later and closes the mailbox through TASK_20c's lock.  Unlike the
        bounded wait it replaces, a wait that times out keeps the live thread instead of letting
        go of a running ``QThread``; :meth:`join` is the call that answers whether the thread
        and its children are gone, and this one keeps its old ``None`` for the callers it
        already has.
        """
        self.request_stop()
        self.join(5_000)

    def wait_idle(self, timeout_ms: int = 20_000) -> bool:
        """Wait until the newest step's result has been delivered.

        Tests and shutdown only: the GUI never blocks on a decode. Waiting for
        *delivery* rather than for the worker to be idle is the point — the result
        crosses threads as a queued signal and has to reach the window's own slot.
        """
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            _pump_events()
            if not self.busy:
                for _ in range(3):  # let the queued result signal arrive
                    _pump_events()
                return True
            time.sleep(0.005)
        return not self.busy


def describe_result(result: RenderResult) -> str:
    chunks = f" in {result.chunks} chunks" if result.chunks > 1 else ""
    duration = float(result.duration)
    return f"Exported {result.path.name} ({duration:.2f}s output{chunks})"


def format_fraction(value: Fraction) -> str:
    return f"{float(value):.3f}s"
