"""
ARLO - Main Application.
Coordinates OCR scanning and overlay display.
"""

import os
import queue
import signal
import sys
import threading
import time
import traceback
from contextlib import suppress
from dataclasses import dataclass
from dataclasses import field
from enum import Enum
from enum import auto
from pathlib import Path
from threading import ExceptHookArgs
from threading import Thread
from types import TracebackType
from typing import ClassVar

import numpy as np
from dotenv import load_dotenv
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from PySide6.QtWidgets import QWidget

from arc_helper.config import APP_DIR
from arc_helper.config import Settings
from arc_helper.config import SettingsManager
from arc_helper.config import get_settings
from arc_helper.config import logger
from arc_helper.database import Database
from arc_helper.database import Item
from arc_helper.database import get_database
from arc_helper.database import names_match
from arc_helper.hotkey import HotkeyMonitor
from arc_helper.hotkey import TapHotkeyMonitor
from arc_helper.hotkey import get_hotkey_monitor
from arc_helper.hotkey import get_map_find_tap_monitor
from arc_helper.hotkey import get_map_tap_monitor
from arc_helper.map_data import MapMarker
from arc_helper.map_data import MapMeta
from arc_helper.map_data import get_map_catalog
from arc_helper.map_filter import MapFilterState
from arc_helper.map_filter import resolve_markers
from arc_helper.map_sync import MapSyncEngine
from arc_helper.map_sync import ViewportRegistration
from arc_helper.map_sync import capture_map_thumb
from arc_helper.map_sync import latlng_to_screen
from arc_helper.map_sync import thumbs_differ
from arc_helper.ocr import OCREngine
from arc_helper.ocr import OCREngineManager
from arc_helper.ocr import get_ocr_engine
from arc_helper.progress import ProgressProfile
from arc_helper.progress import apply_progress
from arc_helper.progress import load_progress
from arc_helper.progress_import_server import IMPORT_HOST
from arc_helper.progress_import_server import IMPORT_PORT
from arc_helper.progress_import_server import account_sync_last_synced_at
from arc_helper.progress_import_server import account_sync_mtime
from arc_helper.progress_import_server import format_progress_status
from arc_helper.progress_import_server import parse_synced_at
from arc_helper.progress_import_server import start_import_server
from arc_helper.progress_import_server import stop_import_server
from arc_helper.projects import ProjectCatalog
from arc_helper.projects import get_project_catalog
from arc_helper.quests import QuestCatalog
from arc_helper.quests import get_quest_catalog
from arc_helper.resolution_profiles import get_profile_manager
from arc_helper.screen import FrameUnavailableError
from arc_helper.screen import ScreenCaptureUnavailable
from arc_helper.traders import TraderCatalog
from arc_helper.traders import get_trader_catalog
from arc_helper.ui import InGameMapPins
from arc_helper.ui import MapWindow
from arc_helper.ui import OverlayPin
from arc_helper.ui import OverlayWindow
from arc_helper.ui import StatusWindow
from arc_helper.ui import apply_app_icon
from arc_helper.ui import prepare_qt_env
from arc_helper.ui.event_hud import EventTimerHud
from arc_helper.ui.platform import apply_overlay_flags

# How long the startup / post-import progress flash stays on the status pill.
_PROGRESS_FLASH_MS = 5000
# Brief hold after a background DB update finishes before returning to scanning.
_DB_UPDATE_RESULT_MS = 3500
_DB_UPDATE_STATUS_MAX = 56
_MAP_MISS_STREAK_HINT = 8
_TOPSIDE_OPEN_MISS_LIMIT = 4
# Brief hold of last Destinations focus across card open/close animation OCR.
_DESTINATIONS_SELECTION_MISS_LIMIT = 2
# While the map is open, re-check it this often so the in-game pins hide soon
# after it closes. ``idle_scan_interval`` is tuned for gameplay and is too slow.
_MAP_OPEN_POLL_S = 0.25
# Destinations is menu-only — poll faster than in-raid map for snappier
# focus-card OCR / Event HUD updates (still capped by capture FPS).
_TOPSIDE_OPEN_POLL_S = 0.12
# Consecutive failed map-open probes before leaving map mode. A single OCR
# miss used to drop to idle, where the always-visible INVENTORY tab stole the
# scanner while the map was still open (~1s at ``_MAP_OPEN_POLL_S``).
_MAP_OPEN_MISS_LIMIT = 4
# Pause after a grab with no current frame before trying the scan again.
_NO_FRAME_RETRY_S = 0.25

load_dotenv(Path(__file__).with_name(".env"), override=False)


class ScannerState(Enum):
    """State machine for the scanner."""

    IDLE = auto()  # Scanning for trigger (INVENTORY)
    ACTIVE = auto()  # Inventory detected, scanning tooltip
    PAUSED = auto()  # Temporarily paused
    STOPPED = auto()  # Fully stopped


class DebugOverlay(QWidget):
    """Semi-transparent overlay showing the tooltip capture area."""

    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self.settings = settings
        apply_overlay_flags(self, click_through=True)
        self.setWindowTitle("Capture Area")
        self.setStyleSheet("background: rgba(255,0,0,80);")
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._update_position)
        self._timer.start(50)
        self.show()

    def _update_position(self) -> None:
        with suppress(Exception):
            from arc_helper.ocr import get_cursor_position

            cursor = get_cursor_position()
            x = cursor.x + self.settings.tooltip_capture.offset_x
            y = cursor.y + self.settings.tooltip_capture.offset_y
            w = self.settings.tooltip_capture.width
            h = self.settings.tooltip_capture.height
            self.setGeometry(int(x), int(y), int(w), int(h))

    def teardown(self) -> None:
        """Close the debug overlay (avoid QWidget.destroy override)."""
        self.close()


@dataclass
class ScannerStats:
    """Statistics for the scanner."""

    trigger_scans: int = 0
    tooltip_scans: int = 0
    items_detected: int = 0
    items_found_in_db: int = 0
    last_item: str | None = None
    last_item_time: float = 0


