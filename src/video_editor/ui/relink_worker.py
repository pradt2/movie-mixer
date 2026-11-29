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

An owner that is going away therefore does not need an event loop to find out whether this
controller still owns anything. ``request_stop()`` is idempotent, never waits and is one-way:
from that instant ``start`` refuses every request before anything is queued or started, and the
live probe is stopped through that same token — which the subprocess runner honours **before**
launching a child, so a request stopped before it read the file launches none.
``join(timeout_ms)`` implies that request and then plain-waits the thread it started, answering
``True`` only once that thread has exited — by which point the runner has terminated and reaped
the child — and ``False`` after its timeout with the thread, worker and child kept for the next
question (TASK_22a5).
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
    """Starts one relink probe at a time per window, and cancels it on request.

    An owner that is going away also has the shutdown pair every other worker was given in
    TASK_22a1 to TASK_22a4: :meth:`request_stop` refuses further work and stops what is live
    without waiting, and :meth:`join` answers whether this controller owns nothing any more.
    """

    finished = Signal(int, object)
    refused = Signal(int, str)
    cancelled = Signal(int)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        #: guards which probe is live and the one-way shutdown flag, so a stop request can
        #: never be raced by a submission that starts a thread anyway: the thread is started
        #: inside the same critical section that records it
        self._guard = threading.Lock()
        self._thread: RelinkProbeThread | None = None
        self._worker: RelinkWorker | None = None
        #: set once by :meth:`request_stop`: nothing further is accepted, no thread starts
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
        """True once this controller has been asked to stop for good (TASK_22a5)."""
        with self._guard:
            return self._stopping

    def start(self, job: RelinkJob) -> bool:
        """Begin one probe.  False while another is live, or once this one has stopped.

        A controller that has been asked to stop refuses the request **before** anything is
        built: no worker, no thread and no signal.  There is nothing to queue behind the
        request that is live — a second choice made while one is being read was refused out
        loud before this task too — so refusing here closes the only pending intent there is.
        """
        with self._guard:
            if self._stopping or self._thread is not None:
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
        """Stop the probe in flight, if there is one (New, Open, close).

        This is the user-facing "stop asking for that file": the controller stays open for the
        next choice.  An owner that is going away wants :meth:`request_stop` and :meth:`join`.
        """
        with self._guard:
            worker = self._worker
        if worker is not None:
            worker.cancel()

    def request_stop(self) -> None:
        """Ask this controller to stop for good.  Idempotent, and it never waits.

        From this instant :meth:`start` refuses every request before anything is queued or
        started, and the live probe — if there is one — is asked to stop through the very
        ``threading.Event`` :meth:`cancel` already uses.  That token is the one
        :func:`video_editor.media.ffprobe.probe_file` hands to the subprocess runner, which
        checks it before launching a child and again while waiting, so setting it ends the
        ``ffprobe`` child instead of merely ignoring it, and :class:`RelinkCancelled` is the
        worker's own existing outcome: no outcome kind is invented here, and a probe that was
        stopped publishes nothing — it has no document to publish to.

        There is no waiting list to complete on the calling thread, because this controller
        never accepted a second request while one was live: the one live request's single
        terminal notification is the one its own worker emits.

        It deliberately does not wait for a probe that is still winding down; :meth:`join` is
        how the owner waits, and how it learns whether the wait succeeded.
        """
        with self._guard:
            self._stopping = True
            worker = self._worker
        if worker is not None:
            worker.cancel()

    def join(self, timeout_ms: int) -> bool:
        """Wait for the probe thread to end.  True only when this controller owns nothing.

        Implies :meth:`request_stop`, so a join is always a wait for a controller that is
        shutting down.  The wait is a plain ``QThread.wait`` on the calling thread: no
        ``processEvents`` loop, no Qt object destroyed, and nothing dependent on GUI event
        delivery.

        ``True`` means the probe thread this controller started has exited, and that is also
        the child half of the contract: :func:`video_editor.media.process.run_process`
        terminates and reaps every child **before** the probe call returns (TASK_14), so a
        thread that has ended owns no ``ffprobe`` process, and only then does this controller
        let go of thread and worker.  ``False`` means *timeout_ms* passed with a probe still
        running: the thread, the worker and the child it owns are kept exactly as they were, so
        the owner may ask again — a running ``QThread`` is never simply let go of.  A controller
        that was never given a request owns nothing and joins immediately.

        The request's answer is queued like every other signal from that thread: a join proves
        the work stopped, it does not deliver that answer, and nothing it waits for depends on
        the delivery having happened.  A ``timeout_ms`` that is not a non-negative ``int`` is
        refused with ``ValueError`` before anything is asked to stop.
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
                return False  # still probing: thread, worker and its child are kept
            if not thread.wait(max(1, int(remaining * 1000))):
                continue  # re-read the clock and whether the thread is still there
        with self._guard:
            if self._thread is thread:
                self._thread = None
                self._worker = None
        return True

    def wait_finished(self, timeout_ms: int = 10_000) -> bool:
        """Wait for the probe thread and let its queued signals land.

        Window shutdown and test drivers only — the application's own path never
        waits for a probe.  A caller that has already asked the live probe to stop (what
        ``MainWindow`` does before calling this) sees its ``ffprobe`` child terminated
        rather than waited out, and no thread outlives the window.  What this is **not**
        is a shutdown join: it pumps the event loop because its callers want the
        completion delivered, and its answer says nothing about what this controller
        still owns; :meth:`join` is that.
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
        with self._guard:
            self._thread = None
            self._worker = None
