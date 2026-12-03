"""
Configuration module for ARLO.
Uses Pydantic Settings for type-safe configuration via environment variables.
"""

import ctypes
import sys
from contextlib import suppress
from pathlib import Path

from dotenv import load_dotenv
from pydantic import Field
from pydantic_settings import BaseSettings
from pydantic_settings import SettingsConfigDict

from .logging_config import setup_logging

# Must be set before any GUI operations (Qt imports)
if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # Windows 10 1607+
    except (AttributeError, OSError):
        with suppress(AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()


def get_app_dir() -> Path:
    """Get the application directory (handles both dev and bundled modes)."""
    if getattr(sys, "frozen", False):
        # Running as compiled executable
        return Path(sys.executable).parent
    # Running as script - go up from config.py -> arc_helper -> src -> root
    return Path(__file__).parent.parent.parent


APP_DIR = get_app_dir()
DATA_DIR = APP_DIR / "data"
APP_ICON_FILENAME = "ARLO.png"


def app_icon_path() -> Path | None:
    """Resolve the app icon (bundled ``static/`` or repo tree)."""
    candidates = (
        APP_DIR / "static" / APP_ICON_FILENAME,
        # Frozen layouts sometimes keep datas next to the exe under _internal.
        APP_DIR / "_internal" / "static" / APP_ICON_FILENAME,
        Path(__file__).resolve().parents[2] / "static" / APP_ICON_FILENAME,
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


_DESC_TRIGGER_LEFT = "Left edge of trigger region"
_DESC_TRIGGER_TOP = "Top edge of trigger region"
_DESC_TRIGGER_WIDTH = "Width of trigger region"
_DESC_TRIGGER_HEIGHT = "Height of trigger region"


def get_screen_resolution() -> tuple[int, int]:
    """Get the primary monitor resolution in physical pixels."""
    from .screen import get_backend  # local import: screen imports config

    return get_backend().resolution()


def get_dpi_scale() -> float:
    """Get the current DPI scaling factor (e.g., 1.0, 1.5, 2.0, 3.0)."""
    if sys.platform != "win32":
        return 1.0
    try:
        # Get the DPI for the primary monitor
        user32 = ctypes.windll.user32
        user32.SetProcessDPIAware()

        # Get DC for the screen
        hdc = user32.GetDC(0)
        gdi32 = ctypes.windll.gdi32

        # LOGPIXELSX = 88, standard DPI is 96
        dpi = gdi32.GetDeviceCaps(hdc, 88)
        user32.ReleaseDC(0, hdc)
        return dpi / 96.0
    except (AttributeError, OSError):
        return 1.0


def scale_for_dpi(value: int) -> int:
    """Scale a logical value to physical pixels."""
    return int(value * get_dpi_scale())


def unscale_from_dpi(value: int) -> int:
    """Convert physical pixels to logical value."""
    scale = get_dpi_scale()
    if scale == 0:
        return value
    return int(value / scale)


def get_tesseract_path() -> str | None:
    """Find Tesseract executable - checks bundled location first."""
    # Check for bundled Tesseract (Windows exe or Linux binary)
    for bundled_name in ("tesseract.exe", "tesseract"):
        bundled = APP_DIR / "tesseract" / bundled_name
        if bundled.exists():
            return str(bundled)

    # Check platform-specific common installation paths
    if sys.platform == "win32":
        common_paths = [
            Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe"),
            Path(r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"),
        ]
    else:
        common_paths = [
            Path("/usr/bin/tesseract"),
            Path("/usr/local/bin/tesseract"),
            Path("/opt/homebrew/bin/tesseract"),  # macOS Homebrew
        ]

    for path in common_paths:
        if path.exists():
            return str(path)

    # Return None - will use system PATH
    return None


class RegionMixin:
    """Mixin that adds bbox property to region classes."""

    x: int
    y: int
    width: int
    height: int

    @property
    def bbox(self) -> tuple[int, int, int, int]:
        """Get bounding box as (left, top, right, bottom)."""
        return (self.x, self.y, self.x + self.width, self.y + self.height)


class TriggerRegion(RegionMixin, BaseSettings):
    """Region where INVENTORY text appears - menu mode."""

    model_config = SettingsConfigDict(
        env_prefix="TRIGGER_REGION_",
        env_file=APP_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    x: int = Field(default=0, description=_DESC_TRIGGER_LEFT)
    y: int = Field(default=0, description=_DESC_TRIGGER_TOP)
    width: int = Field(default=1, description=_DESC_TRIGGER_WIDTH)
    height: int = Field(default=1, description=_DESC_TRIGGER_HEIGHT)


class TriggerRegion2(RegionMixin, BaseSettings):
    """Region where INVENTORY text appears - in-raid mode."""

    model_config = SettingsConfigDict(
        env_prefix="TRIGGER_REGION2_",
        env_file=APP_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    x: int = Field(default=0, description=_DESC_TRIGGER_LEFT)
    y: int = Field(default=0, description=_DESC_TRIGGER_TOP)
    width: int = Field(default=1, description=_DESC_TRIGGER_WIDTH)
    height: int = Field(default=1, description=_DESC_TRIGGER_HEIGHT)


class TooltipRegion(RegionMixin, BaseSettings):
    """Region where item name appears in tooltip - used for calibration only."""

    model_config = SettingsConfigDict(
        env_prefix="TOOLTIP_REGION_",
        env_file=APP_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    x: int = Field(default=0, description=_DESC_TRIGGER_LEFT)
    y: int = Field(default=0, description=_DESC_TRIGGER_TOP)
    width: int = Field(default=1, description=_DESC_TRIGGER_WIDTH)
    height: int = Field(default=1, description=_DESC_TRIGGER_HEIGHT)


class TooltipCaptureSettings(BaseSettings):
    """Settings for cursor-relative tooltip capture."""

    model_config = SettingsConfigDict(
        env_prefix="TOOLTIP_CAPTURE_",
        env_file=APP_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    width: int = Field(default=1, description="Width of capture area around cursor")
    height: int = Field(default=1, description="Height of capture area around cursor")
    offset_x: int = Field(default=0, description="X offset from cursor")
    offset_y: int = Field(default=0, description="Y offset from cursor")


class OverlaySettings(BaseSettings):
    """Settings for the overlay window."""

    model_config = SettingsConfigDict(
        env_prefix="OVERLAY_",
        env_file=APP_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    x: int = Field(default=100, description="Overlay X position")
    y: int = Field(default=100, description="Overlay Y position")
    display_time: float = Field(
        default=4.0, description="How long overlay stays visible"
    )
    cooldown: float = Field(default=2.0, description="Minimum time between same item")


class MapTriggerRegion(RegionMixin, BaseSettings):
    """Region covering the selected MAP tab (or map chrome) for open detection."""

    model_config = SettingsConfigDict(
        env_prefix="MAP_TRIGGER_REGION_",
        env_file=APP_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    x: int = Field(default=0, description="Left edge of MAP trigger region")
    y: int = Field(default=0, description="Top edge of MAP trigger region")
    width: int = Field(default=1, description="Width of MAP trigger region")
    height: int = Field(default=1, description="Height of MAP trigger region")


class MapViewportRegion(RegionMixin, BaseSettings):
    """Center map terrain capture (excludes quest/legend sidebars when set)."""

    model_config = SettingsConfigDict(
        env_prefix="MAP_VIEWPORT_",
        env_file=APP_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    x: int = Field(default=0, description="Left edge of map viewport")
    y: int = Field(default=0, description="Top edge of map viewport")
    width: int = Field(default=1, description="Width of map viewport")
    height: int = Field(default=1, description="Height of map viewport")


class TopsideTriggerRegion(RegionMixin, BaseSettings):
    """OCR region covering topside map-select chrome (Play → map picker)."""

    model_config = SettingsConfigDict(
        env_prefix="TOPSIDE_TRIGGER_REGION_",
        env_file=APP_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    x: int = Field(default=0, description="Left edge of topside select trigger")
    y: int = Field(default=0, description="Top edge of topside select trigger")
    width: int = Field(default=1, description="Width of topside select trigger")
    height: int = Field(default=1, description="Height of topside select trigger")


class EventsHudSettings(BaseSettings):
    """Topside map-condition Event Timer HUD."""

    model_config = SettingsConfigDict(
        env_prefix="EVENTS_",
        env_file=APP_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    hud: bool = Field(
        default=True,
        description="Show Event Timer HUD when topside map-select is detected",
    )
    region: str = Field(
        default="auto",
        description=(
            "MetaForge events-schedule region when Destinations OCR has not "
            "read LOCATION LIST yet. Use auto (default) to infer from the "
            "system timezone, or set europe / north-america / brazil / "
            "east-asia / oceania explicitly."
        ),
    )
    # Left corkboard on Destinations — below status pill + DESTINATIONS title.
    hud_x: int = Field(default=24, description="Event HUD X position")
    hud_y: int = Field(default=120, description="Event HUD Y position")


class ScanSettings(BaseSettings):
    """Settings for scanning intervals."""

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=APP_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    trigger_scan_interval: float = Field(
        default=0.5, description="Seconds between trigger scans"
    )
    idle_scan_interval: float = Field(
        default=1.0,
        description=(
            "Seconds between inventory/map probes while not in inventory "
            "(gameplay); longer = less OCR work"
        ),
    )
    tooltip_scan_interval: float = Field(
        default=0.3, description="Seconds between tooltip scans"
    )


class Settings(BaseSettings):
    """Main application settings."""

    model_config = SettingsConfigDict(
        env_file=APP_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Nested settings
    trigger_region: TriggerRegion = Field(default_factory=TriggerRegion)
    trigger_region2: TriggerRegion2 = Field(default_factory=TriggerRegion2)
    tooltip_region: TooltipRegion = Field(default_factory=TooltipRegion)
    tooltip_capture: TooltipCaptureSettings = Field(
        default_factory=TooltipCaptureSettings
    )
    overlay: OverlaySettings = Field(default_factory=OverlaySettings)
    scan: ScanSettings = Field(default_factory=ScanSettings)
    map_trigger_region: MapTriggerRegion = Field(default_factory=MapTriggerRegion)
    map_viewport: MapViewportRegion = Field(default_factory=MapViewportRegion)
    topside_trigger_region: TopsideTriggerRegion = Field(
        default_factory=TopsideTriggerRegion
    )
    events: EventsHudSettings = Field(default_factory=EventsHudSettings)

    # Tesseract - auto-detect if not specified
    tesseract_path: str | None = Field(default_factory=get_tesseract_path)

    # Database in app directory
    database_path: Path = Field(default_factory=lambda: APP_DIR / "arlo.db")

    # Screen capture backend: auto | x11 | wayland (Linux only)
    screen_backend: str = Field(
        default="auto", description="Screen backend: auto, x11 or wayland"
    )

    # Wayland only: frame rate requested from the compositor for the screen
    # share. Lower costs less during gameplay; higher shortens the delay
    # between the screen changing and ARLO seeing it (at most 1/fps seconds).
    wayland_capture_fps: int = Field(
        default=10, description="Wayland screen capture rate cap, frames per second"
    )

    # Hide keep_for / catalog need for projects whose Type is PAUSED (e.g. Expedition).
    # When false, paused projects still appear but are sorted last in Projects:.
    disable_paused_projects: bool = Field(
        default=True,
        description="Omit PAUSED project types from keep recommendations",
    )

    # Hold-to-scan hotkey, evdev key name (Wayland/Linux only)
    hotkey_key: str = Field(
        default="KEY_RIGHTCTRL", description="evdev key name for hold-to-scan"
    )

    # Companion map toggle (Tk keysym, e.g. F8)
    map_hotkey: str = Field(
        default="F8", description="Tk keysym to toggle the companion map window"
    )
    # Find last scanned item on the map (Tk keysym)
    map_find_hotkey: str = Field(
        default="F9",
        description="Tk keysym to open map filtered to the last overlay item",
    )

    # Debug settings
    debug_mode: bool = Field(default=False, description="Enable debug mode")
    debug_output_dir: Path = Field(default_factory=lambda: APP_DIR / "debug")
    show_capture_area: bool = Field(
        default=False, description="Show red overlay for capture area"
    )

    def save_to_env(self, env_path: Path | None = None) -> None:
        """Save current settings to .env file."""
        if env_path is None:
            env_path = APP_DIR / ".env"

        lines = [
            "# ARLO Configuration",
            "# =================================",
            "",
            "# Trigger region 1 - Menu mode",
            f"TRIGGER_REGION_X={self.trigger_region.x}",
            f"TRIGGER_REGION_Y={self.trigger_region.y}",
            f"TRIGGER_REGION_WIDTH={self.trigger_region.width}",
            f"TRIGGER_REGION_HEIGHT={self.trigger_region.height}",
            "",
            "# Trigger region 2 - In-raid mode",
            f"TRIGGER_REGION2_X={self.trigger_region2.x}",
            f"TRIGGER_REGION2_Y={self.trigger_region2.y}",
            f"TRIGGER_REGION2_WIDTH={self.trigger_region2.width}",
            f"TRIGGER_REGION2_HEIGHT={self.trigger_region2.height}",
            "",
            "# Tooltip capture",
            f"TOOLTIP_CAPTURE_WIDTH={self.tooltip_capture.width}",
            f"TOOLTIP_CAPTURE_HEIGHT={self.tooltip_capture.height}",
            f"TOOLTIP_CAPTURE_OFFSET_X={self.tooltip_capture.offset_x}",
            f"TOOLTIP_CAPTURE_OFFSET_Y={self.tooltip_capture.offset_y}",
            "",
            "# Overlay settings",
            f"OVERLAY_X={self.overlay.x}",
            f"OVERLAY_Y={self.overlay.y}",
            f"OVERLAY_DISPLAY_TIME={self.overlay.display_time}",
            f"OVERLAY_COOLDOWN={self.overlay.cooldown}",
            "",
            "# Scan intervals",
            f"TRIGGER_SCAN_INTERVAL={self.scan.trigger_scan_interval}",
            f"IDLE_SCAN_INTERVAL={self.scan.idle_scan_interval}",
            f"TOOLTIP_SCAN_INTERVAL={self.scan.tooltip_scan_interval}",
            "",
            "# Debug settings",
            f"DEBUG_MODE={str(self.debug_mode).lower()}",
            f"SHOW_CAPTURE_AREA={str(self.show_capture_area).lower()}",
            "",
            "# Platform settings",
            f"SCREEN_BACKEND={self.screen_backend}",
            f"WAYLAND_CAPTURE_FPS={self.wayland_capture_fps}",
            f"HOTKEY_KEY={self.hotkey_key}",
            f"DISABLE_PAUSED_PROJECTS={str(self.disable_paused_projects).lower()}",
            "",
            "# Companion map",
            f"MAP_HOTKEY={self.map_hotkey}",
            f"MAP_FIND_HOTKEY={self.map_find_hotkey}",
            f"MAP_TRIGGER_REGION_X={self.map_trigger_region.x}",
            f"MAP_TRIGGER_REGION_Y={self.map_trigger_region.y}",
            f"MAP_TRIGGER_REGION_WIDTH={self.map_trigger_region.width}",
            f"MAP_TRIGGER_REGION_HEIGHT={self.map_trigger_region.height}",
            f"MAP_VIEWPORT_X={self.map_viewport.x}",
            f"MAP_VIEWPORT_Y={self.map_viewport.y}",
            f"MAP_VIEWPORT_WIDTH={self.map_viewport.width}",
            f"MAP_VIEWPORT_HEIGHT={self.map_viewport.height}",
            "",
            "# Topside map-select (Event Timer HUD gate)",
            f"TOPSIDE_TRIGGER_REGION_X={self.topside_trigger_region.x}",
            f"TOPSIDE_TRIGGER_REGION_Y={self.topside_trigger_region.y}",
            f"TOPSIDE_TRIGGER_REGION_WIDTH={self.topside_trigger_region.width}",
            f"TOPSIDE_TRIGGER_REGION_HEIGHT={self.topside_trigger_region.height}",
            f"EVENTS_HUD={str(self.events.hud).lower()}",
            f"EVENTS_REGION={self.events.region}",
            f"EVENTS_HUD_X={self.events.hud_x}",
            f"EVENTS_HUD_Y={self.events.hud_y}",
        ]

        with Path(env_path).open("w", encoding="utf-8") as f:
            f.write("\n".join(lines))
            f.flush()  # Add this line

        # Add this line - reload dotenv to pick up new values
        load_dotenv(env_path, override=True)


class SettingsManager:
    """Manages the singleton Settings instance."""

    _instance: Settings | None = None

    @classmethod
    def get(cls) -> Settings:
        if cls._instance is None:
            cls._instance = Settings()
        return cls._instance

    @classmethod
    def reload(cls) -> Settings:
        cls._instance = Settings()
        return cls._instance

    @classmethod
    def reset(cls) -> None:
        cls._instance = None


def get_settings() -> Settings:
    return SettingsManager.get()


def reload_settings() -> Settings:
    return SettingsManager.reload()


# =============================================================================
# Initialize logging once when this module is imported
# =============================================================================

_initial_settings = Settings()  # Load settings to get debug_mode
logger = setup_logging(APP_DIR, debug_mode=_initial_settings.debug_mode)
