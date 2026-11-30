"""What identifies "the complete processed sound of one clip", and what a store does with it.

The key is built from records plus one ``stat()``, never from decoded media, so this
file uses small text files as assets and measures only what the key claims. Nothing
here encodes anything: a claim about which *inputs* identify a prepared clip does not
need a render, and the sample-exactness of a prepared stream is measured with real
media in ``tests/test_audio_slice_reuse.py``.

What is being held to:

* two different render ranges of one unchanged clip, and an edit somewhere else in the
  document, name **the same** entry — the range-local slice fields differ, and the key
  does not care, because the chain ran on whole-clip counts;
* a changed tempo, source slice, gain, fade, output sample rate, output layout, relink
  or on-disk file name **a different** entry, or **refuse** outright: a clip whose
  inputs changed cannot be served samples prepared for other inputs, and an asset that
  is missing, unreadable or not the recorded file cannot name an entry at all;
* a job-local prefix (TASK_28b1) is shorter than the whole clip, so it is not the
  complete stream a full-clip key names.

The second half measures ``PreparedAudioCache`` (TASK_28b-cache) the same way: the
writer's output is faked by writing the exact byte count a preparation promises, which
is all the store can see and all it decides on. What is held to there is the store's
own bookkeeping — leases, reservations, eviction, refusal and ownership — asserted
against the bytes and files actually on disk. The last two tests drive TASK_28b-clear's
retirement as one deterministic interleaving, with no threads: what a clear and a close
make a key answer, what they leave on disk for the reader or writer still using it, and
what they refuse to publish or to remove.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

from core_helpers import add_clip, make_base
from video_editor.core.commands import SetFadesCommand
from video_editor.core.model import Clip, Project
from video_editor.fs.identity import Identity
from video_editor.render import cache
from video_editor.render.exporter import TEMP_MARGIN_BYTES, RenderError
from video_editor.render.graph import BYTES_PER_SAMPLE
from video_editor.render.plan import build_plan
from video_editor.render.prepared_audio import (
    DEFAULT_PREPARED_BYTES,
    DEFAULT_PREPARED_ENTRIES,
    PreparedAudio,
    PreparedAudioCache,
    PreparedAudioRefused,
    PreparedClipKey,
    PreparedLease,
    PreparedReservation,
    prepared_clip_key,
)

F = Fraction
ZERO = F(0)
#: the clip under test: 4 s of the aa#1 stream at output 48 kHz stereo
CLIP_DURATION = F(4)
FADE_IN = F(1, 2)
FADE_OUT = F(1)
CLIP_SAMPLES = 192_000  # 4 s at 48 kHz
FADE_IN_SAMPLES = 24_000
FADE_OUT_SAMPLES = 48_000
CHANNELS = 2
#: what one complete entry of this clip costs: samples x channels x bytes
ENTRY_BYTES = CLIP_SAMPLES * CHANNELS * BYTES_PER_SAMPLE


@dataclass(frozen=True)
class Lookup:
    """One call's worth of ``prepared_clip_key`` arguments, plus the range planned."""

    project: Project
    paths: dict[str, Path]
    identities: dict[str, Identity] | None = None
    start: Fraction = ZERO
    end: Fraction | None = None
    scale: Fraction = Fraction(1)


def base_lookup(tmp_path: Path) -> Lookup:
    """One faded audio clip, its asset a plain file whose identity is stat-able."""
    project = SetFadesCommand("a", FADE_IN, FADE_OUT).apply(
        add_clip(make_base(), "a", "at", ZERO, CLIP_DURATION, asset="aa", stream=1)
    )
    media = tmp_path / "aa.bin"
    media.write_bytes(b"the first encode\n")
    return Lookup(project=project, paths={"aa": media})


def key_for(lookup: Lookup) -> PreparedClipKey:
    plan = build_plan(lookup.project, lookup.start, lookup.end, lookup.scale)
    sources = {(s.asset_id, s.stream_index): s for s in lookup.project.sources}
    return prepared_clip_key(plan, "a", lookup.paths, sources, lookup.identities)


# --------------------------------------------------------------- the changes

def _later_range_of_the_same_clip(base: Lookup) -> Lookup:
    """A range starting inside the clip: a different slice, the same processing."""
    late = replace(base, start=F(2), end=F(3))
    whole, part = build_plan(base.project), build_plan(late.project, late.start, late.end)
    # the slice really did move, and the whole-clip context the chain runs on did not
    assert (whole.audio_items[0].pre_samples, whole.audio_items[0].samples) == (
        0,
        CLIP_SAMPLES,
    )
    assert (part.audio_items[0].pre_samples, part.audio_items[0].samples) == (
        96_000,
        48_000,
    )
    assert (part.audio_items[0].clip_samples, part.audio_items[0].fade_in_samples) == (
        CLIP_SAMPLES,
        FADE_IN_SAMPLES,
    )
    assert part.audio_items[0].fade_out_samples == FADE_OUT_SAMPLES
    return late


