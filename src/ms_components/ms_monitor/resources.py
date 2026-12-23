"""What the machines that run jobs are using: CPU, memory and GPU of each host, over the last minutes.

A host is read where it is: this machine with `psutil` (or `/proc`); a node of a Ray that is on
from the metrics Ray's agent exports there (`Workspace.node_metrics`), so with no ssh; another one
through `ms_env.Host` (the system's `ssh`), with one command that prints `/proc/stat`,
`/proc/meminfo` and `nvidia-smi`. The CPU in use is the change of `/proc/stat` between two reads, so the first
read of a host shows none; a Mac, with no `/proc`, says it from `ps`, `sysctl` and `vm_stat`. Each host is read in its own thread, only while the strip is shown,
every `interval` seconds: a few for this machine, more for one over the network. The login node
of a queue is not read (what it uses says nothing of the nodes its jobs got): its nodes are, from
what the queue says it has taken of them (`Workspace.queue_nodes`), the whole of them in time or
each one now.
"""
from __future__ import annotations

import html
import os
import shutil
import subprocess
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field

from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPainterPath, QPalette, QPen, QPixmap
from PySide6.QtWidgets import (QFrame, QGridLayout, QHBoxLayout, QLabel, QScrollArea, QStackedWidget, QToolButton,
                               QToolTip, QVBoxLayout, QWidget)

from ms_components.icons import svg_pixmap
from ms_components.labels import ElidedLabel
from ms_components.theme import color

# Seconds between two reads, by the kind of executor the host is under.
INTERVALS = {"local": 5, "ray": 15, "queue": 30}
_HISTORY = 120  # reads kept per host: 10 min of this machine, 30 of one over the network

_ICONS = Path(__file__).with_name("icons")
# What a queue's jobs ask of it, shown as an icon, a number and what it is on hover.
_ASKED = (("cpu", "CPUs", "CPUs asked of the queue by its active jobs (CPUs of each node times its nodes)"),
          ("memory", "GB", "Memory asked of the queue by its active jobs (of each node times its nodes)"),
          ("gpu", "GPUs", "GPUs asked of the queue by its active jobs (of each node times its nodes)"))

_GPU_QUERY = "nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits"
# macOS has no /proc: the CPU its processes use now (`ps`, 100 = one core), and memory from
# `sysctl` and `vm_stat` (free + inactive + speculative pages), said the way Linux says it.
_MAC = ("n=$(sysctl -n hw.ncpu); ps -A -o %cpu= | awk -v n=$n '{s += $1} END {printf \"cpunow %.1f\\n\", s / n}'; "
        "echo \"MemTotal: $(($(sysctl -n hw.memsize) / 1024)) kB\"; "
        "vm_stat | awk '/page size of/ {p = $8} /^Pages (free|inactive|speculative):/ {a += $NF} "
        "END {printf \"MemAvailable: %d kB\\n\", a * p / 1024}'")
# What a host is, read once: the name of its CPU, its threads, the name of each card.
_HARDWARE = ("grep -m1 'model name' /proc/cpuinfo 2>/dev/null || echo \"model name: $(sysctl -n machdep.cpu.brand_string)\"; "
             "echo \"threads: $(nproc 2>/dev/null || sysctl -n hw.ncpu)\"; "
             "nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | sed 's/^/gpu: /'; true")
_SCRIPT = (f"if [ -r /proc/stat ]; then head -1 /proc/stat; grep -E '^(MemTotal|MemAvailable):' /proc/meminfo; "
           f"else {_MAC}; fi; {_GPU_QUERY} 2>/dev/null || true")


@dataclass(slots=True)
class Sample:
    cpu: float | None = None  # percent of all CPUs; None on the first read
    mem: float = 0.0  # percent
    mem_used_gb: float = 0.0
    mem_total_gb: float = 0.0
    gpus: list[tuple[float, float, float]] = field(default_factory=list)  # (util %, MiB used, MiB total)
    error: str = ""
    via: str = ""  # "Ray" when its metrics said it
    nodes: list[dict] = field(default_factory=list)  # a queue's: see `ms_flow.remote.read_nodes`
    hardware: dict = field(default_factory=dict)  # `cpu` (its name), `threads`, `gpus` (a name per card)
    # The part that is this app's (it, and every process it started: its workers, their programs).
    # Only this machine says it; None where it is not known.
    own_cpu: float | None = None  # percent of all CPUs
    own_gb: float | None = None
    own_gpus: list[tuple[float, float]] | None = None  # (util %, MiB used) of each card


def parse_hardware(text: str) -> dict:
    """What `_HARDWARE` printed."""
    said: dict = {"gpus": []}
    for line in text.splitlines():
        key, _, value = (part.strip() for part in line.partition(":"))
        if key == "model name" and value:
            said["cpu"] = value
        elif key == "threads" and value.isdigit():
            said["threads"] = int(value)
        elif key == "gpu" and value:
            said["gpus"].append(value)
    return said


