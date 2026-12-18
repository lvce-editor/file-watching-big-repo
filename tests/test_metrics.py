import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

from metrics import CpuAccumulator, ProcessSet, Sample, Sampler, quiet_since, watch_counts


def fake_proc(root: Path, pid: int, ppid: int, ticks: int, start: int = 1, environ: bytes = b"A=1\0") -> None:
    directory = root / str(pid)
    directory.mkdir()
    # 19 fields after the state: ppid at index 1, utime/stime at 11/12, starttime at 19.
    fields = ["S", str(ppid)] + ["0"] * 9 + [str(ticks), "0"] + ["0"] * 6 + [str(start)] + ["0"] * 5
    (directory / "stat").write_text(f"{pid} (proc name) " + " ".join(fields[0:]))
    (directory / "environ").write_bytes(environ)


class ProcessSetTest(unittest.TestCase):
    def test_descendants_and_marked_detached_processes_are_members(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            fake_proc(proc, 10, 1, 5)
            fake_proc(proc, 11, 10, 7)
            fake_proc(proc, 12, 11, 1)
            fake_proc(proc, 20, 1, 3, environ=b"X=1\0FWBENCH_TRIAL=abc\0")
            fake_proc(proc, 30, 1, 9, environ=b"FWBENCH_TRIAL=abcd\0")
            members = ProcessSet(10, b"FWBENCH_TRIAL=abc", proc).snapshot()
            self.assertEqual(members, {10: 5, 11: 7, 12: 1, 20: 3})

    def test_missing_root_yields_empty_set(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            fake_proc(proc, 11, 1, 7)
            self.assertEqual(ProcessSet(10, b"M=1", proc).snapshot(), {})


class CpuAccumulatorTest(unittest.TestCase):
    def test_counts_only_growth_after_first_observation(self):
        accumulator = CpuAccumulator()
        accumulator.update({1: 100})
        accumulator.update({1: 110, 2: 50})
        accumulator.update({2: 55})  # pid 1 exited: keeps its 10 ticks
        self.assertEqual(accumulator.total_ticks, 15)

    def test_pid_reuse_never_subtracts(self):
        accumulator = CpuAccumulator()
        accumulator.update({1: 100})
        accumulator.update({1: 3})
        accumulator.update({1: 8})
        self.assertEqual(accumulator.total_ticks, 5)


class QuietTest(unittest.TestCase):
    def samples(self, rates):
        result, cpu = [], 0.0
        for second, rate in enumerate(rates):
            cpu += rate * 10  # percent of one CPU -> ms per second
            result.append(Sample(float(second), cpu, None, 1))
        return result

    def test_quiet_window_detected(self):
        self.assertEqual(quiet_since(self.samples([90, 80, 1, 1, 1, 1]), 3, 5), 2.0)

    def test_busy_window_is_not_quiet(self):
        self.assertIsNone(quiet_since(self.samples([90, 80, 1, 1, 40, 1]), 3, 5))

    def test_short_history_is_not_quiet(self):
        self.assertIsNone(quiet_since(self.samples([0, 0]), 3, 5))


class WatchCountTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "inotify is Linux-only")
    def test_counts_real_inotify_watches_of_a_child(self):
        try:
            import ctypes
            libc = ctypes.CDLL(None, use_errno=True)
            libc.inotify_init
        except (OSError, AttributeError):
            self.skipTest("no libc inotify")
        with tempfile.TemporaryDirectory() as directory:
            for name in ("a", "node_modules", "c"):
                (Path(directory) / name).mkdir()
            script = (
                "import ctypes,sys,time\n"
                "libc=ctypes.CDLL(None)\n"
                "fd=libc.inotify_init()\n"
                "[libc.inotify_add_watch(fd, p.encode(), 0x100) for p in sys.argv[1:]]\n"
                "print('ready',flush=True); time.sleep(30)\n"
            )
            paths = [str(Path(directory) / n) for n in ("a", "node_modules", "c")]
            child = subprocess.Popen([sys.executable, "-c", script, *paths], stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(child.stdout.readline().strip(), "ready")
                from metrics import directory_areas
                root = Path(directory)
                counts = watch_counts([child.pid], areas=directory_areas(root))
                self.assertEqual(counts["inotifyWatches"], 3)
                self.assertEqual(counts["inotifyWatchesByArea"], {"node_modules": 1, "other-in-repo": 2})
                self.assertEqual(counts["watcherInstances"], 1)
            finally:
                child.kill()
                child.wait()


class SamplerTest(unittest.TestCase):
    @unittest.skipUnless(Path("/proc/self/stat").exists(), "needs /proc")
    def test_sampler_measures_a_busy_child(self):
        child = subprocess.Popen([sys.executable, "-c", "import time\nend=time.time()+1.5\nwhile time.time()<end: pass"])
        try:
            sampler = Sampler(ProcessSet(child.pid, b"NO_MARKER=1"), interval=0.1)
            sampler.run_for(1.2)
            self.assertGreater(sampler.samples[-1].cpu_ms, 500)
        finally:
            child.kill()
            child.wait()


if __name__ == "__main__":
    unittest.main()
