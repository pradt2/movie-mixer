"""Shared pytest fixtures.

Qt tests run offscreen by default so the suite works headless. Set
``VIDEO_EDITOR_TEST_XCB=1`` to force the xcb platform for manual GUI runs.
"""

from __future__ import annotations

import gc
import os

import pytest

if os.environ.get("VIDEO_EDITOR_TEST_XCB") == "1":
    os.environ["QT_QPA_PLATFORM"] = "xcb"
elif "QT_QPA_PLATFORM" not in os.environ:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"


@pytest.fixture(autouse=True)
def _no_modal_by_default(qapp_instance, monkeypatch):
    """Keep unit tests unattended: modals must be provoked deliberately.

    A test that wants the real prompt (unsaved-work quit, relink refusal,
    overwrite confirmation) sets ``quit_confirm_required``/``ask`` for itself.
    Without this, a window closed after an edit would open a modal that nobody
    answers, and the suite would block instead of reporting.
    """
    from video_editor.ui.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "quit_confirm_required", False, raising=False)


@pytest.fixture(scope="session")
def qapp_instance():
    """One QApplication for the session (Qt requires this ordering)."""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def _destroy_released_windows(
    qapp, widgets: list[object] | None = None
) -> list[tuple[object, tuple[str, ...], str | None]]:
    """No window, and so no background thread, may outlive the test session.

    A test that forgets to close its window leaves behind the preview/still/render
    threads and the decoration worker it owns. When the C++ ``QApplication`` dies
    first, those objects are torn down in the wrong order and the process aborts
    with "pure virtual method called" or a segfault — *after* pytest has already
    printed "N passed", so a suite that is green still looks broken (and is: work
    can be cut off mid-write). Closing each window runs its real shutdown path,
    which is what the application does too.

    Closing is not enough on its own. A closed window is still alive: parentage,
    signal connections and lambdas leave reference cycles, so the wrapper (and its
    C++ object) normally dies only during interpreter shutdown — after PySide has
    begun its own ``destroyQCoreApplication()`` teardown. With more than one window
    in a session that ordering crashes the process (measured:
    ``tests/test_viewer.py`` alone aborted on 8 runs out of 8, with "N passed"
    printed first, while every individual test in it was clean on its own).
    Collecting here destroys the windows while ``QApplication`` is still alive and
    in control, which is also the order a real quit produces.

    The shutdown answer is part of the contract, not decoration. ``False`` means an
    owner of that window is still winding down, so its retry timer is the only thing
    releasing its Qt objects: closing or deleting that window here would destroy them
    while its worker still runs, and counting it as released would hide exactly the
    mistake the TASK_22 owner pair exists to prevent. Such a window is left open and
    named in the error this fixture then raises. Other windows are still shut down
    first, so one bad window cannot abandon the rest into Qt's exit teardown.

    A release that raises is the same kind of bad window, not a reason to stop: its
    cancel/wait or shutdown may fail part-way, and the windows after it would otherwise
    be left for Qt's exit teardown. It is kept and reported like a ``False``, with the
    exception named, and never retried or force-deleted.
    """
    import shiboken6
    from PySide6.QtCore import QCoreApplication, QEvent

    from video_editor.ui.decorations import shutdown_all

    targets = list(qapp.topLevelWidgets() if widgets is None else widgets)
    unreleased: list[tuple[object, tuple[str, ...], str | None]] = []
    for widget in targets:
        try:
            renderer = getattr(widget, "render_controller", None)
            if renderer is not None and getattr(renderer, "running", False):
                renderer.cancel()
                renderer.wait_finished(5_000)
            shutdown = getattr(widget, "_shutdown_preview", None)
            # stops workers, frees owned cache files
            released = True if not callable(shutdown) else shutdown()
        except Exception as exc:  # one broken window must not abandon the rest to teardown
            owners = tuple(getattr(widget, "_shutdown_outstanding", ()))
            unreleased.append((widget, owners, f"{type(exc).__name__}: {exc}"))
            continue  # not released: it must not be closed or deleted here
        if not released:  # an owner is still winding down
            owners = tuple(getattr(widget, "_shutdown_outstanding", ()))
            unreleased.append((widget, owners, None))
            continue  # not released: it must not be closed or deleted here
        if widget.isWindow():
            widget.close()
    shutdown_all()
    # `close()` only hides a window: the object, its threads and its media players
    # stay alive, and then die during Qt's own exit teardown in an order that
    # aborts the process. Scheduling the deletion and letting the event loop
    # perform it kills them here, while `QApplication` is still in charge.
    # `unreleased` holds the Python wrappers of the windows that were not released, so
    # the identity used here is still the one `topLevelWidgets()` answers with below.
    still_owned = {id(widget) for widget, _owners, _error in unreleased}
    scheduled = []
    for widget in targets:
        if id(widget) in still_owned or not shiboken6.isValid(widget):
            continue  # live-owned or already deleted objects are never scheduled again
        widget.deleteLater()
        scheduled.append(widget)
    for _ in range(5):
        qapp.processEvents()
    # ``processEvents()`` alone does not guarantee delivery of ``DeferredDelete``
    # outside a running event loop. Send that posted event to each receiver before
    # leaving, so the fixture can verify actual C++ destruction, not merely hidden.
    for widget in scheduled:
        if shiboken6.isValid(widget):
            QCoreApplication.sendPostedEvents(widget, QEvent.Type.DeferredDelete)
    for _ in range(5):
        qapp.processEvents()
    gc.collect()
    return unreleased


@pytest.fixture(scope="session", autouse=True)
def _no_window_outlives_the_session(qapp_instance):
    """Run the shared cleanup when the session ends; expose it for a regression."""

    def cleanup(widgets: list[object] | None = None):
        return _destroy_released_windows(qapp_instance, widgets)

    yield cleanup
    unreleased = cleanup()
    if unreleased:
        described = "; ".join(
            f"{type(widget).__name__} at 0x{id(widget):x} still winding down: "
            f"{list(outstanding) or ['no owner named']}"
            + (f", release raised {error}" if error else "")
            for widget, outstanding, error in unreleased
        )
        raise RuntimeError(f"window shutdown did not complete, so it was left live: {described}")


@pytest.fixture(scope="session")
def window_cleanup(_no_window_outlives_the_session):
    """The actual session cleanup path, callable against windows created by a test."""
    return _no_window_outlives_the_session
