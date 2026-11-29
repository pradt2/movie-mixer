"""The source-step mailbox: one active step and one latest accumulated request (TASK_20c).

``SourceStepWorker`` shares two pieces of state between threads: the pending step, which
the window thread publishes (a clip, the picture it stepped from and a **signed frame
count** accumulated from the presses the user has made since that picture), and the
cancellation token of the step the worker thread is running.  Both sides act in more than
one step — a take *reads* the slot and then *clears* it and only afterwards claims the
token its step will be cancellable by, a publish *supersedes* the running step and then
*stores* the new request — so with nothing between them the two can interleave, and the
interleave is the defect: a request published inside a take is erased by that take's
clear, and the step the take launches owns the worker with a token nobody holds, so
nothing can stop its index read or its decode.  The request the user is actually waiting
for is gone and the obsolete step is the only thing left running.

Why the checks are shaped like this.

* **The take is paused, not raced.**  Nothing lies between the take's read of the slot and
  its write of ``None``, so the slot is held in a descriptor (:class:`_TakePausable`) that
  meets the test thread the moment a worker thread clears a slot that still holds a
  request, and releases it only once the replacement has been offered.  That makes
  "published during the take" a fact rather than a coin toss, exactly as in
  ``tests/test_still_mailbox.py``; the two files stay separate because the two workers
  stay separate.  Nothing sleeps and nothing polls: every wait here is on an event or a
  queue with a bound.
* **The step reports on itself.**  The fake picture decode hands over the cancellation
  token it was given, records which clip and which target PTS it was asked for, and stops
  at a gate the test opens, so "which request stepped", "was it stopped" and "did it
  monopolise the worker" are read from the step rather than inferred.
* **Which picture is meant is not faked.**  Only the picture decode is stood in for.  The
  neighbour each request names comes from a real :class:`~video_editor.media.frameindex.FrameIndex`
  reading a real fixture, and every expected PTS is measured independently by
  ``picture_facts`` (``ffprobe`` frame records cross-checked against a rawvideo decode).
  So "the burst landed on the frame sequential stepping reaches" is a statement about
  decoded presentation timestamps of an irregular-rate file, not about a stand-in's
  arithmetic.  The fixtures are warmed with one delivered step before a barrier, because
  otherwise whether the superseded step dies in its index read or in its decode would be a
  race about probe timing rather than a fact about the mailbox.
"""

from __future__ import annotations

import queue
import threading
import time
from fractions import Fraction as F
from pathlib import Path
from types import SimpleNamespace

import pytest

from media_fixtures import (
    HAS_FFMPEG,
    make_colour_steps,
    make_identity_video,
    make_vfr,
    picture_facts,
    source_from_probe,
)
from video_editor.core.commands import AddClipCommand, RegisterSourceCommand
from video_editor.core.model import OutputSettings, Project, Track, TrackKind
from video_editor.media.framegrab import StillCancelled
from video_editor.ui import render_worker
from video_editor.ui.render_worker import SourceStepController, SourceStepWorker

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="requires ffmpeg fixtures")

#: bound on a rendezvous that must always happen (a failure to meet is reported, never
#: waited out silently)
MEET_TIMEOUT = 30.0
#: how long a superseded step's token may take to be set: an in-process token set is
#: microseconds of work, so this is generous by orders of magnitude
CANCEL_BOUND_SECONDS = 2.0
#: how long one fake step may sit at the gate before giving up (the test opens it)
GATE_TIMEOUT = 30.0

#: pressed forward three times and back once, in the order the window accumulates them:
#: each press counts from the picture last **shown**, so the intent is two frames on
PRESSES = (+1, +2, +3, +2)


