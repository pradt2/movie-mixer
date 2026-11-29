"""Which composition preview a window accepts is decided by the request it is waiting for.

``PreviewController`` tags every render with a generation and delivers only the newest one,
and it never runs two FFmpeg renders at once.  Generation equality is **not** the whole
question the window has to answer, because a window stops waiting for a preview without
asking for a new one:

* a composition edit, a relink, New or Open replace what the rendered range would show;
* a viewer mode switch takes the composition viewer off the screen;
* a composition with no usable source is refused before anything is rendered;
* a range that is already cached is answered from the cache, so no render is asked for.

In every one of those states a render that started earlier is still running and still
carries the newest generation, so gated only by that generation it lands in the viewer as
the preview — or as the failure, or as the progress line — of a request this window gave up
on.  Worse, a file it published stays in the preview cache as if it were a usable preview of
the composition now on screen.  So the window keeps the identity of the request it is waiting
for (its generation **and** the session epoch that submitted it) and applies an answer only
if it answers that one; and the output of a render nobody will take is removed, while the
output the window is showing is never touched.

How the checks are shaped.

* **The render reports on itself.**  :class:`_GatedRender` stands in for ``render``: each
  call records the request it was handed (destination, cache, cancellation token), publishes
  a file and registers it in the cache exactly as the exporter does, and stands at a gate the
  test opens, so "this render is in flight" is a fact rather than a timing guess.  For the
  cases where the window has already stopped waiting it answers **whether or not its token
  has been set** — a render already past publication is exactly what result gating exists
  for, so the window may not rely on the render noticing.  (A stopped render publishing
  nothing is the exporter's behaviour, measured in ``tests/test_render_cancellation.py``.)
* **The answer is handed over, then delivered.**  :meth:`PreviewController.wait_finished`
  waits for the render thread to end and pumps the queued result signals, so "the window has
  seen the answer" is a bounded wait on the product's own helper, not a sleep.
* **One real render, honestly raced.**  :class:`_RealRender` calls the real exporter, so the
  newest preview is real media; the gate sits *after* publication and *before* the answer is
  handed over, which is how a published-but-refused output really happens.
* The composition stills are the product's own decodes, and every check pumps them to idle
  before and after the answer under test, so a still landing in between cannot be mistaken
  for the preview changing.

Nothing sleeps, and no assertion depends on how long anything took: every wait is on a queue
or an event with a bound.
"""

from __future__ import annotations

import json
import queue
import shutil
import subprocess
import threading
import time
from fractions import Fraction
from pathlib import Path

import pytest

from gui_helpers import install_document, media_record
from media_fixtures import HAS_FFMPEG, make_colour_steps, make_tone
from video_editor.core.commands import (
    AddClipCommand,
    MoveClipCommand,
    RegisterSourceCommand,
    RemoveClipsCommand,
    RenameTrackCommand,
)
from video_editor.core.model import OutputSettings, Project, StreamSource, Track, TrackKind
from video_editor.render.cache import render_fingerprint
from video_editor.render.exporter import (
    RenderCancelled,
    RenderError,
    RenderRequest,
    RenderResult,
)
from video_editor.render.graph import PREVIEW_H264_FAST
from video_editor.render.preview import PreviewJob
from video_editor.ui import render_worker as worker_module
from video_editor.ui.format import format_time
from video_editor.ui.main_window import RELINK_APPLIED, MainWindow

F = Fraction
ZERO = F(0)

#: the composition's own picture size, so a preview of it is a small, quick render
WIDTH, HEIGHT = 128, 96
#: a rendezvous that must always happen — a failure to meet is reported, never waited out
MEET_TIMEOUT = 60.0
#: how long one fake render may sit at its gate before giving up (the test opens it)
GATE_TIMEOUT = 60.0
#: what a pre-seeded cached preview holds, so "untouched" is readable off the bytes
SEEDED_BYTES = b"already-rendered-preview"

#: the untouched exporter, captured before any test replaces the module attribute
REAL_RENDER = worker_module.render

pytestmark = pytest.mark.skipif(
    not HAS_FFMPEG,
    reason="the window refuses a preview without ffmpeg/ffprobe, so there would be "
    "no render in flight to gate",
)


