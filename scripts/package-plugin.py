#!/usr/bin/env python3
"""Stage prebuilt posthog-rs-ffi archives and package a drop-in Unreal plugin ZIP."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
import tempfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_REL = Path("Source/ThirdParty/PostHogRust/native-version.json")
HEADER_REL = Path("Source/ThirdParty/PostHogRust/include/posthog.h")
VERSION_PATTERN = (
    r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*)?"
)
RUST_STD_LICENSES = ("Apache-2.0.txt", "MIT.txt")

# Every release bundles all three desktop native libraries.
TARGETS = {
    "aarch64-apple-darwin": "libposthog_ffi.a",
    "x86_64-unknown-linux-gnu": "libposthog_ffi.a",
    "x86_64-pc-windows-msvc": "posthog_ffi.lib",
}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def validate_sha256_format(digest: str, target: str) -> str:
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest.lower()):
        raise ValueError(
            f"Pinned sha256 for {target} in {MANIFEST_REL.name} is not a valid hex digest: {digest!r}"
        )
    return digest.lower()


def get_version(root: Path = ROOT) -> str:
    """Return the SDK version after verifying every declaration matches."""
    descriptor = json.loads((root / "PostHog.uplugin").read_text(encoding="utf-8"))
    version = descriptor.get("VersionName")
    if not isinstance(version, str) or not re.fullmatch(VERSION_PATTERN, version):
        raise ValueError(f"Invalid VersionName in PostHog.uplugin: {version!r}")
    if type(descriptor.get("Version")) is not int or descriptor["Version"] < 1:
        raise ValueError("PostHog.uplugin Version must be a positive integer")

    client_cpp = (root / "Source/PostHog/Private/PostHogClient.cpp").read_text(encoding="utf-8")
    sdk_match = re.search(
        r'posthog_stateful_config_set_sdk_identity\([^,]+,\s*"posthog-unreal",\s*"([^"]+)"\)',
        client_cpp,
    )
    sdk_version = sdk_match.group(1) if sdk_match else None

    if sdk_version != version:
        raise ValueError(
            f"Source/PostHog/Private/PostHogClient.cpp declares {sdk_version!r}, expected {version!r} "
            "(from PostHog.uplugin); run python3 scripts/bump-version.py"
        )

    package_json = json.loads((root / "package.json").read_text(encoding="utf-8"))
    package_version = package_json.get("version")
    if package_version != version:
        raise ValueError(
            f"package.json declares {package_version!r}, expected {version!r} "
            "(from PostHog.uplugin); run python3 scripts/bump-version.py"
        )
    return version


def validate_tag(tag: str, root: Path = ROOT) -> str:
    version = get_version(root)
    if tag != version:
        raise ValueError(f"Tag {tag!r} must match SDK version {version!r} without a v prefix")
    return version


def _normalize_member_path(raw_name: str, archive_name: str) -> tuple[str, str]:
    normalized = raw_name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ValueError(f"Archive {archive_name} contains unsafe absolute path: {raw_name!r}")
    stripped = normalized.rstrip("/")
    parts = PurePosixPath(stripped).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Archive {archive_name} contains unsafe path: {raw_name!r}")
    if any(part.startswith("._") for part in parts):
        raise ValueError(f"Archive {archive_name} contains AppleDouble metadata file: {raw_name!r}")
    root_dir = parts[0]
    rel = "/".join(parts[1:])
    return root_dir, rel


def _read_archive_files(archive_path: Path) -> dict[str, bytes]:
    """Read all regular files from a single-root .tar.gz or .zip archive safely."""
    files: dict[str, bytes] = {}
    roots: set[str] = set()

    if archive_path.suffix.lower() == ".zip":
        with zipfile.ZipFile(archive_path) as zf:
            if zf.testzip() is not None:
                raise ValueError(f"Corrupt archive: {archive_path.name}")
            for info in zf.infolist():
                mode = (info.external_attr >> 16) & 0o170000
                if mode not in (0, 0o100000, 0o040000):
                    raise ValueError(
                        f"Archive {archive_path.name} contains unsupported entry type: {info.filename!r}"
                    )
                root_dir, rel = _normalize_member_path(info.filename, archive_path.name)
                roots.add(root_dir)
                is_dir = info.is_dir() or mode == 0o040000 or info.filename.endswith("\\")
                if is_dir:
                    continue
                if not rel:
                    raise ValueError(
                        f"Archive {archive_path.name} contains top-level regular file: {info.filename!r}"
                    )
                if rel in files:
                    raise ValueError(f"Archive {archive_path.name} contains duplicate entry: {rel!r}")
                files[rel] = zf.read(info)
    else:
        with tarfile.open(archive_path, "r:gz") as tf:
            for member in tf.getmembers():
                if not (member.isfile() or member.isdir()):
                    raise ValueError(
                        f"Archive {archive_path.name} contains unsupported entry type: {member.name!r}"
                    )
                root_dir, rel = _normalize_member_path(member.name, archive_path.name)
                roots.add(root_dir)
                if member.isdir():
                    continue
                if not rel:
                    raise ValueError(
                        f"Archive {archive_path.name} contains top-level regular file: {member.name!r}"
                    )
                if rel in files:
                    raise ValueError(f"Archive {archive_path.name} contains duplicate entry: {rel!r}")
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise ValueError(f"Failed to read {member.name!r} from {archive_path.name}")
                files[rel] = extracted.read()

    if len(roots) != 1:
        raise ValueError(
            f"Archive {archive_path.name} must contain a single root directory, found {sorted(roots)}"
        )
    return files


def stage_from_archive(
    root: Path,
    target: str,
    archive_path: Path,
    output: Path,
    *,
    expected_sha256: str | None = None,
) -> Path:
    """Verify and stage one target's static library and license notices from a posthog-rs-ffi archive."""
    if target not in TARGETS:
        raise ValueError(f"Unsupported target: {target!r}")
    library = TARGETS[target]

    if expected_sha256 is not None:
        expected = validate_sha256_format(expected_sha256, target)
        actual = sha256_file(archive_path)
        if actual.lower() != expected:
            raise ValueError(
                f"SHA-256 mismatch for {archive_path.name}: expected {expected}, got {actual}"
            )

    entries = _read_archive_files(archive_path)

    header_bytes = entries.get("include/posthog.h")
    if not header_bytes:
        raise ValueError(f"Archive {archive_path.name} is missing include/posthog.h")
    repo_header = root / HEADER_REL
    if not repo_header.is_file() or normalize_lf(repo_header.read_bytes()) != normalize_lf(header_bytes):
        raise ValueError(
            f"Archive header include/posthog.h does not match {HEADER_REL}. "
            "Run python3 scripts/fetch-native.py --update-header if upgrading posthog-rs-ffi."
        )

    lib_bytes = entries.get(f"lib/{library}")
    if not lib_bytes:
        raise ValueError(f"Archive {archive_path.name} is missing or has empty lib/{library}")

    notices_bytes = entries.get("THIRD_PARTY_NOTICES.txt")
    if not notices_bytes or not notices_bytes.decode("utf-8").strip():
        raise ValueError(f"Archive {archive_path.name} is missing or has empty THIRD_PARTY_NOTICES.txt")

    rust_files = {
        rel[len("rust-notices/"):]: data
        for rel, data in entries.items()
        if rel.startswith("rust-notices/")
    }
    copyrights = sorted(name for name in rust_files if name.startswith("COPYRIGHT") and "/" not in name)
    if not copyrights or not all(rust_files[name].strip() for name in copyrights):
        raise ValueError(f"Archive {archive_path.name} is missing Rust standard-library copyright notice")
    for license_name in RUST_STD_LICENSES:
        license_rel = f"licenses/{license_name}"
        if not rust_files.get(license_rel, b"").strip():
            raise ValueError(
                f"Archive {archive_path.name} is missing or has empty rust-notices/{license_rel}"
            )

    staged = {
        f"Source/ThirdParty/PostHogRust/lib/{target}/{library}": lib_bytes,
        f"ThirdPartyNotices/{target}.txt": notices_bytes,
    }
    for rel, data in sorted(rust_files.items()):
        staged[f"RustNotices/{target}/{rel}"] = data

    destination = output / target
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    for rel_path, data in staged.items():
        out_path = destination / rel_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)
    return destination


