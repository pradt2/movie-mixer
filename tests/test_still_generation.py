"""Which composition still a window accepts is decided by the request, not the picture.

``StillController`` tags every decode with a generation and delivers only the newest one
(TASK_20 keeps its mailbox to one active decode and one latest request).  Generation
equality is **not** the whole question the window has to answer, because the window also
asks for pictures without ever asking for a decode:

* a playhead landing on a frame that is already decoded is answered from the window's own
  frame cache, so no generation moves at all;
* a composition with no usable source is refused before any request is made;
* a viewer mode switch, a replaced document or a closing window simply stop waiting.

In every one of those states a decode that started earlier is still running and still
carries the newest generation, so gated only by that generation it lands in the viewer as
the picture — or as the failure — of a question this window stopped asking.  A picture of
something the user is not looking at is never worth showing, and the frame's *verified
metadata* (the measured source position the cut buttons act on) is worth even less.  So
the window keeps the identity of the request it is waiting for and applies an answer only
if it answers that one, whatever the project snapshot behind it looks like: an answer is
dropped even when the snapshot it was planned from still compares equal to the one on
screen, because the question it answered is no longer the question being asked.

How the checks are shaped.

* **The decode reports on itself.**  :class:`_GatedDecode` stands in for
  ``extract_composition_still``: each call records the output time it was asked for, hands
  back a ``StillFrame`` of its own, and stands at a gate the test opens, so "this decode is
  in flight" is a fact rather than a timing guess.  It answers **whether or not its
  cancellation token has been set** — a decode that was already past its child process when
  the window stopped waiting for it is exactly the case result gating exists for, so the
  window may not rely on the decode noticing.  (A cancelled decode delivering nothing is
  the mailbox's behaviour, measured in ``tests/test_still_mailbox.py``, not here.)
* **The hand-over is observed, then delivered.**  A probe on the *worker's* own signals
  proves the answer left the decoder; the queued cross-thread call to the controller is
  posted at that instant, so the bounded number of event-loop turns that follows delivers it
  to the window's hooks as a fact, not a race (the same turn count ``wait_idle`` uses).
  Whether the controller or the window is the one that refuses the answer is then what is
  under test, and both are accepted answers: what has to be true either way is that nothing
  this window presents changes.
* **No FFmpeg child is started by the checks themselves.**  The extractor is replaced, so
  the media files only have to exist for the window's own availability check.  The frame
  numbers named here are hand-worked at the fixture's 25 fps — playhead 1 s → frame 25,
  2 s → frame 50, floor — which is also the cache key that playhead needs.

Nothing sleeps, and no assertion depends on how long anything took: every wait is on a
queue or an event with a bound.
"""

from __future__ import annotations

import queue
import threading
from fractions import Fraction

import pytest

from gui_helpers import install_document, media_record
from media_fixtures import HAS_FFMPEG, make_colour_steps
from video_editor.core.commands import (
    AddClipCommand,
    MoveClipCommand,
    RegisterSourceCommand,
    RemoveClipsCommand,
)
from video_editor.core.model import OutputSettings, Project, StreamSource, Track, TrackKind
from video_editor.media.framegrab import StillError, StillFrame
from video_editor.render.cache import CachedFrame
from video_editor.ui import render_worker
from video_editor.ui.main_window import RELINK_APPLIED, MainWindow

F = Fraction

#: the project's own picture size: a decode of *this* composition would answer in it
WIDTH, HEIGHT = 128, 96
#: a rendezvous that must always happen — a failure to meet is reported, never waited out
MEET_TIMEOUT = 60.0
#: how long one fake decode may sit at its gate before giving up (the test opens it)
GATE_TIMEOUT = 60.0
#: turns used to hand an already-posted answer over to the window's thread: the same
# count ``StillController.wait_idle`` allows itself
DELIVERY_TURNS = 3

pytestmark = pytest.mark.skipif(
    not HAS_FFMPEG,
    reason="the window refuses composition stills without ffmpeg/ffprobe, so there "
    "would be no request to gate",
)


