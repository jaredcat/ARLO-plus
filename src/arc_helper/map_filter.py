"""Shared map search/filter state for config window + in-game pin overlay."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field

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


@dataclass
class MapFilterState:
    """Search + category filters shared by MapWindow and in-game pins."""

    map_id: str = MapId.DAM
    search: str = ""
    # Canonical item names being tracked (order preserved, deduped on write).
    targets: list[str] = field(default_factory=list)
    categories: set[str] = field(default_factory=lambda: set(CATEGORIES))
    locked_only: bool = False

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


def _resolve_one_target(
    catalog: MapCatalog,
    map_id: str,
    target: str,
    origin: tuple[float, float] | None,
    *,
    color: str,
    track_key: str,
) -> list[MapMarker]:
    ref = (
        catalog.resolve_item_ref(target, network=False)
        if hasattr(catalog, "resolve_item_ref")
        else None
    )
    item_needle = ref[1] if ref else target
    markers = catalog.markers_for_item(map_id, item_needle, origin=origin, limit=None)
    return _tag_markers(markers, track_key=track_key, color=color)


def _resolve_free_text(
    catalog: MapCatalog,
    map_id: str,
    search: str,
    origin: tuple[float, float] | None,
) -> list[MapMarker]:
    """One-off marker-name search (not a tracked target)."""
    ref = (
        catalog.resolve_item_ref(search, network=False)
        if hasattr(catalog, "resolve_item_ref")
        else None
    )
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


def resolve_markers(
    catalog: MapCatalog,
    state: MapFilterState,
    *,
    origin: tuple[float, float] | None = None,
    limit: int = INGAME_PIN_CAP,
    meta: MapMeta | None = None,
) -> list[MapMarker]:
    """Query markers for F8 preview and the in-game overlay.

    With targets and/or free-text search: loose spawn clusters + loot-area tags,
    plus free-text name hits. Category checkboxes post-filter the result (loose
    clusters always kept while any target is tracked). Pin budget is split
    across targets so the first item does not eat the whole cap.

    With neither: a capped sample of the checked categories.
    """
    map_id = state.map_id
    search = (state.search or "").strip() or None
    targets = [t.strip() for t in state.targets if (t or "").strip()]

    if not search and not targets:
        markers = catalog.query_markers(
            map_id,
            categories=state.categories or None,
            behind_locked_only=state.locked_only,
            origin=origin,
            limit=None,
        )
        return _sample(_on_basemap_filter(markers, meta), limit)

    # Color assignment for tracked targets (deterministic + collision nudge).
    color_keys: list[str] = []
    key_for_target: dict[str, str] = {}
    for t in targets:
        ref = (
            catalog.resolve_item_ref(t, network=False)
            if hasattr(catalog, "resolve_item_ref")
            else None
        )
        iid = ref[0] if ref else None
        cname = ref[1] if ref else t
        ck = target_color_key(iid, cname)
        key_for_target[t] = ck
        if ck not in color_keys:
            color_keys.append(ck)
    colors = assign_target_colors(color_keys)

    # When both targets and free-text exist, free-text shares residual budget.
    per_target = max(1, limit // max(1, len(targets))) if targets else 0

    out: list[MapMarker] = []
    seen: set[str] = set()

    def _absorb(chunk: list[MapMarker], budget: int) -> None:
        chunk = _on_basemap_filter(chunk, meta)
        chunk = _category_post_filter(
            chunk, state.categories, keep_loose=bool(targets)
        )
        if state.locked_only:
            chunk = [m for m in chunk if m.behind_locked_door]
        # Prefer markers not already taken, then sample within budget.
        fresh = [m for m in chunk if m.id not in seen]
        picked = _sample(fresh, budget)
        for m in picked:
            seen.add(m.id)
            out.append(m)

    for t in targets:
        ck = key_for_target[t]
        color = colors.get(ck, "#cc3099")
        chunk = _resolve_one_target(
            catalog, map_id, t, origin, color=color, track_key=ck
        )
        _absorb(chunk, per_target)

    if search:
        remaining = max(1, limit - len(out))
        # If only free-text (no targets), use full limit; else residual.
        budget = limit if not targets else remaining
        chunk = _resolve_free_text(catalog, map_id, search, origin)
        # Free-text pins keep category colors (no track_key).
        _absorb(chunk, budget)

    return out[:limit]
