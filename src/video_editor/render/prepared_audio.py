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
* **A store publishes only complete entries it owns** (TASK_28b-cache).
  :class:`PreparedAudioCache` keeps the entries a window prepared in a directory it
  created, charges the exact bytes and entry count *before* a writer decodes anything,
  pins a file with a read lease, and removes only files it handed out itself — never a
  file from an earlier run and never anything it did not create.

* **A clear or a close never adopts in-flight work** (TASK_28b-clear).
  :meth:`PreparedAudioCache.clear` retires everything at once, so an old key misses
  immediately while a file a reader holds, or a partial a writer is still filling, stays
  where its owner left it; a result prepared under a cleared store is refused rather than
  published, and :meth:`PreparedAudioCache.close` afterwards takes back only what nobody
  is holding any more.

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

import contextlib
import re
import shutil
import threading
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from uuid import uuid4

from ..core.model import Clip, StreamSource
from ..fs.identity import Identity, check
from .cache import SEMANTICS_VERSION
from .exporter import TEMP_MARGIN_BYTES, RenderCancelled, RenderError, _run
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


# ------------------------------------------------------------------ the store


#: Provisional budgets for one window's store (TASK_28b-cache). One 120-minute clip is
#: about 2.58 GiB of 48 kHz float32 stereo and about 7.72 GiB in 5.1, so the byte cap is
#: what usually bites and the count cap is there for many shorter clips. Both are
#: constructor arguments; the user-facing disk budget policy stays TASK_30a/37d.
DEFAULT_PREPARED_BYTES = 16 * 1024 * 1024 * 1024
DEFAULT_PREPARED_ENTRIES = 64

#: The writer's staging path stays the entry's path: ``prepare_clip_audio`` already owns
#: a partial path it was told to create and never rename.
_PARTIAL_SUFFIX = ".partial.f32"
#: Only files this store created carry this name shape, and only inside its own ``root``.
_OWNED_NAME = re.compile(rf"^prepared-[0-9a-f]{{32}}{re.escape(_PARTIAL_SUFFIX)}$")


class PreparedAudioRefused(RenderError):
    """This store cannot take the work, so the caller must use another path.

    A refusal is never an approximation and never a half-result: it leaves no new file,
    no charge and no entry behind, so the caller can fall back to the ordinary exact
    render path (TASK_28b2 turns it into a render warning).
    """


@dataclass(frozen=True)
class PreparedEntry:
    """One complete prepared clip that this store owns."""

    key: PreparedClipKey
    prepared: PreparedAudio

    @property
    def path(self) -> Path:
        return self.prepared.path


@dataclass(eq=False)
class PreparedLease:
    """A read pin on one entry instance (TASK_28b-cache).

    It is not a key, and two leases for one key are not interchangeable:
    :meth:`PreparedAudioCache.release` takes this exact object, so handing a lease back
    never unpins a file another reader is still using, and releasing the same lease
    twice does nothing the second time. While any lease is held the entry is not
    evictable and its file is never removed.
    """

    entry: PreparedEntry
    released: bool = False

    @property
    def key(self) -> PreparedClipKey:
        return self.entry.key

    @property
    def prepared(self) -> PreparedAudio:
        return self.entry.prepared

    @property
    def path(self) -> Path:
        return self.entry.path


@dataclass(eq=False)
class PreparedReservation:
    """One writer's claim on a new path and an exact budget (TASK_28b-cache).

    :attr:`partial` is the path the store created for this writer alone — the same
    caller-owned "partial path that must not exist yet" convention
    :func:`prepare_clip_audio` uses — and it becomes the entry's path when the result is
    committed. :attr:`budget_bytes` is what the complete clip will cost, computed from
    the key before anything is decoded, so the bytes are spoken for across the whole
    preparation.
    """

    key: PreparedClipKey
    partial: Path
    budget_bytes: int


@dataclass
class _EntryState:
    """One stored entry: its record, its byte charge, and how many readers pin it."""

    record: PreparedEntry
    charge: int
    leases: int = 0


