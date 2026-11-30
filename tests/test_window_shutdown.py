"""Window close is one shutdown **order**, not a chain of waits (TASK_22b).

Every background owner of this window already answers the same pair: ``request_stop()``
(idempotent, never waits, one-way, refuses new work, cancels what is active and pending)
and ``join(timeout_ms)`` (implies that stop, plain wait, ``True`` only when it owns no
thread and no child any more). What had never been assembled was the window's own use of
them, and the defects that survive without it, each recorded as a deferred finding at
TASK_22a1-a7 and settled here:

* shutdown waited on owners one at a time with ``wait_finished()`` — an **event-pumping**
  loop — so answers arrived in the middle of the window's own teardown, and nobody read
  the answer of any join at all;
* the source viewer's current stream preview was never released, so its owned file and its
  ``ve_preview_*`` directory outlived the window;
* the preview cache was closed and pruned whether or not the render writing into it had
  actually stopped, so a still-live render could publish into a directory the window had
  just freed;
* a refusal from a stopped owner was ignored, so a window that had stopped its background
  work still reported a relink as "Probing …", still offered Stop for an extraction that
  never started, and still asked a stopped decoration layer for work.

Why the checks are shaped like this.

* **The owners are barriers, not timing.** The eight owners are replaced by stand-ins that
  record every call into one shared list and answer ``join`` the way the real contract
  does — they wait for the caller's own timeout on a gate only this file opens and answer
  ``False`` while that gate is closed — so a slow owner really slows a shutdown pass down
  instead of being pretended away. "Every owner is stopped before any owner is waited on",
  "a slow owner keeps the window alive", "a Qt timer, not an event pump, completes the
  close", "identities first, then stops, then joins" and "players before files, files
  after joins" are read off the recorded order, never inferred from elapsed time.
* **The files are real.** The cache's own entry and its own staging leftover, and the
  viewer's owned ``StreamPreview`` file inside a ``ve_preview_*`` directory, are real
  files on disk, and every ``join`` records whether each still exists **at the moment of
  that join**. "Nothing this window owns is removed before the owner that made it has
  joined" is then an observation taken at the moment it is about, and a completed close
  really deletes them.
* **The real owners appear too.** Three checks leave the owners alone: one parks a real
  decode inside the window's real decoration layer (``gui_helpers.parked_decoration_decoding``)
  so that "a running thread is not destroyed by a close" is measured on a live ``QThread``;
  one runs New/Open against the real controllers, so "New/Open cancels the old session's
  work without shutting the reusable owners down" is not a claim about fakes; and one
  delivers a real still controller's answer to a closed window.

* **The real owners are driven too (TASK_22b2).** A stand-in answers ``join`` because this
  file wrote that answer, so it cannot show that the close path reaches the objects the
  window really owns. The second half of this file inverts the fixture: all eight owners are
  the window's real controllers, with their real threads and their real contracts, and the
  **work** is what is stood in for — each owner at the one name through which it reaches
  FFmpeg, with the gate that owner's own TASK_22 stop test established. ``OwnerCalls`` wraps
  ``request_stop``/``join`` **on the real object** and returns the controller's own answer,
  so "this window joined that owner, and that owner's join said ``True``" is read off the
  trace and then re-measured with ``join(0)`` once the close has completed.

Nothing here sleeps and hopes: every wait is on a gate this file owns, on ``join``'s own
timeout, or on a Qt timer reached through the ordinary event loop. None of it is a claim
about how a real film looks or sounds, and the process-level shutdown proof is TASK_22c.
"""

from __future__ import annotations

import contextlib
import hashlib
import queue
import shutil
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from fractions import Fraction as F
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import pytest
from PySide6.QtCore import SignalInstance
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QDialog, QMessageBox

from core_helpers import audio_source
from gui_helpers import install_document, media_record, offline_asset, parked_decoration_decoding
from media_fixtures import HAS_FFMPEG, make_colour_steps, make_mixed, make_tone
from test_import_jobs import files
from test_import_stop import BarrierProbe
from test_prepared_audio_cache import base_lookup, store_keys
from test_prepared_audio_cache import prepare as store_prepare
from test_preview_generation import _GatedRender
from test_preview_gui import composition as preview_composition
from test_relink_async import GatedProbe
from test_relink_async import composition as relink_composition
from test_render_cancellation import live_children, live_runner_threads
from test_render_stop import GatedRender
from test_source_preview_async import GatedExtraction, probed_asset
from test_source_step_mailbox import _BlockedStepDecode
from test_still_mailbox import _BlockingDecode
from test_ui_decorations import spaced_clips, spies, wait_for
from video_editor.core.commands import RegisterSourceCommand
from video_editor.core.model import Project, Track, TrackKind
from video_editor.diagnostics import MediaToolStatus, ToolStatus
from video_editor.media import importer as importer_module
from video_editor.media.extractor import StreamPreview, extract_stream_window
from video_editor.media.ffprobe import CANCELLED_MESSAGE
from video_editor.render.prepared_audio import PreparedAudioRefused
from video_editor.ui import main_window as window_module
from video_editor.ui import preview_worker, relink_worker, render_worker
from video_editor.ui.main_window import (
    RELINK_REFUSED,
    MainWindow,
    _PreviewRequest,
    _RelinkRequest,
    _SourceStepRequest,
)

ZERO = F(0)

#: the names this window gives its background owners
OWNER_NAMES = (
    "imports",
    "export",
    "composition preview",
    "composition still",
    "source step",
    "relink",
    "stream preview",
    "decorations",
)

#: A window with no FFmpeg is deliberate: the shutdown **order** is under test, and a
#: window that can reach a renderer starts one on every document change. With the tools
#: reported unavailable, the composition paths refuse up front, so no check in this file
#: waits on or has to clean up a child process.
NO_TOOLS = MediaToolStatus(
    ffmpeg=ToolStatus("ffmpeg", None, None, "ffmpeg not found on PATH"),
    ffprobe=ToolStatus("ffprobe", None, None, "ffprobe not found on PATH"),
)


def composition() -> Project:
    """Two registered sound streams of their own files, no clips yet."""
    project = Project()
    project = RegisterSourceCommand(audio_source("sound", end=F(60), origin=ZERO)).apply(project)
    project = RegisterSourceCommand(audio_source("dub", end=F(60), origin=ZERO)).apply(project)
    return project.with_tracks(
        (Track("v", TrackKind.VIDEO, "V1"), Track("a", TrackKind.AUDIO, "A1"))
    )


class FakeOwner:
    """One window owner, replaced by a barrier this file holds.

    It records the two calls the TASK_22 contract gives an owner, in the order the window
    makes them, and answers ``join`` the way the real contract answers it: it waits up to
    the caller's own timeout for a gate only this file opens and reports ``False`` while
    that gate is closed. The **withdrawal** calls (``invalidate``, ``cancel``,
    ``cancel_all``) are recorded too, because "this answer belongs to nobody" has to
    happen before the worker is stopped, and a fake that swallowed them would let a
    shutdown that stops first and invalidates later pass unnoticed.

    ``observe`` paths are checked **inside** every ``join``, which is what turns "that
    file was still there when this owner joined" into a measurement at that moment.
    """

    def __init__(
        self,
        name: str,
        trace: list[tuple],
        *,
        gate: threading.Event | None = None,
        observe: tuple[Path, ...] = (),
    ) -> None:
        self.name = name
        self.trace = trace
        self.gate = gate
        self.observe = observe
        self.running = False
        self.stops = 0
        self.joins = 0
        self._stopping = False

    @property
    def stopping(self) -> bool:
        return self._stopping

    def request_stop(self) -> None:
        self.stops += 1
        self._stopping = True
        self.trace.append(("stop", self.name))

    def join(self, timeout_ms: int) -> bool:
        assert isinstance(timeout_ms, int) and not isinstance(timeout_ms, bool)
        assert timeout_ms >= 0, f"join was handed {timeout_ms!r} ms"
        self.joins += 1
        joined = self.gate is None or self.gate.wait(timeout_ms / 1000.0)
        self.trace.append(
            ("join", self.name, joined, tuple(path.exists() for path in self.observe))
        )
        return joined

    # the withdrawal calls, which belong before any stop
    def invalidate(self) -> None:
        self.trace.append(("invalidate", self.name))

    def cancel(self) -> None:
        self.trace.append(("cancel", self.name))

    def cancel_all(self) -> None:
        self.trace.append(("cancel_all", self.name))


