"""File formats that a Wabbajack list needs: patches, game archives and hashes.

The patch and archive formats follow the Wabbajack source code (GPL-3.0,
https://github.com/wabbajack-tools/wabbajack: Wabbajack.Installer and
Wabbajack.Compression.BSA). MMT needs no Wabbajack program for them.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import base64
import hashlib
import os
import re
import struct
import subprocess
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable

_CHUNK = 4 * 1024 * 1024
PATCH_MAGIC = b"OCTODELTA\x01"
BSA_MAGIC, BA2_MAGIC = b"BSA\0", b"BTDX"
OBLIVION, FALLOUT, SKYRIM_SE = 103, 104, 105
_FOLDER_NAMES, _FILE_NAMES, _COMPRESSED, _NAME_BLOBS = 0x1, 0x2, 0x4, 0x100
_FLIP = 1 << 30
_MAX_BSA = (1 << 31) - 1  # the games cannot read larger archives


def _nothing() -> None:
    return None


def long_path(path: str | Path) -> Path:
    """Return a path that Windows also accepts beyond 260 characters."""
    text = os.path.abspath(path)
    if os.name != "nt" or len(text) < 240 or text.startswith("\\\\?\\"):
        return Path(text)
    return Path("\\\\?\\UNC\\" + text[2:] if text.startswith("\\\\") else "\\\\?\\" + text)


# ---- xxHash64 with 7-Zip ----
_HASH_LINE = re.compile(r"^([0-9A-Fa-f]{16})\s+(\d+)\s{2}(.+)$")


def _run_seven_zip(arguments: list[str], check_cancelled: Callable[[], Any]) -> tuple[int, str]:
    """Run 7-Zip hidden and stop it when the user cancels."""
    import tempfile

    from .vortex_files import _archive_subprocess_kwargs, _find_seven_zip_executable

    program = _find_seven_zip_executable()
    if not program:
        raise FileNotFoundError("7-Zip is not installed")
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(
            [program, *arguments], stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
            **_archive_subprocess_kwargs(background=True))
        try:
            while True:
                try:
                    process.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    check_cancelled()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        output.seek(0)
        return process.returncode, output.read().decode("utf-8", errors="replace")


def fast_hashes(path: Path, check_cancelled: Callable[[], Any] = _nothing) -> dict[str, str] | None:
    """Return the Wabbajack hash of a file, or of all files in a folder.

    The key is the path below ``path`` in lower case with "/", for a single file
    its name. None means that 7-Zip is missing or too old for this hash.
    """
    try:
        code, text = _run_seven_zip(["h", "-scrcXXH64", "-sccUTF-8", "-bd", str(path)], check_cancelled)
    except InterruptedError:  # a cancellation is an OSError, too
        raise
    except OSError:
        return None
    if code != 0:
        return None
    result = {}
    prefix = f"{path.name}\\".casefold()
    for line in text.splitlines():
        match = _HASH_LINE.match(line)
        if match:
            name = match[3].replace("/", "\\").casefold()
            name = name[len(prefix):] if name.startswith(prefix) else name
            result[name.replace("\\", "/")] = base64.b64encode(bytes.fromhex(match[1])[::-1]).decode("ascii")
    return result


# ---- Octodiff patches ----
def apply_patch(source: Path, patch: bytes, target: Path, check_cancelled: Callable[[], Any] = _nothing) -> None:
    """Create ``target`` from ``source`` and an Octodiff patch."""
    if not patch.startswith(PATCH_MAGIC):
        raise ValueError("Unknown patch format")
    position = len(PATCH_MAGIC)

    def take(count: int) -> bytes:
        nonlocal position
        data = patch[position:position + count]
        if count < 0 or len(data) != count:
            raise ValueError("The patch is incomplete")
        position += count
        return data
    algorithm = take(take(1)[0])
    expected = take(struct.unpack("<i", take(4))[0])
    if take(3) != b">>>":
        raise ValueError("The patch header is damaged")
    if algorithm != b"SHA1":
        raise ValueError(f"Unknown hash method in the patch: {algorithm!r}")
    digest = hashlib.sha1(usedforsecurity=False)
    with long_path(source).open("rb") as reader, long_path(target).open("wb") as writer:
        size = reader.seek(0, os.SEEK_END)
        while position < len(patch):
            check_cancelled()
            command = take(1)[0]
            if command == 0x80:
                data = take(struct.unpack("<q", take(8))[0])
                writer.write(data)
                digest.update(data)
            elif command == 0x60:
                start, length = struct.unpack("<qq", take(16))
                if start < 0 or length < 0 or start + length > size:
                    raise ValueError("The patch does not fit the original file")
                reader.seek(start)
                while length:
                    data = reader.read(min(length, _CHUNK))
                    if not data:
                        raise ValueError("The original file is incomplete")
                    writer.write(data)
                    digest.update(data)
                    length -= len(data)
            else:
                raise ValueError(f"Unknown patch command: {command}")
    if digest.digest() != expected:
        raise ValueError("The patched file does not have the expected content")


# ---- LZ4, used in archives of Skyrim Special Edition ----
def _lz4_block(source: bytes, output: bytearray) -> None:
    position, end = 0, len(source)
    while position < end:
        token = source[position]
        position += 1
        length = token >> 4
        if length == 15:
            while True:
                value = source[position]
                position += 1
                length += value
                if value != 255:
                    break
        output += source[position:position + length]
        position += length
        if position >= end:
            return
        offset = source[position] | source[position + 1] << 8
        position += 2
        length = token & 15
        if length == 15:
            while True:
                value = source[position]
                position += 1
                length += value
                if value != 255:
                    break
        length += 4
        start = len(output) - offset
        if offset == 0 or start < 0:
            raise ValueError("Damaged LZ4 data")
        if offset >= length:
            output += output[start:start + length]
        else:
            piece = bytes(output[start:])
            output += (piece * (length // offset + 1))[:length]


def lz4_frame(data: bytes) -> bytes:
    """Unpack one LZ4 frame."""
    try:
        if data[:4] != b"\x04\x22\x4d\x18":
            raise ValueError("Not an LZ4 frame")
        flags, position = data[4], 6
        position += (8 if flags & 0x08 else 0) + (4 if flags & 0x01 else 0) + 1
        output = bytearray()
        while True:
            size = struct.unpack_from("<I", data, position)[0]
            position += 4
            if size == 0:
                return bytes(output)
            packed, size = not size >> 31, size & 0x7FFFFFFF
            block = data[position:position + size]
            if len(block) != size:
                raise ValueError("Incomplete LZ4 data")
            position += size + (4 if flags & 0x10 else 0)
            if packed:
                _lz4_block(block, output)
            else:
                output += block
    except (IndexError, struct.error) as exc:
        raise ValueError("Damaged LZ4 data") from exc


# ---- Reading BSA and BA2 ----
@dataclass(frozen=True)
class ArchiveMember:
    name: str
    offset: int
    size: int  # as stored
    packed: bool
    kind: int  # BSA version; 0 for a BA2
    full_size: int = 0
    name_blob: bool = False


def _read(stream: BinaryIO, count: int) -> bytes:
    data = stream.read(count)
    if len(data) != count:
        raise ValueError("The game archive is incomplete")
    return data


def _list_bsa(stream: BinaryIO) -> list[ArchiveMember]:
    version, start, flags, folders, files, _folder_names, names_size, _content = struct.unpack("<8I", _read(stream, 32))
    if version not in {OBLIVION, FALLOUT, SKYRIM_SE}:
        raise ValueError(f"Unknown BSA version: {version}")
    if not flags & _FOLDER_NAMES or not flags & _FILE_NAMES:
        raise ValueError("The BSA has no file names")
    stream.seek(start)
    length = 24 if version == SKYRIM_SE else 16
    counts = [struct.unpack_from("<I", _read(stream, length), 8)[0] for _ in range(folders)]
    if sum(counts) != files:
        raise ValueError("The BSA index is damaged")
    records = []
    for count in counts:
        folder = _read(stream, _read(stream, 1)[0]).rstrip(b"\0").decode("cp1252", errors="replace")
        for _ in range(count):
            _hash, size, offset = struct.unpack("<QII", _read(stream, 16))
            records.append((folder, size, offset))
    names = _read(stream, names_size).split(b"\0")
    default = bool(flags & _COMPRESSED)
    result = []
    for (folder, size, offset), raw in zip(records, names):
        name = raw.decode("cp1252", errors="replace")
        result.append(ArchiveMember(
            f"{folder}\\{name}" if folder and folder != "." else name, offset, size & ~_FLIP & 0x7FFFFFFF,
            default != bool(size & _FLIP), version, name_blob=version != OBLIVION and bool(flags & _NAME_BLOBS)))
    return result


def _list_ba2(stream: BinaryIO) -> list[ArchiveMember]:
    version, kind, count, names = struct.unpack("<I4sIQ", _read(stream, 20))
    if kind != b"GNRL":
        raise ValueError("BA2 archives with textures are not supported")
    if version in {2, 3}:
        _read(stream, 12 if version == 3 else 8)
    records = [struct.unpack("<I4sIIQIII", _read(stream, 36)) for _ in range(count)]
    if not names:
        raise ValueError("The BA2 has no file names")
    stream.seek(names)
    result = []
    for _hash, _ext, _folder, _flags, offset, packed, full, _align in records:
        name = _read(stream, struct.unpack("<H", _read(stream, 2))[0]).decode("utf-8", errors="replace")
        result.append(ArchiveMember(name, offset, packed or full, bool(packed), 0, full))
    return result


def list_game_archive(path: Path) -> list[ArchiveMember]:
    with long_path(path).open("rb") as stream:
        magic = stream.read(4)
        if magic == BSA_MAGIC:
            return _list_bsa(stream)
        if magic == BA2_MAGIC:
            return _list_ba2(stream)
    raise ValueError(f"Not a BSA or BA2 archive: {path}")


def read_game_archive_member(stream: BinaryIO, member: ArchiveMember) -> bytes:
    stream.seek(member.offset)
    data = _read(stream, member.size)
    if member.name_blob:
        data = data[1 + data[0]:]
    if not member.packed:
        return data
    if member.kind == 0:
        result, size = zlib.decompress(data), member.full_size
    else:
        size = struct.unpack_from("<I", data)[0]
        result = lz4_frame(data[4:]) if member.kind == SKYRIM_SE else zlib.decompress(data[4:])
    if len(result) != size:
        raise ValueError(f"Damaged file in the game archive: {member.name}")
    return result


# ---- Writing BSA ----
def bsa_hash(name: str, extension: str = "") -> int:
    name, extension = name.lower(), extension.lower()
    if not name:
        return 0
    first = (ord(name[-1]) & 255 | (ord(name[-2]) & 255 if len(name) > 2 else 0) << 8
             | (len(name) & 255) << 16 | (ord(name[0]) & 255) << 24)
    first |= {".kf": 0x80, ".nif": 0x8000, ".dds": 0x8080, ".wav": 0x80000000}.get(extension, 0)
    second = third = 0
    for char in name[1:-2]:
        second = (second * 0x1003F + (ord(char) & 255)) & 0xFFFFFFFF
    for char in extension:
        third = (third * 0x1003F + (ord(char) & 255)) & 0xFFFFFFFF
    return ((second + third & 0xFFFFFFFF) << 32) + first


def write_bsa(
    target: Path, version: int, flags: int, content: int, files: Iterable[tuple[str, Path, bool]],
    check_cancelled: Callable[[], Any] = _nothing,
) -> None:
    """Build a BSA from ``(name, source, flip compression)``.

    Files that a Skyrim SE archive would hold in LZ4 are stored unpacked. That is
    part of the format; the game reads the same files, the archive is only larger.
    """
    if version not in {OBLIVION, FALLOUT, SKYRIM_SE}:
        raise ValueError(f"Unknown BSA version: {version}")
    flags |= _FOLDER_NAMES | _FILE_NAMES
    encoding = "cp1252" if version == SKYRIM_SE else "utf-8"
    blobs = version != OBLIVION and bool(flags & _NAME_BLOBS)
    default = bool(flags & _COMPRESSED)
    folders: dict[str, list[tuple[int, str, str, Path, bool]]] = {}
    for name, source, flip in files:
        full = name.replace("/", "\\").strip("\\")
        folder, _separator, file_name = full.rpartition("\\")
        stem, dot, extension = file_name.rpartition(".")
        folders.setdefault(folder, []).append((
            bsa_hash(stem if dot else file_name, dot + extension if dot else ""), file_name, full, source,
            default != flip and version != SKYRIM_SE))
    ordered = [(folder, sorted(items, key=lambda item: item[0]))
               for folder, items in sorted(folders.items(), key=lambda pair: bsa_hash(pair[0]))]
    folder_names = {folder: folder.encode(encoding) + b"\0" for folder in folders}
    names = b"".join(item[1].encode(encoding) + b"\0" for _folder, items in ordered for item in items)
    record = 24 if version == SKYRIM_SE else 16
    position = 36 + record * len(ordered)
    with long_path(target).open("w+b") as writer:
        writer.write(BSA_MAGIC + struct.pack(
            "<8I", version, 36, flags, len(ordered), sum(len(items) for _folder, items in ordered),
            sum(map(len, folder_names.values())), len(names), content))
        for folder, items in ordered:
            offset = position + len(names)  # the format counts the file names here, too
            writer.write(struct.pack("<QIIQ", bsa_hash(folder), len(items), 0, offset) if version == SKYRIM_SE
                         else struct.pack("<QII", bsa_hash(folder), len(items), offset))
            position += 1 + len(folder_names[folder]) + 16 * len(items)
        places = []
        for folder, items in ordered:
            writer.write(bytes([len(folder_names[folder])]) + folder_names[folder])
            for item in items:
                places.append((writer.tell(), item))
                writer.write(struct.pack("<QII", item[0], 0, 0))
        writer.write(names)
        for place, (digest, _name, full, source, packed) in places:
            check_cancelled()
            offset = writer.tell()
            if blobs:
                raw = full.encode(encoding)
                writer.write(bytes([len(raw)]) + raw)
            if packed:
                data = long_path(source).read_bytes()
                writer.write(struct.pack("<I", len(data)) + zlib.compress(data))
            else:
                with long_path(source).open("rb") as reader:
                    for chunk in iter(lambda: reader.read(_CHUNK), b""):
                        writer.write(chunk)
            end = writer.tell()
            if end > _MAX_BSA:
                raise ValueError(f"The game archive would exceed 2 GB: {target.name}")
            writer.seek(place)
            writer.write(struct.pack("<QII", digest, end - offset | (_FLIP if packed != default else 0), offset))
            writer.seek(end)


def replace_file(source: Path, target: Path) -> None:
    """Move a finished file; a virus scanner may hold it for a moment."""
    for attempt in range(6):
        try:
            os.replace(long_path(source), long_path(target))
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.1 * 2 ** attempt)
