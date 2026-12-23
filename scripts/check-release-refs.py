#!/usr/bin/env python3
"""Verify release tag and GitHub Release state before publishing or resuming."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
VERSION_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*)?$"
)


def _gh_api_optional(endpoint: str, root: Path) -> tuple[bool, dict | None]:
    result = subprocess.run(
        ["gh", "api", endpoint],
        cwd=root,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode == 0:
        return True, json.loads(result.stdout)
    combined = f"{result.stdout}\n{result.stderr}"
    if "HTTP 404" in combined:
        return False, None
    raise RuntimeError(f"Could not check release ref {endpoint}: {combined.strip()}")


def check_release_refs(
    repository: str,
    version: str,
    resume_commit: str | None = None,
    root: Path = ROOT,
) -> dict[str, str]:
    if not REPO_RE.fullmatch(repository):
        raise ValueError("Invalid repository")
    if not VERSION_RE.fullmatch(version):
        raise ValueError("Invalid release version")
    if resume_commit is not None and not SHA_RE.fullmatch(resume_commit):
        raise ValueError("Invalid resume commit SHA")

    tag_exists, tag_data = _gh_api_optional(f"repos/{repository}/git/ref/tags/{version}", root)
    release_exists, release_data = _gh_api_optional(f"repos/{repository}/releases/tags/{version}", root)

    if resume_commit is None:
        if tag_exists:
            raise ValueError(f"Release tag already exists: {repository}@{version}")
        if release_exists:
            raise ValueError(f"Release already exists: {repository}@{version}")
        return {"tag": "missing", "release": "missing"}

    tag_state = "missing"
    if tag_exists:
        obj = (tag_data or {}).get("object") or {}
        if obj.get("type") != "commit" or obj.get("sha") != resume_commit:
            raise ValueError(
                f"Release tag {repository}@{version} points to {obj.get('type')} {obj.get('sha')}, "
                f"expected commit {resume_commit}"
            )
        tag_state = "present"

    if release_exists:
        draft = (release_data or {}).get("draft")
        if draft is False and tag_state == "present":
            raise ValueError(f"Release {repository}@{version} is already published")
        raise ValueError(f"Release {repository}@{version} exists in an unexpected state (draft={draft}); inspect manually")

    return {"tag": tag_state, "release": "missing"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--resume-commit")
    args = parser.parse_args()
    states = check_release_refs(args.repository, args.version, resume_commit=args.resume_commit)
    for key, value in states.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
