"""The job list of the monitor: one painted row per job, and the bar the rest of the app reuses.

A row says the name, the failures, the status, the executor, how far it is (done and failed
apart) and the time left at the speed of the last minutes. Active jobs come first.
"""
from __future__ import annotations

from copy import copy

from PySide6.QtCore import QEasingCurve, Property, QPropertyAnimation, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPalette, QPen
from PySide6.QtWidgets import QAbstractItemView, QApplication, QListWidget, QListWidgetItem, QStyle, QStyledItemDelegate, QWidget

from ms_components.ms_monitor.formatting import format_duration
from ms_components.ms_monitor.models import JobMonitorState
from ms_components.ms_monitor.palette import P
from ms_components.theme import color as theme_color


def status_color(status: str, default: str | None = None) -> str:
    """Resolve a job status to a live palette/semantic color."""
    return {
        "running": P["accent"],
        "waiting": P["text_muted"],
        "completed": P["ok"],
        "completed_with_errors": P["warn"],
        "failed": P["error"],
        "canceled": P["text_muted"],
        "interrupted": P["text_muted"],
    }.get(status, default if default is not None else P["text_muted"])


def counts_label(job: JobMonitorState) -> str:
    """`done/total · time left`, or `· took` once it ended."""
    if job.nothing_to_do:
        took = (job.finished_at - job.started_at).total_seconds() if job.finished_at and job.started_at else None
        return "0 chunks" + ("" if took is None else f" · took {format_duration(took)}")
    total = f"{job.chunks_total:,}" if job.chunks_total else "?"
    left = job.seconds_left
    if job.is_terminal:
        took = (job.finished_at - job.started_at).total_seconds() if job.finished_at and job.started_at else None
        tail = "" if took is None else f" · took {format_duration(took)}"
    else:
        tail = f" · {job.note or 'calculating…'}" if left is None else f" · {format_duration(left)} left"
    if job.items_unit:  # what the chunks hold, in the application's unit
        held = f"{job.items_total:,}" if job.items_total else "?"
        return f"{job.items_done:,}/{held} {job.items_unit}{tail}"
    return f"{job.chunks_done:,}/{total}{tail}"


def badge_of(job) -> tuple[str, str]:
    """The badge of a job and its colour: a running job whose other machine does not answer
    waits for it."""
    if job.unreachable and not job.is_terminal:
        return "WAITING FOR HOST", P["warn"]
    if job.canceling and not job.is_terminal:
        return "CANCELING", P["warn"]
    if job.nothing_to_do:  # not a success with no work: there was nothing to run
        return "NOTHING TO DO", P["text_muted"]
    if job.queued:
        return "QUEUED", status_color("waiting")
    return job.status.replace("_", " ").upper(), status_color(job.status)


class GlowBar(QWidget):
    def __init__(self, value=0.0, status="running", parent=None):
        super().__init__(parent)
        self._value = value
        self._status = status
        self._busy: QPropertyAnimation | None = None  # runs while how far it is is not known
        self._phase = 0.0
        self.setFixedHeight(6)
        self.setMinimumWidth(60)

    def set_value(self, v, status=None):
        """`None`: how far it is is not known, and a segment comes and goes instead."""
        if (v is None) != (self._busy is not None):
            if v is None:
                self._busy = QPropertyAnimation(self, b"phase")
                self._busy.setDuration(1600)
                self._busy.setStartValue(0.0)
                self._busy.setEndValue(1.0)
                self._busy.setEasingCurve(QEasingCurve.SineCurve)
                self._busy.setLoopCount(-1)
                self._busy.start()
            else:
                self._busy.stop()
                self._busy = None
        self._value = max(0.0, min(100.0, v or 0.0))
        if status:
            self._status = status
        self.update()

    def get_phase(self):
        return self._phase

    def set_phase(self, v):
        self._phase = v
        self.update()

    phase = Property(float, get_phase, set_phase)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        p.setBrush(QBrush(QColor(P['bg'])))
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(0, 0, w, h, 3, 3)
        color = QColor(status_color(self._status, P['accent']))
        if self._busy is not None:
            color.setAlphaF(0.7)
            p.setBrush(QBrush(color))
            segment = w // 4
            p.drawRoundedRect(int((w - segment) * self._phase), 0, segment, h, 3, 3)
            return
        if self._value <= 0:
            return
        fw = max(6, int(w * self._value / 100))
        grad = QLinearGradient(0, 0, fw, 0)
        dim = QColor(color)
        dim.setAlphaF(0.4)
        grad.setColorAt(0, dim)
        grad.setColorAt(1, color)
        p.setBrush(QBrush(grad))
        p.drawRoundedRect(0, 0, fw, h, 3, 3)



_ROLE, _COLOR = Qt.UserRole, Qt.UserRole + 1
JOB_HUES = ("cyan", "blue", "magenta", "orange", "yellow", "green")  # a job's own color, in the order first seen


_ROW = 58  # a row's height when its counts fit beside the bar


