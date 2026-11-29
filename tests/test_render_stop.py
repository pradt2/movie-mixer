"""``RenderController``'s stop/join contract (TASK_22a1).

What is under test is the **controller**: an owner can ask it to stop and get a
truthful answer about what it still owns, without depending on the GUI event loop.
The old surface (`start`, `cancel`, `running`, `wait_finished`) is exercised here
only to show it still works; the export path itself, and every child's own
cancellable, bounded, reaped behaviour, belong to
``tests/test_render_cancellation.py`` and are not re-proved.

The three deterministic parts, and why each is shaped as it is:

* **The gate.**  ``GatedRender`` replaces the exporter's ``render`` **on the worker
  thread** and stops at an event only this file opens.  While it is closed the
  worker provably cannot exit, so "the request did not wait", "a short join is
  false" and "the worker is still owned" are states the test creates rather than
  timings it hopes for.  The bound on ``request_stop()`` is 1 s, which is orders
  of magnitude below the 60 s the gated render would sit at a gate nobody opens: a
  waiting implementation cannot pass it.  The gate honours the token exactly as
  the exporter does (checked before it produces an outcome), which is how "the
  request reached the live job" is observed and how a second terminal outcome would
  appear if one were possible.
* **The real child.**  The last check uses the fake ffmpeg/ffprobe of
  ``tests/test_render_cancellation.py`` with a *hanging* encoder, so liveness is
  asserted directly and not inferred from elapsed time: the child's own recorded
  pid answers ``os.kill`` (alive before the join, ``ProcessLookupError`` after it,
  i.e. terminated **and** reaped, not a zombie), ``/proc/self/task/*/children`` is
  empty, and no ``process-runner-*`` thread from ``threading.enumerate()`` outlives
  the join.  ``RenderThread`` is a native Qt thread, so it never appears in
  ``threading.enumerate()``: its liveness is read from ``QThread.isRunning()`` on
  the object the controller started, which is why the fixture keeps that object.
* **The destination.**  A cancelled export must publish nothing and must leave a
  file that was already there byte-identical, so the destination holds known bytes
  and the request says ``overwrite=True``: consent was given, therefore only the
  cancellation can stop publication (same reasoning as
  ``test_cancelling_the_final_verification_publishes_nothing``).

Nothing here sleeps and hopes: every wait is on a gate this file owns, on the
child's own pid report (``wait_for_call``), or on ``join``'s own timeout.
"""

from __future__ import annotations

import os
import threading
import time
from fractions import Fraction
from pathlib import Path
from typing import NamedTuple

import pytest
from PySide6.QtCore import QCoreApplication

from test_render_cancellation import (
    FakeTools,
    assert_reaped,
    live_children,
    live_runner_threads,
    request_for,
    staging_files,
)
from video_editor.core.model import Project
from video_editor.render.exporter import RenderCancelled, RenderRequest, RenderResult
from video_editor.ui import render_worker

F = Fraction

#: ``request_stop()`` must not wait.  Derived, not copied: the gated render sits at
#: a gate for up to 60 s unless this file opens it, so any implementation that waits
#: for the job waits far longer than this.
STOP_MUST_NOT_WAIT_SECONDS = 1.0
#: How long the gated render may be held before this file calls it broken.
GATE_TIMEOUT_SECONDS = 60
#: A cancelled ``SIGTERM``-obedient fake encoder is answered by the TASK_13 runner in
#: about 0.02 s polling + 1.3 ms death + millisecond joins, so this is the documented
#: worst path (0.02 poll + 2.0 grace + 2.0 join ≈ 4.02 s) with margin.
JOIN_BOUND_SECONDS_MS = 30_000


@pytest.fixture(autouse=True)
def _nothing_outlives_the_test():
    """The guard ``tests/test_render_cancellation.py`` uses, applied to these checks too."""
    yield
    assert live_runner_threads() == [], "a subprocess runner thread outlived its job"
    assert live_children() == set(), f"child processes outlived the render call: {live_children()}"


class GatedRender:
    """Stands in for ``exporter.render`` on the worker thread, at a gate.

    It records the cancellation token it was handed, waits for the test to open the
    gate, and then answers the way the real exporter answers a stopped job:
    :class:`RenderCancelled` when the token is set, one result when it is not.  One
    call, one recorded outcome, so "exactly one terminal notification" has something
    independent to count against.
    """

    def __init__(self) -> None:
        self.tokens: list[threading.Event] = []
        #: "cancelled" or "published", in the order the gated renders answered
        self.outcomes: list[str] = []
        self.entered = threading.Event()
        self.open_gate = threading.Event()

    def __call__(self, request, on_progress, cancel_event):
        self.tokens.append(cancel_event)
        self.entered.set()
        if not self.open_gate.wait(GATE_TIMEOUT_SECONDS):  # pragma: no cover - fixture opens it
            raise RenderCancelled("the gate never opened")
        if cancel_event.is_set():
            self.outcomes.append("cancelled")
            raise RenderCancelled("render cancelled at the gate")
        self.outcomes.append("published")
        return RenderResult(
            path=request.destination, duration=F(1), produced_duration=F(1)
        )


