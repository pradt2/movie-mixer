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
* **Identity is what reuse keys on** (TASK_28b-key). :func:`prepared_clip_key` names
  "this clip's complete processed sound" from records alone — the clip and stream it
  came from, the asset's resolved path and the identity
  :mod:`video_editor.fs.identity` measures for it, the output rate and layout, and the
  whole-clip counts the chain runs on. Making one never decodes media and refuses a
  missing, changed or unreadable asset, so an entry is never named by a source nobody
  could reproduce.

Reusing a stream prepared by an earlier job is only safe when it is the *same complete
clip*, which is a different question from "which render range am I drawing": what the
chain did to this clip's samples does not depend on where the render range happens to
start, so the key deliberately holds the whole-clip context and nothing range-local.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from ..core.model import Clip, StreamSource
from ..fs.identity import Identity, check
from .cache import SEMANTICS_VERSION
from .exporter import RenderCancelled, RenderError, _run
from .graph import (
    BYTES_PER_SAMPLE,
    LAYOUT_CHANNELS,
    build_audio_prefix_job,
    normalise_layout,
)
from .plan import RenderPlan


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


@dataclass(frozen=True)
class PreparedClipKey:
    """The identity of *one clip's complete processed sound* (TASK_28b-key).

    A plain frozen record, used directly as a dict key: two projects share a reusable
    entry exactly when these fields are equal, so the fields are what the audio chain
    actually ran on, and nothing else.

    What is in it, and why:

    * :attr:`clip` and :attr:`source` — the records the graph built this clip's branch
      from: source slice, tempo, gain, fades, the stream's origin, bounds, sample rate,
      addressing and input offset. The whole records are kept rather than a chosen
      subset: a conservative extra field costs one more preparation, an omitted one
      serves the wrong samples.
    * :attr:`asset_path` plus :attr:`recorded_identity` and :attr:`actual_identity` —
      which file the samples were decoded from. Decoding the same records from a
      different file is a different clip, and a file replaced at the same path cannot
      be accepted under the key that named the old one (see :mod:`..fs.identity` for
      what identity can and cannot prove).
    * :attr:`sample_rate` and :attr:`channel_layout` — the output the samples were
      resampled and laid out for.
    * :attr:`clip_samples`, :attr:`fade_in_samples` and :attr:`fade_out_samples` — the
      whole-clip counts the chain was told to produce, so a stored stream can be
      checked against the clip it claims to be without processing it again.
    * :attr:`semantics_version` — the render layer's own version, because these bytes
      *are* media this package's renderer produced; see
      :data:`video_editor.render.cache.SEMANTICS_VERSION`. One version rather than a
      prepared-audio second one: whatever the graph or plan does to samples raises it,
      so a prepared entry can never outlive a change to its own samples. A picture-only
      bump does discard prepared audio that would still be valid, and that is the
      accepted cost — one more preparation, rather than a rule nobody has to remember
      twice in the case where forgetting it serves wrong sound.

    What is deliberately **not** in it: the range-local ``start_sample`` /
    ``pre_samples`` / ``samples`` of any plan, picture geometry or preset, other
    tracks and clips, and the document's revision. A clip's processed branch is built
    from the clip alone — the mix sums branches afterwards — so two different render
    ranges of one unchanged clip name the same entry, and an edit somewhere else in the
    timeline does not invalidate it. The clip's *position* (``output_start``, and the
    track it sits on) is part of :attr:`clip` and therefore does invalidate it:
    conservatively, because a moved or re-tracked clip is not the contribution that was
    prepared, and reading a stale stream back for it would silently serve a different
    composition.

    The scope is the **complete** clip. :meth:`holds_the_complete_clip` is what keeps a
    shorter job-local prefix (TASK_28b1) from answering a lookup made with this key.
    """

    #: the contribution's record: source slice, placement, tempo, gain, fades, track
    clip: Clip
    #: the stream record that clip was addressed through
    source: StreamSource
    #: the asset file the samples come from, as resolved for this project
    asset_path: Path
    #: what the project recorded for that asset, when it recorded anything
    recorded_identity: Identity | None
    #: what ``fs.identity`` measured for it while this key was made
    actual_identity: Identity
    #: output sample rate the samples were resampled to
    sample_rate: int
    #: canonical output layout the samples were written in (``aformat``'s spelling)
    channel_layout: str
    #: the clip's whole length in output samples
    clip_samples: int
    fade_in_samples: int
    fade_out_samples: int
    #: the render-layer semantics these bytes are valid for
    semantics_version: str

    def holds_the_complete_clip(self, prepared: PreparedAudio) -> bool:
        """Whether *prepared* is the whole stream this key names, rather than part of it.

        A TASK_28b1 job-local slice stops at the deepest chunk boundary inside the clip,
        so it holds fewer samples than :attr:`clip_samples` and this answers False: that
        is the check that keeps a partial prefix out of a complete entry, and it also
        refuses a descriptor prepared for another rate or layout. The store's own byte
        and identity checks (TASK_28b-cache) sit on top of this one.
        """
        return (
            prepared.samples == self.clip_samples
            and prepared.sample_rate == self.sample_rate
            and prepared.channel_layout == self.channel_layout
        )


