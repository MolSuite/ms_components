from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime


TERMINAL_JOB_STATUSES = {"completed", "completed_with_errors", "failed", "canceled", "interrupted"}
# A cell per chunk up to this many (they still fit at a few pixels). Past it a cell holds a group
# and the strip under the grid shows the selected group: both about the square root of the total,
# so neither level is a crowd over a handful.
_MAX_CHUNK_CELLS = 1000


@dataclass(frozen=True, slots=True)
class ChunkGroups:
    total: int
    per_cell: int
    counts: tuple[tuple[int, int, int, int, int], ...]  # pending, running, done, failed, computed: by chunk byte
    first_running: int | None = None


def _nice(n: int) -> int:
    """The smallest of 1, 2, 5, 10, 20, 50… that is at least `n`."""
    scale = 10 ** (len(str(max(1, n))) - 1)
    return next(step * scale for step in (1, 2, 5, 10) if step * scale >= n)


def group_chunks(states: bytes | None, total: int) -> ChunkGroups | None:
    """Summarize a single engine snapshot in source order, using its dense chunk indices."""
    if states is None or total <= 0 or len(states) > total:
        return None
    per_cell = 1 if total <= _MAX_CHUNK_CELLS else max(
        _nice(math.isqrt(total - 1) + 1), _nice(-(-total // _MAX_CHUNK_CELLS)))
    groups = []
    first_running = None
    for start in range(0, total, per_cell):
        end = min(start + per_cell, total)
        running = states.count(1, start, end)
        done = states.count(2, start, end)
        failed = states.count(3, start, end)
        computed = states.count(4, start, end)  # its result on the way to the app (being written)
        if running and first_running is None:
            first_running = states.find(b"\x01", start, end)
        # The engine only includes chunks it has received. The rest are still pending.
        groups.append((end - start - running - done - failed - computed, running, done, failed, computed))
    return ChunkGroups(total, per_cell, tuple(groups), first_running)


@dataclass(slots=True)
class FailureState:
    """One chunk that failed: the attempt that gave up, its traceback and a short repr of its input."""
    attempt: int
    error: str
    input: str = ""


@dataclass(slots=True)
class TaskMonitorState:
    """One task in flight, as `ms_flow.engine.TaskSnapshot` gives it."""
    input: str  # a short repr of the chunk it runs; of the first one when it carries several
    chunks: int = 1
    attempt: int = 1
    seconds: float = 0.0  # since it was handed to its executor
    progress: float | None = None  # percent; None when the task does not say how far it is
    host: str | None = None  # the machine it runs on, where its executor has several


@dataclass(slots=True)
class MonitorSyncState:
    in_progress: bool = False
    last_refresh_at: datetime | None = None
    last_error: str = ""


@dataclass(slots=True)
class JobMonitorState:
    job_id: str  # the key of the job in the project's journal
    engine_id: int | None = None  # its id in this session's engine; None for a job of another session
    name: str = ""
    title: str = ""  # what the application calls it (`title(job_id, name)`); "" shows `name`
    executor: str | None = None  # the name it was submitted to
    status: str = "waiting"
    error: str = ""
    progress: float = 0.0  # percent
    chunks_total: int = 0  # 0 while the source of chunks has not said
    chunks_done: int = 0
    chunks_failed: int = 0
    chunks_running: int = 0  # taken and not settled: running, carried in a task, or being written
    tasks_running: int = 0  # what runs now, one worker each; <= chunks_running
    chunks_computed: int = 0  # computed, its result still being delivered: from the chunk bytes, else in chunks_running
    cpu_used: int = 0  # the CPU tokens those tasks hold
    asked: dict = field(default_factory=dict)  # what it asked of a queue: nodes, cpus, memory_gb, gpus (each node)
    unreachable: str = ""  # what its other machine has not answered since, while it does not
    note: str = ""  # what its source says it is at, while it runs (a campaign: in the queue, how far there)
    canceling: bool = False  # canceled, waiting for its other machine to stop it there
    steps: tuple = ()  # every step its source went through, (epoch seconds, line), quick ones too
    after: tuple = ()  # the job_ids of the jobs it was submitted after: the list says which it waits for
    task_steps: tuple = ()  # what each of its tasks does, in order, as its task says
    chunks_per_task: int = 1  # how many chunks a task carries now
    chunk_seconds: float | None = None  # a chunk's seconds in the tasks that ended, a moving average
    chunks_retried: int = 0
    peak_mem_mb: int = 0
    usage: dict = field(default_factory=dict)  # what it used, kept once it ended: see ms_flow's JobSnapshot.usage
    throughput_eps: float = 0.0  # chunks settled per second over the last minutes; since it began once it ended
    throughput_history: list[float] = field(default_factory=list)  # the same, one value per few seconds
    # What the application counts in the job besides its chunks (records, files, frames...), when it
    # says: see `MolSuiteMonitorBridge(measure=...)`. `items_unit` is "" for a job it does not measure.
    items_unit: str = ""
    items_done: int = 0
    items_total: int = 0  # 0 when it does not say
    items_eps: float = 0.0  # per second over the last minutes, like `throughput_eps`
    estimate_from_items: bool = False
    started_at: datetime | None = None
    finished_at: datetime | None = None
    tasks: list[TaskMonitorState] = field(default_factory=list)  # read only for the selected job
    chunk_states: bytes | None = None  # a byte per chunk (0 pending, 1 running, 2 done, 3 failed, 4 computed): selected job only
    chunk_groups: ChunkGroups | None = field(init=False, default=None)  # ready to render

    def __post_init__(self) -> None:
        if self.chunk_states is not None:
            self.set_chunk_states(self.chunk_states)

    def set_chunk_states(self, states: bytes | None) -> None:
        """Attach the selected job's state bytes and prepare its grid before publication.

        The counters are taken from the same bytes, so the cards, the grid and its tooltips say
        one instant: the snapshot's counters are read a moment earlier, in another call."""
        self.chunk_states = states
        if states is not None and self.chunks_total and len(states) <= self.chunks_total:
            self.chunks_running, self.chunks_done, self.chunks_failed, self.chunks_computed = (
                states.count(v) for v in (1, 2, 3, 4))
        self.chunk_groups = group_chunks(states, self.chunks_total)

    @property
    def chunks_settled(self) -> int:
        return self.chunks_done + self.chunks_failed

    @property
    def seconds_left(self) -> float | None:
        """At the speed of the last minutes; None when it cannot be said."""
        if self.estimate_from_items and self.items_total:
            remaining, speed = self.items_total - self.items_done, self.items_eps
        else:
            remaining, speed = self.chunks_total - self.chunks_settled, self.throughput_eps
        if self.is_terminal or speed <= 0 or remaining <= 0:
            return None
        return remaining / speed

    @property
    def progress_percent(self) -> float:
        if self.estimate_from_items and self.items_total:
            return min(100.0, 100.0 * self.items_done / self.items_total)
        return 100.0 * self.chunks_settled / self.chunks_total if self.chunks_total else self.progress

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_JOB_STATUSES

    @property
    def nothing_to_do(self) -> bool:
        """It completed without a chunk to run (its source had no work: everything was skipped)."""
        return self.status == "completed" and not (self.chunks_total or self.chunks_settled)

    @property
    def queued(self) -> bool:
        """Running for the engine, but none of its chunks has started: it waits for room, behind
        other jobs. A source that says what it is at is working, so not queued."""
        return self.status == "running" and not (self.chunks_running or self.chunks_settled or self.note)

    @property
    def label(self) -> str:
        """What the monitor calls it: the application's title, else the job's name, else its key."""
        return self.title or self.name or self.job_id[:8]


@dataclass(slots=True)
class JobDetailState:
    job_id: str
    job: JobMonitorState | None = None
    failures: list[FailureState] = field(default_factory=list)


@dataclass(slots=True)
class ProjectMonitorState:
    project_id: str | None = None
    project_name: str = ""
    project_path: str | None = None
    has_project: bool = False
    active: bool = False
    jobs_active: int = 0
    external_cancellers: int = 0
    jobs: list[JobMonitorState] = field(default_factory=list)
    updated_at: datetime = field(default_factory=datetime.now)