class FakePlayer:
    """Stands in for a Qt player: records the calls and always reports stopped."""

    def __init__(self, trace: list[tuple], label: str) -> None:
        self.trace = trace
        self.label = label
        self._source = ""

    def stop(self) -> None:
        self.trace.append(("player stop", self.label))

    def setSource(self, url) -> None:
        self._source = url.toLocalFile()
        self.trace.append(("player source", self.label, self._source))

    def source(self):
        return SimpleNamespace(
            toString=lambda: self._source, toLocalFile=lambda: self._source
        )

    def playbackState(self):
        return QMediaPlayer.PlaybackState.StoppedState


class RecordingCache:
    """The window's real preview cache, with its two release calls put on the trace.

    Everything else is delegated, so ``prune_orphans`` and ``close`` really delete, and
    what is measured is the cache's own files.
    """

    def __init__(self, real, trace: list[tuple]) -> None:
        self._real = real
        self._trace = trace

    def close(self):
        self._trace.append(("cache close",))
        return self._real.close()

    def prune_orphans(self):
        self._trace.append(("cache prune",))
        return self._real.prune_orphans()

    def __getattr__(self, item):
        return getattr(self._real, item)


class Harness(NamedTuple):
    """A window, the barriers standing in for its owners, and the owned files it must free."""

    window: MainWindow
    trace: list[tuple]
    owners: dict[str, FakeOwner]
    gates: dict[str, threading.Event]
    cache_entry: Path
    cache_leftover: Path
    preview_file: Path
    preview_dir: Path


def bare_window(qapp_instance, monkeypatch, tmp_path) -> MainWindow:
    """A window with one document and offline media, confined to *tmp_path*."""
    _environment(monkeypatch, tmp_path)
    win = MainWindow(media_status=NO_TOOLS)
    install_document(win, composition(), (offline_asset("sound"), offline_asset("dub")))
    win.show()
    qapp_instance.processEvents()
    return win


def material_window(qapp_instance, monkeypatch, tmp_path) -> MainWindow:
    """A window whose one clip has decodable material, so decorations are really asked for.

    The file is a stub because the decoration extractors are replaced by the test's
    barrier: what has to be real is the *material* the window plans against — a record
    whose file is there and matches its recorded identity.
    """
    _environment(monkeypatch, tmp_path, autosave="0")
    sound = tmp_path / "sound.wav"
    sound.write_bytes(b"never decoded: the extractors are the barrier")
    project = Project(tracks=(Track("at", TrackKind.AUDIO, "A"),), clips=spaced_clips(1))
    project = RegisterSourceCommand(audio_source("aa", end=F(30), origin=ZERO)).apply(project)
    win = MainWindow(media_status=NO_TOOLS)
    install_document(win, project, (media_record(sound, "aa"),))
    win.show()
    qapp_instance.processEvents()
    return win


def _environment(monkeypatch, tmp_path: Path, autosave: str = "60") -> None:
    """Confine the caches and recovery snapshots to this test's directory."""
    monkeypatch.setenv("VIDEO_EDITOR_PREVIEW_DIR", str(tmp_path / "previews"))
    monkeypatch.setenv("VIDEO_EDITOR_RECOVERY_DIR", str(tmp_path / "recovery"))
    monkeypatch.setenv("VIDEO_EDITOR_AUTOSAVE_SECONDS", autosave)


