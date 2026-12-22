"""Exercise candidate verification and approved commits without contacting GitHub."""
from __future__ import annotations

import base64
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BUMP = load_script("bump-version")
CANDIDATE = load_script("release-candidate")
COMMIT = load_script("commit-release")
PKG = load_script("package-plugin")


class ReleaseCandidateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="posthog-unreal-candidate-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        paths = (
            subprocess.check_output(
                ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                cwd=ROOT,
            )
            .decode("utf-8")
            .split("\0")
        )
        for name in filter(None, paths):
            source = ROOT / name
            if source.is_file():
                target = self.root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)

        changeset_dir = self.root / ".changeset"
        ledger = changeset_dir / "ledger.yaml"
        if ledger.exists():
            ledger.unlink()
        for intent in changeset_dir.glob("*.md"):
            if intent.name != "README.md":
                intent.unlink()

        metadata = json.loads((self.root / "package.json").read_text(encoding="utf-8"))
        metadata["version"] = "0.0.1"
        (self.root / "package.json").write_text(
            json.dumps(metadata, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        BUMP.bump_version(None, self.root)
        (self.root / ".changeset/ready.md").write_text(
            "---\n'posthog-unreal': patch\n---\n\nPending release\n",
            encoding="utf-8",
            newline="\n",
        )
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "user.name", "Release test")
        self.git("config", "user.email", "release@example.com")
        self.git("add", ".")
        self.git("-c", "commit.gpgsign=false", "commit", "-qm", "source")
        self.source = self.git("rev-parse", "HEAD")

        metadata = json.loads((self.root / "package.json").read_text(encoding="utf-8"))
        metadata["version"] = "0.0.2"
        (self.root / "package.json").write_text(
            json.dumps(metadata, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        BUMP.bump_version(None, self.root)
        (self.root / "CHANGELOG.md").write_text(
            "# Changelog\n\n## 0.0.2\n\n### Patch Changes\n\n- Pending release\n",
            encoding="utf-8",
            newline="\n",
        )
        (self.root / ".changeset/ready.md").unlink()
        (self.root / ".changeset/ledger.yaml").write_text(
            'posthog-unreal@0.0.2:\n  dir: ""\n  intents:\n    - ready\n',
            encoding="utf-8",
            newline="\n",
        )
        self.git(
            "add",
            "CHANGELOG.md",
            "package.json",
            ".changeset",
            "PostHog.uplugin",
            "Source/PostHog/Private/PostHogClient.cpp",
        )
        self.tree = self.git("write-tree")
        self.patch = self.root / "artifacts/release-candidate/release.patch"
        self.patch.parent.mkdir(parents=True)
        self.patch.write_bytes(subprocess.check_output(["git", "diff", "--cached", "--binary"], cwd=self.root))
        self.digest = hashlib.sha256(self.patch.read_bytes()).hexdigest()
        self.output = self.root / "artifacts/outputs"

        environment = patch.dict(
            os.environ,
            {
                "GH_REPO": "PostHog/posthog-unreal",
                "NEW_VERSION": "0.0.2",
                "EXPECTED_TREE_SHA": self.tree,
                "GITHUB_OUTPUT": str(self.output),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        self.remote = {
            "sha": self.source,
            "parents": [],
            "commit": {"tree": {"sha": "0" * 40}, "message": "source"},
        }
        self.requests = []
        self.real_run = subprocess.run

    def git(self, *args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def github(self, command, **kwargs):
        if command[0] != "gh":
            return self.real_run(command, **kwargs)
        self.requests.append((command, kwargs))
        if command == ["gh", "api", "repos/PostHog/posthog-unreal/commits/main"]:
            response = self.remote
        elif command == ["gh", "api", "graphql", "--input", "-"]:
            if self.remote["sha"] != self.source:
                raise subprocess.CalledProcessError(1, command, stderr="main moved")
            response = {"data": {"createCommitOnBranch": {"commit": {"oid": "a" * 40}}}}
        else:
            self.fail(f"Unexpected GitHub command: {command}")
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(response))

    def commit(self):
        with patch.object(COMMIT.subprocess, "run", side_effect=self.github):
            return COMMIT.commit_release(self.root)

    def existing_release(self):
        return {
            "sha": "b" * 40,
            "parents": [{"sha": self.source}],
            "commit": {
                "tree": {"sha": self.tree},
                "message": "chore: release 0.0.2 [version bump]",
                "verification": {"verified": True},
            },
        }

    def apply(self, **overrides):
        arguments = dict(
            patch=self.patch,
            source=self.source,
            digest=self.digest,
            tree=self.tree,
            version="0.0.2",
            root=self.root,
        )
        arguments.update(overrides)
        CANDIDATE.apply_candidate(**arguments)

    def restore_source(self):
        self.git("restore", "--source=HEAD", "--staged", "--worktree", "--", ".")
        self.git("clean", "-fd", "--", ".changeset")

    def test_apply_preserves_source_commit_and_reproduces_candidate_tree(self):
        self.restore_source()
        self.apply()
        self.assertEqual(self.git("rev-parse", "HEAD"), self.source)
        self.assertEqual(self.git("write-tree"), self.tree)
        self.assertEqual(PKG.get_version(self.root), "0.0.2")
        self.assertFalse((self.root / ".changeset/ready.md").exists())
        self.assertTrue((self.root / ".changeset/ledger.yaml").exists())

    def test_checkout_detached_approved_commit_over_applied_candidate_succeeds(self):
        # Simulate publish: approved commit has identical tree to staged candidate, then checkout --detach.
        release_sha = self.git("commit-tree", self.tree, "-p", self.source, "-m", "chore: release 0.0.2 [version bump]")
        self.git("checkout", "--detach", release_sha)
        self.assertEqual(self.git("rev-parse", "HEAD^{tree}"), self.tree)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(PKG.validate_tag("0.0.2", self.root), "0.0.2")

    def test_source_and_checksum_are_checked_before_applying(self):
        self.restore_source()
        for arguments in ({"source": "0" * 40}, {"digest": "0" * 64}):
            with (
                self.subTest(arguments=arguments),
                self.assertRaisesRegex(ValueError, "source|checksum"),
            ):
                self.apply(**arguments)
            self.assertEqual(self.git("status", "--porcelain"), "")

    def test_applied_tree_and_version_must_match_candidate(self):
        for arguments in ({"tree": "0" * 40}, {"version": "0.0.3"}):
            with self.subTest(arguments=arguments):
                self.restore_source()
                with self.assertRaisesRegex(ValueError, "tree|version"):
                    self.apply(**arguments)

    def test_commit_uses_verified_tree_and_expected_parent(self):
        self.commit()
        mutations = [request for command, request in self.requests if command[2] == "graphql"]
        self.assertEqual(len(mutations), 1)
        request = json.loads(mutations[0]["input"])["variables"]["input"]
        self.assertEqual(request["expectedHeadOid"], self.source)
        self.assertEqual(
            request["branch"],
            {"repositoryNameWithOwner": "PostHog/posthog-unreal", "branchName": "main"},
        )
        changes = request["fileChanges"]
        self.assertEqual(changes["deletions"], [{"path": ".changeset/ready.md"}])
        additions = {
            entry["path"]: base64.b64decode(entry["contents"])
            for entry in changes["additions"]
        }
        self.assertEqual(
            set(additions),
            {
                "CHANGELOG.md",
                "package.json",
                ".changeset/ledger.yaml",
                "PostHog.uplugin",
                "Source/PostHog/Private/PostHogClient.cpp",
            },
        )
        self.assertEqual(additions["package.json"], (self.root / "package.json").read_bytes())
        self.assertEqual(self.output.read_text(encoding="utf-8"), "sha=" + "a" * 40 + "\n")

    def test_unverified_tree_is_rejected_before_contacting_github(self):
        with patch.dict(os.environ, EXPECTED_TREE_SHA="0" * 40):
            with self.assertRaisesRegex(ValueError, "tree"):
                self.commit()
        self.assertEqual(self.requests, [])
        self.assertFalse(self.output.exists())

    def test_unexpected_staged_path_or_readme_deletion_is_rejected(self):
        (self.root / "README.md").write_text("tampered\n", encoding="utf-8", newline="\n")
        self.git("add", "README.md")
        tampered_tree = self.git("write-tree")
        with patch.dict(os.environ, EXPECTED_TREE_SHA=tampered_tree):
            with self.assertRaisesRegex(ValueError, "Unexpected release change: README.md"):
                self.commit()
        self.assertEqual(self.requests, [])

        self.restore_source()
        self.apply()
        (self.root / ".changeset/README.md").unlink()
        self.git("add", ".changeset/README.md")
        readme_deleted_tree = self.git("write-tree")
        with patch.dict(os.environ, EXPECTED_TREE_SHA=readme_deleted_tree):
            with self.assertRaisesRegex(ValueError, "Unexpected release change: .changeset/README.md"):
                self.commit()
        self.assertEqual(self.requests, [])

    def test_stale_main_is_rejected_without_a_mutation(self):
        self.remote["sha"] = "c" * 40
        with self.assertRaisesRegex(ValueError, "main moved"):
            self.commit()
        self.assertFalse(any(command[2] == "graphql" for command, _ in self.requests))
        self.assertFalse(self.output.exists())

    def test_retry_reuses_the_signed_release_commit(self):
        self.remote = self.existing_release()
        self.commit()
        self.assertFalse(any(command[2] == "graphql" for command, _ in self.requests))
        self.assertEqual(self.output.read_text(encoding="utf-8"), "sha=" + "b" * 40 + "\n")

    def test_retry_rejects_a_different_or_unsigned_commit(self):
        for field in ("parent", "tree", "message", "signature"):
            with self.subTest(field=field):
                self.remote = copy.deepcopy(self.existing_release())
                if field == "parent":
                    self.remote["parents"][0]["sha"] = "c" * 40
                elif field == "tree":
                    self.remote["commit"]["tree"]["sha"] = "c" * 40
                elif field == "message":
                    self.remote["commit"]["message"] = "other release"
                else:
                    self.remote["commit"]["verification"]["verified"] = False
                with self.assertRaisesRegex(ValueError, "main moved"):
                    self.commit()
                self.assertFalse(self.output.exists())

    def test_subsequent_release_updating_existing_ledger_succeeds(self):
        self.restore_source()
        (self.root / ".changeset/ledger.yaml").write_text(
            'posthog-unreal@0.0.1:\n  dir: ""\n  intents:\n    - initial\n',
            encoding="utf-8",
            newline="\n",
        )
        self.git("add", ".changeset/ledger.yaml")
        self.git("-c", "commit.gpgsign=false", "commit", "-qm", "previous release with ledger")
        self.source = self.git("rev-parse", "HEAD")
        self.remote["sha"] = self.source

        metadata = json.loads((self.root / "package.json").read_text(encoding="utf-8"))
        metadata["version"] = "0.0.2"
        (self.root / "package.json").write_text(
            json.dumps(metadata, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        BUMP.bump_version(None, self.root)
        (self.root / "CHANGELOG.md").write_text(
            "# Changelog\n\n## 0.0.2\n\n### Patch Changes\n\n- Pending release\n",
            encoding="utf-8",
            newline="\n",
        )
        (self.root / ".changeset/ready.md").unlink()
        (self.root / ".changeset/ledger.yaml").write_text(
            'posthog-unreal@0.0.1:\n  dir: ""\n  intents:\n    - initial\n'
            'posthog-unreal@0.0.2:\n  dir: ""\n  intents:\n    - ready\n',
            encoding="utf-8",
            newline="\n",
        )
        self.git(
            "add",
            "CHANGELOG.md",
            "package.json",
            ".changeset",
            "PostHog.uplugin",
            "Source/PostHog/Private/PostHogClient.cpp",
        )
        self.tree = self.git("write-tree")
        self.patch.write_bytes(subprocess.check_output(["git", "diff", "--cached", "--binary"], cwd=self.root))
        self.digest = hashlib.sha256(self.patch.read_bytes()).hexdigest()

        self.restore_source()
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertTrue((self.root / ".changeset/ledger.yaml").exists())
        self.apply()
        self.assertEqual(self.git("write-tree"), self.tree)
        with patch.dict(os.environ, EXPECTED_TREE_SHA=self.tree):
            self.commit()
        mutations = [request for command, request in self.requests if command[2] == "graphql"]
        self.assertEqual(len(mutations), 1)
        changes = json.loads(mutations[0]["input"])["variables"]["input"]["fileChanges"]
        self.assertEqual(changes["deletions"], [{"path": ".changeset/ready.md"}])
        addition_paths = {entry["path"] for entry in changes["additions"]}
        self.assertIn(".changeset/ledger.yaml", addition_paths)

    def test_commit_preserves_deleted_intent_when_similar_to_new_ledger(self):
        self.restore_source()
        (self.root / ".changeset/ready.md").unlink()
        (self.root / ".changeset/ledger-init.md").write_text(
            "---\n'posthog-unreal': patch\n---\n\n"
            'posthog-unreal@0.0.2:\n  dir: ""\n  intents:\n    - ledger-init\n',
            encoding="utf-8",
            newline="\n",
        )
        self.git("add", ".changeset")
        self.git("-c", "commit.gpgsign=false", "commit", "-qm", "intent matching ledger")
        self.source = self.git("rev-parse", "HEAD")
        self.remote["sha"] = self.source

        (self.root / ".changeset/ledger-init.md").unlink()
        (self.root / ".changeset/ledger.yaml").write_text(
            'posthog-unreal@0.0.2:\n  dir: ""\n  intents:\n    - ledger-init\n',
            encoding="utf-8",
            newline="\n",
        )
        self.git("add", ".changeset")
        tree = self.git("write-tree")
        with patch.dict(os.environ, EXPECTED_TREE_SHA=tree):
            self.commit()
        mutations = [request for command, request in self.requests if command[2] == "graphql"]
        self.assertEqual(len(mutations), 1)
        changes = json.loads(mutations[0]["input"])["variables"]["input"]["fileChanges"]
        self.assertEqual(changes["deletions"], [{"path": ".changeset/ledger-init.md"}])
        self.assertEqual([entry["path"] for entry in changes["additions"]], [".changeset/ledger.yaml"])

    def test_allowlisted_file_deletion_is_rejected_before_contacting_github(self):
        (self.root / "CHANGELOG.md").unlink()
        self.git("add", "CHANGELOG.md")
        changelog_deleted_tree = self.git("write-tree")
        with patch.dict(os.environ, EXPECTED_TREE_SHA=changelog_deleted_tree):
            with self.assertRaisesRegex(ValueError, r"Unexpected release change: CHANGELOG\.md"):
                self.commit()
        self.assertEqual(self.requests, [])
        self.assertFalse(self.output.exists())

        self.restore_source()
        (self.root / ".changeset/ledger.yaml").write_text(
            'posthog-unreal@0.0.1:\n  dir: ""\n  intents:\n    - initial\n',
            encoding="utf-8",
            newline="\n",
        )
        self.git("add", ".changeset/ledger.yaml")
        self.git("-c", "commit.gpgsign=false", "commit", "-qm", "commit ledger")
        self.source = self.git("rev-parse", "HEAD")
        self.remote["sha"] = self.source

        (self.root / ".changeset/ledger.yaml").unlink()
        self.git("add", ".changeset/ledger.yaml")
        ledger_deleted_tree = self.git("write-tree")
        with patch.dict(os.environ, EXPECTED_TREE_SHA=ledger_deleted_tree):
            with self.assertRaisesRegex(ValueError, r"Unexpected release change: \.changeset/ledger\.yaml"):
                self.commit()
        self.assertEqual(self.requests, [])
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
