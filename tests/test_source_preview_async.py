"""TASK_19: a stream preview belongs to the request, the stream and the file that asked.

Pressing "Play selected stream (FFmpeg preview)" used to cut the window out of the
editor for the length of the pass: ``SourceViewer._make_stream_preview`` called
``extract_stream_window`` on the GUI thread, so nothing — a stream switch, whole-file
playback, stop, New, a close — was noticed until the file had been written and put into
the player. Timing cannot test that by waiting, so every check here hands the extraction
over **by hand**. There is no ``time.sleep`` in this file and no assertion depends on how
long anything took; the bounds that appear are handshakes (they return the instant the
other side reaches the point) and safety nets, never measured expectations.

How the extraction is handed over
---------------------------------
:mod:`video_editor.ui.preview_worker` calls ``extract_stream_window`` as that module sees
it — the one name through which this whole path reaches FFmpeg — and the fixture replaces
it with :class:`GatedExtraction`, with ``entered`` (the extraction thread is inside),
``gate`` (it may start) and ``done`` (an answer exists) around it. Three answers, each one
something the real extractor produces: the **real** extractor on real generated media with
its real owned output path (``answer="real"``, so the interval, codec chain and file are
the production ones); a real file written at its own exclusively-created name plus a real
:class:`~video_editor.media.extractor.StreamPreview` record (``answer="file"``, for the
checks that are about *files* rather than codecs); and the ordinary failure answer
``None`` (``answer="none"``). Everything else is production wiring: the worker thread, the
queued completion signal, the generation check, and the viewer's own decisions.

What is asserted
----------------
while an extraction is pending the window's loop still runs (a ``QTimer`` heartbeat ticks,
and the test asserts it got there within a bounded number of loop turns) and neither the
player's source nor ``viewer.preview`` has moved; a stream switch, whole-file playback,
stop or New sets that request's own token and **discards a success** that arrives
afterwards, removing the output file that request owned while the preview the player is
showing stays on disk; the next request still completes and survives; applying a newer
preview releases the player from the older one and removes the older file; a failed
extraction says the same sentence it always said and substitutes nothing, leaving the
window that seeking is measured against alone; a window whose file was replaced while
FFmpeg read it is refused in the words the viewer already uses and never reaches the
player; and a stopped request is never reported as a problem with the file. TASK_19c adds
the control itself: the visible Stop button is offered while an extraction is pending or
the transport is running, ends that work through the viewer's own stop, and is off again
once nothing is outstanding. TASK_19e adds the directory: an extraction that was handed no
directory makes its own unique ``ve_preview_*`` one and states that it owns it, and that
directory goes with its preview on replacement, on an obsolete answer and when the source
is released, while the preview the player is showing keeps its file and its directory and
a directory the caller supplied keeps everything in it. These offscreen checks say nothing
about how a preview looks or sounds when a person watches it.
"""

from __future__ import annotations

import os
import tempfile
import threading
from fractions import Fraction
from pathlib import Path

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtMultimedia import QMediaPlayer

from gui_helpers import install_document
from media_fixtures import HAS_FFMPEG, make_mixed
from video_editor.core.model import OutputSettings, Project
from video_editor.media.assets import Asset
from video_editor.media.extractor import StreamPreview, extract_stream_window
from video_editor.media.ffprobe import probe_file
from video_editor.ui import preview_worker
from video_editor.ui.main_window import MainWindow

F = Fraction

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="requires ffmpeg fixtures")

#: heartbeat granularity: a timer this coarse still proves the loop is turning
HEARTBEAT_MS = 5
#: ticks that must be seen before a test is satisfied the loop really ran
HEARTBEAT_TICKS = 4
#: a hang guard, not an expectation: a bare ``processEvents()`` turn costs tens of
#: microseconds here, so the ticks above arrive long before this many turns
PUMP_TURNS = 20_000
#: measurement knob for the task record: naming a file here lets the heartbeat test
#: write down what it measured, so the number can be quoted without running the same
#: acceptance check a second time. Nothing else reads it, and by default nothing is
#: written at all.
MEASURE_FILE = os.environ.get("VIDEO_EDITOR_TEST_MEASURE_FILE", "")


