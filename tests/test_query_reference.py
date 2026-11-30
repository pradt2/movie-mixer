"""Independent linear references for the composition queries (TASK_24).

``Project`` answers track/clip/source lookups, point winners, audio-at-point
and interval hits with linear scans today; TASK_24-core replaces them with
indexed structures over the fixtures from
``scripts/diagnostics/project_scaling.py``. What protects the answers is a
second implementation written to be readable rather than fast: one plain
linear scan with explicit half-open comparisons, using no ``Clip.covers``, no
``timeutils.overlaps`` and nothing else shared with production.

The hand-checked fixture below pins both directions - production == reference
== known expected ids - at the edges that matter: start covered and end not,
silence in a gap, the topmost enabled video track winning where tracks
overlap, multi-track results in original project order rather than time
order, muted/disabled tracks, exactly-touching and zero-width windows (whose
current behaviour is a point probe, recorded below), and missing ids.

TASK_25 indexed the stable-id lookups (``clip``, ``track``, ``source``,
``clips_on_track``, ``linked_clips``) with maps built once per snapshot. The same
references still decide those answers here, now compared by identity as well as
equality - an entry has to be the record *that* snapshot carries, so the checks
run over snapshots produced by an edit, a relink and an undo.

Two current-semantics observations are recorded, not changed (this is a
preparation task). A clip whose ``track_id`` names no track is *excluded* by
``audio_clips_at`` (its track lookup fails) but *included* by
``clips_in_interval`` (which never resolves a track and deliberately also
returns clips on muted/disabled tracks); ``RemoveTrackCommand`` cascades
today, so the command path cannot create that state. And ``clips_in_interval``
with a zero-width (or reversed) window is not an empty match but a point
probe: ``start < clip_end and clip_start < end`` still answers every clip
strictly containing the instant. The references preserve both, and
TASK_24-core must keep them.
"""

from __future__ import annotations

import itertools
import sys
from fractions import Fraction as F
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "diagnostics"))

import project_scaling  # noqa: E402

from core_helpers import add_clip, make_base, video_source  # noqa: E402
from video_editor.core.commands import (  # noqa: E402
    LinkClipsCommand,
    MoveClipCommand,
    RelinkAssetCommand,
)
from video_editor.core.history import ProjectSession  # noqa: E402
from video_editor.core.model import (  # noqa: E402
    Clip,
    Project,
    StreamSource,
    Track,
    TrackKind,
)

# ----------------------------------------------------------- the references


def ref_track(project: Project, track_id: str) -> Track | None:
    for track in project.tracks:
        if track.id == track_id:
            return track
    return None


def ref_clip(project: Project, clip_id: str) -> Clip | None:
    for clip in project.clips:
        if clip.id == clip_id:
            return clip
    return None


def ref_source(project: Project, asset_id: str, stream_index: int) -> StreamSource | None:
    for source in project.sources:
        if source.asset_id == asset_id and source.stream_index == stream_index:
            return source
    return None


def ref_clips_on_track(project: Project, track_id: str) -> tuple[Clip, ...]:
    """Every clip naming ``track_id``, in output order.

    Whether such a track exists filters nothing: the answer is about the clips.
    """
    on_track = [clip for clip in project.clips if clip.track_id == track_id]
    return tuple(sorted(on_track, key=lambda clip: clip.output_start))


def ref_linked_clips(project: Project, clip_id: str) -> tuple[Clip, ...]:
    """The clip's whole link group in project order.

    An unlinked clip is a group of one (itself); an unknown id answers empty.
    """
    clip = ref_clip(project, clip_id)
    if clip is None:
        return ()
    if clip.link_group is None:
        return (clip,)
    return tuple(c for c in project.clips if c.link_group == clip.link_group)


def ref_video_clip_at(project: Project, t: F) -> Clip | None:
    """Topmost enabled video track wins; first covering clip in project order."""
    for track in project.tracks:  # tracks[0] is the top of the stack
        if track.kind is not TrackKind.VIDEO or not track.enabled:
            continue
        for clip in project.clips:
            if clip.track_id == track.id and clip.output_start <= t < clip.output_end:
                return clip
    return None