def _edit_elsewhere_in_the_document(base: Lookup) -> Lookup:
    """Another clip on the same track, later: the mix gains a branch, clip a does not."""
    project = add_clip(base.project, "b", "at", F(6), F(2), asset="aa", stream=1)
    assert len(build_plan(project).audio_items) == 2, "the second clip contributes nothing"
    return replace(base, project=project)


def _picture_geometry_only(base: Lookup) -> Lookup:
    """A smaller picture: the same sound, a different frame size."""
    return replace(base, scale=F(1, 2))


def _with_clip(base: Lookup, changed_clip: Clip) -> Lookup:
    """The same request with clip ``a`` replaced by *changed_clip*."""
    clips = tuple(
        changed_clip if c.id == "a" else c for c in base.project.clips
    )
    return replace(base, project=replace(base.project, clips=clips))


def _playback_rate_changed(base: Lookup) -> Lookup:
    changed = _with_clip(base, replace(base.project.clip("a"), rate=F(25, 24)))
    assert build_plan(changed.project).audio_items[0].clip_samples == 184_320, (
        "the tempo did not change how much sound the clip holds"
    )
    return changed


def _source_slice_changed(base: Lookup) -> Lookup:
    return _with_clip(
        base, replace(base.project.clip("a"), source_in=F(1), source_out=F(5))
    )


def _gain_changed(base: Lookup) -> Lookup:
    return _with_clip(base, replace(base.project.clip("a"), gain=F(1, 2)))


def _fades_changed(base: Lookup) -> Lookup:
    changed = _with_clip(
        base, replace(base.project.clip("a"), fade_in=F(1), fade_out=F(2))
    )
    item = build_plan(changed.project).audio_items[0]
    assert (item.fade_in_samples, item.fade_out_samples) == (48_000, 96_000), (
        "the fades did not move in whole output samples"
    )
    return changed


def _output_sample_rate_changed(base: Lookup) -> Lookup:
    project = replace(base.project, output=replace(base.project.output, sample_rate=44_100))
    assert build_plan(project).audio_items[0].clip_samples == 176_400, (
        "the output rate did not change how much sound the clip holds"
    )
    return replace(base, project=project)


def _output_layout_changed(base: Lookup) -> Lookup:
    output = replace(base.project.output, channel_layout="5.1")
    return replace(base, project=replace(base.project, output=output))


def _relinked_to_another_file(base: Lookup) -> Lookup:
    """The same records resolved to a different file, identity re-recorded as relink does."""
    other = base.paths["aa"].with_name("aa-other-encode.bin")
    other.write_bytes(b"a different encode of the same film\n")
    return replace(
        base,
        paths={**base.paths, "aa": other},
        identities={"aa": Identity.of(other)},
    )


def _file_replaced_with_nothing_recorded(base: Lookup) -> Lookup:
    """A re-encode dropped at the same path; the project never recorded an identity."""
    base.paths["aa"].write_bytes(b"a re-encode at the same name\n" * 3)
    return base


def _file_replaced_against_a_recorded_identity(base: Lookup) -> Lookup:
    """The same swap, with the project still holding the old file's record."""
    recorded = Identity.of(base.paths["aa"])
    base.paths["aa"].write_bytes(b"a re-encode at the same name\n" * 3)
    return replace(base, identities={"aa": recorded})


def _asset_missing(base: Lookup) -> Lookup:
    base.paths["aa"].unlink()
    return base


def _asset_unreadable(base: Lookup) -> Lookup:
    directory = base.paths["aa"].with_name("not-a-file")
    directory.mkdir()
    return replace(base, paths={**base.paths, "aa": directory})