class _BlockedStepDecode:
    """Stand-in for ``extract_source_still`` that reports what it was asked to decode.

    Every call announces itself on ``entered`` with the ``(clip, target PTS)`` it was
    asked for, hands its cancellation token over in ``tokens``, notes which file the clip
    addresses, and sits at ``gate`` until the test opens it — so a step is demonstrably
    *running* at the moment the test acts.  On release it behaves like the real tool: a
    token that has been set stops it with :class:`StillCancelled` instead of handing over
    a picture, and the target it was asked for is echoed back as the decoded picture's own
    timestamp, which is what the real decoder reports for a request naming a real frame.
    """

    def __init__(self) -> None:
        self.entered: queue.Queue = queue.Queue()
        self.settled: queue.Queue = queue.Queue()
        self.gate = threading.Event()
        self.tokens: list[threading.Event | None] = []
        self.started: list[tuple[str, F]] = []
        self.cancelled: list[tuple[str, F]] = []
        self.completed: list[tuple[str, F]] = []
        #: which file each call addressed, keyed by the request it was asked for
        self.files: dict[tuple[str, F], Path] = {}

    def __call__(self, project, asset_paths: dict, clip_id: str, source_pts, output_time,
                 asset_identities: dict | None = None, cancel: threading.Event | None = None):
        asked = (clip_id, source_pts)
        clip = next((c for c in project.clips if c.id == clip_id), None)
        assert clip is not None, f"the step named a clip this project has not got: {clip_id}"
        self.files[asked] = asset_paths[clip.asset_id]
        self.tokens.append(cancel)
        self.started.append(asked)
        self.entered.put(asked)
        self.gate.wait(GATE_TIMEOUT)
        if cancel is not None and cancel.is_set():
            self.cancelled.append(asked)
            self.settled.put(("cancelled", asked))
            raise StillCancelled(f"the step to {clip_id} at {source_pts} was superseded")
        self.completed.append(asked)
        self.settled.put(("completed", asked))
        return SimpleNamespace(
            clip_id=clip_id, asset_id=clip.asset_id, stream_index=clip.stream_index,
            source_pts=source_pts, decoded_source_pts=source_pts,
            output_time=output_time, source_only=True,
        )


class _TakePausable:
    """A ``SourceStepWorker._pending`` slot a test can stop in the middle of a take.

    Armed once, it stops the **worker** thread the first time that thread writes the clear
    (``None``) over a request that is still in the slot — the second half of "read the
    slot, then clear it" — and holds it there until the test releases it.  A request made
    while it is held lands inside the take of an unsynchronised mailbox; a mailbox that
    guards the slot cannot be entered at all until that take is over, which is what the
    fix is.  Publishing (a tuple) and shutting down (from the test thread) are never
    paused.
    """

    def __init__(self) -> None:
        self.taking = threading.Event()
        self.release = threading.Event()
        self._armed = False

    def arm(self) -> None:
        self._armed = True

    def __get__(self, obj, owner=None):
        if obj is None:
            return self
        return obj.__dict__.get("_pending")

    def __set__(self, obj, value) -> None:
        if (
            self._armed
            and value is None
            and threading.current_thread() is not threading.main_thread()
            and obj.__dict__.get("_pending") is not None
        ):
            self._armed = False
            self.taking.set()
            self.release.wait(MEET_TIMEOUT)
        obj.__dict__["_pending"] = value


def _stepping_project(media: dict[str, Path]) -> tuple[Project, dict[str, Path], dict[str, str]]:
    """One track and one clip per asset, each covering its whole probed stream.

    A step is addressed through a clip — its asset and its container stream index — so the
    composition only has to be legal: peers, one track each, no overlaps, streams
    addressed from their own probe rather than by hand.
    """
    project = Project(output=OutputSettings(64, 48, F(25), 48_000, "stereo"))
    tracks: list[Track] = []
    for asset_id in media:
        project = RegisterSourceCommand(
            source_from_probe(media[asset_id], 0, asset_id)
        ).apply(project)
        tracks.append(Track(id=f"v_{asset_id}", kind=TrackKind.VIDEO, name=f"V {asset_id}"))
    project = project.with_tracks(tuple(tracks))
    clips: dict[str, str] = {}
    for track in tracks:
        asset_id = track.id.removeprefix("v_")
        end = project.source(asset_id, 0).end
        clips[asset_id] = f"c_{asset_id}"
        project = AddClipCommand(
            asset_id=asset_id, stream_index=0, track_id=track.id, output_start=F(0),
            source_in=F(0), source_out=end, clip_id=clips[asset_id],
        ).apply(project)
    return project, media, clips


def _record(worker) -> queue.Queue:
    """Everything the worker emits, in order (direct connection, same process)."""
    delivered: queue.Queue = queue.Queue()
    worker.finished.connect(lambda generation, frame: delivered.put(("finished", generation)))
    worker.failed.connect(lambda generation, problem: delivered.put(("failed", generation)))
    return delivered


