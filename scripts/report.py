"""Build a static report from the per-editor benchmark artifacts."""
from __future__ import annotations

import argparse
import html
import json
import math
from pathlib import Path
import statistics

ROOT = Path(__file__).resolve().parent.parent
EDITORS = json.loads((ROOT / "config/editors.lock.json").read_text())
STORM_IDS = ["checkout", "create", "delete", "checkout-back"]


def number(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def validate_trial(trial: dict) -> None:
    initial = trial.get("initial")
    if not isinstance(initial, dict):
        raise ValueError("missing initial phase")
    for key in ("readyMs", "settledMs", "cpuMs", "inotifyWatches", "fanotifyMarks", "processes"):
        if not number(initial.get(key)) or initial[key] < 0:
            raise ValueError(f"invalid initial.{key}")
    storms = trial.get("storms")
    if not isinstance(storms, list) or [s.get("id") for s in storms] != STORM_IDS:
        raise ValueError("storm list does not match the protocol")
    for storm in storms:
        for key in ("actionMs", "cpuMs", "excessCpuMs", "settleAfterActionMs", "baselineCpuPercent"):
            if not number(storm.get(key)):
                raise ValueError(f"invalid {storm['id']}.{key}")
        if storm["cpuMs"] < 0 or storm["actionMs"] <= 0 or storm["settleAfterActionMs"] < 0:
            raise ValueError(f"out-of-range {storm['id']} measurement")


def load_results(results_root: Path) -> tuple[list[dict], list[dict]]:
    """Return (measured editors, editors without any valid trial)."""
    found: dict[str, dict] = {}
    for path in results_root.glob("file-watching-*/results.json"):
        data = json.loads(path.read_text())
        editor_id = data["editor"]["id"]
        if path.parent.name != f"file-watching-{editor_id}":
            raise ValueError(f"artifact directory does not match editor {editor_id}: {path}")
        if editor_id in found:
            raise ValueError(f"duplicate artifact for {editor_id}")
        found[editor_id] = data
    measured, failed = [], []
    for editor in EDITORS:
        data = found.get(editor["id"])
        if data is None:
            failed.append({"editor": editor, "reason": "no result artifact (job failed before measuring)"})
            continue
        valid = []
        errors = []
        for trial in data.get("trials", []):
            if trial.get("valid") is True:
                validate_trial(trial)
                valid.append(trial)
            else:
                errors.append(str(trial.get("error", "invalid trial")))
        if not valid:
            failed.append({"editor": editor, "reason": errors[0] if errors else "no trials"})
            continue
        measured.append({"editor": editor, "data": data, "valid": valid,
                         "total": len(data.get("trials", [])), "errors": errors})
    return measured, failed


def median(values):
    values = [value for value in values if value is not None]
    return statistics.median(values) if values else None


def summarize(item: dict) -> dict:
    trials = item["valid"]
    summary = {
        "id": item["editor"]["id"], "name": item["editor"]["name"], "version": item["editor"]["version"],
        "validTrials": len(trials), "totalTrials": item["total"],
        "readiness": trials[0]["initial"]["readiness"],
        "readyMs": median(t["initial"]["readyMs"] for t in trials),
        "settledMs": median(t["initial"]["settledMs"] for t in trials),
        "initialCpuMs": median(t["initial"]["cpuMs"] for t in trials),
        "initialTimedOut": sum(t["initial"]["timedOut"] for t in trials),
        "inotifyWatches": median(t["initial"]["inotifyWatches"] for t in trials),
        "fanotifyMarks": median(t["initial"]["fanotifyMarks"] for t in trials),
        "watchesByArea": trials[-1]["initial"].get("inotifyWatchesByArea", {}),
        "pssMiB": median((t["initial"]["pssKiB"] or 0) / 1024 or None for t in trials),
        "storms": {},
    }
    for storm_id in STORM_IDS:
        storms = [next(s for s in t["storms"] if s["id"] == storm_id) for t in trials]
        summary["storms"][storm_id] = {
            "excessCpuMs": median(s["excessCpuMs"] for s in storms),
            "settleAfterActionMs": median(s["settleAfterActionMs"] for s in storms),
            "actionMs": median(s["actionMs"] for s in storms),
            "peakPssMiB": median((s["peakPssKiB"] or 0) / 1024 or None for s in storms),
            "timedOut": sum(s["timedOut"] for s in storms),
        }
    return summary


def bar_chart(chart_id: str, title: str, unit: str, rows: list[tuple[str, float]], digits: int = 1) -> str:
    """Horizontal bars, lowest first; one series, so no legend."""
    rows = sorted((row for row in rows if row[1] is not None), key=lambda row: row[1])
    if not rows:
        return ""
    label_width, value_width, bar_height, gap, top = 190, 90, 22, 10, 8
    width = 760
    plot = width - label_width - value_width
    height = top * 2 + len(rows) * (bar_height + gap)
    maximum = max(max(value for _, value in rows), 0) or 1
    parts = [f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" aria-labelledby="{chart_id}-t">',
             f'<title id="{chart_id}-t">{html.escape(title)}</title>',
             f'<line class="axis" x1="{label_width}" y1="0" x2="{label_width}" y2="{height}"/>']
    for index, (name, value) in enumerate(rows):
        y = top + index * (bar_height + gap)
        length = max(0, value) / maximum * plot
        text = f"{value:,.{digits}f} {unit}"
        parts.append(f'<g class="row"><title>{html.escape(name)}: {html.escape(text)}</title>'
                     f'<rect class="hit" x="0" y="{y - gap / 2}" width="{width}" height="{bar_height + gap}"/>'
                     f'<text class="name" x="{label_width - 10}" y="{y + bar_height * 0.7:.1f}" text-anchor="end">{html.escape(name)}</text>'
                     f'<rect class="bar" x="{label_width}" y="{y}" width="{max(length, 1):.1f}" height="{bar_height}" rx="4"/>'
                     f'<text class="value" x="{label_width + max(length, 1) + 8:.1f}" y="{y + bar_height * 0.7:.1f}">{html.escape(text)}</text></g>')
    parts.append("</svg>")
    return f'<figure><figcaption>{html.escape(title)}</figcaption>{"".join(parts)}</figure>'


def fmt(value, digits=0, scale=1.0, suffix=""):
    return "–" if value is None else f"{value / scale:,.{digits}f}{suffix}"


def build_report(measured: list[dict], failed: list[dict], output: Path, run_url: str, commit: str) -> None:
    output.mkdir(parents=True, exist_ok=True)
    (output / "raw").mkdir(exist_ok=True)
    summaries = []
    for item in measured:
        (output / "raw" / f"{item['editor']['id']}.json").write_text(json.dumps(item["data"], indent=2) + "\n")
        summaries.append(summarize(item))
    report = {"runUrl": run_url, "commit": commit, "editors": summaries,
              "failed": [{"id": f["editor"]["id"], "name": f["editor"]["name"], "reason": f["reason"]} for f in failed]}
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")

    def name(summary):
        return summary["name"]

    charts = [
        bar_chart("checkout", "Excess CPU for git checkout of 10,000 changed files (lower is better)", "s",
                  [(name(s), s["storms"]["checkout"]["excessCpuMs"] / 1000) for s in summaries], 2),
        bar_chart("create", "Excess CPU for creating 20,000 files (lower is better)", "s",
                  [(name(s), s["storms"]["create"]["excessCpuMs"] / 1000) for s in summaries], 2),
        bar_chart("delete", "Excess CPU for deleting 20,000 files (lower is better)", "s",
                  [(name(s), s["storms"]["delete"]["excessCpuMs"] / 1000) for s in summaries], 2),
        bar_chart("settle", "Time to go quiet after git checkout finishes (lower is better)", "s",
                  [(name(s), s["storms"]["checkout"]["settleAfterActionMs"] / 1000) for s in summaries], 1),
        bar_chart("gitwall", "Wall time of git checkout itself while the editor is open (lower is better)", "s",
                  [(name(s), s["storms"]["checkout"]["actionMs"] / 1000) for s in summaries], 2),
        bar_chart("initial", "CPU from launch until the opened repo goes quiet (lower is better)", "s",
                  [(name(s), s["initialCpuMs"] / 1000) for s in summaries], 1),
        bar_chart("watches", "inotify watches held after opening the repo", "",
                  [(name(s), s["inotifyWatches"]) for s in summaries], 0),
        bar_chart("pss", "Memory (PSS) after opening the repo (lower is better)", "MiB",
                  [(name(s), s["pssMiB"]) for s in summaries], 0),
    ]

    head = ("<tr><th>Editor</th><th>Version</th><th>Valid trials</th><th>Ready</th><th>Settled</th>"
            "<th>Initial CPU</th><th>inotify watches</th><th>Watches by area</th><th>fanotify marks</th><th>PSS</th>"
            + "".join(f"<th>{sid}: excess CPU / settle / git wall / peak PSS</th>" for sid in STORM_IDS)
            + "<th>Raw</th></tr>")
    rows = []
    for s in summaries:
        flags = " (title)" if s["readiness"] == "window-title" else " (fixed delay)"
        cells = [f"<th scope=\"row\">{html.escape(s['name'])}</th>", f"<td>{html.escape(s['version'])}</td>",
                 f"<td>{s['validTrials']}/{s['totalTrials']}</td>",
                 f"<td>{fmt(s['readyMs'], 1, 1000, ' s')}{flags}</td>",
                 f"<td>{fmt(s['settledMs'], 1, 1000, ' s')}{' ⚠ timed out' if s['initialTimedOut'] else ''}</td>",
                 f"<td>{fmt(s['initialCpuMs'], 1, 1000, ' s')}</td>", f"<td>{fmt(s['inotifyWatches'])}</td>",
                 "<td>" + ("<br>".join(f"{html.escape(k)}: {v:,}" for k, v in s["watchesByArea"].items()) or "–") + "</td>",
                 f"<td>{fmt(s['fanotifyMarks'])}</td>", f"<td>{fmt(s['pssMiB'], 0, 1, ' MiB')}</td>"]
        for sid in STORM_IDS:
            st = s["storms"][sid]
            cells.append(f"<td>{fmt(st['excessCpuMs'], 2, 1000, ' s')} / {fmt(st['settleAfterActionMs'], 1, 1000, ' s')}"
                         f" / {fmt(st['actionMs'], 2, 1000, ' s')} / {fmt(st['peakPssMiB'], 0, 1, ' MiB')}"
                         f"{' ⚠ timed out' if st['timedOut'] else ''}</td>")
        cells.append(f"<td><a href=\"raw/{html.escape(s['id'])}.json\" download>JSON</a></td>")
        rows.append("<tr>" + "".join(cells) + "</tr>")
    failed_html = ""
    if failed:
        failed_html = ("<section><h2>Editors without a valid measurement</h2><p>These are not shown as zero; "
                       "they produced no valid trial in this run.</p><ul>"
                       + "".join(f"<li><strong>{html.escape(f['editor']['name'])}</strong>: "
                                 f"<code>{html.escape(f['reason'][:400])}</code></li>" for f in failed)
                       + "</ul></section>")
    fixture = measured[0]["data"].get("fixture") if measured else None
    fixture_html = ""
    if fixture:
        fixture_html = (f"<p>Fixture: {fixture['trackedFiles']:,} tracked files, {fixture['ignoredFiles']:,} "
                        f"gitignored files in <code>node_modules</code>, {fixture['directories']:,} directories. "
                        f"Branch <code>feature</code> modifies {fixture['featureModified']:,}, deletes "
                        f"{fixture['featureDeleted']:,} and adds {fixture['featureAdded']:,} files.</p>")
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>File watching in a big repo – editor benchmark</title><style>
:root{{color-scheme:light;--surface:#fff;--page:#f6f7f9;--text:#191919;--muted:#666;--grid:#d9dde3;--bar:#257de0;--link:#0b5cad}}
@media (prefers-color-scheme:dark){{:root{{color-scheme:dark;--surface:#191919;--page:#111;--text:#efefef;--muted:#9c9c9c;--grid:#333;--bar:#338ced;--link:#7ab8ff}}}}
body{{font:16px/1.5 system-ui,sans-serif;color:var(--text);background:var(--page);max-width:1200px;margin:2.5rem auto;padding:0 1rem}}
a{{color:var(--link)}}.note{{background:var(--surface);border:1px solid var(--grid);border-radius:.5rem;padding:1rem}}
figure{{background:var(--surface);border:1px solid var(--grid);border-radius:.5rem;margin:1.25rem 0;padding:1rem}}
figcaption{{font-weight:600;margin-bottom:.5rem}}.chart{{width:100%;min-width:560px;height:auto;display:block}}
.bar{{fill:var(--bar)}}.axis{{stroke:var(--grid)}}.name,.value{{font:13px system-ui,sans-serif;fill:var(--text)}}
.hit{{fill:transparent}}.row:hover .bar{{opacity:.8}}.scroll{{overflow-x:auto}}
table{{border-collapse:collapse;background:var(--surface);font-size:14px}}th,td{{padding:.5rem;border-bottom:1px solid var(--grid);text-align:left;vertical-align:top}}
</style></head><body><main>
<h1>File watching in a big repo</h1>
<p>Run: <a href="{html.escape(run_url, quote=True)}">GitHub Actions</a> · commit <code>{html.escape(commit)}</code></p>
<p class="note"><strong>Read the watch counts before the CPU charts.</strong> Editors watch different
things: some watch every directory in the repository recursively, others only the folders visible in the explorer.
An editor that watches less does less work per storm but may also notice less (for example a change inside a
collapsed folder). The "Watches by area" column shows where each editor's inotify watches point.</p>
<p class="note">Each editor opens the same generated git repository with a fresh profile on its own GitHub-hosted runner
(Linux x86-64, Xvfb). Change storms are applied from outside the editor. <strong>Excess CPU</strong> is CPU time used by
the editor's processes from the start of a storm until they go quiet again, minus the editor's own idle rate measured
just before. It is the cost the editor pays to notice and process the changes. Values are medians of the valid trials.
Hosted runners are shared machines, so treat small differences as noise.</p>
{fixture_html}
{''.join(charts)}
<h2>All measurements</h2><div class="scroll"><table><thead>{head}</thead><tbody>{''.join(rows)}</tbody></table></div>
{failed_html}
<p><a href="report.json">report.json</a></p></main></body></html>
"""
    (output / "index.html").write_text(page)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "results/editors")
    parser.add_argument("--output", type=Path, default=ROOT / ".tmp/pages")
    parser.add_argument("--run-url", default="")
    parser.add_argument("--commit", default="")
    args = parser.parse_args()
    measured, failed = load_results(args.input)
    if not measured:
        raise SystemExit("no editor produced a valid trial")
    build_report(measured, failed, args.output, args.run_url, args.commit)
    print(f"Built report: {len(measured)} measured, {len(failed)} without valid trials")
    for item in failed:
        print(f"  {item['editor']['id']}: {item['reason'][:200]}")


if __name__ == "__main__":
    main()
