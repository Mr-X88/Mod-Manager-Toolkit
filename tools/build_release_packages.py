"""Build a deterministic, allowlisted source ZIP and SHA-256 sidecar."""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import stat
import zipfile
from pathlib import Path, PurePosixPath

ROOT_FILES = {
    ".gitattributes", ".gitignore", "BUILDING.md", "CONTRIBUTING.md",
    "FORKING.md", "LICENSE", "Mod_Manager_Toolkit.pyw", "NOTICE.md",
    "README.md", "THIRD_PARTY_NOTICES.md", "UPSTREAM_REPOSITORY_URL.txt",
    "build_windows.ps1", "pyproject.toml", "requirements-build.txt",
}
INCLUDED_DIRS = {
    ".github/workflows", "cleanup_rules", "docs", "languages",
    "localization", "scripts", "src", "tests", "tools",
}
EXCLUDED_DIRS = {
    ".git", ".venv", ".build-venv", ".build-temp", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "build", "dist",
    "reports",
}
REQUIRED_FILES = {
    "Mod_Manager_Toolkit.pyw", "README.md", "BUILDING.md", "LICENSE",
    "NOTICE.md", "THIRD_PARTY_NOTICES.md", "pyproject.toml",
    "build_windows.ps1", "src/mo2_vortex_bridge/gui.py",
    "src/mo2_vortex_bridge/version.py", "languages/en.json",
    "languages/de.json", "cleanup_rules/gamefolder_protection.txt",
    "localization/worklists/LOCALIZATION_LONG_TEXT_WORKLIST.json",
    "localization/worklists/LOCALIZATION_UI_TEXT_WORKLIST.json",
    "tests/test_localization_quality.py", "tests/test_release_packaging.py",
    "tests/test_project_layout.py",
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _included_files(repository_root: Path) -> list[tuple[str, Path]]:
    selected: dict[str, Path] = {}
    for name in sorted(ROOT_FILES):
        candidate = repository_root / name
        if candidate.is_file() and not candidate.is_symlink():
            selected[name] = candidate

    for directory_name in sorted(INCLUDED_DIRS):
        base = repository_root / directory_name
        if not base.is_dir() or base.is_symlink():
            continue
        for current, dirnames, filenames in os.walk(base, followlinks=False):
            current_path = Path(current)
            dirnames[:] = sorted(
                child for child in dirnames
                if child not in EXCLUDED_DIRS
                and not (current_path / child).is_symlink()
            )
            for filename in sorted(filenames):
                path = current_path / filename
                if path.is_symlink() or not path.is_file():
                    raise RuntimeError(f"Unsupported symlink or non-file source entry: {path}")
                relative = path.relative_to(repository_root).as_posix()
                # Match the GitHub source-packager policy: translated README variants
                # are kept in the checkout but omitted from the standard source asset.
                if relative.endswith(".de.md"):
                    continue
                if any(part in EXCLUDED_DIRS for part in PurePosixPath(relative).parts[:-1]):
                    continue
                selected[relative] = path

    missing = sorted(REQUIRED_FILES - selected.keys())
    if missing:
        raise RuntimeError("Required source package files are missing:\n" + "\n".join(missing))
    return sorted(selected.items())


def build_source_release_asset(repository_root: Path, output_directory: Path) -> tuple[Path, Path, str]:
    repository_root = repository_root.resolve()
    output_directory.mkdir(parents=True, exist_ok=True)
    version_text = (repository_root / "src/mo2_vortex_bridge/version.py").read_text(encoding="utf-8")
    match = re.search(r'(?m)^APP_VERSION\s*=\s*["\']([^"\']+)["\']', version_text)
    if not match:
        raise RuntimeError("Could not read APP_VERSION from src/mo2_vortex_bridge/version.py")
    version = match.group(1)

    destination = output_directory / f"Mod_Manager_Toolkit_v{version}_source.zip"
    temporary = output_directory / (destination.name + ".tmp")
    entries = _included_files(repository_root)
    with zipfile.ZipFile(
        temporary, "w", compression=zipfile.ZIP_DEFLATED,
        compresslevel=9, allowZip64=True,
    ) as archive:
        for relative, source in entries:
            info = zipfile.ZipInfo(
                "Mod-Manager-Toolkit/" + relative,
                date_time=(2020, 1, 1, 0, 0, 0),
            )
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(info, source.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    temporary.replace(destination)

    checksum = Path(str(destination) + ".sha256")
    checksum.write_text(f"{_sha256(destination)}  {destination.name}\n", encoding="ascii")
    return destination, checksum, version


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    args = parser.parse_args()
    archive, checksum, version = build_source_release_asset(args.repository_root, args.output_dir)
    print(f"Source release package for v{version}:")
    print(f"  ZIP: {archive}")
    print(f"  SHA256: {checksum}")
    print(f"  Digest: {_sha256(archive)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
