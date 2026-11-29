"""TASK_22: ``ImportController`` has a stop/join contract that answers the truth.

Until now the controller could only answer "is every *job* finished?" (`wait()`);
the two probe threads it started stayed parked for the life of the process, so no
owner could shut it down.  What this file pins instead is the owner's shutdown
contract:

* ``request_stop()`` returns **without waiting** for a worker that is still inside
  a probe, asks every live job (running *and* queued) to stop, and turns every
  later submission into a refusal **by name**;
* ``join(timeout_ms)`` answers ``False`` while the controller still owns anything
  live, keeps those objects alive, and answers ``True`` only once every worker
  thread it started has really exited and every accepted job has reached its
  terminal state;
* an accepted job is completed **exactly once**, running or queued, and a refused
  path is never completed at all - stopping must not silently drop a job whose
  completion the public API promises;
* a worker that finds the queue empty for ``importer.WORKER_IDLE_EXIT_SECONDS``
  **exits and leaves the owned list**, so a controller that is not importing owns no
  worker thread, and the next submission still imports - the pool restarts on demand
  and stays bounded by ``max_workers``.  Those two parked ``import-worker-*`` threads
  are exactly what ``scripts/long_project_check.py`` counts against its thread budget.

Liveness is measured, never inferred from elapsed time.  Threads come from
``threading.enumerate()`` and are identified as *the ones that were not there when
this test started* (other test files in the same run legitimately leave parked
import workers behind - that is exactly what this task closes), and a real child
is probed with ``os.kill(pid, 0)`` using the pid the child reports for itself, the
same reap check ``tests/test_import_jobs.py`` uses.

The gates are the test's own.  ``BarrierProbe`` holds a worker inside the fake
probe until the test opens the gate and records the instant the job's cancellation
token was set: that is what a child that has been asked to stop and has not
answered yet looks like from the controller's side, and a join must not pretend
the worker is gone.  The real-child test closes the other half - the actual
TASK_13 runner stops and reaps two children that ignore ``SIGTERM``, and its
``DEFAULT_TERMINATE_GRACE`` = 2.0 s (measured 2.008-2.020 s end-to-end in
``tests/test_import_jobs.py``) is what makes a 100 ms join deterministically
``False`` and a 30 s join deterministically ``True``.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from test_import_jobs import (
    FakeProbe,
    Harness,
    assert_reaped,
    child_body,
    child_probe,
    files,
    read_reported_pid,
)
from video_editor.media import importer as importer_module
from video_editor.media.ffprobe import CANCELLED_MESSAGE, ProbeResult
from video_editor.media.importer import ImportState

#: the worker threads a controller starts (``importer._start_workers_locked``)
POOL_THREAD_PREFIX = "import-worker-"
#: the runner's pipe-drain threads, which no test may leave behind
RUNNER_THREAD_PREFIX = "process-runner-"

#: how long a blocked worker is allowed to make a shutdown call wait: `request_stop`
#: never waits at all and a short join waits *its own timeout*, so this is far above
#: any scheduling noise and 100x below the real 2.0 s grace of the child fixture
NONBLOCKING_BOUND_SECONDS = 0.5

#: how long this file waits to *observe* an idle worker disappear.  It is a bound on
#: the observation, not the rule: the assertion is on the thread list, and 10x
#: ``importer.WORKER_IDLE_EXIT_SECONDS`` means a miss is a real failure rather than
#: a scheduling accident.  Before the retirement rule existed this wait expired.
IDLE_EXIT_WAIT_SECONDS = 20.0

#: slack on the *lower* bound that retirement is not per-job churn: the worker starts
#: its idle wait as soon as its job's completion is emitted, while this test starts
#: measuring once it has seen that completion, so the measured latency is a few
#: milliseconds short of the module's bound at best
IDLE_EXIT_LATENCY_TOLERANCE_SECONDS = 0.5


def _pool_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith(POOL_THREAD_PREFIX)]


class PoolThreads:
    """The pool threads that appeared *during* one test.

    A test in another file may leave parked `import-worker-*` threads behind, so
    "no owned thread remains" has to name the threads this controller started, not
    every thread with that name in the process.
    """

    def __init__(self) -> None:
        self._before = set(_pool_threads())

    def started(self) -> list[threading.Thread]:
        return [thread for thread in _pool_threads() if thread not in self._before]

    def alive(self) -> list[threading.Thread]:
        return [thread for thread in self.started() if thread.is_alive()]


@pytest.fixture()
def pool() -> PoolThreads:
    return PoolThreads()


@pytest.fixture(autouse=True)
def _no_runner_thread_outlives_the_test():
    """Same guarantee ``tests/test_import_jobs.py`` holds: no drain thread survives."""
    yield
    left = sorted(
        t.name for t in threading.enumerate() if t.name.startswith(RUNNER_THREAD_PREFIX)
    )
    assert left == [], "a subprocess drain thread outlived the import job that started it"


class BarrierProbe:
    """A fake probe held at a gate only the test can open.

    It hands back the cancelled answer the real adapter gives once the token is
    set, but it keeps holding until the gate opens, recording that the token *was*
    set meanwhile.  That is the state a join must not misreport: the request has
    reached the running job and the worker is still inside it.
    """

    def __init__(self) -> None:
        self.gate = threading.Event()
        #: released once per call that is parked at the gate
        self.entered = threading.Semaphore(0)
        #: set by a parked call the moment its job's token is set
        self.token_seen = threading.Event()
        self.calls: list[tuple[Path, threading.Event | None]] = []
        self._live = 0
        self._lock = threading.Lock()

    @property
    def live(self) -> int:
        with self._lock:
            return self._live

    def paths(self) -> list[Path]:
        with self._lock:
            return [path for path, _ in self.calls]

    def wait_inside(self, count: int, within: float = 20.0) -> None:
        """Block until *count* calls are parked at the gate."""
        for _ in range(count):
            assert self.entered.acquire(timeout=within), "the worker never reached the gate"

    def __call__(self, path, ffprobe_path: str = "ffprobe", *, cancel=None) -> ProbeResult:
        target = Path(path)
        with self._lock:
            self.calls.append((target, cancel))
            self._live += 1
        try:
            self.entered.release()
            deadline = time.monotonic() + 60
            while not self.gate.is_set():
                if cancel is not None and cancel.is_set():
                    self.token_seen.set()  # the stop request arrived...
                assert time.monotonic() < deadline, "the test never opened its gate"
                time.sleep(0.005)
            # ... and this is the answer the runner reports for a stopped child
            return ProbeResult(path=target, metadata=None, error=CANCELLED_MESSAGE)
        finally:
            with self._lock:
                self._live -= 1


def assert_alive(pid: int, why: str) -> None:
    """The child is still a live process: a join that said False may not have taken it."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        pytest.fail(f"pid {pid} was already gone, {why}")


