"""Which source step a window may still act on — and what an abandoned step may still do.

A source step is addressed by a clip, a stream, a *picture that is on the screen* and a
signed frame count accumulated since that picture.  The window keeps that request
(``MainWindow._source_request``) alongside the controller's generation, and its delivery
gate (``_accept_source_delivery``) refuses an answer that is not the one it is waiting
for.  TASK_20c made the worker's mailbox hold at most one active step and one latest
pending step.  What was missing is the other half of TASK_20b's rule for this worker:
**stopping waiting has to reach the mailbox as well.**  Until it does, every path that
withdraws a step — a composition edit, a relink, New or Open, leaving the composition
viewer, choosing another source or stream, freeing the decoded-frame cache, closing —
either leaves the obsolete step running (its bounded frame-index read and its decode paid
for in full, and the worker busy with them) or, on the paths that never withdrew the
request at all (leaving the composition viewer, choosing another source or stream,
closing), leaves this window still waiting for it, so its picture, its measured PTS or its
failure land in a viewer that has moved on.

What is under test, and how it is made a fact rather than a timing guess:

* **Only the picture decode is stood in for.**  A step's neighbour is chosen by a real
  bounded :class:`~video_editor.media.frameindex.FrameIndex` read of a real fixture, so
  every target the recorded calls name is a measured presentation time of that file
  (``picture_facts``), never a number this file invents.  The composition stills are the
  product's own decodes, so the frame on screen, its measured source position and its
  ``grid_exact`` are real, and "the visible image did not change" is read back as pixels.
* **The step reports on itself.**  Each call announces the ``(clip, target)`` it reached,
  hands over its cancellation token and waits at a gate the test opens, so which step is
  running and which one the mailbox is still holding are read off the worker, exactly as
  in ``tests/test_source_step_mailbox.py``.
* **``honours_token`` decides which half a check measures.**  ``False``: the call answers
  whether or not its token has been set, which is how an answer already on its way reaches
  a window that has stopped asking for it — refusing that answer is the window's job, and
  it may not assume the decode noticed.  ``True``: a call whose token is set stops with
  :class:`StillCancelled` and hands over nothing, as the real decoder stops its child.
* **Both answer kinds are delivered** — a picture, and the failure of one — because a late
  failure that re-captioned the viewer and disabled its cut buttons is exactly as wrong as
  a late picture.
* **The cut buttons are the real controls.**  ``mark_in_button``/``mark_out_button`` are
  clicked, and their enabled state, their tooltips and the window's own gate are read
  while a step is outstanding, so "marking cannot use a PTS that is not on screen" is
  measured at the control the user presses.

Nothing sleeps and no assertion depends on how long anything took; every wait is on a queue
or an event with a bound.  The one negative wait is bounded and reported: it is the claim
that dropped work never reached a decoder.
"""

from __future__ import annotations

import queue
import threading
from fractions import Fraction as F
from pathlib import Path

import pytest

from gui_helpers import install_document
from media_fixtures import HAS_FFMPEG, make_colour_steps, picture_facts, source_from_probe
from video_editor.core.commands import AddClipCommand, MoveClipCommand, RegisterSourceCommand
from video_editor.core.model import OutputSettings, Project, Track, TrackKind
from video_editor.media.assets import Asset
from video_editor.media.ffprobe import probe_file
from video_editor.media.framegrab import StillCancelled, StillError, StillFrame
from video_editor.ui import render_worker
from video_editor.ui.main_window import RELINK_APPLIED, MainWindow

pytestmark = pytest.mark.skipif(
    not HAS_FFMPEG,
    reason="the window refuses stills and source steps without ffmpeg/ffprobe, so there "
    "would be no verified frame to step from and no outstanding request to withdraw",
)

