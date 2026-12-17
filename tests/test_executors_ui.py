"""The Settings pages of hosts and executors and the quick panel, on a real workspace whose
Ray runs nothing."""
import threading
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from ms_components.ms_executors import ExecutorsPanel, KeptPage, _Steps, _value


class _Ray:
    capacity, uses_tokens = 1, False

    def __init__(self, *said, **init):
        pass

    def bind(self, on_done):
        pass

    def shutdown(self):
        pass


def _until(check, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not check():
        QApplication.processEvents()
        time.sleep(0.01)
    return check()


def test_hosts_and_executors_are_kept_and_started_from_the_ui(tmp_path, monkeypatch):
    from ms_flow import engine as engines
    from ms_flow import ray_hosts
    from ms_flow.api import Workspace

    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("MOLSUITE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(ray_hosts, "RayOverHosts", _Ray)
    monkeypatch.setattr(engines, "RayExecutor", _Ray)
    monkeypatch.setattr(QMessageBox, "question", lambda *asked: QMessageBox.StandardButton.Yes)
    ms = Workspace(app_id="ui")
    try:
        hosts, executors = KeptPage(ms, "hosts"), KeptPage(ms, "executors")

        assert not hosts._editors["address"].isEnabled() and not hosts.remove_button.isEnabled()  # `local`
        hosts.check_button.click()  # `local`: what this machine is, with no ssh
        assert _until(lambda: hosts.check_button.isEnabled())
        assert hosts.report.toPlainText().startswith("Connected to this machine") and "ms_flow " in hosts.report.toPlainText()
        hosts.new_button.click()
        hosts.name.setText("laptop")
        hosts.save_button.click()
        assert "no address" in hosts.said.text() and "laptop" not in ms.settings_manager.settings.hosts
        hosts._editors["address"].setText("192.168.1.2")
        hosts._editors["env"].setText("/env")
        hosts._editors["cpus"].setValue(-2)
        hosts._editors["tools"].setPlainText("vina = /opt/vina")
        hosts.save_button.click()
        laptop = ms.settings_manager.settings.hosts["laptop"]
        assert (laptop.address, laptop.cpus, laptop.tools) == ("192.168.1.2", -2, {"vina": "/opt/vina"})
        assert hosts.names.currentItem().text() == "laptop" and hosts.name.isReadOnly()

        executors.reload()  # what showing it does
        assert not executors._editors["kind"].isEnabled()  # `local` is the pool, and stays so
        assert executors._editors["scheduler"].isHidden()
        executors.new_button.click()
        kind, ticks = executors._editors["kind"], executors._editors["hosts"]
        assert [kind.itemData(i) for i in range(kind.count())] == ["ray", "queue"]
        assert executors._editors["scheduler"].isHidden() and executors._editors["modules"].isHidden()
        for row in range(ticks.count()):
            ticks.item(row).setCheckState(Qt.CheckState.Checked)
        kind.setCurrentIndex(kind.findData("queue"))
        assert not executors._editors["scheduler"].isHidden()
        # A queue has one machine, its login node: the ticks of a Ray do not stay, and one tick takes the other's place.
        assert executors._form.labelForField(ticks).text() == "Login node" and _value(ticks) == ["local"]
        ticks.item(1).setCheckState(Qt.CheckState.Checked)
        assert _value(ticks) == ["laptop"]
        kind.setCurrentIndex(kind.findData("ray"))
        assert executors._form.labelForField(ticks).text() == "Hosts"
        executors.name.setText("lab")
        for row in range(ticks.count()):
            ticks.item(row).setCheckState(Qt.CheckState.Checked)
        executors.save_button.click()
        lab = ms.settings_manager.settings.executors["lab"]
        assert (lab.kind, lab.hosts) == ("ray", ["local", "laptop"]) and "is kept" in executors.said.text()

        hosts.reload(select="laptop")
        hosts.remove_button.click()
        assert "is a host of lab" in hosts.said.text()  # refused by the workspace, and said

        panel = ExecutorsPanel(ms)
        assert panel.states["lab"].text() == "Off" and panel.defaults["local"].isChecked()
        panel.defaults["lab"].click()
        assert ms.settings_manager.settings.general.default_executor == "lab"
        ms.create_or_open_project(name="one", folder=tmp_path / "one", description="", activate=True)
        panel.buttons["lab"].click()
        assert _until(lambda: panel.states["lab"].text() == "On")
        assert panel.buttons["lab"].text() == "Deactivate"
        assert "`local` works for `lab`" in panel.states["local"].text() and not panel.buttons["local"].isEnabled()
        executors.reload(select="lab")
        executors.save_button.click()  # nothing that changes how it connects: taken as it runs
        assert "is kept" in executors.said.text()
        executors._editors["hosts"].item(1).setCheckState(Qt.CheckState.Unchecked)
        executors.save_button.click()  # its hosts do
        assert "in use by `lab`" in executors.said.text()
        executors.reload(select="lab")
        panel.buttons["lab"].click()
        assert _until(lambda: panel.states["lab"].text() == "Off" and panel.states["local"].text() == "On")

        def unprepared(address, busy, on_line):
            on_line(f"looking for {address}")
            on_line(f"[0/2] preparing {address}")
            raise OSError(f"{address} is not reached")

        ms.host_env = unprepared
        ms.save_host("laptop", address="192.168.1.2")  # no environment named: the app is asked, and fails
        panel.buttons["lab"].click()
        assert _until(lambda: "lab: 192.168.1.2 is not reached" in panel.said.toPlainText())
        assert "looking for 192.168.1.2" in panel.said.toPlainText() and panel.states["lab"].text() == "Off"
        assert "[0/2]" not in panel.said.toPlainText() and panel.steps.isHidden()  # the bar, gone when it ended

        executors.reload(select="lab")
        executors.remove_button.click()
        assert "lab" not in ms.settings_manager.settings.executors
        panel.refresh()
        assert set(panel.buttons) >= {"local"} and "lab" not in [row["name"] for row in ms.executors()]
    finally:
        ms.shutdown()
        app.processEvents()


def test_a_host_is_given_the_programs_ticked_for_it_when_synced(tmp_path, monkeypatch):
    from ms_flow.api import Workspace

    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("MOLSUITE_HOME", str(tmp_path / "home"))
    ms = Workspace(app_id="ui")
    asked, seen = [], threading.Event()

    def prepare(address, busy, on_line):
        asked.append((address, ms.settings_manager.settings.hosts["laptop"].install))
        on_line(f"installing on {address}")
        on_line(f"[1/3] preparing {address}")  # moves the bar, and is not in the log
        seen.wait(10)  # while the test looks at the bar
        return "/far/env"

    ms.host_env = prepare
    try:
        hosts = KeptPage(ms, "hosts", programs=("vina", "unidock"))
        assert hosts._editors["install"].isHidden() and hosts.sync_button.isHidden()  # `local`: nothing to choose
        hosts.new_button.click()
        hosts.name.setText("laptop")
        hosts._editors["address"].setText("192.168.1.2")
        ticks = hosts._editors["install"]
        assert not ticks.isHidden() and _value(ticks) == ["vina", "unidock"]  # a new host: each one
        ticks.item(0).setCheckState(Qt.CheckState.Unchecked)
        hosts.save_button.click()
        assert ms.settings_manager.settings.hosts["laptop"].install == ["unidock"]

        hosts.sync_button.click()
        assert _until(lambda: not hosts.steps.isHidden()) and (hosts.steps.bar.value(), hosts.steps.bar.maximum()) == (1, 3)
        assert hosts.steps.label.text().startswith("preparing 192.168.1.2  ·  0:0")
        assert hosts.steps.label.text().endswith("step 2 of 3")
        seen.set()
        assert _until(lambda: hosts.sync_button.isEnabled() and "ready" in hosts.report.toPlainText())
        assert asked == [("192.168.1.2", ["unidock"])] and "installing on 192.168.1.2" in hosts.report.toPlainText()
        assert "[1/3]" not in hosts.report.toPlainText() and hosts.steps.isHidden()

        ms.save_host("laptop", address="192.168.1.2", env="/mine")
        hosts.reload(select="laptop")
        hosts.sync_button.click()
        assert "names its own environment" in hosts.report.toPlainText() and len(asked) == 1
    finally:
        ms.shutdown()
        app.processEvents()


def test_the_bar_says_what_is_done_for_how_long_and_waits_with_nothing_to_count():
    QApplication.instance() or QApplication([])
    steps = _Steps(None)
    assert not steps.take("a line for the log") and steps.isHidden()
    assert steps.take("[0/0] starting lab") and steps.bar.maximum() == 0 and not steps.full()  # busy
    assert steps.label.text() == "starting lab  ·  0:00"
    steps._since -= 75  # a step of minutes
    steps.take("[0/0] starting lab")
    assert steps.label.text() == "starting lab  ·  1:15"
    assert steps.take("[2/2] pc2: ready") and steps.full() and steps.label.text() == "pc2: ready  ·  0:00"


def test_a_download_has_its_own_bar_named_by_the_file_and_gone_with_its_step():
    QApplication.instance() or QApplication([])
    steps = _Steps(None)
    steps.take("[1/3] install what AMDockVS needs")
    assert not steps.take("  Downloading https://download.pytorch.org/whl/torch-2.9.1.whl (800.0 MB)")  # logged too
    assert steps.take("Progress 0 of 838860800") and steps.download.isVisibleTo(steps)
    assert steps.take("Progress 419430400 of 838860800")
    assert steps.download.text() == "torch-2.9.1.whl  ·  400 of 800 MB"
    steps.take("[2/3] install AMDockVS")
    assert not steps.download.isVisibleTo(steps)


def test_the_panel_holds_the_app_while_an_executor_starts():
    QApplication.instance() or QApplication([])

    class Busy:
        def __init__(self):
            self.go = threading.Event()

        def executors(self):
            return [{"name": "lab", "state": "off", "default": False, "kind": "ray", "hosts": ["pc2"], "why": ""}]

        def activate(self, name, said):
            self.go.wait(10)

    ms = Busy()
    panel = ExecutorsPanel(ms)
    panel.show()
    panel.buttons["lab"].click()
    assert panel.windowModality() == Qt.WindowModality.ApplicationModal and panel.isVisible()
    panel.reject()
    assert panel.isVisible()  # not closed while it starts
    ms.go.set()
    assert _until(lambda: panel.windowModality() == Qt.WindowModality.NonModal)
    panel.reject()
    assert not panel.isVisible()


def test_a_sync_stopped_by_a_lock_left_behind_unlocks_it_when_told_and_tries_again(tmp_path, monkeypatch):
    import json

    from ms_env import prefix_lock
    from ms_flow.api import Workspace
    from PySide6.QtWidgets import QMessageBox

    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("MOLSUITE_HOME", str(tmp_path / "home"))
    prefix, lock = str(tmp_path / "env"), tmp_path / "env.ms-env-lock"
    lock.mkdir()
    (lock / "owner.json").write_text(json.dumps({"client": "elsewhere", "pid": 7, "since": "today"}))
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda _parent, _title, text, *_: (
        asked.append(text), QMessageBox.StandardButton.Yes)[1])
    ms = Workspace(app_id="ui")

    def prepare(address, busy, on_line):
        try:
            with prefix_lock(prefix):
                return "/far/env"
        except Exception as error:
            raise RuntimeError("could not install") from error  # as the app wraps it

    ms.host_env = prepare
    try:
        ms.save_host("laptop", address="192.168.1.2")
        hosts = KeptPage(ms, "hosts")
        hosts.reload(select="laptop")
        hosts.sync_button.click()
        assert _until(lambda: "ready" in hosts.report.toPlainText())
        assert len(asked) == 1 and "elsewhere" in asked[0] and not lock.exists()
    finally:
        ms.shutdown()
        app.processEvents()


def test_connect_asks_what_ssh_asks_and_keeps_the_host_by_its_name(tmp_path, monkeypatch):
    import ms_env
    from PySide6.QtWidgets import QInputDialog
    from ms_flow.api import Workspace

    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("MOLSUITE_HOME", str(tmp_path / "home"))
    typed = iter([("me@login.hpc:2222", True), ("s3cret", True)])
    monkeypatch.setattr(QInputDialog, "getText", lambda *asked, **named: next(typed))
    monkeypatch.setattr(QMessageBox, "question", lambda *asked: QMessageBox.StandardButton.Yes)
    answers = []

    def connect(name, target, ask):  # what ssh would ask, and how it would end
        answers.extend([target, ask("Are you sure you want to continue connecting (yes/no/[fingerprint])?"),
                        ask("me@login.hpc's password:")])
        return "session"

    monkeypatch.setattr(ms_env, "connect", connect)
    ms = Workspace(app_id="ui")
    try:
        hosts = KeptPage(ms, "hosts")
        assert not hosts.connect_button.isVisibleTo(hosts)  # `local`
        hosts.new_button.click()
        hosts.name.setText("cluster")
        hosts.connect_button.click()
        assert _until(lambda: "cluster" in ms.settings_manager.settings.hosts)
        assert answers == ["me@login.hpc:2222", "yes", "s3cret"]
        assert ms.settings_manager.settings.hosts["cluster"].address == "cluster"
        assert "8 hours" in hosts.report.toPlainText() and hosts.connect_button.isEnabled()
    finally:
        ms.shutdown()
        app.processEvents()


def test_a_queue_is_filled_from_a_site_script(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog
    from ms_flow.api import Workspace

    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("MOLSUITE_HOME", str(tmp_path / "home"))
    script = tmp_path / "site.sh"
    script.write_text("#!/bin/bash\n#SBATCH -p gpu\n#SBATCH --cpus-per-task=16\n#SBATCH --qos=long\n"
                      "module purge\nmodule load gcc/12\nexport OMP_NUM_THREADS=1\nsrun ./dock\n")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *asked: (str(script), ""))
    ms = Workspace(app_id="ui")
    try:
        ms.save_host("hpc", address="login")
        page = KeptPage(ms, "executors")
        assert not page.site_button.isVisibleTo(page)  # `local`: a pool, no queue
        page.new_button.click()
        page.name.setText("hpc")
        page._editors["kind"].setCurrentIndex(page._editors["kind"].findData("queue"))
        hosts = page._editors["hosts"]
        for row in range(hosts.count()):
            hosts.item(row).setCheckState(Qt.CheckState.Checked if hosts.item(row).data(Qt.ItemDataRole.UserRole) == "hpc"
                                          else Qt.CheckState.Unchecked)
        assert page.site_button.isVisibleTo(page)
        page.site_button.click()
        assert "srun ./dock" in page.said.text()  # left out: it runs the site's program
        page.save_button.click()
        kept = ms.settings_manager.settings.executors["hpc"]
        assert (kept.partition, kept.cpus, kept.modules) == ("gpu", 16, ["purge", "load gcc/12"])
        assert kept.setup == "#SBATCH --qos=long\nexport OMP_NUM_THREADS=1"
    finally:
        ms.shutdown()
        app.processEvents()
