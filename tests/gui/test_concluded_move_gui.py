"""GUI tests for opt-in concluded-root move: RootsEditor target dropdown and Complete-filter on-demand action."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from mangalist import library_move  # noqa: E402
from mangalist.gui.main_window_menus import MOVE_FINISHED_LABEL  # noqa: E402
from mangalist.gui.roots_dialog import RootsEditor  # noqa: E402
from mangalist.knowledge import SOURCE_OWN_MATCHER, SeriesKnowledge  # noqa: E402
from mangalist.states import SeriesState, State  # noqa: E402

from .test_library_picker import Lib, _series, lib  # noqa: E402,F401
from .test_move_to_library_window import CONCLUDED, ONGOING, _library_of, _menu, win  # noqa: E402,F401
from .test_series_actions import find_action  # noqa: E402


def _set_states(w, states_by_title, knowledge_by_title):
    """Install deterministic state/knowledge overrides on *w* for the given synthetic titles."""
    orig_state = w._model.state_at
    orig_shown = w._model.shown_state_at
    orig_knowledge = w._model.knowledge_at

    def state_at(row):
        e = w._model.entry_at(row)
        if e is not None and e.title in states_by_title:
            return states_by_title[e.title]
        return orig_state(row)

    def shown_state_at(row):
        e = w._model.entry_at(row)
        if e is not None and e.title in states_by_title:
            return states_by_title[e.title]
        return orig_shown(row)

    def knowledge_at(row):
        e = w._model.entry_at(row)
        if e is not None and e.title in knowledge_by_title:
            return knowledge_by_title[e.title]
        return orig_knowledge(row)

    w._model.state_at = state_at
    w._model.shown_state_at = shown_state_at
    w._model.knowledge_at = knowledge_at
    w._proxy.invalidate()


def test_roots_editor_concluded_target_combo_persists_and_cleans_up_on_remove(qapp, db, tmp_path):
    ongoing = tmp_path / "Manga-Ongoing"
    concluded = tmp_path / "Manga-Concluded"
    ongoing.mkdir()
    concluded.mkdir()
    r1 = db.add_root(str(ongoing), ONGOING)
    r2 = db.add_root(str(concluded), CONCLUDED)

    ed = RootsEditor(db)
    try:
        assert [ed.concluded_combo.itemText(i) for i in range(ed.concluded_combo.count())] == ["(None)", CONCLUDED]
        assert ed.concluded_combo.currentData() is None
        assert not ed.has_unsaved_edits()

        # Select Manga-Concluded, verify unsaved state, cancel without commit -> unchanged.
        ed.concluded_combo.setCurrentIndex(1)
        assert ed.has_unsaved_edits()
    finally:
        ed.stop()
        ed.deleteLater()
    assert library_move.concluded_target(db, r1.id) is None

    # Now commit the concluded target; changing it alone should not trigger a rescan (others_changed is False).
    ed2 = RootsEditor(db)
    try:
        ed2.concluded_combo.setCurrentIndex(1)
        assert ed2.commit()
        assert ed2.concluded_changed and not ed2.others_changed and not ed2.modes_changed
        assert not ed2.has_unsaved_edits()
        assert library_move.concluded_target(db, r1.id) == r2.id
    finally:
        ed2.stop()
        ed2.deleteLater()

    # Re-open editor: reads back Manga-Concluded; removing Manga-Concluded cleans up the setting.
    ed3 = RootsEditor(db)
    try:
        assert ed3.concluded_combo.currentText() == CONCLUDED
        ed3.root_list.setCurrentRow(1)
        ed3.remove_selected()
        assert ed3.commit()
        assert library_move.concluded_target(db, r1.id) is None
        assert db.get_setting(f"roots.concluded_target.{r1.id}") is None
    finally:
        ed3.stop()
        ed3.deleteLater()


def test_single_root_never_shows_move_finished_action_or_prompts(lib):
    _series(lib.tmp / "libs" / "Solo", "Lone Reed")
    w = lib.make_window()
    w._db.add_root(str(lib.tmp / "libs" / "Solo"), "Solo")
    lib.scan_synchronously(w)
    _set_states(
        w,
        {"Lone Reed": SeriesState(State.COMPLETE)},
        {"Lone Reed": SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=True)},
    )
    told = []
    w.tell_move = lambda title, text: told.append((title, text))

    w._list.set_filter(State.COMPLETE.value, emit=True)
    assert w._btn_move_finished.isHidden()
    assert find_action(_menu(w, "Lone Reed"), MOVE_FINISHED_LABEL) is None
    assert w.move_finished_series() == ""
    assert told == []


def test_complete_filter_move_finished_preselects_configured_target_and_requires_confirmation(win):
    roots = {r.name: r for r in win._roots()}
    library_move.set_concluded_target(win._db, roots[ONGOING].id, roots[CONCLUDED].id)

    _set_states(
        win,
        {
            "Amber Tide": SeriesState(State.COMPLETE),
            "Cinder Vale": SeriesState(State.COMPLETE),
            "Moss Lantern": SeriesState(State.UP_TO_DATE),
            "Iron Petals": SeriesState(State.COMPLETE),
        },
        {
            "Amber Tide": SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=True),
            "Cinder Vale": SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=False),
            "Moss Lantern": SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=True),
            "Iron Petals": SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=True),
        },
    )

    # Hidden on All filter; visible only on Complete filter.
    assert win._btn_move_finished.isHidden()
    win._list.set_filter(State.COMPLETE.value, emit=True)
    assert not win._btn_move_finished.isHidden()

    # Cancel in preview dialog -> nothing moves.
    win.test_answer = False
    win._on_move_finished_clicked()
    assert len(win.test_asked) == 1
    title, text, label = win.test_asked[-1]
    assert title == f"Move to {CONCLUDED}?" and label == "Move 1 series"
    assert "Amber Tide" in text
    assert "Cinder Vale" not in text and "Moss Lantern" not in text and "Iron Petals" not in text
    assert (win.test_dirs[ONGOING] / "Amber Tide").is_dir()

    # Confirm in preview dialog -> journal move executes and preserves series id.
    sid = win._db.series_for_folder(win.test_dirs[ONGOING] / "Amber Tide").id
    win.test_answer = True
    win._on_move_finished_clicked()
    assert (win.test_dirs[CONCLUDED] / "Amber Tide" / "Amber Tide v01.cbz").is_file()
    assert not (win.test_dirs[ONGOING] / "Amber Tide").exists()
    assert _library_of(win, "Amber Tide") == CONCLUDED
    assert win._db.series_for_folder(win.test_dirs[CONCLUDED] / "Amber Tide").id == sid

    # Switching away from Complete hides the button again.
    win._list.set_filter(None, emit=True)
    assert win._btn_move_finished.isHidden()


def test_complete_filter_unconfigured_target_lets_user_pick_root_and_offers_context_menu(win):
    _set_states(
        win,
        {
            "Amber Tide": SeriesState(State.COMPLETE),
            "Cinder Vale": SeriesState(State.UP_TO_DATE),
            "Moss Lantern": SeriesState(State.UP_TO_DATE),
            "Iron Petals": SeriesState(State.COMPLETE),
        },
        {
            "Amber Tide": SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=True),
            "Cinder Vale": SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=True),
            "Moss Lantern": SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=False),
            "Iron Petals": SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=True),
        },
    )

    # Not in Complete filter -> context menu does not include Move finished to...
    assert find_action(_menu(win, "Amber Tide"), MOVE_FINISHED_LABEL) is None

    # Switch to Complete filter -> context menu includes Move finished to...
    win._list.set_filter(State.COMPLETE.value, emit=True)
    assert find_action(_menu(win, "Amber Tide"), MOVE_FINISHED_LABEL) is not None

    # Canceling destination picker menu moves nothing and opens no preview dialog.
    win._exec_menu = lambda menu, pos: None
    assert win.move_finished_series() == ""
    assert win.test_asked == []

    # Picking Manga-Concluded from the menu opens the preview dialog and moves on confirm.
    win._exec_menu = lambda menu, pos: find_action(menu, CONCLUDED)
    win.test_answer = True
    said = win.move_finished_series()
    assert said.startswith(f"Moved 1 series to {CONCLUDED}.")
    assert (win.test_dirs[CONCLUDED] / "Amber Tide" / "Amber Tide v01.cbz").is_file()
    assert not (win.test_dirs[ONGOING] / "Amber Tide").exists()
