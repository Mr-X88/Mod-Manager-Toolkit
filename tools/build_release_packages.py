"""Create deterministic, allowlisted source assets for a GitHub release."""

from __future__ import annotations

import argparse
import hashlib
import re
import runpy
import subprocess
import zipfile
from pathlib import Path, PurePosixPath
from typing import Iterable


def _load_allowlist(repository_root: Path) -> dict[str, object]:
    return runpy.run_path(
        str(repository_root / "Mod_Manager_Toolkit.pyw"),
        run_name="mmt_release_source_builder",
    )


def _tracked_files(
    repository_root: Path,
    root_files: frozenset[str],
    prefixes: tuple[str, ...],
) -> Iterable[str]:
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=repository_root,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        # A generated source-only ZIP has no .git directory. In that case,
        # walk only approved project directories and root files so the
        # packaging test remains usable from an extracted source package.
        import os

        for name in sorted(root_files):
            path = repository_root / name
            if path.is_file():
                yield name

        allowed_roots = sorted({prefix.split("/", 1)[0] for prefix in prefixes})
        skipped_directories = {
            ".git", ".venv", ".build-venv", ".build-temp",
            "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
            "build", "dist",
        }
        for directory_name in allowed_roots:
            directory = repository_root / directory_name
            if not directory.is_dir() or directory.is_symlink():
                continue
            for current, dirnames, filenames in os.walk(directory):
                current_path = Path(current)
                dirnames[:] = sorted(
                    child for child in dirnames
                    if child not in skipped_directories
                    and not (current_path / child).is_symlink()
                )
                for filename in sorted(filenames):
                    yield (current_path / filename).relative_to(repository_root).as_posix()
        return

    for raw_path in result.stdout.split(b"\0"):
        if raw_path:
            yield raw_path.decode("utf-8", errors="strict")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_source_release_asset(repository_root: Path, output_directory: Path) -> tuple[Path, Path, str]:
    repository_root = repository_root.resolve()
    output_directory.mkdir(parents=True, exist_ok=True)
    bootstrap = _load_allowlist(repository_root)
    select_path = bootstrap["_source_package_relative_path"]
    required = bootstrap["SOURCE_PACKAGE_REQUIRED_PATHS"]
    root_files = bootstrap["SOURCE_PACKAGE_ROOT_FILES"]
    prefixes = bootstrap["SOURCE_PACKAGE_PREFIXES"]

    selected: dict[str, bytes] = {}
    for tracked_path in _tracked_files(repository_root, root_files, prefixes):
        archive_path = PurePosixPath(tracked_path).as_posix()
        relative = select_path(f"repository-root/{archive_path}", "repository-root")
        if relative is None:
            continue
        source_path = repository_root.joinpath(*PurePosixPath(relative).parts)
        if source_path.is_symlink():
            raise RuntimeError(f"Symbolic links are not allowed in release packages: {relative}")
        if not source_path.is_file():
            raise RuntimeError(f"Tracked source file is missing: {relative}")
        if relative in selected:
            raise RuntimeError(f"Duplicate source path: {relative}")
        selected[relative] = source_path.read_bytes()

    missing = sorted(required - selected.keys())
    if missing:
        raise RuntimeError("Required source files are missing:\n" + "\n".join(missing))

    version_match = re.search(
        rb'(?m)^APP_VERSION\s*=\s*["\']([^"\']+)["\']',
        selected["src/mo2_vortex_bridge/version.py"],
    )
    if not version_match:
        raise RuntimeError("Could not read APP_VERSION from src/mo2_vortex_bridge/version.py.")
    version = version_match.group(1).decode("ascii")

    destination = output_directory / "Mod_Manager_Toolkit_source.zip"
    temporary = output_directory / (destination.name + ".tmp")
    with zipfile.ZipFile(
        temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9, allowZip64=True
    ) as archive:
        for relative, data in sorted(selected.items()):
            info = zipfile.ZipInfo(
                "Mod-Manager-Toolkit/" + relative,
                date_time=(2020, 1, 1, 0, 0, 0),
            )
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    temporary.replace(destination)

    digest = _sha256(destination)
    checksum = Path(str(destination) + ".sha256")
    checksum.write_text(f"{digest}  {destination.name}\n", encoding="ascii")
    return destination, checksum, version


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    parser.add_argument("--repository-root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    archive, checksum, version = build_source_release_asset(args.repository_root, args.output_dir)
    print(f"Source release package for v{version}:")
    print(f"  ZIP: {archive}")
    print(f"  SHA256: {checksum}")
    print(f"  Digest: {_sha256(archive)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
