"""Immutable domain records: Project, Track, Clip, StreamSource.

Semantics (binding, from AGENTS.md):

- Tracks are ordered top-first: ``tracks[0]`` is the *top* of the video
  stack. Video: topmost enabled clip wins; uncovered areas are black.
  Audio: all unmuted active tracks are summed; gaps are silent.
- Clips on the same track never overlap (half-open output intervals);
  overlapping on different tracks is intentional.
- ``rate`` is source seconds per output second (positive rational).
  ``output_duration = source_duration / rate``.
- ``StreamSource`` carries the asset-local bounds resolved at import time so
  that the core stays independent of the media layer and snapshots are safe
  for concurrent rendering (everything here is frozen/structurally shared).
- Output end = maximum end of *all* clips (including muted/disabled tracks)
  so toggles do not shift duration; empty composition has duration zero.
- Stable-id lookups (``clip``, ``track``, ``source``, ``clips_on_track``,
  ``linked_clips``) use maps built once per immutable snapshot (TASK_25) and the
  point/range queries (``video_clip_at``, ``audio_clips_at``,
  ``clips_in_interval``) bisect that same snapshot's per-track sorted intervals
  (TASK_25b), so every answer is one of the records that snapshot carries.
  ``output_end`` stays a max scan over ``clips``.
"""

from __future__ import annotations

import bisect
import functools
import uuid
from collections import defaultdict
from dataclasses import dataclass, field, replace
from enum import Enum
from fractions import Fraction

from .timeutils import ZERO


class TrackKind(Enum):
    VIDEO = "video"
    AUDIO = "audio"


def new_id() -> str:
    return uuid.uuid4().hex


@dataclass(frozen=True)
class OutputSettings:
    width: int = 1920
    height: int = 1080
    frame_rate: Fraction = Fraction(25)
    sample_rate: int = 48000
    channel_layout: str = "stereo"

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError("output dimensions must be positive")
        if self.frame_rate <= 0:
            raise ValueError("output frame rate must be positive")
        if self.sample_rate <= 0:
            raise ValueError("output sample rate must be positive")


@dataclass(frozen=True)
class StreamSource:
    """An imported stream usable as clip material (resolved from probe data)."""

    asset_id: str
    stream_index: int
    kind: TrackKind
    #: asset-local presentation-time origin of this stream's material
    origin: Fraction
    #: asset-local end of the material; ``None`` = unknown -> not placeable
    end: Fraction | None
    #: True when ``end`` is only a container-derived upper bound
    conservative_end: bool = False
    frame_rate: Fraction | None = None
    sample_rate: int | None = None
    channel_layout: str | None = None
    width: int | None = None
    height: int | None = None
    #: container start time of the file this stream came from (its own
    #: presentation-time origin). FFmpeg's input ``-ss`` is relative to this, not
    #: to 0, so rendering needs it; missing container metadata means 0.
    input_start: Fraction = ZERO
    #: zero-based position of this stream **among streams of the same kind** in
    #: its container. ``stream_index`` is the domain identity, but FFmpeg's
    #: filtergraph specifiers address streams by type and position, so rendering
    #: needs both. Unknown (``None``) means the asset was registered before this
    #: was recorded: rendering refuses rather than guessing a different stream.
    stream_position: int | None = None

    @property
    def key(self) -> tuple[str, int]:
        return (self.asset_id, self.stream_index)

    @property
    def placeable(self) -> bool:
        return self.end is not None and self.end > self.origin


@dataclass(frozen=True)
class Track:
    id: str
    kind: TrackKind
    name: str
    enabled: bool = True
    muted: bool = False


