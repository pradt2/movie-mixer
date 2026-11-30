"""Main editor window.

Layout: media bin dock (left), viewer above the timeline (centre),
inspector dock (right). The composition is owned by a core
``ProjectSession``; every mutation goes through an undoable command.
Playhead, zoom/scroll and selection are UI state and never enter history.

Shortcut map (see also README):
    Ctrl+I import · Ctrl+G place selected streams at playhead
    Ctrl+Z undo · Ctrl+Shift+Z redo · Ctrl+D duplicate clip
    Delete remove selected clips · S split at playhead
    Plus / Minus zoom · F fit timeline · Home playhead to 0
    Left/Right nudge playhead

The authoritative list is not this comment: Help ▸ Keyboard and Workflow… reads
the chords off the live actions and off ``timeline.WIDGET_KEYS``, so what is
documented inside the application cannot fall out of step with what is bound.
"""


from __future__ import annotations

import logging
import os
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDockWidget,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..core.commands import (
    AddTrackCommand,
    Command,
    CommandError,
    DuplicateClipsCommand,
    LinkClipsCommand,
    MoveClipCommand,
    PlaceStreamsCommand,
    RemoveClipsCommand,
    RemoveTrackCommand,
    RenameTrackCommand,
    ReorderTrackCommand,
    SetFadesCommand,
    SetGainCommand,
    SetOutputSettingsCommand,
    SetRateCommand,
    SetTrackEnabledCommand,
    SetTrackMutedCommand,
    SplitClipCommand,
    StreamPlacement,
    TrackChoice,
    TrimClipCommand,
    TrimEdge,
    UnlinkClipCommand,
    group_placements,
)
from ..core.history import HistoryError
from ..core.model import StreamSource, TrackKind
from ..core.timeutils import ZERO
from ..diagnostics import MediaToolStatus, check_media_tools
from ..fs.identity import Availability, Identity, check
from ..fs.protection import Consent, DestinationGuard, DestinationSafetyError, ProtectedFile
from ..media.assets import Asset, StreamKind
from ..media.availability import (
    check_catalogue,
    protected_files,
    recorded_identity,
    same_file,
)
from ..media.framegrab import StillFrame
from ..media.frameindex import AnswerStatus
from ..media.relink import RelinkPlan
from ..project.document import (
    AddAssetCommand,
    DocumentCommand,
    DocumentSession,
    EditComposition,
    EditorDocument,
    RelinkDocumentCommand,
)
from ..project.recovery import (
    RecoveryStore,
    Snapshot,
    decode_payload,
    describe_snapshot,
    disk_ahead_of_snapshot,
    recovery_root,
    session_key,
)
from ..project.serialize import SCHEMA_VERSION, Navigation, ProjectFileError
from ..project.storage import (
    AssetRecord,
    AssetState,
    LoadedDocument,
    build_document,
    load_document,
    project_file_mtime,
    save_document,
)
from ..render.cache import (
    CachedFrame,
    FrameCache,
    PreviewCache,
    render_fingerprint,
)
from ..render.exporter import RenderRequest
from ..render.graph import PREVIEW_H264_FAST
from ..render.plan import Quantisation, RenderPlanError
from ..render.prepared_audio import PreparedAudioCache
from ..render.preview import PreviewError, playback_offset, prepare_preview, preview_range
from .decorations import ClipDecorations, Decorations
from .export_dialog import ExportDialog
from .format import format_time, parse_time_text, render_unusable_note
from .inspector import Inspector
from .media_bin import ROLE_STREAM_INDEX, MediaBin, MediaBinController
from .relink_worker import RelinkController, RelinkJob
from .render_worker import (
    PreviewController,
    RenderController,
    SourceStepController,
    SourceStepProblem,
    StillController,
    describe_result,
)
from .timeline import BASE_PPS, WIDGET_KEYS, Timeline
from .viewer import OutputViewer, SourceViewer

log = logging.getLogger(__name__)

def _autosave_interval_seconds() -> float:
    """Minutes-of-work safety net; 0 disables it (documented in README)."""
    raw = os.environ.get("VIDEO_EDITOR_AUTOSAVE_SECONDS", "120")
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 120.0


_MEDIA_FILTER = (
    "Media files (*.mp4 *.mkv *.mov *.avi *.ts *.m4a *.mp3 *.wav *.flac *.mxf)"
    ";;All files (*)"
)

#: the terminal outcome of a relink request, as ``_await_relink_outcome`` reports it
RELINK_APPLIED = "applied"
#: the replacement was probed and refused: validation, a stale document, a replaced
#: file, or the request being refused before it started
RELINK_REFUSED = "refused"
#: the worker's own outcome: the probe was stopped before it answered
RELINK_CANCELLED = "cancelled"
#: the answer arrived for a session that no longer exists: nothing was touched
RELINK_DISCARDED = "discarded"


@dataclass(frozen=True)
class _RelinkRequest:
    """What a relink answer has to match before it may change anything (TASK_18b).

    Captured on the GUI thread at the moment the user chooses the replacement, and
    compared again when the probe answers. It is a value, never a live reference:
    ``document`` is the whole document the plan was validated against, so an edit
    made while the probe ran is visible here as a difference rather than silently
    re-validated against whatever the window holds by then.
    """

    request_id: int
    #: the bin's session epoch that submitted this request (TASK_15's epoch)
    epoch: int
    #: the document as it was when the plan was validated against it
    document: EditorDocument
    #: the chosen replacement, exactly as it was chosen
    new_path: Path
    #: other assets already reading this file — worth saying, not an error
    sharing: tuple[str, ...]


def core_source_for(
    asset: Asset, stream, stream_position: int | None = None
) -> StreamSource | None:
    """Translate probed media metadata into a core ``StreamSource``."""
    if not stream.bounds_known:
        return None
    kind = TrackKind.VIDEO if stream.kind is StreamKind.VIDEO else TrackKind.AUDIO
    return StreamSource(
        asset_id=asset.id,
        stream_index=stream.stream_index,
        kind=kind,
        origin=stream.origin,
        end=stream.end_time,
        conservative_end=stream.bounds_are_conservative,
        frame_rate=stream.frame_rate,
        sample_rate=stream.sample_rate,
        channel_layout=stream.channel_layout,
        width=stream.width,
        height=stream.height,
        stream_position=stream_position,
        input_start=(asset.metadata.container_start or ZERO) if asset.metadata else ZERO,
    )


#: The manual workflow, in the order the editor expects to be used. Stated here
#: as well as in README so the application can explain itself, and so a test can
#: check the steps still name the operations they depend on.
WORKFLOW_STEPS: tuple[str, ...] = (
    "1. Import both editions (Ctrl+I). Project ▸ Media Status… shows every stream "
    "in each file: kind, container stream index, rate or sample rate, channels, "
    "start offset and length. No file is treated as the reference.",
    "2. Choose the output yourself in the inspector: size, rational frame rate "
    "(24000/1001 works), sample rate and channel layout. These belong to the "
    "project, never to one edition.",
    "3. Add the tracks you need (Timeline ▸ Add Video/Audio Track). Select a "
    "stream in the bin and place it at the playhead (Ctrl+G), or insert it with "
    "ripple (Ctrl+Shift+G). Picture and sound are chosen independently: any clip "
    "may come from any stream of any file.",
    "4. Align by looking and listening: zoom with +/-, read the waveform "
    "envelopes and thumbnails, seek exactly with G or by typing a time, then move "
    "or trim with the inspector's exact numbers, or set a clip edge from a real "
    "source frame with Ctrl+Left / Ctrl+Right and Set clip in/out.",
    "5. Work around extra, missing or reordered footage: split at the playhead "
    "(S), trim edges, delete a clip (Delete, leaving a gap), place another "
    "edition's material underneath. Every step is one undoable edit "
    "(Ctrl+Z / Ctrl+Shift+Z).",
    "6. Review an interval you chose: type its start and end in the output viewer "
    "and render a preview (Ctrl+R). A preview is a real render of the same "
    "composition at smaller picture size, so it is evidence about the output.",
    "7. Export the whole composition or a selected interval (Ctrl+E), and check "
    "the produced file against the plan the dialog showed before it ran.",
    "8. Save the project (Ctrl+S). Sources are only ever referenced: moving the "
    "media means relinking it, and nothing is written next to your files.",
)


@dataclass(frozen=True)
class _SourceStepRequest:
    """The source step this window is still waiting for, and what it was asked for.

    The controller can only say which *generation* is newest; the window also has to
    know the **identity** of the thing being inspected, because a step's result is
    worthless once the clip, stream or file it was asked for is not the one on screen
    any more. Keeping this record alongside the displayed picture is what lets a
    late success or a late failure — including one that arrives with the still-
    current generation, after the document changed under it — be dropped instead of
    presented as the frame the user asked for.
    """

    #: the generation ``SourceStepController`` gave this request
    generation: int
    clip_id: str
    #: what that clip addressed when the step was asked for
    asset_id: str
    stream_index: int
    #: measured PTS of the picture the step counted from, and the signed frame count
    from_pts: Fraction
    steps: int
    #: the file (path and recorded identity) the request was made against
    asset_path: Path | None
    identity: Identity | None


@dataclass(frozen=True)
class _PreviewRequest:
    """The composition preview this window is waiting for, and what its answer must match.

    ``PreviewController`` can only say which *generation* is newest.  A window stops waiting
    for a preview without asking for a new one — a composition edit, a relink, a replaced
    document, a viewer mode switch, a range answered from the cache — and then the newest
    generation is still the render in flight, so generation equality cannot tell this window
    that the answer arriving is stale.  This record is the identity it checks instead,
    captured before the render was submitted: the generation, the session epoch that
    submitted it (TASK_15's, so an answer belonging to a replaced document is refused), and
    the range and key the answer has to be for.  ``destination`` is the cache-owned file
    that render was told to write, so the output of an answer this window refuses can be
    removed while the file it is actually showing is left alone.
    """

    #: the generation ``PreviewController`` gave this request
    generation: int
    #: the window's session epoch when the request was submitted (TASK_15's epoch)
    epoch: int
    #: the cache key: which media this render was asked to produce
    key: str
    start: Fraction
    end: Fraction
    scale: Fraction
    #: the file this render was told to write, as chosen before it was submitted
    destination: Path