def composition() -> Project:
    """An empty composition: this task is about the source viewer, not the timeline."""
    return Project(output=OutputSettings(128, 96, F(25), 48000, "stereo"))


def probed_asset(path: Path, asset_id: str = "mixed") -> Asset:
    """A catalogue record carrying its **real** probe, with no import worker involved.

    The extraction is the thing the fixture takes hold of, so there is nothing to learn
    from running the bin's import controller here. The recorded identity and the stream
    bounds are the ones ``check_asset`` and the preview button read, both from the file.
    """
    stat = path.stat()
    result = probe_file(path)
    assert result.ok, result.error
    return Asset(
        id=asset_id,
        path=path,
        size_bytes=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        metadata=result.metadata,
    )


class GatedExtraction:
    """``preview_worker.extract_stream_window`` with the test's hand on it.

    It will not start until ``gate`` is set and reports through ``entered`` and ``done``
    how far it got, so the test decides exactly when an answer exists and knows whether
    the viewer is being asked to apply one that is already late. ``tokens`` records the
    cancellation token each request handed in — that is how a test can see the running
    request was actually told to stop. ``created`` is every file this seam wrote, in
    order, which is what turns "only that request's own output was removed" into a
    measurable claim. ``owned_dirs`` is the same list seen as directories: with
    ``owns_dir`` on, each request works in a unique ``ve_preview_*`` directory of its own,
    exactly as the real extractor does when it is handed no ``out_dir``, and that
    directory is what its answer reports owning (TASK_19e).
    """

    def __init__(self, out_dir: Path, real) -> None:
        self.out_dir = out_dir
        self.real = real  # media.extractor.extract_stream_window, captured before the swap
        self.answer = "file"  # "real" | "file" | "none"
        #: each fabricated answer claims its own ``ve_preview_*`` directory, as the real
        #: extractor does when the caller hands it none
        self.owns_dir = False
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.done = threading.Event()
        self.tokens: list[threading.Event] = []
        self.created: list[Path] = []
        #: the directory each answer owns, index for index with ``created``: None when the
        #: answer was made inside the directory the seam was handed
        self.owned_dirs: list[Path | None] = []
        self.intervals: list[tuple[Fraction, Fraction]] = []
        self.targets: list[tuple[Path, int, str]] = []

    def __call__(self, path, stream_index, *, kind, start, duration, cancel=None):
        # the signature the worker calls with, spelled out so a drift fails here
        self.entered.set()
        self.tokens.append(cancel)
        self.targets.append((Path(path), stream_index, kind))
        self.intervals.append((start, duration))
        if not self.gate.wait(60):  # a handshake: returns the instant it is released
            raise AssertionError("the gated extraction was never released")
        if self.answer == "real":
            result = self.real(
                path, stream_index, kind=kind, start=start, duration=duration,
                cancel=cancel,
            )
        elif self.answer == "none":
            result = None  # what the extractor answers for a stream it cannot encode
        else:
            result = self._fabricate(stream_index, kind, start, duration)
        self.done.set()
        return result

    def _fabricate(self, stream_index: int, kind: str, start: Fraction,
                   duration: Fraction) -> StreamPreview:
        """A real file at a name this request owns, plus the record for it.

        The name comes from ``mkstemp`` with the production prefix and suffix, exactly as
        ``media.extractor._claim_output`` claims it, so "which file does this request
        own" has the same answer here as in the real path — and a file the viewer fails
        to remove is a file a test can find.  With ``owns_dir`` on, that name is claimed
        inside a fresh ``ve_preview_*`` directory this seam made — what the real extractor
        does when it is handed no ``out_dir`` — and the record states that directory as
        the one the request owns.
        """
        self.out_dir.mkdir(parents=True, exist_ok=True)
        owned_dir: Path | None = None
        directory = self.out_dir
        if self.owns_dir:
            directory = Path(
                tempfile.mkdtemp(prefix="ve_preview_", dir=str(self.out_dir))
            )
            owned_dir = directory
        handle, name = tempfile.mkstemp(
            dir=str(directory), prefix=f"stream_{stream_index}_",
            suffix=".mka" if kind == "audio" else ".mp4",
        )
        with os.fdopen(handle, "wb") as file:
            file.write(b"a fabricated preview window, not a container\n")
        path = Path(name)
        self.created.append(path)
        self.owned_dirs.append(owned_dir)
        return StreamPreview(
            path=path, window_start=start, duration=duration, owned=True,
            owned_dir=owned_dir,
        )


