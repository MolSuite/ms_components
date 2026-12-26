from __future__ import annotations

import subprocess
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QHelpEvent, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QAbstractSlider, QApplication

from ms_components.ms_monitor.detail import ChunkGrid, JobDetail, _colors
from ms_components.ms_monitor.jobs import JobList
from ms_components.ms_monitor.models import FailureState, JobMonitorState, ProjectMonitorState, TaskMonitorState, group_chunks
from ms_components.ms_monitor.polling import _Speeds
from ms_components.ms_monitor.widget import MolSuiteMonitorWidget

TRACEBACK = 'Traceback (most recent call last):\n  File "dock.py", line 3, in dock\nValueError: bad ligand\n'


def _job(**changes) -> JobMonitorState:
    values = dict(job_id="abc123", engine_id=7, name="docking", executor="local", status="running", progress=50.0,
                  chunks_total=4, chunks_done=1, chunks_failed=1, chunks_running=2, started_at=datetime.now())
    return JobMonitorState(**{**values, **changes})


def test_six_chunks_stay_in_source_order_across_retries():
    QApplication.instance() or QApplication([])
    grid = ChunkGrid()
    grid.resize(300, 100)
    samples = (
        ((0, 1, 3, 2, 0, 2), "1 assigned"),
        ((0, 0, 3, 2, 1, 2), "1 pending"),
        ((0, 1, 3, 2, 1, 2), "1 assigned"),
        ((0, 2, 3, 2, 1, 2), "1 done"),
    )
    grid.set_groups(group_chunks(bytes(samples[0][0]), 6))
    geometry = tuple(grid._geometry)
    for states, second in samples:
        grid.set_groups(group_chunks(bytes(states), 6))
        assert tuple(grid._geometry) == geometry
        assert grid.groups.counts == tuple(tuple(int(at == state) for at in range(5)) for state in states)
        assert second in grid._cell_tooltip(1)
    assert all(rect.top() == 0 for rect, _, _ in geometry)
    assert grid._cell_tooltip(2).startswith("Chunk 3\n0 done") and "1 failed" in grid._cell_tooltip(2)
    grid.resize(80, 100)
    image = grid.grab().toImage()  # Deliver the resize without opening a top-level window.
    assert grid._geometry[3][0].top() > 0
    assert grid._cell_tooltip(2).startswith("Chunk 3\n0 done")
    failed_cell = grid._geometry[2][0].toRect()
    failed_color = _colors()[3].rgb()
    assert image.pixelColor(failed_cell.center()).rgb() == failed_color
    assert image.pixelColor(failed_cell.topLeft() + QPoint(4, 4)).rgb() == failed_color


@pytest.mark.parametrize(("total", "per_cell", "cells"), [
    (100, 1, 100), (1_000, 1, 1_000), (1_001, 50, 21), (36_160, 200, 181), (10_000_000, 10_000, 1_000),
])
def test_grouping_covers_known_total_even_when_the_source_has_more_to_feed(total, per_cell, cells):
    groups = group_chunks(bytes([2, 0, 3, 1, 2, 1]), total)
    assert (groups.per_cell, len(groups.counts)) == (per_cell, cells)
    assert tuple(map(sum, zip(*groups.counts))) == (total - 5, 2, 2, 1, 0)
    assert groups.counts[-1] == (total - (cells - 1) * per_cell, 0, 0, 0, 0)


def test_grouped_grid_renders_partial_completion_and_both_markers(monkeypatch):
    app = QApplication.instance() or QApplication([])
    grid = ChunkGrid()
    grid.resize(600, 640)  # 181 cells of 200 chunks at the largest size
    states = b"\x02" * 200 + b"\x03" + bytes(35_799) + b"\x03\x01" + b"\x02" * 80
    groups = group_chunks(states, 36_160)
    grid.set_groups(groups)
    image = grid.grab().toImage()
    pending, running, done, failed, _ = _colors()

    def pixel(at, x, y):
        rect = grid._geometry[at][0]
        return image.pixelColor(int(rect.left()) + x, int(rect.top()) + y).rgb()

    assert pixel(0, 18, 8) == done.rgb()
    assert pixel(1, 18, 29) == pending.rgb()
    assert pixel(1, 27, 9) == failed.rgb()
    assert pixel(1, 1, 18) == pending.rgb()
    assert pixel(180, 18, 8) == pending.rgb()
    assert pixel(180, 18, 29) == done.rgb()
    assert pixel(180, 1, 18) == running.rgb()
    assert pixel(180, 34, 18) == running.rgb()
    assert pixel(180, 27, 9) == failed.rgb()
    rect = grid._geometry[-1][0]
    point = rect.center().toPoint()
    shown = []
    tooltip = SimpleNamespace(showText=lambda pos, text, *args: shown.append(text), hideText=lambda: None)
    monkeypatch.setattr("ms_components.ms_monitor.detail.QToolTip", tooltip)
    app.sendEvent(grid, QHelpEvent(QEvent.Type.ToolTip, point, grid.mapToGlobal(point)))
    assert shown == ["Chunks 36,001–36,160\n80 done · 0 writing · 1 assigned · 78 pending · 1 failed\n50.0% done"]
    gap = QPoint(int(rect.right()) + 2, point.y())
    app.sendEvent(grid, QHelpEvent(QEvent.Type.ToolTip, gap, grid.mapToGlobal(gap)))
    assert len(shown) == 1


def test_chunk_grid_waits_for_a_consistent_total_and_rebuilds_on_a_total_change(monkeypatch):
    QApplication.instance() or QApplication([])
    detail = JobDetail()
    for total, message in ((0, "Total unknown"), (1, "Updating total")):
        detail._show_grid(_job(chunks_total=total, chunk_states=b"\x02\x01"))
        assert detail._grid.groups is None
        assert detail._grid_meta.text() == message
    detail._show_grid(_job(chunks_total=4, chunk_states=b"\x02\x01"))
    assert detail._grid.groups.counts[-1] == (1, 0, 0, 0, 0)
    assert tuple(map(sum, zip(*detail._grid.groups.counts))) == (2, 1, 1, 0, 0)

    job = _job(chunks_total=36_160, chunk_states=b"\x02\x01")

    def unexpected_scan(*args):
        pytest.fail("the GUI should use the precomputed groups")

    monkeypatch.setattr("ms_components.ms_monitor.models.group_chunks", unexpected_scan)
    detail._show_grid(job)
    assert detail._grid.groups is job.chunk_groups and "up to 200 chunks" in detail._grid_meta.text()