def hardware_lines(sample: Sample) -> list[str]:
    """What a machine has, for the hover of its card: CPU, memory, each kind of card."""
    hardware, lines = sample.hardware, []
    cpu = " · ".join(filter(None, (hardware.get("cpu", ""), f"{hardware['threads']} threads" if hardware.get("threads") else "")))
    if cpu:
        lines.append(f"<b>CPU</b> {html.escape(cpu)}")
    if sample.mem_total_gb:
        lines.append(f"<b>Memory</b> {sample.mem_total_gb:.0f} GB")
    names = hardware.get("gpus") or []
    cards = Counter()
    for index in range(max(len(names), len(sample.gpus))):
        total = sample.gpus[index][2] if index < len(sample.gpus) else 0.0
        cards[(names[index] if index < len(names) else "GPU") + (f" · {total / 1024:.0f} GB" if total else "")] += 1
    lines += [f"<b>GPU</b> {f'{n}× ' if n > 1 else ''}{html.escape(card)}" for card, n in cards.items()]
    return lines


def from_nodes(nodes: list[dict]) -> Sample:
    """A queue's nodes as one machine: the share of their CPUs, memory and cards its jobs have
    taken (not what they use of it)."""
    cpus, mem = sum(n["cpus"] for n in nodes), sum(n["mem_gb"] for n in nodes)
    gpus = sum(n["gpus"] for n in nodes)
    sample = Sample(cpu=100.0 * sum(n["cpus_used"] for n in nodes) / cpus if cpus else None, nodes=nodes,
                    mem_used_gb=sum(n["mem_used_gb"] for n in nodes), mem_total_gb=mem, via="the queue")
    sample.mem = 100.0 * sample.mem_used_gb / mem if mem else 0.0
    if gpus:
        sample.gpus = [(100.0 * sum(n["gpus_used"] for n in nodes) / gpus, 0.0, 0.0)] * gpus
    return sample


def parse_metrics(text: str) -> Sample:
    """A sample from the Prometheus text Ray's agent exports on a node: the whole machine."""
    got, gpus = {}, {}
    for line in text.splitlines():
        if not line.startswith("ray_node_") or "} " not in line:
            continue
        name, _, rest = line.partition("{")
        labels, _, value = rest.rpartition("} ")
        if name in ("ray_node_gpus_utilization", "ray_node_gram_used", "ray_node_gram_available"):
            index = labels.split('GpuIndex="', 1)[-1].split('"', 1)[0]
            gpus.setdefault(index, {})[name] = float(value)
            if 'GpuDeviceName="' in labels:
                gpus[index]["name"] = labels.split('GpuDeviceName="', 1)[1].split('"', 1)[0]
        else:
            got.setdefault(name, float(value))
    sample = Sample(cpu=got.get("ray_node_cpu_utilization"), via="Ray")
    if got.get("ray_node_cpu_count"):
        sample.hardware["threads"] = int(got["ray_node_cpu_count"])
    if any("name" in gpu for gpu in gpus.values()):
        sample.hardware["gpus"] = [gpu.get("name", "GPU") for _index, gpu in sorted(gpus.items())]
    total = got.get("ray_node_mem_total", 0.0)
    if total:
        sample.mem_total_gb, sample.mem_used_gb = total / 1024**3, got.get("ray_node_mem_used", 0.0) / 1024**3
        sample.mem = 100.0 * sample.mem_used_gb / sample.mem_total_gb
    for _index, gpu in sorted(gpus.items()):
        used = gpu.get("ray_node_gram_used", 0.0)  # MiB
        sample.gpus.append((gpu.get("ray_node_gpus_utilization", 0.0), used, used + gpu.get("ray_node_gram_available", 0.0)))
    return sample


def parse(text: str, previous: tuple[int, int] | None) -> tuple[Sample, tuple[int, int] | None]:
    """What `_SCRIPT` printed, and the CPU counters it read (busy, total) for the next read."""
    sample, ticks, mem = Sample(), None, {}
    for line in text.splitlines():
        if line.startswith("cpunow "):  # a Mac says its share now, no counters
            sample.cpu = min(100.0, float(line.split()[1]))
        elif line.startswith("cpu "):
            values = [int(v) for v in line.split()[1:]]
            idle = values[3] + (values[4] if len(values) > 4 else 0)  # idle + iowait
            ticks = (sum(values) - idle, sum(values))
        elif line.startswith(("MemTotal:", "MemAvailable:")):
            key, value = line.split(":")
            mem[key] = int(value.split()[0]) / 1024**2  # kB → GB
        elif line.count(",") == 2:
            try:
                sample.gpus.append(tuple(float(v) for v in line.split(",")))
            except ValueError:
                pass
    if ticks and previous and ticks[1] > previous[1]:
        sample.cpu = 100.0 * (ticks[0] - previous[0]) / (ticks[1] - previous[1])
    total = mem.get("MemTotal", 0.0)
    if total:
        sample.mem_total_gb, sample.mem_used_gb = total, total - mem.get("MemAvailable", total)
        sample.mem = 100.0 * sample.mem_used_gb / total
    return sample, ticks


