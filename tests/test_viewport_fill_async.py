"""ensure_viewport_filled must not COUNT on the GUI thread: a slow count froze the app."""
import threading

from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QApplication
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlmodel import Field, Session, SQLModel, create_engine

from ms_components.ms_table import ColumnDef, SmartTableView, TableConfig, TableLoadMode


class _FillRow(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)


def test_viewport_fill_counts_off_the_gui_thread():
    app = QApplication.instance() or QApplication([])
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine, tables=[_FillRow.__table__])
    factory = sessionmaker(bind=engine, class_=Session)

    class DB:
        def get_session(self):
            return factory()

    view = SmartTableView(DB(), TableConfig(model_class=_FillRow, columns=[ColumnDef("id")],
                                           load_mode=TableLoadMode.INFINITE))
    QThreadPool.globalInstance().waitForDone()
    app.sendPostedEvents()

    gate, threads, refreshes = threading.Event(), [], []

    def slow_count():
        threads.append(threading.current_thread())
        gate.wait(5)
        return 10_000

    view._builder.count = slow_count
    view.refresh = lambda: refreshes.append(1)
    assert view.ensure_viewport_filled() is False  # returns while the COUNT still waits
    assert view.ensure_viewport_filled() is False  # and does not queue a second one
    gate.set()
    QThreadPool.globalInstance().waitForDone()
    app.sendPostedEvents()
    assert len(threads) == 1 and threads[0] is not threading.main_thread()
    assert refreshes == [1]  # enough rows to fill the view: it reloads when the count lands
    engine.dispose()
