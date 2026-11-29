"""Background import jobs: probe files off the UI thread, bounded and cancellable.

Pure threads (no Qt). The UI bridges callbacks to the main thread with Qt queued
signals, so results from worker threads never race on shared state. Media files
are read-only; nothing is copied.

The bounds, stated because a caller has to plan around them (TASK_14):

``MAX_WORKERS`` = **2** probe threads per controller.
    Probing is what an ``ffprobe`` child costs, and two keeps the bin responsive
    while putting a hard ceiling on how many processes a dropped folder of files
    can start at once.

``MAX_PENDING`` = **64** jobs may wait their turn.
    A controller therefore holds at most ``capacity`` = 2 + 64 = **66** live jobs
    at any instant. A submission beyond that is **refused by name** in
    :attr:`ImportSubmission.refused` - never queued silently, never dropped - and
    the owner releases or reports those paths itself, because no job and therefore
    no completion ever exists for them.

The pool is stoppable (TASK_22)
-------------------------------
:meth:`ImportController.request_stop` is the owner's one-way shutdown request: it is
idempotent, it never waits, from that instant every submission is **refused by name**
and every live job - running *or* queued - is asked to stop.
:meth:`ImportController.join` then waits (on the calling thread, with no GUI event
delivery involved) and answers ``True`` only once every worker thread this controller
started has exited and no job is live; a timeout answers ``False`` and keeps the live
worker and its job exactly as they were, so the owner may ask again. Workers exit their
loop instead of staying parked, so a joined controller owns no thread.
:meth:`ImportController.wait` still drains **jobs** only - it is the ordinary
"cancel these imports" wait and leaves the pool available for the next submission.

An idle pool retires its workers (TASK_22c-fix2)
------------------------------------------------
A worker that finds the queue empty for :data:`WORKER_IDLE_EXIT_SECONDS` exits and
removes itself from the threads this controller owns, so a controller that is **not**
importing owns no thread at all.  A thread parked forever is still a thread its owner
cannot release, and two of them are what ``scripts/long_project_check.py`` counts
against its thread budget long after that check finished importing.  The next
submission starts the pool again on demand, so the rule costs at most one ``Thread``
creation per idle gap - far below the ``ffprobe`` child each job starts - and the pool
stays bounded by ``max_workers``, which bounds *live* workers rather than a one-time
spawn.  Retirement cannot drop accepted work: a worker leaves only an empty queue,
re-checked under the same guard that hands jobs out, and :meth:`join` simply finds a
retired worker already gone.

Cancellation is per job and reaches the process
-----------------------------------------------
Each job owns a :class:`threading.Event`, passed to ``probe_file`` and from there
into :func:`video_editor.media.process.run_process` (the TASK_13 runner), which
checks it before launching and while waiting, then terminates and reaps the child.
A request arriving before a queued job reaches a worker takes it out of the queue,
so no probe is started for it at all; a request arriving during a probe ends that
probe and publishes nothing.

One job, one outcome
--------------------
The registry holds exactly the jobs that have not finished. :meth:`_finish` removes
the registry entry and claims the job's completion in one critical section, so
exactly one caller per job emits it - success, failure or cancelled - and the
worker loop catches every fault of a job so a broken job can never strand the ones
behind it. A probe result is published only when it is complete *and* error-free:
a cancelled or truncated probe leaves the job failed with ``asset=None``, never a
partially probed asset.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from .assets import Asset
from .ffprobe import CANCELLED_MESSAGE, ProbeResult, probe_file

log = logging.getLogger(__name__)

#: Probe threads per controller.  See the module docstring.
MAX_WORKERS = 2
#: Jobs allowed to wait for a worker.  See the module docstring.
MAX_PENDING = 64
#: Seconds an idle worker stays parked on an empty queue before it retires.  Two
#: seconds is long enough to cover one burst of submissions - the bin hands over a
#: whole batch in one :meth:`ImportController.import_paths` call, so the gap between
#: two jobs of a burst is one probe - and short enough that a controller nobody is
#: using stops owning threads inside the seconds-scale window a resource measurement
#: takes.  See the module docstring.
WORKER_IDLE_EXIT_SECONDS = 2.0


class ImportState(Enum):
    """Where one job is between submission and its single completion."""

    QUEUED = "queued"
    RUNNING = "running"
    FINISHED = "finished"


@dataclass
class ImportJob:
    """One requested probe.  Every field is read or written under the controller's guard."""

    id: str
    path: Path
    state: ImportState = ImportState.QUEUED
    #: the cancellation token this job hands to the subprocess runner
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    #: the error of the terminal outcome, if any (a diagnostic for the owner)
    error: str | None = None
    #: set by the one caller entitled to emit this job's completion
    settled: bool = False


