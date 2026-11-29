"""The selected-stream preview is extracted off the window thread (TASK_19).

Pressing "Play selected stream (FFmpeg preview)" used to take the window out of the
editor for the length of the pass: ``SourceViewer._make_stream_preview`` called
``extract_stream_window`` **on the GUI thread**, sized to the whole stream when its end
is known, so nothing else — a source switch, whole-file playback, New, a close, this
window repainting — was noticed until the file had been written and put into the
player. The button now submits a **request**. The source identity, the stream, the
interval and this request's own generation are captured on the GUI thread and handed to
a worker, which makes the same ``media.extractor`` call on its own thread and puts the
answer on a queued signal. The worker touches no widget and never decides what its own
answer means: **attaching** is the viewer's decision on its own thread, because that is
where the asset, the stream and the recorded file identity can be compared with what is
actually on screen (the same division TASK_18b set for a relink probe).

What travels to the worker is one snapshot (:class:`StreamPreviewJob`), and at most one
extraction runs per viewer: a request arriving while another is running replaces the
*waiting* slot and stops the pass in flight, so a user clicking through streams starts
one FFmpeg rather than one per click, and only the newest request can be answered. A
stopped pass answers :class:`~video_editor.media.extractor.StreamPreviewCancelled`,
which is its own outcome and never the "FFmpeg could not extract this stream" report —
stopping the request says nothing about the stream.

File ownership follows the request. Each extraction owns the output path
``extract_stream_window`` claimed for it; that file is removed when its answer arrives
too late to be used, and the viewer releases the player from the preview it is showing
(stops it, clears its source) before that file goes. The file a viewer is currently
showing is never the one removed.

Shutdown is the controller's own answer, not an event-loop trick (TASK_22a6).
:meth:`StreamPreviewController.request_stop` is one-way and never waits: from that
instant a submission is refused before anything is queued or started, the waiting slot
is cleared, and the pass in flight is asked to stop through the very token it already
carries. :meth:`StreamPreviewController.join` implies that request, waits with a plain
``QThread.wait`` — no ``processEvents`` loop, no Qt object destroyed — and answers
``True`` only once that thread has exited, which is also the child half of the contract
because the TASK_13 runner terminates and reaps before the extraction returns. What makes
this worker different from the rest of that family is that its answer **is a file**, so
the stop also has to say what happens to it: a pass that honours its token already
removes its own output itself, and a pass that answers anyway has its answer refused and
its own output released — decided on the extraction thread, before that thread ends, so
that a ``True`` join leaves no owned file behind even if the GUI loop never turns again.
A preview that was handed over before the stop belongs to its owner by then and is never
touched by any of this.

"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QObject, Qt, QThread, Signal

from ..fs.identity import Identity
from ..media.extractor import (
    StreamPreview,
    StreamPreviewCancelled,
    extract_stream_window,
    release_preview,
)

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class StreamPreviewJob:
    """Everything about one preview request, captured before it is submitted.

    Immutable, and the only thing the extraction thread sees. ``path``,
    ``stream_index``, ``kind``, ``start``, ``duration`` and ``token`` are what the
    extraction itself uses; ``generation``, ``asset_id`` and ``identity`` travel with
    the same record so the viewer can tell, when the answer comes back, whether it
    still belongs to the source on screen and to the bytes that were recorded for it.
    """

    #: this request's place in the sequence of requests the viewer has made
    generation: int
    asset_id: str
    path: Path
    #: the size/mtime identity ``check_asset`` records for this asset, so a preview
    #: cut from bytes that have since been replaced is not played as if it were ours
    identity: Identity | None
    stream_index: int
    #: ``"video"``/``"audio"``, as ``media.extractor`` addresses streams
    kind: str
    start: Fraction
    duration: Fraction
    #: this request's own cancellation token, which the viewer also holds: a source
    #: switch, whole-file playback, stop, New/Open or a close sets it, and the
    #: extraction child is ended rather than run to its deadline
    token: threading.Event


class StreamPreviewWorker(QObject):
    """Extracts one stream window, on its own thread, and emits what it got."""

    finished = Signal(int, object)  # generation, StreamPreview
    failed = Signal(int)  # generation: FFmpeg answered "no preview"
    cancelled = Signal(int)  # generation: nobody is waiting for this answer

    def __init__(self, job: StreamPreviewJob) -> None:
        super().__init__()
        self._job = job

    def cancel(self) -> None:
        """Safe from any thread: the token is the extraction's own cancellation."""
        self._job.token.set()

    def run(self) -> None:  # runs on the extraction thread
        """Cut the snapshot's window; needs no event loop, widget or GUI callback."""
        job = self._job
        if job.token.is_set():
            self.cancelled.emit(job.generation)
            return
        try:
            result = extract_stream_window(
                job.path,
                job.stream_index,
                kind=job.kind,
                start=job.start,
                duration=job.duration,
                cancel=job.token,
            )
        except StreamPreviewCancelled:
            # its own outcome: "stopped asking" is not "this stream cannot be
            # previewed", and only the second one is worth saying about the file
            LOG.info(
                "preview of %s stream %s was stopped before it answered",
                job.kind,
                job.stream_index,
            )
            self.cancelled.emit(job.generation)
            return
        except Exception:  # pragma: no cover - last-resort guard
            LOG.exception("unexpected stream preview failure")
            self.failed.emit(job.generation)
            return
        if result is None:
            # ordinary failure: the reason is already in the extractor's own warning
            self.failed.emit(job.generation)
            return
        # what the answer *means* — is it still the source on screen, is the file it
        # came from still the recorded one — is the viewer's question on its own thread
        self.finished.emit(job.generation, result)


