"""Status pill (Qt)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor
from PySide6.QtGui import QFont
from PySide6.QtGui import QFontMetrics
from PySide6.QtGui import QMouseEvent
from PySide6.QtGui import QPainter
from PySide6.QtGui import QPaintEvent
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import QWidget

from arc_helper.config import get_dpi_scale
from arc_helper.overlay_format import BG_DARK
from arc_helper.pin_color import assign_target_colors
from arc_helper.pin_color import target_color_key
from arc_helper.ui.platform import apply_overlay_flags

if TYPE_CHECKING:
    from collections.abc import Callable

_MAP_TRACK_CAP = 5


class StatusWindow(QWidget):
    """Small always-on-top status indicator."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        on_quit: Callable[[], None] | None = None,
        on_left_click: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.on_quit = on_quit
        self.on_left_click = on_left_click
        self.dpi_scale = get_dpi_scale()
        self._text = "\u25cf Scanning..."
        self._color = QColor("#888888")
        self._bg = QColor(BG_DARK)
        self._map_mode = False
        self._track_lines: list[tuple[str, str]] = []  # (hex_color, name)

        # Status pill accepts clicks (left = F8, right = quit).
        apply_overlay_flags(self, click_through=False)
        self.setWindowTitle("ARLO Status")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, on=False)
        # Partial stylesheet updates do not clear an override-redirect
        # XWayland window when it shrinks. Paint every pixel ourselves.
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, on=True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, on=True)
        self.setFont(QFont("Segoe UI", self._scale(10)))
        self.move(10, 10)
        self._apply_size()
        self.show()

    def _scale(self, value: int) -> int:
        return max(1, int(value / max(self.dpi_scale, 1.0)))

    def _line_height(self) -> int:
        return QFontMetrics(self.font()).height()

    def _apply_size(self) -> None:
        metrics = QFontMetrics(self.font())
        pad_x = self._scale(10)
        pad_y = self._scale(5)
        lines = [self._text]
        if self._map_mode:
            if self._track_lines:
                lines.extend(f"● {name}" for _, name in self._track_lines)
            else:
                lines.append("No tracked items — F9 or F8 to add")
        width = max(metrics.horizontalAdvance(line) for line in lines)
        # Swatch gutter when expanded.
        if self._map_mode:
            width += self._scale(14)
        width = width + pad_x * 2 + 2
        height = self._line_height() * len(lines) + pad_y * 2
        if self._map_mode and len(lines) > 1:
            height += self._scale(2) * (len(lines) - 1)
        self.setFixedSize(max(1, width), max(1, height))

    def paintEvent(self, _event: QPaintEvent) -> None:  # ruff: ignore[invalid-function-name]
        painter = QPainter(self)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(self.rect(), self._bg)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.setFont(self.font())
        pad_x = self._scale(10)
        pad_y = self._scale(5)
        y = pad_y
        lh = self._line_height()
        gap = self._scale(2) if self._map_mode else 0

        painter.setPen(self._color)
        painter.drawText(
            pad_x,
            y,
            self.width() - pad_x * 2,
            lh,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            self._text,
        )
        y += lh + gap

        if self._map_mode:
            if self._track_lines:
                for hex_color, name in self._track_lines:
                    sw = self._scale(8)
                    painter.setBrush(QColor(hex_color))
                    painter.setPen(QColor(17, 17, 17))
                    painter.drawEllipse(pad_x, y + (lh - sw) // 2, sw, sw)
                    painter.setPen(QColor("#c9d1d9"))
                    painter.drawText(
                        pad_x + sw + self._scale(6),
                        y,
                        self.width() - pad_x * 2 - sw,
                        lh,
                        int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                        name,
                    )
                    y += lh + gap
            else:
                painter.setPen(QColor("#8b949e"))
                painter.drawText(
                    pad_x,
                    y,
                    self.width() - pad_x * 2,
                    lh,
                    int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                    "No tracked items — F9 or F8 to add",
                )
        painter.end()

    def resizeEvent(self, event: QResizeEvent) -> None:  # ruff: ignore[invalid-function-name]
        super().resizeEvent(event)
        if self.isVisible():
            self.windowHandle().requestUpdate()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # ruff: ignore[invalid-function-name]
        if event.button() == Qt.MouseButton.RightButton and self.on_quit:
            QTimer.singleShot(0, self.on_quit)
        elif event.button() == Qt.MouseButton.LeftButton and self.on_left_click:
            QTimer.singleShot(0, self.on_left_click)
        else:
            super().mousePressEvent(event)

    def _set_status(self, text: str, *, color: str) -> None:
        self._text = text
        self._color = QColor(color)
        if not self._map_mode:
            self._track_lines = []
        self._apply_size()
        self.repaint(self.rect())

    def set_scanning(self) -> None:
        self._map_mode = False
        self._track_lines = []
        self._set_status("\u25cf Scanning...", color="#888888")

    def set_active(self) -> None:
        self._map_mode = False
        self._track_lines = []
        self._set_status("\u25cf INVENTORY", color="#32CD32")

    def set_map(self, targets: list[str] | None = None) -> None:
        """Expand downward while MAP is open to show tracked items."""
        self._map_mode = True
        names = [t.strip() for t in (targets or []) if (t or "").strip()]
        keys = [target_color_key(None, n) for n in names]
        colors = assign_target_colors(keys)
        lines: list[tuple[str, str]] = []
        for n, k in zip(names, keys, strict=True):
            lines.append((colors.get(k, "#2DD4BF"), n))
        if len(lines) > _MAP_TRACK_CAP:
            extra = len(lines) - _MAP_TRACK_CAP
            lines = lines[:_MAP_TRACK_CAP]
            lines.append(("#8b949e", f"+{extra} more"))
        self._track_lines = lines
        self._set_status("\u25cf MAP (F8=filters)", color="#2DD4BF")

    def set_topside(self) -> None:
        self._map_mode = False
        self._track_lines = []
        self._set_status("\u25cf TOPSIDE", color="#58A6FF")

    def set_hotkey(self) -> None:
        self._map_mode = False
        self._track_lines = []
        self._set_status("\u25cf HOTKEY SCAN", color="#FFD700")

    def set_error(self, message: str) -> None:
        self._map_mode = False
        self._track_lines = []
        self._set_status(f"\u25cf {message}", color="#FF4444")

    def set_info(self, message: str, *, fg: str = "#5AD4A0") -> None:
        # Keep map expansion if we're still in map mode (F9 flash).
        if not self._map_mode:
            self._track_lines = []
        self._set_status(f"\u25cf {message}", color=fg)

    def hide(self) -> None:
        QWidget.hide(self)

    def show(self) -> None:
        QWidget.show(self)
        self.raise_()