@pytest.fixture
def gated_render(monkeypatch):
    """Patch the render call with the gate, and never leave a worker parked at it."""
    gate = GatedRender()
    monkeypatch.setattr(render_worker, "render", gate)
    yield gate
    gate.open_gate.set()


def stub_request(destination: Path) -> RenderRequest:
    """A request the gated render never reads: the exporter is replaced."""
    return RenderRequest(project=Project(), asset_paths={}, destination=destination)


class AtGate(NamedTuple):
    """One accepted export, held at the gate, with everything the checks measure."""

    controller: render_worker.RenderController
    gate: GatedRender
    notes: list[str]
    #: the ``QThread`` this controller started, kept so its liveness is measurable
    #: after the controller has let go of it (``_thread`` is the only handle to it)
    owned_thread: object
    destination: Path


@pytest.fixture
def at_gate(qapp_instance, tmp_path, gated_render) -> AtGate:
    """A controller with one live export blocked inside the gated render."""
    controller = render_worker.RenderController()
    notes: list[str] = []
    controller.finished.connect(lambda result: notes.append("finished"))
    controller.failed.connect(lambda message: notes.append(f"failed: {message}"))
    controller.cancelled.connect(lambda: notes.append("cancelled"))
    destination = tmp_path / "movie.mp4"
    assert controller.start(stub_request(destination)) is True, "the export was refused"
    assert gated_render.entered.wait(GATE_TIMEOUT_SECONDS), "the export never reached the gate"
    owned = controller._thread  # the only handle to the Qt thread this controller started
    assert owned is not None and owned.isRunning(), "the owned thread is not running"
    return AtGate(controller, gated_render, notes, owned, destination)


def drain_signals(times: int = 5) -> None:
    """Let queued cross-thread signals reach their slots.

    ``join`` deliberately does not deliver them, so a check that counts notifications
    has to pump the way ``wait_finished`` always has.
    """
    app = QCoreApplication.instance()
    assert app is not None, "the signal-delivery check needs the application"
    for _ in range(times):
        app.processEvents()


