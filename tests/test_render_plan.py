"""Pure render-plan tests: quantisation, stacking, gaps, fades, ranges, geometry.

The picture items are also checked against a second, deliberately slow answer
(:func:`ref_video_items`): every output frame is asked of the independent linear
winner scan from ``tests/test_query_reference.py`` and the frames are then coalesced
into items. That is the differential the boundary sweep in ``render/plan.py`` is
measured against — it never consults the planner.

The mix peak behind the overload warning gets the same treatment
(:func:`ref_peak_level`): every sampling point is asked of every contribution
again, with the half-open interval and the fade ramp spelled out in the reference
rather than imported from the planner or the domain envelope.
"""

import random
import sys
from dataclasses import replace
from fractions import Fraction
from itertools import pairwise
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "diagnostics"))

import project_scaling  # noqa: E402

from core_helpers import T25, T23976, ZERO, add_clip, make_base, video_source  # noqa: E402
from test_query_reference import ref_video_clip_at  # noqa: E402
from video_editor.core.commands import (  # noqa: E402
    AddClipCommand,
    RegisterSourceCommand,
    RemoveClipsCommand,
    SetFadesCommand,
    SetGainCommand,
    SetTrackEnabledCommand,
    SetTrackMutedCommand,
    validate_project,
)
from video_editor.core.model import (  # noqa: E402
    Clip,
    OutputSettings,
    Project,
    StreamSource,
    Track,
    TrackKind,
)
from video_editor.render.plan import (  # noqa: E402
    MAX_PICTURE_TICK,
    PictureSampling,
    Quantisation,
    RenderPlanError,
    VideoItem,
    _peak_level,
    build_plan,
    picture_chain_reaches_its_first_grid_point,
    picture_read_window,
    picture_sampling,
    picture_tempo,
    picture_tick,
    plan_geometry,
    round_half_up,
    seek_granularity,
    seek_is_reproducible,
)

F = Fraction


def two_video_tracks() -> Project:
    """Two video tracks (top, bottom) + one audio track, 25 fps / 48 kHz."""
    p = make_base()
    p = p.with_tracks(
        (
            Track("vtop", TrackKind.VIDEO, "Top"),
            Track("vbot", TrackKind.VIDEO, "Bottom"),
            Track("at", TrackKind.AUDIO, "A1"),
        )
    )
    return p


# ------------------------------------------------------------------ rounding


def test_round_half_up_is_exact_and_sign_safe():
    assert round_half_up(F(1, 2)) == 1
    assert round_half_up(F(3, 10)) == 0
    assert round_half_up(F(7, 10)) == 1
    assert round_half_up(F(-1, 2)) == 0  # -0.5 -> 0 (toward +inf), never -1
    assert round_half_up(F(-3, 4)) == -1
    assert round_half_up(F(5)) == 5


def test_the_render_range_boundary_snaps_forward_never_back():
    """Range question: a boundary at ``t`` moves up to the next frame time, never down."""
    q = Quantisation(F(25), 48000)
    for num in range(0, 200):
        t = F(num, 3)  # deliberately not frame aligned
        i = q.frame_index(t)
        offset = q.frame_time(i) - t
        assert 0 <= offset < F(1, 25), (t, i, offset)
        # the frame before it is the one that ends at or before t
        assert q.frame_time(i - 1) <= t
        s = q.sample_index(t)
        assert 0 <= q.sample_time(s) - t < F(1, 48000)


# -------------------------------------------------------------- empty ranges


def test_one_boundary_rule_names_and_counts_the_same_frame():
    """Naming a range boundary and counting a length are the same rounding: up.

    They used to differ (indices rounded half up, lengths rounded up), and the
    difference was observable: a composition 0.01 s long had *zero* frames for
    the exporter but a one-frame range for the preview, and a length of 1.005 s
    ended one frame past the last frame the export would write. One rule removes
    the contradiction; the cost is that a boundary never snaps backwards, so a
    clip edge moves forward by at most one frame. This is the **render range**
    rule; what a playhead shows is a separate question (see
    ``test_a_playhead_shows_the_frame_already_covering_it``).
    """
    quant = Quantisation(T25, 48000)
    assert quant.frame_index(F(1, 50)) == quant.frame_count(F(1, 50)) == 1
    assert quant.frame_index(F(1, 100)) == quant.frame_count(F(1, 100)) == 1
    assert quant.frame_index(F(1, 500)) == quant.frame_count(F(1, 500)) == 1
    assert quant.frame_index(F(2, 25)) == quant.frame_count(F(2, 25)) == 2
    assert quant.frame_count(F(0)) == 0 and quant.frame_index(F(0)) == 0
    assert quant.frame_count(F(-3)) == 0
    # counting a whole length equals the indices it spans
    assert quant.frame_count(F(7)) == quant.frame_index(F(7)) - quant.frame_index(F(0))
    assert quant.render_range_frames(F(0), F(7)) == (0, 175)
    assert quant.render_range_frames(F(1, 100), F(1, 100)) == (0, 0)
    # samples follow the same rule
    assert quant.sample_index(F(1, 100)) == 480 and quant.sample_count(F(1, 100)) == 480
    assert quant.sample_span(F(1), F(2)) == (48000, 96000)


# ------------------------------------------------ the render-range question


def test_the_render_range_boundary_emits_exactly_the_frames_it_spans():
    """Range question, hand-worked at 25 fps: [a,b) emits ceil(a*25)..ceil(b*25)-1.

    Every number here is worked out by hand from the definition, not read back
    from the planner: 0.01 s is a quarter of a frame but contains the frame time
    0.0; [0.001, 0.02) contains no frame time at all (both boundaries ceil to 1);
    ceil(1.5*25) = ceil(37.5) = 38 and ceil(3*25) = 75, so [1.5, 3) is 37 frames.
    """
    quant = Quantisation(T25, 48000)
    assert quant.render_range_frames(F(0), F(1, 100)) == (0, 1)
    assert quant.render_range_frames(F(1, 1000), F(2, 100)) == (1, 1)  # no frame
    assert quant.render_range_frames(F(3, 2), F(3)) == (38, 75)

    project = add_clip(two_video_tracks(), "a", "vtop", F(0), F(3))
    plan = build_plan(project, F(3, 2), F(3))
    assert plan.total_frames == 75 - 38 == 37
    item = plan.video_items[0]
    # the item starts at frame 38's own time and ends at frame 75's: 38..74
    assert (item.start_frame, item.frames) == (0, 37)
    assert (item.output_start, item.output_end) == (F(38, 25), F(3))

    # a subrange holding no frame plans no frames: nothing is padded in to fill it
    empty = build_plan(project, F(1, 1000), F(2, 100))
    assert empty.total_frames == 0 and empty.video_items == ()


def test_a_cut_at_a_third_of_a_second_switches_at_frame_index_nine():
    """Which clip owns a frame is the range question: ceil(1/3 * 25) = 9."""
    project = two_video_tracks()
    project = add_clip(project, "first", "vtop", F(0), F(1, 3))
    project = add_clip(project, "second", "vtop", F(1, 3), F(2, 3))
    plan = build_plan(project, F(0), F(1))
    quant = Quantisation(T25, 48000)
    assert plan.total_frames == 25
    owners = [plan.picture_at(quant.frame_time(i)).clip.id for i in range(plan.total_frames)]
    assert owners[:9] == ["first"] * 9
    assert owners[9:] == ["second"] * 16, "the cut does not switch at frame 9"


def test_a_clip_hidden_by_a_higher_enabled_track_never_wins_a_frame():
    """Stacking, muted/disabled tracks and gaps, stated per frame index.

    ``vtop`` stacks above ``vbot``. The clip below it must lose exactly the frames
    the clip above covers - ceil(1/3*25) = 9 to ceil(2/3*25) = 17 - and no others.
    """
    project = two_video_tracks()
    project = add_clip(project, "under", "vbot", F(0), F(1))
    project = add_clip(project, "over", "vtop", F(1, 3), F(1, 3))
    quant = Quantisation(T25, 48000)

    def owners_of(plan):
        """Which clip (or black) owns each global frame index of ``plan``."""
        owners = []
        for i in range(plan.total_frames):
            item = plan.picture_at(quant.frame_time(i))
            owners.append(item.clip.id if item is not None and item.clip else None)
        return owners

    plan = build_plan(project, F(0), F(1))
    owners = owners_of(plan)
    assert len(owners) == 25
    assert owners[:9] == ["under"] * 9
    assert owners[9:17] == ["over"] * 8
    assert owners[17:] == ["under"] * 8

    disabled = SetTrackEnabledCommand("vtop", False).apply(project)
    plan_off = build_plan(disabled, F(0), F(1))
    assert plan_off.total_frames == 25  # a toggle never shortens the output
    assert owners_of(plan_off) == ["under"] * 25

    gapped = two_video_tracks()
    gapped = add_clip(gapped, "left", "vtop", F(0), F(1, 3))
    gapped = add_clip(gapped, "right", "vtop", F(2, 3), F(1, 3))
    plan_gap = build_plan(gapped, F(0), F(1))
    owners_gap = owners_of(plan_gap)
    assert owners_gap[:9] == ["left"] * 9
    assert owners_gap[9:17] == [None] * 8  # the gap is black, not a hold of the last clip
    assert owners_gap[17:] == ["right"] * 8


