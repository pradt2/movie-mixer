"""``StreamPreviewController``'s stop/join contract (TASK_22a6).

What is under test is the **controller**: an owner can ask it to stop and get a truthful
answer about what it still owns — the extraction thread, the ``ffmpeg`` child inside it, the
one waiting request, and the output file the pass in flight claimed — without depending on
the GUI event loop.  The preview rules themselves (newest request wins, a source switch or
stop or New abandons the answer, which answer may be attached to which source, and that a
stopped pass is its own outcome) belong to ``tests/test_source_preview_async.py`` and are
not re-proved here.

This controller is the one member of the TASK_22a family that **hands a file over**.  The
still, step, relink and preview controllers either answer with bytes or publish into a cache
that owns its own files; here the answer *is* a path, and it becomes the viewer's file the
moment it is handed over.  That is what makes the filesystem half of the contract the point
of this file rather than a footnote:

* **What the stop owns.**  A request that has not started owns nothing, so clearing the
  waiting slot deletes nothing.  A pass that honours its token removes its own output
  itself, in ``media/extractor.py`` (TASK_17c/TASK_19e).  A pass that answers anyway —
  the honest race, already past its deadline — is decided **on its own thread, before that
  thread is allowed to end**: once the controller has been asked to stop the answer is
  refused and what that request owns is released through ``release_preview``, its own file
  plus its own ``ve_preview_*`` directory once empty.  That is why the file is gone when
  ``join`` returns ``True`` without a single event-loop turn having been pumped.
* **What the stop never owns.**  The answer that was handed over **before** the stop has
  become its owner's file, and the file a player is showing is exactly such a file: each
  request claims its own exclusively-created name, so the output released here can never be
  the one on screen.  ``release_preview`` takes nothing else either — never a directory it
  was handed, and never a file another request made.  So the preview the viewer is holding,
  a caller-supplied ``out_dir`` with a file in it, and the imported film all have to come
  through the stop unchanged, and that is measured here, not assumed.

Why the checks are shaped like this.

* **The gate.**  ``tests/test_source_preview_async.GatedExtraction`` replaces the extraction
  **on the worker thread** with a pass standing at an event only this file opens, and with
  ``owns_dir`` on it claims its output inside a unique ``ve_preview_*`` directory exactly as
  the real extractor does when handed none — so "this request owns exactly this file and
  this directory" is a fact the test can enumerate.  While that gate is closed the worker
  provably cannot exit, which is what makes "the stop did not wait" (bound: 1 s, against a
  gate held for as long as this file likes, up to 60 s), "a short join is false" and "the
  thread is still owned" measurable rather than a matter of timing.
* **The real child.**  One check leaves the seam out entirely and drives the **real**
  extractor against the hanging fake ``ffmpeg`` of ``tests/test_picture_cancellation.py``
  (the extractor's call has no ``-f rawvideo``, so its role there is ``ffmpeg_other``) with
  ``tempfile.tempdir`` pointed at a directory this test lists.  The child's own reported pid
  answers ``os.kill`` while the pass runs and raises ``ProcessLookupError`` after a ``True``
  join (terminated **and** reaped, not a zombie), ``/proc/self/task/*/children`` is empty, no
  ``process-runner-*`` thread outlives the join, and the one ``ve_preview_*`` directory that
  existed while the child ran does not exist afterwards.  ``StreamPreviewThread`` is a native
  Qt thread, so its liveness is read from ``isRunning()``/``isFinished()`` on the object the
  controller started, which is why the fixtures keep it.
* **The player.**  One check runs through a real window, a real three-stream fixture and a
  preview that is really on the player, because "the extraction the player is using survives
  the stop" is only a claim if something is using it.

Nothing here sleeps and hopes: every wait is on a gate this file owns, on the child's own pid
report, or on ``join``'s own timeout.  None of it is a statement about how a preview looks or
sounds to a person, and none of it is a statement about a real window closing (that is
TASK_22b/22c).
"""

from __future__ import annotations