def _owned_files(win: MainWindow, tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """Put real files where this window owns them: cache entry, staging leftover, preview.

    The preview is the shape the extractor leaves behind when it made its own directory —
    the file inside a ``ve_preview_*`` directory the answer reports owning — because that
    pair is what the close path has to release (the deferred TASK_22a6 finding).
    """
    cache_root = win.preview_cache.root
    cache_root.mkdir(parents=True, exist_ok=True)
    entry = cache_root / f"preview-{'a' * 40}.mp4"
    entry.write_bytes(b"a cached preview of a composition that is gone")
    leftover = cache_root / f"preview-{'b' * 40}.{'c' * 8}.partial.mp4"
    leftover.write_bytes(b"a staging file an interrupted render left behind")

    preview_dir = tmp_path / "ve_preview_test"
    preview_dir.mkdir(parents=True, exist_ok=True)
    preview_file = preview_dir / "stream-1.wav"
    preview_file.write_bytes(b"an extracted window this viewer is holding")
    win.source_viewer.preview = StreamPreview(
        path=preview_file, window_start=ZERO, duration=F(6), owned=True, owned_dir=preview_dir
    )
    return entry, leftover, preview_file, preview_dir


def indices(trace: list[tuple], kind: str) -> list[int]:
    """The positions in *trace* of the entries of *kind*."""
    return [position for position, entry in enumerate(trace) if entry[0] == kind]


@pytest.fixture
def gated_window(qapp_instance, monkeypatch, tmp_path):
    """Builds a window whose eight owners are barriers; *slow* names the ones that hold.

    The owners that were replaced are stopped and joined by this fixture's teardown, so no
    check can leave a real ``QThread`` behind, and every gate is opened as a last resort —
    an owner that cannot end would leave a running thread nobody owns.
    """
    built: list[tuple[Harness, list[tuple[str, object]]]] = []

    def build(slow: tuple[str, ...] = ()) -> Harness:
        win = bare_window(qapp_instance, monkeypatch, tmp_path)
        trace: list[tuple] = []
        gates = {name: threading.Event() for name in slow}
        entry, leftover, preview_file, preview_dir = _owned_files(win, tmp_path)
        observe = (entry, leftover, preview_file)
        owners = {
            name: FakeOwner(name, trace, gate=gates.get(name), observe=observe)
            for name in OWNER_NAMES
        }
        originals = win._shutdown_owners()
        win.bin_controller.importer = owners["imports"]
        win.render_controller = owners["export"]
        win.preview_controller = owners["composition preview"]
        win.still_controller = owners["composition still"]
        win.source_step_controller = owners["source step"]
        win.relink_controller = owners["relink"]
        win.source_viewer.stream_preview_controller = owners["stream preview"]
        win.decorations = owners["decorations"]
        win.preview_cache = RecordingCache(win.preview_cache, trace)
        win.preview_player = FakePlayer(trace, "preview player")
        win.source_viewer.player = FakePlayer(trace, "source player")
        harness = Harness(
            win, trace, owners, gates, entry, leftover, preview_file, preview_dir
        )
        built.append((harness, originals))
        return harness

    yield build

    for harness, originals in built:
        for gate in harness.gates.values():
            gate.set()
        for name, real in originals:
            real.request_stop()
            assert real.join(10_000) is True, f"{name} still owned a thread after the check"
        harness.window.deleteLater()
        for _ in range(3):
            qapp_instance.processEvents()


# ------------------------------------------------------------------ the close order


def test_closing_signals_every_owner_before_it_waits_for_any_of_them(gated_window):
    """Acceptance 1: all eight ``request_stop()`` calls, then the joins, then the release."""
    harness = gated_window()
    win, trace = harness.window, harness.trace
    assert win.recovery_timer.isActive(), "the autosave timer this close must stop is not running"

    assert win.close() is True
    assert win._closing and win._media_released
    assert not win.recovery_timer.isActive(), "close left the autosave timer running"

    stops = sorted(entry[1] for entry in trace if entry[0] == "stop")
    assert stops == sorted(OWNER_NAMES), stops
    for name in OWNER_NAMES:
        assert harness.owners[name].stops == 1, f"{name} was stopped more than once"
        assert harness.owners[name].stopping
    joins = [entry for entry in trace if entry[0] == "join"]
    assert sorted(entry[1] for entry in joins) == sorted(OWNER_NAMES), joins
    assert all(entry[2] for entry in joins), "a shutdown pass reported an owner still owned"

    # the whole point: not one join before the last stop
    last_stop = max(indices(trace, "stop"))
    assert min(indices(trace, "join")) > last_stop, trace

    # the withdrawal calls, which make a late answer belong to nobody, come before any stop
    withdrawals = [
        entry for entry in trace if entry[0] in ("invalidate", "cancel", "cancel_all")
    ]
    assert sorted((entry[0], entry[1]) for entry in withdrawals) == [
        ("cancel", "relink"),
        ("cancel_all", "imports"),
        ("cancel_all", "stream preview"),
        ("invalidate", "composition still"),
        ("invalidate", "source step"),
    ], withdrawals
    assert min(indices(trace, "stop")) > trace.index(withdrawals[0])

    # and the teardown itself happens only after every join, players before owned files
    assert max(indices(trace, "join")) < min(indices(trace, "player source"))
    assert indices(trace, "cache close") and indices(trace, "cache prune")
    assert max(indices(trace, "player source")) < indices(trace, "cache close")[0]
    assert indices(trace, "cache close")[0] < indices(trace, "cache prune")[0]


def test_the_close_is_refused_until_a_slow_owner_joins_and_a_timer_grants_it(
    gated_window, qapp_instance, monkeypatch
):
    """Acceptance 1: a slow owner keeps the window alive; a Qt timer, not a pump, closes it."""
    monkeypatch.setattr(MainWindow, "SHUTDOWN_JOIN_MS", 200)
    harness = gated_window(slow=("composition still",))
    win, trace = harness.window, harness.trace

    assert win.close() is False, "the window let itself be destroyed while an owner ran"
    assert win._closing and not win._media_released
    assert harness.owners["composition still"].stops == 1
    slow = [
        entry for entry in trace if entry[0] == "join" and entry[1] == "composition still"
    ]
    assert slow[0][2] is False, "a gated owner answered as though it had stopped"
    assert indices(trace, "player source") == [], "players released while an owner was live"
    assert indices(trace, "cache close") == [], "the cache was freed while an owner was live"
    assert harness.cache_entry.exists() and harness.cache_leftover.exists()
    assert harness.preview_file.exists() and harness.preview_dir.exists()
    # the second look is a timer on the window: the close path pumped no event loop
    assert win._shutdown_retry_timer.isActive()

    harness.gates["composition still"].set()
    assert wait_for(qapp_instance, lambda: win._media_released, 10.0), (
        "the retry timer never completed the shutdown"
    )
    # one stop per owner across both passes, and the slow owner really was joined again
    for name in OWNER_NAMES:
        assert harness.owners[name].stops == 1, f"{name} was stopped twice"
    assert any(
        entry[1] == "composition still" and entry[2] for entry in trace if entry[0] == "join"
    ), "the slow owner was never re-joined"
    # the deferred close was granted by that timer, with no second close request
    assert indices(trace, "cache close")[0] < indices(trace, "cache prune")[0]
    assert not harness.cache_entry.exists(), "the cached preview outlived the deferred close"
    assert not harness.cache_leftover.exists(), "a staging leftover outlived the deferred close"
    assert not harness.preview_file.exists() and not harness.preview_dir.exists(), (
        "the viewer's owned preview file or its ve_preview_* directory outlived the window"
    )


def test_repeated_close_requests_stop_nothing_and_release_nothing_twice(
    gated_window, qapp_instance, monkeypatch
):
    """Acceptance 1: repeated close is safe — one stop per owner, one release per file."""
    monkeypatch.setattr(MainWindow, "SHUTDOWN_JOIN_MS", 200)
    harness = gated_window(slow=("stream preview",))
    win, trace = harness.window, harness.trace

    assert win.close() is False
    assert win.close() is False
    assert win.close() is False
    for name in OWNER_NAMES:
        assert harness.owners[name].stops == 1, f"{name} was stopped more than once"
    counted = Counter(
        (entry[0], entry[1])
        for entry in trace
        if entry[0] in ("invalidate", "cancel", "cancel_all")
    )
    assert set(counted.values()) == {1}, f"a withdrawal ran more than once: {counted}"
    assert indices(trace, "cache close") == []

    harness.gates["stream preview"].set()
    assert wait_for(qapp_instance, lambda: win._media_released, 10.0)
    assert len(indices(trace, "cache close")) == 1, "the cache was released more than once"
    assert len(indices(trace, "cache prune")) == 1
    assert not harness.cache_entry.exists() and not harness.preview_file.exists()

    # a close after the release touches nothing that has already gone
    seen = len(trace)
    assert win.close() is True
    late = trace[seen:]
    assert late == [], f"a released window stopped or released something again: {late}"


def test_nothing_owned_is_removed_before_the_owner_that_made_it_has_joined(gated_window):
    """Acceptance 2: every join finds the cache files and the preview file still present."""
    harness = gated_window()
    win = harness.window

    assert win.close() is True
    joins = [entry for entry in harness.trace if entry[0] == "join"]
    assert len(joins) == len(OWNER_NAMES)
    for entry in joins:
        cache_entry, leftover, preview = entry[3]
        assert cache_entry and leftover, (
            f"{entry[1]} joined after this window's cache files were gone: {entry}"
        )
        assert preview, f"{entry[1]} joined after the viewer's stream preview was gone: {entry}"
    # and a completed close really does release them
    assert not harness.cache_entry.exists(), "the window's cached preview outlived the close"
    assert not harness.cache_leftover.exists(), "a staging leftover outlived the close"
    assert not harness.preview_file.exists(), "the stream preview file outlived the window"
    assert not harness.preview_dir.exists(), "the owned ve_preview_* directory outlived the window"


# ------------------------------------------------------ no late answer, no lost thread


def test_a_still_that_arrives_after_the_close_never_reaches_the_viewer(
    qapp_instance, monkeypatch, tmp_path
):
    """Acceptance 2: no late UI callback — the request identities are gone, so it is dropped.

    TASK_22a3 left this last line to the window: the still controller's own gate is the
    generation, and the generation survives its stop. So a real request is outstanding,
    this window closes, and an answer carrying that generation is delivered anyway. The
    viewer must not change and no picture may become this window's.
    """
    win = bare_window(qapp_instance, monkeypatch, tmp_path)
    generation = win.still_controller.request(win.session.project, {}, F(1), {})
    win._still_request = generation
    assert generation > 0

    assert win.close() is True
    assert win._still_request is None, "close left a still request outstanding"

    frame = SimpleNamespace(
        output_time=F(1), frame_index=25, source_pts=F(1), payload=object(), source_note=""
    )
    win.still_controller._deliver(generation, frame)
    for _ in range(5):
        qapp_instance.processEvents()

    assert win._still_request is None
    assert win._source_shown is None, "a still decoded for a closed window was shown"
    assert win.output_viewer.shown_source_pts() is None


def test_a_decoration_decode_still_running_keeps_the_window_alive(
    qapp_instance, monkeypatch, tmp_path
):
    """Acceptance 2: no still-running owned worker is destroyed — real owner, real thread.

    Nothing about the owner is faked here: the window's own decoration layer is inside a
    decode when the close is requested, so its join times out, the close is refused, and
    the layer's ``QThread`` is found still running because nothing destroyed it. Once the
    decode ends, the window's retry timer completes the release and the thread is finished.
    """
    monkeypatch.setattr(MainWindow, "SHUTDOWN_JOIN_MS", 200)
    # the barrier is in place before the window is built, so the decoration pass this
    # window runs when its document is installed is the one that gets parked
    gate = parked_decoration_decoding(monkeypatch, honours_token=False)
    win = material_window(qapp_instance, monkeypatch, tmp_path)
    assert gate.wait_for(1, 10.0), "no decoration decode ever started"
    thread = win.decorations._thread
    assert thread.isRunning()

    assert win.close() is False, "the window closed inside its own decoration decode"
    assert thread.isRunning(), "the close left a running QThread behind"
    assert not win._media_released

    gate.release.set()
    assert wait_for(qapp_instance, lambda: win._media_released, 10.0), (
        "the retry timer never finished the close"
    )
    assert not thread.isRunning() and thread.isFinished()
    assert win.decorations.cached_bytes == 0, "a decode stopped by the close filed a decoration"


def test_new_and_open_invalidate_the_old_requests_without_stopping_the_owners(
    qapp_instance, monkeypatch, tmp_path
):
    """New/Open cancel obsolete work and move the identities; the owners keep serving.

    Run against the real controllers, because the point is that no owner was stopped for
    good: a reusable owner whose ``stopping`` flag is set would refuse the work the new
    document wants, and every check below would then pass for the wrong reason.
    """
    win = bare_window(qapp_instance, monkeypatch, tmp_path)
    epoch_before = win.bin_controller.session_epoch
    still_generation = win.still_controller.request(win.session.project, {}, F(1), {})
    win._still_request = still_generation
    win._preview_request = _PreviewRequest(
        generation=1, epoch=epoch_before, key="k", start=ZERO, end=F(4), scale=F(1),
        destination=win.preview_cache.root / "preview-not-here.mp4",
    )
    win._relink_request = _RelinkRequest(
        request_id=1, epoch=epoch_before, document=win.session.document,
        new_path=tmp_path / "replacement.mkv", sharing=(),
    )
    win._source_request = _SourceStepRequest(
        generation=1, clip_id="c0", asset_id="sound", stream_index=1, from_pts=ZERO,
        steps=1, asset_path=None, identity=None,
    )
    assert still_generation > 0

    install_document(win, composition(), (offline_asset("sound"), offline_asset("dub")))

    # every request identity this window held is gone, and the session epoch has moved
    assert win._still_request is None and win._preview_request is None
    assert win._relink_request is None and win._source_request is None
    assert win.bin_controller.session_epoch > epoch_before
    assert not win._closing and not win._media_released

    # no owner was stopped for good, and this window still takes fresh work. Six of the
    # eight report that state as ``stopping``; the import and export owners answer the same
    # stop/join pair with no such property (recorded as a finding), so they are measured by
    # what the contract does give: nothing of theirs is running now, and this window's own
    # fresh request below is still accepted.
    for owner in (
        win.preview_controller,
        win.still_controller,
        win.source_step_controller,
        win.relink_controller,
        win.source_viewer.stream_preview_controller,
        win.decorations,
    ):
        assert owner.stopping is False, "New/Open stopped a reusable owner for good"
    assert not win.render_controller.running
    assert win.bin_controller.importer.pending_count() == 0
    fresh = win.still_controller.request(win.session.project, {}, F(2), {})
    assert fresh > still_generation, "the still controller refused the new session's work"
    assert win.still_controller.generation == fresh

    assert win.close() is True


# ------------------------------------------------------------- an honest refusal


def test_a_refused_relink_is_reported_as_not_started(qapp_instance, monkeypatch, tmp_path):
    """A stopped relink controller: no request recorded and no "Probing …" claim."""
    win = bare_window(qapp_instance, monkeypatch, tmp_path)
    replacement = tmp_path / "replacement.mkv"
    replacement.write_bytes(b"a replacement file")
    asset = win.session.document.assets[0]

    win.relink_controller.request_stop()
    assert win._relink_asset_to(asset, replacement) is False
    message = win.statusBar().currentMessage()
    assert "was not started" in message, message
    assert "Probing" not in message
    assert win._relink_request is None, "a refused relink became this window's outstanding request"
    assert win._relink_token is None, "a probe that never started kept a cancellation token"
    assert win._relink_outcome == (win._relink_submission, RELINK_REFUSED)
    win.close()


def test_a_refused_stream_preview_starts_nothing_and_offers_no_stop(
    qapp_instance, monkeypatch, tmp_path
):
    """A stopped extraction controller: no request recorded, Stop not offered, no claim."""
    win = bare_window(qapp_instance, monkeypatch, tmp_path)
    viewer = win.source_viewer
    asset = win.session.document.assets[0]
    # only the refusal is under test, and it is decided before anything is built: the
    # fields this path reads from the stream are its index and its kind
    viewer.asset = asset
    viewer.stream = SimpleNamespace(stream_index=1, kind=SimpleNamespace(value="audio"))
    viewer.stream_preview_controller.request_stop()

    messages: list[str] = []
    viewer.statusMessage.connect(messages.append)
    viewer._submit_stream_preview(ZERO, F(6))

    assert viewer._preview_request is None, "the viewer kept a request that had been refused"
    assert not viewer.stop_button.isEnabled(), "Stop was offered for work that never started"
    assert any("No stream preview was started" in text for text in messages), messages
    win.close()


def test_the_timeline_stops_asking_a_decoration_layer_that_has_stopped(
    qapp_instance, monkeypatch, tmp_path
):
    """A stopped layer is never asked again, so a refusal is not read as "nothing needed"."""
    # the extractors are a barrier that answers at once: no real FFmpeg is ever reached,
    # and the layer really is asked, which is what the stopped case has to differ from
    parked_decoration_decoding(monkeypatch, honours_token=True).release.set()
    win = material_window(qapp_instance, monkeypatch, tmp_path)
    layer = win.decorations
    asked: list[int] = []
    real_request = layer.request

    def counting_request(*args, **kwargs):
        asked.append(real_request(*args, **kwargs))
        return asked[-1]

    monkeypatch.setattr(layer, "request", counting_request)
    win.timeline._schedule_decorations()
    assert len(asked) == 1, "this view's material did not reach the layer at all"

    layer.request_stop()
    win.timeline._schedule_decorations()
    win.timeline.set_view(F(1), win.timeline.pps)  # any repaint asks again
    assert len(asked) == 1, f"a repaint asked a stopped layer for work: {asked}"
    assert layer.pending == 0
    win.close()


# ---------------------------------------------------------------- closing during real work
#
# The checks above stand the owners' places, which is the only way to read one shutdown
# pass's **order**. What a stand-in cannot show is that the close path reaches the objects
# the window really owns: its ``join`` answers because this file wrote that answer. The
# checks below invert the fixture. All eight owners are the window's own controllers, with
# their real threads, real tokens and real contracts; the **work** is what is stood in for,
# at the one name through which each owner reaches FFmpeg, with the gate that owner's own
# TASK_22 stop test already established:
#
#   import            ``media/importer.py::probe_file``            ``test_import_stop.BarrierProbe``
#   relink            ``ui/relink_worker.py::probe_replacement``   ``test_relink_async.GatedProbe``
#   stream preview    ``ui/preview_worker.py::extract_stream_window`` ``GatedExtraction``
#   composition still ``ui/render_worker.py::extract_composition_still`` ``_BlockingDecode``
#   source step       ``ui/render_worker.py::extract_source_still``     ``_BlockedStepDecode``
#   composition preview ``ui/render_worker.py::render``                 ``_GatedRender``
#   export            ``ui/render_worker.py::render``              ``test_render_stop.GatedRender``
#   decorations       ``ui/decorations.py::video_strip``/``audio_envelope`` ``ParkedDecoding``
#
# Everything else is production wiring: the real entry point that a menu, a button or a
# playhead move uses, the real worker thread, the real cancellation token, the real queued
# answer, and the real generation/epoch checks that decide whether that answer still belongs
# to this window. Each case is the same question — a close while that one job is provably
# inside its work — and each answers it about a different owner.


#: what the eight cases are, named by the job that is in flight
CASES = (
    "import",
    "relink",
    "extraction",
    "still",
    "source step",
    "composition preview",
    "export",
    "decoration",
)

#: a hang guard for reaching a gate, never an expectation: these handshakes return the
#: instant the worker arrives
MEET_TIMEOUT_SECONDS = 30.0


def tools_are_here() -> MediaToolStatus:
    """A media status that says the tools are on ``PATH``, without asking them.

    The composition paths (still, step, preview, export) refuse up front without FFmpeg, and
    those owners are exactly what these cases drive. Asking the real tools is a synchronous
    startup scan - the deferred finding already recorded at TASK_21d - and here it would say
    nothing that the path under test does not already say about itself.
    """
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if ffmpeg is None or ffprobe is None:  # pragma: no cover - the fixtures need them anyway
        return NO_TOOLS
    return MediaToolStatus(
        ffmpeg=ToolStatus("ffmpeg", ffmpeg, None),
        ffprobe=ToolStatus("ffprobe", ffprobe, None),
    )


class OwnerCalls:
    """Records the shutdown calls this window makes on one **real** owner.

    Nothing is substituted: ``request_stop`` and ``join`` are wrapped on the real object and
    the controller's own answer comes back unchanged, so the thread, the child and the
    wind-down are the controller's. What is added is the trace entry — the owner's name, the
    answer that real ``join`` gave, and whether each file this window owns still existed
    **inside** that join — plus :meth:`joined_now`, which asks the real owner again, with no
    timeout, after the close is over.
    """

    def __init__(
        self,
        name: str,
        owner: object,
        trace: list[tuple],
        observe: tuple[Path, ...],
    ) -> None:
        self.name = name
        self.owner = owner
        self.trace = trace
        self.observe = observe
        #: one entry per stop this window's owner received, ``True`` when it was implied by
        #: a join rather than asked for by the window (``join`` implies the stop, by contract)
        self.stops: list[bool] = []
        self.joins = 0
        self._inside_join = False
        self._quiet = 0
        #: the owner's own methods, captured before the wrapper goes on
        self._request_stop = owner.request_stop  # type: ignore[attr-defined]
        self._join = owner.join  # type: ignore[attr-defined]

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(self.owner, "request_stop", self._record_stop, raising=False)
        monkeypatch.setattr(self.owner, "join", self._record_join, raising=False)

    @property
    def asked_to_stop(self) -> int:
        """How many times **this window** asked this owner to stop for good."""
        return sum(1 for implied in self.stops if not implied)

    def _record_stop(self) -> None:
        if self._quiet:  # a re-check from outside the window: not a request from it
            self._request_stop()
            return
        self.stops.append(self._inside_join)
        self.trace.append(("stop", self.name, self._inside_join))
        self._request_stop()

    def _record_join(self, timeout_ms: int) -> bool:
        self.joins += 1
        self._inside_join = True
        try:
            answer = self._join(timeout_ms)
        finally:
            self._inside_join = False
        self.trace.append(
            ("join", self.name, answer, tuple(path.exists() for path in self.observe))
        )
        return answer

    def joined_now(self, timeout_ms: int = 0) -> bool:
        """The owner's own answer, asked after the close, and not recorded."""
        self._quiet += 1
        try:
            return self._join(timeout_ms)
        finally:
            self._quiet -= 1


@dataclass
class Scene:
    """One window, one live job of its own, and everything a close must leave alone."""

    case: str
    owner: str  # the owner this window must report as still winding down
    window: MainWindow
    trace: list[tuple]
    calls: dict[str, OwnerCalls]
    cache_entry: Path
    cache_leftover: Path
    preview_file: Path
    preview_dir: Path
    token: threading.Event  # the cancellation token the live job was handed
    release: Callable[[], None]  # opens this case's barrier and nothing else
    witness: Callable[[], tuple]  # the UI facts a late answer must not move
    late: list[str]  # every terminal answer the owner emitted, in order
    #: which of those answers this owner's contract promises, [] when it promises none
    expected_late: tuple[str, ...] = ()
    final: Callable[[Scene], None] = lambda _scene: None

    def owned(self) -> tuple[Path, ...]:
        """Every file this window owns for the duration of the case."""
        return (self.cache_entry, self.cache_leftover, self.preview_file, self.preview_dir)


def _instrument(
    win: MainWindow,
    monkeypatch,
    trace: list[tuple],
    observe: tuple[Path, ...],
) -> dict[str, OwnerCalls]:
    """Put a recording wrapper on each real owner, without replacing any of them."""
    calls = {
        name: OwnerCalls(name, owner, trace, observe)
        for name, owner in win._shutdown_owners()
    }
    for spy in calls.values():
        spy.install(monkeypatch)
    return calls


def _close_out(win: MainWindow, qapp_instance) -> None:
    """Release and destroy this scene's window, reading the bool TASK_22b added."""
    assert win._shutdown_preview() is True, "this scene's window still owned background work"
    win.deleteLater()
    for _ in range(3):
        qapp_instance.processEvents()


def _watch(late: list[str], **signals: SignalInstance) -> None:
    """Count the terminal answers an owner emits, whoever they are delivered to."""
    for label, signal in signals.items():
        signal.connect(lambda *_args, _label=label: late.append(_label))


def _meet(items: queue.Queue) -> object:
    """The item the worker posted, or a failure that says it never got there."""
    try:
        return items.get(timeout=MEET_TIMEOUT_SECONDS)
    except queue.Empty:
        pytest.fail("the request never reached the fake work")


@contextlib.contextmanager
def import_case(qapp_instance, monkeypatch, tmp_path) -> Iterator[Scene]:
    """One probe running on the window's own import pool, held inside ``probe_file``."""
    _environment(monkeypatch, tmp_path, autosave="0")
    probe = BarrierProbe()
    monkeypatch.setattr(importer_module, "probe_file", probe)
    win = MainWindow(media_status=NO_TOOLS)
    install_document(win, composition(), (offline_asset("sound"), offline_asset("dub")))
    win.show()
    qapp_instance.processEvents()
    trace: list[tuple] = []
    files_tuple = _owned_files(win, tmp_path)
    calls = _instrument(win, monkeypatch, trace, files_tuple[:3])
    late: list[str] = []
    completions: list[tuple[object, object]] = []
    _watch(late, job_finished=win.bin_controller.job_finished)
    win.bin_controller.job_finished.connect(
        lambda _job_id, _path, asset, error: completions.append((asset, error))
    )

    pending = files(tmp_path, 1, "pending")
    win.bin_controller.request_import(pending)
    probe.wait_inside(1)
    token = probe.calls[0][1]
    assert token is not None, "the running probe was handed no cancellation token"

    scene = Scene(
        case="import",
        owner="imports",
        window=win,
        trace=trace,
        calls=calls,
        cache_entry=files_tuple[0],
        cache_leftover=files_tuple[1],
        preview_file=files_tuple[2],
        preview_dir=files_tuple[3],
        token=token,
        release=probe.gate.set,
        late=late,
        expected_late=("job_finished",),
        witness=lambda: (
            tuple(asset.id for asset in win.bin_controller.assets),
            tuple(asset.id for asset in win.session.document.assets),
            win.media_bin.topLevelItemCount(),
            win.session.is_dirty,
            win.statusBar().currentMessage(),
        ),
        final=lambda _scene: _import_claim(probe, pending[0], completions, win),
    )
    try:
        yield scene
    finally:
        probe.gate.set()  # no import worker is left standing at a gate
        _close_out(win, qapp_instance)


def _import_claim(probe: BarrierProbe, imported: Path, completions: list, win: MainWindow) -> None:
    """What the late import answer did and did not do."""
    assert probe.paths() == [imported], f"one import asked for {len(probe.calls)} probes"
    assert probe.token_seen.is_set(), "the running probe never saw its cancellation token set"
    assert completions == [(None, CANCELLED_MESSAGE)], (
        f"the accepted import answered {completions}"
    )
    assert imported.exists(), "the file the user asked to import was touched"
    listed = [asset.path for asset in win.session.document.assets]
    assert imported not in listed, f"a stopped import published {imported} into the document"
    assert all(
        asset.path != imported for asset in win.bin_controller.assets
    ), "a stopped import filled the bin with a probe that was stopped"


@contextlib.contextmanager
def relink_case(qapp_instance, monkeypatch, tmp_path) -> Iterator[Scene]:
    """One relink probe running on the window's own controller, holding ``probe_replacement``."""
    film = make_colour_steps(tmp_path)
    replacement = make_colour_steps(tmp_path, name="the-other-copy.mkv")
    digests = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in (film, replacement)}
    _environment(monkeypatch, tmp_path)
    parked_decoration_decoding(monkeypatch, honours_token=True).release.set()
    probe = GatedProbe(relink_worker.probe_replacement)  # captured before the swap
    monkeypatch.setattr(relink_worker, "probe_replacement", probe)
    win = MainWindow(media_status=tools_are_here())
    install_document(win, relink_composition(), (media_record(film, "steps"),))
    win.show()
    qapp_instance.processEvents()
    trace: list[tuple] = []
    files_tuple = _owned_files(win, tmp_path)
    calls = _instrument(win, monkeypatch, trace, files_tuple[:3])
    late: list[str] = []
    _watch(late, cancelled=win.relink_controller.cancelled, finished=win.relink_controller.finished)

    asset = win.bin_controller.assets[0]
    assert win._relink_asset_to(asset, replacement) is True, "the relink was refused"
    assert probe.entered.wait(MEET_TIMEOUT_SECONDS), "the probe never started"
    assert probe.cancel_token is win._relink_token, "the probe was handed someone else's token"

    scene = Scene(
        case="relink",
        owner="relink",
        window=win,
        trace=trace,
        calls=calls,
        cache_entry=files_tuple[0],
        cache_leftover=files_tuple[1],
        preview_file=files_tuple[2],
        preview_dir=files_tuple[3],
        token=probe.cancel_token,
        release=probe.release,
        late=late,
        expected_late=("cancelled",),
        witness=lambda: (
            tuple(str(asset.path) for asset in win.session.document.assets),
            tuple(clip.asset_id for clip in win.session.project.clips),
            win.session.is_dirty,
            win._relink_request is not None,
            win._relink_token is not None,
        ),
        final=lambda _scene: _relink_claim(film, replacement, digests, win),
    )
    try:
        yield scene
    finally:
        probe.release()  # no probe thread is left standing at a gate
        _close_out(win, qapp_instance)