@pytest.fixture()
def preview_window(qapp_instance, tmp_path, monkeypatch):
    """A window holding one real three-stream film, and the seam in place.

    ``make_mixed`` is 6 s: stream 0 the picture, stream 1 an English 440 Hz track,
    stream 2 a French 880 Hz track — so "which stream was asked for" and "which stream
    came back" are different questions with different answers.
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
    monkeypatch.setattr(preview_worker, "extract_stream_window", seam)
    try:
        yield window, film, seam
    finally:
        seam.gate.set()  # no extraction thread is left parked when the window closes
        window.close()


def pump(app, turns: int = 1) -> None:
    """Give the window's own event loop *turns* chances to deliver something.

    A bare ``processEvents()`` neither sleeps nor waits: it delivers what is posted and
    returns, so a test that wants timer events hands it many turns.
    """
    for _ in range(turns):
        app.processEvents()


def settle(app, predicate, observe=None, cap: int = PUMP_TURNS) -> int:
    """Pump the loop until *predicate* holds, and say how many turns that took.

    The cap is a hang guard, never an expectation. *observe* sees the window after every
    turn, which is how a test can prove a player was never pointed at some file rather
    than only that it is not pointed at it now.
    """
    turns = 0
    while not predicate() and turns < cap:
        pump(app)
        turns += 1
        if observe is not None:
            observe()
    assert predicate(), f"the window did not reach that point in {turns} event-loop turns"
    return turns


def status_log(viewer) -> list[str]:
    """Every message the viewer emitted, in order, however the status bar reads now.

    The playback backend answers a fabricated preview file with an error of its own, and
    that lands in the same status line; recording what the viewer itself said keeps the
    check about the viewer's report rather than about an offscreen backend.
    """
    seen: list[str] = []
    viewer.statusMessage.connect(seen.append)
    return seen


def preview_files(directory: Path) -> list[str]:
    """The seam-written preview files still on disk, by name."""
    if not directory.is_dir():
        return []
    return sorted(path.name for path in directory.glob("stream_*") if path.is_file())


def attach_one(window, seam, qapp_instance) -> Path:
    """Ask for one preview, let it answer, and return the file it put on the player."""
    viewer = window.source_viewer
    viewer.preview_button.click()
    seam.gate.set()
    settle(qapp_instance, lambda: viewer.preview is not None)
    return viewer.preview.path


# --------------------------------------------------------------------------- tests


def test_the_preview_button_submits_work_and_the_window_keeps_running(
    preview_window, qapp_instance
):
    """The point of the task: the extraction is not the window's problem any more.

    The real extractor runs — real FFmpeg, real fixture, real owned output file — and the
    window is pumped while it is still inside it.
    """
    window, _film, seam = preview_window
    seam.answer = "real"
    viewer = window.source_viewer
    asset = window.session.document.assets[0]
    stream = asset.metadata.stream(2)
    viewer.set_source(asset, stream)
    before = viewer.player.source().toString()

    viewer.preview_button.click()
    assert seam.entered.wait(60), "the extraction thread never reached the extractor"
    request = viewer._preview_request
    assert request is not None, "the viewer forgot the request it submitted"
    assert seam.tokens[-1] is request.token, "the extraction was handed someone else's token"
    assert seam.targets[-1] == (Path(asset.path), 2, "audio"), "the wrong stream was asked for"
    # the interval is exactly the one the synchronous call computed
    assert seam.intervals[-1] == (stream.origin, stream.end_time - stream.origin)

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
            f"the event loop ran {turns} turns and the {HEARTBEAT_MS} ms heartbeat ticked "
            f"{len(ticks)} times while the extraction was pending: previewing still "
            "freezes the window"
        )
        assert turns < PUMP_TURNS, "the heartbeat needed every turn available to it"
        assert not seam.done.is_set(), "the extraction ran past the gate the test holds"
        assert viewer.preview is None, "a preview landed while its extraction was pending"
        assert viewer.player.source().toString() == before, (
            "the player changed source while the extraction was pending"
        )
        measurement = (
            f"heartbeat: {len(ticks)} ticks of {HEARTBEAT_MS} ms in {turns} "
            f"processEvents() turns, extraction still pending"
        )
        print(measurement)
        if MEASURE_FILE:
            Path(MEASURE_FILE).write_text(measurement + "\n", encoding="utf-8")
    finally:
        heartbeat.stop()

    seen = status_log(viewer)
    seam.gate.set()
    assert seam.done.wait(60), "the real extraction never answered"
    settle(qapp_instance, lambda: viewer.preview is not None)
    preview = viewer.preview
    assert preview is not None
    assert preview.path.is_file(), "the extraction's own output file is not on disk"
    assert preview.window_start == stream.origin
    assert viewer.player.source().toLocalFile() == str(preview.path)
    assert "Playing FFmpeg PREVIEW of audio stream #2" in viewer.provenance.text()
    assert any(message.startswith("Stream preview ready:") for message in seen), seen
    assert viewer._current_window_start() == preview.window_start


def test_a_stream_switch_drops_the_old_answer_and_its_owned_file(
    preview_window, qapp_instance
):
    """The answer for stream 1 must not land in a window that has moved to stream 2."""
    window, _film, seam = preview_window
    viewer = window.source_viewer
    asset = window.session.document.assets[0]
    seam.gate.set()
    viewer.set_source(asset, asset.metadata.stream(1))
    viewer.preview_button.click()
    assert seam.done.wait(60), "the first extraction never answered"
    stale = seam.created[-1]
    assert stale.is_file(), "the first request produced no file of its own"

    # the answer is already on its way to this thread; the switch happens before the
    # loop gets a turn, which is exactly the race this task is about
    viewer.set_source(asset, asset.metadata.stream(2))
    assert seam.tokens[-1].is_set(), "switching the stream did not stop its extraction"
    assert viewer._preview_request is None, "the abandoned request is still held"
    viewer.preview_button.click()  # a fresh request for the stream now on screen

    shown: list[str] = []
    settle(qapp_instance, lambda: viewer.preview is not None,
           observe=lambda: shown.append(viewer.player.source().toLocalFile()))
    preview = viewer.preview
    assert str(stale) not in shown, "the player pointed at the discarded answer"
    assert not stale.exists(), "the discarded answer left its owned file on disk"
    assert preview.path == seam.created[-1] and preview.path.is_file()
    assert preview.path != stale
    assert viewer.player.source().toLocalFile() == str(preview.path)
    assert len(seam.tokens) == 2, "the follow-up request never reached the extractor"
    assert seam.targets[1] == (Path(asset.path), 2, "audio")
    # the discarded request's file is the only one that was ever a candidate, and the
    # preview now in the player is the one that stays
    assert preview_files(seam.out_dir) == [preview.path.name]


def test_a_second_preview_releases_the_file_the_first_one_owned(
    preview_window, qapp_instance
):
    """One viewer, one owned preview at a time: the older file does not linger."""
    window, _film, seam = preview_window
    viewer = window.source_viewer
    viewer.set_source(window.session.document.assets[0],
                      window.session.document.assets[0].metadata.stream(1))
    first = attach_one(window, seam, qapp_instance)
    assert first.is_file()

    seam.gate.set()
    viewer.preview_button.click()
    settle(qapp_instance, lambda: len(seam.created) == 2)
    second = seam.created[-1]
    settle(qapp_instance, lambda: viewer.preview is not None and viewer.preview.path == second)
    assert not first.exists(), (
        "the replaced preview was dropped from the attribute but left on disk"
    )
    assert second.is_file(), "the preview now in the player is gone"
    assert viewer.player.source().toLocalFile() == str(second)
    assert preview_files(seam.out_dir) == [second.name]


def test_whole_file_playback_cancels_the_pending_request_and_releases_the_preview(
    preview_window, qapp_instance
):
    """Whole-file playback replaces what the player showed, file included."""
    window, film, seam = preview_window
    viewer = window.source_viewer
    viewer.set_source(window.session.document.assets[0],
                      window.session.document.assets[0].metadata.stream(2))
    seen = status_log(viewer)
    attached = attach_one(window, seam, qapp_instance)

    seam.gate.clear()
    viewer.preview_button.click()
    settle(qapp_instance, lambda: len(seam.tokens) == 2)
    pending_token = seam.tokens[-1]
    viewer.whole_file_button.click()
    assert pending_token.is_set(), "whole-file playback left the extraction running"
    # the preview the player was showing is no longer shown, so it goes with it
    assert not attached.exists(), "whole-file playback left the preview it replaced behind"
    assert viewer.preview is None

    seam.gate.set()  # the abandoned request now answers, successfully and late
    settle(qapp_instance, lambda: len(seam.created) == 2)
    late = seam.created[-1]
    settle(qapp_instance, lambda: not late.exists())
    assert viewer.player.source().toLocalFile() == str(film)
    assert viewer._current_window_start() == F(0), "seeking adopted a discarded window"
    assert preview_files(seam.out_dir) == [], "an obsolete owned output survived shutdown of it"
    report = " ".join(seen).lower()
    assert "could not extract" not in report, seen


def test_stopping_the_player_cancels_the_pending_request_and_keeps_the_preview(
    preview_window, qapp_instance
):
    """Stop is not a replacement: the current preview survives, the pending one does not."""
    window, _film, seam = preview_window
    viewer = window.source_viewer
    viewer.set_source(window.session.document.assets[0],
                      window.session.document.assets[0].metadata.stream(1))
    attached = attach_one(window, seam, qapp_instance)

    seam.gate.clear()
    viewer.preview_button.click()
    settle(qapp_instance, lambda: len(seam.tokens) == 2)
    pending_token = seam.tokens[-1]
    # the viewer's own stop, which is the method behind the Stop button and the same
    # one the mode switch and window shutdown call; the button a user presses is driven
    # by name in
    # ``test_the_stop_button_ends_a_pending_extraction_and_removes_its_output``
    viewer.stop()
    assert pending_token.is_set(), "stopping the player left the extraction running"

    seam.gate.set()
    settle(qapp_instance, lambda: len(seam.created) == 2)
    late = seam.created[-1]
    settle(qapp_instance, lambda: not late.exists())
    assert attached.is_file(), "stop removed the preview file the player was showing"
    assert viewer.preview is not None and viewer.preview.path == attached
    assert viewer.player.source().toLocalFile() == str(attached)
    assert viewer._current_window_start() == viewer.preview.window_start
    assert preview_files(seam.out_dir) == [attached.name]
    assert "could not extract" not in " ".join(status_log(viewer)).lower()


def test_a_failed_extraction_says_so_and_plays_nothing_in_its_place(
    preview_window, qapp_instance
):
    """The ordinary ``None`` keeps its own report, and substitutes no other media."""
    window, _film, seam = preview_window
    viewer = window.source_viewer
    viewer.set_source(window.session.document.assets[0],
                      window.session.document.assets[0].metadata.stream(2))
    attached = attach_one(window, seam, qapp_instance)
    seen = status_log(viewer)

    seam.answer = "none"
    viewer.preview_button.click()
    settle(qapp_instance, lambda: any("could not extract" in m for m in seen))
    message = [m for m in seen if "could not extract" in m][-1]
    assert message == (
        "FFmpeg could not extract a preview of this stream; nothing was played in its place."
    ), message
    assert viewer.preview is not None and viewer.preview.path == attached
    assert attached.is_file(), "the failed request's replacement removed a live preview"
    assert viewer.player.source().toLocalFile() == str(attached)
    assert viewer._current_window_start() == viewer.preview.window_start, (
        "seeking adopted the failed window"
    )
    assert preview_files(seam.out_dir) == [attached.name], "the failure left an output behind"
    assert viewer._preview_request is None


def test_a_preview_cut_from_a_replaced_file_is_never_played(
    preview_window, qapp_instance
):
    """The bytes were re-encoded while FFmpeg was reading them.

    The submission still passes its own availability check — the file is the recorded
    one at that moment — so this is only catchable when the answer comes back, which is
    why the identity captured at submission is compared again before the player is
    touched.
    """
    window, film, seam = preview_window
    viewer = window.source_viewer
    viewer.set_source(window.session.document.assets[0],
                      window.session.document.assets[0].metadata.stream(1))
    attached = attach_one(window, seam, qapp_instance)
    seen = status_log(viewer)

    seam.gate.clear()
    viewer.preview_button.click()
    settle(qapp_instance, lambda: len(seam.tokens) == 2)
    film.write_bytes(film.read_bytes() + b" a different encode at the same name\n")
    seam.gate.set()

    settle(qapp_instance, lambda: len(seam.created) == 2)
    late = seam.created[-1]
    settle(qapp_instance, lambda: any("cannot play this source" in m.lower() for m in seen))
    settle(qapp_instance, lambda: not late.exists())
    assert attached.is_file(), "the refusal deleted the preview the player was showing"
    assert viewer.preview is not None and viewer.preview.path == attached
    assert viewer.player.source().toLocalFile() == str(attached)
    assert viewer._current_window_start() == viewer.preview.window_start
    assert any("not the file recorded here" in m for m in seen), seen


def test_a_replaced_session_drops_the_pending_answer_and_keeps_the_current_preview(
    preview_window, qapp_instance
):
    """New mid-extraction: the old request's success belongs to a project that is gone."""
    window, _film, seam = preview_window
    viewer = window.source_viewer
    viewer.set_source(window.session.document.assets[0],
                      window.session.document.assets[0].metadata.stream(1))
    attached = attach_one(window, seam, qapp_instance)
    epoch_before = window.bin_controller.session_epoch

    seam.gate.clear()
    viewer.preview_button.click()
    settle(qapp_instance, lambda: len(seam.tokens) == 2)
    pending_token = seam.tokens[-1]

    window._new_project()  # a different project is on screen now
    assert window.bin_controller.session_epoch == epoch_before + 1
    assert pending_token.is_set(), "the replaced session's extraction was never stopped"
    assert viewer._preview_request is None, "New left a request this session owns"

    seam.gate.set()  # it answers successfully, and late
    settle(qapp_instance, lambda: len(seam.created) == 2)
    late = seam.created[-1]
    shown: list[str] = []
    settle(qapp_instance, lambda: not late.exists(),
           observe=lambda: shown.append(viewer.player.source().toLocalFile()))
    assert str(late) not in shown, "a discarded answer from the replaced session reached the player"
    assert attached.is_file(), "the file the player is showing was treated as obsolete"
    assert viewer.player.source().toLocalFile() == str(attached)
    assert viewer.preview is not None and viewer.preview.path == attached
    # the new session itself is exactly as New left it
    assert tuple(window.session.document.assets) == () and not window.session.is_dirty
    assert not window.session.can_undo and not window.session.can_redo


