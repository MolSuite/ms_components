"""The selected job: its KPIs, grid of chunk ranges, and detail tabs."""
from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QGuiApplication, QPainter, QPainterPath, QPalette, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractScrollArea,
    QApplication,
    QFrame,
    QGridLayout,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QTabWidget,
    QToolTip,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ms_components.ms_monitor.formatting import format_duration, format_elapsed, format_speed, plural
from ms_components.ms_monitor.jobs import badge_of, status_color
from ms_components.ms_monitor.models import ChunkGroups, FailureState, JobMonitorState, TaskMonitorState
from ms_components.ms_monitor.palette import P
from ms_components.theme import font

SLOW = 2.5  # a task that has run this many times what its chunks take on average reads as slow

# ms_flow's chunk byte: 0 pending, 1 assigned (in a task), 2 done, 3 failed, 4 computed (its result on
# the way to the app, which writes it; done once delivered: shown as "writing", "computed" reads as done). "assigned", not "running": what runs is
# a task (`tasks_running`, "executing"), and one carries several chunks.
_STATES = ("pending", "assigned", "done", "failed", "writing")
_LEGEND = (2, 4, 1, 0, 3)
_TABLE = (2, 4, 1, 0)  # the progress card's counts, in the bar's order
_CHUNK_COUNTS = tuple(tuple(int(at == state) for at in range(5)) for state in range(5))


def reason(text: str) -> str:
    """The semantic message: the last non-empty line of a traceback, the first of anything else."""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    return lines[-1] if any(line.startswith("Traceback") for line in lines) else lines[0]


def _pal() -> QPalette:
    app = QApplication.instance()
    return app.palette() if app else QPalette()


