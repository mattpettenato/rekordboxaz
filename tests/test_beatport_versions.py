"""Unit tests for Beatport version parsing + lineage-aware extended selection.

The network call (`lookup_track_versions`) needs Beatport auth, so it isn't
unit-tested; these cover the PURE parsing + lineage logic it delegates to, with
fixture track objects shaped like the Beatport v4 catalog response.
"""

from __future__ import annotations

from rekordboxaz.beatport import (
    VersionInfo,
    extended_versions_for_lineage,
    is_extended_mix_name,
    lineage_remixer,
    parse_track_versions,
)

# Beatport v4 catalog/tracks "results" shape (trimmed to the fields we use).
_RESULTS = [
    {"name": "Lightgrid", "mix_name": "Original Mix", "isrc": "US1", "length_ms": 334_000, "remixers": []},
    {"name": "Lightgrid", "mix_name": "Extended Mix", "isrc": "US2", "length_ms": 634_000, "remixers": []},
    {
        "name": "Lightgrid",
        "mix_name": "Tavi Flux Remix",
        "isrc": "US3",
        "length_ms": 300_000,
        "remixers": [{"name": "Tavi Flux"}],
    },
    {
        "name": "Lightgrid",
        "mix_name": "Tavi Flux Extended Remix",
        "isrc": "US4",
        "length_ms": 540_000,
        "remixers": [{"name": "Tavi Flux"}],
    },
]


def test_is_extended_mix_name():
    assert is_extended_mix_name("Extended Mix")
    assert is_extended_mix_name("Tavi Flux Extended Remix")
    assert not is_extended_mix_name("Original Mix")
    assert not is_extended_mix_name("Radio Edit")


def test_lineage_remixer_extracts_name():
    assert lineage_remixer("Tavi Flux Remix") == "tavi flux"
    assert lineage_remixer("Tavi Flux Extended Remix") == "tavi flux"


def test_lineage_remixer_none_for_original_lineage():
    assert lineage_remixer("Original Mix") is None
    assert lineage_remixer("Extended Mix") is None
    assert lineage_remixer("Radio Edit") is None
    assert lineage_remixer(None) is None


def test_lineage_remixer_folds_accents():
    assert lineage_remixer("Növira Extended Remix") == "novira"


def test_parse_track_versions():
    versions = parse_track_versions(_RESULTS)
    assert len(versions) == 4
    ext = [v for v in versions if v.is_extended]
    assert {v.mix_name for v in ext} == {"Extended Mix", "Tavi Flux Extended Remix"}
    lightgrid_ext = next(v for v in versions if v.mix_name == "Extended Mix")
    assert lightgrid_ext.length_ms == 634_000
    assert lightgrid_ext.isrc == "US2"


def test_parse_length_from_mmss_string():
    versions = parse_track_versions([{"name": "X", "mix_name": "Extended Mix", "length": "6:42", "isrc": "Z"}])
    assert versions[0].length_ms == 402_000  # 6*60+42 = 402s


def test_parse_length_from_hmmss_string():
    # h:mm:ss must NOT drop the hours component
    versions = parse_track_versions([{"name": "X", "mix_name": "Extended Mix", "length": "1:06:42", "isrc": "Z"}])
    assert versions[0].length_ms == (3600 + 6 * 60 + 42) * 1000


def test_lineage_remixer_recognizes_non_remix_versions():
    # Rework/VIP/Bootleg/Dub/<artist> Edit are their OWN lineage, not the original
    assert lineage_remixer("Vale Rune VIP") == "vale rune"
    assert lineage_remixer("Foo Bootleg") == "foo"
    assert lineage_remixer("Bar Rework") == "bar"
    assert lineage_remixer("Zerune Dub") == "zerune"
    assert lineage_remixer("Mixora Edit") == "mixora"


def test_lineage_remixer_keeps_original_short_forms_none():
    for tag in ("Radio Edit", '7" Edit', "Short Edit", "Original Mix", "Extended Mix", "Album Version"):
        assert lineage_remixer(tag) is None, tag


def test_lineage_remixer_connectors_and_no_trigger_are_none():
    # pure connector forms (Re-Edit/The Edit) -> original; "Vocal Mix" has no
    # version trigger at all -> None
    for tag in ("Re-Edit", "The Edit", "Vocal Mix"):
        assert lineage_remixer(tag) is None, tag


def test_lineage_remixer_re_edit_matches_same_artist_extended():
    # "Foo Re-Edit" and "Foo Extended Edit" must resolve to the SAME lineage ("foo")
    assert lineage_remixer("Foo Re-Edit") == lineage_remixer("Foo Extended Edit") == "foo"


def test_distinct_marker_only_name_stays_own_lineage():
    # a version named ONLY of a distinct marker keeps that marker (own lineage)
    assert lineage_remixer("Extended VIP") == "vip"
    assert lineage_remixer("Dub Mix") == "dub"
    assert lineage_remixer("Extended Dub") == "dub"
    # but a bare re-edit / club / original stays original-lineage
    assert lineage_remixer("Re-Edit") is None
    assert lineage_remixer("Extended Mix") is None


def test_multi_marker_name_is_composite_lineage():
    # a compound 'Dub VIP' must be its own composite lineage (order-independent),
    # NOT collapse to a single marker that would cross-match a plain 'Extended VIP'
    assert lineage_remixer("Dub VIP") == lineage_remixer("VIP Dub") == "dub vip"
    versions = parse_track_versions(
        [{"name": "T", "mix_name": "Extended VIP", "isrc": "A", "length_ms": 600_000, "remixers": []}]
    )
    assert extended_versions_for_lineage(versions, "Dub VIP") == []  # no cross to single-VIP


