"""``RelinkController``'s stop/join contract (TASK_22a5).

What is under test is the **controller**: an owner can ask it to stop and get a truthful
answer about what it still owns — the probe thread, the ``ffprobe`` child inside it, and the
request whose file has not been read yet — without depending on the GUI event loop.  The
relink rules themselves (what a plan may name, which answer belongs to which session and
document, and that a stopped probe is its own outcome) belong to ``tests/test_relink_async.py``
and ``tests/test_project_relink.py`` and are not re-proved here.

Unlike the render and preview controllers (TASK_22a1, TASK_22a2), this one keeps no queue:
``start`` refused a second request while one was live before this task, and still does, so
there is no waiting job list to drain.  "Pending" here therefore means the request whose
thread has started **without having read a byte yet** — exactly the state the gate below holds
it in — and the same per-request token closes it, because ``media.process.run_process``
refuses to launch a child for a token that is already set.  Unlike the still and source-step
controllers (TASK_22a3, TASK_22a4) the thread is **not** persistent: one request, one
``QThread``, so a controller that never probed owns no thread at all and ``join`` has nothing
to wait for.

Why the checks are shaped like this.

* **The gate.**  ``tests/test_relink_async.GatedProbe`` replaces the probe **on the worker
  thread** with the real probe standing at an event only this file opens, so "this request is
  in flight and has read nothing" is a state this file creates rather than a timing it hopes
  for.  The token that gate was handed is the measurement of "the stop reached the live
  request", and while that gate is closed the worker provably cannot exit — which is what
  makes "the stop did not wait" (bound: 1 s, against a gate held for as long as this file
  likes), "a short join is false" and "the thread is still owned" measurable.
* **The real child.**  The hanging fake ``ffprobe`` of ``tests/test_picture_cancellation.py``
  goes on ``PATH`` for every check here (a full ``-show_format -show_streams`` read is that
  tool's ``other`` role), so child liveness is asserted directly: the pid the child reports for
  itself answers ``os.kill`` while the probe runs and raises ``ProcessLookupError`` after a
  ``True`` join (terminated **and** reaped, not a zombie), ``/proc/self/task/*/children`` is
  empty, and no ``process-runner-*`` thread outlives the join.  In the gated checks the same
  fake proves the opposite half: a request stopped before it read the file starts **no** child
  at all.  ``RelinkProbeThread`` is a native Qt thread, so its liveness is read from
  ``isRunning()`` on the object the controller started, which is why the fixture keeps it.
* **The document.**  The controller never sees a document — applying is the window's decision
  — so the invariant is measured through the one route that *does* change anything: the plan
  answer is handed to ``RelinkDocumentCommand``, the transaction ``ui/main_window.py`` applies
  on its own thread.  With that hook live, "a stopped relink left the saved project bytes, the
  catalogue and the history exactly as they were" is a claim about a document that would have
  changed, and the last check shows that hook really does change it for an accepted probe.
* **Media is never touched.**  Both films are real generated fixtures whose digest is taken
  before the relink is asked for and after it is stopped; relinking re-points a record and must
  not rewrite or remove either file.

Nothing here sleeps and hopes: every wait is on a gate this file owns, on the child's own pid
report, or on ``join``'s own timeout.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from fractions import Fraction
from pathlib import Path
from typing import NamedTuple

import pytest
from PySide6.QtCore import QCoreApplication

from gui_helpers import media_record
from media_fixtures import HAS_FFMPEG, make_colour_steps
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
from test_relink_async import GatedProbe, composition
from video_editor.core.commands import MoveClipCommand
from video_editor.media.assets import Asset
from video_editor.project import serialize, storage
from video_editor.project.document import (
    DocumentSession,
    EditorDocument,
    RelinkDocumentCommand,
)
from video_editor.ui import relink_worker
from video_editor.ui.relink_worker import RelinkController, RelinkJob

F = Fraction

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="requires ffmpeg fixtures")

#: ``request_stop()`` must not wait.  Derived, not copied: the gated probe stands at a gate
#: for up to 60 s unless this file opens it, so any implementation that waits for the request
#: waits far longer than this.
STOP_MUST_NOT_WAIT_SECONDS = 1.0
#: How long the gated probe may be held before this file calls it broken.
GATE_TIMEOUT_SECONDS = 60
#: A cancelled ``SIGTERM``-obedient fake tool is answered by the TASK_13 runner in about
#: 0.02 s polling + 1.3 ms death + millisecond joins, so this is its documented worst path
#: (0.02 poll + 2.0 grace + 2.0 join ≈ 4.02 s) with margin.
JOIN_BOUND_SECONDS_MS = 30_000


@pytest.fixture(autouse=True)
def _nothing_outlives_the_test():
    """The guard ``tests/test_picture_cancellation.py`` uses, applied to these checks too."""
    yield
    assert live_runner_threads() == [], "a subprocess runner thread outlived its relink"
    assert live_children() == set(), f"child processes outlived the relink: {live_children()}"


class CountingProbe(GatedProbe):
    """TASK_18b's gate, plus a log of every call, so a refusal is something one can count.

    Nothing about when the probe may start or what it answers changes: the calls are only
    recorded.  ``GatedProbe`` keeps one entry Event and the newest token, which cannot show "a
    refused submission started no probe" or "one accepted request started one probe child".
    """

    def __init__(self, real_probe, answer: str = "probed") -> None:
        super().__init__(real_probe, answer)
        self.calls: list[tuple[Path, threading.Event | None]] = []

    def __call__(self, path: Path, cancel: threading.Event | None = None):
        self.calls.append((Path(path), cancel))
        return super().__call__(path, cancel=cancel)


class Films(NamedTuple):
    """Two real films, the catalogue record of one, and the document that names it."""

    film: Path
    replacement: Path
    asset: Asset
    document: EditorDocument


@pytest.fixture
def films(tmp_path) -> Films:
    """A 6 s film, a second copy of it, and a one-clip composition that uses the first."""
    film = make_colour_steps(tmp_path)
    replacement = make_colour_steps(tmp_path, name="the-other-copy.mkv")
    asset = media_record(film, "steps")
    document = EditorDocument(project=composition(), assets=(asset,))
    return Films(film, replacement, asset, document)


@pytest.fixture
def session(films: Films) -> DocumentSession:
    """The document the relink is asked for, in the state a saved project would hold."""
    return DocumentSession(films.document)


@pytest.fixture
def hanging_probe(films: Films, tmp_path, monkeypatch) -> FakeTools:
    """``ffprobe``/``ffmpeg`` on ``PATH`` whose full-probe role hangs for 60 s.

    The films are built first, by the real tools: only the relink's own read is stood in for,
    and a role that hangs makes "this child exists" and "no child was ever launched" both
    countable from the child's own pid report.
    """
    tools = FakeTools(tmp_path)
    tools.install(monkeypatch, {"other": "hang"})
    return tools


@pytest.fixture
def probe_gate(monkeypatch, hanging_probe: FakeTools) -> CountingProbe:
    """The real probe, behind TASK_18b's gate, on top of that never-ending child.

    It has no teardown of its own: ``clean_gated_exit`` opens the gate, but only after the
    request's token is set, so no check can leave a worker parked or a child running.
    """
    gate = CountingProbe(relink_worker.probe_replacement)  # captured before the swap
    monkeypatch.setattr(relink_worker, "probe_replacement", gate)
    return gate


@pytest.fixture
def relink_controller(qapp_instance, session: DocumentSession):
    """One controller, watched the way an owner watches it, and the notes it delivered."""
    controller = RelinkController()
    notes: list[str] = []
    watch(controller, session, notes)
    return controller, notes


@pytest.fixture
def clean_exit(relink_controller):
    """The last line of every check that started work, using only today's public surface.

    Deliberately ``cancel()`` + ``wait_finished()`` rather than the pair under test, so a run
    before the fix fails at the assertion it means to make instead of abandoning a running
    ``QThread`` for Qt to abort on.
    """
    controller, _notes = relink_controller
    try:
        yield
    finally:
        controller.cancel()
        controller.wait_finished(10_000)


@pytest.fixture
def clean_gated_exit(clean_exit, relink_controller, probe_gate: CountingProbe):
    """The same last line for a check holding a gate: token first, then the gate, then wait.

    That order is the point — the token is set before the probe may continue, so a stopped
    request can never launch its child on the way out of the test, and no worker thread is
    left parked at a gate nobody will open.
    """
    try:
        yield
    finally:
        controller, _notes = relink_controller
        controller.cancel()
        probe_gate.release()
        controller.wait_finished(10_000)


def watch(controller: RelinkController, session: DocumentSession | None, notes: list[str]) -> None:
    """Connect the controller's answers to the one rule the relink path has.

    A plan becomes an edit through exactly one route — ``RelinkDocumentCommand``, which
    ``MainWindow._on_relink_finished`` applies on the window's own thread — and a refusal or a
    cancellation applies nothing.  With that hook live, the notification count is read where an
    owner reads it, and "the stopped relink changed nothing" is a claim about a document that
    *would* have changed had a plan come back.
    """

    def publish(_request_id: int, plan: object) -> None:
        notes.append("finished")
        if session is not None:
            session.apply(RelinkDocumentCommand(plan))

    controller.finished.connect(publish)
    controller.refused.connect(lambda _id, reason: notes.append(f"refused: {reason}"))
    controller.cancelled.connect(lambda _id: notes.append("cancelled"))


def job_for(
    films: Films, new_path: Path, request_id: int, token: threading.Event
) -> RelinkJob:
    """The same snapshot the window hands over: records exactly as they were when chosen."""
    project = films.document.project
    return RelinkJob(
        request_id=request_id,
        asset=films.asset,
        new_path=new_path,
        sources=tuple(s for s in project.sources if s.asset_id == films.asset.id),
        clips=project.clips,
        token=token,
    )


def saved_bytes(document: EditorDocument) -> bytes:
    """The document as a project file would hold it: JSON bytes, not object identity."""
    payload = storage.build_document(
        document.project, document.assets, serialize.Navigation(), "0.0-test", None
    )
    return json.dumps(payload, sort_keys=True).encode("utf-8")


def digest(path: Path) -> str:
    """The bytes of a media file, so "the probe changed no media" is measurable."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def drain_signals(times: int = 5) -> None:
    """Let queued cross-thread signals reach their slots.

    ``join`` deliberately does not deliver them, so a check that counts notifications has to
    pump the way ``wait_finished`` always has.
    """
    app = QCoreApplication.instance()
    assert app is not None, "the signal-delivery check needs the application"
    for _ in range(times):
        app.processEvents()