def _relink_claim(film: Path, replacement: Path, digests: dict, win: MainWindow) -> None:
    """The document still names the old file, and neither film was rewritten."""
    assert win.session.document.assets[0].path == film, "a stopped relink re-pointed the asset"
    for path, digest in digests.items():
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, (
            f"relinking touched {path.name}"
        )
    assert replacement.exists() and film.exists()


@contextlib.contextmanager
def extraction_case(qapp_instance, monkeypatch, tmp_path) -> Iterator[Scene]:
    """One stream extraction from the viewer's own button, holding ``extract_stream_window``."""
    film = make_mixed(tmp_path)
    _environment(monkeypatch, tmp_path)
    seam = GatedExtraction(tmp_path / "stream-previews", real=extract_stream_window)
    seam.owns_dir = True  # the answer claims a ``ve_preview_*`` directory of its own (TASK_19e)
    monkeypatch.setattr(preview_worker, "extract_stream_window", seam)
    win = MainWindow(media_status=tools_are_here())
    install_document(win, Project(), (probed_asset(film),))
    win.show()
    qapp_instance.processEvents()
    viewer = win.source_viewer
    asset = win.session.document.assets[0]
    stream = asset.metadata.stream(2)
    # the source is chosen **before** anything is planted under this viewer: switching source
    # is exactly the moment a viewer gives up the preview the previous source held, and a
    # file it gave up would not be owned output for the close to free
    viewer.set_source(asset, stream)
    assert viewer.preview_button.isEnabled(), "the preview button was offered for a bad stream"
    viewer.preview_button.click()
    assert seam.entered.wait(MEET_TIMEOUT_SECONDS), "the extraction never started"
    assert seam.tokens[-1] is viewer._preview_request.token, "the extraction had another token"

    trace: list[tuple] = []
    files_tuple = _owned_files(win, tmp_path)
    calls = _instrument(win, monkeypatch, trace, files_tuple[:3])
    late: list[str] = []
    _watch(
        late,
        finished=viewer.stream_preview_controller.finished,
        failed=viewer.stream_preview_controller.failed,
        cancelled=viewer.stream_preview_controller.cancelled,
    )

    scene = Scene(
        case="extraction",
        owner="stream preview",
        window=win,
        trace=trace,
        calls=calls,
        cache_entry=files_tuple[0],
        cache_leftover=files_tuple[1],
        preview_file=files_tuple[2],
        preview_dir=files_tuple[3],
        token=seam.tokens[-1],
        release=seam.gate.set,
        late=late,
        # the seam answers even though its token is set, which is the case TASK_22a6's
        # handover rule is for: the answer is refused, what that request owns is released,
        # and what the job then says is ``cancelled`` — never a verdict on the stream
        expected_late=("cancelled",),
        witness=lambda: (
            viewer._preview_request is not None,
            viewer.provenance.text(),
            str(viewer.player.source().toLocalFile()),
            viewer.stop_button.isEnabled(),
        ),
        final=lambda _scene: _extraction_claim(seam, win),
    )
    try:
        yield scene
    finally:
        seam.gate.set()  # no extraction thread is left standing at a gate
        _close_out(win, qapp_instance)