def _next(items: queue.Queue, timeout: float = MEET_TIMEOUT):
    """The next item, or None if it never arrives (so the assertion can say why)."""
    try:
        return items.get(timeout=timeout)
    except queue.Empty:
        return None


def _drain(items: queue.Queue) -> list:
    """Whatever has already arrived, so a later wait is about what happens next."""
    got: list = []
    while True:
        try:
            got.append(items.get_nowait())
        except queue.Empty:
            return got


def _delivered(events: queue.Queue, expect: int = 1, timeout: float = MEET_TIMEOUT) -> list:
    """The worker's emissions: waits for ``expect`` of them, then takes whatever else came."""
    got: list = []
    deadline = time.monotonic() + timeout
    while len(got) < expect:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            got.append(events.get(timeout=remaining))
        except queue.Empty:
            break
    while True:
        try:
            got.append(events.get_nowait())
        except queue.Empty:
            return got


def _indexes_of(worker) -> list:
    """The bounded per-file frame-index caches this worker is holding."""
    return list(worker._indexes.values())


def test_a_step_offered_during_a_take_survives_it_and_cancels_the_superseded_step(
    qapp_instance, monkeypatch, tmp_path
):
    """Stepping again *while the worker is taking the old step* must still land.

    The window publishes a new accumulated step while the worker's take has read the old
    request and not yet cleared the slot.  Three things have to be true afterwards, and
    none of them is true of a mailbox with no lock: the newest intent is still queued (an
    unsynchronised take clears it away), the step that take launched is cancelled — and
    cancelled through the same token that guards its bounded index read, not only its
    picture decode (an unsynchronised publish found no token to set, so the obsolete step
    read and decoded to completion and handed a picture nobody is waiting for) — and the
    newest intent is the one that then steps, to the picture its frame count names.
    """
    decode = _BlockedStepDecode()
    monkeypatch.setattr(render_worker, "extract_source_still", decode)
    slot = _TakePausable()
    monkeypatch.setattr(SourceStepWorker, "_pending", slot, raising=False)

    source = make_identity_video(tmp_path, count=150)
    facts = picture_facts(source)
    project, paths, clips = _stepping_project({"va": source})
    clip = clips["va"]
    shown = facts.pictures[40]
    assert (
        shown == F(8, 5) and facts.pictures[41] == F(41, 25) and facts.pictures[43] == F(43, 25)
    ), "measured neighbours of this fixture, so the targets below are arithmetic"

    controller = SourceStepController()
    worker = controller._worker
    events = _record(worker)
    try:
        # one delivered step first: this stream is now read, so what stops the superseded
        # step below is the mailbox, and not the timing of a cold probe
        decode.gate.set()
        controller.request(project, paths, clip, shown, +1, F(0))
        assert controller.wait_idle(60_000), "the warm-up step never delivered"
        assert decode.completed == [(clip, F(41, 25))], decode.completed

        decode.gate.clear()
        _drain(decode.entered)
        _drain(decode.settled)
        _drain(events)

        slot.arm()
        stale = controller.request(project, paths, clip, shown, +1, F(0))
        assert slot.taking.wait(MEET_TIMEOUT), "the take never reached the clearing of the slot"

        offered = threading.Event()
        reached = threading.Event()

        def accumulate() -> None:
            reached.set()
            controller.request(project, paths, clip, shown, +3, F(0))
            offered.set()

        offer = threading.Thread(target=accumulate, name="test-step-replacement", daemon=True)
        offer.start()
        assert reached.wait(MEET_TIMEOUT), "the accumulated step never reached the mailbox"
        # Unsynchronised, the publish is complete while the take is still paused, and the
        # take's clear then erases it.  Synchronised, this wait is *expected* to fail: the
        # publisher cannot enter the mailbox until that take is over.
        offered.wait(CANCEL_BOUND_SECONDS)
        slot.release.set()

        superseded = _next(decode.entered)
        assert superseded == (clip, F(41, 25)), (
            f"the take launched a step for {superseded}, not for the request it took"
        )
        token = decode.tokens[1]
        index = _indexes_of(worker)
        assert len(index) == 1 and index[0].cancel is token, (
            "the superseded step's bounded index read is not guarded by the token its "
            f"decode carries, so window work would run on: {index}"
        )
        cancelled = token.wait(CANCEL_BOUND_SECONDS)
        decode.gate.set()

        assert cancelled, (
            "the accumulated step published during the take set nothing: the obsolete step "
            f"read and decoded to completion and took the worker (steps: {decode.started})"
        )
        assert _next(decode.settled) == ("cancelled", superseded), (
            f"the superseded step did not stop: cancelled={decode.cancelled} "
            f"completed={decode.completed}"
        )
        newest = _next(decode.entered)
        assert newest == (clip, F(43, 25)), (
            f"the newest intent was never stepped: started={decode.started}, "
            f"pending={worker.pending}"
        )
        assert _next(decode.settled) == ("completed", newest)
        assert decode.started == [(clip, F(41, 25)), (clip, F(41, 25)), (clip, F(43, 25))], (
            f"the steps that ran: {decode.started}"
        )
        assert not worker.pending, "the mailbox kept a step after running it"
        reported = _delivered(events)
        assert reported == [("finished", stale + 1)], (
            f"the obsolete step and its replacement reported {reported}"
        )
    finally:
        decode.gate.set()
        controller.shutdown()