@pytest.mark.parametrize(
    ("expect", "change", "reason"),
    [
        ("same", _later_range_of_the_same_clip, ""),
        ("same", _edit_elsewhere_in_the_document, ""),
        ("same", _picture_geometry_only, ""),
        ("differ", _playback_rate_changed, ""),
        ("differ", _source_slice_changed, ""),
        ("differ", _gain_changed, ""),
        ("differ", _fades_changed, ""),
        ("differ", _output_sample_rate_changed, ""),
        ("differ", _output_layout_changed, ""),
        ("differ", _relinked_to_another_file, ""),
        ("differ", _file_replaced_with_nothing_recorded, ""),
        ("refuses", _file_replaced_against_a_recorded_identity, "not the file recorded"),
        ("refuses", _asset_missing, "is not there"),
        ("refuses", _asset_unreadable, "not a regular file"),
    ],
)
def test_only_the_clips_processing_inputs_identify_a_prepared_clip(
    tmp_path: Path, expect: str, change: Callable[[Lookup], Lookup], reason: str
):
    base = base_lookup(tmp_path)
    want = key_for(base)
    assert (want.clip_samples, want.fade_in_samples, want.fade_out_samples) == (
        CLIP_SAMPLES,
        FADE_IN_SAMPLES,
        FADE_OUT_SAMPLES,
    )
    assert want.semantics_version == cache.SEMANTICS_VERSION

    changed = change(base)
    if expect == "refuses":
        with pytest.raises(RenderError, match=reason):
            key_for(changed)
        return
    got = key_for(changed)
    if expect == "same":
        assert got == want, f"{change.__name__} invalidated a prepared clip it cannot change"
    else:
        assert got != want, f"{change.__name__} was accepted under the unchanged clip's key"


def test_a_swapped_asset_cannot_be_found_under_the_key_that_named_the_old_file(
    tmp_path: Path,
):
    """Same path, same records, different bytes: the old key is not the new key."""
    base = base_lookup(tmp_path)
    old = key_for(base)
    assert key_for(base) == old, "one unchanged asset named two different entries"
    entries = {old: tmp_path / "clip-a.f32"}
    assert entries[key_for(base)] == tmp_path / "clip-a.f32", (
        "the key is not usable as a store key: a frozen record has to hash by value"
    )

    base.paths["aa"].write_bytes(b"a re-encode at the same name\n" * 3)
    after = key_for(base)
    assert after != old
    assert after.actual_identity == Identity.of(base.paths["aa"])
    assert old.actual_identity != Identity.of(base.paths["aa"]), (
        "the old key does not record the file it was made for, so nothing could tell "
        "that entry apart from the swapped file's samples"
    )
    assert (after.clip, after.source, after.asset_path) == (old.clip, old.source, old.asset_path)


def test_a_job_local_prefix_is_not_the_complete_clip_a_key_names(tmp_path: Path):
    """TASK_28b1's shorter slice must never answer a full-clip lookup."""
    key = key_for(base_lookup(tmp_path))
    prefix = PreparedAudio(
        path=tmp_path / "chunk-prefix.f32",
        samples=96_000,
        sample_rate=48_000,
        channel_layout="stereo",
        channels=2,
    )
    complete = replace(prefix, path=tmp_path / "clip-a.f32", samples=key.clip_samples)
    assert key.holds_the_complete_clip(complete)
    assert not key.holds_the_complete_clip(prefix), (
        "a prefix shorter than the clip was accepted as the whole clip"
    )
    assert not key.holds_the_complete_clip(replace(complete, sample_rate=44_100))
    assert not key.holds_the_complete_clip(replace(complete, channel_layout="mono"))


# -------------------------------------------------------------------- the store
# TASK_28b-cache measures the store's bookkeeping against the files actually on disk.
# Nothing here encodes anything: leaving the exact byte count a preparation promises is
# all of the writer's side the store can see, and all of it it decides on.


def store_at(tmp_path: Path, **budgets: int) -> PreparedAudioCache:
    """A store with the budgets under test, in a directory it creates for itself."""
    return PreparedAudioCache(tmp_path / "prepared-store", **budgets)


def store_keys(base: Lookup, count: int) -> list[PreparedClipKey]:
    """*count* different complete clips of one asset: only the gain differs, so every
    entry is the same length and costs exactly :data:`ENTRY_BYTES`."""
    return [
        key_for(_with_clip(base, replace(base.project.clip("a"), gain=F(i + 1, 10))))
        for i in range(count)
    ]


def write_prepared(
    reservation: PreparedReservation,
    samples: int | None = None,
    channels: int = CHANNELS,
) -> PreparedAudio:
    """Leave at the reserved path the bytes a preparation would write, and describe them."""
    count = reservation.key.clip_samples if samples is None else samples
    reservation.partial.write_bytes(b"\x00" * (count * channels * BYTES_PER_SAMPLE))
    return PreparedAudio(
        path=reservation.partial,
        samples=count,
        sample_rate=reservation.key.sample_rate,
        channel_layout=reservation.key.channel_layout,
        channels=channels,
    )


