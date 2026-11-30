#!/usr/bin/env python3
"""Seeded composition fixtures for scaling measurements (TASK_24).

Importable builder for the 1k/5k/10k-clip projects that the later scaling
tasks (TASK_24-core onward) measure. Generation is deliberately *not* done by
applying edit commands: constructing ten thousand AddClipCommands is a
quadratic workload of its own, and generation/validation is never the timed
part of those baselines. Valid immutable records are built directly here.
No media generation, no Qt and no optimisation belong in this module.

Shape of every fixture (fixed by the task):

* exactly ``SIZES[name]`` clips, spread over several video and audio tracks;
* the composition ends at exactly two hours: every track's last clip closes
  its own timeline at ``TWO_HOURS`` exactly (exact rationals throughout);
* one small shared catalogue: two "editions" with one video and one audio
  stream each; ``filmB`` starts at asset-local 1/2, like an edition whose
  container carries an offset;
* mixed rational rates (identity, pull-down pairs, 2x, half speed);
* positive gaps inside every track; overlap only across tracks - clips on one
  track advance a monotonic cursor and can never collide on it;
* every random choice comes from ``random.Random(seed)`` and ids are
  positional, so the same seed rebuilds an equal project exactly.
"""

from __future__ import annotations

import argparse
import random
from fractions import Fraction as F

from video_editor.core.model import Clip, Project, StreamSource, Track, TrackKind

ZERO = F(0)
TWO_HOURS = F(7200)

#: the fixture sizes this builder promises to the later scaling tasks
SIZES = {"1k": 1_000, "5k": 5_000, "10k": 10_000}

#: (video tracks, audio tracks) per size: more than one of each kind, so
#: stacking winners and cross-track overlap are always exercised
TRACK_PLAN = {"1k": (2, 3), "5k": (3, 6), "10k": (4, 10)}

#: source seconds per output second, deliberately exact rationals
RATES: tuple[F, ...] = (
    F(1), F(25, 24), F(24, 25), F(1000, 1001), F(1001, 1000), F(1, 2), F(2),
)

DEFAULT_SEED = 24

#: every catalogue stream covers more than the composition, so any slice of
#: any fixture fits and no clip can be built out of bounds
CATALOGUE_END = F(9000)


def source_catalogue() -> tuple[StreamSource, ...]:
    """Two "editions", each with one video and one audio stream."""
    return (
        StreamSource("filmA", 0, TrackKind.VIDEO, ZERO, CATALOGUE_END,
                     frame_rate=F(25), width=1280, height=720, stream_position=0),
        StreamSource("filmB", 0, TrackKind.VIDEO, F(1, 2), CATALOGUE_END,
                     frame_rate=F(24000, 1001), width=1280, height=720,
                     stream_position=0, input_start=F(1, 2)),
        StreamSource("filmA", 1, TrackKind.AUDIO, ZERO, CATALOGUE_END,
                     sample_rate=48_000, channel_layout="stereo", stream_position=0),
        StreamSource("filmB", 1, TrackKind.AUDIO, F(1, 2), CATALOGUE_END,
                     sample_rate=48_000, channel_layout="stereo",
                     stream_position=0, input_start=F(1, 2)),
    )


def _track_clips(
    rng: random.Random,
    track: Track,
    count: int,
    material: tuple[StreamSource, ...],
    first_id: int,
) -> list[Clip]:
    """``count`` clips covering ``[0, TWO_HOURS)`` on one track, in time order.

    Each clip takes a share of its slot as picture and the rest as a positive
    gap; the last clip fills its slot, closing the track at TWO_HOURS exactly.
    """
    budget = TWO_HOURS / count
    clips: list[Clip] = []
    cursor = ZERO
    for n in range(count):
        percent = 100 if n == count - 1 else rng.randrange(55, 96)
        length = budget * F(percent, 100)
        rate = rng.choice(RATES)
        stream = rng.choice(material)
        source_len = length * rate
        room = stream.end - stream.origin - source_len
        if room <= 0:  # pragma: no cover - the catalogue rules this out
            raise AssertionError(f"catalogue stream {stream.key} too short for {source_len}")
        source_in = stream.origin + room * F(rng.randrange(1, 1000), 1000)
        clips.append(Clip(
            id=f"c{first_id + n:05d}",
            asset_id=stream.asset_id,
            stream_index=stream.stream_index,
            track_id=track.id,
            source_in=source_in,
            source_out=source_in + source_len,
            output_start=cursor,
            rate=rate,
        ))
        cursor += budget  # picture plus gap: exactly one slot
    return clips


def build_project(size: str = "10k", seed: int = DEFAULT_SEED) -> Project:
    """One deterministic fixture of ``SIZES[size]`` clips over two hours."""
    if size not in SIZES:
        raise KeyError(f"unknown fixture size {size!r}; known: {', '.join(SIZES)}")
    total = SIZES[size]
    video_tracks, audio_tracks = TRACK_PLAN[size]
    tracks = tuple(
        [Track(f"v{i + 1}", TrackKind.VIDEO, f"V{i + 1}") for i in range(video_tracks)]
        + [Track(f"a{i + 1}", TrackKind.AUDIO, f"A{i + 1}") for i in range(audio_tracks)]
    )
    sources = source_catalogue()
    material = {
        kind: tuple(s for s in sources if s.kind is kind) for kind in TrackKind
    }
    base, extra = divmod(total, len(tracks))
    counts = [base + (1 if i < extra else 0) for i in range(len(tracks))]
    rng = random.Random(seed)
    clips: list[Clip] = []
    next_id = 0
    for track, count in zip(tracks, counts, strict=True):
        clips.extend(_track_clips(rng, track, count, material[track.kind], next_id))
        next_id += count
    return Project(sources=sources, tracks=tracks, clips=tuple(clips))


def build_all(seed: int = DEFAULT_SEED) -> dict[str, Project]:
    """All three sizes from one seed: what a scaling report iterates over."""
    return {size: build_project(size, seed) for size in SIZES}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="build the seeded scaling fixtures (TASK_24); TASK_24-core adds timed sections"
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = parser.parse_args(argv)
    for size, project in build_all(args.seed).items():
        print(
            f"{size}: {len(project.clips)} clips on {len(project.tracks)} tracks, "
            f"{len(project.sources)} catalogue streams, output end "
            f"{project.output_end()} s, seed {args.seed}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
