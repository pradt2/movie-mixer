"""Indexed point/range queries answer what the linear scans answered (TASK_25b).

``video_clip_at``, ``audio_clips_at`` and ``clips_in_interval`` now bisect
per-track interval records built alongside the snapshot's id maps instead of
walking ``project.clips``. Nothing about the answers may move: the same winner,
the same contributions, the same tuple order, the same half-open edges, and the
two behaviours TASK_24 pinned — a zero-width window is a point probe rather than
an empty match, and a clip whose ``track_id`` names no track is excluded by
``audio_clips_at`` while ``clips_in_interval`` returns it. The oracle is the
independent linear reference in ``tests/test_query_reference.py``, imported here
rather than rewritten.

What an interval index can get wrong is specific, so the targeted cases are:
clips listed in an order that is not time order (a bisect alone answers the
later start, and one track's hits come back in output order), clips that tie or
overlap at one start, a probe at the exact fractional end of a non-unity-rate
clip, a window whose start equals its end, and the repeated-track-id case where
the *first* record with that id decides the mute state. ``output_end`` is a scan
by design and is only checked to be unchanged.
"""

from __future__ import annotations

import random
from fractions import Fraction as F

from core_helpers import add_clip, audio_source, make_base, video_source
from test_query_reference import (
    ids,
    ref_audio_clips_at,
    ref_clips_in_interval,
    ref_clips_on_track,
    ref_video_clip_at,
    tiny_project,
)
from video_editor.core.commands import (
    MoveClipCommand,
    RelinkAssetCommand,
    RemoveClipsCommand,
    SetTrackMutedCommand,
    validate_project,
)
from video_editor.core.history import ProjectSession
from video_editor.core.model import Clip, Project, Track, TrackKind

ZERO = F(0)
TEN = F(10)

#: how far a probe is nudged across an edge: exact, and smaller than any gap here
STEP = F(1, 1000)

# ------------------------------------------------------- the deterministic batch

SEED = 25
BATCH = 24

#: exact rationals: identity, both pull-down pairs, 2x and half speed
RATES: tuple[F, ...] = (
    F(1), F(25, 24), F(24, 25), F(1000, 1001), F(1001, 1000), F(1, 2), F(2),
)

#: source durations: divided by the rate, the output spans they produce are fractional
DURATIONS: tuple[F, ...] = (F(1), F(5, 4), F(3, 2), F(4), F(11, 3))


def spans(
    cid: str, track_id: str, interval: tuple[F, F], rate: F = F(1),
    asset: str = "va", stream: int = 0, source_in: F = ZERO,
) -> Clip:
    """Clip whose derived ``[output_start, output_end)`` is exactly ``interval``.

    ``Clip`` derives the output end from the source interval and the rate, so the
    source interval here is ``[(end - start) * rate]`` wide at any rate, and it
    starts where the stream starts: an edition with a nonzero origin is read from
    its own material, never before it.
    """
    start, end = interval
    return Clip(
        id=cid, asset_id=asset, stream_index=stream, track_id=track_id,
        source_in=source_in, source_out=source_in + (end - start) * rate,
        output_start=start, rate=rate,
    )


