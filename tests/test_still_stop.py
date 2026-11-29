"""``StillController``'s stop/join contract (TASK_22a3).

What is under test is the **controller**: an owner can ask it to stop and get a truthful
answer about what it still owns - the decode thread, the FFmpeg child inside it, and the
request sitting in the mailbox - without depending on the GUI event loop.  The mailbox rules
themselves (one active decode, one latest request, generation gating and what a superseded
decode may still report) belong to ``tests/test_still_mailbox.py`` and
``tests/test_still_generation.py`` and are not re-proved here.

The still controller differs in one way from the render and preview controllers that were
given this pair (TASK_22, TASK_22a1, TASK_22a2): its ``QThread`` is **persistent**.  It is
started once, parks in ``exec()``, and a request only wakes it with a queued invocation, so
"stop" cannot mean "the job's thread ends by itself".  The contract has to close the mailbox
*and* get that parked loop to leave.  The checks therefore read the thread's own state on the
``QThread`` object the fixtures keep (``isRunning()``/``isFinished()``): that object is the
only handle to it, and a ``QThread``'s thread is a native Qt thread that never appears in
``threading.enumerate()``, which is where the subprocess-runner threads *are* visible.

Why the checks are shaped like this.

* **The gate.**  ``tests/test_still_mailbox._BlockingDecode`` replaces the decode **on the
  worker thread** and stands at an event only this file opens, so "this decode is in flight"
  is a state this file creates, and the cancellation token it was handed is the measurement of
  "the stop reached the live decode".  While that gate is closed the worker provably cannot
  exit, which is what makes "the stop did not wait", "a short join is false" and "the thread is
  still owned" measurable rather than hoped for: the bound on ``request_stop()`` is 1 s against
  a gate this file holds for as long as it likes.
* **The real child.**  One check drives the *real* ``extract_composition_still`` with the
  hanging fake ``ffmpeg`` of ``tests/test_picture_cancellation.py`` placed on ``PATH``, so
  liveness is asserted directly: the child's own recorded pid answers ``os.kill`` while the
  decode runs and raises ``ProcessLookupError`` after a ``True`` join (terminated **and**
  reaped, not a zombie), ``/proc/self/task/*/children`` is empty, and no ``process-runner-*``
  thread outlives it.
* **Delivery is counted at the controller**, which is the API an owner sees, with that file's
  queue recorder.  A decode the stop cancelled answers **nothing** - no picture and no failure,
  which is the promise the still path already makes - while an answer the public API does
  promise arrives exactly once, and ``join`` itself delivers nothing.

Nothing here sleeps and hopes: every wait is on a gate this file owns, on the child's own pid
report, or on ``join``'s own timeout.
"""

from __future__ import annotations

import threading
import time
from fractions import Fraction as F
from typing import NamedTuple

import pytest
from PySide6.QtCore import QCoreApplication

from test_picture_cancellation import (
    CANCEL_BOUND_SECONDS as CHILD_GONE_BOUND_SECONDS,
)
from test_picture_cancellation import (
    FakeTools,
    assert_reaped,
    live_children,
    live_runner_threads,
    pid_alive,
    placeholder,
    wait_until_gone,
)
from test_still_mailbox import (
    CANCEL_BOUND_SECONDS,
    MEET_TIMEOUT,
    PROJECT,
    _BlockingDecode,
    _delivered,
    _next,
    _record,
)
from video_editor.ui import render_worker
from video_editor.ui.render_worker import StillController

#: ``request_stop()`` must not wait.  Derived, not copied: the fake decode stands at a gate
#: for 30 s unless this file opens it, so any implementation that waits for the decode in
#: flight waits far longer than this.
STOP_MUST_NOT_WAIT_SECONDS = 1.0
#: A stopped real child is answered by TASK_13/TASK_17's runner on its documented worst path
#: (0.02 s poll + 2.0 s terminate grace + 2.0 s joins ~= 4.02 s, as
#: ``tests/test_render_cancellation.py`` derives), with margin.
JOIN_BOUND_MS = 30_000


