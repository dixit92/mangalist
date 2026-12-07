"""Application settings: one JSON value per top-level key (what ``config.json`` held)."""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

_log = logging.getLogger(__name__)

_MISSING = object()

KEY_PREFERRED_GROUPS = "preferred_groups"
KEY_SERIES_PREFERRED_GROUPS = "series_preferred_groups"

DUPLICATE_MODE_OFF = "off"
DUPLICATE_MODE_CONFIRM = "confirm"
DUPLICATE_MODE_AUTO = "auto"
DUPLICATE_MODES = (DUPLICATE_MODE_OFF, DUPLICATE_MODE_CONFIRM, DUPLICATE_MODE_AUTO)
KEY_DUPLICATE_MODE_DEFAULT = "duplicate_mode_default"
KEY_SERIES_DUPLICATE_MODES = "series_duplicate_modes"


def _clean_group_list(groups: Optional[Iterable[Any]]) -> List[str]:
    """Strip whitespace, drop blanks, and deduplicate case-insensitively while preserving order."""
    if not groups or isinstance(groups, (str, bytes)):
        text = str(groups or "").strip()
        return [text] if text else []
    out: List[str] = []
    seen = set()
    for raw in groups:
        text = str(raw or "").strip()
        if not text:
            continue
        k = text.casefold()
        if k not in seen:
            seen.add(k)
            out.append(text)
    return out