# ------------------------------------------------ the directory an extraction made itself
#
# TASK_19e: a request that is handed no directory makes a unique ``ve_preview_*`` one and
# states that on its answer, so releasing a preview takes the directory with it once the
# extraction's own output is gone — and never a directory it was handed, nor one that
# still holds something. Here every request makes its own directory, and the directory the
# seam was handed stands in for the supplied kind: its sentinel file surviving, and no
# ``ve_preview_*`` directory left inside it, is what "only what it owned" measures.


def test_a_replacement_and_an_obsolete_answer_release_only_what_they_own(
    preview_window, qapp_instance
):
    """Replacement, obsolete completion and release: owned files *and* directories go."""
    window, film, seam = preview_window
    seam.owns_dir = True
    viewer = window.source_viewer
    asset = window.session.document.assets[0]
    viewer.set_source(asset, asset.metadata.stream(1))
    film_size = film.stat().st_size
    seam.out_dir.mkdir(parents=True, exist_ok=True)
    sentinel = seam.out_dir / "caller-file.txt"
    sentinel.write_text("a file in a directory the caller supplied\n", encoding="utf-8")

    first = attach_one(window, seam, qapp_instance)
    first_dir = viewer.preview.owned_dir
    assert first_dir is not None and first_dir.name.startswith("ve_preview_"), (
        "an extraction that made its own directory does not say that it owns it"
    )
    assert first.parent == first_dir, "the answer is not inside the directory it owns"
    assert first.is_file() and first_dir.is_dir()

    # a successful replacement: the older preview's file and its now-empty directory go,
    # and the preview the player is showing keeps both of its own
    seam.gate.set()
    viewer.preview_button.click()
    settle(qapp_instance, lambda: len(seam.created) == 2)
    second, second_dir = seam.created[-1], seam.owned_dirs[-1]
    assert second_dir is not None and second.parent == second_dir
    settle(qapp_instance, lambda: viewer.preview is not None
           and viewer.preview.path == second)
    assert not first.exists(), (
        "the replaced preview was dropped from the attribute but left on disk"
    )
    assert not first_dir.exists(), (
        "the replaced preview left its now-empty ve_preview_* directory behind"
    )
    assert second.is_file() and second_dir.is_dir(), (
        "releasing the older preview took something away from the one now playing"
    )
    assert viewer.player.source().toLocalFile() == str(second)

    # an obsolete completion: Stop is not a release, so the live preview keeps its file
    # and its directory while the late answer's own pair goes when it lands late
    seam.gate.clear()
    viewer.preview_button.click()
    settle(qapp_instance, lambda: len(seam.tokens) == 3)
    viewer.stop()
    assert seam.tokens[-1].is_set(), "stopping left the extraction running"
    seam.gate.set()
    settle(qapp_instance, lambda: len(seam.created) == 3)
    late, late_dir = seam.created[-1], seam.owned_dirs[-1]
    assert late_dir is not None and late.parent == late_dir
    settle(qapp_instance, lambda: not late.exists() and not late_dir.exists())
    assert second.is_file() and second_dir.is_dir(), (
        "an obsolete answer removed what the player was still showing"
    )
    assert viewer.player.source().toLocalFile() == str(second)
    assert viewer.preview is not None and viewer.preview.path == second

    # releasing the source: whole-file playback takes the preview it replaces, file and
    # directory, and reaches nothing else
    viewer.whole_file_button.click()
    assert viewer.preview is None
    assert not second.exists(), (
        "releasing the source left the preview file it replaced behind"
    )
    assert not second_dir.exists(), (
        "releasing the source left the empty ve_preview_* directory behind"
    )
    assert seam.out_dir.is_dir(), "a directory the caller supplied was removed"
    assert sentinel.read_text(encoding="utf-8") == (
        "a file in a directory the caller supplied\n"
    ), "a release changed a file in a directory the caller supplied"
    assert list(seam.out_dir.glob("ve_preview_*")) == [], (
        "an owned ve_preview_* directory outlived the preview that made it"
    )
    assert film.is_file() and film.stat().st_size == film_size, (
        "the imported media changed while its previews were released"
    )