import hashlib
import tempfile
import threading
import time
from fractions import Fraction
from pathlib import Path
from typing import NamedTuple

import pytest
from PySide6.QtCore import QCoreApplication

from gui_helpers import install_document
from media_fixtures import HAS_FFMPEG, make_mixed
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
from test_source_preview_async import (
    GatedExtraction,
    attach_one,
    composition,
    preview_files,
    probed_asset,
    settle,
)
from video_editor.media.extractor import extract_stream_window
from video_editor.ui import preview_worker
from video_editor.ui.main_window import MainWindow
from video_editor.ui.preview_worker import StreamPreviewController, StreamPreviewJob

F = Fraction

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="requires ffmpeg fixtures")

#: ``request_stop()`` must not wait.  Derived, not copied: the gated extraction stands at a
#: gate for up to 60 s unless this file opens it, so any implementation that waits for the
#: pass waits far longer than this.
STOP_MUST_NOT_WAIT_SECONDS = 1.0
#: How long the gated extraction may be held before this file calls it broken.
GATE_TIMEOUT_SECONDS = 60
#: A cancelled ``SIGTERM``-obedient fake tool is answered by the TASK_13 runner in about
#: 0.02 s polling + 1.3 ms death + millisecond joins, so this is its documented worst path
#: (0.02 poll + 2.0 grace + 2.0 join ≈ 4.02 s) with margin.
JOIN_BOUND_SECONDS_MS = 30_000
#: the role the fake tool gives to the extractor's one ``ffmpeg`` call
EXTRACT_ROLE = "ffmpeg_other"


@pytest.fixture(autouse=True)
def _nothing_outlives_the_test():
    """The guard ``tests/test_picture_cancellation.py`` uses, applied to these checks too."""
    yield
    assert live_runner_threads() == [], "a subprocess runner thread outlived its extraction"
    assert live_children() == set(), f"child processes outlived the extraction: {live_children()}"


@pytest.fixture
def film(tmp_path) -> Path:
    """One real 6 s film: stream 0 picture, stream 1 440 Hz, stream 2 880 Hz.

    The extractor is what is being stopped, so the media only has to be real: a preview cut
    from it is a file whose size and digest can be compared before and after.
    """
    return make_mixed(tmp_path)


def job_for(
    film: Path, generation: int, token: threading.Event, *, stream_index: int = 1
) -> StreamPreviewJob:
    """The same snapshot the viewer builds: one stream, one interval, one own token.

    ``identity`` is left out because nothing here attaches an answer to a player: the
    identity check is the viewer's decision, already proved in
    ``tests/test_source_preview_async.py``.
    """
    return StreamPreviewJob(
        generation=generation,
        asset_id="mixed",
        path=film,
        identity=None,
        stream_index=stream_index,
        kind="audio",
        start=F(0),
        duration=F(6),
        token=token,
    )


def watch(controller: StreamPreviewController, notes: list[str]) -> None:
    """Record the controller's three terminal notifications in the order an owner hears them.

    These are the only notifications the public API has, so a count here *is* the
    "at most one terminal notification, exactly one where it is promised" measurement.
    """
    controller.finished.connect(lambda generation, _result: notes.append(f"finished:{generation}"))
    controller.failed.connect(lambda generation: notes.append(f"failed:{generation}"))
    controller.cancelled.connect(lambda generation: notes.append(f"cancelled:{generation}"))


@pytest.fixture
def extract_controller(qapp_instance):
    """One controller, watched the way an owner watches it, and the notes it delivered."""
    controller = StreamPreviewController()
    notes: list[str] = []
    watch(controller, notes)
    return controller, notes


