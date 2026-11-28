"""TASK_18b: a relink answer belongs to the request, session and file that asked for it.

Choosing a replacement file used to probe it **on the window's own thread**: the
window froze for the whole probe, and nothing that happened while it was frozen —
New, Open, a close, an edit of the timeline, the file being rewritten — could be
noticed before the answer was applied. Timing cannot test that by waiting, so every
check here hands the probe over by hand. There is no ``time.sleep`` in this file and
no assertion depends on how long anything took; the bounds that appear are
handshakes (they return as soon as the other side reaches the point) and safety
nets, never measured expectations.

How the probe is handed over
----------------------------
:class:`video_editor.ui.relink_worker.RelinkWorker` calls ``probe_replacement`` as
:mod:`video_editor.ui.relink_worker` sees it, and the fixture replaces that one name
with :class:`GatedProbe`: still the **real** probe — real ``ffprobe`` on real
synthetic media, so the ``RelinkPlan`` the window re-checks is a real plan — with
four Events around it. ``entered`` says the worker thread is inside the probe,
``gate`` says it may start, ``probed`` says the candidate has been read, and ``hold``
says that answer may be handed back. A test releases one gate and waits on the next
handshake, so the order of events is written in the test rather than inferred from a
duration. Everything else is the production wiring: the worker thread, the queued
completion signal, the session-epoch check and the document comparison.

What is asserted
----------------
while a probe is pending the window's event loop still runs (a ``QTimer`` heartbeat
ticks, and the test asserts it got there within a bounded number of loop turns) and
the request has not completed; New advances the epoch and sets that request's own
token, and a **success** arriving afterwards leaves the new session's document,
history, dirty mark and asset list untouched; an edit made while the probe runs
refuses the completion with the conservative retry message and applies nothing; a
replacement rewritten after it was probed is refused and applies nothing; a probe that
was stopped is its own outcome, with no dialog and no wording that blames the file; and
a second choice made while one is running is declined without displacing the request a
driver is waiting for.
"""

from __future__ import annotations

import threading
from fractions import Fraction
from pathlib import Path

import pytest
from PySide6.QtCore import QTimer

from gui_helpers import install_document, media_record
from media_fixtures import HAS_FFMPEG, make_colour_steps
from video_editor.core.commands import AddClipCommand, MoveClipCommand, RegisterSourceCommand
from video_editor.core.model import OutputSettings, Project, StreamSource, Track, TrackKind
from video_editor.media.relink import RelinkCancelled
from video_editor.ui import relink_worker
from video_editor.ui.main_window import (
    RELINK_APPLIED,
    RELINK_CANCELLED,
    RELINK_DISCARDED,
    RELINK_REFUSED,
    MainWindow,
)

F = Fraction

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="requires ffmpeg fixtures")

#: heartbeat granularity: a timer this coarse still proves the loop is turning
HEARTBEAT_MS = 5
#: ticks that must be seen before a test is satisfied the loop really ran
HEARTBEAT_TICKS = 4
#: a hang guard, not an expectation: a bare ``processEvents()`` turn costs tens of
#: microseconds here, so the ticks above arrive long before this many turns
PUMP_TURNS = 20_000


def composition() -> Project:
    """One 6 s picture clip off one asset — enough to move, relink and undo."""
    project = Project(output=OutputSettings(128, 96, F(25), 48000, "stereo"))
    project = RegisterSourceCommand(
        StreamSource("steps", 0, TrackKind.VIDEO, F(0), F(6), frame_rate=F(25),
                     width=128, height=96, stream_position=0)
    ).apply(project)
    project = project.with_tracks((Track("v", TrackKind.VIDEO, "Picture"),))
    return AddClipCommand("steps", 0, "v", F(0), source_in=F(0), source_out=F(6),
                          clip_id="vid").apply(project)