class PreparedAudioCache:
    """A window-private store of complete processed clips, bounded in bytes and entries.

    Everything about it is deliberately narrow (TASK_28b-cache):

    * **One directory, one window.** It writes only inside ``root``, which it creates,
      using names it generated itself from :func:`uuid4`. It never scans the directory,
      so a file from an earlier run is not adopted as an entry — and not deleted either,
      because it is not this store's. Nothing outside ``root``, and nothing whose name
      this store did not issue, is ever removed: a user's file sitting in the same
      directory survives every eviction, abort and failed publication. The corollary is a
      documented limit: a store directory abandoned by a killed process keeps every file
      it held, because nothing here looks inside a directory it did not create (reclaiming
      one is later work).
    * **A lookup answers with a lease, not a path.** :meth:`acquire` pins what it hands
      out and :meth:`release` takes back the exact lease it gave, so a reader can never
      have its file removed underneath it.
    * **A writer pays before it decodes.** :meth:`reserve` registers the reservation,
      its byte charge and its unique path, evicting least-recently-used *unleased*
      complete entries first, and refuses — without writing anything — if the entry is
      already present, already being written, cannot fit because everything else is in
      use, or if the volume's actual free space (measured with the same
      :data:`~video_editor.render.exporter.TEMP_MARGIN_BYTES` the exporter insists on)
      would not hold it. :meth:`commit` then re-checks the result against the key and
      publishes only that reservation's own file; :meth:`abort` takes back the charge
      and removes only that partial.
    * **One writer per key, and nobody waits.** A second :meth:`reserve` for a key that
      already has an entry or a live reservation is refused outright. There is no worker,
      no queue, and no lock held across FFmpeg work: the lock covers the bookkeeping maps
      and the retirement of files this store owns (which must happen before free space is
      measured), so a long preparation never blocks another request.
    * **Retirement is not a wait** (TASK_28b-clear). :meth:`clear` unregisters everything
      at once, so an old key misses immediately, and then leaves alone whatever somebody
      is still using: a leased file stays on disk, still owned by this store, until the
      last :meth:`release` removes it, and a writer that has not published keeps its byte
      charge, its slot and its partial until it calls :meth:`commit` — which publishes
      nothing into a cleared store — or :meth:`abort`. :meth:`close` additionally refuses
      new work and takes back the partials of writers whose work is over, so it is only
      called once this window's owners have joined.

    Entry *counts* include live reservations: a clip being prepared occupies a slot and a
    byte charge that a competing request must be told about, which is what makes
    :attr:`total_bytes` and :attr:`entry_count` exact rather than optimistic. Withdrawn
    reservations (TASK_28b-clear) are charged in the same way until the writer that made
    them finishes.
    """

    def __init__(
        self,
        root: Path,
        max_bytes: int = DEFAULT_PREPARED_BYTES,
        max_entries: int = DEFAULT_PREPARED_ENTRIES,
    ) -> None:
        if max_bytes <= 0 or max_entries <= 0:
            raise ValueError("prepared-audio budgets must be positive")
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_bytes = int(max_bytes)
        self.max_entries = int(max_entries)
        self._lock = threading.RLock()  # reentrant: retiring an entry deletes its file under it
        #: least-recently-used first; touched by ``acquire`` and by ``commit``
        self._entries: OrderedDict[PreparedClipKey, _EntryState] = OrderedDict()
        self._reservations: dict[PreparedClipKey, PreparedReservation] = {}
        #: reservations a ``clear`` withdrew: still charged, never published, and their
        #: partials belong to a writer that is still running
        self._withdrawn: dict[Path, PreparedReservation] = {}
        #: entries eviction or ``clear`` unregistered while a reader still held them:
        #: the store still owns the file and the last ``release`` removes it
        self._pinned: dict[Path, _EntryState] = {}
        #: the paths this store issued and has not removed: entries plus live partials
        self._issued: set[Path] = set()
        self._stored_bytes = 0
        self._reserved_bytes = 0
        #: set by ``close``: the store takes no new work after its owners have joined
        self._closed = False

    # ------------------------------------------------------------------- reading
    def acquire(self, key: PreparedClipKey) -> PreparedLease | None:
        """Pin the complete entry for *key*, or None when there is no usable one.

        An entry whose file has gone, or no longer has the exact size it was published
        with, is dropped and answers as a miss: the store never hands out a path that
        cannot give the samples its descriptor claims.
        """
        with self._lock:
            state = self._entries.get(key)
            if state is None:
                return None
            if self._size_on_disk(state.record.path) != state.charge:
                self._retire(key, state, delete=True)
                return None
            self._entries.move_to_end(key)
            state.leases += 1
            return PreparedLease(entry=state.record)

    def release(self, lease: PreparedLease) -> None:
        """Give back one lease, and nothing else. Releasing it again does nothing.

        The last release of an entry that eviction or :meth:`clear` had already
        retired is what removes its file: until then it stayed on disk because
        somebody was reading it, and it is still this store's file to remove. A
        release only ever touches that one path, so an entry or partial made after
        the retirement is untouched by it.
        """
        if lease.released:
            return
        lease.released = True
        with self._lock:
            state = self._entries.get(lease.key)
            if state is not None and state.record is lease.entry and state.leases:
                state.leases -= 1
                return
            retired = self._pinned.get(lease.path)
            if retired is None or retired.record is not lease.entry or not retired.leases:
                return  # not this store's, or this lease's pin is already gone
            retired.leases -= 1
            if retired.leases == 0:
                del self._pinned[lease.path]
                self._remove(lease.path)

    # -------------------------------------------------------------- lifecycle
    def clear(self) -> None:
        """Unregister everything this store holds, without waiting for anybody.

        Every key made before this call misses from here on: :meth:`acquire` answers
        None and :meth:`keys` is empty. What happens to the files depends on who is
        still using them:

        * an entry nobody is reading is removed, and its charge returns;
        * an entry a reader holds stays on disk, still owned by this store, and its
          last :meth:`release` removes it. Its charge has already returned, which is
          what lets a cleared store take new work while an old reader finishes;
        * a reservation that has not published yet is withdrawn: its byte charge and
          its slot stay spoken for until that writer finishes, and its partial is
          removed only then — by a :meth:`commit` that publishes nothing into a
          cleared store, or by :meth:`abort`. Deleting it here would not stop the
          child that is writing it, so this call never touches it. Its key is free
          again: a later request for that clip gets its own path and its own charge,
          and nothing the withdrawn writer then does reaches it.

        Nothing is waited for, nothing is swept, and nothing this store did not issue
        is looked at or removed. Idempotent.
        """
        with self._lock:
            for key, state in list(self._entries.items()):
                self._retire(key, state, delete=True)
            for key, reservation in list(self._reservations.items()):
                del self._reservations[key]
                # the writer is still running: its charge, slot and partial all stay
                # where they are until it finishes with them
                self._withdrawn[reservation.partial] = reservation

    def close(self) -> None:
        """Shut the store down: no new work, and every owned file nobody holds is gone.

        Only safe once this window's owners have joined, so that every child which
        could write one of these partials has finished — close removes the partials of
        writers that never published, and doing that while one was still decoding
        would cut a running job short. Afterwards :meth:`reserve` refuses and
        :meth:`commit` publishes nothing, while :meth:`release` and :meth:`abort` still
        clean up after themselves, so a lease handed out before the close removes its
        own file when it comes back.

        ``root`` itself is left in place, along with every file this store did not
        issue: close is not a sweep of old temporary files, and a directory abandoned
        by a killed process is a known limit for later recovery work. Idempotent.
        """
        with self._lock:
            self._closed = True
            self.clear()
            # those writers are finished by the time the owners join, so what clear
            # left in their hands — and the capacity they held — comes back now
            for partial, reservation in list(self._withdrawn.items()):
                del self._withdrawn[partial]
                self._reserved_bytes -= reservation.budget_bytes
                self._remove(partial)

    # ------------------------------------------------------------------ writing
    def reserve(self, key: PreparedClipKey) -> PreparedReservation:
        """Claim a fresh path and an exact byte/count budget for one writer of *key*.

        Raises :class:`PreparedAudioRefused` — having created nothing and charged
        nothing — when this store is closed, when it already holds this entry complete,
        when another writer already holds it, when the budget cannot hold another entry
        because what is there is in use, or when the volume lacks the bytes plus the
        usual margin. On success the charge and the path are registered, so the space is
        spoken for before the caller starts decoding.
        """
        channels = LAYOUT_CHANNELS.get(key.channel_layout)
        if channels is None:
            raise PreparedAudioRefused(
                f"Channel layout {key.channel_layout!r} has no known channel count: "
                "its prepared audio cannot be sized, so it cannot be stored"
            )
        budget = key.clip_samples * channels * BYTES_PER_SAMPLE
        with self._lock:
            if self._closed:
                raise PreparedAudioRefused(
                    "this store is closed: it takes no new prepared audio work"
                )
            if key in self._entries:
                raise PreparedAudioRefused(
                    "this store already holds the complete clip for this key: acquire "
                    "it instead of preparing it again"
                )
            if key in self._reservations:
                raise PreparedAudioRefused(
                    "another writer already holds this entry; the store never prepares "
                    "the same clip twice at once and never waits for one"
                )
            pinned_bytes = sum(s.charge for s in self._entries.values() if s.leases)
            pinned_count = sum(1 for s in self._entries.values() if s.leases)
            # a cleared store still owes a withdrawn writer its room: its child is
            # still running and may still fill the bytes it paid for
            held = len(self._reservations) + len(self._withdrawn)
            if (
                pinned_bytes + self._reserved_bytes + budget > self.max_bytes
                or pinned_count + held + 1 > self.max_entries
            ):
                raise PreparedAudioRefused(
                    f"no room in this store for another {budget} byte entry: "
                    f"{pinned_bytes + self._reserved_bytes} bytes and "
                    f"{pinned_count + held} entries are already held "
                    f"by entries in use, out of {self.max_bytes} bytes and "
                    f"{self.max_entries} entries, and this store never evicts what a "
                    "reader is using or a writer is filling"
                )
            # evicting our own files happens inside the lock because the free-space
            # measurement below has to see the room they give back
            self._make_room(budget)
            try:
                free = shutil.disk_usage(self.root).free
            except OSError as exc:  # pragma: no cover - unreadable mount point
                raise PreparedAudioRefused(
                    f"cannot check free space for {self.root}: {exc}"
                ) from exc
            if budget + TEMP_MARGIN_BYTES > free:
                raise PreparedAudioRefused(
                    f"storing this entry needs {budget} bytes plus the "
                    f"{TEMP_MARGIN_BYTES} byte margin, and only {free} bytes are free "
                    f"on {self.root}"
                )
            reservation = PreparedReservation(
                key=key,
                partial=self._new_partial_locked(),
                budget_bytes=budget,
            )
            self._issued.add(reservation.partial)
            self._reservations[key] = reservation
            self._reserved_bytes += budget
            return reservation

    def commit(
        self, reservation: PreparedReservation, prepared: PreparedAudio
    ) -> PreparedLease:
        """Publish *prepared* as the entry *reservation* paid for, and pin it.

        Every promise the key makes is checked against what is actually on disk before
        anything is registered: that the bytes are at the reserved path at all, that the
        descriptor is the **complete** clip this key names
        (:meth:`PreparedClipKey.holds_the_complete_clip`) in the rate, layout and channel
        count that layout implies, that the file holds exactly the bytes that adds up to,
        and that the source is still the file the key was built from. Anything else
        raises, removes the store's own partial and returns the charge, so a truncated or
        mismatched result can never become a hit.

        The writer gets a lease on what it published: the file it is about to read is
        pinned until it releases, so a competing request cannot evict a result that was
        just paid for.

        A reservation that :meth:`clear` withdrew publishes nothing: a store that has
        been cleared does not gain an entry nobody asked it to keep any more. What that
        writer finishing costs it is the same as any other refusal — its own partial is
        removed and its capacity returns — and a lookup for its key still misses.
        """
        with self._lock:
            withdrawn = self._withdrawn.get(reservation.partial) is reservation
            if withdrawn:
                problem = (
                    "this store was cleared while this entry was being prepared, and a "
                    "cleared store publishes nothing"
                )
            elif self._reservations.get(reservation.key) is not reservation:
                raise PreparedAudioRefused(
                    f"{reservation.partial} is not a live reservation of this store for "
                    "this key: an old or foreign reservation publishes nothing"
                )
            else:
                problem = self._why_unpublishable(reservation, prepared)
                if problem is None:
                    state = _EntryState(
                        record=PreparedEntry(key=reservation.key, prepared=prepared),
                        charge=reservation.budget_bytes,
                        leases=1,
                    )
                    self._entries[reservation.key] = state
                    self._entries.move_to_end(reservation.key)
                    del self._reservations[reservation.key]
                    self._reserved_bytes -= reservation.budget_bytes
                    self._stored_bytes += reservation.budget_bytes
                    return PreparedLease(entry=state.record)
            # whichever check failed, this writer is finished with the reservation: its
            # capacity comes back and its partial goes with it
            if withdrawn:
                del self._withdrawn[reservation.partial]
            else:
                del self._reservations[reservation.key]
            self._reserved_bytes -= reservation.budget_bytes
        # the writer's bytes are only ever this store's own partial: it goes back with
        # the charge, so nothing that failed these checks can be read as a hit
        self._remove(reservation.partial)
        raise PreparedAudioRefused(
            f"prepared audio cannot be stored for this clip: {problem}"
        )

    def abort(self, reservation: PreparedReservation) -> None:
        """Give up one reservation: its charge returns and its own partial is removed.

        Idempotent, and tied to this object — an older reservation of the same key (one
        already committed or aborted, or one from another store) gives up nothing, so a
        late abort cannot cut short the entry or partial that replaced it. A reservation
        that :meth:`clear` withdrew is still this store's to abort: that abort, and not
        the clear, is what returns its capacity and removes its partial, because only
        this call knows the writer is finished with it.
        """
        with self._lock:
            withdrawn = self._withdrawn.get(reservation.partial) is reservation
            if not withdrawn and self._reservations.get(reservation.key) is not reservation:
                return
            if withdrawn:
                del self._withdrawn[reservation.partial]
            else:
                del self._reservations[reservation.key]
            self._reserved_bytes -= reservation.budget_bytes
        self._remove(reservation.partial)

    # --------------------------------------------------------------- accounting
    @property
    def total_bytes(self) -> int:
        """Bytes charged, live reservations and withdrawn ones included."""
        return self._stored_bytes + self._reserved_bytes

    @property
    def reserved_bytes(self) -> int:
        """Bytes held by writers that have not published anything yet.

        A reservation a :meth:`clear` withdrew is in that total until the writer
        finishes with it: the bytes are still spoken for.
        """
        return self._reserved_bytes

    @property
    def entry_count(self) -> int:
        """Stored entries plus live and withdrawn reservations: everything holding a slot."""
        return len(self._entries) + len(self._reservations) + len(self._withdrawn)

    def keys(self) -> tuple[PreparedClipKey, ...]:
        """Stored keys only, least-recently-used first.

        An entry that eviction or :meth:`clear` has retired is not in here, even while
        a reader still holds its file: retiring it is what makes the key miss.
        """
        with self._lock:
            return tuple(self._entries)

    def leases_of(self, key: PreparedClipKey) -> int:
        """How many read leases pin the stored entry for *key*."""
        with self._lock:
            state = self._entries.get(key)
            return 0 if state is None else state.leases

    def owns(self, path: Path) -> bool:
        """Whether *path* is a file this store issued and has not removed."""
        with self._lock:
            return Path(path) in self._issued

    def owned_paths(self) -> frozenset[Path]:
        """Every path this store can still remove.

        Its stored entries, its live partials, and the files of entries it retired
        while somebody was reading them — those go with the last lease.
        """
        with self._lock:
            return frozenset(self._issued)

    # ------------------------------------------------------------- bookkeeping
    def _new_partial_locked(self) -> Path:
        """A path in this directory that nothing here, and nothing on disk, already holds.

        Call under the lock. Uniqueness is what lets one writer's abort, and only that
        writer's, be identified by its reservation object: two windows preparing the same
        clip get different paths even when they ask in the same store directory.
        """
        while True:
            candidate = self.root / f"prepared-{uuid4().hex}{_PARTIAL_SUFFIX}"
            if candidate not in self._issued and not candidate.exists():
                return candidate

    def _make_room(self, budget: int) -> None:
        """Retire least-recently-used unleased entries. Call under the lock."""
        for key, state in list(self._entries.items()):
            if (
                self._stored_bytes + self._reserved_bytes + budget <= self.max_bytes
                and len(self._entries) + len(self._reservations) + len(self._withdrawn)
                + 1 <= self.max_entries
            ):
                return
            if state.leases:
                continue  # a reader is using this file: it stays, budget or no budget
            self._retire(key, state, delete=True)

    def _retire(self, key: PreparedClipKey, state: _EntryState, delete: bool) -> None:
        """Unregister one entry, and delete its file if nobody is reading it.

        Call under the lock. A leased entry is only unregistered: the reader still holds
        that path, so the file stays on disk and stays this store's, parked in
        :attr:`_pinned` until the last :meth:`release` removes it (TASK_28b-clear). Its
        charge is given back either way — that is what lets a cleared or full store take
        new work while somebody finishes reading what it no longer registers.
        """
        self._entries.pop(key, None)
        self._stored_bytes -= state.charge
        if state.leases:
            self._pinned[state.record.path] = state
        elif delete:
            self._remove(state.record.path)

    def _why_unpublishable(
        self, reservation: PreparedReservation, prepared: PreparedAudio
    ) -> str | None:
        """Why *prepared* may not be published for *reservation*, or None. Call under lock."""
        key = reservation.key
        if prepared.path != reservation.partial:
            return (
                f"the bytes are at {prepared.path}, not at the path this store reserved "
                f"({reservation.partial}); only the reserved file is published"
            )
        if not key.holds_the_complete_clip(prepared):
            return (
                f"{prepared.samples} sample(s) at {prepared.sample_rate} Hz "
                f"{prepared.channel_layout!r} is not the complete clip this key names "
                f"({key.clip_samples} at {key.sample_rate} Hz {key.channel_layout!r})"
            )
        channels = LAYOUT_CHANNELS.get(key.channel_layout)
        if channels is None or prepared.channels != channels:
            return (
                f"{prepared.channels} channel(s) do not match layout "
                f"{key.channel_layout!r}"
            )
        # the four checks above fix the byte size exactly (samples x channels x 4), so
        # the only question left is whether the writer really wrote that many bytes
        actual = self._size_on_disk(reservation.partial)
        if actual is None:
            return f"nothing was written to {reservation.partial}"
        if actual != reservation.budget_bytes:
            return (
                f"{reservation.partial} holds {actual} bytes, not the "
                f"{reservation.budget_bytes} this entry paid for"
            )
        availability = check(key.asset_path, key.actual_identity, key.asset_path.name)
        if not availability.usable:
            return (
                "the source is no longer the file this key was made from: "
                f"{availability.describe()}"
            )
        return None

    @staticmethod
    def _size_on_disk(path: Path) -> int | None:
        try:
            return path.stat().st_size
        except OSError:
            return None

    def _remove(self, path: Path) -> None:
        """Delete one file this store created in its own directory, and never another."""
        path = Path(path)
        if path.parent != self.root or not _OWNED_NAME.fullmatch(path.name):
            return  # not a path this store issued: never anyone else's file to delete
        with self._lock:
            self._issued.discard(path)
        with contextlib.suppress(FileNotFoundError):  # already gone underneath us
            path.unlink()