@dataclass(frozen=True)
class Clip:
    id: str
    asset_id: str
    stream_index: int
    track_id: str
    #: asset-local source interval [source_in, source_out)
    source_in: Fraction
    source_out: Fraction
    #: output time where the clip begins (never negative)
    output_start: Fraction
    #: source seconds per output second
    rate: Fraction = Fraction(1)
    #: linear output gain multiplier
    gain: Fraction = Fraction(1)
    #: linear fade durations (output seconds) anchored at the clip edges
    fade_in: Fraction = ZERO
    fade_out: Fraction = ZERO
    #: A/V link group id (editing convenience, never a media restriction)
    link_group: str | None = None

    def __post_init__(self) -> None:
        if self.source_out <= self.source_in:
            raise ValueError("clip source interval must be non-empty")
        if self.output_start < 0:
            raise ValueError("clip output start must be non-negative")
        if self.rate <= 0:
            raise ValueError("clip rate must be positive")
        if self.gain < 0:
            raise ValueError("clip gain must be non-negative")
        if self.fade_in < 0 or self.fade_out < 0:
            raise ValueError("fade durations must be non-negative")

    @property
    def source_duration(self) -> Fraction:
        return self.source_out - self.source_in

    @property
    def output_duration(self) -> Fraction:
        return self.source_duration / self.rate

    @property
    def output_end(self) -> Fraction:
        return self.output_start + self.output_duration

    @property
    def output_interval(self) -> tuple[Fraction, Fraction]:
        return (self.output_start, self.output_end)

    def covers(self, output_time: Fraction) -> bool:
        return self.output_start <= output_time < self.output_end

    def source_time_at(self, output_time: Fraction) -> Fraction:
        """Asset-local source time corresponding to an output time in this clip."""
        return self.source_in + (output_time - self.output_start) * self.rate

    def output_time_for_source(self, source_time: Fraction) -> Fraction:
        """Output time at which ``source_time`` (asset-local) is presented."""
        return self.output_start + (source_time - self.source_in) / self.rate


def envelope_gain(clip: Clip, output_time: Fraction) -> Fraction:
    """Exact linear fade envelope multiplier (0..1) at an output time.

    Fades ramp linearly from the clip edges; the render and preview paths
    must use this same definition.
    """
    if not clip.covers(output_time):
        return ZERO
    elapsed = output_time - clip.output_start
    remaining = clip.output_end - output_time
    mult = Fraction(1)
    if clip.fade_in > 0 and elapsed < clip.fade_in:
        mult *= elapsed / clip.fade_in
    if clip.fade_out > 0 and remaining < clip.fade_out:
        mult *= remaining / clip.fade_out
    return mult


@dataclass(frozen=True)
class _TrackIntervals:
    """One track's output intervals, sorted, plus the bisect aids (TASK_25b).

    One entry per position of ``project.clips`` that names this track, ordered by
    ``(output_start, position)`` — the same order ``clips_on_track`` answers,
    because that is a stable sort of project order by start, so equal starts keep
    project order. ``positions`` records where each entry came from in
    ``project.clips``, which is the order the multi-clip queries must return.

    ``max_ends[j]`` is the largest end at or before ``j`` (a running maximum). A
    walk starts at the last entry that can still match and steps back only while
    that maximum reaches: an entry beyond it cannot cover the point or cross the
    window, so the walk reads the matching entries instead of the whole track.

    Nothing here assumes the entries do not overlap. Clips on one track never
    overlap in a valid composition, but a lookup must still answer what a linear
    scan answers for a composition that does overlap, so both walks collect *all*
    matching entries and the caller picks the one that comes first in
    ``project.clips``.
    """

    clips: tuple[Clip, ...]
    starts: tuple[Fraction, ...]
    ends: tuple[Fraction, ...]
    max_ends: tuple[Fraction, ...]
    positions: tuple[int, ...]

    @classmethod
    def build(cls, entries: list[tuple[int, Clip]]) -> _TrackIntervals:
        entries.sort(key=lambda entry: (entry[1].output_start, entry[0]))
        clips = tuple(clip for _position, clip in entries)
        starts = tuple(clip.output_start for clip in clips)
        ends = tuple(clip.output_end for clip in clips)  # each clip's end, once
        highest: list[Fraction] = []
        top = ZERO  # every clip end is positive, so this starts the running max
        for end in ends:
            if end > top:
                top = end
            highest.append(top)
        return cls(
            clips=clips,
            starts=starts,
            ends=ends,
            max_ends=tuple(highest),
            positions=tuple(position for position, _clip in entries),
        )

    def covering(self, output_time: Fraction) -> list[tuple[int, Clip]]:
        """Entries whose half-open interval contains ``output_time``.

        An entry starting exactly at ``output_time`` counts (``start <= t``),
        which is what ``Clip.covers`` does and is *not* the same set as
        ``overlapping(t, t)``: a zero-width window matches only clips strictly
        containing the instant. The two probes stay separate for that reason.
        """
        found: list[tuple[int, Clip]] = []
        index = bisect.bisect_right(self.starts, output_time) - 1
        while index >= 0 and self.max_ends[index] > output_time:
            if self.ends[index] > output_time:
                found.append((self.positions[index], self.clips[index]))
            index -= 1
        return found

    def overlapping(self, start: Fraction, end: Fraction) -> list[tuple[int, Clip]]:
        """Entries half-open-crossing ``[start, end)``: ``clip_start < end`` and
        ``start < clip_end``.

        The window may be empty or reversed, and the same two comparisons decide
        it, because that is the test the linear scan made: a zero-width window is
        a point probe of the clips strictly containing it, not an empty match.
        """
        found: list[tuple[int, Clip]] = []
        index = bisect.bisect_left(self.starts, end) - 1
        while index >= 0 and self.max_ends[index] > start:
            if self.ends[index] > start:
                found.append((self.positions[index], self.clips[index]))
            index -= 1
        return found


