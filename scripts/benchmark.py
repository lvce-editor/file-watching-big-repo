"""Measure how one editor copes with file-system change storms in a big repo."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid

import fixture
from metrics import ProcessSet, Sampler, directory_areas, watch_counts

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "config/editors.lock.json"
TITLE = "fwbench-repo"

ELECTRON_IDS = {"lvce", "vscode", "cursor", "theia", "atom"}
VSCODE_FAMILY = {"vscode", "cursor", "rscode"}
VSCODE_SETTINGS = {
    "editor.cursorBlinking": "solid",
    "security.workspace.trust.enabled": False,
    "telemetry.telemetryLevel": "off",
    "update.mode": "none",
    "workbench.startupEditor": "none",
    "extensions.autoCheckUpdates": False,
    "git.autofetch": False,
}
CURSOR_WELCOME_VALUES = {
    "cursorai/donotchange/privacyMode": "true",
    "workbench.services.onFirstStartupService.isVeryFirstTime": "false",
    "cursorAuth/stripeMembershipType": "free",
    "src.vs.platform.reactivestorage.browser.reactiveStorageServiceImpl.persistentStorage.applicationUser": json.dumps(
        {"authenticationSettings": {"githubLoggedIn": False}}, separators=(",", ":")
    ),
}
# Editors whose window title does not name the opened folder become ready
# after a fixed delay instead; the report labels their readiness accordingly.
SETTLE_READY = {"sublime", "lapce"}

QUIET_PERCENT = 5.0
GENERATED_FILES = 20_000


def load_editor(editor_id: str) -> dict:
    for editor in json.loads(LOCK.read_text()):
        if editor["id"] == editor_id:
            return editor
    raise ValueError(f"unknown editor: {editor_id}")


def command_for(editor: dict, home: Path, repo: Path) -> list[str]:
    binary = ROOT / ".tmp/apps" / editor["id"] / editor["binary"]
    if not binary.exists():
        raise FileNotFoundError(f"install first: {binary}")
    editor_id = editor["id"]
    args: list[str] = []
    if editor_id in ELECTRON_IDS:
        args += ["--disable-gpu", "--no-sandbox"]
    if editor_id in {"lvce", "vscode", "cursor", "zed"}:
        args += ["--user-data-dir", str(home / "profile")]
    if editor_id == "vscode":
        args += ["--skip-welcome", "--skip-release-notes", "--new-window"]
    if editor_id == "cursor":
        args += ["--disable-workspace-trust", "--skip-welcome", "--skip-release-notes", "--new-window"]
    if editor_id == "rscode":
        args += ["--user-data-dir", str(home / "profile"), "--extensions-dir", str(home / "extensions"),
                 "--skip-welcome", "--skip-release-notes", "--new-window"]
    if editor_id == "idea":
        args += ["nosplash"]
    if editor_id == "atom":
        args += ["--new-window"]
    if editor_id == "lapce":
        # Lapce launches a detached child unless --wait is supplied.
        args += ["--new", "--wait"]
    return [str(binary), *args, str(repo)]


def prepare_profile(editor: dict, home: Path, repo: Path, environment: dict) -> None:
    editor_id = editor["id"]
    if editor_id in VSCODE_FAMILY:
        settings = home / "profile/User/settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps(VSCODE_SETTINGS, indent=2) + "\n")
    if editor_id == "cursor":
        seed_cursor_profile(editor, home, environment)
    if editor_id == "theia":
        settings = home / ".theia-ide/settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({"security.workspace.trust.enabled": False,
                                        "workbench.startupEditor": "none"}, indent=2) + "\n")


def seed_cursor_profile(editor: dict, home: Path, environment: dict) -> None:
    """Initialize Cursor once on an empty folder, then seed its welcome state."""
    database = home / "profile/User/globalStorage/state.vscdb"
    workspace = home / "bootstrap-workspace"
    workspace.mkdir(exist_ok=True)
    process = subprocess.Popen(command_for(editor, home, workspace), cwd=home, env=environment,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        deadline = time.monotonic() + 30
        while not database.exists() and time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"Cursor exited while creating its profile ({process.returncode})")
            time.sleep(0.25)
        if not database.exists():
            raise RuntimeError("Cursor did not create its profile database")
    finally:
        terminate(process, environment)
    with sqlite3.connect(database, timeout=10) as connection:
        connection.executemany("INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
                               CURSOR_WELCOME_VALUES.items())


def editor_environment(home: Path, marker: str, editor_id: str) -> dict:
    environment = {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_DATA_HOME": str(home / "data"),
        "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_STATE_HOME": str(home / "state"),
        "ELECTRON_NO_ATTACH_CONSOLE": "1",
        "LIBGL_ALWAYS_SOFTWARE": "1",
        "GALLIUM_DRIVER": "llvmpipe",
        "ZED_ALLOW_EMULATED_GPU": "1",
        "ELECTRON_OZONE_PLATFORM_HINT": "x11",
        "FWBENCH_TRIAL": marker,
    }
    if editor_id == "idea":
        environment["JAVA_TOOL_OPTIONS"] = " ".join([
            "-Didea.trust.all.projects=true",
            "-Djb.consents.confirmation.enabled=false",
            "-Djb.privacy.policy.text=<!--999.999-->",
            "-Didea.initially.ask.config=never",
            "-Dide.show.tips.on.startup.default.value=false",
        ])
    return environment


def terminate(process, environment: dict | None = None) -> None:
    """Stop the editor's process group and any detached process with our marker."""
    if process is None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass
    for pid in [process.pid, *marked_pids(environment)]:
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        raise RuntimeError("editor process did not stop")


