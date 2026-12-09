"""Deterministic pin colors for tracked map targets."""

from __future__ import annotations

import colorsys
import hashlib

# Fixed mid-lightness / high-saturation palette — readable on dark basemaps.
_PALETTE_SIZE = 24
_MIN_HUE_SEP_DEG = 30.0
_HUE_WRAP_HALF = 0.5


def _hsl_hex(h: float, s: float = 0.72, lightness: float = 0.58) -> str:
    r, g, b = colorsys.hls_to_rgb(h % 1.0, lightness, s)
    return f"#{int(r * 255):02x}{int(g * 255):02x}{int(b * 255):02x}"


def _pin_digest(key: str) -> bytes:
    """Stable digest for hue selection. Not a security check."""
    return hashlib.sha1(key.encode("utf-8"), usedforsecurity=False).digest()


def _preferred_hue(key: str) -> float:
    # Use first two bytes for a stable [0, 1) hue.
    return int.from_bytes(_pin_digest(key)[:2], "big") / 65536.0


def _hue_distance_deg(a: float, b: float) -> float:
    d = abs(a - b) % 1.0
    if d > _HUE_WRAP_HALF:
        d = 1.0 - d
    return d * 360.0


def target_color_key(item_id: str | None, name: str) -> str:
    """Stable color key: prefer MetaForge item id, else lowercased name."""
    iid = (item_id or "").strip()
    if iid:
        return iid.lower()
    return (name or "").strip().lower()


def target_pin_color(
    key: str,
    *,
    taken_hues: list[float] | None = None,
) -> tuple[str, float]:
    """Return ``(hex_color, hue)`` for a track key.

    Solo targets get the pure preferred hue (cross-user consistency). When
    ``taken_hues`` lists hues already assigned in this session's tracked set,
    walk the palette until hue separation is at least ~30°.
    """
    raw = (key or "").strip().lower() or "?"
    preferred = _preferred_hue(raw)
    if not taken_hues:
        return _hsl_hex(preferred), preferred

    step = (int.from_bytes(_pin_digest(raw)[2:4], "big") % 7) + 3
    hue = preferred
    for i in range(_PALETTE_SIZE):
        if all(_hue_distance_deg(hue, t) >= _MIN_HUE_SEP_DEG for t in taken_hues):
            return _hsl_hex(hue), hue
        hue = (preferred + ((i + 1) * step) / _PALETTE_SIZE) % 1.0
    return _hsl_hex(preferred), preferred


def assign_target_colors(keys: list[str]) -> dict[str, str]:
    """Map each track key to a hex color with session collision nudging."""
    out: dict[str, str] = {}
    taken: list[float] = []
    for key in keys:
        k = (key or "").strip().lower()
        if not k or k in out:
            continue
        hex_color, hue = target_pin_color(k, taken_hues=taken)
        out[k] = hex_color
        taken.append(hue)
    return out
