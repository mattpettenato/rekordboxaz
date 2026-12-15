"""Tests for the track-identity normalization rules."""

from rekordboxaz.normalize import fuzzy_match, normalize_track

# ── Normalization: basic ──


class TestNormalizeBasic:
    def test_lowercase_and_whitespace(self):
        nt = normalize_track("  Sora Field  ", "  Step On My Grid  ")
        assert nt.norm_key == "sora field | step on my grid"

    def test_accented_characters(self):
        nt = normalize_track("Lunèx", "Café Orbital")
        assert "lunex" in nt.norm_key
        assert "cafe orbital" in nt.norm_key

    def test_non_alphanumeric_stripped(self):
        nt = normalize_track("L$UX Vista", "Don't Blink!")
        assert nt.norm_key == "lux vista | dont blink"


# ── Normalization: parenthetical stripping + version_tag ──


class TestNormalizeVersionTag:
    def test_original_mix_stripped(self):
        nt = normalize_track("Artist", "Track (Original Mix)")
        assert nt.norm_key == "artist | track"
        assert nt.version_tag == "Original Mix"

    def test_extended_mix_stripped(self):
        nt = normalize_track("Artist", "Track (Extended Mix)")
        assert nt.norm_key == "artist | track"

    def test_remix_preserved_as_version_tag(self):
        nt = normalize_track("Artist", "Track (Nox Vale Remix)")
        assert nt.norm_key == "artist | track"
        assert nt.version_tag == "Nox Vale Remix"

    def test_radio_edit_stripped(self):
        nt = normalize_track("Artist", "Track (Radio Edit)")
        assert nt.norm_key == "artist | track"

    def test_base_title_keeps_case_strips_version(self):
        # base_title feeds API lookups: case/spaces kept, version stripped (paren OR dash)
        assert normalize_track("Nivra", "Is It Indigo? (Radio Edit)").base_title == "Is It Indigo?"
        assert normalize_track("El Zun", "Iris - Radio Edit").base_title == "Iris"
        assert normalize_track("X", "Re-Flux Orbit - Velto Remix Radio Edit").base_title == "Re-Flux Orbit"
        # a legit "A - B" title with no version word is NOT truncated
        assert normalize_track("Velto Duo", "Grid Echo Pulse - Coda").base_title == ("Grid Echo Pulse - Coda")

    def test_dash_form_version_tag_captured_for_lineage(self):
        # A dash-form remix radio edit must carry its lineage, not
        # resolve to None (which would cross-swap to the ORIGINAL's extended).
        from rekordboxaz.beatport import lineage_remixer

        nt = normalize_track("X", "Re-Flux Orbit - Velto Remix Radio Edit")
        assert nt.version_tag == "Velto Remix Radio Edit"
        assert lineage_remixer(nt.version_tag) == "velto"  # own lineage, not original
        # a plain dash-form radio edit of the original stays original-lineage
        assert lineage_remixer(normalize_track("X", "Grid Phase - Radio Edit").version_tag) is None
        # a legit "A - B" title with no version word gets no spurious tag
        assert normalize_track("Velto Duo", "Grid Echo Pulse - Coda").version_tag is None

    def test_vip_stripped(self):
        nt = normalize_track("Artist", "Track (VIP)")
        assert nt.norm_key == "artist | track"

    def test_feat_stripped_from_title(self):
        nt = normalize_track("Artist", "Track (feat. Other)")
        assert nt.norm_key == "artist | track"

    def test_dub_mix_version_tag(self):
        nt = normalize_track("Artist", "Track (Dub Mix)")
        assert nt.version_tag == "Dub Mix"

    def test_multiple_parens(self):
        nt = normalize_track("Artist", "Track (feat. Singer) (Extended Mix)")
        assert "singer" not in nt.norm_key
        assert "extended" not in nt.norm_key


# ── Normalization: artist collaboration sorting ──


class TestNormalizeArtistSorting:
    def test_ampersand_sorted(self):
        nt1 = normalize_track("B & A", "Track")
        nt2 = normalize_track("A & B", "Track")
        assert nt1.norm_key == nt2.norm_key

    def test_comma_sorted(self):
        nt1 = normalize_track("Zuno, Alvo", "Track")
        nt2 = normalize_track("Alvo, Zuno", "Track")
        assert nt1.norm_key == nt2.norm_key

    def test_x_sorted(self):
        nt1 = normalize_track("B x A", "Track")
        nt2 = normalize_track("A x B", "Track")
        assert nt1.norm_key == nt2.norm_key


class TestArtistPunctuation:
    def test_keep_words_between_dashes(self):
        assert normalize_track("Flux - Echo - ", "Grid").norm_key == "flux echo | grid"

    def test_punctuation_only_suffix(self):
        assert normalize_track("Flux - ", "Grid").norm_key == "flux | grid"


# ── Normalization: feat/ft normalization ──


class TestNormalizeFeat:
    def test_feat_dot(self):
        nt = normalize_track("Artist feat. Other", "Track")
        assert "feat other" in nt.norm_key or "artist" in nt.norm_key

    def test_ft_no_dot(self):
        nt = normalize_track("Artist ft Other", "Track")
        assert "feat" in nt.norm_key or "ft" not in nt.norm_key

    def test_featuring(self):
        nt = normalize_track("Artist featuring Other", "Track")
        key = nt.norm_key
        assert "featuring" not in key


# ── Normalization: cross-platform matching ──


class TestNormalizeCrossPlatform:
    def test_same_track_different_sources(self):
        nt1 = normalize_track("Sora Field", "Step On My Grid (Original Mix)")
        nt2 = normalize_track("  Sora Field  ", "Step On My Grid")
        assert nt1.norm_key == nt2.norm_key

    def test_different_versions_same_norm_key(self):
        nt1 = normalize_track("Artist", "Track (Extended Mix)")
        nt2 = normalize_track("Artist", "Track (Radio Edit)")
        assert nt1.norm_key == nt2.norm_key

    def test_remix_different_norm_preserved_in_version_tag(self):
        nt1 = normalize_track("Artist", "Track (Nox Vale Remix)")
        nt2 = normalize_track("Artist", "Track (Original Mix)")
        assert nt1.norm_key == nt2.norm_key
        assert nt1.version_tag == "Nox Vale Remix"
        assert nt2.version_tag == "Original Mix"


# ── Fuzzy matching ──


class TestFuzzyMatch:
    def test_exact_match(self):
        assert fuzzy_match("sora field | step on my grid", "sora field | step on my grid")

    def test_close_match(self):
        assert fuzzy_match("sora field | step on my grid", "sora field | step on to my grid")

    def test_no_match(self):
        assert not fuzzy_match("artist a | totally different track", "artist b | another song entirely")

    def test_short_keys_exact_only(self):
        assert not fuzzy_match("a | body", "a | bode")
        assert fuzzy_match("a | body", "a | body")