# ------------------------------------------------------- the visible Stop control
#
# TASK_19c: the Stop button in the source viewer used to be built disabled and left that
# way, and its own click was wired to ``player.stop`` alone — so the control a user
# reaches for neither appeared pressable nor ended the extraction that was actually
# running. Both checks here press **that button** (``QPushButton.click`` does nothing to a
# disabled button, which is exactly the difference between the broken and the fixed
# control) rather than the method behind it.


def test_the_stop_button_ends_a_pending_extraction_and_removes_its_output(
    preview_window, qapp_instance
):
    """Stop while the extraction is pending: its token, no attach, its file gone."""
    window, _film, seam = preview_window
    viewer = window.source_viewer
    viewer.set_source(window.session.document.assets[0],
                      window.session.document.assets[0].metadata.stream(1))
    before = viewer.player.source().toString()
    # nothing is pending and nothing is playing, so Stop must not be offered
    assert not viewer.stop_button.isEnabled(), "Stop was enabled with nothing to stop"

    viewer.preview_button.click()
    assert seam.entered.wait(60), "the extraction thread never reached the extractor"
    # the control is live for exactly as long as the pass is
    assert viewer.stop_button.isEnabled(), (
        "Stop stayed disabled while the extraction was pending, so the button a user "
        "presses cannot end it"
    )
    settle(qapp_instance, lambda: len(seam.tokens) == 1)
    pending_token = seam.tokens[-1]

    viewer.stop_button.click()  # the button, not ``viewer.stop()``
    assert pending_token.is_set(), "clicking Stop did not set that request's token"
    assert viewer._preview_request is None, "Stop left the request held"
    assert not viewer.stop_button.isEnabled(), (
        "Stop stayed enabled after its request had been abandoned and nothing was playing"
    )

    seam.gate.set()  # the abandoned pass now answers, successfully and late
    settle(qapp_instance, lambda: len(seam.created) == 1)
    late = seam.created[-1]
    shown: list[str] = []
    settle(qapp_instance, lambda: not late.exists(),
           observe=lambda: shown.append(viewer.player.source().toLocalFile()))
    assert viewer.preview is None, "the late answer was attached after Stop"
    assert str(late) not in shown, "the player pointed at the answer Stop discarded"
    assert not late.exists(), "Stop left the abandoned answer's owned output on disk"
    assert viewer.player.source().toString() == before, "Stop moved the player's source"
    assert viewer._current_window_start() == F(0), "seeking adopted a stopped window"
    assert preview_files(seam.out_dir) == [], "the stopped request's output survived"
    assert not viewer.stop_button.isEnabled(), (
        "the discarded answer left Stop enabled with nothing outstanding"
    )