class AtGate(NamedTuple):
    """One accepted relink request, standing inside the probe, plus what the checks measure."""

    controller: RelinkController
    gate: CountingProbe
    #: the fake ``ffprobe`` on ``PATH``: a child that is launched is recorded by its own pid
    tools: FakeTools
    notes: list[str]
    #: the ``QThread`` this controller started, kept so its liveness is still measurable after
    #: the controller has let go of it (``_thread`` is the only handle to it)
    owned_thread: object
    session: DocumentSession
    films: Films
    #: the token this request carries, which is the window's handle too
    token: threading.Event
    #: the document, its saved bytes and its history at the instant the relink was asked for
    before_document: EditorDocument
    before_bytes: bytes
    before_history: tuple[bool, bool, bool]
    #: what one undo returns to, i.e. the only transaction in the history before the relink
    baseline: EditorDocument


@pytest.fixture
def at_gate(relink_controller, probe_gate: CountingProbe, hanging_probe: FakeTools,
            films: Films, session: DocumentSession) -> AtGate:
    """A controller with one live request blocked inside the probe at a gate."""
    controller, notes = relink_controller
    token = threading.Event()
    # one transaction already in the history before the relink is asked for, so an invented
    # second one would be visible, and there is something for undo to land back on
    baseline = session.document
    assert session.apply(MoveClipCommand("vid", output_start=F(1))), "the prior edit applied"
    before_document = session.document
    before_bytes = saved_bytes(before_document)
    before_history = (session.can_undo, session.can_redo, session.is_dirty)
    assert controller.start(job_for(films, films.replacement, 1, token)) is True, (
        "the relink request was refused"
    )
    assert probe_gate.entered.wait(GATE_TIMEOUT_SECONDS), "the probe never reached the gate"
    owned = controller._thread  # the only handle to the Qt thread this controller started
    assert owned is not None and owned.isRunning(), "the owned thread is not running"
    return AtGate(
        controller, probe_gate, hanging_probe, notes, owned, session, films, token,
        before_document, before_bytes, before_history, baseline,
    )