def stage_target(
    root: Path,
    target: str,
    output: Path,
    archive_path: Path | None = None,
) -> Path:
    """Download (or read locally) and stage a pinned posthog-rs-ffi archive for one target."""
    if archive_path is not None:
        return stage_from_archive(root, target, archive_path.resolve(), output, expected_sha256=None)

    manifest = json.loads((root / MANIFEST_REL).read_text(encoding="utf-8"))
    entry = manifest["targets"][target]
    expected_sha256 = validate_sha256_format(entry["sha256"], target)
    if entry.get("library") != TARGETS[target]:
        raise ValueError(
            f"Manifest library for {target} is {entry.get('library')!r}, expected {TARGETS[target]!r}"
        )
    repo = manifest["repository"]
    version = manifest["version"]
    archive_name = entry["archive"]
    url = f"https://github.com/{repo}/releases/download/posthog-rs-ffi-v{version}/{archive_name}"

    with tempfile.TemporaryDirectory(prefix="posthog-ffi-stage-") as tmp:
        downloaded = Path(tmp) / archive_name
        with urllib.request.urlopen(url, timeout=60) as response, downloaded.open("wb") as out:
            shutil.copyfileobj(response, out)
        return stage_from_archive(root, target, downloaded, output, expected_sha256=expected_sha256)


