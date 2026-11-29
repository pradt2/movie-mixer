"""``PreviewController``'s stop/join contract (TASK_22a2).

What is under test is the **controller**: an owner can ask it to stop and get a truthful
answer about what it still owns — a render thread, the FFmpeg child inside it, and a
preview file this controller's cache owns — without depending on the GUI event loop. The
request mailbox itself (one active render, one latest request, generation gating and the
release of a superseded render's output) belongs to ``tests/test_preview_generation.py``
and is not re-proved here; the composition preview's media correctness belongs to
``tests/test_preview_gui.py``.

The three deterministic parts, and why each is shaped as it is:

* **The gate.**  ``tests/test_preview_generation._GatedRender`` replaces the exporter's
  ``render`` **on the worker thread** and stands at an event only this file opens, so
  "this render is in flight" is a state this file creates.  While the gate is closed the
  worker provably cannot exit, which is what makes "the stop did not wait", "a short join
  is false" and "the worker is still owned" measurable rather than hoped for: the bound on
  ``request_stop()`` is 1 s against a gate that would be held for 60 s.  The gate records
  the cancellation token it was handed, so "the request reached the live job" is read off
  that object, and it answers a stopped job the way the exporter does.
* **Published before the stop reached it.**  A render already past publication is the only
  moment a dropped preview has an owned file to release, so one check opens the gate,
  waits for the fake render's own ``published`` event, and only then asks the controller to
  stop — with the answer handed over *later*, by an explicit event-loop pump, because
  ``join`` must not be what delivers it.  That check is also where the ownership rule is
  asserted: the released file is this cache's own, while the preview the owner already
  accepted (a different cache file), a file the cache did not create, and an output written
  outside the cache all survive.
* **The real child.**  The last check drives the *real exporter* with the hanging fake
  encoder of ``tests/test_render_cancellation.py``, so liveness is asserted directly: the
  child's own recorded pid answers ``os.kill`` while the render runs and raises
  ``ProcessLookupError`` after a ``True`` join (terminated **and** reaped, not a zombie),
  ``/proc/self/task/*/children`` is empty, and no ``process-runner-*`` thread outlives it.
  ``RenderThread`` is a native Qt thread and never appears in ``threading.enumerate()``, so
  its liveness is read from ``QThread.isRunning()`` on the object the fixture keeps — which
  is why a timed-out join retaining that object is an observable claim, not an inference.

Nothing here sleeps and hopes: every wait is on a gate this file owns, on the child's own
pid report, or on ``join``'s own timeout.
"""

from __future__ import annotations

import os
import threading
import time
from typing import NamedTuple

import pytest
from PySide6.QtCore import QCoreApplication

from test_preview_generation import (
    GATE_TIMEOUT,
    _await_render,
    _GatedRender,
    _stub_job,
)
from test_render_cancellation import (
    FakeTools,
    assert_reaped,
    live_children,
    live_runner_threads,
    request_for,
    staging_files,
)
from video_editor.core.model import Project
from video_editor.render.cache import PreviewCache
from video_editor.render.exporter import RenderRequest
from video_editor.render.preview import PreviewJob
from video_editor.ui import render_worker

#: ``request_stop()`` must not wait.  Derived, not copied: the gated render stands at a
#: gate for up to 60 s unless this file opens it, so any implementation that waits for the
#: render in flight waits far longer than this.
STOP_MUST_NOT_WAIT_SECONDS = 1.0
#: A cancelled ``SIGTERM``-obedient fake encoder is answered by the TASK_13 runner on its
#: documented worst path (0.02 s poll + 2.0 s grace + 2.0 s joins ≈ 4.02 s), with margin.
JOIN_BOUND_MS = 30_000
#: A cache key in the naming scheme ``PreviewCache`` owns (16-64 hex digits).
KEY_A = "a" * 24
KEY_B = "b" * 24


@pytest.fixture(autouse=True)
def _nothing_outlives_the_test():
    """The guard ``tests/test_render_cancellation.py`` uses, applied to these checks too."""
    yield
    assert live_runner_threads() == [], "a subprocess runner thread outlived its job"
    assert live_children() == set(), f"child processes outlived the render call: {live_children()}"