class SettingsMixin:
    def get_setting(self, key: str, default: Any = None) -> Any:
        with self.connect() as con:
            row = con.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except (TypeError, ValueError):
            return default

    def set_setting(self, key: str, value: Any) -> None:
        self.set_settings({key: value})

    def set_settings(self, values: Mapping[str, Any]) -> None:
        rows = [(str(k), json.dumps(v, ensure_ascii=False)) for k, v in values.items()]
        with self.connect() as con:
            con.executemany("INSERT INTO settings (key, value) VALUES (?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", rows)
        # The keys only: a value may be a path, a name or (for a service) something private.
        _log.debug("Settings stored: %s", ", ".join(sorted(str(k) for k in values)))

    def delete_setting(self, key: str) -> None:
        """Forget *key* (the next read gives the default again)."""
        with self.connect() as con:
            con.execute("DELETE FROM settings WHERE key = ?", (key,))

    def all_settings(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        with self.connect() as con:
            for row in con.execute("SELECT key, value FROM settings"):
                try:
                    out[row["key"]] = json.loads(row["value"])
                except (TypeError, ValueError):
                    continue
        return out

    # --- preferred scanlation groups (ordered list per series + global default) ----------------------------------

    def preferred_groups_default(self) -> List[str]:
        """Global default ordered list of preferred scanlation groups (highest priority first)."""
        raw = self.get_setting(KEY_PREFERRED_GROUPS, [])
        return _clean_group_list(raw if isinstance(raw, list) else [])

    def set_preferred_groups_default(self, groups: Sequence[str]) -> List[str]:
        """Store the global default ordered list of preferred scanlation groups."""
        cleaned = _clean_group_list(groups)
        self.set_setting(KEY_PREFERRED_GROUPS, cleaned)
        return cleaned

    def series_preferred_groups(self, series_id: int) -> List[str]:
        """Explicit ordered preferred scanlation groups for *series_id* (empty when none set)."""
        raw = self.get_setting(KEY_SERIES_PREFERRED_GROUPS, {})
        if not isinstance(raw, dict):
            return []
        val = raw.get(str(int(series_id)))
        return _clean_group_list(val if isinstance(val, list) else [])

    def set_series_preferred_groups(self, series_id: int, groups: Optional[Sequence[str]]) -> List[str]:
        """Set or clear (*groups* None/empty) the ordered preferred scanlation groups for *series_id*."""
        raw = self.get_setting(KEY_SERIES_PREFERRED_GROUPS, {})
        mapping: Dict[str, List[str]] = dict(raw) if isinstance(raw, dict) else {}
        key = str(int(series_id))
        cleaned = _clean_group_list(groups) if groups else []
        if cleaned:
            mapping[key] = cleaned
        else:
            mapping.pop(key, None)
        self.set_setting(KEY_SERIES_PREFERRED_GROUPS, mapping)
        return cleaned

    def _legacy_series_group(self, series_id: int) -> Optional[str]:
        """Backward-compatible read of a single remembered series group from SuwayomiSettings, if any."""
        if not hasattr(self, "get_meta"):
            return None
        try:
            from .downloads import SuwayomiSettings

            choice = SuwayomiSettings(self).series_choice(series_id)
            group = str(choice.get("group") or "").strip()
            return group or None
        except Exception:  # noqa: BLE001 - best-effort legacy fallback
            return None

    def effective_preferred_groups(self, series_id: Optional[int] = None, *,
                                   fallback_single: Optional[str] = None) -> List[str]:
        """Ordered preferred scanlation groups in force for *series_id*: per-series ordered list (else legacy single
        group choice if present), followed by the global default ordered list as lower-priority fallbacks."""
        series_list: List[str] = []
        if series_id is not None:
            series_list = self.series_preferred_groups(series_id)
            if not series_list:
                single = (fallback_single or "").strip() or self._legacy_series_group(series_id)
                if single:
                    series_list = [single]
        elif fallback_single and fallback_single.strip():
            series_list = [fallback_single.strip()]
        return _clean_group_list([*series_list, *self.preferred_groups_default()])

    # --- automatic duplicate-handling mode (per-series + global default) ----------------------------------------

    def duplicate_mode_default(self) -> str:
        """Global default duplicate-handling mode: ``'off'`` | ``'confirm'`` (default) | ``'auto'``."""
        val = str(self.get_setting(KEY_DUPLICATE_MODE_DEFAULT, DUPLICATE_MODE_CONFIRM) or "").strip().casefold()
        return val if val in DUPLICATE_MODES else DUPLICATE_MODE_CONFIRM

    def set_duplicate_mode_default(self, mode: str) -> str:
        """Store the global default duplicate-handling mode."""
        norm = str(mode or "").strip().casefold()
        if norm not in DUPLICATE_MODES:
            raise ValueError(f"Unknown duplicate mode {mode!r}; expected one of {', '.join(DUPLICATE_MODES)}")
        self.set_setting(KEY_DUPLICATE_MODE_DEFAULT, norm)
        return norm

    def series_duplicate_mode(self, series_id: int) -> Optional[str]:
        """Per-series duplicate-handling mode override, or None when inheriting the global default."""
        raw = self.get_setting(KEY_SERIES_DUPLICATE_MODES, {})
        if not isinstance(raw, dict):
            return None
        val = str(raw.get(str(int(series_id))) or "").strip().casefold()
        return val if val in DUPLICATE_MODES else None

    def effective_duplicate_mode(self, series_id: Optional[int]) -> str:
        """Effective duplicate-handling mode for *series_id*: its explicit override, else the global default."""
        if series_id is not None:
            override = self.series_duplicate_mode(series_id)
            if override is not None:
                return override
        return self.duplicate_mode_default()

    def set_series_duplicate_mode(self, series_id: int, mode: Optional[str]) -> Optional[str]:
        """Set a per-series duplicate-handling mode, or pass None / ``''`` / ``'default'`` to inherit global default."""
        raw = self.get_setting(KEY_SERIES_DUPLICATE_MODES, {})
        mapping: Dict[str, str] = dict(raw) if isinstance(raw, dict) else {}
        key = str(int(series_id))
        norm = str(mode or "").strip().casefold()
        if not norm or norm == "default":
            mapping.pop(key, None)
            self.set_setting(KEY_SERIES_DUPLICATE_MODES, mapping)
            return None
        if norm not in DUPLICATE_MODES:
            raise ValueError(f"Unknown duplicate mode {mode!r}; expected one of {', '.join(DUPLICATE_MODES)}")
        mapping[key] = norm
        self.set_setting(KEY_SERIES_DUPLICATE_MODES, mapping)
        return norm
