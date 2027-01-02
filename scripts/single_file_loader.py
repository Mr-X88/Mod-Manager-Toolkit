"""Loader of the Single-File package. ``build.py single`` copies it into the start file.

The finished file carries every source and language file as readable comment lines:

    #@file mo2_vortex_bridge/version.py
    #|APP_NAME = "Mod Manager Toolkit"

Python skips comments, and this loader hands a file over when the program asks for it.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import base64
from fnmatch import fnmatchcase
import importlib.abc
import importlib.util
import os
from pathlib import Path
import sys

MARK = "\n#@file "


def read_embedded(text: str) -> dict[str, str | bytes]:
    """Return the files in the comment lines of ``text``. Only pictures are stored as Base64."""
    files: dict[str, str | bytes] = {}
    for part in text.split(MARK)[1:]:
        head, _, body = part.partition("\n")
        name, _, kind = head.partition(" ")
        content = ("\n" + body).replace("\n#|", "\n")[1:]
        files[name] = base64.b64decode(content) if kind == "base64" else content
    return files


class EmbeddedPath:
    """A file or folder inside the start file, with the part of ``pathlib.Path`` that MMT uses."""

    def __init__(self, files: dict[str, str | bytes], path: str = "") -> None:
        self._files, self._path = files, path
        self.name = path.rpartition("/")[2]
        self.stem = self.name.rpartition(".")[0] or self.name

    def __truediv__(self, name: str) -> "EmbeddedPath":
        return EmbeddedPath(self._files, f"{self._path}/{name}".lstrip("/"))

    def __str__(self) -> str:
        return self._path

    def is_dir(self) -> bool:
        return any(name.startswith(self._path + "/") for name in self._files)

    def glob(self, pattern: str) -> list["EmbeddedPath"]:
        prefix = self._path + "/"
        return [EmbeddedPath(self._files, name) for name in self._files
                if name.startswith(prefix) and "/" not in name[len(prefix):] and fnmatchcase(name[len(prefix):], pattern)]

    def read_bytes(self) -> bytes:
        try:
            content = self._files[self._path]
        except KeyError:
            raise FileNotFoundError(f"Not in the program file: {self._path}") from None
        return content if isinstance(content, bytes) else content.encode("utf-8")

    def read_text(self, encoding: str = "utf-8") -> str:
        return self.read_bytes().decode(encoding)


class EmbeddedLoader(importlib.abc.MetaPathFinder, importlib.abc.SourceLoader):
    """Import the program from the start file without unpacking it."""

    def __init__(self, program: Path, files: dict[str, str | bytes]) -> None:
        self.program, self.files = program, files
        self.resources = EmbeddedPath(files)

    def _name(self, fullname: str) -> str | None:
        path = fullname.replace(".", "/")
        return next((name for name in (f"{path}/__init__.py", f"{path}.py") if name in self.files), None)

    def find_spec(self, fullname, path=None, target=None):
        name = self._name(fullname)
        if name is None:
            return None
        package = name.endswith("/__init__.py")
        spec = importlib.util.spec_from_loader(fullname, self, origin=self.get_filename(fullname), is_package=package)
        spec.has_location = True
        if package:
            folder = str(self.program / fullname.replace(".", os.sep))
            spec.submodule_search_locations = [folder]
            sys.path_importer_cache[folder] = self  # pkgutil asks here for the list of modules
        return spec

    def iter_modules(self, prefix: str = ""):
        for name in self.files:
            package, _, module = name.rpartition("/")
            if package == "mo2_vortex_bridge" and module.endswith(".py") and module != "__init__.py":
                yield prefix + module[:-3], False

    def get_filename(self, fullname: str) -> str:
        return str(self.program / Path(self._name(fullname) or fullname))

    def get_data(self, path: str) -> bytes:
        try:
            return (self.resources / Path(path).relative_to(self.program).as_posix()).read_bytes()
        except ValueError:
            raise FileNotFoundError(path) from None


def start_from(program: Path) -> EmbeddedLoader:
    """Make the files inside ``program`` importable."""
    loader = EmbeddedLoader(program, read_embedded(program.read_text(encoding="utf-8")))
    sys.meta_path.insert(0, loader)
    return loader