# ---------------------------------------------------------------- the stop request


def test_request_stop_never_waits_and_a_short_join_reports_false(
    at_gate: AtGate, clean_gated_exit
):
    """Acceptance 1: blocked probe, stopped, and a join that honestly says False."""
    scene = at_gate
    controller, gate, tools, notes = scene.controller, scene.gate, scene.tools, scene.notes
    owned = scene.owned_thread

    started = time.monotonic()
    controller.request_stop()
    elapsed = time.monotonic() - started

    # It did not wait: the worker is standing inside a gate only this test can open, so it
    # cannot have finished, and cannot have been destroyed, in that interval.
    assert elapsed < STOP_MUST_NOT_WAIT_SECONDS, f"request_stop() waited {elapsed:.3f} s"
    assert not gate.gate.is_set(), "the stop opened the gate it was waiting on"
    assert owned.isRunning(), "request_stop() waited for (or destroyed) the owned thread"
    assert controller.running is True, "the live request was dropped while it was still live"

    # The cancellation reached the live request: the token its own call was handed is set, and
    # it is the token this owner holds.
    assert gate.calls == [(scene.films.replacement, scene.token)], "the probe read another file"
    assert gate.calls[0][1].is_set(), "the running probe was never asked to stop"
    assert scene.token.is_set(), "the stop went somewhere other than the request's own token"
    assert controller.stopping is True, "the controller still says it is open"

    # Nothing had been read yet, and nothing may start now: the request's own pending intent is
    # closed rather than queued, so no ``ffprobe`` child exists.
    assert tools.call_count("other") == 0, "the stopped request read the file anyway"

    # A new submission is refused before anything is queued or started.
    refused = job_for(scene.films, scene.films.replacement, 2, threading.Event())
    assert controller.start(refused) is False, "a stopped controller accepted a new request"
    assert len(gate.calls) == 1, f"a stopped controller started {len(gate.calls)} probes"
    assert controller.running is True  # still the one live request, nothing new
    assert controller._thread is owned, "a refused submission replaced the owned thread"

    # A short join reports False and keeps what it owns.
    assert controller.join(200) is False, "join said True with the probe still at the gate"
    assert controller.running is True, "a timed-out join abandoned the live request"
    assert controller._thread is owned, "the owned thread was released while still running"
    assert owned.isRunning(), "the owned thread was destroyed by a timed-out join"
    assert notes == [], f"a still-pending relink delivered {notes}"
    assert tools.call_count("other") == 0, "a timed-out join went and read the file"


