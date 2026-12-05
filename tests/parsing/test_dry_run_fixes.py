"""Fixes from the renamer's read-only dry run over the owner's library (integrator, 2026-10-10): six name shapes the
scheme got wrong. Synthetic names only (the shapes, not the titles)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from mangalist.naming import (
    chapter_file_name,
    restates_number,
    sanitize_group,
    sanitize_qualifier,
    target_name,
    volume_file_name,
)
from mangalist.parsing import Kind, Layer, ParseContext, parse_fmd2, parse_name

D = Decimal


def _t(name, series="Some Series", **kw):
    return target_name(parse_name(name, kw.pop("ctx", None)), ext=".cbz", series_title=series, **kw)


def _u(r):
    return None if r is None else str(r)


# --- 1. "<Series> 001 Vol 01 <chapter title>" is chapter 1 of volume 1 -------------------------------------------

@pytest.mark.parametrize("name, vol, ch, title, group", [
    ("Some Series 001 Vol 01 A Chapter Title.cbz", "1", "1", "A Chapter Title", None),
    ("Some Series 002 Vol 01 Another Title.cbz", "1", "2", "Another Title", None),
    ("Some Series 001 Vol 01.cbz", "1", "1", None, None),
    ("Some Series - 001 Vol. 01 - A Title [G].cbz", "1", "1", "A Title", "G"),
    ("Some Series 012.5 Vol 02.cbz", "2", "12.5", None, None),
    ("Some Series 001 v01 (2020) (Digital) (G).cbz", "1", "1", None, "G"),
    ("Some Series 2 001 Volume 3 Title.cbz", "3", "1", "Title", None),
    # owner, 2026-10-11: chapter 100 onwards is not zero-padded ("<Series> 100 Vol 11 <title>" read as volume 11)
    ("Some Series 100 Vol 11 Memories of the Sea.cbz", "11", "100", "Memories of the Sea", None),
    ("Some Series 112 Vol 11 The Rising Festival.cbz", "11", "112", "The Rising Festival", None),
    ("Some Series 102 Vol 11.cbz", "11", "102", None, None),
    ("Some Series 1045 Vol 103 A Title.cbz", "103", "1045", "A Title", None),
])
def test_a_chapter_number_before_its_volume(name, vol, ch, title, group):
    r = parse_name(name)
    assert (r.kind, _u(r.volume), _u(r.chapter), r.title, r.group) == (Kind.CHAPTER, vol, ch, title, group)
    assert r.series.startswith("Some Series") and not r.guessed


@pytest.mark.parametrize("name, vol", [
    ("Some Series 2 Vol 3 Subtitle.cbz", "3"),                       # a plain number belongs to the title
    ("Some Series 2049 v01 (2020) (Digital) (G).cbz", "1"),
    ("Some Series 2049 Vol 1 Subtitle.cbz", "1"),                    # year-like four digits stay in the title
    ("Some Series 1999 v02 (2021) (Digital) (G).cbz", "2"),
    ("Some Series 42 Vol 3 Subtitle.cbz", "3"),                      # two digits, not zero-padded: the title
    ("Some Series v01 (2020) (Digital) (G).cbz", "1"),
])
def test_plain_numbers_before_a_volume_stay_in_the_title(name, vol):
    r = parse_name(name)
    assert (r.kind, str(r.volume), r.chapter) == (Kind.VOLUME, vol, None)


def test_a_series_of_numbered_chapters_no_longer_collides():
    names = [f"Some Series {n:03d} Vol 01 Title {n}.cbz" for n in (*range(1, 6), *range(97, 115))]
    targets = [_t(n) for n in names]
    assert targets[0] == "Ch. 0001.00 Vol. 001 (Title 1).cbz"
    assert len(set(targets)) == len(names)


# --- 2. a season / part of the series stays in the volume name ---------------------------------------------------

@pytest.mark.parametrize("name, qualifier, vol", [
    ("Some Series Season 1 v01.cbz", "Season 1", "1"),
    ("Some Series Season 2 v01 (2020) (Digital) (G).cbz", "Season 2", "1"),
    ("Some Series season 02 v03.cbz", "Season 2", "3"),
    ("Some Series Part 2 v03.cbz", "Part 2", "3"),
    ("Some Series - Part 5 - A Subtitle v05 (2022) (Digital) (G).cbz", "Part 5", "5"),
    ("Season 2 - Vol. 001 [G].cbz", "Season 2", "1"),                              # the scheme's own form
    ("Some Series Season 2 - Vol. 001 [G].cbz", "Season 2", "1"),                  # ... until 2026-10-16
    ("Some Series v01 (2020) (Digital) (G).cbz", None, "1"),
    ("Some Partition v01.cbz", None, "1"),
    ("Some Series - Part 5 Is Long v01.cbz", None, "1"),                            # not at the end of the title
])
def test_the_qualifier_is_read(name, qualifier, vol):
    r = parse_name(name)
    assert (r.kind, r.qualifier, str(r.volume)) == (Kind.VOLUME, qualifier, vol)


def test_two_seasons_no_longer_collide():
    one, two = _t("Some Series Season 1 v01.cbz"), _t("Some Series Season 2 v01 (2020) (Digital) (G).cbz")
    assert (one, two) == ("Season 1 - Vol. 001.cbz", "Season 2 - Vol. 001 [G].cbz")
    assert _t("Other Title - Part 5 - A Subtitle v05 (2022) (Digital) (G).cbz") == "Part 5 - Vol. 005 [G].cbz"


def test_a_title_that_already_says_it_is_not_repeated():
    """The series folder's title already says the season: the volume name leaves it out (the folder carries it)."""
    assert _t("Some Series Season 2 v01.cbz", series="Some Series Season 2") == "Vol. 001.cbz"
    assert _t("Some Series Season 2 v01.cbz", series="Some Series: Season 02") == "Vol. 001.cbz"
    assert _t("Some Series Season 2 v01.cbz", series="Some Series Season 3") == "Season 2 - Vol. 001.cbz"


