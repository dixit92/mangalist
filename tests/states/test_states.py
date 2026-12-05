"""compute_state: every state and flag on synthetic knowledge and inventories (no files, no network)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from mangalist.knowledge import EnglishPublisher, VolumeInfo, from_mangapixer_item
from mangalist.models import FileHit, MangaEntry
from mangalist.states import (
    ATTENTION_KIND,
    ATTENTION_NOT_A_WORK,
    ATTENTION_REVIEW,
    ATTENTION_UNMATCHED,
    GAP_CHAPTER,
    GAP_UPGRADE,
    GAP_VOLUME,
    STATE_ORDER,
    Gap,
    InventoryLike,
    InventorySnapshot,
    State,
    compute_state,
    fallback_inventory_from_entry,
    mangapixer_agrees,
    state_for_entry,
)

from .helpers import TODAY, item, own, vol


def inv(**kw) -> InventorySnapshot:
    return InventorySnapshot(**kw)


def state(inventory, knowledge, **kw):
    kw.setdefault("folder_empty", False)
    return compute_state(inventory, knowledge, today=TODAY, **kw)


PUB = EnglishPublisher("Example Press", status="Ongoing")


# --- empty folder = wanted (A7) ----------------------------------------------------------------


def test_empty_folder_official_available():
    s = state(inv(), from_mangapixer_item(item()), folder_empty=True)
    assert s.state == State.WANTED_OFFICIAL and s.is_wanted
    assert s.missing_volumes == ("1", "2", "3")        # released ones; vol. 4 is announced
    assert s.upcoming and s.upcoming_date == "2027-02-09" and s.upcoming_volume == "4"


def test_empty_folder_awaiting_release_with_the_announced_date():
    it = item(volumes={"items": [vol("1", date="2027-01", kind="announced")]})
    it["record"]["englishPublishers"] = [{"name": "Example Press", "volumes": None, "chapters": None,
                                          "status": "Ongoing"}]
    s = state(inv(), from_mangapixer_item(it), folder_empty=True)
    assert s.state == State.WANTED_AWAITING
    assert "announced 2027-01" in s.reasons[0] and s.upcoming_date == "2027-01"


def test_partial_dates_decide_released_or_awaiting():
    it = item()
    it["record"]["englishPublishers"] = [{"name": "Example Press", "volumes": None, "status": "Ongoing"}]
    it["volumes"] = {"items": [vol("1", date="2026-10", kind="announced")]}     # this month: out
    assert state(inv(), from_mangapixer_item(it), folder_empty=True).state == State.WANTED_OFFICIAL
    it["volumes"] = {"items": [vol("1", date="2026-11", kind="announced")]}     # next month: awaiting
    assert state(inv(), from_mangapixer_item(it), folder_empty=True).state == State.WANTED_AWAITING
    it["volumes"] = {"items": [vol("1", date="2027", kind="announced")]}
    assert state(inv(), from_mangapixer_item(it), folder_empty=True).state == State.WANTED_AWAITING
    it["volumes"] = {"items": [vol("1", date="2026", kind="announced")]}        # this year: out
    assert state(inv(), from_mangapixer_item(it), folder_empty=True).state == State.WANTED_OFFICIAL


def test_empty_folder_scanlation_only():
    k = own(licensed_en=False, latest_chapter="50")
    s = state(inv(), k, folder_empty=True)
    # every chapter is missing - Suwayomi can get them (owner, 2026-10-10)
    assert s.state == State.WANTED_SCANLATION and s.missing_chapters == (("1", "50"),)
    assert not s.missing_volumes and "latest chapter 50" in s.reasons[0]
    s = state(inv(), own(licensed_en=False, latest_chapter="12.5"), folder_empty=True)
    assert s.missing_chapters == (("1", "12"), ("12.5", None))
    s = state(inv(), own(licensed_en=False), folder_empty=True)       # no chapter number known: nothing to list
    assert s.state == State.WANTED_SCANLATION and not s.gaps


def test_empty_licensed_folder_without_an_english_volume_lists_the_chapters():
    # owner, 2026-10-11: an empty folder for a licensed webtoon (no volumes, ever) sat at "awaiting release" with
    # nothing to get - its chapters are what Suwayomi can get
    k = own(licensed_en=True, latest_chapter="122", english_publishers=(EnglishPublisher("Example Webtoon"),))
    s = state(inv(), k, folder_empty=True)
    assert s.state == State.WANTED and s.missing_chapters == (("1", "122"),) and not s.missing_volumes
    assert "latest chapter 122" in s.reasons[0]                     # no volume announced: plain Wanted (owner)
    it = item(volumes={"items": [vol("1", date="2027-01", kind="announced")]})
    it["record"]["englishPublishers"] = [{"name": "Example Press", "volumes": None, "chapters": None,
                                          "status": "Ongoing"}]
    s = state(inv(), from_mangapixer_item(it), folder_empty=True)
    assert s.state == State.WANTED_AWAITING                         # a volume announced: awaiting, with its date
    k = own(licensed_en=True, latest_chapter="30", english_publishers=(EnglishPublisher("Example Webtoon",
                                                                                         chapters=30),))
    s = state(inv(), k, folder_empty=True)
    assert s.state == State.WANTED_OFFICIAL and s.missing_chapters == (("1", "30"),)
    s = state(inv(), own(licensed_en=True, english_publishers=(EnglishPublisher("Example Press"),)), folder_empty=True)
    assert s.state == State.WANTED_AWAITING and not s.gaps                     # no chapter number known: nothing


def test_empty_folder_official_from_the_publisher_count_without_a_volume_list():
    k = own(licensed_en=True, english_publishers=(EnglishPublisher("Example Press", volumes=2),))
    s = state(inv(), k, folder_empty=True)
    assert s.state == State.WANTED_OFFICIAL and s.missing_volumes == ("1", "2")


def test_empty_unmatched_folder_is_wanted_and_needs_attention():
    s = state(inv(), None, folder_empty=True)
    assert s.state == State.WANTED and s.is_wanted and s.needs_attention == (ATTENTION_UNMATCHED,)


# --- missing volumes / chapters / upgrade -----------------------------------------------------


def test_missing_volumes_with_a_hole():
    k = from_mangapixer_item(item())
    s = state(inv(held_volumes=["1", "3"]), k)
    assert s.state == State.MISSING_VOLUMES
    assert s.gaps == (Gap(GAP_VOLUME, "2", note="English 2025-07"),)
    assert s.gaps_text == "Vol. 2"
    assert "Missing volumes:" in s.gaps_tooltip() and "Vol. 2  (English 2025-07)" in s.gaps_tooltip()


def test_missing_chapters_with_decimal_holes():
    k = own(licensed_en=False, latest_chapter="12.5")
    s = state(inv(held_chapters=["1", "2", "2.5", "4", "5", "9", "10.1", "11", "12"]), k)
    assert s.state == State.MISSING_CHAPTERS
    # 10.1 starts a split chapter 10 (MangaPixer's SplitsOf rule): chapter 10 is held; 2.5 next to 2 stays an extra.
    assert s.missing_chapters == (("3", None), ("6", "8"), ("12.5", None))
    assert s.gaps_text == "Ch. 3, 6-8, 12.5"


def test_exact_decimal_chapters_never_go_through_floats():
    k = own(licensed_en=False, latest_chapter="291.999")
    s = state(inv(held_chapters=[str(n) for n in range(1, 292)]), k)
    assert s.missing_chapters == (("291.999", None),)


def test_chapter_ranges_and_volume_coverage_count_as_held():
    k = own(licensed_en=False, latest_chapter="30")
    s = state(inv(held_volumes=["1"], chapters_covered_by_volumes=[("1", "10")],
                  held_chapters=[("11", "20"), "21", "23"]), k)
    assert s.missing_chapters == (("22", None), ("24", "30"))


def test_volumes_with_unknown_chapters_count_chapters_from_the_first_loose_one():
    k = own(licensed_en=False, latest_chapter="95", scan_latest_volume=None)
    s = state(inv(held_volumes=["1", "2"], held_chapters=["90", "91", "93"]), k)
    assert s.missing_chapters == (("92", None), ("94", "95"))


def test_upgrade_available_from_the_volume_list():
    k = from_mangapixer_item(item(completion=None))
    s = state(inv(held_chapters=[str(n) for n in range(1, 25)] + ["24.5"] + [str(n) for n in range(25, 42)]), k)
    assert s.state == State.UPGRADE
    assert s.upgrade_volumes == ("1", "2", "3") and s.gaps_text == "Upgrade vol. 1-3"
    assert s.gaps_of(GAP_UPGRADE)[2].note == "chapters 17-24.5 held"


def test_a_volume_whose_chapters_are_partly_held_is_not_an_upgrade():
    k = from_mangapixer_item(item(completion=None))
    chapters = [str(n) for n in range(1, 42) if n != 12]
    s = state(inv(held_chapters=chapters + ["24.5"]), k)
    # A chapter collector: vol. 2 is not upgradable (ch. 12 missing), and ch. 12 is the gap.
    assert s.state == State.MISSING_CHAPTERS
    assert s.upgrade_volumes == ("1", "3") and s.missing_chapters == (("12", None),)
    assert s.missing_volumes == ()


def test_mixed_folder_volumes_then_chapters():
    k = from_mangapixer_item(item(completion=None))
    held_ch = [str(n) for n in range(17, 42)] + ["24.5"]
    s = state(inv(held_volumes=["1", "2"], held_chapters=held_ch), k)
    assert s.state == State.UPGRADE and s.upgrade_volumes == ("3",)


def test_held_volumes_cover_their_chapters_through_the_volume_list():
    k = from_mangapixer_item(item(completion=None))
    held_ch = [str(n) for n in range(25, 42)]
    s = state(inv(held_volumes=["1", "2", "3"], held_chapters=held_ch), k)
    assert s.state == State.UP_TO_DATE and s.gaps == ()


def test_unlicensed_scanlation_volumes():
    k = own(licensed_en=False, scan_latest_volume=4)
    s = state(inv(held_volumes=["1", "2"]), k)
    assert s.state == State.MISSING_VOLUMES and s.missing_volumes == ("3", "4")


def test_missing_volumes_outrank_missing_chapters():
    k = own(licensed_en=True, english_publishers=(EnglishPublisher("Example Press", volumes=3, chapters=40),),
            latest_chapter="40")
    # An EARLIER volume missing in a mixed folder is a missing volume, and outranks missing chapters.
    s = state(inv(held_volumes=["2"], held_chapters=["30", "32"]), k)
    assert s.state == State.MISSING_VOLUMES
    assert s.missing_volumes == ("1",) and s.missing_chapters == (("31", None), ("33", "40"))


# --- owner rules, 2026-10-03 ------------------------------------------------------------------------

def test_rule_a_newer_unmapped_volumes_in_a_mixed_folder_are_upgrades():
    # Volumes 2-3 are out but their chapters are not mapped: "the volume is available now".
    k = own(licensed_en=True, english_publishers=(EnglishPublisher("Example Press", volumes=3, chapters=40),),
            latest_chapter="40")
    s = state(inv(held_volumes=["1"], held_chapters=[str(n) for n in range(9, 41)]), k)
    assert s.state == State.UPGRADE
    assert s.upgrade_volumes == ("2", "3") and s.missing_volumes == ()
    # With chapter holes as well, the holes decide the state; the upgrades stay listed.
    s = state(inv(held_volumes=["1"], held_chapters=["30", "32"]), k)
    assert s.state == State.MISSING_CHAPTERS and s.upgrade_volumes == ("2", "3")


def test_rule_b_chapter_only_folder_upgrades_only_with_every_chapter():
    k = own(licensed_en=True, english_publishers=(EnglishPublisher("Example Press", volumes=2),),
            latest_chapter="20")
    every = state(inv(held_chapters=[str(n) for n in range(1, 21)]), k)
    assert every.state == State.UPGRADE and every.upgrade_volumes == ("1", "2")
    assert every.missing_volumes == ()
    holes = state(inv(held_chapters=[str(n) for n in range(1, 21) if n != 7]), k)
    assert holes.state == State.MISSING_CHAPTERS
    assert holes.missing_volumes == () and holes.upgrade_volumes == ()


def test_rule_c_complete_plus_upgrade_available():
    # Finished in origin, every chapter of the series held -> Complete; official volumes out -> + Upgrade.
    k = own(licensed_en=True, completed_in_origin=True, latest_chapter="20", total_chapters=20,
            english_publishers=(EnglishPublisher("Example Press", volumes=2, status="Ongoing"),))
    s = state(inv(held_chapters=[str(n) for n in range(1, 21)]), k)
    assert s.state == State.COMPLETE and s.complete_with_upgrade
    assert "Upgrade available" in s.flags and s.upgrade_volumes == ("1", "2")
    # Unlicensed and finished with the whole run held: plain Complete, no flag.
    plain = own(licensed_en=False, completed_in_origin=True, latest_chapter="20", total_chapters=20)
    p = state(inv(held_chapters=[str(n) for n in range(1, 21)]), plain)
    assert p.state == State.COMPLETE and not p.complete_with_upgrade
    # A hole is never Complete.
    assert state(inv(held_chapters=[str(n) for n in range(1, 20)]), plain).state == State.MISSING_CHAPTERS


def test_rule_c_own_matcher_total_comes_from_anilist_for_finished_series():
    from mangalist.knowledge import from_own_matcher

    entry = MangaEntry(folder=Path("/library/Example"), title="Example", english_title=None)
    entry.mu_id, entry.mu_title, entry.licensed = 1, "Example", False
    entry.completed_in_origin = True
    k = from_own_matcher(entry, anilist={"id": 5, "chapters": 20, "volumes": 2, "external_links": []})
    assert k.total_chapters == 20
    entry.completed_in_origin = False
    running = from_own_matcher(entry, anilist={"id": 5, "chapters": 20, "volumes": 2, "external_links": []})
    assert running.total_chapters is None


# --- up to date / complete ---------------------------------------------------------------------


def test_up_to_date_and_disk_ahead():
    k = own(licensed_en=False, latest_chapter="10")
    assert state(inv(held_chapters=[str(n) for n in range(1, 11)]), k).state == State.UP_TO_DATE
    assert state(inv(held_chapters=[str(n) for n in range(1, 14)]), k).state == State.UP_TO_DATE


def test_complete_licensed_volume_collector():
    k = own(licensed_en=True, completed_in_origin=True,
            english_publishers=(EnglishPublisher("Example Press", volumes=3, status="Completed"),))
    s = state(inv(held_volumes=["1", "2", "3"]), k)
    assert s.state == State.COMPLETE
    assert state(inv(held_volumes=["1", "2"]), k).state == State.MISSING_VOLUMES
    ongoing = own(licensed_en=True, english_publishers=(EnglishPublisher("Example Press", volumes=3),))
    assert state(inv(held_volumes=["1", "2", "3"]), ongoing).state == State.UP_TO_DATE


def test_complete_scanlation_needs_the_finished_total_or_translation_complete():
    done = own(licensed_en=False, completed_in_origin=True, latest_chapter="20", translation_complete=True)
    assert state(inv(held_chapters=[str(n) for n in range(1, 21)]), done).state == State.COMPLETE
    total = own(licensed_en=False, completed_in_origin=True, latest_chapter="18", total_chapters=20)
    held = inv(held_chapters=[str(n) for n in range(1, 21)])
    assert state(held, total).state == State.COMPLETE
    unknown = own(licensed_en=False, completed_in_origin=True, latest_chapter="20")
    assert state(held, unknown).state == State.UP_TO_DATE      # the origin ended; the scanlation may not have


def test_owner_override_keeps_gaps_but_says_up_to_date():
    k = own(licensed_en=False, latest_chapter="10")
    s = state(inv(held_chapters=["1", "2"]), k, behind_override="done")
    assert s.state == State.UP_TO_DATE and s.missing_chapters == (("3", "10"),)


# --- can't tell -----------------------------------------------------------------------------------


def test_cant_tell_without_knowledge_or_numbers():
    s = state(inv(held_chapters=["1"]), None)
    assert s.state == State.CANT_TELL and s.needs_attention == (ATTENTION_UNMATCHED,)
    s = state(inv(held_chapters=["1"]), own(licensed_en=False))
    assert s.state == State.CANT_TELL and s.needs_attention == ()
    s = state(inv(held_chapters=["1"]), from_mangapixer_item(item(link={"state": "DontMatch"}, record=None)))
    assert s.state == State.NOT_A_SERIES and "Don't match" in s.reasons[0] and s.needs_attention == ()


def test_only_bare_numbers_cannot_be_told_and_need_the_kind():
    s = state(inv(unknown_kind_files=["01.cbz", "02.cbz"]), own(licensed_en=False, latest_chapter="5"))
    assert s.state == State.CANT_TELL and s.needs_attention == (ATTENTION_KIND,)
    s = state(inv(held_chapters=["1"], unknown_kind_files=3), own(licensed_en=False, latest_chapter="1"))
    assert s.state == State.UP_TO_DATE and ATTENTION_KIND in s.needs_attention


# --- flags ----------------------------------------------------------------------------------------


def test_flags():
    k = from_mangapixer_item(item(completion=None))
    s = state(inv(held_volumes=["1", "2", "3"]), k, needs_kind=True)
    assert s.state == State.UP_TO_DATE
    assert s.upcoming and s.upcoming_date == "2027-02-09"
    assert s.flags == ("Upcoming", "Needs attention") and s.needs_attention == (ATTENTION_KIND,)
    assert not s.requested and not s.rename_pending
    s = state(inv(held_volumes=["1"]), k, requested=True, rename_pending=True)
    assert s.flags == ("Upcoming", "Requested", "Rename pending")
    assert "Upcoming: English vol. 4 2027-02-09" in s.tooltip()


def test_needs_attention_review_and_not_a_work():
    s = state(inv(held_chapters=["1"]), own(link_state="NeedsReview", licensed_en=False, latest_chapter="1"))
    assert s.needs_attention == (ATTENTION_REVIEW,) and s.state == State.CANT_TELL
    s = state(inv(held_chapters=["1"]), own(link_state="NotAWork", mu_id=None, title=None))
    assert s.needs_attention == (ATTENTION_NOT_A_WORK,)
    s = state(inv(held_chapters=["1"]), own(link_state="NotLookedUp", mu_id=None, title=None))
    assert s.needs_attention == ()                 # not looked up yet is not a problem


def test_no_upcoming_without_announced_volumes():
    s = state(inv(), own(licensed_en=False), folder_empty=True)
    assert not s.upcoming and s.upcoming_date is None


# --- MangaPixer cross-check -----------------------------------------------------------------------


def test_mangapixer_agreeing_answer():
    k = from_mangapixer_item(item())                         # MissingSome
    s = state(inv(held_volumes=["1", "3"]), k)
    assert s.state == State.MISSING_VOLUMES and s.mangapixer_answer == "MissingSome"
    assert not s.mangapixer_disagrees and "MangaPixer: MissingSome (Running)" in s.tooltip()


def test_mangapixer_disagreement_keeps_mangalists_state():
    k = from_mangapixer_item(item(completion={"answer": "MissingSome", "reason": "Running",
                                              "upgradeAvailable": False, "upgradeVolumes": []}))
    s = state(inv(held_volumes=["1", "2", "3"]), k)
    assert s.state == State.UP_TO_DATE and s.mangapixer_disagrees
    assert "MangaPixer: MissingSome (Running) - differs" in s.tooltip()


def test_mangapixer_cant_tell_is_not_compared():
    k = from_mangapixer_item(item(completion={"answer": "CantTell", "reason": "NoNumbers"}))
    s = state(inv(held_volumes=["1", "2", "3"]), k)
    assert not s.mangapixer_disagrees and s.mangapixer_text() == "MangaPixer: CantTell (NoNumbers)"


def test_mangapixer_upgrade_volumes_feed_upgrade_available():
    k = from_mangapixer_item(item(volumes=None, completion={"answer": "UpToDate", "reason": "None",
                                                           "upgradeAvailable": True, "upgradeVolumes": ["1"]}))
    k2 = k.__class__(**{**k.__dict__, "english_publishers": ()})
    s = state(inv(held_chapters=[str(n) for n in range(1, 42)]), k2)
    assert s.state == State.UPGRADE and s.upgrade_volumes == ("1",) and not s.mangapixer_disagrees
    assert s.gaps_of(GAP_UPGRADE)[0].note == "MangaPixer"


@pytest.mark.parametrize("st,answer,agrees", [
    (State.COMPLETE, "HaveItAll", True), (State.UPGRADE, "HaveItAll", True), (State.UP_TO_DATE, "HaveItAll", False),
    (State.UP_TO_DATE, "UpToDate", True), (State.COMPLETE, "UpToDate", False),
    (State.MISSING_CHAPTERS, "FinishedMissing", True), (State.WANTED_OFFICIAL, "MissingSome", True),
    (State.UP_TO_DATE, "MissingSome", False), (State.UP_TO_DATE, "CantTell", None),
    (State.CANT_TELL, "MissingSome", None), (State.UP_TO_DATE, "SomethingNew", None), (State.UP_TO_DATE, None, None),
])
def test_answer_mapping(st, answer, agrees):
    assert mangapixer_agrees(st, answer) is agrees


# --- interface, ordering, fallback ----------------------------------------------------------------


def test_snapshot_satisfies_the_inventory_protocol_and_accepts_decimals():
    from decimal import Decimal
    assert isinstance(InventorySnapshot(), InventoryLike)
    k = own(licensed_en=False, latest_chapter="3")
    s = state(inv(held_chapters=[Decimal("1"), Decimal("2")], highest_chapter=Decimal("2")), k)
    assert s.missing_chapters == (("3", None),)


def test_sort_key_follows_the_state_order():
    a = state(inv(), own(licensed_en=False), folder_empty=True)
    b = state(inv(held_chapters=["1"]), own(licensed_en=False, latest_chapter="5"))
    c = state(inv(held_chapters=["1"]), own(licensed_en=False, latest_chapter="1"))
    assert sorted([c, b, a], key=lambda s: s.sort_key) == [a, b, c]
    assert STATE_ORDER[0] == State.WANTED_OFFICIAL and STATE_ORDER[-1] == State.NOT_A_SERIES


def _hit(name: str, has_volume=False, has_chapter=False) -> FileHit:
    return FileHit(path=Path("/library/Example Saga") / name, size=1, depth=0,
                   has_volume=has_volume, has_chapter=has_chapter)


def test_fallback_inventory_from_entry_file_names():
    e = MangaEntry(folder=Path("/library/Example Saga"), title="Example Saga", english_title=None)
    e.files = [
        _hit("Example Saga v01 (c001-008).cbz", True, True),
        _hit("Example Saga v02.cbz", True),
        _hit("Example Saga - Vol.3 Ch.17.cbz", True, True),
        _hit("Example Saga Ch.18-20.cbz", has_chapter=True),
        _hit("Example Saga c021.5.cbz", has_chapter=True),
        _hit("Example Saga 22.cbz"),
    ]
    got = fallback_inventory_from_entry(e)
    assert got.held_volumes == ["1", "2"]
    assert got.chapters_covered_by_volumes == [("001", "008")]
    assert got.held_chapters == ["17", ("18", "20"), "21.5"]
    assert got.unknown_kind_files == ["Example Saga 22.cbz"]


def test_state_for_entry_uses_the_fallback_and_the_own_matcher():
    e = MangaEntry(folder=Path("/library/Example Saga"), title="Example Saga", english_title=None)
    e.mu_id, e.mu_title, e.licensed, e.scan_latest_chapter, e.mu_band = 1, "Example Saga", False, 5.0, "auto"
    e.files = [_hit(f"Example Saga Ch.{n}.cbz", has_chapter=True) for n in (1, 2, 4)]
    s = state_for_entry(e, today=TODAY)
    assert s.state == State.MISSING_CHAPTERS and s.missing_chapters == (("3", None), ("5", None))
    e.files = []
    assert state_for_entry(e, today=TODAY).state == State.WANTED_SCANLATION


def test_gap_labels_and_sizes():
    assert Gap(GAP_CHAPTER, "3", "8").label == "Ch. 3-8" and Gap(GAP_CHAPTER, "3", "8").size == 6
    assert Gap(GAP_VOLUME, "2").label == "Vol. 2" and Gap(GAP_UPGRADE, "1").label == "Vol. 1"
    assert VolumeInfo("1", "1", "8").has_chapters


# --- MangaPixer 1.34.0: CollectionAbout and unknown link states ------------------------------------

def test_collection_about_is_not_a_series_and_uses_no_numbers():
    # The record is the series the folder is ABOUT: a label only (MangaPixer 1.34.0).
    k = from_mangapixer_item(item(link={"state": "CollectionAbout"}, companions={"mangadex": None, "anilist": None},
                                  volumes=None, completion=None, refresh=None, officialLinks=[]))
    assert k.not_a_series and k.title == "Example Quest"
    assert k.latest_chapter is None and k.volumes == () and k.completion is None and not k.english_publishers
    for empty in (False, True):
        s = state(inv(held_chapters=["1", "2"]) if not empty else inv(), k, folder_empty=empty)
        assert s.state == State.NOT_A_SERIES and s.reasons == ("Collection about Example Quest",)
        assert s.gaps == () and s.needs_attention == () and not s.upcoming and s.mangapixer_answer is None


def test_an_unknown_link_state_is_not_a_series_and_never_fails():
    k = from_mangapixer_item(item(link={"state": "SomethingNew"}))
    assert k.not_a_series and "SomethingNew" in k.not_a_series_reason
    s = state(inv(held_chapters=["1"]), k)
    assert s.state == State.NOT_A_SERIES and s.gaps == ()
    # An empty folder with an unknown state is not "wanted" either.
    assert state(inv(), k, folder_empty=True).state == State.NOT_A_SERIES


def test_a_volume_list_without_english_dates_falls_back_to_the_publishers_count():
    # MangaPixer sent its volume list but could not reach its English-dates source: the English publishers'
    # volume count (here 3) decides which English volumes are out, as when there is no list at all.
    it = item()
    for v in it["volumes"]["items"]:
        v["englishDate"], v["englishDateKind"] = None, None
    s = state(inv(held_volumes=["1"]), from_mangapixer_item(it))
    assert s.state == State.MISSING_VOLUMES and s.missing_volumes == ("2", "3")
    it["record"]["englishPublishers"] = []                         # no count either: the volumes whose chapters are
    s = state(inv(held_volumes=["1"]), from_mangapixer_item(it))  # out (latest 41) - owner, 2026-10-11
    assert s.missing_volumes == ("2", "3") and "original volume" in s.reasons[0]


# --- owner, 2026-10-11: every volume of a finished, unlicensed 4-koma held; the volume list maps only volumes 1-3 -----

def _four_koma(**kw):
    vols = (VolumeInfo("1", "1", "141.15"), VolumeInfo("2", "101.11", "209"), VolumeInfo("3", "210", "260"))
    base = dict(licensed_en=False, latest_chapter="717", origin_volumes="7", origin_status="Complete",
                translation_complete=True, volumes=vols)
    base.update(kw)
    return own(**base)


def test_unmapped_held_volumes_are_not_compared_by_chapter_and_all_volumes_held_is_complete():
    held = inv(held_volumes=[str(n) for n in range(1, 8)], chapters_covered_by_volumes=[("1", "260")])
    s = state(held, _four_koma())
    assert s.state == State.COMPLETE and not s.missing_chapters, (s.state, s.gaps, s.reasons)
    assert any("volume(s) 4-7" in r for r in s.reasons)
    # one volume short: that volume is missing (the original count, the translation being complete)
    s = state(inv(held_volumes=[str(n) for n in range(1, 7)], chapters_covered_by_volumes=[("1", "260")]), _four_koma())
    assert s.state == State.MISSING_VOLUMES and s.missing_volumes == ("7",) and not s.missing_chapters


def test_the_original_volume_count_needs_a_complete_translation():
    held = inv(held_volumes=["1", "2", "3"], chapters_covered_by_volumes=[("1", "260")])
    s = state(held, _four_koma(translation_complete=False))
    assert "7" not in s.missing_volumes                      # scanlation may not reach volume 7: no volume claimed
    # every held volume mapped: the chapters out past them are one open-ended volume gap (owner, 2026-10-15: an
    # unlicensed folder of volumes only wants chapters with Unbundled chapters on) ...
    assert s.state == State.MISSING_VOLUMES and not s.missing_chapters
    assert s.gaps_text == "Vol. 4+" and "chapters 261-717" in s.gaps[0].note
    # ... and with the setting on they are compared as chapters, as before
    s = state(held, _four_koma(translation_complete=False), unbundled=True)
    assert s.missing_chapters and s.missing_chapters[0][0] == "261" and not s.missing_volumes


def test_a_volume_starting_at_part_one_covers_that_chapter():
    # owner, 2026-10-11: all 3 volumes of a complete series held; the list maps volume 3 to chapters 11.1-16
    vols = (VolumeInfo("1", "1", "5.1"), VolumeInfo("2", "6", "10"), VolumeInfo("3", "11.1", "16"))
    k = own(licensed_en=False, latest_chapter="13", origin_volumes="3", origin_status="Complete",
            translation_complete=True, volumes=vols)
    s = state(inv(held_volumes=["1", "2", "3"]), k)
    assert s.state == State.COMPLETE and not s.missing_chapters, (s.state, s.gaps)
    # an extra starting a volume (N.5) does not cover chapter N
    vols5 = (VolumeInfo("1", "1", "10"), VolumeInfo("3", "11.5", "16"))
    k5 = own(licensed_en=False, latest_chapter="16", volumes=vols5)
    s5 = state(inv(held_volumes=["3"]), k5, unbundled=True)     # unlicensed volumes only: chapters with Unbundled on
    assert any(Decimal(lo) <= 11 <= Decimal(hi or lo) for lo, hi in s5.missing_chapters), s5.missing_chapters


def test_a_licensed_volume_folder_without_english_volumes_is_compared_with_the_original_list():
    # owner, 2026-10-11: "if English volume list is not available but JP is, compare with JP. Often nyaa has volume
    # compilations of english chapters into the JP volume containers" - these were "Can't tell"
    jp = (VolumeInfo("1", "1", "4"), VolumeInfo("2", "5", "8"), VolumeInfo("3", "9", "12"), VolumeInfo("4", "13", "16"),
          VolumeInfo("5"))                                          # 5: no chapter range yet - not counted
    app = (EnglishPublisher("Example App", chapters=Decimal(10)),)
    k = own(licensed_en=True, latest_chapter="12", english_publishers=app, volumes=jp)
    s = state(inv(held_volumes=["1"]), k)
    assert s.state == State.MISSING_VOLUMES and s.missing_volumes == ("2", "3")   # 4 ends at 16 > 12: not out yet
    assert "original volume" in s.reasons[0]
    s = state(inv(held_volumes=["1", "2", "3", "4", "5", "6"]), k)                # more than the list: fine
    assert s.state == State.UP_TO_DATE and not s.gaps
    s = state(inv(held_volumes=["1"]), own(licensed_en=True, english_publishers=app, volumes=(VolumeInfo("5"),)))
    assert s.state == State.CANT_TELL                                              # nothing mapped: still can't tell


def test_the_original_list_fallback_skips_omnibus_editions_and_specials_and_finds_upgrades():
    jp = (VolumeInfo("0", "0", "0"), VolumeInfo("1", "1", "4"), VolumeInfo("2", "5", "8"), VolumeInfo("3", "9", "9"))
    app = (EnglishPublisher("Example App", chapters=Decimal(9)),)
    k = own(licensed_en=True, english_publishers=app, volumes=jp)
    s = state(inv(held_volumes=["1"], held_chapters=["9"]), k)
    assert s.missing_volumes == ("2",) and s.upgrade_volumes == ("3",)            # 0 is a special; 3's chapter held
    omnibus = (EnglishPublisher("Example Omnibus", omnibus=True),)
    s = state(inv(held_volumes=["1"]), own(licensed_en=True, latest_chapter="9", english_publishers=omnibus,
                                           volumes=jp))
    assert s.state == State.CANT_TELL                       # an omnibus edition numbers its volumes its own way


# --- internal chapter gaps past a lagging or missing target ---------------------------------------------------------


def test_internal_chapter_gap_detected_when_target_lags_behind_held_chapters():
    # Mixed folder holding volumes 1-2 (ch 1-14) + chapters 15-19, 19.5, 20-36, 38-39 (missing 37) with target=35.
    vols = (VolumeInfo("1", "1", "7", "2025-01-01"), VolumeInfo("2", "8", "14", "2025-06-01"))
    k = own(licensed_en=True, latest_chapter="35", english_publishers=(EnglishPublisher("Example Press", volumes=2),),
            volumes=vols)
    held_ch = [str(n) for n in range(15, 20)] + ["19.5"] + [str(n) for n in range(20, 37)] + ["38", "39"]
    for unbundled in (True, False):
        s = state(inv(held_volumes=["1", "2"], held_chapters=held_ch), k, unbundled=unbundled)
        assert s.state == State.MISSING_CHAPTERS
        assert s.missing_chapters == (("37", None),)
        assert "Latest chapter 35" in s.reasons
    # Filling chapter 37 returns to Up to date even though max held chapter exceeds target.
    full = state(inv(held_volumes=["1", "2"], held_chapters=held_ch + ["37"]), k, unbundled=True)
    assert full.state == State.UP_TO_DATE and not full.gaps


def test_internal_chapter_gap_and_split_missing_past_target_and_without_target():
    # Split-chapter missing part (37.2) above target=35 and below max held chapter 39.
    k = own(licensed_en=False, latest_chapter="35")
    held_ch = [str(n) for n in range(1, 37)] + ["37.1", "37.3", "38", "39"]
    s = state(inv(held_chapters=held_ch), k)
    assert s.state == State.MISSING_CHAPTERS and s.missing_chapters == (("37.2", None),)

    # No external chapter target at all (target=None): non-contiguous held chapters still flag internal holes.
    no_target = own(licensed_en=False, latest_chapter=None)
    s_gap = state(inv(held_chapters=["1", "2", "3", "5"]), no_target)
    assert s_gap.state == State.MISSING_CHAPTERS and s_gap.missing_chapters == (("4", None),)
    s_split = state(inv(held_chapters=["1", "2", "3.1", "3.3"]), no_target)
    assert s_split.state == State.MISSING_CHAPTERS and s_split.missing_chapters == (("3.2", None),)
    # Contiguous held chapters without a target remain Can't tell.
    s_ok = state(inv(held_chapters=["1", "2", "3"]), no_target)
    assert s_ok.state == State.CANT_TELL and not s_ok.gaps

    # Restarting chapter numbers are still not compared.
    s_restart = state(inv(held_chapters=["1", "2", "4"]), k, restarts=("chapter",))
    assert s_restart.state == State.CANT_TELL and not s_restart.gaps