def composition() -> Project:
    """One 6 s picture clip off one asset, 25 fps: two playheads to inspect."""
    project = Project(output=OutputSettings(WIDTH, HEIGHT, F(25), 48000, "stereo"))
    project = RegisterSourceCommand(
        StreamSource("steps", 0, TrackKind.VIDEO, F(0), F(6), frame_rate=F(25),
                     width=WIDTH, height=HEIGHT, stream_position=0)
    ).apply(project)
    project = project.with_tracks((Track("v", TrackKind.VIDEO, "Picture"),))
    return AddClipCommand("steps", 0, "v", F(0), source_in=F(0), source_out=F(6),
                          clip_id="vid").apply(project)


def _picture(marker: int, output_time, frame_index: int) -> StillFrame:
    """An identifiable stand-in for one decoded output frame.

    ``marker`` decides the fill, so two answers for the *same* output frame are still
    tellable apart and a check can name the object the window took.  What is under test is
    which request an answer belongs to, not pixels, so nothing here measures an image.
    """
    return StillFrame(
        width=WIDTH,
        height=HEIGHT,
        rgb=bytes([marker % 256]) * (WIDTH * HEIGHT * 3),
        output_time=output_time,
        frame_index=frame_index,
        source_pts=output_time,
        clip_id="vid",
        asset_id="steps",
        stream_index=0,
    )


class _Call:
    """One decode that reached the extractor, and the gate it stands at."""

    def __init__(self, marker: int, output_time) -> None:
        self.output_time = output_time
        # floor at 25 fps, the same rule the window's cache key uses; every playhead in
        # this file is hand-worked (1 s -> 25, 2 s -> 50)
        self.frame_index = int(output_time * 25)
        self.frame = _picture(marker, output_time, self.frame_index)
        #: "frame" answers with a picture, "fail" with the kind of StillError a real
        # decode raises; the test sets it before opening the gate
        self.answer = "frame"
        self.gate = threading.Event()
        #: set the instant this decode hands its answer back, so "still in flight" is
        # something a check asserts rather than assumes
        self.returned = threading.Event()

    def release(self) -> None:
        """Let this decode answer (it never waits on a duration)."""
        self.gate.set()

    def __repr__(self) -> str:
        return f"<decode {self.output_time}s answer={self.answer}>"


