#!/usr/bin/env python3
"""Create a signed release commit using GitHub's expected-parent check."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SHA_RE = re.compile(r"^[0-9a-f]{40}$")

ALLOWED_PATHS = {
    "CHANGELOG.md",
    "package.json",
    ".changeset/ledger.yaml",
    "PostHog.uplugin",
    "Source/PostHog/Private/PostHogClient.cpp",
}


def _fetch_main_commit(repo: str, root: Path) -> dict:
    return json.loads(
        subprocess.run(
            ["gh", "api", f"repos/{repo}/commits/main"],
            cwd=root,
            text=True,
            stdout=subprocess.PIPE,
            check=True,
        ).stdout
    )


def _landed_commit(repo: str, source: str, expected_tree: str, message: str, root: Path) -> str:
    """Return the commit an ambiguously failed mutation landed, or explain why it did not.

    Accepts only a GitHub-verified single-parent child of source whose tree and message
    match the approved release candidate. Never issues the mutation again.
    """
    remote = _fetch_main_commit(repo, root)
    head = remote.get("sha", "")
    if head == source:
        raise ValueError("destination branch did not move")
    if not SHA_RE.fullmatch(head):
        raise ValueError("invalid destination head")
    if [parent["sha"] for parent in remote.get("parents", [])] != [source]:
        raise ValueError(f"destination head {head} is not a direct child of {source}")
    if remote.get("commit", {}).get("tree", {}).get("sha") != expected_tree:
        raise ValueError(f"destination head {head} tree does not match the approved candidate")
    if remote.get("commit", {}).get("message") != message:
        raise ValueError(f"destination head {head} message does not match the approved candidate")
    if (remote.get("commit", {}).get("verification") or {}).get("verified") is not True:
        raise ValueError(f"destination head {head} has no verified signature")
    return head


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

    repo = os.environ["GH_REPO"]
    source = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    message = f"chore: release {os.environ['NEW_VERSION']} [version bump] [skip ci]"
    remote = _fetch_main_commit(repo, root)
    if remote["sha"] != source:
        raise ValueError("main moved since candidate preparation; prepare a new candidate")

    request = {
        "query": "mutation($input: CreateCommitOnBranchInput!) { createCommitOnBranch(input: $input) { commit { oid } } }",
        "variables": {
            "input": {
                "branch": {
                    "repositoryNameWithOwner": repo,
                    "branchName": "main",
                },
                "expectedHeadOid": source,
                "message": {"headline": message},
                "fileChanges": {"additions": additions, "deletions": deletions},
            }
        },
    }
    try:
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
    except (subprocess.CalledProcessError, RuntimeError, ValueError, KeyError, TypeError) as error:
        # A gateway error can be returned after GitHub already applied the commit.
        try:
            sha = _landed_commit(repo, source, expected_tree, message, root)
        except Exception as reconciliation:
            raise RuntimeError(f"{error!r}; reconciliation: {reconciliation}") from error
        print(f"Commit request failed ({error!r}) but GitHub applied it as {sha}", file=sys.stderr)

    if not SHA_RE.fullmatch(sha):
        raise ValueError("Invalid commit returned by GitHub")

    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"sha={sha}\n")
    print(f"Created release commit {sha}")
    return sha


def main() -> None:
    commit_release()


if __name__ == "__main__":
    main()