def is_alive(pid: int) -> bool:
    """True while the kernel still answers for *pid* (running or an unreaped zombie)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# ---------------------------------------------------------------- the stop request


def test_request_stop_never_waits_and_a_short_join_reports_false(at_gate: AtGate, tmp_path):
    """Acceptance 1: blocked worker, stopped, and a join that honestly says False."""
    controller, gate, notes, owned, _destination = at_gate

    started = time.monotonic()
    controller.request_stop()
    elapsed = time.monotonic() - started

    # It did not wait: the worker is still inside a gate that only this test can
    # open, so it cannot have finished in that interval.
    assert elapsed < STOP_MUST_NOT_WAIT_SECONDS, f"request_stop() waited {elapsed:.3f} s"
    assert not gate.open_gate.is_set(), "the request opened the gate it was waiting on"
    assert owned.isRunning(), "request_stop() waited for (or destroyed) the owned thread"
    assert controller.running is True, "the live export was dropped while it was still live"
    assert gate.outcomes == [], "the gated render answered before its gate opened"

    # The cancellation reached the live job: the token it was handed is set.
    assert gate.tokens[0].is_set(), "the running render was never asked to stop"

    # A new submission is refused: no job, no render call, no thread.
    assert controller.start(stub_request(tmp_path / "later.mp4")) is False
    assert len(gate.tokens) == 1, f"a stopped controller started {len(gate.tokens)} renders"
    assert controller.running is True  # still the one live export, nothing new

    # A short join reports False and keeps what it owns.
    assert controller.join(200) is False, "join said True with the worker still at the gate"
    assert controller.running is True, "a timed-out join abandoned the live job"
    assert owned.isRunning(), "the owned thread was released while still running"
    assert gate.outcomes == [], "the blocked render answered after only a timed-out join"
    assert notes == [], f"a still-running export delivered {notes}"


def test_join_after_the_barrier_is_true_and_the_job_answers_exactly_once(
    at_gate: AtGate, tmp_path
):
    """Acceptance 2: release the barrier, and nothing is owned or said twice."""
    controller, gate, notes, owned, destination = at_gate
    controller.request_stop()
    assert controller.join(200) is False  # the barrier still holds it

    gate.open_gate.set()  # the barrier the acceptance names
    assert controller.join(JOIN_BOUND_SECONDS_MS) is True, "the join did not see the worker end"

    # Repeated stop/join is safe and answers the same way.
    controller.request_stop()
    controller.request_stop()
    assert controller.join(0) is True
    assert controller.join(0) is True
    assert controller.running is False

    # The job itself ended exactly once, and as a cancellation: no late success.
    assert gate.outcomes == ["cancelled"], gate.outcomes
    assert len(gate.tokens) == 1

    # No owned thread remains: the Qt thread measured on its own object, and no
    # subprocess-runner thread left in threading.enumerate().
    assert not owned.isRunning(), "the render thread outlived a True join"
    assert live_runner_threads() == [], live_runner_threads()
    assert live_children() == set(), live_children()

    # Exactly one terminal notification, the one the public API promises.
    drain_signals()
    assert notes == ["cancelled"], notes

    # And a stopped controller publishes nothing.
    assert not destination.exists()
    assert staging_files(tmp_path) == []


def test_a_refused_submission_starts_no_render_and_answers_nothing(at_gate: AtGate, tmp_path):
    """The other half of "at most one terminal notification": a refusal says nothing."""
    controller, gate, notes, owned, _destination = at_gate

    # Refused because an export is already live (unchanged old behaviour).
    assert controller.start(stub_request(tmp_path / "second.mp4")) is False
    # Refused because the controller has been asked to stop (new).
    controller.request_stop()
    assert controller.start(stub_request(tmp_path / "third.mp4")) is False
    assert len(gate.tokens) == 1, f"refusals started {len(gate.tokens)} renders"

    gate.open_gate.set()
    assert controller.join(JOIN_BOUND_SECONDS_MS) is True
    assert not owned.isRunning()
    drain_signals()
    # the one accepted job answered once; neither refusal answered at all
    assert notes == ["cancelled"], notes
    assert gate.outcomes == ["cancelled"]


def test_a_controller_that_never_rendered_joins_at_once_and_stays_shut(
    qapp_instance, tmp_path, gated_render
):
    """Idempotent stop, a thread that was never started, and a shut controller."""
    before = sorted(thread.name for thread in threading.enumerate())
    controller = render_worker.RenderController()
    controller.request_stop()
    controller.request_stop()
    assert controller.join(0) is True, "a controller that never rendered owned something"
    assert controller.start(stub_request(tmp_path / "never.mp4")) is False
    assert gated_render.tokens == [], "a shut controller started a render"
    assert gated_render.outcomes == []
    assert controller.join(0) is True
    assert live_runner_threads() == []
    assert sorted(thread.name for thread in threading.enumerate()) == before


def test_join_refuses_an_unusable_timeout_before_it_stops_anything(
    qapp_instance, tmp_path, gated_render
):
    """A bad ``timeout_ms`` is a ``ValueError``, and it asks nothing to stop."""
    controller = render_worker.RenderController()
    for bad in (-1, True, False, 1.5, "1000", None):
        with pytest.raises(ValueError):
            controller.join(bad)
    # Nothing was stopped by the refusal, so work is still accepted.
    assert controller.start(stub_request(tmp_path / "movie.mp4")) is True
    assert gated_render.entered.wait(GATE_TIMEOUT_SECONDS)
    controller.request_stop()
    assert gated_render.tokens[-1].is_set()
    gated_render.open_gate.set()
    assert controller.join(JOIN_BOUND_SECONDS_MS) is True


# ------------------------------------------------------- a real child, terminated


def test_a_stopped_controller_reaps_the_real_child_and_publishes_nothing(
    qapp_instance, tmp_path, monkeypatch
):
    """The owned FFmpeg child is terminated and reaped, and the user's file is intact.

    A fake encoder that hangs: the join is what ends it.  The child's own recorded
    pid is the measurement — alive while the render runs, ``ProcessLookupError``
    after a ``True`` join — and the destination held the user's bytes with
    ``overwrite=True``, so only cancellation can keep them.
    """
    tools = FakeTools(tmp_path)
    tools.install(monkeypatch, {"encode": "hang"})
    out = tmp_path / "movie.mp4"
    original = b"the export the user already had, byte for byte\n"
    out.write_bytes(original)

    controller = render_worker.RenderController()
    notes: list[str] = []
    controller.finished.connect(lambda result: notes.append("finished"))
    controller.failed.connect(lambda message: notes.append(f"failed: {message}"))
    controller.cancelled.connect(lambda: notes.append("cancelled"))

    assert controller.start(request_for(tmp_path, tools, out, overwrite=True)) is True
    pid = tools.wait_for_call("encode")
    assert is_alive(pid), f"pid {pid} was not there while the render ran"
    owned = controller._thread  # the only handle to the Qt thread this controller started
    assert owned is not None and owned.isRunning()

    controller.request_stop()
    assert controller.join(JOIN_BOUND_SECONDS_MS) is True, "the render child outlived the join"

    # terminated and reaped, not merely abandoned
    assert_reaped(pid)
    assert live_children() == set(), live_children()
    assert live_runner_threads() == [], live_runner_threads()
    assert not owned.isRunning(), "the render thread outlived a True join"
    assert controller.running is False
    assert controller.join(0) is True

    # old-destination protection and pre-publication cancellation both held
    assert out.read_bytes() == original, "a stopped render changed the user's file"
    assert staging_files(tmp_path) == [], staging_files(tmp_path)
    assert tools.call_count("join") == 0

    drain_signals()
    assert notes == ["cancelled"], notes