# --------------------------------------------- the playhead-inspection question


def test_a_playhead_shows_the_frame_already_covering_it():
    """Inspection question, hand-worked at 25 fps: a playhead at t shows floor(t*25).

    This is *not* the range boundary. A playhead at 0.039 s is looking at the
    picture frame 0 laid down at 0.0 s and holds until 0.04 s; the ceil boundary
    would name frame 1, a picture that has not been shown yet.
    """
    quant = Quantisation(T25, 48000)
    assert quant.frame_at_playhead(F(39, 1000)) == 0  # floor(0.975)
    assert quant.frame_at_playhead(F(4, 100)) == 1  # floor(1.0): the next frame starts now

    for num in range(0, 200):
        t = F(num, 3)
        shown = quant.frame_at_playhead(t)
        assert quant.frame_time(shown) <= t < quant.frame_time(shown + 1), t
        # the two questions agree only when t is itself a frame time, and the
        # inspection answer is never later than the range boundary
        assert quant.frame_index(t) - shown == (0 if quant.frame_time(shown) == t else 1), t


def test_a_playhead_below_the_end_names_a_frame_the_composition_has():
    """A playhead one tick before the end must not ask for a nonexistent frame.

    A 0.08 s composition at 25 fps writes two frames, indices 0 and 1. The range
    boundary at 0.079 s is 2 - one past the last frame the export writes - while
    the frame actually covering 0.079 s is frame 1.
    """
    quant = Quantisation(T25, 48000)
    horizon = F(8, 100)
    first_frame, one_past_last = quant.render_range_frames(F(0), horizon)
    assert (first_frame, one_past_last) == (0, 2)
    for playhead in (F(79, 1000), horizon - F(1, 10**6)):
        assert quant.frame_at_playhead(playhead) == one_past_last - 1 == 1
        assert quant.frame_index(playhead) == one_past_last  # would name frame 2


def test_empty_project_yields_zero_length_plan():
    plan = build_plan(Project())
    assert plan.duration == 0
    assert plan.total_frames == 0 and plan.total_samples == 0
    assert plan.video_items == () and plan.audio_items == ()
    assert build_plan(Project(), F(5), F(5)).total_frames == 0


def test_range_beyond_content_is_black_silence_not_short():
    p = add_clip(make_base(), "v1", "vt", F(0), F(4))
    plan = build_plan(p, F(0), F(10))
    assert plan.total_frames == 250
    assert sum(i.frames for i in plan.video_items) == 250
    black = [i for i in plan.video_items if i.is_black]
    assert len(black) == 1 and black[0].start_frame == 100 and black[0].frames == 150


# ------------------------------------------------------------------- picture


def test_topmost_enabled_video_track_wins_per_frame():
    p = two_video_tracks()
    p = add_clip(p, "bottom", "vbot", F(0), F(10))
    p = add_clip(p, "top", "vtop", F(2), F(3))  # covers [2,5)
    plan = build_plan(p)
    assert plan.output_end == F(10)
    assert plan.video_items[0].clip.id == "bottom"
    assert plan.video_items[0].frames == 50  # [0,2) at 25 fps
    assert plan.video_items[1].clip.id == "top"
    assert plan.video_items[1].frames == 75  # [2,5)
    assert plan.video_items[2].clip.id == "bottom"
    assert plan.video_items[-1].start_frame == 125
    assert sum(i.frames for i in plan.video_items) == 250


def test_disabled_video_track_is_not_picture():
    p = two_video_tracks()
    p = add_clip(p, "top", "vtop", F(0), F(4))
    p = add_clip(p, "bottom", "vbot", F(0), F(4))
    p = SetTrackEnabledCommand("vtop", False).apply(p)
    plan = build_plan(p)
    # the top track is skipped, the next enabled track wins (core agrees)
    assert [i.clip.id for i in plan.video_items] == ["bottom"]
    assert p.video_clip_at(F(1)).id == "bottom"
    both_off = SetTrackEnabledCommand("vbot", False).apply(p)
    plan_off = build_plan(both_off)
    assert all(i.is_black for i in plan_off.video_items)
    assert both_off.video_clip_at(F(1)) is None
    assert sum(i.frames for i in plan_off.video_items) == plan_off.total_frames


def test_disabled_track_still_defines_output_length():
    p = two_video_tracks()
    p = add_clip(p, "keep", "vtop", F(0), F(4))
    p = add_clip(p, "gone", "vbot", F(0), F(9))
    p = SetTrackEnabledCommand("vbot", False).apply(p)
    plan = build_plan(p)
    assert plan.output_end == F(9)  # duration is not shifted by toggles
    assert plan.total_frames == 225


def test_gaps_between_clips_are_explicit_black():
    p = two_video_tracks()
    p = add_clip(p, "a", "vtop", F(0), F(2))
    p = add_clip(p, "b", "vtop", F(5), F(2))
    plan = build_plan(p)
    kinds = [(i.clip.id if i.clip else None, i.frames) for i in plan.video_items]
    assert kinds == [("a", 50), (None, 75), ("b", 50)]


def test_consecutive_frames_of_one_clip_are_merged():
    p = two_video_tracks()
    p = add_clip(p, "top", "vtop", F(0), F(4))
    p = add_clip(p, "other", "vbot", F(1, 3), F(1, 3))  # cuts a boundary inside
    plan = build_plan(p)
    assert len(plan.video_items) == 1
    assert plan.video_items[0].frames == 100


# ------------------------------------------------------------ quantisation


def test_non_frame_aligned_boundaries_use_global_indices():
    """1/3 s and 10/3 s at 25 fps: no per-segment rounding drift."""
    p = two_video_tracks()
    p = add_clip(p, "a", "vtop", F(0), F(1, 3))
    p = add_clip(p, "b", "vtop", F(1, 3), F(10, 3) - F(1, 3))
    plan = build_plan(p, F(0), F(10, 3))
    frames = [i.frames for i in plan.video_items]
    quant = Quantisation(F(25), 48000)
    # one rule for every boundary: each snaps forward to the frame that covers it
    assert sum(frames) == plan.total_frames == quant.frame_count(F(10, 3)) == 84
    # each boundary is within one frame of exact (always the frame after it), and
    # the indices are contiguous
    ends = [i.end_frame for i in plan.video_items]
    assert ends == sorted(set(ends))
    assert plan.video_items[0].end_frame == plan.video_items[1].start_frame
    for item in plan.video_items:
        assert F(0) <= quant.frame_time(item.start_frame) - item.output_start < F(1, 25)


def test_source_slices_follow_quantised_output_times():
    p = two_video_tracks()
    p = add_clip(p, "a", "vtop", F(0), F(4), rate=T23976)
    plan = build_plan(p)
    item = plan.video_items[0]
    assert item.source_start == F(0)
    # the item covers output [0,4) exactly -> source span is 4 * rate, and each
    # interior frame boundary is resolved from its quantised output time
    assert item.source_end == 4 * T23976
    at_frame_99 = item.clip.source_time_at(F(99, 25))
    assert at_frame_99 == F(99, 25) * T23976


def test_source_offset_of_stream_is_preserved():
    """A stream starting at 1.0 s asset-local keeps that origin in the slice."""
    p = Project()
    p = RegisterSourceCommand(
        StreamSource("off", 0, TrackKind.VIDEO, F(1), F(61), frame_rate=F(25))
    ).apply(p)
    p = p.with_tracks((Track("vt", TrackKind.VIDEO, "V1"),))
    p = AddClipCommand("off", 0, "vt", F(0), source_in=F(1), source_out=F(11)).apply(p)
    plan = build_plan(p)
    item = plan.video_items[0]
    assert item.source_start == F(1)
    assert item.source_end == F(11)


# ---------------------------------------------------------------- render range


def test_range_starting_mid_clip_trims_source_slice_exactly():
    p = two_video_tracks()
    p = add_clip(p, "a", "vtop", F(0), F(10), source_in=F(30))
    plan = build_plan(p, F(4), F(6))
    assert plan.total_frames == 50
    item = plan.video_items[0]
    assert item.start_frame == 0 and item.frames == 50
    assert item.source_start == F(34) and item.source_end == F(36)


def test_range_excludes_material_outside_it():
    p = two_video_tracks()
    p = add_clip(p, "early", "vtop", F(0), F(2))
    p = add_clip(p, "late", "vtop", F(8), F(2))
    plan = build_plan(p, F(3), F(8))
    assert plan.video_items[0].is_black
    assert all(i.clip is None for i in plan.video_items)
    assert plan.total_frames == 125


def test_invalid_ranges_rejected():
    p = two_video_tracks()
    with pytest.raises(RenderPlanError, match="non-negative"):
        build_plan(p, F(-1), F(5))
    with pytest.raises(RenderPlanError, match="before its start"):
        build_plan(p, F(5), F(4))


# -------------------------------------------------------------------- audio