def validate_archive(archive: Path, version: str) -> None:
    """Verify the generated ZIP is a complete, drop-in three-platform PostHog/ plugin."""
    with zipfile.ZipFile(archive) as package:
        if package.testzip() is not None:
            raise ValueError(f"Corrupt plugin archive: {archive.name}")
        names = set(package.namelist())
        outside = sorted(name for name in names if not name.startswith("PostHog/"))
        if outside:
            raise ValueError(f"Plugin archive has entries outside PostHog/: {outside[:3]}")

        def read(rel: str) -> bytes:
            full = "PostHog/" + rel
            if full not in names:
                raise ValueError(f"Plugin archive is missing {rel}")
            return package.read(full)

        if json.loads(read("PostHog.uplugin"))["VersionName"] != version:
            raise ValueError(f"Plugin archive PostHog.uplugin does not declare {version}")
        read("LICENSE")
        read("README.md")
        if not read("CHANGELOG.md").decode("utf-8").strip():
            raise ValueError("Plugin archive has empty CHANGELOG.md")
        read("THIRD_PARTY_NOTICES.txt")
        read("Source/PostHog/PostHog.Build.cs")
        read("Source/PostHogAnalytics/PostHogAnalytics.Build.cs")
        read("Source/ThirdParty/PostHogRust/PostHogRust.Build.cs")
        read("Source/ThirdParty/PostHogRust/include/posthog.h")

        for target, library in TARGETS.items():
            if not read(f"Source/ThirdParty/PostHogRust/lib/{target}/{library}"):
                raise ValueError(f"Plugin archive has empty native library for {target}")
            if not read(f"ThirdPartyNotices/{target}.txt").decode("utf-8").strip():
                raise ValueError(f"Plugin archive has empty notices for {target}")
            rust_prefix = f"PostHog/RustNotices/{target}/"
            copyrights = [
                n
                for n in names
                if n.startswith(rust_prefix + "COPYRIGHT") and "/" not in n[len(rust_prefix):]
            ]
            if not copyrights or not all(package.read(n).strip() for n in copyrights):
                raise ValueError(f"Plugin archive is missing Rust copyright notices for {target}")
            for license_name in RUST_STD_LICENSES:
                if not read(f"RustNotices/{target}/licenses/{license_name}").strip():
                    raise ValueError(
                        f"Plugin archive has empty Rust license notice {license_name} for {target}"
                    )