@pytest.fixture
def preview_gate(tmp_path, monkeypatch) -> GatedExtraction:
    """``preview_worker.extract_stream_window`` replaced by a pass at a gate this file owns.

    ``owns_dir`` is on for the whole file: every answer then claims its output inside a
    unique ``ve_preview_*`` directory of its own, which is what the real extractor does when
    it is handed none, so "only what this request owned is gone" is enumerable.

    Its own last line opens the gate, as a last resort only.  A pass left standing at a closed
    gate cannot end, and a running ``QThread`` whose controller is collected aborts the process
    (``QObject::~QObject`` → ``qFatal``) after pytest has printed its results, so no check may
    be able to leave one.  ``clean_gated_exit`` still stops the request **first**, which is the
    ordering that carries meaning; this line only makes the accident survivable.
    """
    seam = GatedExtraction(tmp_path / "stream-previews", real=extract_stream_window)
    seam.owns_dir = True
    monkeypatch.setattr(preview_worker, "extract_stream_window", seam)
    try:
        yield seam
    finally:
        seam.gate.set()


@pytest.fixture
def clean_exit(extract_controller):
    """The last line of every check that started work, using only the pre-task public surface.

    Deliberately ``cancel_all()`` + ``wait_finished()`` rather than the pair under test, so a
    run before the fix fails at the assertion it means to make instead of abandoning a
    running ``QThread`` for Qt to abort on.
    """
    controller, _notes = extract_controller
    try:
        yield
    finally:
        controller.cancel_all()
        controller.wait_finished(10_000)


@pytest.fixture
def clean_gated_exit(clean_exit, extract_controller, preview_gate: GatedExtraction):
    """The same last line for a check holding a gate: token first, then the gate, then wait.

    That order is the point — the token is set before the pass may continue, so a stopped
    request can never produce its output on the way out of the test, and no extraction thread
    is left parked at a gate nobody will open.
    """
    try:
        yield
    finally:
        controller, _notes = extract_controller
        controller.cancel_all()
        preview_gate.gate.set()
        controller.wait_finished(10_000)


class AtGate(NamedTuple):
    """One accepted extraction, standing inside the seam at a gate, plus what is measured."""

    controller: StreamPreviewController
    seam: GatedExtraction
    notes: list[str]
    #: the ``QThread`` this controller started, kept so its liveness is still measurable
    #: after the controller has let go of it (``_thread`` is the only handle to it)
    owned_thread: object
    film: Path
    #: the request this controller accepted, and the token its owner holds too
    job: StreamPreviewJob
    token: threading.Event


@pytest.fixture
def at_gate(
    clean_gated_exit, extract_controller, preview_gate: GatedExtraction, film: Path
) -> AtGate:
    """A controller with one live extraction blocked inside the extractor at a gate.

    It asks for the cleanup fixtures rather than leaving them to the test signature: this
    fixture itself fails on a controller that has no ``request_stop`` yet, and pytest does not
    set up the fixtures named after one that errored, so a pass would be left at a closed gate.
    ``clean_gated_exit`` is a dependency, so it is always standing by to stop the request.

    Acceptance is read from the seam reaching its gate, not from what ``start()`` returns: the
    old ``start()`` answers ``None`` and the new one answers ``True``, and which of those is
    true is not what this fixture is for.
    """
    controller, notes = extract_controller
    token = threading.Event()
    job = job_for(film, 1, token)
    controller.start(job)
    assert preview_gate.entered.wait(GATE_TIMEOUT_SECONDS), "the extraction never reached the gate"
    owned = controller._thread  # the only handle to the Qt thread this controller started
    assert owned is not None and owned.isRunning(), "the owned thread is not running"
    return AtGate(controller, preview_gate, notes, owned, film, job, token)


def drain_signals(times: int = 5) -> None:
    """Let queued cross-thread signals reach their slots.

    ``join`` deliberately does not deliver them, so a check that counts notifications has to
    pump the way ``wait_finished`` always has.
    """
    app = QCoreApplication.instance()
    assert app is not None, "the signal-delivery check needs the application"
    for _ in range(times):
        app.processEvents()