#: a rendezvous that must always happen — a failure to meet is reported, not waited out
MEET_TIMEOUT = 60.0
#: how long one parked step may sit at its gate before giving up (the test opens it)
GATE_TIMEOUT = 60.0
#: how long an in-process token set may take: microseconds of work, so this is generous
#: by orders of magnitude — and it is also the bound used to prove work was *not* started
CANCEL_BOUND_SECONDS = 2.0
#: event-loop turns that hand an already-posted answer to the window's own slots: the same
#: count ``wait_idle`` allows itself
DELIVERY_TURNS = 3

#: the picture these checks inspect: output 1 s of a 25 fps composition over a 25 fps
#: fixture is that file's 25th picture, whose next source frame is its 26th
PLAYHEAD = F(1)

WIDTH, HEIGHT = 128, 96


def _record(path: Path, asset_id: str) -> Asset:
    """A catalogue record for *path* carrying its **own** probe, so the bin offers streams."""
    result = probe_file(path)
    assert result.ok, f"probe of {path} failed: {result.error}"
    stat = path.stat()
    return Asset(
        id=asset_id, path=path, size_bytes=stat.st_size, mtime_ns=stat.st_mtime_ns,
        metadata=result.metadata,
    )


def composition(film: Path) -> Project:
    """One picture clip over the whole probed stream of *film*, addressed by its probe."""
    project = Project(output=OutputSettings(WIDTH, HEIGHT, F(25), 48_000, "stereo"))
    project = RegisterSourceCommand(source_from_probe(film, 0, "steps")).apply(project)
    project = project.with_tracks((Track("v", TrackKind.VIDEO, "Picture"),))
    end = project.source("steps", 0).end
    return AddClipCommand(
        asset_id="steps", stream_index=0, track_id="v", output_start=F(0),
        source_in=F(0), source_out=end, clip_id="vid",
    ).apply(project)


class _StepDecode:
    """``extract_source_still`` with the test's hand on it.

    Each call records the ``(clip, target PTS)`` it was asked for, hands its cancellation
    token over in ``tokens`` and stays inside the extractor until the test opens ``gate``,
    so which step is running and which one the mailbox is still holding are facts about the
    worker rather than inferences.  ``answer`` decides what it hands back when released: a
    picture echoing the target as its own timestamp — which is what the real decoder
    reports for a request that names a real frame — or the :class:`StillError` a failed
    probe or decode raises.  ``honours_token`` decides whether a set token stops it, as
    explained at the top of this file.
    """

    def __init__(self, *, honours_token: bool) -> None:
        self.honours_token = honours_token
        self.entered: queue.Queue = queue.Queue()
        self.settled: queue.Queue = queue.Queue()
        self.gate = threading.Event()
        self.tokens: list[threading.Event | None] = []
        self.started: list[tuple[str, F]] = []
        self.cancelled: list[tuple[str, F]] = []
        self.completed: list[tuple[str, F]] = []
        #: set before a gate opens, so one released call can be told from the next
        self.answer = "frame"

    def __call__(self, project, asset_paths: dict, clip_id: str, source_pts, output_time,
                 asset_identities: dict | None = None, cancel: threading.Event | None = None):
        asked = (clip_id, source_pts)
        clip = project.clip(clip_id)
        assert clip is not None, f"the step named a clip this project has not got: {clip_id}"
        self.tokens.append(cancel)
        self.started.append(asked)
        self.entered.put(asked)
        if not self.gate.wait(GATE_TIMEOUT):
            raise AssertionError(f"the step to {clip_id} at {source_pts} was never released")
        if self.honours_token and cancel is not None and cancel.is_set():
            self.cancelled.append(asked)
            self.settled.put(("cancelled", asked))
            raise StillCancelled(f"the step to {clip_id} at {source_pts} was superseded")
        if self.answer == "fail":
            self.settled.put(("failed", asked))
            raise StillError(f"no picture could be decoded for the source frame at {source_pts}")
        self.completed.append(asked)
        self.settled.put(("completed", asked))
        return StillFrame(
            width=WIDTH,
            height=HEIGHT,
            # bytes this fixture never decodes, so a step that reached the viewer shows up
            # in the pixels and not only in the metadata
            rgb=bytes([len(self.completed) * 7 + 11, 3, 7]) * (WIDTH * HEIGHT * 3),
            output_time=output_time,
            frame_index=int(output_time * 25),
            black=False,
            source_pts=source_pts,
            decoded_source_pts=source_pts,
            grid_exact=True,
            source_only=True,
            clip_id=clip_id,
            asset_id=clip.asset_id,
            stream_index=clip.stream_index,
        )

    def opened(self) -> None:
        """Let every step parked at the gate answer."""
        self.gate.set()

    def closed(self) -> None:
        self.gate.clear()