@dataclass
class Scanner:
    """
    Main scanner that coordinates OCR and overlay.

    Uses a two-phase approach:
    1. Low-frequency scan for "INVENTORY" text (trigger)
    2. When triggered, high-frequency scan for item names
    """

    overlay: OverlayWindow
    status: StatusWindow
    root: object | None = None
    db: Database = field(default_factory=get_database)
    state: ScannerState = ScannerState.IDLE
    stats: ScannerStats = field(default_factory=ScannerStats)
    hotkey: HotkeyMonitor = field(default_factory=get_hotkey_monitor)
    # Optional MetaForge/Embark-derived progress; filters finished keep_for uses
    progress: ProgressProfile | None = None
    quest_catalog: QuestCatalog | None = None
    project_catalog: ProjectCatalog | None = None
    trader_catalog: TraderCatalog | None = None

    # UI updates are posted here for the main (GUI) thread to apply. Qt
    # widgets are main-thread only — Application drains this queue on a QTimer.
    ui_queue: "queue.Queue[tuple]" = field(default_factory=queue.Queue)

    # Cooldown tracking
    _last_shown_item: str = ""
    _last_shown_time: float = 0

    # Wayland-only: tolerate flaky INVENTORY / tooltip OCR without remounting
    _wayland_stable: bool = False
    _trigger_miss_streak: int = 0
    # Consecutive scans skipped because the backend had no current frame.
    _no_frame_streak: int = 0
    _TRIGGER_MISS_LIMIT: ClassVar[int] = 2
    _EMPTY_TOOLTIP_DIAG_AT: ClassVar[int] = 10
    _empty_tooltip_streak: int = 0
    # True after we posted map_mode True until a closed probe succeeds.
    _map_idle_active: bool = False
    # Consecutive detect_map_open() misses while latched in map idle mode.
    _map_open_miss_streak: int = 0
    # Topside map-select latch (Event Timer HUD gate).
    _topside_idle_active: bool = False
    _topside_miss_streak: int = 0
    # Sticky focus so a flaky OCR miss does not clear the HUD every tick.
    _destinations_selection_last: object | None = None
    _destinations_selection_miss: int = 0
    _destinations_region_tick: int = 0

    # Hotkey override (Ctrl+Shift to force tooltip scanning)
    _hotkey_override: bool = False

    # True when inventory was detected via trigger_region2 (in-raid)
    _in_raid: bool = False

    # Thread control
    _running: bool = False
    _scan_thread: Thread | None = None

    def start(self) -> None:
        """Start the scanner in a background thread."""
        if self._running:
            return

        self._running = True
        self.state = ScannerState.IDLE
        from arc_helper.screen import get_backend

        self._wayland_stable = get_backend().name == "wayland"
        if self._wayland_stable:
            logger.info(
                "Wayland overlay stability: hide after display time with no item, "
                "trigger miss hysteresis"
            )
        self.hotkey.start()
        self._scan_thread = Thread(target=self._scan_loop, daemon=True)
        self._scan_thread.start()
        logger.info("Scanner started")

    def stop(self) -> None:
        """Stop the scanner."""
        self._running = False
        self.state = ScannerState.STOPPED
        if self._scan_thread:
            self._scan_thread.join(timeout=2.0)
        self.hotkey.stop()
        logger.info("Scanner stopped")

    def pause(self) -> None:
        """Pause scanning."""
        self.state = ScannerState.PAUSED

    def resume(self) -> None:
        """Resume scanning."""
        self.state = ScannerState.IDLE

    def _stay_in_map_mode(self, *, idle_interval: float) -> None:
        """Keep map UI mode; pin registration success/failure does not matter."""
        self._map_idle_active = True
        self._set_capture_live(enabled=True)
        self._update_status("map")
        self.ui_queue.put(("map_mode", True))
        time.sleep(min(_MAP_OPEN_POLL_S, idle_interval))
        self.stats.trigger_scans += 1

    def _stay_in_topside_mode(self, *, idle_interval: float) -> None:
        """Latch Destinations mode for the Event Timer HUD + right-card OCR."""
        self._topside_idle_active = True
        self._set_capture_live(enabled=True)
        self._update_status("topside")
        self.ui_queue.put(("topside_mode", True))
        # Right-side detail card is fixed UI — read selection while latched.
        # Region label is slow-ish; refresh every ~8 focus ticks (~1s).
        self._destinations_region_tick += 1
        include_region = self._destinations_region_tick % 8 == 1
        region_hint = ""
        last = self._destinations_selection_last
        if last is not None:
            region_hint = getattr(last, "region", "") or ""
        try:
            selection = MapSyncEngine.read_destinations_selection(
                include_region=include_region,
                region_hint=region_hint,
            )
            if getattr(selection, "has_selection", False):
                self._destinations_selection_last = selection
                self._destinations_selection_miss = 0
                self.ui_queue.put(("destinations_selection", selection))
            else:
                self._destinations_selection_miss += 1
                # Brief hold for card open/close animation — not for corkboard
                # false positives (those never set has_selection once chrome-gated).
                if (
                    self._destinations_selection_last is None
                    or self._destinations_selection_miss
                    >= _DESTINATIONS_SELECTION_MISS_LIMIT
                ):
                    self._destinations_selection_last = None
                    self.ui_queue.put(("destinations_selection", selection))
        except FrameUnavailableError:
            pass
        except Exception as e:  # ruff: ignore[blind-except]
            logger.debug("Destinations selection OCR failed: %s", e)
        time.sleep(min(_TOPSIDE_OPEN_POLL_S, idle_interval))
        self.stats.trigger_scans += 1

    def _leave_topside_if_needed(self) -> None:
        if not self._topside_idle_active:
            return
        self._topside_idle_active = False
        self._topside_miss_streak = 0
        self._destinations_selection_last = None
        self._destinations_selection_miss = 0
        self._destinations_region_tick = 0
        logger.info("Topside select closed - hiding event HUD")
        self.ui_queue.put(("topside_mode", False))

    def _idle_topside_tick(self, idle_interval: float) -> bool:
        """Handle Destinations for this idle tick. True when the tick is done.

        Checked before in-raid MAP: both screens can show PAN/ZOOM. Fixed chrome
        crops only (title / LOCATION LIST). Latched mode uses the title probe.
        """
        topside_open = MapSyncEngine.detect_topside_select(
            quick=self._topside_idle_active
        )
        if topside_open:
            if self._map_idle_active:
                self._map_idle_active = False
                self._map_open_miss_streak = 0
                self.ui_queue.put(("map_mode", False))
            self._topside_miss_streak = 0
            self._stay_in_topside_mode(idle_interval=idle_interval)
            return True
        if not self._topside_idle_active:
            return False

        self._topside_miss_streak += 1
        if self._topside_miss_streak < _TOPSIDE_OPEN_MISS_LIMIT:
            # Still treat as open — keep focus OCR going through title misses.
            self._stay_in_topside_mode(idle_interval=idle_interval)
            return True
        self._leave_topside_if_needed()
        self._update_status("scanning")
        time.sleep(min(_TOPSIDE_OPEN_POLL_S, idle_interval))
        self.stats.trigger_scans += 1
        return True

    def _idle_map_tick(self, idle_interval: float) -> bool:
        """Handle in-raid MAP chrome. True when the tick is done.

        Wins over the always-visible INVENTORY tab. A latched map stays open
        through flaky misses; viewport registration never reaches this path.
        """
        if MapSyncEngine.detect_map_open():
            self._leave_topside_if_needed()
            self._map_open_miss_streak = 0
            self._stay_in_map_mode(idle_interval=idle_interval)
            return True
        if not self._map_idle_active:
            return False

        self._map_open_miss_streak += 1
        if self._map_open_miss_streak < _MAP_OPEN_MISS_LIMIT:
            self._stay_in_map_mode(idle_interval=idle_interval)
            return True
        self._map_idle_active = False
        self._map_open_miss_streak = 0
        logger.info("MAP UI closed - hiding in-game pins")
        self.ui_queue.put(("map_mode", False))
        self._update_status("scanning")
        # Same tick: don't treat the inactive INVENTORY tab as a new
        # inventory open. Next idle probe can enter inventory if still open.
        time.sleep(min(_MAP_OPEN_POLL_S, idle_interval))
        self.stats.trigger_scans += 1
        return True

    def _idle_inventory_tick(
        self,
        *,
        hotkey_now: bool,
        ocr: OCREngine,
        settings: Settings,
        idle_interval: float,
    ) -> bool:
        """Probe the hotkey or INVENTORY tab. Always returns False."""
        self.ui_queue.put(("map_mode", False))
        self._update_status("scanning")
        if hotkey_now:
            self._activate_hotkey_scan()
        else:
            self._activate_inventory_trigger(ocr, settings, idle_interval)
        self.stats.trigger_scans += 1
        return False

    def _activate_hotkey_scan(self) -> None:
        self._hotkey_override = True
        self._in_raid = False
        self.state = ScannerState.ACTIVE
        self._trigger_miss_streak = 0
        self._set_capture_live(enabled=True)
        self._update_status("hotkey")
        logger.info("Hotkey override - activating tooltip scanner")

    def _activate_inventory_trigger(
        self, ocr: OCREngine, settings: Settings, idle_interval: float
    ) -> None:
        trigger_idx = ocr.check_trigger_which(
            [settings.trigger_region, settings.trigger_region2]
        )
        if trigger_idx is None:
            self._set_capture_live(enabled=False)
            time.sleep(idle_interval)
            return
        # Map chrome already checked above; inventory word alone is OK.
        self._leave_topside_if_needed()
        self._hotkey_override = False
        self._in_raid = trigger_idx == 1  # region2 = in-raid
        self.state = ScannerState.ACTIVE
        self._trigger_miss_streak = 0
        self._set_capture_live(enabled=True)
        self._update_status("active")
        context = "in-raid" if self._in_raid else "menu"
        logger.info("INVENTORY detected (%s) - activating tooltip scanner", context)

    def _idle_phase(
        self, *, hotkey_now: bool, ocr: OCREngine, settings: Settings
    ) -> bool:
        """Handle IDLE phase; return True to ``continue`` the outer loop.

        Menu mode is UI-chrome only:

        - **MAP** — map footer / calibrated MAP pill (``detect_map_open``)
        - **TOPSIDE** — map-select / Play→map picker (``detect_topside_select``)
        - **INVENTORY** — INVENTORY tab trigger, and only when map UI is not open
        - Pin "no match" / failed ORB register never changes this decision
        """
        idle_interval = settings.scan.idle_scan_interval
        if self._idle_topside_tick(idle_interval):
            return True
        if self._idle_map_tick(idle_interval):
            return True
        return self._idle_inventory_tick(
            hotkey_now=hotkey_now,
            ocr=ocr,
            settings=settings,
            idle_interval=idle_interval,
        )

    def _active_check_exit(
        self, *, hotkey_now: bool, ocr: OCREngine, settings: Settings
    ) -> bool:
        """Check whether to leave ACTIVE mode; return True to ``continue``."""
        if self._hotkey_override:
            if not hotkey_now:
                self._hotkey_override = False
                self._enter_idle("Hotkey released - returning to idle")
                return True
        else:
            # Map UI chrome every tick (not pin registration). The inactive
            # INVENTORY tab stays visible on MAP, so map must win here.
            if MapSyncEngine.detect_map_open():
                self._map_open_miss_streak = 0
                self._map_idle_active = True
                self._enter_idle("MAP UI open - leaving inventory scan")
                self.ui_queue.put(("map_mode", True))
                return True
            if self._inventory_closed(ocr, settings):
                self._enter_idle("INVENTORY closed - returning to idle")
                return True
        return False

    def _active_scan_step(self, ocr: OCREngine, settings: Settings) -> None:
        """Perform one tooltip scan in ACTIVE state and sleep the scan interval."""
        item_name = ocr.extract_item_name_at_cursor()
        self.stats.tooltip_scans += 1
        if item_name:
            if self._empty_tooltip_streak:
                logger.info(
                    "Tooltip OCR recovered after %s empty scans: %s",
                    self._empty_tooltip_streak,
                    item_name,
                )
            self._empty_tooltip_streak = 0
            self._handle_detected_item(item_name)
        else:
            self._empty_tooltip_streak += 1
            streak = self._empty_tooltip_streak
            if streak in {1, self._EMPTY_TOOLTIP_DIAG_AT, 30}:
                logger.info(
                    "Tooltip OCR empty (streak=%s) while inventory active",
                    streak,
                )
            if self._wayland_stable and streak == self._EMPTY_TOOLTIP_DIAG_AT:
                self._dump_tooltip_diag(ocr)
            self._handle_empty_tooltip()
        time.sleep(settings.scan.tooltip_scan_interval)

    @staticmethod
    def _dump_tooltip_diag(ocr: OCREngine) -> None:
        """One-shot capture dump when hover OCR stays empty (Wayland debug aid)."""
        try:
            from arc_helper.config import APP_DIR
            from arc_helper.screen import get_backend

            debug_dir = APP_DIR / "debug"
            debug_dir.mkdir(parents=True, exist_ok=True)
            image, cursor = ocr.capture_around_cursor()
            raw_path = debug_dir / "tooltip_miss_raw.png"
            processed = ocr.preprocess_tooltip(image)
            proc_path = debug_dir / "tooltip_miss_processed.png"
            image.save(raw_path)
            processed.save(proc_path)
            age = ""
            backend = get_backend()
            at = float(getattr(backend, "_frame_at", 0.0) or 0.0)
            if at > 0:
                age = f", frame_age={time.monotonic() - at:.2f}s"
            logger.warning(
                "Wrote %s and %s (cursor=%s%s) — check capture region covers the game tooltip",
                raw_path,
                proc_path,
                (cursor.x, cursor.y),
                age,
            )
        except Exception as e:  # ruff: ignore[blind-except]
            logger.warning("Tooltip diag dump failed: %s", e)

    def _scan_tick(self, ocr: OCREngine, settings: Settings) -> bool:
        """One scanner iteration. Return False to stop the loop."""
        if self.state == ScannerState.PAUSED:
            time.sleep(0.1)
            return True
        if self.state == ScannerState.STOPPED:
            return False
        hotkey_now = self.hotkey.is_held()
        if self.state == ScannerState.IDLE:
            self._idle_phase(hotkey_now=hotkey_now, ocr=ocr, settings=settings)
            return True
        if self.state == ScannerState.ACTIVE and not self._active_check_exit(
            hotkey_now=hotkey_now, ocr=ocr, settings=settings
        ):
            self._active_scan_step(ocr, settings)
        return True

    def _scan_loop(self) -> None:
        """Main scanning loop running in background thread."""
        settings = get_settings()
        ocr = get_ocr_engine()

        while self._running:
            try:
                if not self._scan_tick(ocr, settings):
                    break
                if self._no_frame_streak:
                    logger.info(
                        "Screen capture frames are back after %s skipped scans",
                        self._no_frame_streak,
                    )
                    self._no_frame_streak = 0
            except FrameUnavailableError as e:
                # No current frame (stream reconnecting). Skip this scan and
                # keep the state: a missing frame says nothing about whether
                # the inventory or the map is still open.
                self._no_frame_streak += 1
                if self._no_frame_streak == 1:
                    logger.warning(
                        "No screen frame, skipping scans until one arrives: %s", e
                    )
                time.sleep(_NO_FRAME_RETRY_S)
            except ScreenCaptureUnavailable as e:
                # Backend latched a fatal capture error. Keep the loop alive so a
                # later portal reconnect (or manual share re-approve) can recover
                # once grab() succeeds again.
                logger.error(f"Screen capture unavailable: {e}")
                self._update_status("error")
                self.state = ScannerState.IDLE
                time.sleep(2.0)
            except Exception as e:  # ruff: ignore[blind-except]
                logger.error(f"Scanner error: {e}")
                self._update_status("error")
                time.sleep(1.0)  # Back off on error

    def _enter_idle(self, reason: str) -> None:
        """Return to idle. On Wayland, dismiss the sticky overlay explicitly."""
        self.state = ScannerState.IDLE
        self._in_raid = False
        self._trigger_miss_streak = 0
        self._last_shown_item = ""
        # Keep live capture if we are handing off to map mode (caller sets flag).
        if not self._map_idle_active:
            self._set_capture_live(enabled=False)
        if self._wayland_stable:
            self.ui_queue.put(("overlay_hide",))
        self._update_status("scanning")
        logger.info(reason)

    def _set_capture_live(self, *, enabled: bool) -> None:
        """Tell the Wayland backend whether inventory/map scanning is active.

        Currently a hint only: the stream runs all the time at a capped rate.
        """
        if not self._wayland_stable:
            return
        from arc_helper.screen import set_live_capture

        set_live_capture(enabled=enabled)

    def _inventory_closed(self, ocr: OCREngine, settings: Settings) -> bool:
        """True if the INVENTORY trigger is gone.

        On Wayland, a single failed OCR of the trigger word was bouncing
        ACTIVE↔IDLE and flickering the popup. Require consecutive misses.
        X11/Windows keep the original one-miss behavior.

        Also refreshes ``_in_raid`` from which trigger region still matches.
        """
        regions = [settings.trigger_region, settings.trigger_region2]
        trigger_idx = ocr.check_trigger_which(regions)
        if trigger_idx is not None:
            self._trigger_miss_streak = 0
            self._in_raid = trigger_idx == 1
            return False

        if not self._wayland_stable:
            self._in_raid = False
            return True

        self._trigger_miss_streak += 1
        if self._trigger_miss_streak >= self._TRIGGER_MISS_LIMIT:
            self._in_raid = False
            return True
        return False

    def _handle_empty_tooltip(self) -> None:
        """No item under the cursor.

        On Wayland a single empty read is not an item change, so the popup
        stays through brief OCR misses. Once the gap reaches
        ``OVERLAY_DISPLAY_TIME``, hide it — including after leaving the game,
        when the inventory trigger can still false-match.
        """
        if not (self._wayland_stable and self._last_shown_item):
            return
        settings = get_settings()
        if time.time() - self._last_shown_time >= settings.overlay.display_time:
            self._last_shown_item = ""
            self.ui_queue.put(("overlay_hide",))
            return
        self.ui_queue.put(("overlay_keep",))

    def _handle_detected_item(self, item_name: str) -> None:
        """Handle a detected item name."""
        settings = get_settings()
        current_time = time.time()

        # Wayland: same item (OCR-tolerant) → heartbeat only, no remount.
        # Also bypasses cooldown so a short DISPLAY_TIME cannot dismiss us.
        if (
            self._wayland_stable
            and self._last_shown_item
            and names_match(item_name, self._last_shown_item)
        ):
            self.ui_queue.put(("overlay_keep",))
            self._last_shown_time = current_time
            return

        # Check cooldown - don't spam the same item
        if (
            item_name == self._last_shown_item
            and current_time - self._last_shown_time < settings.overlay.cooldown
        ):
            return

        self.stats.items_detected += 1
        self.stats.last_item = item_name
        self.stats.last_item_time = current_time

        # Look up in database, then strip finished quest/workshop/project uses
        recommendation = self.db.lookup(item_name)
        if recommendation is not None:
            recommendation = apply_progress(
                recommendation,
                self.progress,
                self.quest_catalog,
                self.project_catalog,
                self.trader_catalog,
            )

        if recommendation:
            self.stats.items_found_in_db += 1
            logger.debug(f"Found: {item_name} → {recommendation.action}")
        else:
            logger.debug(f"Unknown item: {item_name}")
            # Log to missing items file for easier database updates
            self.db.log_missing_item(item_name)

        # Show overlay (must be done on main thread)
        self._show_overlay(item_name, recommendation, in_raid=self._in_raid)

        # Track OCR text (not DB name) so the next keep/compare matches
        self._last_shown_item = item_name
        self._last_shown_time = current_time

    def _show_overlay(
        self, item_name: str, recommendation: Item | None, *, in_raid: bool = False
    ) -> None:
        """Queue an overlay update for the main (GUI) thread to apply."""
        self.ui_queue.put(("overlay", item_name, recommendation, in_raid))

    def _update_status(self, status: str) -> None:
        """Queue a status update for the main (GUI) thread to apply."""
        self.ui_queue.put(("status", status))


