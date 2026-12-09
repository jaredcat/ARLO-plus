"""Shared map search/filter state for config window + in-game pin overlay."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from enum import StrEnum

from .map_data import CATEGORIES
from .map_data import MapCatalog
from .map_data import MapId
from .map_data import MapMarker
from .map_data import MapMeta
from .map_data import latlng_on_reference
from .pin_color import assign_target_colors
from .pin_color import target_color_key

# Cap for in-game overlay (single Qt surface; cheap even at higher counts).
INGAME_PIN_CAP = 300


class MapFilterMode(StrEnum):
    """Display mode derived from whether any targets are tracked."""

    SEARCH = "search"
    TRACKING = "tracking"


@dataclass
class MapFilterState:
    """Search + category filters shared by MapWindow and in-game pins."""

    map_id: str = MapId.DAM
    search: str = ""
    # Canonical item names being tracked (order preserved, deduped on write).
    targets: list[str] = field(default_factory=list)
    categories: set[str] = field(default_factory=lambda: set(CATEGORIES))
    locked_only: bool = False

    @property
    def mode(self) -> MapFilterMode:
        return (
            MapFilterMode.TRACKING
            if _normalized_targets(self.targets)
            else MapFilterMode.SEARCH
        )

    def snapshot(self) -> MapFilterState:
        return MapFilterState(
            map_id=self.map_id,
            search=self.search,
            targets=list(self.targets),
            categories=set(self.categories),
            locked_only=self.locked_only,
        )

    def add_target(self, name: str) -> bool:
        """Append a canonical target name if not already tracked. Returns True if added."""
        n = (name or "").strip()
        if not n:
            return False
        lower = {t.lower() for t in self.targets}
        if n.lower() in lower:
            return False
        self.targets.append(n)
        return True

    def remove_target(self, name: str) -> None:
        needle = (name or "").strip().lower()
        self.targets = [t for t in self.targets if t.lower() != needle]


def _sample(markers: list[MapMarker], limit: int) -> list[MapMarker]:
    """Return up to ``limit`` markers, spaced across the list when over cap."""
    if limit <= 0:
        return []
    if len(markers) <= limit:
        return list(markers)
    if limit == 1:
        return [markers[0]]
    # Evenly spaced indices so we always return exactly ``limit`` pins.
    return [markers[int(i * (len(markers) - 1) / (limit - 1))] for i in range(limit)]


def _on_basemap_filter(
    markers: list[MapMarker], meta: MapMeta | None
) -> list[MapMarker]:
    """Keep only markers that project onto the stitched basemap CRS."""
    if meta is None:
        return markers
    return [m for m in markers if latlng_on_reference(m.lat, m.lng, meta, margin=0.35)]


def _tag_markers(
    markers: list[MapMarker], *, track_key: str, color: str
) -> list[MapMarker]:
    """Copy markers with track_key / pin_color set for overlay coloring."""
    out: list[MapMarker] = []
    for m in markers:
        tagged = m.model_copy(update={"track_key": track_key, "pin_color": color})
        out.append(tagged)
    return out


def _category_post_filter(
    markers: list[MapMarker],
    categories: set[str],
    *,
    keep_loose: bool,
) -> list[MapMarker]:
    """Apply category checkboxes after search/target resolution.

    Loose spawn clusters use category ``loose`` (not in CATEGORIES). When any
    target is tracked they stay visible regardless of checkbox state.
    """
    if not categories and not keep_loose:
        return []
    out: list[MapMarker] = []
    for m in markers:
        cat = (m.category or "").strip()
        if (cat == "loose" and keep_loose) or cat in categories:
            out.append(m)
    return out


def _item_ref(catalog: MapCatalog, name: str) -> tuple[str, str] | None:
    """``(item_id, canonical_name)`` when the catalog can resolve it."""
    if not hasattr(catalog, "resolve_item_ref"):
        return None
    return catalog.resolve_item_ref(name, network=False)


def _resolve_one_target(
    catalog: MapCatalog,
    map_id: str,
    target: str,
    origin: tuple[float, float] | None,
    *,
    color: str,
    track_key: str,
) -> list[MapMarker]:
    ref = _item_ref(catalog, target)
    item_needle = ref[1] if ref else target
    markers = catalog.markers_for_item(map_id, item_needle, origin=origin, limit=None)
    if ref is None:
        # Non-item target (quest, location, marker name) — also match marker text.
        seen = {m.id for m in markers}
        for m in catalog.query_markers(
            map_id,
            categories=None,
            search=target,
            behind_locked_only=False,
            origin=origin,
            limit=None,
        ):
            if m.id not in seen:
                seen.add(m.id)
                markers.append(m)
    return _tag_markers(markers, track_key=track_key, color=color)


def _resolve_free_text(
    catalog: MapCatalog,
    map_id: str,
    search: str,
    origin: tuple[float, float] | None,
) -> list[MapMarker]:
    """One-off marker-name search (not a tracked target)."""
    ref = _item_ref(catalog, search)
    item_needle = ref[1] if ref else search
    markers = catalog.markers_for_item(map_id, item_needle, origin=origin, limit=None)
    seen = {m.id for m in markers}
    for m in catalog.query_markers(
        map_id,
        categories=None,
        search=search,
        behind_locked_only=False,
        origin=origin,
        limit=None,
    ):
        if m.id not in seen:
            seen.add(m.id)
            markers.append(m)
    return markers


def _normalized_search(search: str) -> str | None:
    text = (search or "").strip()
    return text or None


def _normalized_targets(targets: list[str]) -> list[str]:
    return [t.strip() for t in targets if (t or "").strip()]


def _target_color_plan(
    catalog: MapCatalog,
    targets: list[str],
) -> tuple[dict[str, str], dict[str, str]]:
    """Color key per target, and hex color per key."""
    color_keys: list[str] = []
    key_for_target: dict[str, str] = {}
    for target in targets:
        ref = _item_ref(catalog, target)
        iid, cname = ref if ref is not None else (None, target)
        color_key = target_color_key(iid, cname)
        key_for_target[target] = color_key
        if color_key not in color_keys:
            color_keys.append(color_key)
    return key_for_target, assign_target_colors(color_keys)


def _checked_category_sample(
    catalog: MapCatalog,
    state: MapFilterState,
    *,
    origin: tuple[float, float] | None,
    limit: int,
    meta: MapMeta | None,
) -> list[MapMarker]:
    markers = catalog.query_markers(
        state.map_id,
        categories=state.categories or None,
        behind_locked_only=state.locked_only,
        origin=origin,
        limit=None,
    )
    return _sample(_on_basemap_filter(markers, meta), limit)


def _absorb_markers(
    chunk: list[MapMarker],
    *,
    budget: int,
    meta: MapMeta | None,
    categories: set[str],
    keep_loose: bool,
    locked_only: bool,
    seen: set[str],
    out: list[MapMarker],
) -> None:
    """Keep on-basemap, category-matching pins and take up to ``budget`` new ids."""
    chunk = _on_basemap_filter(chunk, meta)
    chunk = _category_post_filter(chunk, categories, keep_loose=keep_loose)
    if locked_only:
        chunk = [m for m in chunk if m.behind_locked_door]
    fresh = [m for m in chunk if m.id not in seen]
    for marker in _sample(fresh, budget):
        seen.add(marker.id)
        out.append(marker)


def resolve_search_markers(
    catalog: MapCatalog,
    state: MapFilterState,
    *,
    origin: tuple[float, float] | None = None,
    limit: int = INGAME_PIN_CAP,
    meta: MapMeta | None = None,
) -> list[MapMarker]:
    """Query markers for search/browse (free-text search or checked categories).

    Ignores ``state.targets`` so the Results list stays browsable while tracking.
    """
    search = _normalized_search(state.search)
    if not search:
        return _checked_category_sample(
            catalog, state, origin=origin, limit=limit, meta=meta
        )
    out: list[MapMarker] = []
    seen: set[str] = set()
    _absorb_markers(
        _resolve_free_text(catalog, state.map_id, search, origin),
        budget=limit,
        meta=meta,
        categories=state.categories,
        keep_loose=False,
        locked_only=state.locked_only,
        seen=seen,
        out=out,
    )
    return out[:limit]


def resolve_markers(
    catalog: MapCatalog,
    state: MapFilterState,
    *,
    origin: tuple[float, float] | None = None,
    limit: int = INGAME_PIN_CAP,
    meta: MapMeta | None = None,
) -> list[MapMarker]:
    """Query markers for F8 preview and the in-game overlay.

    In ``TRACKING`` mode (any tracked targets): resolves only tracked targets
    with per-target pin budgets and loose spawn clusters kept visible.
    In ``SEARCH`` mode (no tracked targets): delegates to ``resolve_search_markers``.
    """
    if state.mode is MapFilterMode.SEARCH:
        return resolve_search_markers(
            catalog, state, origin=origin, limit=limit, meta=meta
        )

    targets = _normalized_targets(state.targets)
    # Color assignment for tracked targets (deterministic + collision nudge).
    key_for_target, colors = _target_color_plan(catalog, targets)
    per_target = max(1, limit // max(1, len(targets)))

    out: list[MapMarker] = []
    seen: set[str] = set()
    for target in targets:
        color_key = key_for_target[target]
        chunk = _resolve_one_target(
            catalog,
            state.map_id,
            target,
            origin,
            color=colors.get(color_key, "#cc3099"),
            track_key=color_key,
        )
        _absorb_markers(
            chunk,
            budget=per_target,
            meta=meta,
            categories=state.categories,
            keep_loose=True,
            locked_only=state.locked_only,
            seen=seen,
            out=out,
        )

    return out[:limit]