def composition() -> Project:
    """4 s composition: picture 0-4 s (colour steps), 660 Hz tone 1-3 s."""
    project = Project(output=OutputSettings(WIDTH, HEIGHT, F(25), 48000, "stereo"))
    project = RegisterSourceCommand(
        StreamSource("steps", 0, TrackKind.VIDEO, ZERO, F(6), frame_rate=F(25),
                     width=WIDTH, height=HEIGHT, stream_position=0)
    ).apply(project)
    project = RegisterSourceCommand(
        StreamSource("t660", 0, TrackKind.AUDIO, ZERO, F(6), sample_rate=48000,
                     stream_position=0)
    ).apply(project)
    project = project.with_tracks((Track("v", TrackKind.VIDEO, "V1"),
                                   Track("a", TrackKind.AUDIO, "A1")))
    project = AddClipCommand("steps", 0, "v", ZERO, source_in=ZERO, source_out=F(4),
                             clip_id="vid").apply(project)
    return AddClipCommand("t660", 0, "a", F(1), source_in=ZERO, source_out=F(2),
                          clip_id="aud").apply(project)


# ------------------------------------------------------- the render the test drives


class _Call:
    """One render that reached the renderer, and the gate it stands at."""

    def __init__(self, index: int, request: RenderRequest) -> None:
        self.index = index
        self.request = request
        self.destination = Path(request.destination)
        #: the cancellation token this render was handed: "the superseded token is set"
        # is read off this object, not off a controller's private state
        self.token: threading.Event | None = None
        #: "written" publishes a file, "failed" fails like FFmpeg, "cancelled" is stopped
        self.answer = "cancelled"
        #: a progress fraction to report before answering, or None
        self.progress: float | None = None
        #: False answers even though the token is set — the race result gating is for
        self.honours_token = True
        #: set once this render published its file and registered it in the cache
        self.published = threading.Event()
        self.gate = threading.Event()
        #: the second gate, opened only to let an already-published answer be handed over
        self.answer_gate = threading.Event()
        self.returned = threading.Event()

    def release(self) -> None:
        """Let this render answer (it never waits on a duration)."""
        self.gate.set()

    def __repr__(self) -> str:
        return f"<render {self.destination.name} answer={self.answer}>"


class _GatedRender:
    """``render()`` with the test's hand on it.

    Each call announces itself on ``entered`` and stays inside the renderer until the test
    opens its gate, so which request is in flight is a fact.  Publishing is the exporter's
    own two steps — the file, then ``cache.commit`` — because "pollute the current cache" is
    a claim about the cache, not about a variable.
    """

    def __init__(self) -> None:
        self.entered: queue.Queue = queue.Queue()
        self.calls: list[_Call] = []

    def __call__(self, request, on_progress=None, cancel_event=None) -> RenderResult:
        call = _Call(len(self.calls), request)
        call.token = cancel_event
        self.calls.append(call)
        self.entered.put(call)
        if not call.gate.wait(GATE_TIMEOUT):
            raise AssertionError(f"the render for {call.destination.name} was never released")
        try:
            if call.progress is not None and on_progress is not None:
                on_progress(call.progress)
            if call.token is not None and call.token.is_set() and call.honours_token:
                raise RenderCancelled("the render was stopped before it published")
            if call.answer == "failed":
                raise RenderError("this FFmpeg cannot encode this composition")
            if call.answer == "cancelled":
                raise RenderCancelled("the render was stopped")
            call.destination.write_bytes(b"a rendered preview of a superseded composition")
            if request.cache is not None:
                request.cache.commit(call.destination)
            call.published.set()
            return RenderResult(
                path=call.destination,
                duration=F(2),
                produced_duration=F(2),
                chunks=1,
            )
        finally:
            call.returned.set()

    def names(self) -> list[str]:
        return [call.destination.name for call in self.calls]


