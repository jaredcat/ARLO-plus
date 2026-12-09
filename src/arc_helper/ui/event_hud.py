"""Topside map-condition Event Timer HUD (click-through)."""

from __future__ import annotations

import string
from dataclasses import dataclass

from PySide6.QtCore import QRect
from PySide6.QtCore import Qt
from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor
from PySide6.QtGui import QFont
from PySide6.QtGui import QFontMetrics
from PySide6.QtGui import QPainter
from PySide6.QtGui import QPaintEvent
from PySide6.QtWidgets import QWidget

from arc_helper.config import get_dpi_scale
from arc_helper.config import get_settings
from arc_helper.events_schedule import UPCOMING_WINDOW_S
from arc_helper.events_schedule import ScheduleEvent
from arc_helper.events_schedule import ScheduleSnapshot
from arc_helper.events_schedule import active_and_upcoming
from arc_helper.events_schedule import event_type_color
from arc_helper.events_schedule import format_countdown
from arc_helper.events_schedule import group_by_event_name
from arc_helper.map_sync import DestinationsSelection
from arc_helper.map_sync import schedule_map_label
from arc_helper.overlay_format import BG_DARK
from arc_helper.overlay_format import BORDER_COLOR
from arc_helper.ui.platform import apply_overlay_flags
from arc_helper.ui.platform import make_click_through

_DIM = QColor("#8b95a5")
_MUTED = QColor("#6b7380")
_HEADER = QColor("#9db0c7")
_ACCENT = QColor("#7cb8ff")
_FOCUS = QColor("#f0c14a")
_TIMER_ACTIVE = QColor("#d1fae5")
_TIMER_NEXT = QColor("#cbd5e1")
_BORDER = QColor(BORDER_COLOR)

_MAX_FOCUS_UPCOMING = 8
_PANEL_GAP = 10
_ALIGN_LEFT_VC = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)


def _split_timer_label(timer: str) -> tuple[str, str]:
    """Split a focus timer into its word prefix and the digit clock."""
    for tag in ("ends ", "in "):
        if timer.startswith(tag):
            return tag, timer[len(tag) :]
    return "", timer


@dataclass
class _PaintGeom:
    """Layout numbers shared by one panel paint."""

    lh: int
    pad_x: int
    gutter: int
    accent_w: int
    indent: int
    inner_right: int
    y: int


@dataclass(frozen=True)
class _HudRow:
    kind: str  # title | section | event_group | map_line | note | spacer
    event_name: str = ""
    map_name: str = ""
    timer: str = ""
    note: str = ""
    event_color: str = ""
    upcoming: bool = False
    focus: bool = False


