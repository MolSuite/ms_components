"""Virtual infinite scroll keeps QTableView's model viewport-sized so QHeaderView never
overflows its 32-bit signed pixel length even past 30M+ rows at tall row heights."""
from __future__ import annotations

import time
from typing import Optional

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt, QThreadPool
from PySide6.QtGui import QKeyEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel
from sqlalchemy.pool import StaticPool
from sqlmodel import Field, Session, SQLModel, create_engine

from ms_components.ms_table import ColumnDef, SmartTableView, TableConfig, TableLoadMode
from ms_components.wheel import install_shift_hscroll, uninstall_shift_hscroll


class _VirtualRow(SQLModel, table=True):
    __tablename__ = "virtual_scroll_row"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = ""


class _Db:
    def __init__(self, engine):
        self._engine = engine

    def get_session(self) -> Session:
        return Session(self._engine)


def _make_db(count: int = 300) -> _Db:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine, tables=[_VirtualRow.__table__])
    with Session(engine) as session:
        session.add_all([_VirtualRow(id=i + 1, name=f"mol-{i + 1:05d}") for i in range(count)])
        session.commit()
    return _Db(engine)


def _settle(app: QApplication) -> None:
    for _ in range(6):
        QThreadPool.globalInstance().waitForDone()
        app.processEvents()


def test_thirty_million_tall_rows_do_not_overflow_qheaderview():
    """33.6M rows x 84 px = 2.82B px > INT32_MAX used to turn QHeaderView.length() negative
    and freeze QTableView::paintEvent in a 33M-iteration loop."""
    app = QApplication.instance() or QApplication(["ms-table-huge-test"])
    db = _make_db(60)
    config = TableConfig(
        model_class=_VirtualRow,
        columns=[ColumnDef("name", width=200, cell_height=84)],
        page_size=50,
        load_mode=TableLoadMode.INFINITE,
        show_vertical_header=True,
    )
    view = SmartTableView(db, config)
    view.resize(800, 600)
    view.show()
    _settle(app)

    total = 33_649_594
    sample_rows = [{"name": f"mol-{i + 1}", "__raw__": _VirtualRow(id=i + 1, name=f"mol-{i + 1}")} for i in range(50)]
    t0 = time.perf_counter()
    view._model.load_data(sample_rows, total, 1, window_start=0)
    view._table.repaint()
    app.processEvents()
    elapsed = time.perf_counter() - t0

    assert elapsed < 1.0
    assert view._model.total_items == total
    assert view._table.model().rowCount() <= 15
    assert 0 < view._table.verticalHeader().length() < 10_000
    assert view._table.verticalScrollBar().maximum() == total - view._viewport_row_capacity()
    assert view._table.model().headerData(0, Qt.Vertical) == "1"

    view.close()


def test_virtual_scroll_wheel_keyboard_and_selection():
    app = QApplication.instance() or QApplication(["ms-table-input-test"])
    install_shift_hscroll(app)
    try:
        db = _make_db(300)
        config = TableConfig(
            model_class=_VirtualRow,
            columns=[ColumnDef("id", width=250), ColumnDef("name", width=250)],
            page_size=50,
            load_mode=TableLoadMode.INFINITE,
            show_vertical_header=True,
        )
        view = SmartTableView(db, config)
        view.resize(300, 350)
        view.show()
        _settle(app)

        vbar = view._table.verticalScrollBar()
        hbar = view._table.horizontalScrollBar()
        assert vbar.maximum() > 0 and hbar.maximum() > 0

        # Vertical wheel scrolls virtual vertical scrollbar.
        wheel = QWheelEvent(
            QPointF(50, 50), QPointF(50, 50), QPoint(0, 0), QPoint(0, -120),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False,
        )
        QApplication.sendEvent(view._table.viewport(), wheel)
        app.processEvents()
        v_after = vbar.value()
        assert v_after > 0

        # Shift+wheel still scrolls horizontally without moving the virtual vertical bar.
        shift_wheel = QWheelEvent(
            QPointF(50, 50), QPointF(50, 50), QPoint(0, 0), QPoint(0, -120),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.ShiftModifier, Qt.ScrollPhase.NoScrollPhase, False,
        )
        QApplication.sendEvent(view._table.viewport(), shift_wheel)
        app.processEvents()
        assert hbar.value() > 0
        assert vbar.value() == v_after

        # Keyboard navigation & selection tracking across virtual viewport shifts.
        vbar.setValue(0)
        _settle(app)
        assert view.select_first_row()
        assert [o.id for o in view.get_selected_objects()] == [1]

        QApplication.sendEvent(
            view._table, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier)
        )
        app.processEvents()
        assert [o.id for o in view.get_selected_objects()] == [2]

        cap = view._viewport_row_capacity()
        QApplication.sendEvent(
            view._table, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_PageDown, Qt.KeyboardModifier.NoModifier)
        )
        _settle(app)
        assert vbar.value() == cap
        assert [o.id for o in view.get_selected_objects()] == [2 + cap]

        QApplication.sendEvent(
            view._table, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
        )
        _settle(app)
        assert view._table.model().headerData(view._table.model().rowCount() - 1, Qt.Vertical) == "300"

        QApplication.sendEvent(
            view._table, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Home, Qt.KeyboardModifier.ControlModifier)
        )
        _settle(app)
        assert vbar.value() == 0
        assert [o.id for o in view.get_selected_objects()] == [1]
        view.close()
    finally:
        uninstall_shift_hscroll(app)


