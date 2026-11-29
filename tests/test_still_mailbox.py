"""The composition-still mailbox holds one active decode and one latest request (TASK_20).

``StillWorker`` shares two pieces of state between threads: the pending request, which
the window thread publishes into, and the cancellation token of the decode that the
worker thread is running.  Both sides of the mailbox act in more than one step - a take
*reads* the slot and then *clears* it, a publish *supersedes* the running decode and
then *stores* the new request - so with no synchronisation the two can interleave, and
the interleave is the defect: a publish that lands inside a take is erased by that take,
and the decode the take then launches was never handed to anyone, so nothing can stop it.
The obsolete decode owns the worker until it finishes, and the request the user is
actually waiting for is gone.

Why the checks are shaped like this.

* **The take is paused, not raced.**  Nothing lies between the take's read of the slot
  and its write of ``None`` - two plain attribute accesses - so a pause cannot be put
  *between* them from outside.  This file therefore holds the slot in a descriptor
  (:class:`_TakePausable`) that meets the test thread at an event the moment a worker
  thread writes the clear over a request it has just read, and releases it only once the
  replacement has been offered.  That makes "published during the take" a fact rather
  than a coin toss.  The same event order is used for both the unsynchronised and the
  synchronised worker: unsynchronised, the publish is already complete when the test
  looks; synchronised, the publisher is waiting for the mailbox lock, which is what the
  fix is.  Nothing sleeps and nothing polls: every wait here is on an event or a queue
  with a bound.
* **The decode reports on itself.**  The fake decode hands over the cancellation token
  it was given, records which request it was asked for, and stops at a gate the test
  opens, so "which request is decoded", "was it stopped" and "did it monopolise the
  worker" are read from the decode rather than inferred.  The real picture is a
  stand-in object: what is under test is which request reaches a decoder, not pixels,
  so no FFmpeg is needed and nothing here is skipped.

Requests are distinguished by their **output time**: the worker forwards it to the decode
untouched, so the decode's own log says which request ran.  Generations come from the
real :class:`StillController`, which is also what posts the turns and runs the worker's
event loop, so the queued-signal ordering is production's, not a stand-in's.
"""

from __future__ import annotations

import queue
import threading
import time
from fractions import Fraction as F
from types import SimpleNamespace

from video_editor.core.model import Project
from video_editor.media.framegrab import StillCancelled
from video_editor.ui import render_worker
from video_editor.ui.render_worker import StillController, StillWorker

#: bound on a rendezvous that must always happen (a failure to meet is reported, never
#: waited out silently)
MEET_TIMEOUT = 30.0
#: how long a superseded decode's token may take to be set: an in-process token set is
#: microseconds of work, so this is generous by orders of magnitude
CANCEL_BOUND_SECONDS = 2.0
#: how long one fake decode may sit at the gate before giving up (the test opens it)
GATE_TIMEOUT = 30.0
#: requests thrown at the worker while one decode is blocked
FLOOD = 40

PROJECT = Project()


class _BlockingDecode:
    """Stand-in for ``extract_composition_still`` that reports what it was asked to do.

    Every call announces itself on ``entered`` with the output time it was asked for,
    hands its cancellation token over in ``tokens``, and sits at ``gate`` until the test
    opens it - so a decode is demonstrably *running* (and not merely queued) at the
    moment the test acts.  On release it behaves like the real tool: if its token has
    been set it stops and raises :class:`StillCancelled` instead of returning a picture.
    """

    def __init__(self) -> None:
        self.entered: queue.Queue = queue.Queue()
        self.settled: queue.Queue = queue.Queue()
        self.gate = threading.Event()
        self.tokens: list[threading.Event | None] = []
        self.started: list[F] = []
        self.cancelled: list[F] = []
        self.completed: list[F] = []

    def __call__(self, project, asset_paths: dict, output_time, asset_identities=None,
                 cancel=None):
        self.tokens.append(cancel)
        self.started.append(output_time)
        self.entered.put(output_time)
        self.gate.wait(GATE_TIMEOUT)
        if cancel is not None and cancel.is_set():
            self.cancelled.append(output_time)
            self.settled.put(("cancelled", output_time))
            raise StillCancelled(f"the still at {output_time} was superseded")
        self.completed.append(output_time)
        self.settled.put(("completed", output_time))
        return SimpleNamespace(output_time=output_time)