def _extraction_claim(seam: GatedExtraction, win: MainWindow) -> None:
    """The late success was refused, and the file and directory it made went with it."""
    assert len(seam.created) == 1, f"one extraction wrote {len(seam.created)} files"
    made = seam.created[0]
    owned = seam.owned_dirs[0]
    assert not made.exists(), f"{made} outlived the window that asked for it"
    assert owned is not None and not owned.exists(), (
        f"the owned directory {owned} outlived the window"
    )
    assert win.source_viewer.preview is None, "a refused extraction became the viewer's preview"


@contextlib.contextmanager
def still_case(qapp_instance, monkeypatch, tmp_path) -> Iterator[Scene]:
    """The still this window asks for when its own document is installed, parked mid-decode."""
    _environment(monkeypatch, tmp_path)
    decode = _BlockingDecode()
    monkeypatch.setattr(render_worker, "extract_composition_still", decode)
    win = _composition_window(qapp_instance, monkeypatch, tmp_path)
    trace: list[tuple] = []
    files_tuple = _owned_files(win, tmp_path)
    calls = _instrument(win, monkeypatch, trace, files_tuple[:3])
    late: list[str] = []
    _watch(late, finished=win.still_controller.finished, failed=win.still_controller.failed)

    # installing the document asks for the frame its playhead is on: that request is the
    # window's own, and it is the one this gate holds
    asked = _meet(decode.entered)
    assert asked == ZERO, f"the decode in flight was asked for {asked}"
    assert win._still_request is not None, "the window kept no still request of its own"

    scene = Scene(
        case="still",
        owner="composition still",
        window=win,
        trace=trace,
        calls=calls,
        cache_entry=files_tuple[0],
        cache_leftover=files_tuple[1],
        preview_file=files_tuple[2],
        preview_dir=files_tuple[3],
        token=decode.tokens[-1],
        release=decode.gate.set,
        late=late,
        expected_late=(),  # a decode the owner stopped answers nothing
        witness=lambda: (
            win._source_shown is not None,
            win.output_viewer.shown_source_pts(),
            win.output_viewer.time_label.text(),
            len(win._stills),
            win._still_request is not None,
        ),
        final=lambda _scene: _still_claim(decode, ZERO, win),
    )
    try:
        yield scene
    finally:
        decode.gate.set()
        _close_out(win, qapp_instance)


