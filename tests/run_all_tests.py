"""Run all tests of this folder and show one result.

Start it with a double-click or ``python tests/run_all_tests.py``. Names as
arguments select test files, for example ``run_all_tests.py cleanup fomod``.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import site
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ElementTree
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
REPORT = ROOT / "reports" / "tests" / "latest.txt"
TIME_LIMIT = 900  # seconds for one file; the slowest one needs less than one minute


@dataclass
class Result:
    """What the tests of one file, or of all files together, returned."""
    passed: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)


def _environment(folder: Path) -> dict[str, str]:
    """Give the tests an empty user folder, so that they never see the real MO2 and Vortex data."""
    environment = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1",
                   "PYTHONUSERBASE": site.getuserbase()}  # packages installed with "pip install --user"
    for name, part in (("APPDATA", "Roaming"), ("LOCALAPPDATA", "Local"), ("USERPROFILE", "home"), ("TEMP", "temp"),
                       ("TMP", "temp")):
        (folder / part).mkdir(parents=True, exist_ok=True)
        environment[name] = str(folder / part)
    return environment


def _run_file(path: Path, folder: Path) -> Result:
    report = folder / "result.xml"
    command = [sys.executable, "-m", "pytest", "-q", "--tb=short", "--show-capture=no", "-p", "no:cacheprovider",
               f"--junitxml={report}", str(path)]
    output, ended = "", "the test process ended without a result"
    environment = _environment(folder)
    try:
        process = subprocess.run(command, cwd=ROOT, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=TIME_LIMIT)
        output, code = process.stdout, process.returncode
    except subprocess.TimeoutExpired:
        code, ended = -1, f"stopped after {TIME_LIMIT} seconds"
    result = Result()
    if report.is_file():
        for case in ElementTree.parse(report).iter("testcase"):
            name = f"{path.name}::{case.get('name')}"
            problem = next((item for item in case if item.tag in ("failure", "error")), None)
            skipped = case.find("skipped")
            if problem is not None:
                result.failed.append((name, (problem.text or problem.get("message") or "").strip()))
            elif skipped is not None:
                result.skipped.append((name, skipped.get("message") or ""))
            else:
                result.passed += 1
    if code != 0 and not result.failed:  # for example a crash of Python or a file without tests
        result.failed.append((path.name, f"{ended} (exit code {code})\n{output[-3000:]}".strip()))
    return result


def run(files: list[Path], jobs: int) -> Result:
    """Run the files, ``jobs`` at a time, and return the result of all."""
    total = Result()
    # Large files first: then no long one is left over at the end.
    files = sorted(files, key=lambda path: path.stat().st_size, reverse=True)
    with tempfile.TemporaryDirectory(prefix="mmt-tests-", ignore_cleanup_errors=True) as temporary:
        with ThreadPoolExecutor(jobs) as pool:
            running = {pool.submit(_run_file, path, Path(temporary) / str(index)): path
                       for index, path in enumerate(files)}
            for number, done in enumerate(as_completed(running), 1):
                result = done.result()
                total.passed += result.passed
                total.failed += result.failed
                total.skipped += result.skipped
                state = f"{len(result.failed)} FAILED" if result.failed else f"{result.passed} passed"
                print(f"[{number:3}/{len(files)}] {running[done].name:60} {state}", flush=True)
    return total


def summary(result: Result, files: int, seconds: float) -> str:
    lines = [f"Result: {'FAILED' if result.failed else 'OK'}", f"  Test files: {files}", f"  Passed:     {result.passed}",
             f"  Failed:     {len(result.failed)}", f"  Skipped:    {len(result.skipped)}",
             f"  Duration:   {int(seconds) // 60}:{int(seconds) % 60:02} min"]
    if result.failed:
        lines += ["", "Failed tests:"]
        for name, reason in sorted(result.failed):
            lines += [f"- {name}", *(f"    {line}" for line in reason.splitlines())]
    if result.skipped:
        lines += ["", "Skipped tests and why:", *(f"- {name}: {reason}" for name, reason in sorted(result.skipped))]
    return "\n".join(lines) + "\n"


def _pytest_is_ready(interactive: bool) -> bool:
    if importlib.util.find_spec("pytest") is not None:
        return True
    print("The tests need the Python package pytest, which is not installed.")
    if interactive and input("Install it now with pip? [y/N] ").strip().casefold() in ("y", "yes", "j", "ja"):
        subprocess.run([sys.executable, "-m", "pip", "install", "pytest>=8"], check=False)
        importlib.invalidate_caches()
        return importlib.util.find_spec("pytest") is not None
    print(f'Install it with: "{sys.executable}" -m pip install pytest')
    return False


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run all tests and show one result.")
    parser.add_argument("names", nargs="*", help="run only test files with one of these texts in their name")
    parser.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 1), help="test files to run at a time")
    options = parser.parse_args(arguments)
    if not _pytest_is_ready(sys.stdin is not None and sys.stdin.isatty()):
        return 2
    files = [path for path in TESTS.glob("test_*.py")
             if not options.names or any(name.casefold() in path.name.casefold() for name in options.names)]
    if not files:
        print("No test file has this name.")
        return 2
    started = time.monotonic()
    result = run(files, max(1, options.jobs))
    text = summary(result, len(files), time.monotonic() - started)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(text, encoding="utf-8")
    print(f"\n{text}\nSaved as {REPORT}")
    return 1 if result.failed else 0


def _opened_by_double_click() -> bool:
    """A console that only this program uses closes at the end, and the result with it."""
    if os.name != "nt" or sys.stdin is None or not sys.stdin.isatty():
        return False
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32")
    processes = (ctypes.c_uint32 * 8)()
    count = kernel32.GetConsoleProcessList(processes, 8)
    others = set(processes[:count]) - {os.getpid()}
    if not others or count > 8 or others != {os.getppid()}:
        return not others
    # The other one is a shell, or the launcher py.exe of the double-click.
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(kernel32.OpenProcess(0x1000, False, os.getppid()))  # query limited information
    name, size = ctypes.create_unicode_buffer(1024), ctypes.c_uint32(1024)
    known = kernel32.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size))
    kernel32.CloseHandle(handle)
    return bool(known) and Path(name.value).name.casefold() in ("py.exe", "pyw.exe", "python.exe")


if __name__ == "__main__":
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # a console may not know every character of a test name
    code = main()
    if _opened_by_double_click():
        input("\nPress Enter to close this window.")
    raise SystemExit(code)
