#!/usr/bin/env python3
"""Does a real window still quit cleanly when it is opened and closed over and over?

The outstanding lifecycle finding in `docs/progress.md` is the one nothing has ever
proven: a GUI process that dies *after* its work is done — `QThread: Destroyed while
thread '…' is still running`, a segmentation fault or a bus error, while Qt objects are
destroyed during interpreter shutdown. "It has not been seen since" is not evidence,
because "nothing in this project repeatedly runs the shutdown paths to hunt for it".
This does exactly that, and does it in a **fresh process per iteration**, because a
clean exit can only be measured by a process that exits:

    python scripts/shutdown_check.py                    # 24 iterations, offscreen
    python scripts/shutdown_check.py --iterations 40     # more of the same
    QT_QPA_PLATFORM=xcb python scripts/shutdown_check.py --iterations 4   # real desktop

Every iteration runs the real `MainWindow` and its real owners — no substitute
controller, no fake worker: import two synthetic files through the real bin queue,
place picture and sound with Ctrl+G, move a clip and undo it, start one of the
window's background owners so that it holds work when the close is asked for, then
close the window through the real `close()` path (a close that is refused because an
owner has not joined is completed by the window's own retry timer, which is exactly
the path being measured). The nine scenarios cycle across the iterations:
`bare`, an active `import`, a composition `preview`, a `still`, a source `step`, an
`export`, a `relink`, a selected-stream `extract` and a decoration pass. The close
teardown alternates between deleting the window explicitly and leaving it for
interpreter shutdown, which is the configuration the original symptom came from.

What is decided for each process, with the numbers written out in the summary:

* the exit code, with a fatal signal named (SIGSEGV/SIGBUS/SIGABRT);
* no timeout — the worker holds its own Qt deadline and prints what was blocking, and
  the parent has a per-process timeout as the backstop;
* the owners' own answer that they hold nothing after the close (`join(0)` per owner),
  and the window's own record of what was still outstanding when the close was granted;
* no `ffmpeg`/`ffprobe` child left behind — counted inside the worker from `/proc`, and
  counted again by the parent after the worker is gone, so an orphan is visible too;
* no `QThread: Destroyed while thread` — caught by Qt's own message handler installed in
  the worker, not by hoping the log gets read.

No real film is used and nothing is written outside the scratch directory (override
with `VIDEO_EDITOR_CHECK_DIR`); imported fixtures are only ever read.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from fractions import Fraction as F
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SRC = ROOT / "src"

#: one iteration per scenario, cycling; each one has an owner of the window holding
#: accepted work at the moment the window is asked to close
SCENARIOS = ("bare", "import", "preview", "still", "step", "export", "relink",
             "extract", "decorations")

#: how the closed window is torn down, alternating across iterations. "exit" leaves
#: the Qt objects to interpreter shutdown, which is where the historical abort came from
TEARDOWNS = ("delete", "exit")

PICTURE = "shut_picture.mkv"
TONE = "shut_tone.wav"
SOURCE_SECONDS = 60  # long enough that a decode is still running when the close lands

#: the worker's own Qt deadline: it prints what was blocking and exits 3 rather than
#: sitting on a dialog nobody answers (the parent's timeout is only the backstop)
WORKER_DEADLINE = 90
PER_PROCESS_TIMEOUT = 150

#: text that means the process was aborted by something other than its own checks
CRASH_TEXT = ("QThread: Destroyed while thread", "Segmentation fault", "segmentation fault",
              "Bus error", "bus error", "SIGSEGV", "SIGBUS", "core dumped",
              "terminate called", "double free", "corrupted size vs", "pure virtual method")


# --------------------------------------------------------------- shared plumbing
def child_commands() -> list[str]:
    """Live child processes of *this* process, as command lines, read from /proc.

    The same scan `long_project.child_commands` uses: it is the child's own answer
    about what it still owns, taken before the process quits, when nobody is left to ask.
    """
    commands: list[str] = []
    base = Path("/proc/self/task")
    try:
        threads = list(base.iterdir())
    except (OSError, FileNotFoundError):  # pragma: no cover - non-Linux
        return commands
    for thread in threads:
        try:
            children = (thread / "children").read_text().split()
        except (OSError, FileNotFoundError):
            continue
        for pid in children:
            try:
                raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            except OSError:
                continue
            commands.append(raw.replace(b"\0", b" ").decode(errors="replace").strip())
    return commands


def stray_children(scratch: Path) -> list[str]:
    """Live processes naming this run's scratch: a worker's orphaned FFmpeg child.

    A worker that quits while one of its children is still running leaves that child to
    nobody, and it is invisible to the parent's `/proc/self/task` scan because it is no
    longer a child. Only a process whose command line names **this run's own** scratch
    directory counts, which cannot point at another program's FFmpeg work or at anyone's
    real media.
    """
    found: list[str] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:  # gone between the listing and the read
            continue
        command = raw.replace(b"\0", b" ").decode(errors="replace").strip()
        if str(scratch) in command:
            found.append(command[:160])
    return found


def media_tool_count() -> int:
    """How many ffmpeg/ffprobe processes are alive system-wide (informational)."""
    live = 0
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        command = raw.replace(b"\0", b" ").decode(errors="replace").strip()
        if command and Path(command.split()[0]).name in ("ffmpeg", "ffprobe"):
            live += 1
    return live


def describe_code(code: int) -> str:
    """Name an exit status, so a fatal signal cannot be read as an ordinary failure."""
    if code < 0:
        try:
            name = signal.Signals(-code).name
        except ValueError:  # unknown signal number
            name = f"signal {-code}"
        return f"killed by {name}"
    return f"exit {code}"


# ----------------------------------------------------------------- the fixtures
def build_fixtures(media: Path) -> None:
    """One synthetic file with distinguishable picture and sound, plus a tone.

    60 s at 640x360 with a keyframe every 10 s: a picture decode near the end has real
    work to do, so an owner asked to stop there is genuinely mid-child rather than
    already answered. Built once per run and only ever read by the workers.
    """
    media.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=25:duration={SOURCE_SECONDS}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={SOURCE_SECONDS}:sample_rate=48000",
         "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
         "-pix_fmt", "yuv420p", "-g", "250", "-c:a", "pcm_s16le", str(media / PICTURE)],
        check=True, capture_output=True, timeout=600)
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", "sine=frequency=660:duration=20:sample_rate=48000",
         "-c:a", "pcm_s16le", str(media / TONE)],
        check=True, capture_output=True, timeout=600)


# ----------------------------------------------------------------- the worker
def owners_live(win) -> dict[str, bool]:
    """Which of this window's owners hold work right now, in their own words.

    Every answer comes from the owner's own observation property, so the record says
    what the window really had in flight when the close was asked for, not what the
    scenario hoped to start.
    """
    return {
        "imports": win.bin_controller.importer.pending_count() > 0,
        "export": win.render_controller.running,
        "composition preview": win.preview_controller.running or win.preview_controller.pending,
        "composition still": win.still_controller.busy,
        "source step": win.source_step_controller.busy,
        "relink": win.relink_controller.running,
        "stream preview": win.source_viewer.stream_preview_controller.running,
        "decorations": win.decorations.pending > 0,
    }


def edit_project(win, G, media: Path) -> int:
    """Import both fixtures and place picture and sound the way a user does."""
    from video_editor.core.commands import MoveClipCommand

    G.import_files([media / PICTURE, media / TONE])
    G.select_streams(Path(PICTURE).stem, (0,))
    G.set_playhead(F(2))
    G.place_at_playhead()
    G.select_streams(Path(TONE).stem, (0,))
    G.set_playhead(F(0))
    G.place_at_playhead()
    clips = list(win.session.project.clips)
    if clips:  # an ordinary edit and its undo, through the window's own command path
        win._apply(MoveClipCommand(clips[0].id, output_start=clips[0].output_start + F(1, 2)))
        win._undo()
    return len(win.session.project.clips)


def start_owner(win, G, scenario: str, media: Path, run_dir: Path) -> tuple[bool, str]:
    """Give one owner accepted work; ``(accepted, what happened)``.

    "Accepted" is deterministic and is what the iteration claims: the owner took the
    job. Whether it is *still* running when the close lands is a separate measurement,
    recorded per iteration. ``None`` means this scenario starts no owner at all.
    """
    if scenario == "bare":
        return None, "no extra owner by design: the close follows only the edit"
    if scenario == "import":
        # six copies in this run's own directory: distinct paths, because the bin
        # refuses the same file twice, and a queue a close has to answer
        queue = run_dir / "queue"
        queue.mkdir(parents=True, exist_ok=True)
        paths = []
        for index in range(6):
            copy = queue / f"queued-{index}.wav"
            shutil.copyfile(media / TONE, copy)
            paths.append(copy)
        win.bin_controller.request_import(paths)
        return win.bin_controller.importer.pending_count() > 0, "six imports queued"
    if scenario == "preview":
        G.ensure_active()
        win.output_viewer.range_start.setText("0:00:20.000")
        win.output_viewer.range_end.setText("0:00:26.000")
        win.output_viewer.mark_range_edited()
        win.preview_action.trigger()
        return (win.preview_controller.running or win.preview_controller.pending,
                "composition preview of 20-26 s requested")
    if scenario == "still":
        win.timeline.set_playhead(F(57), from_user=True)
        return win.still_controller.busy, "composition still at 57 s requested"
    if scenario == "step":
        # a source step starts from the picture that is on screen, so that picture
        # has to have arrived first; then the step is what is in flight at the close
        win.timeline.set_playhead(F(50), from_user=True)
        limit = 100
        while limit and (win._source_shown is None or win.still_controller.busy):
            G.pump(100)
            limit -= 1
        block = win._source_position_block(win._source_shown)
        if block is not None:
            return False, f"no steppable picture: {block}"
        win._step_source_frame(4)  # the viewer's step button reaches this same slot
        return (win.source_step_controller.busy,
                f"source step of 4 frames requested; busy={win.source_step_controller.busy}")
    if scenario == "export":
        from video_editor.render.exporter import RenderRequest

        destination = run_dir / "output" / "shut-window.mp4"
        destination.parent.mkdir(parents=True, exist_ok=True)
        request = RenderRequest(project=win.session.project, asset_paths=win._asset_paths(),
                                destination=destination, out_start=F(20), out_end=F(26),
                                overwrite=True)
        return win.render_controller.start(request), f"export of 20-26 s to {destination}"
    if scenario == "relink":
        moved = run_dir / "relocated" / PICTURE
        moved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(media / PICTURE, moved)  # the fixture is copied, never moved
        asset = next(a for a in win.bin_controller.assets if Path(a.path).name == PICTURE)
        return win._relink_asset_to(asset, moved), f"relink of {PICTURE} to {moved}"
    if scenario == "extract":
        asset = next(a for a in win.bin_controller.assets if Path(a.path).name == PICTURE)
        stream = next(s for s in asset.metadata.streams if s.kind.value == "video")
        win.source_viewer.set_source(asset, stream)
        win.source_viewer.preview_button.click()  # the user's selected-stream preview
        return (win.source_viewer.stream_preview_controller.running,
                f"stream extraction of {asset.display_name()} stream {stream.stream_index}")
    if scenario == "decorations":
        from video_editor.ui.timeline import BASE_PPS

        win.timeline.set_view(F(0), BASE_PPS * 4)
        win.refresh_decorations()
        return win.decorations.pending > 0, f"{win.decorations.pending} decoration jobs queued"
    raise ValueError(f"unknown scenario {scenario!r}")  # pragma: no cover


def close_window(win, G, budget_s: float = 30.0) -> tuple[bool, list[str], bool]:
    """Close the window the way a user does; let the window finish its own teardown.

    `close()` is the real path: `closeEvent` asks every owner to stop, then joins each
    one. A close that is refused because an owner has not joined is granted later by
    **this window's own retry timer**, so the pump below only gives that timer a turn —
    the check never stops or joins an owner itself.
    """
    from video_editor.ui.main_window import MainWindow

    MainWindow.quit_confirm_required = False
    win.close()
    first_pass = win._media_released
    deadline = time.monotonic() + budget_s
    while time.monotonic() < deadline:
        if win._media_released and not win.isVisible():
            break
        G.pump(50)
    granted = win._media_released and not win.isVisible()
    return granted, list(win._shutdown_outstanding), first_pass


def run_worker(args: argparse.Namespace) -> int:
    """One open/edit/close cycle, then a report of what this process held at exit."""
    run_dir = Path(args.run_dir)
    media = Path(args.media)
    os.environ["VIDEO_EDITOR_CHECK_DIR"] = str(run_dir)
    # the window deletes files from its own preview/recovery directories: keep them
    # inside this run's scratch so a check can never touch anyone's real caches
    os.environ["VIDEO_EDITOR_PREVIEW_DIR"] = str(run_dir / "previews")
    os.environ["VIDEO_EDITOR_RECOVERY_DIR"] = str(run_dir / "recovery")
    os.environ["VIDEO_EDITOR_AUTOSAVE_SECONDS"] = "0"

    import shiboken6
    from PySide6.QtCore import QCoreApplication, QEvent, qInstallMessageHandler

    qt_messages: list[str] = []
    qthread_reports: list[str] = []

    def capture(msg_type, _context, text) -> None:
        """Qt's own warnings, collected as well as printed.

        `QThread: Destroyed while thread '…' is still running` is a `qWarning`, so
        catching it here is how a run proves it did not happen instead of assuming the
        log would be read.
        """
        line = f"qt[{msg_type}]: {text}"
        qt_messages.append(line)
        if "QThread: Destroyed while thread" in text or "still running" in text:
            qthread_reports.append(line)
        print(line, file=sys.stderr, flush=True)

    installed = qInstallMessageHandler(capture)
    sys.path.insert(0, str(HERE / "desktop_checks"))
    # imported after the environment above, because the driver reads its scratch
    # directory when the module is loaded
    import driver as G
    from editions import Report

    report = Report()
    started = time.monotonic()
    print(f"worker iteration={args.iteration} scenario={args.scenario} "
          f"teardown={args.teardown} scratch={run_dir}", flush=True)
    G.app()
    G.set_deadline(args.deadline)
    win = G.window()

    # A window closed over a running export asks the user first ("Cancel it and quit?"),
    # and a prompt nobody answers is a run that hangs, so the answer is given
    # programmatically exactly as the other unattended checks answer their dialogs.
    answerer = G.ModalAnswerer()
    answerer.project_dialogs["Export in progress"] = []
    answerer.project_answers["Export in progress"] = "Yes"
    answerer.start()

    clips = edit_project(win, G, media)
    report.check("the window holds an edited synthetic project", clips == 2,
                 f"{clips} clips, output ends at {float(win.session.project.output_end())} s, "
                 f"{len(win.session.project.tracks)} tracks")

    accepted, detail = start_owner(win, G, args.scenario, media, run_dir)
    if accepted is None:
        print(f"  note  [{args.scenario}] starts no owner by design", flush=True)
    else:
        report.check(f"the [{args.scenario}] owner accepted its work", accepted, detail)
    took_work = True if accepted is None else accepted
    G.pump(40)  # one short turn: enough for the work to reach its thread, not to finish
    live_at_close = {name: busy for name, busy in owners_live(win).items() if busy}
    granted, outstanding, first_pass = close_window(win, G)
    report.check("the window closed and released what it owned", granted,
                 f"outstanding={outstanding} first-pass={first_pass}")
    rejoined = {name: owner.join(0) for name, owner in win._shutdown_owners()}
    report.check("every owner says it holds no thread and no child now",
                 all(rejoined.values()), json.dumps(rejoined, sort_keys=True))
    children_after_close = child_commands()
    report.check("no FFmpeg child of this process outlived the close",
                 not children_after_close, str(children_after_close))
    report.check("Qt reported no destroyed running thread", not qthread_reports,
                 "; ".join(qthread_reports))
    answered = {title: len(seen) for title, seen in answerer.project_dialogs.items() if seen}
    report.check("no modal this check had not arranged for appeared",
                 not answerer.unexpected, str(answerer.unexpected))
    answerer.stop()

    window_destroyed: bool | None = None
    if args.teardown == "delete":
        released = win._shutdown_preview()
        report.check("delete teardown releases the window before deleting it", released,
                     f"outstanding={list(win._shutdown_outstanding)}")
        if released:
            win.deleteLater()
            G.pump(400)
            if shiboken6.isValid(win):
                QCoreApplication.sendPostedEvents(win, QEvent.Type.DeferredDelete)
            G.pump(400)
            window_destroyed = not shiboken6.isValid(win)
            report.check("delete mode actually destroyed the C++ window", window_destroyed,
                         f"shiboken6.isValid={shiboken6.isValid(win)}")
        else:
            window_destroyed = False
    else:
        # Historical exit mode: owners are stopped, but the stopped C++ window is
        # intentionally left for interpreter shutdown. This run cannot claim that it
        # was destroyed earlier, and the parent labels this outcome accordingly.
        print("exit teardown: window left for interpreter shutdown; actual deletion not checked",
              flush=True)
    # "exit": the window and its (stopped) owners are left as they are, so interpreter
    # shutdown destroys them - the configuration the original abort came from
    children_at_exit = child_commands()
    threads = sorted(t.name for t in threading.enumerate())
    print(f"threads at exit: {threads}", flush=True)
    print(f"Qt messages: {len(qt_messages)} of which running-thread destruction: "
          f"{len(qthread_reports)}", flush=True)
    payload = {
        "iteration": args.iteration,
        "scenario": args.scenario,
        "teardown": args.teardown,
        "window_destroyed": window_destroyed,
        "teardown_note": (
            "explicit DeferredDelete delivered and actual C++ destruction checked"
            if args.teardown == "delete"
            else "stopped owners retained for interpreter shutdown; no actual deletion claimed"
        ),
        "clips": clips,
        "accepted": took_work,
        "live_at_close": sorted(live_at_close),
        "close_granted": granted,
        "close_first_pass": first_pass,
        "owners_outstanding": outstanding,
        "owners_rejoined": rejoined,
        "children_after_close": len(children_after_close),
        "children_at_exit": len(children_at_exit),
        "python_threads_at_exit": threads,
        "answered_modals": answered,
        "unexpected_modals": list(answerer.unexpected),
        "qt_messages": len(qt_messages),
        "qt_qthread_reports": len(qthread_reports),
        "own_failures": report.failures,
        "elapsed_s": round(time.monotonic() - started, 2),
    }
    qInstallMessageHandler(installed)
    print("RESULT " + json.dumps(payload, sort_keys=True), flush=True)
    return 1 if report.failures else 0


# ----------------------------------------------------------------- the launcher
def parse_code_output(log_text: str) -> dict | None:
    """The worker's own `RESULT {json}` line, or None when it never reported."""
    result = None
    for line in log_text.splitlines():
        if line.startswith("RESULT "):
            try:
                result = json.loads(line[len("RESULT "):])
            except json.JSONDecodeError:  # keep looking: a torn line is not a report
                continue
    return result