def test_virtual_scroll_refreshes_persistent_widgets():
    app = QApplication.instance() or QApplication(["ms-table-widget-test"])
    db = _make_db(60)
    config = TableConfig(
        model_class=_VirtualRow,
        columns=[ColumnDef("name", widget_factory=lambda d: QLabel(str(d.get("name", ""))))],
        page_size=50,
        load_mode=TableLoadMode.INFINITE,
    )
    view = SmartTableView(db, config)
    view.resize(500, 300)
    view.show()
    _settle(app)

    first = view._table.indexWidget(view._table.model().index(0, 0))
    assert isinstance(first, QLabel) and first.text() == "mol-00001"
    view._table.verticalScrollBar().setValue(5)
    app.processEvents()
    shifted = view._table.indexWidget(view._table.model().index(0, 0))
    assert isinstance(shifted, QLabel) and shifted.text() == "mol-00006"
    view.close()


def _small_view(app, height=400, count=300):
    config = TableConfig(
        model_class=_VirtualRow,
        columns=[ColumnDef("id"), ColumnDef("name")],
        page_size=50,
        load_mode=TableLoadMode.INFINITE,
        show_vertical_header=True,
    )
    view = SmartTableView(_make_db(count), config)
    view.resize(400, height)
    view.show()
    _settle(app)
    return view


def _ids(view):
    return [o.id for o in view.get_selected_objects()]


def test_select_row_takes_global_rows():
    """Hosts call `view._table.selectRow(row)` with rows of the full table (row of an id in
    `loaded_rows`); the viewport model must not read it as a local row."""
    app = QApplication.instance() or QApplication(["ms-table-select-row-test"])
    view = _small_view(app)
    emitted = []
    view.selection_changed.connect(emitted.append)

    view._table.selectRow(40)
    _settle(app)
    assert _ids(view) == [41]
    assert view._table.currentIndex().data(Qt.DisplayRole) in ("41", 41)  # scrolled into view
    assert emitted and [o.id for o in emitted[-1]] == [41]
    view._table.verticalScrollBar().setValue(0)
    _settle(app)
    assert view.current_object().id == 41  # still known with its row scrolled away

    # A blocked selection model selects quietly, like a plain QTableView.
    emitted.clear()
    selection = view._table.selectionModel()
    selection.blockSignals(True)
    try:
        view._table.selectRow(7)
    finally:
        selection.blockSignals(False)
    assert _ids(view) == [8] and not emitted
    view.close()


def test_selection_survives_viewport_shrink():
    app = QApplication.instance() or QApplication(["ms-table-shrink-test"])
    view = _small_view(app)
    bottom = view._viewport_row_capacity() - 1
    view._table.selectRow(bottom)
    assert _ids(view) == [bottom + 1]
    view.resize(400, 200)
    _settle(app)
    assert _ids(view) == [bottom + 1]
    view.close()


def test_shift_selects_global_range_across_scroll():
    app = QApplication.instance() or QApplication(["ms-table-shift-test"])
    view = _small_view(app)
    view._table.selectRow(2)  # anchor: id 3
    view._table.verticalScrollBar().setValue(100)
    _settle(app)
    rect = view._table.visualRect(view._table.model().index(3, 1))  # id 104
    QTest.mouseClick(view._table.viewport(), Qt.LeftButton, Qt.ShiftModifier, rect.center())
    _settle(app)
    first = max(3, view._model.window_start + 1)  # ids = row + 1; ranges keep only the loaded window
    kept = [3] if first > 3 else []  # the anchor's mark, when its row left the window
    assert _ids(view) == list(range(first, 105)) + kept

    # Shift+Down extends the same range by one row.
    QApplication.sendEvent(
        view._table, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.ShiftModifier)
    )
    _settle(app)
    assert _ids(view) == list(range(first, 106)) + kept

    # Ctrl+A selects every loaded row, not just the visible ones.
    QApplication.sendEvent(
        view._table, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    )
    _settle(app)
    assert len(_ids(view)) == view._model.loaded_count > view._viewport_row_capacity()
    view.close()


def test_ctrl_marks_outlive_the_rows_scrolled_out_of_the_window():
    """A row marked at the top stays marked (and is returned) after scrolling evicts it, and is
    highlighted again when it loads back."""
    app = QApplication.instance() or QApplication(["ms-table-marked-test"])
    view = _small_view(app, count=3000)
    view._table.selectRow(2)  # id 3, a plain click
    view._table.verticalScrollBar().setValue(2900)
    _settle(app)
    assert view._model.window_start > 2  # evicted
    rect = view._table.visualRect(view._table.model().index(1, 1))
    QTest.mouseClick(view._table.viewport(), Qt.LeftButton, Qt.ControlModifier, rect.center())
    _settle(app)
    far = view._table.model().index(1, 0).data(Qt.DisplayRole)
    assert sorted(_ids(view)) == sorted([3, int(far)])

    view._table.verticalScrollBar().setValue(0)
    _settle(app)
    assert 2 in view._virtual_selected_rows  # shown selected again
    assert sorted(_ids(view)) == sorted([3, int(far)])

    view._table.selectRow(5)  # a plain click: the marks are this row only
    _settle(app)
    assert _ids(view) == [6]
    view.close()