@pytest.mark.parametrize("series, qualifier", [
    ("Some Series", "Season 2"), ("Some Series", "Part 5"), ("Some Series", "Season 10.5"), ("Some Series", None),
    ("Some Series - Part 5 - Sub", "Season 1"), ("A [B]", "Part 1"),
])
def test_qualifier_round_trip(series, qualifier):
    name = volume_file_name(3, volume_end=4, group="G", qualifier=qualifier, series_title=series)
    r = parse_name(name)
    assert (r.layer, r.kind, r.series, r.qualifier, str(r.volume), r.group) == \
        (Layer.SCHEME, Kind.VOLUME, None, qualifier, "3-4", "G")
    assert target_name(r, ext=".cbz", series_title=series) == name                  # renaming again changes nothing


def test_a_title_ending_in_a_season_reads_back_the_same_name():
    # The old names: by construction the parse-back takes a trailing "Season N" as the qualifier. Renamed to the new
    # format the folder's title says the season, so it is left out - and that name is stable.
    r = parse_name("Some Series Season 2 - Vol. 001.cbz")
    assert (r.series, r.qualifier) == ("Some Series", "Season 2")
    assert target_name(r, ext=".cbz", series_title="Some Series Season 2") == "Vol. 001.cbz"
    assert target_name(r, ext=".cbz", series_title="Some Series") == "Season 2 - Vol. 001.cbz"
    again = parse_name("Season 2 - Vol. 001.cbz")
    assert target_name(again, ext=".cbz", series_title="Some Series") == "Season 2 - Vol. 001.cbz"


@pytest.mark.parametrize("text, expected", [
    ("Season 2", "Season 2"), ("season 02", "Season 2"), ("PART  5", "Part 5"), ("Season 1.50", "Season 1.5"),
    (None, None), ("  ", None),
])
def test_sanitize_qualifier(text, expected):
    assert sanitize_qualifier(text) == expected


@pytest.mark.parametrize("bad", ["Book 2", "Season", "2nd Season", "Season 2 extra", "Part two"])
def test_a_bad_qualifier_raises(bad):
    with pytest.raises(ValueError):
        volume_file_name(1, qualifier=bad)


