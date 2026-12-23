from __future__ import annotations

import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PKG = load_script("package-plugin")
BUMP = load_script("bump-version")


def make_fake_repo(base: Path, version: str = "0.0.1", int_version: int = 1) -> None:
    base.mkdir(parents=True, exist_ok=True)
    (base / "PostHog.uplugin").write_text(
        json.dumps({"FileVersion": 3, "Version": int_version, "VersionName": version}, indent=2) + "\n",
        encoding="utf-8",
    )
    (base / "package.json").write_text(
        json.dumps({"name": "posthog-unreal", "version": version, "private": True}, indent=2) + "\n",
        encoding="utf-8",
    )
    (base / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    (base / "LICENSE").write_text("MIT License\n", encoding="utf-8")
    (base / "Source/PostHog/Private").mkdir(parents=True)
    (base / "Source/PostHog/Private/PostHogClient.cpp").write_text(
        f'posthog_stateful_config_set_sdk_identity(NativeCfg, "posthog-unreal", "{version}");\n',
        encoding="utf-8",
    )
    (base / "Source/PostHog/PostHog.Build.cs").write_text("// build\n", encoding="utf-8")
    (base / "Source/PostHogAnalytics/Public").mkdir(parents=True)
    (base / "Source/PostHogAnalytics/PostHogAnalytics.Build.cs").write_text("// analytics\n", encoding="utf-8")
    (base / "Source/PostHogAnalytics/Public/PostHogAnalyticsModule.h").write_text("#pragma once\n", encoding="utf-8")
    (base / "Source/ThirdParty/PostHogRust/include").mkdir(parents=True)
    (base / "Source/ThirdParty/PostHogRust/include/posthog.h").write_text("#pragma once\n", encoding="utf-8")
    (base / "Source/ThirdParty/PostHogRust/PostHogRust.Build.cs").write_text("// rust\n", encoding="utf-8")


def make_fake_ffi_archive(
    dest_dir: Path,
    target: str,
    *,
    header: bytes = b"#pragma once\n",
    notices: bytes | None = b"Third-party notices\n",
    include_rust_copyright: bool = True,
    include_rust_licenses: bool = True,
    extra_entries: dict[str, bytes] | None = None,
    symlink_entry: tuple[str, str] | None = None,
) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    root = f"posthog-rs-ffi-0.3.0-{target}"
    library = PKG.TARGETS[target]
    entries: dict[str, bytes] = {
        f"{root}/include/posthog.h": header,
        f"{root}/lib/{library}": f"lib-{target}".encode("utf-8"),
    }
    if notices is not None:
        entries[f"{root}/THIRD_PARTY_NOTICES.txt"] = notices
    if include_rust_copyright:
        entries[f"{root}/rust-notices/COPYRIGHT-library.html"] = b"Rust std copyright\n"
    if include_rust_licenses:
        entries[f"{root}/rust-notices/licenses/Apache-2.0.txt"] = b"Apache-2.0\n"
        entries[f"{root}/rust-notices/licenses/MIT.txt"] = b"MIT\n"
    if extra_entries:
        entries.update(extra_entries)

    if target.endswith("windows-msvc"):
        archive = dest_dir / f"{root}.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, data in sorted(entries.items()):
                zf.writestr(name, data)
            if symlink_entry is not None:
                info = zipfile.ZipInfo(symlink_entry[0])
                info.external_attr = (0o120777 << 16)
                zf.writestr(info, symlink_entry[1])
        return archive

    archive = dest_dir / f"{root}.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        for name, data in sorted(entries.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        if symlink_entry is not None:
            info = tarfile.TarInfo(symlink_entry[0])
            info.type = tarfile.SYMTYPE
            info.linkname = symlink_entry[1]
            tf.addfile(info)
    return archive


class PackagePluginTests(unittest.TestCase):
    def test_repo_versions_match(self):
        version = PKG.get_version(ROOT)
        self.assertRegex(version, PKG.VERSION_PATTERN)

    def test_bump_version_updates_all_declarations(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            make_fake_repo(repo, version="0.0.1", int_version=1)
            self.assertEqual(BUMP.bump_version("0.1.0-alpha.1", repo), "0.1.0-alpha.1")
            descriptor = json.loads((repo / "PostHog.uplugin").read_text(encoding="utf-8"))
            self.assertEqual(descriptor["VersionName"], "0.1.0-alpha.1")
            self.assertEqual(descriptor["Version"], 2)
            self.assertEqual(PKG.get_version(repo), "0.1.0-alpha.1")

            # Idempotent when bumping to the same version.
            self.assertEqual(BUMP.bump_version("0.1.0-alpha.1", repo), "0.1.0-alpha.1")
            descriptor = json.loads((repo / "PostHog.uplugin").read_text(encoding="utf-8"))
            self.assertEqual(descriptor["Version"], 2)

            # Calling without an explicit version syncs from package.json (used after pnpm version -r).
            (repo / "package.json").write_text(
                json.dumps({"name": "posthog-unreal", "version": "0.1.0", "private": True}, indent=2) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(BUMP.bump_version(None, repo), "0.1.0")
            descriptor = json.loads((repo / "PostHog.uplugin").read_text(encoding="utf-8"))
            self.assertEqual(descriptor["VersionName"], "0.1.0")
            self.assertEqual(descriptor["Version"], 3)
            self.assertEqual(PKG.get_version(repo), "0.1.0")

    def test_version_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            make_fake_repo(repo, version="0.0.1")
            (repo / "Source/PostHog/Private/PostHogClient.cpp").write_text(
                'posthog_stateful_config_set_sdk_identity(NativeCfg, "posthog-unreal", "9.9.9");\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "PostHogClient.cpp"):
                PKG.get_version(repo)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            make_fake_repo(repo, version="0.0.1")
            (repo / "package.json").write_text(
                json.dumps({"name": "posthog-unreal", "version": "9.9.9", "private": True}, indent=2) + "\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "package.json"):
                PKG.get_version(repo)

    def test_stage_and_package_produces_deterministic_drop_in_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            make_fake_repo(repo, version="0.2.0")

            archives_dir = base / "archives"
            native_dir = base / "native"
            for target in PKG.TARGETS:
                archive = make_fake_ffi_archive(archives_dir, target)
                digest = PKG.sha256_file(archive)
                PKG.stage_from_archive(repo, target, archive, native_dir, expected_sha256=digest)

            out1 = base / "out1"
            out2 = base / "out2"
            zip1 = PKG.package_plugin(repo, native_dir, out1)
            zip2 = PKG.package_plugin(repo, native_dir, out2)

            self.assertEqual(zip1.name, "posthog-unreal-0.2.0.zip")
            self.assertEqual(zip1.read_bytes(), zip2.read_bytes())

            sums = (out1 / "SHA256SUMS").read_text(encoding="utf-8")
            expected_hash = hashlib.sha256(zip1.read_bytes()).hexdigest()
            self.assertEqual(sums, f"{expected_hash}  posthog-unreal-0.2.0.zip\n")

            with zipfile.ZipFile(zip1) as zf:
                names = set(zf.namelist())
            self.assertIn("PostHog/PostHog.uplugin", names)
            self.assertIn("PostHog/LICENSE", names)
            self.assertIn("PostHog/README.md", names)
            self.assertIn("PostHog/CHANGELOG.md", names)
            self.assertIn("PostHog/THIRD_PARTY_NOTICES.txt", names)
            self.assertIn("PostHog/Source/ThirdParty/PostHogRust/include/posthog.h", names)
            self.assertIn("PostHog/Source/ThirdParty/PostHogRust/PostHogRust.Build.cs", names)
            for target, lib in PKG.TARGETS.items():
                self.assertIn(f"PostHog/Source/ThirdParty/PostHogRust/lib/{target}/{lib}", names)
                self.assertIn(f"PostHog/ThirdPartyNotices/{target}.txt", names)
                self.assertIn(f"PostHog/RustNotices/{target}/COPYRIGHT-library.html", names)
                self.assertIn(f"PostHog/RustNotices/{target}/licenses/Apache-2.0.txt", names)
                self.assertIn(f"PostHog/RustNotices/{target}/licenses/MIT.txt", names)

    def test_stage_rejects_bad_checksum_header_notices_and_unsafe_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            make_fake_repo(repo, version="0.2.0")

            good = make_fake_ffi_archive(base / "good", "aarch64-apple-darwin")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                PKG.stage_from_archive(repo, "aarch64-apple-darwin", good, base / "n1", expected_sha256="0" * 64)

            bad_header = make_fake_ffi_archive(base / "bad_header", "x86_64-unknown-linux-gnu", header=b"// stale\n")
            with self.assertRaisesRegex(ValueError, "include/posthog.h"):
                PKG.stage_from_archive(repo, "x86_64-unknown-linux-gnu", bad_header, base / "n2")

            missing_notices = make_fake_ffi_archive(base / "no_notices", "x86_64-pc-windows-msvc", notices=None)
            with self.assertRaisesRegex(ValueError, "THIRD_PARTY_NOTICES.txt"):
                PKG.stage_from_archive(repo, "x86_64-pc-windows-msvc", missing_notices, base / "n3")

            missing_rust = make_fake_ffi_archive(
                base / "no_rust", "aarch64-apple-darwin", include_rust_licenses=False
            )
            with self.assertRaisesRegex(ValueError, "rust-notices/licenses"):
                PKG.stage_from_archive(repo, "aarch64-apple-darwin", missing_rust, base / "n4")

            traversal = make_fake_ffi_archive(
                base / "traversal",
                "x86_64-unknown-linux-gnu",
                extra_entries={"posthog-rs-ffi-0.3.0-x86_64-unknown-linux-gnu/../escape.txt": b"bad"},
            )
            with self.assertRaisesRegex(ValueError, "unsafe path"):
                PKG.stage_from_archive(repo, "x86_64-unknown-linux-gnu", traversal, base / "n5")

            symlink = make_fake_ffi_archive(
                base / "symlink",
                "x86_64-unknown-linux-gnu",
                symlink_entry=("posthog-rs-ffi-0.3.0-x86_64-unknown-linux-gnu/lib/link", "/etc/passwd"),
            )
            with self.assertRaisesRegex(ValueError, "unsupported entry type"):
                PKG.stage_from_archive(repo, "x86_64-unknown-linux-gnu", symlink, base / "n6")

            zip_symlink = make_fake_ffi_archive(
                base / "zip_symlink",
                "x86_64-pc-windows-msvc",
                symlink_entry=("posthog-rs-ffi-0.3.0-x86_64-pc-windows-msvc/lib/link", "C:\\Windows\\win.ini"),
            )
            with self.assertRaisesRegex(ValueError, "unsupported entry type"):
                PKG.stage_from_archive(repo, "x86_64-pc-windows-msvc", zip_symlink, base / "n7")

            top_level_file = make_fake_ffi_archive(
                base / "top_level",
                "x86_64-unknown-linux-gnu",
                extra_entries={"posthog-rs-ffi-0.3.0-x86_64-unknown-linux-gnu": b"stray"},
            )
            with self.assertRaisesRegex(ValueError, "top-level regular file"):
                PKG.stage_from_archive(repo, "x86_64-unknown-linux-gnu", top_level_file, base / "n8")

    def test_validate_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            make_fake_repo(repo, version="0.2.0")
            self.assertEqual(PKG.validate_tag("0.2.0", repo), "0.2.0")
            with self.assertRaisesRegex(ValueError, "without a v prefix"):
                PKG.validate_tag("v0.2.0", repo)
            with self.assertRaisesRegex(ValueError, "must match"):
                PKG.validate_tag("0.2.1", repo)
            for bad in ("0.1.0-.alpha", "0.1.0-alpha..1", "0.1.0-01"):
                with self.assertRaisesRegex(ValueError, "Invalid semver"):
                    BUMP.bump_version(bad, repo)

    def test_missing_platform_bundle_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            make_fake_repo(repo, version="0.2.0")
            archive = make_fake_ffi_archive(base / "archives", "aarch64-apple-darwin")
            native_dir = base / "native"
            PKG.stage_from_archive(repo, "aarch64-apple-darwin", archive, native_dir)
            with self.assertRaisesRegex(ValueError, "Missing native bundle"):
                PKG.package_plugin(repo, native_dir, base / "out")

    def test_unexpected_file_in_native_bundle_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            make_fake_repo(repo, version="0.2.0")
            native_dir = base / "native"
            for target in PKG.TARGETS:
                archive = make_fake_ffi_archive(base / "archives", target)
                PKG.stage_from_archive(repo, target, archive, native_dir)
            (native_dir / "aarch64-apple-darwin/stray.txt").write_text("stray", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Unexpected file"):
                PKG.package_plugin(repo, native_dir, base / "out")


if __name__ == "__main__":
    unittest.main()