class _EventsPanel(QWidget):
    """One opaque panel (active or next) painted from a row list."""

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.dpi_scale = get_dpi_scale()
        self._rows: list[_HudRow] = []
        self._footer = ""
        self._col_map = 0
        self._col_timer = 0
        apply_overlay_flags(self, click_through=True)
        self.setWindowTitle(title)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, on=False)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, on=True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, on=True)
        self.setFont(QFont("Segoe UI", self._scale(10)))
        self.hide()

    def _scale(self, value: int) -> int:
        return max(1, int(value / max(self.dpi_scale, 1.0)))

    def timer_font(self) -> QFont:
        """Tabular timers — monospace so digits do not shift the column."""
        font = QFont("DejaVu Sans Mono", self._scale(10))
        if not font.exactMatch():
            font = QFont("Consolas", self._scale(10))
        if not font.exactMatch():
            font = QFont("monospace", self._scale(10))
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setFixedPitch(True)
        return font

    def set_content(
        self,
        rows: list[_HudRow],
        *,
        footer: str = "",
        col_map: int = 0,
        col_timer: int = 0,
        min_width: int = 0,
    ) -> None:
        self._rows = rows
        self._footer = footer
        self._col_map = col_map
        self._col_timer = col_timer
        self._apply_size(min_width=min_width)
        self.repaint(self.rect())

    def _content_width(self) -> int:
        metrics = QFontMetrics(self.font())
        timer_metrics = QFontMetrics(self.timer_font())
        pad_x = self._scale(12)
        gutter = self._scale(10)
        accent = self._scale(3)
        indent = self._scale(14)
        # Event-group rows: name + optional focus timer (measure with timer font).
        group_w = 0
        for r in self._rows:
            if r.kind != "event_group":
                continue
            w = metrics.horizontalAdvance(r.event_name)
            if r.timer:
                w += gutter + max(
                    self._col_timer, timer_metrics.horizontalAdvance(r.timer)
                )
            group_w = max(group_w, w)
        map_block = (
            accent + self._scale(8) + indent + self._col_map + gutter + self._col_timer
            if self._col_map or self._col_timer
            else 0
        )
        text_w = max(
            (
                metrics.horizontalAdvance(r.note)
                for r in self._rows
                if r.kind in {"title", "section", "note"}
            ),
            default=0,
        )
        footer_w = metrics.horizontalAdvance(self._footer) if self._footer else 0
        return max(group_w + accent + self._scale(8), map_block, text_w, footer_w) + (
            pad_x * 2
        )

    def _row_height(self, row: _HudRow, lh: int) -> int:
        if row.kind == "spacer":
            return self._scale(6)
        if row.kind == "section":
            return lh + self._scale(4)
        if row.kind == "title":
            return lh + self._scale(6)
        if row.kind == "event_group":
            return lh + self._scale(4)
        return lh + self._scale(2)

    def _apply_size(self, *, min_width: int = 0) -> None:
        lh = QFontMetrics(self.font()).height()
        pad_y = self._scale(10)
        height = pad_y * 2
        if self._footer:
            height += lh + self._scale(4)
        for row in self._rows:
            height += self._row_height(row, lh)
        width = max(self._content_width(), min_width, 1)
        self.setFixedSize(width, max(1, height))

    def _draw_timer(
        self,
        painter: QPainter,
        *,
        right: int,
        y: int,
        lh: int,
        text: str,
        color: QColor,
    ) -> None:
        """Flush-right timer with fixed digit cells (no proportional jitter).

        Digits are packed into equal cells and the whole block is anchored to
        ``right`` — do not left-pack inside a wider ``col_timer`` gutter.
        """
        font = self.timer_font()
        painter.setFont(font)
        painter.setPen(color)
        metrics = QFontMetrics(font)
        cell = max(metrics.horizontalAdvance(c) for c in string.digits)
        total = cell * len(text)
        x = right - total
        for ch in text:
            painter.drawText(
                QRect(x, y, cell, lh),
                int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
                ch,
            )
            x += cell

    def _paint_label(
        self,
        painter: QPainter,
        text: str,
        geom: _PaintGeom,
        *,
        bold: bool,
        color: QColor,
        tracking: bool = False,
    ) -> None:
        font = QFont(self.font())
        if bold:
            font.setBold(True)
        if tracking:
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0.8)
        painter.setFont(font)
        painter.setPen(color)
        painter.drawText(
            geom.pad_x,
            geom.y,
            self.width() - geom.pad_x * 2,
            geom.lh,
            _ALIGN_LEFT_VC,
            text,
        )
        painter.setFont(self.font())

    def _paint_note(self, painter: QPainter, row: _HudRow, geom: _PaintGeom) -> None:
        painter.setPen(_MUTED)
        note_x = geom.pad_x + geom.accent_w + self._scale(8)
        painter.drawText(
            note_x,
            geom.y,
            self.width() - note_x - geom.pad_x,
            geom.lh,
            _ALIGN_LEFT_VC,
            row.note,
        )

    def _paint_group_timer(
        self, painter: QPainter, row: _HudRow, geom: _PaintGeom
    ) -> None:
        """Focus rows: ``ends`` / ``in`` then a flush-right digit block."""
        prefix, clock = _split_timer_label(row.timer)
        color = _TIMER_NEXT if row.upcoming else _TIMER_ACTIVE
        if not prefix:
            self._draw_timer(
                painter,
                right=geom.inner_right,
                y=geom.y,
                lh=geom.lh,
                text=clock,
                color=color,
            )
            return
        font = self.timer_font()
        metrics = QFontMetrics(font)
        cell = max(metrics.horizontalAdvance(char) for char in string.digits)
        clock_w = cell * len(clock)
        label = prefix.rstrip()
        gap = self._scale(6)
        label_w = metrics.horizontalAdvance(label)
        painter.setFont(font)
        painter.setPen(color)
        painter.drawText(
            QRect(
                geom.inner_right - clock_w - gap - label_w,
                geom.y,
                label_w,
                geom.lh,
            ),
            _ALIGN_LEFT_VC,
            label,
        )
        self._draw_timer(
            painter,
            right=geom.inner_right,
            y=geom.y,
            lh=geom.lh,
            text=clock,
            color=color,
        )

    def _paint_event_group(
        self,
        painter: QPainter,
        row: _HudRow,
        geom: _PaintGeom,
        metrics: QFontMetrics,
    ) -> None:
        color = QColor(row.event_color or "#94a3b8")
        if row.upcoming and not row.focus:
            color = QColor(color)
            color.setAlpha(230)
        x = geom.pad_x
        bar = QRect(x, geom.y + self._scale(1), geom.accent_w, geom.lh - self._scale(2))
        painter.fillRect(bar, color)
        x += geom.accent_w + self._scale(8)
        font = QFont(self.font())
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(color)
        timer_gutter = self._col_timer + geom.gutter if row.timer else 0
        name_w = geom.inner_right - x - timer_gutter
        painter.drawText(
            QRect(x, geom.y, max(1, name_w), geom.lh),
            _ALIGN_LEFT_VC,
            metrics.elidedText(
                row.event_name, Qt.TextElideMode.ElideRight, max(1, name_w)
            ),
        )
        if row.timer:
            self._paint_group_timer(painter, row, geom)
        painter.setFont(self.font())

    def _paint_map_line(
        self,
        painter: QPainter,
        row: _HudRow,
        geom: _PaintGeom,
        metrics: QFontMetrics,
    ) -> None:
        x = geom.pad_x + geom.accent_w + self._scale(8) + geom.indent
        painter.setPen(_DIM)
        map_w = max(self._col_map, self._scale(40))
        painter.drawText(
            QRect(x, geom.y, map_w, geom.lh),
            _ALIGN_LEFT_VC,
            metrics.elidedText(row.map_name, Qt.TextElideMode.ElideRight, map_w),
        )
        self._draw_timer(
            painter,
            right=geom.inner_right,
            y=geom.y,
            lh=geom.lh,
            text=row.timer,
            color=_TIMER_NEXT if row.upcoming else _TIMER_ACTIVE,
        )
        painter.setFont(self.font())

    def _paint_row(
        self,
        painter: QPainter,
        row: _HudRow,
        geom: _PaintGeom,
        metrics: QFontMetrics,
    ) -> int:
        height = self._row_height(row, geom.lh)
        if row.kind == "spacer":
            return geom.y + height
        if row.kind == "title":
            self._paint_label(painter, row.note, geom, bold=True, color=_ACCENT)
            return geom.y + height
        if row.kind == "section":
            color = _FOCUS if row.note.startswith("FOCUSED") else _HEADER
            self._paint_label(
                painter, row.note, geom, bold=True, color=color, tracking=True
            )
            return geom.y + height
        if row.kind == "note":
            self._paint_note(painter, row, geom)
            return geom.y + height
        if row.kind == "event_group":
            self._paint_event_group(painter, row, geom, metrics)
            return geom.y + height
        self._paint_map_line(painter, row, geom, metrics)
        return geom.y + height

    def _paint_footer(self, painter: QPainter, geom: _PaintGeom) -> None:
        painter.setPen(_MUTED)
        painter.drawText(
            geom.pad_x,
            geom.y + self._scale(4),
            self.width() - geom.pad_x * 2,
            geom.lh,
            _ALIGN_LEFT_VC,
            self._footer,
        )

    def paintEvent(self, _event: QPaintEvent) -> None:  # ruff: ignore[invalid-function-name]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(self.rect(), QColor(BG_DARK))
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)

        # Subtle border so the two stacked boxes read as separate cards.
        painter.setPen(_BORDER)
        painter.drawRect(0, 0, self.width() - 1, self.height() - 1)

        painter.setFont(self.font())
        metrics = QFontMetrics(self.font())
        geom = _PaintGeom(
            lh=metrics.height(),
            pad_x=self._scale(12),
            gutter=self._scale(10),
            accent_w=self._scale(3),
            indent=self._scale(14),
            inner_right=self.width() - self._scale(12),
            y=self._scale(10),
        )
        for row in self._rows:
            geom.y = self._paint_row(painter, row, geom, metrics)
        if self._footer:
            self._paint_footer(painter, geom)
        painter.end()