class _RealRender:
    """The real exporter, parked so the test chooses when its answer reaches the window.

    The gate after the real call is what makes an honest race: the file has been published
    and committed, the renderer has honoured its token up to that point, and the answer has
    not yet been handed to the window's thread.  That is exactly when a preview turns out to
    be obsolete.
    """

    def __init__(self) -> None:
        self.entered: queue.Queue = queue.Queue()
        self.calls: list[_Call] = []

    def __call__(self, request, on_progress=None, cancel_event=None) -> RenderResult:
        call = _Call(len(self.calls), request)
        call.token = cancel_event
        self.calls.append(call)
        self.entered.put(call)
        if not call.gate.wait(GATE_TIMEOUT):
            raise AssertionError(f"the render for {call.destination.name} was never started")
        result = REAL_RENDER(request, on_progress, cancel_event)
        call.published.set()
        if not call.answer_gate.wait(GATE_TIMEOUT):
            raise AssertionError(
                f"the published render for {call.destination.name} was never allowed to answer"
            )
        call.returned.set()
        return result

    def names(self) -> list[str]:
        return [call.destination.name for call in self.calls]


def _attached(window: MainWindow) -> Path | None:
    """The preview file this window holds as its current one, or None when it has none."""
    return None if window._preview is None else window._preview[4]


def _await_render(renderer, app=None, timeout: float = MEET_TIMEOUT) -> _Call:
    """The render that has reached the renderer, pumping the loop until it gets there.

    A request that was waiting for a superseded render can only start once that render's
    thread has reported in through this window's event loop, so the wait pumps it — the
    same shape the product's own ``wait_finished`` helpers use — rather than sitting on the
    queue and starving the delivery that would start the next one.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not renderer.entered.empty():
            return renderer.entered.get()
        if app is not None:
            app.processEvents()
        time.sleep(0.005)
    raise AssertionError(
        f"no preview render reached the renderer; renders so far: {renderer.names()}"
    )


def _request(window: MainWindow, start, end) -> None:
    """Ask this window for a preview range, exactly as the render button does."""
    window.output_viewer.range_start.setText(format_time(start))
    window.output_viewer.range_end.setText(format_time(end))
    window.output_viewer.mark_range_edited()
    window.output_viewer._on_render_clicked()


def _seed_cached_preview(window: MainWindow, start, end) -> Path:
    """Put an already-rendered range in this window's cache, as an earlier render would."""
    key = render_fingerprint(
        window.session.project, window._asset_paths(), start, end,
        window.output_viewer.current_scale(), PREVIEW_H264_FAST,
    )
    path = window.preview_cache.path_for(key)
    path.write_bytes(SEEDED_BYTES)
    window.preview_cache.commit(path, key)
    return path


def _stub_job(destination: Path) -> PreviewJob:
    """A planned preview render for the controller-only checks."""
    request = RenderRequest(project=Project(), asset_paths={}, destination=destination)
    return PreviewJob(request=request, key="k", plan=request.plan(), reused=False)


def _outstanding(window: MainWindow):
    """The preview request this window is waiting for, or None when nothing is.

    Read defensively: a window that keeps no such record is the defect under test, and the
    check should say so as the difference it describes rather than as an ``AttributeError``.
    """
    return getattr(window, "_preview_request", "no request record is kept")


def _preview_shown(window: MainWindow) -> tuple:
    """What this window presents as its preview, and what it says about it.

    The window's own records, the viewer's state line and play button, the status bar, the
    progress bar and cancel action, and the file the player is pointed at.  A stale success,
    failure or progress report changes at least one of these, so an unchanged tuple is the
    claim that nothing was applied.
    """
    return (
        window._preview,
        _outstanding(window),
        window.output_viewer.state.text(),
        window.statusBar().currentMessage(),
        window.preview_progress.value(),
        window.preview_progress.isVisible(),
        window.cancel_preview_action.isEnabled(),
        window.output_viewer.play_button.isEnabled(),
        window.preview_player.source().toLocalFile(),
    )


def _settle_stills(window: MainWindow) -> None:
    """Let the composition stills this window asked for land, so they cannot move the
    status line between a snapshot and its comparison."""
    assert window.still_controller.wait_idle(20_000), "a still decode never answered"


# ------------------------------------------------------------------------ fixtures