def test_chapters_keep_qualifier_unless_folder_already_states_it():
    assert _t("Some Series Season 2 - Episode 3.cbz") == "Season 2 - Ch. 0003.00.cbz"
    assert _t("Some Series Season 2 - Ch. 001.cbz") == "Season 2 - Ch. 0001.00.cbz"
    assert _t("Some Series - Part 2 - Ch. 001.cbz") == "Part 2 - Ch. 0001.00.cbz"
    assert _t("Some Series Part 2 Ch 5 (Grp).cbz") == "Part 2 - Ch. 0005.00 [Grp].cbz"
    assert _t("Some Series Season 2 - 0001 [Ch. 1 - Start [Grp]].cbz") == "Season 2 - Ch. 0001.00 (Start) [Grp].cbz"
    # Folder title already says Season 2: left out (same rule as volumes).
    assert _t("Some Series Season 2 - Episode 3.cbz", series="Some Series Season 2") == "Ch. 0003.00.cbz"
    # Round-trips through Layer.SCHEME without changing again.
    r = parse_name("Season 2 - Ch. 0003.00.cbz")
    assert (r.layer, r.kind, r.qualifier, str(r.chapter)) == (Layer.SCHEME, Kind.CHAPTER, "Season 2", "3")
    assert target_name(r, ext=".cbz", series_title="Some Series") == "Season 2 - Ch. 0003.00.cbz"


# --- 3. a name cut off after a chapter word is left alone --------------------------------------------------------

@pytest.mark.parametrize("name, vol", [
    ("0001 [Vol. 0001 Ch.cbz", "1"),
    ("0002 [Vol. 0001 Chapter.cbz", "1"),
    ("0003 [Vol. 2 Ch].cbz", "2"),
    ("Some Series Vol. 3 Ch.cbz", "3"),
    ("Some Series v04 Chap.cbz", "4"),
])
def test_cut_off_names(name, vol):
    r = parse_name(name)
    assert (r.kind, str(r.volume), r.chapter, r.ambiguous) == (Kind.CHAPTER, vol, None, True)
    assert _t(name) is None


@pytest.mark.parametrize("name", ["0001 [Vol. 1 Ch. 1].cbz", "Some Rich v01.cbz", "Some Series v01 Chapters.cbz"])
def test_complete_names_are_not_cut_off(name):
    assert not parse_name(name).ambiguous


# --- 4. placeholder groups are no group --------------------------------------------------------------------------

@pytest.mark.parametrize("placeholder", ["no group", "No Group", "NO GROUP", "no  group", "Unknown", "none", "N/A",
                                         "n/a", "null", "-", "?", "unofficial", "Unofficial"])
def test_placeholder_groups(placeholder):
    assert sanitize_group(placeholder) is None
    r = parse_name(f"0003 [Ch. 3 - A Title [{placeholder}]].cbz")
    assert (str(r.chapter), r.title, r.group) == ("3", "A Title", None)
    assert _t(f"0003 [Ch. 3 - A Title [{placeholder}]].cbz") == "Ch. 0003.00 (A Title).cbz"
    assert chapter_file_name("3", group=placeholder) == "Ch. 0003.00.cbz"


def test_placeholders_in_other_layers():
    assert parse_name("Some Series v01 (2019) (Digital) (Unknown).cbz").group is None
    assert parse_name("Ch. 0003.00 [no group].cbz").group is None
    assert _t("Ch. 0003.00 [no group].cbz") == "Ch. 0003.00.cbz"


@pytest.mark.parametrize("group", ["No Group Scans", "Nobody", "Unknown Scans", "The None Team", "NA Team", "official",
                                   "Unofficial Scans"])
def test_real_groups_with_those_words_stay(group):
    assert sanitize_group(group) == group
    assert parse_name(f"0003 [Ch. 3 [{group}]].cbz").group == group


# --- 5. a title that only restates the number is left out ---------------------------------------------------------

@pytest.mark.parametrize("name, expected", [
    ("0144 [Ch. 0144 - Chapter 144].cbz", "Ch. 0144.00.cbz"),
    ("0144 [Ch. 144 - Ch. 0144].cbz", "Ch. 0144.00.cbz"),
    ("0144 [Ch. 144 - Episode 144 [G]].cbz", "Ch. 0144.00 [G].cbz"),
    ("0144 [Ch. 144 - Ep. 144].cbz", "Ch. 0144.00.cbz"),
    ("0144 [Ch. 144 - #144].cbz", "Ch. 0144.00.cbz"),
    ("0144 [Ch. 144 - No. 144].cbz", "Ch. 0144.00.cbz"),
    ("0144 [Ch. 144.5 - Chapter 144.50].cbz", "Ch. 0144.50.cbz"),
    ("0144 [Ch. 10-12 - Chapter 10-12].cbz", "Ch. 0010.00-0012.00.cbz"),
    ("0145 [Ch. 145 - Chapter 144].cbz", "Ch. 0145.00 (Chapter 144).cbz"),           # another number: kept
    ("0144 [Ch. 144 - Chapter 144 - The End].cbz", "Ch. 0144.00 (Chapter 144 - The End).cbz"),
    ("0144 [Ch. 144 - Chapter 144.5].cbz", "Ch. 0144.00 (Chapter 144.5).cbz"),
])
def test_restated_titles(name, expected):
    assert _t(name) == expected


