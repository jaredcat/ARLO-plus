"""Unit tests for events-schedule parsing and topside chrome heuristics."""

from __future__ import annotations

from arc_helper.events_schedule import _parse_payload
from arc_helper.events_schedule import active_and_upcoming
from arc_helper.events_schedule import format_countdown
from arc_helper.map_sync import MapSyncEngine


def test_parse_and_split_active_upcoming(monkeypatch):
    now_ms = 1_000_000_000_000
    monkeypatch.setattr(
        "arc_helper.events_schedule.time.time", lambda: now_ms / 1000.0
    )
    payload = {
        "region": "europe",
        "cachedAt": now_ms,
        "data": [
            {
                "name": "Harvester",
                "map": "Dam",
                "icon": "",
                "startTime": now_ms - 60_000,
                "endTime": now_ms + 3_600_000,
            },
            {
                "name": "Night Raid",
                "map": "Spaceport",
                "icon": "",
                "startTime": now_ms + 3_600_000,
                "endTime": now_ms + 7_200_000,
            },
            {
                "name": "Cold Snap",
                "map": "Dam",
                "icon": "",
                "startTime": now_ms + 7_200_000,
                "endTime": now_ms + 10_800_000,
            },
        ],
    }
    snap = _parse_payload(payload)
    assert snap.region == "europe"
    assert len(snap.events) == 3
    active, upcoming = active_and_upcoming(snap)
    assert len(active) == 1
    assert active[0].name == "Harvester"
    # All upcoming inside the 12h window (both maps).
    assert {e.map_name for e in upcoming} == {"Spaceport", "Dam"}
    assert format_countdown(125) == "02:05"
    assert format_countdown(3725) == "01:02:05"
    assert format_countdown(5) == "00:05"
    assert format_countdown(3599) == "59:59"
    assert len(format_countdown(5)) == 5
    assert len(format_countdown(3725)) == 8


def test_group_by_event_name_soonest_per_map(monkeypatch):
    from arc_helper.events_schedule import group_by_event_name

    now_ms = 1_700_000_000_000
    monkeypatch.setattr(
        "arc_helper.events_schedule.time.time", lambda: now_ms / 1000.0
    )
    payload = {
        "region": "north-america",
        "cachedAt": now_ms,
        "data": [
            {
                "name": "Harvester",
                "map": "Dam",
                "icon": "",
                "startTime": now_ms + 3_600_000,
                "endTime": now_ms + 7_200_000,
            },
            {
                "name": "Harvester",
                "map": "Dam",
                "icon": "",
                "startTime": now_ms + 14_400_000,
                "endTime": now_ms + 18_000_000,
            },
            {
                "name": "Harvester",
                "map": "Spaceport",
                "icon": "",
                "startTime": now_ms + 7_200_000,
                "endTime": now_ms + 10_800_000,
            },
            {
                "name": "Cold Snap",
                "map": "Blue Gate",
                "icon": "",
                "startTime": now_ms + 1_800_000,
                "endTime": now_ms + 5_400_000,
            },
        ],
    }
    snap = _parse_payload(payload)
    _, upcoming = active_and_upcoming(snap)
    groups = group_by_event_name(upcoming, upcoming=True)
    assert [name for name, _ in groups] == ["Cold Snap", "Harvester"]
    harvester_maps = groups[1][1]
    assert [e.map_name for e in harvester_maps] == ["Dam", "Spaceport"]
    # Soonest Dam Harvester, not the later rotation.
    assert harvester_maps[0].start_ms == now_ms + 3_600_000


def test_topside_chrome_heuristics():
    assert MapSyncEngine._looks_like_destinations_title("DESTINATIONS")
    assert MapSyncEngine._looks_like_destinations_title("ESTINATIONS")  # pill clip
    assert MapSyncEngine._looks_like_destinations_title("DESTINATI0NS")
    assert MapSyncEngine._looks_like_topside_select("DESTINATIONS")
    assert MapSyncEngine._looks_like_topside_select("LOCATIONLISTNORTHAMERICA")
    assert MapSyncEngine._looks_like_topside_select("REGIONEUROPE")
    assert MapSyncEngine._looks_like_topside_select("MAPCONDITIONS")
    assert MapSyncEngine._looks_like_topside_select(
        "HARVESTERDAMSPACEPORTBURIEDCITY"
    )
    assert not MapSyncEngine._looks_like_topside_select("PLACEWAYPOINTZOOM")
    assert not MapSyncEngine._looks_like_topside_select("")
    assert not MapSyncEngine._looks_like_destinations_title("INVENTORY")
    # Singular DESTINATION alone (right panel) is not the header.
    assert not MapSyncEngine._looks_like_destinations_title("DESTINATIONSPACEPORT")


