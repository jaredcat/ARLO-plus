"""MetaForge topside map-condition schedule (active + upcoming)."""

from __future__ import annotations

import contextlib
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime

from arc_helper.config import APP_DIR
from arc_helper.config import DATA_DIR
from arc_helper.config import get_settings

logger = logging.getLogger("arc_helper")

METAFORGE_EVENTS_URL = "https://metaforge.app/api/arc-raiders/events-schedule"
CACHE_PATH = DATA_DIR / "events-schedule.json"
REFRESH_INTERVAL_S = 300.0
REQUEST_TIMEOUT_S = 15.0

# MetaForge /events-schedule ?region= values
KNOWN_EVENTS_REGIONS = frozenset(
    {"europe", "north-america", "brazil", "east-asia", "oceania"}
)
_AUTO_REGION_TOKENS = frozenset({"", "auto", "default", "system", "tz", "timezone"})

# IANA prefixes / keys → MetaForge region (first match wins; order matters).
_TZ_REGION_RULES: tuple[tuple[str, str], ...] = (
    # Brazil / South America matchmaking
    ("America/Sao_Paulo", "brazil"),
    ("America/Fortaleza", "brazil"),
    ("America/Recife", "brazil"),
    ("America/Bahia", "brazil"),
    ("America/Belem", "brazil"),
    ("America/Manaus", "brazil"),
    ("America/Campo_Grande", "brazil"),
    ("America/Cuiaba", "brazil"),
    ("America/Santarem", "brazil"),
    ("America/Porto_Velho", "brazil"),
    ("America/Boa_Vista", "brazil"),
    ("America/Rio_Branco", "brazil"),
    ("America/Maceio", "brazil"),
    ("America/Noronha", "brazil"),
    ("America/Araguaina", "brazil"),
    ("America/Argentina/", "brazil"),
    ("America/Santiago", "brazil"),
    ("America/Punta_Arenas", "brazil"),
    ("America/Bogota", "brazil"),
    ("America/Lima", "brazil"),
    ("America/Caracas", "brazil"),
    ("America/Guayaquil", "brazil"),
    ("America/Asuncion", "brazil"),
    ("America/La_Paz", "brazil"),
    ("America/Montevideo", "brazil"),
    ("America/Cayenne", "brazil"),
    ("America/Paramaribo", "brazil"),
    # Oceania
    ("Australia/", "oceania"),
    ("Pacific/Auckland", "oceania"),
    ("Pacific/Chatham", "oceania"),
    ("Pacific/Fiji", "oceania"),
    ("Pacific/Guam", "oceania"),
    ("Pacific/Saipan", "oceania"),
    ("Pacific/Port_Moresby", "oceania"),
    ("Pacific/Noumea", "oceania"),
    ("Pacific/Efate", "oceania"),
    ("Pacific/Tongatapu", "oceania"),
    ("Pacific/Apia", "oceania"),
    # East / SE Asia
    ("Asia/Tokyo", "east-asia"),
    ("Asia/Seoul", "east-asia"),
    ("Asia/Shanghai", "east-asia"),
    ("Asia/Hong_Kong", "east-asia"),
    ("Asia/Taipei", "east-asia"),
    ("Asia/Singapore", "east-asia"),
    ("Asia/Manila", "east-asia"),
    ("Asia/Bangkok", "east-asia"),
    ("Asia/Jakarta", "east-asia"),
    ("Asia/Makassar", "east-asia"),
    ("Asia/Jayapura", "east-asia"),
    ("Asia/Kuala_Lumpur", "east-asia"),
    ("Asia/Ho_Chi_Minh", "east-asia"),
    ("Asia/Phnom_Penh", "east-asia"),
    ("Asia/Vientiane", "east-asia"),
    ("Asia/Yangon", "east-asia"),
    ("Asia/Dhaka", "east-asia"),
    ("Asia/Kolkata", "east-asia"),
    ("Asia/Colombo", "east-asia"),
    ("Asia/Kathmandu", "east-asia"),
    # Middle East → Europe queues
    ("Asia/Dubai", "europe"),
    ("Asia/Muscat", "europe"),
    ("Asia/Riyadh", "europe"),
    ("Asia/Kuwait", "europe"),
    ("Asia/Qatar", "europe"),
    ("Asia/Bahrain", "europe"),
    ("Asia/Jerusalem", "europe"),
    ("Asia/Tel_Aviv", "europe"),
    ("Asia/Gaza", "europe"),
    ("Asia/Hebron", "europe"),
    ("Asia/Amman", "europe"),
    ("Asia/Beirut", "europe"),
    ("Asia/Damascus", "europe"),
    ("Asia/Baghdad", "europe"),
    ("Asia/Tehran", "europe"),
    ("Asia/Istanbul", "europe"),
    # Continents / broad
    ("America/", "north-america"),
    ("US/", "north-america"),
    ("Canada/", "north-america"),
    ("Mexico/", "north-america"),
    ("Pacific/Honolulu", "north-america"),
    ("Pacific/Johnston", "north-america"),
    ("Europe/", "europe"),
    ("Atlantic/", "europe"),
    ("Africa/", "europe"),
    ("Arctic/", "europe"),
    ("Asia/", "east-asia"),
    ("Pacific/", "oceania"),
)