def ref_audio_clips_at(project: Project, t: F) -> tuple[Clip, ...]:
    """Every sounding contribution at ``t``, in original project clip order."""
    found = []
    for clip in project.clips:
        track = ref_track(project, clip.track_id)
        if (
            track is not None
            and track.kind is TrackKind.AUDIO
            and track.enabled
            and not track.muted
            and clip.output_start <= t < clip.output_end
        ):
            found.append(clip)
    return tuple(found)


def ref_clips_in_interval(
    project: Project, start: F, end: F, track_id: str | None = None
) -> tuple[Clip, ...]:
    """Clips half-open-intersecting ``[start, end)``, in project order.

    A track that is muted or disabled, or missing entirely, filters nothing
    here. The window need not be non-empty: with ``start >= end`` the
    comparison ``clip_start < end and start < clip_end`` still matches every
    clip strictly containing the instant - a zero-width window is a point
    probe, not "nothing", and a reversed window matches clips covering the
    inverted span. That is today's observable behaviour and is preserved.
    """
    found = []
    for clip in project.clips:
        if track_id is not None and clip.track_id != track_id:
            continue
        if clip.output_start < end and start < clip.output_end:
            found.append(clip)
    return tuple(found)


# ------------------------------------------------- the hand-checked fixture


def tiny_project() -> Project:
    """Ten hand-listed clips; every expected answer below is checkable by eye.

    Project clip order is deliberately not time order: multi-track answers
    must preserve this tuple order. Sources: video ``va`` starts at 0, audio
    ``aa`` starts at 1/2.
    """
    sources = (
        StreamSource("va", 0, TrackKind.VIDEO, F(0), F(100)),
        StreamSource("aa", 1, TrackKind.AUDIO, F(1, 2), F(100)),
    )
    tracks = (
        Track("vtop", TrackKind.VIDEO, "V top"),
        Track("vbot", TrackKind.VIDEO, "V bottom"),
        Track("voff", TrackKind.VIDEO, "V disabled", enabled=False),
        Track("adis", TrackKind.AUDIO, "A1"),
        Track("a2", TrackKind.AUDIO, "A2"),
        Track("amut", TrackKind.AUDIO, "A muted", muted=True),
        Track("aoff", TrackKind.AUDIO, "A disabled", enabled=False),
    )

    def placed(
        cid: str, tid: str, out: tuple[int, int], source_in: F | int = 0,
        rate: F = F(1), asset: str = "va", stream: int = 0,
    ) -> Clip:
        """Clip whose derived [output_start, output_end) is exactly ``out``.

        ``Clip`` derives output_end from the source interval and rate, so the
        source interval here is [source_in, source_in + out_duration * rate).
        """
        source_in = source_in if isinstance(source_in, F) else F(source_in)
        return Clip(
            id=cid, asset_id=asset, stream_index=stream, track_id=tid,
            source_in=source_in,
            source_out=source_in + F(out[1] - out[0]) * rate,
            output_start=F(out[0]), rate=rate,
        )

    clips = (
        placed("late", "vtop", (16, 20), 20),  # [16,20) on the top track
        placed("low", "vbot", (4, 14), 1),  # under top1, then alone 10..14
        # [0,10) at 25/24: source interval 1/2 .. 1/2 + 10*25/24 = 131/12
        placed("top1", "vtop", (0, 10), F(1, 2), rate=F(25, 24)),
        placed("a2c", "a2", (5, 11), 1, asset="aa", stream=1),
        placed("ad1", "adis", (0, 6), F(1, 2), asset="aa", stream=1),
        # rate 2: 8 source seconds played in 4 output seconds
        placed("ad2", "adis", (8, 12), 20, rate=F(2), asset="aa", stream=1),
        placed("mut", "amut", (2, 9), 10, asset="aa", stream=1),
        placed("off", "aoff", (1, 3), 30, asset="aa", stream=1),
        placed("hidden", "voff", (0, 30), 40),  # disabled track
        placed("orphan", "gone", (5, 7), 50, asset="aa", stream=1),  # no such track
    )
    return Project(sources=sources, tracks=tracks, clips=clips)


def ids(clips) -> tuple[str, ...]:
    return tuple(clip.id for clip in clips)


