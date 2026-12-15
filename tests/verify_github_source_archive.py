"""Integration check for the current GitHub main source archive."""

from pathlib import Path, PurePosixPath
import hashlib
import runpy
import tempfile
import urllib.request
import zipfile


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = runpy.run_path(
    str(REPOSITORY_ROOT / "Mod_Manager_Toolkit.pyw"),
    run_name="mmt_source_archive_verification",
)
select_path = BOOTSTRAP["_source_package_relative_path"]
required_paths = BOOTSTRAP["SOURCE_PACKAGE_REQUIRED_PATHS"]

REPOSITORY = "Mr-X88/Mod-Manager-Toolkit"
url = f"https://codeload.github.com/{REPOSITORY}/zip/refs/heads/main"
request = urllib.request.Request(
    url,
    headers={"User-Agent": "Mod-Manager-Toolkit-source-package-CI"},
)

source_hasher = hashlib.sha256()
with tempfile.TemporaryDirectory(prefix="mmt-source-archive-check-") as directory:
    archive_path = Path(directory) / "main-source.zip"
    with urllib.request.urlopen(request, timeout=120) as response:
        content_length = response.headers.get("Content-Length")
        if content_length and int(content_length) > 100 * 1024 * 1024:
            raise SystemExit("The GitHub main source archive exceeds the 100 MB safety limit.")
        with archive_path.open("wb") as target:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                target.write(chunk)
                source_hasher.update(chunk)
                if target.tell() > 100 * 1024 * 1024:
                    raise SystemExit("The GitHub main source archive exceeds the 100 MB safety limit.")

    with zipfile.ZipFile(archive_path) as archive:
        corrupt_file = archive.testzip()
        if corrupt_file:
            raise SystemExit(f"The GitHub main source archive failed its CRC check: {corrupt_file}")

        entries = archive.infolist()
        roots = {
            PurePosixPath(entry.filename.replace("\\", "/")).parts[0]
            for entry in entries
            if len(PurePosixPath(entry.filename.replace("\\", "/")).parts) > 1
        }
        if len(roots) != 1:
            raise SystemExit("The GitHub main source archive has no unique project root.")
        archive_root = next(iter(roots))

        available = set()
        for entry in entries:
            if entry.is_dir():
                continue
            relative_path = select_path(entry.filename, archive_root)
            if relative_path:
                available.add(relative_path)

    missing = sorted(required_paths - available)
    if missing:
        raise SystemExit("Required files are missing from the GitHub main archive:\\n" + "\\n".join(missing))
    archive_size = archive_path.stat().st_size

print(
    f"Verified GitHub main source snapshot: size={archive_size} bytes, "
    f"approved_files={len(available)}, input_sha256={source_hasher.hexdigest()}"
)
