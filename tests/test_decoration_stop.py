"""``ClipDecorations``' stop/join contract (TASK_22a7).

What is under test is the **owner**: a window can ask this layer to stop and get a
truthful answer about what it still owns - the decoration thread, the FFmpeg child
inside it, and the jobs sitting in the worker's mailbox - without depending on the
GUI event loop.  The scheduling and caching rules themselves (the ladder, the queue
cap, file identity, the pending-key refusal and what a superseded decode may still
report) belong to ``tests/test_ui_decorations.py`` and are not re-proved here.

The decoration layer differs in one way from every other owner given this pair
(TASK_22, 22a1-22a6): it **starts its thread in its constructor** and its worker
parks in a polling loop that *is* the thread's event loop body, so "stop" has to
close the mailbox, set the active job's token and wake that parked loop; and the
layer is routinely forgotten rather than shut down, which is how this component used
to abort the process - ``shutdown()``/``__del__`` waited 5 s and then let go of the
``QThread`` whether or not that wait had ended it.  Hence the two halves of these
checks: ``join`` never destroys a running thread, and dropping the layer while a
decode is still inside ends the process cleanly instead of aborting it.

Why the checks are shaped like this.

* **The gate.**  ``tests/gui_helpers.parked_decoration_decoding`` replaces both
  extractors **on the worker thread** and stands there until this file lets them
  answer, so "this decode is in flight" is a state this file creates, and the token
  handed to it is the measurement of "the stop reached the live decode".  While that
  barrier holds, the worker provably cannot exit, which is what makes "the stop did
  not wait", "a short join is false" and "the thread is still owned" measurable
  rather than hoped for: ``request_stop()`` is held to 1 s against a barrier this
  file holds as long as it likes.  A gate that *honours* its token is used where the
  point is that the stop itself ends the parked decode without the barrier opening.
* **The real child.**  One check drives the *real* ``audio_envelope`` with the
  hanging fake ``ffmpeg`` of ``tests/test_picture_cancellation.py`` on ``PATH``, so
  liveness is asserted directly: that child's own recorded pid answers ``os.kill``
  while the decode runs and raises ``ProcessLookupError`` after a ``True`` join
  (terminated **and** reaped, not a zombie), ``/proc/self/task/*/children`` is empty
  and no ``process-runner-*`` thread outlives it.
* **The abort hazard is measured, not argued.**  One check runs the whole scenario
  in a child process and reads its captured stderr, because the symptom is Qt's own
  ``QThread: Destroyed while thread ... is still running`` followed by ``SIGABRT``.
* **Notifications are counted at the layer**, which is the API its owner sees.  A
  job the stop closed answers nothing - no ``changed``, no ``complained``, and no
  cache entry from a decode that answers anyway - while an answer the public API
  does promise arrives exactly once, and ``join`` itself delivers nothing.

A ``QThread``'s thread is a native Qt thread, so thread liveness is asserted with
``isRunning()``/``isFinished()`` on the object the fixtures keep; the Python-thread
and child claims are carried by ``threading.enumerate()`` and
``/proc/self/task/*/children``.  Nothing here sleeps and hopes: every wait is on a
gate this file owns, on the child's own pid report, or on ``join``'s own timeout.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from fractions import Fraction as F
from pathlib import Path
from typing import NamedTuple

import pytest
from PySide6.QtCore import QCoreApplication

from core_helpers import audio_source
from gui_helpers import ParkedDecoding, parked_decoration_decoding
from test_picture_cancellation import (
    CANCEL_BOUND_SECONDS as CHILD_GONE_BOUND_SECONDS,
)
from test_picture_cancellation import (
    FakeTools,
    assert_reaped,
    live_children,
    live_runner_threads,
    pid_alive,
    wait_until_gone,
)
from test_ui_decorations import audio_project, spaced_clips, wait_for
from video_editor.core.model import Clip
from video_editor.ui.decorations import ClipDecorations, Decorations

#: ``request_stop()`` must not wait.  Derived, not copied: a parked decode stands at
#: its barrier until this file opens it, so any implementation that waits for the
#: decode in flight waits far longer than this.
STOP_MUST_NOT_WAIT_SECONDS = 1.0
#: a stopped real child is answered by TASK_13/TASK_17b/TASK_17b2's runner on its
#: documented worst path (0.02 s poll + 2.0 s terminate grace + 2.0 s joins ~= 4.02 s,
#: as ``tests/test_render_cancellation.py`` derives), with margin.
JOIN_BOUND_MS = 30_000
#: the repository's ``src``, so the child process runs this working tree
SRC = Path(__file__).resolve().parent.parent / "src"

SOURCE = audio_source("aa", end=F(10 ** 6))
CLIP = Clip("a1", "aa", 1, "at", F(0), F(60), F(0))
PROJECT = audio_project((CLIP,))
#: an existing file, never read: the parked extractors stand in for FFmpeg
MATERIAL = {("aa", 1): Decorations(source=SOURCE, path=Path(__file__), identity=(1, 1))}

_LIVE: list[ClipDecorations] = []


def make_layer() -> ClipDecorations:
    layer = ClipDecorations()
    _LIVE.append(layer)
    return layer


def spies(layer: ClipDecorations) -> tuple[list[str], list[str]]:
    """What the timeline was told to repaint, and what was complained about."""
    landed: list[str] = []
    complained: list[str] = []
    layer.changed.connect(landed.append)
    layer.complained.connect(complained.append)
    return landed, complained


@pytest.fixture(autouse=True)
def _nothing_outlives_the_test():
    """No decoration thread, runner thread or child may outlive a check."""
    yield
    while _LIVE:
        layer = _LIVE.pop()
        layer.request_stop()
        assert layer.join(JOIN_BOUND_MS) is True, "a decoration thread outlived its test"
    assert live_runner_threads() == [], live_runner_threads()
    assert live_children() == set(), f"child processes outlived the layer: {live_children()}"


@pytest.fixture
def parked(monkeypatch):
    """The parked extractors, and never a worker left standing inside one."""
    opened: list[ParkedDecoding] = []

    def make(*, honours_token: bool = False) -> ParkedDecoding:
        gate = parked_decoration_decoding(monkeypatch, honours_token=honours_token)
        opened.append(gate)
        return gate

    try:
        yield make
    finally:
        for gate in opened:
            gate.release.set()


class AtGate(NamedTuple):
    """One decoration layer with one decode held inside the parked extractor."""

    layer: ClipDecorations
    gate: ParkedDecoding
    #: the persistent ``QThread`` this layer started in its constructor: the only
    #: handle to it, kept so its liveness is still measurable after the owner stops
    #: caring about the request
    thread: object
    landed: list[str]
    complained: list[str]


@pytest.fixture
def at_gate(qapp_instance, parked) -> AtGate:
    """A decoration layer with one decode parked inside the extractor."""
    gate = parked(honours_token=False)
    layer = make_layer()
    landed, complained = spies(layer)
    assert layer.request(PROJECT, MATERIAL, F(0), F(60), F(20), (0, 0)) == 1, (
        "the decoration request was refused before anything was stopped"
    )
    assert gate.wait_for(1), "the extraction never started"
    owned = layer._thread
    assert owned.isRunning(), "the decoration thread is not running"
    try:
        yield AtGate(layer, gate, owned, landed, complained)
    finally:
        gate.release.set()  # no worker thread is left standing inside a decode
        layer.request_stop()
        layer.join(JOIN_BOUND_MS)
        layer.deleteLater()


def drain_signals(times: int = 5) -> None:
    """Let queued cross-thread signals reach their slots.

    ``join`` deliberately does not deliver them, so a check that counts notifications
    has to pump the way the timeline always has.
    """
    app = QCoreApplication.instance()
    assert app is not None, "the signal-delivery check needs the application"
    for _ in range(times):
        app.processEvents()


# ------------------------------------------------------------------ the stop request


def test_request_stop_never_waits_and_a_short_join_reports_false(at_gate: AtGate):
    """Acceptance 1: blocked worker, stopped, and a join that honestly says False."""
    layer, gate, owned, landed, complained = at_gate
    token = gate.token(0)

    started = time.monotonic()
    layer.request_stop()
    elapsed = time.monotonic() - started

    # It did not wait: the decode is still inside a barrier only this file can open, so
    # it cannot have finished in that interval, and the thread it runs on is still there.
    assert elapsed < STOP_MUST_NOT_WAIT_SECONDS, f"request_stop() waited {elapsed:.3f} s"
    assert not gate.release.is_set(), "the stop opened its own barrier"
    assert owned.isRunning(), "request_stop() waited for (or destroyed) the owned thread"
    assert layer.stopping is True

    # Active cancellation is observed.  The token this very decode was handed *is* the
    # per-job token the worker's mailbox holds for the job it is running, and the stop
    # set it without the barrier being opened.
    claimed = layer._worker._active
    assert claimed is not None and claimed[0].clip_id == CLIP.id, claimed
    assert claimed[1] is token, "the extractors were handed someone else's token"
    assert token.is_set(), "the running decode was never asked to stop"

    # A new request is refused before anything is queued: no mailbox entry, no wake-up,
    # no decode, and no second thread.  The mailbox is closed, so what the stopped pass
    # had queued is no longer outstanding either.
    assert layer.request(PROJECT, MATERIAL, F(0), F(60), F(20), (0, 0)) == 0, (
        "a stopped layer queued more work"
    )
    assert layer.pending == 0, "the stopped pass still has jobs outstanding"
    assert layer._queued == set(), "the refusal left a key it claims to be waiting for"
    assert len(gate.calls) == 1, f"a stopped layer started another decode: {gate.calls}"
    assert layer._thread is owned, "a refused request started another thread"
    assert owned.isRunning()

    # A short join reports False and keeps what it owns: the thread is still running,
    # the layer still holds it, and the parked decode has answered nothing.
    assert layer.join(200) is False, "join said True with the decode still parked"
    assert owned.isRunning(), "the owned thread was released while still running"
    assert layer._thread is owned, "a timed-out join abandoned the live thread"
    assert gate.answered == 0, "the parked decode answered"
    assert layer.cached_bytes == 0, "a stopped pass left an entry in the cache"
    drain_signals()
    assert landed == [] and complained == [], f"a stopped decode reported: {landed} {complained}"


def test_a_join_implies_the_stop_and_keeps_the_thread_owned(at_gate: AtGate):
    """``join()`` implies the stop, and its ``False`` retains everything."""
    layer, gate, owned, landed, complained = at_gate
    token = gate.token(0)

    assert layer.join(200) is False, "join said True with the decode still parked"
    assert layer.stopping is True, "a join did not imply the stop"
    assert token.is_set(), "the join never reached the decode in flight"
    assert not gate.release.is_set()
    assert owned.isRunning() and layer._thread is owned, "a timed-out join dropped the thread"
    assert layer.request(PROJECT, MATERIAL, F(0), F(60), F(20), (0, 0)) == 0
    assert layer.pending == 0
    assert gate.answered == 0 and len(gate.calls) == 1
    drain_signals()
    assert landed == [] and complained == []


def test_join_refuses_an_unusable_timeout_before_it_stops_anything(qapp_instance, parked):
    """A bad ``timeout_ms`` is a ``ValueError``, and it asks nothing to stop."""
    gate = parked(honours_token=True)
    layer = make_layer()
    owned = layer._thread
    for bad in (-1, True, False, 1.5, "1000", None):
        with pytest.raises(ValueError):
            layer.join(bad)
    # Nothing was stopped or ended by the refusal, so the layer is still working.
    assert layer.stopping is False
    assert owned.isRunning(), "a refused join had ended the decoration thread"
    assert layer.request(PROJECT, MATERIAL, F(0), F(60), F(20), (0, 0)) == 1, (
        "a refused join had shut the layer"
    )
    assert gate.wait_for(1), "the accepted decode never started"
    layer.request_stop()
    assert gate.token(0).is_set(), "the stop never reached the decode it found live"
    # the parked decode honours that token, so the join ends it without the barrier
    assert layer.join(JOIN_BOUND_MS) is True
    assert not owned.isRunning() and owned.isFinished()
    layer.deleteLater()


def test_a_layer_with_no_decode_joins_at_once_and_stays_shut(qapp_instance, parked):
    """Idempotent stop, a parked thread that was never given work, and a shut layer.

    The thread exists from the constructor, so "no thread started" has to mean
    something here: after a real join that loop has left, and a refused request
    neither wakes it, restarts it, nor reaches an extractor.
    """
    gate = parked(honours_token=False)
    before = sorted(thread.name for thread in threading.enumerate())
    layer = make_layer()
    owned = layer._thread
    assert owned.isRunning(), "the thread this layer owns is not running"
    layer.request_stop()
    layer.request_stop()
    assert layer.join(JOIN_BOUND_MS) is True, (
        "a layer that never decoded owned a thread it could not end"
    )
    assert not owned.isRunning() and owned.isFinished(), "the parked loop survived the join"
    assert layer.request(PROJECT, MATERIAL, F(0), F(60), F(20), (0, 0)) == 0, (
        "a shut layer was given work"
    )
    assert layer.join(0) is True
    assert not owned.isRunning(), "a refused request restarted the thread"
    assert owned.isFinished()
    assert gate.calls == [], f"a refused request reached an extractor: {gate.calls}"
    assert layer.pending == 0 and layer.cached_bytes == 0
    assert live_runner_threads() == [] and live_children() == set()
    assert sorted(thread.name for thread in threading.enumerate()) == before
    assert "clip-decorations" not in [thread.name for thread in threading.enumerate()]
    layer.deleteLater()


# --------------------------------------------------------- releasing the barrier


def test_join_after_the_barrier_is_true_and_leaves_nothing_owned(at_gate: AtGate):
    """Acceptance 2: release the barrier, and nothing is owned or said twice."""
    layer, gate, owned, landed, complained = at_gate
    before = sorted(thread.name for thread in threading.enumerate())
    layer.request_stop()
    assert layer.join(200) is False  # the barrier still holds it

    gate.release.set()  # the barrier the acceptance names
    assert layer.join(JOIN_BOUND_MS) is True, "the join did not see the worker thread end"

    # Repeated stop/join is safe and answers the same way.
    layer.request_stop()
    layer.request_stop()
    assert layer.join(0) is True
    assert layer.join(0) is True

    # No owned thread remains, measured on the thread object itself; no Python thread
    # (extractor drain thread) and no child were left behind either.
    assert not owned.isRunning(), "the decoration thread outlived a True join"
    assert owned.isFinished(), "the decoration thread had not exited"
    assert live_runner_threads() == [], live_runner_threads()
    assert live_children() == set(), live_children()
    assert sorted(thread.name for thread in threading.enumerate()) == before

    # That decode answered **successfully after** the stop, so it is a pass the layer no
    # longer waits for: its pictures must not enter the cache and it must not repaint.
    assert len(gate.calls) == 1 and gate.answered == 1, gate.calls
    assert layer.cached_bytes == 0, "a stopped pass left a half-written cache entry"
    assert layer.pending == 0

    # A refused request after the join cannot wake the loop, restart the thread or reach
    # an extractor.
    assert layer.request(PROJECT, MATERIAL, F(0), F(60), F(20), (0, 0)) == 0
    assert not owned.isRunning(), "a refused request restarted the decoration thread"
    assert owned.isFinished()
    assert len(gate.calls) == 1, "a refused request reached an extractor"

    # For a stop its owner asked for, the public API promises nothing - and ``join``
    # delivered nothing itself, so this pump is the whole chance anything had.
    drain_signals()
    assert landed == [] and complained == [], f"a stopped decoration reported: {landed}"


def test_a_dropped_queued_job_and_a_refusal_answer_nothing(at_gate: AtGate):
    """The "at most one terminal notification" half: closed work says nothing.

    Jobs that were queued but had not started are dropped by the stop, so they never
    reach an extractor and never answer; the one decode in flight is the only pass this
    layer ever started.
    """
    layer, gate, owned, landed, complained = at_gate
    far = audio_project(spaced_clips(16))
    assert layer.request(far, MATERIAL, F(100), F(130), F(20), (0, 0)) == 3, (
        "the follow-up request queued nothing"
    )
    # TASK_21b: the superseded pass's key is no longer outstanding, so what the stop has
    # to close is the three jobs that had not started.
    assert layer.pending == 3, f"{layer.pending} keys outstanding for 3 queued jobs"
    assert len(gate.calls) == 1, "a second decode started beside the one in flight"

    layer.request_stop()
    assert layer.pending == 0, "the stop left jobs queued for decoding"
    assert gate.token(0).is_set(), "the stop left the decode in flight running"
    assert layer.request(PROJECT, MATERIAL, F(0), F(60), F(20), (0, 0)) == 0, (
        "a stopped layer accepted a request"
    )

    gate.release.set()
    assert layer.join(JOIN_BOUND_MS) is True
    assert not owned.isRunning() and owned.isFinished()
    assert len(gate.calls) == 1, f"the dropped jobs were decoded anyway: {gate.calls}"
    drain_signals()
    assert landed == [] and complained == [], f"dropped work reported something: {landed}"
    assert layer.cached_bytes == 0


def test_the_stop_ends_a_parked_decode_that_honours_its_token(qapp_instance, parked):
    """The join terminates a decode that is still inside when the stop arrives.

    The barrier is never opened: the only thing that ends this pass is the token the
    stop set, which is what ``media/waveform.py`` and ``media/thumbnails.py`` hand to
    the TASK_13 runner.
    """
    gate = parked(honours_token=True)
    layer = make_layer()
    owned = layer._thread
    assert layer.request(PROJECT, MATERIAL, F(0), F(60), F(20), (0, 0)) == 1
    assert gate.wait_for(1), "the extraction never started"

    layer.request_stop()
    assert gate.token(0).is_set()
    assert layer.join(JOIN_BOUND_MS) is True, "the parked decode outlived the join"
    assert not gate.release.is_set(), "the join opened the barrier rather than cancelling"
    assert gate.answered == 1, "the parked decode was never terminated"
    assert not owned.isRunning() and owned.isFinished()
    assert layer.cached_bytes == 0 and layer.pending == 0
    drain_signals()
    layer.deleteLater()


def test_an_answer_delivered_before_the_stop_arrives_exactly_once(
    qapp_instance, at_gate: AtGate
):
    """Acceptance 2's other half: exactly one notification where the API promises one.

    The public API promises a repaint for a decoration that lands.  Here the pass
    answered, and its answer was filed and delivered while the layer was open, so
    exactly one ``changed`` is due - and the stop/join that follows invents no second
    one, while the entry it owns stays owned.
    """
    layer, gate, owned, landed, complained = at_gate
    gate.release.set()
    assert gate.wait_answered(1), "the accepted decode never answered"
    assert wait_for(qapp_instance, lambda: landed == ["a1"]), "the decoration never landed"
    assert layer.cached_bytes > 0, "the accepted decoration was not cached"
    assert layer.pending == 0

    layer.request_stop()
    assert layer.join(JOIN_BOUND_MS) is True
    assert not owned.isRunning() and owned.isFinished()
    layer.request_stop()
    assert layer.join(0) is True
    drain_signals()
    assert landed == ["a1"], f"stop/join invented a second notification: {landed}"
    assert complained == []
    assert layer.cached_bytes > 0, "the stop discarded a cache entry its owner still owns"


# ------------------------------------------- the real child this layer owns


def test_a_stopped_layer_terminates_and_reaps_the_real_child_it_owns(
    qapp_instance, tmp_path, monkeypatch
):
    """The owned FFmpeg child is terminated and reaped, and nothing is said for it.

    A real ``audio_envelope`` over a hanging fake ``ffmpeg``: the stop is what ends it.
    That child's own recorded pid is the measurement - alive while the decode runs,
    ``ProcessLookupError`` after a ``True`` join - and the layer emits neither a
    repaint nor a complaint for a stop its owner asked for.
    """
    tools = FakeTools(tmp_path)
    tools.install(monkeypatch, {"ffmpeg_other": "hang"})
    path = tmp_path / "audio.mkv"
    path.write_bytes(b"placeholder input, never read by this test")
    material = {("aa", 1): Decorations(source=SOURCE, path=path, identity=(1, 1))}
    layer = make_layer()
    landed, complained = spies(layer)
    owned = layer._thread

    assert layer.request(PROJECT, material, F(0), F(60), F(20), (0, 0)) == 1, (
        "the decoration request was refused before anything was stopped"
    )
    child = tools.wait_for_call("ffmpeg_other")
    assert pid_alive(child), f"pid {child} was not there while the decode ran"
    assert owned.isRunning()

    started = time.monotonic()
    layer.request_stop()
    elapsed = time.monotonic() - started
    assert elapsed < STOP_MUST_NOT_WAIT_SECONDS, f"request_stop() waited {elapsed:.3f} s"
    assert owned.isRunning(), "request_stop() waited for (or destroyed) the owned thread"

    # The stop reached the real child: it is gone within the runner's own bound.
    gone = wait_until_gone(child, within=CHILD_GONE_BOUND_SECONDS)
    assert layer.join(JOIN_BOUND_MS) is True, "the decode child outlived the join"

    # terminated and reaped, not merely abandoned
    assert_reaped(child)
    assert live_children() == set(), live_children()
    assert live_runner_threads() == [], live_runner_threads()
    assert not owned.isRunning() and owned.isFinished(), "the thread outlived a True join"
    assert layer.join(0) is True
    assert tools.call_count("ffmpeg_other") == 1, "a stopped layer decoded again"
    assert gone < CHILD_GONE_BOUND_SECONDS

    drain_signals()
    assert landed == [] and complained == [], (
        f"a stop its owner asked for reported something: {landed} {complained}"
    )
    assert layer.cached_bytes == 0
    layer.deleteLater()


# ------------------------------------------------------- the old public callers


def test_the_ordinary_shutdown_call_still_ends_the_decode_it_is_handed(
    qapp_instance, parked
):
    """``shutdown()`` - what ``MainWindow.closeEvent`` still calls - works on the pair.

    Its old caller keeps working, and it is handed a decode that is **still running**:
    nothing opens that barrier, so the token ``shutdown()`` sets is what ends the pass.
    It returns with the thread ended, and afterwards the layer refuses work and says
    nothing.
    """
    gate = parked(honours_token=True)
    layer = make_layer()
    landed, complained = spies(layer)
    owned = layer._thread
    assert layer.request(PROJECT, MATERIAL, F(0), F(60), F(20), (0, 0)) == 1
    assert gate.wait_for(1), "the extraction never started"

    layer.shutdown()
    assert gate.token(0).is_set(), "shutdown() never stopped the running decode"
    assert not gate.release.is_set()
    assert not owned.isRunning(), "shutdown() returned with the thread still running"
    assert owned.isFinished()
    assert layer.join(0) is True
    assert layer.stopping is True
    assert layer.request(PROJECT, MATERIAL, F(0), F(60), F(20), (0, 0)) == 0, (
        "a window that has shut its decorations could be given another decode"
    )
    assert len(gate.calls) == 1, gate.calls
    drain_signals()
    assert landed == [] and complained == []
    layer.deleteLater()


def test_invalidate_and_clear_pending_still_work_after_a_stop(at_gate: AtGate):
    """The other public callers keep their meaning, and resurrect nothing.

    ``invalidate()`` and ``clear_pending()`` are the withdrawal calls the timeline and
    the window already make; a stopped layer answers them without starting work,
    waking its finished thread or reporting anything.
    """
    layer, gate, owned, landed, complained = at_gate
    layer.request_stop()
    assert layer.join(JOIN_BOUND_MS) is True

    layer.invalidate()
    layer.clear_pending()
    assert layer.pending == 0 and layer.cached_bytes == 0
    assert layer.reason_for(CLIP.id) is None
    assert not owned.isRunning() and owned.isFinished(), "a withdrawal woke the thread"
    assert layer.request(PROJECT, MATERIAL, F(0), F(60), F(20), (0, 0)) == 0
    assert len(gate.calls) == 1, f"a withdrawal started work: {gate.calls}"
    drain_signals()
    assert landed == [] and complained == []


# ------------------------------------------------- the abort this used to cause


#: One decoration layer, one decode parked past the owner's drop.  It uses only the
#: public API that existed before this task, so the same program is the measurement of
#: the old failure (``QThread: Destroyed while thread 'clip-decorations' is still
#: running`` and ``SIGABRT``) and of the new contract.
DROP_SCRIPT = r'''
import gc
import sys
import threading
import time
from fractions import Fraction as F
from pathlib import Path

from PySide6.QtWidgets import QApplication

import video_editor.ui.decorations as decorations
from video_editor.core.model import Clip, Project, StreamSource, Track, TrackKind
from video_editor.media.thumbnails import Cancelled

START = time.monotonic()
#: longer than any bounded wait this layer may make while it is being dropped, so the
#: thread provably is still running at that point
PARK_SECONDS = 8.0

app = QApplication([])
entered = threading.Event()


def parked_decode(path, source, **kwargs):
    """A decoration pass that ignores its cancellation token entirely."""
    entered.set()
    while time.monotonic() - START < PARK_SECONDS:
        time.sleep(0.02)
    raise Cancelled("the parked decode is finally letting go")


decorations.audio_envelope = parked_decode
decorations.video_strip = parked_decode

source = StreamSource(
    "aa", 1, TrackKind.AUDIO, F(0), F(100), sample_rate=48000, stream_position=0
)
clip = Clip("a1", "aa", 1, "at", F(0), F(60), F(0))
project = Project(tracks=(Track(id="at", kind=TrackKind.AUDIO, name="A"),), clips=(clip,))
material = {
    ("aa", 1): decorations.Decorations(
        source=source, path=Path(sys.argv[1]), identity=(1, 1)
    )
}

layer = decorations.ClipDecorations()
assert layer.request(project, material, F(0), F(60), F(20), (0, 0)) == 1
assert entered.wait(10.0), "the decoration decode never started"
print("PARKED", flush=True)

del layer            # the owner disappears with a decode still inside it
gc.collect()
print("DROPPED", flush=True)   # only reached if dropping the layer did not abort

while time.monotonic() - START < PARK_SECONDS + 2.0:
    time.sleep(0.05)          # the pass lets go at PARK_SECONDS; the thread ends
print("DONE", flush=True)
'''


def test_dropping_the_layer_while_a_decode_is_parked_does_not_abort_the_process(tmp_path):
    """Acceptance 2's hazard: no ``QThread: Destroyed while thread ...``, no abort.

    A decode that ignores its token is still inside when the owner is dropped, so the
    thread provably is running when the layer goes away - the one state in which this
    component used to kill the process.  The child process' own captured stderr is the
    measurement, because the symptom is Qt's message followed by ``SIGABRT``.
    """
    material_file = tmp_path / "audio.mkv"
    material_file.write_bytes(b"placeholder input, never read by this test")
    result = subprocess.run(
        [sys.executable, "-c", DROP_SCRIPT, str(material_file)],
        env=dict(os.environ, PYTHONPATH=str(SRC), QT_QPA_PLATFORM="offscreen"),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert "Destroyed while thread" not in result.stderr, (
        f"dropping the layer destroyed a running QThread:\n{result.stderr}"
    )
    assert result.stdout.split()[:3] == ["PARKED", "DROPPED", "DONE"], result.stdout
    assert result.returncode == 0, (
        f"the process died with {result.returncode}:\n{result.stdout}\n{result.stderr}"
    )