def test_rapid_forward_and_back_steps_land_on_the_frame_stepping_one_at_a_time_reaches(
    qapp_instance, monkeypatch, tmp_path
):
    """Four presses at once is the same move as four presses, and lands on a real frame.

    The same source, the same starting picture: three presses forward and one back is a
    move of two *source* frames.  Asked one at a time, each delivered before the next, it
    walks the stream's own presentation times; asked as a burst while one step is
    running, the accumulated intent has to survive and produce exactly the same picture,
    from one decode.  The fixture is variable-frame-rate on purpose: the expected target
    is a stamp of this file and not a point on any nominal grid, so a step that guessed
    the rate would land somewhere else and fail this check.
    """
    decode = _BlockedStepDecode()
    monkeypatch.setattr(render_worker, "extract_source_still", decode)

    source = make_vfr(tmp_path)
    facts = picture_facts(source)
    project, paths, clips = _stepping_project({"va": source})
    clip = clips["va"]
    shown = facts.pictures[220]
    assert shown == F(9667, 1000) and facts.pictures[222] == F(9833, 1000), (
        f"measured: this base sits in the fixture's slow section: {facts.pictures[218:224]}"
    )
    assert facts.pictures[221] - facts.pictures[220] == F(83, 1000), (
        "the spacing here is not 1/25, which is what makes the target non-guessable"
    )
    grid_guess = shown + 2 * F(1, 25)
    assert grid_guess not in set(facts.pictures), (
        f"a 25 fps grid assumption ({grid_guess}s) would have to be wrong"
    )

    controller = SourceStepController()
    worker = controller._worker
    events = _record(worker)
    try:
        # ---- the equivalent legal navigation: four presses, one at a time
        decode.gate.set()
        here = shown
        sequential: list[F] = []
        for direction in (+1, +1, +1, -1):
            controller.request(project, paths, clip, here, direction, F(0))
            assert controller.wait_idle(60_000), f"the step of {direction} never delivered"
            here = decode.completed[-1][1]
            sequential.append(here)
        assert sequential == [
            facts.pictures[221], facts.pictures[222], facts.pictures[223], facts.pictures[222],
        ], f"sequential stepping walked {sequential}"

        # ---- the same four presses as a burst, one step demonstrably already running
        _drain(decode.entered)
        _drain(decode.settled)
        _drain(events)
        running = (clip, facts.pictures[221])

        decode.gate.clear()
        newest = controller.request(project, paths, clip, shown, PRESSES[0], F(0))
        assert _next(decode.entered) == running, "the first press never reached a decode"
        running_at = len(decode.started) - 1
        completed_at = len(decode.completed)

        for steps in PRESSES[1:]:
            newest = controller.request(project, paths, clip, shown, steps, F(0))

        assert worker.pending, "the burst left nothing queued"
        assert len(decode.started) == running_at + 1, (
            f"{len(decode.started) - running_at} steps ran at once for the burst: "
            f"{decode.started[running_at:]}"
        )
        assert decode.tokens[running_at].wait(CANCEL_BOUND_SECONDS), (
            "the burst never told the running step to stop"
        )
        decode.gate.set()
        assert _next(decode.settled) == ("cancelled", running), (
            f"the running step finished instead of stopping: cancelled={decode.cancelled} "
            f"completed={decode.completed}"
        )
        landed_entry = _next(decode.entered)
        assert landed_entry == (clip, facts.pictures[222]), (
            f"the burst stepped {landed_entry}, not the accumulated two frames: "
            f"started={decode.started[running_at:]}"
        )
        assert _next(decode.settled) == ("completed", landed_entry)

        landed = landed_entry[1]
        assert landed == sequential[-1], (
            f"the burst landed on {landed}s, stepping one at a time reached {sequential[-1]}s"
        )
        assert landed == F(9833, 1000), (
            "that picture is one this stream really decodes at that position"
        )
        assert decode.completed[completed_at:] == [landed_entry], (
            f"the burst cost more than one decode: completed={decode.completed[completed_at:]}"
        )
        index = _indexes_of(worker)
        assert len(index) == 1 and index[0].probes == 1, (
            f"{index[0].probes} reads of this stream for a walk and a burst"
        )
        assert not worker.pending, "the mailbox kept a step after running it"
        reported = _delivered(events)
        assert reported == [("finished", newest)], (
            f"{len(PRESSES)} presses asked for, the worker reported {reported}"
        )
    finally:
        decode.gate.set()
        controller.shutdown()


