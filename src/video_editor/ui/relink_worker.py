"""Relink probing happens off the window thread (TASK_18b).

Choosing a replacement file means reading it: ``ffprobe`` on a real film takes
long enough that doing it on the GUI thread freezes the window for the whole
probe, and nothing that happens in the meantime — New, Open, closing the window
— can be noticed until the answer has already been applied. So the request is
handed to a worker: it probes and validates the candidate into the same
:class:`~video_editor.media.relink.RelinkPlan` the synchronous path built, and
puts the answer on a queued signal. It never touches a widget and never decides
what its own answer means: **applying** is the window's decision on its own
thread, because that is where the session, the document and the recorded file
identity can be checked against each other (see ``ui/main_window.py``).

What travels to the worker is a snapshot (:class:`RelinkJob`) captured at the
moment the user chose the file: the asset record, the source records and clips
the plan is validated against, the replacement path, and this request's own
cancellation token. The worker reads that snapshot and nothing else, which is
what lets it run while the user keeps editing.

Cancellation is an ordinary ``threading.Event``, the same shape as the render and
decoration workers: setting it ends the ``ffprobe`` child, and
:class:`~video_editor.media.relink.RelinkCancelled` is the worker's own outcome —
never a refusal that reads as a judgement about the file. The thread belongs to
one request, so a window that never relinks gains no thread at all.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QObject, QThread, Signal

from ..core.model import Clip, StreamSource
from ..media.assets import Asset
from ..media.relink import (
    RelinkCancelled,
    RelinkError,
    RelinkPlan,
    probe_replacement,
    relink_asset,
)

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class RelinkJob:
    """Everything the probe needs, captured on the GUI thread before submitting.

    Immutable by construction, and deliberately the *only* thing the worker sees:
    it holds the asset being re-pointed, the source records and clips the plan is
    validated against, and the chosen path, all exactly as they were when the
    user chose the file. Whether that snapshot is still the project on screen is
    the window's question to answer when the plan comes back.
    """

    request_id: int
    asset: Asset
    new_path: Path
    sources: tuple[StreamSource, ...]
    clips: tuple[Clip, ...]
    #: this request's own cancellation token, which the window also holds: New,
    #: Open and closing the window set it, and ``media.ffprobe`` ends its child
    #: when it is set
    token: threading.Event


class RelinkWorker(QObject):
    """Probes and validates one replacement, on its own thread, and emits."""

    finished = Signal(int, object)  # request id, RelinkPlan
    refused = Signal(int, str)  # request id, why this file cannot serve these clips
    cancelled = Signal(int)  # request id: nobody is waiting for this answer

    def __init__(self, job: RelinkJob) -> None:
        super().__init__()
        self._job = job

    def cancel(self) -> None:
        """Safe from any thread: the token is the probe's own cancellation."""
        self._job.token.set()

    def run(self) -> None:  # runs on the probe thread
        """Probe and validate the snapshot; needs no event loop and no callback."""
        job = self._job
        if job.token.is_set():
            self.cancelled.emit(job.request_id)
            return
        try:
            candidate = probe_replacement(job.new_path, cancel=job.token)
            plan: RelinkPlan = relink_asset(
                job.asset,
                job.new_path,
                job.sources,
                job.clips,
                replacement=candidate,
            )
        except RelinkCancelled:
            # its own outcome: "stopped asking" is not "this file is unreadable",
            # and only the second one is a reason to warn anybody about the file
            LOG.info("relink probe for %s was stopped before it answered", job.new_path.name)
            self.cancelled.emit(job.request_id)
            return
        except RelinkError as exc:
            self.refused.emit(job.request_id, str(exc))
            return
        except Exception as exc:  # pragma: no cover - last-resort guard
            LOG.exception("unexpected relink probe failure")
            self.refused.emit(job.request_id, f"relink probe failed: {exc}")
            return
        # what the answer *means* is the window's question: it compares the plan
        # against the session, document and file identity captured at submission,
        # and drops it if any of them has moved. The worker only reports what it did.
        self.finished.emit(job.request_id, plan)


class RelinkProbeThread(QThread):
    """``QThread`` running one probe directly in ``run`` — no event loop needed."""

    def __init__(self, worker: RelinkWorker, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._worker = worker  # keep referenced: the C++ thread uses it

    def run(self) -> None:  # runs on the probe thread
        self._worker.run()


class RelinkController(QObject):
    """Starts one relink probe at a time per window, and cancels it on request."""

    finished = Signal(int, object)
    refused = Signal(int, str)
    cancelled = Signal(int)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thread: RelinkProbeThread | None = None
        self._worker: RelinkWorker | None = None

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

    def start(self, job: RelinkJob) -> bool:
        """Begin one probe; False when this window already has one in flight."""
        if self.running:
            return False
        worker = RelinkWorker(job)
        thread = RelinkProbeThread(worker, self)
        thread.setObjectName("relink-probe")
        worker.finished.connect(self.finished)
        worker.refused.connect(self.refused)
        worker.cancelled.connect(self.cancelled)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(self._cleared)
        self._thread = thread
        self._worker = worker
        thread.start()
        return True

    def cancel(self) -> None:
        """Stop the probe in flight, if there is one (New, Open, close)."""
        if self._worker is not None:
            self._worker.cancel()

    def wait_finished(self, timeout_ms: int = 10_000) -> bool:
        """Wait for the probe thread and let its queued signals land.

        Window shutdown and test drivers only — the application's own path never
        waits for a probe. The token is set first, so an ``ffprobe`` child is
        terminated rather than waited out, and no thread outlives the window.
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

    def _cleared(self) -> None:
        self._thread = None
        self._worker = None