@pytest.fixture()
def stage(qapp_instance, tmp_path, monkeypatch):
    """A window with one 4 s composition, and a preview render the test drives."""
    monkeypatch.setenv("VIDEO_EDITOR_PREVIEW_DIR", str(tmp_path / "previews"))
    monkeypatch.setenv("VIDEO_EDITOR_RECOVERY_DIR", str(tmp_path / "recovery"))
    monkeypatch.setenv("VIDEO_EDITOR_AUTOSAVE_SECONDS", "0")
    steps = make_colour_steps(tmp_path)
    tone = make_tone(tmp_path, "t660.wav", 660)
    renderer = _GatedRender()
    monkeypatch.setattr(worker_module, "render", renderer)
    window = MainWindow()
    install_document(
        window, composition(), (media_record(steps, "steps"), media_record(tone, "t660"))
    )
    window.show()
    try:
        yield window, renderer, tmp_path
    finally:
        for call in list(renderer.calls):
            call.release()  # no render thread is left parked when the window closes
        window.close()


@pytest.fixture()
def prompts(monkeypatch):
    """Record every prompt the window would show, and answer its first button.

    A check that fails must report a prompt rather than block on one, and withdrawing an
    outstanding preview render is never allowed to happen by asking the user.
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


# ------------------------------------------------- (1) stale answers after each invalidation


def _edit(window, _tmp, _call) -> None:
    """A timeline edit: the composition this render was planned from no longer exists."""
    assert window._apply(MoveClipCommand("vid", output_start=F(1)))


def _relink(window, tmp, _call) -> None:
    """A relink lands: the asset reads a different file, so the rendered range is void."""
    replacement = make_colour_steps(tmp, name="the-other-copy.mkv")
    assert window._relink_asset_to(window.bin_controller.assets[0], replacement)
    assert window._await_relink_outcome() == RELINK_APPLIED


def _new_project(window, _tmp, _call) -> None:
    """New project: the document, the media and the composition are all replaced."""
    window._new_project()


def _open_saved(window, tmp, _call) -> None:
    """Open a saved project file: the same wholesale replacement, read off a file."""
    target = tmp / "reopen.vep"
    assert window._save_project(path=target)
    assert window._open_project(target)


def _mode_switch(window, _tmp, _call) -> None:
    """The composition viewer is shown and then leaves the screen again.

    The window starts in source mode, so the switch that matters is the one **out of**
    output mode: a render in flight is producing a picture for a viewer nobody is looking
    at, and the range it names is not one anybody will play.
    """
    window.viewer_mode.setCurrentIndex(1)  # output mode: the composition viewer is up
    window.viewer_mode.setCurrentIndex(0)  # ... and leaves it again


def _empty_composition(window, _tmp, _call) -> None:
    """No usable source: every clip is removed, so no preview can be rendered at all."""
    clips = tuple(clip.id for clip in window.session.project.clips)
    assert window._apply(RemoveClipsCommand(clips))


def _answer_as(call: _Call, answer: str) -> None:
    """Choose what the withdrawn render hands back when the test lets it finish."""
    if answer == "success":
        # the render was already past publication when this window stopped waiting for it
        call.answer = "written"
        call.honours_token = False
    elif answer == "failure":
        call.answer = "failed"
        call.honours_token = False
    else:  # "progress": a real render reports how far it got on the way out of a stop
        call.answer = "cancelled"
        call.progress = 0.5
        call.honours_token = True


@pytest.mark.parametrize(
    "trigger",
    (
        pytest.param(_edit, id="edit"),
        pytest.param(_relink, id="relink"),
        pytest.param(_new_project, id="new"),
        pytest.param(_open_saved, id="open"),
        pytest.param(_mode_switch, id="mode"),
        pytest.param(_empty_composition, id="no-source"),
    ),
)
@pytest.mark.parametrize("answer", ["success", "failure", "progress"])
def test_a_stale_preview_answer_cannot_attach_a_status_or_the_cache(
    qapp_instance, stage, prompts, trigger, answer
):
    """Acceptance (1): a late success, failure or progress report changes nothing.

    One render (A) is in flight when this window stops waiting for it, and A then answers
    late.  Its token is set, so the FFmpeg child ends rather than finishing for a range
    nobody wants; the window waits for no answer, so nothing it presents moves; and where A
    did publish a file, that obsolete output is removed instead of being left in the cache
    as a preview of the composition now on screen.
    """
    window, renderer, _tmp = stage
    _request(window, ZERO, F(2))
    call_a = _await_render(renderer, qapp_instance)
    generation = window.preview_controller.generation
    assert generation > 0 and window.preview_controller.running, (
        "no preview render was in flight to be made stale"
    )

    trigger(window, _tmp, call_a)

    assert call_a.token is not None and call_a.token.is_set(), (
        f"{trigger.__name__} left the render in flight: its cancellation token was never set"
    )
    assert _outstanding(window) is None, (
        f"{trigger.__name__} left this window waiting for an answer it had given up on"
    )
    _settle_stills(window)
    shown = _preview_shown(window)
    cached_before = {entry.path for entry in window.preview_cache.entries()}

    _answer_as(call_a, answer)
    call_a.release()
    assert window.preview_controller.wait_finished(20_000), "the preview render never ended"
    _settle_stills(window)

    assert _preview_shown(window) == shown, (
        f"a late {answer} for the withdrawn request reached what this window presents: "
        f"{shown} -> {_preview_shown(window)}"
    )
    if answer == "success":
        assert call_a.published.is_set(), "this check was meant to gate a render that published"
        assert not call_a.destination.exists(), (
            "the withdrawn render's output was left in the preview cache directory"
        )
        assert all(entry.path != call_a.destination
                   for entry in window.preview_cache.entries()), (
            "the withdrawn render's file is still registered as a cached preview"
        )
        assert {entry.path for entry in window.preview_cache.entries()} == cached_before, (
            "the current cache was changed by an answer this window refused"
        )
    assert prompts == [], "withdrawing an outstanding preview was not done by asking the user"


def test_a_media_neutral_edit_still_withdraws_the_render_in_flight(qapp_instance, stage):
    """Acceptance (1): the rule is the request's identity, not a comparison of keys.

    A track rename cannot change the rendered media, and this window correctly keeps an
    **attached** preview current through one.  A render that is still in flight is the other
    case: it was planned from a document this window has already replaced, so its answer is
    refused by identity and its output is neither attached nor left in the cache.
    """
    window, renderer, _tmp = stage
    _request(window, ZERO, F(2))
    call_a = _await_render(renderer, qapp_instance)
    assert window._apply(RenameTrackCommand("v", "Picture from A"))

    assert call_a.token.is_set(), "an accepted edit left the render in flight running"
    assert _outstanding(window) is None, "an accepted edit left a request outstanding"
    _settle_stills(window)
    shown = _preview_shown(window)

    _answer_as(call_a, "success")
    call_a.release()
    assert window.preview_controller.wait_finished(20_000), "the preview render never ended"
    _settle_stills(window)
    assert _preview_shown(window) == shown, (
        f"a late success for the withdrawn request reached what this window presents: "
        f"{shown} -> {_preview_shown(window)}"
    )
    assert _attached(window) is None, "a refused render became this window's preview"
    assert not call_a.destination.exists(), "the refused render left its output in the cache"


# ------------------------------------------------ (2) cache hit, replacement, and what plays


def test_a_preview_served_from_the_cache_withdraws_the_render_in_flight(
    qapp_instance, stage
):
    """Acceptance (1)+(2), cache hit: the cached answer is the current one, the render stops.

    The window asks for a range that is already rendered, so nothing is outstanding after
    this click — and the render that was in flight belongs to a request this window no
    longer has.  Its answer, late, may not replace the cached preview, and the obsolete file
    goes while the file the window is showing survives.
    """
    window, renderer, _tmp = stage
    _request(window, ZERO, F(2))  # A, in flight
    call_a = _await_render(renderer, qapp_instance)

    seeded = _seed_cached_preview(window, F(1), F(2))
    _request(window, F(1), F(2))  # the cache answers this one

    assert call_a.token.is_set(), "a cached answer left the superseded render running"
    assert _outstanding(window) is None, "the cached answer left a request outstanding"
    assert _attached(window) == seeded
    assert "Preview reused from cache" in window.output_viewer.state.text()
    _settle_stills(window)
    shown = _preview_shown(window)

    _answer_as(call_a, "success")
    call_a.release()
    assert window.preview_controller.wait_finished(20_000), "the preview render never ended"
    _settle_stills(window)
    assert _preview_shown(window) == shown, (
        f"a late success for the superseded request replaced the cached preview: "
        f"{shown} -> {_preview_shown(window)}"
    )
    assert seeded.is_file() and seeded.read_bytes() == SEEDED_BYTES, (
        "the preview this window is showing was not the file it should survive with"
    )
    assert not call_a.destination.exists(), "the obsolete render left its output behind"


def test_a_superseding_request_keeps_one_active_render_and_only_the_newest_lands(
    qapp_instance, stage
):
    """Acceptance (1)+(2), replacement: one active render, one latest request, no third.

    Three ranges asked for in quick succession: the first is in flight, the second takes the
    waiting slot, the third replaces it.  The middle one is never rendered at all, the first
    is stopped, and the only preview the window ends up with is the newest one.
    """
    window, renderer, _tmp = stage
    _request(window, ZERO, F(2))
    call_a = _await_render(renderer, qapp_instance)

    _request(window, F(1, 2), F(2))  # B takes the waiting slot
    assert window.preview_controller.pending, "the second request did not take the waiting slot"
    assert renderer.names() == [call_a.destination.name], (
        f"a second render started beside the one in flight: {renderer.names()}"
    )
    assert call_a.token.is_set(), "the superseded render was left running"

    _request(window, F(3, 4), F(2))  # C replaces B in the slot
    assert renderer.names() == [call_a.destination.name], (
        f"the waiting slot was appended to rather than replaced: {renderer.names()}"
    )
    outstanding = _outstanding(window)
    assert getattr(outstanding, "generation", None) == window.preview_controller.generation, (
        f"this window does not record the newest request as the one it waits for: {outstanding}"
    )

    _answer_as(call_a, "success")  # A answers late, having published
    call_a.release()
    call_c = _await_render(renderer, qapp_instance)
    assert call_c.destination != call_a.destination
    assert renderer.names() == [call_a.destination.name, call_c.destination.name], (
        f"the superseded middle request rendered anyway: {renderer.names()}"
    )
    call_c.answer = "written"
    call_c.release()
    assert window.preview_controller.wait_finished(20_000), "the preview render never ended"

    assert _attached(window) == call_c.destination, (
        "the preview this window holds is not the newest request's"
    )
    assert "Preview is current" in window.output_viewer.state.text()
    assert window.output_viewer.play_button.isEnabled()
    assert call_c.destination.is_file(), "the newest preview's output is missing"
    assert not call_a.destination.exists(), (
        "the superseded render's obsolete output was left in the cache"
    )


def test_an_invalidated_pending_render_never_starts(qapp_instance, tmp_path, monkeypatch):
    """Acceptance (1): the waiting slot is emptied, so a dropped range is never rendered.

    Controller level, because this is the controller's own contract: ``invalidate()`` refuses
    the request that has not started and stops the one that has, and the identity check
    before the render starts is what keeps a withdrawn range from being decoded at all.
    """
    renderer = _GatedRender()
    monkeypatch.setattr(worker_module, "render", renderer)
    controller = worker_module.PreviewController()
    try:
        first = controller.start(_stub_job(tmp_path / "a.mp4"))
        call_a = _await_render(renderer, qapp_instance)
        controller.start(_stub_job(tmp_path / "b.mp4"))
        assert controller.pending, "the second request did not take the waiting slot"
        assert controller.generation > first

        controller.invalidate()

        assert not controller.pending, "invalidate left a request queued for rendering"
        assert call_a.token.is_set(), "invalidate left the render in flight running"
        _answer_as(call_a, "success")
        call_a.release()
        assert controller.wait_finished(20_000), "the preview render never ended"
        assert renderer.names() == ["a.mp4"], (
            f"the dropped request was rendered after all: {renderer.names()}"
        )
    finally:
        controller.deleteLater()


def _probe_duration(path: Path) -> Fraction:
    """The container duration FFmpeg itself reports for a rendered file."""
    ffprobe = shutil.which("ffprobe")
    assert ffprobe is not None
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-show_format", "-of", "json", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return Fraction(json.loads(proc.stdout)["format"]["duration"])


def test_the_newest_preview_is_the_one_that_plays_and_the_obsolete_output_is_gone(
    qapp_instance, tmp_path, monkeypatch
):
    """Acceptance (2), with real media: the latest render is what plays; the old one is gone.

    The renderer is the product's own exporter, so the surviving file is a real preview and
    the refused one was really published first.  A foreign file in the cache directory and
    the imported media itself are asserted untouched, because "delete only obsolete owned
    output" is a claim about ownership as much as about timing.
    """
    monkeypatch.setenv("VIDEO_EDITOR_PREVIEW_DIR", str(tmp_path / "previews"))
    monkeypatch.setenv("VIDEO_EDITOR_RECOVERY_DIR", str(tmp_path / "recovery"))
    monkeypatch.setenv("VIDEO_EDITOR_AUTOSAVE_SECONDS", "0")
    steps = make_colour_steps(tmp_path)
    tone = make_tone(tmp_path, "t660.wav", 660)
    source_sizes = {steps: steps.stat().st_size, tone: tone.stat().st_size}
    renderer = _RealRender()
    monkeypatch.setattr(worker_module, "render", renderer)
    window = MainWindow()
    install_document(
        window, composition(), (media_record(steps, "steps"), media_record(tone, "t660"))
    )
    window.show()
    try:
        cache_root = window.preview_cache.root
        cache_root.mkdir(parents=True, exist_ok=True)
        foreign = cache_root / "my-export.mp4"
        foreign.write_bytes(b"precious")

        _request(window, ZERO, F(2))
        call_a = _await_render(renderer, qapp_instance)
        call_a.release()  # the real exporter runs, publishes, and parks before answering
        assert call_a.published.wait(GATE_TIMEOUT), "the real render never published its file"
        assert not call_a.returned.is_set(), (
            "the real render handed its answer over before the test could invalidate it"
        )
        assert call_a.destination.is_file(), "the real render left no output to refuse"
        old_output = call_a.destination

        assert window._apply(MoveClipCommand("vid", output_start=F(1, 25)))
        assert call_a.token.is_set(), "the edit left the published render's token unset"
        assert _outstanding(window) is None, "the edit left a request outstanding"
        call_a.answer_gate.set()  # the answer now reaches a window that has stopped waiting
        assert window.preview_controller.wait_finished(120_000), "the render never ended"
        _settle_stills(window)

        assert not old_output.exists(), "the refused render's output survived in the cache"
        assert all(entry.path != old_output for entry in window.preview_cache.entries()), (
            "the refused render is still registered as a cached preview"
        )
        assert _attached(window) is None, "a refused render attached itself to this window"
        assert foreign.read_bytes() == b"precious", "a file this cache does not own was touched"

        _request(window, F(1), F(3))
        call_b = _await_render(renderer, qapp_instance)
        call_b.release()  # nothing supersedes this one: let it render and answer
        call_b.answer_gate.set()
        assert window.preview_controller.wait_finished(120_000), "the newest render failed"
        assert call_b.published.is_set(), "the newest request never published its preview"
        current = _attached(window)
        assert current is not None and current == call_b.destination
        assert current != old_output and current.is_file()
        assert "Preview is current" in window.output_viewer.state.text()
        assert abs(_probe_duration(current) - F(2)) < F(1, 25) + F(2048, 48000) + F(1, 100)

        window.output_viewer.play_button.click()
        assert window.preview_player.source().toLocalFile() == str(current), (
            "the file the player was pointed at is not the newest preview"
        )
        assert current.is_file() and current.stat().st_size > 0
        assert not old_output.exists()
        assert foreign.read_bytes() == b"precious"
        for path, size in source_sizes.items():
            assert path.stat().st_size == size, f"{path.name} was modified"
    finally:
        for call in list(renderer.calls):
            call.answer_gate.set()
            call.gate.set()
        window.close()