def _composition_window(qapp_instance, monkeypatch, tmp_path) -> MainWindow:
    """A window over two real fixture files: the least document a still can address.

    The timeline's own decoration pass is answered here by an already-open barrier
    (TASK_22b's pattern): the case under test is one busy owner, and an unimpeded
    thumbnail or waveform decode would make a second owner live for reasons of its own and
    put a second real ``ffmpeg`` child in the way of that question.
    """
    parked_decoration_decoding(monkeypatch, honours_token=True).release.set()
    steps = make_colour_steps(tmp_path)
    tone = make_tone(tmp_path, "t660.wav", 660)
    win = MainWindow(media_status=tools_are_here())
    install_document(
        win, preview_composition(), (media_record(steps, "steps"), media_record(tone, "t660"))
    )
    win.show()
    qapp_instance.processEvents()
    return win


def _still_claim(decode: _BlockingDecode, asked: F, win: MainWindow) -> None:
    """One decode, stopped, and no picture of a composition nobody is looking at."""
    assert decode.started == [asked], f"{len(decode.started)} still decodes ran"
    assert decode.cancelled == [asked] and decode.completed == [], (
        f"the still answered {decode.completed} instead of being stopped"
    )
    assert win._source_shown is None, "a stopped still decode became this window's picture"


@contextlib.contextmanager
def source_step_case(qapp_instance, monkeypatch, tmp_path) -> Iterator[Scene]:
    """One source step parked inside ``extract_source_still``, from a frame that really landed."""
    _environment(monkeypatch, tmp_path)
    gate = _BlockedStepDecode()
    monkeypatch.setattr(render_worker, "extract_source_still", gate)
    win = _composition_window(qapp_instance, monkeypatch, tmp_path)
    trace: list[tuple] = []
    files_tuple = _owned_files(win, tmp_path)
    calls = _instrument(win, monkeypatch, trace, files_tuple[:3])
    late: list[str] = []
    _watch(
        late,
        finished=win.source_step_controller.finished,
        failed=win.source_step_controller.failed,
    )

    # the picture the step is measured from has to be a real one: it is the frame the
    # window's own still path decodes when its document is installed, and its measured
    # timestamp is the one the step counts from
    assert wait_for(qapp_instance, lambda: win._source_shown is not None, 30.0), (
        "no still frame ever landed to step from"
    )
    landed = win._source_shown
    assert landed is not None and landed.decoded_source_pts is not None
    win.output_viewer.source_fwd_button.click()
    asked = _meet(gate.entered)

    scene = Scene(
        case="source step",
        owner="source step",
        window=win,
        trace=trace,
        calls=calls,
        cache_entry=files_tuple[0],
        cache_leftover=files_tuple[1],
        preview_file=files_tuple[2],
        preview_dir=files_tuple[3],
        token=gate.tokens[-1],
        release=gate.gate.set,
        late=late,
        expected_late=(),  # a step the owner stopped answers nothing
        witness=lambda: (
            win._source_shown is landed,
            win._source_shown.decoded_source_pts if win._source_shown else None,
            win.output_viewer.shown_source_pts(),
            win._source_request is not None,
        ),
        final=lambda _scene: _step_claim(gate, landed, asked),
    )
    try:
        yield scene
    finally:
        gate.gate.set()
        _close_out(win, qapp_instance)


def _step_claim(gate: _BlockedStepDecode, landed, asked: tuple) -> None:
    """One step asked, stopped, and the picture that was on screen is still the one on screen."""
    assert gate.started == [asked], f"{len(gate.started)} step decodes ran for one click"
    assert gate.cancelled == [asked] and gate.completed == [], (
        f"the step answered {gate.completed} instead of being stopped"
    )
    assert landed.decoded_source_pts != asked[1], (
        "the step's target is the frame already shown: this case cannot tell a late answer apart"
    )