class GatedProbe:
    """``relink_worker.probe_replacement`` with the test's hand on it.

    It probes for real, but will not start until ``gate`` is set and will not hand
    its answer back until ``hold`` is set, so the test decides exactly when a
    completion exists — and knows, through ``entered`` and ``probed``, exactly how
    far the worker thread got. ``cancel_token`` is what the worker handed in, which
    is how a test can see the per-request token is the one being honoured.
    """

    def __init__(self, real_probe, answer: str = "probed") -> None:
        self.real_probe = real_probe  # media.relink.probe_replacement, as the worker sees it
        self.answer = answer  # "probed" or "cancelled"
        self.entered = threading.Event()
        self.probed = threading.Event()
        self.gate = threading.Event()
        self.hold = threading.Event()
        self.cancel_token: threading.Event | None = None

    def __call__(self, path: Path, cancel: threading.Event | None = None):
        self.entered.set()
        self.cancel_token = cancel
        if not self.gate.wait(60):  # a handshake: returns the instant it is released
            raise AssertionError("the gated probe was never released")
        if self.answer == "cancelled":
            # what media.relink raises when the probe child was stopped (TASK_18)
            raise RelinkCancelled(f"the probe of {path} was cancelled; nothing was probed")
        candidate = self.real_probe(path, cancel=cancel)
        self.probed.set()
        if not self.hold.wait(60):
            raise AssertionError("the gated probe's answer was never released")
        return candidate

    def release(self) -> None:
        """Never leave a worker thread parked inside a gate."""
        self.gate.set()
        self.hold.set()


@pytest.fixture()
def scene(qapp_instance, tmp_path, monkeypatch):
    """A window with one clip off one film, a second copy to relink to, a gate."""
    monkeypatch.setenv("VIDEO_EDITOR_PREVIEW_DIR", str(tmp_path / "previews"))
    monkeypatch.setenv("VIDEO_EDITOR_RECOVERY_DIR", str(tmp_path / "recovery"))
    monkeypatch.setenv("VIDEO_EDITOR_AUTOSAVE_SECONDS", "0")
    film = make_colour_steps(tmp_path)
    replacement = make_colour_steps(tmp_path, name="the-other-copy.mkv")
    win = MainWindow()
    install_document(win, composition(), (media_record(film, "steps"),))
    win.show()
    qapp_instance.processEvents()
    probe = GatedProbe(relink_worker.probe_replacement)  # captured before the swap
    monkeypatch.setattr(relink_worker, "probe_replacement", probe)
    try:
        yield win, film, replacement, probe
    finally:
        probe.release()  # no worker thread is left parked when the window closes
        win.close()


@pytest.fixture()
def prompts(monkeypatch):
    """Record every prompt the window would show, and answer its first button."""
    asked: list[tuple[str, str, str]] = []

    class Answer:
        def __init__(self, label: str) -> None:
            self._label = label

        def exec(self) -> int:
            return 0

        def clickedButton(self):
            return self

        def text(self) -> str:
            return self._label

    def record(self, title, text, detail, buttons, default):
        asked.append((title, text, detail))
        return Answer(buttons[0][0])

    monkeypatch.setattr(MainWindow, "_message_box", record)
    return asked


def pump(app, turns: int = 1) -> None:
    """Give the window's own event loop *turns* chances to deliver something.

    A bare ``processEvents()`` neither sleeps nor waits: it delivers what is posted
    and returns, so a test that wants timer events hands it many turns. Nothing in
    this file waits on a duration.
    """
    for _ in range(turns):
        app.processEvents()


# --------------------------------------------------------------------------- tests