def seeded_projects(count: int = BATCH, seed: int = SEED) -> tuple[Project, ...]:
    """``count`` small valid compositions: mixed rates, gaps, muted and disabled tracks.

    Each track advances its own cursor, so clips on one track never overlap while
    clips on different tracks do; a zero gap makes exactly-touching neighbours and
    every track starts at 0, so equal starts across tracks are common. Clips read
    either edition, one of which starts at asset-local 1/2. Some tracks are
    disabled or muted. The clip tuple is shuffled last, because project order is
    not required to be time order and the multi-clip queries owe that order.
    """
    rng = random.Random(seed)
    catalogue = (
        video_source("va"),
        audio_source("aa"),
        video_source("vb", origin=F(1, 2)),
        audio_source("ab", origin=F(1, 2)),
    )
    by_kind = {kind: tuple(s for s in catalogue if s.kind is kind) for kind in TrackKind}
    projects: list[Project] = []
    for number in range(count):
        tracks = [
            Track(f"v{i}", TrackKind.VIDEO, f"V{i}", enabled=rng.randrange(5) > 0)
            for i in range(rng.randint(1, 3))
        ] + [
            Track(
                f"a{i}", TrackKind.AUDIO, f"A{i}",
                enabled=rng.randrange(5) > 0, muted=rng.randrange(4) == 0,
            )
            for i in range(rng.randint(1, 3))
        ]
        clips: list[Clip] = []
        for track in tracks:
            cursor = ZERO
            for n in range(rng.randint(1, 4)):
                cursor += rng.choice((ZERO, F(1, 4), F(3), F(7, 2)))
                rate, duration = rng.choice(RATES), rng.choice(DURATIONS)
                source = rng.choice(by_kind[track.kind])
                clips.append(spans(
                    f"p{number}-{track.id}{n}", track.id,
                    (cursor, cursor + duration / rate), rate=rate,
                    asset=source.asset_id, stream=source.stream_index,
                    source_in=source.origin,
                ))
                cursor += duration / rate
        rng.shuffle(clips)
        projects.append(Project(sources=catalogue, tracks=tuple(tracks), clips=tuple(clips)))
    return tuple(projects)


#: one batch, built once from one seed: every batch check below asks the same questions
PROJECTS = seeded_projects()


def probe_times(project: Project) -> tuple[F, ...]:
    """Every clip edge nudged either side, clip middles, and the composition edges."""
    times: set[F] = {ZERO, project.output_end(), project.output_end() + STEP}
    for clip in project.clips:
        times.update((clip.output_start, clip.output_end))
        times.update((clip.output_start - STEP, clip.output_start + STEP))
        times.update((clip.output_end - STEP, clip.output_end + STEP))
        times.add((clip.output_start + clip.output_end) / 2)
    return tuple(sorted(times))


def probe_windows(project: Project) -> tuple[tuple[F, F], ...]:
    """Zero-width, reversed, hair-wide and edge-to-edge windows over real edges."""
    end = project.output_end()
    edges = sorted({
        edge for clip in project.clips for edge in (clip.output_start, clip.output_end)
    })
    windows: set[tuple[F, F]] = {
        (ZERO, end), (ZERO, ZERO), (end, end), (end, end + STEP), (ZERO, end + STEP),
        (end - STEP, end + STEP),
    }
    for index, edge in enumerate(edges):
        windows.update((
            (edge, edge),  # zero-width: the recorded point-probe contract
            (edge - STEP, edge - STEP),
            (edge + STEP, edge - STEP),  # reversed window over the same instant
            (edge, edge + STEP),  # half-open touch: starts where a clip ends
            (edge - STEP, edge),  # ends where a clip starts
        ))
        for other in edges[index + 1:index + 4]:
            windows.update(((edge, other), (other, edge)))  # edge-to-edge and reversed
    return tuple(sorted(windows))


def track_filters(project: Project) -> tuple[str | None, ...]:
    """No filter, every track that exists, and one that does not."""
    return (None, *(track.id for track in project.tracks), "no-such-track")


def assert_same_clips(found: tuple[Clip, ...], expected: tuple[Clip, ...]) -> None:
    """Equal records in the same order, and each one *is* the snapshot's own."""
    assert len(found) == len(expected)
    for got, wanted in zip(found, expected, strict=True):
        assert got is wanted


# ------------------------------------------------------------------ the batch


def test_seeded_batch_is_valid_and_exercises_the_states_under_test():
    """A batch with no muted, disabled, stacked or black state would prove nothing."""
    muted_tracks = disabled_tracks = 0
    stacked_video_points = mixed_audio_points = black_points = 0
    used_streams: set[tuple[str, int]] = set()
    for project in PROJECTS:
        assert validate_project(project) == []  # the batch is valid compositions
        states = {track.id: track for track in project.tracks}
        muted_tracks += sum(1 for track in states.values() if track.muted)
        disabled_tracks += sum(1 for track in states.values() if not track.enabled)
        used_streams.update((clip.asset_id, clip.stream_index) for clip in project.clips)
        for time in probe_times(project):
            covering = [clip for clip in project.clips if clip.covers(time)]
            sounding = {
                clip.track_id for clip in covering
                if states[clip.track_id].kind is TrackKind.AUDIO
                and states[clip.track_id].enabled
                and not states[clip.track_id].muted
            }
            stacked_video_points += len({
                clip.track_id for clip in covering
                if states[clip.track_id].kind is TrackKind.VIDEO and states[clip.track_id].enabled
            }) > 1
            mixed_audio_points += len(sounding) > 1
            black_points += not covering and ZERO <= time < project.output_end()
    # the counts this seed actually produces, pinned so a silent fixture change shows up
    assert (len(PROJECTS), muted_tracks, disabled_tracks) == (24, 18, 19)
    assert (stacked_video_points, mixed_audio_points, black_points) == (213, 133, 117)
    assert used_streams == {("va", 0), ("vb", 0), ("aa", 1), ("ab", 1)}