def test_all_unmuted_audio_tracks_contribute_simultaneously():
    p = make_base()  # tracks vt + at
    p = p.with_tracks((*p.tracks, Track("at2", TrackKind.AUDIO, "A2")))
    p = add_clip(p, "a1", "at", F(0), F(6), asset="aa", stream=1)
    p = add_clip(p, "a2", "at2", F(2), F(6), asset="aa", stream=1)
    plan = build_plan(p)
    both = plan.audio_at(F(3))
    assert {i.clip.id for i in both} == {"a1", "a2"}
    assert plan.audio_at(F(1))[0].clip.id == "a1"
    assert plan.audio_at(F(7))[0].clip.id == "a2"
    assert plan.audio_at(F(8)) == ()  # past the last clip: silence
    assert plan.total_samples == 8 * 48000
    assert plan.output_end == F(8)
    # a hole between two contributions is still counted in total_samples
    p2 = RemoveClipsCommand(("a2",)).apply(p)
    p2 = add_clip(p2, "a3", "at2", F(7), F(2), asset="aa", stream=1)  # hole at [6,7)
    plan2 = build_plan(p2)
    assert plan2.audio_at(F(5))[0].clip.id == "a1"
    assert plan2.audio_at(F(13, 2)) == ()  # 6.5 s: the hole
    assert plan2.audio_at(F(15, 2))[0].clip.id == "a3"  # 7.5 s
    assert plan2.total_samples == 9 * 48000


def test_muted_track_excluded_but_length_kept():
    p = make_base()
    p = add_clip(p, "v1", "vt", F(0), F(8))
    p = add_clip(p, "a1", "at", F(0), F(4), asset="aa", stream=1)
    p = SetTrackMutedCommand("at", True).apply(p)
    plan = build_plan(p)
    assert plan.audio_items == ()
    assert plan.output_end == F(8) and plan.total_samples == 8 * 48000


def test_audio_sample_extent_is_contiguous_and_exact():
    p = make_base()
    p = add_clip(p, "a1", "at", F(0), F(1, 3), asset="aa", stream=1)
    p = add_clip(p, "a2", "at", F(1, 3), F(2, 3), asset="aa", stream=1)
    plan = build_plan(p, F(0), F(1))
    first, second = plan.audio_items
    assert first.end_sample == second.start_sample
    assert second.end_sample <= plan.total_samples


def test_fade_anchors_are_absolute_across_chunk_splits():
    """Chunked rendering must not restart or truncate a fade ramp."""
    p = make_base()
    p = add_clip(p, "a1", "at", F(0), F(10), asset="aa", stream=1)
    p = SetFadesCommand("a1", F(0), F(4)).apply(p)  # fade out over [6,10)
    whole = build_plan(p)
    chunk = build_plan(p, F(7), F(9))
    item = chunk.audio_items[0]
    assert item.clip.fade_out == F(4)
    assert item.clip.output_end == F(10)  # absolute anchor survives
    assert item.level_at(F(8)) == F(1, 2)  # same level as in the whole plan
    assert whole.audio_items[0].level_at(F(8)) == item.level_at(F(8))
    assert item.source_start == F(7) and item.source_end == F(9)


def test_gain_and_envelope_levels_match_domain_definition():
    p = make_base()
    p = add_clip(p, "a1", "at", F(0), F(4), asset="aa", stream=1)
    p = SetGainCommand("a1", F(1, 2)).apply(p)
    p = SetFadesCommand("a1", F(2), F(0)).apply(p)
    plan = build_plan(p)
    item = plan.audio_items[0]
    assert item.level_at(F(0)) == 0
    assert item.level_at(F(1)) == F(1, 4)  # half through a 2 s fade-in at 0.5 gain
    assert item.level_at(F(3)) == F(1, 2)


def test_overload_is_reported_not_hidden():
    p = make_base()
    p = p.with_tracks((*p.tracks, Track("at2", TrackKind.AUDIO, "A2")))
    p = add_clip(p, "a1", "at", F(0), F(4), asset="aa", stream=1)
    p = add_clip(p, "a2", "at2", F(0), F(4), asset="aa", stream=1)
    p = SetGainCommand("a1", F(3, 2)).apply(p)
    p = SetGainCommand("a2", F(3, 2)).apply(p)
    plan = build_plan(p)
    assert any("full scale" in w for w in plan.warnings)
    assert plan.peak_audio_level(F(2)) == F(3)


# ------------------------------------------------------------- failure paths


def test_unregistered_stream_is_refused():
    p = make_base()
    p = p.with_tracks((Track("vt", TrackKind.VIDEO, "V1"),))
    p = p.with_clips(
        (*p.clips, Clip("ghost", "nope", 7, "vt", F(0), F(5), F(0)))
    )
    with pytest.raises(RenderPlanError, match="not registered"):
        build_plan(p)


def test_unknown_bounds_stream_is_refused():
    p = Project()
    p = RegisterSourceCommand(StreamSource("bad", 0, TrackKind.VIDEO, F(0), None)).apply(p)
    p = p.with_tracks((Track("vt", TrackKind.VIDEO, "V1"),))
    # illegal to create through a command, so inject it to test the planner too
    p = p.with_clips((Clip("c", "bad", 0, "vt", F(0), F(10), F(0)),))
    with pytest.raises(RenderPlanError, match="bounds are"):
        build_plan(p)


def test_kind_mismatch_is_refused():
    p = make_base()
    p = p.with_clips((Clip("c", "aa", 1, "vt", F(0), F(5), F(0)),))
    with pytest.raises(RenderPlanError, match="audio stream on a video track"):
        build_plan(p)


def test_conservative_stream_end_is_warned():
    p = Project()
    p = RegisterSourceCommand(
        StreamSource("ts", 0, TrackKind.VIDEO, F(0), F(60), conservative_end=True,
                     frame_rate=F(25))
    ).apply(p)
    p = p.with_tracks((Track("vt", TrackKind.VIDEO, "V1"),))
    p = AddClipCommand("ts", 0, "vt", F(0), source_in=F(0), source_out=F(60)).apply(p)
    plan = build_plan(p)
    assert any("upper bound" in w for w in plan.warnings)
    # a clip that stops short of the uncertain end needs no warning
    p2 = RemoveClipsCommand(tuple(c.id for c in p.clips)).apply(p)
    p2 = AddClipCommand("ts", 0, "vt", F(0), source_in=F(0), source_out=F(30)).apply(p2)
    assert build_plan(p2).warnings == ()


def test_a_video_slice_past_the_recorded_end_is_refused_in_picture_terms():
    """The refusal is the same rule as sound, worded for what picture would do.

    Bounds from ``make_identity_offset`` (TASK_12e, measured): material runs
    5/2 .. 13/2 s. A clip that ends exactly at the recorded end is legal even
    though that end is only a container bound - asking for 15/2 wants a second of
    picture that is not there, and the graph's only way to fill it would be to
    hold one frame, so the plan refuses and says which.
    """
    p = Project()
    p = RegisterSourceCommand(
        StreamSource("off", 0, TrackKind.VIDEO, F(5, 2), F(13, 2), conservative_end=True,
                     frame_rate=F(25))
    ).apply(p)
    p = p.with_tracks((Track("vt", TrackKind.VIDEO, "V1"),))
    p = AddClipCommand("off", 0, "vt", F(0), source_in=F(7, 2), source_out=F(13, 2)).apply(p)
    assert build_plan(p).total_frames == 75  # 3 source seconds at 25 fps, to the end

    # a clip this far past the end cannot be created through a command, so the
    # planner's own guard is exercised the way a stale project file would
    broken = p.with_clips((Clip("late", "off", 0, "vt", F(7, 2), F(15, 2), F(0)),))
    with pytest.raises(RenderPlanError, match="hold the stream's last picture"):
        build_plan(broken)


def test_an_audio_slice_past_the_recorded_end_is_refused_in_silence_terms():
    """The sound half of the same guard still names invented silence, not frames."""
    p = make_base()
    p = p.with_clips((Clip("late", "aa", 1, "at", F(0), F(101), F(0)),))
    with pytest.raises(RenderPlanError, match="replace that much of the clip with silence"):
        build_plan(p)


# ------------------------------------------------------------ long timeline


def test_two_hour_project_plans_exactly():
    fps = F(30000, 1001)
    p = Project(output=OutputSettings(1280, 720, fps, 48000, "stereo"))
    p = RegisterSourceCommand(
        StreamSource("va", 0, TrackKind.VIDEO, F(0), F(80000), frame_rate=fps)
    ).apply(p)
    p = p.with_tracks(
        (
            Track("vtop", TrackKind.VIDEO, "Top"),
            Track("vbot", TrackKind.VIDEO, "Bottom"),
            Track("at", TrackKind.AUDIO, "A1"),
        )
    )
    for k in range(200):  # back-to-back 36 s clips: 2 hours
        p = add_clip(p, f"c{k}", "vtop", F(k * 36), F(36))
    plan = build_plan(p)
    assert plan.output_end == F(7200)
    # the same single rule at either end of a two-hour timeline: the frame that
    # covers each boundary, never a per-segment rounding
    assert plan.total_frames == Quantisation(fps, 48000).frame_count(F(7200)) == 215785
    assert sum(i.frames for i in plan.video_items) == plan.total_frames
    assert len(plan.video_items) == 200
    last = plan.video_items[-1]
    assert last.end_frame == plan.total_frames


# ------------------------------------------------------- geometry scaling (preview path)