class StreamPreviewThread(QThread):
    """``QThread`` running one extraction directly in ``run`` — no event loop needed."""

    def __init__(self, worker: StreamPreviewWorker, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._worker = worker  # keep referenced: the C++ thread uses it

    def run(self) -> None:  # runs on the extraction thread
        self._worker.run()


class StreamPreviewController(QObject):
    """One preview extraction at a time per viewer, with only the newest request kept.

    A request made while one is running does not queue behind it and does not start a
    second FFmpeg beside it: it takes the waiting slot, and the pass in flight is
    stopped. When that pass's thread has actually ended, the waiting request starts.
    Every outcome carries the generation it belongs to, because discarding an obsolete
    answer is the viewer's decision and it needs to know which request this was.

    An owner that is going away uses the same shutdown pair the other media workers were
    given (TASK_22 to TASK_22a5): :meth:`request_stop`, which is one-way and never waits,
    and :meth:`join`, which says whether the extraction thread, the ``ffmpeg`` child
    inside it and the output that pass claimed are really gone.
    """

    finished = Signal(int, object)
    failed = Signal(int)
    cancelled = Signal(int)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        #: guards which extraction is live, the one waiting request and the one-way
        #: shutdown flag, so a stop can never be raced by a submission that starts a
        #: thread anyway: the thread is started inside the same critical section that
        #: records it
        self._guard = threading.Lock()
        self._thread: StreamPreviewThread | None = None
        self._worker: StreamPreviewWorker | None = None
        #: the newest request that has not started yet; replaced, never appended to,
        #: so rapid clicking leaves one extraction and not one per click
        self._waiting: StreamPreviewJob | None = None
        #: set once by :meth:`request_stop`: nothing further is accepted and no thread starts
        self._stopping = False

    def __del__(self) -> None:  # pragma: no cover - interpreter teardown guard
        """Never destroy a running QThread (Qt aborts the process otherwise)."""
        thread = getattr(self, "_thread", None)
        if thread is None:
            return
        worker = getattr(self, "_worker", None)
        if worker is not None:
            worker.cancel()
        with contextlib.suppress(RuntimeError):
            thread.wait(10_000)
        self._thread = None
        self._worker = None

    @property
    def running(self) -> bool:
        with self._guard:
            return self._thread is not None

    @property
    def stopping(self) -> bool:
        """True once this controller has been asked to stop for good (TASK_22a6)."""
        with self._guard:
            return self._stopping

    def start(self, job: StreamPreviewJob) -> bool:
        """Ask for one extraction; the newest request is the one that runs.

        ``False`` is a refusal, and nothing was built to be refused: a controller that
        has been asked to stop rejects the request **before** anything is queued or
        started — no worker, no thread and no signal (TASK_22a6).
        """
        with self._guard:
            if self._stopping:
                return False
            if self._thread is not None:
                # superseded: the waiting slot is replaced, and the pass in flight is
                # stopped. Its thread still has to end before the next one starts, so two
                # FFmpeg passes for one viewer never compete — and the answer it brings is
                # already obsolete, which is the viewer's to notice and clean up.
                self._waiting = job
                worker = self._worker
                if worker is not None:
                    worker.cancel()
                return True
            self._begin(job)
            return True

    def _begin(self, job: StreamPreviewJob) -> None:
        """Start the pass for *job* and record it as the live one.  Call with the guard held."""
        worker = StreamPreviewWorker(job)
        thread = StreamPreviewThread(worker, self)
        thread.setObjectName("stream-preview")
        # Only the success is decided here rather than relayed. A failure and a cancellation
        # hand over nothing, so the plain relay is still right for them; a success names a
        # file, and whether that file may still be handed to anyone has to be settled on the
        # extraction thread, before that thread is allowed to end — not left to a GUI event
        # that a shutting-down owner may never deliver (see ``_hand_over``).
        worker.finished.connect(self._hand_over, Qt.ConnectionType.DirectConnection)
        worker.failed.connect(self.failed)
        worker.cancelled.connect(self.cancelled)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(self._start_waiting)
        # explicit references, parented to this controller: a superseded request's
        # objects must not be collected while its thread is still winding down
        self._thread = thread
        self._worker = worker
        thread.start()

    def _hand_over(self, generation: int, result: object) -> None:
        """The extraction thread's answer, decided before that thread may end.

        While this controller is open that is the ordinary handover: the answer is passed on
        exactly as the plain relay did, and the file it names becomes the viewer's to keep or
        to release (TASK_19). Once the controller has been asked to stop, no answer is wanted
        any more — and a file must not be handed to an owner that is winding down, because a
        preview nobody is going to release is a leaked file. So the answer is refused and what
        **that request** owns is released through the extractor's own
        :func:`~video_editor.media.extractor.release_preview`: the output this request claimed
        and, when this request made the directory holding it and that directory is empty
        again, the directory too (TASK_19e). Nothing else is ever in its reach: each request
        claims its own exclusively-created name, so the answer refused here is never a preview
        a player is showing, and ``release_preview`` refuses a directory it did not make.

        What this job then says is ``cancelled`` — the one terminal notification the public
        API already gives a request its owner stopped, and never a verdict on the stream —
        so an accepted request is announced at most once, on this thread or that one.
        """
        with self._guard:
            stopping = self._stopping
        if not stopping:
            self.finished.emit(generation, result)
            return
        if isinstance(result, StreamPreview):
            release_preview(result)
        LOG.info(
            "preview answer for request %s arrived after its owner stopped; its own output "
            "was released",
            generation,
        )
        self.cancelled.emit(generation)

    def cancel(self) -> None:
        """Stop the extraction in flight, if there is one.

        This is the user's "stop asking for that preview": the controller stays open for the
        next one. An owner that is going away wants :meth:`request_stop` and :meth:`join`.
        """
        with self._guard:
            worker = self._worker
        if worker is not None:
            worker.cancel()

    def cancel_all(self) -> None:
        """Drop the waiting request too: nobody wants any answer of this viewer's.

        A source switch, whole-file playback, stop, New/Open or a close calls this, so
        a request that has not started never starts for a source that has been left. Like
        :meth:`cancel`, this withdraws requests rather than shutting the controller: the
        next request is still accepted. Only :meth:`request_stop` is one-way.
        """
        with self._guard:
            self._waiting = None
            worker = self._worker
        if worker is not None:
            worker.cancel()

    def _start_waiting(self) -> None:
        """The pass in flight has ended; the newest waiting request takes its place."""
        with self._guard:
            self._thread = None
            self._worker = None
            waiting, self._waiting = self._waiting, None
            if waiting is not None and not self._stopping:
                self._begin(waiting)

    def request_stop(self) -> None:
        """Ask this controller to stop for good. Idempotent, and it never waits.

        From this instant :meth:`start` refuses every request before anything is queued or
        started, the request waiting its turn is dropped — it had not begun, so it owns
        nothing and owes no notification — and the pass in flight is asked to stop through
        the very ``threading.Event`` its cancellation already is. That token is the one
        :func:`~video_editor.media.extractor.extract_stream_window` hands to the TASK_13
        runner, which checks it before launching a child and again while waiting, so setting
        it ends the ``ffmpeg`` child and, on the way out, that pass's own output and directory
        (TASK_17c/TASK_19e); a pass that answers anyway is refused and released by
        :meth:`_hand_over`. No outcome kind is invented here: a stopped pass keeps answering
        :class:`~video_editor.media.extractor.StreamPreviewCancelled`, its own outcome.

        It deliberately does not wait for a pass that is still winding down — :meth:`join` is
        how an owner waits, and how it learns whether the wait succeeded.
        """
        with self._guard:
            self._stopping = True
            self._waiting = None
            worker = self._worker
        if worker is not None:
            worker.cancel()

    def join(self, timeout_ms: int) -> bool:
        """Wait for the extraction thread. True only when this controller owns nothing.

        Implies :meth:`request_stop`, so a join is always a wait for a controller that is
        shutting down. The wait is a plain ``QThread.wait`` on the calling thread: no
        ``processEvents`` loop, no Qt object destroyed, nothing dependent on GUI event
        delivery.

        ``True`` means the extraction thread this controller started has exited, and that is
        also the child half of the contract: the runner terminates and reaps every child
        **before** the extraction call returns (TASK_13/TASK_17c), and any output that pass
        made has either been handed over or released by :meth:`_hand_over` before the thread
        ended — so a thread that has gone owns no ``ffmpeg`` process and no preview file.
        Only then does this controller let go of thread and worker. ``False`` means
        *timeout_ms* passed with a pass still running: the thread, the worker, the child it
        owns and the output it may yet produce are kept exactly as they were, so the owner
        may ask again — a running ``QThread`` is never simply let go of. A controller that was
        never given a request owns nothing and joins immediately.

        A queued answer is not delivered by joining: ``join`` proves the work stopped, and an
        owner that wants the answer still needs its event loop. A ``timeout_ms`` that is not a
        non-negative ``int`` is refused with ``ValueError`` before anything is asked to stop.
        """
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms < 0:
            message = f"timeout_ms must be a non-negative millisecond count, got {timeout_ms!r}"
            raise ValueError(message)
        self.request_stop()
        with self._guard:
            thread = self._thread
        if thread is None:
            return True  # nothing was ever owned, or an earlier join already waited for it
        deadline = time.monotonic() + timeout_ms / 1000.0
        while thread.isRunning():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False  # still extracting: thread, worker, child and file are kept
            if not thread.wait(max(1, int(remaining * 1000))):
                continue  # re-read the clock and whether the thread is still there
        with self._guard:
            if self._thread is thread:
                self._thread = None
                self._worker = None
        return True

    def wait_finished(self, timeout_ms: int = 5_000) -> bool:
        """Wait for the extraction thread and let its queued signals land.

        Window shutdown and test drivers only — the application's own path never waits
        for an extraction. The caller has stopped the pass first (``cancel``/``cancel_all``,
        or a source switch), so an ``ffmpeg`` child is terminated rather than waited out, and
        no thread outlives the window. Unlike :meth:`join`, this pumps the event loop, leaves
        the controller open and its answer says nothing about what is still owned.
        """
        with self._guard:
            thread = self._thread
        if thread is None:
            return True
        app = QCoreApplication.instance()
        deadline = time.monotonic() + timeout_ms / 1000
        while thread.isRunning() and time.monotonic() < deadline:
            if app is not None:
                app.processEvents()
            time.sleep(0.005)
        finished = not thread.isRunning()
        if finished:
            for _ in range(5):  # let queued result signals reach their slots
                if app is not None:
                    app.processEvents()
        return finished