@pytest.fixture(autouse=True)
def _nothing_outlives_the_test():
    """The guard ``tests/test_picture_cancellation.py`` uses, applied to these checks too."""
    yield
    assert live_runner_threads() == [], "a subprocess runner thread outlived its decode"
    assert live_children() == set(), f"child processes outlived the decode: {live_children()}"


@pytest.fixture
def gate(monkeypatch) -> _BlockingDecode:
    """The blocking fake decode, and never a worker left standing at its gate."""
    decode = _BlockingDecode()
    monkeypatch.setattr(render_worker, "extract_composition_still", decode)
    try:
        yield decode
    finally:
        decode.gate.set()


class AtGate(NamedTuple):
    """One accepted still request, held inside the fake decode, plus what the checks measure."""

    controller: StillController
    decode: _BlockingDecode
    #: everything the **controller** emits, in order: the notification contract an owner sees
    events: object
    #: the persistent ``QThread`` this controller started, kept so its liveness is still
    #: measurable after the controller has stopped caring about the request
    thread: object
    #: the generation this accepted request was given
    generation: int


@pytest.fixture
def at_gate(qapp_instance, gate) -> AtGate:
    """A still controller with one decode blocked inside the fake decoder."""
    controller = StillController()
    events = _record(controller)
    generation = controller.request(PROJECT, {}, F(1, 4))
    assert generation > 0, "the still request was refused before anything was stopped"
    assert decode_entered(gate) == F(1, 4), "the request never reached a decoder"
    owned = controller._thread  # the only handle to the Qt thread this controller started
    assert owned is not None and owned.isRunning(), "the persistent thread is not running"
    try:
        yield AtGate(controller, gate, events, owned, generation)
    finally:
        gate.gate.set()  # no worker thread is left standing at a gate
        controller.request_stop()
        controller.join(JOIN_BOUND_MS)
        controller.deleteLater()


def decode_entered(decode: _BlockingDecode):
    """The next request that reached a decoder (no event loop involved)."""
    return _next(decode.entered)


def drain_signals(times: int = 5) -> None:
    """Let queued cross-thread signals reach their slots.

    ``join`` deliberately does not deliver them, so a check that counts notifications has to
    pump the way ``wait_idle`` always has.
    """
    app = QCoreApplication.instance()
    assert app is not None, "the signal-delivery check needs the application"
    for _ in range(times):
        app.processEvents()


# ------------------------------------------------------------------ the stop request


def test_request_stop_never_waits_and_a_short_join_reports_false(at_gate: AtGate):
    """Acceptance 1: blocked worker, stopped, and a join that honestly says False."""
    controller, decode, events, owned, generation = at_gate

    started = time.monotonic()
    controller.request_stop()
    elapsed = time.monotonic() - started

    # It did not wait: the decode is still inside a gate only this file can open, so it
    # cannot have finished in that interval, and the thread it runs on is still there.
    assert elapsed < STOP_MUST_NOT_WAIT_SECONDS, f"request_stop() waited {elapsed:.3f} s"
    assert not decode.gate.is_set(), "the request opened its own gate"
    assert owned.isRunning(), "request_stop() waited for (or destroyed) the owned thread"
    assert controller.stopping is True
    assert controller.busy is False, "nothing will clear a stopped request, so it is not busy"

    # Active cancellation is observed: the token this very decode was handed is set, through
    # the mailbox lock, without opening the gate.
    assert decode.tokens[0] is not None
    assert decode.tokens[0].is_set(), "the running decode was never asked to stop"

    # A new request is refused before anything is queued: no mailbox entry, no wake-up, no
    # decode, and no second thread.  The request that is still winding down keeps the identity
    # its answer depends on.
    refused = controller.request(PROJECT, {}, F(3, 4))
    assert refused == 0, f"a stopped controller accepted a request as {refused}"
    assert controller._worker.pending is False, "the refusal queued a request"
    assert controller.generation == generation, "a refusal re-numbered the live request"
    assert decode.started == [F(1, 4)], f"a stopped controller decoded {decode.started}"
    assert controller._thread is owned, "a refused request started another thread"
    assert owned.isRunning()

    # A short join reports False and keeps what it owns: the thread is still running, the
    # controller still holds it, and the blocked decode has answered nothing.
    assert controller.join(200) is False, "join said True with the decode still at the gate"
    assert owned.isRunning(), "the owned thread was released while still running"
    assert controller._thread is owned, "a timed-out join abandoned the live thread"
    assert decode.settled.qsize() == 0, "the blocked decode answered"
    assert _delivered(events, expect=0) == [], f"a still-running decode delivered: {events}"


