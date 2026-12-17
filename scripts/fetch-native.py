#!/usr/bin/env python3
"""Download and verify prebuilt posthog-rs-ffi static libraries for the Unreal plugin."""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import shutil
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
THIRD_PARTY = ROOT / "Source/ThirdParty/PostHogRust"
MANIFEST_PATH = THIRD_PARTY / "native-version.json"
HEADER_PATH = THIRD_PARTY / "include/posthog.h"


def host_target() -> str:
    system = platform.system()
    machine = platform.machine().lower()
    if system == "Darwin" and machine in ("arm64", "aarch64"):
        return "aarch64-apple-darwin"
    if system == "Linux" and machine in ("x86_64", "amd64"):
        return "x86_64-unknown-linux-gnu"
    if system == "Windows" and machine in ("x86_64", "amd64"):
        return "x86_64-pc-windows-msvc"
    raise RuntimeError(f"Unsupported host platform: {system} {machine}")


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
        raise RuntimeError(
            f"Pinned sha256 for {target} in {MANIFEST_PATH.name} is not a valid hex digest: {digest!r}"
        )
    return digest.lower()


def extract_member(archive_path: Path, suffix: str) -> bytes:
    if archive_path.suffix.lower() == ".zip":
        with zipfile.ZipFile(archive_path) as zf:
            matches = [
                info
                for info in zf.infolist()
                if not info.is_dir() and info.filename.replace("\\", "/").endswith(suffix)
            ]
            if len(matches) != 1:
                raise RuntimeError(
                    f"Expected 1 '{suffix}' in {archive_path}, found {[m.filename for m in matches]}"
                )
            return zf.read(matches[0])
    with tarfile.open(archive_path, "r:gz") as tf:
        matches = [m for m in tf.getmembers() if m.isfile() and m.name.endswith(suffix)]
        if len(matches) != 1:
            raise RuntimeError(
                f"Expected 1 '{suffix}' in {archive_path}, found {[m.name for m in matches]}"
            )
        extracted = tf.extractfile(matches[0])
        if extracted is None:
            raise RuntimeError(f"Failed to read '{matches[0].name}' from {archive_path}")
        return extracted.read()


def install_from_archive(
    archive_path: Path,
    target: str,
    lib_name: str,
    *,
    expected_sha256: str | None,
    update_header: bool,
) -> None:
    if expected_sha256 is not None:
        expected = validate_sha256_format(expected_sha256, target)
        actual = sha256_file(archive_path)
        if actual.lower() != expected:
            raise RuntimeError(
                f"SHA-256 mismatch for {archive_path.name}: expected {expected}, got {actual}"
            )

    header_bytes = normalize_lf(extract_member(archive_path, "/include/posthog.h"))
    if update_header:
        HEADER_PATH.parent.mkdir(parents=True, exist_ok=True)
        HEADER_PATH.write_bytes(header_bytes)
        print(f"Updated {HEADER_PATH}")
    elif not HEADER_PATH.exists() or normalize_lf(HEADER_PATH.read_bytes()) != header_bytes:
        raise RuntimeError(
            f"Archive header include/posthog.h does not match {HEADER_PATH}. "
            "Re-run with --update-header if intentionally upgrading posthog-rs-ffi."
        )

    lib_bytes = extract_member(archive_path, f"-{target}/lib/{lib_name}")
    dst_dir = THIRD_PARTY / "lib" / target
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / lib_name
    dst.write_bytes(lib_bytes)
    print(f"Installed {dst} ({len(lib_bytes)} bytes)")


def main() -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    targets_cfg: dict[str, dict[str, str]] = manifest["targets"]

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", nargs="?", default=None, choices=sorted(targets_cfg))
    parser.add_argument("--all", action="store_true", help="Fetch libraries for all supported targets")
    parser.add_argument(
        "--archive",
        type=Path,
        default=None,
        help="Install from a local posthog-rs-ffi release archive instead of downloading from GitHub",
    )
    parser.add_argument(
        "--update-header",
        action="store_true",
        help="Overwrite Source/ThirdParty/PostHogRust/include/posthog.h with the header from the archive",
    )
    args = parser.parse_args()

    if args.all and args.archive is not None:
        raise SystemExit("--all cannot be combined with --archive")

    selected = list(targets_cfg.keys()) if args.all else [args.target or host_target()]
    repo = manifest["repository"]
    version = manifest["version"]

    for target in selected:
        entry = targets_cfg[target]
        lib_name = entry["library"]
        if args.archive is not None:
            install_from_archive(
                args.archive.resolve(),
                target,
                lib_name,
                expected_sha256=None,
                update_header=args.update_header,
            )
            continue

        expected_sha256 = validate_sha256_format(entry["sha256"], target)
        archive_name = entry["archive"]
        url = f"https://github.com/{repo}/releases/download/posthog-rs-ffi-v{version}/{archive_name}"
        with tempfile.TemporaryDirectory(prefix="posthog-ffi-") as tmp:
            archive_path = Path(tmp) / archive_name
            print(f"Downloading {url}")
            with urllib.request.urlopen(url, timeout=60) as response, archive_path.open("wb") as out:
                shutil.copyfileobj(response, out)
            install_from_archive(
                archive_path,
                target,
                lib_name,
                expected_sha256=expected_sha256,
                update_header=args.update_header,
            )


if __name__ == "__main__":
    main()
