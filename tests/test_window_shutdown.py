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

Nothing here sleeps and hopes: every wait is on a gate this file owns, on ``join``'s own
timeout, or on a Qt timer reached through the ordinary event loop. None of it is a claim
about how a real film looks or sounds, and the process-level shutdown proof is TASK_22c.
"""

from __future__ import annotations

import threading
from collections import Counter
from fractions import Fraction as F
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import pytest
from PySide6.QtMultimedia import QMediaPlayer

from core_helpers import audio_source
from gui_helpers import install_document, media_record, offline_asset, parked_decoration_decoding
from test_ui_decorations import spaced_clips, wait_for
from video_editor.core.commands import RegisterSourceCommand
from video_editor.core.model import Project, Track, TrackKind
from video_editor.diagnostics import MediaToolStatus, ToolStatus
from video_editor.media.extractor import StreamPreview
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