class _GatedDecode:
    """``extract_composition_still`` with the test's hand on it.

    Each call announces itself on ``entered`` and stays inside the extractor until the test
    opens its gate, so the test knows which request is the one in flight.  It then answers
    regardless of its cancellation token, which is how an answer that was already on its
    way reaches a window that has stopped asking for it.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.entered: queue.Queue = queue.Queue()
        self.calls: list[_Call] = []

    def __call__(self, project, asset_paths: dict, output_time, asset_identities=None,
                 cancel=None):
        with self._lock:
            call = _Call(len(self.calls), output_time)
            self.calls.append(call)
        self.entered.put(call)
        if not call.gate.wait(GATE_TIMEOUT):
            raise AssertionError(f"the decode for {output_time}s was never released")
        call.returned.set()
        if call.answer == "fail":
            raise StillError(f"no picture could be decoded for the output frame at "
                             f"{output_time}s")
        return call.frame

    def times(self) -> list:
        with self._lock:
            return [call.output_time for call in self.calls]


def _await_call(decode: _GatedDecode, output_time, timeout: float = MEET_TIMEOUT) -> _Call:
    """The decode now in flight for *output_time*, ending any older one on the way.

    The worker has one thread and its mailbox holds one active decode (TASK_20), so a
    superseded call has to hand back before the newest one can be taken: releasing it here
    is that hand-over, not a wait on a duration.
    """
    while True:
        try:
            call = decode.entered.get(timeout=timeout)
        except queue.Empty as exc:  # pragma: no cover - a hang is reported, not waited out
            raise AssertionError(
                f"no decode for {output_time}s reached the extractor; decodes so far: "
                f"{decode.times()}"
            ) from exc
        if call.output_time == output_time:
            return call
        call.release()


def _start_decode(app, window: MainWindow, decode: _GatedDecode, output_time):
    """Ask this window for the still at *output_time*; returns its call and generation."""
    asked = window.still_controller.generation
    window.timeline.set_playhead(output_time)
    assert window.still_controller.generation > asked, (
        f"moving the playhead to {output_time}s asked for no decode"
    )
    return _await_call(decode, output_time), window.still_controller.generation


def _worker_answers(controller) -> queue.Queue:
    """Every answer the still worker hands over, in order, tagged with its generation.

    Connected to the **worker's** signals with no receiver object, so it runs on the worker
    thread the instant a decode answers: this proves the answer left the decoder and was
    handed to the controller, whatever the controller or the window makes of it afterwards.
    """
    answers: queue.Queue = queue.Queue()
    controller._worker.finished.connect(
        lambda generation, _frame: answers.put(("finished", generation))
    )
    controller._worker.failed.connect(
        lambda generation, _message: answers.put(("failed", generation))
    )
    return answers


def _hand_answer_over(app, answers: queue.Queue, kind: str, generation: int) -> None:
    """Wait for that answer to leave the worker, then let the window's thread have it.

    The queued call to the controller is posted the instant the worker emits, so once it
    has been observed the delivery to the window's own hooks is a fact rather than a race:
    ``DELIVERY_TURNS`` event-loop turns deliver it, and the window's slot runs inside that.
    Answers to requests this window superseded earlier are the ones the test itself let
    finish while draining the mailbox; they are reported in the failure message, not hidden.
    """
    earlier: list[tuple[str, int]] = []
    while True:
        try:
            seen = answers.get(timeout=MEET_TIMEOUT)
        except queue.Empty as exc:  # pragma: no cover - a hang is reported, not waited out
            raise AssertionError(
                f"the worker never handed over a {kind} answer for generation "
                f"{generation}; handed over so far: {earlier}"
            ) from exc
        if seen == (kind, generation):
            break
        earlier.append(seen)
    for _ in range(DELIVERY_TURNS):
        app.processEvents()


def _shown(window: MainWindow) -> tuple:
    """What this window presents as the composition picture, and what it says about it.

    The viewer's frame line and state line, the decoded frame this window treats as on
    screen (the verified metadata the cut buttons act on), why cutting is or is not blocked
    for it, and the status bar.  A stale answer changes at least one of these, so an
    unchanged tuple is the claim that nothing was applied.
    """
    return (
        window.output_viewer.time_label.text(),
        window.output_viewer.state.text(),
        window.statusBar().currentMessage(),
        window._source_shown,
        window._source_block,
    )


@pytest.fixture()
def stage(qapp_instance, tmp_path, monkeypatch):
    """A window with one 6 s clip, and a decode the test drives.

    The extractor is replaced before the window exists, so the decode that fires when the
    document is installed is a gated one too: every request in these checks is one the test
    can see in flight and release by hand.
    """
    monkeypatch.setenv("VIDEO_EDITOR_PREVIEW_DIR", str(tmp_path / "previews"))
    monkeypatch.setenv("VIDEO_EDITOR_RECOVERY_DIR", str(tmp_path / "recovery"))
    monkeypatch.setenv("VIDEO_EDITOR_AUTOSAVE_SECONDS", "0")
    film = make_colour_steps(tmp_path)
    decode = _GatedDecode()
    monkeypatch.setattr(render_worker, "extract_composition_still", decode)
    window = MainWindow()
    install_document(window, composition(), (media_record(film, "steps"),))
    window.show()
    try:
        yield window, decode, tmp_path
    finally:
        for call in list(decode.calls):
            call.release()  # no worker thread is left parked when the window closes
        window.close()


@pytest.fixture()
def prompts(monkeypatch):
    """Record every prompt the window would show, and answer its first button.

    A check that fails must report a prompt rather than block on one, and invalidating an
    outstanding request is never allowed to happen by asking the user.
    """
    asked: list[str] = []

    class _Answer:
        def exec(self) -> int:
            return 0

        def clickedButton(self):
            return self

        def text(self) -> str:
            return "Discard"

    def record(self, title, text, detail, buttons, default):
        asked.append(title)
        return _Answer()

    monkeypatch.setattr(MainWindow, "_message_box", record)
    return asked


# ---------------------------------------------------- (1) delayed A, then cached B


@pytest.mark.parametrize("answer", ["frame", "fail"])
def test_a_late_answer_does_not_replace_the_frame_the_cache_already_answered(
    qapp_instance, stage, answer
):
    """Acceptance (1): a late success and a late failure from A leave B and its status alone.

    The playhead at 1 s asks for a decode (A), which stays in flight.  The playhead then
    moves to 2 s, whose frame is already decoded, so this window answers the question from
    its own cache and asks for no decode at all: the controller's generation is left
    exactly where A put it, which is why generation equality alone cannot tell that A's
    answer is stale.  B is on screen when A answers — with a picture, or with the failure of
    one.
    """
    window, decode, _tmp = stage
    answers = _worker_answers(window.still_controller)

    call_a, generation_a = _start_decode(qapp_instance, window, decode, F(1))
    call_a.answer = answer

    # B: a frame this window has already decoded, so this playhead is served from the cache
    assert window._still_cache_index(F(2)) == 50  # floor(2 * 25): the key this playhead needs
    frame_b = _picture(90, F(2), 50)
    window._stills.put(
        CachedFrame(key=(50, 0), width=WIDTH, height=HEIGHT, rgb=frame_b.rgb, payload=frame_b)
    )
    window.timeline.set_playhead(F(2))
    assert window._source_shown is frame_b, "the cached frame did not answer this playhead"
    assert "Frame 50" in window.output_viewer.time_label.text()
    assert window.still_controller.generation == generation_a, (
        "the cached answer asked for a decode, so this check would not be about a stale one"
    )
    shown = _shown(window)

    # A answers late: a picture for the frame this playhead has left behind, or its failure
    call_a.release()
    kind = "finished" if answer == "frame" else "failed"
    _hand_answer_over(qapp_instance, answers, kind, generation_a)
    assert _shown(window) == shown, (
        f"a late {kind} for the superseded question replaced the cached frame and its "
        f"status: {shown} -> {_shown(window)}"
    )
    assert window._source_shown is frame_b, "the verified frame on screen is no longer B's"
    assert window._stills.get((call_a.frame_index, 0)) is None, (
        "the superseded answer's frame was cached as this playhead's own"
    )


# ---------------------------------------- (2) parameterized invalidation of A's answer


def _edit(window, _tmp, _call_a) -> None:
    """A timeline edit: the composition that picture belongs to no longer exists."""
    assert window._apply(MoveClipCommand("vid", output_start=F(1)))


def _relink(window, tmp, _call_a) -> None:
    """A relink lands: the asset reads a different file, so every decoded frame is void."""
    replacement = make_colour_steps(tmp, name="the-other-copy.mkv")
    assert window._relink_asset_to(window.bin_controller.assets[0], replacement)
    assert window._await_relink_outcome() == RELINK_APPLIED


def _new_project(window, _tmp, _call_a) -> None:
    """New project: the document, the media and the composition are all replaced."""
    window._new_project()


def _open_saved(window, tmp, _call_a) -> None:
    """Open a saved project file: the same wholesale replacement, read off a file."""
    target = tmp / "reopen.vep"
    assert window._save_project(path=target)
    assert window._open_project(target)


def _mode_switch(window, _tmp, _call_a) -> None:
    """The composition viewer is shown and then leaves the screen again.

    The window starts in source mode, so the switch that matters is the one **out of**
    output mode: a picture still being decoded belongs to a viewer that is no longer on
    screen, and its measured position is what the cut buttons would act on.
    """
    window.viewer_mode.setCurrentIndex(1)  # output mode: the composition viewer is up
    window.viewer_mode.setCurrentIndex(0)  # ... and leaves it again


def _empty_composition(window, _tmp, _call_a) -> None:
    """Nothing is selected to decode any more: every clip is removed from the timeline."""
    clips = tuple(clip.id for clip in window.session.project.clips)
    assert window._apply(RemoveClipsCommand(clips))


def _close_window(window, _tmp, call_a) -> None:
    """The window closes with the answer already on its way to its own thread.

    Nothing pumps this window's event loop between releasing the decode and closing, so the
    answer is demonstrably still in flight — queued to this window's thread — when the close
    invalidates it.
    """
    call_a.release()
    window.close()


@pytest.mark.parametrize(
    "trigger,answers",
    (
        pytest.param(_edit, "frame", id="edit"),
        pytest.param(_relink, "frame", id="relink"),
        pytest.param(_new_project, "empty", id="new"),
        pytest.param(_open_saved, "frame", id="open"),
        pytest.param(_mode_switch, "frame", id="mode"),
        pytest.param(_empty_composition, "empty", id="empty-selection"),
        pytest.param(_close_window, "closed", id="close"),
    ),
)
def test_an_invalidation_drops_the_outstanding_answer_and_accepts_the_current_decode(
    qapp_instance, stage, prompts, trigger, answers
):
    """Acceptance (2): the invalidation drops the old answer; the current decode lands.

    In every case one decode (A) is in flight when this window stops waiting for it, and A
    then answers late.  What the window presents afterwards is exactly what the invalidation
    left behind, and the stale frame is not kept as if it had been the one asked for.  Where
    the invalidation leaves a composition that *can* be decoded, the request that superseded
    A is answered normally; ``new`` and ``empty-selection`` leave nothing decodable, so their
    second half is that no picture is claimed for a composition that has none and no decode
    is asked for it; ``close`` has no request after it at all.
    """
    window, decode, tmp = stage
    handed_over = _worker_answers(window.still_controller)
    call_a, generation_a = _start_decode(qapp_instance, window, decode, F(1))

    trigger(window, tmp, call_a)
    if answers != "closed":
        assert not call_a.returned.is_set(), (
            "this invalidation waited for the decode to finish instead of refusing its "
            "answer, so the check would not be about a late one"
        )
    after_invalidation = _shown(window)

    call_a.release()  # A answers late, for a question this window no longer has
    _hand_answer_over(qapp_instance, handed_over, "finished", generation_a)
    assert window._stills.get((call_a.frame_index, 0)) is None, (
        f"the ignored answer's frame was cached under {call_a.frame_index} as if it had "
        "been the one asked for"
    )
    assert _shown(window) == after_invalidation, (
        f"the ignored answer for the superseded request reached what this window presents: "
        f"{after_invalidation} -> {_shown(window)}"
    )
    assert prompts == [], "invalidating an outstanding still was not done by asking the user"

    if answers == "frame":
        call_b, generation_b = _start_decode(qapp_instance, window, decode, F(2))
        call_b.release()
        _hand_answer_over(qapp_instance, handed_over, "finished", generation_b)
        assert window._source_shown is call_b.frame, (
            "the picture on screen is not the current decode's"
        )
        assert f"Frame {call_b.frame_index}" in window.output_viewer.time_label.text()
    elif answers == "empty":
        assert window._source_shown is None, (
            "a picture is claimed for a composition that has none"
        )
        assert "Still frame failed" not in window.output_viewer.time_label.text()
        asked = window.still_controller.generation
        window.timeline.set_playhead(F(2))
        assert window.still_controller.generation == asked, (
            "a composition with nothing in it was asked for a decode it cannot use"
        )
    else:  # "closed"
        assert not window.still_controller._thread.isRunning(), (
            "a still decoder outlived the window that closed"
        )