def marked_pids(environment: dict | None) -> list[int]:
    if not environment or "FWBENCH_TRIAL" not in environment:
        return []
    marker = f"FWBENCH_TRIAL={environment['FWBENCH_TRIAL']}".encode()
    pids = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                if marker in (entry / "environ").read_bytes().split(b"\0"):
                    pids.append(int(entry.name))
            except OSError:
                continue
    return pids


def visible_titles() -> list[str]:
    found = subprocess.run(["xdotool", "search", "--onlyvisible", "--name", "."],
                           capture_output=True, text=True, check=False)
    titles = []
    for window_id in found.stdout.split():
        name = subprocess.run(["xdotool", "getwindowname", window_id],
                              capture_output=True, text=True, check=False)
        if name.returncode == 0 and name.stdout.strip():
            titles.append(name.stdout.strip())
    return titles


def title_ready() -> bool:
    return any(TITLE in title for title in visible_titles())


# ---------------------------------------------------------------- storms

def run_git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "core.fsmonitor=false", *args], cwd=repo, check=True,
                   stdout=subprocess.DEVNULL, env={**os.environ, **fixture.GIT_ENV})


def create_files(repo: Path) -> None:
    for index in range(GENERATED_FILES):
        path = repo / f"src/generated/dir-{index // 100:03d}/gen-{index % 100:02d}.ts"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"export const generated{index} = {index}\n")


STORMS = [
    ("checkout", "git checkout feature (10,000 tracked files change)",
     lambda repo: run_git(repo, "checkout", "-q", "feature")),
    ("create", f"create {GENERATED_FILES:,} files in 200 new directories",
     create_files),
    ("delete", f"delete the {GENERATED_FILES:,} created files",
     lambda repo: shutil.rmtree(repo / "src/generated")),
    ("checkout-back", "git checkout main",
     lambda repo: run_git(repo, "checkout", "-q", "main")),
]