def test_seeded_batch_point_queries_match_the_references():
    """Every point probe on every seeded project answers exactly like the scan."""
    for project in PROJECTS:
        for time in probe_times(project):
            winner = project.video_clip_at(time)
            assert winner is ref_video_clip_at(project, time)
            sounding = project.audio_clips_at(time)
            assert_same_clips(sounding, ref_audio_clips_at(project, time))


def test_seeded_batch_range_queries_match_the_references():
    """Every window, with and without a track filter, matches the scan's hits and order."""
    for project in PROJECTS:
        for start, end in probe_windows(project):
            for track_id in track_filters(project):
                assert_same_clips(
                    project.clips_in_interval(start, end, track_id),
                    ref_clips_in_interval(project, start, end, track_id),
                )


def test_seeded_batch_track_order_and_output_end_match_the_references():
    """The interval view also backs ``clips_on_track``; ``output_end`` stayed a scan."""
    for project in PROJECTS:
        for track in project.tracks:
            assert_same_clips(
                project.clips_on_track(track.id), ref_clips_on_track(project, track.id)
            )
        assert project.clips_on_track("no-such-track") == ()
        assert project.output_end() == max(
            (clip.output_end for clip in project.clips), default=ZERO
        )


# --------------------------------------------------- targeted boundary behaviour


def test_overlapping_and_tied_clips_on_one_track_answer_in_project_order():
    """A bisect alone answers the later start; the scan answers project order.

    Clips on one track never overlap in a valid composition — ``validate_project``
    says so — but the index must not change what an invalid one answers.
    """
    later = spans("second", "v", (F(5), F(20)))
    earlier = spans("first", "v", (ZERO, TEN))
    project = Project(
        sources=(video_source("va"),),
        tracks=(Track("v", TrackKind.VIDEO, "V"),),
        clips=(earlier, later),
    )
    assert validate_project(project) == ["clips overlap on track V"]
    for time in (ZERO, F(1, 2), F(5), F(7), F(19, 2)):
        winner = project.video_clip_at(time)
        assert winner is ref_video_clip_at(project, time)
        assert winner.id == "first"  # project first, not the entry the bisect lands on
    assert project.video_clip_at(F(20)) is None
    assert ids(project.clips_in_interval(F(12), F(30))) == ("second",)
    assert ids(project.clips_on_track("v")) == ("first", "second")
    assert project.video_clip_at(F(12)) is later  # only the later-starting clip covers 12

    tied = Project(
        tracks=(Track("v", TrackKind.VIDEO, "V"),),
        clips=(spans("a", "v", (ZERO, F(4))), spans("b", "v", (ZERO, F(9)))),
    )
    assert tied.video_clip_at(F(1)) is tied.clips[0]  # equal starts: project first wins
    assert tied.video_clip_at(F(1)) is ref_video_clip_at(tied, F(1))
    assert ids(tied.clips_on_track("v")) == ("a", "b")  # a tie keeps project order