def run_launcher(args: argparse.Namespace) -> int:
    from video_editor.diagnostics import check_media_tools

    scratch = Path(args.scratch)
    (scratch / "logs").mkdir(parents=True, exist_ok=True)
    # an offscreen window unless a desktop run was asked for, so this run cannot leave
    # a window on someone's screen by accident; the children inherit exactly this
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    status = check_media_tools()
    print(f"scratch: {scratch}", flush=True)
    print(f"python: {sys.version.split()[0]}  platform: "
          f"{os.environ.get('QT_QPA_PLATFORM') or 'desktop default'}", flush=True)
    print(f"media tools: {status.diagnostic()}", flush=True)
    if not status.available:
        print("this check needs working ffmpeg and ffprobe", flush=True)
        return 2
    if args.iterations < 20:
        print(f"note: --iterations {args.iterations} is below the 20 the acceptance asks for",
              flush=True)

    media = scratch / "media"
    if not (media / PICTURE).is_file():
        built = time.monotonic()
        build_fixtures(media)
        print(f"fixtures: {PICTURE} ({SOURCE_SECONDS} s), {TONE} "
              f"(built in {time.monotonic() - built:.1f} s)", flush=True)
    else:
        print(f"fixtures: reused {media}", flush=True)

    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(SRC)] + ([env["PYTHONPATH"]] if env.get(
        "PYTHONPATH") else []))

    rows: list[dict] = []
    for index in range(args.iterations):
        scenario = SCENARIOS[index % len(SCENARIOS)]
        teardown = TEARDOWNS[index % len(TEARDOWNS)]
        run_dir = scratch / f"run-{index:02d}"
        run_dir.mkdir(parents=True, exist_ok=True)
        command = [sys.executable, str(HERE / "shutdown_check.py"), "--worker",
                   "--iteration", str(index), "--scenario", scenario, "--teardown", teardown,
                   "--run-dir", str(run_dir), "--media", str(media),
                   "--deadline", str(int(args.deadline))]
        log_path = scratch / "logs" / f"run-{index:02d}-{scenario}-{teardown}.log"
        started = time.monotonic()
        timed_out = False
        with log_path.open("wb") as handle:
            try:
                finished = subprocess.run(command, cwd=str(ROOT), env=env, stdout=handle,
                                          stderr=subprocess.STDOUT, timeout=args.timeout)
                code = finished.returncode
            except subprocess.TimeoutExpired as expired:
                # subprocess.run has already killed it; the log still holds what it said
                code = expired.returncode if expired.returncode is not None else -9
                timed_out = True
        elapsed = time.monotonic() - started
        log_text = log_path.read_text(errors="replace")
        result = parse_code_output(log_text)
        crashes = [pattern for pattern in CRASH_TEXT if pattern in log_text]
        strays = stray_children(scratch)
        stalled = [line for line in log_text.splitlines() if line.startswith("TIMEOUT after")]
        problems: list[str] = []
        if timed_out:
            problems.append(f"timeout after {args.timeout} s")
        if stalled:
            problems.append(f"the worker's own deadline expired: {stalled[0][:120]}")
        if code != 0:
            problems.append(describe_code(code))
        if result is None:
            problems.append("no RESULT line: the worker never reported")
        else:
            if not result["close_granted"]:
                problems.append(f"close not granted, outstanding={result['owners_outstanding']}")
            if not result["accepted"]:
                problems.append("the scenario's owner refused its work")
            unjoined = sorted(name for name, done in result["owners_rejoined"].items()
                              if not done)
            if unjoined:
                problems.append(f"owners still holding work: {unjoined}")
            if result["teardown"] == "delete" and result.get("window_destroyed") is False:
                problems.append("delete teardown did not destroy the C++ window")
            if result["children_after_close"] or result["children_at_exit"]:
                problems.append(f"children at exit: {result['children_after_close']}/"
                                f"{result['children_at_exit']}")
            if result["qt_qthread_reports"]:
                problems.append(f"{result['qt_qthread_reports']} running-thread destruction "
                                "reports")
            if result["own_failures"]:
                problems.append(f"{result['own_failures']} of its own checks failed")
            if result["unexpected_modals"]:
                problems.append(f"unexpected modal: {result['unexpected_modals']}")
        if crashes:
            problems.append(f"crash text in log: {crashes}")
        if strays:
            problems.append(f"{len(strays)} orphan process(es) naming this scratch: {strays[:2]}")
        rows.append({
            "iteration": index, "scenario": scenario, "teardown": teardown,
            "code": code, "timed_out": timed_out, "elapsed_s": round(elapsed, 2),
            "log": str(log_path), "result": result, "crash_text": crashes,
            "orphans": len(strays), "problems": problems,
        })
        live = sorted((result or {}).get("live_at_close", []))
        print(f"run-{index:02d} [{scenario}/{teardown}] {describe_code(code)} in "
              f"{elapsed:.1f} s; live at close: {live or 'none'}; problems: "
              f"{problems or 'none'}", flush=True)

    summary = {
        "iterations": args.iterations,
        "scenarios": list(SCENARIOS),
        "teardowns": list(TEARDOWNS),
        "platform": os.environ.get("QT_QPA_PLATFORM") or "desktop default",
        "python": sys.version.split()[0],
        "per_process_timeout_s": args.timeout,
        "worker_deadline_s": args.deadline,
        "exit_codes": [row["code"] for row in rows],
        "elapsed_s": [row["elapsed_s"] for row in rows],
        "scenarios_by_iteration": [row["scenario"] for row in rows],
        "teardown_by_iteration": [row["teardown"] for row in rows],
        "live_at_close_by_iteration": [sorted((row["result"] or {}).get("live_at_close", []))
                                       for row in rows],
        "close_first_pass_by_iteration": [
            (row["result"] or {}).get("close_first_pass") for row in rows],
        "window_destroyed_by_iteration": [
            (row["result"] or {}).get("window_destroyed") for row in rows],
        "teardown_note_by_iteration": [
            (row["result"] or {}).get("teardown_note") for row in rows],
        "timeouts": sum(1 for row in rows if row["timed_out"]),
        "nonzero_exits": sum(1 for row in rows if row["code"] != 0),
        "signals": [row["code"] for row in rows if row["code"] < 0],
        "crash_text_hits": sum(1 for row in rows if row["crash_text"]),
        "orphans": sum(row["orphans"] for row in rows),
        "qthread_reports": sum((row["result"] or {}).get("qt_qthread_reports", 0)
                               for row in rows),
        "children_at_exit": sum((row["result"] or {}).get("children_at_exit", 0)
                                for row in rows),
        "ffmpeg_processes_alive_now": media_tool_count(),
        "failed_iterations": [row["iteration"] for row in rows if row["problems"]],
        "scratch": str(scratch),
    }
    (scratch / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True))
    print("\nSUMMARY " + json.dumps(summary, sort_keys=True), flush=True)
    return 1 if summary["failed_iterations"] else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--iterations", type=int, default=24,
                        help="independent processes to run (default 24, cycling the scenarios)")
    parser.add_argument("--timeout", type=float, default=PER_PROCESS_TIMEOUT,
                        help="parent's per-process timeout in seconds")
    parser.add_argument("--deadline", type=float, default=WORKER_DEADLINE,
                        help="the worker's own Qt deadline in seconds")
    parser.add_argument("--scratch", default=os.environ.get(
        "VIDEO_EDITOR_CHECK_DIR", Path(tempfile.gettempdir()) / "video_editor_desktop_check"),
        help="scratch area for fixtures, per-run directories and logs")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--iteration", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--scenario", choices=SCENARIOS, default="bare", help=argparse.SUPPRESS)
    parser.add_argument("--teardown", choices=TEARDOWNS, default="delete",
                        help=argparse.SUPPRESS)
    parser.add_argument("--run-dir", help=argparse.SUPPRESS)
    parser.add_argument("--media", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        if not args.run_dir or not args.media:
            print("--worker needs --run-dir and --media", file=sys.stderr)
            return 2
        return run_worker(args)
    args.scratch = str(Path(args.scratch) / "shutdown_run")
    sys.path.insert(0, str(SRC))
    return run_launcher(args)


if __name__ == "__main__":
    raise SystemExit(main())