class MainWindow(QMainWindow):
    """Top level editor window."""

    #: class default; the application start-up path turns this on
    quit_confirm_required = False

    #: How long one shutdown pass waits for an owner that has not stopped (TASK_22b).
    #: Every owner has **already** been asked to stop, and that request reaches its child
    #: through the child's own cancellation token, so this bounds only a wind-down already
    #: under way — and the wait is a plain thread join, never a pumped event loop.
    SHUTDOWN_JOIN_MS = 2_000
    #: How long to wait before trying the joins again when an owner is still winding down.
    #: The retry is a timer, so a window whose work has not finished is neither destroyed
    #: nor left holding the UI thread while it finishes.
    SHUTDOWN_RETRY_MS = 50
    #: How long a quitting application keeps its event loop alive for a release that the
    #: shutdown wait could not complete. Bounded deliberately: waiting forever for a wedged
    #: child would be its own way of never quitting.
    SHUTDOWN_WATCHDOG_MS = 30_000
    #: set by ``run_app`` only: this process is quitting and is waiting on the window's
    #: release before it destroys anything, so completing that release ends the loop
    _quit_app_when_released = False

    def __init__(
        self,
        media_status: MediaToolStatus | None = None,
        *,
        # recovery is offered by the application start-up path (``run_app``), not
        # by every window that happens to exist: a test or a script opening a
        # second window must not be interrupted by a modal it did not ask for
        offer_recovery: bool = False,
    ) -> None:
        super().__init__()
        self.setWindowTitle(f"Video Editor — {__version__}")
        self.resize(1280, 800)

        self.media_status = media_status or check_media_tools()
        # one session, one baseline: the document (composition + media catalogue)
        # is what history, the dirty mark, Save and the recovery snapshot share
        self.session = DocumentSession()
        self.bin_controller = MediaBinController(
            catalogue=lambda: self.session.document.assets
        )
        # project file identity + the media state recorded when it was loaded
        self.project_path: Path | None = None
        self._media_records: list[AssetRecord] = []
        self._last_snapshot_document: dict | None = None
        self.render_controller = RenderController(self)
        # relink probing is background work (TASK_18b): one request at a time, and
        # the request record is what makes a late answer recognisable as late
        self.relink_controller = RelinkController(self)
        self._relink_request: _RelinkRequest | None = None
        #: counts relink requests, so a completion can be matched to the last one
        self._relink_submission = 0
        #: the last request's cancellation token, kept so a probe still running
        #: after its answer stopped belonging to this session can be stopped
        self._relink_token: threading.Event | None = None
        #: (request id, outcome) of the settled request, for test/driver awaiting
        self._relink_outcome: tuple[int, str] | None = None

        self._build_central()
        self._build_docks()
        # preview UI first: the menu wiring needs the controllers it creates
        self._build_preview_ui()
        self._create_actions()
        self._build_export_ui()

        self.bin_controller.status_message.connect(self.statusBar().showMessage)
        self.timeline.statusMessage.connect(self.statusBar().showMessage)
        self.source_viewer.statusMessage.connect(self.statusBar().showMessage)
        # a relink's answer arrives from the probe thread and is judged here (TASK_18b)
        self.relink_controller.finished.connect(self._on_relink_finished)
        self.relink_controller.refused.connect(self._on_relink_refused)
        self.relink_controller.cancelled.connect(self._on_relink_cancelled)
        self.statusBar().showMessage(self.media_status.diagnostic())
        if not self.media_status.available:
            log.warning(self.media_status.diagnostic())

        self._refresh_history_actions()
        self._refresh_timeline()
        self._build_project_state()
        if offer_recovery:
            self.offer_startup_recovery()

    # ------------------------------------------------------------- project state
    def _build_project_state(self) -> None:
        """Project file identity, dirty title and the recovery autosave timer."""
        self.recovery_timer = QTimer(self)
        interval = _autosave_interval_seconds()
        if interval > 0:
            # QTimer treats 0 as "as fast as possible", which is the opposite of
            # the documented "0 disables autosave"
            self.recovery_timer.setInterval(int(interval * 1000))
            self.recovery_timer.timeout.connect(self._take_recovery_snapshot)
            self.recovery_timer.start()
        self._update_title()

    def _project_name(self) -> str:
        return self.project_path.name if self.project_path is not None else "untitled"

    def _update_title(self) -> None:
        mark = "*" if self.session.is_dirty else ""
        self.setWindowTitle(
            f"Video Editor — {mark}{self._project_name()} (schema v{SCHEMA_VERSION})"
        )
        self.save_project_action.setEnabled(self.session.is_dirty or self.project_path is None)

    def _project_navigation(self) -> Navigation:
        """Current UI navigation, for saving and for recovery snapshots."""
        return Navigation(
            playhead=self.timeline.playhead,
            zoom=float(self.timeline.pps / BASE_PPS),
            scroll_x=self.timeline.offset,
            selected_clips=self.timeline.selected_clips,
        )

    def _project_document(self, save_target: Path | None = None) -> dict:
        """The document as it would be written.

        *save_target* decides how media is referenced: relative references are
        only meaningful from the directory the file will really live in, so the
        first save to ``/movies/film.vep`` must resolve against ``/movies`` even
        though this window has no project path yet.
        """
        return build_document(
            self.session.project,
            self.session.document.assets,
            self._project_navigation(),
            __version__,
            save_target if save_target is not None else self.project_path,
        )

    def _unavailable_assets(self) -> list[AssetRecord]:
        """Assets whose files are missing, replaced or unreadable **right now**.

        Checked against the disk, not against what the document recorded at load:
        a film swapped on disk after opening must be visible here and must stop a
        render, which is why the same observation feeds the render refusal.
        """
        self._availability()
        return [
            record for record in self._media_records if record.state is not AssetState.ONLINE
        ]

    def _show_media_status(self) -> None:
        self._availability()  # the disk, as of this moment
        records = list(self._media_records)
        lines = [
            f"{record.asset.display_name()}  [{record.state.value}]"
            f"\n    {record.resolved_path}"
            + (f"\n    {record.note}" if record.note else "")
            for record in records
        ]
        if not lines:
            lines = ["No assets in this project."]
        if not self.media_status.available:
            lines.append(self.media_status.diagnostic())
        self._ask(
            "Media status",
            "Media is referenced, never copied or modified. Every asset used by the "
            "timeline is listed with what the disk says about it now. A file of the "
            "same name but different size or timestamp is reported as 'changed': it "
            "may be a different encode, so its recorded stream bounds are not trusted.",
            "\n\n".join(lines),
        )

    # ------------------------------------------------------------- new/open/save
    def _ask(
        self,
        title: str,
        text: str,
        detail: str = "",
        buttons: tuple[tuple[str, QMessageBox.ButtonRole], ...] = (
            ("OK", QMessageBox.ButtonRole.AcceptRole),
        ),
        default: int = 0,
    ) -> tuple[bool, int]:
        """One modal message box, with the buttons this situation needs.

        Returns ``(shown, clicked_index)``; ``shown`` is False when the dialog
        was suppressed (a suppressed prompt must never be read as consent).
        ``_message_box`` is the injection point tests use, so the suite never
        depends on intercepting Qt internals — an unattended run must not be
        able to block on a modal it cannot see.
        """
        box = self._message_box(title, text, detail, buttons, default)
        if box is None:
            return False, -1
        box.exec()
        clicked = box.clickedButton()
        if clicked is None:
            # closed with Escape or the window manager: no button was clicked,
            # which is never read as consent by the callers below
            return True, -1
        # Qt lays buttons out by role and platform style, so the index a caller
        # gets back is its *own* button order, matched by label — never a
        # position in Qt's list
        label = clicked.text().replace("&", "")
        for index, (text, _role) in enumerate(buttons):
            if text.replace("&", "") == label:
                return True, index
        return True, -1

    def _message_box(
        self,
        title: str,
        text: str,
        detail: str,
        buttons: tuple[tuple[str, QMessageBox.ButtonRole], ...],
        default: int,
    ) -> QMessageBox | None:
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setText(text)
        if detail:
            box.setInformativeText(detail)
        added = [box.addButton(label, role) for label, role in buttons]
        if 0 <= default < len(added):
            box.setDefaultButton(added[default])
        return box

    def _confirm_replace(self, action: str) -> bool:
        """Prompt about unsaved work before New/Open/Quit; False = user abstained."""
        if not self.session.is_dirty:
            return True
        _shown, choice = self._ask(
            "Unsaved work",
            f"{action}: '{self._project_name()}' has unsaved changes.",
            "Save first? Nothing is written unless you choose Save, and your current "
            "edits stay in this window if you choose Cancel.",
            (
                ("Save…", QMessageBox.ButtonRole.AcceptRole),
                ("Discard", QMessageBox.ButtonRole.DestructiveRole),
                ("Cancel", QMessageBox.ButtonRole.RejectRole),
            ),
        )
        if choice == 2 or choice < 0:  # Cancel (or the prompt was suppressed)
            return False
        if choice == 0:
            return self._save_project()
        return True  # discard

    def _confirm_quit(self) -> bool:
        """Never lose unsaved work silently on quit.

        ``quit_confirm_required`` is True for the application and for the
        unattended desktop check (which answers the dialog itself). Unit tests
        close windows programmatically after edits, so the fixture turns it off
        rather than letting a modal block the run.
        """
        if not self.quit_confirm_required or not self.session.is_dirty:
            return True
        _shown, choice = self._ask(
            "Unsaved work",
            f"'{self._project_name()}' has unsaved changes.",
            "A recovery snapshot is kept either way, but the project file itself is "
            "only written if you choose Save.",
            (
                ("Save…", QMessageBox.ButtonRole.AcceptRole),
                ("Discard", QMessageBox.ButtonRole.DestructiveRole),
                ("Cancel", QMessageBox.ButtonRole.RejectRole),
            ),
        )
        if choice == 2 or choice < 0:
            return False
        if choice == 0:
            return self._save_project()
        return True

    def _new_project(self) -> None:
        if not self._confirm_replace("New project"):
            return
        self.install_document(EditorDocument())
        self.statusBar().showMessage("New project (empty composition, empty media bin).")

    def install_document(self, document: EditorDocument, *, mark_saved: bool = True) -> None:
        """Make *document* this window's content (Open, restore, scripted harnesses).

        One entry point for replacing everything at once, so nothing can end up
        half-loaded: composition, media catalogue, bin, path index, preview and
        playhead are all reset together.
        """
        self._apply_fresh_session(DocumentSession(document), mark_saved=mark_saved)

    def _apply_fresh_session(
        self, session: DocumentSession, *, mark_saved: bool = True
    ) -> None:
        """Swap in a session and everything derived from it (New, Open, restore).

        The media bin, the path index that refuses duplicate imports, the media
        records and the timeline all come from the same document, so a fresh
        session cannot leave the bin describing the previous project. The bin's
        **session epoch** moves with the session (TASK_15): an import that the
        replaced project started is cancelled, releases only its own
        placeholders, and its completion — whenever it arrives — is dropped.
        A relink probe that the replaced session asked for is invalidated the same
        way (TASK_18b): its token is set, and neither a success nor a failure from
        it may change or prompt in this session.
        """
        self.session = session
        if not mark_saved:
            # a recovered snapshot is unsaved work: it must not look saved
            session.replace_document(session.document, keep_dirty=True)
        self.project_path = None
        self._media_records = []
        self._last_snapshot_document = None
        self.bin_controller.reset()  # new session epoch: old imports are no longer ours
        self._invalidate_relink_request()  # ... and neither is an old relink probe
        # ... nor is a stream-preview extraction the replaced session asked for
        # (TASK_19): its token is set, and its answer — success, failure or a stop —
        # changes nothing here and leaves no preview file of its own behind
        self.source_viewer.invalidate_pending_preview()
        # ... nor is a composition preview render the replaced session asked for
        # (TASK_21): its token is set, the request waiting behind it is refused, and neither
        # a success, a failure nor a progress line from it may present itself in this
        # session or leave its output in this session's cache
        self._void_preview_request()
        self._sync_bin()
        self.preview_cache.prune_orphans()
        self._preview = None
        self._preview_fingerprint = None
        self._preview_request = None
        self._stop_preview_playback()
        self.output_viewer.clear_preview_state()
        self.timeline.set_playhead(ZERO)
        self.timeline.set_clip_selection(())
        self._refresh_timeline()
        self._refresh_history_actions()
        self._update_title()

    def _open_project(self, path: Path | None = None) -> bool:
        """Open a file, reading and validating it *before* asking to replace work.

        Order matters: an unreadable or refused file must leave this window
        exactly as it was, so the unsaved-work prompt only appears when the work
        is genuinely about to be replaced — never as the price of a bad click.
        """
        if path is None:
            start = self.project_path.parent if self.project_path else Path.home()
            chosen, _ = QFileDialog.getOpenFileName(
                self, "Open project", str(start), "Video editor project (*.vep);;All files (*)"
            )
            if not chosen:
                return False
            path = Path(chosen)
        try:
            document = load_document(path)
        except ProjectFileError as exc:
            self._ask(
                "Project could not be opened",
                str(exc),
                "Your current project is unchanged. Nothing in this file was repaired "
                "or rewritten.",
            )
            return False
        if not self._confirm_replace("Open project"):
            return False
        self._adopt_document(document, path)
        return True

    def _adopt_document(
        self, document: LoadedDocument, path: Path, *, mark_saved: bool = True
    ) -> None:
        """Replace the window's content with a successfully validated document."""
        editor = EditorDocument(
            project=document.project,
            assets=tuple(record.asset for record in document.assets),
        )
        self.install_document(editor, mark_saved=mark_saved)
        self.project_path = path
        self._media_records = list(document.assets)
        self._restore_navigation(document)
        self.mark_preview_stale("A different project is now open")
        self._forget_decorations()
        self._update_title()
        unavailable = self._unavailable_assets()
        details = list(document.warnings)
        details.extend(record.note or "" for record in unavailable)
        if unavailable:
            self.statusBar().showMessage(
                f"Opened '{path.name}': {len(unavailable)} asset(s) are unavailable — "
                "the timeline is intact; relink them to render."
            )
            self._relink_offer(unavailable, details)
        else:
            name = path.name if path is not None else "recovered work"
            note = f"Opened '{name}'."
            if details:
                note += " " + details[0]
            self.statusBar().showMessage(note)

    def _restore_navigation(self, document: LoadedDocument) -> None:
        """Playhead/zoom/selection are convenience: restored when they are usable."""
        navigation = document.navigation
        self.timeline.set_view(navigation.scroll_x, BASE_PPS * Fraction(navigation.zoom))
        valid = {clip.id for clip in document.project.clips}
        selected = tuple(cid for cid in navigation.selected_clips if cid in valid)
        self.timeline.set_playhead(navigation.playhead)
        self.timeline.set_clip_selection(selected)

    def _confirm_save_target(self, path: Path, *, save_as: bool) -> bool:
        """Ask before replacing a file this project does not already live in.

        Plain Save writes the very file the project was loaded from, so a file
        being there is expected and must not be a prompt every time. Writing
        anywhere else — Save As, or a path handed to this method — replaces
        somebody's document and always asks, whoever chose the path.
        """
        if save_as or path != self.project_path:
            # proceed when there is nothing there, or when the user agreed to
            # replace it — answering "No" must stop the write, not cause one
            return not path.exists() or self._confirm_overwrite(path)
        return True

    def _save_project(self, save_as: bool = False, path: Path | None = None) -> bool:
        """Write the project file atomically; on failure nothing has changed."""
        if path is None:
            if not save_as and self.project_path is not None:
                path = self.project_path
            else:
                start = self.project_path.parent if self.project_path else Path.home()
                suggested = start / self._project_name()
                chosen, _ = QFileDialog.getSaveFileName(
                    self,
                    "Save project as",
                    str(suggested.with_suffix(".vep")),
                    "Video editor project (*.vep);;All files (*)",
                )
                if not chosen:
                    return False
                path = Path(chosen)
        # the chooser only guards its own overwrite on some platforms; this one
        # always runs, so the answer never depends on which dialog was used
        if not self._confirm_save_target(path, save_as=save_as):
            return False
        try:
            self._write_project(path)
        except ProjectFileError as exc:
            self._ask("Save failed", str(exc))
            return False
        return True

    def _confirm_overwrite(self, path: Path) -> bool:
        _shown, choice = self._ask(
            "Replace existing project file?",
            f"{path} already exists. Replace it?\n\nThe write is atomic: if it fails, "
            "the existing file is left exactly as it is.",
            buttons=(
                ("Yes", QMessageBox.ButtonRole.AcceptRole),
                ("No", QMessageBox.ButtonRole.RejectRole),
            ),
            default=1,
        )
        return choice == 0

    def _write_project(self, path: Path) -> Path:
        document = self._project_document(save_target=path)
        try:
            # the guard is the media catalogue only: replacing this project's own
            # file is what saving means, and the consent below is what authorises it
            save_document(
                document,
                path,
                protected=self._media_guard(),
                consent=Consent.capture(path),
            )  # raises before touching *path* on any failure
        except DestinationSafetyError as exc:
            raise ProjectFileError(str(exc)) from exc
        self.project_path = path
        self.session.mark_saved()
        self._last_snapshot_document = document
        self._update_title()
        self._take_recovery_snapshot(reason="saved")
        message = (
            f"Saved {path.name} "
            f"({len(self.session.project.clips)} clips, "
            f"{len(self.session.project.tracks)} tracks, "
            f"{len(self.bin_controller.assets)} assets)."
        )
        unavailable = self._unavailable_assets()
        if unavailable:
            message += f" {len(unavailable)} asset(s) are unavailable."
            self.statusBar().showMessage(message)
            self._ask(
                "Project saved with unavailable media",
                "The composition was saved exactly as it is, but these sources are not "
                "readable:\n\n"
                + "\n".join(
                    f"\u2022 {record.note or record.asset.display_name()}"
                    for record in unavailable
                )
                + "\n\nRendering is refused for that material until you relink it.",
            )
        else:
            self.statusBar().showMessage(message)
        return path

    # ------------------------------------------------------------------- relink
    def _relink_offer(self, unavailable: list[AssetRecord], details: list[str]) -> None:
        """Explicit, never automatic: the user decides whether to relink."""
        listing = "\n".join(
            f"• {record.asset.display_name()} — {record.state.value}" for record in unavailable
        )
        lines = [note for note in details if note]
        _shown, choice = self._ask(
            "Missing or changed media",
            "These sources could not be found as saved:\n\n" + listing
            + "\n\nThe timeline is intact and stays exactly as saved — you can inspect "
            "and save it. Rendering that material is refused until it is available.",
            "\n".join(lines[:6]),
            (
                ("Relink…", QMessageBox.ButtonRole.AcceptRole),
                ("Keep as is", QMessageBox.ButtonRole.RejectRole),
            ),
        )
        if choice == 0:
            self._relink_dialog(unavailable[0].asset.id)

    def _relink_missing_assets(self) -> None:
        candidates = self._unavailable_assets()
        if not candidates:
            names = [
                record for record in self._media_records if record.asset.probe_error
            ]
            if not names:
                self.statusBar().showMessage(
                    "Every asset is present and matches the identity recorded in the "
                    "project file."
                )
                return
            candidates = names
        ids = [record.asset.id for record in candidates]
        labels = [record.asset.display_name() for record in candidates]
        index, ok = QInputDialog.getItem(
            self, "Relink asset", "Which asset?", labels, 0, False
        )
        if not ok:
            return
        self._relink_dialog(ids[labels.index(index)])

    def _relink_dialog(self, asset_id: str) -> bool:
        """Choose a replacement and ask for the relink.

        True means the probe was started, not that the relink succeeded: the
        answer arrives on the event loop and may still be refused (TASK_18b).
        """
        asset = next(
            (a for a in self.bin_controller.assets if a.id == asset_id), None
        )
        if asset is None:
            self.statusBar().showMessage(f"No asset with id {asset_id} in this project.")
            return False
        start = Path(asset.path).parent if Path(asset.path).parent else Path.home()
        chosen, _ = QFileDialog.getOpenFileName(
            self, f"Relink '{asset.display_name()}' to a new file", str(start), _MEDIA_FILTER
        )
        if not chosen:
            return False
        return self._relink_asset_to(asset, Path(chosen))

    def _relink_asset_to(self, asset: Asset, new_path: Path) -> bool:
        """Ask for a relink. True means the probe **started**, not that it worked.

        Reading the replacement is the slow half, so it goes to this window's
        relink worker and the window stays usable while it runs (TASK_18b). What is
        captured here, before anything is asked for, is everything the answer will
        have to agree with: this session's epoch, the whole document the plan is
        validated against, the asset record, and the path as it was chosen. The
        completion is re-checked against all of it on this thread and only then
        applied, so accepting a request says nothing about the relink's outcome —
        :meth:`_await_relink_outcome` is how a test or driver waits for that answer
        at its own boundary instead of in the middle of the window.
        """
        new_path = Path(new_path)
        if self._relink_request is not None or self.relink_controller.running:
            # one relink at a time per window: a second file chosen while the first
            # is still being read is refused out loud, not queued behind it. This is
            # decided without taking a submission identity: the request that is
            # running is still the one an awaiting caller is waiting for, and a
            # request that never started must not become "the last request".
            outstanding = (
                self._relink_request.new_path.name if self._relink_request is not None
                else "the previous replacement"
            )
            self.statusBar().showMessage(
                f"A relink is still probing {outstanding}: choose the next file once "
                "that finishes."
            )
            return False
        self._relink_submission += 1
        request_id = self._relink_submission
        entry = check(new_path, None, new_path.name)
        if not entry.usable:
            # there is nothing to probe: this is decided now, on this thread, and no
            # worker starts, so the refusal is already the terminal outcome
            self._ask(
                "Relink refused",
                entry.describe(),
                "Nothing was changed: this asset still points at the file the project "
                "was saved with.",
            )
            self._record_relink_outcome(request_id, RELINK_REFUSED)
            return False
        document = self.session.document
        request = _RelinkRequest(
            request_id=request_id,
            epoch=self.bin_controller.session_epoch,
            document=document,
            new_path=new_path,
            sharing=tuple(
                other.display_name()
                for other in document.assets
                if other.id != asset.id and same_file(Path(other.path), new_path)
            ),
        )
        token = threading.Event()
        self._relink_token = token
        # the snapshot's own records: the plan is validated against the document that
        # was on screen when the file was chosen, and a document that has moved since
        # is noticed by comparison in _on_relink_finished, never re-validated here
        job = RelinkJob(
            request_id=request_id,
            asset=document.asset(asset.id) or asset,
            new_path=new_path,
            sources=tuple(
                source for source in document.project.sources if source.asset_id == asset.id
            ),
            clips=document.project.clips,
            token=token,
        )
        # `running` was checked on this same thread above, so the only way this is
        # refused now is the controller having been stopped for good — a window that is
        # closing. Nothing was probed, so nothing may be reported as probing: the request
        # is dropped, its token is let go, and the refusal is already the terminal outcome
        # an awaiting driver would otherwise wait forever for.
        if not self.relink_controller.start(job):
            self._relink_token = None
            self._record_relink_outcome(request_id, RELINK_REFUSED)
            self.statusBar().showMessage(
                f"Relink of {new_path.name} was not started: this window's background "
                "work has stopped."
            )
            return False
        self._relink_request = request
        self.statusBar().showMessage(f"Probing {new_path.name} …")
        return True

    def _current_relink(self, request_id: int) -> _RelinkRequest | None:
        """The registered request this answer belongs to, or None for a stale one.

        Current means the window still holds **this** request and the session epoch
        that submitted it is still the live one — the rule TASK_15 set for imports,
        applied to a relink. New, Open and close clear the registration and advance
        the epoch, so a success, a failure or a cancellation from a replaced session
        is dropped here: it changes no document, no history and no status bar.
        """
        request = self._relink_request
        if request is None or request.request_id != request_id:
            return None
        if request.epoch != self.bin_controller.session_epoch:
            return None
        return request

    def _invalidate_relink_request(self) -> None:
        """New, Open or close: nobody is waiting for this probe's answer any more.

        The registration is cleared first, so a completion that lands later on this
        thread is already stale when it arrives, and this request's token is set so
        the ``ffprobe`` child ends instead of running to its deadline for an answer
        that will be thrown away.
        """
        self._relink_request = None
        self.relink_controller.cancel()

    def _record_relink_outcome(self, request_id: int, outcome: str) -> None:
        """Say which answer the **last** relink request came to.

        Test/driver bookkeeping only: it is not document state, never touches the
        project, and exists so a caller can await a terminal outcome instead of
        treating "the request was accepted" as if it proved the relink happened.
        """
        if request_id == self._relink_submission:
            self._relink_outcome = (request_id, outcome)

    def _await_relink_outcome(self, timeout_ms: int = 30_000) -> str | None:
        """Wait for the last relink request to settle; returns its outcome.

        One of ``RELINK_APPLIED``, ``RELINK_REFUSED``, ``RELINK_CANCELLED``,
        ``RELINK_DISCARDED``, or None if nothing settled within *timeout_ms*. Only
        for tests and the desktop driver: the application's own path never waits for
        a relink, its event loop delivers the completion whenever it arrives. This
        pumps that loop — it is not a nested one — and decides nothing about the
        relink itself; *timeout_ms* is a safety net, not a measured expectation.
        """
        submission = self._relink_submission
        if submission == 0:
            return None
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            settled = self._relink_outcome is not None and self._relink_outcome[0] == submission
            if settled and not self.relink_controller.running:
                break
            # the same shape the other workers' wait helpers use: pump the loop so
            # the queued completion is delivered, and do not burn a core while doing it
            QCoreApplication.processEvents()
            time.sleep(0.005)
        if self._relink_outcome is None or self._relink_outcome[0] != submission:
            return None
        return self._relink_outcome[1]

    def _on_relink_finished(self, request_id: int, plan: RelinkPlan) -> None:
        """A probed, validated plan: the only way a relink ever changes anything.

        Runs on the GUI thread. The plan is only published if the request is still
        current, the document it was validated against is still the one on screen,
        and the file on disk is still the file the probe read.
        """
        request = self._current_relink(request_id)
        if request is None:
            self._record_relink_outcome(request_id, RELINK_DISCARDED)
            return
        self._relink_request = None
        if self.session.document != request.document:
            # The plan answers a question about a document that is gone. Re-checking
            # it against this one would decide which of the user's edits wins, so the
            # answer is refused and they are asked to choose the file again: a
            # conservative retry, and nothing in the meantime was touched.
            self.statusBar().showMessage(
                f"Relink refused: the project changed while {request.new_path.name} was "
                "being probed, so this answer was not applied."
            )
            self._ask(
                "Relink refused",
                f"The project changed while {request.new_path.name} was being probed. "
                "That replacement was checked against the project as it was then, and "
                "this window holds different work now.",
                "Nothing was changed: this asset still points at the file the project "
                "was saved with, and no clip was retimed. Ask for the relink again to "
                "check the replacement against the project as it is now.",
            )
            self._record_relink_outcome(request_id, RELINK_REFUSED)
            return
        probed = Identity(plan.asset.size_bytes, plan.asset.mtime_ns)
        entry = check(request.new_path, probed, request.new_path.name)
        if not entry.usable:
            # the streams in this plan describe the file as the probe read it; the
            # bytes on disk are a different file, so the plan must not be used
            self.statusBar().showMessage(f"Relink refused: {entry.describe()}")
            self._ask(
                "Relink refused",
                entry.describe(),
                "This file changed while it was being probed, so its streams were "
                "checked against an earlier version of it. Nothing was changed: this "
                "asset still points at the file the project was saved with.",
            )
            self._record_relink_outcome(request_id, RELINK_REFUSED)
            return
        self._apply_relink_plan(request, plan)

    def _on_relink_refused(self, request_id: int, reason: str) -> None:
        """The replacement was read and cannot serve these clips: nothing changes."""
        request = self._current_relink(request_id)
        if request is None:
            self._record_relink_outcome(request_id, RELINK_DISCARDED)
            return
        self._relink_request = None
        self._ask(
            "Relink refused",
            reason,
            "Nothing was changed: this asset still points at the file the project "
            "was saved with, and no clip was retimed.",
        )
        self._record_relink_outcome(request_id, RELINK_REFUSED)

    def _on_relink_cancelled(self, request_id: int) -> None:
        """A stopped probe is its own outcome — never a refusal about the file.

        "This file could not be probed" blames a file that was never finished
        reading (TASK_18), and a dialog for something the user caused is noise: one
        status line, no prompt, no change.
        """
        request = self._current_relink(request_id)
        if request is None:
            self._record_relink_outcome(request_id, RELINK_DISCARDED)
            return
        name = request.new_path.name
        self._relink_request = None
        self.statusBar().showMessage(
            f"Relink probe for {name} was stopped; nothing was changed."
        )
        self._record_relink_outcome(request_id, RELINK_CANCELLED)

    def _apply_relink_plan(self, request: _RelinkRequest, plan: RelinkPlan) -> None:
        """Publish a plan this window has just re-checked, or say why it was refused."""
        before_project = request.document.project
        try:
            changed = self.session.apply(RelinkDocumentCommand(plan))
        except (CommandError, HistoryError) as exc:
            # refused whole: nothing is changed, and the reason is not a guess
            self.statusBar().showMessage(f"Relink refused: {exc}")
            self._ask(
                "Relink refused",
                str(exc),
                "Nothing was changed: this asset still points at the file the project "
                "was saved with, and no clip was retimed.",
            )
            self._record_relink_outcome(request.request_id, RELINK_REFUSED)
            return
        # the catalogue row, the clip labels and the media records all follow the
        # document now, so there is nothing separate to patch here
        self._sync_bin()
        self._refresh_timeline()
        self._refresh_history_actions()
        self.mark_preview_stale("An asset now points at a different file")
        self._invalidate_stills()
        self._forget_decorations()  # the old file's pictures are not this file's
        note = f"Relinked '{plan.asset.display_name()}' to {request.new_path.name}."
        if request.sharing:
            # not an error — but two assets reading one file is worth saying,
            # because a later edit of one is visibly an edit of the other
            note += f" Note: this file is also imported as {', '.join(request.sharing)}."
        if changed and self.session.project == before_project:
            # a replacement whose streams match the recorded ones exactly changes
            # the media, not the composition: say which, and be clear that the
            # saved document — and undo — still moved (TASK_10)
            note += (" The replacement's streams match what was recorded, so the "
                     "composition is unchanged; the project now points at this file.")
        elif not changed:
            note = (f"'{request.new_path.name}' is the file this asset already points at, "
                    "with the same streams: nothing changed.")
        if plan.notes:
            note += " " + plan.notes[0]
        self.statusBar().showMessage(note)
        self._record_relink_outcome(request.request_id, RELINK_APPLIED)

    # ---------------------------------------------------------------- recovery
    def _recovery_store(self) -> RecoveryStore:
        return RecoveryStore(session_key(self.project_path))

    def _take_recovery_snapshot(self, reason: str = "autosave") -> None:
        """Periodic safety net in the application's own directory."""
        if not self.session.is_dirty and self.project_path is not None:
            return
        document = self._project_document()
        if document == self._last_snapshot_document:
            return  # nothing has changed since the last snapshot
        try:
            self._recovery_store().write(
                document,
                reason=reason,
                project_path=self.project_path,
                project_mtime_ns=project_file_mtime(self.project_path),
                label=self._project_name(),
            )
        except ProjectFileError as exc:
            self.recovery_timer.stop()  # do not keep hammering a bad directory
            log.warning("recovery snapshots are unavailable: %s", exc)
            self.statusBar().showMessage(f"Recovery snapshots unavailable: {exc}")
            return
        self._last_snapshot_document = document

    def _find_recovery_snapshots(self) -> list[Snapshot]:
        """Snapshots this window could meaningfully restore.

        Snapshots are keyed per project, but the situation recovery exists for is
        "the application died while some project was open": a start-up window has
        no project yet, so it must still find them — restoring one also reclaims
        the project path it was taken for. Once a project *is* open, only that
        project's snapshots and the nameless (never-saved) ones qualify: work for
        another file must never be offered as if it belonged here.
        """
        root = recovery_root()
        keys: set[str] = {session_key(self.project_path), session_key(None)}
        if root.is_dir():
            keys.update(
                directory.name for directory in root.iterdir() if directory.is_dir()
            )
        found: list[Snapshot] = []
        for key in keys:
            for snapshot in RecoveryStore(key).list():
                recorded = snapshot.meta.project_path
                if (self.project_path is None or not recorded
                        or recorded == str(self.project_path)):
                    found.append(snapshot)
        seen: set[Path] = set()
        unique = []
        for snapshot in sorted(found, key=lambda item: item.meta.created_ns, reverse=True):
            if snapshot.path not in seen:
                seen.add(snapshot.path)
                unique.append(snapshot)
        return unique

    def _startup_recovery_candidate(self) -> Snapshot | None:
        """The newest snapshot that is actually restorable."""
        for snapshot in self._find_recovery_snapshots():
            try:
                self._decoded_snapshot(snapshot)
            except ProjectFileError:
                continue  # already logged by the store; keep looking
            return snapshot
        return None

    @staticmethod
    def _decoded_snapshot(snapshot: Snapshot) -> LoadedDocument:
        """Decode a snapshot's document against the directory of its project file."""
        recorded = snapshot.meta.project_path
        base = Path(recorded).parent if recorded else None
        return decode_payload(snapshot.document, base_dir=base)

    def offer_startup_recovery(self) -> bool:
        """Offer restore/discard after an abnormal exit. Never restores implicitly."""
        snapshot = self._startup_recovery_candidate()
        if snapshot is None:
            return False
        conflict = disk_ahead_of_snapshot(snapshot)
        _shown, choice = self._ask(
            "Unsaved work was found",
            "This application did not close normally, and a recovery snapshot was "
            "found:\n\n" + describe_snapshot(snapshot),
            conflict or "",
            (
                ("Restore", QMessageBox.ButtonRole.AcceptRole),
                ("Discard snapshot", QMessageBox.ButtonRole.DestructiveRole),
                ("Cancel", QMessageBox.ButtonRole.RejectRole),
            ),
            default=0 if not conflict else 2,
        )
        if choice == 1:
            for key in {session_key(self.project_path), session_key(None)}:
                RecoveryStore(key).discard()
            self.statusBar().showMessage("Recovery snapshot discarded.")
            return False
        if choice == 0:
            return self._restore_snapshot(snapshot)
        return False

    def _restore_snapshot(self, snapshot: Snapshot) -> bool:
        conflict = disk_ahead_of_snapshot(snapshot)
        if conflict:
            self._ask("Restore refused", conflict)
            return False
        try:
            document = self._decoded_snapshot(snapshot)
        except ProjectFileError as exc:
            self._ask(
                "Snapshot could not be restored",
                f"That snapshot cannot be read by this version:\n\n{exc}",
            )
            return False
        recovered_path = Path(snapshot.meta.project_path) if snapshot.meta.project_path else None
        self._adopt_document(document, recovered_path, mark_saved=False)
        if recovered_path is not None and not recovered_path.exists():
            # the file it belonged to is gone: keep the name in the note, but the
            # window's own path stays empty so Save asks where to write
            self.project_path = None
        self.statusBar().showMessage(
            "Recovered work restored (shown as unsaved). Save it to write it to its "
            "project file."
        )
        return True

    def _show_recovery_status(self) -> None:
        self._take_recovery_snapshot(reason="manual")
        snapshots = self._find_recovery_snapshots()
        root = recovery_root()
        if not snapshots:
            text = f"No recovery snapshots (nothing to recover yet).\nSaved under {root}"
        else:
            text = (
                "Snapshots live in the application's own directory, never beside your "
                f"media or your project file:\n{root}\n\n"
                + "\n".join(describe_snapshot(snapshot) for snapshot in snapshots[:8])
            )
        _shown, choice = self._ask(
            "Recovery snapshots",
            text,
            buttons=(
                ("Restore newest", QMessageBox.ButtonRole.AcceptRole),
                ("Discard all", QMessageBox.ButtonRole.DestructiveRole),
                ("Close", QMessageBox.ButtonRole.RejectRole),
            ),
            default=2,
        )
        if choice == 0 and snapshots:
            self._restore_snapshot(snapshots[0])
        elif choice == 1:
            for key in {session_key(self.project_path), session_key(None)}:
                RecoveryStore(key).discard()
            self.statusBar().showMessage("Recovery snapshots discarded.")

    # ------------------------------------------------------------------ layout
    def _build_central(self) -> None:
        splitter = QSplitter(Qt.Vertical, self)

        viewer_box = QWidget(splitter)
        vb_layout = QVBoxLayout(viewer_box)
        vb_layout.setContentsMargins(4, 4, 4, 0)
        mode_row = QWidget(viewer_box)
        mode_layout = QHBoxLayout(mode_row)
        mode_layout.setContentsMargins(0, 0, 0, 0)
        mode_layout.addWidget(QLabel("Viewer mode:"))
        self.viewer_mode = QComboBox(mode_row)
        self.viewer_mode.addItem("Source (media file)", "source")
        self.viewer_mode.addItem("Output (composition)", "output")
        self.viewer_mode.currentIndexChanged.connect(self._on_viewer_mode)
        mode_layout.addWidget(self.viewer_mode)
        mode_layout.addStretch(1)
        vb_layout.addWidget(mode_row)

        self.viewer_stack = QStackedWidget(viewer_box)
        self.source_viewer = SourceViewer(self.viewer_stack)
        self.output_viewer = OutputViewer(self.viewer_stack)
        self.viewer_stack.addWidget(self.source_viewer)
        self.viewer_stack.addWidget(self.output_viewer)
        vb_layout.addWidget(self.viewer_stack)

        self.timeline = Timeline(splitter)
        splitter.addWidget(viewer_box)
        splitter.addWidget(self.timeline)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        self.setCentralWidget(splitter)

        self.timeline.playheadChanged.connect(self._on_playhead)
        self.timeline.clipSelectionChanged.connect(self._on_clip_selection)
        self.timeline.trackSelected.connect(self._on_track_selected)
        self.timeline.trackToggleRequested.connect(self._on_track_toggle)
        self.timeline.clipMoveRequested.connect(self._on_move_requested)
        self.timeline.clipTrimRequested.connect(self._on_trim_requested)
    def _build_docks(self) -> None:
        self.media_bin = MediaBin(self.bin_controller, self)
        bin_dock = QDockWidget("Media", self)
        bin_dock.setObjectName("media_bin_dock")
        bin_dock.setWidget(self.media_bin)
        self.addDockWidget(Qt.LeftDockWidgetArea, bin_dock)
        self.media_bin_dock = bin_dock

        self.inspector = Inspector(self)
        insp_dock = QDockWidget("Inspector", self)
        insp_dock.setObjectName("inspector_dock")
        insp_dock.setWidget(self.inspector)
        self.addDockWidget(Qt.RightDockWidgetArea, insp_dock)

        self.inspector.clipFieldsApply.connect(self._on_inspector_apply)
        self.inspector.linkSelected.connect(self._on_link_selected)
        self.inspector.unlinkRequested.connect(self._on_unlink)
        self.inspector.trackRename.connect(self._on_track_rename)
        self.inspector.trackMove.connect(self._on_track_move)
        self.inspector.outputSettingsApply.connect(self._on_output_settings)
        self.inspector.validationError.connect(self.statusBar().showMessage)

        self.media_bin.itemSelectionChanged.connect(self._on_bin_selection)

    # ----------------------------------------------------------------- actions
    def _create_actions(self) -> None:
        file_menu = self.menuBar().addMenu("&File")
        self.import_action = QAction("&Import Media…", self)
        self.import_action.setShortcut(QKeySequence("Ctrl+I"))
        self.import_action.triggered.connect(self._on_import_media)
        file_menu.addAction(self.import_action)
        self.cancel_import_action = QAction("&Cancel Import", self)
        self.cancel_import_action.setEnabled(False)
        self.cancel_import_action.triggered.connect(self.bin_controller.cancel_all_imports)
        file_menu.addAction(self.cancel_import_action)
        file_menu.addSeparator()
        self.export_action = QAction("&Export Composition…", self)
        self.export_action.setShortcut(QKeySequence("Ctrl+E"))
        self.export_action.triggered.connect(self._export_composition)
        file_menu.addAction(self.export_action)
        self.cancel_export_action = QAction("Cancel E&xport", self)
        self.cancel_export_action.setEnabled(False)
        self.cancel_export_action.triggered.connect(self.render_controller.cancel)
        file_menu.addAction(self.cancel_export_action)
        file_menu.addSeparator()
        quit_action = QAction("&Quit", self)
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)

        # Project menu: work is a *document* the user can save, reopen and
        # recover; media is only ever referenced, never written.
        project_menu = self.menuBar().addMenu("&Project")
        self.new_project_action = QAction("&New Project", self)
        self.new_project_action.setShortcut(QKeySequence("Ctrl+Shift+N"))
        self.new_project_action.triggered.connect(self._new_project)
        project_menu.addAction(self.new_project_action)
        self.open_project_action = QAction("&Open Project…", self)
        self.open_project_action.setShortcut(QKeySequence("Ctrl+O"))
        self.open_project_action.triggered.connect(lambda: self._open_project())
        project_menu.addAction(self.open_project_action)
        self.save_project_action = QAction("&Save Project", self)
        self.save_project_action.setShortcut(QKeySequence("Ctrl+S"))
        self.save_project_action.triggered.connect(lambda: self._save_project())
        project_menu.addAction(self.save_project_action)
        self.save_as_action = QAction("Save Project &As…", self)
        self.save_as_action.setShortcut(QKeySequence("Ctrl+Shift+S"))
        self.save_as_action.triggered.connect(lambda: self._save_project(save_as=True))
        project_menu.addAction(self.save_as_action)
        project_menu.addSeparator()
        self.media_status_action = QAction("&Media Status…", self)
        self.media_status_action.triggered.connect(self._show_media_status)
        project_menu.addAction(self.media_status_action)
        self.relink_action = QAction("&Relink Missing or Changed Asset…", self)
        self.relink_action.triggered.connect(self._relink_missing_assets)
        project_menu.addAction(self.relink_action)
        project_menu.addSeparator()
        self.recovery_status_action = QAction("Recovery S&napshots…", self)
        self.recovery_status_action.triggered.connect(self._show_recovery_status)
        project_menu.addAction(self.recovery_status_action)

        edit_menu = self.menuBar().addMenu("&Edit")
        self.undo_action = QAction("&Undo", self)
        # One binding only: registering Ctrl+Z and the platform Undo standard key
        # (which is Ctrl+Z here) would make the shortcut ambiguous and Qt would
        # then refuse to trigger either.
        self.undo_action.setShortcut(QKeySequence(QKeySequence.StandardKey.Undo))
        self.undo_action.triggered.connect(self._undo)
        edit_menu.addAction(self.undo_action)
        self.redo_action = QAction("&Redo", self)
        # The documented chord plus the platform standard. `StandardKey.Redo` is
        # Ctrl+Shift+Z on this Qt/platform, i.e. *the same chord*: one action
        # claiming a sequence twice makes it ambiguous and Qt then triggers
        # neither, so the list is de-duplicated by text before being installed.
        candidates = [
            QKeySequence("Ctrl+Shift+Z"),
            QKeySequence(QKeySequence.StandardKey.Redo),
            QKeySequence("Ctrl+Y"),
        ]
        unique: list[QKeySequence] = []
        seen: set[str] = set()
        for sequence in candidates:
            text = sequence.toString()
            if text and text not in seen:
                seen.add(text)
                unique.append(sequence)
        self.redo_action.setShortcuts(unique)
        self.redo_action.triggered.connect(self._redo)
        edit_menu.addAction(self.redo_action)
        edit_menu.addSeparator()
        self.delete_action = QAction("&Delete Selected Clips", self)
        self.delete_action.setShortcut(QKeySequence.Delete)
        self.delete_action.triggered.connect(self._delete_selected_clips)
        edit_menu.addAction(self.delete_action)
        self.duplicate_action = QAction("&Duplicate Selected Clips…", self)
        self.duplicate_action.setShortcut(QKeySequence("Ctrl+D"))
        self.duplicate_action.triggered.connect(self._duplicate_selected)
        edit_menu.addAction(self.duplicate_action)
        edit_menu.addSeparator()
        self.link_action = QAction("&Link Selected Clips", self)
        self.link_action.triggered.connect(self._on_link_selected)
        edit_menu.addAction(self.link_action)
        self.unlink_action = QAction("&Unlink Selected Clip", self)
        self.unlink_action.triggered.connect(self._on_unlink)
        edit_menu.addAction(self.unlink_action)

        timeline_menu = self.menuBar().addMenu("&Timeline")
        self.place_action = QAction("&Place Selected Streams at Playhead", self)
        self.place_action.setShortcut(QKeySequence("Ctrl+G"))
        self.place_action.triggered.connect(self._place_selected_streams)
        timeline_menu.addAction(self.place_action)
        self.insert_action = QAction("&Insert Selected Streams at Playhead (ripple)", self)
        self.insert_action.setShortcut(QKeySequence("Ctrl+Shift+G"))
        self.insert_action.triggered.connect(self._insert_selected_streams)
        timeline_menu.addAction(self.insert_action)
        self.split_action = QAction("&Split Clip at Playhead", self)
        self.split_action.setShortcut(QKeySequence("S"))
        self.split_action.triggered.connect(self._split_selected_at_playhead)
        timeline_menu.addAction(self.split_action)
        timeline_menu.addSeparator()
        self.snap_action = QAction("&Snapping", self)
        self.snap_action.setCheckable(True)
        self.snap_action.setChecked(True)
        self.snap_action.toggled.connect(lambda on: setattr(self.timeline, "snap_enabled", on))
        timeline_menu.addAction(self.snap_action)
        timeline_menu.addSeparator()
        add_video = QAction("Add &Video Track", self)
        add_video.triggered.connect(lambda: self._apply(AddTrackCommand(TrackKind.VIDEO)))
        timeline_menu.addAction(add_video)
        add_audio = QAction("Add &Audio Track", self)
        add_audio.triggered.connect(lambda: self._apply(AddTrackCommand(TrackKind.AUDIO)))
        timeline_menu.addAction(add_audio)
        self.remove_track_action = QAction("Remove Selected &Empty Track", self)
        self.remove_track_action.triggered.connect(self._remove_selected_track)
        timeline_menu.addAction(self.remove_track_action)
        timeline_menu.addSeparator()
        go_action = QAction("&Go to Time…", self)
        go_action.setShortcut(QKeySequence("G"))
        go_action.triggered.connect(self._go_to_time)
        timeline_menu.addAction(go_action)
        fit_action = QAction("&Fit Timeline", self)
        fit_action.setShortcut(QKeySequence("F"))
        fit_action.triggered.connect(self.timeline.fit_whole)
        timeline_menu.addAction(fit_action)

        preview_menu = self.menuBar().addMenu("&Preview")
        self.preview_action = QAction("Render Output &Preview", self)
        # Ctrl+R only: Ctrl+P is the platform Print standard key, and binding two
        # chords that resolve to the same key makes Qt trigger neither.
        self.preview_action.setShortcut(QKeySequence("Ctrl+R"))
        self.preview_action.triggered.connect(lambda: self.output_viewer.render_button.click())
        preview_menu.addAction(self.preview_action)
        self.cancel_preview_action = QAction("Cancel Pre&view", self)
        self.cancel_preview_action.setEnabled(False)
        self.cancel_preview_action.triggered.connect(self.preview_controller.cancel)
        preview_menu.addAction(self.cancel_preview_action)
        self.step_back_action = QAction("Step Output Frame ◀", self)
        self.step_back_action.setShortcut(QKeySequence("Ctrl+Left"))
        self.step_back_action.triggered.connect(lambda: self._step_output_frames(-1))
        preview_menu.addAction(self.step_back_action)
        self.step_fwd_action = QAction("Step Output Frame ▶", self)
        self.step_fwd_action.setShortcut(QKeySequence("Ctrl+Right"))
        self.step_fwd_action.triggered.connect(lambda: self._step_output_frames(1))
        preview_menu.addAction(self.step_fwd_action)
        free_cache = QAction("&Free Preview Cache", self)
        free_cache.triggered.connect(self._free_preview_cache)
        preview_menu.addAction(free_cache)

        help_menu = self.menuBar().addMenu("&Help")
        self.help_action = QAction("&Keyboard and Workflow…", self)
        self.help_action.triggered.connect(self._show_help)
        help_menu.addAction(self.help_action)
        about_action = QAction("&About", self)
        about_action.triggered.connect(self._show_about)
        help_menu.addAction(about_action)

        self.bin_controller.job_started.connect(self._refresh_import_actions)
        self.bin_controller.job_finished.connect(self._refresh_import_actions)
        # an imported file is part of the saved document, so it is committed
        # through the session: clip labels, the output viewer and the dirty mark
        # all follow from the document, not from a separate bin list
        self.bin_controller.job_finished.connect(self._on_import_finished)

    # ------------------------------------------------------------ edit plumbing
    def _apply(self, command: Command) -> bool:
        """Run a composition command as a document transaction.

        The wrapper is the point: an edit to the timeline and an edit to the
        media catalogue are recorded by the same history and judged by the same
        dirty mark, so "one action, one undo" holds across both halves of the
        document. Failures are reported in the status bar (non-modal) and leave
        everything — selection, clips, tracks, catalogue, history — as it was.
        """
        return self._apply_document(EditComposition(command))

    def _apply_document(self, command: DocumentCommand) -> bool:
        """Apply a whole-document transaction, reporting refusal in the status bar."""
        try:
            changed = self.session.apply(command)
        except CommandError as exc:
            self.statusBar().showMessage(f"Edit refused: {exc}")
            return False
        except HistoryError as exc:  # pragma: no cover - defensive
            self.statusBar().showMessage(str(exc))
            return False
        if changed:
            self._after_document_change(command.describe())
        return changed

    def _sync_bin(self) -> None:
        """Show the catalogue the document holds, and index its paths.

        The bin rows and the "already imported" index are both views of the same
        state, so they are refreshed together: an undone import must free its file
        for import again, and an undone relink must re-claim the old path.

        The disk is re-read at the same moment. Availability belongs to the file,
        not to the snapshot, so an undone relink must not inherit the state word
        of the file it no longer points at (TASK_10). One check per asset, never
        per clip, as everywhere else.
        """
        assets = self.session.document.assets
        self.bin_controller.index(assets)
        self.media_bin.sync(assets)
        self._availability()

    def _after_document_change(self, description: str) -> None:
        """One place for what every accepted document change has to redo."""
        self._sync_bin()
        self._refresh_timeline()
        self._refresh_history_actions()
        self.mark_preview_stale("Composition changed since this preview was rendered")
        self.statusBar().showMessage(
            f"{description} ({'modified' if self.session.is_dirty else 'matching saved'})"
        )

    def _undo(self) -> None:
        try:
            self.session.undo()
        except HistoryError as exc:
            self.statusBar().showMessage(str(exc))
            return
        # the document may have changed on either side: an undone relink puts the
        # old file and the old stream records back together, an undone import
        # empties a bin row, and availability is always re-read from the disk
        self._sync_bin()
        self._refresh_timeline()
        self._refresh_history_actions()
        self.mark_preview_stale("Undo changed the composition after this preview")

    def _redo(self) -> None:
        try:
            self.session.redo()
        except HistoryError as exc:
            self.statusBar().showMessage(str(exc))
            return
        self._sync_bin()
        self._refresh_timeline()
        self._refresh_history_actions()
        self.mark_preview_stale("Redo changed the composition after this preview")

    def _refresh_history_actions(self) -> None:
        self.undo_action.setEnabled(self.session.can_undo)
        self.redo_action.setEnabled(self.session.can_redo)
        # the title carries the dirty mark, so every history change refreshes it
        self._update_title()

    def _refresh_timeline(self) -> None:
        self.output_viewer.set_output(self.session.project)
        labels = {}
        for asset in self.bin_controller.assets:
            labels[asset.id] = asset.display_name()
        self.timeline.set_asset_labels(labels)
        self.timeline.set_project(self.session.project)
        self.refresh_decorations()
        self.inspector.show_output(self.session.project)
        # keep selection pointing at clips that still exist (undo/track removal)
        valid = {c.id for c in self.session.project.clips}
        current = self.timeline.selected_clips
        kept = tuple(cid for cid in current if cid in valid)
        if kept != current:
            self.timeline.set_clip_selection(kept)
        self._invalidate_stills()

    # ------------------------------------------------------------- decorations
    def decoration_material(self) -> dict[tuple[str, int], Decorations]:
        """What each registered stream is, and which file it comes from now.

        Keyed by (asset id, stream index) exactly as clips name their material,
        and built from the project's own source records: a picture is asked for
        on the same terms an edit is validated against. The file's identity goes
        into the cache key, so replacing a file on disk cannot leave the old
        file's frames drawn over the new file's clips.

        An asset whose file is missing, replaced or unreadable gets **no**
        material: its clips are drawn as shapes, and the reason is said in the
        status bar. A thumbnail decoded from a different encode would look
        exactly like a correct thumbnail of this project's media.
        """
        material: dict[tuple[str, int], Decorations] = {}
        availability = self._availability()
        by_id = {asset.id: asset for asset in self.bin_controller.assets}
        unusable: list[str] = []
        for source in self.session.project.sources:
            asset = by_id.get(source.asset_id)
            if asset is None:
                continue
            entry = availability.get(source.asset_id)
            if entry is None or not entry.usable:
                if entry is not None and entry.note and entry.note not in unusable:
                    unusable.append(entry.note)
                continue
            material[(source.asset_id, source.stream_index)] = Decorations(
                source=source,
                path=entry.path,
                identity=(entry.found.size_bytes, entry.found.mtime_ns),
                recorded=(asset.size_bytes, asset.mtime_ns)
                if asset.size_bytes is not None and asset.mtime_ns is not None
                else None,
            )
        if tuple(unusable) != self._decoration_warnings:
            self._decoration_warnings = tuple(unusable)
            for note in unusable:
                self._on_decoration_failure(note)
        return material

    def refresh_decorations(self) -> None:
        """Re-point the timeline's optional pictures at the current material."""
        self.timeline.set_decoration_source(self.decorations, self.decoration_material())

    def _forget_decorations(self) -> None:
        """A different document, or a file that is not the one it was read from."""
        self.decorations.invalidate()
        self.refresh_decorations()

    def _on_decoration_failure(self, reason: str) -> None:
        """A decoration that could not be made is said out loud.

        The clip still draws its shape, and the timeline writes the reason on the
        clip when there is room, but a silent gap where a waveform should be reads
        like the media rather than like a failure to read it.
        """
        self.statusBar().showMessage(f"Timeline picture unavailable: {reason}", 10_000)
        log.info("decoration unavailable: %s", reason)

    def _on_import_finished(
        self, job_id: str, path: Path, asset: Asset | None, error: str | None
    ) -> None:
        """Commit one probed file to the document — or say why nothing was committed.

        A successful probe becomes part of the project here and nowhere else: it
        enters history, sets the dirty mark, and the bin shows it because the
        document now holds it. A failed or cancelled probe records nothing, so a
        file that could not be read cannot make the project unsaved.
        """
        committed, error, duplicate = self.bin_controller.finalize_finished(
            job_id, path, asset, error
        )
        if committed is None:
            if error == "cancelled":
                self.bin_controller.status_message.emit(f"Import cancelled: {path.name}")
            elif error:
                self.bin_controller.status_message.emit(f"Import failed for {path.name}: {error}")
            elif duplicate:
                self.bin_controller.status_message.emit(duplicate)
            return
        if not self._apply_document(AddAssetCommand(committed)):
            # the document refused it (an id or file already in the project):
            # nothing was recorded, and the path is free again for one reason:
            # it really is not in this project
            return
        note = "" if committed.editable else " — no editable streams"
        # a picture this build cannot draw is said here, at import, instead of being
        # left for an export dialog to discover: the file itself stays usable, and
        # the reason is the container's own value, not a guess
        for stream in committed.metadata.streams if committed.metadata else ():
            caveat = render_unusable_note(stream)
            if caveat:
                note += f" — {caveat}"
        self.bin_controller.status_message.emit(f"Imported {committed.path.name}{note}")

    def _refresh_import_actions(self, *_args) -> None:
        self.cancel_import_action.setEnabled(self.bin_controller.pending_imports > 0)

    # ------------------------------------------------------------- UI handlers
    def _on_import_media(self) -> None:
        if not self.media_status.available:
            self.statusBar().showMessage(self.media_status.diagnostic())
            return
        files, _ = QFileDialog.getOpenFileNames(
            self, "Import media", str(__import__("pathlib").Path.home()), _MEDIA_FILTER
        )
        if files:
            self.bin_controller.request_import([__import__("pathlib").Path(f) for f in files])

    def _on_bin_selection(self) -> None:
        selected = self.media_bin.selected_stream()
        asset = self.media_bin.selected_asset()
        if selected is None and asset is None:
            return  # nothing selected: the source viewer keeps showing what it was
        # the source or stream being inspected has changed: a source step asked for the
        # picture being left answers a question nobody is asking now, so it is withdrawn
        # here and its index read and decode stopped through the step mailbox, exactly as
        # an abandoned source extraction is (TASK_19, TASK_20d)
        self._void_source_step()
        if selected is not None:
            sel_asset, stream = selected
            self.source_viewer.set_source(sel_asset, stream)
            self.inspector.show_asset(sel_asset)
        else:
            self.source_viewer.set_source(asset, None)
            self.inspector.show_asset(asset)

    def _on_viewer_mode(self) -> None:
        mode = self.viewer_mode.currentData()
        # both players are stopped on a mode switch: nothing may keep playing audio
        # while the other mode claims to show something else
        self._stop_preview_playback()
        self.source_viewer.stop()
        if mode == "source":
            # the composition viewer is off the screen: nothing is waiting for its
            # picture any more, so an answer still being decoded for it is refused
            # rather than left to arrive at a viewer nobody is looking at (TASK_20b). A
            # source step asked for that viewer is withdrawn the same way, and its decode
            # stopped: the frame it was heading for is not one anybody will look at, and
            # its measured PTS is what the cut buttons act on when they come back (TASK_20d).
            # A preview render in flight belongs to the viewer that has just left the
            # screen too, so it is stopped rather than left to write a range nobody will
            # play (TASK_21).
            self._void_still_request()
            self._void_source_step()
            self._void_preview_request()
            self.viewer_stack.setCurrentIndex(0)
        else:
            self.viewer_stack.setCurrentIndex(1)
            self.output_viewer.set_playhead(self.timeline.playhead)
            # and the viewer that is now up asks for the frame under its playhead
            self._request_still(self.timeline.playhead)

    def _on_playhead(self, t: Fraction) -> None:
        self.output_viewer.set_playhead(t)
        if self.output_viewer.is_playing():
            # playing: the preview file is the picture, so seek it rather than
            # start a still decode for every intermediate position
            self._seek_preview(t)
            return
        # paused inspection: decode the exact output frame under the playhead
        self._request_still(t)

    def _on_clip_selection(self, clip_ids: tuple[str, ...]) -> None:
        project = self.session.project
        if len(clip_ids) == 1:
            clip = project.clip(clip_ids[0])
            if clip is not None:
                self.inspector.show_clip(project, clip)
        elif len(clip_ids) > 1:
            self.inspector.show_multi_selection(len(clip_ids))
        else:
            self.inspector.clear_details()
            track = (
                project.track(self.timeline.selected_track)
                if self.timeline.selected_track
                else None
            )
            self.inspector.set_selection(None, track, 0)

    def _on_track_selected(self, track_id: str | None) -> None:
        if track_id is not None:
            track = self.session.project.track(track_id)
            if track is not None:
                self.inspector.show_track(self.session.project, track)

    # ------------------------------------------------------ gesture handlers
    def _on_move_requested(self, clip_id: str, new_start: Fraction, track_id: str | None) -> None:
        self._apply(MoveClipCommand(clip_id, output_start=new_start, track_id=track_id))

    def _on_trim_requested(self, clip_id: str, edge: str, source_time: Fraction) -> None:
        edge_const = TrimEdge.LEFT if edge == "left" else TrimEdge.RIGHT
        self._apply(TrimClipCommand(clip_id, edge_const, source_time))

    # ---------------------------------------------------- inspector handlers
    def _on_inspector_apply(self, payload) -> None:
        clip_id, fields = payload
        project = self.session.project
        clip = project.clip(clip_id)
        if clip is None:
            return
        if "source_in" in fields:
            self._apply(TrimClipCommand(clip_id, TrimEdge.LEFT, fields["source_in"]))
        if "source_out" in fields:
            self._apply(TrimClipCommand(clip_id, TrimEdge.RIGHT, fields["source_out"]))
        if "output_start" in fields:
            self._apply(MoveClipCommand(clip_id, output_start=fields["output_start"]))
        if "rate" in fields:
            self._apply(SetRateCommand(clip_id, fields["rate"]))
        if "gain" in fields:
            self._apply(SetGainCommand(clip_id, fields["gain"]))
        if "fade_in" in fields or "fade_out" in fields:
            clip = self.session.project.clip(clip_id) or clip
            self._apply(
                SetFadesCommand(
                    clip_id,
                    fields.get("fade_in", clip.fade_in),
                    fields.get("fade_out", clip.fade_out),
                )
            )

    def _on_link_selected(self) -> None:
        self._apply(LinkClipsCommand(self.timeline.selected_clips))

    def _on_unlink(self, clip_id: str) -> None:
        self._apply(UnlinkClipCommand(clip_id))

    def _on_track_rename(self, track_id: str, name: str) -> None:
        self._apply(RenameTrackCommand(track_id, name))

    def _on_track_move(self, track_id: str, delta: int) -> None:
        tracks = self.session.project.tracks
        index = next((i for i, t in enumerate(tracks) if t.id == track_id), None)
        if index is None:
            return
        self._apply(ReorderTrackCommand(track_id, index + delta))

    def _on_output_settings(self, payload) -> None:
        """Project size/rate/layout are an ordinary undoable edit."""
        width, height, frame_rate, sample_rate, layout = payload
        self._apply(
            SetOutputSettingsCommand(width, height, frame_rate, sample_rate, layout)
        )

    def _on_track_toggle(self, track_id: str, which: str) -> None:
        track = self.session.project.track(track_id)
        if track is None:
            return
        if which == "enable":
            self._apply(SetTrackEnabledCommand(track_id, not track.enabled))
        else:
            self._apply(SetTrackMutedCommand(track_id, not track.muted))

    # ------------------------------------------------------- navigation/place
    def _go_to_time(self) -> None:
        current = format_time(self.timeline.playhead)
        text, ok = QInputDialog.getText(
            self, "Go to time", "Time (H:MM:SS.mmm or seconds):", text=current
        )
        if not ok:
            return
        try:
            t = parse_time_text(text)
        except ValueError as exc:
            self.statusBar().showMessage(f"Cannot parse time: {exc}")
            return
        self.timeline.set_playhead(t, from_user=True)
        self.timeline.scroll_to_playhead()

    def _stream_sources(
        self, asset: Asset, indices: Sequence[int]
    ) -> tuple[StreamSource, ...] | None:
        """Translate bin selections into the core's stream records.

        Returns None (with the reason in the status bar) for a stream this
        application will not edit: unknown bounds mean the clip's source
        interval could not be validated, so placing it would be a guess.
        """
        sources: list[StreamSource] = []
        for index in indices:
            stream = asset.metadata.stream(index) if asset.metadata else None
            if stream is None:
                name = asset.display_name()
                self.statusBar().showMessage(f"Media bin has no stream {index} of {name}")
                return None
            if not stream.editable:
                self.statusBar().showMessage(
                    f"Cannot place stream {index}: reliable bounds are unknown, editing "
                    "is disabled for it."
                )
                return None
            source = core_source_for(
                asset, stream, asset.metadata.position_of(index) if asset.metadata else None
            )
            if source is None:
                self.statusBar().showMessage(
                    f"Cannot place stream {index}: its bounds are not known."
                )
                return None
            sources.append(source)
        return tuple(sources)

    def _place_selected_streams(self) -> None:
        """Place the bin's selection as one action, on tracks chosen for it.

        Registering the streams, allocating a track when none is free and
        creating the clips are one transaction: one undo reverses the whole
        gesture, and a refusal leaves no half-placed group and no unused track
        behind (TASK_10).
        """
        items = self.media_bin.selectedItems()
        if not items:
            self.statusBar().showMessage("Select streams in the media bin first (Ctrl+G).")
            return
        asset = self.media_bin.selected_asset()
        if asset is None or asset.metadata is None:
            return
        indices = []
        for item in items:
            index = item.data(0, ROLE_STREAM_INDEX)
            if index is not None:
                indices.append(int(index))
        if not indices:
            self.statusBar().showMessage("Select one or more *streams* (expand an asset).")
            return
        sources = self._stream_sources(asset, indices)
        if sources is None:
            return
        playhead = self.timeline.playhead
        if len(sources) == 1:
            source = sources[0]
            command = PlaceStreamsCommand(
                (
                    StreamPlacement(
                        source=source,
                        output_start=playhead,
                        source_in=source.origin,
                        source_out=source.end,
                    ),
                )
            )
        else:
            # several streams of one file keep the offsets the file gives them,
            # and each gets its own lane so later edits stay independent
            command = PlaceStreamsCommand(
                group_placements(sources, playhead), track_choice=TrackChoice.FRESH
            )
        self._apply(command)

    def _split_selected_at_playhead(self) -> None:
        if len(self.timeline.selected_clips) != 1:
            self.statusBar().showMessage("Select exactly one clip to split.")
            return
        self._apply(SplitClipCommand(self.timeline.selected_clips[0], self.timeline.playhead))

    def _delete_selected_clips(self) -> None:
        if not self.timeline.selected_clips:
            return
        self._apply(RemoveClipsCommand(self.timeline.selected_clips))

    def _duplicate_selected(self) -> None:
        ids = self.timeline.selected_clips
        if not ids:
            self.statusBar().showMessage("Select clips to duplicate (Ctrl+D).")
            return
        clips = [c for c in (self.session.project.clip(cid) for cid in ids) if c is not None]
        if not clips:
            return
        block_start = min(c.output_start for c in clips)
        block_end = max(c.output_end for c in clips)
        text, ok = QInputDialog.getText(
            self,
            "Duplicate clips",
            "Destination output start (where the copy begins):",
            text=format_time(block_end),
        )
        if not ok:
            return
        try:
            destination = parse_time_text(text)
        except ValueError as exc:
            self.statusBar().showMessage(f"Cannot parse time: {exc}")
            return
        self._apply(DuplicateClipsCommand(ids, destination - block_start))

    def _insert_selected_streams(self) -> None:
        """Ripple-insert the selected stream at the playhead, in one transaction.

        The stream is registered, a lane is found or made, and later clips of
        that lane shift right — all as one command, so one undo puts the
        timeline and the registration back exactly as they were.
        """
        asset = self.media_bin.selected_asset()
        selected = self.media_bin.selected_stream()
        if asset is None or selected is None or asset.metadata is None:
            self.statusBar().showMessage("Select exactly one stream in the bin first.")
            return
        _asset, stream = selected
        if not stream.editable:
            self.statusBar().showMessage(
                "Cannot insert this stream: reliable bounds are unknown."
            )
            return
        source = core_source_for(asset, stream, asset.metadata.position_of(stream.stream_index))
        if source is None:
            self.statusBar().showMessage(
                "Cannot insert this stream: its bounds are not known."
            )
            return
        kind_value = stream.kind.value
        self._apply(
            PlaceStreamsCommand(
                (
                    StreamPlacement(
                        source=source,
                        output_start=self.timeline.playhead,
                        source_in=stream.origin,
                        source_out=stream.end_time,
                        # an insert goes on the track of that kind the project
                        # already has, rippling it; only a project with none
                        # gets a fresh lane
                        track_id=self._first_track_of_kind(kind_value),
                    ),
                ),
                track_choice=TrackChoice.FRESH,
                ripple=True,
            )
        )

    def _first_track_of_kind(self, kind_value: str) -> str | None:
        kind = TrackKind.VIDEO if kind_value == "video" else TrackKind.AUDIO
        for track in self.session.project.tracks:
            if track.kind is kind:
                return track.id
        return None

    def _remove_selected_track(self) -> None:
        track_id = self.timeline.selected_track
        if track_id is None:
            self.statusBar().showMessage("Select a track header first.")
            return
        clips = self.session.project.clips_on_track(track_id)
        if clips:
            self.statusBar().showMessage(
                "Track is not empty: delete its clips first (undo will bring "
                "everything back)."
            )
            return
        self._apply(RemoveTrackCommand(track_id))
        self.timeline.selected_track = None

    def _show_about(self) -> None:
        box = QPlainTextEdit(self)
        box.setReadOnly(True)
        box.setPlainText(
            f"Video Editor {__version__}\n\n"
            f"FFmpeg backend:\n  ffmpeg: {self.media_status.ffmpeg.path}\n"
            f"  ffprobe: {self.media_status.ffprobe.path}\n\n"
            "A non-destructive editor for combining audio and video from "
            "different editions of a film.\n\n"
            "Help ▸ Keyboard and Workflow… lists every shortcut as this running "
            "build defines them, and the order of work the editor expects."
        )
        box.setAttribute(Qt.WA_DeleteOnClose)
        box.setWindowTitle("About")
        box.resize(560, 320)
        box.show()
        self._about_box = box  # keep alive

    # -------------------------------------------------------------------- help
    def _chord_rows(self) -> list[tuple[str, str, str]]:
        """(menu, command, chords) for every shortcut this window actually binds.

        Read from the live actions on purpose. A hand-written list is how
        ``Ctrl+Shift+Z`` came to be documented while redo was silently dead
        (``docs/progress.md``, TASK_07): the documentation and the binding drifted
        apart and nothing noticed.
        """
        rows: list[tuple[str, str, str]] = []
        for entry in self.menuBar().actions():
            menu = entry.menu()
            if menu is None:
                continue
            title = menu.title().replace("&", "")
            for action in menu.actions():
                if action.isSeparator():
                    continue
                chords = ", ".join(
                    sequence.toString()
                    for sequence in action.shortcuts()
                    if not sequence.isEmpty()
                )
                if chords:
                    rows.append((title, action.text().replace("&", ""), chords))
        return rows

    def _help_text(self) -> str:
        lines = ["Manual workflow — mixing two editions without automated matching", ""]
        lines += [f"  {step}" for step in WORKFLOW_STEPS]
        lines += ["", "Shortcuts as this build binds them", ""]
        for menu, command, chords in self._chord_rows():
            lines.append(f"  {chords:<22} {command}  [{menu}]")
        lines += ["", "Handled by the timeline itself", ""]
        for chord, meaning in WIDGET_KEYS:
            lines.append(f"  {chord:<22} {meaning}")
        lines += [
            "",
            "Every time can be typed exactly: H:MM:SS.mmm, plain seconds, or a",
            "rational such as 24000/1001. Numeric entry never snaps; snapping",
            "(Timeline ▸ Snapping) only attracts drags, within 8 screen pixels.",
            "Track headers carry enable/hide buttons; a hidden or muted track still",
            "counts towards the output length, so toggling it cannot shift anything.",
            "Audio needs no video selected: pick an audio stream in the bin and",
            "place it on any audio track, and mute or hide tracks independently.",
        ]
        return "\n".join(lines)

    def _show_help(self) -> None:
        box = QPlainTextEdit(self)
        box.setObjectName("help_dialog")
        box.setReadOnly(True)
        box.setPlainText(self._help_text())
        box.setAttribute(Qt.WA_DeleteOnClose)
        box.setWindowTitle("Keyboard and workflow")
        box.resize(640, 520)
        box.show()
        self._help_box = box  # keep alive

    # ------------------------------------------------------------------ export
    def _build_export_ui(self) -> None:
        self.export_progress = QProgressBar(self)
        self.export_progress.setRange(0, 1000)
        self.export_progress.setTextVisible(False)
        self.export_progress.setMaximumWidth(220)
        self.export_progress.setVisible(False)
        self.statusBar().addPermanentWidget(self.export_progress)
        self.render_controller.progress.connect(self._on_export_progress)
        self.render_controller.finished.connect(self._on_export_finished)
        self.render_controller.failed.connect(self._on_export_failed)
        self.render_controller.cancelled.connect(self._on_export_cancelled)

    def _asset_paths(self) -> dict[str, Path]:
        return {asset.id: Path(asset.path) for asset in self.bin_controller.assets}

    def _recorded_identities(self) -> dict[str, Identity]:
        """What each asset record says its file looked like when it was read."""
        return {
            asset.id: identity
            for asset in self.bin_controller.assets
            if (identity := recorded_identity(asset)) is not None
        }

    def _availability(self) -> dict[str, Availability]:
        """Live disk state of every asset — **one check per asset**, never per clip.

        Identity is not only checked at load: a film re-encoded at the same path
        between sessions, or while this window is open, must be reported as
        CHANGED rather than cut together with the old stream bounds. The result
        also refreshes ``_media_records``, so the media-status view and the export
        refusal always speak from the same observation.
        """
        report = check_catalogue(self.bin_controller.assets)
        self._media_records = [
            AssetRecord(
                asset=asset,
                state=report[asset.id].status,
                resolved_path=report[asset.id].path,
                note=report[asset.id].note,
            )
            for asset in self.bin_controller.assets
        ]
        return report

    def _media_guard(self) -> DestinationGuard:
        """Every imported file of this project, as paths no *document* may hit."""
        return DestinationGuard(protected_files(self.bin_controller.assets))

    def _write_guard(self) -> DestinationGuard:
        """What a rendered file may never be written over: the media, and this project.

        The project's own file is excluded from :meth:`_media_guard` because
        replacing it is precisely what saving means; for an export it is just as
        much a document to protect.
        """
        entries = list(protected_files(self.bin_controller.assets))
        if self.project_path is not None:
            entries.append(ProtectedFile.of(self.project_path, "this project's own file"))
        return DestinationGuard(entries)

    def _missing_asset_names(self) -> list[str]:
        """Assets the timeline uses whose files cannot be used right now.

        A different encode at the same path is reported as **changed**, separately
        from a missing one: the fix and the risk differ. Checked once per asset,
        not once per clip — this runs on every still-frame request (so every
        playhead move), and a long timeline has hundreds of clips over a few files.
        """
        availability = self._availability()
        by_id = {asset.id: asset for asset in self.bin_controller.assets}
        records = {record.asset.id: record for record in self._media_records}
        used: dict[str, None] = {}  # insertion order: first clip of each asset
        for clip in self.session.project.clips:
            used.setdefault(clip.asset_id, None)
        missing: list[str] = []
        for asset_id in used:
            entry = availability.get(asset_id)
            if entry is not None and entry.usable:
                continue
            asset = by_id.get(asset_id)
            record = records.get(asset_id)
            path = entry.path if entry is not None else (
                record.resolved_path if record else None
            )
            label = asset.display_name() if asset else asset_id
            state = "not in this project" if entry is None else entry.status.value
            entry_text = f"{label} [{state}: {path}]" if path else f"{label} [{state}]"
            if entry_text not in missing:
                missing.append(entry_text)
        return missing

    def _suggested_output_path(self) -> Path:
        for asset in reversed(self.bin_controller.assets):
            parent = Path(asset.path).parent
            if parent.is_dir():
                return parent / "composition.mp4"
        return Path("composition.mp4")

    def _export_composition(self) -> None:
        if self.render_controller.running:
            self.statusBar().showMessage("An export is already running.")
            return
        if not self.media_status.available:
            self.statusBar().showMessage(
                "Export needs ffmpeg/ffprobe: " + self.media_status.diagnostic()
            )
            return
        if not self.session.project.clips:
            self.statusBar().showMessage("Nothing to export: the composition is empty.")
            return
        missing = self._missing_asset_names()
        if missing:
            self.statusBar().showMessage(
                "Rendering is refused until these sources are available again: "
                + ", ".join(missing)
            )
            return
        dialog = ExportDialog(
            self, self.session.project, self._suggested_output_path(), self.timeline.playhead
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        choices = dialog.choices()
        guard = self._write_guard()
        try:
            guard.check(choices.destination, "export")
        except DestinationSafetyError as exc:
            # named in the status bar, not in a modal: this is a refusal the user
            # can act on immediately by choosing another name
            self.statusBar().showMessage(str(exc), 15_000)
            return
        overwrite = False
        if choices.destination.exists():
            answer = QMessageBox.question(
                self,
                "Replace existing file?",
                f"{choices.destination} already exists. Replace it?\n"
                "(Your imported assets are never modified.)",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self.statusBar().showMessage("Export not started: destination exists.")
                return
            overwrite = True
        request = RenderRequest(
            project=self.session.project,  # immutable snapshot: editing may continue
            asset_paths=self._asset_paths(),
            destination=choices.destination,
            out_start=choices.out_start,
            out_end=choices.out_end,
            preset=choices.preset,
            overwrite=overwrite,
            guard=guard,
            asset_identities=self._recorded_identities(),
        )
        if not self.render_controller.start(request):  # pragma: no cover - race guard
            self.statusBar().showMessage("An export is already running.")
            return
        self.export_progress.setVisible(True)
        self.export_progress.setValue(0)
        self.cancel_export_action.setEnabled(True)
        self.export_action.setEnabled(False)
        self.statusBar().showMessage(f"Exporting to {choices.destination} …")

    def _on_export_progress(self, fraction: float) -> None:
        self.export_progress.setValue(int(fraction * 1000))

    def _export_ui_done(self) -> None:
        self.export_progress.setVisible(False)
        self.cancel_export_action.setEnabled(False)
        self.export_action.setEnabled(True)

    def _on_export_finished(self, result) -> None:
        self._export_ui_done()
        message = describe_result(result)
        if result.warnings:
            message += " · " + "; ".join(result.warnings)
        self.statusBar().showMessage(message)
        for warning in result.warnings:
            log.warning("export warning: %s", warning)

    def _on_export_failed(self, message: str) -> None:
        self._export_ui_done()
        self.statusBar().showMessage(f"Export failed: {message}")
        QMessageBox.warning(self, "Export failed", message)

    def _on_export_cancelled(self) -> None:
        self._export_ui_done()
        self.statusBar().showMessage("Export cancelled; no file was written.")

    # ----------------------------------------------------------- composition preview
    def _build_preview_ui(self) -> None:
        """Preview cache, prepared-audio store, background renderers and their wiring.

        The cache lives in a directory the application owns (temp directory by
        default, overridable with ``VIDEO_EDITOR_PREVIEW_DIR``) and is bounded by
        bytes and entry count; only files it created are ever deleted. Beside it is
        this window's own store of complete processed clips (TASK_28b3): one per
        window, never shared with another one, and never rebuilt when the document
        changes. What decides reuse is the clip's own processed inputs, so an edit, a
        relink or a new document cannot answer for a changed clip, while an unchanged
        clip's sound is still there for the next range. Only the preview worker reads
        or writes it: nothing on this thread decodes audio into it.
        """
        root = Path(os.environ.get("VIDEO_EDITOR_PREVIEW_DIR") or Path(tempfile.gettempdir()))
        self.preview_cache = PreviewCache(root / "video-editor-previews")
        self._prepared_audio = PreparedAudioCache(root / "video-editor-prepared-audio")
        self.preview_controller = PreviewController(self)
        self.still_controller = StillController(self)
        self.source_step_controller = SourceStepController(self)
        self._stills = FrameCache()  # decoded stills, bounded by picture bytes
        #: the composition still this window is waiting for: the generation its answer
        # must carry, or None when nothing is outstanding. Every request path moves this —
        # including the two that ask for no decode (a cached frame, no usable source) —
        # because the controller's generation only counts decodes, and a decode that is
        # already running is still the newest one of those however long this window has
        # since stopped wanting its picture (TASK_20b).
        self._still_request: int | None = None
        self.decorations = ClipDecorations(self)  # timeline thumbnails and waveforms
        self._decoration_warnings: tuple[str, ...] = ()  # said once per change, not per paint
        self.decorations.complained.connect(self._on_decoration_failure)
        self._source_shown: StillFrame | None = None
        # what is *shown* and what has been *asked for* are kept apart: five quick
        # clicks mean five frames even though only one decode runs, and a result
        # only replaces the picture when it belongs to this newest request
        self._source_step_base: Fraction | None = None  # shown frame's measured PTS
        self._source_step_target = 0  # frames asked for since that picture
        self._source_request: _SourceStepRequest | None = None  # newest outstanding
        self._source_block: str | None = None  # why a cut may not be set right now
        self.output_viewer.set_mark_block(None)
        # (cache key, range start, range end, scale, file or None, generation)
        self._preview: tuple | None = None
        self._preview_fingerprint: str | None = None
        #: the preview render this window is waiting for, or None when nothing is
        #: outstanding.  Every request path moves this — including the ones that ask for no
        #: render at all (a range answered from the cache, a composition that cannot be
        #: previewed) — because the controller's generation only counts renders that were
        #: asked for, and the one in flight is still the newest of those however long this
        #: window has since stopped wanting its output (TASK_21).
        self._preview_request: _PreviewRequest | None = None

        self._media_released = False  # shutdown must be safe to attempt twice
        #: set by the first close request: this window is going away, so its owners are
        #: already stopped and a repeated request must not stop or prompt twice (TASK_22b)
        self._closing = False
        #: True while a close request is waiting for the last owner to join. The retry
        #: timer completes that close; a driver-driven shutdown has no close to complete.
        self._close_requested = False
        #: retries the owner joins when an owner had not stopped, so the close path never
        #: pumps the event loop and never destroys a Qt object whose worker still runs
        self._shutdown_retry_timer = QTimer(self)
        self._shutdown_retry_timer.setSingleShot(True)
        self._shutdown_retry_timer.timeout.connect(self._retry_window_shutdown)
        #: owners that had not joined on the last shutdown pass, for the report only
        self._shutdown_outstanding: list[str] = []
        self.preview_player = QMediaPlayer(self)
        self.preview_audio = QAudioOutput(self)
        self.preview_player.setAudioOutput(self.preview_audio)
        self.preview_player.errorChanged.connect(self._on_preview_playback_error)
        self.preview_player.playbackStateChanged.connect(self._on_preview_playback_state)
        self.preview_player.mediaStatusChanged.connect(self._on_preview_media_status)
        self._pending_seek: Fraction | None = None  # start position, applied on load

        self.preview_progress = QProgressBar(self)
        self.preview_progress.setRange(0, 1000)
        self.preview_progress.setTextVisible(False)
        self.preview_progress.setMaximumWidth(160)
        self.preview_progress.setVisible(False)
        self.statusBar().addPermanentWidget(self.preview_progress)

        self.output_viewer.previewRequested.connect(self._on_preview_requested)
        self.output_viewer.cancelPreviewRequested.connect(self.preview_controller.cancel)
        self.output_viewer.freeCacheRequested.connect(self._free_preview_cache)
        self.output_viewer.playheadStepped.connect(self._step_output_frames)
        self.output_viewer.sourceStepRequested.connect(self._step_source_frame)
        self.output_viewer.sourceMarkRequested.connect(self._mark_source_edge)
        self.output_viewer.playbackRequested.connect(self._play_preview)
        self.output_viewer.pauseRequested.connect(self._stop_preview_playback)

        self.preview_controller.progress.connect(self._on_preview_progress)
        self.preview_controller.finished.connect(self._on_preview_finished)
        self.preview_controller.failed.connect(self._on_preview_failed)
        self.preview_controller.cancelled.connect(self._on_preview_cancelled)
        self.still_controller.finished.connect(self._on_still_finished)
        self.still_controller.failed.connect(self._on_still_failed)
        self.source_step_controller.finished.connect(self._on_source_step_finished)
        self.source_step_controller.failed.connect(self._on_source_step_failed)

    def _preview_state_ok(self) -> str | None:
        """Why a preview cannot be rendered now, or None if it can."""
        if not self.media_status.available:
            return "Preview needs ffmpeg/ffprobe: " + self.media_status.diagnostic()
        if not self.session.project.clips:
            return "Nothing to preview: the composition is empty."
        missing = self._missing_asset_names()
        if missing:
            return ("Rendering is refused until these sources are available again: "
                  + ", ".join(missing))
        return None

    def _on_preview_requested(self, start, end, scale) -> None:
        problem = self._preview_state_ok()
        if problem:
            # Nothing can be previewed here at all — no clips, no usable source, no
            # FFmpeg — so a render already in flight was planned from a state that no
            # longer holds, and is withdrawn through its token rather than left to publish.
            self._void_preview_request()
            self.output_viewer.preview_failed(problem)
            self.statusBar().showMessage(problem)
            return
        if start is None or end is None:
            # empty fields: the default short window around the playhead
            try:
                window = preview_range(self.timeline.playhead, self.session.project)
            except PreviewError as exc:
                self.output_viewer.preview_failed(str(exc))
                self.statusBar().showMessage(f"Preview refused: {exc}")
                return
            start, end = window.start, window.end
        try:
            job = prepare_preview(
                self.session.project,
                self._asset_paths(),
                start,
                end,
                self.preview_cache,
                preset=PREVIEW_H264_FAST,
                geometry_scale=scale,
                asset_identities=self._recorded_identities(),
                guard=self._write_guard(),
                prepared_store=self._prepared_audio,
            )
        except (PreviewError, RenderPlanError) as exc:
            # a refusal about *this* range says nothing about a render in flight for a
            # range that is still perfectly renderable: that request stands
            self.output_viewer.preview_failed(str(exc))
            self.statusBar().showMessage(f"Preview refused: {exc}")
            return
        if job.reused:
            # The cache answers this request, so nothing is outstanding after it: a render
            # still running belongs to a request this window no longer has, and is stopped
            # rather than left to write a second file nobody asked for.
            self._void_preview_request()
            self._accept_preview(job.key, start, end, scale, job.request.destination)
            self.output_viewer.preview_reused(
                job.request.destination, start, end, scale
            )
            self.statusBar().showMessage(
                f"Preview reused from cache: {job.request.destination.name}"
            )
            return
        self.output_viewer.preview_started(start, end, scale)
        generation = self.preview_controller.start(job)
        # what the answer has to match, captured now, before the render is submitted:
        # this request's generation, the session that submitted it, and the range and key
        # it was asked for.  A refused answer's file is named here too, so the obsolete
        # output can be removed while the file this window is showing is left alone.
        self._preview_request = _PreviewRequest(
            generation=generation,
            epoch=self.bin_controller.session_epoch,
            key=job.key,
            start=start,
            end=end,
            scale=scale,
            destination=Path(job.request.destination),
        )
        self._preview = (job.key, start, end, scale, None, generation)
        self.cancel_preview_action.setEnabled(True)
        self.preview_progress.setVisible(True)
        self.preview_progress.setValue(0)
        self.statusBar().showMessage(
            f"Rendering preview {format_time(start)}-{format_time(end)} …"
        )

    def _current_preview_request(self, generation: int) -> _PreviewRequest | None:
        """The preview render whose answer this window may still apply; None if not it.

        Current means this window still holds the request, the answer carries its
        generation, and the session that submitted it is still the live one — the rule
        TASK_15 and TASK_18b set for an import and a relink, applied to a composition
        preview.  The check is deliberately an identity and not a comparison: an answer is
        refused even when the composition it was planned from would render the same media,
        because this window stopped asking for that render.
        """
        request = self._preview_request
        if request is None or request.generation != generation:
            return None
        if request.epoch != self.bin_controller.session_epoch:
            return None  # a replaced session asked for it: nothing here is its answer
        return request

    def _void_preview_request(self) -> None:
        """Stop waiting for the preview render in flight, and stop asking for it.

        Nothing outstanding means no answer is acceptable, whatever it carries: a late
        success may not become this window's preview or be registered as its cache entry, a
        late failure may not be reported as this composition's, and a late progress line may
        not move the bar or the state line.  The worker half goes through the controller —
        the request that has not started is refused and the render in flight is stopped
        through its own token — so an obsolete FFmpeg pass ends instead of publishing a
        picture of a composition that no longer exists.

        The viewer is told what is true afterwards: with nothing rendered, the stopped render
        is said so; with an earlier preview still current, that preview is re-stated rather
        than left looking like it is still being rendered.  Every caller that replaces or
        voids the composition uses this (an accepted edit, a relink, New, Open, a restore,
        freeing the cache, leaving the composition viewer, a composition with no usable
        source, a range answered from the cache, and window shutdown).
        """
        if getattr(self, "_preview_request", None) is None:
            return  # nothing in flight and nothing waited for
        self._preview_request = None
        if not hasattr(self, "preview_controller"):
            return  # preview panel not built yet: nothing was ever asked for
        self.preview_controller.invalidate()
        self.cancel_preview_action.setEnabled(False)
        self.preview_progress.setVisible(False)
        if self._preview is not None and self._preview[4] is not None:
            _key, start, end, scale, path, _gen = self._preview
            self.output_viewer.preview_ready(path, start, end, scale)
        else:
            self.output_viewer.preview_cancelled()

    def _discard_obsolete_output(self, path: object) -> None:
        """Remove a rendered preview this window refused, if this cache owns it.

        An answer that is not this window's is not going to be played, and its file is
        output this application made in its own cache directory, so leaving it there means
        a stale render of a gone composition sits in the cache as if it were current.  What
        is never removed is the file this window holds as its current preview, and nothing
        this cache did not create: :meth:`PreviewCache.discard` refuses a path outside its
        own naming scheme, so a user's export beside it is untouched.
        """
        if not isinstance(path, Path):
            return
        shown = self._preview[4] if self._preview is not None else None
        if shown is not None and Path(shown) == path:
            return  # never the file this window is showing or would play
        self.preview_cache.discard(path)

    def _on_preview_progress(self, generation: int, fraction: float) -> None:
        if self._current_preview_request(generation) is None:
            return  # this window is waiting for no such render: the bar is not its business
        self.preview_progress.setValue(int(fraction * 1000))
        self.output_viewer.preview_progress(fraction)

    def _on_preview_finished(self, generation: int, result) -> None:
        request = self._current_preview_request(generation)
        if request is None:
            # Nothing was asked for this answer: this window stopped waiting (an edit, a
            # relink, a replaced document, a mode switch, a range served from the cache),
            # or a newer request overtook it.  It is not attached, not recorded and not
            # reported; the file it published is obsolete output, so it goes.
            self._discard_obsolete_output(getattr(result, "path", None))
            return
        self._preview_request = None  # this request is answered: nothing is outstanding
        self.cancel_preview_action.setEnabled(False)
        self._accept_preview(request.key, request.start, request.end, request.scale,
                              result.path)
        self.preview_progress.setVisible(False)
        self.output_viewer.preview_ready(result.path, request.start, request.end,
                                        request.scale)
        message = (
            f"Preview ready: {result.path.name} "
            f"({format_time(request.start)}-{format_time(request.end)}, "
            f"{result.path.stat().st_size // 1024} KiB)"
        )
        if result.warnings:
            message += " · " + "; ".join(result.warnings)
        self.statusBar().showMessage(message)

    def _on_preview_failed(self, generation: int, message: str) -> None:
        if self._current_preview_request(generation) is None:
            # not the render this window is waiting for: its failure says nothing about
            # the composition now on screen, so no state line and no status message
            return
        self._preview_request = None
        self.cancel_preview_action.setEnabled(False)
        self.preview_progress.setVisible(False)
        self.output_viewer.preview_failed(message)
        self.statusBar().showMessage(f"Preview failed: {message}")

    def _on_preview_cancelled(self, generation: int) -> None:
        if self._current_preview_request(generation) is None:
            return  # superseded or withdrawn: whoever replaced it has already said what is up
        self._preview_request = None
        self._preview = None
        self.cancel_preview_action.setEnabled(False)
        self.preview_progress.setVisible(False)
        self.output_viewer.preview_cancelled()
        self.statusBar().showMessage("Preview cancelled.")

    def _accept_preview(self, key: str, start: Fraction, end: Fraction, scale: Fraction,
                        path: Path) -> None:
        self._preview = (key, start, end, scale, path, -1)
        self._preview_fingerprint = render_fingerprint(
            self.session.project,
            self._asset_paths(),
            start,
            end,
            scale,
            PREVIEW_H264_FAST,
        )

    def mark_preview_stale(self, reason: str) -> None:
        """The composition changed: never present the old render as current."""
        # A render that is still in flight was planned from the document that has just been
        # replaced, so it is withdrawn here whatever else changes: this window waits for no
        # answer of its own, and its output is not this composition's.
        self._void_preview_request()
        if self._preview is None or self._preview[4] is None:
            return  # nothing rendered to become stale
        key, start, end, scale, _path, _gen = self._preview
        current = render_fingerprint(
            self.session.project,
            self._asset_paths(),
            start,
            end,
            scale,
            PREVIEW_H264_FAST,
        )
        if current == key:
            return  # e.g. a track rename: the rendered media would be identical
        self.output_viewer.mark_stale(reason)
        self._preview = (key, start, end, scale, None, -1)

    def _free_preview_cache(self) -> None:
        # withdraw any render in flight before its files go: the request is this window's
        # to give up, and a pass still encoding would otherwise publish into a cache that
        # has just been emptied
        self._void_preview_request()
        removed = self.preview_cache.close()
        self.preview_cache.prune_orphans()
        # the same retirement for the clips this window's previews have already processed:
        # this only unregisters, it never waits and never touches a file the render that is
        # still winding down is reading or writing, so no prepared path goes out from under it
        self._prepared_audio.clear()
        self._stills.clear()
        self._source_shown = None
        self._void_source_step()
        self._source_block = "No decoded frame is shown: nothing to step from or cut at."
        self._preview = None
        self._preview_fingerprint = None
        self._stop_preview_playback()
        self.output_viewer.clear_shown_frame(self._source_block)
        self.output_viewer.set_state(
            f"Preview cache freed ({len(removed)} file(s) deleted).", "info"
        )
        self.statusBar().showMessage(
            f"Preview cache freed: {len(removed)} file(s) deleted (only files this "
            "application created)."
        )

    # ------------------------------------------------------- still-frame inspection
    def _invalidate_stills(self) -> None:
        """A changed composition invalidates every decoded output frame.

        The viewer must never keep showing a picture the composition no longer
        produces, so decoded frames are dropped and the frame under the playhead is
        decoded again (one asynchronous decode, superseded if the user moves on).

        The request this window is waiting for moves with them: the decode that was
        running was planned against a composition that no longer exists, so its answer
        — picture, failure or the source position either one carries — is refused by
        ``_accept_still_delivery`` whenever it arrives, and the worker is told through
        TASK_20's mailbox to stop producing it. The cache is cleared before the
        re-request, so that request cannot be answered by a frame of the old
        composition either.

        A source step that is still in flight belongs to the same gone composition, so
        the window stops waiting for it the same way (``_void_source_step``).
        """
        if not hasattr(self, "still_controller"):
            return  # preview panel not built yet: nothing decoded to invalidate
        self._void_still_request()
        self._stills.clear()
        self._source_shown = None
        self._void_source_step()
        self._request_still(self.timeline.playhead)

    def _void_still_request(self) -> None:
        """Stop waiting for the composition still in flight, and stop asking for it.

        Nothing outstanding means no answer is acceptable, whatever it carries: the
        window is waiting for no picture, so neither a late decode of one nor a late
        failure of one may replace what is on screen or what the cut buttons act on.
        The worker half goes through TASK_20's mailbox — the queued request is dropped
        and a running decode is cancelled — rather than through a second scheduler.
        """
        if not hasattr(self, "still_controller"):
            return  # preview panel not built yet: nothing was asked for
        self._still_request = None
        self.still_controller.invalidate()

    def _void_source_step(self) -> None:
        """Forget the source step being waited for, and stop asking for it.

        The requested target (``_source_step_base`` plus the accumulated frame count) and
        the request's identity are dropped together, so a result that arrives afterwards —
        success or failure — is dropped rather than presented as the frame the user asked
        for. The worker half of the same decision goes through the step mailbox (TASK_20c's
        lock): the step that has not started is refused and the one that has is cancelled, so
        an abandoned step pays for neither its bounded index read nor its decode, and the
        one step thread is free for the request the user does still want (TASK_20d). The
        picture that was on screen when the step was withdrawn stays on screen and stays the
        frame a cut may be taken from; nothing here changes it.
        """
        self._source_request = None
        self._source_step_base = None
        self._source_step_target = 0
        if not hasattr(self, "source_step_controller"):
            return  # preview panel not built yet: nothing was ever asked for
        self.source_step_controller.invalidate()

    def _still_cache_index(self, output_time: Fraction) -> int:
        """The decoded-frame cache key for a playhead: the frame **it shows**.

        ``_on_still_finished`` keys an entry by the decoded frame's own
        ``frame_index``, which is what ``Quantisation.frame_at_playhead`` named for
        the playhead that was asked for (floor: frame 7 presents 7/25 = 0.28 s and
        stays on screen until frame 8 starts at 0.32 s). The lookup has to use that
        same rule, because the two keys meeting is not only about wasted decodes:
        rounding the playhead independently (it used to be ``round_half_up``, which
        makes 0.3 s name frame 8) misses this playhead's own entry and instead finds
        the frame-8 picture decoded while a **later** playhead was showing — so the
        viewer would present footage the playhead has not reached.
        """
        output = self.session.project.output
        return Quantisation(output.frame_rate, output.sample_rate).frame_at_playhead(
            output_time
        )

    def _request_still(self, output_time: Fraction) -> None:
        """Ask for the composition still at *output_time*.

        The request identity moves on **every** path through here, including the two
        that ask for no decode at all. Both of them leave a decode that was already
        running holding the controller's newest generation, so a window that only
        compares generations would let that answer land as the answer to the question
        just asked (or just refused):

        * no usable source — nothing will ever answer this, and whatever is in flight
          is an answer to a question that is now withdrawn;
        * a frame already decoded — the cache answers immediately, so the window is
          waiting for no decode, and the one still running belongs to a playhead the
          user has left.
        """
        if self._preview_state_ok():
            self._void_still_request()  # no request outstanding: nothing is acceptable
            return
        cached = self._stills.get((self._still_cache_index(output_time), 0))
        if cached is not None:
            self._void_still_request()  # this answer came from the cache, not a decode
            self._show_still(cached.payload)
            return
        self.output_viewer.still_pending(output_time)
        self._still_request = self.still_controller.request(
            self.session.project,
            self._asset_paths(),
            output_time,
            self._recorded_identities(),
        )

    def _accept_still_delivery(self, generation: int) -> bool:
        """May this answer from the still worker reach the viewer?

        Both halves have to hold, and they say different things:

        * this window must still be waiting for **this** request. Nothing outstanding
          (a cached frame answered, the composition has no usable source, the document
          or viewer mode changed, the window closed) means no answer is acceptable, and
          an answer for an earlier playhead is not the one being asked for now. This is
          deliberately an identity, not a comparison: an answer is refused even when the
          project snapshot it was planned from still compares equal to the one on
          screen, because the question it answers is not the question being asked;
        * the controller must still regard it as the newest decode it was asked for.
        """
        request = self._still_request
        if request is None or generation != request:
            return False
        return generation == self.still_controller.generation

    def _show_still(self, frame: StillFrame) -> None:
        """Present one decoded picture, saying what is known about where it came from.

        The source position offered to the user is the one **measured from this
        decode**, not the time the plan asked for: on variable-frame-rate material
        the two differ, and a cut taken from the planned time would not be at the
        picture on screen. When the decode reported no usable timestamp the
        interface says so instead of repeating the planned time as if it had been
        observed, and says what that makes impossible.

        This is also where the stepping state restarts: the picture that arrives
        becomes both the new *visible* frame and the base any further step counts
        from, and any step still being waited for is dropped — the thing it was
        asked for is no longer what is on screen.
        """
        self._source_shown = frame
        self._void_source_step()
        self._source_block = self._source_position_block(frame)
        self.output_viewer.set_mark_block(self._source_block)
        note = ""
        if frame.clip_id:
            note = f"clip {frame.clip_id} · stream {frame.stream_index}"
            if frame.decoded_source_pts is None:
                note += (
                    " · the actual source frame could not be measured, so only the "
                    f"planned {frame.source_pts}s is known and that is a prediction"
                )
            elif frame.decoded_source_pts != frame.source_pts:
                note += (
                    f" · showing the real frame at {frame.decoded_source_pts}s, the last "
                    f"one at or before the planned {frame.source_pts}s"
                )
            if not frame.grid_exact:
                note += (
                    " · no exact filter tick could be established for this stream and "
                    "tempo, so the sampling grid is not exactly placed"
                )
            if frame.source_only:
                note += " · stepped to a source frame this output frame does not present"
        self.output_viewer.show_still(frame, note)

    def _on_still_finished(self, generation: int, frame) -> None:
        if not self._accept_still_delivery(generation):
            # Not the answer this window is waiting for: superseded while decoding, or
            # the question was answered from the cache, refused for want of a usable
            # source, or withdrawn by a new document, a mode switch or a close. Nothing
            # is kept and nothing is shown — the frame's measured source position is
            # what a cut would be taken from, so a refused answer must not be cached
            # under the frame index it names any more than it may be displayed.
            return
        self._still_request = None  # this request is answered: nothing is outstanding
        self._stills.put(
            CachedFrame(
                key=(frame.frame_index, 0),
                width=frame.width,
                height=frame.height,
                rgb=frame.rgb,
                payload=frame,
            )
        )
        self._show_still(frame)

    def _on_still_failed(self, generation: int, message: str) -> None:
        if not self._accept_still_delivery(generation):
            return  # this window is not waiting for this answer: it changes nothing
        self._still_request = None
        # Nothing was decoded for the place being looked at, so the window is not
        # showing any source frame: the image that was up belongs to somewhere else.
        # Stepping or cutting from it would act on a picture the playhead left.
        self._source_shown = None
        self._void_source_step()
        self._source_block = message
        self.output_viewer.still_failed(message)
        self.statusBar().showMessage(f"Still frame: {message}")

    def _source_position_block(self, frame: StillFrame | None) -> str | None:
        """Why this picture cannot be stepped from or cut at, or None when it can.

        One place decides what counts as a **visible, verified source frame**: the
        picture must be there (not a truthful black frame), it must belong to a clip
        and a stream, and its source position must have been measured from that
        decode. Every refusal to step, every refusal to set a cut, and the state of
        the viewer's buttons are derived from this one answer, so they cannot
        disagree about what the picture on screen is worth.
        """
        if frame is None:
            return (
                "No source frame is shown: move the playhead onto a picture before "
                "stepping by source frames or setting a cut."
            )
        if frame.black or frame.clip_id is None:
            return (
                "This output frame has no source picture under it — the composition is "
                "black here — so there is no frame to step from and no clip edge to set."
            )
        if frame.decoded_source_pts is None:
            return (
                "This picture's source position could not be measured, so stepping by "
                "source frame would guess; jump the playhead to another frame instead."
            )
        if not frame.grid_exact:  # guard: a position the decoder cannot place on its
            return (              # own timestamp grid is not a verified one
                f"The source position of this picture ({frame.decoded_source_pts}s) is "
                "not on this container's timestamp grid, so a cut taken from it is not "
                "guaranteed to land on the frame shown."
            )
        return None

    def _source_mark_block(self) -> str | None:
        """Why a clip edge may not be set from what is on screen right now.

        Checked in the order the user can act on: first whether there is a verified
        picture at all (the same answer the step buttons and the viewer use), then
        whether this window is still waiting for a picture, then the reason a step
        gave. "Waiting" is the window's own record, not the controller's idle flag: a
        burst that cancels itself has no picture it still wants, even though a decode
        it no longer cares about may still be running (its result cannot pass the
        delivery gate). A step that failed leaves a good picture on screen, and cutting
        at *that* picture is still what the user did not ask for, so its message blocks
        the cut even though the frame itself would pass.
        """
        position = self._source_position_block(self._source_shown)
        if position is not None:
            return position
        if self._source_request is not None:
            return (
                "A source frame is still being decoded: not setting a cut from the "
                "picture before it."
            )
        if self._source_block:
            return f"Not setting a cut: {self._source_block}"
        return None

    def _step_source_frame(self, steps: int) -> None:
        """Step by whole *source* frames: a new picture, decoded, newest wins.

        One step moves to the neighbouring **actual decoded presentation timestamp**
        of the stream the shown picture came from. Nothing in it consults the
        project's output frame rate or the clip's tempo, so a 25/24-tempered clip
        steps through exactly the same pictures as a 1/1 one, and the picture and
        its timestamp are decoded together (both are subprocess work, so both happen
        in the worker thread, never on the GUI thread).

        The *requested target* and the *last displayed picture* are separate state:
        ``_source_shown`` changes only when a verified result passes the delivery
        gate, while ``_source_step_base`` (that picture's measured PTS) plus
        ``_source_step_target`` count the frames asked for since it. Rapid clicks
        therefore accumulate in order — five clicks move five frames in one decode —
        and nothing can move the viewer twice for one request.
        """
        block = self._source_position_block(self._source_shown)
        if block is not None:
            self.statusBar().showMessage(block)
            return
        frame = self._source_shown
        assert frame is not None and frame.decoded_source_pts is not None
        base = frame.decoded_source_pts if self._source_step_base is None else (
            self._source_step_base
        )
        target = self._source_step_target + steps
        if target == 0:
            # the user has asked back to the frame already on screen: there is
            # nothing to decode, and anything still in flight is no longer wanted
            self._void_source_step()
            self.output_viewer.source_step_abandoned()
            self.statusBar().showMessage(
                f"Back at the source frame already shown "
                f"({frame.decoded_source_pts}s asset-local): nothing was decoded."
            )
            return
        self._source_step_base = base
        self._source_step_target = target
        identities = self._recorded_identities()
        generation = self.source_step_controller.request(
            self.session.project,
            self._asset_paths(),
            frame.clip_id,
            base,
            target,
            frame.output_time,
            identities,
        )
        self._source_request = _SourceStepRequest(
            generation=generation,
            clip_id=frame.clip_id,
            asset_id=frame.asset_id,
            stream_index=frame.stream_index,
            from_pts=base,
            steps=target,
            asset_path=self._asset_paths().get(frame.asset_id),
            identity=identities.get(frame.asset_id),
        )
        self.output_viewer.source_step_pending(target)

    def _accept_source_delivery(self, generation: int, frame: object) -> bool:
        """May this result from the source-step worker replace what is on screen?

        Every gate for that decision is here, because a picture of something the
        user is **not** looking at is never worth showing:

        * the result must answer the request this window is still waiting for — no
          request (it was superseded, undone, or the composition/document changed)
          means no picture;
        * it must still be the controller's newest request (the controller drops
          older ones itself; this says so again rather than trusting one place);
        * the clip must still exist and still address the same asset and stream —
          a step that came back after the clip was removed or re-pointed shows
          footage of a clip the project no longer has;
        * the file behind that asset must still be the one the request was made
          against (same path, same size and mtime), otherwise the frames are from
          a different encode than the stream bounds being edited;
        * the picture must name the clip, asset and stream it was asked for.
        """
        request = self._source_request
        if request is None or generation != request.generation:
            return False
        if generation != self.source_step_controller.generation:
            return False
        clip = self.session.project.clip(request.clip_id)
        if (
            clip is None
            or clip.asset_id != request.asset_id
            or clip.stream_index != request.stream_index
        ):
            return False
        if self._asset_paths().get(request.asset_id) != request.asset_path:
            return False
        if self._recorded_identities().get(request.asset_id) != request.identity:
            return False
        if not isinstance(frame, StillFrame):
            return True  # a no-picture answer carries no picture to identify
        return (
            frame.clip_id == request.clip_id
            and frame.asset_id == request.asset_id
            and frame.stream_index == request.stream_index
        )

    def _describe_step_problem(self, problem: object) -> str:
        """Say in the user's words what a failed step proved — or deliberately did not.

        A **proven** absence and an **unread** stretch are different findings and are
        never merged into one sentence: the first tells the user this stream has no
        picture that way (the index read to a limit beyond which nothing can exist),
        the second tells them the editor has not looked that far yet and that no
        claim about the end of the stream can be made from it.
        """
        if not isinstance(problem, SourceStepProblem):
            return str(problem)  # a probe or decode failure, already in words
        where = "after" if problem.forward else "before"
        shortfall = ""
        if problem.moved:
            shortfall = (
                f" It moved {problem.moved} of the {abs(problem.steps)} frame(s) asked "
                "for before the wall."
            )
        if problem.status is AnswerStatus.NO_PICTURE:
            if problem.forward:
                proof = "reading past the end this container says its content has"
                if problem.declared_end is not None:
                    proof += f" ({problem.declared_end}s)"
            else:
                proof = "reading back to the start of this stream's timeline"
            return (
                f"No neighbouring source frame: this stream has no picture {where} "
                f"{problem.from_pts}s asset-local — proven by {proof}.{shortfall}"
            )
        read = ""
        if problem.coverage is not None:
            read = (
                f" (only {problem.coverage[0]}s to {problem.coverage[1]}s of this "
                "stream has been read)"
            )
        return (
            f"Could not find the next source frame: this stream's picture times were "
            f"not read far enough to know whether it has one {where} "
            f"{problem.from_pts}s asset-local{read}. This is not a proven end of the "
            "stream: jump the playhead nearer that time, or step the other way."
        )

    def _on_source_step_finished(self, generation: int, frame) -> None:
        if not self._accept_source_delivery(generation, frame):
            return  # superseded, abandoned, or a picture of another clip or file
        self._show_still(frame)
        if self._source_block:
            # the picture is honest and stays up; what it can be used *for* is a
            # separate question, and here the answer is not the picture's fault
            self.statusBar().showMessage(
                f"Source step: {self._source_block} The picture is shown, but a cut "
                "cannot be taken from it."
            )
            return
        self.statusBar().showMessage(
            f"Source frame at {frame.decoded_source_pts}s asset-local: picture and "
            "reported time decoded together."
        )

    def _on_source_step_failed(self, generation: int, problem) -> None:
        if not self._accept_source_delivery(generation, None):
            return  # this failure belongs to a step nobody is waiting for any more
        message = self._describe_step_problem(problem)
        # the requested target is spent: the accumulation starts again from the
        # picture that is actually on screen, which did not move
        self._void_source_step()
        self._source_block = message
        # one call carries both halves of the refusal: the caption and the fact that
        # no cut may be taken from a picture that is no longer the one being sought
        self.output_viewer.source_step_failed(message)
        self.statusBar().showMessage(f"Source step: {message}")

    def _mark_source_edge(self, which: str) -> None:
        """Move a clip edge onto the source frame actually being shown.

        Refused while a step is in flight or has failed, and refused for a picture
        whose source position was not measured: a cut must land at the frame on
        screen, and setting one from a time that is not the one being looked at —
        or not known at all — would edit somewhere the user is not.

        **Out is exclusive.** The clip's source interval is half-open,
        ``[source_in, source_out)``, so marking out at the visible frame's ``p``
        makes ``source_out == p`` and leaves that picture *outside* the clip. That
        is stated where it is pressed and confirmed afterwards, because the only
        other choices are off by one frame: to include this picture, step to the
        next source frame and mark out there, or type the stream's own recorded end
        in the inspector. Nothing here invents a bound beyond what the stream is
        known to hold: :class:`TrimClipCommand` refuses a target outside it.

        The edit goes through the window's one document transaction, so it is one
        undoable action, judged by the same dirty mark, and cannot touch any other
        clip.
        """
        block = self._source_mark_block()
        if block is not None:
            self.statusBar().showMessage(block)
            return
        frame = self._source_shown
        assert frame is not None and frame.clip_id is not None
        at = frame.decoded_source_pts
        edge = TrimEdge.LEFT if which == "in" else TrimEdge.RIGHT
        if not self._apply(TrimClipCommand(frame.clip_id, edge, at)):
            return  # the command said why (bounds, fade, empty clip) in the status bar
        if which == "in":
            detail = (
                f"Clip '{frame.clip_id}' in point set to {at}s asset-local: this "
                "picture is the clip's first frame."
            )
        else:
            detail = (
                f"Clip '{frame.clip_id}' out point set to {at}s asset-local, which "
                f"**excludes** the picture on screen at {at}s: it is not in the clip. "
                "Step to the next source frame and mark out there to include it, or "
                "type the stream's recorded end in the inspector."
            )
        self.statusBar().showMessage(detail)

    def _step_output_frames(self, delta_frames: Fraction) -> None:
        rate = self.session.project.output.frame_rate
        self.timeline.set_playhead(
            self.timeline.playhead + delta_frames / rate, from_user=True
        )

    # ------------------------------------------------------------ preview playback
    def _play_preview(self) -> None:
        if self._preview is None or self._preview[4] is None:
            self.statusBar().showMessage("No current preview file to play.")
            return
        _key, start, end, _scale, path, _gen = self._preview
        self._stop_preview_playback()
        # start where the user is looking: the preview file begins at its range
        # start, so the playhead has to be mapped into it
        offset = playback_offset(start, self.timeline.playhead, end)
        if offset is None:
            self.statusBar().showMessage(
                f"Playhead is outside the previewed range "
                f"({format_time(start)}-{format_time(end)}): playing from its start."
            )
        self._pending_seek = offset if offset is not None else ZERO
        self.preview_player.setSource(QUrl.fromLocalFile(str(path)))
        self.output_viewer.set_playing(True)
        self.preview_player.play()

    def _on_preview_media_status(self, status) -> None:
        """Apply the requested start position once the file is actually loaded."""
        if status == QMediaPlayer.MediaStatus.LoadedMedia and self._pending_seek is not None:
            self.preview_player.setPosition(int(float(self._pending_seek) * 1000))
            self._pending_seek = None

    def _seek_preview(self, output_time: Fraction) -> None:
        """While playing, a playhead move seeks the preview instead of decoding a still."""
        if self._preview is None or self._preview[4] is None:
            return
        _key, start, end, _scale, _path, _gen = self._preview
        offset = playback_offset(start, output_time, end)
        if offset is None:
            self.statusBar().showMessage(
                f"The preview covers {format_time(start)}-{format_time(end)}: render a "
                "range around this time to see it move."
            )
            return
        self.preview_player.setPosition(int(float(offset) * 1000))

    def _stop_preview_playback(self) -> None:
        self._pending_seek = None
        self.preview_player.stop()
        self.output_viewer.set_playing(False)

    def _on_preview_playback_error(self, *_args) -> None:
        self.output_viewer.set_playing(False)
        message = (
            f"The playback backend cannot play the generated preview "
            f"({self.preview_player.errorString()}). The file is still on disk and can "
            "be opened in another player; the still frame above is unaffected."
        )
        self.output_viewer.preview_failed(message)
        self.statusBar().showMessage(message)

    def _on_preview_playback_state(self, state) -> None:
        self.output_viewer.set_playing(state == QMediaPlayer.PlayingState)

    def closeEvent(self, event) -> None:
        """Close this window — but only once every owner it owns has stopped (TASK_22b).

        The prompt, the unsaved-work snapshot and the shutdown's **first** pass happen on
        the first request only. A repeated request (close, then quit; a driver closing a
        window whose close was refused) asks again whether the teardown may go ahead and
        does nothing else: no second prompt, no second snapshot, no second stop.

        A window whose owners have not all joined is **not** destroyed. Its threads, its
        players and its owned cache files still belong to it, and a ``QThread`` destroyed
        while it runs aborts the process, so this close is refused here and granted later
        by the window's own retry timer — see :meth:`_begin_window_shutdown`. Nothing in
        this path pumps the event loop, and no wait here is longer than one owner's own
        bounded join.
        """
        if self._closing:
            if self._begin_window_shutdown():
                super().closeEvent(event)
            else:
                log.info("close refused: still winding down %s", self._shutdown_outstanding)
                event.ignore()
            return
        if not self._confirm_quit():
            event.ignore()
            return
        if self.render_controller.running:
            answer = QMessageBox.question(
                self,
                "Export in progress",
                "An export is still running. Cancel it and quit?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            # The export itself is stopped below along with every other owner, through
            # its own cancellation token: no cancel-and-pump-wait in the close path.
        if self.session.is_dirty:
            # last safety net: a window closed with unsaved work leaves a snapshot
            self._take_recovery_snapshot(reason="closed with unsaved work")
        self._close_requested = True
        if self._begin_window_shutdown():
            self._close_requested = False
            super().closeEvent(event)
        else:
            log.info("close deferred: still winding down %s", self._shutdown_outstanding)
            event.ignore()

    def _shutdown_owners(self) -> list[tuple[str, object]]:
        """Every background owner this window must stop, join and be released after.

        Read on the close path, so it names the objects this window currently owns rather
        than a snapshot taken when it was built. Each one answers the TASK_22 pair —
        ``request_stop()`` (idempotent, nonblocking, one-way) and ``join(timeout_ms)``
        (implies that stop, plain wait, ``True`` only when it owns no thread and no child
        any more) — which is why the window needs no waiting loop of its own and no
        ``wait_finished()`` event pumping.
        """
        return [
            ("imports", self.bin_controller.importer),
            ("export", self.render_controller),
            ("composition preview", self.preview_controller),
            ("composition still", self.still_controller),
            ("source step", self.source_step_controller),
            ("relink", self.relink_controller),
            ("stream preview", self.source_viewer.stream_preview_controller),
            ("decorations", self.decorations),
        ]

    def _begin_window_shutdown(self) -> bool:
        """Stop everything this window owns; ``True`` when it is now safe to tear down.

        The order is the contract:

        1. once only — timers stopped, this window's request identities and the session
           epoch invalidated so nothing any owner answers afterwards can reach a viewer,
           a document or a status line, and the work in flight withdrawn through its own
           token;
        2. once only — **every** owner is asked to stop before a single one is waited on,
           so a worker that cannot be interrupted until its child answers is already on
           its way out while the window looks at the others;
        3. then the joins, each bounded by ``SHUTDOWN_JOIN_MS``;
        4. only when every one has answered ``True`` — the players are released, and then
           the files this window owns.

        Anything that has not joined leaves this method ``False`` and re-arms the retry
        timer, which calls it again. The window is destroyed by whoever asked, after it
        returns ``True``; nothing here pumps events and nothing here is destroyed.
        """
        if self._media_released:
            return True  # already released: a second pass touches nothing that is gone
        if not self._closing:
            self._closing = True
            self.recovery_timer.stop()  # no snapshot for a window that is going away
            self._invalidate_shutdown_requests()
            for _name, owner in self._shutdown_owners():
                owner.request_stop()  # every owner first: not one join before this ends
        outstanding: list[str] = []
        for name, owner in self._shutdown_owners():
            if not owner.join(self.SHUTDOWN_JOIN_MS):
                outstanding.append(name)
        self._shutdown_outstanding = outstanding
        if outstanding:
            if not self._shutdown_retry_timer.isActive():
                self._shutdown_retry_timer.start(self.SHUTDOWN_RETRY_MS)
            return False
        self._release_owned_media_and_cache()
        self._media_released = True
        return True

    def _invalidate_shutdown_requests(self) -> None:
        """Withdraw, once, everything this window is still waiting for or asking for.

        The import jobs are closed first and by epoch (TASK_15): once this window is
        going away, no probe may publish an asset into a document any more, so the
        session epoch advances, their placeholders are released and their probes are
        cancelled. A relink probe is invalidated the same way (TASK_18b): its token is
        set, and no success, failure or cancellation from it may change or prompt in
        whatever exists after this window. The composition still, the source step and the
        composition preview are withdrawn the same way (TASK_20b, TASK_20d, TASK_21), and
        so is the stream extraction this viewer asked for (TASK_19).

        This happens **before** any owner is stopped or waited on, because an answer that
        was already on its way must be stale the moment it arrives: the stop is what ends
        the worker, and this is what makes its late answer belong to nobody.
        """
        self._void_still_request()
        self._void_source_step()
        self._void_preview_request()
        self.bin_controller.close_session()
        self._invalidate_relink_request()
        self._stop_preview_playback()  # playback stops; the player is released after joins
        self.source_viewer.stop()  # drops the viewer's preview request and cancels its token

    def _retry_window_shutdown(self) -> None:
        """The timer's second look at owners that had not stopped (TASK_22b)."""
        if not self._begin_window_shutdown():
            log.info("still winding down: %s", self._shutdown_outstanding)
            return  # the pass re-armed the timer
        if self._close_requested:
            # the close that was refused is granted now that nothing this window owned
            # is still running; it runs the ordinary close path, which accepts it
            self._close_requested = False
            self.close()

    def _release_owned_media_and_cache(self) -> None:
        """Release the players first, then the files this window owns (TASK_22b).

        Players before files because a backend that still holds a file is not done with
        it: the source viewer's stream preview file, and the ``ve_preview_*`` directory
        that extraction made for it, are the viewer's to release only once nothing is
        playing them — and only once the extraction that wrote them has joined, which is
        what the caller has just established. The prepared-audio store closes in the same
        place for the same reason (TASK_28b3): a preview worker that has not joined may
        still be reading one of its entries or filling one of its partials, and closing
        before that would cut its own files short. ``VIDEO_EDITOR_KEEP_PREVIEWS`` spares
        the rendered preview files a person may still want; it says nothing about prepared
        audio, which is machine intermediate and gains nothing by outliving the window.
        What is released is only ever output this application made for this window: this
        cache's own files, this store's own entries and partials, and that one request's
        own preview. Imported media is never in their number.
        """
        self._release_media_playback()
        self.source_viewer.release_current_preview()
        if os.environ.get("VIDEO_EDITOR_KEEP_PREVIEWS") != "1":
            self.preview_cache.close()  # only files this cache created
        self.preview_cache.prune_orphans()
        self._prepared_audio.close()  # only entries and partials this store issued
        if self._quit_app_when_released:
            # ``run_app`` is keeping the event loop alive for exactly this moment, so
            # that the window is destroyed while Qt is still in charge of the order
            self._quit_app_when_released = False
            app = QCoreApplication.instance()
            if app is not None:
                app.quit()

    def _shutdown_preview(self) -> bool:
        """Run this window's shutdown path; ``True`` when everything it owned is released.

        Kept as the name every driver, the test-session fixture and a quitting
        ``run_app`` call, because it is the window's shutdown entry point whichever of
        them reaches it. It is idempotent — a window can legitimately be closed twice
        (close, then quit), and the harness may reach a window that already closed
        itself — and the second pass does nothing rather than touch objects the first
        pass released.

        The answer is the point for a driver: ``True`` means no owner of this window is
        still running and its players and owned files are released, so the window may now
        be deleted. ``False`` means one is still winding down and the window's retry timer
        is completing the release on the event loop; deleting the window now would destroy
        Qt objects while their worker still runs.
        """
        return self._begin_window_shutdown()

    def _release_media_playback(self) -> None:
        """Let the multimedia backends release their files while the window lives.

        A `QMediaPlayer` that still holds a source keeps its backend alive and
        keeps the file open. Releasing it when the window closes is what closing
        means; leaving it for interpreter shutdown also means it dies after Qt has
        begun tearing itself down, which is how a quit can end in an abort. The
        players themselves are left alone — other parts of the window (and tests
        that substitute a fake) still hold them.
        """
        for player in (self.preview_player, self.source_viewer.player):
            player.stop()
            if hasattr(player, "setSource"):
                player.setSource(QUrl())


_ROLE_STREAM_INDEX = Qt.UserRole + 2  # kept for compatibility with media_bin roles


def run_app(argv: list[str] | None = None) -> int:
    """Start the Qt application and return the process exit code."""
    import sys

    from PySide6.QtWidgets import QApplication

    def _hook(kind, value, tb):
        log.critical("Unhandled error", exc_info=(kind, value, tb))

    sys.excepthook = _hook

    app = QApplication.instance() or QApplication(sys.argv[:1] + (argv or []))
    MainWindow.quit_confirm_required = True  # a real session prompts before losing work
    window = MainWindow(offer_recovery=True)  # the only place recovery is offered
    window.show()
    code = app.exec()
    # Quitting ends here, not during interpreter shutdown. Left alone, the window
    # (its render/preview/still/decoration threads and its media players) would be
    # destroyed while Qt is already tearing itself down, and the process aborts
    # after the session ended: an editor that crashes on quitting has lost work the
    # user believes is saved.
    window._quit_app_when_released = True
    if not window._shutdown_preview():
        # An owner is still winding down past its bounded join. The window's retry timer
        # completes the release and ends this loop (``_release_owned_media_and_cache``),
        # because deleting the window now would destroy Qt objects while their worker
        # still runs. Bounded by a watchdog so a wedged child cannot wedge the quit.
        QTimer.singleShot(MainWindow.SHUTDOWN_WATCHDOG_MS, app.quit)
        app.exec()
    if window._media_released:
        window.deleteLater()
        for _ in range(5):
            app.processEvents()
        # Leaving the event loop may have already happened, so ``processEvents`` is
        # not sufficient to deliver a deferred delete. Force it here, while the
        # application object still owns the GUI-thread teardown order.
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)
        for _ in range(5):
            app.processEvents()
    return code
