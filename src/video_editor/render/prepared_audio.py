"""Prepare one clip's processed sound once, as a seekable lossless stream (TASK_28b).

TASK_28/28a measured two things. A render range that starts inside a clip rebuilds
that clip's whole processed prefix and keeps only the range's piece of it — the work
is the prefix, not the range — and a *range-local* source read to avoid that work is
sample-incorrect, because it re-phases the codec and the tempo. What is therefore
prepared here is exactly the stream the composition already builds for that clip
(:meth:`~video_editor.render.graph.GraphBuilder.processed_clip_audio`), written out
once so its already-processed samples can be read at a byte offset later. Nothing
about the DSP moved: one job, the graph's own chain, no second implementation and no
picture.

The contract this module owns:

* **The bytes are the samples.** Output is headerless interleaved little-endian
  float32 PCM (``-f f32le``), so the file is exactly ``samples * channels * 4``
  bytes long and sample *n* of channel *c* sits at ``(n * channels + c) * 4``. No
  container, no lossy intermediate: either of those would put its own delay,
  padding or rounding between the clip and whoever reads it.
* **The caller owns the path it hands in**, and that path must not already exist —
  preparation never overwrites anything it was not given. It is the caller's file
  to keep, reuse and remove; this module only removes it again when the answer is
  unusable.
* **A descriptor is returned only after every check has passed**: the child exited
  zero, the token is still clear, the file is exactly the promised size, and the
  source file is the same file that was there when preparation started (checked
  against the project's recorded identity when one was supplied, and against what
  was just measured in any case). Anything else raises and leaves no partial file
  behind, so a caller can never mistake a half-written stream for prepared audio.
* **Layout is stated, never guessed.** The channel count comes from the plan's
  normalised layout, the same layout the graph pins with ``aformat``; an unsupported
  layout is refused by that normalisation rather than quietly down-mixed.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from ..core.model import StreamSource
from ..fs.identity import Identity, check
from .exporter import LAYOUT_CHANNELS, RenderCancelled, RenderError, _run
from .graph import build_audio_prefix_job, normalise_layout
from .plan import RenderPlan

#: one little-endian 32-bit float per channel per sample, nothing else
BYTES_PER_SAMPLE = 4


@dataclass(frozen=True)
class PreparedAudio:
    """What was prepared, and where it is.

    Everything a later reader needs to slice the stream without re-decoding it:
    byte offsets are exact integer arithmetic because the layout, rate and sample
    count are known rather than inferred from the file.
    """

    #: the caller-owned file that holds the samples
    path: Path
    #: samples **per channel** that were actually prepared
    samples: int
    sample_rate: int
    #: the canonical layout name the samples were written in (``aformat``'s spelling)
    channel_layout: str
    channels: int

    @property
    def byte_size(self) -> int:
        """The size this descriptor claims, and the only size it may have."""
        return self.samples * self.channels * BYTES_PER_SAMPLE

    @property
    def duration(self) -> Fraction:
        """How much output time the prepared prefix covers."""
        return Fraction(self.samples, self.sample_rate)


def prepare_clip_audio(
    plan: RenderPlan,
    clip_id: str,
    prefix_samples: int,
    asset_paths: dict[str, Path],
    sources: dict[tuple[str, int], StreamSource],
    partial: Path,
    ffmpeg: str,
    *,
    recorded_identities: Mapping[str, Identity] | None = None,
    cancel: threading.Event | None = None,
) -> PreparedAudio:
    """Prepare the first ``prefix_samples`` of one clip's processed audio.

    ``plan`` is any plan this project's planner produced that contains the clip: its
    quantisation and layout are the output's, and its contribution for that clip
    carries the whole-clip counts (length, both fades) the chain needs. The prefix
    is cut from that stream, never rebuilt from a range-local read, so its samples
    are the clip's own — including when the prefix stops part-way down a fade.

    ``partial`` is where the caller wants the stream and must not exist yet; it is
    removed again on every failure path. ``recorded_identities`` is the project's
    recorded size+mtime per asset id: supplied entries are honoured up front (an
    asset that no longer matches the project is refused before anything is decoded),
    and the measured identity is re-checked afterwards whatever the caller gave.
    ``cancel`` is the calling job's token, handed to the same runner every other
    child in this package uses.
    """
    item = next((a for a in plan.audio_items if a.clip.id == clip_id), None)
    if item is None:
        raise RenderError(
            f"Clip {clip_id} contributes no sound to this plan: there is nothing "
            "to prepare for it"
        )
    asset_id = item.clip.asset_id
    source_path = asset_paths.get(asset_id)
    if source_path is None:
        raise RenderError(
            f"Asset {asset_id} is not available for rendering (renamed or moved? "
            "relink it before preparing its audio)"
        )
    source_path = Path(source_path)
    partial = Path(partial)
    if partial.exists():
        raise RenderError(
            f"{partial} already exists; preparation writes only to a path that is "
            "not taken yet"
        )
    recorded = (recorded_identities or {}).get(asset_id)
    before = check(source_path, recorded, source_path.name)
    if not before.usable or before.found is None:
        raise RenderError(
            f"Asset {asset_id} cannot be used to prepare audio: {before.describe()}"
        )

    job = build_audio_prefix_job(
        plan, asset_paths, sources, partial, ffmpeg, item, prefix_samples
    )
    layout = normalise_layout(plan.channel_layout)
    channels = LAYOUT_CHANNELS.get(layout)
    if channels is None:  # normalise_layout already refused anything else
        raise RenderError(f"Channel layout {layout!r} has no known channel count")
    expected = prefix_samples * channels * BYTES_PER_SAMPLE

    try:
        _run(job, None, cancel)
        # the child answering is not the last thing that happens: a job the user
        # stopped must not hand back a stream nobody asked for
        if cancel is not None and cancel.is_set():
            raise RenderCancelled(
                "prepared audio was cancelled before it could be used"
            )
        after = check(source_path, before.found, source_path.name)
        if not after.usable:
            raise RenderError(
                f"Asset {asset_id} changed while its audio was being prepared: "
                f"{after.describe()} The prepared samples would mix two encodes."
            )
        if not partial.is_file():
            raise RenderError(
                f"preparation of clip {clip_id} finished but wrote nothing to {partial}"
            )
        actual = partial.stat().st_size
        if actual != expected:
            raise RenderError(
                f"prepared audio for clip {clip_id} is {actual} bytes at {partial}, "
                f"but {expected} were promised ({prefix_samples} sample(s) x "
                f"{channels} channel(s) x {BYTES_PER_SAMPLE} bytes); reading it would "
                "pad or cut the composition"
            )
    except BaseException:
        # nothing unusable survives this call: the path did not exist when we were
        # handed it, so removing it takes back only what this call wrote
        partial.unlink(missing_ok=True)
        raise

    return PreparedAudio(
        path=partial,
        samples=prefix_samples,
        sample_rate=plan.quantisation.sample_rate,
        channel_layout=layout,
        channels=channels,
    )