def test_a_rapid_forward_and_back_sequence_decides_the_frame_even_inside_a_take(
    qapp_instance, monkeypatch, tmp_path
):
    """The last press of a rapid sequence is the move that lands, even inside a take.

    Three presses forward and one back, from one picture, add up to two frames — and when
    those presses arrive while the worker is taking the first of them, an unsynchronised
    mailbox answers a different question: the take's clear erases the accumulated intent,
    so the picture that arrives is the one-frame step the take had already launched.  That
    is the acceptance claim measured here rather than cancellation: the stream's own
    presentation times are the yardstick, and the frame the erased intent would have
    produced is a real frame of this fixture, so a wrong answer here is a wrong picture on
    the screen, not a missing log line.
    """
    decode = _BlockedStepDecode()
    monkeypatch.setattr(render_worker, "extract_source_still", decode)
    slot = _TakePausable()
    monkeypatch.setattr(SourceStepWorker, "_pending", slot, raising=False)

    source = make_vfr(tmp_path)
    facts = picture_facts(source)
    project, paths, clips = _stepping_project({"va": source})
    clip = clips["va"]
    shown = facts.pictures[220]
    one_frame = (clip, facts.pictures[221])
    two_frames = (clip, facts.pictures[222])
    assert one_frame[1] != two_frames[1], (
        f"measured: {one_frame[1]}s and {two_frames[1]}s are different pictures here"
    )

    controller = SourceStepController()
    worker = controller._worker
    events = _record(worker)
    try:
        decode.gate.set()
        controller.request(project, paths, clip, shown, +1, F(0))
        assert controller.wait_idle(60_000), "the warm-up step never delivered"
        _drain(decode.entered)
        _drain(decode.settled)
        _drain(events)

        decode.gate.clear()
        slot.arm()
        first = controller.request(project, paths, clip, shown, PRESSES[0], F(0))
        assert slot.taking.wait(MEET_TIMEOUT), "the take never reached the clearing of the slot"

        offered = threading.Event()
        reached = threading.Event()

        def press_the_rest() -> None:
            reached.set()
            for steps in PRESSES[1:]:
                controller.request(project, paths, clip, shown, steps, F(0))
            offered.set()

        presses = threading.Thread(target=press_the_rest, name="test-step-back-press", daemon=True)
        presses.start()
        assert reached.wait(MEET_TIMEOUT), "the later presses never reached the mailbox"
        # Unsynchronised, all three are stored while the take is still paused, and the
        # take's clear erases them.  Synchronised, this wait is *expected* to fail: the
        # publisher cannot enter the mailbox until that take is over.
        offered.wait(CANCEL_BOUND_SECONDS)
        slot.release.set()
        assert offered.wait(MEET_TIMEOUT), "the later presses never finished being made"
        newest = controller.generation
        assert first != newest, "four presses must not be one request"

        superseded = _next(decode.entered)
        assert superseded == one_frame, (
            f"the take launched a step for {superseded}, not for the request it took"
        )
        token = decode.tokens[1]
        cancelled = token.wait(CANCEL_BOUND_SECONDS)
        decode.gate.set()

        assert cancelled, (
            "the presses published during the take set nothing: the one-frame step read and "
            f"decoded to completion and took the worker (steps: {decode.started})"
        )
        assert _next(decode.settled) == ("cancelled", superseded), (
            f"the superseded step did not stop: cancelled={decode.cancelled} "
            f"completed={decode.completed}"
        )
        landed = _next(decode.entered)
        assert landed == two_frames, (
            f"a forward-and-back sequence of {PRESSES} landed on {landed[1]}s, not the two "
            f"frames it adds up to ({two_frames[1]}s); steps that ran: {decode.started}"
        )
        assert _next(decode.settled) == ("completed", landed)
        assert not worker.pending, "the mailbox kept a step after running it"
        reported = _delivered(events)
        assert reported == [("finished", newest)], (
            f"{len(PRESSES)} presses asked for, the worker reported {reported} "
            f"(the erased first press was generation {first})"
        )
    finally:
        decode.gate.set()
        controller.shutdown()


