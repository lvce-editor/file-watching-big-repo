# File watching in a big repo

How much work does an editor do when thousands of files change under it? This
benchmark opens the same generated git repository in several desktop editors,
applies change storms from outside the editor (a branch switch, a mass create,
a mass delete), and measures the CPU, memory and file-watch resources each
editor spends noticing and processing them.

Editors: LVCE Editor, VS Code, Cursor, Zed, Eclipse Theia IDE, RSCode,
Sublime Text, Lapce, IntelliJ IDEA and Atom (archived). Versions are pinned
with SHA-256 checksums in [`config/editors.lock.json`](config/editors.lock.json).

The latest run is published on
[GitHub Pages](https://lvce-editor.github.io/file-watching-big-repo/), with
raw JSON for every trial. Editors that produced no valid trial are listed
there with their error, never shown as zero.

## Fixture

[`scripts/fixture.py`](scripts/fixture.py) generates a deterministic repository
(identical commit hashes on every run):

- 20,000 tracked TypeScript-like files in 1,000 directories under `src/`
- 60,000 gitignored files in 300 packages under `node_modules/`
- branch `feature`, which differs from `main` in 10,000 tracked files
  (5,000 modified, 2,500 deleted, 2,500 added in new directories)

## Protocol

For each trial (fresh temporary `HOME`, XDG directories and editor profile,
repository reset to a clean `main`):

1. **Open.** Launch the editor with the repository folder. It is *ready* when
   a visible window title contains `fwbench-repo`. Sublime Text and Lapce do
   not put the folder in the title, so they are ready after a fixed 15 s. Then
   wait until the editor is *quiet*: under 5% of one CPU for 3 s, up to 180 s.
   Record CPU used from launch until quiet, memory (PSS), process count, and
   the number of **inotify watches** and fanotify marks the editor holds.
2. **Storms**, in order:
   - `checkout`: `git checkout feature`
   - `create`: write 20,000 files in 200 new directories under `src/generated`
   - `delete`: remove `src/generated`
   - `checkout-back`: `git checkout main`

   Before each storm, the editor's own CPU rate is sampled for 5 s as a
   baseline. The storm runs while sampling continues every 250 ms, until the
   editor is quiet again: under max(5%, baseline + 3%) for 3 s, up to 120 s.

Reported per storm:

| Metric | Meaning |
| --- | --- |
| excess CPU | editor CPU from storm start until quiet, minus the baseline rate over the same span |
| settle | time from the end of the storm until the editor is quiet |
| git wall time | how long the storm itself took while the editor was running (CPU contention slows it) |
| peak PSS | highest memory seen during the storm |

### What counts as the editor

The CPU and memory of an editor are summed over every descendant of the
launched process, plus any process whose environment carries the trial's
unique `FWBENCH_TRIAL` marker. The marker catches helpers that detach from the
tree. Processes the editor runs, such as `git` from a source-control
integration, are included, because that work is caused by the change. CPU
comes from `/proc/<pid>/stat` (10 ms ticks); a process that exits keeps the
CPU it had used at its last observation. Watch counts come from
`/proc/<pid>/fdinfo` of each inotify or fanotify descriptor.

### Editor configuration

Default settings, except that onboarding and nags are suppressed so the
editor reaches its workbench:

- VS Code, Cursor and RSCode: workspace trust, telemetry, update checks and
  the startup editor are off; the cursor does not blink. Built-in extensions,
  including Git, stay enabled because they are part of the real cost of a
  checkout. Cursor's welcome flow is seeded in its profile database.
- Theia: workspace trust is off.
- IntelliJ IDEA: projects are trusted, and the consent and tips dialogs are
  suppressed through JVM properties. Its indexing is part of what is measured.
- Electron editors run with `--disable-gpu --no-sandbox` under Xvfb.

## Caveats

- GitHub-hosted runners are shared virtual machines. Compare medians, and
  treat differences of a few hundred milliseconds of CPU as noise.
- Default exclusions differ: VS Code does not watch `node_modules/*/**` or
  `.git/objects`, and other editors have their own defaults. That is
  intentional; it is what users get.
- Editors watch different things. Most watch every directory in the
  repository recursively; others only watch folders that are visible in the
  explorer. Each inotify watch is attributed to an area (`root`, `src`,
  `node_modules`, `.git`, `outside-repo`) so the report shows which strategy an
  editor uses. An editor with few watches does less work per storm, but may also
  not notice changes in collapsed folders, so read its CPU numbers with that
  in mind.
- Being quiet is not the same as being correct. This benchmark does not yet
  check that the explorer or source-control view shows the new state, or how
  long that takes to appear.
- The first trial runs with a colder page cache than later ones.

## Run locally

```sh
sudo apt-get install -y python3 git xvfb xauth xdotool openbox \
  libgtk-3-0 libnss3 libgbm1 libxss1 libxtst6 libxkbcommon-x11-0 libxkbfile1 \
  libsecret-1-0 mesa-utils mesa-vulkan-drivers libvulkan1 libasound2t64 \
  fonts-dejavu-core libwebkit2gtk-4.1-0
python3 scripts/install.py --editors lvce,vscode
python3 scripts/fixture.py
bash scripts/run.sh --editor lvce --repeats 3
python3 -m unittest discover -s tests
```

Use `python3 scripts/benchmark.py --help` for the timeouts and thresholds.

## CI

Each editor runs on its own `ubuntu-26.04` runner. Pull requests run one trial
per editor; pushes to `main`, the weekly schedule and manual runs use three.
The report job builds the page from whatever artifacts exist and lists the
editors that failed.