class EventTimerHud(QWidget):
    """Three stacked panels: focused (optional), active, then upcoming."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.dpi_scale = get_dpi_scale()
        self._snap: ScheduleSnapshot | None = None
        self._selection = DestinationsSelection()
        self._force_hidden = False
        # Facade widget is unused visually; panels are the real overlays.
        self.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, on=True)
        self.hide()

        self._focus = _EventsPanel("ARLO Events Focus")
        self._now = _EventsPanel("ARLO Events")
        self._next = _EventsPanel("ARLO Events Next")
        self._locked_width = 0
        self._locked_col_timer = 0
        settings = get_settings()
        self._hud_x = settings.events.hud_x
        self._hud_y = settings.events.hud_y
        self._now.move(self._hud_x, self._hud_y)

        self._tick = QTimer(self)
        self._tick.timeout.connect(self._rebuild)
        # One rebuild per second is enough for HH:MM:SS; selection OCR must not
        # force extra layout passes (that was making timers jitter).
        self._tick.setInterval(1000)

    def _panels(self) -> tuple[_EventsPanel, ...]:
        return (self._focus, self._now, self._next)

    def _scale(self, value: int) -> int:
        return max(1, int(value / max(self.dpi_scale, 1.0)))

    def set_schedule(self, snap: ScheduleSnapshot | None) -> None:
        self._snap = snap
        self._rebuild()

    def set_selection(self, selection: DestinationsSelection | None) -> None:
        new = selection or DestinationsSelection()
        changed = (
            new.map_id != self._selection.map_id
            or new.map_label != self._selection.map_label
            or new.condition_name != self._selection.condition_name
            or new.region != self._selection.region
        )
        self._selection = new
        if changed:
            self._rebuild()

    def show_for_topside(self) -> None:
        if self._force_hidden or not get_settings().events.hud:
            self.hide_hud()
            return
        first_show = not self._now.isVisible()
        # Active + next always; focus panel visibility is decided in _rebuild.
        for panel in (self._now, self._next):
            if not panel.isVisible():
                QWidget.show(panel)
                panel.raise_()
                make_click_through(panel)
        if first_show:
            self._rebuild()
        if not self._tick.isActive():
            self._tick.start()

    def hide_hud(self) -> None:
        self._tick.stop()
        self._selection = DestinationsSelection()
        self._locked_width = 0
        self._locked_col_timer = 0
        for panel in self._panels():
            panel.hide()

    def toggle_force_hidden(self) -> None:
        self._force_hidden = not self._force_hidden
        if self._force_hidden:
            self.hide_hud()
        else:
            self.show_for_topside()

    def _focus_map_label(self) -> str:
        sel = self._selection
        if not sel.has_selection:
            return ""
        return schedule_map_label(sel.map_id, sel.map_label)

    @staticmethod
    def _same_map(a: str, b: str) -> bool:
        ca = "".join((a or "").lower().split())
        cb = "".join((b or "").lower().split())
        return bool(ca and cb and (ca == cb or ca in cb or cb in ca))

    def _append_grouped(
        self,
        rows: list[_HudRow],
        events: list[ScheduleEvent],
        *,
        upcoming: bool,
        exclude_map: str = "",
    ) -> int:
        if exclude_map:
            events = [e for e in events if not self._same_map(e.map_name, exclude_map)]
        groups = group_by_event_name(events, upcoming=upcoming)
        lines = 0
        for name, maps in groups:
            color = event_type_color(name)
            rows.append(
                _HudRow(
                    kind="event_group",
                    event_name=name,
                    event_color=color,
                    upcoming=upcoming,
                )
            )
            for e in maps:
                timer = (
                    format_countdown(e.seconds_to_start())
                    if upcoming
                    else format_countdown(e.seconds_to_end())
                )
                rows.append(
                    _HudRow(
                        kind="map_line",
                        event_name=name,
                        map_name=e.map_name,
                        timer=timer,
                        event_color=color,
                        upcoming=upcoming,
                    )
                )
                lines += 1
        return lines

    @staticmethod
    def _focus_event_row(event: ScheduleEvent, *, upcoming: bool) -> _HudRow:
        if upcoming:
            timer = f"in {format_countdown(event.seconds_to_start())}"
        else:
            timer = f"ends {format_countdown(event.seconds_to_end())}"
        return _HudRow(
            kind="event_group",
            event_name=event.name,
            timer=timer,
            event_color=event_type_color(event.name),
            upcoming=upcoming,
            focus=True,
        )

    @staticmethod
    def _condition_rank(event: ScheduleEvent, needle: str) -> tuple[int, int, str]:
        hit = 0 if needle in event.name.lower() else 1
        return (hit, event.start_ms, event.name)

    def _prefer_card_condition(
        self, events: list[ScheduleEvent]
    ) -> list[ScheduleEvent]:
        needle = (self._selection.condition_name or "").lower()
        if not needle:
            return list(events)
        return sorted(events, key=lambda event: self._condition_rank(event, needle))

    def _append_focus_active(
        self, rows: list[_HudRow], active: list[ScheduleEvent]
    ) -> list[ScheduleEvent]:
        rows.append(_HudRow(kind="note", note="On now"))
        ordered = self._prefer_card_condition(active)
        if ordered:
            rows.extend(
                self._focus_event_row(event, upcoming=False) for event in ordered
            )
        else:
            rows.append(_HudRow(kind="note", note="Nothing active"))
        return ordered

    def _note_if_condition_missing(
        self,
        rows: list[_HudRow],
        active: list[ScheduleEvent],
        upcoming: list[ScheduleEvent],
    ) -> None:
        condition = self._selection.condition_name
        if not condition:
            return
        needle = condition.lower()
        in_schedule = any(
            needle in event.name.lower() for event in (*active, *upcoming)
        )
        if not in_schedule:
            rows.append(_HudRow(kind="note", note=f"{condition} — not in next 12h"))

    def _append_focus_upcoming(
        self, rows: list[_HudRow], upcoming: list[ScheduleEvent]
    ) -> None:
        shown = 0
        for event in upcoming:
            if shown >= _MAX_FOCUS_UPCOMING:
                break
            rows.append(self._focus_event_row(event, upcoming=True))
            shown += 1
        if shown == 0:
            rows.append(_HudRow(kind="note", note="Nothing in the next 12h"))

    def _rebuild_focus(self, rows: list[_HudRow]) -> None:
        sel = self._selection
        if not sel.has_selection:
            return
        focus_map = self._focus_map_label()
        title = sel.map_label or focus_map or "Selected"
        rows.append(_HudRow(kind="section", note=f"FOCUSED · {title.upper()}"))

        if not focus_map or focus_map.lower() == "practice range":
            rows.append(_HudRow(kind="note", note="No schedule for this destination"))
            return

        active, upcoming = active_and_upcoming(
            self._snap,
            map_name=focus_map,
            upcoming_within_s=UPCOMING_WINDOW_S,
        )
        active_ordered = self._append_focus_active(rows, active)
        rows.append(_HudRow(kind="note", note="Up next on this map"))
        upcoming_ordered = self._prefer_card_condition(upcoming)
        self._note_if_condition_missing(rows, active_ordered, upcoming_ordered)
        self._append_focus_upcoming(rows, upcoming_ordered)

    def _measure_columns(self, rows: list[_HudRow]) -> tuple[int, int]:
        metrics = QFontMetrics(self._now.font())
        timer_metrics = QFontMetrics(self._now.timer_font())
        map_w = 0
        cell = max(timer_metrics.horizontalAdvance(c) for c in string.digits)
        # Reserve HH:MM:SS (8 cells); under-1h MM:SS is shorter and flush-right.
        timer_w = max(
            cell * 8,
            timer_metrics.horizontalAdvance("ends 00:00:00"),
            timer_metrics.horizontalAdvance("in 00:00:00"),
        )
        for row in rows:
            if row.kind == "map_line" and row.map_name:
                map_w = max(map_w, metrics.horizontalAdvance(row.map_name))
            if row.timer:
                if row.timer.startswith(("ends ", "in ")):
                    timer_w = max(timer_w, timer_metrics.horizontalAdvance(row.timer))
                else:
                    timer_w = max(timer_w, cell * len(row.timer))
        map_cap = metrics.horizontalAdvance("Stella MontisXX")
        return (min(map_w, map_cap) if map_w else 0, timer_w)

    def _region_label(self) -> str:
        if self._snap is not None:
            region = self._snap.region
        else:
            from arc_helper.events_schedule import resolve_events_region

            region = resolve_events_region()
        return region.replace("-", " ")

    def _append_window_rows(
        self,
        rows: list[_HudRow],
        events: list[ScheduleEvent],
        *,
        upcoming: bool,
        exclude_map: str,
        empty_note: str,
    ) -> None:
        if not events:
            rows.append(_HudRow(kind="note", note=empty_note))
            return
        if (
            self._append_grouped(
                rows, events, upcoming=upcoming, exclude_map=exclude_map
            )
            == 0
        ):
            rows.append(_HudRow(kind="note", note="Only on focused map"))

    def _place_panels(self, *, show_focus: bool, shared_w: int) -> None:
        gap = self._scale(_PANEL_GAP)
        y = self._hud_y
        if show_focus:
            self._focus.setFixedWidth(shared_w)
            self._focus.move(self._hud_x, y)
            if not self._focus.isVisible():
                QWidget.show(self._focus)
                self._focus.raise_()
                make_click_through(self._focus)
            y += self._focus.height() + gap
        else:
            self._focus.hide()

        self._now.setFixedWidth(shared_w)
        self._now.move(self._hud_x, y)
        y += self._now.height() + gap
        self._next.setFixedWidth(shared_w)
        self._next.move(self._hud_x, y)

    def _rebuild(self) -> None:
        focus_rows: list[_HudRow] = []
        now_rows: list[_HudRow] = []
        next_rows: list[_HudRow] = []

        region_label = self._region_label()
        self._rebuild_focus(focus_rows)

        focus_map = self._focus_map_label()
        active, upcoming = active_and_upcoming(
            self._snap, upcoming_within_s=UPCOMING_WINDOW_S
        )

        now_rows.extend(
            (
                _HudRow(kind="title", note=f"Map conditions · {region_label}"),
                _HudRow(kind="section", note="ACTIVE"),
            )
        )
        self._append_window_rows(
            now_rows,
            active,
            upcoming=False,
            exclude_map=focus_map,
            empty_note="None right now",
        )

        hours = max(1, int(UPCOMING_WINDOW_S // 3600))
        next_rows.append(_HudRow(kind="section", note=f"NEXT · {hours}H"))
        self._append_window_rows(
            next_rows,
            upcoming,
            upcoming=True,
            exclude_map=focus_map,
            empty_note="None in the next 12h",
        )

        all_rows = focus_rows + now_rows + next_rows
        col_map, col_timer = self._measure_columns(all_rows)
        # Never shrink the timer column / panel width while the HUD is open.
        self._locked_col_timer = max(self._locked_col_timer, col_timer)
        col_timer = self._locked_col_timer

        show_focus = bool(focus_rows)
        if show_focus:
            self._focus.set_content(
                focus_rows,
                col_map=col_map,
                col_timer=col_timer,
                min_width=self._locked_width,
            )
        self._now.set_content(
            now_rows,
            col_map=col_map,
            col_timer=col_timer,
            min_width=self._locked_width,
        )
        self._next.set_content(
            next_rows,
            footer="Metaforge · Destinations only",
            col_map=col_map,
            col_timer=col_timer,
            min_width=self._locked_width,
        )

        widths = [self._now.width(), self._next.width(), self._locked_width]
        if show_focus:
            widths.append(self._focus.width())
        shared_w = max(widths)
        self._locked_width = shared_w
        self._place_panels(show_focus=show_focus, shared_w=shared_w)