def test_map_chrome_ignores_pan_zoom_alone():
    assert not MapSyncEngine._looks_like_map_chrome("PANZOOM")
    assert MapSyncEngine._looks_like_map_chrome("PLACEWAYPOINT")
    assert MapSyncEngine._looks_like_map_chrome("SWITCHLAYER")


def test_identify_condition_and_schedule_map():
    from arc_helper.map_sync import MapSyncEngine
    from arc_helper.map_sync import identify_condition_from_ocr
    from arc_helper.map_sync import identify_map_from_ocr
    from arc_helper.map_sync import identify_region_from_ocr
    from arc_helper.map_sync import schedule_map_label

    assert identify_condition_from_ocr(
        "SPACEPORT ELECTROMAGNETIC STORM SELECT DESTINATION"
    ) == "Electromagnetic Storm"
    assert identify_map_from_ocr("DESTINATION STELLA MONTIS") == "stella-montis"
    assert schedule_map_label("spaceport", "Spaceport") == "Spaceport"
    assert schedule_map_label("dam", "") == "Dam"
    assert identify_region_from_ocr("LOCATION LIST NORTH AMERICA") == "north-america"
    assert identify_region_from_ocr("EUROPE") == "europe"
    assert identify_region_from_ocr("EAST ASIA") == "east-asia"
    # Condition card: small map + large modifier (not the other way around).
    map_id, map_label, condition = MapSyncEngine._parse_destinations_card_text(
        "SPACEPORT\nHARVESTER\nA mysterious harvesting machine"
    )
    assert map_id == "spaceport"
    assert map_label == "Spaceport"
    assert condition == "Harvester"
    map_id2, map_label2, condition2 = MapSyncEngine._parse_destinations_card_text(
        "THE BLUE GATE\nA steadfast symbol"
    )
    assert map_id2 == "blue-gate"
    assert map_label2
    assert not condition2


def test_destinations_card_chrome_heuristics():
    """Corkboard labels parse as maps if ungated — chrome gate prevents focus."""
    _id, label, cond = MapSyncEngine._parse_destinations_card_text("PRACTICE RANGE")
    assert label == "Practice Range"
    assert not cond
    map_id, label2, cond2 = MapSyncEngine._parse_destinations_card_text(
        "DAM BATTLEGROUNDS"
    )
    assert map_id == "dam"
    assert label2
    assert not cond2


def test_event_type_colors():
    from arc_helper.events_schedule import event_type_color

    assert event_type_color("Electromagnetic Storm") == event_type_color(
        "electromagnetic storm"
    )
    assert event_type_color("Night Raid") != event_type_color("Harvester")
    assert event_type_color("Cold Snap").startswith("#")
    assert event_type_color("Totally Unknown Event").startswith("#")


def test_guess_events_region_from_timezone():
    from arc_helper.events_schedule import guess_events_region_from_timezone
    from arc_helper.events_schedule import resolve_events_region

    assert guess_events_region_from_timezone("America/Los_Angeles") == "north-america"
    assert guess_events_region_from_timezone("America/New_York") == "north-america"
    assert guess_events_region_from_timezone("America/Sao_Paulo") == "brazil"
    assert guess_events_region_from_timezone("America/Argentina/Buenos_Aires") == "brazil"
    assert guess_events_region_from_timezone("Europe/Berlin") == "europe"
    assert guess_events_region_from_timezone("Asia/Tokyo") == "east-asia"
    assert guess_events_region_from_timezone("Australia/Sydney") == "oceania"
    assert guess_events_region_from_timezone("Asia/Dubai") == "europe"
    assert resolve_events_region("north-america") == "north-america"
    assert resolve_events_region("auto") in {
        "europe",
        "north-america",
        "brazil",
        "east-asia",
        "oceania",
    }


def test_active_upcoming_filter_by_map(monkeypatch):
    now_ms = 2_000_000_000_000
    monkeypatch.setattr(
        "arc_helper.events_schedule.time.time", lambda: now_ms / 1000.0
    )
    payload = {
        "region": "north-america",
        "cachedAt": now_ms,
        "data": [
            {
                "name": "Electromagnetic Storm",
                "map": "Spaceport",
                "icon": "",
                "startTime": now_ms - 10_000,
                "endTime": now_ms + 3_600_000,
            },
            {
                "name": "Harvester",
                "map": "Dam",
                "icon": "",
                "startTime": now_ms - 10_000,
                "endTime": now_ms + 3_600_000,
            },
            {
                "name": "Night Raid",
                "map": "Spaceport",
                "icon": "",
                "startTime": now_ms + 3_600_000,
                "endTime": now_ms + 7_200_000,
            },
        ],
    }
    snap = _parse_payload(payload)
    active, upcoming = active_and_upcoming(snap, map_name="Spaceport")
    assert len(active) == 1
    assert active[0].name == "Electromagnetic Storm"
    assert len(upcoming) == 1
    assert upcoming[0].name == "Night Raid"
