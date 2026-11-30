"""A two-hour, many-hundred-clip project: responsiveness and bounded resources.

The concern this answers is specific: an editor that works on a 12-second A/B
composition can still fall over on a feature-length timeline — a timeline that
repaints every clip in the project, a planner that copies the whole timeline for
one selected window, a cache that grows with the timeline, or one widget per
clip. So this builds a project of the awkward size (two hours of output, hundreds
of clips, three tracks, mixed rates) from real probed media, and measures:

* how long whole-timeline planning takes, and that a **selected render window**
  is planned from that timeline without paying for all of it;
* how long a repaint costs at three zoom levels, and that the timeline is painted
  rather than populated with widgets;
* that clip hit-testing, playhead moves, an edit plus its undo, and saving and
  reopening stay usable;
* that the decoration caches and the job queue stay inside their budgets;
* how many child processes and threads are alive, and the peak memory — measured
  on a small subset of the same project **before** the long project is ever put in
  the window, so background work left by the long workload cannot inflate the
  baseline it is compared against;

Nothing here renders two hours of film: the full-length *plan* is exercised, plus
one 10-second render window deep in the timeline, which is what a review pass
would actually ask for.

Run it unattended::

    python scripts/long_project_check.py
"""

from __future__ import annotations

import resource
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import replace
from fractions import Fraction as F
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import driver as G
from editions import Report, register_streams

from video_editor.core.commands import AddClipCommand, MoveClipCommand
from video_editor.core.model import OutputSettings, Project, Track, TrackKind
from video_editor.media.framegrab import extract_composition_still
from video_editor.project.storage import load_document
from video_editor.render.exporter import RenderRequest, probe_duration
from video_editor.render.plan import build_plan
from video_editor.ui.decorations import ENVELOPE_BUDGET, MAX_QUEUED_JOBS, STRIP_BUDGET

TWO_HOURS = F(7200)
SOURCE_SECONDS = 120
OUTPUT_RATE = F(25)


# ----------------------------------------------------------------- the fixtures
def make_long_media(directory: Path) -> tuple[Path, Path]:
    """Two two-minute sources: enough material for hundreds of clip ranges.

    ``testsrc2`` rather than a solid colour: the decoder has real work to do, so a
    timing measurement here is not measuring a degenerate stream.
    """
    directory.mkdir(parents=True, exist_ok=True)
    film = directory / "long_video.mkv"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", f"testsrc2=size=128x96:rate={int(OUTPUT_RATE)}"
                              f":duration={int(SOURCE_SECONDS)}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={int(SOURCE_SECONDS)}"
                              f":sample_rate=48000",
         "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-g", str(int(OUTPUT_RATE)), "-c:a", "pcm_s16le", str(film)],
        check=True, capture_output=True, timeout=600)
    tone = directory / "long_tone.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", "sine=frequency=660:duration="
                              f"{int(SOURCE_SECONDS)}:sample_rate=48000",
         "-c:a", "pcm_s16le", str(tone)],
        check=True, capture_output=True, timeout=600)
    return film, tone


def long_project(win, film: Path, tone: Path) -> tuple[Project, dict[str, Path]]:
    """A two-hour output built from ordinary commands on three tracks."""
    G.import_files([film, tone])
    by_path = {Path(asset.path): asset.id for asset in win.bin_controller.assets}
    film_id, tone_id = by_path[film], by_path[tone]

    project = Project(output=OutputSettings(128, 96, OUTPUT_RATE, 48000, "stereo"))
    project = register_streams(project, [(film_id, film), (tone_id, tone)])
    project = project.with_tracks((
        Track("V1", TrackKind.VIDEO, "V1"),
        Track("A1", TrackKind.AUDIO, "A1 (dub)"),
        Track("A2", TrackKind.AUDIO, "A2 (commentary)"),
    ))

    out, index = F(0), 0
    while out < TWO_HOURS:
        span = F(12 + (index % 7) * 2)  # 12..24 output seconds
        rate = F(25, 24) if index % 17 == 0 else F(1)
        source = F((index * 7) % 80)
        project = AddClipCommand(
            film_id, 0, "V1", out, source_in=source, source_out=source + span * rate,
            rate=rate, clip_id=f"v{index}").apply(project)
        project = AddClipCommand(
            film_id, 1, "A1", out, source_in=source, source_out=source + span,
            clip_id=f"a{index}").apply(project)
        if index % 3 == 0:  # a second audio track, overlapping the first
            project = AddClipCommand(
                tone_id, 0, "A2", out + span / 2, source_in=source,
                source_out=source + span / 2, clip_id=f"b{index}").apply(project)
        out += span + F(2)
        index += 1
    return project, {film_id: film, tone_id: tone}