def test_hits_come_back_in_project_order_not_output_order():
    """The index orders entries by start; the queries still owe project clip order."""
    project = Project(
        tracks=(Track("v", TrackKind.VIDEO, "V"), Track("a", TrackKind.AUDIO, "A")),
        clips=(
            spans("middle", "v", (F(20), F(30))),
            spans("first", "v", (ZERO, TEN)),
            spans("late", "v", (F(40), F(50))),
            spans("second", "a", (TEN, F(30)), asset="aa", stream=1),
            spans("first-a", "a", (ZERO, F(20)), asset="aa", stream=1),
        ),
    )
    assert ids(project.clips_in_interval(ZERO, F(50))) == (
        "middle", "first", "late", "second", "first-a",
    )
    assert ids(project.clips_in_interval(F(15), F(45), "v")) == ("middle", "late")
    assert ids(project.clips_in_interval(F(15), F(45), "a")) == ("second", "first-a")
    assert ids(project.audio_clips_at(F(15))) == ("second", "first-a")
    assert ids(project.clips_on_track("v")) == ("first", "middle", "late")
    for window in ((ZERO, F(50)), (F(15), F(45)), (F(35), F(36))):
        for track_id in (None, "v", "a", "gone"):
            assert project.clips_in_interval(*window, track_id=track_id) == (
                ref_clips_in_interval(project, *window, track_id=track_id)
            )


def test_exact_fractional_edges_are_both_point_and_range_boundaries():
    """A 10 s source at rate 24/25 ends at 125/12 output seconds: that instant is outside."""
    edge = F(125, 12)
    clip = spans("pull", "v", (ZERO, edge), rate=F(24, 25))
    assert clip.output_end == edge and clip.output_end.denominator == 12
    project = Project(tracks=(Track("v", TrackKind.VIDEO, "V"),), clips=(clip,))
    assert project.video_clip_at(edge - STEP) is clip
    assert project.video_clip_at(edge) is None
    assert project.video_clip_at(edge + STEP) is None
    assert ids(project.clips_in_interval(edge - STEP, edge)) == ("pull",)
    assert project.clips_in_interval(edge, edge + STEP) == ()
    assert project.clips_in_interval(edge, edge) == ()  # point probe at its end
    assert ids(project.clips_in_interval(edge - STEP, edge - STEP)) == ("pull",)
    assert ids(project.clips_in_interval(edge - STEP, edge + STEP)) == ("pull",)


def test_zero_width_and_reversed_windows_stay_point_probes():
    """The contract TASK_24 recorded, pinned again with the index in place."""
    project = tiny_project()
    known = (
        # (start, end, track_id, expected ids)
        (F(10), F(10), None, ("low", "a2c", "ad2", "hidden")),
        (F(10), F(10), "vtop", ()),  # top1 ends at 10, so it does not contain the instant
        (F(12), F(6), None, ("low", "hidden")),  # reversed window over the inverted span
        (F(12), F(6), "vbot", ("low",)),
        (F(14), F(16), None, ("hidden",)),  # exactly-touching edges stay outside
    )
    for start, end, track_id, expected in known:
        hits = project.clips_in_interval(start, end, track_id)
        assert hits == ref_clips_in_interval(project, start, end, track_id)
        assert ids(hits) == expected


def test_track_state_asymmetry_survives_indexing():
    """``audio_clips_at`` resolves the track; the range query never resolves one."""
    project = tiny_project()
    assert ids(project.audio_clips_at(F(5))) == ("a2c", "ad1")  # "orphan" [5,7) makes no sound
    assert ids(project.audio_clips_at(F(6))) == ("a2c",)  # ad1's end is excluded
    assert ids(project.clips_in_interval(F(6), F(8))) == (
        "low", "top1", "a2c", "mut", "hidden", "orphan",
    )
    assert ids(project.clips_in_interval(F(6), F(8), "amut")) == ("mut",)

    first_is_muted = Project(
        sources=(audio_source("aa"),),
        tracks=(
            Track("dup", TrackKind.AUDIO, "A first", muted=True),
            Track("dup", TrackKind.AUDIO, "A second"),
        ),
        clips=(spans("x", "dup", (ZERO, F(5)), asset="aa", stream=1),),
    )
    assert first_is_muted.audio_clips_at(F(1)) == ref_audio_clips_at(first_is_muted, F(1)) == ()
    assert ids(first_is_muted.clips_in_interval(ZERO, F(5), "dup")) == ("x",)