def measure_storm(sampler: Sampler, repo: Path, storm, baseline_seconds: float,
                  quiet_window: float, timeout: float) -> dict:
    storm_id, description, action = storm
    baseline_start = time.monotonic()
    sampler.run_for(baseline_seconds)
    baseline_ms = sampler.cpu_between(baseline_start, time.monotonic())
    baseline_percent = baseline_ms / (baseline_seconds * 1000) * 100
    threshold = max(QUIET_PERCENT, baseline_percent + 3)

    errors: list[BaseException] = []

    def target():
        try:
            action(repo)
        except BaseException as error:  # reported after the thread joins
            errors.append(error)

    worker = threading.Thread(target=target)
    started = time.monotonic()
    sampler.sample()
    worker.start()
    while worker.is_alive():
        sampler.sample()
        worker.join(sampler.interval)
    action_end = time.monotonic()
    if errors:
        raise RuntimeError(f"storm {storm_id} failed: {errors[0]}")
    quiet, timed_out = sampler.run_until_quiet(action_end, quiet_window, threshold, timeout)
    end = quiet if quiet is not None else sampler.samples[-1].t
    cpu_ms = sampler.cpu_between(started, end)
    baseline_rate_ms = baseline_percent * 10  # CPU ms per second
    return {
        "id": storm_id,
        "description": description,
        "actionMs": (action_end - started) * 1000,
        "baselineCpuPercent": baseline_percent,
        "quietThresholdPercent": threshold,
        "cpuMs": cpu_ms,
        "excessCpuMs": cpu_ms - baseline_rate_ms * (end - started),
        "settleAfterActionMs": (end - action_end) * 1000,
        "timedOut": timed_out,
        "peakPssKiB": sampler.peak_pss_between(started, max(end, sampler.samples[-1].t)),
    }