def digest(path: Path) -> str:
    """The bytes of a media file, so "the stop changed no media" is measurable."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------- the stop request


def test_request_stop_never_waits_and_a_short_join_reports_false(at_gate: AtGate):
    """Acceptance 1: blocked pass, stopped, and a join that honestly says False."""
    scene = at_gate
    controller, seam, notes, owned = scene.controller, scene.seam, scene.notes, scene.owned_thread

    started = time.monotonic()
    controller.request_stop()
    elapsed = time.monotonic() - started

    # It did not wait: the worker is standing inside a gate only this test can open, so it
    # cannot have finished, and cannot have been destroyed, in that interval.
    assert elapsed < STOP_MUST_NOT_WAIT_SECONDS, f"request_stop() waited {elapsed:.3f} s"
    print(f"request_stop() returned in {elapsed * 1000:.1f} ms with the gate still closed")
    assert not seam.gate.is_set(), "the stop opened the gate it was waiting on"
    assert owned.isRunning(), "request_stop() waited for (or destroyed) the owned thread"
    assert controller.running is True, "the live request was dropped while it was still live"

    # The cancellation reached the live request: the token its own call was handed is set, and
    # it is the token this owner holds.
    assert seam.tokens == [scene.token], "the extraction was handed someone else's token"
    assert scene.token.is_set(), "the running extraction was never asked to stop"
    assert controller.stopping is True, "the controller still says it is open"

    # A new submission is refused before anything is queued or started.
    refused = job_for(scene.film, 2, threading.Event())
    assert controller.start(refused) is False, "a stopped controller accepted a new request"
    assert seam.tokens == [scene.token], f"a stopped controller started {len(seam.tokens)} passes"
    assert controller._waiting is None, "a refused submission took the waiting slot"
    assert controller.running is True  # still the one live request, nothing new
    assert controller._thread is owned, "a refused submission replaced the owned thread"

    # A short join reports False and keeps what it owns.
    assert controller.join(200) is False, "join said True with the pass still at the gate"
    assert controller.running is True, "a timed-out join abandoned the live request"
    assert controller._thread is owned, "the owned thread was released while still running"
    assert owned.isRunning(), "a timed-out join destroyed the owned thread"
    assert seam.created == [], "a timed-out join waited for (or forced) the answer"
    assert notes == [], f"a still-pending extraction delivered {notes}"


def test_a_join_implies_the_stop_and_delivers_nothing(at_gate: AtGate):
    """``join`` asks for the stop and proves the work stopped; it delivers nothing itself."""
    scene = at_gate
    assert scene.controller.join(200) is False  # gate closed, token set by ``join`` itself
    assert scene.token.is_set(), "join did not pass the stop on to the live request"
    assert scene.controller.running is True, "a timed-out join let go of the live request"
    assert scene.controller._thread is scene.owned_thread
    assert scene.notes == [], f"a timed-out join delivered {scene.notes}"


def test_join_refuses_an_unusable_timeout_before_it_stops_anything(
    extract_controller, preview_gate: GatedExtraction, film: Path, clean_gated_exit
):
    """A bad ``timeout_ms`` is a ``ValueError``, and it asks nothing to stop."""
    controller, notes = extract_controller
    for bad in (-1, True, False, 1.5, "1000", None):
        with pytest.raises(ValueError):
            controller.join(bad)

    # Nothing was stopped and nothing was started by the refusal, so work is still accepted.
    assert controller.stopping is False, "a refused join stopped the controller"
    assert controller.running is False
    assert preview_gate.tokens == [], "a refused join started an extraction"
    token = threading.Event()
    assert controller.start(job_for(film, 1, token)) is True
    assert preview_gate.entered.wait(GATE_TIMEOUT_SECONDS), "the extraction never reached the gate"

    # and a following stop does reach that request
    controller.request_stop()
    assert preview_gate.tokens == [token] and token.is_set(), "the stop missed the request it named"
    preview_gate.gate.set()
    assert controller.join(JOIN_BOUND_SECONDS_MS) is True
    assert controller.running is False
    drain_signals()
    assert notes == ["cancelled:1"], notes


def test_a_controller_that_never_extracted_joins_at_once_and_stays_shut(
    extract_controller, preview_gate: GatedExtraction, film: Path, clean_exit
):
    """Idempotent stop, a thread that was never started, and a shut controller."""
    controller, notes = extract_controller
    before = sorted(thread.name for thread in threading.enumerate())

    controller.request_stop()
    controller.request_stop()
    assert controller.join(0) is True, "a controller that never extracted owned something"
    assert controller.running is False and controller.stopping is True

    assert controller.start(job_for(film, 1, threading.Event())) is False
    assert controller.join(0) is True
    assert preview_gate.tokens == [], "a refused request reached the extractor"
    assert notes == [], f"a request that never started answered: {notes}"
    assert live_runner_threads() == []
    assert live_children() == set()
    left = sorted(thread.name for thread in threading.enumerate())
    appeared = set(left) - set(before)
    assert not appeared, f"threads appeared out of an empty controller: {appeared}"


# ------------------------------------------------- released barrier: joined and empty


def test_join_after_the_barrier_is_true_and_the_late_answer_releases_what_it_owns(
    at_gate: AtGate
):
    """Acceptance 2: release the barrier, and nothing is owned, said or left twice."""
    scene = at_gate
    controller, seam, notes, owned = (
        scene.controller,
        scene.seam,
        scene.notes,
        scene.owned_thread,
    )
    controller.request_stop()
    assert controller.join(200) is False  # the barrier still holds it

    seam.gate.set()  # the barrier the acceptance names
    assert controller.join(JOIN_BOUND_SECONDS_MS) is True, "the join did not see the pass end"

    # Repeated stop/join is safe and answers the same way.
    controller.request_stop()
    controller.request_stop()
    assert controller.join(0) is True
    assert controller.join(0) is True
    assert controller.running is False

    # No owned thread remains: the Qt thread measured on its own object, and nothing that
    # ``threading.enumerate()`` can see outlived the join.
    assert not owned.isRunning(), "the extraction thread outlived a True join"
    assert owned.isFinished(), "the owned thread never reported finishing"
    assert live_runner_threads() == [], live_runner_threads()
    assert live_children() == set(), live_children()

    # The pass answered successfully **after** the stop — the honest race — so its answer was
    # refused and its own output released, on its own thread, before that thread ended: no
    # event loop has been pumped since the stop, and both are already gone.
    late, late_dir = seam.created[-1], seam.owned_dirs[-1]
    assert late_dir is not None and late.parent == late_dir
    assert not late.exists(), "the refused answer left its owned output file on disk"
    assert not late_dir.exists(), "the refused answer left its owned ve_preview_* directory"

    # ``join`` itself delivered nothing, and the one accepted request then answered exactly
    # once, with the stopped request's own notification.
    assert notes == [], f"join delivered {notes} itself"
    drain_signals()
    assert notes == ["cancelled:1"], notes


def test_a_stopped_controller_terminates_and_reaps_the_real_child_it_owns(
    extract_controller, hanging_ffmpeg: FakeTools, film: Path, system_temp: Path, clean_exit
):
    """The owned ``ffmpeg`` child is terminated and reaped, its output and nothing else go."""
    controller, notes = extract_controller
    tools = hanging_ffmpeg
    media_before = digest(film)

    token = threading.Event()
    assert controller.start(job_for(film, 1, token)) is True
    pid = tools.wait_for_call(EXTRACT_ROLE)
    assert pid_alive(pid), f"the extraction child pid {pid} was not there while it ran"
    owned = controller._thread  # the only handle to the Qt thread this controller started
    assert owned is not None and owned.isRunning()

    # this call made exactly one owned directory, and its output file is inside it
    made = sorted(path.name for path in system_temp.glob("ve_preview_*"))
    assert len(made) == 1, f"the extraction made {made} in the directory it owns none of"
    claimed = list((system_temp / made[0]).glob("stream_1_*"))
    assert len(claimed) == 1, "the request claimed no output of its own"

    started = time.monotonic()
    controller.request_stop()
    elapsed = time.monotonic() - started
    assert elapsed < STOP_MUST_NOT_WAIT_SECONDS, f"request_stop() waited {elapsed:.3f} s"
    assert owned.isRunning(), "request_stop() waited for the extraction thread"
    assert token.is_set(), "the child was asked to stop through something other than its token"
    # the runner honours that token: the child is gone inside its own documented bound
    gone_in = wait_until_gone(pid, CHILD_GONE_BOUND_SECONDS)
    print(f"the extraction child was gone {gone_in * 1000:.1f} ms after the stop")

    assert controller.join(JOIN_BOUND_SECONDS_MS) is True, "the extraction child outlived the join"

    # terminated and reaped, not merely abandoned
    assert_reaped(pid)
    assert live_children() == set(), live_children()
    assert live_runner_threads() == [], live_runner_threads()
    assert not owned.isRunning(), "the extraction thread outlived a True join"
    assert controller.running is False
    assert controller.join(0) is True
    assert tools.call_count(EXTRACT_ROLE) == 1, "one accepted request started more than one child"

    # A stopped pass leaves its own output and its own directory nowhere: the extractor's
    # cancellation path removed both (TASK_17c/TASK_19e).
    assert list(system_temp.glob("ve_preview_*")) == [], (
        "the cancelled extraction left its owned output or directory behind"
    )

    # an extraction reads the film; it never rewrites or removes it
    assert digest(film) == media_before

    drain_signals()
    assert notes == ["cancelled:1"], notes


def test_a_dropped_pending_request_and_a_refusal_answer_nothing(
    at_gate: AtGate
):
    """The other half of "at most one terminal notification": dropped and refused say nothing."""
    scene = at_gate
    controller, seam, notes = scene.controller, scene.seam, scene.notes

    # Accepted into the one waiting slot, which is the old supersede behaviour: the pass in
    # flight is stopped and this request waits for its thread to end.
    waiting = job_for(scene.film, 2, threading.Event())
    assert controller.start(waiting) is True, "the follow-up request was refused"
    assert controller._waiting is waiting, "the newer request did not take the waiting slot"
    assert scene.token.is_set(), "a superseding request left the pass in flight running"
    assert seam.tokens == [scene.token], "the waiting request started its own extraction"

    controller.request_stop()
    assert controller._waiting is None, "the stop left a pending extraction queued"

    # Refused because the controller has been asked to stop (new).
    refused = job_for(scene.film, 3, threading.Event())
    assert controller.start(refused) is False, "a stopped controller accepted a request"
    assert seam.tokens == [scene.token], f"the refusals started {len(seam.tokens)} extractions"

    seam.gate.set()
    assert controller.join(JOIN_BOUND_SECONDS_MS) is True
    assert not scene.owned_thread.isRunning()
    drain_signals()
    # the cleared request never started, even with the loop running and its predecessor gone,
    # and neither it nor the refusal answered at all
    assert seam.tokens == [scene.token], "the pending extraction the stop cleared started anyway"
    assert len(seam.created) == 1, f"more than the one live request produced output: {seam.created}"
    assert notes == ["cancelled:1"], notes


# ------------------------------------------------ a stopped controller and the viewer's file


@pytest.fixture
def preview_scene(qapp_instance, tmp_path, monkeypatch):
    """A window holding one real three-stream film, with the gated extraction in place.

    Owned ``ve_preview_*`` directories are on, and the directory the seam is handed holds a
    sentinel file: that is what "only what this request owned went" measures, exactly as in
    ``tests/test_source_preview_async.py``'s TASK_19e checks.
    """
    monkeypatch.setenv("VIDEO_EDITOR_PREVIEW_DIR", str(tmp_path / "composition-previews"))
    monkeypatch.setenv("VIDEO_EDITOR_RECOVERY_DIR", str(tmp_path / "recovery"))
    monkeypatch.setenv("VIDEO_EDITOR_AUTOSAVE_SECONDS", "0")
    film = make_mixed(tmp_path)
    window = MainWindow()
    install_document(window, composition(), (probed_asset(film),))
    window.show()
    qapp_instance.processEvents()
    seam = GatedExtraction(tmp_path / "stream-previews", real=extract_stream_window)
    seam.owns_dir = True
    monkeypatch.setattr(preview_worker, "extract_stream_window", seam)
    try:
        yield window, film, seam
    finally:
        seam.gate.set()
        controller = window.source_viewer.stream_preview_controller
        controller.cancel_all()  # the owner-side call that exists today
        controller.wait_finished(10_000)
        window.close()


def test_the_preview_the_player_is_showing_survives_the_stop(
    preview_scene, qapp_instance
):
    """The stop releases its own stale output and reaches nothing that is in use."""
    window, film, seam = preview_scene
    viewer = window.source_viewer
    controller = viewer.stream_preview_controller
    asset = window.session.document.assets[0]
    viewer.set_source(asset, asset.metadata.stream(1))
    film_before = (film.stat().st_size, digest(film))

    seam.out_dir.mkdir(parents=True, exist_ok=True)
    sentinel = seam.out_dir / "caller-file.txt"
    sentinel.write_text("a file in a directory the caller supplied\n", encoding="utf-8")

    # the preview the player is really showing, with its own owned file and directory
    shown = attach_one(window, seam, qapp_instance)
    shown_dir = viewer.preview.owned_dir
    assert shown_dir is not None and shown_dir.name.startswith("ve_preview_")
    assert shown.is_file() and shown_dir.is_dir()
    assert viewer.player.source().toLocalFile() == str(shown)

    # a second request, standing at the gate
    seam.gate.clear()
    viewer.preview_button.click()
    settle(qapp_instance, lambda: len(seam.tokens) == 2)
    pending_token = seam.tokens[-1]

    started = time.monotonic()
    controller.request_stop()
    elapsed = time.monotonic() - started
    assert elapsed < STOP_MUST_NOT_WAIT_SECONDS, f"request_stop() waited {elapsed:.3f} s"
    assert pending_token.is_set(), "the stop missed the extraction that was live"
    assert controller.join(200) is False  # still at the gate

    seam.gate.set()
    assert controller.join(JOIN_BOUND_SECONDS_MS) is True
    late, late_dir = seam.created[-1], seam.owned_dirs[-1]
    assert late_dir is not None and late.parent == late_dir
    assert not late.exists(), "the stopped request's own output file survived the stop"
    assert not late_dir.exists(), "the stopped request's own ve_preview_* directory survived"

    # everything this controller does not own is exactly where it was
    assert shown.is_file() and shown_dir.is_dir(), (
        "the stop removed the preview file or directory the player is showing"
    )
    assert viewer.preview is not None and viewer.preview.path == shown
    assert viewer.player.source().toLocalFile() == str(shown)
    # one preview file is left anywhere under the directory the seam was handed, and it is
    # the one being played; with ``owns_dir`` on it lives inside that request's own
    # ``ve_preview_*`` directory, not loose in the caller's
    assert preview_files(shown_dir) == [shown.name]
    assert sorted(path.name for path in seam.out_dir.rglob("stream_*")) == [shown.name], (
        "a preview file other than the one being played survived the stop"
    )
    assert seam.out_dir.is_dir(), "a directory the caller supplied was removed"
    assert sentinel.read_text(encoding="utf-8") == (
        "a file in a directory the caller supplied\n"
    ), "the stop changed a file in a directory the caller supplied"
    assert [path.name for path in seam.out_dir.glob("ve_preview_*")] == [shown_dir.name], (
        "an owned ve_preview_* directory outlived the preview that made it"
    )
    assert film.is_file() and (film.stat().st_size, digest(film)) == film_before, (
        "the imported media changed while its extraction was stopped"
    )

    # the stopped request still reaches the viewer's own handling of a stopped request, once
    drain_signals()
    assert viewer._preview_request is None, "the viewer kept a request whose pass was stopped"

    # and this viewer's controller is shut for good: nothing further is queued or started
    assert controller.start(job_for(film, 9, threading.Event())) is False
    assert len(seam.tokens) == 2, "a request refused after the stop reached the extractor"
    assert controller.running is False and controller.join(0) is True


# ---------------------------------------------- the answers the public API does promise


def test_an_answer_handed_over_before_the_stop_is_delivered_exactly_once_and_keeps_its_file(
    extract_controller, preview_gate: GatedExtraction, film: Path, qapp_instance, clean_exit
):
    """The "exactly one where the public API promises it" case, from the accepted side.

    Nothing is gated: the pass answers while the controller is still open, so the handover
    happened and that output is the owner's from then on.  Exactly one ``finished`` arrives,
    and neither the stop nor the join after it touches the file it names.
    """
    controller, notes = extract_controller
    preview_gate.gate.set()
    assert controller.start(job_for(film, 1, threading.Event())) is True
    settle(qapp_instance, lambda: notes == ["finished:1"])
    kept, kept_dir = preview_gate.created[-1], preview_gate.owned_dirs[-1]
    assert kept_dir is not None and kept.parent == kept_dir
    assert kept.is_file() and kept_dir.is_dir()

    controller.request_stop()
    assert controller.join(JOIN_BOUND_SECONDS_MS) is True
    controller.request_stop()
    assert controller.join(0) is True
    assert controller.running is False

    drain_signals()
    assert notes == ["finished:1"], notes
    assert kept.is_file() and kept_dir.is_dir(), (
        "the stop released output its owner had already been handed"
    )


def test_the_ordinary_cancel_and_cancel_all_still_leave_the_controller_open(
    extract_controller, preview_gate: GatedExtraction, film: Path, qapp_instance, clean_gated_exit
):
    """The old public callers keep their meaning: they stop a request, not the controller."""
    controller, notes = extract_controller
    first = threading.Event()
    assert controller.start(job_for(film, 1, first)) is True
    assert preview_gate.entered.wait(GATE_TIMEOUT_SECONDS)

    controller.cancel()
    controller.cancel_all()
    assert first.is_set(), "cancel_all() stopped reaching the request's own token"
    assert controller.stopping is False, "cancel_all() shut the controller"
    assert controller.running is True

    preview_gate.gate.set()  # the abandoned pass answers, and is handed over as before
    settle(qapp_instance, lambda: not controller.running)
    drain_signals()
    assert notes == ["finished:1"], notes

    # still open for the next request, and that one is answered too
    assert controller.start(job_for(film, 2, threading.Event())) is True
    settle(qapp_instance, lambda: len(preview_gate.created) == 2)
    settle(qapp_instance, lambda: notes == ["finished:1", "finished:2"])
    assert controller.stopping is False

    # only the stop is one-way
    controller.request_stop()
    assert controller.start(job_for(film, 3, threading.Event())) is False
    assert controller.join(JOIN_BOUND_SECONDS_MS) is True
    drain_signals()
    assert notes == ["finished:1", "finished:2"], notes
    assert len(preview_gate.tokens) == 2, "a request refused after the stop reached the extractor"


# ------------------------------------------------------------- the real child fixtures


@pytest.fixture
def system_temp(tmp_path, monkeypatch) -> Path:
    """A directory this test can list, standing in for the one the real extractor writes to.

    ``extract_stream_window`` is handed no ``out_dir``, so it makes its own unique
    ``ve_preview_*`` directory in the system temporary directory; pointing that at a directory
    of this check's is what turns "no owned output survived the stop" into a listing.
    """
    root = tmp_path / "system-temp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


@pytest.fixture
def hanging_ffmpeg(film: Path, tmp_path, monkeypatch) -> FakeTools:
    """``ffmpeg``/``ffprobe`` on ``PATH`` whose extraction role hangs for 60 s.

    The film is built first, by the real tools (that is what the ``film`` dependency is
    for): only the extraction's own child is stood in for, and a role that hangs makes
    "this child exists" countable from the child's own pid report.
    """
    tools = FakeTools(tmp_path)
    tools.install(monkeypatch, {EXTRACT_ROLE: "hang"})
    return tools