# ---------------------------------------------------------------- acceptance 1
def test_request_stop_never_waits_and_a_short_join_reports_false(
    tmp_path, monkeypatch, pool: PoolThreads
):
    """A blocked worker: stop answers at once, ``join`` says False, nothing is lost.

    One worker, three accepted jobs and a gate nobody opens yet: one job is really
    inside the fake probe and two are queued.  ``request_stop()`` must return while
    that worker is still parked (measured, not assumed), the running job's own token
    must be set and seen by the call running on the worker, the queued jobs must be
    completed once as cancelled without ever probing, and ``join(200 ms)`` must
    report ``False`` while still owning the blocked worker.
    """
    probe = BarrierProbe()
    monkeypatch.setattr(importer_module, "probe_file", probe)
    harness = Harness(max_workers=1, max_pending=4)
    controller = harness.controller
    paths = files(tmp_path, 3, "blocked")
    submission = controller.import_paths(paths)
    assert len(submission.accepted) == 3
    running, *queued = submission.accepted

    probe.wait_inside(1)
    assert running.state is ImportState.RUNNING
    started = pool.started()
    assert len(started) == 1, f"the pool started {len(started)} threads for max_workers=1"

    requested = time.monotonic()
    controller.request_stop()
    answered = time.monotonic() - requested
    assert answered < NONBLOCKING_BOUND_SECONDS, (
        f"request_stop() waited {answered:.3f} s for a worker still inside a probe"
    )

    # active cancellation reached the running job, and the worker thread itself saw it
    assert running.cancel_event.is_set(), "the running job was not asked to stop"
    assert probe.token_seen.wait(5), "the running probe never saw its cancellation token set"
    assert [event for _, event in probe.calls] == [running.cancel_event], (
        "the running probe was handed some other cancellation token"
    )

    # pending jobs were cancelled too: each completes once, here, and never probes
    for job in queued:
        assert job.cancel_event.is_set(), "a queued job was not asked to stop"
        assert job.state is ImportState.FINISHED
        entries = harness.completions_for(job.id)
        assert len(entries) == 1, f"a cancelled queued job emitted {len(entries)} completions"
        assert entries[0] == (None, CANCELLED_MESSAGE)
    assert probe.paths() == [running.path], "a cancelled queued job started a probe"
    assert controller.pending_count() == 1, "the stopped controller lost track of live jobs"

    # the join cannot claim what is still running: False, and it still owns the worker
    joined = time.monotonic()
    assert controller.join(timeout_ms=200) is False, "join said True with a worker inside a job"
    waited = time.monotonic() - joined
    assert NONBLOCKING_BOUND_SECONDS > waited >= 0.15, (
        f"join(200 ms) waited {waited:.3f} s instead of its own timeout"
    )
    assert probe.live == 1, "the blocked probe is no longer inside a worker of this controller"
    assert running.state is ImportState.RUNNING
    assert len(pool.alive()) == 1, "a False join did not retain the controller's live worker"

    # release, so this test cannot leak its worker into the next one
    probe.gate.set()
    assert controller.join(timeout_ms=15_000) is True, "the pool never joined after its gate opened"
    assert pool.alive() == []