@pytest.mark.parametrize("title, chapter, end, restates", [
    ("Chapter 144", "144", None, True), ("chapter 0144", "144", None, True), ("CH.144", "144", None, True),
    ("144", "144", None, True), ("Chapter 144.0", "144", None, True), ("Chapter 12", "144", None, False),
    ("Chapter 10", "10", "12", False), ("Chapter 10-12", "10", "12", True), ("Chapter 144 Part 2", "144", None, False),
    ("", "1", None, False), (None, "1", None, False),
])
def test_restates_number(title, chapter, end, restates):
    assert restates_number(title, D(chapter), D(end) if end else None) is restates


# --- 6. any single-word label opens an FMD2 bracket ---------------------------------------------------------------

@pytest.mark.parametrize("name, ch, title", [
    ("Some Series - 0001 [No. 0001].cbz", "1", None),
    ("0001 [Hug 0001].cbz", "1", None),
    ("0002 [Hug 2].cbz", "2", None),
    ("0003 [Hug 3 - A Title].cbz", "3", "A Title"),
    ("0004 [Dish 0004 Soup Night].cbz", "4", "Soup Night"),
    ("0005 [Lap.5: A Title].cbz", "5", "A Title"),
    ("0006 [Vol. 2 Hug 0006].cbz", "6", None),
    ("0001 [Contact. 0001 - Hello].cbz", "1", "Hello"),
])
def test_any_word_label(name, ch, title):
    r = parse_fmd2(name)
    assert (r.kind, str(r.chapter), r.title) == (Kind.CHAPTER, ch, title)
    assert _t(name).startswith(f"Ch. {int(D(ch)):04d}.00")


@pytest.mark.parametrize("name, title", [
    ("0002 [Season 2].cbz", "Season 2"),
    ("0003 [Part 3].cbz", "Part 3"),
    ("0004 [Extra 4].cbz", "Extra 4"),
    ("0005 [Tome 5].cbz", "Tome 5"),
    ("0006 [Book 6 - A Title].cbz", "Book 6 - A Title"),
    ("0007 [Arc 7].cbz", "Arc 7"),
    ("0008 [Love 2 Hate].cbz", "Love 2 Hate"),                # an unknown word + a plain number + more title
    ("0001 [3 Days Later].cbz", "3 Days Later"),
])
def test_words_that_are_not_chapter_labels(name, title):
    r = parse_fmd2(name)
    assert r.chapter is None and r.title == title
    assert _t(name) is None


def test_a_volume_word_still_reads_as_the_volume():
    r = parse_fmd2("0001 [Vol. 3].cbz")
    assert (r.kind, str(r.volume), r.chapter) == (Kind.VOLUME, "3", None)


# --- 3.1 and 3.10 ----------------------------------------------------------------------------------------------

def test_three_point_one_and_three_point_ten_share_a_name():
    # The owner's two-decimal rule writes both as "Ch. 0003.10" (the same number); two such files in one folder are
    # a collision the renamer refuses - it keeps both names as they are.
    assert chapter_file_name("3.1") == chapter_file_name("3.10") == "Ch. 0003.10.cbz"
    assert _t("0003 [Ch. 3.1].cbz") == _t("0004 [Ch. 3.10].cbz")


def test_the_series_answer_still_decides_a_guess_with_a_qualifier():
    r = parse_name("Some Series Season 2 07.cbz", ParseContext(kind_hint="volumes"))
    assert (r.kind, str(r.volume), r.qualifier) == (Kind.VOLUME, "7", "Season 2")
    assert target_name(r, ext=".cbz", series_title="Some Series") == "Season 2 - Vol. 007.cbz"


