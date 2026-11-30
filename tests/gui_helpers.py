"""Helpers shared by the offscreen window tests.

A window's content is **one document** — the composition plus the media
catalogue — so a test that wants a scene installs a document, the same route
Open uses. Before TASK_10 these tests poked the composition on the session and
appended to a separate bin list, which is exactly the pair that could drift out
of step; the helpers keep a fixture as consistent as a saved file has to be.

Assets here are records, not files: a record whose file is not on disk is a
valid (offline) catalogue entry, which is how a test can talk about a 1 h
stream without generating 1 h of media. Tests that measure real pixels or
tones use the generated fixtures in ``media_fixtures``.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from video_editor.core.model import Project
from video_editor.media.assets import Asset
from video_editor.media.thumbnails import Cancelled as ExtractionCancelled
from video_editor.media.thumbnails import ThumbnailError, ThumbStrip
from video_editor.media.waveform import Cancelled as MeasurementCancelled
from video_editor.media.waveform import Envelope, WaveformError
from video_editor.project.document import EditorDocument
from video_editor.ui import decorations as decoration_module
from video_editor.ui.main_window import MainWindow


def media_record(path: Path, asset_id: str) -> Asset:
    """A catalogue record for *path*, with the identity recorded at import."""
    stat = path.stat()
    return Asset(
        id=asset_id,
        path=path,
        size_bytes=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        metadata=None,
    )


def offline_asset(asset_id: str, name: str | None = None) -> Asset:
    """A sound record for a file that is deliberately not on disk.

    Missing media is a normal state, not corruption: the composition stays
    editable and saveable, and only rendering that material is refused.
    """
    return Asset(
        id=asset_id,
        path=Path(f"/video-editor-tests/absent/{name or f'{asset_id}.mkv'}"),
        size_bytes=1,
        mtime_ns=1,
        metadata=None,
    )


def install_document(
    window: MainWindow, project: Project, assets: tuple[Asset, ...] = ()
) -> EditorDocument:
    """Give *window* a whole document, marked as saved (the Open route)."""
    document = EditorDocument(project=project, assets=assets)
    window.install_document(document)
    return document


def add_media(window: MainWindow, *assets: Asset) -> None:
    """Record media in the document, as an import would (undoable, dirtying)."""
    from video_editor.project.document import AddAssetCommand

    for asset in assets:
        assert window._apply_document(AddAssetCommand(asset))


def import_file(window: MainWindow, path: Path, asset_id: str) -> Asset:
    """Import *path* through the document (the same call an import worker makes)."""
    from video_editor.project.document import AddAssetCommand

    asset = media_record(path, asset_id)
    # the bin row and the duplicate-import index follow the document, exactly as
    # they do after a real import completes
    assert window._apply_document(AddAssetCommand(asset))
    return asset


class ParkedDecoding:
    """The decoration extractors, held open until the test lets them answer.

    A thumbnail strip or waveform is produced on the layer's own thread, so "the
    answer arrived after the view moved on" is not a thing a test can reach by
    waiting. Each started decode records the cancellation token it was handed and
    stops here; :attr:`release` lets it answer, :attr:`failure` makes it answer as
    an extraction failure instead, and ``honours_token=False`` answers **even after
    its token is set** — which is how the scheduling layer's own refusal is measured
    rather than the extraction's.

    The values are real :class:`Envelope` / :class:`ThumbStrip` records with no
    pictures in them, so a decoration that lands is still painted by the timeline.
    """

    #: how long a decode may stay parked before the helper gives up on it: long
    #: enough that no test's own steps take this long, short enough that a test
    #: which fails before releasing its decodes cannot leave the worker thread
    #: stuck inside one (destroying a running QThread aborts the process)
    PARK_TIMEOUT = 3.0

    def __init__(self, honours_token: bool = True) -> None:
        self.honours_token = honours_token
        self.release = threading.Event()
        self.failure: str | None = None
        self.answered = 0
        self._lock = threading.Lock()
        #: one entry per decode that **started**: asset id, kind, file path, token
        self.calls: list[tuple[str, str, str, threading.Event]] = []

    def __call__(self, path, source, **kwargs):
        token = kwargs.get("cancel")
        envelope = "bucket" in kwargs
        with self._lock:
            self.calls.append(
                (source.asset_id, "envelope" if envelope else "strip", str(path), token)
            )
        deadline = time.monotonic() + self.PARK_TIMEOUT
        while not self.release.is_set():
            if self.honours_token and token is not None and token.is_set():
                self.answered += 1
                raise self._cancelled(envelope)
            if time.monotonic() > deadline:
                self.answered += 1
                raise self._cancelled(envelope)
            time.sleep(0.005)
        self.answered += 1
        if self.failure:
            raise self._error(envelope, self.failure)
        return self._value(path, source, envelope, kwargs)

    def token(self, index: int) -> threading.Event:
        """The token the ``index``-th started decode was given."""
        return self.calls[index][3]

    def started_for(self, path: Path) -> int:
        """How many decodes of *path* ever started."""
        with self._lock:
            return sum(1 for call in self.calls if call[2] == str(path))

    def wait_for(self, started: int, seconds: float = 30.0) -> bool:
        """Wait until *started* decodes have begun (they run one at a time)."""
        return self._wait(lambda: len(self.calls) >= started, seconds)

    def wait_answered(self, answered: int, seconds: float = 30.0) -> bool:
        """Wait until *answered* parked decodes have returned or raised."""
        return self._wait(lambda: self.answered >= answered, seconds)

    def _wait(self, predicate, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.005)
        return predicate()

    @staticmethod
    def _value(path, source, envelope: bool, kwargs):
        key = (source.asset_id, source.stream_index)
        if envelope:
            return Envelope(
                start=kwargs["start"], duration=kwargs["duration"],
                bucket=kwargs["bucket"],
                sample_rate=getattr(source, "sample_rate", None) or 48_000,
                peaks=(0.25,), source_key=key,
            )
        return ThumbStrip(
            start=kwargs["start"], interval=kwargs["interval"],
            width=kwargs["width"], height=kwargs["height"], frames=(),
            truncated=False, source_key=key,
        )

    @staticmethod
    def _cancelled(envelope: bool) -> Exception:
        if envelope:
            return MeasurementCancelled("the caller stopped wanting this envelope")
        return ExtractionCancelled("the caller stopped wanting this strip")

    @staticmethod
    def _error(envelope: bool, reason: str) -> Exception:
        return WaveformError(reason) if envelope else ThumbnailError(reason)


def parked_decoration_decoding(monkeypatch, honours_token: bool = True) -> ParkedDecoding:
    """Replace the decoration layer's extractors with :class:`ParkedDecoding`."""
    gate = ParkedDecoding(honours_token)
    monkeypatch.setattr(decoration_module, "audio_envelope", gate)
    monkeypatch.setattr(decoration_module, "video_strip", gate)
    return gate


def pump_until(predicate, timeout: float = 10.0) -> bool:
    """Run the GUI event loop until *predicate* holds, then report whether it did.

    A render or preview thread delivers every progress value and its terminal answer as a
    **queued** signal, so a widget only moves while this thread runs its loop: waiting on a
    progress bar means pumping it, exactly as the product's own ``wait_finished`` helpers
    do. The predicate is checked before each pump, so a value that already arrived is not
    missed, and a timeout is answered by the caller's own assertion rather than a sleep.
    """
    from PySide6.QtCore import QCoreApplication

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        QCoreApplication.processEvents()
        time.sleep(0.005)
    return predicate()