def _next(items: queue.Queue, timeout: float = MEET_TIMEOUT):
    """The next item, or None when it never arrives (so an assertion can say why)."""
    try:
        return items.get(timeout=timeout)
    except queue.Empty:
        return None


def _drain(items: queue.Queue) -> list:
    got: list = []
    while True:
        try:
            got.append(items.get_nowait())
        except queue.Empty:
            return got


def _worker_answers(controller) -> queue.Queue:
    """Every answer the step worker hands over, tagged with its generation.

    Connected to the **worker's** signals with no receiver object, so it runs on the worker
    thread the instant a step answers: this proves the answer left the decoder and reached
    the controller, whatever the controller or the window makes of it afterwards.
    """
    answers: queue.Queue = queue.Queue()
    controller._worker.finished.connect(
        lambda generation, _frame: answers.put(("finished", generation))
    )
    controller._worker.failed.connect(
        lambda generation, _problem: answers.put(("failed", generation))
    )
    return answers


def _hand_answer_over(app, answers: queue.Queue, kind: str, generation: int) -> None:
    """Wait for that answer to leave the worker, then let the window's thread have it."""
    earlier: list[tuple[str, int]] = []
    while True:
        seen = _next(answers)
        if seen is None:
            raise AssertionError(
                f"the step worker never handed over a {kind} answer for generation "
                f"{generation}; handed over so far: {earlier}"
            )
        if seen == (kind, generation):
            break
        earlier.append(seen)
    for _ in range(DELIVERY_TURNS):
        app.processEvents()


