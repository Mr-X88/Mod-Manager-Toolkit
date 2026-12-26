# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Small MCP server (stdio) that lets an AI client test MMT without log spam.

A run sends no progress. Its answer is the finished ``summary.log``, shortened to
a fixed size. All other logs stay on disk and are read only on request, by search
text and line limit. Start: ``python -m mo2_vortex_bridge.mcp_server --test-root DIR``
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from .version import APP_VERSION

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SUMMARY_CHARS = 6_000
LOG_CHARS = 8_000
LINE_CHARS = 400
MAX_LINES = 200
MAX_WAIT = 50  # stay below the 60 s request limit that many MCP clients use

_TEXT = {"type": "string"}
_FLAG = {"type": "boolean"}
_WAIT = {"type": "integer", "minimum": 0, "maximum": MAX_WAIT, "description": f"Seconds to wait, default {MAX_WAIT}."}
TOOLS: list[dict[str, Any]] = [
    {
        "name": "mmt_run",
        "description": (
            "Run one MMT test and return only its summary.log. transfer: MO2/Vortex profile to MO2/Vortex. "
            "collection_import: Collection file into Vortex or MO2. The manager is detected from the folder "
            "(state.v2 = Vortex). Writes are limited to the test root. If the answer says 'running', call mmt_result."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "operation": {"type": "string", "enum": ["transfer", "collection_import"]},
                "source": {**_TEXT, "description": "Manager folder, or the Collection file. Relative to the test root."},
                "target": {**_TEXT, "description": "Manager folder inside the test root."},
                "source_profile": {**_TEXT, "description": "Name or id. A wrong name returns the available ones."},
                "target_profile": {**_TEXT, "description": "New profile name; for a Vortex Collection an existing profile."},
                "game": {**_TEXT, "description": "Only if it cannot be detected."},
                "overwrite": _FLAG,
                "include_mod_files": _FLAG,
                "downloads": {**_TEXT, "description": "Folder with source archives."},
                "collection_name": _TEXT,
                "as_collection": {**_FLAG, "description": "Vortex target: native Collection (default) or plain profile."},
                "selection": {"type": "object", "description": "Changed data options, e.g. {\"mod_rules\": false}."},
                "vortex_exe": {**_TEXT, "description": "Only for a file-backed state.v2."},
                "wait_seconds": _WAIT,
            },
            "required": ["operation", "source", "target"],
        },
    },
    {
        "name": "mmt_result",
        "description": "Wait for the current run, or repeat the summary of the last or a named run.",
        "inputSchema": {"type": "object", "properties": {"run": _TEXT, "wait_seconds": _WAIT}},
    },
    {
        "name": "mmt_read_log",
        "description": (
            "Read part of another log, only when summary.log is not enough. Prefer 'search'. "
            "Without search or from_line it returns the last lines."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "log": {**_TEXT, "description": "File name from the 'Other logs' line, e.g. debug.log."},
                "run": {**_TEXT, "description": "Default: last run."},
                "search": {**_TEXT, "description": "Case-insensitive text."},
                "from_line": {"type": "integer", "minimum": 1},
                "max_lines": {"type": "integer", "minimum": 1, "maximum": MAX_LINES, "description": "Default 40."},
            },
            "required": ["log"],
        },
    },
    {
        "name": "mmt_cancel",
        "description": "Cancel the current run. MMT rolls the target back.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class ToolError(Exception):
    """A problem that is returned to the client as a tool error."""


def shorten(lines: list[str], limit: int, hint: str) -> str:
    """Join lines up to a character limit and say how many were left out."""
    kept: list[str] = []
    used = 0
    for index, line in enumerate(lines):
        line = line if len(line) <= LINE_CHARS else line[:LINE_CHARS] + " […]"
        if used + len(line) + 1 > limit:
            kept.append(f"[{len(lines) - index} more line(s) not shown; {hint}]")
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join(kept)


PROBLEM = re.compile(r"^\S+ (WARNING|ERROR|CRITICAL) \[[^]]*\] \[part=([^]]*)\] (.*)$")
SIMILAR_SHOWN = 2


def group_problems(lines: list[str]) -> list[str]:
    """Show two examples of each kind of warning and count the rest.

    Two warnings are alike when the same code line wrote them with the same
    beginning. Errors are never grouped. Time and run id are dropped.
    """
    result: list[str] = []
    counts: dict[tuple[str, str], int] = {}
    last: dict[tuple[str, str], int] = {}
    for line in lines:
        match = PROBLEM.match(line)
        if match is None:
            result.append(line)
            continue
        level, part, message = match.groups()
        part = part.replace("mo2_vortex_bridge/", "")
        key = (part, message[:25])
        counts[key] = counts.get(key, 0) + 1
        if level != "WARNING" or counts[key] <= SIMILAR_SHOWN:
            last[key] = len(result)
            result.append(f"{level} {part}: {message}")
    for key, index in last.items():
        if result[index].startswith("WARNING ") and counts[key] > SIMILAR_SHOWN:
            hidden = f"  (+{counts[key] - SIMILAR_SHOWN} similar)"
            result[index] = result[index][:LINE_CHARS - len(hidden)] + hidden
    return result


class TestRunner:
    """Owns the test root and at most one running child process."""

    __test__ = False  # not a pytest class

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()
        self.logs = self.root / "logs"
        self.work = self.root / "mcp"
        self.process: subprocess.Popen[bytes] | None = None
        self.job: Path | None = None
        self.lock = threading.Lock()

    # ------------------------------------------------------------------ runs
    def run(self, arguments: dict[str, Any]) -> str:
        wait = self._wait_seconds(arguments)
        job = {key: value for key, value in arguments.items() if key != "wait_seconds"}
        if job.get("operation") not in {"transfer", "collection_import"}:
            raise ToolError("operation must be 'transfer' or 'collection_import'.")
        for key in ("source", "target"):
            if not isinstance(job.get(key), str) or not job[key].strip():
                raise ToolError(f"'{key}' is required.")
            job[key] = str(self.root / Path(job[key]).expanduser())
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                raise ToolError("A run is still active. Use mmt_result or mmt_cancel.")
            self._start(job)
        return self.result({"wait_seconds": wait})

    def _start(self, job: dict[str, Any]) -> None:
        from .dependency_setup import dependency_target_directory

        home = self.root / "home"
        folders = {"USERPROFILE": home, "APPDATA": home / "AppData" / "Roaming",
                   "LOCALAPPDATA": home / "AppData" / "Local", "PROGRAMDATA": home / "ProgramData"}
        for folder in (self.work, *folders.values()):
            folder.mkdir(parents=True, exist_ok=True)
        for old in self.work.glob("job.*"):
            old.unlink()
        # Resolve the installed LevelDB package before LOCALAPPDATA is redirected.
        job.update(test_root=str(self.root), dependencies=str(dependency_target_directory()))
        self.job = self.work / "job.json"
        self.job.write_text(json.dumps(job), encoding="utf-8")
        environment = {
            **os.environ, **{key: str(value) for key, value in folders.items()},
            "PYTHONUTF8": "1", "MVTB_LOG_RETENTION_DAYS": "0",
            "PYTHONPATH": os.pathsep.join(filter(None, (
                str(Path(__file__).resolve().parents[1]), os.environ.get("PYTHONPATH")))),
        }
        for name in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
            environment.pop(name, None)
        with (self.work / "worker.log").open("wb") as output:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "mo2_vortex_bridge.headless_run", str(self.job)],
                stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT,
                cwd=self.root, env=environment,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

    def result(self, arguments: dict[str, Any]) -> str:
        if arguments.get("run"):
            return self._report(self._run_folder(arguments["run"]))
        process, job = self.process, self.job
        if process is None or job is None:
            return self._report(self._run_folder(None))
        try:
            process.wait(timeout=self._wait_seconds(arguments))
        except subprocess.TimeoutExpired:
            return "Status: running. Call mmt_result to wait for the summary."
        outcome_file = job.with_suffix(".outcome")
        if not outcome_file.is_file():
            raise ToolError(f"The test process ended unexpectedly (exit code {process.returncode}).\n"
                            + self._worker_tail())
        outcome = json.loads(outcome_file.read_text(encoding="utf-8"))
        if outcome.get("status") == "cancelled" and not outcome.get("run"):
            return f"Status: cancelled. {outcome.get('message')}"
        if not outcome.get("run"):
            raise ToolError(f"The run did not start. {outcome.get('message')}")
        return self._report(self.logs / outcome["run"])

    def cancel(self, _arguments: dict[str, Any]) -> str:
        process = self.process
        if process is None or process.poll() is not None:
            return "No run is active."
        self.close()
        return "Cancellation requested. Call mmt_result for the summary."

    def close(self) -> None:
        """Closing the child's stdin asks it to stop at a safe point and roll back."""
        if self.process is not None and self.process.stdin is not None:
            try:
                self.process.stdin.close()
            except OSError:
                pass

    # ------------------------------------------------------------------ logs
    def read_log(self, arguments: dict[str, Any]) -> str:
        folder = self._run_folder(arguments.get("run"))
        names = {item.name.casefold(): item for item in folder.iterdir() if item.is_file()}
        path = names.get(str(arguments.get("log") or "").casefold())
        if path is None:
            raise ToolError(f"Unknown log. Available: {self._other_logs(folder, everything=True)}")
        limit = self._integer(arguments, "max_lines", 40, 1, MAX_LINES)
        start = self._integer(arguments, "from_line", 1, 1, sys.maxsize)
        search = str(arguments.get("search") or "").casefold()
        shown: list[str] = []
        total = found = 0
        with path.open(encoding="utf-8", errors="replace") as handle:
            for total, line in enumerate(handle, 1):
                if total < start or (search and search not in line.casefold()):
                    continue
                found += 1
                # A plain call shows the end of the log, all others show the first hits.
                if not search and "from_line" not in arguments:
                    shown = shown[-(limit - 1):] if limit > 1 else []
                elif len(shown) >= limit:
                    continue
                shown.append(f"{total}: {line.rstrip()}")
        head = f"{folder.name}/{path.name}: {total} lines, {found} matching, {len(shown)} selected"
        return head + "\n" + shorten(shown, LOG_CHARS, "narrow 'search' or use 'from_line'")

    def _run_folder(self, name: Any) -> Path:
        folders = sorted((item for item in self.logs.iterdir() if item.is_dir()),
                         key=lambda item: item.stat().st_mtime) if self.logs.is_dir() else []
        if not folders:
            raise ToolError("There is no run yet.")
        if not name:
            return max(folders, key=lambda item: int(item.name.split("_")[0]) if item.name[0].isdigit() else 0)
        for folder in folders:
            if str(name) in {folder.name, folder.name.split("_")[0]}:
                return folder
        raise ToolError(f"Unknown run. Last runs: {', '.join(item.name for item in folders[-5:])}")

    def _report(self, folder: Path) -> str:
        summary = folder / "summary.log"
        if not summary.is_file():
            raise ToolError(f"{folder.name} has no summary.log.")
        lines = [line for line in summary.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
        text = shorten(group_problems(lines), SUMMARY_CHARS, "read summary.log with mmt_read_log")
        return f"Run: {folder.name}\n{text}\nOther logs: {self._other_logs(folder)}"

    @staticmethod
    def _other_logs(folder: Path, *, everything: bool = False) -> str:
        # Fresh logs contain only a short version header; do not advertise those.
        items = [item for item in sorted(folder.iterdir()) if item.is_file()
                 and (everything or (item.name != "summary.log" and item.stat().st_size > 120))]
        return ", ".join(f"{item.name} ({max(1, item.stat().st_size // 1024)} KB)" for item in items) or "none"

    def _worker_tail(self) -> str:
        from .privacy import redact_sensitive_text

        text = (self.work / "worker.log").read_text(encoding="utf-8", errors="replace")
        return redact_sensitive_text("\n".join(text.splitlines()[-15:]))[-2_000:]

    # ------------------------------------------------------------- arguments
    @staticmethod
    def _integer(arguments: dict[str, Any], key: str, default: int, low: int, high: int) -> int:
        value = arguments.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ToolError(f"'{key}' must be a whole number.")
        return max(low, min(high, value))

    def _wait_seconds(self, arguments: dict[str, Any]) -> int:
        return self._integer(arguments, "wait_seconds", MAX_WAIT, 0, MAX_WAIT)


class Server:
    """Newline-delimited JSON-RPC 2.0, as required by the MCP stdio transport."""

    def __init__(self, runner: TestRunner, output: Any) -> None:
        self.output = output
        self.output_lock = threading.Lock()
        self.tools = {
            "mmt_run": runner.run, "mmt_result": runner.result,
            "mmt_read_log": runner.read_log, "mmt_cancel": runner.cancel,
        }

    def send(self, message: dict[str, Any]) -> None:
        with self.output_lock:
            self.output.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=True) + "\n")
            self.output.flush()

    def error(self, request_id: Any, code: int, message: str) -> None:
        self.send({"id": request_id, "error": {"code": code, "message": message}})

    def call_tool(self, request_id: Any, name: str, arguments: dict[str, Any]) -> None:
        failed = False
        try:
            text = self.tools[name](arguments)
        except ToolError as exc:
            text, failed = str(exc), True
        except Exception as exc:  # a broken call must not end the server
            text, failed = f"{type(exc).__name__}: {exc}", True
        self.send({"id": request_id, "result": {"content": [{"type": "text", "text": text}], "isError": failed}})

    def handle(self, line: str) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            self.error(None, -32700, "Parse error")
            return
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            if not (isinstance(message, dict) and ("result" in message or "error" in message)):
                self.error(None, -32600, "Invalid request")
            return
        if "id" not in message:
            return  # notifications need no answer
        request_id, method = message["id"], message["method"]
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "initialize":
            wanted = params.get("protocolVersion")
            self.send({"id": request_id, "result": {
                "protocolVersion": wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mod-manager-toolkit", "version": APP_VERSION},
                "instructions": "Judge a run by its summary. Read other logs only if the summary does not explain a problem.",
            }})
        elif method == "ping":
            self.send({"id": request_id, "result": {}})
        elif method == "tools/list":
            self.send({"id": request_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            arguments = params.get("arguments")
            if params.get("name") not in self.tools or not isinstance(arguments or {}, dict):
                self.error(request_id, -32602, "Unknown tool or invalid arguments")
                return
            # Waiting for a run must not block ping, cancel or log requests.
            threading.Thread(target=self.call_tool, args=(request_id, params["name"], arguments or {}),
                             daemon=True).start()
        else:
            self.error(request_id, -32601, f"Method not found: {method}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mmt-mcp", description="MCP server for testing MMT with an AI client")
    parser.add_argument("--test-root", type=Path, default=os.environ.get("MMT_TEST_ROOT"),
                        help="Folder with the test copies. Runs outside it are refused.")
    options = parser.parse_args(argv)
    if options.test_root is None or not Path(options.test_root).is_dir():
        parser.error("--test-root must be an existing folder")
    root = Path(options.test_root).expanduser().resolve()
    if root == Path(root.anchor) or root == Path.home().resolve():
        parser.error("--test-root must be a separate folder, not a drive or your user folder")
    runner = TestRunner(root)
    sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    server = Server(runner, sys.stdout)
    try:
        for line in sys.stdin:
            if line.strip():
                server.handle(line)
    except KeyboardInterrupt:
        pass
    finally:
        runner.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