def _fonts(option) -> tuple[QFont, QFont, QFont]:
    font, small = QFont(option.font), QFont(option.font)
    small.setPixelSize(11)
    tiny = QFont(small)
    tiny.setPixelSize(10)
    tiny.setWeight(QFont.DemiBold)
    return font, small, tiny


def _counts_below(job: JobMonitorState, option, width: float) -> float:
    """The height the counts take on lines of their own under the bar (0: they fit beside it).
    A long note (`waits for` every job it waits for) wraps there instead of being cut."""
    _font, small, tiny = _fonts(option)
    chip = QFontMetricsF(tiny).horizontalAdvance(job.executor) + 22 if job.executor else 0
    beside = width - 25 - chip - 10 - 60  # what is left of line 2, keeping a bar of 60 px
    said, fm = counts_label(job), QFontMetricsF(small)
    if fm.horizontalAdvance(said) <= beside:
        return 0.0
    return fm.boundingRect(QRectF(0, 0, max(1.0, width - 25), 1e4), Qt.TextWordWrap, said).height()


class _JobRow(QStyledItemDelegate):
    def sizeHint(self, option, index) -> QSize:
        job, view = index.data(_ROLE), self.parent()
        width = view.viewport().width() if isinstance(view, QAbstractItemView) else 200
        below = _counts_below(job, option, width - 1) if job is not None else 0.0
        return QSize(200, _ROW + (int(below) + 4 if below else 0))

    def paint(self, p: QPainter, option, index) -> None:
        job: JobMonitorState = index.data(_ROLE)
        if job is None:
            return
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        pal = QApplication.palette()  # the list's own is bent by its transparent stylesheet
        r = QRectF(option.rect).adjusted(0, 2, -1, -2)
        accent = pal.color(QPalette.ColorRole.Highlight)
        if option.state & QStyle.State_Selected:
            fill, edge = QColor(accent), QColor(accent)
            fill.setAlphaF(0.10)
            edge.setAlphaF(0.45)
            p.setBrush(fill)
            p.setPen(QPen(edge, 1))
            p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), 6, 6)
        elif option.state & QStyle.State_MouseOver:
            p.setPen(Qt.NoPen)
            p.setBrush(pal.color(QPalette.ColorRole.AlternateBase))
            p.drawRoundedRect(r, 6, 6)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(index.data(_COLOR) or accent))
        p.drawRoundedRect(QRectF(r.left() + 4, r.top() + 7, 3, r.height() - 14), 1.5, 1.5)
        x, right, top = r.left() + 15, r.right() - 9, r.top() + 7
        muted, text = pal.color(QPalette.ColorRole.PlaceholderText), pal.color(QPalette.ColorRole.Text)
        font, small, tiny = _fonts(option)
        below = _counts_below(job, option, r.width())
        left = x

        # the status, an uppercase badge on the right
        p.setFont(tiny)
        badge, hue = badge_of(job)
        bw = p.fontMetrics().horizontalAdvance(badge) + 12
        brect = QRectF(right - bw, top + 1, bw, 16)
        hue = QColor(hue)
        back = QColor(hue)
        back.setAlphaF(0.13)
        p.setBrush(back)
        p.drawRoundedRect(brect, 4, 4)
        p.setPen(hue)
        p.drawText(brect, Qt.AlignCenter, badge)

        # the name, and its failures
        font.setWeight(QFont.DemiBold)
        p.setFont(font)
        failed = f"  ⚠ {job.chunks_failed:,}" if job.chunks_failed else ""
        p.setFont(tiny)
        failed_w = p.fontMetrics().horizontalAdvance(failed) if failed else 0
        p.setFont(font)
        room = brect.left() - x - 8 - failed_w
        name = p.fontMetrics().elidedText(job.label, Qt.ElideRight, int(max(0, room)))
        p.setPen(text)
        p.drawText(QRectF(x, top, room, 18), Qt.AlignLeft | Qt.AlignVCenter, name)
        if failed:
            p.setFont(tiny)
            p.setPen(QColor(P["error"]))
            p.drawText(QRectF(x + QFontMetricsF(font).horizontalAdvance(name), top, failed_w + 4, 18),
                       Qt.AlignLeft | Qt.AlignVCenter, failed)

        # the executor, the bar, the counts
        line = top + 25
        if job.executor:
            p.setFont(tiny)
            cw = p.fontMetrics().horizontalAdvance(job.executor) + 12
            p.setPen(QPen(pal.color(QPalette.ColorRole.Mid), 1))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(QRectF(x, line, cw, 17), 4, 4)
            p.setPen(muted)
            p.drawText(QRectF(x, line, cw, 17), Qt.AlignCenter, job.executor)
            x += cw + 10
        p.setFont(small)
        said = counts_label(job)
        p.setPen(muted)
        if below:  # its own lines under the bar, which then takes the whole width
            p.drawText(QRectF(left, line + 21, right - left, below), Qt.AlignLeft | Qt.TextWordWrap, said)
            sw = -12.0
        else:
            sw = p.fontMetrics().horizontalAdvance(said)
            p.drawText(QRectF(right - sw, line, sw, 17), Qt.AlignRight | Qt.AlignVCenter, said)
        bar = QRectF(x, line + 6.5, max(0.0, right - sw - 12 - x), 4)
        p.setPen(Qt.NoPen)
        p.setBrush(pal.color(QPalette.ColorRole.Mid))
        p.drawRoundedRect(bar, 2, 2)
        total = job.chunks_total or 0
        if total and bar.width() > 0:
            done = bar.width() * min(1.0, job.chunks_done / total)
            gone = bar.width() * min(1.0, job.chunks_failed / total)
            p.setBrush(QColor(P["ok"]))  # done is green everywhere: the status is the badge's
            p.drawRoundedRect(QRectF(bar.left(), bar.top(), done, bar.height()), 2, 2)
            p.setBrush(QColor(P["error"]))
            p.drawRect(QRectF(bar.left() + done, bar.top(), gone, bar.height()))
        p.restore()