def test_a_stopped_controller_refuses_new_work_and_starts_no_thread(
    tmp_path, monkeypatch, pool: PoolThreads
):
    """After ``request_stop()`` every submission is a refusal by name, forever.

    Two workers, ``max_pending=0`` and a gate: both jobs are really running when the
    stop is asked.  A later submission must be refused **by path** (so the owner is
    told, exactly as an over-budget refusal is), must start no probe, emit no
    completion and start no thread - and must stay refused after the pool joined.
    """
    probe = BarrierProbe()
    monkeypatch.setattr(importer_module, "probe_file", probe)
    harness = Harness(max_workers=2, max_pending=0)
    controller = harness.controller
    running = controller.import_paths(files(tmp_path, 2, "busy"))
    assert len(running.accepted) == 2
    probe.wait_inside(2)
    assert len(pool.started()) == 2

    controller.request_stop()
    late = files(tmp_path, 3, "after-stop")
    refused = controller.import_paths(late)
    assert refused.accepted == (), "a stopped controller took on new jobs"
    assert list(refused.refused) == late, "the refusal did not name every path back"
    assert controller.pending_count() == 2, "a refused submission entered the job registry"
    assert sorted(probe.paths()) == sorted(job.path for job in running.accepted), (
        "a refused path was probed"
    )
    assert harness.completion_count() == 0, "a refused path emitted a completion"
    assert len(pool.started()) == 2, "a stopped controller started another worker"

    probe.gate.set()
    assert controller.join(timeout_ms=15_000) is True
    assert pool.started() == [], "the joined pool kept a live thread"
    again = controller.import_paths(late[:1])
    assert again.accepted == () and list(again.refused) == late[:1], (
        "a joined controller accepted work again"
    )
    assert pool.started() == [], "a joined controller started a worker for refused work"


# ---------------------------------------------------------------- acceptance 2
def test_join_after_the_barrier_is_true_and_each_accepted_job_answered_once(
    tmp_path, monkeypatch, pool: PoolThreads
):
    """Release the barrier: one join says True, and it is safe to ask again.

    Six accepted jobs on two workers: two running, four queued.  ``request_stop()``
    is asked twice - it must be idempotent - the barrier is opened, and then
    ``join`` must say True with **no thread of this controller left alive**.  Every
    accepted job, running or queued, has exactly one completion, all cancelled, and
    the four queued ones never reached a probe at all.
    """
    probe = BarrierProbe()
    monkeypatch.setattr(importer_module, "probe_file", probe)
    harness = Harness(max_workers=2, max_pending=4)
    controller = harness.controller
    submission = controller.import_paths(files(tmp_path, 6, "release"))
    assert len(submission.accepted) == 6
    probe.wait_inside(2)
    started = pool.started()
    assert len(started) == 2

    controller.request_stop()
    controller.request_stop()  # idempotent: a second request changes nothing
    for job in submission.accepted:
        assert job.cancel_event.is_set(), f"job {job.path.name} was not asked to stop"

    probe.gate.set()
    assert controller.join(timeout_ms=15_000) is True, "the join did not report a stopped pool"
    assert controller.join(timeout_ms=0) is True, "repeating a successful join is not safe"
    assert pool.started() == [], (
        f"threads of the joined pool are still alive: {[t.name for t in pool.started()]}"
    )
    assert controller.pending_count() == 0

    assert len(probe.calls) == 2, f"{len(probe.calls)} probes started for 6 stopped jobs"
    harness.assert_exactly_one_each(job.id for job in submission.accepted)
    for job in submission.accepted:
        asset, error = harness.completions_for(job.id)[0]
        assert asset is None and error == CANCELLED_MESSAGE
        assert job.state is ImportState.FINISHED