def test_a_pending_relink_probe_leaves_the_window_running(scene, qapp_instance):
    """The point of the task: the probe is not the window's problem any more."""
    win, _film, replacement, probe = scene
    asset = win.bin_controller.assets[0]
    assert win._relink_asset_to(asset, replacement) is True
    # choosing the file returned **before** the probe finished, and the worker
    # thread is standing inside it with the test's own token
    assert probe.entered.wait(60), "the worker never reached the probe"
    assert probe.cancel_token is win._relink_token, "the probe was handed someone else's token"

    ticks: list[int] = []
    heartbeat = QTimer()
    heartbeat.setInterval(HEARTBEAT_MS)
    heartbeat.timeout.connect(lambda: ticks.append(1))
    heartbeat.start()
    turns = 0
    try:
        while len(ticks) < HEARTBEAT_TICKS and turns < PUMP_TURNS:
            pump(qapp_instance)
            turns += 1
        assert len(ticks) >= HEARTBEAT_TICKS, (
            f"the event loop ran {turns} turns and the {HEARTBEAT_MS} ms heartbeat "
            f"ticked {len(ticks)} times while the probe was pending: relinking still "
            "freezes the window"
        )
        assert turns < PUMP_TURNS, "the heartbeat needed every turn available to it"
        # and none of that running completed the relink
        assert not probe.probed.is_set(), "the probe ran past the gate the test holds"
        assert win._relink_request is not None, "the pending request was forgotten"
        assert win._relink_outcome is None, "a relink settled while its probe was pending"
    finally:
        heartbeat.stop()

    probe.gate.set()
    assert probe.probed.wait(60), "the replacement was never probed"
    probe.hold.set()
    assert win._await_relink_outcome() == RELINK_APPLIED
    assert Path(win.session.document.assets[0].path) == replacement
    assert win.session.is_dirty and win.session.can_undo
    assert win._missing_asset_names() == []
    assert "Relinked" in win.statusBar().currentMessage()


def test_a_relink_answer_from_a_replaced_session_is_discarded(scene, prompts, qapp_instance):
    """New mid-probe: the old probe's success belongs to a project that is gone."""
    win, _film, replacement, probe = scene
    asset = win.bin_controller.assets[0]
    epoch_before = win.bin_controller.session_epoch
    assert win._relink_asset_to(asset, replacement) is True
    assert probe.entered.wait(60), "the worker never reached the probe"
    probe.gate.set()
    assert probe.probed.wait(60), "the replacement was never probed"

    win._new_project()  # a different project is on screen now
    assert win.bin_controller.session_epoch == epoch_before + 1
    assert win._relink_token.is_set(), "the abandoned request's probe was never stopped"

    # the new session, exactly as New left it: nothing to undo, nothing dirty, no media
    before = (win.session.document, win.session.is_dirty, win.session.can_undo,
              win.session.can_redo, tuple(win.session.document.assets))
    assert before[4] == () and not before[1] and not before[2] and not before[3]

    probe.hold.set()  # the old probe now hands back a plan that is valid, and late
    assert win._await_relink_outcome() == RELINK_DISCARDED
    after = (win.session.document, win.session.is_dirty, win.session.can_undo,
             win.session.can_redo, tuple(win.session.document.assets))
    assert after == before, "a relink from the replaced session reached this one"
    assert prompts == [], "a discarded completion may not prompt in a new session"
    assert win._relink_request is None


def test_a_relink_answer_for_a_document_that_has_moved_is_refused(scene, prompts):
    """The plan was checked against a document that is no longer on screen."""
    win, film, replacement, probe = scene
    asset = win.bin_controller.assets[0]
    project_before = win.session.project
    assert win._relink_asset_to(asset, replacement) is True
    assert probe.entered.wait(60), "the worker never reached the probe"
    probe.gate.set()
    assert probe.probed.wait(60), "the replacement was never probed"

    # the user moves the clip while the replacement is still being read
    assert win._apply(MoveClipCommand("vid", output_start=F(1)))
    moved = win.session.project
    probe.hold.set()  # the answer the worker now returns belongs to the old document
    assert win._await_relink_outcome() == RELINK_REFUSED

    assert [title for title, _text, _detail in prompts] == ["Relink refused"]
    assert "changed while" in prompts[-1][1] and "as it was then" in prompts[-1][1]
    assert "Relink refused" in win.statusBar().currentMessage()
    # nothing of the plan was applied: the media still names the original file...
    assert Path(win.session.document.assets[0].path) == film
    assert win.session.is_dirty  # the move dirtied it; the relink did not
    # ... the edit the user made is still there, and it is the only transaction
    assert win.session.project == moved
    assert win.session.project.clips[0].output_start == F(1)
    win._undo()
    assert win.session.project == project_before
    assert not win.session.can_undo, "the refused relink entered the history anyway"
    assert not win.session.is_dirty, "undoing the one edit did not return to saved"