def _with_what_they_wait_for(jobs: list[JobMonitorState]) -> list[JobMonitorState]:
    """A waiting job that came after listed jobs still going says it waits for them, by name."""
    going = {job.job_id: job.title or job.name for job in jobs if not job.is_terminal}
    said = []
    for job in jobs:
        names = [going[key] for key in job.after if key in going and key != job.job_id]
        if job.status == "waiting" and names and not job.note:
            job = copy(job)  # Keep the chunk groups already prepared by the poller.
            job.note = "waits for " + ", ".join(dict.fromkeys(names))
        said.append(job)
    return said


class JobList(QListWidget):
    """The jobs, as polled, active first. `job_selected` says the job picked by the user."""

    job_selected = Signal(object)  # its job_id, or None

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setItemDelegate(_JobRow(self))
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setFrameShape(QListWidget.NoFrame)
        self.setStyleSheet("QListWidget { background: transparent; }")
        self.setMouseTracking(True)
        self.setSpacing(0)
        self.setResizeMode(QListWidget.Adjust)  # a row's height follows the width its note wraps in
        self._search, self._status, self._executors = "", "all", None
        self._hues: dict[str, int] = {}
        self.currentItemChanged.connect(lambda item, _: self.job_selected.emit(None if item is None else item.data(_ROLE).job_id))

    def set_jobs(self, jobs: list[JobMonitorState]) -> None:
        """The rows follow `jobs`; the selected one stays selected while it is listed."""
        chosen = self.selected_job_id()
        jobs = _with_what_they_wait_for(jobs)
        if [self.item(i).data(_ROLE).job_id for i in range(self.count())] != [job.job_id for job in jobs]:
            self.blockSignals(True)
            self.clear()
            for job in jobs:
                self.addItem(QListWidgetItem())
            self.blockSignals(False)
        for at, job in enumerate(jobs):
            self.item(at).setData(_ROLE, job)
            self.item(at).setData(_COLOR, self.color_of(job.job_id))
            # The row paints both elided: the full name and note are readable on hover.
            self.item(at).setToolTip(f"{job.label}\n{counts_label(job)}")
        self.scheduleDelayedItemsLayout()  # a note that came or went changes a row's height
        self._apply_filters()
        if chosen and self.selected_job_id() != chosen:
            self.select_job(chosen)

    def color_of(self, job_id: str) -> str:
        """The job's own color: a hue of the theme, given in the order the jobs are first seen."""
        at = self._hues.setdefault(job_id, len(self._hues))
        return theme_color(JOB_HUES[at % len(JOB_HUES)]).name()

    def jobs(self) -> list[JobMonitorState]:
        return [self.item(i).data(_ROLE) for i in range(self.count())]

    def select_job(self, job_id: str | None) -> None:
        """Select `job_id` (None: none) as if clicked."""
        item = next((self.item(i) for i in range(self.count()) if self.item(i).data(_ROLE).job_id == job_id), None)
        if item is None:
            self.clearSelection()
            self.setCurrentItem(None)
        else:
            self.setCurrentItem(item)

    def selected_job_id(self) -> str | None:
        job = self.selected_job()
        return None if job is None else job.job_id

    def selected_job(self) -> JobMonitorState | None:
        item = self.currentItem()
        return None if item is None else item.data(_ROLE)

    def visible_job_ids(self) -> list[str]:
        return [self.item(i).data(_ROLE).job_id for i in range(self.count()) if not self.item(i).isHidden()]

    def set_search_text(self, text: str) -> None:
        self._search = text.strip().lower()
        self._apply_filters()

    def set_status_filter(self, status: str) -> None:
        self._status = status
        self._apply_filters()

    def set_executor_filter(self, executors) -> None:
        """Only the jobs of these executors; None: every job."""
        self._executors = executors
        self._apply_filters()

    def _apply_filters(self) -> None:
        for i in range(self.count()):
            job = self.item(i).data(_ROLE)
            shown = (
                (self._status == "all" or job.status == self._status)
                and (not self._search or self._search in f"{job.label} {job.name} {job.job_id} {job.status} {job.executor or ''}".lower())
                and (self._executors is None or job.executor in self._executors)
            )
            self.item(i).setHidden(not shown)


__all__ = ["GlowBar", "JOB_HUES", "JobList", "badge_of", "counts_label", "status_color"]