def test_a_join_implies_the_stop_and_delivers_nothing(at_gate: AtGate, clean_gated_exit):
    """``join`` asks for the stop and proves the work stopped; it delivers nothing itself."""
    scene = at_gate
    assert scene.controller.join(200) is False  # gate closed, token set by ``join`` itself
    assert scene.token.is_set(), "join did not pass the stop on to the live request"
    assert scene.controller.running is True, "a timed-out join let go of the live request"
    assert scene.notes == [], f"a timed-out join delivered {scene.notes}"


def test_join_refuses_an_unusable_timeout_before_it_stops_anything(
    relink_controller, probe_gate: CountingProbe, films: Films, clean_gated_exit
):
    """A bad ``timeout_ms`` is a ``ValueError``, and it asks nothing to stop."""
    controller, notes = relink_controller
    for bad in (-1, True, False, 1.5, "1000", None):
        with pytest.raises(ValueError):
            controller.join(bad)

    # Nothing was stopped and nothing was started by the refusal, so work is still accepted.
    assert controller.stopping is False, "a refused join stopped the controller"
    assert controller.running is False
    assert probe_gate.calls == [], "a refused join started a probe"
    assert controller.start(job_for(films, films.replacement, 1, threading.Event())) is True
    assert probe_gate.entered.wait(GATE_TIMEOUT_SECONDS), "the probe never reached the gate"

    # and a following stop does reach that request
    controller.request_stop()
    assert probe_gate.calls[0][1].is_set(), "the stop never reached the request it named"
    probe_gate.gate.set()
    assert controller.join(JOIN_BOUND_SECONDS_MS) is True
    assert controller.running is False
    drain_signals()
    assert notes == ["cancelled"], notes