@dataclass(frozen=True)
class _IdIndex:
    """The lookups one immutable snapshot answers from (TASK_25, TASK_25b).

    Built once per :class:`Project` from its own record tuples, and holding only
    references to those same records: an entry ``is`` the record that snapshot
    carries, so no lookup can answer with another snapshot's equal record. There
    is no cache outside the snapshot, and ``replace()`` gives the new snapshot a
    fresh index of its own.

    Every map keeps the first record of a repeated id/key, which is what a linear
    scan returns. ``intervals_by_track`` holds each track's clips in output order
    (a stable sort of project order, so a tie keeps project order) as the sorted
    intervals the queries bisect, and ``clips_by_link_group`` holds each group in
    project order; a clip with a ``link_group`` is always a member of its own
    group's entry.
    """

    tracks_by_id: dict[str, Track]
    clips_by_id: dict[str, Clip]
    sources_by_key: dict[tuple[str, int], StreamSource]
    intervals_by_track: dict[str, _TrackIntervals]
    clips_by_link_group: dict[str, tuple[Clip, ...]]

    @classmethod
    def build(cls, project: Project) -> _IdIndex:
        tracks: dict[str, Track] = {}
        for track in project.tracks:
            tracks.setdefault(track.id, track)
        clips: dict[str, Clip] = {}
        by_track: dict[str, list[tuple[int, Clip]]] = defaultdict(list)
        by_group: dict[str, list[Clip]] = defaultdict(list)
        for position, clip in enumerate(project.clips):
            clips.setdefault(clip.id, clip)
            by_track[clip.track_id].append((position, clip))
            if clip.link_group is not None:
                by_group[clip.link_group].append(clip)
        sources: dict[tuple[str, int], StreamSource] = {}
        for source in project.sources:
            sources.setdefault(source.key, source)
        return cls(
            tracks_by_id=tracks,
            clips_by_id=clips,
            sources_by_key=sources,
            intervals_by_track={
                track_id: _TrackIntervals.build(on_track)
                for track_id, on_track in by_track.items()
            },
            clips_by_link_group={
                group: tuple(members) for group, members in by_group.items()
            },
        )