def test_join_stops_and_reaps_real_children_and_leaves_no_thread(
    tmp_path, monkeypatch, pool: PoolThreads
):
    """``True`` means the OS agrees: every child this controller started is reaped.

    Two workers each hold a real child that ignores ``SIGTERM``, four jobs accepted
    so two more are queued.  Right after ``request_stop()`` both children are still
    alive, so a 100 ms join must be ``False`` and must leave them alive; the
    runner's 2.0 s grace then ends them, and the next join says ``True`` with both
    pids answering ``ProcessLookupError`` (killed **and** reaped) and no worker of
    this controller alive.  All four accepted jobs answer once, as cancelled, and
    only two children were ever started.
    """
    markers = [tmp_path / "child-1.pid", tmp_path / "child-2.pid"]
    bodies = [child_probe(child_body(marker, ignores_term=True)) for marker in markers]
    assigned: list[Path] = []
    assign_lock = threading.Lock()

    def dispatcher(path, ffprobe_path: str = "ffprobe", *, cancel=None) -> ProbeResult:
        """Gives each call its own body, so every child reports its own pid."""
        with assign_lock:
            body = bodies[len(assigned) % len(bodies)]
            assigned.append(Path(path))
        return body(path, cancel=cancel)

    monkeypatch.setattr(importer_module, "probe_file", dispatcher)
    harness = Harness(max_workers=2, max_pending=4)
    controller = harness.controller
    submission = controller.import_paths(files(tmp_path, 4, "child"))
    assert len(submission.accepted) == 4

    pids = [read_reported_pid(marker) for marker in markers]
    assert len(pool.started()) == 2
    for pid in pids:
        assert_alive(pid, "before anything was asked to stop")

    controller.request_stop()
    for pid in pids:
        assert_alive(pid, "right after request_stop()")
    # the grace the runner must wait is 2.0 s, so a 100 ms join cannot be True yet
    assert controller.join(timeout_ms=100) is False, "join said True with children still alive"
    for pid in pids:
        assert_alive(pid, "after a join that reported False")
    assert pool.alive() == pool.started(), "a False join dropped the controller's own workers"

    assert controller.join(timeout_ms=30_000) is True, "the pool never reported a stopped shutdown"
    for pid in pids:
        assert_reaped(pid)
    assert pool.started() == [], (
        f"threads of the joined pool are still alive: {[t.name for t in pool.started()]}"
    )
    assert controller.pending_count() == 0
    assert len(assigned) == 2, f"{len(assigned)} children started for 2 running and 2 queued jobs"
    harness.assert_exactly_one_each(job.id for job in submission.accepted)
    for job in submission.accepted:
        asset, error = harness.completions_for(job.id)[0]
        assert asset is None and error == CANCELLED_MESSAGE


def test_a_controller_that_never_probed_joins_at_once_and_stays_shut(tmp_path, pool: PoolThreads):
    """No pool, nothing to reap: ``join`` is True immediately and the refusal sticks.

    The pool starts lazily, so an owner that shuts down before importing anything
    must not wait, and must still refuse work afterwards rather than start a pool
    behind its own back.
    """
    harness = Harness(max_workers=2, max_pending=2)
    controller = harness.controller
    assert pool.started() == [], "a controller started its pool before any job"

    controller.request_stop()
    controller.request_stop()
    assert controller.join(timeout_ms=0) is True
    assert pool.started() == []

    late = files(tmp_path, 2, "late")
    refused = controller.import_paths(late)
    assert refused.accepted == (), "a shut controller accepted work"
    assert list(refused.refused) == late, "the refusal did not name both paths back"
    assert harness.completion_count() == 0, "a refused path of a shut controller emitted one"
    assert controller.join(timeout_ms=0) is True
    assert pool.started() == [], "a refused submission restarted a shut controller"


