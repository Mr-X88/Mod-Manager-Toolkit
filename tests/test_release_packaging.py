"""The content of the Source and Developer packages and the details of the .exe."""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

import build

ROOT = Path(__file__).resolve().parents[1]
VERSION = build.app_version(ROOT)


def _package(name: str, folder: Path) -> tuple[Path, dict[str, bytes]]:
    archive = build.build_zip(name, ROOT, folder)
    with zipfile.ZipFile(archive) as package:
        return archive, {item.removeprefix("Mod-Manager-Toolkit/"): package.read(item) for item in package.namelist()}


class ReleasePackagingTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_source_package_has_the_program_and_nothing_else(self) -> None:
        archive, files = _package("source", self.folder)
        self.assertEqual(archive.name, f"Mod_Manager_Toolkit_v{VERSION}_Source.zip")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(Path(f"{archive}.sha256").read_text("ascii"), f"{digest}  {archive.name}\n")
        self.assertEqual({name.split("/")[0] for name in files},
                         {*build.SOURCE_FILES, "cleanup_rules", "languages", "src"})
        self.assertEqual({name for name in files if "/" not in name},
                         {"CHANGELOG.md", "LICENSE.txt", "Mod_Manager_Toolkit.pyw", "README.md"})
        self.assertIn("src/mo2_vortex_bridge/data/mmt.ico", files)
        for text in (b"GNU GENERAL PUBLIC LICENSE", b"Original GitHub repository", b"Wabbajack", b"plyvel-next"):
            self.assertIn(text, files["LICENSE.txt"])
        # Nexus Mods holds such files back automatically.
        blocked = {".exe", ".dll", ".cmd", ".bat", ".ps1", ".vbs", ".zip", ".7z", ".rar", ".pyc"}
        self.assertEqual([name for name in files if Path(name).suffix.casefold() in blocked], [])
        self.assertEqual([name for name, data in files.items() if zipfile.is_zipfile(io.BytesIO(data))], [])

    def test_developer_package_can_be_used_to_build_again(self) -> None:
        _, files = _package("developer", self.folder / "first")
        for name in ("build.py", "build.cmd", "build.ps1", "requirements-build.txt", ".github/workflows/release.yml",
                     "NOTICE.md", "pyproject.toml", "scripts/single_file_loader.py", "tests/run_all_tests.py",
                     "localization/worklists/LOCALIZATION_UI_TEXT_WORKLIST.json"):
            self.assertIn(name, files)
        self.assertFalse([name for name in files if "__pycache__" in name or name.startswith(("logs/", "backups/", "dist/"))])
        copy = self.folder / "copy"
        for name, data in files.items():
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            (copy / name).write_bytes(data)
        again = build.build_zip("source", copy, self.folder / "again")
        self.assertEqual(again.read_bytes(), build.build_zip("source", ROOT, self.folder / "second").read_bytes())

    def test_links_of_the_readme_work_in_every_package(self) -> None:
        for name in ("source", "developer"):
            _, files = _package(name, self.folder)
            text = files["README.md"].decode("utf-8")
            links = [link for link in re.findall(r'(?:\]\(|src=")([^)"#]+)', text) if not link.startswith("http")]
            self.assertEqual([link for link in links if link not in files], [], name)
        text = _package("source", self.folder)[1]["README.md"].decode("utf-8")
        self.assertIn(f"{build.REPOSITORY}/raw/v{VERSION}/docs/images/banner.jpg", text)
        self.assertIn(f"{build.REPOSITORY}/blob/v{VERSION}/BUILDING.md", text)

    def test_a_missing_file_stops_the_build(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "Missing in the project"):
            (self.folder / "src/mo2_vortex_bridge").mkdir(parents=True)
            shutil.copy(ROOT / "src/mo2_vortex_bridge/version.py", self.folder / "src/mo2_vortex_bridge/version.py")
            build.build_zip("source", self.folder, self.folder / "dist")

    def test_links_between_the_documents_work(self) -> None:
        for path in (*ROOT.glob("*.md"), *(ROOT / "docs").glob("*.md")):
            for link in re.findall(r"\]\(([^)#\s]+)", path.read_text("utf-8")):
                if not re.match(r"[a-z]+:", link):
                    self.assertTrue((path.parent / link).exists(), f"{path.name}: {link}")

    def test_single_file_contains_every_program_file_unchanged(self) -> None:
        target = build.build_single(ROOT, self.folder)
        self.assertEqual(target.name, f"Mod_Manager_Toolkit_v{VERSION}_Single-File.pyw")
        sys.path.insert(0, str(ROOT / "scripts"))
        self.addCleanup(sys.path.remove, str(ROOT / "scripts"))
        from single_file_loader import read_embedded
        text = target.read_text("utf-8")
        embedded = {name: data if isinstance(data, bytes) else data.encode("utf-8")
                    for name, data in read_embedded(text).items()}
        expected = {name.removeprefix("src/"): path.read_bytes().replace(b"\r\n", b"\n") if path.suffix != ".ico" else path.read_bytes()
                    for name, path in build._package_files(ROOT, (), ("languages", "src")).items()}
        self.assertIn(b"Original GitHub repository", embedded.pop("LICENSE.txt"))
        self.assertEqual(embedded, expected)
        self.assertEqual(target.read_bytes(), build.build_single(ROOT, self.folder / "again").read_bytes())

    def test_source_package_is_reproducible(self) -> None:
        first = build.build_zip("source", ROOT, self.folder / "a").read_bytes()
        self.assertEqual(first, build.build_zip("source", ROOT, self.folder / "b").read_bytes())

    def test_exe_details_name_the_product_and_version(self) -> None:
        text = build._version_resource("0.200")
        self.assertIn("filevers=(0, 200, 0, 0)", text)
        self.assertIn("StringStruct('ProductName', 'Mod Manager Toolkit')", text)
        compile(text, "version.txt", "eval")

    def test_documents_name_the_current_version(self) -> None:
        self.assertIn(f"**Version {VERSION}**", (ROOT / "README.md").read_text("utf-8"))
        changelog = (ROOT / "CHANGELOG.md").read_text("utf-8")
        self.assertEqual(re.search(r"(?m)^## (.+)$", changelog)[1], f"v{VERSION}")

    @unittest.skipUnless(os.name == "nt", "Windows scripts")
    def test_command_prompt_and_powershell_build_the_same_package(self) -> None:
        expected = build.build_zip("source", ROOT, self.folder / "python").read_bytes()
        commands = {
            "cmd": ["cmd.exe", "/d", "/c", str(ROOT / "build.cmd")],
            "powershell": ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "build.ps1")],
        }
        environment = {**os.environ, "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"]))}
        for name, command in commands.items():
            with self.subTest(name):
                done = subprocess.run([*command, "source", "--output", str(self.folder / name)],
                                      capture_output=True, text=True, env=environment, timeout=120)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertEqual(next((self.folder / name).glob("*.zip")).read_bytes(), expected)
                failed = subprocess.run([*command, "unknown"], capture_output=True, text=True, env=environment, timeout=120)
                self.assertNotEqual(failed.returncode, 0)


if __name__ == "__main__":
    unittest.main()