@dataclass(frozen=True)
class ImportSubmission:
    """What one :meth:`ImportController.import_paths` call took on, and what it refused.

    A refused path is not a job: nothing was queued for it, no completion will ever
    arrive for it, and the owner is told about it here, by path, at the moment of
    submission.
    """

    accepted: tuple[ImportJob, ...] = ()
    refused: tuple[Path, ...] = ()


class ImportController:
    """Probes files on a bounded pool of worker threads, each job cancellable.

    Callbacks (``on_started`` then exactly one ``on_finished``) always run on a
    worker thread, never on the thread that submitted the job.
    """

    def __init__(
        self,
        on_started: Callable[[ImportJob], None],
        on_finished: Callable[[ImportJob, Asset | None, str | None], None],
        *,
        max_workers: int = MAX_WORKERS,
        max_pending: int = MAX_PENDING,
    ) -> None:
        if not isinstance(max_workers, int) or isinstance(max_workers, bool) or max_workers < 1:
            raise ValueError(f"max_workers must be a positive thread count, got {max_workers!r}")
        if not isinstance(max_pending, int) or isinstance(max_pending, bool) or max_pending < 0:
            raise ValueError(f"max_pending must be a non-negative job count, got {max_pending!r}")
        self._on_started = on_started
        self._on_finished = on_finished
        self._max_workers = max_workers
        self._max_pending = max_pending
        # One guard for the registry, the pending queue and the worker hand-off:
        # "is this job still queued?" and "is this job still in the queue?" can
        # then never disagree, which is what makes queued cancellation exact.
        self._guard = threading.Condition(threading.Lock())
        self._jobs: dict[str, ImportJob] = {}  # every live (queued or running) job
        self._pending: deque[str] = deque()  # job ids waiting for a worker
        self._workers: list[threading.Thread] = []
        #: worker threads this controller has started, so a replacement after an
        #: idle retirement is still recognisably a new thread (see _start_workers_locked)
        self._spawned = 0
        #: set once by request_stop(): no work is accepted and no worker is started
        self._stopping = False

    # ------------------------------------------------------------- properties
    @property
    def max_workers(self) -> int:
        return self._max_workers

    @property
    def max_pending(self) -> int:
        """Jobs that may wait for a worker before the next submission is refused."""
        return self._max_pending

    @property
    def capacity(self) -> int:
        """Live jobs this controller accepts at once: running plus waiting."""
        return self._max_workers + self._max_pending

    # -------------------------------------------------------------- submitting
    def import_paths(self, paths: Sequence[Path]) -> ImportSubmission:
        """Queue *paths* for probing, refusing any that do not fit the budget.

        Returns the accepted jobs in order plus the refused paths by name; a
        refusal starts nothing and emits nothing.  A controller that has been
        asked to stop refuses **all** of them, whatever the budget, and starts no
        worker to handle them.
        """
        accepted: list[ImportJob] = []
        refused: list[Path] = []
        with self._guard:
            if self._stopping:
                return ImportSubmission((), tuple(paths))
            self._start_workers_locked()
            for path in paths:
                if len(self._jobs) >= self.capacity:
                    refused.append(path)
                    continue
                job = ImportJob(id=uuid.uuid4().hex, path=path)
                self._jobs[job.id] = job
                self._pending.append(job.id)
                accepted.append(job)
            if accepted:
                self._guard.notify_all()
        return ImportSubmission(tuple(accepted), tuple(refused))

    # ------------------------------------------------------------ cancelling
    def cancel(self, job_id: str) -> bool:
        """Ask one job to stop.  True when it had not already finished.

        A job still waiting is taken out of the queue and completed here, so no
        probe is ever started for it and its place in the budget is released at
        once.  A job already probing keeps its registry entry until its worker
        answers: the shared Event reaches the ``ffprobe`` child itself.
        """
        with self._guard:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            job.cancel_event.set()
            queued = job.state is ImportState.QUEUED
            if queued:
                with contextlib.suppress(ValueError):  # defensive: not in the queue
                    self._pending.remove(job_id)
        if queued:
            self._finish(job, None, CANCELLED_MESSAGE)
        return True

    def cancel_all(self) -> None:
        """Ask every live job to stop: queued ones are dropped, running ones killed.

        The pool keeps running: this is the user's "cancel these imports", and the
        same controller may be given more work afterwards.  An owner that is going
        away wants :meth:`request_stop` and :meth:`join` instead.
        """
        with self._guard:
            ids = list(self._jobs)
        for job_id in ids:
            self.cancel(job_id)

    # --------------------------------------------------------------- shutdown
    def request_stop(self) -> None:
        """Ask this controller to stop for good.  Idempotent, and it never waits.

        From this instant the controller accepts nothing - every later
        :meth:`import_paths` answer is a refusal by name, and no worker is started
        to handle it - and every live job is asked to stop: a running job's own
        cancellation token reaches its process, a queued job is taken out of the
        queue and completed here as cancelled, exactly as :meth:`cancel` does.

        It deliberately does not wait for a worker that is still inside a probe;
        :meth:`join` is how the owner waits, and how it learns whether the wait
        succeeded.
        """
        with self._guard:
            self._stopping = True
            ids = list(self._jobs)
            # setting every token inside the guard closes the window in which a
            # queued job could be handed to a worker after the request
            for job_id in ids:
                self._jobs[job_id].cancel_event.set()
            self._guard.notify_all()  # wake the parked workers so they can exit
        for job_id in ids:
            # outside the guard: a queued job's completion is emitted here, and a
            # completion is free to call back in
            self.cancel(job_id)

    def join(self, timeout_ms: int) -> bool:
        """Wait for the pool to stop.  True only when this controller owns nothing.

        Implies :meth:`request_stop`, so a join is always a wait for a controller
        that is shutting down.  Waits on the calling thread with plain thread joins
        - no Qt event delivery is needed, and nothing is destroyed.

        ``True`` means every worker thread this controller started has exited and
        no job is live, so every accepted job has already reached its one terminal
        state and the probe children it was running have been terminated and reaped
        by the runner.  A worker that retired while the queue was idle
        (:data:`WORKER_IDLE_EXIT_SECONDS`) has already exited and left the owned
        list, so a retirement never makes a join answer ``False``.  ``False`` means
        *timeout_ms* passed with something still live, which is kept exactly as it
        was so the owner may join again.
        """
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms < 0:
            message = f"timeout_ms must be a non-negative millisecond count, got {timeout_ms!r}"
            raise ValueError(message)
        self.request_stop()
        deadline = time.monotonic() + timeout_ms / 1000.0
        with self._guard:
            workers = list(self._workers)
        for worker in workers:
            if worker is threading.current_thread():
                return False  # a worker cannot reap itself
            remaining = deadline - time.monotonic()
            worker.join(timeout=remaining if remaining > 0 else 0)
            if worker.is_alive():
                return False  # still inside a job: its child is still there too
        with self._guard:
            if self._jobs:
                return False  # a job is live with no worker to finish it: not stopped
            self._workers.clear()  # nothing owned any more; a repeat join says True
            return True

    # ------------------------------------------------------------- observing
    def pending_count(self) -> int:
        """Jobs that have not reached their completion yet (queued plus running)."""
        with self._guard:
            return len(self._jobs)

    def wait(self, timeout: float | None = None) -> bool:
        """Block until no job is live.  True when drained, False if *timeout* passed.

        Drains **jobs**, not threads: the pool stays available so this controller can
        be given more work - an idle worker may have retired in the meantime, and the
        next submission starts it again.  An owner that is going away wants
        :meth:`request_stop` and :meth:`join`, which also stop the threads.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._guard:
            while self._jobs:
                if deadline is None:
                    self._guard.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._guard.wait(remaining)
            return True

    # ---------------------------------------------------------------- workers
    def _start_workers_locked(self) -> None:
        """Start the pool on the first accepted job, never on construction.

        This is also how a retired pool comes back: an idle worker drops itself out
        of :attr:`_workers` (:meth:`_next_job`), so the bound here counts **live**
        workers and the next submission replaces only what is missing.  A spawn
        counter names the threads, because a replacement can appear while another
        worker of the same pool is still running.

        Never called once the controller is stopping: :meth:`import_paths` refuses
        that work instead, so a stopped controller cannot grow a pool behind its
        owner's back.
        """
        while len(self._workers) < self._max_workers:
            self._spawned += 1
            worker = threading.Thread(
                target=self._worker_loop,
                name=f"import-worker-{self._spawned}",
                daemon=True,
            )
            self._workers.append(worker)
            worker.start()

    def _worker_loop(self) -> None:
        while True:
            job, keep_working = self._next_job()
            if not keep_working:
                # the pool is stopping, or this worker retired with an empty queue
                return
            if job is None:
                continue  # a job that finished while it waited: nothing to run
            try:
                self._run_job(job)
            except BaseException:  # a worker fault must never end the pool
                log.exception("import job %s could not be completed", job.id)

    def _next_job(self) -> tuple[ImportJob | None, bool]:
        """Take the next job, park until there is one, or end this worker.

        Answers ``(job, True)`` for a job to run and ``(None, True)`` when the job it
        was handed had already been completed by someone else, and ``(None, False)``
        when this worker must end: either the controller is stopping, or the queue has
        stayed empty for :data:`WORKER_IDLE_EXIT_SECONDS` and this worker has removed
        itself from :attr:`_workers`, so an idle controller owns no thread and the
        next submission starts the pool again.

        Marking it running here, under the guard, is what makes cancellation
        unambiguous: before this instant ``cancel`` can remove the job from the
        queue, after it only the worker can finish the job.  A stopping controller
        takes nothing more, whatever is still queued - those jobs were already
        asked to stop, and :meth:`request_stop` completes the queued ones itself,
        so no accepted job is left without its one completion.  A retiring worker
        leaves only an **empty** queue, re-checked here in the same critical section,
        so retirement can never strand a job the public API promised to complete.
        """
        with self._guard:
            while not self._pending and not self._stopping:
                if not self._guard.wait(WORKER_IDLE_EXIT_SECONDS) and not self._pending:
                    # the whole idle bound passed with nothing to do.  The second
                    # `_pending` test is not redundant: a submission can take the
                    # guard between this wait timing out and this line, and a queued
                    # job must never be left behind by the worker that gave up on it.
                    with contextlib.suppress(ValueError):  # defensive: not in the list
                        self._workers.remove(threading.current_thread())
                    return None, False
            if self._stopping:
                return None, False
            job_id = self._pending.popleft()
            job = self._jobs.get(job_id)
            if job is None or job.settled:
                return None, True
            job.state = ImportState.RUNNING
            return job, True

    def _run_job(self, job: ImportJob) -> None:
        """Runs one job start to finish and always completes it exactly once."""
        try:
            self._on_started(job)
            asset, error = self._probe_for_asset(job)
        except BaseException as exc:  # a broken job is a failed job, not a dead worker
            log.exception("import job %s failed", job.id)
            asset, error = None, f"Import failed: {type(exc).__name__}: {exc}"
        self._finish(job, asset, error)

    def _probe_for_asset(self, job: ImportJob) -> tuple[Asset | None, str | None]:
        """Probe, and build the asset only from a complete, error-free answer."""
        if job.cancel_event.is_set():
            return None, CANCELLED_MESSAGE
        if not job.path.is_file():
            return None, "File not found"
        result: ProbeResult = probe_file(job.path, cancel=job.cancel_event)
        if job.cancel_event.is_set():
            # honour a request that arrived while the probe ran: nothing that probe
            # produced, complete or not, is published
            return None, CANCELLED_MESSAGE
        if result.metadata is None or result.error is not None:
            return None, result.error or "Probe returned no metadata"
        try:
            stat = job.path.stat()
        except OSError as exc:
            return None, f"File vanished during import: {exc}"
        return (
            Asset(
                id=Asset.new_id(),
                path=job.path,
                size_bytes=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
                metadata=result.metadata,
            ),
            None,
        )

    def _finish(self, job: ImportJob, asset: Asset | None, error: str | None) -> bool:
        """Close one job: out of the registry, and at most one completion.

        Returns True for exactly one caller per job - whoever flips ``settled`` in
        the same critical section that removes the registry entry.  Everyone else
        (a second cancel, a worker racing it) gets False and emits nothing.
        """
        with self._guard:
            if job.settled:
                return False
            job.settled = True
            job.state = ImportState.FINISHED
            job.error = error
            self._jobs.pop(job.id, None)
            self._guard.notify_all()  # wake wait(), and workers checking the queue
        # outside the guard: a completion callback is free to call back in
        self._on_finished(job, asset, error)
        return True