@pytest.fixture
def gate(monkeypatch) -> _GatedRender:
    """The gated fake render, and never a worker left standing at one of its gates."""
    renderer = _GatedRender()
    monkeypatch.setattr(render_worker, "render", renderer)
    try:
        yield renderer
    finally:
        for call in list(renderer.calls):
            call.release()  # no render thread is left standing at a gate


def entered(renderer: _GatedRender):
    """The next render that reached the renderer (no event loop involved)."""
    return _await_render(renderer)


class AtGate(NamedTuple):
    """One accepted preview render, held at the gate, with everything the checks measure."""

    controller: render_worker.PreviewController
    gate: _GatedRender
    notes: list[tuple]
    #: the ``QThread`` this controller started, kept so its liveness is still measurable
    #: after the controller has let go of it (``_thread`` is the only handle to it)
    owned_thread: object
    #: the generation this accepted request was given
    generation: int


@pytest.fixture
def at_gate(qapp_instance, tmp_path, gate) -> AtGate:
    """A controller with one live preview render blocked inside the gated render."""
    controller = render_worker.PreviewController()
    notes: list[tuple] = []
    controller.progress.connect(lambda gen, value: notes.append(("progress", gen)))
    controller.finished.connect(lambda gen, result: notes.append(("finished", gen)))
    controller.failed.connect(lambda gen, message: notes.append(("failed", gen)))
    controller.cancelled.connect(lambda gen: notes.append(("cancelled", gen)))
    generation = controller.start(_stub_job(tmp_path / "preview.mp4"))
    assert generation > 0, "the preview request was refused before anything was stopped"
    call = entered(gate)
    owned = controller._thread  # the only handle to the Qt thread this controller started
    assert owned is not None and owned.isRunning(), "the owned thread is not running"
    try:
        yield AtGate(controller, gate, notes, owned, generation)
    finally:
        call.release()
        controller.request_stop()
        controller.join(JOIN_BOUND_MS)
        controller.deleteLater()


def owned_job(cache: PreviewCache, key: str) -> PreviewJob:
    """A preview render whose destination this cache owns, named as ``prepare_preview`` does.

    The gate never reads the request, so only the cache and its own naming scheme matter:
    "this controller may release that file" is a claim about ownership.
    """
    request = RenderRequest(
        project=Project(),
        asset_paths={},
        destination=cache.path_for(key),
        overwrite=True,  # a cache-owned file, exactly as the preview path asks
        cache=cache,
    )
    return PreviewJob(request=request, key=key, plan=request.plan(), reused=False)