def test_stepping_onto_another_source_carries_only_its_own_frame_count(
    qapp_instance, monkeypatch, tmp_path
):
    """A new source starts from its own picture and its own count, not the old one's.

    A step on source A is running, and its accumulated count is three frames.  The user
    then steps a clip of a **different file** by one frame.  The new request replaces the
    old one whole: it must address the other file, and its one frame is one picture of
    that stream — not three, which is what carrying A's accumulated count over would
    give, and not any picture of A's stream.
    """
    decode = _BlockedStepDecode()
    monkeypatch.setattr(render_worker, "extract_source_still", decode)

    first = make_vfr(tmp_path)
    second = make_colour_steps(tmp_path)
    facts_a = picture_facts(first)
    facts_b = picture_facts(second)
    project, paths, clips = _stepping_project({"va": first, "vb": second})
    clip_a, clip_b = clips["va"], clips["vb"]
    shown_a = facts_a.pictures[220]
    shown_b = facts_b.pictures[60]
    assert facts_b.pictures[61] == F(61, 25) and facts_b.pictures[64] == F(64, 25), (
        "measured: one frame and four frames from this base are different pictures"
    )

    controller = SourceStepController()
    worker = controller._worker
    events = _record(worker)
    try:
        decode.gate.set()
        controller.request(project, paths, clip_a, shown_a, +1, F(0))
        assert controller.wait_idle(60_000), "the warm-up step never delivered"
        _drain(decode.entered)
        _drain(decode.settled)
        _drain(events)

        decode.gate.clear()
        stale = controller.request(project, paths, clip_a, shown_a, +3, F(0))
        running = (clip_a, facts_a.pictures[223])
        assert _next(decode.entered) == running, "the three-frame step never reached a decode"

        newest = controller.request(project, paths, clip_b, shown_b, +1, F(0))
        assert worker.pending, "the new source's step was not queued"
        assert decode.started[1:] == [running], (
            f"a second step was running: {decode.started[1:]}"
        )
        assert decode.tokens[1].wait(CANCEL_BOUND_SECONDS), (
            "the new source's step never told the old source's step to stop"
        )
        decode.gate.set()
        assert _next(decode.settled) == ("cancelled", running), (
            f"the superseded step finished: completed={decode.completed}"
        )
        landed = _next(decode.entered)
        assert landed == (clip_b, F(61, 25)), (
            f"the new source stepped {landed}; one frame from {shown_b}s of its own stream "
            f"is {facts_b.pictures[61]}s and the inherited count would be {facts_b.pictures[64]}s"
        )
        assert landed[1] != facts_b.pictures[64], "the other source's step count was carried over"
        assert _next(decode.settled) == ("completed", landed)

        assert decode.files[landed] == second, (
            f"the step addressed {decode.files[landed]}, not {second}"
        )
        stamps_by_file = {first: set(facts_a.pictures), second: set(facts_b.pictures)}
        for asked in decode.started:
            assert asked[1] in stamps_by_file[decode.files[asked]], (
                f"a step named {asked[1]}s, which is not a decoded picture of the file "
                f"it addressed ({decode.files[asked]})"
            )
        assert not worker.pending, "the mailbox kept a step after running it"
        reported = _delivered(events)
        assert reported == [("finished", newest)], (
            f"the superseded step and the new source's step reported {reported}; "
            f"the superseded generation was {stale}"
        )
    finally:
        decode.gate.set()
        controller.shutdown()