def test_geometry_scale_changes_picture_size_only():
    project = add_clip(add_clip(make_base(), "v1", "vt", F(0), F(2)), "v2", "vt", F(2), F(2))
    full = build_plan(project, F(0), F(4))
    half = build_plan(project, F(0), F(4), geometry_scale=F(1, 2))
    # geometry comes from the project's output settings (1920x1080 here), not from
    # the 128x96 asset, and the scale halves that and nothing else
    assert (full.width, full.height) == (1920, 1080)
    assert (half.width, half.height) == (960, 540)
    assert half.total_frames == full.total_frames
    assert half.total_samples == full.total_samples
    assert half.quantisation == full.quantisation
    assert [(i.start_frame, i.frames, i.source_start, i.source_end) for i in half.video_items] == [
        (i.start_frame, i.frames, i.source_start, i.source_end) for i in full.video_items
    ]
    assert half.audio_items == full.audio_items


def test_preview_and_export_resolve_the_same_picture_per_frame():
    project = add_clip(add_clip(make_base(), "a", "vt", F(0), F(2)), "b", "vt", F(2), F(2))
    full = build_plan(project, F(0), F(4))
    small = build_plan(project, F(0), F(4), geometry_scale=F(1, 4))
    for t in (F(0), F(199999, 100000), F(2), F(3, 2), F(4) - F(1, 25)):
        assert small.picture_at(t).clip.id == full.picture_at(t).clip.id, t
    assert small.warnings == full.warnings


def test_odd_output_sizes_become_even_and_say_so():
    project = make_base()
    project = replace(project, output=OutputSettings(333, 222, T23976, 48000, "stereo"))
    plan = build_plan(project, F(0), F(1))
    assert (plan.width, plan.height) == (332, 222)
    assert any("even dimensions" in w for w in plan.warnings), plan.warnings


def test_geometry_scale_has_a_floor_and_must_be_positive():
    project = make_base()
    plan = build_plan(project, F(0), F(1), geometry_scale=F(1, 1000))
    assert (plan.width, plan.height) == (16, 16)
    for bad in (F(0), F(-1, 2)):
        with pytest.raises(RenderPlanError, match=r"scale .* must be positive"):
            build_plan(project, F(0), F(1), geometry_scale=bad)


def test_invalid_geometry_is_refused_not_guessed():
    with pytest.raises(ValueError, match=r"dimensions must be positive"):
        OutputSettings(0, 720, F(25), 48000, "stereo")  # the model guards first
    with pytest.raises(RenderPlanError, match=r"Output size .* must be positive"):
        plan_geometry(0, 720)
    with pytest.raises(RenderPlanError, match=r"scale .* must be positive"):
        plan_geometry(640, 360, F(-1))


def test_scaled_odd_dimensions_round_half_up_then_to_even():
    width, height, warning = plan_geometry(1001, 1001, F(1, 2))
    assert (width, height) == (500, 500)  # 500.5 -> 501 -> 500, documented
    assert warning is not None and "500x500" in warning and "even dimensions" in warning

    width, height, warning = plan_geometry(1280, 720, F(1, 3))
    assert (width, height) == (426, 240)  # 426.67 -> 427 -> 426
    assert warning is not None and "426x240" in warning

    assert plan_geometry(1280, 720, F(1, 4)) == (320, 180, None)  # exact: no warning


# ------------------------------------------------- picture sampling: exact placement


TICK = F(1, 1000)  # a millisecond-based container, like the diagnostic's Matroska


def picture_project(
    source_in: F, source_out: F, rate: F, out_start: F = ZERO
) -> Project:
    """One video clip on one track, nothing else, for sampling questions."""
    p = Project()
    p = RegisterSourceCommand(
        StreamSource("va", 0, TrackKind.VIDEO, F(0), F(20), frame_rate=T25,
                     width=128, height=96, stream_position=0)
    ).apply(p)
    p = p.with_tracks((Track("vt", TrackKind.VIDEO, "V1"),))
    return AddClipCommand(
        "va", 0, "vt", out_start, source_in=source_in, source_out=source_out,
        rate=rate, clip_id="c",
    ).apply(p)


def test_a_fractional_tempo_is_placed_on_whole_filter_ticks():
    """Hand-worked on the reviewer's join case: [1/3, 6) at 25/24, 25 fps out.

    The seek cannot land on 1/3 (not a whole millisecond), so it starts at 334/1000
    and the grid's first point sits 1/1500 s before it. On the tempo-scaled axis
    that is ``(1/3 - 334/1000) / (25/24) = -1/1500 * 24/25 = -2/3125`` seconds, and
    a picture's own timestamp retimed by 24/25 is a whole number of
    ``1/25000``-second ticks - the tick the chain moves to - so both the stamps and
    the grid phase are whole ticks and nothing is quantised before the choice.
    """
    p = picture_project(F(1, 3), F(6), F(25, 24))
    plan = build_plan(p, F(0), F(136, 25))
    item = plan.video_items[0]
    sampling = picture_sampling(item.clip, item, T25, time_base=TICK)
    assert sampling.seek_source == F(334, 1000)
    assert sampling.tick == F(1, 25000)
    assert sampling.grid_start == F(-2, 3125)  # -0.00064 s on the tempo-scaled axis
    # that phase in ticks of 1/25000: -2/3125 * 25000 = -16, exactly
    assert sampling.phase == -16
    assert sampling.anchored and item.frames == 136


def test_a_range_of_the_same_clip_keeps_the_same_sampling_and_tick():
    """The join defect, stated as an arithmetic property of the plan.

    The second half of the same clip starts at output 68/25 s, so its first
    sampling time is ``1/3 + 68 * (1/24) = 19/6`` s and its seek - a whole
    container tick at or before ``19/6 - 1/4`` - is 2916/1000 s. The phase is then
    ``(19/6 - 2916/1000) * 24/25`` seconds, i.e. ``94/375 * 24/25``, which in ticks
    of 1/25000 is ``94/375 * 24000 = 6016``: the same tick, an exact phase, and the
    same pairing of picture to grid point as the whole render.
    """
    p = picture_project(F(1, 3), F(6), F(25, 24))
    whole_plan = build_plan(p, F(0), F(136, 25))
    part_plan = build_plan(p, F(68, 25), F(136, 25))
    whole = picture_sampling(whole_plan.video_items[0].clip, whole_plan.video_items[0],
                             T25, time_base=TICK)
    part = picture_sampling(part_plan.video_items[0].clip, part_plan.video_items[0],
                            T25, time_base=TICK)
    assert part.sample_start == F(19, 6) and part.seek_source == F(2916, 1000)
    assert part.tick == whole.tick == F(1, 25000)
    assert part.phase == 6016
    # the two grids name the same source instants for the same global frames: the
    # whole item's frame 68 is the range item's frame 0
    assert part.sample_time(0) == whole.sample_time(68)
    assert part.sample_time(30) == whole.sample_time(98)


def test_every_picture_timestamp_stays_whole_on_the_chosen_tick():
    """Exactness for any real timestamp in the window, not just the one checked.

    A picture ``n`` container ticks after 0, retimed by the clip's tempo and placed
    relative to the seek, must land on a whole fine tick - otherwise ``setpts``
    truncates it and the neighbouring picture can win the grid point. Checked for
    tick counts whose remainders modulo the tempo's denominator cover the cases a
    real stream produces.
    """
    for rate, base in ((F(25, 24), TICK), (F(24, 25), TICK), (F(4), TICK),
                       (F(1000, 1001), TICK), (F(25, 24), F(1, 12800)),
                       (F(1), F(1, 12800))):
        p = picture_project(F(1, 3), F(6), rate)
        item = build_plan(p, F(0), F(6)).video_items[0]
        sampling = picture_sampling(item.clip, item, T25, time_base=base)
        assert sampling.tick is not None, (rate, base)
        for ticks in (0, 1, 2, 7, 37, 999, 1001, 4999):
            stamp = (ticks * base - sampling.seek_source) / rate / sampling.tick
            assert stamp.denominator == 1, (rate, base, ticks, stamp)
        phase = (sampling.sample_start - sampling.seek_source) / rate / sampling.tick
        assert phase.denominator == 1 and phase == sampling.phase


def test_picture_tick_refuses_arithmetic_it_cannot_do_exactly():
    """Two bounds, both stated, both checked rather than assumed.

    A tick may not be finer than :data:`~video_editor.render.plan.MAX_PICTURE_TICK`,
    and the expression may not form a product above what a ``double`` holds exactly.
    Either way the answer is ``None``: the chain falls back and says so, rather than
    quietly quantising the tempo to the container's grid.
    """
    assert picture_tick(F(25, 24), None, F(1, 3), F(334, 1000), F(6)) is None
    # a phase that is a 1/50021 of a container tick would need 25 * 50021 * 1000 =
    # 1_250_525_000 ticks per second, over the cap
    assert picture_tick(F(25, 24), TICK, F(1, 3) + F(1, 50021), F(1, 3), F(6)) is None
    # a span so long that the stamps themselves would exceed what a double holds
    # exactly as ``PTS * b``: 10**11 s at 25000 ticks/s times 24 is 6*10**19
    assert picture_tick(F(25, 24), TICK, F(1, 3), F(334, 1000), F(10) ** 11) is None
    # a feature-length title on the same tick is not: 10**4 s is 6*10**12
    assert picture_tick(F(25, 24), TICK, F(1, 3), F(334, 1000), F(10) ** 4) == F(1, 25000)
    # and the ordinary case is not refused
    assert picture_tick(F(25, 24), TICK, F(1, 3), F(334, 1000), F(6)) == F(1, 25000)


