"""Generate the deterministic big git repository used by every trial.

Layout (defaults):
  src/pkg-NN/mod-NN/file-NNN.ts   20,000 tracked source files in 1,000 directories
  node_modules/dep-NNN/...        60,000 gitignored dependency files
Branch ``feature`` differs from ``main`` in 10,000 tracked files: 5,000 are
modified, 2,500 deleted and 2,500 added in new directories.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = ROOT / ".tmp/fixture/fwbench-repo"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "fwbench", "GIT_AUTHOR_EMAIL": "fwbench@example.invalid",
    "GIT_COMMITTER_NAME": "fwbench", "GIT_COMMITTER_EMAIL": "fwbench@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
}


def content(seed: str, lines: int = 12) -> str:
    """Deterministic, compressible-but-not-trivial TypeScript-like text."""
    digest = hashlib.sha256(seed.encode()).hexdigest()
    body = [f"export const value{index} = '{digest[index % 48:index % 48 + 16]}'" for index in range(lines)]
    return f"// {seed}\n" + "\n".join(body) + "\n"


def source_paths(packages: int, modules: int, files: int) -> list[str]:
    return [f"src/pkg-{p:02d}/mod-{m:02d}/file-{f:03d}.ts"
            for p in range(packages) for m in range(modules) for f in range(files)]


def dependency_paths(count: int, per_package: int) -> list[str]:
    paths = []
    for package in range(count // per_package):
        for index in range(per_package):
            folder = ("lib", "dist", "types")[index % 3]
            paths.append(f"node_modules/dep-{package:03d}/{folder}/part-{index // 3:03d}.js")
    return paths


def feature_changes(sources: list[str], changed: int) -> tuple[list[str], list[str], list[str]]:
    """Split ``changed`` into modified, deleted and added paths (2:1:1)."""
    modified_count, deleted_count = changed // 2, changed // 4
    added_count = changed - modified_count - deleted_count
    # Spread changes across the tree instead of clustering them in one package.
    stride = max(1, len(sources) // (modified_count + deleted_count))
    picked = sources[::stride][:modified_count + deleted_count]
    if len(picked) < modified_count + deleted_count:
        raise ValueError("not enough source files for the requested change count")
    added = [f"src/feature-{index // 50:03d}/added-{index % 50:02d}.ts" for index in range(added_count)]
    return picked[:modified_count], picked[modified_count:], added


def write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "core.fsmonitor=false", *args], cwd=root, check=True,
                   env={**os.environ, **GIT_ENV}, stdout=subprocess.DEVNULL)


def generate(path: Path, packages: int, modules: int, files: int,
             dependencies: int, per_package: int, changed: int) -> dict:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    sources = source_paths(packages, modules, files)
    for relative in sources:
        write(path, relative, content(relative))
    write(path, ".gitignore", "node_modules/\n")
    write(path, "package.json", json.dumps({"name": "fwbench-repo", "private": True}, indent=2) + "\n")
    deps = dependency_paths(dependencies, per_package)
    for relative in deps:
        write(path, relative, content(relative, lines=20))
    git(path, "init", "-q", "-b", "main")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "main")
    git(path, "checkout", "-q", "-b", "feature")
    modified, deleted, added = feature_changes(sources, changed)
    for relative in modified:
        write(path, relative, content(relative + "#feature"))
    for relative in deleted:
        (path / relative).unlink()
    for relative in added:
        write(path, relative, content(relative))
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "feature")
    git(path, "checkout", "-q", "main")
    manifest = {
        "path": str(path), "trackedFiles": len(sources) + 2, "ignoredFiles": len(deps),
        "featureModified": len(modified), "featureDeleted": len(deleted), "featureAdded": len(added),
        "directories": sum(1 for _ in path.rglob("*") if _.is_dir() and ".git" not in _.parts),
    }
    (path.parent / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def reset(path: Path) -> None:
    """Return the repository to a clean ``main`` without touching ignored files."""
    git(path, "checkout", "-q", "-f", "main")
    git(path, "clean", "-q", "-fd")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--path", type=Path, default=DEFAULT_PATH)
    parser.add_argument("--packages", type=int, default=40)
    parser.add_argument("--modules", type=int, default=25)
    parser.add_argument("--files", type=int, default=20)
    parser.add_argument("--dependencies", type=int, default=60_000)
    parser.add_argument("--per-package", type=int, default=200)
    parser.add_argument("--changed", type=int, default=10_000)
    args = parser.parse_args()
    manifest = generate(args.path, args.packages, args.modules, args.files,
                        args.dependencies, args.per_package, args.changed)
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