def prepare(store: PreparedAudioCache, key: PreparedClipKey) -> PreparedLease:
    """One complete entry, written and published the way this store requires."""
    reservation = store.reserve(key)
    return store.commit(reservation, write_prepared(reservation))


def charge(store: PreparedAudioCache) -> tuple[int, int, int]:
    """(slots held, bytes charged, of which still being written)."""
    return store.entry_count, store.total_bytes, store.reserved_bytes


def test_a_reservation_is_paid_for_before_anything_is_decoded(tmp_path: Path):
    """The budget and a unique path are taken up front, not after the work."""
    base = base_lookup(tmp_path)
    (key,) = store_keys(base, 1)
    store = store_at(tmp_path, max_bytes=8 * ENTRY_BYTES, max_entries=8)
    assert charge(store) == (0, 0, 0)

    reservation = store.reserve(key)
    assert reservation.budget_bytes == ENTRY_BYTES, "the charge is not the exact clip size"
    assert reservation.partial.parent == store.root
    assert not reservation.partial.exists(), "reserve wrote something before decoding"
    assert store.owns(reservation.partial)
    assert charge(store) == (1, ENTRY_BYTES, ENTRY_BYTES), "an in-progress entry is not charged"

    # a second writer for the same key is refused outright: no queue, and no second file
    with pytest.raises(PreparedAudioRefused, match="never prepares"):
        store.reserve(key)
    assert charge(store) == (1, ENTRY_BYTES, ENTRY_BYTES)
    assert list(store.root.iterdir()) == [], "a refused reservation created a file"

    prepared = write_prepared(reservation)
    lease = store.commit(reservation, prepared)
    assert lease.path == reservation.partial
    assert reservation.partial.stat().st_size == ENTRY_BYTES
    assert charge(store) == (1, ENTRY_BYTES, 0), "a published entry is still charged as reserved"
    assert store.leases_of(key) == 1, "the writer got no pin on what it published"

    # a second reader takes its own lease; releasing one keeps the other's file
    second = store.acquire(key)
    assert second is not None and second.prepared.samples == CLIP_SAMPLES
    assert store.leases_of(key) == 2
    store.release(second)
    store.release(second)  # idempotent, and never releases by key alone
    assert store.leases_of(key) == 1
    store.release(lease)
    assert store.leases_of(key) == 0
    assert store.keys() == (key,)
    # a finished reservation cannot publish again, and cannot take the entry's file
    with pytest.raises(PreparedAudioRefused, match="not a live reservation"):
        store.commit(reservation, prepared)
    assert lease.path.is_file() and charge(store) == (1, ENTRY_BYTES, 0)

    # and an entry cut short underneath the store stops being a hit
    with lease.path.open("r+b") as handle:
        handle.truncate(ENTRY_BYTES - 4)
    assert store.acquire(key) is None, "a truncated entry answered a lookup"
    assert charge(store) == (0, 0, 0) and not lease.path.exists()


def test_eviction_drops_the_least_recently_used_unleased_entry(tmp_path: Path):
    """A new reservation makes room in touch order, not in the order files were made."""
    base = base_lookup(tmp_path)
    a, b, c = store_keys(base, 3)
    store = store_at(tmp_path, max_bytes=10 * ENTRY_BYTES, max_entries=2)
    lease_a = prepare(store, a)
    lease_b = prepare(store, b)
    store.release(lease_a)
    store.release(lease_b)
    assert store.keys() == (a, b)
    store.release(store.acquire(a))  # a becomes the more recently used of the two
    assert store.keys() == (b, a)

    reservation = store.reserve(c)
    assert not lease_b.path.exists(), "the entry that was touched last was the one evicted"
    assert lease_a.path.is_file()
    assert store.keys() == (a,), "the in-progress entry was registered as stored"
    assert charge(store) == (2, 2 * ENTRY_BYTES, ENTRY_BYTES)
    store.commit(reservation, write_prepared(reservation))
    assert charge(store) == (2, 2 * ENTRY_BYTES, 0)
    assert store.keys() == (a, c)


def test_the_byte_cap_evicts_before_it_refuses(tmp_path: Path):
    """Bytes, not only slots, bound the store: a full budget retires an old entry."""
    base = base_lookup(tmp_path)
    a, b = store_keys(base, 2)
    store = store_at(tmp_path, max_bytes=ENTRY_BYTES, max_entries=8)
    lease_a = prepare(store, a)
    store.release(lease_a)

    reservation = store.reserve(b)
    assert not lease_a.path.exists(), "the byte cap was overrun instead of honoured"
    assert charge(store) == (1, ENTRY_BYTES, ENTRY_BYTES)
    lease_b = store.commit(reservation, write_prepared(reservation))
    assert charge(store) == (1, ENTRY_BYTES, 0)
    assert lease_b.path.is_file()