def _local_gpus() -> list[tuple[float, float, float]]:
    if not shutil.which("nvidia-smi"):
        return []
    try:
        out = subprocess.run(_GPU_QUERY.split(), capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return parse(out, None)[0].gpus


def parse_pmon(text: str, pids: set[int], cards: int) -> list[tuple[float, float]]:
    """`(util %, MiB used)` of each card by the processes `pids`, from `nvidia-smi pmon -s um`. Its
    columns change between drivers, so they are found by name in its header."""
    own, columns = [[0.0, 0.0] for _ in range(cards)], []
    for line in text.splitlines():
        cells = line.split()
        if line.startswith("#"):
            columns = columns or cells[1:]  # the second header line gives the units
            continue
        row = dict(zip(columns, cells))
        if not row.get("pid", "").isdigit() or int(row["pid"]) not in pids or int(row["gpu"]) >= cards:
            continue
        for i, name in enumerate(("sm", "fb")):
            if row.get(name, "-").isdigit():  # "-": the driver does not say
                own[int(row["gpu"])][i] += float(row[name])
    return [(util, used) for util, used in own]


def _own_gpus(pids: set[int], gpus: list[tuple[float, float, float]]) -> list[tuple[float, float]] | None:
    if not gpus:
        return None
    try:
        out = subprocess.run(["nvidia-smi", "pmon", "-c", "1", "-s", "um"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode:  # not every card or driver has it
        return None
    # the two reads are not of the same instant: never more than the card itself
    return [(min(util, card[0]), min(used, card[1])) for (util, used), card in
            zip(parse_pmon(out.stdout, pids, len(gpus)), gpus)]


class _Reader:
    """Reads one host; keeps what the next read needs."""

    def __init__(self, address: str, metrics=None, nodes=None):
        # `metrics()` gives the URL of the host's Ray metrics, or None while no Ray has it;
        # `nodes()`, those of the queue the host is the login node of
        self.address, self._ticks, self._psutil, self._metrics, self._url = address, None, None, metrics, None
        self._nodes, self._hardware = nodes, None
        self._own_before: tuple[float, float] | None = None  # (when, CPU seconds of the app) at the last read
        if not address:
            try:
                import psutil

                psutil.cpu_percent(None)  # the first call only starts the count
                self._psutil = psutil
            except ImportError:
                pass

    def read(self) -> Sample:
        sample = self._read()
        if not sample.error and self._nodes is None:  # a queue's nodes say theirs
            if self._hardware is None and sample.via != "Ray":  # Ray's metrics say it, with no ssh
                self._hardware = self._read_hardware()
            sample.hardware = {**(self._hardware or {}), **sample.hardware}
        return sample

    def _read_own(self, sample: Sample) -> None:
        """This app's part of what `sample` says of this machine."""
        try:
            pids, seconds, sample.own_gb = _own(self._psutil)
        except self._psutil.Error:
            return
        now, before = time.monotonic(), self._own_before
        self._own_before = (now, seconds)
        if before is not None and now > before[0]:
            used = 100.0 * (seconds - before[1]) / ((now - before[0]) * (os.cpu_count() or 1))
            sample.own_cpu = min(max(0.0, used), sample.cpu or 0.0)  # not the same instant as the machine's read
        sample.own_gpus = _own_gpus(pids, sample.gpus)

    def _read_hardware(self) -> dict:
        """Read once: a machine does not change its CPU. Nothing, if it cannot be read."""
        try:
            if not self.address:
                return parse_hardware(subprocess.run(["sh", "-c", _HARDWARE], capture_output=True, text=True, timeout=10).stdout)
            from ms_env import Host

            return parse_hardware(Host(self.address).run(_HARDWARE, timeout=30).decode(errors="replace"))
        except Exception:  # noqa: BLE001 - the hover only says less
            return {}

    def _read(self) -> Sample:
        try:
            if self._nodes is not None:
                nodes = self._nodes()
                return from_nodes(nodes) if nodes else Sample(error="the queue lists no nodes")
            if self._psutil is not None:
                memory = self._psutil.virtual_memory()
                sample = Sample(self._psutil.cpu_percent(None), memory.percent, (memory.total - memory.available) / 1024**3,
                                memory.total / 1024**3, _local_gpus())
                self._read_own(sample)
                return sample
            if self._metrics is not None:
                self._url = self._url or self._metrics()
                if self._url:
                    from ms_flow.engine import read_metrics

                    try:
                        return parse_metrics(read_metrics(self._url))
                    except OSError:
                        self._url = None  # the node left, or its Ray ended: asked again, ssh meanwhile
            from ms_env import Host

            text = Host(self.address or None).run(_SCRIPT, timeout=30).decode(errors="replace")
            sample, self._ticks = parse(text, self._ticks)
            return sample
        except Exception as error:  # noqa: BLE001 - shown on the row of the host
            said = str(error).split("` on ", 1)[-1].strip()  # not the command: where, and what went wrong
            return Sample(error=said.splitlines()[-1] if said else type(error).__name__)


def _own(psutil) -> tuple[set[int], float, float]:
    """This process and every process it started: their pids, their CPU seconds, their memory in GB.

    The CPU seconds of a child that ended are in its parent's `children_*` (Linux; a Mac says 0).
    ponytail: resident sizes added, so a library mapped in every worker counts once per worker
    (tens of MB each); PSS (`memory_full_info`) if that matters, it reads every mapping.
    """
    me = psutil.Process()
    pids, seconds, total = set(), 0.0, 0
    for process in [me, *me.children(recursive=True)]:
        try:
            with process.oneshot():
                times, rss = process.cpu_times(), process.memory_info().rss
        except psutil.Error:  # it ended meanwhile
            continue
        pids.add(process.pid)
        total += rss
        seconds += times.user + times.system + times.children_user + times.children_system
    return pids, seconds, total / 1024**3


class UsageChart(QWidget):
    """A load and a memory of one host over time, on one 0-100 % scale: the load (CPU, GPU) as bars,
    the memory (RAM, VRAM) as a line. Gray is the whole machine, the highlight color the part of it
    that is this app's; a host that does not say that part is all gray. Hovering the chart says the
    values under the pointer; over its label row, the tooltip is the one of the card. Without `load` or without `memory`, only the other one."""

    _TOP = 18  # the label row
    _BAR = 5  # px, the least a bar and its gap take: a narrow chart joins several reads in one

    def __init__(self, load: str = "", memory: str = "", parent=None):
        super().__init__(parent)
        self.load, self.memory, self.interval = load, memory, 5
        # each read: the load and the memory, as (whole machine %, this app %), either None if not known
        self.reads: deque = deque(maxlen=_HISTORY)
        self.load_note, self.memory_note = ("", "—"), ("", "—")  # (this app, whole machine), as said over the chart
        self._count = 0
        self._saying = False  # the tooltip on screen is this chart's
        self.setMinimumSize(80, 70)
        self.setMouseTracking(True)

    def push(self, load: tuple = (None, None), memory: tuple = (None, None), capacity: float = 0.0) -> None:
        """`load` as (whole machine, this app) in percent; `memory` the same in GB, of `capacity` GB."""
        share = lambda gb: None if gb is None or not capacity else 100.0 * gb / capacity  # noqa: E731
        self.reads.append((tuple(load), (share(memory[0]), share(memory[1]))))
        self._count += 1
        if load[0] is not None:
            self.load_note = ("" if load[1] is None else f"{load[1]:.0f}", f"{load[0]:.0f}%")
        if memory[0] is not None:
            self.memory_note = ("" if memory[1] is None else f"{memory[1]:.1f}", f"{memory[0]:.{0 if memory[0] >= 10 else 1}f} GB")
        self.update()

    def _bars(self, size: int) -> list[tuple[int, float, float | None]]:
        """The load in groups of `size` reads: (first read, mean of the machine, mean of the app). The
        groups are counted from the first read ever, so a bar keeps its reads as it moves left."""
        groups: dict[int, list] = {}
        first = self._count - len(self.reads)
        for index, (load, _memory) in enumerate(self.reads):
            if load[0] is not None:
                groups.setdefault((first + index) // size, []).append(load)
        mean = lambda values: sum(values) / len(values) if values else None  # noqa: E731
        return [(group * size - first, mean([v[0] for v in loads]), mean([v[1] for v in loads if v[1] is not None]))
                for group, loads in groups.items()]

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        pal, w, h, top = self.palette(), self.width(), self.height(), self._TOP
        accent, ink = pal.color(QPalette.ColorRole.Highlight), pal.color(QPalette.ColorRole.Text)
        panel = pal.color(QPalette.ColorRole.AlternateBase)
        neutral = lambda alpha: QColor(ink.red(), ink.green(), ink.blue(), round(255 * alpha))  # noqa: E731
        self._labels(p, w, top - 4)
        chart = QRectF(0, top, w, h - top)
        clip = QPainterPath()
        clip.addRoundedRect(chart, 4, 4)
        p.fillPath(clip, panel)
        p.setClipPath(clip)
        p.setPen(QPen(pal.color(QPalette.ColorRole.Mid), 1, Qt.DashLine))
        p.drawLine(QPointF(4, chart.center().y()), QPointF(w - 4, chart.center().y()))  # the 50 %
        slot, start = w / _HISTORY, _HISTORY - len(self.reads)
        height = lambda percent: (chart.height() - 3) * min(100.0, max(0.0, percent)) / 100.0  # noqa: E731
        if self.load:
            size = max(1, -(-self._BAR // slot)) if slot else 1
            for first, whole, own in self._bars(int(size)):
                x, wide = slot * (start + first), slot * size - 1
                p.fillRect(QRectF(x, h - height(whole), wide, height(whole)), neutral(0.22))
                if own:
                    fill = QColor(accent)
                    fill.setAlphaF(0.55 if self.memory else 0.85)  # under a line, the line is the stronger
                    p.fillRect(QRectF(x, h - height(own), wide, height(own)), fill)
        if self.memory:
            for part, hue in ((0, neutral(0.62)), (1, accent)):
                points = QPainterPath()
                for index, (_load, memory) in enumerate(self.reads):
                    if memory[part] is not None:
                        at = QPointF(slot * (start + index + 0.5), h - 1 - height(memory[part]))
                        points.lineTo(at) if points.elementCount() else points.moveTo(at)
                if self.load:  # the panel's color around it, to be told from the bars it crosses
                    p.strokePath(points, QPen(panel, 4.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                p.strokePath(points, QPen(hue, 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))

    def _labels(self, p: QPainter, w: int, high: int) -> None:
        """Over the chart: each measure with the mark it is drawn with, this app's value and the whole's."""
        pal = self.palette()
        ink, faint = pal.color(QPalette.ColorRole.Text), pal.color(QPalette.ColorRole.PlaceholderText)
        plain, bold = p.font(), p.font()
        for font in (plain, bold):
            font.setPixelSize(11)
        bold.setBold(True)

        def said(name, note, tight):
            own, whole = note
            if tight:
                whole = whole.removesuffix(" GB")
            return [(name + " ", plain, faint)] + ([(own, bold, pal.color(QPalette.ColorRole.Highlight)),
                                                    ("/" if tight else " / ", plain, faint), (whole, plain, ink)]
                                                   if own else [(whole, bold, ink)])

        def width(texts):
            return 13 + sum(QFontMetricsF(font).horizontalAdvance(text) for text, font, _hue in texts)

        def draw(x, texts, bars):
            p.setPen(Qt.NoPen)
            p.setBrush(faint)
            if bars:
                for i, tall in enumerate((5, 9, 7)):
                    p.drawRect(QRectF(x + 3 * i, high - 2 - tall, 2, tall))
            else:
                p.setPen(QPen(faint, 1.6))
                p.drawPolyline([QPointF(x, high - 4), QPointF(x + 3, high - 8), QPointF(x + 6, high - 6), QPointF(x + 9, high - 10)])
            x += 13
            for text, font, hue in texts:
                p.setFont(font)
                p.setPen(hue)
                p.drawText(QRectF(x, 0, w, high), Qt.AlignLeft | Qt.AlignVCenter, text)
                x += QFontMetricsF(font).horizontalAdvance(text)

        for tight in (False, True):  # a narrow chart leaves out the unit
            load = said(self.load, self.load_note, tight) if self.load else []
            memory = said(self.memory, self.memory_note, tight) if self.memory else []
            if sum(width(texts) + 6 for texts in (load, memory) if texts) <= w:
                break
        if load:
            draw(0, load, True)
        if memory:
            draw(w - width(memory) if load else 0, memory, False)

    def _values(self, x: float) -> str:
        """What the chart says at `x`: the read drawn there, "" where there is none yet."""
        index = int(x / max(1.0, self.width()) * _HISTORY) - (_HISTORY - len(self.reads))
        if not 0 <= index < len(self.reads):
            return ""
        lines = [f"{name}: {whole:.0f}%" + ("" if own is None else f" · this app {own:.0f}%")
                 for name, (whole, own) in zip((self.load, self.memory), self.reads[index]) if name and whole is not None]
        ago = (len(self.reads) - 1 - index) * self.interval
        return "\n".join([*lines, f"{ago}s ago" if ago else "now"])

    def mouseMoveEvent(self, event):
        inside = event.position().y() >= self._TOP
        if inside:
            QToolTip.showText(event.globalPosition().toPoint(), self._values(event.position().x()), self)
        elif self._saying:
            QToolTip.hideText()
        self._saying = inside

    def event(self, event):
        # The pointer at rest: Qt asks for a tooltip. Unanswered, the card's (its hardware) would
        # replace the values; over the labels that is the one wanted.
        if event.type() == QEvent.Type.ToolTip and event.pos().y() >= self._TOP:
            QToolTip.showText(event.globalPos(), self._values(event.pos().x()), self)
            return True
        return super().event(event)


class _Relay(QObject):
    sampled = Signal(str, object)  # host name, Sample


_LEGEND = ("<b>Charts</b> bars: CPU and GPU use; line: memory (RAM, VRAM).<br>Gray: the whole machine. In color: this "
           "app, with its workers and the programs they run (only on this computer).")


class _HostCard(QFrame):
    """One host: a header (name, kind, what it is, the jobs on it) over CPU, memory and GPU in
    time. Checked, it filters the jobs."""

    clicked = Signal(str)

    def __init__(self, name: str, address: str, kind: str, executors: list[str], interval: int | None, parent=None,
                 *, charts: str = "combined"):
        super().__init__(parent)
        # this machine's pool has no executor row of its own: its jobs say `local`
        self.name, self.address, self.executors = name, address, executors or ([name] if kind == "local" else [])
        self.setObjectName("hostCard")
        self.setProperty("checked", False)
        self.setMinimumWidth(460 if charts == "separate" else 380)  # four labels need more than two
        self.setCursor(Qt.PointingHandCursor)
        self._where = (f"{address or 'this computer'} · in {', '.join(self.executors) or 'no executor'}"
                       + (f" · read every {interval}s" if interval else ""))
        self._tip(None)
        box = QVBoxLayout(self)
        box.setContentsMargins(12, 8, 12, 10)
        box.setSpacing(6)
        head = QHBoxLayout()
        head.setSpacing(7)
        dot = QLabel("●", self)
        dot.setStyleSheet(f"color:{color('green').name()}; font-size:10px;")
        title = QLabel(name, self)
        title.setStyleSheet("font-weight:650; font-size:13px;")
        chip = QLabel(kind, self)
        chip.setStyleSheet("color:palette(placeholder-text); border:1px solid palette(mid); border-radius:8px; padding:0 7px; font-size:11px;")
        self.about = ElidedLabel("", self)  # a long address gives way to the jobs and the button
        self.about.setStyleSheet("color:palette(placeholder-text); font-size:11px;")
        self.jobs = QLabel(self)
        self.jobs.setStyleSheet("color:palette(placeholder-text); font-size:11.5px;")
        for widget in (dot, title, chip):
            head.addWidget(widget)
        head.addWidget(self.about, 1)
        head.addWidget(self.jobs)
        box.addLayout(head)
        self.queue = kind == "queue"
        self.pages = QStackedWidget(self)
        page = QWidget(self.pages)
        row = QHBoxLayout(page)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        self.pages.addWidget(page)
        if self.queue:
            # A queue is shared: by default, what its jobs asked of it; behind "Nodes", each node and
            # what every job has taken of it (Overall / per CPU, as system monitors do).
            self.asked = {}
            for icon, unit, tip in _ASKED:
                self.asked[icon] = cell = _Asked(icon, unit, tip, page)
                row.addWidget(cell, 1)
            listed = QScrollArea(self.pages)
            listed.setWidgetResizable(True)
            listed.setFrameShape(QFrame.NoFrame)
            listed.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)  # the rows elide nothing; a narrow card cuts the load
            listed.setStyleSheet("QScrollArea { background: transparent; } QScrollArea > QWidget > QWidget { background: transparent; }")
            self.node_rows = QWidget(listed)
            self.node_grid = QGridLayout(self.node_rows)
            self.node_grid.setContentsMargins(0, 0, 4, 0)
            self.node_grid.setHorizontalSpacing(14)
            self.node_grid.setVerticalSpacing(1)
            listed.setWidget(self.node_rows)
            self.pages.addWidget(listed)
            self.toggle = QToolButton(self)
            self.toggle.setText("Nodes")
            self.toggle.setCheckable(True)
            self.toggle.setToolTip("Each node of the queue, or what its jobs asked of it (the default)")
            self.toggle.setCursor(Qt.ArrowCursor)
            self.toggle.setStyleSheet("QToolButton { font-size:11px; padding:0 6px; }")
            self.toggle.toggled.connect(lambda on: self.pages.setCurrentIndex(int(on)))
            head.addWidget(self.toggle)
        else:
            if charts != "separate":
                self.charts = [UsageChart("CPU", "RAM", page), UsageChart("GPU", "VRAM", page)]
            else:
                self.charts = [UsageChart("CPU", "", page), UsageChart("", "RAM", page),
                               UsageChart("GPU", "", page), UsageChart("", "VRAM", page)]
            for chart in self.charts:
                chart.interval = interval or 0
                row.addWidget(chart, 1)
            self.gpu_charts = self.charts[len(self.charts) // 2:]
            for chart in self.gpu_charts:
                chart.setVisible(False)  # until a read finds one
        self.pages.setVisible(interval is not None)
        box.addWidget(self.pages, 1)
        self.said = QLabel("not read: the login node of a queue" if interval is None else "", self)
        self.said.setStyleSheet("color:palette(placeholder-text); font-size:11px;")
        self.said.setVisible(interval is None)
        box.addWidget(self.said)
        self._describe(None)

    def _describe(self, sample: Sample | None) -> None:
        said = [self.address] if self.address else ["this computer", f"{os.cpu_count()} threads"]
        if sample is not None and sample.nodes:
            up = sum(not _down(node["state"]) for node in sample.nodes)
            said.append(f"{len(sample.nodes)} node{'s' * (len(sample.nodes) != 1)}" + (f", {up} up" if up != len(sample.nodes) else ""))
            self.about.setText(" · ".join(said))  # its CPUs and memory: on its charts
            return
        if sample is not None and sample.mem_total_gb:
            said.append(f"{sample.mem_total_gb:.0f} GB")
        if sample is not None and sample.via:
            said.append(f"via {sample.via}")
        self.about.setText(" · ".join(said))

    def _tip(self, sample: Sample | None) -> None:
        """The hover of the card: where it is, what it has (a queue: its nodes), how to read its charts."""
        lines = [html.escape(self._where)]
        if sample is not None:
            lines += [queue_summary(sample.nodes)] if self.queue else [*hardware_lines(sample), _LEGEND]
        self.setToolTip("<br>".join(lines + ["<i>Click: only its jobs</i>"]))

    def set_jobs(self, active: int, cpus: int, asked: dict | None = None) -> None:
        self.jobs.setText(f"{active} active job{'s' * (active != 1)}" + (f" · {cpus:,} CPUs in use" if cpus else ""))
        if self.queue:
            for icon, cell in self.asked.items():
                cell.set((asked or {}).get(icon, 0))

    def set_checked(self, checked: bool) -> None:
        self.setProperty("checked", checked)
        self.style().unpolish(self)
        self.style().polish(self)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.name)
        super().mouseReleaseEvent(event)

    def apply(self, sample: Sample) -> None:
        self.said.setVisible(bool(sample.error))
        if sample.error:
            self.said.setText(sample.error)
            return
        self._describe(sample)
        self._tip(sample)
        if self.queue:
            self._list(sample.nodes)
            return
        for chart in self.charts[:len(self.charts) // 2]:
            chart.push((sample.cpu, sample.own_cpu), (sample.mem_used_gb, sample.own_gb), sample.mem_total_gb)
        if not sample.gpus:
            return
        # ponytail: the cards as one; one chart per card when a host has several that differ
        n, own = len(sample.gpus), sample.own_gpus
        for chart in self.gpu_charts:
            if chart.load:
                chart.load = f"GPU {n}×" if n > 1 else "GPU"
            chart.push((sum(g[0] for g in sample.gpus) / n, None if own is None else sum(g[0] for g in own) / n),
                       (sum(g[1] for g in sample.gpus) / 1024, None if own is None else sum(g[1] for g in own) / 1024),
                       sum(g[2] for g in sample.gpus) / 1024)
            chart.setVisible(True)

    def _list(self, nodes: list[dict]) -> None:
        """One row for each node: its state, then what the queue's jobs have taken of it."""
        while self.node_grid.count():
            self.node_grid.takeAt(0).widget().deleteLater()
        faint = "color:palette(placeholder-text); font-size:11px;"
        for row, node in enumerate(nodes):
            hue = "red" if _down(node["state"]) else "green" if node["state"] in ("idle", "up") else "blue"
            cells = [("●", f"color:{color(hue).name()}; font-size:9px;"), (node["name"], "font-size:11.5px; font-weight:600;"),
                     (node["state"], faint), (f"{node['cpus_used']}/{node['cpus']} CPUs", "font-size:11px;"),
                     (f"{node['mem_used_gb']:.0f}/{node['mem_gb']:.0f} GB", "font-size:11px;"),
                     (_gpus(node), "font-size:11px;"),
                     ("" if node["load"] is None else f"load {node['load']:.2f}", faint)]
            for column, (text, style) in enumerate(cells):
                label = QLabel(text, self.node_rows)
                label.setStyleSheet(style)
                self.node_grid.addWidget(label, row, column)
        self.node_grid.setColumnStretch(7, 1)
        self.node_grid.setRowStretch(len(nodes), 1)


class _Asked(QWidget):
    """An icon and how much of one resource a queue's jobs asked; what it is, on hover."""

    def __init__(self, icon: str, unit: str, tip: str, parent=None):
        super().__init__(parent)
        self.unit = unit
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        self.icon = QLabel(self)
        self.icon.setPixmap(_icon(icon, self.palette().color(QPalette.PlaceholderText).name(), 18,
                                  self.devicePixelRatioF()))
        self.value = QLabel(self)
        self.value.setStyleSheet("font-size:15px; font-weight:650;")
        row.addWidget(self.icon)
        row.addWidget(self.value)
        row.addStretch(1)
        self.setToolTip(tip)
        self.set(0)

    def set(self, amount: float) -> None:
        self.value.setText(f"{amount:,.0f} {self.unit}" if amount else f"– {self.unit}")


def _icon(name: str, color_hex: str, size: int, dpr: float) -> QPixmap:
    return svg_pixmap(str(_ICONS / f"{name}.svg"), color_hex, size, size, dpr)


def queue_asked(jobs) -> dict:
    """What `jobs` (snapshots of one queue) ask of it, added up: `cpu`, `memory` (GB), `gpu`."""
    total = {"cpu": 0, "memory": 0, "gpu": 0}
    for job in jobs:
        asked = getattr(job, "asked", None) or {}
        nodes = int(asked.get("nodes") or 1)
        for key, said in (("cpu", "cpus"), ("memory", "memory_gb"), ("gpu", "gpus")):
            try:
                total[key] += nodes * float(asked.get(said) or 0)
            except (TypeError, ValueError):  # a site's own form ("a100:2"): not added
                pass
    return total


# ponytail: a queue of more nodes than this lists the first ones; a scrolling popup if that hurts.
_LISTED_NODES = 40


def queue_summary(nodes: list[dict]) -> str:
    """The whole of a queue, for the hover of its card: its nodes, what everyone has taken of their
    CPUs, memory and cards, then each node."""
    if not nodes:
        return "The queue lists no nodes"
    up = sum(not _down(node["state"]) for node in nodes)
    taken = lambda key: sum(node[key] for node in nodes)  # noqa: E731
    lines = [f"<b>{len(nodes)} node{'s' * (len(nodes) != 1)}</b>, {up} up · taken by every job of the queue:",
             f"CPUs {taken('cpus_used'):,}/{taken('cpus'):,} · memory {taken('mem_used_gb'):,.0f}/{taken('mem_gb'):,.0f} GB"
             + (f" · GPUs {taken('gpus_used')}/{taken('gpus')}" if taken("gpus") else "")]
    rows = "".join(
        f"<tr><td>{node['name']}</td><td>{node['state']}</td><td>{node['cpus_used']}/{node['cpus']} CPUs</td>"
        f"<td>{node['mem_used_gb']:.0f}/{node['mem_gb']:.0f} GB</td>"
        f"<td>{_gpus(node)}</td></tr>"
        for node in nodes[:_LISTED_NODES])
    more = f"<br>+{len(nodes) - _LISTED_NODES} more" if len(nodes) > _LISTED_NODES else ""
    return "<br>".join(lines) + f"<table cellspacing='6'>{rows}</table>{more}"


def _gpus(node: dict) -> str:
    return f"{node['gpus_used']}/{node['gpus']} GPUs" if node["gpus"] else ""


def _down(state: str) -> bool:
    """Slurm's `down`, `drained`, `fail`, `not_responding` (with their `*`); Grid Engine's `down`."""
    return any(word in state for word in ("down", "drain", "fail", "not_responding", "unknown"))


class HostsStrip(QScrollArea):
    """The hosts of the executors that are on, side by side, read while shown. Clicking one keeps
    only the jobs of its executors (`filter_changed` gives their names, or None for all).

    `hosts()` gives `(name, address, kind, executors, interval_s or None)` for each host; by
    default they come from `workspace` (see `workspace_hosts`). `charts`: see `MonitorConfig`.
    """

    filter_changed = Signal(object)

    def __init__(self, workspace=None, *, hosts=None, parent=None, charts: str = "combined"):
        super().__init__(parent)
        self._charts = charts
        self.hosts, self._workspace = hosts or (lambda: workspace_hosts(workspace)), workspace
        self._cards: dict[str, _HostCard] = {}
        self._chosen: str | None = None
        self._stop = threading.Event()
        self._relay = _Relay(self)
        self._relay.sampled.connect(self._on_sample)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setFixedHeight(132)
        self.setStyleSheet("QScrollArea { background: transparent; } QScrollArea > QWidget > QWidget { background: transparent; }"
                           "QFrame#hostCard { background:palette(base); border:1px solid palette(mid); border-radius:8px; }"
                           "QFrame#hostCard[checked=\"true\"] { border:2px solid palette(highlight); }")
        self._jobs: list = []

    def showEvent(self, event):
        super().showEvent(event)
        self.start()

    def hideEvent(self, event):
        self.stop()
        super().hideEvent(event)

    def set_charts(self, charts: str) -> None:
        """Another layout of the charts (see `MonitorConfig.charts`), now if the strip is shown."""
        if charts == self._charts:
            return
        self._charts = charts
        if self.isVisible():
            self.start()

    def start(self) -> None:
        self.stop()
        self._stop = stop = threading.Event()
        body = QWidget()
        row = QHBoxLayout(body)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        self._cards.clear()
        try:
            listed = list(self.hosts())
        except Exception as error:  # noqa: BLE001
            listed, failed = [], str(error)
        else:
            failed = ""
        for name, address, kind, executors, interval in listed:
            self._cards[name] = card = _HostCard(name, address, kind, executors, interval, body, charts=self._charts)
            card.set_checked(name == self._chosen)
            card.clicked.connect(self._choose)
            row.addWidget(card, 145 if kind == "local" else 100)
            if interval is not None:
                threading.Thread(target=self._read, args=(name, address, interval, stop, self._metrics(name, kind, executors),
                                                          self._nodes(kind, executors)),
                                 name=f"resources-{name}", daemon=True).start()
        if not listed:
            empty = QLabel(failed or "No executor is on.", body)
            empty.setStyleSheet("color:palette(placeholder-text);")
            row.addWidget(empty)
            row.addStretch(1)
        self.setWidget(body)
        self.set_jobs(self._jobs)
        if self._chosen is not None and self._chosen not in self._cards:
            self._choose(self._chosen)  # it is gone: the filter goes with it

    @property
    def chosen(self) -> str | None:
        """The host whose jobs are the only ones shown, if one is."""
        return self._chosen

    def clear_choice(self) -> None:
        """No host checked, without saying so: the filter was dropped elsewhere."""
        self._chosen = None
        for card in self._cards.values():
            card.set_checked(False)

    def set_jobs(self, jobs) -> None:
        """The jobs as polled: each card says how many of its executors' are active and their CPUs."""
        self._jobs = jobs
        for card in self._cards.values():
            mine = [job for job in jobs if not job.is_terminal and job.executor in card.executors]
            card.set_jobs(len(mine), sum(job.cpu_used or 0 for job in mine), queue_asked(mine))

    def stop(self) -> None:
        self._stop.set()  # daemons: each ends at its next wake-up, an ssh call in flight included

    def _choose(self, name: str) -> None:
        self._chosen = None if name == self._chosen else name
        for key, card in self._cards.items():
            card.set_checked(key == self._chosen)
        card = self._cards.get(self._chosen)
        self.filter_changed.emit(None if card is None else set(card.executors))

    def _metrics(self, name: str, kind: str, executors: list[str]):
        """What gives the URL of the Ray metrics of host `name`, for one under a Ray."""
        ask = getattr(self._workspace, "node_metrics", None)
        if kind != "ray" or ask is None:
            return None
        return lambda: next((url for executor in executors if (url := ask(executor).get(name))), None)

    def _nodes(self, kind: str, executors: list[str]):
        """What gives the nodes of the queue a login host is of."""
        ask = getattr(self._workspace, "queue_nodes", None)
        if kind != "queue" or ask is None or not executors:
            return None
        return lambda: ask(executors[0])

    def _read(self, name: str, address: str, interval: int, stop: threading.Event, metrics=None, nodes=None) -> None:
        reader = _Reader(address, metrics, nodes)
        while not stop.is_set():
            began = time.monotonic()
            sample = reader.read()
            if stop.is_set():
                return
            self._relay.sampled.emit(name, sample)
            stop.wait(max(0.5, interval - (time.monotonic() - began)))

    def _on_sample(self, name: str, sample: Sample) -> None:
        card = self._cards.get(name)
        if card is not None:
            card.apply(sample)


def workspace_hosts(workspace) -> list[tuple[str, str, str, list[str], int | None]]:
    """`(host, address, kind, executors, interval)` for every host of an executor that is on, with
    every such executor it is in; this machine always. A queue's login node is read for its nodes."""
    if workspace is None:
        return [("local", "", "local", [], INTERVALS["local"])]
    kept = workspace.settings_manager.settings.hosts
    rows: dict[str, list] = {}
    for executor in workspace.executors():
        if executor["state"] != "on":
            continue
        for name in executor["hosts"]:
            if name in rows:
                rows[name][3].append(executor["name"])
                continue
            address = getattr(kept.get(name), "address", "") or ""
            kind = "local" if not address else executor["kind"]
            rows[name] = [name, address, kind, [executor["name"]], INTERVALS.get(kind, INTERVALS["ray"])]
    if "local" not in rows:
        rows = {"local": ["local", "", "local", [], INTERVALS["local"]], **rows}
    return [tuple(row) for row in rows.values()]


__all__ = ["HostsStrip", "INTERVALS", "Sample", "UsageChart", "from_nodes", "parse", "parse_metrics", "parse_pmon",
           "queue_asked", "queue_summary", "workspace_hosts"]