def trial(editor: dict, repo: Path, ready_timeout: float, settle_seconds: float,
          initial_timeout: float, storm_timeout: float, baseline_seconds: float,
          quiet_window: float) -> dict:
    fixture.reset(repo)
    marker = uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix=f"fwbench-{editor['id']}-") as directory:
        home = Path(directory) / "home"
        for name in ("config", "data", "cache", "state"):
            (home / name).mkdir(parents=True)
        environment = editor_environment(home, marker, editor["id"])
        stdout_path, stderr_path = home / "stdout.log", home / "stderr.log"
        process = None
        try:
            prepare_profile(editor, home, repo, environment)
            command = command_for(editor, home, repo)
            with stdout_path.open("w") as stdout, stderr_path.open("w") as stderr:
                launched = time.monotonic()
                process = subprocess.Popen(command, cwd=home, env=environment, stdout=stdout,
                                           stderr=stderr, start_new_session=True)
            sampler = Sampler(ProcessSet(process.pid, f"FWBENCH_TRIAL={marker}".encode()))

            readiness = "settle" if editor["id"] in SETTLE_READY else "window-title"
            ready_at = None
            next_title_check = 0.0
            while ready_at is None:
                sampler.sample()
                now = time.monotonic()
                if readiness == "settle" and now - launched >= settle_seconds:
                    ready_at = now
                elif readiness == "window-title" and now >= next_title_check:
                    next_title_check = now + 0.5
                    if title_ready():
                        ready_at = now
                if ready_at is None and now - launched > ready_timeout:
                    raise RuntimeError(f"no window titled with {TITLE!r} after {ready_timeout}s; "
                                       f"visible windows: {visible_titles()}")
                time.sleep(sampler.interval)

            quiet, initial_timed_out = sampler.run_until_quiet(ready_at, quiet_window, QUIET_PERCENT,
                                                               initial_timeout)
            initial_end = quiet if quiet is not None else sampler.samples[-1].t
            members = sampler.members()
            areas = directory_areas(repo)
            initial = {
                "readiness": readiness,
                "readyMs": (ready_at - launched) * 1000,
                "settledMs": (initial_end - launched) * 1000,
                "timedOut": initial_timed_out,
                "cpuMs": sampler.cpu_between(launched, initial_end),
                "pssKiB": sampler.peak_pss_between(initial_end - 2, sampler.samples[-1].t),
                "processes": len(members),
                **watch_counts(members, areas=areas),
            }
            storms = [measure_storm(sampler, repo, storm, baseline_seconds, quiet_window, storm_timeout)
                      for storm in STORMS]
            # Some launchers (e.g. Sublime Text) hand off to a detached process and
            # exit; the trial is valid as long as a marked editor process survives.
            final_members = sampler.members()
            if not final_members:
                raise RuntimeError(f"editor exited during the trial ({process.returncode})")
            return {
                "valid": True,
                "initial": initial,
                "storms": storms,
                "final": {"processes": len(final_members), **watch_counts(final_members, areas=directory_areas(repo))},
                "rootExitCode": process.poll(),
                "samples": [[round(s.t - launched, 3), round(s.cpu_ms, 1), s.pss_kib, s.processes]
                            for s in sampler.samples],
            }
        except (FileNotFoundError, OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
            return {
                "valid": False,
                "error": str(error),
                "stdout": stdout_path.read_text(errors="replace")[-4000:] if stdout_path.exists() else "",
                "stderr": stderr_path.read_text(errors="replace")[-4000:] if stderr_path.exists() else "",
            }
        finally:
            terminate(process, environment)


def host_metadata() -> dict:
    def read(path: str):
        try:
            return int(Path(path).read_text().strip())
        except (OSError, ValueError):
            return None
    return {
        "platform": platform.platform(), "machine": platform.machine(),
        "python": platform.python_version(), "cpuCount": os.cpu_count(),
        "inotifyMaxUserWatches": read("/proc/sys/fs/inotify/max_user_watches"),
        "inotifyMaxUserInstances": read("/proc/sys/fs/inotify/max_user_instances"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--editor", required=True)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--repo", type=Path, default=fixture.DEFAULT_PATH)
    parser.add_argument("--ready-timeout", type=float, default=90)
    parser.add_argument("--settle-seconds", type=float, default=15,
                        help="readiness delay for editors whose title does not name the folder")
    parser.add_argument("--initial-timeout", type=float, default=180)
    parser.add_argument("--storm-timeout", type=float, default=120)
    parser.add_argument("--baseline-seconds", type=float, default=5)
    parser.add_argument("--quiet-window", type=float, default=3)
    parser.add_argument("--output", type=Path, default=ROOT / "results/results.json")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("repeats must be positive")
    if not (args.repo / ".git").exists():
        parser.error(f"generate the fixture first: python3 scripts/fixture.py --path {args.repo}")
    editor = load_editor(args.editor)
    manifest_path = args.repo.parent / "manifest.json"
    results = []
    for repeat in range(args.repeats):
        print(f"Trial {repeat + 1}/{args.repeats}: {editor['id']}", flush=True)
        result = trial(editor, args.repo, args.ready_timeout, args.settle_seconds, args.initial_timeout,
                       args.storm_timeout, args.baseline_seconds, args.quiet_window)
        result["repeat"] = repeat + 1
        if result["valid"]:
            summary = ", ".join(f"{s['id']} {s['excessCpuMs']:.0f} ms" for s in result["storms"])
            print(f"  ready {result['initial']['readyMs']:.0f} ms, watches "
                  f"{result['initial']['inotifyWatches']}, excess CPU: {summary}", flush=True)
        else:
            print(f"  invalid: {result['error']}", flush=True)
        results.append(result)
    payload = {
        "editor": editor,
        "fixture": json.loads(manifest_path.read_text()) if manifest_path.exists() else None,
        "protocol": {
            "quietPercent": QUIET_PERCENT, "quietWindowSeconds": args.quiet_window,
            "baselineSeconds": args.baseline_seconds, "initialTimeoutSeconds": args.initial_timeout,
            "stormTimeoutSeconds": args.storm_timeout, "readyTimeoutSeconds": args.ready_timeout,
            "settleSeconds": args.settle_seconds, "storms": [s[1] for s in STORMS],
            "definition": "CPU is summed over the editor's process tree and marked detached helpers; "
                          "excess CPU subtracts the editor's own rate in the baseline before each storm",
        },
        "host": host_metadata(),
        "trials": results,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n")
    temporary.replace(args.output)
    if not all(result["valid"] for result in results):
        raise SystemExit("one or more trials were invalid")


if __name__ == "__main__":
    main()