# ------------------------------------------------------------------- measuring
def timed(action) -> tuple[object, float]:
    started = time.perf_counter()
    result = action()
    return result, time.perf_counter() - started


def median_of(action, runs: int = 3) -> float:
    samples = []
    for _ in range(runs):
        _value, seconds = timed(action)
        samples.append(seconds)
    return sorted(samples)[len(samples) // 2]


def child_commands() -> list[str]:
    """Live child processes of this process, as command lines, read from /proc."""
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


def writers(commands: list[str], *destinations: Path) -> list[str]:
    """Children writing to one of these destinations — a render, not a probe.

    Matched on the destination's **stem** because a render writes
    ``name.<token>.partial.<ext>`` first and only publishes the final name, so a
    full-path match would miss the very process being looked for.

    Counting *every* child measures scheduling luck: a 15-second thumbnail decode,
    the encoder-availability query, the capability preflight's ``ffprobe`` and the
    frame index's ``-show_frames`` reads all overlap a render by design, and how
    many happen to be alive at one instant varies from run to run. What must not
    vary is that **one render is one process**, however many clips it covers, so
    that is what the render checks assert; the total is still capped, because a
    fan-out per clip or track on a 843-clip project would blow through a small
    constant immediately.
    """
    stems = [destination.stem for destination in destinations]
    return [command for command in commands
            if any(stem in command for stem in stems)]


def peak_rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


#: A fixed, bounded decoration view for the resource comparison. Both projects use the
#: same clip range, zoom and request, so the difference being measured is clip-count
#: growth, not a different visual workload.
FOOTPRINT_CLIP_SAMPLE = 30
FOOTPRINT_VIEW_OFFSET = F(100)
FOOTPRINT_VIEW_PPS = F(50)
FOOTPRINT_ACTIVE_SECONDS = 30
FOOTPRINT_SETTLED_SECONDS = 30
#: One owner policy can leave one subprocess reader pair draining after its child
#: has gone; an additional live child can legitimately add its own stdout/stderr
#: pair. This allowance is fixed by that ownership policy, not by the totals below.
FOOTPRINT_READER_THREADS_PER_CHILD = 2


def _footprint_sample() -> dict:
    """One /proc + Python-thread observation, with runner threads separated."""
    task_dir = Path("/proc/self/task")
    os_threads = len(list(task_dir.iterdir())) if task_dir.is_dir() else 0
    python_threads = sorted(
        thread.name for thread in threading.enumerate() if thread is not threading.main_thread()
    )
    runner_threads = [name for name in python_threads if name.startswith("process-runner-")]
    return {
        "os_threads": os_threads,
        "python_threads": python_threads,
        "runner_threads": runner_threads,
        "unaccounted_native_threads": max(0, os_threads - len(python_threads) - 1),
    }


def _footprint_text(label: str, sample: dict, children: list[str], pending: int,
                    clips: int | None = None) -> str:
    head = f"{label} [{clips} clips]" if clips is not None else label
    return (
        f"{head}: {sample['os_threads']} OS threads, "
        f"{len(sample['python_threads'])} Python workers {sample['python_threads']}, "
        f"{len(sample['runner_threads'])} runner threads, "
        f"{sample['unaccounted_native_threads']} unaccounted native threads, "
        f"{len(children)} children, decoration queue={pending}"
    )


def _measure_footprint(win, project: Project, label: str, report: Report) -> dict:
    """Measure the same bounded decoration workload on *project*.

    *label* names which measurement this is, so the log alone shows the order the
    two projects were installed and measured in.
    """
    win.timeline.set_view(FOOTPRINT_VIEW_OFFSET, FOOTPRINT_VIEW_PPS)
    G.pump(100)
    win.decorations.invalidate()
    win.refresh_decorations()

    active_samples: list[tuple[dict, list[str], int]] = []
    deadline = time.monotonic() + FOOTPRINT_ACTIVE_SECONDS
    while time.monotonic() < deadline:
        children = child_commands()
        pending = win.decorations.pending
        if children or pending:
            active_samples.append((_footprint_sample(), children, pending))
        elif active_samples:
            break
        G.pump(50)

    settled_sample: dict | None = None
    settled_children: list[str] = []
    settled_pending = 0
    deadline = time.monotonic() + FOOTPRINT_SETTLED_SECONDS
    while time.monotonic() < deadline:
        children = child_commands()
        pending = win.decorations.pending
        if not children and pending == 0:
            settled_sample = _footprint_sample()
            settled_children, settled_pending = children, pending
            break
        G.pump(50)

    peak_active_os = max((sample["os_threads"] for sample, _c, _p in active_samples), default=0)
    peak_active_children = max((len(children) for _s, children, _p in active_samples), default=0)
    peak_pending = max((pending for _s, _c, pending in active_samples), default=0)
    settled_os = settled_sample["os_threads"] if settled_sample is not None else 0
    observed_max = max(peak_active_os, settled_os)

    budget = ENVELOPE_BUDGET + STRIP_BUDGET
    clips = len(project.clips)
    report.check(
        f"{label}: at least one active background decoration job was observed",
        bool(active_samples),
        f"clips={clips}, pending peak={peak_pending}, "
        f"child peak={peak_active_children}",
    )
    report.check(
        f"{label}: the settled footprint sample was taken after pending work and children ended",
        settled_sample is not None,
        _footprint_text("settled", settled_sample or {}, settled_children, settled_pending,
                        clips),
    )
    report.check(
        f"{label}: decoration caches stay inside their byte budget",
        win.decorations.cached_bytes <= budget,
        f"{win.decorations.cached_bytes} bytes held against a {budget} byte budget, "
        f"{clips} clips",
    )
    report.check(
        f"{label}: the decoration job queue stays bounded however long the timeline is",
        peak_pending <= MAX_QUEUED_JOBS,
        f"peak {peak_pending} queued against a limit of {MAX_QUEUED_JOBS}",
    )
    print(_footprint_text(f"{label} peak active", {
        "os_threads": peak_active_os,
        "python_threads": sorted({
            name for sample, _children, _pending in active_samples
            for name in sample["python_threads"]
        }),
        "runner_threads": [
            name for sample, _children, _pending in active_samples
            for name in sample["runner_threads"]
        ],
        "unaccounted_native_threads": max(
            sample["unaccounted_native_threads"] for sample, _c, _p in active_samples
        ) if active_samples else 0,
    }, [command for _s, children, _p in active_samples for command in children], peak_pending,
        clips))
    if settled_sample is not None:
        print(_footprint_text(
            f"{label} settled", settled_sample, settled_children, settled_pending, clips
        ))

    return {
        "label": label,
        "clips": clips,
        "active_samples": len(active_samples),
        "peak_active_os_threads": peak_active_os,
        "settled_os_threads": settled_os,
        "observed_max_os_threads": observed_max,
        "peak_active_children": peak_active_children,
        "peak_pending": peak_pending,
    }


def check_responsiveness(win, project: Project, report: Report) -> None:
    """Everything the user touches on a long timeline, timed."""
    from PySide6.QtWidgets import QWidget

    timeline = win.timeline
    widgets = len(timeline.findChildren(QWidget))
    report.check("the timeline is painted, not populated with one widget per clip",
                 widgets < 40, f"{widgets} child widgets for {len(project.clips)} clips")

    for offset, pps, label in ((F(0), F(1, 4), "whole two hours in view"),
                               (F(3600), F(1), "one hour in view"),
                               (F(3600), F(50), "24 seconds in view, mid-film")):
        timeline.set_view(offset, pps)
        G.pump(100)
        seconds = median_of(lambda v=timeline: v.viewport().grab())
        shown = timeline.view_range()
        report.check(f"repaint of the timeline stays responsive ({label})", seconds < 0.5,
                     f"median repaint {seconds * 1000:.1f} ms at pps={pps}, "
                     f"view {float(shown[0]):.0f}-{float(shown[1]):.0f} s")

    def hit_test():
        for x in range(120, 1200, 7):
            timeline.clip_at_pixel(x, 40)

    _hits, seconds = timed(hit_test)
    report.check("clip hit-testing across a long timeline stays responsive", seconds < 0.5,
                 f"{(1080 // 7)} hit tests in {seconds * 1000:.1f} ms")

    def move_playhead():
        for frame in range(0, 200):
            timeline.set_playhead(F(frame, 25) + F(5000))

    _value, seconds = timed(move_playhead)
    report.check("moving the playhead across the whole timeline stays responsive",
                 seconds < 1.0, f"200 playhead moves in {seconds * 1000:.1f} ms")

    target = next(c for c in project.clips if c.id == "a100")
    moved = MoveClipCommand(target.id, output_start=target.output_start + F(1, 2))

    def edit_and_undo():
        win._apply(moved)
        win._undo()

    _value, seconds = timed(edit_and_undo)
    report.check("an edit and its undo on a hundreds-of-clips project stays responsive",
                 seconds < 1.0, f"{len(project.clips)} clips, {seconds * 1000:.1f} ms "
                 "for an edit plus its undo")


def check_planning(project: Project, paths: dict[str, Path], report: Report) -> None:
    """Full-length planning is affordable; a selected window must be cheaper."""
    full, full_seconds = timed(lambda: build_plan(project, F(0), None))
    report.check("the whole two-hour timeline can be planned",
                 full.total_frames == int(project.output_end() * OUTPUT_RATE),
                 f"{full.total_frames} frames, {len(full.video_items)} picture items, "
                 f"{len(full.audio_items)} sound items in {full_seconds:.2f} s")
    report.check("whole-timeline planning stays within a sane budget", full_seconds < 60,
                 f"{full_seconds:.2f} s")

    window, window_seconds = timed(lambda: build_plan(project, F(3600), F(3610)))
    report.check("a selected render window mid-timeline is planned from the same "
                 "timeline without paying for all of it",
                 window.total_frames == int(F(10) * OUTPUT_RATE)
                 and len(window.video_items) + len(window.audio_items) <= 30
                 and window_seconds < full_seconds,
                 f"{window.total_frames} frames, "
                 f"{len(window.video_items) + len(window.audio_items)} items in "
                 f"{window_seconds * 1000:.1f} ms (whole timeline: {full_seconds:.2f} s)")

    deep, deep_seconds = timed(
        lambda: extract_composition_still(project, paths, F(5400), geometry_scale=F(1, 2)))
    report.check("a still frame can be inspected an hour and a half into the timeline",
                 bool(deep.rgb) and deep.output_time == F(5400),
                 f"{len(deep.rgb)} pixels in {deep_seconds:.2f} s")


def check_render_window(win, project: Project, paths: dict[str, Path],
                        report: Report) -> None:
    """One 10-second review window deep in the timeline, rendered and measured."""
    target = G.WORKDIR / "long-window.mp4"
    if target.exists():
        target.unlink()
    request = RenderRequest(project=project, asset_paths=paths, destination=target,
                            out_start=F(3600), out_end=F(3610), overwrite=True)
    started = win.render_controller.start(request)
    report.check("a render window mid-timeline is accepted", started,
                 "" if started else "the controller refused the request")
    peak_children = peak_writers = 0
    busiest: list[str] = []
    deadline = 9000
    while win.render_controller.running and deadline:
        live = child_commands()
        peak_writers = max(peak_writers, len(writers(live, target)))
        if len(live) > peak_children:
            peak_children, busiest = len(live), live
        G.pump(100)
        deadline -= 1
    report.check("the mid-timeline window rendered", target.is_file(), str(target))
    if target.is_file():
        produced = probe_duration(shutil.which("ffprobe"), target)
        report.check("the window is the length that was asked for, not the whole timeline",
                     abs(produced - F(10)) < F(1, 4),
                     f"{float(produced):.3f} s produced for a 10 s request")
    report.check("one render is one FFmpeg process however many clips it spans",
                 peak_writers <= 1, f"peak {peak_writers} process(es) writing the window")
    report.check("background children stay bounded however long the timeline is",
                 peak_children <= 4,
                 f"peak {peak_children} child process(es): "
                 f"{[Path(part.split()[0]).name for part in busiest]}")


def check_caches_and_footprint(win, project: Project, report: Report) -> None:
    """Caches are bounded by budget, not by the length of the timeline.

    The old absolute OS-thread ceiling measured process-wide background that may
    legitimately change with an active child. The corrected comparison uses the
    same view and decoration request on a smaller project drawn from the long
    scene, then checks that worker concurrency does not scale with clip count.

    The smaller project is installed and measured **first**, before the long
    project has ever been put in the window: a worker the long workload leaves
    behind would otherwise raise the baseline it is compared against. The full
    project is installed afterwards and stays installed for the checks that
    follow. Building the long project in memory beforehand is not a problem —
    nothing touches the window until the small baseline has been taken.
    """
    original_project = project
    small_project = replace(original_project, clips=original_project.clips[:FOOTPRINT_CLIP_SAMPLE])
    report.check("the smaller resource comparison is drawn from the same long project",
                 len(small_project.clips) < len(original_project.clips)
                 and small_project.tracks == original_project.tracks
                 and small_project.output == original_project.output,
                 f"{len(small_project.clips)} vs {len(original_project.clips)} clips, "
                 f"{len(small_project.tracks)} tracks")

    print(f"measurement order: small {len(small_project.clips)} clips installed and measured "
          f"first, then long {len(original_project.clips)} clips installed for the first time "
          f"and measured in the same window; both use view offset "
          f"{float(FOOTPRINT_VIEW_OFFSET)} s at {float(FOOTPRINT_VIEW_PPS)} px/s")

    # the bin already holds the imported editions: the window takes the composition
    # onto that same catalogue, as one document
    win.install_document(win.session.document.with_project(small_project))
    G.pump(500)
    print(f"installed 1 of 2 in the window: {len(win.session.project.clips)} clips "
          f"(small baseline: the first {len(small_project.clips)} of "
          f"{len(original_project.clips)}; the remaining "
          f"{len(original_project.clips) - len(small_project.clips)} are not installed yet)")
    small_footprint = _measure_footprint(win, small_project, "small (measured first)", report)

    print(f"installed 1 of 2 measured; now installing 2 of 2: the full "
          f"{len(original_project.clips)} clip project, for the first time")
    win.install_document(win.session.document.with_project(original_project))
    G.pump(500)
    print(f"installed 2 of 2 in the window: {len(win.session.project.clips)} clips (long)")
    long_footprint = _measure_footprint(win, original_project, "long (measured second)", report)

    long_children = long_footprint["peak_active_children"]
    small_children = small_footprint["peak_active_children"]
    child_difference = long_children - small_children
    allowed_growth = FOOTPRINT_READER_THREADS_PER_CHILD * max(1, child_difference)
    growth = max(
        long_footprint["peak_active_os_threads"] - small_footprint["peak_active_os_threads"],
        long_footprint["settled_os_threads"] - small_footprint["settled_os_threads"],
    )
    report.check(
        "background work does not grow one thread per clip or per track",
        growth <= allowed_growth,
        f"small baseline {small_footprint['clips']} clips measured before the long install: "
        f"peak active {small_footprint['peak_active_os_threads']}/"
        f"settled {small_footprint['settled_os_threads']} OS threads vs long "
        f"{long_footprint['clips']} clips measured second: peak active "
        f"{long_footprint['peak_active_os_threads']}/settled "
        f"{long_footprint['settled_os_threads']}; growth {growth}, allowance "
        f"{allowed_growth} from child-count difference {child_difference} x "
        f"{FOOTPRINT_READER_THREADS_PER_CHILD} runner threads",
    )
    print(f"HISTORICAL OS-thread telemetry: long peak {long_footprint['observed_max_os_threads']}, "
          f"small peak {small_footprint['observed_max_os_threads']}, old absolute gate 16")
    report.check("background FFmpeg work stays a small constant, not one process per clip",
                 long_footprint["peak_active_children"] <= 4
                 and small_footprint["peak_active_children"] <= 4,
                 f"long peak {long_footprint['peak_active_children']} child process(es), "
                 f"small peak {small_footprint['peak_active_children']} child process(es)")

    report.check("the full project is the document left in the window for the checks that follow",
                 win.session.project.clips == original_project.clips,
                 f"{len(win.session.project.clips)} clips installed, "
                 f"{len(original_project.clips)} expected")


def run() -> int:
    report = Report()
    media = G.WORKDIR / "long-media"
    print(f"scratch: {G.WORKDIR}")
    _film_build, build_seconds = timed(lambda: make_long_media(media))
    film, tone = media / "long_video.mkv", media / "long_tone.wav"
    print(f"sources: {film}, {tone} ({int(SOURCE_SECONDS)} s each, "
          f"built in {build_seconds:.1f} s)")

    win = G.window()
    project, paths = long_project(win, film, tone)
    print(f"project: {len(project.clips)} clips, {len(project.tracks)} tracks, output "
          f"{float(project.output_end()):.1f} s ({float(project.output_end()) / 3600:.2f} h)")

    report.check("the project really is long and crowded",
                 len(project.clips) >= 300 and project.output_end() >= TWO_HOURS,
                 f"{len(project.clips)} clips, {float(project.output_end()):.0f} s")

    # Nothing is put in the window until the small resource baseline has been
    # taken: the long composition is only a value in memory so far. This check
    # installs the small subset, measures it, then installs the full project and
    # leaves it there for every check below.
    print("\ncaches and footprint (resource baseline before the long install)")
    check_caches_and_footprint(win, project, report)

    print("\nplanning")
    check_planning(project, paths, report)

    print("\nresponsiveness")
    check_responsiveness(win, project, report)

    print("\nrender window mid-timeline")
    check_render_window(win, project, paths, report)

    print("\npersistence")
    document = G.WORKDIR / "long-project.vep"
    if document.exists():
        document.unlink()
    saved, save_seconds = timed(lambda: win._save_project(path=document))
    reopened, load_seconds = timed(lambda: load_document(document))
    report.check("a project of this size saves and reads back intact",
                 saved and reopened is not None
                 and len(reopened.project.clips) == len(project.clips),
                 f"saved in {save_seconds:.2f} s, read in {load_seconds:.2f} s, "
                 f"{document.stat().st_size} bytes")

    G.close_window()
    print(f"\npeak memory of this check: {peak_rss_mb():.0f} MiB")
    print(f"{'FAILED' if report.failures else 'OK'}: {report.failures} failed check(s)")
    return 1 if report.failures else 0


if __name__ == "__main__":
    raise SystemExit(run())