def test_reading_bound_covers_the_slice_and_the_slice_is_half_open():
    """With the exact chain the bound is generous; the slice itself is not guessed.

    ``-t`` decides a bound in floating-point seconds, so the plan lets it sit a
    whole tick outside the slice and lets the chain's ``select`` do the deciding:
    the last legal picture is a timestamp strictly inside ``[source_in,
    source_out)``, and the one at ``source_out`` is not.
    """
    p = picture_project(F(1, 3), F(6), F(25, 24))
    item = build_plan(p, F(0), F(136, 25)).video_items[0]
    sampling = picture_sampling(item.clip, item, T25, time_base=TICK)
    assert sampling.tick is not None
    # the last sampling time plus one step would pass 6 s, so the slice ends there
    assert sampling.read_source_end == F(6) + TICK
    upper = (item.clip.source_out - sampling.seek_source) / sampling.tick
    assert upper.denominator == 1 and upper == 141650  # 6 - 334/1000 s in 1/25000
    # a whole render and a range agree on that bound's meaning even though their
    # seeks differ: the same picture is the last legal one
    part_plan = build_plan(p, F(68, 25), F(136, 25))
    part = picture_sampling(part_plan.video_items[0].clip, part_plan.video_items[0],
                            T25, time_base=TICK)
    assert part.tick == sampling.tick
    assert (item.clip.source_out - part.seek_source) / part.tick == 77100  # 6 - 2.916 s


def test_measured_picture_evidence_replaces_the_nominal_preroll():
    """The first grid point shows the last picture at or before its sampling time.

    Hand-worked on the second half of ``[1/3, 6)`` at 25/24: its first sampling
    time is ``19/6`` s, so a stream whose measured picture at or before that is
    3.15 s only needs reading from 3.149 s - one container tick before the picture
    the grid actually shows - instead of the nominal quarter second back to
    2.916 s. The sampling times, the step and the tick are untouched: only how much
    is decoded, and no estimated frame spacing.
    """
    p = picture_project(F(1, 3), F(6), F(25, 24))
    item = build_plan(p, F(68, 25), F(136, 25)).video_items[0]
    nominal = picture_sampling(item.clip, item, T25, time_base=TICK)
    measured = picture_sampling(item.clip, item, T25, time_base=TICK,
                                previous_frame=F(3150, 1000))
    assert nominal.seek_source == F(2916, 1000)  # the nominal preroll
    assert measured.seek_source == F(3150, 1000) - TICK  # one tick before the picture
    assert measured.sample_start == nominal.sample_start == F(19, 6)
    assert measured.sample_step == nominal.sample_step == F(1, 24)
    assert measured.tick == nominal.tick == F(1, 25000)
    # exactness survives the different seek: (19/6 - 3149/1000) * 24/25 = 53/3125 s,
    # which is 424 ticks of 1/25000
    assert measured.phase == 424 and nominal.phase == 6016
    for sampling in (nominal, measured):
        phase = (sampling.sample_start - sampling.seek_source) / F(25, 24) / sampling.tick
        assert phase.denominator == 1, sampling


def test_evidence_outside_the_slice_does_not_read_outside_it():
    """A clip may not sample material before ``source_in``, measured or not."""
    p = picture_project(F(2), F(6), F(25, 24))
    item = build_plan(p, F(0), F(4)).video_items[0]
    measured = picture_sampling(item.clip, item, T25, time_base=TICK,
                                previous_frame=F(19, 10))  # before source_in
    assert measured.seek_source == F(2)  # the slice edge, not the picture outside it
    assert measured.read_source_end > F(2)


def test_a_fine_container_tick_is_proved_from_the_pictures_the_window_really_holds():
    """Hand-worked: container tick 1/50000000, tempo 1000/1001, 25 fps out.

    The measured fixture behind these numbers (``media_fixtures
    .make_identity_fine_timescale``) has 150 pictures at ``n/25`` s, so its pictures
    are 2,000,000 container ticks apart. Item: clip ``[1, 6)`` at 1000/1001 on 25 fps
    output, first sampling time ``6001/1001`` s, seek ``5.745004`` s (see the seek test
    below: the point ``-ss`` reproduces exactly), reading window ending just before 6 s.

    Rule 1 - the tick that is exact whatever the stamps are - needs the container tick
    expanded by ``a`` = 1000: 50,000,000,000 filter ticks per second, past
    ``MAX_PICTURE_TICK`` and past what an FFmpeg ``AVRational`` denominator can hold.

    Rule 2 - proved against the stamps in the window - needs no expansion at all:

    * the grid's phase, with the tempo's denominator applied, is
      ``(6001/1001 - 5745004/1000000) * 1001 * 50_000_000
       = 300_050_000_000 - 287_537_450_200 = 12_512_549_800`` - already whole;
    * a picture at ``n/25`` differs from that sampling time by
      ``(n/25 - 6001/1001) * 1001 * 50_000_000 = n*2_002_000_000 - 300_050_000_000``,
      which divides by ``a`` = 1000 for every ``n``.

    So the exact tick is the container's own, and the retimed counter of the last
    picture is hand-worked independently below.
    """
    fine = F(1, 50_000_000)
    sample_start = F(6001, 1001)
    seek = F(5745004, 1_000_000)
    read_end = F(6) - F(1, 100_000_000)
    stamps = tuple(F(n, 25) for n in range(144, 150))

    stamp_free, reason = picture_tempo(F(1000, 1001), fine, sample_start, seek, read_end)
    assert stamp_free is None, "no stamp-independent tick fits this container"
    assert "1/50000000000" in reason and "MAX_PICTURE_TICK" in reason, reason

    tempo, why = picture_tempo(F(1000, 1001), fine, sample_start, seek, read_end, stamps)
    assert why is None and tempo is not None
    assert tempo.tick == fine, "the container's own tick is already exact here"
    assert tempo.divisor == 1000 and tempo.scale == 1001
    assert tempo.offset == 12_512_549_800, (
        "hand-worked phase above; the chain subtracts this from PTS*1001"
    )
    assert not tempo.factored and tempo.phase is None, (
        "only the difference of picture and grid point divides, so the tempo cannot be "
        "written as a separate phase term"
    )
    # the arithmetic the chain will actually do, for the picture the last frame holds
    for stamp in stamps:
        counter = int((stamp - seek) / fine)
        assert (counter * tempo.scale - tempo.offset) % tempo.divisor == 0, stamp
    last = int((F(149, 25) - seek) / fine)
    assert (last * tempo.scale - tempo.offset) // tempo.divisor == -1_752_000, (
        "hand-worked: (149/25 - 6001/1001) * 1001 * 50_000_000 / 1000 = -35.04 * 50_000"
    )

    # the same conclusion from a different seek: the rule is about pictures and the
    # grid, not about how far back the reading window reaches
    other = F(5959999, 1_000_000)
    again, why_again = picture_tempo(F(1000, 1001), fine, sample_start, other, read_end,
                                     stamps)
    assert why_again is None and again.tick == tempo.tick
    assert again.offset == int((sample_start - other) * 1001 * 50_000_000)
    for stamp in stamps:
        first = int((stamp - seek) / fine) * tempo.scale - tempo.offset
        second = int((stamp - other) / fine) * again.scale - again.offset
        assert first // tempo.divisor == second // again.divisor, stamp


def test_a_tempo_whose_measured_stamps_also_need_an_impossible_tick_is_refused_by_name():
    """The refusal says which numbers failed, on the same fixture and window."""
    fine = F(1, 50_000_000)
    tempo, reason = picture_tempo(
        F(1001, 1000), fine, F(6001, 1001), F(5745004, 1_000_000),
        F(6) - F(1, 100_000_000), tuple(F(n, 25) for n in range(144, 150)),
    )
    assert tempo is None
    # a = 1001 and the grid's phase carries a denominator of 1001 of its own, so the
    # expansion demanded is 1001 * 1001 = 1,002,001 container ticks: 50,100,050,000,000
    # filter ticks per second
    assert "1/50100050000000" in reason, reason
    assert "expanded 1002001 times" in reason, reason
    assert 1 / fine * 1_002_001 > MAX_PICTURE_TICK, (
        "the bound the refusal quotes is the one that was hit"
    )


def test_a_seek_is_moved_to_a_point_ffmpeg_puts_the_timestamps_back_on():
    """Measured on both sides, on both kinds of container grid.

    ``-ss`` carries a whole number of microseconds and the container grid is applied on
    top of that. On an MP4 with tick ``1/12800`` a seek of ``9601/12800`` s (not a whole
    microsecond) rebases by exactly that: the truncation loses less than half a tick, so
    the grid restores it. On a ``1/50000000`` stream a seek of 5.74500498 s rebases by
    5.745004 s - 49 container ticks away - so the plan's grid would sit where the stamps
    do not.
    """
    fine = F(1, 50_000_000)
    assert not seek_is_reproducible(F(574500498, 100_000_000), fine)
    assert seek_is_reproducible(F(5745004, 1_000_000), fine)
    assert seek_is_reproducible(F(9601, 12800), F(1, 12800))
    assert seek_granularity(fine) == F(1, 1_000_000)
    assert seek_granularity(F(1, 12800)) == F(1, 1600), (
        "1/1600 s is 8 ticks of 1/12800 and 625 microseconds: the coarsest point that "
        "is a whole number of both"
    )