def drain_signals(times: int = 5) -> None:
    """Let queued cross-thread signals reach their slots.

    ``join`` deliberately does not deliver them, so a check that counts notifications has
    to pump the way ``wait_finished`` always has.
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


# ------------------------------------------------------------------ the stop request


def test_request_stop_never_waits_and_a_short_join_reports_false(at_gate: AtGate, tmp_path):
    """Acceptance 1: blocked worker, stopped, and a join that honestly says False."""
    controller, gate, notes, owned, generation = at_gate

    started = time.monotonic()
    controller.request_stop()
    elapsed = time.monotonic() - started

    # It did not wait: the worker is still inside a gate only this file can open, so it
    # cannot have finished in that interval.
    assert elapsed < STOP_MUST_NOT_WAIT_SECONDS, f"request_stop() waited {elapsed:.3f} s"
    assert not gate.calls[0].gate.is_set(), "the request opened its own gate"
    assert owned.isRunning(), "request_stop() waited for (or destroyed) the owned thread"
    assert controller.running is True, "the live render was dropped while it was still live"
    assert controller.stopping is True

    # The cancellation reached the live job: the token that render was handed is set.
    assert gate.calls[0].token is not None
    assert gate.calls[0].token.is_set(), "the running render was never asked to stop"

    # A new submission is rejected: no job, no render call, no thread, and the request
    # that is still winding down keeps the identity its one notification depends on.
    refused = controller.start(_stub_job(tmp_path / "later.mp4"))
    assert refused == 0, f"a stopped controller accepted a request as {refused}"
    assert len(gate.calls) == 1, (
        f"a stopped controller started {len(gate.calls)} renders"
    )
    assert controller.generation == generation, "a refusal re-numbered the live request"
    assert controller.pending is False and controller.running is True

    # A short join reports False and keeps what it owns.
    assert controller.join(200) is False, "join said True with the worker still at the gate"
    assert controller.running is True, "a timed-out join abandoned the live render"
    assert owned.isRunning(), "the owned thread was released while still running"
    assert not gate.calls[0].returned.is_set(), "the blocked render answered"
    assert notes == [], f"a still-running render delivered {notes}"


def test_join_after_the_barrier_is_true_and_the_job_answers_exactly_once(
    at_gate: AtGate, tmp_path
):
    """Acceptance 2: release the barrier, and nothing is owned or said twice."""
    controller, gate, notes, owned, generation = at_gate
    controller.request_stop()
    assert controller.join(200) is False  # the barrier still holds it

    gate.calls[0].release()  # the barrier the acceptance names
    assert controller.join(JOIN_BOUND_MS) is True, "the join did not see the worker end"

    # Repeated stop/join is safe and answers the same way.
    controller.request_stop()
    controller.request_stop()
    assert controller.join(0) is True
    assert controller.join(0) is True
    assert controller.running is False

    # No owned thread remains: the Qt thread measured on its own object, and no
    # subprocess-runner thread left in threading.enumerate().
    assert not owned.isRunning(), "the render thread outlived a True join"
    assert live_runner_threads() == [], live_runner_threads()
    assert live_children() == set(), live_children()

    # ``join`` delivered nothing itself: the accepted render's single terminal
    # notification is still to come, and comes exactly once.
    assert notes == [], f"join delivered the queued answer itself: {notes}"
    drain_signals()
    assert notes == [("cancelled", generation)], notes

    # And a stopped controller publishes nothing.
    assert not (tmp_path / "preview.mp4").exists()


def test_a_dropped_pending_request_and_a_refusal_answer_nothing(at_gate: AtGate, tmp_path):
    """The other half of "at most one terminal notification": refused work says nothing.

    The request that had taken the waiting slot is cleared by the stop and never starts, so
    it has no render, no file and no answer; the submission made after the stop is rejected
    outright.  The render that was superseded by the waiting request is dropped by the
    request-identity gating of TASK_21, which the stop leaves working.
    """
    controller, gate, notes, owned, generation = at_gate
    waiting = controller.start(_stub_job(tmp_path / "waiting.mp4"))
    assert waiting > generation and controller.pending, "the request did not take the slot"
    assert len(gate.calls) == 1, "a second render started beside the one in flight"

    controller.request_stop()
    assert controller.pending is False, "the stop left a request queued for rendering"
    assert gate.calls[0].token.is_set(), "the stop left the render in flight running"

    refused = controller.start(_stub_job(tmp_path / "refused.mp4"))
    assert refused == 0, f"a stopped controller accepted a request as {refused}"
    assert len(gate.calls) == 1, "a rejected submission started a render"

    gate.calls[0].release()
    assert controller.join(JOIN_BOUND_MS) is True
    assert not owned.isRunning(), "the render thread outlived a True join"
    drain_signals()
    # the dropped waiting request never rendered, and the render it had superseded is
    # nobody's answer: nothing at all is handed over
    assert notes == [], notes
    assert gate.names() == ["preview.mp4"], gate.names()
    assert not (tmp_path / "waiting.mp4").exists()
    assert not (tmp_path / "refused.mp4").exists()


def test_a_controller_that_never_rendered_joins_at_once_and_stays_shut(
    qapp_instance, tmp_path, gate
):
    """Idempotent stop, a thread that was never started, and a controller that stays shut."""
    before = sorted(thread.name for thread in threading.enumerate())
    controller = render_worker.PreviewController()
    controller.request_stop()
    controller.request_stop()
    assert controller.join(0) is True, "a controller that never rendered owned something"
    assert controller.start(_stub_job(tmp_path / "never.mp4")) == 0
    assert gate.calls == [], "a shut controller started a render"
    assert controller.running is False and controller.pending is False
    assert controller.join(0) is True
    assert live_runner_threads() == []
    assert sorted(thread.name for thread in threading.enumerate()) == before
    controller.deleteLater()


def test_join_refuses_an_unusable_timeout_before_it_stops_anything(
    qapp_instance, tmp_path, gate
):
    """A bad ``timeout_ms`` is a ``ValueError``, and it asks nothing to stop."""
    controller = render_worker.PreviewController()
    for bad in (-1, True, False, 1.5, "1000", None):
        with pytest.raises(ValueError):
            controller.join(bad)
    # Nothing was stopped by the refusal, so work is still accepted.
    assert controller.stopping is False
    generation = controller.start(_stub_job(tmp_path / "preview.mp4"))
    assert generation > 0, "a refused join had stopped the controller"
    call = entered(gate)
    controller.request_stop()
    assert call.token.is_set(), "the stop never reached the render it found live"
    call.release()
    assert controller.join(JOIN_BOUND_MS) is True
    controller.deleteLater()


# ------------------------------------------- releasing owned output while stopping


def test_a_stopped_controller_releases_its_dropped_output_and_keeps_everything_else(
    qapp_instance, tmp_path, gate
):
    """Acceptance: clear pending, cancel active, and release only this cache's own output.

    Two renders, both cache-owned destinations.  The first is delivered and becomes the
    preview its owner holds and plays; the second has already published by the time the
    stop reaches it (its token is set after publication, exactly the honest race TASK_21
    gates), so its file is the obsolete one.  A file this cache did not create, sitting in
    the same directory, is not the controller's to remove.
    """
    cache = PreviewCache(tmp_path / "previews")
    controller = render_worker.PreviewController()
    notes: list[tuple] = []
    controller.finished.connect(lambda gen, result: notes.append(("finished", gen)))
    controller.failed.connect(lambda gen, message: notes.append(("failed", gen)))
    controller.cancelled.connect(lambda gen: notes.append(("cancelled", gen)))
    try:
        first = controller.start(owned_job(cache, KEY_A))
        call_a = entered(gate)
        call_a.answer = "written"
        call_a.release()
        assert controller.wait_finished(20_000), "the first preview never answered"
        assert notes == [("finished", first)], notes
        shown = call_a.destination
        assert shown.is_file(), "the accepted preview was never published"
        shown_bytes = shown.read_bytes()
        assert any(entry.path == shown for entry in cache.entries()), (
            "the preview the owner holds is not registered in this cache"
        )

        foreign = cache.root / "my-export.mp4"
        foreign.write_bytes(b"precious")

        second = controller.start(owned_job(cache, KEY_B))
        assert second > first and not controller.pending
        call_b = entered(gate)
        call_b.answer = "written"
        # already past publication when the stop reaches it: the exporter is not the one
        # that stopped, and this is the case result gating exists for
        call_b.honours_token = False
        call_b.release()
        assert call_b.published.wait(GATE_TIMEOUT), "the second render never published"
        assert call_b.destination.is_file(), "there was no obsolete output to release"

        controller.request_stop()

        assert not call_b.destination.exists(), (
            "the stopped render's obsolete output survived the stop"
        )
        assert all(entry.path != call_b.destination for entry in cache.entries()), (
            "the obsolete render is still registered as a cached preview"
        )
        assert shown.is_file() and shown.read_bytes() == shown_bytes, (
            "the preview its owner is holding was removed or changed"
        )
        assert any(entry.path == shown for entry in cache.entries()), (
            "the preview its owner is holding was dropped from the cache"
        )
        assert foreign.read_bytes() == b"precious", "a file this cache does not own was touched"
        assert cache.owns(foreign) is False
        assert cache.discard(foreign) is False, "the cache would delete a file it did not create"

        assert controller.join(JOIN_BOUND_MS) is True
        drain_signals()
        # the published answer of the dropped render is refused: nothing else is handed over
        assert notes == [("finished", first)], notes
    finally:
        controller.request_stop()
        controller.join(JOIN_BOUND_MS)
        controller.deleteLater()


def test_a_stopped_controller_lets_a_file_it_never_own_outlive_the_stop(
    qapp_instance, tmp_path, gate
):
    """A caller-supplied output the controller has no ownership claim on is left alone.

    ``prepare_preview`` always renders a preview into the cache, and
    :meth:`PreviewCache.discard` is the rule that keeps anything else intact; a request that
    records no cache gives this controller nothing to consult, so deleting its file would be
    a guess about who owns it.  The file keeps its bytes both when the stop arrives and when
    the refused answer is finally delivered.
    """
    outside = tmp_path / "someone-elses-export.mp4"
    request = RenderRequest(
        project=Project(),
        asset_paths={},
        destination=outside,
        overwrite=True,
        cache=None,  # not the cache's file, and not this controller's to release
    )
    job = PreviewJob(request=request, key="out", plan=request.plan(), reused=False)
    controller = render_worker.PreviewController()
    notes: list[tuple] = []
    controller.finished.connect(lambda gen, result: notes.append(("finished", gen)))
    controller.failed.connect(lambda gen, message: notes.append(("failed", gen)))
    controller.cancelled.connect(lambda gen: notes.append(("cancelled", gen)))
    try:
        controller.start(job)
        call = entered(gate)
        call.answer = "written"
        call.honours_token = False
        call.release()
        assert call.published.wait(GATE_TIMEOUT), "the render never published"
        original = outside.read_bytes()
        assert original

        controller.request_stop()
        assert outside.read_bytes() == original, (
            "a stopped controller deleted a file it does not own"
        )
        assert controller.join(JOIN_BOUND_MS) is True
        assert outside.read_bytes() == original, "a stopped controller deleted a user's file"
        assert staging_files(tmp_path) == []

        drain_signals()
        assert notes == [], f"the dropped render handed something over: {notes}"
        assert outside.read_bytes() == original, "the refused answer's file was removed after all"
    finally:
        controller.request_stop()
        controller.join(JOIN_BOUND_MS)
        controller.deleteLater()


# ------------------------------------------------------ a real child, terminated


def test_a_stopped_controller_terminates_and_reaps_the_real_child_it_owns(
    qapp_instance, tmp_path, monkeypatch
):
    """The owned FFmpeg child is terminated and reaped, and nothing is published.

    A fake encoder that hangs: the join is what ends it.  The child's own recorded pid is
    the measurement — alive while the render runs, ``ProcessLookupError`` after a ``True``
    join — and the destination is asserted absent, so a stopped preview publishes nothing.
    """
    tools = FakeTools(tmp_path)
    tools.install(monkeypatch, {"encode": "hang"})
    cache = PreviewCache(tmp_path / "previews")
    destination = cache.path_for(KEY_A)
    request = request_for(tmp_path, tools, destination, overwrite=True, cache=cache)

    controller = render_worker.PreviewController()
    notes: list[tuple] = []
    controller.finished.connect(lambda gen, result: notes.append(("finished", gen)))
    controller.failed.connect(lambda gen, message: notes.append(("failed", gen)))
    controller.cancelled.connect(lambda gen: notes.append(("cancelled", gen)))

    generation = controller.start(
        PreviewJob(request=request, key=KEY_A, plan=request.plan(), reused=False)
    )
    assert generation > 0
    pid = tools.wait_for_call("encode")
    assert is_alive(pid), f"pid {pid} was not there while the render ran"
    owned = controller._thread  # the only handle to the Qt thread this controller started
    assert owned is not None and owned.isRunning()

    controller.request_stop()
    assert controller.join(JOIN_BOUND_MS) is True, "the render child outlived the join"

    # terminated and reaped, not merely abandoned
    assert_reaped(pid)
    assert live_children() == set(), live_children()
    assert live_runner_threads() == [], live_runner_threads()
    assert not owned.isRunning(), "the render thread outlived a True join"
    assert controller.running is False
    assert controller.join(0) is True

    # a stopped preview publishes nothing and leaves no temporary of its own behind
    assert not destination.exists(), "a stopped preview published a file"
    assert staging_files(cache.root) == [], staging_files(cache.root)

    drain_signals()
    assert notes == [("cancelled", generation)], notes
    controller.deleteLater()


# ------------------------------------------------------- the old shutdown call


def test_the_ordinary_stop_call_still_ends_the_render_it_is_handed(at_gate: AtGate, tmp_path):
    """``stop()`` — what ``MainWindow.closeEvent`` still calls — works on the new pair.

    Its old callers keep working: it clears the waiting request, cancels the render through
    its token and waits for the thread.  What it now also does is refuse anything later, and
    a wait that times out keeps the live thread instead of letting go of it.
    """
    controller, gate, notes, owned, generation = at_gate
    gate.calls[0].release()
    controller.stop()
    assert not owned.isRunning(), "stop() returned with the render thread still running"
    assert controller.running is False
    assert controller.join(0) is True
    assert controller.start(_stub_job(tmp_path / "after.mp4")) == 0, (
        "a window that has stopped its preview could be given another render"
    )
    drain_signals()
    assert notes == [("cancelled", generation)], notes