@contextlib.contextmanager
def preview_case(qapp_instance, monkeypatch, tmp_path) -> Iterator[Scene]:
    """One composition preview parked inside ``render``, asked for by the viewer's own range."""
    _environment(monkeypatch, tmp_path)
    renderer = _GatedRender()
    monkeypatch.setattr(render_worker, "render", renderer)
    win = _composition_window(qapp_instance, monkeypatch, tmp_path)
    trace: list[tuple] = []
    files_tuple = _owned_files(win, tmp_path)
    calls = _instrument(win, monkeypatch, trace, files_tuple[:3])
    late: list[str] = []
    _watch(
        late,
        finished=win.preview_controller.finished,
        failed=win.preview_controller.failed,
        cancelled=win.preview_controller.cancelled,
    )

    win._on_preview_requested(ZERO, F(2), F(1))
    call = _meet(renderer.entered)
    assert win._preview_request is not None, "the window kept no preview request of its own"

    scene = Scene(
        case="composition preview",
        owner="composition preview",
        window=win,
        trace=trace,
        calls=calls,
        cache_entry=files_tuple[0],
        cache_leftover=files_tuple[1],
        preview_file=files_tuple[2],
        preview_dir=files_tuple[3],
        token=call.token,
        release=call.release,
        late=late,
        expected_late=("cancelled",),
        witness=lambda: (
            win._preview_request is not None,
            str(win._preview[4]) if win._preview and win._preview[4] else None,
            win.cancel_preview_action.isEnabled(),
            win.preview_progress.isVisibleTo(win),
        ),
        final=lambda _scene: _preview_claim(renderer, win),
    )
    try:
        yield scene
    finally:
        for every in list(renderer.calls):
            every.release()  # no render thread is left standing at a gate
        _close_out(win, qapp_instance)


def _preview_claim(renderer: _GatedRender, win: MainWindow) -> None:
    """One render, stopped, and nothing it would have written was published or kept."""
    assert len(renderer.calls) == 1, f"{len(renderer.calls)} renders ran for one request"
    call = renderer.calls[0]
    assert call.returned.is_set() and not call.published.is_set(), (
        "the stopped preview published a file"
    )
    assert not call.destination.exists(), f"{call.destination.name} outlived the window"
    assert win._preview_request is None, "a stopped render is still this window's request"
    assert win._preview is None or win._preview[4] is None, (
        "a stopped render is still this window's current preview"
    )


@contextlib.contextmanager
def export_case(qapp_instance, monkeypatch, tmp_path) -> Iterator[Scene]:
    """One export parked inside ``render``, started through the window's own export action."""
    _environment(monkeypatch, tmp_path)
    renderer = GatedRender()
    monkeypatch.setattr(render_worker, "render", renderer)
    asked: list[str] = []
    chosen: dict[str, Path] = {}

    def answer_yes(_parent, title, text, *_args, **_kwargs):
        asked.append(f"{title}: {text}")
        return int(QMessageBox.StandardButton.Yes)

    def accept_the_dialog(dialog) -> int:
        # the only stand-in the export path needs: the dialog a person would fill in. What
        # it hands back is the destination that dialog offered, unchanged
        chosen["destination"] = Path(dialog.destination.text())
        return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(window_module.ExportDialog, "exec", accept_the_dialog)
    monkeypatch.setattr(QMessageBox, "question", answer_yes)
    win = _composition_window(qapp_instance, monkeypatch, tmp_path)
    trace: list[tuple] = []
    files_tuple = _owned_files(win, tmp_path)
    calls = _instrument(win, monkeypatch, trace, files_tuple[:3])
    late: list[str] = []
    _watch(
        late,
        finished=win.render_controller.finished,
        failed=win.render_controller.failed,
        cancelled=win.render_controller.cancelled,
    )

    win._export_composition()
    assert renderer.entered.wait(MEET_TIMEOUT_SECONDS), "the export never reached the encoder"
    assert win.render_controller.running, "this window does not own the export in flight"
    destination = chosen["destination"]

    scene = Scene(
        case="export",
        owner="export",
        window=win,
        trace=trace,
        calls=calls,
        cache_entry=files_tuple[0],
        cache_leftover=files_tuple[1],
        preview_file=files_tuple[2],
        preview_dir=files_tuple[3],
        token=renderer.tokens[-1],
        release=renderer.open_gate.set,
        late=late,
        expected_late=("cancelled",),
        witness=lambda: (
            tuple(asset.id for asset in win.session.document.assets),
            len(win.session.project.clips),
            win.session.is_dirty,
            destination.exists(),
        ),
        final=lambda _scene: _export_claim(renderer, destination, asked, win),
    )
    try:
        yield scene
    finally:
        renderer.open_gate.set()  # no render thread is left standing at a gate
        _close_out(win, qapp_instance)


def _export_claim(renderer: GatedRender, destination: Path, asked: list[str], win) -> None:
    """The close asked before cancelling a live export, and a cancelled export wrote nothing."""
    assert asked and "Export in progress" in asked[0], f"the close never asked: {asked}"
    assert renderer.outcomes == ["cancelled"], f"the export answered {renderer.outcomes}"
    assert not destination.exists(), f"{destination.name} was published by a cancelled export"
    assert win.statusBar().currentMessage() == "Export cancelled; no file was written.", (
        f"the late export report said: {win.statusBar().currentMessage()!r}"
    )


@contextlib.contextmanager
def decoration_case(qapp_instance, monkeypatch, tmp_path) -> Iterator[Scene]:
    """One decoration decode parked inside the timeline's own decoration layer."""
    # the barrier goes in before the window exists: the decoration pass this window runs when
    # its document is installed is the one that gets parked
    gate = parked_decoration_decoding(monkeypatch, honours_token=False)
    win = material_window(qapp_instance, monkeypatch, tmp_path)
    trace: list[tuple] = []
    files_tuple = _owned_files(win, tmp_path)
    calls = _instrument(win, monkeypatch, trace, files_tuple[:3])
    landed, complained = spies(win.decorations)
    late: list[str] = []
    _watch(late, changed=win.decorations.changed, complained=win.decorations.complained)
    assert gate.wait_for(1, MEET_TIMEOUT_SECONDS), "no decoration decode ever started"

    scene = Scene(
        case="decoration",
        owner="decorations",
        window=win,
        trace=trace,
        calls=calls,
        cache_entry=files_tuple[0],
        cache_leftover=files_tuple[1],
        preview_file=files_tuple[2],
        preview_dir=files_tuple[3],
        token=gate.token(0),
        release=gate.release.set,
        late=late,
        expected_late=(),  # an answer for a stopped layer is dropped before it is emitted
        witness=lambda: (
            win.decorations.cached_bytes,
            tuple(landed),
            tuple(complained),
            win.decorations.pending,
        ),
        final=lambda _scene: _decoration_claim(gate, landed, complained, win),
    )
    try:
        yield scene
    finally:
        gate.release.set()
        _close_out(win, qapp_instance)


def _decoration_claim(gate, landed: list[str], complained: list[str], win: MainWindow) -> None:
    """The decode answered after its token was set; none of it reached the view."""
    assert len(gate.calls) == 1, f"{len(gate.calls)} decoration decodes ran"
    assert win.decorations.cached_bytes == 0, "a stopped layer filed a decoration"
    assert landed == [] and complained == [], f"the closed window was told to repaint: {landed}"


CASE_BUILDERS = {
    "import": import_case,
    "relink": relink_case,
    "extraction": extraction_case,
    "still": still_case,
    "source step": source_step_case,
    "composition preview": preview_case,
    "export": export_case,
    "decoration": decoration_case,
}


@pytest.fixture
def scene(request, qapp_instance, monkeypatch, tmp_path):
    """One real window with one real owner holding one fake job, chosen by the case."""
    builder = CASE_BUILDERS[request.param]
    if request.param not in ("import", "decoration") and not HAS_FFMPEG:  # pragma: no cover
        pytest.skip("this case generates real fixture media")
    with builder(qapp_instance, monkeypatch, tmp_path) as built:
        yield built


@pytest.fixture(autouse=True)
def _no_child_outlives_the_case():
    """The guard the render and picture files use, applied to these windows too."""
    yield
    assert live_runner_threads() == [], "a subprocess runner thread outlived the window"
    assert live_children() == set(), f"child processes outlived the window: {live_children()}"