# UTC-offset bands (hours) when IANA zone key is unavailable.
_TZ_OFFSET_NA_WEST = -12.0
_TZ_OFFSET_BRAZIL = -3.5
_TZ_OFFSET_EUROPE = -2.0
_TZ_OFFSET_ASIA = 5.0
_TZ_OFFSET_OCEANIA = 10.0


def local_timezone_key() -> str:
    """Best-effort IANA timezone key for the host (e.g. America/Los_Angeles)."""
    try:
        info = datetime.now().astimezone().tzinfo
        key = getattr(info, "key", None)
        if key:
            return str(key)
    except Exception as e:  # ruff: ignore[blind-except]
        logger.debug("local timezone key unavailable: %s", e)
    return ""


def _region_for_tz_key(key: str) -> str | None:
    """First matching IANA prefix, or None when the key is unknown."""
    for needle, region in _TZ_REGION_RULES:
        if key == needle or key.startswith(needle):
            return region
    return None


def _region_from_utc_offset(hours: float) -> str:
    """MetaForge region for a UTC offset in hours."""
    if _TZ_OFFSET_NA_WEST <= hours < _TZ_OFFSET_BRAZIL:
        return "north-america"
    if _TZ_OFFSET_BRAZIL <= hours < _TZ_OFFSET_EUROPE:
        return "brazil"
    if _TZ_OFFSET_EUROPE <= hours < _TZ_OFFSET_ASIA:
        return "europe"
    if _TZ_OFFSET_ASIA <= hours < _TZ_OFFSET_OCEANIA:
        return "east-asia"
    return "oceania"


def _local_utc_offset_hours() -> float | None:
    """Host UTC offset in hours, or None when it cannot be read."""
    try:
        offset = datetime.now().astimezone().utcoffset()
    except Exception as e:  # ruff: ignore[blind-except]
        logger.debug("timezone offset fallback failed: %s", e)
        return None
    if offset is None:
        return None
    return offset.total_seconds() / 3600.0


def guess_events_region_from_timezone(tz_key: str | None = None) -> str:
    """Map host timezone → MetaForge events-schedule region slug."""
    key = (tz_key if tz_key is not None else local_timezone_key()).strip()
    if key:
        region = _region_for_tz_key(key)
        if region is not None:
            return region
    # Offset-only fallback when the zone has no IANA key (rare).
    hours = _local_utc_offset_hours()
    if hours is None:
        return "north-america"
    return _region_from_utc_offset(hours)


def resolve_events_region(explicit: str | None = None) -> str:
    """Pick schedule region: explicit arg → EVENTS_REGION → system timezone.

    ``auto`` / empty ``EVENTS_REGION`` uses the host timezone (no geolocation).
    Destinations OCR should pass the live region as ``explicit`` when available.
    """
    if explicit is not None:
        raw = explicit.strip().lower()
    else:
        raw = (get_settings().events.region or "").strip().lower()
    if raw not in _AUTO_REGION_TOKENS:
        return raw
    guessed = guess_events_region_from_timezone()
    tz = local_timezone_key() or "offset"
    logger.debug("events region auto → %s (tz=%s)", guessed, tz)
    return guessed


@dataclass(frozen=True)
class ScheduleEvent:
    name: str
    map_name: str
    icon: str
    start_ms: int
    end_ms: int

    @property
    def is_active(self) -> bool:
        now = int(time.time() * 1000)
        return self.start_ms <= now < self.end_ms

    @property
    def is_upcoming(self) -> bool:
        return self.start_ms > int(time.time() * 1000)

    def seconds_to_end(self) -> float:
        return max(0.0, (self.end_ms / 1000.0) - time.time())

    def seconds_to_start(self) -> float:
        return max(0.0, (self.start_ms / 1000.0) - time.time())


@dataclass
class ScheduleSnapshot:
    region: str
    cached_at_ms: int
    events: list[ScheduleEvent]
    fetched_at: float


_lock = threading.Lock()
_cache: ScheduleSnapshot | None = None
_inflight = False