# ------------------------------------------------------ production vs reference


def test_id_lookups_match_references():
    p = tiny_project()
    for track_id in ("vtop", "aoff", "amut"):
        assert p.track(track_id) == ref_track(p, track_id)
    assert p.track("gone") is None  # the orphan clip's track is not in the project
    assert ref_track(p, "gone") is None
    assert p.clip("orphan") == ref_clip(p, "orphan")
    assert p.clip("late") == ref_clip(p, "late")
    assert p.clip("nope") is None and ref_clip(p, "nope") is None
    assert p.source("aa", 1) == ref_source(p, "aa", 1) is not None
    assert p.source("aa", 0) is None and ref_source(p, "aa", 0) is None
    assert p.source("nope", 1) is None and ref_source(p, "nope", 1) is None


def test_clips_on_track_and_link_lookups_match_references():
    p = tiny_project()
    known_tracks = (
        # (track id, expected ids in output order, which is not project order)
        ("vtop", ("top1", "late")),
        ("vbot", ("low",)),
        ("voff", ("hidden",)),  # a disabled track still owns its clips
        ("adis", ("ad1", "ad2")),
        ("a2", ("a2c",)),
        ("amut", ("mut",)),
        ("aoff", ("off",)),
        ("gone", ("orphan",)),  # the track does not exist; the clips still answer
        ("nope", ()),  # no clip names that track
    )
    for track_id, expected in known_tracks:
        found = p.clips_on_track(track_id)
        assert found == ref_clips_on_track(p, track_id)
        assert ids(found) == expected
    for clip_id in ("late", "hidden", "orphan"):
        assert p.linked_clips(clip_id) == ref_linked_clips(p, clip_id)
        assert ids(p.linked_clips(clip_id)) == (clip_id,)  # no group: a group of one
    missing = p.linked_clips("nope")
    assert missing == ref_linked_clips(p, "nope") == ()


def test_repeated_ids_answer_with_the_first_record():
    """An id map must keep a scan's "first match wins" answer (TASK_25).

    Repeated ids are not a valid composition - ``validate_project`` reports them -
    but they are the one case where building a dict could change what a lookup
    returns, so the scan's answer is pinned here for all three maps.
    """
    placed = Clip("dup", "va", 0, "twin", F(0), F(10), F(0))
    other = Clip("dup", "va", 0, "twin", F(20), F(30), F(30))
    p = Project(
        sources=(
            StreamSource("va", 0, TrackKind.VIDEO, F(0), F(100)),
            StreamSource("va", 0, TrackKind.VIDEO, F(50), F(200)),
        ),
        tracks=(
            Track("twin", TrackKind.VIDEO, "first"),
            Track("twin", TrackKind.VIDEO, "second"),
        ),
        clips=(placed, other),
    )
    assert p.clip("dup") is placed and p.clip("dup") == ref_clip(p, "dup")
    assert p.track("twin") is p.tracks[0] and p.track("twin") == ref_track(p, "twin")
    assert p.source("va", 0) is p.sources[0]
    assert p.source("va", 0) == ref_source(p, "va", 0)
    # both records are still reachable by their own track placement
    assert p.clips_on_track("twin") == ref_clips_on_track(p, "twin")
    assert ids(p.clips_on_track("twin")) == ("dup", "dup")


@pytest.mark.parametrize("size", sorted(project_scaling.SIZES))
def test_indexed_id_lookups_answer_with_the_snapshot_own_records(size: str):
    """Every hot id lookup on a seeded fixture returns the record it holds.

    ``is`` against the independent reference is the point: an equal record from
    somewhere else would pass ``==``. The fixtures carry no link groups, so
    ``linked_clips`` is compared on the path the benchmark measures; the group
    path is checked on a hand-made linked snapshot below.
    """
    project = project_scaling.build_project(size)
    held = {id(clip) for clip in project.clips}
    hits, misses = project_scaling.probe_clip_ids(project)
    for clip_id in [*hits, *misses]:
        assert project.clip(clip_id) is ref_clip(project, clip_id)
    for track in project.tracks:
        assert project.track(track.id) is ref_track(project, track.id)
        found = project.clips_on_track(track.id)
        assert found == ref_clips_on_track(project, track.id)
        assert all(id(clip) in held for clip in found)
    for source in project.sources:
        assert project.source(source.asset_id, source.stream_index) is ref_source(
            project, source.asset_id, source.stream_index
        )
    assert project.source("filmZ", 0) is ref_source(project, "filmZ", 0) is None
    for missing_id in [*project_scaling.MISSING_CLIP_IDS, "gone"]:
        assert project.clip(missing_id) is ref_clip(project, missing_id) is None
        assert project.track(missing_id) is ref_track(project, missing_id) is None
        assert project.clips_on_track(missing_id) == ref_clips_on_track(project, missing_id)
        assert project.linked_clips(missing_id) == ref_linked_clips(project, missing_id) == ()
    for clip_id in hits:
        assert project.linked_clips(clip_id) == ref_linked_clips(project, clip_id)
        assert ids(project.linked_clips(clip_id)) == (clip_id,)