def test_the_reading_window_of_a_fine_stream_starts_where_the_stamps_land():
    """The plan does not read a tick-aligned point FFmpeg would answer somewhere else."""
    p = picture_project(F(1), F(6), F(1000, 1001))
    # the one-frame range is global output 125: source 6001/1001 s, the item whose
    # reading window reaches back from there
    item = build_plan(p, F(125, 25), F(126, 25)).video_items[0]
    fine = F(1, 50_000_000)
    window = picture_read_window(item.clip, item, T25, fine)
    assert window.seek_source == F(5745004, 1_000_000), (
        "a whole number of container ticks (287250200 of them) and a whole number of "
        "microseconds: the point -ss actually rebases by"
    )
    assert (window.seek_source * 10**6).denominator == 1
    assert int(window.seek_source / fine) == 287_250_200
    assert seek_is_reproducible(window.seek_source, fine)
    assert window.anchored
    # one implementation, one answer: the plan's window is the one the helper names
    sampling = picture_sampling(item.clip, item, T25, time_base=fine)
    assert (sampling.seek_source, sampling.read_source_end, sampling.anchored) == (
        window.seek_source, window.read_source_end, True
    )
    # a measured previous frame moves it, and the moved point is still reproducible
    with_previous = picture_sampling(item.clip, item, T25, time_base=fine,
                                     previous_frame=F(149, 25))
    assert with_previous.seek_source == F(5959999, 1_000_000)  # 149/25 - one tick
    assert seek_is_reproducible(with_previous.seek_source, fine)


def test_the_approximate_chain_is_refused_only_past_its_measured_reach():
    """The measured boundary of the approximate chain, row for row.

    Six arrivals with their last at ``149/25`` s, the reading window
    ``-ss 5.745004 -t 0.254996`` of the fine fixture; the grid's first sampling time is
    moved past that last picture. In output-frame units the step is
    ``rate / frame_rate = 40/1001`` s. Measured with plain FFmpeg (the chain written by
    hand, output decoded and counted): at the last arrival and up to ``+0.62`` frame
    periods the chain writes 7 pictures; from ``+0.63`` periods it writes **none**. The
    rule's ``5/8`` sits inside that transition, so the rows below are the measured
    answers, not the rule's own output.
    """
    rate = F(1000, 1001)
    period = rate / T25  # 40/1001 s of the source axis, one output frame
    stamps = tuple(F(n, 25) for n in range(144, 150))
    for past, expected in (
        (F(0), True),  # 0.00 periods, measured 7 pictures
        (F(62, 100) * period, True),  # 0.62 periods, measured 7 pictures
        (F(24, 1001), True),  # 0.60 periods, measured 7 pictures
        (F(63, 100) * period, False),  # 0.63 periods, measured 0 pictures
        (F(26, 1001), False),  # 0.65 periods, measured 0 pictures
        (F(2, 3) * period, False),  # 0.67 periods
        (F(28, 1001), False),  # 0.70 periods, measured 0 pictures
        (F(1, 10), False),  # 2.5 periods
    ):
        sample_start = F(149, 25) + past
        sampling = PictureSampling(
            seek_source=F(5745004, 1_000_000),
            read_source_end=F(6),
            sample_start=sample_start,
            sample_step=rate / T25,
            grid_start=(sample_start - F(5745004, 1_000_000)) / rate,
            anchored=True,
            head_held=False,
            head_gap=0,
            tail_held=True,
            window_pictures=stamps,
        )
        assert picture_chain_reaches_its_first_grid_point(sampling) is expected, past

    # the boundary itself is exact arithmetic: 0.62 in, 0.63 out
    assert picture_chain_reaches_its_first_grid_point(
        PictureSampling(
            seek_source=F(5745004, 1_000_000), read_source_end=F(6),
            sample_start=F(149, 25) + F(5, 8) * period, sample_step=period,
            grid_start=ZERO, anchored=True, head_held=False, head_gap=0,
            tail_held=True, window_pictures=stamps,
        )
    ) is False, "5/8 of a period is the first lag the rule refuses, above 0.63 measured"

    # nothing measured at all is not an answer in either direction
    unmeasured = PictureSampling(
        seek_source=F(5745004, 1_000_000), read_source_end=F(6),
        sample_start=F(149, 25) + F(1), sample_step=rate / T25, grid_start=F(0),
        anchored=True, head_held=False, head_gap=0, tail_held=True,
    )
    assert picture_chain_reaches_its_first_grid_point(unmeasured) is None

    # and a picture outside the window is not material the chain could have shown
    outside = PictureSampling(
        seek_source=F(6), read_source_end=F(6) + F(1, 1000),
        sample_start=F(6), sample_step=rate / T25, grid_start=F(0),
        anchored=True, head_held=False, head_gap=0, tail_held=True,
        window_pictures=stamps,
    )
    assert picture_chain_reaches_its_first_grid_point(outside) is False


# --------------------------------------- picture items vs a frame-by-frame reference

#: seeds of :func:`seeded_video_project`, and the windows asked of the TASK_24 1k
#: scaling fixture: the scaling script's own places, shortened to what a per-frame
#: reference can afford to scan
SEEDED_VIDEO_PROJECTS = (0, 1, 2, 3, 4, 5)
FIXTURE_WINDOWS: tuple[tuple[Fraction, Fraction], ...] = (
    (F(1200), F(1220)),
    (F(3600), F(3640)),
    (F(6900), F(6930)),
)


def seeded_video_project(seed: int) -> Project:
    """Small seeded composition: three nested video tracks, the last one disabled.

    The track spans nest — ``vtop`` closes at 2.5 s, ``vmid`` at about 4 s and the
    disabled ``voff`` at 6 s — so the middle track must win where the top one has
    finished, and the tail is black because only a disabled track reaches it. Each
    track's last clip fills its slot and clip 1 fills it exactly, so some clip edges
    are shared instants. Every slot boundary is a fraction of a second with
    denominators up to 100, so at 25 fps most edges are *not* frame aligned. The last
    ``vmid`` clip is 1/1000 s long and begins 1/200 s inside its slot, so both of its
    edges snap to the same frame index and it wins no frame. Rates come from the
    scaling fixture's exact-rational set and both editions are used.
    """
    rng = random.Random(seed)
    sources = project_scaling.source_catalogue()
    video = tuple(s for s in sources if s.kind is TrackKind.VIDEO)
    tracks = (
        Track("vtop", TrackKind.VIDEO, "V top"),
        Track("vmid", TrackKind.VIDEO, "V mid"),
        Track("voff", TrackKind.VIDEO, "V disabled", enabled=False),
    )
    clips: list[Clip] = []
    for track_id, count, span in (("vtop", 5, F(5, 2)), ("vmid", 5, F(5)), ("voff", 2, F(6))):
        budget = span / count
        cursor = ZERO
        for n in range(count):
            rate = rng.choice(project_scaling.RATES)
            start = cursor
            if track_id == "vmid" and n == count - 1:
                width = F(1, 1000)
                start = cursor + F(1, 200)  # between two frame times, and under one
            elif n in (1, count - 1):
                width = budget  # exactly touching its neighbour: one shared instant
            else:
                width = budget * F(rng.randrange(55, 96), 100)
            stream = rng.choice(video)
            room = stream.end - stream.origin - width * rate
            source_in = stream.origin + room * F(rng.randrange(1, 1000), 1000)
            clips.append(Clip(
                id=f"{track_id}{n}",
                asset_id=stream.asset_id,
                stream_index=stream.stream_index,
                track_id=track_id,
                source_in=source_in,
                source_out=source_in + width * rate,
                output_start=start,
                rate=rate,
            ))
            cursor += budget
    return Project(sources=sources, tracks=tracks, clips=tuple(clips))


def ref_video_items(
    project: Project, out_start: Fraction, out_end: Fraction
) -> tuple[VideoItem, ...]:
    """The picture items the composition owes, built one output frame at a time.

    Deliberately a different decomposition from the planner's boundary sweep: each
    output frame's owner is resolved at that frame's own lattice time by the
    independent linear scan :func:`ref_video_clip_at` (no index, no midpoint probe,
    explicit half-open comparisons), and consecutive frames with the same owner are
    then coalesced into one item. Source bounds come from the clip's own fields
    rather than from ``Clip.source_time_at``, so every field of the produced
    :class:`VideoItem` is checked against something that did not compute it.
    """
    quant = Quantisation(project.output.frame_rate, project.output.sample_rate)
    first, last = quant.render_range_frames(out_start, out_end)
    owners = [
        ref_video_clip_at(project, quant.frame_time(frame)) for frame in range(first, last)
    ]
    items: list[VideoItem] = []
    start = 0
    while start < len(owners):
        clip = owners[start]
        finish = start + 1
        while finish < len(owners) and owners[finish] is clip:
            finish += 1
        output_start = quant.frame_time(first + start)
        output_end = quant.frame_time(first + finish)
        items.append(
            VideoItem(
                start_frame=start,
                frames=finish - start,
                clip=clip,
                source_start=ZERO if clip is None
                else clip.source_in + (output_start - clip.output_start) * clip.rate,
                source_end=ZERO if clip is None
                else clip.source_in + (output_end - clip.output_start) * clip.rate,
                output_start=output_start,
                output_end=output_end,
            )
        )
        start = finish
    return tuple(items)


