"""Exclusion patterns and the live preview of what they hide."""

from __future__ import annotations

import pytest

from mangalist.store.exclusions import (
    ExclusionSet,
    InvalidPattern,
    escape_pattern,
    folder_pattern,
    list_tree,
    normalize_pattern,
    preview,
)

from .conftest import make_archive


@pytest.mark.parametrize("pattern, rel, is_dir, expected", [
    ("@Oneshots", "@Oneshots", True, True),
    ("@Oneshots", "Series/@Oneshots", True, True),         # no slash: any depth
    ("@Oneshots", "@Oneshots Extra", True, False),
    ("@Oneshots/**", "@Oneshots", True, True),             # the folder itself, so it is pruned
    ("@Oneshots/**", "@Oneshots/A one-shot.cbz", False, True),
    ("@Oneshots/**", "Series/@Oneshots/x.cbz", False, False),  # anchored at the root
    ("*.txt", "Series/notes.txt", False, True),
    ("*.txt", "Series/notes.TXT", False, True),            # case-insensitive
    ("*.txt", "Series/x.cbz", False, False),
    ("Scans/", "Series/Scans", True, True),                # trailing slash: folders only
    ("Scans/", "Series/Scans", False, False),
    ("Series A/Extras", "Series A/Extras", True, True),
    ("Series A/Extras", "Series B/Extras", True, False),
    ("**/Raw/*.zip", "Series/Raw/a.zip", False, True),
    ("**/Raw/*.zip", "Raw/a.zip", False, True),
    ("**/Raw/*.zip", "Series/Raw/sub/a.zip", False, False),
    ("Vol ??.cbz", "S/Vol 01.cbz", False, True),
    ("[!A]*", "Bxx", True, True),
    ("[!A]*", "Axx", True, False),
])
def test_pattern_rules(pattern, rel, is_dir, expected):
    assert ExclusionSet([pattern]).excludes(rel, is_dir) is expected


def test_root_itself_is_never_excluded():
    assert not ExclusionSet(["**"]).excludes("", True)
    assert ExclusionSet(["**"]).excludes("anything", True)


@pytest.mark.parametrize("bad", ["", "   ", "/", "a//b", "../x", "a/./b", "[abc"])
def test_invalid_patterns(bad):
    with pytest.raises(InvalidPattern):
        normalize_pattern(bad)
    ex = ExclusionSet([bad, "*.txt"])
    assert ex.patterns == ["*.txt"] and [p for p, _ in ex.invalid] == [bad]


def test_preview_lists_top_most_hidden_items(library):
    make_archive(library / "@Oneshots" / "One.cbz")
    make_archive(library / "@Oneshots" / "Two.cbz")
    make_archive(library / "Series A" / "Series A v01.cbz")
    make_archive(library / "Series A" / "readme.txt")
    make_archive(library / "Loose.cbz")
    listing = list_tree(library)
    items = preview(listing, ["@Oneshots/**", "*.txt"])
    assert [(i.rel_path, i.is_dir, i.hidden_below, i.pattern) for i in items] == [
        ("@Oneshots", True, 2, "@Oneshots/**"),
        ("Series A/readme.txt", False, 0, "*.txt"),
    ]
    assert preview(listing, []) == []
    assert preview(listing, ["nothing-matches"]) == []


def test_list_tree_is_bounded(library):
    for i in range(30):
        make_archive(library / f"S{i:02d}" / "a.cbz")
    listing = list_tree(library, max_entries=10)
    assert listing.truncated and len(listing.entries) == 10
    shallow = list_tree(library, max_depth=1)
    assert all("/" not in rel for rel, _ in shallow.entries)


def test_list_tree_of_a_missing_root(tmp_path):
    listing = list_tree(tmp_path / "gone")
    assert listing.entries == [] and listing.error


