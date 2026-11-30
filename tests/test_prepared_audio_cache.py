"""What identifies "the complete processed sound of one clip" (TASK_28b-key).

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
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path

import pytest

from core_helpers import add_clip, make_base
from video_editor.core.commands import SetFadesCommand
from video_editor.core.model import Clip, Project
from video_editor.fs.identity import Identity
from video_editor.render import cache
from video_editor.render.exporter import RenderError
from video_editor.render.plan import build_plan
from video_editor.render.prepared_audio import (
    PreparedAudio,
    PreparedClipKey,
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