@pytest.mark.parametrize("scene", CASES, indirect=["scene"])
def test_closing_during_a_live_job_closes_only_after_that_owner_joined(
    scene, qapp_instance, monkeypatch
):
    """Acceptance 1: real owner, real join, real answer — for each of the eight jobs."""
    monkeypatch.setattr(MainWindow, "SHUTDOWN_JOIN_MS", 200)
    win, trace = scene.window, scene.trace

    # 1. the job is in flight, and the close asks it to stop through its own token
    assert win.close() is False, (
        f"{scene.case}: the window let itself be destroyed while its {scene.owner} owner "
        "was still inside its job"
    )
    assert win._closing and not win._media_released
    assert win._shutdown_outstanding == [scene.owner], (
        f"{scene.case}: the pass reported {win._shutdown_outstanding} as still winding down; "
        f"only {scene.owner} had live work"
    )
    assert scene.token.is_set(), (
        f"{scene.case}: the close never reached the live job's own cancellation token"
    )

    # 2. every real owner was stopped once and joined by this window, and only the busy
    #    one refused — read off the answers the controllers themselves gave
    joins = [entry for entry in trace if entry[0] == "join"]
    assert {entry[1] for entry in joins} == set(OWNER_NAMES), (
        f"{scene.case}: the window joined {sorted({entry[1] for entry in joins})}"
    )
    busy = [entry for entry in joins if entry[1] == scene.owner]
    assert busy and all(entry[2] is False for entry in busy), (
        f"{scene.case}: its join answered True while this file still held the gate"
    )
    for name in OWNER_NAMES:
        if name == scene.owner:
            continue
        answers = [entry[2] for entry in joins if entry[1] == name]
        assert answers and all(answers), (
            f"{scene.case}: {name} answered {answers} though nothing of its own was running"
        )
    for name, spy in scene.calls.items():
        assert spy.asked_to_stop == 1, (
            f"{scene.case}: this window asked {name} to stop {spy.asked_to_stop} times"
        )
    # the window's own stop requests all come before its first join; the stops recorded
    # after that are the owners' own contract (``join`` implies the stop), not a second ask
    explicit = [
        position
        for position, entry in enumerate(trace)
        if entry[0] == "stop" and not entry[2]
    ]
    assert len(explicit) == len(OWNER_NAMES), f"one ask per owner, not {explicit}"
    first_join = min(position for position, entry in enumerate(trace) if entry[0] == "join")
    assert max(explicit) < first_join, f"a join happened before every owner was stopped: {trace}"
    for entry in joins:
        assert all(entry[3]), (
            f"{entry[1]} joined while this window's owned files were gone: {entry}"
        )
    assert scene.late == [], f"the job answered before its owner had joined: {scene.late}"
    assert scene.cache_entry.exists() and scene.preview_file.exists(), (
        f"{scene.case}: owned output was removed while an owner had not joined"
    )
    assert win._shutdown_retry_timer.isActive(), "no retry timer was armed for the wind-down"

    # 3. open the barrier: the window's own retry timer completes the close
    scene.release()
    assert wait_for(qapp_instance, lambda: win._media_released, 15.0), (
        f"{scene.case}: the retry timer never completed the shutdown after the barrier opened"
    )
    assert not win.isVisible(), f"{scene.case}: the refused close was never granted"
    assert not win._close_requested
    again = [entry for entry in trace if entry[0] == "join" and entry[1] == scene.owner]
    assert any(entry[2] for entry in again), f"{scene.owner} was never re-joined to True"
    for name, spy in scene.calls.items():
        assert spy.joined_now(0) is True, f"{name} still owns a thread or a child after the close"

    # 4. the output this window owns is gone, and the answer that arrives afterwards changes
    #    nothing the user is looking at
    for path in scene.owned():
        assert not path.exists(), f"{path} outlived the window that made it"
    before = scene.witness()
    for _ in range(10):
        qapp_instance.processEvents()
    after = scene.witness()
    assert after == before, (
        f"{scene.case}: a late {scene.owner} answer changed the UI: {before!r} -> {after!r}"
    )
    assert tuple(scene.late) == scene.expected_late, (
        f"{scene.case}: {scene.owner} emitted {scene.late}, its contract promises "
        f"{scene.expected_late}"
    )
    scene.final(scene)


def test_a_slow_export_defers_the_close_until_its_barrier_opens(
    qapp_instance, monkeypatch, tmp_path
):
    """Acceptance 2: an owner that will not join keeps the window alive; none of it is released."""
    monkeypatch.setattr(MainWindow, "SHUTDOWN_JOIN_MS", 200)
    with export_case(qapp_instance, monkeypatch, tmp_path) as scene:
        win, trace = scene.window, scene.trace
        assert win.close() is False

        # the window asks again and again on its own timer, and each time this owner, and
        # only this owner, is the one that has not joined
        def three_more_passes() -> bool:
            asked_again = [
                entry for entry in trace if entry[0] == "join" and entry[1] == "export"
            ]
            return len(asked_again) >= 4

        assert wait_for(qapp_instance, three_more_passes, 15.0), (
            "the retry timer stopped asking an owner that had not joined"
        )
        deferred = [entry for entry in trace if entry[0] == "join" and entry[1] == "export"]
        assert all(entry[2] is False for entry in deferred), (
            f"an export still at its gate answered {deferred}"
        )
        assert win.isVisible() and not win._media_released, "the window closed around live work"
        assert win.render_controller.running, "the export was dropped rather than stopped"
        assert win._shutdown_outstanding == ["export"]
        assert win.source_viewer.preview is not None, (
            "the viewer's stream preview was released while an owner had not joined"
        )
        for path in scene.owned():
            assert path.exists(), f"{path} was removed while its owner was still running"

        scene.release()
        assert wait_for(qapp_instance, lambda: win._media_released, 15.0)
        assert not win.isVisible()
        assert win.source_viewer.preview is None, (
            "the close released its joins but never gave the viewer's preview file back"
        )
        for path in scene.owned():
            assert not path.exists(), f"{path} outlived the deferred close"


# ------------------------------------------------------- prepared audio (TASK_28b3)


#: what a file this store never issued holds, so "untouched" is readable off the bytes
PREPARED_FOREIGN_BYTES = b"not the store's"


def _seed_prepared_store(win: MainWindow, tmp_path: Path) -> tuple[Path, Path, Path, tuple]:
    """Put this window's prepared store in the two states a live preview leaves behind.

    One complete clip that nobody is reading any more, and one writer's partial — the pair
    ``PreparedAudioCache.close`` is only allowed to remove once every owner has joined. The
    third path is a file in the same directory that this store did not issue.
    """
    store = win._prepared_audio
    finished, mid_flight = store_keys(base_lookup(tmp_path), 2)
    entry = store_prepare(store, finished)
    store.release(entry)  # nobody is reading it: only the close may now remove it
    claim = store.reserve(mid_flight)
    claim.partial.write_bytes(b"half of a preparation")
    foreign = store.root / "keep-me.f32"
    foreign.write_bytes(PREPARED_FOREIGN_BYTES)
    return entry.path, claim.partial, foreign, (finished, mid_flight)


def test_prepared_audio_closes_only_after_the_preview_owner_that_made_it_joined(
    qapp_instance, monkeypatch, tmp_path
):
    """The store is released with the window, not with the request — and never early.

    A preview render is inside the encoder when the close is asked, so its own store entry
    and the partial it is filling are still in use: the refused pass must leave them, and the
    pass that finds every owner joined must remove them. ``VIDEO_EDITOR_KEEP_PREVIEWS`` is
    not consent to keep prepared audio: it spares the rendered previews, and this store's
    files still go, while a file the store did not issue stays either way.
    """
    monkeypatch.setattr(MainWindow, "SHUTDOWN_JOIN_MS", 200)
    monkeypatch.setenv("VIDEO_EDITOR_KEEP_PREVIEWS", "1")
    with preview_case(qapp_instance, monkeypatch, tmp_path) as scene:
        win, store = scene.window, scene.window._prepared_audio
        entry, partial, foreign, keys = _seed_prepared_store(win, tmp_path)

        # 1. refused: the preview owner is still inside its job, so nothing prepared is touched
        assert win.close() is False, "the window closed while its preview render was encoding"
        assert win._closing and not win._media_released
        assert win._shutdown_outstanding == ["composition preview"]
        assert win._preview_request is None, "the close left this window waiting for a preview"
        assert entry.is_file() and partial.is_file(), (
            "prepared audio was removed before the render that uses it had joined"
        )
        assert store.keys() == (keys[0],), (
            "the refused pass cleared or closed this window's prepared store"
        )

        # 2. the retry timer completes the close, and only that pass releases the store
        scene.release()
        assert wait_for(qapp_instance, lambda: win._media_released, 15.0), (
            "the retry timer never released the prepared store after the barrier opened"
        )
        assert not entry.exists(), "a prepared clip outlived the window that stored it"
        assert not partial.exists(), "a writer's partial outlived the window that reserved it"
        assert store.keys() == ()
        with pytest.raises(PreparedAudioRefused, match="closed"):
            store.reserve(keys[1])  # closed, not merely cleared: it takes no new work
        assert foreign.read_bytes() == PREPARED_FOREIGN_BYTES, (
            "releasing prepared audio swept files this store never issued"
        )
        assert scene.cache_entry.is_file(), "keeping previews now kept prepared audio too"

        # 3. the existing stale-completion gate is untouched: the stopped render publishes
        #    nothing, attaches nothing, and its late answer changes nothing
        scene.final(scene)
        assert tuple(scene.late) == ("cancelled",), f"the preview answered {scene.late}"
        before = scene.witness()
        for _ in range(10):
            qapp_instance.processEvents()
        assert scene.witness() == before, "a late preview answer moved the closed window's UI"
