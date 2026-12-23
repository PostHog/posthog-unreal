#!/usr/bin/env python3
"""Find and verify the signed version commit an approved release created on main."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
VERSION_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*)?$"
)


def find_version_commit(
    repository: str,
    source: str,
    patch: Path,
    expected_tree: str,
    version: str,
    ref: str = "HEAD",
    root: Path = ROOT,
) -> str:
    if not REPO_RE.fullmatch(repository):
        raise ValueError("Invalid repository")
    if not SHA_RE.fullmatch(source):
        raise ValueError("Invalid source commit SHA")
    if not SHA_RE.fullmatch(expected_tree):
        raise ValueError("Invalid expected tree SHA")
    if not VERSION_RE.fullmatch(version):
        raise ValueError("Invalid release version")

    rev_list = subprocess.check_output(
        ["git", "rev-list", "--first-parent", "--parents", ref],
        cwd=root,
        text=True,
    )
    matches = []
    for line in rev_list.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == source:
            matches.append(parts[0])
    if len(matches) != 1 or not SHA_RE.fullmatch(matches[0]):
        raise ValueError(f"No single version commit follows {source} on {ref}")
    commit = matches[0]

    with tempfile.TemporaryDirectory(prefix="posthog-unreal-index-") as temp_dir:
        env = os.environ.copy()
        env["GIT_INDEX_FILE"] = str(Path(temp_dir) / "index")
        subprocess.run(["git", "read-tree", source], cwd=root, env=env, check=True)
        subprocess.run(["git", "apply", "--cached", str(patch.resolve())], cwd=root, env=env, check=True)
        reconstructed_tree = subprocess.check_output(["git", "write-tree"], cwd=root, env=env, text=True).strip()

    commit_tree = subprocess.check_output(["git", "rev-parse", f"{commit}^{{tree}}"], cwd=root, text=True).strip()
    if reconstructed_tree != expected_tree or commit_tree != expected_tree:
        raise ValueError(f"Version commit {commit} does not match the approved candidate tree")

    remote = json.loads(
        subprocess.run(
            ["gh", "api", f"repos/{repository}/commits/{commit}"],
            cwd=root,
            text=True,
            stdout=subprocess.PIPE,
            check=True,
        ).stdout
    )
    verified = (remote.get("commit", {}).get("verification") or {}).get("verified") is True
    author = remote.get("author") or {}
    author_type = author.get("type")
    author_login = author.get("login") or ""
    expected_message = f"chore: release {version} [version bump] [skip ci]"
    if (
        remote.get("sha") != commit
        or [parent["sha"] for parent in remote.get("parents", [])] != [source]
        or remote.get("commit", {}).get("tree", {}).get("sha") != expected_tree
        or remote.get("commit", {}).get("message") != expected_message
    ):
        raise ValueError(f"Version commit {commit} metadata does not match the approved candidate")
    if not verified or author_type != "Bot" or not author_login.endswith("[bot]"):
        raise ValueError(
            f"Version commit {commit} must be GitHub-verified and authored by a GitHub App "
            f"(got {verified} {author_type} {author_login})"
        )
    return commit


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--patch", type=Path, required=True)
    parser.add_argument("--tree", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--ref", default="HEAD")
    args = parser.parse_args()
    print(
        find_version_commit(
            repository=args.repository,
            source=args.source,
            patch=args.patch,
            expected_tree=args.tree,
            version=args.version,
            ref=args.ref,
        )
    )


if __name__ == "__main__":
    main()