def test_join_after_the_barrier_is_true_and_leaves_nothing_owned(at_gate: AtGate):
    """Acceptance 2: release the barrier, and nothing is owned or said twice."""
    controller, decode, events, owned, generation = at_gate
    before = sorted(thread.name for thread in threading.enumerate())
    controller.request_stop()
    assert controller.join(200) is False  # the barrier still holds it

    decode.gate.set()  # the barrier the acceptance names
    assert controller.join(JOIN_BOUND_MS) is True, "the join did not see the worker thread end"
    assert controller.generation == generation, "the stop re-numbered the request it was closing"

    # Repeated stop/join is safe and answers the same way.
    controller.request_stop()
    controller.request_stop()
    assert controller.join(0) is True
    assert controller.join(0) is True

    # No owned thread remains, measured on the thread object itself, and no Python thread
    # (runner drain thread) was left behind either.
    assert not owned.isRunning(), "the still thread outlived a True join"
    assert owned.isFinished(), "the persistent thread had not exited"
    assert live_runner_threads() == [], live_runner_threads()
    assert live_children() == set(), live_children()
    assert sorted(thread.name for thread in threading.enumerate()) == before

    # The decode the stop cancelled came back as a cancellation, and it is the only decode
    # this controller ever ran.
    assert _next(decode.settled) == ("cancelled", F(1, 4)), (
        f"the blocked decode did not stop: cancelled={decode.cancelled} "
        f"completed={decode.completed}"
    )
    assert decode.started == [F(1, 4)], decode.started

    # A refused request after the join cannot wake the thread, restart it or reach a decoder.
    assert controller.request(PROJECT, {}, F(3, 4)) == 0
    assert not owned.isRunning(), "a refused request restarted the persistent thread"
    assert owned.isFinished()
    assert decode.started == [F(1, 4)], "a refused request reached a decoder"

    # For a stop the owner asked for, the public API promises no notification at all - and
    # ``join`` delivered nothing itself, so this pump is the whole chance anything had.
    drain_signals()
    reported = _delivered(events, expect=0)
    assert reported == [], f"a stopped decode reported {reported}"


def test_a_stop_closes_the_queued_request_and_it_never_decodes(at_gate: AtGate):
    """The other half of "at most one terminal notification": dropped work says nothing.

    A request that arrived while a decode was running sits in the mailbox's one waiting slot.
    The stop closes that slot, so the request never starts: no decode, no answer, and the
    decode that *was* running is the one that gets cancelled.
    """
    controller, decode, events, owned, generation = at_gate
    newest = controller.request(PROJECT, {}, F(3, 4))
    assert newest > generation and controller._worker.pending, "the request did not queue"
    assert decode.started == [F(1, 4)], "a second decode started beside the one in flight"

    controller.request_stop()
    assert controller._worker.pending is False, "the stop left a request queued for decoding"
    assert decode.tokens[0].is_set(), "the stop left the decode in flight running"
    assert controller.generation == newest, "the stop re-numbered the request it was closing"

    refused = controller.request(PROJECT, {}, F(1, 2))
    assert refused == 0, f"a stopped controller accepted a request as {refused}"

    decode.gate.set()
    assert controller.join(JOIN_BOUND_MS) is True
    assert not owned.isRunning() and owned.isFinished()
    assert decode.started == [F(1, 4)], f"the dropped request decoded: {decode.started}"
    assert decode.cancelled == [F(1, 4)], decode.cancelled
    assert decode.completed == [], f"the stopped controller produced a picture: {decode.completed}"
    drain_signals()
    assert _delivered(events, expect=0) == [], f"dropped and stopped work reported: {events}"