class _TakePausable:
    """A ``StillWorker._pending`` slot a test can stop in the middle of a take.

    Armed once, it stops the **worker** thread the first time that thread writes the
    clear (``None``) over a request that is still in the slot - the second half of "read
    the slot, then clear it" - and holds it there until the test releases it.  A publish
    made while it is held lands inside the take of an unsynchronised mailbox; a mailbox
    that guards the slot cannot be entered at all until that take is over, which is the
    behaviour this file is about.  Publishing (a tuple) and shutting down (from the test
    thread) are never paused.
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


def _record(worker) -> queue.Queue:
    """Everything the worker emits, in order (direct connection, same process)."""
    delivered: queue.Queue = queue.Queue()
    worker.finished.connect(lambda generation, frame: delivered.put(("finished", generation)))
    worker.failed.connect(lambda generation, message: delivered.put(("failed", generation)))
    return delivered


def _next(items: queue.Queue, timeout: float = MEET_TIMEOUT):
    """The next item, or None if it never arrives (so the assertion can say why)."""
    try:
        return items.get(timeout=timeout)
    except queue.Empty:
        return None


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


def test_a_replacement_offered_during_a_take_survives_it_and_stops_the_superseded_decode(
    qapp_instance, monkeypatch
):
    """Scrubbing to a new frame *while the worker is taking the old one* must still land.

    The window publishes a new request while the worker's take has read the old request
    and not yet cleared the slot.  Three things have to be true afterwards, and none of
    them is true of a mailbox with no lock: the newest request is still queued (an
    unsynchronised take clears it away), the decode that take launched is cancelled
    (an unsynchronised publish found no token to set, so the obsolete decode ran to
    completion and delivered a picture nobody asked for), and the newest request is the
    one that then decodes.
    """
    decode = _BlockingDecode()
    monkeypatch.setattr(render_worker, "extract_composition_still", decode)
    slot = _TakePausable()
    monkeypatch.setattr(StillWorker, "_pending", slot, raising=False)

    controller = StillController()
    worker = controller._worker
    events = _record(worker)
    published = threading.Event()
    started = threading.Event()

    def replace() -> None:
        started.set()
        controller.request(PROJECT, {}, F(3, 4))
        published.set()

    try:
        obsolete = controller.request(PROJECT, {}, F(1, 4))
        slot.arm()
        assert slot.taking.wait(MEET_TIMEOUT), "the take never reached the clearing of the slot"

        offer = threading.Thread(target=replace, name="test-still-replacement", daemon=True)
        offer.start()
        assert started.wait(MEET_TIMEOUT), "the replacement never reached the mailbox"
        # Unsynchronised, the publish is complete while the take is still paused, and the
        # take's clear then erases it.  Synchronised, this wait is *expected* to fail:
        # the publisher cannot enter the mailbox until the take is over.
        published.wait(CANCEL_BOUND_SECONDS)
        slot.release.set()

        decoding = _next(decode.entered)
        assert decoding == F(1, 4), f"the take launched a decode for {decoding}, not for itself"
        superseded_token = decode.tokens[0]
        cancelled = superseded_token.wait(CANCEL_BOUND_SECONDS)
        decode.gate.set()

        assert cancelled, (
            "the replacement published during the take set nothing: the obsolete decode "
            f"ran to completion and took the worker (decoded: {decode.started})"
        )
        assert _next(decode.settled) == ("cancelled", F(1, 4)), (
            f"the superseded decode did not stop: cancelled={decode.cancelled} "
            f"completed={decode.completed}"
        )
        newest = _next(decode.entered)
        assert newest == F(3, 4), (
            f"the newest request was never decoded: started={decode.started}, "
            f"pending={worker.pending}"
        )
        assert _next(decode.settled) == ("completed", F(3, 4))
        assert decode.started == [F(1, 4), F(3, 4)], decode.started
        assert not worker.pending, "the mailbox kept a request after running it"
        reported = _delivered(events)
        assert reported == [("finished", obsolete + 1)], (
            f"the obsolete request and its replacement reported {reported}"
        )
    finally:
        decode.gate.set()
        controller.shutdown()


def test_flooding_a_blocked_still_decode_keeps_one_request_and_runs_only_the_newest(
    qapp_instance, monkeypatch
):
    """Forty frames scrubbed while one decode is stuck: the mailbox stays one request deep.

    The decode for the first request is held at the gate, and the window then asks for
    forty more.  Measured here: every publish returned while that decode was still
    running - so the mailbox is not held across a decode - exactly one request is
    queued, no second decode started, the running decode's token was set rather than
    finished, and once it is released the worker decodes the newest request **only**.
    """
    decode = _BlockingDecode()
    monkeypatch.setattr(render_worker, "extract_composition_still", decode)

    controller = StillController()
    worker = controller._worker
    events = _record(worker)
    try:
        first = controller.request(PROJECT, {}, F(1, 4))
        assert _next(decode.entered) == F(1, 4), "the first request never reached a decoder"

        newest = first
        for step in range(1, FLOOD + 1):
            newest = controller.request(PROJECT, {}, F(1, 4) + F(step, 100))
        latest_time = F(1, 4) + F(FLOOD, 100)

        assert worker.pending, "the flood left nothing queued"
        assert decode.started == [F(1, 4)], (
            f"{len(decode.started)} decodes were running at once: {decode.started}"
        )
        assert decode.tokens[0].wait(CANCEL_BOUND_SECONDS), (
            "the flood never told the running decode to stop"
        )

        decode.gate.set()
        assert _next(decode.settled) == ("cancelled", F(1, 4)), (
            f"the blocked decode finished instead of stopping: cancelled={decode.cancelled} "
            f"completed={decode.completed}"
        )
        assert _next(decode.entered) == latest_time, (
            f"the worker ran {decode.started} after the flood, not the newest request"
        )
        assert _next(decode.settled) == ("completed", latest_time)
        assert decode.started == [F(1, 4), latest_time], (
            f"{FLOOD + 1} requests arrived, {len(decode.started)} decodes ran: {decode.started}"
        )
        assert not worker.pending, "the mailbox kept a request after running it"
        reported = _delivered(events)
        assert reported == [("finished", newest)], (
            f"{FLOOD + 1} requests, and the worker reported {reported}"
        )
    finally:
        decode.gate.set()
        controller.shutdown()
