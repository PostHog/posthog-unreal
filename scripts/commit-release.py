#!/usr/bin/env python3
"""Create a signed release commit using GitHub's expected-parent check."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]

ALLOWED_PATHS = {
    "CHANGELOG.md",
    "package.json",
    ".changeset/ledger.yaml",
    "PostHog.uplugin",
    "Source/PostHog/Private/PostHogClient.cpp",
}


def commit_release(root: Path = ROOT) -> str:
    expected_tree = os.environ["EXPECTED_TREE_SHA"]
    tree = subprocess.check_output(["git", "write-tree"], cwd=root, text=True).strip()
    if tree != expected_tree:
        raise ValueError("Staged tree does not match the verified release candidate")
    subprocess.run(["git", "diff", "--exit-code"], cwd=root, check=True)
    paths = (
        subprocess.check_output(["git", "diff", "--cached", "--no-renames", "--name-only", "-z"], cwd=root)
        .decode("utf-8")
        .split("\0")
    )
    additions, deletions = [], []
    for rel_path in filter(None, paths):
        rel = Path(rel_path)
        full = root / rel
        if full.is_symlink():
            raise ValueError(f"Unexpected symlink in release change: {rel_path}")
        consumed_intent = (
            rel.parent == Path(".changeset")
            and rel.suffix == ".md"
            and rel.name != "README.md"
            and not full.exists()
        )
        allowed_update = rel_path in ALLOWED_PATHS and full.is_file()
        if not allowed_update and not consumed_intent:
            raise ValueError(f"Unexpected release change: {rel_path}")
        if allowed_update:
            additions.append(
                {
                    "path": rel_path,
                    "contents": base64.b64encode(full.read_bytes()).decode("ascii"),
                }
            )
        else:
            deletions.append({"path": rel_path})
    if not additions and not deletions:
        raise ValueError("No staged release changes to commit")

    source = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    message = f"chore: release {os.environ['NEW_VERSION']} [version bump]"
    remote = json.loads(
        subprocess.run(
            ["gh", "api", f"repos/{os.environ['GH_REPO']}/commits/main"],
            cwd=root,
            text=True,
            stdout=subprocess.PIPE,
            check=True,
        ).stdout
    )
    request = {
        "query": "mutation($input: CreateCommitOnBranchInput!) { createCommitOnBranch(input: $input) { commit { oid } } }",
        "variables": {
            "input": {
                "branch": {
                    "repositoryNameWithOwner": os.environ["GH_REPO"],
                    "branchName": "main",
                },
                "expectedHeadOid": source,
                "message": {"headline": message},
                "fileChanges": {"additions": additions, "deletions": deletions},
            }
        },
    }
    if remote["sha"] == source:
        result = subprocess.run(
            ["gh", "api", "graphql", "--input", "-"],
            cwd=root,
            input=json.dumps(request),
            text=True,
            stdout=subprocess.PIPE,
            check=True,
        )
        response = json.loads(result.stdout)
        if response.get("errors"):
            raise RuntimeError(response["errors"])
        sha = response["data"]["createCommitOnBranch"]["commit"]["oid"]
    elif (
        [parent["sha"] for parent in remote.get("parents", [])] == [source]
        and remote["commit"]["tree"]["sha"] == expected_tree
        and remote["commit"]["message"] == message
        and (remote["commit"].get("verification") or {}).get("verified") is True
    ):
        sha = remote["sha"]
    else:
        raise ValueError("main moved since candidate preparation; prepare a new candidate")

    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"sha={sha}\n")
    print(f"Created release commit {sha}")
    return sha


def main() -> None:
    commit_release()


if __name__ == "__main__":
    main()