@pytest.mark.parametrize("pattern, rel, is_dir, expected", [
    # Existing / user-typed unescaped bracketed folder names (MangaList's "<romaji> [<English>]" scheme)
    ("Series Name [English Title]/**", "Series Name [English Title]", True, True),
    ("Series Name [English Title]/**", "Series Name [English Title]/Vol. 001.cbz", False, True),
    ("Series Name [English Title]/**", "series name [english title]/Ch. 01.cbz", False, True),
    ("Series Name [English Title]/**", "Series Name E", True, False),
    ("Series Name [English Title]/**", "Other/Series Name [English Title]", True, False),
    ("Parent [English Title]/Side/**", "Parent [English Title]/Side", True, True),
    ("Parent [English Title]/Side/**", "Parent [English Title]/Side/Ch. 01.cbz", False, True),
    ("Parent [English Title]/Side/**", "Parent [English Title]/Main/Ch. 01.cbz", False, False),
    # Single-word / tag brackets and invalid regex ranges inside brackets (e.g. e-Z)
    ("Series [EN]/**", "Series [EN]", True, True),
    ("Series [EN]/**", "Series [EN]/Ch. 01.cbz", False, True),
    ("Series [Re-Zero]/**", "Series [Re-Zero]", True, True),
    ("Series [Re-Zero]/**", "Series [Re-Zero]/Vol. 001.cbz", False, True),
    ("Series [Re-Zero]/**", "Series R", True, False),
    # Existing glob character classes still work
    ("[abc]", "a", False, True),
    ("[abc]", "c", False, True),
    ("[abc]", "d", False, False),
    ("Vol [0-9].cbz", "Series/Vol 7.cbz", False, True),
    ("Vol [0-9].cbz", "Series/Vol a.cbz", False, False),
    ("[!A]*", "Bxx", True, True),
    ("[!A]*", "Axx", True, False),
    ("Series [English Title]/Vol [0-9].cbz", "Series [English Title]/Vol 3.cbz", False, True),
])
def test_bracketed_folder_names_and_glob_classes(pattern, rel, is_dir, expected):
    assert ExclusionSet([pattern]).excludes(rel, is_dir) is expected


def test_escape_pattern_and_folder_pattern_literals():
    assert folder_pattern("@Oneshots") == "@Oneshots/**"
    assert folder_pattern("./Series Name [English Title]/") == "Series Name [[]English Title[]]/**"
    assert folder_pattern("Parent [English Title]/Side") == "Parent [[]English Title[]]/Side/**"
    assert escape_pattern("Weird [Name] * ?") == "Weird [[]Name[]] [*] [?]"

    # Escaped single-word tag matches ONLY literal "[EN]", never "Series E"
    en_pat = folder_pattern("Series [EN]")
    ex_en = ExclusionSet([en_pat])
    assert ex_en.excludes("Series [EN]", True)
    assert ex_en.excludes("Series [EN]/Ch. 01.cbz", False)
    assert not ex_en.excludes("Series E", True)

    # Escaped metacharacters [, ], *, ? match literally, not as wildcards
    meta_pat = folder_pattern("Weird [Name] * ?")
    ex_meta = ExclusionSet([meta_pat])
    assert ex_meta.excludes("Weird [Name] * ?", True)
    assert ex_meta.excludes("Weird [Name] * ?/a.cbz", False)
    assert not ex_meta.excludes("Weird [Name] foo bar", True)

    # Negated-looking literal folder and single unmatched bracket folders
    ex_bang = ExclusionSet([folder_pattern("Series [!A]")])
    assert ex_bang.excludes("Series [!A]", True)
    assert not ex_bang.excludes("Series B", True)

    ex_left = ExclusionSet([folder_pattern("Series [Draft")])
    assert ex_left.excludes("Series [Draft", True)
    assert ex_left.excludes("Series [Draft/a.cbz", False)

    ex_right = ExclusionSet([folder_pattern("Series Draft]")])
    assert ex_right.excludes("Series Draft]", True)
    assert ex_right.excludes("Series Draft]/a.cbz", False)

    for bad in ("", "   ", ".", "/", "../escape"):
        with pytest.raises(InvalidPattern):
            folder_pattern(bad)
    with pytest.raises(InvalidPattern):
        normalize_pattern("[!]")


def test_preview_matches_bracketed_series_folders(library):
    make_archive(library / "Romaji Title [English Title]" / "Vol. 001.cbz")
    make_archive(library / "Parent [English Title]" / "Side" / "Ch. 01.cbz")
    make_archive(library / "Other Series" / "Vol. 001.cbz")
    listing = list_tree(library)

    # Both legacy unescaped and escaped folder_pattern match in preview
    for pats in (
        ["Romaji Title [English Title]/**", "Parent [English Title]/Side/**"],
        [folder_pattern("Romaji Title [English Title]"), folder_pattern("Parent [English Title]/Side")],
    ):
        items = preview(listing, pats)
        assert [(i.rel_path, i.is_dir, i.hidden_below) for i in items] == [
            ("Parent [English Title]/Side", True, 1),
            ("Romaji Title [English Title]", True, 1),
        ]