def prepared_clip_key(
    plan: RenderPlan,
    clip_id: str,
    asset_paths: dict[str, Path],
    sources: dict[tuple[str, int], StreamSource],
    recorded_identities: Mapping[str, Identity] | None = None,
) -> PreparedClipKey:
    """Name the complete processed-clip stream that clip's records describe.

    Same inputs as :func:`prepare_clip_audio` — any plan containing the clip supplies
    the whole-clip counts and the output format, ``sources`` the resolved stream — and
    the same refusal for a clip that contributes no sound, an unregistered stream or an
    asset with no path. **Nothing is decoded**: the work is two dict lookups, the
    plan's already-computed counts and one ``stat()``, so a lookup can ask the question
    before deciding whether preparation is worth starting.

    A missing, changed or unreadable asset is refused rather than named: an entry keyed
    by a file that is not there, or not the recorded one, could only be filled by
    decoding something else. An asset with **no recorded identity** still gets a key —
    and that key carries the identity measured now, which is what a later lookup
    compares against. So a file swapped in at the same path either refuses the key
    (recorded identity supplied, ``CHANGED``) or yields a *different* key (nothing
    recorded): the old key cannot cover it either way.
    """
    item = next((a for a in plan.audio_items if a.clip.id == clip_id), None)
    if item is None:
        raise RenderError(
            f"Clip {clip_id} contributes no sound to this plan: there is nothing "
            "to identify for it"
        )
    clip = item.clip
    asset_id = clip.asset_id
    source = sources.get((asset_id, clip.stream_index))
    if source is None:
        raise RenderError(
            f"Stream {asset_id}#{clip.stream_index} is not registered: clip {clip_id} "
            "cannot be identified, let alone prepared"
        )
    source_path = asset_paths.get(asset_id)
    if source_path is None:
        raise RenderError(
            f"Asset {asset_id} is not available for rendering (renamed or moved? "
            "relink it before identifying its audio)"
        )
    source_path = Path(source_path)
    recorded = (recorded_identities or {}).get(asset_id)
    availability = check(source_path, recorded, source_path.name)
    if not availability.usable or availability.found is None:
        raise RenderError(
            f"Asset {asset_id} cannot identify prepared audio: {availability.describe()}"
        )
    layout = normalise_layout(plan.channel_layout)
    if LAYOUT_CHANNELS.get(layout) is None:  # normalise_layout already refused it
        raise RenderError(f"Channel layout {layout!r} has no known channel count")

    return PreparedClipKey(
        clip=clip,
        source=source,
        asset_path=source_path,
        recorded_identity=recorded,
        actual_identity=availability.found,
        sample_rate=plan.quantisation.sample_rate,
        channel_layout=layout,
        clip_samples=item.clip_samples,
        fade_in_samples=item.fade_in_samples,
        fade_out_samples=item.fade_out_samples,
        semantics_version=SEMANTICS_VERSION,
    )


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