def test_vip_extended_never_crosses_to_original():
    # the round-4 exploit: a plain ORIGINAL's radio edit must NOT auto-match a
    # distinct VIP extended (self-remix VIP has an empty remixers array)
    versions = parse_track_versions(
        [
            {"name": "T", "mix_name": "Original Mix", "isrc": "A", "length_ms": 330_000, "remixers": []},
            {"name": "T", "mix_name": "Extended VIP", "isrc": "B", "length_ms": 600_000, "remixers": []},
        ]
    )
    assert extended_versions_for_lineage(versions, "Radio Edit") == []  # original target -> no VIP cross


def test_style_word_remix_stays_own_lineage_not_original():
    # round-3 safety: a remixer whose NAME is a style word must NOT collapse to the
    # original lineage (that would cross-swap a genuine remix with the original).
    assert lineage_remixer("Acid Remix") == "acid"
    assert lineage_remixer("Deep Remix") == "deep"
    # and it must never match the original Extended Mix
    versions = parse_track_versions(
        [{"name": "T", "mix_name": "Extended Mix", "isrc": "A", "length_ms": 600_000, "remixers": []}]
    )
    assert extended_versions_for_lineage(versions, "Acid Remix") == []


def test_non_remix_version_never_crosses_to_original_extended():
    versions = parse_track_versions(
        [
            {"name": "T", "mix_name": "Extended Mix", "isrc": "A", "length_ms": 600_000, "remixers": []},
            {
                "name": "T",
                "mix_name": "Vale Rune Extended Remix",
                "isrc": "B",
                "length_ms": 540_000,
                "remixers": [{"name": "Vale Rune"}],
            },
        ]
    )
    # a radio edit OF a VIP/rework with no matching extended must NOT grab the original
    assert extended_versions_for_lineage(versions, "Luma del Norte VIP") == []


def test_extended_for_original_lineage_picks_extended_mix():
    versions = parse_track_versions(_RESULTS)
    # radio edit of the ORIGINAL -> must map to "Extended Mix", never the remix
    picks = extended_versions_for_lineage(versions, "Radio Edit")
    assert len(picks) == 1
    assert picks[0].mix_name == "Extended Mix"


def test_extended_for_remix_lineage_stays_in_lineage():
    versions = parse_track_versions(_RESULTS)
    # a radio edit OF the Tavi Flux remix -> must map to the Tavi Flux Extended Remix
    picks = extended_versions_for_lineage(versions, "Tavi Flux Remix")
    assert len(picks) == 1
    assert picks[0].mix_name == "Tavi Flux Extended Remix"


def test_never_cross_lineage():
    versions = parse_track_versions(_RESULTS)
    # an unrelated remixer's radio edit -> no in-lineage extended -> empty (never
    # falls back to the Original Extended Mix)
    picks = extended_versions_for_lineage(versions, "Someone Else Remix")
    assert picks == []


def test_versioninfo_is_dataclass():
    v = parse_track_versions(_RESULTS)[0]
    assert isinstance(v, VersionInfo)


# ── broadened selection (include_non_extended) ───────────────────────────────


def test_is_swap_target_name():
    from rekordboxaz.beatport import is_swap_target_name

    assert is_swap_target_name("Original Mix")
    assert is_swap_target_name("Main Mix")
    assert is_swap_target_name("Tavi Flux Remix")
    assert not is_swap_target_name("Radio Edit")
    assert not is_swap_target_name("Short Edit")
    assert not is_swap_target_name("Instrumental")
    assert not is_swap_target_name("Mega Mix")
    assert not is_swap_target_name(None)


def test_broadened_accepts_original_mix_for_original_lineage():
    # the common case: full version is "Original Mix", not literally "Extended"
    versions = parse_track_versions(
        [
            {"name": "T", "mix_name": "Original Mix", "isrc": "A", "length_ms": 369_000, "remixers": []},
            {"name": "T", "mix_name": "Radio Edit", "isrc": "B", "length_ms": 156_000, "remixers": []},
        ]
    )
    picks = extended_versions_for_lineage(versions, "Radio Edit", include_non_extended=True)
    assert [v.mix_name for v in picks] == ["Original Mix"]  # radio excluded, original kept
    # strict default still finds nothing (no literal "Extended")
    assert extended_versions_for_lineage(versions, "Radio Edit") == []


def test_broadened_stays_in_remix_lineage():
    versions = parse_track_versions(
        [
            {"name": "T", "mix_name": "Velto Remix", "isrc": "A", "length_ms": 295_000, "remixers": []},
            {"name": "T", "mix_name": "Velto Remix Radio Edit", "isrc": "B", "length_ms": 210_000, "remixers": []},
            {"name": "T", "mix_name": "Original Mix", "isrc": "C", "length_ms": 300_000, "remixers": []},
        ]
    )
    # radio edit OF the Velto remix -> only the Velto Remix (never the Original)
    picks = extended_versions_for_lineage(versions, "Velto Remix Radio Edit", include_non_extended=True)
    assert [v.mix_name for v in picks] == ["Velto Remix"]


def test_broadened_dedupes_identical_versions():
    # Beatport returns duplicate rows; dedupe so ambiguity isn't inflated
    versions = parse_track_versions(
        [
            {"name": "T", "mix_name": "Original Mix", "isrc": "A", "length_ms": 369_000, "remixers": []},
            {"name": "T", "mix_name": "Original Mix", "isrc": "A", "length_ms": 369_000, "remixers": []},
        ]
    )
    picks = extended_versions_for_lineage(versions, "Radio Edit", include_non_extended=True)
    assert len(picks) == 1