# ------------------------------------------------------- the idle pool retires
def test_an_idle_pool_retires_its_workers_and_a_later_submission_restarts_it(
    tmp_path, monkeypatch, pool: PoolThreads
):
    """A controller that is not importing owns **no** worker thread, and still works.

    Until now the two ``import-worker-*`` threads stayed parked on the queue for the
    life of the controller, which is what puts them inside
    ``scripts/long_project_check.py``'s thread count long after that check finished
    importing (the open thread-budget item in ``docs/progress.md``).  This pins the
    retirement rule the module now states: a worker that finds the queue empty for
    ``WORKER_IDLE_EXIT_SECONDS`` exits and leaves the owned list, and the next
    submission starts the pool again, still bounded by ``max_workers``.

    The disappearance is read from ``threading.enumerate()`` (``pool.alive()``) and
    from ``Thread.is_alive()`` on the very threads the burst ran on - never from
    elapsed time.  The wait before it is a bound on *observation*, and the lower
    bound on the measured latency is what proves retirement is an idle rule rather
    than a thread spawned and dropped per job.
    """
    probe = FakeProbe()  # a complete, error-free probe answer, from the worker's thread
    ran_on: list[threading.Thread] = []
    ran_on_lock = threading.Lock()

    def recorded_probe(path, ffprobe_path: str = "ffprobe", *, cancel=None) -> ProbeResult:
        """Which thread each probe call really ran on - the pool's own identity."""
        with ran_on_lock:
            ran_on.append(threading.current_thread())
        return probe(path, ffprobe_path, cancel=cancel)

    monkeypatch.setattr(importer_module, "probe_file", recorded_probe)
    harness = Harness(max_workers=2, max_pending=4)
    controller = harness.controller

    first = controller.import_paths(files(tmp_path, 4, "burst")).accepted
    assert len(first) == 4
    for job in first:
        harness.await_completion(job.id)
    harness.assert_exactly_one_each(job.id for job in first)

    burst_threads = set(ran_on)
    assert all(thread.name.startswith(POOL_THREAD_PREFIX) for thread in burst_threads), (
        f"a job ran on {sorted(t.name for t in burst_threads)}, not on the pool"
    )
    assert len(burst_threads) == 2, (
        f"{len(burst_threads)} threads probed the 4-job burst for max_workers=2"
    )
    assert len(pool.alive()) <= controller.max_workers, (
        f"{len(pool.alive())} live pool threads against max_workers="
        f"{controller.max_workers}"
    )

    idle_since = time.monotonic()
    deadline = idle_since + IDLE_EXIT_WAIT_SECONDS
    while pool.alive() and time.monotonic() < deadline:
        time.sleep(0.005)  # waiting on the observable thread list, not on a guess
    retired_after = time.monotonic() - idle_since
    left = sorted(thread.name for thread in pool.alive())
    assert left == [], (
        f"the idle pool still owns {left} {retired_after:.1f} s after its last job "
        f"finished: nothing retires a worker that has nothing to do"
    )
    assert all(not thread.is_alive() for thread in burst_threads), (
        "a burst's worker threads outlived the idle pool they were retired from"
    )
    assert retired_after >= (
        importer_module.WORKER_IDLE_EXIT_SECONDS - IDLE_EXIT_LATENCY_TOLERANCE_SECONDS
    ), (
        f"workers vanished after {retired_after:.3f} s idle, well below the stated "
        f"{importer_module.WORKER_IDLE_EXIT_SECONDS} s: per-job churn, not retirement"
    )

    # a later submission still imports: the pool restarts on demand
    calls_before = len(ran_on)
    second = controller.import_paths(files(tmp_path, 2, "after-idle")).accepted
    assert len(second) == 2, "an idle pool refused the next submission"
    for job in second:
        harness.await_completion(job.id)
    restarted = set(ran_on[calls_before:])
    assert restarted, "the submission after the idle period ran no probe at all"
    assert restarted.isdisjoint(burst_threads), (
        "the restarted pool ran on the threads that were supposed to have exited"
    )
    assert all(thread.name.startswith(POOL_THREAD_PREFIX) for thread in restarted), (
        f"the restarted pool ran on {sorted(t.name for t in restarted)}"
    )
    assert len(restarted) <= controller.max_workers, (
        f"the restarted pool used {len(restarted)} threads, above max_workers="
        f"{controller.max_workers}"
    )
    for job in second:
        asset, error = harness.completions_for(job.id)[0]
        assert error is None and asset is not None, (
            f"the restarted pool published {error!r} for {job.path.name}"
        )
    harness.assert_exactly_one_each(job.id for job in (*first, *second))
    assert controller.pending_count() == 0