def test_empty_compositions_and_unknown_filters_answer_empty():
    """No clips, and clips with no track record at all, both stay representable."""
    empty = Project()
    assert empty.video_clip_at(ZERO) is None
    assert empty.audio_clips_at(ZERO) == ()
    assert empty.clips_in_interval(ZERO, F(100)) == ()
    assert empty.clips_in_interval(ZERO, F(100), "v") == ()
    assert empty.clips_in_interval(TEN, TEN) == ()
    assert empty.clips_on_track("v") == ()
    assert empty.output_end() == ZERO

    untracked = Project(clips=(spans("solo", "ghost", (ZERO, F(5))),))
    assert untracked.video_clip_at(ZERO) is None  # no track record: nothing is enabled
    assert untracked.audio_clips_at(ZERO) == ()
    assert ids(untracked.clips_in_interval(F(1), F(2))) == ("solo",)
    assert ids(untracked.clips_in_interval(F(1), F(2), "ghost")) == ("solo",)
    assert untracked.clips_in_interval(F(1), F(2), "gone") == ()
    assert untracked.clips_in_interval(F(5), F(5)) == ()  # the clip ends at 5
    assert untracked.clips_on_track("ghost") == (untracked.clips[0],)
    assert untracked.output_end() == F(5)


# ------------------------------------------------------ the index follows edits


def test_queries_answer_for_the_current_snapshot_after_edit_relink_and_undo():
    """No answer may come from an index built for another snapshot.

    Every snapshot is compared with the reference computed from *its own* record
    tuples, and the answers are compared by identity as well, because snapshots
    legitimately share records where nothing changed.
    """
    base = add_clip(make_base(), "c1", "vt", ZERO, TEN)
    base = add_clip(base, "c1a", "at", ZERO, TEN, asset="aa", stream=1)
    session = ProjectSession(base)
    session.clear_history()

    assert session.apply(MoveClipCommand("c1", output_start=F(30)))
    moved = session.project
    assert session.apply(SetTrackMutedCommand("at", True))
    muted = session.project
    assert session.apply(RelinkAssetCommand("va", (video_source("va", end=F(200)),)))
    relinked = session.project
    assert session.apply(RemoveClipsCommand(("c1a",)))
    trimmed = session.project

    for snapshot in (base, moved, muted, relinked, trimmed):
        for time in (ZERO, F(5), F(30), F(35)):
            assert snapshot.video_clip_at(time) is ref_video_clip_at(snapshot, time)
            assert_same_clips(snapshot.audio_clips_at(time), ref_audio_clips_at(snapshot, time))
            for start, end in ((time, time + F(10)), (time, time)):
                for track_id in (None, "vt", "at", "gone"):
                    assert_same_clips(
                        snapshot.clips_in_interval(start, end, track_id),
                        ref_clips_in_interval(snapshot, start, end, track_id),
                    )

    # the edit is visible in the new snapshot and nowhere else
    assert base.video_clip_at(F(5)) is base.clips[0]
    assert moved.video_clip_at(F(5)) is None
    assert moved.video_clip_at(F(30)) is moved.clips[0]
    assert moved.video_clip_at(F(30)) is not base.clips[0]
    assert ids(base.audio_clips_at(F(5))) == ("c1a",)
    assert muted.audio_clips_at(F(5)) == ()
    assert base.audio_clips_at(F(5))[0] is base.clips[1]
    # a sources-only relink shares the unchanged clips, and its fresh index borrows them
    assert relinked.clips is moved.clips
    assert relinked.video_clip_at(F(30)) is moved.clips[0]
    assert relinked.audio_clips_at(F(5)) == ()
    assert trimmed.clips_in_interval(ZERO, F(10)) == ()
    assert trimmed.clips_in_interval(F(30), F(40)) == (trimmed.clips[0],)

    # undo restores the earlier snapshots, which still answer their own questions
    assert session.undo() is relinked
    assert relinked.clips_in_interval(ZERO, F(10)) == (relinked.clips[1],)
    assert session.undo() is muted
    assert muted.audio_clips_at(F(5)) == ()
    assert session.undo() is moved
    assert moved.video_clip_at(F(30)) is moved.clips[0]
    assert moved.clips_in_interval(F(30), F(31)) == (moved.clips[0],)