def test_a_controller_that_never_probed_joins_at_once_and_stays_shut(
    relink_controller, films: Films, clean_exit
):
    """Idempotent stop, a thread that was never started, and a shut controller."""
    controller, notes = relink_controller
    before = sorted(thread.name for thread in threading.enumerate())

    controller.request_stop()
    controller.request_stop()
    assert controller.join(0) is True, "a controller that never probed owned something"
    assert controller.running is False and controller.stopping is True

    assert controller.start(job_for(films, films.replacement, 1, threading.Event())) is False
    assert controller.join(0) is True
    assert notes == [], f"a request that never started answered: {notes}"
    assert live_runner_threads() == []
    assert live_children() == set()
    left = sorted(thread.name for thread in threading.enumerate())
    appeared = set(left) - set(before)
    assert not appeared, f"threads appeared out of an empty controller: {appeared}"


# ------------------------------------------------- released barrier: joined and empty


def test_join_after_the_barrier_is_true_and_the_job_answers_exactly_once(
    at_gate: AtGate, clean_gated_exit
):
    """Acceptance 2: release the barrier, and nothing is owned or said twice."""
    scene = at_gate
    controller, gate, tools, notes, owned = (
        scene.controller,
        scene.gate,
        scene.tools,
        scene.notes,
        scene.owned_thread,
    )
    controller.request_stop()
    assert controller.join(200) is False  # the barrier still holds it

    gate.gate.set()  # the barrier the acceptance names
    assert controller.join(JOIN_BOUND_SECONDS_MS) is True, "the join did not see the probe end"

    # Repeated stop/join is safe and answers the same way.
    controller.request_stop()
    controller.request_stop()
    assert controller.join(0) is True
    assert controller.join(0) is True
    assert controller.running is False

    # The request itself ended exactly once, and as the cancellation the probe path already
    # reports: no plan, no refusal, and no outcome kind that did not exist before.
    assert len(gate.calls) == 1 and gate.calls[0][1] is scene.token
    assert tools.call_count("other") == 0, "a stopped request still read the file"

    # No owned thread remains: the Qt thread measured on its own object, and nothing that
    # ``threading.enumerate()`` can see outlived the join.
    assert not owned.isRunning(), "the probe thread outlived a True join"
    assert live_runner_threads() == [], live_runner_threads()
    assert live_children() == set(), live_children()

    drain_signals()
    assert notes == ["cancelled"], notes


def test_a_stopped_controller_terminates_and_reaps_the_real_probe_child(
    relink_controller, hanging_probe: FakeTools, films: Films, clean_exit
):
    """The owned ``ffprobe`` child is terminated and reaped, and neither film is altered."""
    controller, notes = relink_controller
    tools = hanging_probe
    media_before = {path: digest(path) for path in (films.film, films.replacement)}

    token = threading.Event()
    assert controller.start(job_for(films, films.replacement, 1, token)) is True
    pid = tools.wait_for_call("other")
    assert pid_alive(pid), f"the probe child pid {pid} was not there while the probe ran"
    owned = controller._thread  # the only handle to the Qt thread this controller started
    assert owned is not None and owned.isRunning()

    started = time.monotonic()
    controller.request_stop()
    elapsed = time.monotonic() - started
    assert elapsed < STOP_MUST_NOT_WAIT_SECONDS, f"request_stop() waited {elapsed:.3f} s"
    assert owned.isRunning(), "request_stop() waited for the probe thread"
    assert token.is_set(), "the child was asked to stop through something other than its token"
    # the runner honours that token: the child is gone inside its own documented bound
    wait_until_gone(pid, CHILD_GONE_BOUND_SECONDS)

    assert controller.join(JOIN_BOUND_SECONDS_MS) is True, "the probe child outlived the join"

    # terminated and reaped, not merely abandoned
    assert_reaped(pid)
    assert live_children() == set(), live_children()
    assert live_runner_threads() == [], live_runner_threads()
    assert not owned.isRunning(), "the probe thread outlived a True join"
    assert controller.running is False
    assert controller.join(0) is True
    assert tools.call_count("other") == 1, "one accepted request started more than one probe"

    # a relink reads: it never writes or removes either file
    assert {path: digest(path) for path in (films.film, films.replacement)} == media_before

    drain_signals()
    assert notes == ["cancelled"], notes