def test_the_stop_button_stops_playback_and_leaves_nothing_active_enabled(
    preview_window, qapp_instance
):
    """Stop during playback, pressed on the button: the player stops and so does Stop."""
    window, film, _seam = preview_window
    viewer = window.source_viewer
    viewer.set_source(window.session.document.assets[0],
                      window.session.document.assets[0].metadata.stream(1))
    assert not viewer.stop_button.isEnabled()

    viewer.whole_file_button.click()
    # the real playback backend, playing the real fixture file
    settle(qapp_instance, lambda: viewer.player.playbackState() == QMediaPlayer.PlayingState)
    assert viewer.stop_button.isEnabled(), "Stop was disabled while this source was playing"

    viewer.stop_button.click()
    settle(qapp_instance, lambda: viewer.player.playbackState() == QMediaPlayer.StoppedState)
    assert viewer.player.playbackState() == QMediaPlayer.StoppedState, "the player kept running"
    # nothing is playing and no extraction is in flight: no active action may stay enabled
    assert not viewer.stop_button.isEnabled(), "Stop stayed enabled on a stopped player"
    assert viewer._preview_request is None
    assert not viewer.stream_preview_controller.running
    assert viewer.play_button.text() == "Play"
    assert viewer.play_button.isEnabled()
    # Stop is not a replacement: the whole-file source it stopped stays on the player
    assert viewer.player.source().toLocalFile() == str(film)