class Application:
    """Main application controller."""

    def __init__(self) -> None:
        """Initialize the application."""
        # Load settings
        self.settings = get_settings()

        # Initialize database
        self.db = get_database()

        # Optional player progress. account-sync.json is the raw account-sync body.
        self.progress = load_progress()
        if self.progress is not None:
            logger.info(
                "Progress profile loaded (%s quests done, %s workshop stations)",
                len(self.progress.completed_quests),
                len(self.progress.workshop_levels),
            )
        else:
            logger.info("No account-sync.json — showing full keep recommendations")

        # Structured catalogs for remaining-need totals and buy hints
        self.quest_catalog = get_quest_catalog()
        self.project_catalog = get_project_catalog()
        self.trader_catalog = get_trader_catalog()
        if self.quest_catalog is not None:
            logger.info(
                "Quest catalog loaded (%s quests)",
                self.quest_catalog.count(),
            )
        if self.project_catalog is not None:
            logger.info(
                "Project catalog loaded (%s projects)",
                self.project_catalog.count(),
            )
        if self.trader_catalog is not None:
            logger.info("Trader catalog loaded")

        prepare_qt_env()
        existing = QApplication.instance()
        self.app = (
            existing if isinstance(existing, QApplication) else QApplication(sys.argv)
        )
        apply_app_icon(self.app)
        self.app.setQuitOnLastWindowClosed(False)
        self.root = None

        # Tooltip overlay + in-game map pins. F8 opens filter config
        # (evdev/GetAsyncKeyState works with the game focused on Wayland).
        self.overlay = OverlayWindow()
        self.map_catalog = get_map_catalog()
        self.map_sync = MapSyncEngine(self.map_catalog)
        self.map_filter = MapFilterState()
        self.map_pins = InGameMapPins()
        # Flags must exist before MapWindow init (reload fires on_filter_change).
        self._last_overlay_item: str | None = None
        self._map_mode_latched = False
        self._map_pins_active = False
        self._topside_mode_latched = False
        self._map_refresh_busy = False
        self._map_motion_busy = False
        self._map_motion_timer: QTimer | None = None
        self._map_settle_timer: QTimer | None = None
        self._map_thumb: np.ndarray | None = None
        self._map_pins_drawn_for_thumb: np.ndarray | None = None
        self._map_miss_streak = 0
        self._map_motion_streak = 0
        # Fast motion poll; ORB only after the viewport stops changing.
        self._map_motion_poll_ms = 150
        self._map_settle_ms = 400
        self.map_window = MapWindow(
            catalog=self.map_catalog,
            filter_state=self.map_filter,
            on_sync_request=self._request_map_sync,
            on_filter_change=self._on_map_filter_change,
        )
        self.map_tap: TapHotkeyMonitor = get_map_tap_monitor()
        self.map_find_tap: TapHotkeyMonitor = get_map_find_tap_monitor()
        self.status = StatusWindow(
            on_quit=self.quit,
            on_left_click=self._toggle_map_window,
        )
        self.event_hud = EventTimerHud()
        # Live region from Destinations OCR (overrides EVENTS_REGION when set).
        self._events_region_live: str | None = None
        # Prefetch schedule so topside open is instant; refresh every 5 min.
        self._prefetch_events_schedule()
        self._events_refresh_timer = QTimer()
        self._events_refresh_timer.timeout.connect(self._prefetch_events_schedule)
        self._events_refresh_timer.start(300_000)

        # Debug overlay for visualizing capture area (separate from debug_mode)
        self.debug_overlay = None
        if self.settings.show_capture_area:
            self.debug_overlay = DebugOverlay(self.settings)

        # Create scanner. The scanner thread posts UI updates to this queue;
        # the main thread drains it on a QTimer (Qt is main-thread only).
        self.ui_queue: queue.Queue[tuple] = queue.Queue()
        self.scanner = Scanner(
            overlay=self.overlay,
            status=self.status,
            db=self.db,
            progress=self.progress,
            quest_catalog=self.quest_catalog,
            project_catalog=self.project_catalog,
            trader_catalog=self.trader_catalog,
            ui_queue=self.ui_queue,
        )
        self._ui_pump_timer = QTimer()
        self._ui_pump_timer.timeout.connect(self._pump_ui_queue)
        # Set from the SIGINT handler; the pump performs the actual shutdown.
        # Python only runs the handler between bytecodes, and Qt's loop is C++,
        # so raising KeyboardInterrupt inside a slot hits the crash hook.
        self._sigint_requested = False

        # MetaForge bookmarklet → localhost import bridge
        self._progress_flash_token = 0
        self._progress_flash_active = False
        # Startup catalog refresh: hold status pill on update lines until done.
        self._db_update_active = False
        start_import_server(on_import=self._on_progress_imported)

    def _on_progress_imported(self, profile: ProgressProfile) -> None:
        """Called from the import-server thread after a successful POST."""
        self.ui_queue.put(("progress_imported", profile))

    def _apply_progress_profile(self, profile: ProgressProfile) -> None:
        """Hot-reload progress used by the scanner (main thread)."""
        self.progress = profile
        self.scanner.progress = profile
        logger.info(
            "Progress reloaded from bookmarklet (%s quests, %s workshop stations)",
            len(profile.completed_quests),
            len(profile.workshop_levels),
        )
        synced = parse_synced_at(profile.metaforge_synced_at)
        self._flash_progress_status(
            format_progress_status(
                imported_mtime=time.time(),
                metaforge_synced_at=synced,
            )
        )

    def _flash_progress_status(self, message: str) -> None:
        """Show an info line on the status pill, then return to Scanning."""
        self._progress_flash_token += 1
        token = self._progress_flash_token
        self._progress_flash_active = True
        self.status.set_info(message)

        def _clear() -> None:
            if token != self._progress_flash_token:
                return
            self._progress_flash_active = False
            # Scanner status pump will re-assert ACTIVE/HOTKEY on the next tick.
            self.status.set_scanning()

        QTimer.singleShot(_PROGRESS_FLASH_MS, _clear)

    def _apply_status(self, status: str) -> None:
        """Apply a status update to the StatusWindow (main thread only)."""
        if self._progress_flash_active or self._db_update_active:
            return
        if status == "scanning":
            self.status.set_scanning()
        elif status == "active":
            self.status.set_active()
        elif status == "map":
            self._refresh_map_status()
        elif status == "topside":
            self.status.set_topside()
        elif status == "hotkey":
            self.status.set_hotkey()
        elif status == "error":
            self.status.set_error("Error")

    @staticmethod
    def _truncate_status(text: str, limit: int = _DB_UPDATE_STATUS_MAX) -> str:
        text = (text or "").strip()
        if len(text) <= limit:
            return text
        return text[: max(0, limit - 1)].rstrip() + "…"

    def _queue_db_update_progress(self, message: str) -> None:
        """Thread-safe: push a DB-update progress line to the status pill."""
        self.ui_queue.put(("db_update", "progress", message))

    def _start_background_db_update(self) -> None:
        """Run throttled catalog refresh off the UI thread after status is shown."""
        sys.path.insert(0, str(APP_DIR))
        try:
            from update_db import auto_update
            from update_db import is_auto_update_due
        except Exception as e:  # ruff: ignore[blind-except]
            logger.debug("Wiki auto-update unavailable: %s", e)
            self._flash_progress_status(
                format_progress_status(
                    imported_mtime=account_sync_mtime(),
                    metaforge_synced_at=account_sync_last_synced_at(),
                )
            )
            return

        if not is_auto_update_due():
            self._flash_progress_status(
                format_progress_status(
                    imported_mtime=account_sync_mtime(),
                    metaforge_synced_at=account_sync_last_synced_at(),
                )
            )
            return

        self._db_update_active = True
        self.status.set_info("Updating database…")

        def _run() -> None:
            try:
                ok = auto_update(on_progress=self._queue_db_update_progress)
            except Exception as e:  # ruff: ignore[blind-except]
                logger.debug("Background DB update failed: %s", e)
                self.ui_queue.put(("db_update", "error", "DB update error"))
                return
            kind = "done" if ok else "aborted"
            # Final progress line already set via on_progress; signal completion.
            self.ui_queue.put(("db_update", kind, ""))

        Thread(target=_run, name="arlo-db-update", daemon=True).start()

    def _reload_catalogs_after_db_update(self) -> None:
        """Refresh in-memory catalogs after arlo.db was rewritten."""
        self.quest_catalog = get_quest_catalog()
        self.project_catalog = get_project_catalog()
        self.trader_catalog = get_trader_catalog()
        self.scanner.quest_catalog = self.quest_catalog
        self.scanner.project_catalog = self.project_catalog
        self.scanner.trader_catalog = self.trader_catalog

        map_catalog = get_map_catalog()
        self.map_catalog = map_catalog
        self.map_sync.catalog = map_catalog
        self.map_window.catalog = map_catalog
        logger.info(
            "Catalogs reloaded after DB update (%s items, %s quests)",
            self.db.count(),
            self.quest_catalog.count() if self.quest_catalog else 0,
        )

    def _finish_db_update_status(self, kind: str, text: str) -> None:
        """Clear the DB-update hold and show a brief result, then normal flash."""
        if text:
            self.status.set_info(self._truncate_status(text))
        elif kind == "error":
            self.status.set_info("DB update error")
        # done/aborted with empty text: keep the last on_progress line.

        def _clear() -> None:
            self._db_update_active = False
            self._flash_progress_status(
                format_progress_status(
                    imported_mtime=account_sync_mtime(),
                    metaforge_synced_at=account_sync_last_synced_at(),
                )
            )

        QTimer.singleShot(_DB_UPDATE_RESULT_MS, _clear)

    def _apply_db_update_msg(self, kind: str, text: str) -> None:
        """Handle background catalog-update messages on the main thread."""
        if kind == "progress":
            self._db_update_active = True
            self.status.set_info(self._truncate_status(text or "Updating database…"))
            return
        if kind == "done":
            self._reload_catalogs_after_db_update()
        self._finish_db_update_status(kind, text)

    def _on_map_mode(self, *, active: bool) -> None:
        """Enter/leave raid-map mode: in-game pins loop; F8 for filters."""
        if active:
            self._on_topside_mode(active=False)
            if not self._map_mode_latched:
                self._map_mode_latched = True
                self._map_pins_active = True
                self._map_thumb = None
                self._map_pins_drawn_for_thumb = None
                self._map_motion_streak = 0
                self.map_window.set_sync_status("watching")
                self._schedule_map_motion_poll(immediate=True)
            self._refresh_map_status()
        else:
            self._map_mode_latched = False
            self._map_pins_active = False
            self._map_miss_streak = 0
            self._map_motion_streak = 0
            self._map_thumb = None
            self._map_pins_drawn_for_thumb = None
            self._cancel_map_timers()
            self.map_pins.hide()
            self.map_window.set_sync_status("idle")

    def _on_topside_mode(self, *, active: bool) -> None:
        """Show/hide Event Timer HUD while topside map-select is open."""
        if not getattr(self, "event_hud", None):
            return
        if active:
            if not self._topside_mode_latched:
                self._topside_mode_latched = True
                self._prefetch_events_schedule()
            self.status.set_topside()
            self.event_hud.show_for_topside()
        else:
            self._topside_mode_latched = False
            self.event_hud.hide_hud()

    def _on_events_schedule(self, snap: object) -> None:
        if getattr(self, "event_hud", None):
            self.event_hud.set_schedule(snap)  # type: ignore[arg-type]
            if self._topside_mode_latched:
                self.event_hud.show_for_topside()

    def _on_destinations_selection(self, selection: object) -> None:
        if not getattr(self, "event_hud", None) or not self._topside_mode_latched:
            return
        self.event_hud.set_selection(selection)  # type: ignore[arg-type]
        self.event_hud.show_for_topside()
        # Prefer the in-game Destinations region label over EVENTS_REGION default.
        region = getattr(selection, "region", "") or ""
        if region and region != getattr(self, "_events_region_live", None):
            self._events_region_live = region
            logger.info("Destinations region OCR → %s", region)
            self._prefetch_events_schedule(region=region, force=True)

    def _prefetch_events_schedule(
        self, *, region: str | None = None, force: bool = False
    ) -> None:
        """Background refresh of MetaForge events-schedule (non-blocking)."""
        use_region = region or getattr(self, "_events_region_live", None)

        def _worker() -> None:
            try:
                from arc_helper.events_schedule import fetch_events_schedule

                snap = fetch_events_schedule(region=use_region, force=force)
                self.ui_queue.put(("events_schedule", snap))
            except Exception as e:  # ruff: ignore[blind-except]
                logger.debug("events-schedule prefetch failed: %s", e)

        Thread(target=_worker, daemon=True, name="events-schedule").start()

    def _refresh_map_status(self) -> None:
        """Expand status pill with current tracked targets while MAP is open."""
        self.map_window.push_filter_state()
        self.status.set_map(self.map_filter.targets)

    def _cancel_map_timers(self) -> None:
        for attr in ("_map_motion_timer", "_map_settle_timer"):
            timer = getattr(self, attr)
            if timer is not None:
                timer.stop()
                setattr(self, attr, None)

    def _on_map_filter_change(self) -> None:
        """Filters changed in F8 window — redraw pins if the map is settled."""
        if self._map_pins_active:
            self._refresh_map_status()
            self._map_pins_drawn_for_thumb = None
            self._schedule_map_settle()
        elif self._map_mode_latched:
            self._refresh_map_status()

    def _schedule_map_motion_poll(self, *, immediate: bool = False) -> None:
        if self._map_motion_timer is not None:
            self._map_motion_timer.stop()
            self._map_motion_timer = None
        if not self._map_pins_active:
            return
        delay = 0 if immediate else self._map_motion_poll_ms
        self._map_motion_timer = QTimer()
        self._map_motion_timer.setSingleShot(True)
        self._map_motion_timer.timeout.connect(self._poll_map_motion)
        self._map_motion_timer.start(delay)

    def _poll_map_motion(self) -> None:
        """Fast viewport thumb check; hide on move, ORB only after settle."""
        self._map_motion_timer = None
        if not self._map_pins_active:
            return
        if self._map_motion_busy or self._map_refresh_busy:
            self._schedule_map_motion_poll()
            return
        self._map_motion_busy = True

        def _worker() -> None:
            try:
                thumb = capture_map_thumb()
                self.ui_queue.put(("map_thumb", thumb))
            except Exception as e:  # ruff: ignore[blind-except]
                logger.debug("Map motion poll failed: %s", e)
                self.ui_queue.put(("map_thumb", None))
            finally:
                self._map_motion_busy = False

        Thread(target=_worker, daemon=True, name="map-motion").start()

    def _on_map_thumb(self, thumb: np.ndarray | None) -> None:
        if not self._map_pins_active:
            return
        from arc_helper.map_sync import MOTION_STREAK_REQUIRED

        # First sample after map open — seed baseline, don't treat as a pan.
        if self._map_thumb is None:
            if thumb is not None:
                self._map_thumb = thumb
            self._map_motion_streak = 0
            if (
                self._map_pins_drawn_for_thumb is None
                and self._map_settle_timer is None
                and not self._map_refresh_busy
            ):
                self._schedule_map_settle()
            self._schedule_map_motion_poll()
            return

        moved = thumbs_differ(self._map_thumb, thumb)
        if thumb is not None:
            self._map_thumb = thumb

        if moved:
            self._map_motion_streak += 1
        else:
            self._map_motion_streak = 0

        if self._map_motion_streak >= MOTION_STREAK_REQUIRED:
            # Clear stale pins only after sustained pan/zoom, not hover flicker.
            self.map_pins.hide()
            self._map_pins_drawn_for_thumb = None
            self.map_window.set_sync_status("moving…")
            self._schedule_map_settle()
            self._map_motion_streak = 0
        elif (
            self._map_pins_drawn_for_thumb is None
            and self._map_settle_timer is None
            and not self._map_refresh_busy
        ):
            # Stable but nothing drawn yet (first open / failed ORB).
            self._schedule_map_settle()

        self._schedule_map_motion_poll()

    def _schedule_map_settle(self) -> None:
        """Debounce: wait until motion stops, then register + draw once."""
        if self._map_settle_timer is not None:
            self._map_settle_timer.stop()
            self._map_settle_timer = None
        if not self._map_pins_active:
            return
        self._map_settle_timer = QTimer()
        self._map_settle_timer.setSingleShot(True)
        self._map_settle_timer.timeout.connect(self._kick_map_pin_refresh)
        self._map_settle_timer.start(self._map_settle_ms)

    def _kick_map_pin_refresh(self) -> None:
        """ORB registration + pin project once the viewport has settled."""
        self._map_settle_timer = None
        if not self._map_pins_active:
            return
        if self._map_refresh_busy:
            self._schedule_map_settle()
            return
        if (
            self._map_pins_drawn_for_thumb is not None
            and self._map_thumb is not None
            and not thumbs_differ(self._map_pins_drawn_for_thumb, self._map_thumb)
        ):
            return

        self._map_refresh_busy = True
        self.map_window.set_sync_status("registering…")
        # Filter widgets must be read on the UI thread — not inside the worker.
        self.map_window.push_filter_state()
        hint = self.map_filter.map_id
        filter_snap = self.map_filter.snapshot()

        def _worker() -> None:
            try:
                reg = self.map_sync.register_once(map_id_hint=hint, detect_player=False)
                frame = self._build_pin_frame(reg, filter_snap)
                self.ui_queue.put(("map_pins_frame", frame))
            except Exception as e:  # ruff: ignore[blind-except]
                logger.warning("Map pin refresh failed: %s", e)
                self.ui_queue.put(("map_pins_frame", None))
            finally:
                self._map_refresh_busy = False

        Thread(target=_worker, daemon=True, name="map-pins").start()

    @staticmethod
    def _project_candidates_to_pins(
        candidates: list[MapMarker],
        reg: ViewportRegistration,
        meta: MapMeta,
        cap: int,
    ) -> list[OverlayPin]:
        """Project map markers to on-screen overlay pin coords."""
        left, top, _r, _b = reg.viewport_bbox
        pins: list[OverlayPin] = []
        for m in candidates:
            screen = latlng_to_screen(m.lat, m.lng, meta=meta, reg=reg)
            if screen is None:
                continue
            sx, sy = screen
            pins.append(
                OverlayPin(
                    x=sx - left,
                    y=sy - top,
                    category=m.category,
                    label=m.track_key or "",
                    color=m.pin_color or "",
                )
            )
            if len(pins) >= cap:
                break
        return pins

    def _build_pin_frame(
        self,
        reg: ViewportRegistration | None,
        state: MapFilterState | None = None,
    ) -> dict | None:
        """Project filtered markers into overlay coords for the UI thread."""
        from arc_helper.map_filter import INGAME_PIN_CAP
        from arc_helper.map_sync import viewport_center_latlng

        if reg is None or not self.map_catalog:
            return None
        meta = self.map_catalog.get_meta(reg.map_id)
        if meta is None:
            return None

        state = self.map_filter.snapshot() if state is None else state.snapshot()
        state.map_id = reg.map_id
        # Keep shared filter map_id in sync with OCR/registration
        if reg.map_id and reg.map_id != self.map_filter.map_id:
            self.map_filter.map_id = reg.map_id

        # Warm Metaforge loose-spawn cache (network) before projecting pins.
        # Prefer local cache hits; only hit the network per tracked target / search.
        warm_names = list(state.targets)
        search = (state.search or "").strip()
        if search:
            warm_names.append(search)
        for needle in warm_names:
            try:
                self.map_catalog.ensure_loose_spots(reg.map_id, needle)
            except Exception as e:  # ruff: ignore[blind-except]
                logger.debug("Loose-spot ensure failed (%s): %s", needle, e)

        # Prefer pins near the visible viewport — a global sample of 16 often
        # lands entirely off-screen when the raid map is zoomed in.
        origin = viewport_center_latlng(meta=meta, reg=reg)
        # Over-fetch then keep only those that project into the crop.
        candidates = resolve_markers(
            self.map_catalog,
            state,
            origin=origin,
            limit=max(INGAME_PIN_CAP * 32, 256),
            meta=meta,
        )

        pins = self._project_candidates_to_pins(candidates, reg, meta, INGAME_PIN_CAP)
        logger.info(
            "Map pins: %s on-screen / %s candidates (origin=%s)",
            len(pins),
            len(candidates),
            "viewport" if origin else "none",
        )
        return {
            "reg": reg,
            "pins": pins,
            "marker_count": len(pins),
        }

    def _dispatch_ui_msg(self, msg: tuple) -> None:
        """Apply one UI queue message on the main thread."""
        kind = msg[0]
        if kind == "status":
            self._apply_status(msg[1])
        elif kind == "overlay":
            self._last_overlay_item = msg[1]
            self.overlay.show_item(msg[1], msg[2], in_raid=msg[3])
        elif kind == "overlay_keep":
            self.overlay.keep_alive()
        elif kind == "overlay_hide":
            self.overlay.hide()
        elif kind == "progress_imported":
            self._apply_progress_profile(msg[1])
        elif kind == "db_update":
            # Read index 1 before len(): basedpyright narrows the tuple from
            # the length check and then rejects later indexes.
            update_kind = msg[1]
            detail = msg[2] if len(msg) > 2 else ""  # ruff: ignore[magic-value-comparison]
            self._apply_db_update_msg(update_kind, detail)
        elif kind == "map_pins_frame":
            self._apply_map_pins_frame(msg[1])
        elif kind == "map_thumb":
            self._on_map_thumb(msg[1])
        elif kind == "map_mode":
            self._on_map_mode(active=bool(msg[1]))
        elif kind == "topside_mode":
            self._on_topside_mode(active=bool(msg[1]))
        elif kind == "events_schedule":
            self._on_events_schedule(msg[1])
        elif kind == "destinations_selection":
            self._on_destinations_selection(msg[1])

    def _poll_map_hotkeys(self) -> None:
        """Check global map hotkeys (works while game has focus)."""
        try:
            if self.map_tap.consume_press():
                self._toggle_map_window()
        except Exception as e:  # ruff: ignore[blind-except]
            logger.warning("Map hotkey poll failed: %s", e)
        try:
            if self.map_find_tap.consume_press():
                self._find_last_item_on_map()
        except Exception as e:  # ruff: ignore[blind-except]
            logger.warning("Map-find hotkey poll failed: %s", e)

    def _pump_ui_queue(self) -> None:
        """Drain scanner UI messages on the main thread (QTimer)."""
        if self._sigint_requested:
            self.quit()
            return

        self._poll_map_hotkeys()

        try:
            while True:
                self._dispatch_ui_msg(self.ui_queue.get_nowait())
        except queue.Empty:
            pass

    def _request_map_sync(self) -> None:
        """Manual Sync now from filter window — force a settled redraw."""
        self._map_pins_drawn_for_thumb = None
        self._schedule_map_settle()

    def _apply_map_pins_frame(self, frame: dict | None) -> None:
        """Draw pins for a registration result.

        A ``None`` frame means ORB could not place the viewport — hide pins and
        update the filter-window status only. This must **not** leave map mode
        or hand the scanner to inventory; menu mode is UI-chrome only.
        """
        if not self._map_pins_active:
            self.map_pins.hide()
            return
        if frame is None:
            self._map_miss_streak += 1
            self.map_pins.hide()
            # Remember this thumb so we don't re-ORB until the map moves again.
            if self._map_thumb is not None:
                self._map_pins_drawn_for_thumb = self._map_thumb.copy()
            self.map_window.set_sync_status(
                f"no match ({self._map_miss_streak})"
                if self._map_miss_streak < _MAP_MISS_STREAK_HINT
                else "no match — pan slightly"
            )
            return

        self._map_miss_streak = 0
        reg: ViewportRegistration = frame["reg"]
        pins: list[OverlayPin] = frame["pins"]
        conf = reg.confidence
        n = frame["marker_count"]
        self.map_window.set_sync_status(f"live ({conf:.0%}, {n} pins)")

        self.map_window.set_suspend_filter_notify(suspended=True)
        try:
            if reg.map_id and reg.map_id != self.map_window.current_map_id:
                self.map_window.select_map(reg.map_id)
        finally:
            self.map_window.set_suspend_filter_notify(suspended=False)

        self.map_pins.update_pins(viewport_bbox=reg.viewport_bbox, pins=pins)
        # Remember the thumb we drew for — skip re-ORB until it moves again.
        if self._map_thumb is not None:
            self._map_pins_drawn_for_thumb = self._map_thumb.copy()

    def _toggle_map_window(self, _event: object = None) -> None:
        was_visible = self.map_window.is_visible()
        self.map_window.toggle()
        if not was_visible:
            logger.info("Map filters opened (%s)", self.map_window.current_map_id)
        else:
            logger.info("Map filters hidden")

    def _find_last_item_on_map(self, _event: object = None) -> None:
        name = self._last_overlay_item or self.scanner.stats.last_item
        if not name:
            self.status.set_info("Map: no item yet — hover one first")
            QTimer.singleShot(2500, self.status.set_scanning)
            return
        self.map_window.find_item(name)
        if self._map_pins_active or self._map_mode_latched:
            self._refresh_map_status()
            self._map_pins_drawn_for_thumb = None
            self._schedule_map_settle()
        else:
            self.status.set_info(f"Map filter: {name}")
            QTimer.singleShot(2500, self.status.set_scanning)

    def run(self) -> None:
        """Start the application."""
        logger.info("=" * 50)
        logger.info("ARLO - Started")
        logger.info("=" * 50)
        logger.info(f"Database: {self.db.count()} items loaded")
        logger.info(f"Debug mode: {self.settings.debug_mode}")
        logger.info("=" * 50)
        logger.info("Trigger Region:")
        logger.info(
            f"  Position: ({self.settings.trigger_region.x}, {self.settings.trigger_region.y})"
        )
        logger.info(
            f"  Size: {self.settings.trigger_region.width}x{self.settings.trigger_region.height}"
        )
        logger.info("Trigger Region 2:")
        logger.info(
            f"  Position: ({self.settings.trigger_region2.x}, {self.settings.trigger_region2.y})"
        )
        logger.info(
            f"  Size: {self.settings.trigger_region2.width}x{self.settings.trigger_region2.height}"
        )
        logger.info("=" * 50)
        logger.info(f"Idle scan interval: {self.settings.scan.idle_scan_interval}s")
        logger.info(
            f"Tooltip scan interval: {self.settings.scan.tooltip_scan_interval}s"
        )
        logger.info("=" * 50)
        logger.info(
            "Progress import: http://%s:%s/ (MetaForge bookmarklet)",
            IMPORT_HOST,
            IMPORT_PORT,
        )
        logger.info("Looking for INVENTORY screen...")
        logger.info(
            "Hold the hotkey to force tooltip scanning (Ctrl+Shift; "
            f"{get_settings().hotkey_key} on Wayland)"
        )
        map_hk = get_settings().map_hotkey
        find_hk = get_settings().map_find_hotkey
        logger.info(
            "Map: open raid MAP for in-game pins; %s = filters; "
            "%s = filter to last hovered item",
            map_hk,
            find_hk,
        )
        if self.map_catalog:
            logger.info(
                "Map catalog: %s markers",
                self.map_catalog.marker_count(),
            )
        else:
            logger.info(
                "Map catalog empty — run: uv run python update_db.py --maps-only"
            )
        logger.info("Press Ctrl+C in terminal to quit")
        logger.info("=" * 50)

        # Defer shutdown to the UI pump. A handler that raises KeyboardInterrupt
        # fires inside this timer slot, and PySide reports that as a crash.
        signal.signal(signal.SIGINT, lambda _signum, _frame: self._request_sigint())

        # Map filters hotkeys: global tap (evdev/GetAsyncKeyState).
        self.map_tap.start()
        self.map_find_tap.start()
        _ = (map_hk, find_hk)  # logged above; taps handled in _pump_ui_queue

        # Start scanner
        self.scanner.start()

        # Start the main-thread UI pump
        self._ui_pump_timer.start(50)

        # Catalog refresh runs after the status pill is visible (or flash progress
        # import age when an update is not due).
        self._start_background_db_update()

        try:
            self.app.exec()
        except KeyboardInterrupt:
            self.quit()

    def _request_sigint(self) -> None:
        """Ask the main-thread pump to shut down. Safe to call from SIGINT."""
        if self._sigint_requested:
            # Second Ctrl+C while shutdown is in progress: abort immediately.
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGINT)
            return
        self._sigint_requested = True

    def quit(self) -> None:
        """Clean shutdown."""
        logger.info("Shutting down...")
        self._map_pins_active = False
        self._topside_mode_latched = False
        self._cancel_map_timers()
        with suppress(Exception):
            self._ui_pump_timer.stop()
        with suppress(Exception):
            self._events_refresh_timer.stop()
        with suppress(Exception):
            self.map_pins.hide()
        with suppress(Exception):
            self.event_hud.hide_hud()
        stop_import_server()
        self.scanner.stop()
        with suppress(Exception):
            self.map_tap.stop()
        with suppress(Exception):
            self.map_find_tap.stop()
        from arc_helper.screen import reset_backend

        reset_backend()  # release the portal session / PipeWire stream
        self.app.quit()