def test_pinned_entries_survive_a_competing_request_and_all_pinned_refuses(tmp_path: Path):
    """What a reader holds is never evicted; when that leaves no room, reserve refuses."""
    base = base_lookup(tmp_path)
    a, b, c = store_keys(base, 3)
    store = store_at(tmp_path, max_bytes=2 * ENTRY_BYTES, max_entries=2)
    lease_a = prepare(store, a)
    lease_b = prepare(store, b)
    assert charge(store) == (2, 2 * ENTRY_BYTES, 0)
    files_before = {path.name for path in store.root.iterdir()}

    with pytest.raises(PreparedAudioRefused, match="no room in this store"):
        store.reserve(c)
    assert charge(store) == (2, 2 * ENTRY_BYTES, 0), "a refusal charged a new entry"
    assert {path.name for path in store.root.iterdir()} == files_before, "a refusal wrote"
    assert lease_a.path.is_file() and lease_b.path.is_file()

    # releasing one entry gives exactly one victim: the unleased one
    store.release(lease_b)
    reservation = store.reserve(c)
    assert not lease_b.path.exists(), "the unleased entry was not the one evicted"
    assert lease_a.path.is_file(), "a leased entry was deleted under its reader"
    assert store.leases_of(a) == 1
    assert not reservation.partial.exists(), "the new writer's path was pre-written"
    assert charge(store) == (2, 2 * ENTRY_BYTES, ENTRY_BYTES)


def test_reserving_checks_the_volume_for_the_exact_bytes_plus_the_usual_margin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The free-space rule is the exporter's: bytes + TEMP_MARGIN_BYTES, measured now."""
    base = base_lookup(tmp_path)
    (key,) = store_keys(base, 1)
    store = store_at(tmp_path, max_bytes=8 * ENTRY_BYTES, max_entries=8)
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda path: SimpleNamespace(free=ENTRY_BYTES + TEMP_MARGIN_BYTES - 1),
    )
    with pytest.raises(PreparedAudioRefused, match="bytes are free") as refused:
        store.reserve(key)
    assert isinstance(refused.value, RenderError), "a refusal is a render error for the caller"
    assert charge(store) == (0, 0, 0)
    assert list(store.root.iterdir()) == [], "a refusal wrote a partial anyway"

    # exactly at the margin is allowed, the same boundary as check_temp_space
    monkeypatch.setattr(
        shutil, "disk_usage", lambda path: SimpleNamespace(free=ENTRY_BYTES + TEMP_MARGIN_BYTES)
    )
    store.reserve(key)
    assert charge(store) == (1, ENTRY_BYTES, ENTRY_BYTES)


def test_the_room_eviction_gives_back_is_measured_before_the_volume_is(tmp_path, monkeypatch):
    """Free space is read after our own files are gone, or a full store never fits again."""
    base = base_lookup(tmp_path)
    a, b = store_keys(base, 2)
    store = store_at(tmp_path, max_bytes=ENTRY_BYTES, max_entries=8)
    lease_a = prepare(store, a)
    store.release(lease_a)

    def one_entry_of_room(path: Path) -> SimpleNamespace:
        """A volume holding one entry plus the margin, counting what is on it now."""
        used = sum(entry.stat().st_size for entry in Path(path).iterdir())
        return SimpleNamespace(free=TEMP_MARGIN_BYTES + ENTRY_BYTES - used)

    monkeypatch.setattr(shutil, "disk_usage", one_entry_of_room)
    reservation = store.reserve(b)  # only fits because evicting a gave its bytes back
    assert not lease_a.path.exists()
    assert reservation.partial.is_relative_to(store.root)
    assert charge(store) == (1, ENTRY_BYTES, ENTRY_BYTES)


