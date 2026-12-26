from __future__ import annotations

import logging
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from mo2_vortex_bridge import archive_read_ahead as ahead
from mo2_vortex_bridge import fomod_reconstruction as fomod
from mo2_vortex_bridge.worker_runtime import OperationCancelled, set_thread_cancel_event

GB = 1024 ** 3
LOG = logging.getLogger("test.read-ahead")


def _archives(folder: Path, count: int) -> list[Path]:
    paths = []
    for number in range(count):
        paths.append(folder / f"mod{number}.zip")
        with zipfile.ZipFile(paths[-1], "w") as archive:
            if number % 2 == 0:
                archive.writestr("fomod/ModuleConfig.xml", f"<config>{number}</config>")
            archive.writestr("a.esp", b"x" * number)
    return paths


def _run(limit: ahead.ReaderLimit, busy_with, ticks: int = 60, free: int = 8 * GB) -> int:
    """Simulate a computer whose load depends on the number of readers; return the usual number."""
    counts = [limit.update(busy_with(limit.count), free) for _ in range(ticks)]
    return sorted(counts[ticks // 3:])[ticks // 3]


@pytest.mark.parametrize(("processors", "free", "hard_disk", "start", "highest"), [
    (2, 8 * GB, False, 2, 4), (4, 8 * GB, False, 2, 8), (8, 8 * GB, False, 4, 16),
    (16, 16 * GB, False, 8, 32), (64, 64 * GB, False, 8, 32),
    (16, 16 * GB, True, 2, 4), (16, 2 * GB, False, 4, 32), (4, GB // 2, False, 1, 8), (4, None, False, 2, 8),
])
def test_start_depends_on_the_computer(processors, free, hard_disk, start, highest) -> None:
    limit = ahead.ReaderLimit(processors, free, hard_disk)
    assert (limit.count, limit.highest) == (start, highest)


def test_more_readers_only_while_they_get_more_work_done() -> None:
    def new(processors: int, hard_disk: bool = False) -> ahead.ReaderLimit:
        return ahead.ReaderLimit(processors, 8 * GB, hard_disk)

    # Two processors are busy with two readers.
    assert _run(new(2), lambda count: min(1.0, count * 0.45)) == 2
    # Every reader mostly waits for the drive, which can serve many of them.
    assert _run(new(16), lambda count: count * 0.03) >= 24
    # The drive or the network is the limit: more readers change nothing.
    assert _run(new(16), lambda count: 0.10) <= 8
    # Something slows down after ten readers.
    assert 6 <= _run(new(16), lambda count: min(count, 10) * 0.06) <= 12
    assert _run(new(16, hard_disk=True), lambda count: count * 0.03) <= 4


def test_short_memory_and_full_processor_reduce_the_readers() -> None:
    limit = ahead.ReaderLimit(16, 16 * GB, False)
    assert _run(limit, lambda count: 0.5, free=GB // 2) == 1
    limit = ahead.ReaderLimit(16, 16 * GB, False)
    assert _run(limit, lambda count: 0.99) == 2
    limit = ahead.ReaderLimit(16, None, False)
    assert limit.update(None, None) == 8, "without a measurement the start value stays"


def test_items_keep_their_order_and_every_archive_is_opened_once(tmp_path: Path, monkeypatch) -> None:
    paths = _archives(tmp_path, 12)
    opened: list[Path] = []
    list_files = fomod._ArchiveReader._list_files

    def counted(reader):
        opened.append(reader.path)
        time.sleep(0.02)
        return list_files(reader)

    monkeypatch.setattr(fomod._ArchiveReader, "_list_files", counted)
    seen = []
    for path in ahead.reading_ahead([None, *paths], lambda item: item, LOG):
        if path is not None:
            seen.append((path, fomod.read_fomod_module_config_identity(path)["moduleConfigIdentityState"]))

    assert seen == [(path, "not_present" if number % 2 else "verified") for number, path in enumerate(paths)]
    assert sorted(opened) == sorted(path.resolve() for path in paths)
    assert fomod.known_module_config_identity(paths[0])["moduleConfigPath"] == "fomod/ModuleConfig.xml"


def test_log_says_nothing_about_the_computer(tmp_path: Path, caplog) -> None:
    with caplog.at_level(logging.DEBUG):
        for _path in ahead.reading_ahead(_archives(tmp_path, 3), lambda item: item, LOG):
            pass
        for _ in range(100):
            if caplog.messages:
                break
            time.sleep(0.05)
    assert [line.split("seconds=")[0] for line in caplog.messages] == ["Read-ahead of FOMOD installers: archives=3 "]


def test_vortex_check_uses_what_was_read_before(tmp_path: Path, monkeypatch) -> None:
    from mo2_vortex_bridge import vortex_files

    monkeypatch.setattr(vortex_files, "_external_archive_readers", lambda _suffix: [("7zip", "7z")])
    monkeypatch.setattr(vortex_files, "_run_archive_reader", lambda *_, **__: pytest.fail("archive opened again"))
    expected = {"with.7z": "present_module_config", "without.7z": "absent"}
    for (name, status), source in zip(expected.items(), _archives(tmp_path, 2)):
        archive = source.rename(tmp_path / name)  # a ZIP in disguise needs no 7-Zip here
        fomod.read_fomod_module_config_identity(archive)
        assert vortex_files._inspect_with_external_reader(archive)["status"] == status


def test_changed_archive_is_read_again(tmp_path: Path) -> None:
    path = _archives(tmp_path, 1)[0]
    first = fomod.read_fomod_module_config_identity(path)["moduleConfigSha256"]
    assert fomod.known_module_config_identity(path)["moduleConfigSha256"] == first
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", "<config>another version</config>")
    assert fomod.known_module_config_identity(path) is None
    assert fomod.read_fomod_module_config_identity(path)["moduleConfigSha256"] != first


def test_unreadable_archive_is_left_to_the_caller(tmp_path: Path, caplog) -> None:
    good = _archives(tmp_path, 2)
    broken = tmp_path / "broken.zip"
    broken.write_bytes(b"PK\x03\x04 broken")
    with caplog.at_level(logging.INFO):
        items = list(ahead.reading_ahead([broken, *good], lambda item: item, LOG))
        state = fomod.read_fomod_module_config_identity(broken, LOG)["moduleConfigIdentityState"]
    assert (items, state) == ([broken, *good], "unverified")
    assert sum("Could not identify" in line for line in caplog.messages) == 1


def test_cancel_and_leaving_the_loop_stop_the_readers(tmp_path: Path, monkeypatch) -> None:
    paths = _archives(tmp_path, 30)
    monkeypatch.setattr(ahead, "ReaderLimit", lambda *_: SimpleNamespace(count=2, highest=2, update=lambda *_: 2))
    read: list[Path] = []
    release = threading.Event()

    def slow(path):
        read.append(path)
        release.wait(5)

    monkeypatch.setattr(fomod, "read_fomod_module_config_identity", slow)
    event = threading.Event()
    set_thread_cancel_event(event)
    try:
        items = ahead.reading_ahead(paths, lambda item: item, LOG)
        next(items)
        while len(read) < 2:
            time.sleep(0.01)
        event.set()
        release.set()
        time.sleep(0.4)
        assert len(read) == 2
        items.close()
    finally:
        set_thread_cancel_event(None)


def test_waiting_for_another_thread_can_be_cancelled(tmp_path: Path) -> None:
    path = _archives(tmp_path, 1)[0].resolve()
    reader = fomod.shared_archive_reader(path)
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with reader.exclusive():
            held.set()
            release.wait(5)

    thread = threading.Thread(target=hold)
    thread.start()
    held.wait(5)
    event = threading.Event()
    event.set()
    set_thread_cancel_event(event)
    try:
        with pytest.raises(OperationCancelled):
            fomod.read_fomod_module_config_identity(path)
    finally:
        set_thread_cancel_event(None)
        release.set()
        thread.join()