def assert_picture_plan_matches_reference(plan, project: Project) -> None:
    """Full sequence equality with the frame-by-frame plan, plus its shape rules."""
    expected = ref_video_items(project, plan.output_start, plan.output_end)
    assert plan.video_items == expected, "items differ in frames, winner or exact bounds"
    assert sum(item.frames for item in plan.video_items) == plan.total_frames
    previous_end = 0
    for item in plan.video_items:
        assert item.frames > 0, "a zero-frame item should not exist"
        assert item.start_frame == previous_end, "items must be contiguous and in order"
        previous_end = item.end_frame
        assert item.output_start == plan.quantisation.frame_time(
            item.start_frame + plan.quantisation.frame_index(plan.output_start)
        )
        assert item.output_end == plan.quantisation.frame_time(
            item.end_frame + plan.quantisation.frame_index(plan.output_start)
        )
    for left, right in pairwise(plan.video_items):
        same_clip = left.clip is not None and left.clip is right.clip
        assert not (same_clip and left.source_end == right.source_start), (
            "neighbouring frames of one slice must be merged into one item"
        )


@pytest.mark.parametrize("seed", SEEDED_VIDEO_PROJECTS)
def test_the_seeded_small_projects_match_the_frame_by_frame_picture_plan(seed: int):
    """Stacks, gaps, a disabled track, frame-unaligned edges and same-track ties."""
    project = seeded_video_project(seed)
    plan = build_plan(project)
    assert_picture_plan_matches_reference(plan, project)

    quant = Quantisation(project.output.frame_rate, project.output.sample_rate)
    black = [item for item in plan.video_items if item.is_black]
    assert black, "the gaps and the disabled track really are black"
    assert len({item.clip for item in plan.video_items}) >= 3, "several clips win frames"
    lower = [i for i in plan.video_items if i.clip is not None and i.clip.track_id == "vmid"]
    assert lower, "the lower track wins inside a gap of the top one, not never"
    under = [
        clip for clip in project.clips
        if clip.track_id == "vmid"
        and any(
            other.track_id == "vtop"
            and other.output_start < clip.output_end
            and clip.output_start < other.output_end
            for other in project.clips
        )
    ]
    assert under, "a vmid clip lies under a vtop one, so stacking is what decides it"
    frameless = [
        clip for clip in project.clips
        if clip.track_id != "voff"
        and quant.frame_index(clip.output_start) == quant.frame_index(clip.output_end)
    ]
    assert frameless, "the sub-frame clip is here to be refused a frame"
    for clip in frameless:
        assert all(item.clip is not clip for item in plan.video_items)


@pytest.mark.parametrize("window", FIXTURE_WINDOWS)
def test_a_window_of_the_seeded_scaling_fixture_matches_the_picture_reference(window):
    """The TASK_24 fixture's own shapes: two stacked video tracks, rational tempos.

    Only short windows: the reference is one linear scan per output frame, and this
    is a correctness differential, not a benchmark.
    """
    start, end = window
    project = project_scaling.build_project("1k")
    plan = build_plan(project, start, end)
    assert plan.total_frames > 0 and len(plan.video_items) >= 2
    assert any(item.is_black for item in plan.video_items), "the window spans a real gap"
    assert_picture_plan_matches_reference(plan, project)


def test_a_partial_range_of_a_seeded_project_matches_the_picture_reference():
    """The reference answers a window the same way, including one starting mid-clip."""
    project = seeded_video_project(2)
    whole = project.output_end()
    for start, end in (
        (F(0), whole),
        (F(1), whole),  # starts inside clips on all three tracks
        (F(1, 2), F(2)),
        (whole - F(1), whole + F(1)),  # ends past the composition: black tail
    ):
        plan = build_plan(project, start, end)
        assert_picture_plan_matches_reference(plan, project)


def test_clips_that_meet_at_one_instant_hand_over_at_exactly_that_frame():
    """End before start at a shared instant, hand-worked at 25 fps.

    ``under`` [0,2) and ``after`` [2,5) touch on ``vbot`` exactly at frame 50, and
    ``over`` [1,3) on the top track owns frames 25..74. A start processed before the
    end would put the same frames under a clip that has already finished.
    """
    project = two_video_tracks()
    project = add_clip(project, "under", "vbot", ZERO, F(2))
    project = add_clip(project, "after", "vbot", F(2), F(3))
    project = add_clip(project, "over", "vtop", F(1), F(2))
    plan = build_plan(project)
    assert [(i.clip.id, i.start_frame, i.frames) for i in plan.video_items] == [
        ("under", 0, 25),
        ("over", 25, 50),
        ("after", 75, 50),
    ]
    assert_picture_plan_matches_reference(plan, project)


def test_two_edges_inside_one_output_frame_add_no_item_and_steal_no_frame():
    """A clip edge that snaps onto a frame another edge already reached.

    Hand-worked at 25 fps: ``ceil(1/3 · 25) = 9`` and ``ceil((1/3 + 1/1000) · 25) = 9``
    too, so ``narrow`` spans no output frame and must not hold one either — not as an
    item of its own, and not by keeping the frame past its own end.
    """
    project = two_video_tracks()
    project = add_clip(project, "wide", "vbot", ZERO, F(1))
    project = add_clip(project, "narrow", "vtop", F(1, 3), F(1, 1000))
    plan = build_plan(project, ZERO, F(1))
    assert plan.total_frames == 25
    assert [(i.clip.id, i.start_frame, i.frames) for i in plan.video_items] == [
        ("wide", 0, 25)
    ]
    assert_picture_plan_matches_reference(plan, project)


def test_overlapping_clips_on_one_track_keep_the_project_first_winner():
    """The stacking key is (track priority, project order), not clip start order.

    Clips on one track are rejected by ``AddClipCommand`` and reported by
    ``validate_project``, but a snapshot that holds them must still answer what a
    scan answers: the earlier record in ``project.clips`` owns every frame they share.
    """
    first = Clip("early", "va", 0, "vbot", ZERO, F(4), ZERO)
    second = Clip("late", "va", 0, "vbot", F(2), F(6), F(2))
    project = two_video_tracks().with_clips((first, second))
    assert any("overlap" in problem for problem in validate_project(project))
    plan = build_plan(project)
    assert [(i.clip.id, i.frames) for i in plan.video_items] == [("early", 100), ("late", 50)]
    assert_picture_plan_matches_reference(plan, project)


# ------------------------------------------------- mix peak / overload warning


def two_audio_tracks() -> Project:
    """The base project's streams with two audio tracks and no video track."""
    return make_base().with_tracks(
        (Track("at", TrackKind.AUDIO, "A1"), Track("at2", TrackKind.AUDIO, "A2"))
    )


SEEDED_AUDIO_PROJECTS = range(6)

#: gains, fades and tempos the seeded mixes draw, all exact rationals
MIX_GAINS = (ZERO, F(1, 4), F(1, 2), F(3, 4), F(1), F(3, 2))
MIX_FADES = (ZERO, F(1, 1000), F(1, 3), F(2, 7))


def seeded_audio_project(seed: int) -> Project:
    """Small seeded mix: two live audio tracks, one muted and one switched off.

    The track spans nest — ``a1`` closes at 5 s, ``a2`` at 6 s, the muted
    ``amute`` at 7 s and the disabled ``aoff`` at 8 s — so the composition ends
    on material that must contribute nothing to the mix. Clips on one track
    advance a slot cursor and never collide; the overlap the mix sums is always
    across tracks. Clip 1 and the last clip of a track fill their slot exactly,
    so neighbours share an endpoint. Gains, fades and tempos come from the exact
    rational sets above and from the scaling fixture's rate set, both editions
    included, so fade edges land at odd fractions and outside the render range.
    """
    rng = random.Random(seed)
    sources = project_scaling.source_catalogue()
    audio = tuple(s for s in sources if s.kind is TrackKind.AUDIO)
    tracks = (
        Track("a1", TrackKind.AUDIO, "A1"),
        Track("a2", TrackKind.AUDIO, "A2"),
        Track("amute", TrackKind.AUDIO, "A muted", muted=True),
        Track("aoff", TrackKind.AUDIO, "A disabled", enabled=False),
    )
    clips: list[Clip] = []
    for track_id, count, span in (
        ("a1", 4, F(5)), ("a2", 5, F(6)), ("amute", 3, F(7)), ("aoff", 3, F(8)),
    ):
        budget = span / count
        cursor = ZERO
        for n in range(count):
            width = budget if n in (1, count - 1) else budget * F(rng.randrange(55, 96), 100)
            stream = rng.choice(audio)
            rate = rng.choice(project_scaling.RATES)
            room = stream.end - stream.origin - width * rate
            source_in = stream.origin + room * F(rng.randrange(1, 1000), 1000)
            clips.append(Clip(
                id=f"{track_id}{n}",
                asset_id=stream.asset_id,
                stream_index=stream.stream_index,
                track_id=track_id,
                source_in=source_in,
                source_out=source_in + width * rate,
                output_start=cursor,
                rate=rate,
                gain=rng.choice(MIX_GAINS),
                fade_in=rng.choice(MIX_FADES),
                fade_out=rng.choice(MIX_FADES),
            ))
            cursor += budget
    return Project(sources=sources, tracks=tracks, clips=tuple(clips))