def test_abort_frees_the_reservation_and_removes_only_its_own_partial(tmp_path: Path):
    base = base_lookup(tmp_path)
    mine_key, theirs_key = store_keys(base, 2)
    store = store_at(tmp_path, max_bytes=4 * ENTRY_BYTES, max_entries=4)
    other = PreparedAudioCache(store.root, max_bytes=4 * ENTRY_BYTES, max_entries=4)

    mine = store.reserve(mine_key)
    theirs = other.reserve(theirs_key)
    mine.partial.write_bytes(b"a preparation that died halfway")
    theirs.partial.write_bytes(b"another window's partial")

    store.abort(mine)
    assert not mine.partial.exists(), "the aborted partial survived"
    assert charge(store) == (0, 0, 0)
    assert not store.owns(mine.partial)
    store.abort(mine)  # idempotent: it gives up nothing a second time
    assert charge(store) == (0, 0, 0)

    # another store's reservation is not this one's to release, and its file stays
    store.abort(theirs)
    assert theirs.partial.is_file(), "one window removed another window's partial"
    assert charge(other) == (1, ENTRY_BYTES, ENTRY_BYTES)
    with pytest.raises(PreparedAudioRefused, match="not a live reservation"):
        store.commit(theirs, write_prepared(theirs))
    assert theirs.partial.is_file() and charge(other) == (1, ENTRY_BYTES, ENTRY_BYTES)
    other.abort(theirs)
    assert not theirs.partial.exists() and charge(other) == (0, 0, 0)