def test_a_relink_answer_for_a_file_that_changed_after_probing_is_refused(
    scene, prompts
):
    """The streams were read from bytes that are no longer there."""
    win, film, replacement, probe = scene
    asset = win.bin_controller.assets[0]
    assert win._relink_asset_to(asset, replacement) is True
    assert probe.entered.wait(60), "the worker never reached the probe"
    probe.gate.set()
    assert probe.probed.wait(60), "the replacement was never probed"

    replacement.write_bytes(replacement.read_bytes() + b" re-encoded")  # size, mtime
    probe.hold.set()
    assert win._await_relink_outcome() == RELINK_REFUSED

    assert [title for title, _text, _detail in prompts] == ["Relink refused"]
    assert "not the file recorded here" in prompts[-1][1]
    assert "changed while it was being probed" in prompts[-1][2]
    assert Path(win.session.document.assets[0].path) == film
    assert not win.session.is_dirty and not win.session.can_undo


def test_a_stopped_relink_probe_is_its_own_outcome(scene, prompts):
    """Stopped is not "this file is bad": no prompt, and nothing about the file."""
    win, film, replacement, probe = scene
    probe.answer = "cancelled"
    asset = win.bin_controller.assets[0]
    assert win._relink_asset_to(asset, replacement) is True
    assert probe.entered.wait(60), "the worker never reached the probe"
    probe.gate.set()
    assert win._await_relink_outcome() == RELINK_CANCELLED

    assert prompts == [], "a stopped probe must not interrupt the user"
    message = win.statusBar().currentMessage()
    assert "stopped" in message, message
    assert "refused" not in message.lower(), message
    assert Path(win.session.document.assets[0].path) == film
    assert not win.session.is_dirty and not win.session.can_undo


def test_a_declined_second_choice_does_not_hide_the_running_request(scene, qapp_instance):
    """"One at a time" must not make the request that is running unawaitable.

    A second file chosen while the first is still being read is refused out loud.
    That refusal is not a request of its own, so it must not become "the last
    request" a driver is waiting for: the running probe's answer still has to
    arrive and be recorded, and the document must still gain exactly one edit.
    """
    win, film, replacement, probe = scene
    asset = win.bin_controller.assets[0]
    assert win._relink_asset_to(asset, replacement) is True
    assert probe.entered.wait(60), "the worker never reached the probe"
    running = win._relink_request
    assert running is not None

    assert win._relink_asset_to(asset, replacement) is False, "a second probe was started"
    assert win._relink_request is running, "the declined choice replaced the running one"
    assert win._relink_outcome is None, "the declined choice settled the running request"
    assert "still probing" in win.statusBar().currentMessage()

    probe.gate.set()
    assert probe.probed.wait(60), "the running probe never answered"
    probe.hold.set()
    assert win._await_relink_outcome() == RELINK_APPLIED, (
        "the running request's outcome was hidden by a choice that never started"
    )
    assert Path(win.session.document.assets[0].path) == replacement
    # exactly one edit is in the history: the relink. Undoing it lands back on the
    # original file and there is nothing left to undo, so the declined choice added
    # no transaction of its own.
    win.session.undo()
    assert Path(win.session.document.assets[0].path) == film
    assert not win.session.can_undo, "a choice that never started still entered history"
