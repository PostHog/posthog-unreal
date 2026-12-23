#!/usr/bin/env python3
"""Apply exactly the release candidate prepared by the read-only job."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def _load_packaging(root: Path):
    spec = importlib.util.spec_from_file_location("package_plugin", root / "scripts/package-plugin.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def apply_candidate(
    patch: Path,
    source: str,
    digest: str,
    tree: str,
    version: str,
    root: Path = ROOT,
) -> None:
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    if revision != source:
        raise ValueError("Checkout does not match the release candidate source")
    if hashlib.sha256(patch.read_bytes()).hexdigest() != digest:
        raise ValueError("Release candidate patch checksum mismatch")
    subprocess.run(["git", "apply", "--index", str(patch.resolve())], cwd=root, check=True)
    actual_tree = subprocess.check_output(["git", "write-tree"], cwd=root, text=True).strip()
    if actual_tree != tree:
        raise ValueError("Applied tree does not match the release candidate")
    subprocess.run(["git", "diff", "--exit-code"], cwd=root, check=True)
    pkg = _load_packaging(root)
    if pkg.get_version(root) != version:
        raise ValueError("Applied version does not match the release candidate")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("patch", type=Path)
    parser.add_argument("--source", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--tree", required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    apply_candidate(args.patch, args.source, args.sha256, args.tree, args.version)


if __name__ == "__main__":
    main()