# --- owner, 2026-10-11: a site's watermark after a bare number ("<Series> 001 Read Online.cbz") ---------------------

@pytest.mark.parametrize("name", ["Some Series - Some Series 001 Read Online.cbz", "Some Series 001 read online.cbz",
                                  "Some Series 001 Read Manga Online Free.cbz", "Some Series 001 - Online Free.cbz"])
def test_a_watermark_after_a_bare_number_is_left_out(name):
    r = parse_name(name, ParseContext(series_title="Some Series"))
    assert str(r.number) == "1" and r.name == name and r.title is None
    answered = parse_name(name, ParseContext(series_title="Some Series", kind_hint="chapters"))
    assert answered.kind == Kind.CHAPTER and str(answered.chapter) == "1"


def test_a_watermark_after_a_chapter_label_reads_as_before():
    r = parse_name("Some Series - Some Series Ch.005 Read Online.cbz", ParseContext(series_title="Some Series"))
    assert (r.kind, str(r.chapter), r.title) == (Kind.CHAPTER, "5", None)


# --- owner, 2026-10-11: "Ch.014.005" is chapter 14.5 ("It is .5") -----------------------------------------------------

@pytest.mark.parametrize("name, ch", [
    ("Some Series - Some Series Ch.014.005 Read Online.cbz", "14.5"),
    ("Some Series - Some Series Ch.021.005 Read Online.cbz", "21.5"),
    ("Some Series Ch.021.010.cbz", "21.1"),
    ("Some Series Ch.014.5.cbz", "14.5"),            # unpadded: as before
    ("Some Series Ch.014.25.cbz", "14.25"),
    ("Some Series Ch.014.125.cbz", "14.125"),        # three digits not starting with 0: as written
])
def test_a_padded_sub_number_after_the_point(name, ch):
    r = parse_name(name, ParseContext(series_title="Some Series"))
    assert str(r.chapter) == ch

# --- owner, 2026-10-11: a chapter title ending in a number ("..., Part 2") ---------------------------------------

@pytest.mark.parametrize("name, ch, title", [
    ("Some Series 014.5  Baseball, That Is, A Game of Life and Death, Part 2.cbz", "14.5",
     "Baseball, That Is, A Game of Life and Death, Part 2"),
    ("Some Series 038.1  The New President, That Is, Chaos Part 1.cbz", "38.1", "The New President, That Is, Chaos Part 1"),
    ("Some Series 050.5  Doubles Marathon, Part 1.cbz", "50.5", "Doubles Marathon, Part 1"),
    ("Some Series 064  After The Truth.cbz", "64", "After The Truth"),
])
def test_a_chapter_title_ending_in_a_number_keeps_the_chapter_number(name, ch, title):
    r = parse_name(name, ParseContext(series_title="Some Series"))
    assert (str(r.number or r.chapter), r.title) == (ch, title)
    # the owner answered "Chapters" for such series: then the renamer names them
    assert _t(name, ctx=ParseContext(series_title="Some Series", kind_hint="chapters")).startswith(
        f"Ch. {float(ch):07.2f} (")


def test_series_titles_ending_in_a_number_stay_titles():
    assert parse_name("Some Series 2 - The Return.cbz").title is None
    r = parse_name("Some Series 07.cbz", ParseContext(series_title="Some Series"))
    assert str(r.number or r.chapter) == "7"


# --- owner, 2026-10-11: "<Series> 002 <title>" (one space) right after the series' own title ---------------------

@pytest.mark.parametrize("name, n, title", [
    ("Some Series 002 Searching for Sunrise.cbz", "2", "Searching for Sunrise"),
    ("Some Series 001.1 Hero and Villain.cbz", "1.1", "Hero and Villain"),
    ("Some Series 016.5 Alternative.cbz", "16.5", "Alternative"),
])
def test_a_padded_number_and_title_after_the_series_title(name, n, title):
    r = parse_name(name, ParseContext(series_title="Some Series"))
    assert (str(r.number), r.title) == (n, title)
    answered = parse_name(name, ParseContext(series_title="Some Series", kind_hint="chapters"))
    assert answered.kind == Kind.CHAPTER and str(answered.chapter) == n


def test_a_short_number_and_title_after_the_series_title_is_not_guessed():
    r = parse_name("Some Series 2 Something Else.cbz", ParseContext(series_title="Some Series"))
    assert r.number is None