def package_plugin(root: Path, native_root: Path, output: Path) -> Path:
    """Combine all three staged native bundles and plugin sources into a drop-in ZIP + SHA256SUMS."""
    version = get_version(root)
    files: dict[str, bytes] = {}

    for target, library in TARGETS.items():
        bundle = native_root / target
        if not bundle.is_dir():
            raise ValueError(f"Missing native bundle directory: {target}")
        allowed_files = {
            f"Source/ThirdParty/PostHogRust/lib/{target}/{library}",
            f"ThirdPartyNotices/{target}.txt",
        }
        allowed_prefixes = (f"RustNotices/{target}/",)
        native_files: dict[str, bytes] = {}
        for path in sorted(bundle.rglob("*")):
            if path.is_symlink():
                raise ValueError(f"Native bundle contains a symlink: {path}")
            if path.is_file():
                rel = path.relative_to(bundle).as_posix()
                if rel not in allowed_files and not rel.startswith(allowed_prefixes):
                    raise ValueError(f"Unexpected file in native bundle: {rel}")
                native_files[rel] = path.read_bytes()
        for required in allowed_files:
            if required not in native_files:
                raise ValueError(f"Native bundle for {target} is missing {required}")
        files.update(native_files)

    for module in ("PostHog", "PostHogAnalytics"):
        for path in sorted((root / "Source" / module).rglob("*")):
            if path.is_file() and path.suffix in {".h", ".cpp", ".cs", ".inl"}:
                files[path.relative_to(root).as_posix()] = path.read_bytes()

    third_party = root / "Source/ThirdParty/PostHogRust"
    for path in sorted((third_party / "include").rglob("*.h")):
        files[path.relative_to(root).as_posix()] = path.read_bytes()
    for path in (
        third_party / "PostHogRust.Build.cs",
        root / "PostHog.uplugin",
        root / "LICENSE",
        root / "CHANGELOG.md",
    ):
        files[path.relative_to(root).as_posix()] = path.read_bytes()

    files["THIRD_PARTY_NOTICES.txt"] = (
        "PostHog Unreal SDK third-party notices, grouped by native target:\n\n"
        + "".join(f"- ThirdPartyNotices/{target}.txt\n" for target in TARGETS)
        + "\nRust standard-library notices are under RustNotices/<target>/.\n"
    ).encode("utf-8")

    release_label = (
        "Pre-release Unreal Engine 5.8 plugin"
        if (version.startswith("0.") or "-" in version)
        else "Unreal Engine 5.8 plugin"
    )
    files["README.md"] = (
        f"# PostHog Unreal SDK {version}\n\n"
        f"{release_label} (C++ projects).\n"
        "Bundled prebuilt native static libraries (no Rust toolchain required):\n"
        "- macOS 14+ Apple Silicon (`aarch64-apple-darwin`)\n"
        "- Linux x64 (`x86_64-unknown-linux-gnu`)\n"
        "- Windows x64 (`x86_64-pc-windows-msvc`)\n\n"
        "## Install\n\n"
        "1. Extract this archive and copy the `PostHog/` folder into `<YourProject>/Plugins/PostHog/`.\n"
        "2. Regenerate project files and rebuild your C++ project.\n"
        "3. Configure your project token under Project Settings -> Plugins -> PostHog.\n\n"
        "A Blueprint-only project must first add a C++ class so Unreal can compile and link the plugin.\n\n"
        f"Documentation & API details: https://github.com/PostHog/posthog-unreal/blob/{version}/README.md\n\n"
        "See `LICENSE`, `THIRD_PARTY_NOTICES.txt`, and `RustNotices/` for license details.\n"
    ).encode("utf-8")

    output.mkdir(parents=True, exist_ok=True)
    archive = output / f"posthog-unreal-{version}.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as package:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo("PostHog/" + name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            package.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)

    validate_archive(archive, version)
    checksums = output / "SHA256SUMS"
    checksums.write_text(f"{sha256_bytes(archive.read_bytes())}  {archive.name}\n", encoding="utf-8")
    return archive


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check-version", help="Verify all SDK version declarations match")
    check.add_argument("--tag", help="Optional release tag (without v prefix) that must match")

    stage = sub.add_parser(
        "stage", help="Stage one or all targets from pinned posthog-rs-ffi release archives"
    )
    stage.add_argument("target", nargs="?", choices=sorted(TARGETS))
    stage.add_argument("--all", action="store_true", help="Stage all supported targets from manifest")
    stage.add_argument(
        "--archive",
        type=Path,
        default=None,
        help="Stage from a local posthog-rs-ffi archive instead of downloading from GitHub",
    )
    stage.add_argument("--output", type=Path, default=ROOT / "artifacts/native")

    pkg = sub.add_parser("package", help="Assemble the drop-in plugin ZIP and SHA256SUMS")
    pkg.add_argument("--native", type=Path, default=ROOT / "artifacts/native")
    pkg.add_argument("--output", type=Path, default=ROOT / "artifacts/releases")

    args = parser.parse_args()
    if args.command == "check-version":
        version = validate_tag(args.tag) if args.tag else get_version()
        print(version)
    elif args.command == "stage":
        if args.all and (args.target is not None or args.archive is not None):
            raise SystemExit("--all cannot be combined with a target or --archive")
        if not args.all and args.target is None:
            raise SystemExit("Specify a target or --all")
        targets = list(TARGETS) if args.all else [args.target]
        for target in targets:
            print(stage_target(ROOT, target, args.output, args.archive))
    else:
        print(package_plugin(ROOT, args.native, args.output))


if __name__ == "__main__":
    main()