def _parse_payload(payload: dict) -> ScheduleSnapshot:
    events: list[ScheduleEvent] = []
    for row in payload.get("data") or []:
        try:
            events.append(
                ScheduleEvent(
                    name=str(row.get("name") or "").strip(),
                    map_name=str(row.get("map") or "").strip(),
                    icon=str(row.get("icon") or "").strip(),
                    start_ms=int(row["startTime"]),
                    end_ms=int(row["endTime"]),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    events.sort(key=lambda e: (e.start_ms, e.map_name, e.name))
    return ScheduleSnapshot(
        region=str(payload.get("region") or "").strip() or "unknown",
        cached_at_ms=int(payload.get("cachedAt") or 0),
        events=events,
        fetched_at=time.time(),
    )


def _load_disk_cache() -> ScheduleSnapshot | None:
    path = CACHE_PATH
    if not path.is_file():
        return None
    try:
        with path.open(encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            return None
        snap = _parse_payload(payload)
    except (OSError, TypeError, ValueError) as e:
        logger.debug("events-schedule disk cache unreadable: %s", e)
        return None
    # Prefer mtime as fetched_at when present.
    with contextlib.suppress(OSError):
        snap.fetched_at = path.stat().st_mtime
    return snap


def _write_disk_cache(payload: dict) -> None:
    path = CACHE_PATH
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f)
        tmp.replace(path)
    except OSError as e:
        logger.debug("events-schedule disk cache write failed: %s", e)


def _memory_schedule_is_fresh(region: str, *, force: bool) -> ScheduleSnapshot | None:
    """In-memory snapshot for ``region`` when it is still inside the refresh window."""
    if _cache is None or _cache.region != region:
        return None
    age = time.time() - _cache.fetched_at
    if force or age >= REFRESH_INTERVAL_S:
        return None
    return _cache


def _adopt_disk_schedule(region: str, *, force: bool) -> ScheduleSnapshot | None:
    """Store a same-region disk snapshot. Return it only when it is still fresh."""
    global _cache  # ruff: ignore[global-statement]
    disk = _load_disk_cache()
    if disk is None or disk.region != region:
        return None
    _cache = disk
    if force or time.time() - disk.fetched_at >= REFRESH_INTERVAL_S:
        return None
    return disk


def _cached_schedule(
    region: str, *, force: bool
) -> tuple[bool, ScheduleSnapshot | None]:
    """Under the lock: ``(True, snap)`` to return, else a fetch has been started.

    ``snap`` may be None when another fetch is already in flight.
    """
    global _inflight  # ruff: ignore[global-statement]
    fresh = _memory_schedule_is_fresh(region, force=force)
    if fresh is not None:
        return True, fresh
    # Disk is only a seed when nothing is in memory yet.
    if _cache is None:
        disk = _adopt_disk_schedule(region, force=force)
        if disk is not None:
            return True, disk
    if _inflight and not force:
        return True, _cache
    _inflight = True
    return False, None


def _download_events_schedule(region: str) -> dict | None:
    """GET the MetaForge schedule. None on network or parse failure."""
    url = f"{METAFORGE_EVENTS_URL}?{urllib.parse.urlencode({'region': region})}"
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": f"ARLO/{APP_DIR.name}",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            raw = resp.read().decode("utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            _write_disk_cache(data)
            return data
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("events-schedule fetch failed: %s", e)
    return None


def fetch_events_schedule(
    *, region: str | None = None, force: bool = False
) -> ScheduleSnapshot | None:
    """Return cached schedule, refreshing from MetaForge when stale.

    Safe to call from a worker thread. Never raises for network errors.
    """
    # Process-wide schedule cache (same pattern as screen backend singleton).
    global _cache, _inflight  # ruff: ignore[global-statement]
    region = resolve_events_region(region)

    with _lock:
        ready, cached = _cached_schedule(region, force=force)
        if ready:
            return cached

    payload = _download_events_schedule(region)
    with _lock:
        _inflight = False
        if payload is not None:
            _cache = _parse_payload(payload)
        return _cache


def _map_key(name: str) -> str:
    return re.sub(r"\s+", "", (name or "").lower())


# Per-condition accent colors for the Event Timer HUD (readable on BG_DARK).
_EVENT_TYPE_COLORS: dict[str, str] = {
    # Weather / storms — cool cyan-blue
    "cold snap": "#7dd3fc",
    "hurricane": "#38bdf8",
    "electromagnetic storm": "#22d3ee",
    # Night — violet
    "night raid": "#c4b5fd",
    # Boss / ARC threat — warm coral–amber
    "matriarch": "#fb7185",
    "harvester": "#fb923c",
    "arc frigate": "#f97316",
    # Loot / POI — gold
    "uncovered caches": "#fbbf24",
    "launch tower loot": "#f59e0b",
    "hidden bunker": "#eab308",
    "husk graveyard": "#d4a017",
    "bird city": "#f0c14a",
    # Access / control — teal
    "locked gate": "#2dd4bf",
    "redirection": "#14b8a6",
    "close scrutiny": "#5eead4",
    # Calm / flora — soft green
    "lush blooms": "#86efac",
    "ceasefire": "#4ade80",
    "prospecting probes": "#a3e635",
}
_EVENT_TYPE_FALLBACK = "#94a3b8"


def event_type_color(name: str) -> str:
    """Hex accent for a map-condition name (stable, case-insensitive)."""
    key = re.sub(r"\s+", " ", (name or "").strip().lower())
    if key in _EVENT_TYPE_COLORS:
        return _EVENT_TYPE_COLORS[key]
    # Partial match for OCR / API drift (e.g. "ARC Frigate Debris").
    for needle, color in _EVENT_TYPE_COLORS.items():
        if needle in key or key in needle:
            return color
    return _EVENT_TYPE_FALLBACK


UPCOMING_WINDOW_S = 12 * 3600


def events_for_map(
    snap: ScheduleSnapshot | None,
    map_name: str,
) -> list[ScheduleEvent]:
    """All schedule rows for a MetaForge map label (e.g. ``Dam``, ``Spaceport``)."""
    if snap is None or not map_name:
        return []
    key = _map_key(map_name)
    return [
        e
        for e in snap.events
        if _map_key(e.map_name) == key or key in _map_key(e.map_name)
    ]


def active_and_upcoming(
    snap: ScheduleSnapshot | None,
    *,
    map_name: str | None = None,
    upcoming_within_s: float = UPCOMING_WINDOW_S,
    # Kept for callers/tests; overview no longer caps per map (grouping is by event).
    per_map_upcoming: int | None = None,
) -> tuple[list[ScheduleEvent], list[ScheduleEvent]]:
    """Split into currently active events and upcoming within the time window.

    When ``map_name`` is set, only that map's rows are considered. Otherwise
    every upcoming row inside ``upcoming_within_s`` is returned (HUD groups
    by event name and keeps the soonest occurrence per map).
    """
    if snap is None:
        return [], []
    pool = events_for_map(snap, map_name) if map_name else list(snap.events)
    active = [e for e in pool if e.is_active]
    upcoming: list[ScheduleEvent] = []
    for e in pool:
        if not e.is_upcoming:
            continue
        if e.seconds_to_start() > upcoming_within_s:
            continue
        upcoming.append(e)
    if map_name is not None and per_map_upcoming is not None:
        upcoming = upcoming[: max(0, per_map_upcoming)]
    return active, upcoming


def soonest_per_map(events: list[ScheduleEvent]) -> list[ScheduleEvent]:
    """Keep the earliest start (active/upcoming) for each map label."""
    best: dict[str, ScheduleEvent] = {}
    for e in events:
        key = _map_key(e.map_name) or e.map_name.lower()
        prev = best.get(key)
        if prev is None or e.start_ms < prev.start_ms:
            best[key] = e
    return sorted(best.values(), key=lambda e: (e.start_ms, e.map_name))


def group_by_event_name(
    events: list[ScheduleEvent],
    *,
    upcoming: bool,
) -> list[tuple[str, list[ScheduleEvent]]]:
    """Group rows by condition name; groups ordered by soonest time.

    Within each group, only the soonest occurrence per map is kept so a 12h
    window does not repeat the same map every rotation.
    """
    buckets: dict[str, list[ScheduleEvent]] = {}
    for e in events:
        buckets.setdefault(e.name, []).append(e)
    grouped: list[tuple[str, list[ScheduleEvent]]] = []
    for name, rows in buckets.items():
        maps = soonest_per_map(rows)
        if upcoming:
            maps = sorted(maps, key=lambda e: (e.start_ms, e.map_name))
        else:
            maps = sorted(maps, key=lambda e: (e.end_ms, e.map_name))
        grouped.append((name, maps))
    if upcoming:
        grouped.sort(key=lambda g: (g[1][0].start_ms, g[0]))
    else:
        grouped.sort(key=lambda g: (g[1][0].end_ms, g[0]))
    return grouped


def format_countdown(seconds: float) -> str:
    """Countdown ``MM:SS`` under 1h, else ``HH:MM:SS`` (zero-padded fields).

    No leading ``00:`` hours. Digits are painted in fixed cells and flush-right
    so length changes at the 1h boundary do not jitter the column.
    """
    secs = max(0, int(seconds))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"
