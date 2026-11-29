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

"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QObject, QThread, Signal

from ..fs.identity import Identity
from ..media.extractor import StreamPreviewCancelled, extract_stream_window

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
    """

    finished = Signal(int, object)
    failed = Signal(int)
    cancelled = Signal(int)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thread: StreamPreviewThread | None = None
        self._worker: StreamPreviewWorker | None = None
        #: the newest request that has not started yet; replaced, never appended to,
        #: so rapid clicking leaves one extraction and not one per click
        self._waiting: StreamPreviewJob | None = None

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
        return self._thread is not None

    def start(self, job: StreamPreviewJob) -> None:
        """Ask for one extraction; the newest request is the one that runs."""
        if self._thread is not None:
            # superseded: the waiting slot is replaced, and the pass in flight is
            # stopped. Its thread still has to end before the next one starts, so two
            # FFmpeg passes for one viewer never compete — and the answer it brings is
            # already obsolete, which is the viewer's to notice and clean up.
            self._waiting = job
            self.cancel()
            return
        self._begin(job)

    def _begin(self, job: StreamPreviewJob) -> None:
        worker = StreamPreviewWorker(job)
        thread = StreamPreviewThread(worker, self)
        thread.setObjectName("stream-preview")
        worker.finished.connect(self.finished)
        worker.failed.connect(self.failed)
        worker.cancelled.connect(self.cancelled)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(self._start_waiting)
        # explicit references, parented to this controller: a superseded request's
        # objects must not be collected while its thread is still winding down
        self._thread = thread
        self._worker = worker
        thread.start()

    def cancel(self) -> None:
        """Stop the extraction in flight, if there is one."""
        if self._worker is not None:
            self._worker.cancel()

    def cancel_all(self) -> None:
        """Drop the waiting request too: nobody wants any answer of this viewer's.

        A source switch, whole-file playback, stop, New/Open or a close calls this, so
        a request that has not started never starts for a source that has been left.
        """
        self._waiting = None
        self.cancel()

    def _start_waiting(self) -> None:
        """The pass in flight has ended; the newest waiting request takes its place."""
        self._thread = None
        self._worker = None
        waiting, self._waiting = self._waiting, None
        if waiting is not None:
            self._begin(waiting)

    def wait_finished(self, timeout_ms: int = 5_000) -> bool:
        """Wait for the extraction thread and let its queued signals land.

        Window shutdown and test drivers only — the application's own path never waits
        for an extraction. The token is set first, so an ``ffmpeg`` child is terminated
        rather than waited out, and no thread outlives the window.
        """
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