def test_an_answer_accepted_before_the_stop_is_delivered_exactly_once(at_gate: AtGate):
    """Acceptance 2's other half: exactly one notification where the public API promises one.

    The still API promises one answer per accepted request unless it is superseded or stopped.
    Here the request was accepted and its decode answered **before** the owner asked to stop,
    so exactly one ``finished`` is due - and the stop/join that follows invents no second one,
    while proving it is ``join`` that never delivers, not the delivery being lost.
    """
    controller, decode, events, owned, generation = at_gate
    decode.gate.set()
    assert _next(decode.settled) == ("completed", F(1, 4)), "the accepted decode never answered"
    assert controller.wait_idle(20_000), "the picture was never delivered"
    drain_signals()
    assert _delivered(events) == [("finished", generation)], "the accepted request got its answer"

    controller.request_stop()
    assert controller.join(JOIN_BOUND_MS) is True
    assert not owned.isRunning() and owned.isFinished()
    controller.request_stop()
    assert controller.join(0) is True
    drain_signals()
    assert _delivered(events, expect=0) == [], "stop/join invented a second notification"


def test_join_refuses_an_unusable_timeout_before_it_stops_anything(qapp_instance, gate):
    """A bad ``timeout_ms`` is a ``ValueError``, and it asks nothing to stop."""
    controller = StillController()
    owned = controller._thread
    for bad in (-1, True, False, 1.5, "1000", None):
        with pytest.raises(ValueError):
            controller.join(bad)
    # Nothing was stopped or ended by the refusal, so the controller is still working.
    assert controller.stopping is False
    assert owned.isRunning(), "a refused join had ended the persistent thread"
    generation = controller.request(PROJECT, {}, F(1, 4))
    assert generation > 0, "a refused join had shut the controller"
    assert decode_entered(gate) == F(1, 4)
    controller.request_stop()
    assert gate.tokens[0].is_set(), "the stop never reached the decode it found live"
    gate.gate.set()
    assert controller.join(JOIN_BOUND_MS) is True
    assert not owned.isRunning()
    controller.deleteLater()


def test_a_controller_that_never_decoded_still_joins_its_thread(qapp_instance, gate):
    """Idempotent stop, a persistent thread that was never given work, and a shut controller.

    The thread exists from construction, so "no thread started" has to mean something here:
    after a real join the loop has left, and a refused request neither wakes it, restarts it,
    nor reaches a decoder.
    """
    before = sorted(thread.name for thread in threading.enumerate())
    controller = StillController()
    owned = controller._thread
    assert owned is not None and owned.isRunning(), "the thread a controller owns is not running"
    controller.request_stop()
    controller.request_stop()
    assert controller.join(JOIN_BOUND_MS) is True, (
        "a controller that never decoded owned a thread it could not end"
    )
    assert not owned.isRunning() and owned.isFinished(), "the parked thread survived the join"
    assert controller.request(PROJECT, {}, F(1, 4)) == 0, "a shut controller was given work"
    assert controller.join(0) is True
    assert not owned.isRunning(), "a refused request restarted the persistent thread"
    assert owned.isFinished()
    assert gate.started == [], f"a refused request reached a decoder: {gate.started}"
    assert controller.generation == 0 and controller.busy is False
    assert live_runner_threads() == [] and live_children() == set()
    assert sorted(thread.name for thread in threading.enumerate()) == before
    controller.deleteLater()


# ------------------------------------------------------ a real child, terminated


