"""Process discovery, CPU / memory / watch accounting and quiescence detection."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import time

# A short-lived process can vanish between listing /proc and reading it:
# ENOENT, ESRCH (ProcessLookupError) or EACCES once it is a zombie.
VANISHED = (FileNotFoundError, ProcessLookupError, PermissionError, ValueError)
TICKS_PER_SECOND = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def read_stat(proc: Path, pid: int) -> tuple[int, int, int]:
    """Return (ppid, utime+stime ticks, starttime) for one process."""
    text = (proc / str(pid) / "stat").read_text()
    fields = text[text.rfind(")") + 2:].split()
    if len(fields) < 20:
        raise ValueError(f"invalid stat for {pid}")
    return int(fields[1]), int(fields[11]) + int(fields[12]), int(fields[19])


def has_marker(proc: Path, pid: int, marker: bytes) -> bool:
    return marker in (proc / str(pid) / "environ").read_bytes().split(b"\0")


@dataclass
class ProcessSet:
    """The editor's processes: descendants of the launched process, plus any
    process whose environment carries the trial marker (helpers that detach
    from the tree, e.g. by double-forking, keep the inherited environment)."""
    root_pid: int
    marker: bytes
    proc: Path = Path("/proc")
    _marked: dict[tuple[int, int], bool] = field(default_factory=dict)

    def snapshot(self) -> dict[int, int]:
        """Return {pid: cumulative CPU ticks} for every current member."""
        stats: dict[int, tuple[int, int, int]] = {}
        for entry in self.proc.iterdir():
            if entry.name.isdigit():
                try:
                    stats[int(entry.name)] = read_stat(self.proc, int(entry.name))
                except VANISHED:
                    continue
        members = {self.root_pid} if self.root_pid in stats else set()
        changed = True
        while changed:
            changed = False
            for pid, (ppid, _, _) in stats.items():
                if ppid in members and pid not in members:
                    members.add(pid)
                    changed = True
        for pid, (_, _, start) in stats.items():
            if pid in members:
                continue
            key = (pid, start)
            if key not in self._marked:
                try:
                    self._marked[key] = has_marker(self.proc, pid, self.marker)
                except VANISHED:
                    self._marked[key] = False
            if self._marked[key]:
                members.add(pid)
        return {pid: stats[pid][1] for pid in members}


class CpuAccumulator:
    """Running CPU total over successive snapshots.

    A process first seen mid-interval contributes only what it uses after it
    was first observed; one that exits keeps the total it reached at its last
    observation, so short-lived helpers are never counted as negative usage.
    """

    def __init__(self) -> None:
        self.previous: dict[int, int] = {}
        self.total_ticks = 0

    def update(self, snapshot: dict[int, int]) -> int:
        for pid, ticks in snapshot.items():
            if pid in self.previous:
                delta = ticks - self.previous[pid]
                if delta < 0:
                    # PID reuse: a new process with a lower counter.
                    delta = 0
                self.total_ticks += delta
            self.previous[pid] = ticks
        return self.total_ticks

    @property
    def total_ms(self) -> float:
        return self.total_ticks * 1000 / TICKS_PER_SECOND


def pss_kib(pids, proc: Path = Path("/proc")) -> int:
    total = 0
    for pid in pids:
        try:
            for line in (proc / str(pid) / "smaps_rollup").read_text().splitlines():
                if line.startswith("Pss:"):
                    total += int(line.split()[1])
                    break
        except VANISHED:
            continue
    return total


def watch_counts(pids, proc: Path = Path("/proc")) -> dict:
    """Count inotify watches and fanotify marks held by the given processes.

    Each (pid, fd) pair is counted once; an inotify instance shared between
    processes by fork would be counted once per holder (rare for editors).
    """
    inotify = fanotify = instances = 0
    for pid in pids:
        fd_dir = proc / str(pid) / "fd"
        try:
            fds = list(fd_dir.iterdir())
        except VANISHED:
            continue
        for fd in fds:
            try:
                target = os.readlink(fd)
            except (OSError, ValueError):
                continue
            if target not in ("anon_inode:inotify", "anon_inode:[fanotify]"):
                continue
            try:
                info = (proc / str(pid) / "fdinfo" / fd.name).read_text().splitlines()
            except VANISHED:
                continue
            instances += 1
            inotify += sum(1 for line in info if line.startswith("inotify wd:"))
            fanotify += sum(1 for line in info if line.startswith("fanotify "))
    return {"inotifyWatches": inotify, "fanotifyMarks": fanotify, "watcherInstances": instances}


@dataclass
class Sample:
    t: float
    cpu_ms: float
    pss_kib: int | None
    processes: int


def quiet_since(samples: list[Sample], window: float, threshold_percent: float) -> float | None:
    """Return the start time of the trailing window if the process set was quiet
    (CPU utilization under ``threshold_percent`` of one CPU) for ``window`` seconds."""
    if not samples or samples[-1].t - samples[0].t < window:
        return None
    end = samples[-1]
    start = next(sample for sample in reversed(samples) if end.t - sample.t >= window)
    used = end.cpu_ms - start.cpu_ms
    utilization = used / ((end.t - start.t) * 1000) * 100
    return start.t if utilization < threshold_percent else None


class Sampler:
    def __init__(self, processes: ProcessSet, interval: float = 0.25, pss_every: int = 4):
        self.processes = processes
        self.interval = interval
        self.pss_every = pss_every
        self.cpu = CpuAccumulator()
        self.samples: list[Sample] = []
        self.count = 0

    def sample(self) -> Sample:
        snapshot = self.processes.snapshot()
        if not snapshot:
            raise RuntimeError("editor process set is empty (editor exited)")
        self.cpu.update(snapshot)
        pss = pss_kib(snapshot) if self.count % self.pss_every == 0 else None
        self.count += 1
        item = Sample(time.monotonic(), self.cpu.total_ms, pss, len(snapshot))
        self.samples.append(item)
        return item

    def members(self) -> list[int]:
        return list(self.processes.snapshot())

    def run_for(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while True:
            self.sample()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(self.interval, remaining))

    def run_until_quiet(self, since: float, window: float, threshold_percent: float,
                        timeout: float) -> tuple[float | None, bool]:
        """Sample until quiet; return (time quiet began, timed_out)."""
        deadline = since + timeout
        while True:
            self.sample()
            window_samples = [sample for sample in self.samples if sample.t >= since]
            quiet = quiet_since(window_samples, window, threshold_percent)
            if quiet is not None:
                return quiet, False
            if time.monotonic() >= deadline:
                return None, True
            time.sleep(self.interval)

    def cpu_between(self, start: float, end: float) -> float:
        """CPU milliseconds between two sample times (nearest samples at or after)."""
        first = next(sample for sample in self.samples if sample.t >= start)
        last = next((sample for sample in self.samples if sample.t >= end), self.samples[-1])
        return last.cpu_ms - first.cpu_ms

    def peak_pss_between(self, start: float, end: float) -> int | None:
        values = [sample.pss_kib for sample in self.samples
                  if start <= sample.t <= end and sample.pss_kib is not None]
        return max(values) if values else None