def test_chunk_detail_follows_running_work_and_keeps_manual_selection_and_scroll():
    app = QApplication.instance() or QApplication([])
    reads = []

    class States(bytes):
        def __getitem__(self, key):
            reads.append(key)
            return super().__getitem__(key)

    def snapshot(active):
        return _job(chunks_total=36_160, chunk_states=States(bytes(active) + b"\x01"))

    detail = JobDetail()
    detail._chunk_scroll.resize(500, 135)
    detail.set_job(snapshot(990))
    grid, scroll = detail._grid, detail._chunk_scroll
    visible = scroll.grid
    bar = scroll.verticalScrollBar()
    assert detail._chunk_detail.isVisibleTo(detail) and grid.selected == 4
    assert detail._follow_chunks.isChecked() and bar.value() > 0
    assert visible.first + visible.selected == 990
    assert visible.groups.counts[visible.selected] == (0, 1, 0, 0, 0)

    detail.set_job(snapshot(2_590))
    assert grid.selected == 12 and visible.first + visible.selected == 2_590
    stable_top = bar.value()
    detail.set_job(snapshot(2_591))
    assert bar.value() == stable_top
    cursor = QPoint(20, 20)
    wheel = QWheelEvent(QPointF(cursor), QPointF(visible.mapToGlobal(cursor)), QPoint(), QPoint(0, 120),
                        Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
    app.sendEvent(visible, wheel)
    manual_top = bar.value()
    assert manual_top < stable_top and not detail._follow_chunks.isChecked()
    detail.set_job(snapshot(2_592))
    assert grid.selected == 12 and bar.value() == manual_top

    point = grid._geometry[5][0].center()
    mouse = QMouseEvent(QEvent.Type.MouseButtonRelease, point, QPointF(grid.mapToGlobal(point.toPoint())),
                        Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
    app.sendEvent(grid, mouse)
    assert grid.selected == 5 and detail._chunk_range.text() == "Chunks 1,001–1,200"
    assert visible._cell_tooltip(0).startswith("Chunk 1,001\n0 done · 0 writing · 0 assigned · 1 pending")
    bar.triggerAction(QAbstractSlider.SliderToMaximum)
    bottom = bar.value()
    detail.set_job(snapshot(8_000))
    assert grid.selected == 5 and bar.value() == bottom
    assert visible._cell_tooltip(len(visible.groups.counts) - 1).startswith("Chunk 1,200\n")

    detail._follow_chunks.click()
    assert grid.selected == 40 and visible.first + visible.selected == 8_000
    assert reads and all(0 < part.stop - part.start < 500 for part in reads)

    detail.set_job(_job(job_id="small", chunks_total=6, chunk_states=bytes(6)))
    assert grid.selected is None and not detail._chunk_detail.isVisibleTo(detail)


def test_the_strip_takes_the_height_the_groups_do_not_need():
    app = QApplication.instance() or QApplication([])
    detail = JobDetail()
    detail.show()

    def blank(width, height, total):
        """The height under the last cell of the groups."""
        detail.resize(width, height)
        detail.set_job(_job(chunks_total=total, chunk_states=b"\x02\x01"))
        for _ in range(3):
            app.processEvents()
        return detail._grid.height() - detail._grid._geometry[-1][0].bottom()

    assert blank(1000, 680, 14_344) == 0
    wide = blank(1700, 1000, 14_344), detail._chunk_scroll.height()
    assert wide[0] == 0 and wide[1] > 2 * detail._grid.height()
    assert blank(1000, 680, 14_344) == 0  # narrower again: more rows, and the room for them
    assert detail._grid._geometry[0][0].width() == 36
    blank(1000, 680, 800)  # one cell per chunk, no strip: the grid has the whole panel
    assert not detail._chunk_detail.isVisibleTo(detail) and detail._grid.height() > 400
    detail.close()


def test_chunk_detail_shows_whole_group_when_it_fits():
    QApplication.instance() or QApplication([])
    detail = JobDetail()
    detail._chunk_scroll.resize(500, 135)
    detail.set_job(_job(chunks_total=1_001, chunk_states=b"\x00\x01\x03"))
    scroll = detail._chunk_scroll
    scroll.resize(500, 135)  # showing the strip laid it out narrow (hidden: no resize event)
    scroll._refresh()
    assert scroll.verticalScrollBar().maximum() == 0
    assert len(scroll.grid.groups.counts) == 50
    assert scroll.grid._cell_tooltip(2).startswith("Chunk 3\n0 done · 0 writing · 0 assigned · 0 pending · 1 failed")


def test_speed_is_that_of_the_last_minutes_and_goes_once_the_job_ends():
    speeds, job = _Speeds(), _job(chunks_done=0, chunks_failed=0, throughput_eps=99.0)
    speeds.apply(job, 1000.0)
    assert job.throughput_eps == 99.0  # too soon to say: the mean since it began stands
    for t, done in ((1005.0, 10), (1010.0, 30)):
        job = _job(chunks_done=done, chunks_failed=0)
        speeds.apply(job, t)
    assert job.throughput_eps == 3.0 and job.throughput_history == [2.0, 4.0]
    assert job.seconds_left is None  # 30 of 4 settled: nothing left to wait for
    speeds.apply(_job(status="completed"), 1015.0)
    assert speeds._seen == {}


def test_a_measured_job_has_the_speed_of_its_items_and_its_history_in_chunks():
    speeds, job = _Speeds(), _job(chunks_done=0, chunks_failed=0, items_unit="records", items_done=0)
    speeds.apply(job, 1000.0)
    job = _job(chunks_done=10, chunks_failed=0, items_unit="records", items_done=300)
    speeds.apply(job, 1010.0)
    assert (job.throughput_eps, job.items_eps, job.throughput_history) == (1.0, 30.0, [1.0])


def test_measured_eta_and_percent_use_molecules_while_the_grid_uses_chunks():
    QApplication.instance() or QApplication([])
    job = _job(chunks_total=8500, chunks_done=496, chunks_failed=0, throughput_eps=4.3,
               items_unit="molecules", items_done=1_769_219, items_total=33_630_149, items_eps=15_429.1,
               estimate_from_items=True, chunk_states=bytes([2]) * 496 + bytes([1]))
    detail = JobDetail()
    detail.set_job(job)
    assert job.seconds_left == pytest.approx((33_630_149 - 1_769_219) / 15_429.1)
    assert detail._left.value.text() != "…"
    assert detail._pct.text() == "5.3%"
    assert detail._progress.value.text() == "496 / 8,500"
    assert job.chunk_groups.total == 8500
    job.chunks_total = 0  # an executor that still cannot estimate its chunk count
    assert job.seconds_left > 0 and job.progress_percent == pytest.approx(5.26, abs=0.02)


def test_the_throughput_card_leads_with_chunks_and_says_the_items_under_them():
    QApplication.instance() or QApplication([])
    detail = JobDetail()
    detail.set_job(_job(throughput_eps=2.0, items_unit="records", items_done=1200, items_total=5000, items_eps=64.0))
    assert (detail._speed.value.text(), detail._speed.unit.text()) == ("2.0", "chunks/s")
    assert detail._speed.sub.text() == "64.0 records/s"
    # How many are held is said under the chunks of the progress, and in the list of jobs.
    assert (detail._progress.unit.text(), detail._progress.sub.text()) == ("chunks", "1,200 / 5,000 records")
    from ms_components.ms_monitor.jobs import counts_label
    assert counts_label(_job(items_unit="ligands", items_done=27, items_total=2703)).startswith("27/2,703 ligands")
    detail.set_job(_job(throughput_eps=0.0, items_unit="ligands", items_done=0, items_total=9))  # none settled yet
    assert detail._speed.sub.text() == "— ligands/min"
    detail.set_job(_job(throughput_eps=2.0))  # one the application does not measure: as before
    assert detail._speed.unit.text() == "chunks/s" and "executing" in detail._speed.sub.text()


def test_the_cards_stay_in_place_as_the_speed_and_the_eta_grow():
    app = QApplication.instance() or QApplication([])
    detail = JobDetail()
    detail.resize(1100, 500)
    detail.show()
    places, units = set(), set()
    for speed in (0.0, 0.9 / 60, 9.9 / 60, 14 / 60, 59.9 / 60, 1.0, 12.3, 999.9, 9999.9):
        detail.set_job(_job(chunks_total=15_057, chunks_done=67, chunks_failed=0, throughput_eps=speed))
        app.processEvents()
        places.add(tuple((card.x(), card.width()) for card in (detail._progress, detail._left, detail._speed, detail._failed))
                   + (detail._trend.x(),))
        if 0 < speed < 1000:
            units.add(detail._speed.unit.x())
    detail.close()
    assert len(places) == 1 and len(units) == 1


@pytest.mark.parametrize(("seconds", "expected"), [(5, "0:05"), (65, "1:05"), (3600, "1:00:00"), (90061, "25:01:01")])
def test_job_detail_shows_elapsed_seconds_in_summary_and_header(seconds, expected):
    QApplication.instance() or QApplication([])
    start = datetime(2026, 1, 1)
    detail = JobDetail()
    detail.set_job(_job(status="completed", started_at=start, finished_at=start + timedelta(seconds=seconds)))
    assert detail._fact["elapsed"].text() == expected
    assert f"elapsed {expected}" in detail._meta.text()


def test_a_job_that_completed_with_nothing_to_run_says_so_and_not_completed():
    from ms_components.ms_monitor.jobs import badge_of, counts_label
    QApplication.instance() or QApplication([])
    start = datetime.now()
    empty = _job(status="completed", chunks_total=0, chunks_done=0, chunks_failed=0, chunks_running=0,
                 started_at=start, finished_at=start, items_unit="ligands")
    assert badge_of(empty)[0] == "NOTHING TO DO"
    assert counts_label(empty) == "0 chunks · took 0s"
    detail = JobDetail()
    detail.set_job(empty)
    assert detail._badge.text() == "NOTHING TO DO"
    # A job with work keeps its status, and so does a job that ran nothing because it failed.
    done = _job(status="completed", chunks_total=2, chunks_done=2, chunks_failed=0, chunks_running=0,
                started_at=start, finished_at=start + timedelta(seconds=5))
    assert badge_of(done)[0] == "COMPLETED" and counts_label(done) == "2/2 · took 5s"
    assert badge_of(_job(status="failed", chunks_total=0, chunks_done=0, chunks_failed=0))[0] == "FAILED"
    assert badge_of(_job(status="running", chunks_total=0, chunks_done=0, chunks_failed=0))[0] == "RUNNING"
    # Running for the engine with nothing started yet: it waits for room behind other jobs.
    waiting = dict(status="running", chunks_done=0, chunks_failed=0, chunks_running=0)
    assert badge_of(_job(**waiting))[0] == "QUEUED"
    assert badge_of(_job(**waiting, note="reading the file"))[0] == "RUNNING"


def test_the_detail_shows_the_numbers_the_tasks_and_the_failures_grouped():
    QApplication.instance() or QApplication([])
    detail = JobDetail()
    tasks = [TaskMonitorState(input=f"lig{i}", seconds=10, host="pc2") for i in range(3)]
    tasks.append(TaskMonitorState(input="slow", seconds=60, progress=40.0, host="pc3"))
    tasks.append(TaskMonitorState(input="packed", chunks=8, seconds=60, host="pc4"))  # 8 chunks: not slow at 60 s
    detail.set_job(_job(chunks_total=8, chunks_done=2, chunks_failed=1, chunks_running=4, throughput_eps=0.5,
                        tasks=tasks, chunk_states=bytes([2, 2, 3, 1, 1, 1, 1]), chunk_seconds=10.0,
                        task_steps=("read the shard", "prepare <each>")))

    assert detail._left.value.text() == "10s"
    assert detail._progress.value.text() == "2 / 8" and detail._pct.text() == "38%" and detail._legend[0][0].text() == "1"
    assert detail._bar.parts == (2, 0, 4, 1, 1) and (detail._speed.value.text(), detail._speed.unit.text()) == ("30.0", "chunks/min")
    assert detail._grid.isVisibleTo(detail) and tuple(map(sum, zip(*detail._grid.groups.counts))) == (1, 4, 2, 1, 0)
    assert detail._tabs.tabText(detail._tabs.indexOf(detail._running)) == "Tasks  5"
    # what a chunk takes over the tasks that ended, times the chunks a task carries, says which is slow
    assert "1 slow" in detail._tab_meta.text() and "12 chunks" in detail._tab_meta.text() and "10.0s" in detail._tab_meta.text()
    slow = detail._tasks.topLevelItem(3)
    assert (slow.text(2), slow.text(5)) == ("pc3", "40%") and slow.toolTip(0).startswith("slow:")
    assert not detail._tasks.topLevelItem(0).toolTip(0).startswith("slow:")
    assert detail._tasks.topLevelItem(4).text(1) == "8" and not detail._tasks.topLevelItem(4).toolTip(0).startswith("slow:")
    work = detail._work.text()
    assert "<li>read the shard</li>" in work and "prepare &lt;each&gt;" in work and "1 chunk." in work

    other = TRACEBACK.replace("bad ligand", "no atoms")
    detail.set_failures([FailureState(1, TRACEBACK, "a"), FailureState(2, TRACEBACK, "b"), FailureState(1, other, "c")], 5)
    top = [detail._errors.item(i).text() for i in range(detail._errors.count())]
    assert top == ["ValueError: bad ligand", "ValueError: no atoms", "… 2 more failed chunks not read"]
    assert detail._errors.item(0).data(Qt.UserRole + 1) == 2 and 'File "dock.py"' in detail._traceback.toPlainText()
    assert detail._tabs.tabText(detail._tabs.indexOf(detail._errors_tab)) == "Errors  5"
    assert detail._failed.sub.text() == "2 error types"

    detail.set_job(_job(status="completed", engine_id=None))  # of another session: no grid, a note
    assert not detail._grid.isVisibleTo(detail) and "not run by this session" in detail._meta.text()
    assert detail._fact["status"].text() == "completed"
    assert detail._fact["CPU"].text() == detail._fact["GPU"].text() == "—"  # recorded without its usage

    used = {"cpu_s": 7200.0, "peak_cpu": 4, "busy_s": 5400.0, "gpu_s": 1800.0, "peak_gpu": 1, "vram_mb": 1200,
            "gpu_util": 61.4}
    detail.set_job(_job(status="completed", engine_id=None, started_at=datetime(2026, 1, 1, 10),
                        finished_at=datetime(2026, 1, 1, 11), usage=used))
    assert detail._fact["CPU"].text() == "1.50 CPU·h · 1.5 busy of 2.0 held on average · 4 at most"
    assert detail._fact["GPU"].text() == "0.50 GPU·h · 1 at most · 1,200 MB VRAM at most · 61 % busy on average"


def test_a_campaign_keeps_summary_first_and_shows_steps_and_queue_progress():
    QApplication.instance() or QApplication([])
    detail = JobDetail()
    key = "c5062d49f65d65e0c9abb4d53e1f00aa"
    now = datetime.now().timestamp()
    campaign = _job(job_id=key, executor="hpc", steps=((now - 60, "sending its files"), (now - 20, "running in the queue")),
                    note="running in the queue (42): 3 of 8 done", progress=37.5)
    detail.set_job(_job())
    assert detail._tabs.widget(0) is detail._summary and detail._tabs.currentWidget() is detail._running
    assert not detail._tabs.isTabVisible(detail._tabs.indexOf(detail._steps))
    detail.set_job(campaign)
    assert detail._tabs.widget(0) is detail._summary and detail._tabs.currentWidget() is detail._running
    assert detail._tabs.isTabVisible(detail._tabs.indexOf(detail._steps))
    assert detail._steps.topLevelItemCount() == 2
    row = detail._tasks.topLevelItem(0)
    assert detail._tasks.topLevelItemCount() == 1 and row.text(0) == campaign.note and row.text(5) == "38%"
    assert detail._tabs.tabText(detail._tabs.indexOf(detail._running)) == "Tasks  1"
    assert detail._fact["key"].text() == "c5062d49…" and detail._fact["key"].toolTip() == key
    detail._tabs.setCurrentWidget(detail._errors_tab)
    detail.set_job(campaign)  # a poll of the same one keeps the tab chosen
    assert detail._tabs.currentWidget() is detail._errors_tab
    detail.set_job(_job())
    assert detail._tabs.widget(0) is detail._summary and detail._tabs.currentWidget() is detail._running
    assert not detail._tabs.isTabVisible(detail._tabs.indexOf(detail._steps))


def test_tab_focus_follows_the_jobs_start_and_end_without_stealing_focus_on_polls():
    QApplication.instance() or QApplication([])
    detail = JobDetail()
    detail.set_job(_job(status="waiting"))
    assert detail._tabs.currentWidget() is detail._summary
    detail.set_job(_job(status="running"))
    assert detail._tabs.currentWidget() is detail._running
    detail._tabs.setCurrentWidget(detail._errors_tab)
    detail.set_job(_job(status="running", progress=90.0))
    assert detail._tabs.currentWidget() is detail._errors_tab
    detail.set_job(_job(status="completed"))
    assert detail._tabs.currentWidget() is detail._summary


def test_monitor_widget_lists_filters_and_selects_the_jobs_and_empties_without_a_project():
    QApplication.instance() or QApplication([])
    widget = MolSuiteMonitorWidget()
    done = _job(job_id="old", engine_id=None, executor="ray", status="completed", chunks_done=4, chunks_failed=0,
                chunks_running=0)
    snapshot = ProjectMonitorState(project_id="p", project_name="Screening", has_project=True, jobs_active=1,
                                   jobs=[_job(), done])
    widget.update_snapshot(snapshot)
    assert widget._title_label.text() == "Screening"
    assert [job.job_id for job in widget._jobs_view.jobs()] == ["abc123", "old"]

    widget._jobs_view.select_job("old")
    assert widget._detail._name.text() == "docking" and widget._detail._chip.text() == "ray"
    assert not widget._cancel_button.isEnabled()
    widget.update_snapshot(snapshot)  # a poll keeps what is selected
    assert widget._jobs_view.selected_job_id() == "old"

    widget._jobs_view.set_search_text("dock")
    widget._jobs_view.set_status_filter("completed")
    assert widget._jobs_view.visible_job_ids() == ["old"]
    widget._jobs_view.set_status_filter("all")
    widget._hosts.filter_changed.emit({"local"})  # a host card clicked: only its executors' jobs
    assert widget._jobs_view.visible_job_ids() == ["abc123"] and not widget._filter_chip.isHidden()
    widget._detail.executor_clicked.emit("ray")  # the detail's executor chip
    assert widget._jobs_view.visible_job_ids() == ["old"] and widget._filter_chip.text().startswith("executor: ray")
    widget._filter_chip.click()  # ✕: every job again
    assert widget._jobs_view.visible_job_ids() == ["abc123", "old"] and widget._filter_chip.isHidden()

    widget.update_snapshot(ProjectMonitorState(has_project=False))
    assert widget._title_label.text() == "No active project" and not widget._jobs_view.jobs()
    assert widget._detail._name.text() == "Select a job"


def test_opening_monitor_focuses_running_work_but_polling_keeps_manual_selection():
    app = QApplication.instance() or QApplication([])
    widget = MolSuiteMonitorWidget()
    snapshot = ProjectMonitorState(project_id="p", has_project=True, jobs=[
        _job(job_id="waiting", status="waiting"),
        _job(job_id="running", name="P2Rank"),
        _job(job_id="other-running"),
        _job(job_id="completed", status="completed"),
    ])
    widget.update_snapshot(snapshot)
    assert widget._selected_job_id() == "running"
    widget.show()
    app.processEvents()
    try:
        assert widget._detail._tabs.currentWidget() is widget._detail._running
        widget._jobs_view.select_job("completed")
        widget.update_snapshot(snapshot)
        assert widget._selected_job_id() == "completed"
        assert widget._detail._tabs.currentWidget() is widget._detail._summary
        widget.hide()
        widget.show()
        app.processEvents()
        assert widget._selected_job_id() == "running"
        assert widget._detail._tabs.currentWidget() is widget._detail._summary
        assert widget._detail._name.text() == "P2Rank"
        assert widget._cancel_button.isEnabled()

        widget._jobs_view.select_job("other-running")
        widget.hide()
        widget.show()
        app.processEvents()
        assert widget._selected_job_id() == "other-running"
        assert widget._detail._tabs.currentWidget() is widget._detail._summary
    finally:
        widget.close()


def test_opening_monitor_reveals_running_job_hidden_by_old_filters():
    app = QApplication.instance() or QApplication([])
    widget = MolSuiteMonitorWidget()
    widget.update_snapshot(ProjectMonitorState(project_id="p", has_project=True, jobs=[
        _job(job_id="running", name="P2Rank", executor="local"),
        _job(job_id="completed", name="import", status="completed", executor="other"),
    ]))
    widget._jobs_view.select_job("completed")
    widget._search_input.setText("import")
    widget._status_filter.setCurrentIndex(widget._status_filter.findData("completed"))
    widget._filter({"other"}, "executor: other", host=False)
    widget.show()
    app.processEvents()
    try:
        assert widget._selected_job_id() == "running"
        assert "running" in widget._jobs_view.visible_job_ids()
        assert widget._search_input.text() == ""
        assert widget._status_filter.currentData() == "all"
        assert widget._filter_chip.isHidden()
    finally:
        widget.close()


def test_monitor_opened_before_first_snapshot_selects_work_when_it_arrives():
    app = QApplication.instance() or QApplication([])
    widget = MolSuiteMonitorWidget()
    widget.show()
    app.processEvents()
    try:
        widget.update_snapshot(ProjectMonitorState(project_id="p", has_project=True, jobs=[
            _job(job_id="waiting", status="waiting"), _job(job_id="running"),
        ]))
        assert widget._selected_job_id() == "running"
    finally:
        widget.close()


def test_reopening_monitor_selects_running_work_from_the_first_fresh_snapshot():
    app = QApplication.instance() or QApplication([])
    widget = MolSuiteMonitorWidget()
    done = _job(job_id="completed", status="completed")
    widget.update_snapshot(ProjectMonitorState(project_id="p", has_project=True, jobs=[done]))
    widget.show()
    app.processEvents()
    try:
        widget.hide()
        widget.show()
        app.processEvents()
        widget.update_snapshot(ProjectMonitorState(project_id="p", has_project=True, jobs=[_job(), done]))
        assert widget._selected_job_id() == "abc123"
        assert widget._detail._tabs.currentWidget() is widget._detail._summary
    finally:
        widget.close()


def test_manual_choice_after_opening_cancels_the_pending_fresh_snapshot_focus():
    app = QApplication.instance() or QApplication([])
    widget = MolSuiteMonitorWidget()
    done = _job(job_id="completed", status="completed")
    failed = _job(job_id="failed", status="failed")
    widget.update_snapshot(ProjectMonitorState(project_id="p", has_project=True, jobs=[done, failed]))
    widget.show()
    app.processEvents()
    try:
        widget._jobs_view.select_job("failed")
        widget.update_snapshot(ProjectMonitorState(project_id="p", has_project=True, jobs=[_job(), done, failed]))
        assert widget._selected_job_id() == "failed"
    finally:
        widget.close()


def test_monitor_keeps_finished_selection_without_active_work_and_falls_back_to_waiting():
    QApplication.instance() or QApplication([])
    widget = MolSuiteMonitorWidget()
    widget.update_snapshot(ProjectMonitorState(project_id="p", has_project=True, jobs=[
        _job(job_id="completed", status="completed"), _job(job_id="failed", status="failed"),
    ]))
    widget._jobs_view.select_job("failed")
    widget.select_active_job()
    assert widget._selected_job_id() == "failed"
    widget.update_snapshot(ProjectMonitorState(project_id="p", has_project=True, jobs=[
        _job(job_id="waiting", status="waiting"), _job(job_id="failed", status="failed"),
    ]))
    widget.select_active_job()
    assert widget._selected_job_id() == "waiting"


def test_a_mac_is_read_without_proc(tmp_path):
    """Run the Mac half of the script with stand-ins for its `sysctl`, `ps` and `vm_stat`."""
    from ms_components.ms_monitor.resources import _MAC, parse

    fakes = {
        "sysctl": 'case "$2" in hw.ncpu) echo 8 ;; hw.memsize) echo 17179869184 ;; esac',
        "ps": "printf ' 100.0\\n 50.0\\n 10.0\\n'",  # 160 % of one core = 20 % of eight
        "vm_stat": "printf 'Mach Virtual Memory Statistics: (page size of 16384 bytes)\\nPages free:  65536.\\n"
                   "Pages active:  9999.\\nPages inactive:  131072.\\nPages speculative:  65536.\\n'",  # 4 GB free
    }
    for name, body in fakes.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    text = subprocess.check_output(["sh", "-c", _MAC], text=True, env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    sample, _ = parse(text, None)
    assert (sample.cpu, round(sample.mem), round(sample.mem_total_gb)) == (20.0, 75, 16), text

def test_the_hosts_are_listed_once_with_their_executors_and_a_queue_is_read_for_its_nodes():
    from ms_components.ms_monitor.resources import parse, workspace_hosts

    first = "cpu  100 0 100 800 0 0 0 0 0 0\nMemTotal: 16777216 kB\nMemAvailable: 4194304 kB\n"
    sample, ticks = parse(first, None)
    assert sample.cpu is None and (round(sample.mem), round(sample.mem_total_gb)) == (75, 16)
    second = "cpu  400 0 100 1100 0 0 0 0 0 0\nMemTotal: 16777216 kB\nMemAvailable: 4194304 kB\n35, 512, 6144\n"
    sample, _ = parse(second, ticks)
    assert round(sample.cpu) == 50 and sample.gpus == [(35.0, 512.0, 6144.0)]

    hosts = {"pc2": SimpleNamespace(address="me@pc2"), "hpc": SimpleNamespace(address="me@login")}
    workspace = SimpleNamespace(
        settings_manager=SimpleNamespace(settings=SimpleNamespace(hosts=hosts)),
        executors=lambda: [
            {"name": "ray", "kind": "ray", "state": "on", "hosts": ["pc2"]},
            {"name": "gpus", "kind": "ray", "state": "on", "hosts": ["pc2"]},
            {"name": "slurm", "kind": "queue", "state": "on", "hosts": ["hpc"]},
            {"name": "off", "kind": "ray", "state": "off", "hosts": ["pc9"]},
        ])
    assert workspace_hosts(workspace) == [
        ("local", "", "local", [], 5),
        ("pc2", "me@pc2", "ray", ["ray", "gpus"], 15),
        ("hpc", "me@login", "queue", ["slurm"], 30),
    ]


def test_a_queue_is_read_from_what_it_says_of_its_nodes():
    QApplication.instance() or QApplication([])
    from ms_components.ms_monitor.resources import HostsStrip, _HostCard, _Reader, queue_asked

    nodes = [{"name": "w1", "state": "mixed", "cpus": 4, "cpus_used": 3, "mem_gb": 8.0, "mem_used_gb": 2.0,
              "gpus": 2, "gpus_used": 1, "load": 1.5, "partitions": ["debug"]},
             {"name": "w2", "state": "down*", "cpus": 4, "cpus_used": 0, "mem_gb": 8.0, "mem_used_gb": 0.0,
              "gpus": 0, "gpus_used": 0, "load": None, "partitions": ["debug"]}]
    asked = []
    workspace = SimpleNamespace(queue_nodes=lambda executor: asked.append(executor) or nodes)
    ask = HostsStrip(workspace, hosts=lambda: [])._nodes("queue", ["slurm"])
    sample = _Reader("me@nowhere.invalid", nodes=ask).read()  # ssh there would fail: the queue says it
    assert asked == ["slurm"] and sample.error == ""
    assert (sample.cpu, sample.mem, len(sample.gpus), sample.gpus[0][0]) == (37.5, 12.5, 2, 50.0)
    card = _HostCard("hpc", "me@login", "queue", ["slurm"], 30)
    card.apply(sample)
    assert "2 nodes, 1 up" in card.about.text()
    # A queue is shared: by default its card says what its jobs asked of it; "Nodes", each node.
    assert card.pages.currentIndex() == 0 and not card.toggle.isChecked()
    card.toggle.setChecked(True)
    shown = [card.node_grid.itemAt(i).widget().text() for i in range(card.node_grid.count())]
    assert card.pages.currentIndex() == 1 and {"w1", "w2", "down*", "3/4 CPUs", "1/2 GPUs"} <= set(shown)
    card.toggle.setChecked(False)
    assert card.pages.currentIndex() == 0
    assert "me@login" in card.toolTip() and "CPUs 3/8" in card.toolTip()  # the hover of the card says it too
    jobs = [SimpleNamespace(asked={"nodes": 2, "cpus": 4, "memory_gb": 8, "gpus": 1}),
            SimpleNamespace(asked={"cpus": 2, "gpus": "a100:1"}), SimpleNamespace(asked=None)]
    asked_of = queue_asked(jobs)
    assert asked_of == {"cpu": 10, "memory": 16, "gpu": 2}
    card.set_jobs(3, 0, asked_of)
    assert card.asked["cpu"].value.text() == "10 CPUs" and card.asked["gpu"].toolTip().startswith("GPUs asked")
    assert not card.asked["cpu"].icon.pixmap().isNull()
    assert _Reader("x", nodes=lambda: []).read().error == "the queue lists no nodes"
    assert HostsStrip(workspace, hosts=lambda: [])._nodes("ray", ["ray"]) is None


def test_a_host_under_a_ray_is_read_from_its_metrics_with_no_ssh():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from ms_components.ms_monitor.resources import HostsStrip, _Reader

    text = ('# HELP ray_node_cpu_utilization Total CPU usage\n'
            'ray_node_cpu_utilization{ip="10.0.0.2",SessionName="s"} 42.5\n'
            'ray_node_mem_used{ip="10.0.0.2"} 4294967296.0\n'
            'ray_node_mem_total{ip="10.0.0.2"} 17179869184.0\n'
            'ray_node_cpu_count{ip="10.0.0.2"} 12.0\n'
            'ray_node_gpus_utilization{GpuDeviceName="NVIDIA A100",GpuIndex="1",ip="10.0.0.2"} 80.0\n'
            'ray_node_gram_used{GpuIndex="1",ip="10.0.0.2"} 2048.0\n'
            'ray_node_gram_available{GpuIndex="1",ip="10.0.0.2"} 4096.0\n'
            'ray_node_gpus_utilization{GpuDeviceName="NVIDIA A100",GpuIndex="0",ip="10.0.0.2"} 20.0\n')

    class Metrics(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(text.encode())

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Metrics)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/metrics"
    try:
        asked = []
        workspace = SimpleNamespace(node_metrics=lambda executor: asked.append(executor) or {"pc2": url})
        metrics = HostsStrip(workspace, hosts=lambda: [])._metrics("pc2", "ray", ["ray"])
        reader = _Reader("me@nowhere.invalid", metrics)  # ssh there would fail: the sample says it did not go
        for _ in range(2):
            sample = reader.read()
            assert (sample.error, sample.via, sample.cpu, round(sample.mem), round(sample.mem_total_gb)) == ("", "Ray", 42.5, 25, 16)
            assert sample.gpus == [(20.0, 0.0, 0.0), (80.0, 2048.0, 6144.0)]
            assert sample.hardware == {"threads": 12, "gpus": ["NVIDIA A100", "NVIDIA A100"]}  # read once, no ssh
        assert asked == ["ray"]  # the URL is kept while it answers
        assert HostsStrip(workspace, hosts=lambda: [])._metrics("pc2", "queue", ["slurm"]) is None
    finally:
        server.shutdown()


def test_the_hover_of_a_host_says_its_cpu_memory_and_cards():
    QApplication.instance() or QApplication([])
    from ms_components.ms_monitor.resources import Sample, _HostCard, _Reader, parse_hardware

    said = parse_hardware("model name\t: AMD Ryzen 7 3700X 8-Core Processor\nthreads: 16\n"
                          "gpu: NVIDIA GeForce GTX 1660 SUPER\ngpu: NVIDIA GeForce GTX 1660 SUPER\n")
    assert said == {"cpu": "AMD Ryzen 7 3700X 8-Core Processor", "threads": 16, "gpus": ["NVIDIA GeForce GTX 1660 SUPER"] * 2}
    card = _HostCard("local", "", "local", [], 5)
    card.apply(Sample(cpu=9.0, mem=20.0, mem_used_gb=9.0, mem_total_gb=47.0,
                      gpus=[(1.0, 100.0, 6144.0)] * 2, hardware=said))
    tip = card.toolTip()
    assert "AMD Ryzen 7 3700X 8-Core Processor · 16 threads" in tip and "<b>Memory</b> 47 GB" in tip
    assert "2× NVIDIA GeForce GTX 1660 SUPER · 6 GB" in tip and "Click: only its jobs" in tip
    assert _Reader("").read().hardware.get("threads")  # this machine, read with no ssh


def test_a_titled_job_shows_its_title_and_keeps_its_name_in_the_tooltip():
    QApplication.instance() or QApplication([])
    detail = JobDetail()
    detail.set_job(_job(name="amdock_docking_job", title="Docking · gnina (CNN)"))
    assert detail._name.text() == "Docking · gnina (CNN)" and detail._name.toolTip() == "amdock_docking_job"
    detail.set_job(_job(name="amdock_docking_job"))
    assert detail._name.text() == "amdock_docking_job" and detail._name.toolTip() == ""


def test_a_job_submitted_after_others_still_going_says_it_waits_for_them_by_name(monkeypatch):
    from ms_components.ms_monitor.jobs import counts_label

    QApplication.instance() or QApplication([])
    widget = MolSuiteMonitorWidget()
    prep = _job(job_id="prep", name="prepare", title="Prepare receptors")
    ended = _job(job_id="ended", name="import", status="completed")
    dock = _job(job_id="dock", name="dock", status="waiting", chunks_done=0, chunks_failed=0,
                after=("prep", "ended", "gone"), chunk_states=b"")
    free = _job(job_id="free", name="score", status="waiting", chunks_done=0, chunks_failed=0, after=("ended",))

    def unexpected_scan(*args):
        pytest.fail("adding the waiting note should preserve the precomputed groups")

    monkeypatch.setattr("ms_components.ms_monitor.models.group_chunks", unexpected_scan)
    widget.update_snapshot(ProjectMonitorState(project_id="p", has_project=True, jobs=[prep, ended, dock, free]))
    jobs = {job.job_id: job for job in widget._jobs_view.jobs()}
    said = {job_id: counts_label(job) for job_id, job in jobs.items()}
    assert said["dock"].endswith("· waits for Prepare receptors")
    assert "waits for" not in said["free"]  # what it came after has ended: it waits for room, not for a job
    assert jobs["dock"].chunk_groups is dock.chunk_groups


def test_cards_and_grid_count_from_the_same_chunk_bytes():
    """The snapshot's counters are a moment older than the bytes: the bytes win, and every place adds up."""
    QApplication.instance() or QApplication([])
    job = _job(chunks_total=10, chunks_done=1, chunks_failed=0, chunks_running=9,  # stale counters
               chunk_states=bytes([2, 2, 2, 3, 1, 4]))
    assert (job.chunks_done, job.chunks_computed, job.chunks_running, job.chunks_failed) == (3, 1, 1, 1)
    detail = JobDetail()
    detail.set_job(job)
    assert detail._bar.parts == (3, 1, 1, 1, 4) and sum(detail._bar.parts) == 10
    assert tuple(map(sum, zip(*detail._grid.groups.counts))) == (4, 1, 3, 1, 1)
    assert (detail._legend[4][0].text(), detail._legend[0][0].text()) == ("1", "4")


def test_a_computed_chunk_has_its_own_color_until_it_is_delivered():
    QApplication.instance() or QApplication([])
    grid = ChunkGrid()
    grid.resize(200, 200)
    grid.set_groups(group_chunks(bytes([4, 2]), 2))
    image = grid.grab().toImage()
    computed, done = _colors()[4], _colors()[2]
    centers = [grid._geometry[at][0].center().toPoint() for at in (0, 1)]
    assert [image.pixelColor(at).rgb() for at in centers] == [computed.rgb(), done.rgb()]
    assert computed.rgb() != done.rgb()


def test_cancel_offers_to_keep_the_jobs_waiting_for_the_selected_one():
    QApplication.instance() or QApplication([])
    widget = MolSuiteMonitorWidget()
    calls = []
    widget._bridge = SimpleNamespace(cancel_job=lambda job_id, **kw: calls.append((job_id, kw)) or False,
                                     select_job=lambda job_id: None, get_job_detail=lambda job_id: None)
    gen = _job(job_id="gen", name="3d")
    prep = _job(job_id="prep", name="prepare", title="Prepare ligands", status="waiting", after=("gen",))
    widget.update_snapshot(ProjectMonitorState(project_id="p", has_project=True, jobs=[gen, prep]))
    widget._jobs_view.select_job("gen")
    menu = widget._cancel_button.menu()
    assert menu is not None and "Prepare ligands" in menu.actions()[0].text()
    menu.actions()[1].trigger()
    assert calls == [("gen", {"keep_dependents": True})]
    widget._jobs_view.select_job("prep")  # nothing waits for it: a plain button
    assert widget._cancel_button.menu() is None


def test_a_long_note_wraps_under_the_bar_and_the_row_grows():
    QApplication.instance() or QApplication([])
    jobs = JobList()
    jobs.resize(360, 400)
    waits = ", ".join(f"Prepare receptors {n}" for n in range(6))
    jobs.set_jobs([_job(job_id="a", status="waiting", note="waits for " + waits, chunks_done=0, chunks_failed=0),
                      _job(job_id="b")])
    jobs.doItemsLayout()
    tall, short = (jobs.visualItemRect(jobs.item(i)).height() for i in range(2))
    assert short == 58 and tall > 58 + 20  # the whole note shows, on lines of its own


def test_the_charts_show_this_apps_part_of_the_machine():
    import sys
    import time

    QApplication.instance() or QApplication([])
    from ms_components.ms_monitor.resources import Sample, _HostCard, _Reader

    reader = _Reader("")  # this machine: the app and what it started
    child = subprocess.Popen([sys.executable, "-c", "b = bytearray(200 << 20); b[::4096] = b'1' * len(b[::4096])\nwhile True: pass"])
    try:
        assert reader.read().own_cpu is None  # the first read only starts the count
        time.sleep(1.0)
        sample = reader.read()
    finally:
        child.kill()
        child.wait()
    assert 0.2 < sample.own_gb < sample.mem_used_gb
    assert 0 < sample.own_cpu <= sample.cpu

    card = _HostCard("here", "", "local", [], 30)
    card.apply(Sample(cpu=40, mem=50, mem_used_gb=16, mem_total_gb=32, own_cpu=10, own_gb=4,
                      gpus=[(80, 3072, 6144), (0, 0, 6144)], own_gpus=[(60, 1024), (0, 0)]))
    cpu, gpu = card.charts
    assert cpu.reads[-1] == ((40, 10), (50.0, 12.5)) and cpu.memory_note == ("4.0", "16 GB")
    assert gpu.reads[-1] == ((40, 30), (25.0, 100 / 12)) and gpu.load == "GPU 2×"
    card.apply(Sample(cpu=40, mem=50, mem_used_gb=16, mem_total_gb=32))  # a remote host: the machine only
    assert cpu.reads[-1] == ((40, None), (50.0, None)) and cpu.memory_note == ("", "16 GB")
    for chart in card.charts:
        chart.resize(240, 80)
        chart.grab()


def test_the_charts_change_layout_while_shown():
    QApplication.instance() or QApplication([])
    from ms_components.ms_monitor.resources import HostsStrip

    strip = HostsStrip(hosts=lambda: [("here", "", "local", [], None)])
    strip.show()
    names = lambda: [(chart.load, chart.memory) for chart in strip._cards["here"].charts]  # noqa: E731
    assert names() == [("CPU", "RAM"), ("GPU", "VRAM")]
    strip.set_charts("separate")
    assert names() == [("CPU", ""), ("", "RAM"), ("GPU", ""), ("", "VRAM")]
    strip.close()


def test_a_bar_keeps_its_reads_as_the_chart_moves():
    QApplication.instance() or QApplication([])
    from ms_components.ms_monitor.resources import _HISTORY, UsageChart

    chart = UsageChart("CPU")
    for value in range(_HISTORY + 1):  # one more than it keeps
        chart.push((value, None))
    before = [bar[1:] for bar in chart._bars(4)]
    chart.push((99, None))
    assert [bar[1:] for bar in chart._bars(4)][1:-1] == before[1:-1]


def test_the_pointer_at_rest_on_a_chart_keeps_its_values_and_on_its_labels_says_the_hardware():
    app = QApplication.instance() or QApplication([])
    from PySide6.QtWidgets import QToolTip
    from ms_components.ms_monitor.resources import Sample, _HostCard

    card = _HostCard("local", "", "local", [], 5)
    card.apply(Sample(cpu=9.0, own_cpu=4.0, mem_used_gb=9.0, mem_total_gb=45.0,
                      hardware={"cpu": "Ryzen 7", "threads": 16, "gpus": []}))
    card.show()
    app.processEvents()
    chart = card.charts[0]

    def rest(x, y):
        QToolTip.hideText()
        app.sendEvent(chart, QHelpEvent(QEvent.Type.ToolTip, QPoint(x, y), chart.mapToGlobal(QPoint(x, y))))
        return QToolTip.text()

    assert rest(chart.width() - 1, chart.height() - 5) == "CPU: 9% · this app 4%\nRAM: 20%\nnow"
    assert "Ryzen 7" not in rest(2, chart.height() - 5)  # no read there yet: nothing, not the hardware
    assert "Ryzen 7" in rest(5, 5) and "<b>Charts</b>" in card.toolTip()
    card.close()


def test_the_gpu_part_of_this_app_is_read_by_the_name_of_the_column():
    from ms_components.ms_monitor.resources import parse_pmon

    said = ("# gpu         pid   type     sm    mem    enc    dec    jpg    ofa     fb   ccpm    command\n"
            "# Idx           #    C/G      %      %      %      %      %      %     MB     MB    name\n"
            "    0         10     C     30      4      -      -      -      -    500      0    vina\n"
            "    0         11     C      -      -      -      -      -      -     40      0    vina\n"
            "    1         10     C      5      0      -      -      -      -    100      0    vina\n"
            "    0         99     G     20      1      -      -      -      -    300      0    Xorg\n"
            "    1          -     -      -      -      -      -      -      -      -      -    -\n")
    assert parse_pmon(said, {10, 11}, 2) == [(30, 540), (5, 100)]