def check_first_run() -> bool:
    """
    Check if this is a first run or uncalibrated state.

    Returns True if ready to run, False if calibration needed.
    """
    profile_manager = get_profile_manager()
    resolution = profile_manager.get_resolution_key()

    if profile_manager.is_uncalibrated():
        logger.info(f"Detected resolution: {resolution}")
        logger.info("Settings are uncalibrated, checking for profile...")

        if profile_manager.has_profile():
            logger.info(f"Found profile for {resolution}, applying...")
            profile_manager.apply_profile()

            # Force complete reload of everything
            SettingsManager.reload()
            OCREngineManager.reset()

            # Verify the reload worked
            new_settings = SettingsManager.get()
            logger.info(
                f"After reload - Trigger region: ({new_settings.trigger_region.x}, {new_settings.trigger_region.y})"
            )

            logger.info("Profile applied successfully!")
            return True
        supported = profile_manager.get_supported_resolutions()
        logger.warning(f"No pre-configured profile found for {resolution}.")
        logger.info(
            f"Supported resolutions: {', '.join(supported) if supported else 'None yet'}"
        )
        logger.info("Please run the Calibration tool to configure screen regions.")
        return False

    return True


def main() -> None:
    """Entry point for ARLO."""

    # Log any unhandled exception before exit
    def exception_hook(
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if exc_type is None or exc_value is None:
            return
        if issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        logger.error("=" * 50)
        logger.error("UNHANDLED EXCEPTION - APP CRASHING")
        logger.error("=" * 50)
        logger.error("".join(traceback.format_exception(exc_type, exc_value, exc_tb)))
        # Also write to a crash log file
        crash_log = APP_DIR / "crash.log"
        Path(crash_log).write_text(
            "".join(traceback.format_exception(exc_type, exc_value, exc_tb)),
            encoding="utf-8",
        )
        logger.error(f"Crash log written to: {crash_log}")
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    sys.excepthook = exception_hook

    def thread_exception_hook(args: ExceptHookArgs) -> None:
        thread_name = args.thread.name if args.thread is not None else "unknown"
        logger.error("=" * 50)
        logger.error(f"THREAD EXCEPTION in {thread_name}")
        logger.error("=" * 50)
        logger.error(
            "".join(
                traceback.format_exception(
                    args.exc_type, args.exc_value, args.exc_traceback
                )
            )
        )
        crash_log = APP_DIR / "crash.log"
        with Path(crash_log).open("a", encoding="utf-8") as f:
            f.write(f"\n\nTHREAD {thread_name}:\n")
            f.write(
                "".join(
                    traceback.format_exception(
                        args.exc_type, args.exc_value, args.exc_traceback
                    )
                )
            )

    threading.excepthook = thread_exception_hook

    try:
        # Check first run / calibration status
        if not check_first_run():
            input("\nPress Enter to exit...")
            return

        settings = get_settings()
        logger.info(
            f"Settings loaded for resolution, trigger at ({settings.trigger_region.x}, {settings.trigger_region.y})"
        )

        _ = get_ocr_engine()
        app = Application()
        app.run()

    except Exception as e:  # ruff: ignore[blind-except]
        logger.error(f"Fatal error in main: {e}")
        logger.error(traceback.format_exc())
        input("\nPress Enter to exit after error...")


if __name__ == "__main__":
    main()