def test_edit_relink_and_undo_never_return_another_snapshot_record():
    """The index belongs to one snapshot, so identity is the test (TASK_25).

    Equality cannot separate a stale answer from a correct one, and snapshots
    legitimately share records where nothing changed, so every assertion here
    compares identity against the record that snapshot's own ``clips``/``sources``
    tuple holds.
    """
    base = add_clip(make_base(), "c1", "vt", F(0), F(10))
    base = add_clip(base, "c1a", "at", F(0), F(10), asset="aa", stream=1)
    session = ProjectSession(base)
    session.clear_history()

    assert session.apply(LinkClipsCommand(("c1", "c1a")))
    linked = session.project
    assert session.apply(MoveClipCommand("c1", output_start=F(30)))
    moved = session.project
    assert session.apply(RelinkAssetCommand("va", (video_source("va", end=F(200)),)))
    relinked = session.project

    # each snapshot answers from its own records, present and missing
    for snapshot in (base, linked, moved, relinked):
        assert snapshot.clip("c1") is snapshot.clips[0]
        assert snapshot.clip("c1a") is snapshot.clips[1]
        assert snapshot.track("vt") is snapshot.tracks[0]
        assert snapshot.clips_on_track("at") == (snapshot.clips[1],)
        assert snapshot.source("aa", 1) is snapshot.sources[1]
        assert snapshot.clip("nope") is None
        assert snapshot.track("gone") is None
        assert snapshot.clips_on_track("gone") == ()
        assert snapshot.linked_clips("nope") == ()

    # the link and the relink each made new records; no snapshot shares one
    assert linked.clip("c1") is not base.clip("c1")
    assert ids(linked.linked_clips("c1a")) == ("c1", "c1a")  # project order
    assert linked.linked_clips("c1")[1] is linked.clips[1]
    assert base.linked_clips("c1") == (base.clips[0],)  # the old snapshot is unlinked
    assert moved.linked_clips("c1") == (moved.clips[0], moved.clips[1])
    assert relinked.source("va", 0) is relinked.sources[0]
    assert relinked.source("va", 0).end == F(200)
    assert moved.source("va", 0).end == F(100)
    # a sources-only relink shares the unchanged clips, and the index borrows them
    assert relinked.clips is moved.clips and relinked.clip("c1") is moved.clip("c1")

    # undo restores the earlier snapshot objects, and they still answer for themselves
    assert session.undo() is moved
    assert moved.clip("c1").output_start == F(30)
    assert moved.source("va", 0) is moved.sources[0] and moved.source("va", 0).end == F(100)
    assert session.undo() is linked
    assert linked.clip("c1").output_start == F(0)
    assert linked.clip("c1") is linked.clips[0]
    assert linked.clip("c1") is not moved.clip("c1")
    assert ids(linked.linked_clips("c1")) == ("c1", "c1a")
    assert relinked.clip("c1") is relinked.clips[0]  # the undone snapshot is intact


def test_video_point_winner_at_boundaries_gaps_and_stacks():
    p = tiny_project()
    known = (
        (F(0), "top1"),  # clip start is covered
        (F(4), "top1"),  # topmost enabled track wins over the overlapping vbot clip
        (F(19, 2), "top1"),  # just before the end
        (F(10), "low"),  # top1's end excluded; vtop's gap exposes vbot
        (F(14), None),  # low's end excluded; the disabled track stays black
        (F(16), "late"),
        (F(20), None),  # black beyond the last clip
    )
    for t, expected in known:
        winner = p.video_clip_at(t)
        assert winner == ref_video_clip_at(p, t)
        assert (winner.id if winner else None) == expected


