import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

import fixture
import report


class FixtureTest(unittest.TestCase):
    def test_small_fixture_is_deterministic_and_has_two_branches(self):
        with tempfile.TemporaryDirectory() as directory:
            heads = []
            for name in ("one", "two"):
                path = Path(directory) / name
                manifest = fixture.generate(path, packages=2, modules=3, files=4,
                                            dependencies=30, per_package=10, changed=8)
                self.assertEqual(manifest["trackedFiles"], 2 * 3 * 4 + 2)
                self.assertEqual(manifest["ignoredFiles"], 30)
                self.assertEqual((manifest["featureModified"], manifest["featureDeleted"],
                                  manifest["featureAdded"]), (4, 2, 2))
                heads.append(subprocess.run(["git", "rev-parse", "main", "feature"], cwd=path,
                                            capture_output=True, text=True, check=True).stdout)
                changed = subprocess.run(["git", "diff", "--name-only", "main", "feature"], cwd=path,
                                         capture_output=True, text=True, check=True).stdout.split()
                self.assertEqual(len(changed), 8)
                self.assertTrue((path / "node_modules").is_dir())
                (path / "src/new.ts").write_text("x")
                fixture.reset(path)
                self.assertFalse((path / "src/new.ts").exists())
                self.assertTrue((path / "node_modules").is_dir())
            self.assertEqual(heads[0], heads[1])

    def test_too_many_changes_are_rejected(self):
        with self.assertRaises(ValueError):
            fixture.feature_changes(["a", "b"], 100)


def trial(valid=True):
    if not valid:
        return {"valid": False, "error": "no window"}
    return {
        "valid": True,
        "initial": {"readiness": "window-title", "readyMs": 1000, "settledMs": 5000, "timedOut": False,
                    "cpuMs": 3000, "pssKiB": 204800, "processes": 5,
                    "inotifyWatches": 1200, "fanotifyMarks": 0, "watcherInstances": 1},
        "storms": [{"id": sid, "description": sid, "actionMs": 800, "baselineCpuPercent": 1,
                    "quietThresholdPercent": 5, "cpuMs": 2500, "excessCpuMs": 2400,
                    "settleAfterActionMs": 1500, "timedOut": False, "peakPssKiB": 307200}
                   for sid in report.STORM_IDS],
    }


class ReportTest(unittest.TestCase):
    def write(self, root, editor_id, trials):
        directory = root / f"file-watching-{editor_id}"
        directory.mkdir(parents=True)
        editor = next(e for e in report.EDITORS if e["id"] == editor_id)
        (directory / "results.json").write_text(json.dumps({"editor": editor, "trials": trials}))

    def test_failed_and_missing_editors_are_listed_not_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "in"
            self.write(root, "lvce", [trial(), trial(valid=False)])
            self.write(root, "vscode", [trial(valid=False)])
            measured, failed = report.load_results(root)
            self.assertEqual([m["editor"]["id"] for m in measured], ["lvce"])
            failed_ids = {f["editor"]["id"] for f in failed}
            self.assertIn("vscode", failed_ids)
            self.assertIn("zed", failed_ids)
            out = Path(directory) / "out"
            report.build_report(measured, failed, out, "https://example.invalid/run", "abc")
            data = json.loads((out / "report.json").read_text())
            self.assertEqual(data["editors"][0]["validTrials"], 1)
            self.assertEqual(data["editors"][0]["totalTrials"], 2)
            self.assertEqual(data["editors"][0]["storms"]["checkout"]["excessCpuMs"], 2400)
            page = (out / "index.html").read_text()
            self.assertIn("no window", page)
            self.assertIn("LVCE Editor", page)

    def test_malformed_trial_is_rejected(self):
        broken = trial()
        broken["storms"] = broken["storms"][:2]
        with self.assertRaises(ValueError):
            report.validate_trial(broken)


if __name__ == "__main__":
    unittest.main()