def test_a_stopped_controller_terminates_and_reaps_the_real_child_it_owns(
    qapp_instance, tmp_path, monkeypatch
):
    """The owned FFmpeg child is terminated and reaped, and nothing is reported for it.

    A real ``extract_composition_still`` over a hanging fake ``ffmpeg``: the join is what ends
    it.  The child's own recorded pid is the measurement - alive while the decode runs,
    ``ProcessLookupError`` after a ``True`` join - and the controller emits neither a picture
    nor a failure for a stop its owner asked for.
    """
    tools = FakeTools(tmp_path)
    tools.install(monkeypatch, {"decode": "hang"})
    project, paths = placeholder(tmp_path)
    controller = StillController()
    events = _record(controller)
    owned = controller._thread

    generation = controller.request(project, paths, F(3, 10))
    assert generation > 0, "the still request was refused before anything was stopped"
    child = tools.wait_for_call("decode")
    assert pid_alive(child), f"pid {child} was not there while the decode ran"
    assert owned is not None and owned.isRunning()

    started = time.monotonic()
    controller.request_stop()
    elapsed = time.monotonic() - started
    assert elapsed < STOP_MUST_NOT_WAIT_SECONDS, f"request_stop() waited {elapsed:.3f} s"
    assert owned.isRunning(), "request_stop() waited for (or destroyed) the owned thread"

    # The stop reached the real child: it is gone within the runner's own bound.
    gone = wait_until_gone(child, within=CHILD_GONE_BOUND_SECONDS)
    assert controller.join(JOIN_BOUND_MS) is True, "the decode child outlived the join"

    # terminated and reaped, not merely abandoned
    assert_reaped(child)
    assert live_children() == set(), live_children()
    assert live_runner_threads() == [], live_runner_threads()
    assert not owned.isRunning() and owned.isFinished(), "the still thread outlived a True join"
    assert controller.join(0) is True
    assert tools.call_count("decode") == 1, "a stopped controller decoded again"
    assert gone < CHILD_GONE_BOUND_SECONDS

    drain_signals()
    assert _delivered(events, expect=0) == [], (
        f"a stop the owner asked for reported something: {events}"
    )
    assert controller.generation == generation
    controller.deleteLater()


# ------------------------------------------------------- the old shutdown caller


def test_the_ordinary_shutdown_call_still_ends_the_decode_it_is_handed(at_gate: AtGate):
    """``shutdown()`` - what ``MainWindow.closeEvent`` still calls - works on the new pair.

    Its old caller keeps working, and it is handed a decode that is **still running**: the
    gate opens only when that decode has been told to stop, which is the honest shape of a
    window closing over a decode in flight.  ``shutdown()`` returns with the thread ended, and
    afterwards the controller refuses work and reports nothing.
    """
    controller, decode, events, owned, generation = at_gate
    token = decode.tokens[0]
    released = threading.Event()

    def release_when_stopped() -> None:
        if token.wait(CANCEL_BOUND_SECONDS):
            decode.gate.set()
            released.set()

    watcher = threading.Thread(target=release_when_stopped, name="test-still-shutdown", daemon=True)
    watcher.start()
    controller.shutdown()
    assert released.wait(MEET_TIMEOUT), (
        f"shutdown() never stopped the running decode (tokens: {decode.tokens})"
    )
    assert not owned.isRunning(), "shutdown() returned with the still thread still running"
    assert owned.isFinished()
    assert controller.join(0) is True
    assert controller.stopping is True
    assert controller.generation == generation, "shutdown re-numbered the request it was closing"
    assert controller.request(PROJECT, {}, F(3, 4)) == 0, (
        "a window that has shut its stills could be given another decode"
    )
    assert decode.started == [F(1, 4)], decode.started
    assert decode.cancelled == [F(1, 4)], decode.cancelled
    drain_signals()
    assert _delivered(events, expect=0) == [], f"a stopped decode reported something: {events}"