def test_a_refused_submission_starts_no_probe_and_answers_nothing(
    at_gate: AtGate, clean_gated_exit
):
    """The other half of "at most one terminal notification": a refusal says nothing."""
    scene = at_gate
    controller, gate, tools, notes = scene.controller, scene.gate, scene.tools, scene.notes

    # Refused because a request is already live (the unchanged old behaviour).
    second = job_for(scene.films, scene.films.replacement, 2, threading.Event())
    assert controller.start(second) is False, "a second probe was started"
    # Refused because the controller has been asked to stop (new).
    controller.request_stop()
    third = job_for(scene.films, scene.films.replacement, 3, threading.Event())
    assert controller.start(third) is False, "a stopped controller accepted a request"
    assert len(gate.calls) == 1, f"the refusals started {len(gate.calls)} probes"
    assert tools.call_count("other") == 0

    gate.gate.set()
    assert controller.join(JOIN_BOUND_SECONDS_MS) is True
    assert not scene.owned_thread.isRunning()
    drain_signals()
    # the one accepted request answered once; neither refusal answered at all
    assert notes == ["cancelled"], notes


# --------------------------------------------------- the document behind a stopped relink


def test_a_stopped_relink_leaves_the_document_and_its_history_untouched(
    at_gate: AtGate, clean_gated_exit
):
    """Acceptance: a cancelled probe changes no asset, no saved byte and no history entry."""
    scene = at_gate
    session, films = scene.session, scene.films
    media_before = {path: digest(path) for path in (films.film, films.replacement)}

    scene.controller.request_stop()
    scene.gate.gate.set()
    assert scene.controller.join(JOIN_BOUND_SECONDS_MS) is True
    drain_signals()
    assert scene.notes == ["cancelled"], scene.notes

    # The document, byte for byte as a project file would hold it, is what it was before the
    # relink was asked for: the catalogue still names the original file.
    assert session.document == scene.before_document
    assert saved_bytes(session.document) == scene.before_bytes
    assert Path(session.document.assets[0].path) == films.film

    # And so is the history: the one transaction that was there is still the only one on the
    # stack, undo still lands on the state before it, and putting it back restores exactly the
    # history state the relink was asked for.
    assert (session.can_undo, session.can_redo, session.is_dirty) == scene.before_history
    assert session.undo() == scene.baseline
    assert session.can_undo is False, "the stopped relink left a second transaction to undo"
    assert session.redo() == scene.before_document
    assert (session.can_undo, session.can_redo, session.is_dirty) == scene.before_history

    # a relink reads the replacement; it never rewrites or removes media
    assert {path: digest(path) for path in (films.film, films.replacement)} == media_before
    assert films.film.is_file() and films.replacement.is_file()


def test_an_accepted_probe_answers_once_and_is_exactly_one_undoable_edit(
    relink_controller, films: Films, session: DocumentSession, clean_exit
):
    """The promise from the other side, and the reason the check above is not vacuous.

    Nothing is gated here: the real probe reads the real replacement through the real
    ``ffprobe``.  The public API promises one answer per accepted request, so exactly one
    ``finished`` arrives, it arrives once, and it becomes exactly one transaction that undo
    removes completely — the same document a stopped request leaves untouched.
    """
    controller, notes = relink_controller
    baseline = session.document
    media_before = {path: digest(path) for path in (films.film, films.replacement)}

    assert controller.start(job_for(films, films.replacement, 1, threading.Event())) is True
    assert controller.wait_finished(30_000) is True, "the accepted probe never ended"
    drain_signals()
    assert notes == ["finished"], notes
    assert controller.join(0) is True, "a finished probe was still owned"
    assert controller.running is False

    assert Path(session.document.assets[0].path) == films.replacement
    assert session.can_undo and not session.can_redo and session.is_dirty
    assert session.undo() == baseline
    assert not session.can_undo, "the accepted relink was more than one transaction"
    assert {path: digest(path) for path in (films.film, films.replacement)} == media_before