@pytest.mark.parametrize(
    ("defect", "refusal"),
    [
        ("truncated", "holds 1535996 bytes"),
        ("prefix", "is not the complete clip"),
        ("rate", "is not the complete clip"),
        ("layout", "is not the complete clip"),
        ("elsewhere", "not at the path this store reserved"),
        ("nothing written", "nothing was written"),
        ("source swap", "no longer the file this key was made from"),
        ("aborted", "not a live reservation"),
    ],
)
def test_a_result_that_is_not_the_complete_clip_can_never_become_a_hit(
    tmp_path: Path, defect: str, refusal: str
):
    base = base_lookup(tmp_path)
    (key,) = store_keys(base, 1)
    store = store_at(tmp_path, max_bytes=4 * ENTRY_BYTES, max_entries=4)
    reservation = store.reserve(key)
    elsewhere = store.root / "somewhere-else.f32"
    elsewhere.write_bytes(b"someone else's bytes")
    result = write_prepared(reservation)
    if defect == "truncated":
        with reservation.partial.open("r+b") as handle:
            handle.truncate(ENTRY_BYTES - 4)
    elif defect == "prefix":
        # a TASK_28b1 job-local slice: fewer samples than the whole clip
        result = replace(result, samples=CLIP_SAMPLES // 2)
    elif defect == "rate":
        result = replace(result, sample_rate=44_100)
    elif defect == "layout":
        result = replace(result, channel_layout="mono", channels=1)
    elif defect == "elsewhere":
        result = replace(result, path=elsewhere)
    elif defect == "nothing written":
        reservation.partial.unlink()
    elif defect == "source swap":
        # the same records, a different file under them, re-encoded while we prepared
        base.paths["aa"].write_bytes(b"a different encode of the same film\n")
    else:  # "aborted": the writer is finished with this reservation already
        store.abort(reservation)

    with pytest.raises(PreparedAudioRefused, match=refusal):
        store.commit(reservation, result)
    assert store.acquire(key) is None, "a refused result answered a later lookup"
    assert charge(store) == (0, 0, 0), "the refused writer kept its budget"
    assert not reservation.partial.exists(), "the refused publication left its partial behind"
    assert elsewhere.read_bytes() == b"someone else's bytes", (
        "the store removed a file it did not create"
    )


def test_only_the_files_this_store_created_are_removed(tmp_path: Path):
    """Eviction, refusal and abort touch this store's paths and nothing else."""
    base = base_lookup(tmp_path)
    a, b, c = store_keys(base, 3)
    store = store_at(tmp_path, max_bytes=2 * ENTRY_BYTES, max_entries=2)
    sentinel = store.root / "keep-me.f32"
    sentinel.write_bytes(b"not the store's")
    stray = store.root / f"prepared-{'0' * 32}.partial.f32"  # our name shape, not ours
    stray.write_bytes(bytes(ENTRY_BYTES))
    assert not store.owns(stray)

    lease_a = prepare(store, a)
    lease_b = prepare(store, b)
    with pytest.raises(PreparedAudioRefused, match="no room in this store"):
        prepare(store, c)  # both entries are pinned, so there is nothing to evict
    assert lease_a.path.is_file() and lease_b.path.is_file()
    assert {path.name for path in store.root.iterdir()} == {
        lease_a.path.name,
        lease_b.path.name,
        sentinel.name,
        stray.name,
    }, "a refusal evicted something or wrote something"

    store.release(lease_b)
    lease_c = prepare(store, c)
    assert not lease_b.path.exists(), "the unleased entry was not evicted"
    assert lease_a.path.is_file() and lease_c.path.is_file()
    assert store.owned_paths() == frozenset({lease_a.path, lease_c.path})

    # a refused publication removes its own partial and leaves every other file alone
    store.release(lease_a)
    failed = store.reserve(b)  # making room retires the now-unleased a
    assert not lease_a.path.exists()
    with pytest.raises(PreparedAudioRefused, match="is not the complete clip"):
        store.commit(failed, write_prepared(failed, samples=CLIP_SAMPLES // 2))
    assert not failed.partial.exists(), "a refused publication kept its own partial"
    assert lease_c.path.is_file()
    assert sentinel.read_bytes() == b"not the store's" and stray.is_file()
    assert store.owned_paths() == frozenset({lease_c.path})


def test_a_second_store_over_the_same_directory_adopts_nothing(tmp_path: Path):
    """A window's store starts empty even where an earlier window wrote."""
    base = base_lookup(tmp_path)
    stored, fresh = store_keys(base, 2)
    first = store_at(tmp_path, max_bytes=4 * ENTRY_BYTES, max_entries=4)
    lease = prepare(first, stored)
    assert charge(first) == (1, ENTRY_BYTES, 0)

    second = PreparedAudioCache(first.root, max_bytes=4 * ENTRY_BYTES, max_entries=4)
    assert charge(second) == (0, 0, 0), "the earlier window's files were adopted"
    assert second.acquire(stored) is None, "an earlier window's entry answered a lookup"
    assert second.keys() == () and second.owned_paths() == frozenset()
    assert not second.owns(lease.path)

    second_lease = prepare(second, fresh)
    assert second_lease.path != lease.path
    assert lease.path.is_file(), "the new store removed a file it did not create"


def test_the_provisional_budgets_are_defaults_and_are_configurable(tmp_path: Path):
    store = PreparedAudioCache(tmp_path / "prepared-store")
    assert (store.max_bytes, store.max_entries) == (
        DEFAULT_PREPARED_BYTES,
        DEFAULT_PREPARED_ENTRIES,
    )
    assert (DEFAULT_PREPARED_BYTES, DEFAULT_PREPARED_ENTRIES) == (16 * 1024**3, 64)
    with pytest.raises(ValueError, match="positive"):
        PreparedAudioCache(tmp_path / "other-store", max_bytes=0)


# ----------------------------------------------------------------- retirement
# TASK_28b-clear: clear and close happen while a reader is mid-read and a writer is
# mid-decode. The interleaving is driven in one thread, in the order written here.


def test_clear_makes_old_keys_miss_while_what_is_in_use_finishes(tmp_path: Path):
    """Nothing is waited for, nothing is taken away, and nothing old gets published."""
    base = base_lookup(tmp_path)
    read, writing, stalled, fresh = store_keys(base, 4)
    store = store_at(tmp_path, max_bytes=6 * ENTRY_BYTES, max_entries=6)
    sentinel = store.root / "keep-me.f32"
    sentinel.write_bytes(b"not the store's")

    lease = prepare(store, read)
    second = store.acquire(read)  # a second reader of that same file
    writer = store.reserve(writing)
    stuck = store.reserve(stalled)
    # both writers are mid-flight: bytes are on disk, nothing has been published
    writer.partial.write_bytes(b"half of a preparation")
    stuck.partial.write_bytes(b"half of another preparation")
    assert charge(store) == (3, 3 * ENTRY_BYTES, 2 * ENTRY_BYTES)

    store.clear()
    store.clear()  # idempotent

    # every key made before the clear misses, and none of them is registered any more
    assert store.keys() == ()
    for key in (read, writing, stalled, fresh):
        assert store.acquire(key) is None, "a cleared key still answered a lookup"
    assert store.leases_of(read) == 0
    # while what somebody is still using is untouched, and still this store's to clean up
    for path in (lease.path, writer.partial, stuck.partial):
        assert path.is_file(), f"clear removed {path} out from under its owner"
        assert store.owns(path), f"clear disowned {path} instead of retiring it"
    assert store.owned_paths() == frozenset({lease.path, writer.partial, stuck.partial})
    # the two unfinished writers keep their bytes and slots; the entry only being read
    # gives its capacity back, which is what lets a cleared store take new work at all
    assert charge(store) == (2, 2 * ENTRY_BYTES, 2 * ENTRY_BYTES)
    assert sentinel.read_bytes() == b"not the store's", "clear swept the directory"

    # a cleared store takes no result from the writer that then finishes
    with pytest.raises(PreparedAudioRefused, match="cleared"):
        store.commit(writer, write_prepared(writer))
    assert store.acquire(writing) is None, "a retired writer's result became a hit"
    assert not writer.partial.exists(), "a finished writer kept its partial"
    assert charge(store) == (1, ENTRY_BYTES, ENTRY_BYTES)
    store.abort(writer)  # idempotent: it gives up nothing a second time
    assert charge(store) == (1, ENTRY_BYTES, ENTRY_BYTES)

    # a writer that gives up returns its room, and only its own partial goes
    store.abort(stuck)
    assert not stuck.partial.exists()
    assert charge(store) == (0, 0, 0)

    # asked for after the clear, the same kind of work is independent: path and charge
    next_up = store.reserve(fresh)
    assert next_up.partial not in {lease.path, writer.partial, stuck.partial}
    assert not next_up.partial.exists(), "the new writer's path was pre-written"
    assert charge(store) == (1, ENTRY_BYTES, ENTRY_BYTES)

    # the old readers finishing remove exactly their own file, and only at the last lease
    store.release(second)
    store.release(second)  # idempotent
    assert lease.path.is_file(), "a release removed a file another reader still held"
    store.release(lease)
    assert not lease.path.exists(), "a cleared entry's file outlived its last lease"
    assert charge(store) == (1, ENTRY_BYTES, ENTRY_BYTES), "an old release moved capacity"
    assert store.owned_paths() == frozenset({next_up.partial})

    # and the cleared store stores new work exactly as it did before
    fresh_lease = store.commit(next_up, write_prepared(next_up))
    assert store.keys() == (fresh,) and fresh_lease.path == next_up.partial
    assert next_up.partial.stat().st_size == ENTRY_BYTES
    assert charge(store) == (1, ENTRY_BYTES, 0)
    assert {path.name for path in store.root.iterdir()} == {
        sentinel.name,
        next_up.partial.name,
    }, "retirement left a file behind or took one it should not have"


def test_close_takes_no_new_work_and_removes_only_what_nothing_holds(tmp_path: Path):
    """Called once the window's owners have joined: its files go, foreign ones stay."""
    base = base_lookup(tmp_path)
    idle_key, held_key, unfinished_key, later_key = store_keys(base, 4)
    store = store_at(tmp_path, max_bytes=6 * ENTRY_BYTES, max_entries=6)
    sentinel = store.root / "keep-me.f32"
    sentinel.write_bytes(b"not the store's")
    stray = store.root / f"prepared-{'0' * 32}.partial.f32"  # our name shape, not ours
    stray.write_bytes(bytes(ENTRY_BYTES))

    idle = prepare(store, idle_key)
    store.release(idle)  # nobody is reading this one, so close may remove it
    held = prepare(store, held_key)  # a reader is still using this one
    writer = store.reserve(unfinished_key)
    writer.partial.write_bytes(b"finished its child, never published")
    assert charge(store) == (3, 3 * ENTRY_BYTES, ENTRY_BYTES)

    store.close()
    store.close()  # idempotent

    assert not idle.path.exists(), "close left an entry nothing was holding"
    assert not writer.partial.exists(), "close left a finished writer's partial behind"
    assert charge(store) == (0, 0, 0), "close left capacity charged for entries it retired"
    assert store.keys() == ()
    assert held.path.is_file(), "close removed a file its reader still held"
    assert store.owns(held.path) and store.owned_paths() == frozenset({held.path})

    # no new work through any door, and the attempts charge and write nothing
    with pytest.raises(PreparedAudioRefused, match="closed"):
        store.reserve(later_key)
    result = PreparedAudio(
        path=writer.partial,
        samples=CLIP_SAMPLES,
        sample_rate=48_000,
        channel_layout="stereo",
        channels=CHANNELS,
    )
    with pytest.raises(PreparedAudioRefused, match="not a live reservation"):
        store.commit(writer, result)
    assert store.acquire(idle_key) is None and store.acquire(held_key) is None
    assert charge(store) == (0, 0, 0)
    store.clear()  # a clear after close changes nothing
    store.abort(writer)
    assert charge(store) == (0, 0, 0)

    # a lease handed out before the close still cleans up after itself, and only itself
    store.release(held)
    assert not held.path.exists(), "a closed store left a retired file for nobody"
    assert store.owned_paths() == frozenset()
    assert {path.name for path in store.root.iterdir()} == {
        sentinel.name,
        stray.name,
    }, "close adopted or swept files it did not issue"
    assert sentinel.read_bytes() == b"not the store's"
    assert stray.read_bytes() == bytes(ENTRY_BYTES)