def _pixels(viewer) -> tuple:
    """The picture actually on the viewer's screen, read back as pixels."""
    image = viewer.still.pixmap().toImage()
    if image.isNull():
        return ("no picture shown",)
    return (
        image.width(),
        image.height(),
        image.pixelColor(0, 0).name(),
        image.pixelColor(image.width() // 2, image.height() // 2).name(),
    )


def _shown_stamp(frame: StillFrame | None) -> tuple | None:
    """What this window treats as the picture on screen, in words — never its pixels.

    A whole :class:`StillFrame` repr would bury every failure message in 36 KB of bytes,
    and the pixels are compared separately by :func:`_pixels`.
    """
    if frame is None:
        return None
    return (
        frame.frame_index, frame.output_time, frame.source_pts, frame.decoded_source_pts,
        frame.grid_exact, frame.source_only, frame.black, frame.clip_id, frame.asset_id,
        frame.stream_index,
    )


def _presented(window: MainWindow) -> tuple:
    """Everything these checks mean by "what this window presents".

    The two status lines the user reads, the pixels on screen and the PTS the viewer would
    cut at, what this window treats as the verified frame on screen (the metadata a cut acts
    on), why cutting is or is not blocked, whether the two cut buttons are offered, and the
    window's own record of whether it is still waiting for a step.  A stale answer changes
    at least one of these, so an unchanged tuple is the claim that nothing was applied.
    """
    viewer = window.output_viewer
    return (
        viewer.time_label.text(),
        viewer.state.text(),
        viewer.provenance.text(),
        window.statusBar().currentMessage(),
        _pixels(viewer),
        viewer.shown_source_pts(),
        _shown_stamp(window._source_shown),
        window._source_block,
        window._source_mark_block(),
        viewer.mark_in_button.isEnabled(),
        viewer.mark_out_button.isEnabled(),
    )


def _settle_stills(window: MainWindow) -> None:
    """Let the composition still that a document change asked for arrive."""
    assert window.still_controller.wait_idle(60_000), "the window's still never arrived"


def _press(viewer, direction: int) -> None:
    """A source-frame step, through the button the user presses."""
    (viewer.source_fwd_button if direction > 0 else viewer.source_back_button).click()


def _asked(decode: _StepDecode, clip_id: str, target: F) -> tuple:
    """The step that has reached the extractor, asserting which picture it was asked for."""
    entered = _next(decode.entered)
    assert entered == (clip_id, target), (
        f"a step for {entered} reached the decoder, not this stream's own picture at "
        f"{target}s; steps so far: {decode.started}"
    )
    return entered


# --------------------------------------------------------------------------- the media

@pytest.fixture(scope="module")
def film(tmp_path_factory) -> Path:
    """One 25 fps colour-step fixture, made and measured once for this file."""
    return make_colour_steps(tmp_path_factory.mktemp("stepping"))


@pytest.fixture(scope="module")
def facts(film: Path):
    """The fixture's own decoded presentation times: the yardstick for every PTS below."""
    measured = picture_facts(film)
    assert measured.pictures[25] == F(1) and measured.pictures[26] == F(26, 25), (
        f"measured: this playhead's picture and its next source frame are not what the "
        f"checks below assume: {measured.pictures[24:28]}"
    )
    assert measured.pictures[27] == F(27, 25), "an accumulated two-frame move is named here"
    return measured


@pytest.fixture(scope="module")
def other_film(tmp_path_factory) -> Path:
    """A second file of the same shape, to select a different source and stream."""
    return make_colour_steps(tmp_path_factory.mktemp("other"), name="other-encode.mkv")


@pytest.fixture()
def stage(qapp_instance, tmp_path, monkeypatch, film, other_film, facts):
    """A window on that film, showing a verified frame, with a step decode the test drives.

    The step extractor is replaced **before** the window exists, so every step these checks
    ask for is one they can see in flight and release by hand.  The composition stills are
    not replaced: the picture on screen and its measured source position are product
    output, and they are what an abandoned step must be unable to displace.
    """
    monkeypatch.setenv("VIDEO_EDITOR_PREVIEW_DIR", str(tmp_path / "previews"))
    monkeypatch.setenv("VIDEO_EDITOR_RECOVERY_DIR", str(tmp_path / "recovery"))
    monkeypatch.setenv("VIDEO_EDITOR_AUTOSAVE_SECONDS", "0")
    decode = _StepDecode(honours_token=True)
    monkeypatch.setattr(render_worker, "extract_source_still", decode)
    window = MainWindow()
    install_document(
        window, composition(film), (_record(film, "steps"), _record(other_film, "other"))
    )
    window.viewer_mode.setCurrentIndex(1)  # the composition viewer is on screen
    assert window.viewer_stack.currentWidget() is window.output_viewer
    window.timeline.set_playhead(PLAYHEAD)
    window.show()
    try:
        _settle_stills(window)
        shown = window._source_shown
        assert shown is not None and shown.decoded_source_pts == facts.pictures[25], (
            f"this window is not showing a verified picture at this playhead: {shown}"
        )
        assert window._source_position_block(shown) is None, (
            "this frame is not steppable or cuttable, so the checks below would not be "
            "about a real step: "
            f"{window._source_position_block(shown)}"
        )
        yield window, decode, tmp_path
    finally:
        decode.opened()  # no worker thread is left parked when the window closes
        window.close()


@pytest.fixture()
def prompts(monkeypatch):
    """Record every prompt the window would show, and answer its first button.

    Withdrawing an outstanding step must never be done by asking the user.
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


# -------------------------------------------------------------------------- triggers

def _edit(window: MainWindow, _tmp, _decode) -> None:
    """A timeline edit: the composition this step belongs to no longer exists."""
    assert window._apply(MoveClipCommand("vid", output_start=F(1)))


def _relink(window: MainWindow, tmp, _decode) -> None:
    """A relink lands: the asset reads a different file, so every frame of it is void."""
    replacement = make_colour_steps(tmp, name="relinked.mkv")
    assert window._relink_asset_to(window.bin_controller.assets[0], replacement)
    assert window._await_relink_outcome() == RELINK_APPLIED


def _new_project(window: MainWindow, _tmp, _decode) -> None:
    """New project: the document, the media and the composition are all replaced."""
    window._new_project()


def _open_saved(window: MainWindow, tmp, _decode) -> None:
    """Open a saved project file: the same wholesale replacement, read off a file."""
    target = tmp / "reopen.vep"
    assert window._save_project(path=target)
    assert window._open_project(target)


def _mode_switch(window: MainWindow, _tmp, _decode) -> None:
    """The composition viewer leaves the screen.

    A picture still being decoded for it belongs to a viewer the user is not looking at,
    and its measured position is what the cut buttons act on when they come back.
    """
    window.viewer_mode.setCurrentIndex(0)


def _source_stream_selection(window: MainWindow, _tmp, _decode) -> None:
    """Another source and stream are selected in the bin.

    The stream being inspected changes — the same event that abandons a source extraction
    (TASK_19) — so a step asked of the picture being left is wanted by nobody.
    """
    assert window.media_bin.topLevelItemCount() == 2, (
        "this document does not have a second source to switch to"
    )
    window.media_bin.setCurrentItem(window.media_bin.topLevelItem(1).child(0))
    selected = window.media_bin.selected_stream()
    assert selected is not None and selected[0].id == "other", (
        "the bin selection did not move to the other asset's stream"
    )


def _free_cache(window: MainWindow, _tmp, _decode) -> None:
    """The decoded-frame cache is freed: nothing decoded is kept, and nothing pending."""
    window._free_preview_cache()


def _close_window(window: MainWindow, _tmp, decode: _StepDecode) -> None:
    """The window closes with the step still inside the decoder.

    Nothing pumps this window's event loop between opening the gate and closing, so the
    answer is demonstrably still on its way when the close withdraws it.
    """
    decode.opened()
    window.close()


#: every path on which this window stops waiting for a step, and what each one is
TRIGGERS = (
    pytest.param(_edit, id="edit"),
    pytest.param(_relink, id="relink"),
    pytest.param(_new_project, id="new"),
    pytest.param(_open_saved, id="open"),
    pytest.param(_mode_switch, id="mode"),
    pytest.param(_source_stream_selection, id="source-stream"),
    pytest.param(_free_cache, id="free-cache"),
    pytest.param(_close_window, id="close"),
)


# ------------------------------------------------- (1) abandoned work is actually stopped


@pytest.mark.parametrize("trigger", (
    pytest.param(_edit, id="edit"),
    pytest.param(_mode_switch, id="mode"),
    pytest.param(_source_stream_selection, id="source-stream"),
))
def test_an_invalidation_stops_the_step_in_flight_and_drops_the_queued_one(
    qapp_instance, stage, prompts, trigger, facts
):
    """Acceptance (1), the worker half: an abandoned step pays for nothing more.

    One step (A) is inside the decoder and a later press (B) is demonstrably queued behind
    it in the mailbox.  The invalidation has to end both: A's token set and answered as
    stopped, B gone from the slot and never reaching a decoder, the controller no longer
    holding an unanswered request, and neither of the two reporting anything.  Pre-fix the
    mailbox was never emptied here, so A read and decoded in full, B ran after it, and both
    handed answers to the controller.
    """
    window, decode, tmp = stage
    decode.closed()
    handed_over = _worker_answers(window.source_step_controller)
    worker = window.source_step_controller._worker

    _press(window.output_viewer, +1)
    running = _asked(decode, "vid", facts.pictures[26])
    _press(window.output_viewer, +1)
    assert worker.pending, (
        f"the second press never reached the mailbox, so there would be no queued work to "
        f"drop here; steps so far: {decode.started}"
    )
    assert window._source_request is not None, "this window does not hold either press"
    assert window.source_step_controller.busy, "neither press left the controller waiting"

    trigger(window, tmp, decode)

    assert window._source_request is None, (
        "this window is still waiting for the step it just abandoned, so that step's "
        "picture, measured PTS or failure is still acceptable to it"
    )
    assert not worker.pending, (
        "the queued step is still in the worker's mailbox, so it will be read and decoded "
        f"for a picture nobody is waiting for (pending={worker.pending})"
    )
    assert decode.tokens[0].wait(CANCEL_BOUND_SECONDS), (
        "the step in flight was never told to stop, so it pays for its bounded index read "
        f"and its decode (steps so far: {decode.started})"
    )
    assert not window.source_step_controller.busy, (
        "the controller still reports an unanswered request outstanding for work this "
        "window has withdrawn"
    )

    decode.opened()
    settled = _next(decode.settled)
    assert settled == ("cancelled", running), (
        f"the abandoned step finished instead of stopping: settled={settled}, "
        f"cancelled={decode.cancelled}, completed={decode.completed}"
    )
    late = _next(decode.entered, CANCEL_BOUND_SECONDS)
    assert late is None, (
        f"the abandoned mailbox ran the queued step too: {late}, whose target is this "
        f"stream's picture at {facts.pictures[27]}s (steps: {decode.started})"
    )
    assert decode.started == [running], (
        f"more than the step that was in flight reached a decode: {decode.started}"
    )
    reported = _drain(handed_over)
    assert reported == [], (
        f"the abandoned work reported {reported} to the controller, including the "
        f"generation the window withdrew"
    )
    assert prompts == [], "withdrawing an outstanding step was not done by asking the user"


# -------------------------------------------- (1) a late answer cannot be presented instead


@pytest.mark.parametrize("trigger", TRIGGERS)
@pytest.mark.parametrize("answer", ("frame", "fail"))
def test_a_late_step_answer_cannot_change_the_picture_status_or_cutting_position(
    qapp_instance, stage, prompts, trigger, answer, facts
):
    """Acceptance (1): a step's late success and its late failure change nothing.

    The step is asked, reaches the decoder, and the invalidation happens **while it is
    inside** it; the decoder then answers whether or not its token has been set, so what
    arrives is the answer that was already on its way.  Once it has been handed to this
    window's own thread, what the window presents is exactly what the invalidation left
    behind: the pixels, both status lines, the PTS a cut would use, the two cut buttons,
    the verified frame its gate acts on — and no answer is accepted because the window or
    the controller still treat this step as outstanding.
    """
    window, decode, tmp = stage
    decode.closed()
    decode.honours_token = False  # the point of this check: the decode need not notice
    decode.answer = answer  # decided before the trigger, which may open the gate itself
    handed_over = _worker_answers(window.source_step_controller)

    _press(window.output_viewer, +1)
    asked = _asked(decode, "vid", facts.pictures[26])
    outstanding = window.source_step_controller.generation
    assert window._source_request is not None, "this window does not hold the step it is asked"

    trigger(window, tmp, decode)
    # read the outstanding state **before** anything is pumped: this is the state the
    # late answer is going to meet, and pre-fix both halves of it survived the
    # invalidation, which is why an answer nobody is waiting for could still be applied
    controller_still_holds = window.source_step_controller.busy
    window_still_waits = window._source_request is not None
    if not window._media_released:
        # whatever this invalidation legitimately asked for lands first, so what follows
        # compares against the settled window rather than against a race with its own
        # re-request; a closed window has no re-request to wait for
        _settle_stills(window)
    after_invalidation = _presented(window)
    shown_after = window._source_shown

    decode.opened()
    kind = "finished" if answer == "frame" else "failed"
    _hand_answer_over(qapp_instance, handed_over, kind, outstanding)
    assert _next(decode.settled) == (
        ("completed" if answer == "frame" else "failed"), asked
    ), f"the late {kind} answer never came back from the decoder"

    assert _presented(window) == after_invalidation, (
        f"a late {kind} answer for generation {outstanding} ({asked}) reached what this "
        f"window presents: {after_invalidation} -> {_presented(window)}"
    )
    assert window._source_shown is shown_after, (
        "the verified frame this window would cut at is no longer the one on screen"
    )
    assert not controller_still_holds, (
        f"{trigger.__name__} left the controller holding generation {outstanding} as an "
        "unanswered request, so anything waiting for this worker waits on obsolete work"
    )
    assert not window_still_waits, (
        f"{trigger.__name__} left this window waiting for the step it abandoned, so "
        f"generation {outstanding}'s answer was still acceptable to it"
    )
    assert prompts == [], "withdrawing an outstanding step was not done by asking the user"


# ------------------------------------------------------- (2) the current step lands safely


@pytest.mark.parametrize("which", ("in", "out"))
def test_the_current_step_lands_on_a_measured_frame_and_its_cut_buttons_act_on_it(
    qapp_instance, stage, which, facts
):
    """Acceptance (2): pending keeps marking safe, and the landed frame is what gets cut.

    One click steps by one *source* frame of this fixture.  While that step is inside the
    decoder the real Mark In and Mark Out buttons are disabled and refuse the same edit by
    keyboard, so no cut can be taken from the frame the step has left behind.  The step
    then lands on the picture its own index read named — ``facts.pictures[26]``, measured
    from this file — the buttons come back, and the one pressed writes **that** picture's
    measured source position into the clip: the in point includes it, the out point
    excludes it.
    """
    window, decode, _tmp = stage
    decode.closed()
    viewer = window.output_viewer
    before = window.session.project
    clip_before = before.clip("vid")

    assert viewer.mark_in_button.isEnabled() and viewer.mark_out_button.isEnabled(), (
        "a verified frame is on screen and its cut buttons are disabled: "
        f"{viewer.mark_in_button.toolTip()}"
    )
    assert window._source_mark_block() is None

    _press(viewer, +1)
    asked = _asked(decode, "vid", facts.pictures[26])
    assert window._source_request is not None, "the window does not hold this step"
    assert window.source_step_controller.busy, "the controller does not hold this step"

    # pending: the controls the user would press are refused, and say why
    assert not viewer.mark_in_button.isEnabled(), (
        "Mark In is offered while the frame it would use is not the one on screen: "
        f"{viewer.mark_in_button.toolTip()}"
    )
    assert not viewer.mark_out_button.isEnabled()
    assert "not the one" in viewer.mark_in_button.toolTip()
    assert "still being decoded" in window._source_mark_block()
    viewer.mark_in_button.click()
    viewer.mark_out_button.click()
    assert window.session.project == before, "a cut button cut while the step was in flight"
    window._mark_source_edge(which)  # the keyboard route meets the same gate
    assert window.session.project == before, "a cut was taken while the step was pending"
    assert "still being decoded" in window.statusBar().currentMessage()
    assert window._source_shown.decoded_source_pts == facts.pictures[25], (
        "the pending step had already moved the frame on screen"
    )

    # the current step answers, with the frame its own bounded index read named
    decode.opened()
    assert window.source_step_controller.wait_idle(60_000), "the current step never delivered"
    assert _next(decode.settled) == ("completed", asked), decode.completed
    landed = window._source_shown
    assert landed is not None and landed.decoded_source_pts == facts.pictures[26], (
        f"the step landed on {landed.decoded_source_pts if landed else None}, not this "
        f"stream's own next picture at {facts.pictures[26]}s"
    )
    assert landed.source_only and landed.grid_exact and not landed.black, (
        "the landed frame does not report a verified source position"
    )
    assert viewer.shown_source_pts() == facts.pictures[26]
    assert window._source_request is None, "the window still waits for a step that answered"
    assert window._source_mark_block() is None, window._source_mark_block()

    # the real buttons are back, and the one pressed cuts at the visible frame
    assert viewer.mark_in_button.isEnabled(), viewer.mark_in_button.toolTip()
    assert viewer.mark_out_button.isEnabled()
    (viewer.mark_in_button if which == "in" else viewer.mark_out_button).click()
    clip = window.session.project.clip("vid")
    assert (clip.id, clip.track_id, clip.asset_id, clip.stream_index) == (
        clip_before.id, clip_before.track_id, clip_before.asset_id, clip_before.stream_index
    ), "marking replaced the clip instead of moving one edge"
    assert len(window.session.project.clips) == 1, "marking touched another clip"
    if which == "in":
        assert clip.source_in == facts.pictures[26], (
            f"the in point is {clip.source_in}, not the visible frame at "
            f"{facts.pictures[26]}s"
        )
        assert clip.source_in <= facts.pictures[26] < clip.source_out, (
            "the picture that was on screen is not the clip's first frame"
        )
        assert "first frame" in window.statusBar().currentMessage()
    else:
        assert clip.source_out == facts.pictures[26], (
            f"the out point is {clip.source_out}, not the exclusive boundary at "
            f"{facts.pictures[26]}s"
        )
        assert not clip.source_in <= facts.pictures[26] < clip.source_out, (
            "the picture marked out is still inside the clip"
        )
        assert "excludes" in window.statusBar().currentMessage().lower()

    window._undo()
    assert window.session.project.clip("vid") == clip_before, "marking is not one undoable edit"
    _settle_stills(window)


# -------------------------------------------------- (1) supersession keeps only the newest


def test_a_superseding_step_replaces_the_one_in_flight_and_only_the_newest_lands(
    qapp_instance, stage, facts
):
    """Acceptance (1), the newest-request half: a superseded step answers nothing.

    A second press while the first is inside the decoder withdraws that first step: its
    token is set and it hands over nothing, the accumulated move is the one that runs, and
    the viewer moves **once**, onto this stream's own picture for that count.  The mailbox
    already did this (TASK_20c); it is pinned here at the window because the change in
    scope must not disturb it, and it is the one invalidation that is exercised without any
    change to the document.
    """
    window, decode, _tmp = stage
    decode.closed()
    handed_over = _worker_answers(window.source_step_controller)
    worker = window.source_step_controller._worker

    _press(window.output_viewer, +1)
    running = _asked(decode, "vid", facts.pictures[26])
    superseded = window.source_step_controller.generation
    _press(window.output_viewer, +1)
    newest = window.source_step_controller.generation
    assert worker.pending, "the second press was not queued behind the step in flight"
    assert window._source_shown.decoded_source_pts == facts.pictures[25], (
        "a superseded step moved the picture before answering"
    )

    assert decode.tokens[0].wait(CANCEL_BOUND_SECONDS), (
        f"the second press never stopped the step in flight: {decode.started}"
    )
    decode.opened()
    assert _next(decode.settled) == ("cancelled", running), decode.completed
    landed = _asked(decode, "vid", facts.pictures[27])
    assert _next(decode.settled) == ("completed", landed)
    assert not worker.pending, "the mailbox kept a step after running it"
    assert window.source_step_controller.wait_idle(60_000), (
        "the newest step's answer never reached this window's own slots"
    )

    reported = _drain(handed_over)
    assert reported == [("finished", newest)], (
        f"the superseded step (generation {superseded}) and its replacement reported "
        f"{reported}"
    )
    assert window._source_request is None, "the window still waits for a step that answered"
    assert window._source_shown.decoded_source_pts == facts.pictures[27], (
        "the picture on screen is not the accumulated two-frame move of this stream"
    )
    assert window.output_viewer.shown_source_pts() == facts.pictures[27]
    assert window.output_viewer.mark_in_button.isEnabled(), (
        "the frame now on screen cannot be cut at"
    )