def ref_peak_level(items: tuple[object, ...]) -> Fraction:
    """The summed-level maximum, recomputed the slowest honest way.

    Deliberately a different decomposition from the planner's sweep: the sampling
    points are collected (duplicates kept, because a repeated point is just the
    same sum again) and every contribution is asked again at every point, with
    the half-open interval written out as two comparisons. The level comes from
    the clip's own fields with the ramp comparisons spelled out here, so neither
    ``AudioItem.level_at`` nor ``core.model.envelope_gain`` is shared with it.
    """
    points: list[F] = []
    for item in items:
        clip = item.clip
        points.append(item.output_start)
        if clip.fade_in > 0:
            points.append(clip.output_start + clip.fade_in)
        if clip.fade_out > 0:
            points.append(clip.output_end - clip.fade_out)
        points.append(min(clip.output_end, item.output_start + F(1, 1000)))
    peak = ZERO
    for point in points:
        total = ZERO
        for item in items:
            if point < item.output_start or point >= item.output_end:
                continue  # half-open: not presenting at this instant
            clip = item.clip
            elapsed = point - clip.output_start
            remaining = clip.output_end - point
            if elapsed < 0 or remaining <= 0:
                continue  # outside the clip itself: silent
            mult = F(1)
            if clip.fade_in > 0 and elapsed < clip.fade_in:
                mult *= elapsed / clip.fade_in
            if clip.fade_out > 0 and remaining < clip.fade_out:
                mult *= remaining / clip.fade_out
            total += clip.gain * mult
        if total > peak:
            peak = total
    return peak


def assert_mix_peak_matches_reference(plan) -> None:
    """The planner's peak and the warning it drives, against the slow answer."""
    for item in plan.audio_items:
        # the reference asks the clip's own bounds, so it is only an oracle while
        # an item really sits inside the clip it presents
        assert item.clip.output_start <= item.output_start
        assert item.output_end <= item.clip.output_end
    expected = ref_peak_level(plan.audio_items)
    assert _peak_level(plan.audio_items) == expected
    warned = [w for w in plan.warnings if "full scale" in w]
    assert bool(warned) == (expected > 1), plan.warnings
    if warned:
        assert f"{float(expected):.2f}x full scale" in warned[0], warned


@pytest.mark.parametrize("seed", SEEDED_AUDIO_PROJECTS)
def test_the_seeded_audio_projects_match_the_brute_force_mix_peak(seed: int):
    """Cross-track overlap, gain, fractional fades and tempos, muted and off."""
    project = seeded_audio_project(seed)
    assert validate_project(project) == []
    whole = project.output_end()
    for start, end in ((ZERO, whole), (F(1), whole), (F(1, 3), F(2)), (F(7), whole + F(1))):
        assert_mix_peak_matches_reference(build_plan(project, start, end))

    items = build_plan(project).audio_items
    assert {item.clip.track_id for item in items} == {"a1", "a2"}, (
        "a muted or disabled track must contribute nothing to the mix it sums"
    )
    assert any(
        left.clip.track_id != right.clip.track_id
        and left.output_start < right.output_end
        and right.output_start < left.output_end
        for left in items
        for right in items
    ), "the overlap being summed is the cross-track one"
    assert {item.clip.gain for item in items} - {F(1)}, "some clip changes the level"
    assert any(item.clip.fade_in > 0 for item in items)
    assert any(item.clip.fade_out > 0 for item in items)
    assert any(
        left.output_end == right.output_start for left in items for right in items
    ), "neighbours share an endpoint, which is sampled once"


def test_a_window_of_the_scaling_fixture_matches_the_brute_force_mix_peak():
    """The measured workload itself: the 1k fixture's three ``--section`` windows."""
    project = project_scaling.build_project("1k")
    for start, end in project_scaling.PLAN_WINDOWS:
        plan = build_plan(project, start, end)
        assert len(plan.audio_items) >= 6, "the window really holds a mix"
        assert any(
            left.clip.track_id != right.clip.track_id
            and left.output_start < right.output_end
            and right.output_start < left.output_end
            for left in plan.audio_items
            for right in plan.audio_items
        )
        assert_mix_peak_matches_reference(plan)


def test_a_mix_at_exactly_full_scale_warns_only_once_it_is_over():
    """The ``> 1`` decision boundary, pinned from both sides."""
    project = two_audio_tracks()
    project = add_clip(project, "first", "at", ZERO, F(4), asset="aa", stream=1)
    project = add_clip(project, "second", "at2", ZERO, F(4), asset="aa", stream=1)
    project = SetGainCommand("first", F(1, 2)).apply(project)
    project = SetGainCommand("second", F(1, 2)).apply(project)
    whole = build_plan(project)
    assert _peak_level(whole.audio_items) == F(1)
    assert_mix_peak_matches_reference(whole)
    assert not [w for w in whole.warnings if "full scale" in w], whole.warnings

    over = SetGainCommand("second", F(51, 100)).apply(project)
    plan = build_plan(over)
    assert _peak_level(plan.audio_items) == F(101, 100)
    assert_mix_peak_matches_reference(plan)
    overload = [w for w in plan.warnings if "full scale" in w]
    assert len(overload) == 1, plan.warnings
    assert "1.01x full scale" in overload[0]


def test_two_contributions_do_not_both_count_at_the_instant_they_touch():
    """Half-open inclusion at an equal endpoint, hand-worked.

    ``before`` [0,2) at gain 1 and ``after`` [2,4) at gain 3/2 touch exactly at 2 s,
    which is itself a sampling point (``after`` starts there). The peak is 3/2. An
    end applied one point late — a closed interval — would make 2 s count both and
    the peak 5/2, and the plan's own sample-level query says 3/2 there, so the two
    paths cannot quietly disagree about that instant.
    """
    project = two_audio_tracks()
    project = add_clip(project, "before", "at", ZERO, F(2), asset="aa", stream=1)
    project = add_clip(project, "after", "at2", F(2), F(2), asset="aa", stream=1)
    project = SetGainCommand("after", F(3, 2)).apply(project)
    plan = build_plan(project)
    assert _peak_level(plan.audio_items) == F(3, 2)
    assert_mix_peak_matches_reference(plan)
    assert plan.peak_audio_level(F(2)) == F(3, 2)
    assert plan.peak_audio_level(F(2) - F(1, 1000)) == F(1)


def test_a_point_one_millisecond_inside_a_start_is_still_a_peak_point():
    """The interior sample is what finds a fade crossing a full-scale contribution.

    ``plate`` [0,1/500) sits at gain 1 and ``ramp`` [0,4) fades in over 1/2 s at
    gain 1. The rule's points are 0, 1/1000 and the fade edge 1/2: at 0 the sum is
    1 + 0, and by 1/2 ``plate`` is long gone, so the sum is 1 again (both are
    checked through the plan's own level query). Only the interior point sees both
    at once — 1 + (1/1000)/(1/2) = 501/500 — so that point alone is what puts the
    mix over full scale here, and the peak value says how far inside it looked.
    """
    project = two_audio_tracks()
    project = add_clip(project, "plate", "at", ZERO, F(1, 500), asset="aa", stream=1)
    project = add_clip(project, "ramp", "at2", ZERO, F(4), asset="aa", stream=1)
    project = SetFadesCommand("ramp", F(1, 2), ZERO).apply(project)
    plan = build_plan(project)
    assert _peak_level(plan.audio_items) == F(501, 500)
    assert_mix_peak_matches_reference(plan)
    assert plan.peak_audio_level(ZERO) == F(1)
    assert plan.peak_audio_level(F(1, 2)) == F(1)
    assert [w for w in plan.warnings if "full scale" in w], plan.warnings


def test_the_first_record_with_a_track_id_decides_picture_and_boundary_together():
    """One record per id decides, so a disabled id cannot be re-opened by a twin.

    Duplicate track ids are invalid — ``validate_project`` reports them — and the old
    per-segment point query let the second ``twin`` record show picture while the
    first kept the clip out of the boundary list. Both decisions now follow the first
    record, so an id that is not an enabled video track makes no picture and no cut.
    """
    project = Project(
        sources=(video_source("va"),),
        tracks=(
            Track("twin", TrackKind.VIDEO, "first", enabled=False),
            Track("twin", TrackKind.VIDEO, "second"),
        ),
        clips=(Clip("dup", "va", 0, "twin", ZERO, F(10), ZERO),),
    )
    assert any("duplicate track id twin" in problem for problem in validate_project(project))
    plan = build_plan(project)
    assert [(i.is_black, i.frames) for i in plan.video_items] == [(True, 250)]