def _colors() -> list[QColor]:
    """By chunk byte: pending, running, done, failed, computed (done halfway to pending)."""
    pal = _pal()
    pending, done = pal.color(QPalette.ColorRole.Mid), QColor(P["ok"])
    computed = QColor((pending.red() + done.red()) // 2, (pending.green() + done.green()) // 2,
                      (pending.blue() + done.blue()) // 2)
    return [pending, pal.color(QPalette.ColorRole.Highlight), done, QColor(P["error"]), computed]


def _swatch(color: QColor | str, text: str) -> str:
    return f"<span style='color:{QColor(color).name()}'>■</span>&nbsp;{text}"


def layout_cells(n: int, width: int, height: int, max_size: int = 22) -> tuple[int, int, int]:
    """Return the largest cell size, gap and number of columns that fit."""
    for size in range(max_size, 3, -1):
        gap = 4 if size > 22 else 2 if size >= 10 else 1
        pitch = size + gap
        rows, cols = max(1, (height + gap) // pitch), max(1, (width + gap) // pitch)
        if rows * cols >= n:
            return size, gap, cols
    return 4, 1, max(1, (width + 1) // 5)


class ChunkGrid(QWidget):
    """Fixed chunk ranges in source order, with completion drawn from the bottom up."""

    group_clicked = Signal(int)

    def __init__(self, parent=None, *, cell_size: int | None = None):
        super().__init__(parent)
        self.setMinimumHeight(80)
        self.setMouseTracking(True)
        self.groups: ChunkGroups | None = None
        self.first = 0
        self.selected: int | None = None
        self._cell_size = cell_size
        self._offset = 0
        self._geometry: list[tuple[QRectF, QPainterPath, QPainterPath]] = []
        self._pitch, self._columns = 1, 1

    def set_groups(self, groups: ChunkGroups | None, *, first: int = 0, offset: int = 0) -> None:
        previous = self.groups
        if groups == previous and first == self.first and offset == self._offset:
            return
        self.groups = groups
        self.first = first
        self._offset = offset
        if groups is None or previous is None or (groups.total, groups.per_cell) != (previous.total, previous.per_cell):
            self._layout()
        interactive = groups is not None and groups.per_cell > 1
        if interactive != (previous is not None and previous.per_cell > 1):
            self.setCursor(Qt.PointingHandCursor if interactive else Qt.ArrowCursor)
            self.setFocusPolicy(Qt.StrongFocus if interactive else Qt.NoFocus)
        self.update()
        self._refresh_tooltip()

    def _refresh_tooltip(self) -> None:
        """An open tooltip says the counts of this poll, not of when it opened."""
        if not (QToolTip.isVisible() and self.underMouse()):
            return
        pos = self.mapFromGlobal(QCursor.pos())
        at = self._cell_at(pos)
        if at is not None:
            QToolTip.showText(QCursor.pos(), self._cell_tooltip(at), self)

    def select(self, at: int | None) -> None:
        if at != self.selected:
            self.selected = at
            self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout()

    def _layout(self) -> None:
        self._geometry.clear()
        if self.groups is None:
            return
        n = len(self.groups.counts)
        if self._cell_size is None:
            size, gap, self._columns = layout_cells(n, self.width(), self.height(), 36 if self.groups.per_cell > 1 else 22)
        else:
            size, gap = self._cell_size, 2
            self._columns = max(1, (self.width() + gap) // (size + gap))
        self._pitch = size + gap
        radius = min(4.0, size / 4)
        for at in range(n):
            row, column = divmod(at, self._columns)
            rect = QRectF(column * self._pitch, row * self._pitch, size, size)
            body, border = QPainterPath(), QPainterPath()
            body.addRoundedRect(rect, radius, radius)
            border.addRoundedRect(rect.adjusted(1, 1, -1, -1), radius - 1, radius - 1)
            self._geometry.append((rect, body, border))

    def paintEvent(self, _):
        if self.groups is None:
            return
        p = QPainter(self)
        p.translate(0, -self._offset)
        p.setRenderHint(QPainter.Antialiasing)
        pending_color, running_color, done_color, failed_color, computed_color = _colors()
        running_pen = QPen(running_color, 2)
        p.setPen(Qt.NoPen)
        p.setBrush(failed_color)
        for (rect, body, border), (pending, running, done, failed, computed) in zip(self._geometry, self.groups.counts):
            total = pending + running + done + failed + computed
            single_failure = total == 1 and failed == 1
            color = pending_color
            if done == total:
                color = done_color
            elif done + computed == total:
                color = computed_color
            elif single_failure:
                color = failed_color
            p.fillPath(body, color)
            # From the bottom: done, then computed over it.
            for share, hue in ((done + computed, computed_color), (done, done_color)):
                if 0 < share < total:
                    fill = rect.height() * share / total
                    p.save()
                    p.setClipRect(QRectF(rect.left(), rect.bottom() - fill, rect.width(), fill))
                    p.fillPath(body, hue)
                    p.restore()
            if running:
                p.strokePath(border, running_pen)
            if failed and not single_failure:
                diameter = max(2.0, min(8.0, rect.width() / 4))
                inset = max(1.0, min(5.0, rect.width() / 7))
                p.drawEllipse(QRectF(rect.right() - inset - diameter, rect.top() + inset, diameter, diameter))
        if self.selected is not None and self.selected < len(self._geometry):
            rect = self._geometry[self.selected][0].adjusted(3, 3, -3, -3)
            p.setPen(QPen(self.palette().color(QPalette.ColorRole.Text), 1, Qt.DashLine))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(rect, 2, 2)

    def _cell_at(self, pos) -> int | None:
        if pos.y() < 0:
            return None
        row, column = (pos.y() + self._offset) // self._pitch, pos.x() // self._pitch
        at = row * self._columns + column
        if 0 <= column < self._columns and 0 <= at < len(self._geometry):
            if self._geometry[at][0].toRect().translated(0, -self._offset).contains(pos):
                return at
        return None

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.groups is not None and self.groups.per_cell > 1:
            at = self._cell_at(event.position().toPoint())
            if at is not None:
                self.group_clicked.emit(at)
                return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        moves = {Qt.Key_Left: -1, Qt.Key_Right: 1, Qt.Key_Up: -self._columns, Qt.Key_Down: self._columns}
        key = event.key()
        if self.groups is not None and self.groups.per_cell > 1 and key in moves:
            at = 0 if self.selected is None else self.selected + moves[key]
            self.group_clicked.emit(max(0, min(at, len(self._geometry) - 1)))
            return
        super().keyPressEvent(event)

    def event(self, event):
        if event.type() != QEvent.Type.ToolTip:
            return super().event(event)
        at = self._cell_at(event.pos())
        if at is not None:
            rect = self._geometry[at][0].toRect().translated(0, -self._offset)
            QToolTip.showText(event.globalPos(), self._cell_tooltip(at), self, rect)
        else:
            QToolTip.hideText()
        return True

    def _cell_tooltip(self, at: int) -> str:
        groups = self.groups
        first = self.first + at * groups.per_cell + 1
        counts = groups.counts[at]
        end = first + sum(counts) - 1
        title = f"Chunk {first:,}" if first == end else f"Chunks {first:,}–{end:,}"
        stats = " · ".join(f"{counts[state]:,} {_STATES[state]}" for state in _LEGEND)
        return f"{title}\n{stats}\n{counts[2] / sum(counts):.1%} done"


class _ChunkScroll(QAbstractScrollArea):
    """Scroll the selected range by pixels, keeping only the visible rows in the grid."""

    user_scrolled = Signal()
    _CELL, _GAP = 18, 2
    _PITCH = _CELL + _GAP

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFrameShape(QFrame.NoFrame)
        self.setMinimumHeight(80)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setAccessibleName("Individual chunks in selected group")
        self.grid = ChunkGrid(self.viewport(), cell_size=self._CELL)
        self.grid.installEventFilter(self)
        self._states = b""
        self._start = self._end = 0
        self._active: int | None = None
        self._columns, self._height = 1, 1
        self.verticalScrollBar().setSingleStep(self._PITCH)
        self.verticalScrollBar().actionTriggered.connect(self._manual_scroll)

    def set_chunks(self, states: bytes, start: int, end: int, active: int | None) -> None:
        reset = start != self._start
        self._states, self._start, self._end, self._active = states, start, end, active
        self._refresh(reset=reset)

    def _refresh(self, *, reset: bool = False) -> None:
        bar = self.verticalScrollBar()
        area = self.maximumViewportSize()
        width, height = max(1, area.width()), max(1, area.height())
        total = self._end - self._start
        columns = max(1, (width + self._GAP) // self._PITCH)
        rows = (total + columns - 1) // columns
        if rows * self._PITCH - self._GAP > height:
            width = max(1, width - bar.sizeHint().width())
            columns = max(1, (width + self._GAP) // self._PITCH)
            rows = (total + columns - 1) // columns
        self._columns, self._height = columns, height
        self.grid.resize(width, height)
        bar.setPageStep(height)
        bar.setRange(0, max(0, rows * self._PITCH - self._GAP - height))
        top = 0 if reset else bar.value()
        if self._active is not None:
            y = (self._active - self._start) // columns * self._PITCH
            if not top <= y <= top + height - self._CELL:
                centered = y - (height - self._CELL) // 2
                top = max(0, centered // self._PITCH * self._PITCH)
        with QSignalBlocker(bar):
            bar.setValue(top)
        self._draw()

    def _draw(self) -> None:
        row, offset = divmod(self.verticalScrollBar().value(), self._PITCH)
        rows = (offset + self._height + self._PITCH - 1) // self._PITCH
        first = self._start + row * self._columns
        last = min(self._end, first + rows * self._columns)
        if last <= first:
            self.grid.set_groups(None)
            return
        states = self._states[first:last]
        counts = tuple(_CHUNK_COUNTS[state] for state in states) + (_CHUNK_COUNTS[0],) * (last - first - len(states))
        self.grid.set_groups(ChunkGroups(last - first, 1, counts), first=first, offset=offset)
        active = self._active
        self.grid.select(active - first if active is not None and first <= active < last else None)

    def _manual_scroll(self) -> None:
        self._active = None
        self.user_scrolled.emit()

    def scrollContentsBy(self, dx, dy):
        self._draw()

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Wheel and watched is self.grid:
            self.wheelEvent(event)
            return event.isAccepted()
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refresh()


class _StackBar(QWidget):
    """Done, computed, running, failed and pending as one bar."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(6)
        self.parts = (0, 0, 0, 0, 0)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect())
        clip = QPainterPath()
        clip.addRoundedRect(r, 3, 3)
        p.setClipPath(clip)
        colors = _colors()
        p.fillRect(r, colors[0])
        total, x = sum(self.parts), 0.0
        if not total:
            return
        for part, hue in zip(self.parts, (colors[2], colors[4], colors[1], colors[3])):
            w = r.width() * part / total
            p.fillRect(QRectF(x, 0, w, r.height()), hue)
            x += w


class _Trend(QWidget):
    """The speed over the last minutes, its own scale: an area and its line."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(84, 30)
        self.values: list[float] = []

    def paintEvent(self, _):
        if len(self.values) < 2:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h, top = self.width(), self.height() - 1, max(self.values) or 1.0
        step = w / (len(self.values) - 1)
        points = [QPointF(i * step, h - (h - 2) * v / top) for i, v in enumerate(self.values)]
        accent = _pal().color(QPalette.ColorRole.Highlight)
        area = QPainterPath(QPointF(0, h))
        for point in points:
            area.lineTo(point)
        area.lineTo(QPointF(w, h))
        fill = QColor(accent)
        fill.setAlphaF(0.18)
        p.fillPath(area, fill)
        p.setPen(QPen(accent, 1.4))
        p.drawPolyline(points)


def _muted(text: str = "", px: float = 11.5) -> QLabel:
    label = QLabel(text)
    label.setStyleSheet(f"color:palette(placeholder-text); font-size:{px}px;")
    return label


class _Kpi(QFrame):
    """A card: a title (and something at its right), a big value (and something at its right),
    a line under it. A bar of the accent color runs down its left edge.

    `widest` are the longest (value, unit, line) it is made for: it keeps their room, so the cards
    do not move as the numbers grow. `field` is the value whose width the unit starts after."""

    def __init__(self, title: str, parent=None, *, widest: tuple[tuple[str, str, str], ...] = (), field: str = ""):
        super().__init__(parent)
        self.accent: str | None = None
        self._widest, self._field = widest, field
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(15, 8, 13, 8)
        self.grid.setHorizontalSpacing(8)
        self.grid.setVerticalSpacing(2)
        self.head = QLabel(title.upper(), self)
        head_font = QFont(self.head.font())
        head_font.setLetterSpacing(QFont.PercentageSpacing, 108)
        self.head.setFont(head_font)
        self.head.setStyleSheet("color:palette(placeholder-text); font-size:10.5px; font-weight:600;")
        self.value = QLabel("—", self)
        self.unit = _muted("", 12.5)
        self.sub = _muted()
        value_row = self._value_row = QHBoxLayout()
        value_row.setSpacing(5)
        value_row.addWidget(self.value, 0, Qt.AlignBaseline)
        value_row.addWidget(self.unit, 0, Qt.AlignBaseline)
        value_row.addStretch(1)
        self.grid.addWidget(self.head, 0, 0)
        self.grid.addLayout(value_row, 1, 0)
        self.grid.addWidget(self.sub, 2, 0, 1, 2)
        self.grid.setColumnStretch(0, 1)
        self.set("—")

    def set(self, value: str, sub: str = "", accent: str | None = None, *, color: str | None = None, unit: str = "") -> None:
        self.value.setText(value)
        self.value.setStyleSheet(f"font-size:22px; font-weight:600;{f' color:{color};' if color else ''}")
        self.unit.setText(unit)
        self.sub.setText(sub)
        self._keep_room()
        if accent != self.accent:
            self.accent = accent
            self.update()

    def _keep_room(self) -> None:
        """Measured each time: the font is the theme's, and it can change."""
        if not self._widest:
            return
        for label in (self.value, self.unit, self.sub):
            label.ensurePolished()
        value, unit, sub = (label.fontMetrics().horizontalAdvance for label in (self.value, self.unit, self.sub))
        self.value.setMinimumWidth(value(self._field) + 2 if self._field else 0)  # a label rounds its text up
        self.grid.setColumnMinimumWidth(0, max(
            max(value(v) + 2 + (self._value_row.spacing() + unit(u) if u else 0), sub(line)) for v, u, line in self._widest))

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        pal = _pal()
        p.setPen(QPen(pal.color(QPalette.ColorRole.Mid), 1))
        p.setBrush(pal.color(QPalette.ColorRole.Base))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)
        if self.accent:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(self.accent))
            p.drawRoundedRect(QRectF(1, 9, 3, self.height() - 18), 1.5, 1.5)


class _ErrorBox(QStyledItemDelegate):
    """A group of failures: how many and the message, then its share of the failures."""

    def sizeHint(self, option, index) -> QSize:
        return QSize(200, 50 if index.data(Qt.UserRole + 1) else 30)

    def paint(self, p: QPainter, option, index) -> None:
        many, share = index.data(Qt.UserRole + 1), index.data(Qt.UserRole + 2)
        pal = _pal()
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(option.rect).adjusted(1, 3, -1, -3)
        selected = bool(option.state & QStyle.State_Selected)
        p.setPen(QPen(pal.color(QPalette.ColorRole.Highlight) if selected else pal.color(QPalette.ColorRole.Mid), 1))
        p.setBrush(pal.color(QPalette.ColorRole.AlternateBase))
        p.drawRoundedRect(r, 6, 6)
        x, line = r.left() + 10, QRectF(r.left() + 10, r.top() + 4, r.width() - 20, 20)
        if many:
            bold = QFont(option.font)
            bold.setBold(True)
            p.setFont(bold)
            p.setPen(QColor(P["error"]))
            said = f"×{many:,}"
            p.drawText(line, Qt.AlignLeft | Qt.AlignVCenter, said)
            x += p.fontMetrics().horizontalAdvance(said) + 8
        mono = font(mono=True)
        p.setFont(mono)
        p.setPen(pal.color(QPalette.ColorRole.Text) if many else pal.color(QPalette.ColorRole.PlaceholderText))
        room = QRectF(x, line.top(), r.right() - 10 - x, 20)
        p.drawText(room, Qt.AlignLeft | Qt.AlignVCenter, p.fontMetrics().elidedText(index.data(Qt.DisplayRole), Qt.ElideRight, int(room.width())))
        if many:
            p.setFont(option.font)
            p.setPen(pal.color(QPalette.ColorRole.PlaceholderText))
            p.drawText(QRectF(r.left() + 10, r.top() + 24, r.width() - 20, 18), Qt.AlignLeft | Qt.AlignVCenter, share)
        p.restore()


def _clock(seconds_from_now: float) -> str:
    return datetime.fromtimestamp(datetime.now().timestamp() + seconds_from_now).strftime("%H:%M")


def _panel(parent=None) -> QFrame:
    frame = QFrame(parent)
    frame.setObjectName("panel")
    return frame


class JobDetail(QWidget):
    """The selected job. `set_job` each poll; `set_failures` when its failures change.
    `executor_clicked` says the executor chip was clicked."""

    executor_clicked = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(10)
        self._job: JobMonitorState | None = None
        self._chunk_scope: tuple[str, int | None, int] | None = None
        self._error_types = 0

        head = _panel(self)
        head.setFixedHeight(44)
        row = QHBoxLayout(head)
        row.setContentsMargins(14, 0, 14, 0)
        row.setSpacing(8)
        self._swatch = QLabel(head)
        self._swatch.setFixedSize(11, 11)
        self._name = QLabel("Select a job", head)
        self._name.setStyleSheet("font-size:14px; font-weight:650;")
        self._badge = QLabel(head)
        self._on = _muted("on", 12)
        self._chip = QPushButton(head)
        self._chip.setObjectName("xchip")
        self._chip.setCursor(Qt.PointingHandCursor)
        self._chip.setToolTip("Only the jobs of this executor")
        self._chip.clicked.connect(lambda: self.executor_clicked.emit(self._chip.text()))
        self._meta = _muted("", 11.5)
        for widget in (self._swatch, self._name, self._badge, self._on, self._chip):
            row.addWidget(widget, 0, Qt.AlignVCenter)
        row.addStretch(1)
        row.addWidget(self._meta)
        box.addWidget(head)

        kpis = QHBoxLayout()
        kpis.setSpacing(10)
        self._left = _Kpi("ETA", self, widest=(("23h 59m", "", "≈ 23:59 · 5-min rate"),))
        self._progress = _Kpi("Progress", self)
        self._pct = QLabel(self._progress)
        self._progress.grid.addWidget(self._pct, 0, 1, Qt.AlignRight)
        # Counts as a two-line table (number over its label), fixed columns so nothing jumps as they
        # change; failed has its own card.
        legend = QGridLayout()
        legend.setHorizontalSpacing(14)
        legend.setVerticalSpacing(0)
        self._legend: dict[int, tuple[QLabel, QLabel]] = {}
        for column, at in enumerate(_TABLE):
            number, name = QLabel(self._progress), _muted("", 11)
            number.setStyleSheet("font-size:13px; font-weight:600;")
            legend.addWidget(number, 0, column, Qt.AlignRight)
            legend.addWidget(name, 1, column, Qt.AlignRight)
            self._legend[at] = number, name
        self._progress.grid.removeWidget(self._progress.sub)
        self._progress.grid.addWidget(self._progress.sub, 2, 0)
        self._progress.grid.addLayout(legend, 1, 1, 2, 1, Qt.AlignRight | Qt.AlignVCenter)
        self._bar = _StackBar(self._progress)
        self._progress.grid.addWidget(self._bar, 3, 0, 1, 2)
        # Per minute it stays under 60 (`format_speed`), so only per second gets the long numbers.
        self._speed = _Kpi("Throughput", self, field="999.9",
                           widest=(("999.9", "chunks/min", ""), ("9,999.9", "chunks/s", "")))
        self._trend = _Trend(self._speed)
        self._speed.grid.addWidget(self._trend, 0, 1, 2, 1, Qt.AlignRight | Qt.AlignTop)
        self._failed = _Kpi("Failures", self)
        for kpi, stretch in ((self._progress, 30), (self._left, 9), (self._speed, 12), (self._failed, 9)):
            kpi.setFixedHeight(80)
            kpis.addWidget(kpi, stretch)
        box.addLayout(kpis)

        work = QSplitter(Qt.Horizontal, self)
        work.setHandleWidth(10)
        grid_panel = _panel(work)
        grid_box = QVBoxLayout(grid_panel)
        grid_box.setContentsMargins(14, 10, 14, 10)
        grid_box.setSpacing(8)
        grid_head = QHBoxLayout()
        title = QLabel("Chunks", grid_panel)
        title.setStyleSheet("font-weight:600; font-size:13px;")
        self._grid_meta = _muted()
        grid_head.addWidget(title)
        grid_head.addStretch(1)
        grid_head.addWidget(self._grid_meta)
        grid_box.addLayout(grid_head)
        self._grid = ChunkGrid(grid_panel)
        self._grid.setAccessibleName("Chunk groups")
        self._grid.group_clicked.connect(self._select_chunk_group)
        grid_box.addWidget(self._grid, 2)
        self._grid_note = _muted("", 11.5)
        self._grid_note.setWordWrap(True)
        grid_box.addWidget(self._grid_note, 1)
        self._chunk_detail = QWidget(grid_panel)
        detail_box = QVBoxLayout(self._chunk_detail)
        detail_box.setContentsMargins(0, 0, 0, 0)
        detail_box.setSpacing(6)
        divider = QFrame(self._chunk_detail)
        divider.setFixedHeight(1)
        divider.setStyleSheet("background: palette(mid);")
        detail_box.addWidget(divider)
        detail_head = QHBoxLayout()
        self._chunk_range = _muted()
        self._follow_chunks = QPushButton("Follow progress", self._chunk_detail)
        self._follow_chunks.setCheckable(True)
        self._follow_chunks.setChecked(True)
        self._follow_chunks.setStyleSheet("QPushButton:checked { color: palette(highlight); border-color: palette(highlight); }")
        self._follow_chunks.clicked.connect(self._refresh_chunk_follow)
        detail_head.addWidget(self._chunk_range, 1)
        detail_head.addWidget(self._follow_chunks)
        detail_box.addLayout(detail_head)
        self._chunk_scroll = _ChunkScroll(self._chunk_detail)
        self._chunk_scroll.user_scrolled.connect(self._pause_chunk_follow)
        detail_box.addWidget(self._chunk_scroll, 1)
        grid_box.addWidget(self._chunk_detail, 1)

        self._grid_legend = _muted()
        self._grid_legend.setTextFormat(Qt.RichText)
        self._grid_legend.setAlignment(Qt.AlignRight | Qt.AlignBottom)
        self._grid_legend.setWordWrap(True)
        self._grid_legend.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self._grid_legend.setFixedHeight(30)
        grid_box.addWidget(self._grid_legend)

        side = _panel(work)
        side_box = QVBoxLayout(side)
        side_box.setContentsMargins(10, 10, 10, 10)
        self._tabs = QTabWidget(side)
        self._tabs.setObjectName("pills")
        self._tabs.setDocumentMode(True)
        self._tabs.setUsesScrollButtons(False)
        self._tabs.tabBar().setElideMode(Qt.ElideNone)
        self._tabs.tabBar().setExpanding(False)
        side_box.addWidget(self._tabs)

        # What runs, under a line of its own that says how many and how long a chunk takes: in
        # the tab, not by the tabs, so that what changes every poll moves nothing else.
        self._running = QWidget(side)
        running_box = QVBoxLayout(self._running)
        running_box.setContentsMargins(4, 6, 4, 0)
        running_box.setSpacing(4)
        self._tab_meta = _muted("", 11.5)
        self._tab_meta.setToolTip('Moving average of the tasks that ended')
        self._tab_meta.setTextFormat(Qt.RichText)
        self._tab_meta.setFixedHeight(18)
        running_box.addWidget(self._tab_meta)
        self._tasks = QTreeWidget(self._running)
        running_box.addWidget(self._tasks, 1)
        self._task_rows: list[tuple] = []  # what each row shows now, so a snapshot touches only what changed
        self._tasks.setHeaderLabels(["Input", "Chunks", "Host", "Attempt", "Elapsed", "Progress"])
        self._tasks.setRootIsDecorated(False)
        self._tasks.setUniformRowHeights(True)
        self._tasks.setFrameShape(QFrame.NoFrame)
        self._tasks.header().setStretchLastSection(False)
        self._tasks.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self._tasks.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self._errors = QListWidget(side)
        self._errors.setItemDelegate(_ErrorBox(self._errors))
        self._errors.setFrameShape(QFrame.NoFrame)
        self._errors.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self._errors.setStyleSheet("QListWidget { background: transparent; }")
        self._traceback = QPlainTextEdit(side)
        self._traceback.setReadOnly(True)
        self._traceback.setLineWrapMode(QPlainTextEdit.NoWrap)
        self._traceback.setFont(font(mono=True))
        self._errors_tab = errors = QSplitter(Qt.Vertical, side)
        errors.addWidget(self._errors)
        errors.addWidget(self._traceback)
        errors.setSizes([260, 140])
        self._summary = QWidget(side)
        self._facts = QGridLayout(self._summary)
        self._facts.setContentsMargins(6, 8, 6, 8)
        self._facts.setVerticalSpacing(7)
        self._facts.setColumnStretch(1, 1)
        self._facts.setRowStretch(len(self._FACTS), 1)
        self._build_summary()
        self._steps = QTreeWidget(side)
        self._steps.setHeaderLabels(["At", "Took", "Step"])
        self._steps.setRootIsDecorated(False)
        self._steps.setFrameShape(QFrame.NoFrame)
        self._steps.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self._steps.header().setStretchLastSection(True)
        self._work = QLabel(side)
        self._work.setWordWrap(True)
        self._work.setTextFormat(Qt.RichText)
        self._work.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self._work.setContentsMargins(6, 8, 6, 8)
        self._work.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._tabs.addTab(self._summary, "Summary")
        self._tabs.addTab(self._running, "Tasks")
        self._tabs.addTab(errors, "Errors")
        self._tabs.addTab(self._work, "Task")
        self._tabs.addTab(self._steps, "Steps")
        self._tabs.setTabVisible(self._tabs.indexOf(self._steps), False)  # only a job whose source says its steps (a campaign)
        self._errors.currentItemChanged.connect(self._show_traceback)

        work.addWidget(grid_panel)
        work.addWidget(side)
        work.setStretchFactor(0, 1)
        work.setSizes([640, 450])
        box.addWidget(work, 1)
        self.set_job(None)

    def set_job(self, job: JobMonitorState | None) -> None:
        previous = self._job
        self._job = job
        for widget in (self._swatch, self._badge, self._on, self._chip, self._meta):
            widget.setVisible(job is not None)
        if job is None:
            self._name.setText("Select a job")
            for kpi in (self._left, self._progress, self._speed, self._failed):
                kpi.set("—")
            self._pct.setText("")
            for number, _ in self._legend.values():
                number.setText("")
            self._bar.parts, self._trend.values = (0, 0, 0, 0, 0), []
            self._show_grid(None)
            self._tasks.clear()
            self._task_rows = []
            self._tabs.setTabText(self._tabs.indexOf(self._running), "Tasks")
            self._tab_meta.setText("")
            self.set_failures([], 0)
            self._set_work(None)
            self._set_summary(None)
            self._set_steps(None)
            self.show_summary()
            return
        hue = status_color(job.status)
        self._name.setText(job.label)
        self._name.setToolTip(job.name if job.title else "")
        badge, badge_hue = badge_of(job)
        self._badge.setText(badge)
        self._badge.setToolTip(job.unreachable)
        back = QColor(badge_hue)
        self._badge.setStyleSheet(f"color:{badge_hue}; background:rgba({back.red()},{back.green()},{back.blue()},30);"
                                  " border-radius:4px; padding:1px 6px; font-size:10.5px; font-weight:650;")
        self._chip.setText(job.executor or "")
        self._chip.setVisible(bool(job.executor))
        self._on.setVisible(bool(job.executor))
        self._meta.setText(self._meta_text(job))

        total = job.chunks_total
        pending = max(0, total - job.chunks_settled - job.chunks_computed - job.chunks_running)
        left = job.seconds_left
        if job.is_terminal:
            self._left.set("—", "ended " + job.finished_at.strftime("%H:%M") if job.finished_at else "ended", hue)
        elif left is None:
            self._left.set("…", "calculating", hue)
        else:
            self._left.set(format_duration(left), f"≈ {_clock(left)} · 5-min rate", hue)
        pct = job.progress_percent
        done_hue = P["ok"]
        # What the chunks hold, in the application's unit, under the chunks every job has.
        held = (f"{job.items_done:,}" + (f" / {job.items_total:,}" if job.items_total else "") + f" {job.items_unit}"
                if job.items_unit else "")
        self._progress.set(f"{job.chunks_done:,} / {total:,}" if total else f"{job.chunks_done:,}", held, done_hue,
                           unit="chunks" if job.items_unit else "")
        self._pct.setText(f"{pct:.1f}%" if pct < 10 else f"{pct:.0f}%")
        self._pct.setStyleSheet(f"color:{done_hue}; font-weight:650; font-size:12px;")
        colors = _colors()
        for at, many in zip(_TABLE, (job.chunks_done, job.chunks_computed, job.chunks_running, pending)):
            number, name = self._legend[at]
            number.setText(f"{many:,}")
            name.setText(_swatch(colors[at], _STATES[at]))
        self._bar.parts = (job.chunks_done, job.chunks_computed, job.chunks_running, job.chunks_failed, pending)
        self._bar.update()
        speed = format_speed(job.throughput_eps)
        number, _, unit = speed.partition("/")
        if job.items_unit:
            # Chunks lead: they are what every job has. What they hold is the line under it, in
            # the application's unit (tasks and CPUs are in the header already).
            items = format_speed(job.items_eps)
            items = items.replace("/", f" {job.items_unit}/") if "/" in items else f"{items} {job.items_unit}/min"
            sub = items + (" · mean" if job.is_terminal else "")
        else:
            cpu = f" · {plural(job.cpu_used, 'CPU')}" if job.cpu_used else ""
            sub = f"{job.tasks_running:,} executing{cpu}" if not job.is_terminal else "mean over the run"
        self._speed.set(number, sub, None, unit=f"chunks/{unit}" if unit else "")
        self._trend.values = job.throughput_history
        self._trend.update()
        self._set_failed_kpi()

        self._show_grid(job)
        self._set_tasks(job)
        self._set_work(job)
        self._set_summary(job)
        self._set_steps(job)
        if previous is None or (previous.job_id, previous.status) != (job.job_id, job.status):
            self._tabs.setCurrentWidget(self._running if job.status == "running" else self._summary)

    def show_summary(self) -> None:
        self._tabs.setCurrentWidget(self._summary)

    def set_color(self, color: str) -> None:
        """The job's own color, as the list paints it."""
        self._swatch.setStyleSheet(f"background:{color}; border-radius:3px;")

    def _set_steps(self, job: JobMonitorState | None) -> None:
        """Show the stages a campaign went through, with how long each took."""
        steps = job.steps if job is not None else ()
        self._tabs.setTabVisible(self._tabs.indexOf(self._steps), bool(steps))
        if not steps or (steps == getattr(self, "_shown_steps", None) and job.is_terminal):
            return
        self._shown_steps = steps
        end = job.finished_at.timestamp() if job.finished_at else datetime.now().timestamp()
        self._steps.clear()
        for (at, line), (until, _next) in zip(steps, [*steps[1:], (end, "")]):
            self._steps.addTopLevelItem(QTreeWidgetItem([f"{datetime.fromtimestamp(at):%H:%M:%S}",
                                                         _took(until - at), line]))

    def _meta_text(self, job: JobMonitorState) -> str:
        said = []
        if job.started_at is not None:
            end = job.finished_at or datetime.now()
            said.append(f"started {job.started_at:%H:%M} · elapsed {format_elapsed((end - job.started_at).total_seconds())}")
        if not job.is_terminal and job.tasks_running:
            said.append(plural(job.tasks_running, "task") + " executing" + (f" · {plural(job.cpu_used, 'CPU')}" if job.cpu_used else ""))
        if job.note and not job.is_terminal:
            said.append(job.note)
        if job.unreachable and not job.is_terminal:
            said.append(job.unreachable)
        if job.engine_id is None:
            said.append("not run by this session")
        return " · ".join(said)

    def _show_grid(self, job: JobMonitorState | None) -> None:
        groups = None if job is None else job.chunk_groups
        scope = None
        if groups is not None and groups.per_cell > 1 and job.chunk_states is not None:
            scope = (job.job_id, job.engine_id, groups.per_cell)
        selected = self._grid.selected
        if scope != self._chunk_scope or (scope is not None and selected is not None and selected >= len(groups.counts)):
            self._grid.select(None)
            self._follow_chunks.setChecked(True)
            self._chunk_scroll.set_chunks(b"", 0, 0, None)
        self._chunk_scope = scope
        self._grid.set_groups(groups)
        self._grid.setVisible(groups is not None)
        self._grid_note.setVisible(groups is None)
        self._show_chunk_detail(job)
        if groups is None:
            meta, note = "", ""
            if job is not None:
                meta = plural(job.chunks_total, "chunk")
                if job.chunk_states is None:
                    note = "Chunk positions are available while the job runs in this session."
                else:
                    meta = "Updating total" if job.chunks_total else "Total unknown"
                    note = "Waiting for the chunk total."
            self._grid_meta.setText(meta)
            self._grid_note.setText(note)
            self._grid_legend.setText("")
            self._grid_legend.setToolTip("")
            return
        scale = "1 chunk" if groups.per_cell == 1 else f"up to {groups.per_cell:,} chunks"
        self._grid_meta.setText(f"{plural(groups.total, 'chunk')} · 1 cell = {scale}")
        totals = tuple(map(sum, zip(*groups.counts)))
        colors = _colors()
        labels = {at: f"{totals[at]:,} {_STATES[at]}" for at in _LEGEND}
        self._grid_legend.setText(" &nbsp; ".join(f"<nobr>{_swatch(colors[at], labels[at])}</nobr>" for at in _LEGEND))
        self._grid_legend.setToolTip(" · ".join(labels.values()))

    def _select_chunk_group(self, at: int) -> None:
        if at == self._grid.selected:
            return
        self._pause_chunk_follow()
        self._grid.select(at)
        self._refresh_chunk_follow()

    def _pause_chunk_follow(self) -> None:
        self._follow_chunks.setChecked(False)

    def _refresh_chunk_follow(self) -> None:
        self._show_chunk_detail(self._job)

    def _show_chunk_detail(self, job: JobMonitorState | None) -> None:
        visible = job is not None and self._chunk_scope is not None
        self._chunk_detail.setVisible(visible)
        if not visible:
            return
        groups = self._grid.groups
        active = groups.first_running if self._follow_chunks.isChecked() else None
        at = active // groups.per_cell if active is not None else self._grid.selected or 0
        self._grid.select(at)
        start = at * groups.per_cell
        end = min(start + groups.per_cell, groups.total)
        self._chunk_range.setText(f"Chunks {start + 1:,}–{end:,}")
        self._chunk_scroll.set_chunks(job.chunk_states, start, end, active)

    def _set_tasks(self, job: JobMonitorState) -> None:
        tasks = job.tasks
        if not tasks and job.steps and not job.is_terminal:  # a campaign: its job in the queue, as its source says it
            since = job.steps[-1][0]
            tasks = [TaskMonitorState(job.note or job.steps[-1][1], host=job.executor, progress=job.progress,
                                      seconds=max(0.0, datetime.now().timestamp() - since))]
        each = job.chunk_seconds  # what a chunk took in the tasks that ended: None until one did
        warn = QColor(P["warn"])
        plain = self._tasks.palette().color(QPalette.ColorRole.Text)
        rows, slow = [], 0
        for task in tasks:
            expected = each * task.chunks if each else 0.0
            late = expected > 0 and task.seconds > SLOW * expected
            slow += late
            rows.append(((task.input, f"{task.chunks:,}", task.host or "", str(task.attempt), format_duration(task.seconds),
                          "—" if task.progress is None else f"{task.progress:.0f}%"),
                         warn if late else plain,
                         f"slow: {task.seconds / expected:.1f}× what {task.chunks:,} chunk{'s' * (task.chunks != 1)} take on average"
                         if late else task.input))
        # Every Qt call from Python waits for the GIL, which the engine's threads keep busy on a
        # big machine: rewrite only the cells that changed (mostly just the elapsed time).
        while self._tasks.topLevelItemCount() > len(rows):
            self._tasks.takeTopLevelItem(self._tasks.topLevelItemCount() - 1)
        while self._tasks.topLevelItemCount() < len(rows):
            self._tasks.addTopLevelItem(QTreeWidgetItem())
        before = self._task_rows
        for at, (texts, color, tip) in enumerate(rows):
            item = self._tasks.topLevelItem(at)
            old_texts, old_color, old_tip = before[at] if at < len(before) else ((None,) * 6, None, None)
            for column, (text, old_text) in enumerate(zip(texts, old_texts)):
                if text != old_text:
                    item.setText(column, text)
            if color != old_color:
                for column in range(6):
                    item.setForeground(column, color)
            if tip != old_tip:
                item.setToolTip(0, tip)
        self._task_rows = rows
        self._tabs.setTabText(self._tabs.indexOf(self._running), f"Tasks  {len(tasks)}" if tasks else "Tasks")
        carried = sum(task.chunks for task in tasks)
        said = [plural(len(tasks), "task") + " executing" + (f" · {plural(carried, 'chunk')}" if carried != len(tasks) else "")] if tasks else []
        if each:
            said.append(f"a chunk ≈ {_took(each)}")
        if slow:
            said.append(f"<span style='color:{warn.name()}'>⚠ {slow} slow</span>")
        self._tab_meta.setText(" · ".join(said))

    def _set_work(self, job: JobMonitorState | None) -> None:
        """What each task of the job does, as its task says, and how its chunks travel."""
        text = ""
        if job is not None:
            many = job.chunks_per_task
            text = (f"<p><b>A task</b> carries {many:,} chunk{'s' * (many != 1)}"
                    + (": short chunks share one, so handing them out costs little" if many > 1 else "") + ".")
            if job.chunk_seconds:
                text += f"<br>A chunk takes ≈ {_took(job.chunk_seconds)} in its worker (moving average of the tasks that ended)."
            text += "</p>" + ("<p><b>Each chunk goes through</b></p><ol>" + "".join(f"<li>{_html(step)}</li>" for step in job.task_steps)
                              + "</ol>" if job.task_steps else
                              "<p style='color:palette(placeholder-text)'>Its task does not say its steps.</p>")
        if text != self._work.text():
            self._work.setText(text)

    def _set_failed_kpi(self) -> None:
        job = self._job
        if job is None:
            return
        failed = job.chunks_failed
        types = f"{self._error_types:,} error type{'s' * (self._error_types != 1)}" if self._error_types else ""
        retried = f"{job.chunks_retried:,} retried" if job.chunks_retried else ""
        self._failed.set(f"{failed:,}", " · ".join(x for x in (types, retried) if x) or ("no errors" if not failed else ""),
                         P["error"] if failed else P["ok"], color=P["error"] if failed else None)

    def set_failures(self, failures: list[FailureState], failed: int, job_error: str = "") -> None:
        """The failed chunks read from the journal, grouped by their message; `failed` is how many there are."""
        self._errors.clear()
        self._traceback.setPlainText("")
        groups: dict[str, list[FailureState]] = {}
        if job_error:
            groups[f"job: {reason(job_error)}"] = [FailureState(0, job_error, "the job")]
        for failure in failures:
            groups.setdefault(reason(failure.error) or "failed (no message recorded)", []).append(failure)
        read = max(1, sum(len(members) for members in groups.values()))
        for said, members in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            item = QListWidgetItem(said)
            item.setData(Qt.UserRole, members[0].error)
            item.setData(Qt.UserRole + 1, len(members))
            item.setData(Qt.UserRole + 2, f"{100 * len(members) / read:.0f}% of the failures read")
            shown = ", ".join(f"{m.input or 'chunk'} (attempt {m.attempt})" for m in members[:12])
            item.setToolTip(f"{said}\n{shown}" + (f", … {len(members) - 12:,} more" if len(members) > 12 else ""))
            self._errors.addItem(item)
        self._error_types = len(groups)
        if failed > len(failures):
            self._errors.addItem(QListWidgetItem(f"… {failed - len(failures):,} more failed chunks not read"))
        if self._errors.count():
            self._errors.setCurrentRow(0)
        count = failed + bool(job_error)
        errors = self._tabs.indexOf(self._errors_tab)
        self._tabs.setTabText(errors, f"Errors  {count:,}" if count else "Errors")
        self._tabs.tabBar().setTabTextColor(errors, QColor(P["error"]) if count else _pal().color(QPalette.ColorRole.Text))
        self._set_failed_kpi()

    def _show_traceback(self, item, _previous=None) -> None:
        self._traceback.setPlainText("" if item is None else str(item.data(Qt.UserRole) or ""))

    _FACTS = ("key", "status", "executor", "started", "finished", "elapsed", "chunks", "retried", "throughput",
              "peak memory", "CPU", "GPU", "in flight", "errors")

    def _build_summary(self) -> None:
        self._fact: dict[str, QLabel] = {}
        for row, key in enumerate(self._FACTS):
            self._facts.addWidget(_muted(key, 12), row, 0, Qt.AlignTop)
            self._fact[key] = label = QLabel(self._summary)
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            label.setWordWrap(True)
            self._facts.addWidget(label, row, 1)
        self._fact["key"].setFont(font(mono=True))
        copy = QPushButton("copy", self._summary)
        copy.setObjectName("xchip")
        copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(self._fact["key"].toolTip()))
        self._facts.addWidget(copy, 0, 2)

    def _set_summary(self, job: JobMonitorState | None) -> None:
        if job is None:
            for label in self._fact.values():
                label.setText("")
            return
        end = job.finished_at or datetime.now()
        values = (
            job.job_id,
            job.status.replace("_", " "),
            job.executor or "—",
            f"{job.started_at:%Y-%m-%d %H:%M:%S}" if job.started_at else "—",
            f"{job.finished_at:%Y-%m-%d %H:%M:%S}" if job.finished_at else "—",
            format_elapsed((end - job.started_at).total_seconds()) if job.started_at else "—",
            f"{job.chunks_done:,} done · " + (f"{job.chunks_computed:,} writing · " if job.chunks_computed else "")
            + f"{job.chunks_failed:,} failed · {job.chunks_total:,} in all",
            f"{job.chunks_retried:,}",
            format_speed(job.throughput_eps) + (f" · {format_speed(job.items_eps)} {job.items_unit}" if job.items_unit else "")
            + ("" if job.is_terminal else " · last 5 min"),
            *_used(job, (end - job.started_at).total_seconds() if job.started_at else 0.0),
            f"{plural(job.tasks_running, 'task')} executing · {plural(job.chunks_running, 'chunk')} assigned · "
            f"{plural(job.cpu_used, 'CPU')}" if not job.is_terminal else "—",
            plural(self._error_types, "type") if self._error_types else "none",
        )
        for key, value in zip(self._FACTS, values):
            self._fact[key].setText(value)
        # a key is a long hash: its first characters say which one it is, the whole on hover and to copy
        self._fact["key"].setText(job.job_id[:8] + "…" if len(job.job_id) > 9 else job.job_id)
        self._fact["key"].setToolTip(job.job_id)


def _used(job: JobMonitorState, seconds: float) -> tuple[str, str, str]:
    """The memory, CPU and GPU lines of a job's summary: what it kept busy, of what it held. A
    campaign's job in a queue: what the queue's accounting says it used there."""
    # The largest one task's (its worker and the program it ran), not the job's workers added up.
    usage, memory = job.usage, f"{job.peak_mem_mb:,} MB, the largest task" if job.peak_mem_mb else "—"
    queue = (usage or {}).get("queue")
    if queue:
        return _queue_used(queue, memory)
    if not usage or seconds <= 0:
        return memory, "—", "—"
    cpu = gpu = "—"
    if usage.get("peak_cpu"):
        held = f"{usage['cpu_s'] / seconds:,.1f} held on average · {usage['peak_cpu']:g} at most"
        busy = usage.get("busy_s")  # on this machine only: what it read while the job ran
        cpu = held if busy is None else f"{busy / 3600:,.2f} CPU·h · {busy / seconds:,.1f} busy of " + held
    if usage.get("peak_gpu"):
        gpu = f"{usage['gpu_s'] / 3600:,.2f} GPU·h · {usage['peak_gpu']:g} at most"
        if usage.get("vram_mb") is not None:
            gpu += f" · {usage['vram_mb']:,} MB VRAM at most · {usage['gpu_util']:.0f} % busy on average"
    return memory, cpu, gpu


def _queue_used(queue: dict, memory: str) -> tuple[str, str, str]:
    """`_used` of a job in a queue, as seff says it: the CPU time over what was held, the memory
    over what was asked for. Final once it ended there, else so far."""
    so_far = "" if queue.get("final") else " so far"
    there = f"in the queue (job {queue.get('job')}){so_far}"
    cpu_s, cpus, wall = queue.get("cpu_s"), queue.get("cpus"), queue.get("wall_s")
    cpu = f"{there}: —"
    if cpu_s is not None:
        cpu = f"{there}: {cpu_s / 3600:,.2f} CPU·h"
        if cpus and wall:
            cpu += f" · {cpu_s / (cpus * wall):.0%} of {cpus:,} CPUs busy over {format_duration(wall)}"
    peak, asked = queue.get("peak_mem_mb"), queue.get("mem_mb")
    if peak is not None:
        memory = f"{peak:,.0f} MB at most{f' of {asked:,.0f} MB asked for' if asked else ''}, {there} · {memory} here"
    return memory, cpu, "—"


__all__ = ["ChunkGrid", "JobDetail", "layout_cells", "reason"]


def _html(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _took(seconds: float) -> str:
    """A step's length: tenths under a minute, where the quick ones are."""
    return f"{max(0.0, seconds):.1f}s" if seconds < 60 else format_duration(seconds)
