"""GUI smoke tests, run with the offscreen Qt platform (see conftest)."""

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QApplication

from video_editor.app import MainWindow
from video_editor.diagnostics import MediaToolStatus, ToolStatus


def test_released_windows_are_destroyed_before_qapp(qapp_instance: QApplication, window_cleanup):
    """A successful shutdown is not enough: the C++ window object must actually go."""
    import shiboken6

    first = MainWindow()
    second = MainWindow()
    first.show()
    second.show()
    qapp_instance.processEvents()

    failures = window_cleanup([first, second])

    assert failures == []
    assert not shiboken6.isValid(first), "the released window survived the cleanup"
    assert not shiboken6.isValid(second), "the second released window survived the cleanup"


@pytest.mark.parametrize("raises", [False, True], ids=["returned_false", "raised"])
def test_one_failed_release_is_reported_without_destroying_another_window(
    qapp_instance: QApplication, monkeypatch, window_cleanup, raises: bool
):
    """A window with live work is kept; its failure cannot cancel another window's cleanup."""
    import shiboken6

    failed = MainWindow()
    released = MainWindow()
    failed.show()
    released.show()
    qapp_instance.processEvents()
    failed._shutdown_outstanding = ("injected owner",)
    if raises:
        # an owner that has not joined is still outstanding when the release raises,
        # so the failure must name both that owner and the exception
        def raising_shutdown() -> bool:
            raise RuntimeError("injected release failure")

        monkeypatch.setattr(failed, "_shutdown_preview", raising_shutdown, raising=False)
    else:
        monkeypatch.setattr(failed, "_shutdown_preview", lambda: False, raising=False)

    try:
        failures = window_cleanup([failed, released])

        assert len(failures) == 1, failures
        reported, owners, error = failures[0]
        assert reported is failed
        assert owners == ("injected owner",)
        if raises:
            assert error == "RuntimeError: injected release failure"
        else:
            assert error is None
        assert shiboken6.isValid(failed), "the unreleased window was destroyed"
        assert not shiboken6.isValid(released), "one failed release cancelled another cleanup"
    finally:
        monkeypatch.undo()
        del failed._shutdown_outstanding
        assert failed._shutdown_preview() is True, "the injected failure could not be released"
        assert window_cleanup([failed]) == []
        assert not shiboken6.isValid(failed), "the test did not clean up its own window"


def test_run_app_destroys_its_window_before_qapp_exits(
    qapp_instance: QApplication, monkeypatch, tmp_path
):
    """A normal application quit must release the real window, not leave it alive."""
    import shiboken6
    from PySide6.QtCore import QTimer

    from video_editor.ui.main_window import run_app

    monkeypatch.setenv("VIDEO_EDITOR_PREVIEW_DIR", str(tmp_path / "previews"))
    monkeypatch.setenv("VIDEO_EDITOR_RECOVERY_DIR", str(tmp_path / "recovery"))
    monkeypatch.setenv("VIDEO_EDITOR_AUTOSAVE_SECONDS", "0")
    created: list[MainWindow] = []
    show = MainWindow.show

    def show_and_close(self):
        created.append(self)
        QTimer.singleShot(10, self.close)
        return show(self)

    monkeypatch.setattr(MainWindow, "show", show_and_close, raising=False)

    assert run_app([]) == 0
    assert len(created) == 1, "run_app did not construct its application window"
    assert not shiboken6.isValid(created[0]), (
        "run_app returned while its MainWindow was still alive"
    )


def test_main_window_launches(qapp_instance: QApplication):
    window = MainWindow()
    window.show()
    assert "Video Editor" in window.windowTitle()
    menu_item_texts: list[str] = []
    for menu_action in window.menuBar().actions():
        menu = menu_action.menu()
        if menu is not None:
            menu_item_texts.extend(a.text() for a in menu.actions())
    assert any("Quit" in text for text in menu_item_texts)
    assert window.statusBar().currentMessage()
    window.close()


def test_missing_ffmpeg_reports_diagnostic_without_crash(qapp_instance: QApplication):
    missing = MediaToolStatus(
        ffmpeg=ToolStatus("ffmpeg", None, None, "ffmpeg not found on PATH"),
        ffprobe=ToolStatus("ffprobe", None, None, "ffprobe not found on PATH"),
    )
    window = MainWindow(media_status=missing)
    window.show()
    message = window.statusBar().currentMessage()
    assert "not found" in message
    assert "install ffmpeg" in message
    window.close()


def test_doctor_reports_environment(capsys):
    from video_editor.cli import _doctor

    code = _doctor()
    out = capsys.readouterr().out
    assert "python:" in out
    assert "ffprobe:" in out
    assert code in (0, 1)