def test_audio_clips_at_point_preserve_original_project_order():
    p = tiny_project()
    known = (
        (F(0), ("ad1",)),
        # project order, not time order; muted ("mut"), disabled ("off") and
        # orphan clips make no sound here
        (F(5), ("a2c", "ad1")),
        (F(6), ("a2c",)),  # ad1's end excluded
        (F(17, 2), ("a2c", "ad2")),  # two unmuted tracks sum
        (F(11), ("ad2",)),  # a2c's end excluded
        (F(12), ()),  # gap: silent
    )
    for t, expected in known:
        sounding = p.audio_clips_at(t)
        assert sounding == ref_audio_clips_at(p, t)
        assert ids(sounding) == expected


def test_interval_hits_boundaries_empty_ranges_and_track_filter():
    p = tiny_project()
    known = (
        # (start, end, track_id, expected ids)
        # today's zero-width window is not empty-matching: it is a point probe
        # matching every clip strictly containing 10 (recorded, not changed)
        (F(10), F(10), None, ("low", "a2c", "ad2", "hidden")),
        (F(10), F(10), "vtop", ()),  # top1 ends at 10, so it does not contain it
        # half-open touches exclude "low" (ends 14) and "late" (starts 16);
        # a disabled track's clip is still returned
        (F(14), F(16), None, ("hidden",)),
        (
            F(6),
            F(8),
            None,
            ("low", "top1", "a2c", "mut", "hidden", "orphan"),
        ),
        (F(6), F(8), "amut", ("mut",)),  # a muted track's clip is selectable
        (F(6), F(8), "aoff", ()),  # "off" [1,3) is outside the window
    )
    for start, end, track_id, expected in known:
        hits = p.clips_in_interval(start, end, track_id)
        assert hits == ref_clips_in_interval(p, start, end, track_id)
        assert ids(hits) == expected


# ------------------------------------------------------------ the fixtures


@pytest.mark.parametrize("size", sorted(project_scaling.SIZES))
def test_fixture_size_duration_and_nonoverlapping_same_track_clips(size: str):
    project = project_scaling.build_project(size)
    assert len(project.clips) == project_scaling.SIZES[size]
    assert project.output_end() == project_scaling.TWO_HOURS == F(7200)

    tracks = {track.id: track for track in project.tracks}
    registered = {(s.asset_id, s.stream_index): s for s in project.sources}
    by_track: dict[str, list[Clip]] = {}
    for clip in project.clips:
        track = tracks[clip.track_id]  # KeyError names any dangling clip
        stream = registered[(clip.asset_id, clip.stream_index)]
        assert stream.kind is track.kind
        assert stream.origin <= clip.source_in
        assert clip.source_out <= stream.end
        by_track.setdefault(clip.track_id, []).append(clip)
    assert len(by_track) == len(project.tracks)  # every track carries clips

    # one sort per track is the whole same-track overlap audit: after sorting,
    # an overlap can only sit between neighbours - no quadratic scan
    for clips_on_track in by_track.values():
        intervals = sorted((c.output_start, c.output_end) for c in clips_on_track)
        for (_start, previous_end), (next_start, _end) in itertools.pairwise(intervals):
            assert previous_end <= next_start
        # every track spans the full two hours with a positive gap after its
        # first clip, so cross-track overlap exists by construction
        assert intervals[0][0] == 0
        assert intervals[0][1] < intervals[1][0]
        assert intervals[-1][1] == project_scaling.TWO_HOURS


def test_fixture_seed_is_deterministic():
    first = project_scaling.build_project("1k")
    again = project_scaling.build_project("1k", seed=project_scaling.DEFAULT_SEED)
    other = project_scaling.build_project("1k", seed=project_scaling.DEFAULT_SEED + 1)
    assert first == again  # same seed: identical ids, placements and sources
    assert first.clips != other.clips  # a different seed moves the material