@dataclass(frozen=True)
class Project:
    """Immutable composition snapshot. Commands return new instances."""

    output: OutputSettings = field(default_factory=OutputSettings)
    sources: tuple[StreamSource, ...] = ()
    tracks: tuple[Track, ...] = ()
    clips: tuple[Clip, ...] = ()

    # ------------------------------------------------------------- lookups
    @functools.cached_property
    def _id_index(self) -> _IdIndex:
        """The snapshot's id maps and interval view, built on first use.

        Not a dataclass field: ``Project`` equality, hashing and serialization
        stay exactly the field tuples they were. The build reads only the
        immutable fields, so two threads sharing one snapshot can at worst build
        an equivalent index twice; a snapshot never reads another's.
        """
        return _IdIndex.build(self)

    def track(self, track_id: str) -> Track | None:
        return self._id_index.tracks_by_id.get(track_id)

    def clip(self, clip_id: str) -> Clip | None:
        return self._id_index.clips_by_id.get(clip_id)

    def source(self, asset_id: str, stream_index: int) -> StreamSource | None:
        return self._id_index.sources_by_key.get((asset_id, stream_index))

    def clips_on_track(self, track_id: str) -> tuple[Clip, ...]:
        intervals = self._id_index.intervals_by_track.get(track_id)
        return () if intervals is None else intervals.clips

    def linked_clips(self, clip_id: str) -> tuple[Clip, ...]:
        clip = self.clip(clip_id)
        if clip is None:
            return ()
        if clip.link_group is None:
            return (clip,)
        return self._id_index.clips_by_link_group[clip.link_group]

    # ------------------------------------------------------------- queries
    def output_end(self) -> Fraction:
        if not self.clips:
            return ZERO
        return max(c.output_end for c in self.clips)

    def video_clip_at(self, output_time: Fraction) -> Clip | None:
        """Winning picture at ``output_time``: topmost enabled track wins."""
        index = self._id_index
        for track in self.tracks:  # tracks[0] is the top of the stack
            if track.kind is not TrackKind.VIDEO or not track.enabled:
                continue
            intervals = index.intervals_by_track.get(track.id)
            if intervals is None:
                continue
            covering = intervals.covering(output_time)
            if covering:
                # the first covering clip in project order, as the scan returned
                return min(covering, key=lambda hit: hit[0])[1]
        return None

    def audio_clips_at(self, output_time: Fraction) -> tuple[Clip, ...]:
        """All sounding audio contributions at ``output_time``.

        Contributions come in project clip order, and a clip whose ``track_id``
        resolves to no track makes no sound (its track state is unknown), so the
        track is resolved through the same first-record map ``track()`` uses.
        """
        index = self._id_index
        found: list[tuple[int, Clip]] = []
        for track_id, intervals in index.intervals_by_track.items():
            track = index.tracks_by_id.get(track_id)
            if (
                track is not None
                and track.kind is TrackKind.AUDIO
                and track.enabled
                and not track.muted
            ):
                found.extend(intervals.covering(output_time))
        found.sort(key=lambda hit: hit[0])
        return tuple(clip for _position, clip in found)

    def clips_in_interval(
        self, start: Fraction, end: Fraction, track_id: str | None = None
    ) -> tuple[Clip, ...]:
        """Clips half-open-crossing ``[start, end)``, in project clip order.

        A track filter here compares ``clip.track_id`` only: it never resolves the
        track, so clips on a muted, disabled or missing track are still returned —
        unlike ``audio_clips_at``.
        """
        index = self._id_index
        if track_id is None:
            groups = index.intervals_by_track.values()
        else:
            single = index.intervals_by_track.get(track_id)
            if single is None:
                return ()
            groups = (single,)
        hits: list[tuple[int, Clip]] = []
        for intervals in groups:
            hits.extend(intervals.overlapping(start, end))
        # one track's hits come out in output order; the query owes project order
        hits.sort(key=lambda hit: hit[0])
        return tuple(clip for _position, clip in hits)

    def with_clips(self, clips: tuple[Clip, ...]) -> Project:
        return replace(self, clips=clips)

    def with_tracks(self, tracks: tuple[Track, ...]) -> Project:
        return replace(self, tracks=tracks)
