"""Consistent per-run logging with a concise fifth summary log."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import re
import uuid
from collections import Counter
from copy import copy
from datetime import datetime
from itertools import takewhile
from pathlib import Path
from typing import Any
import os
import shutil
import traceback

from .privacy import redact_sensitive_text
from .version import APP_VERSION, app_display_name


def _source_location(record: logging.LogRecord) -> str:
    """Return a privacy-safe source-code location for a logged problem.

    Exception records point at the innermost traceback frame (where the
    exception actually occurred) and also retain the line that logged it.
    Ordinary warnings point at the code that detected/reported the problem.
    Absolute user-specific paths are deliberately never written.
    """
    def frame_label(filename: str, function: str, lineno: int) -> str:
        path = Path(filename)
        parts = path.parts
        if "mo2_vortex_bridge" in parts:
            index = parts.index("mo2_vortex_bridge")
            module_path = "/".join(parts[index:])
        elif "tests" in parts:
            index = parts.index("tests")
            module_path = "/".join(parts[index:])
        else:
            module_path = path.name
        return f"{module_path}::{function or '<module>'}:L{lineno}"

    logged_at = frame_label(record.pathname, record.funcName, record.lineno)
    if record.exc_info and record.exc_info[2] is not None:
        try:
            frames = traceback.extract_tb(record.exc_info[2])
            if frames:
                frame = frames[-1]
                fault_at = frame_label(frame.filename, frame.name, frame.lineno)
                if fault_at != logged_at:
                    return f"fault={fault_at}; logged_at={logged_at}"
        except Exception:
            pass
    return logged_at


class ComponentLocationFormatter(logging.Formatter):
    """Add the originating module, function and line to diagnostic logs."""

    def format(self, record: logging.LogRecord) -> str:
        record.component_location = _source_location(record)
        return super().format(record)


def mod_issue_group_extra(
    category: str,
    mods: list[str | dict[str, Any]] | tuple[str | dict[str, Any], ...],
    *,
    issue: str | None = None,
    profile: str | None = None,
    file: str | None = None,
    details: str | None = None,
) -> dict[str, Any]:
    """Build structured logging metadata for a group of affected mods.

    The normal warning remains in the chronological logs. This extra payload
    lets the dedicated Mod Issues.log group affected mods by issue category,
    severity and problem description without expanding summary.log.
    """
    records: list[dict[str, str]] = []
    for item in mods:
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("mod") or "").strip()
            row = {
                "name": name,
                "profile": str(item.get("profile") or profile or "").strip(),
                "file": str(item.get("file") or file or "").strip(),
                "details": str(item.get("details") or details or "").strip(),
            }
        else:
            row = {
                "name": str(item or "").strip(),
                "profile": str(profile or "").strip(),
                "file": str(file or "").strip(),
                "details": str(details or "").strip(),
            }
        if row["name"]:
            records.append(row)
    return {
        "mvtb_mod_issue_group": {
            "category": str(category or "Other mod issue").strip() or "Other mod issue",
            "issue": str(issue or category or "Mod issue").strip(),
            "mods": records,
        }
    }


def _safe_issue_cell(value: Any) -> str:
    text = redact_sensitive_text(str(value or "")).replace("\r", " ").replace("\n", " ")
    return text.replace("|", "\\|").strip()


def _render_mod_issue_sections(groups: dict[str, dict[str, Any]]) -> list[str]:
    """Render compact per-issue mod lists for the dedicated issue log.

    One section is produced for each category + severity + problem description.
    A mod affected by multiple issue types therefore appears in each relevant
    section, while repeated row details are shown only once where possible.
    """
    lines: list[str] = []
    severity_order = {"CRITICAL": 0, "ERROR": 1, "WARNING": 2}
    ordered_groups = sorted(
        groups.values(),
        key=lambda group: (
            severity_order.get(str(group.get("severity") or "WARNING").upper(), 3),
            str(group.get("category") or "").casefold(),
            str(group.get("issue") or "").casefold(),
        ),
    )
    for group in ordered_groups:
        rows = list(group.get("mods", {}).values())
        if not rows:
            continue
        severity = str(group.get("severity") or "WARNING").upper()
        category = _safe_issue_cell(group.get("category") or "Other mod issue")
        issue = _safe_issue_cell(group.get("issue") or category)
        rows.sort(key=lambda value: (
            str(value.get("name") or "").casefold(),
            str(value.get("profile") or "").casefold(),
            str(value.get("file") or "").casefold(),
            str(value.get("details") or "").casefold(),
        ))

        detail_values = {
            str(row.get("details") or "").strip()
            for row in rows if str(row.get("details") or "").strip()
        }
        lines.extend([
            f"{severity} — {category}",
            f"Problem: {issue}",
            f"Affected mods ({len(rows)}):",
        ])
        # If every mod carries the same supplemental note, show it once for
        # the group instead of repeating it on every line.
        if len(detail_values) == 1:
            lines.append(f"Note: {_safe_issue_cell(next(iter(detail_values)))}")

        for row in rows:
            name = _safe_issue_cell(row.get("name"))
            metadata: list[str] = []
            profile = _safe_issue_cell(row.get("profile"))
            file_name = _safe_issue_cell(row.get("file"))
            if profile:
                metadata.append(f"Profile: {profile}")
            if file_name:
                metadata.append(f"File: {file_name}")
            details = str(row.get("details") or "").strip()
            if details and len(detail_values) > 1:
                metadata.append(f"Details: {_safe_issue_cell(details)}")
            suffix = f" — {'; '.join(metadata)}" if metadata else ""
            lines.append(f"- {name}{suffix}")
        lines.append("")

    while lines and not lines[-1]:
        lines.pop()
    return lines


class SummaryIssueHandler(logging.Handler):
    """Collect WARNING, ERROR and CRITICAL records for summary.log only."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.issues: list[str] = []
        self.mod_issue_groups: dict[str, dict[str, Any]] = {}
        self._seen: set[tuple[int, str]] = set()

    def _collect_mod_issue_group(self, payload: Any, severity: str = "WARNING") -> None:
        if not isinstance(payload, dict):
            return
        category = str(payload.get("category") or "Other mod issue").strip() or "Other mod issue"
        issue = str(payload.get("issue") or category).strip() or category
        normalized_severity = str(severity or "WARNING").upper()
        # Keep different severities and problem descriptions in separate
        # sections, even when they share the same high-level category.
        group_key = "\x1f".join((
            category.casefold(), normalized_severity.casefold(), issue.casefold(),
        ))
        group = self.mod_issue_groups.setdefault(group_key, {
            "category": category,
            "issue": issue,
            "severity": normalized_severity,
            "mods": {},
        })
        raw_mods = payload.get("mods")
        if not isinstance(raw_mods, (list, tuple)):
            return
        for raw in raw_mods:
            if isinstance(raw, str):
                raw = {"name": raw}
            if not isinstance(raw, dict):
                continue
            row = {
                "name": redact_sensitive_text(str(raw.get("name") or raw.get("mod") or "")).strip(),
                "severity": normalized_severity,
                "profile": redact_sensitive_text(str(raw.get("profile") or "")).strip(),
                "file": redact_sensitive_text(str(raw.get("file") or "")).strip(),
                "details": redact_sensitive_text(str(raw.get("details") or "")).strip(),
            }
            if not row["name"]:
                continue
            row_key = "\x1f".join(row[field].casefold() for field in ("severity", "name", "profile", "file", "details"))
            group["mods"].setdefault(row_key, row)

    @classmethod
    def _is_problem(cls, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.WARNING

    def emit(self, record: logging.LogRecord) -> None:
        if not self._is_problem(record):
            return
        try:
            self._collect_mod_issue_group(
                getattr(record, "mvtb_mod_issue_group", None),
                getattr(record, "levelname", "WARNING"),
            )
            # summary.log is the compact operator-facing report, not a second
            # debug.log. Keep the exception type/message and source location,
            # but leave full Python tracebacks in the detailed run logs.
            summary_record = copy(record)
            summary_record.exc_info = None
            summary_record.exc_text = None
            message = self.format(summary_record).strip()
            if isinstance(getattr(record, "mvtb_mod_issue_group", None), dict):
                # Full affected-mod lists live in Mod Issues.log. Do not copy
                # the abbreviated "First entries" sample into summary.log.
                message = re.sub(r"\s+First entries:\s*.*$", "", message, flags=re.IGNORECASE).rstrip()
            if record.exc_info and record.exc_info[0] is not None:
                exception_type = getattr(record.exc_info[0], "__name__", str(record.exc_info[0]))
                exception_message = str(record.exc_info[1] or "").strip()
                fault_location = _source_location(record)
                exception_line = f"Exception: {exception_type}"
                if exception_message:
                    exception_line += f": {exception_message}"
                if fault_location and fault_location != f"{record.pathname}::{record.funcName}:L{record.lineno}":
                    exception_line += f" ({fault_location})"
                message = f"{message} | {exception_line}"
            message = redact_sensitive_text(message).strip()
            if not message:
                return
            # The same logical warning may be emitted more than once by a
            # retry path. Keep one copy in the compact summary while the full
            # chronological detail remains available in the normal logs.
            key = (record.levelno, redact_sensitive_text(record.getMessage()).strip())
            if key in self._seen:
                return
            self._seen.add(key)
            self.issues.append(message)
        except Exception:
            # Summary collection must never break the operation being logged.
            return


NO_EFFECT_HEADING = "FOMOD options without effect found and not activated (the installed files are the same):"
MOD_TOOLS_HEADING = "Tools added or corrected (MMTools list):"


class FomodMethodCounter(logging.Handler):
    """Remember for every mod which reconstruction method gave the FOMOD choices."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.methods: dict[str, str] = {}
        self.no_effect: dict[str, str] = {}
        self.mod_tools: dict[str, str] = {}

    def emit(self, record: logging.LogRecord) -> None:
        entry = getattr(record, "mvtb_fomod_method", None)
        if entry:
            self.methods[entry[0]] = entry[1]
        entry = getattr(record, "mvtb_fomod_no_effect", None)
        if entry:
            self.no_effect[entry[0]] = entry[1]
        entry = getattr(record, "mvtb_mod_tool", None)
        if entry:
            self.mod_tools[entry[0]] = entry[1]

    def summary(self) -> str:
        counts = Counter(self.methods.values())
        return ", ".join(f"{name}: {counts[name]}" for name in sorted(counts, key=lambda name: (name == "not resolved", name)))


def no_effect_notice(log_dir: str | Path, heading: str, *, limit: int = 15) -> str:
    """Return the options without effect of a finished run for its completion window."""
    return _summary_notice(log_dir, NO_EFFECT_HEADING, heading, limit)


def mod_tools_notice(log_dir: str | Path, heading: str, *, limit: int = 15) -> str:
    """Return the tools a finished run has added or corrected for its completion window."""
    return _summary_notice(log_dir, MOD_TOOLS_HEADING, heading, limit)


def _summary_notice(log_dir: str | Path, section: str, heading: str, limit: int) -> str:
    try:
        lines = (Path(log_dir) / "summary.log").read_text(encoding="utf-8", errors="replace").splitlines()
        lines = lines[lines.index(section) + 1:]
    except (OSError, ValueError):
        return ""
    found = [line.strip() for line in takewhile(lambda line: line.startswith("  - "), lines)]
    return "\n".join([heading, *found[:limit], *(["…"] if len(found) > limit else [])])


class RunContext:
    def __init__(self, run_id: str, run_dir: Path, logger: logging.Logger,
                 operation: str, summary_handler: SummaryIssueHandler):
        self.run_id = run_id
        self.run_dir = run_dir
        self.logger = logger
        self.operation = operation
        self.summary_handler = summary_handler
        self.fomod_methods = FomodMethodCounter()
        logger.addHandler(self.fomod_methods)
        self.summary_data: dict[str, Any] = {}
        # Optional, operation-specific context shown directly below Operation
        # in summary.log. Values are supplied by the worker from the validated
        # selections actually used for the run.
        self.operation_details: dict[str, str] = {}
        self.summary_written = False
        self.debug_trace_written = False


def gui_log_preview(message: Any, *, max_characters: int = 12_000) -> str:
    """Bound the text inserted into Tk while keeping full disk logs untouched.

    A few diagnostic records can include large JSON descriptors or metadata
    payloads. Inserting a single multi-megabyte line into a Tk Text widget can
    stall the entire event loop even when the export worker itself is threaded.
    File handlers receive the original record; only the UI queue preview is
    shortened.
    """
    text = str(message)
    limit = max(512, int(max_characters))
    if len(text) <= limit:
        return text
    marker = "\n… [GUI preview shortened; complete entry remains in the run log] …\n"
    available = max(0, limit - len(marker))
    head = (available * 3) // 4
    tail = available - head
    return text[:head] + marker + (text[-tail:] if tail else "")


class PrivacyRedactionFilter(logging.Filter):
    """Redact known per-user roots before a log record is persisted or displayed."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = redact_sensitive_text(record.getMessage())
            record.args = ()
            if record.exc_info and record.exc_info[0] is not None:
                # logging.Formatter normally writes absolute source/build paths
                # from traceback frames. Cache a scrubbed rendering so those
                # paths cannot leak into debug/application logs or GUI previews.
                try:
                    formatted_exception = logging.Formatter().formatException(record.exc_info)
                    record.exc_text = redact_sensitive_text(formatted_exception)
                except Exception:
                    record.exc_text = "Traceback details were omitted for privacy."
            if record.stack_info:
                record.stack_info = redact_sensitive_text(record.stack_info)
        except Exception:
            # Logging must never break the operation being diagnosed.
            pass
        return True


class DeferredScanLogHandler(logging.Handler):
    """Keep Scan Source diagnostics in memory until a real operation starts.

    Scan buttons are exploratory UI actions, not standalone jobs. Their log
    records are collected without opening a log directory and are replayed at
    the beginning of the next transfer/export/import/backup run.
    """

    def __init__(self, operation: str) -> None:
        super().__init__(level=logging.DEBUG)
        self.operation = str(operation or "source-scan")
        self.entries: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            if record.exc_info and record.exc_info[2] is not None:
                message = message + "\n" + "".join(traceback.format_exception(*record.exc_info)).rstrip()
            self.entries.append({
                "operation": self.operation,
                "timestamp": datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="seconds"),
                "level": int(record.levelno),
                "message": redact_sensitive_text(message),
            })
        except Exception:
            # Capturing a scan diagnostic must never interrupt source discovery.
            return


def create_deferred_scan_logger(operation: str) -> tuple[logging.Logger, DeferredScanLogHandler]:
    """Create a file-free logger whose records can be attached to the next run."""
    logger_name = f"mvtb.scan.{uuid.uuid4().hex}"
    # A standalone Logger avoids registering an otherwise empty logger forever
    # in logging.Manager for every temporary source scan.
    logger = logging.Logger(logger_name, level=logging.DEBUG)
    logger.propagate = False

    collector = DeferredScanLogHandler(operation)
    collector.addFilter(PrivacyRedactionFilter())
    logger.addHandler(collector)
    logger.info("Scan Source started: operation=%s", operation)
    return logger, collector


def finish_deferred_scan_logger(logger: logging.Logger) -> None:
    """Close in-memory/GUI handlers without creating or finalizing disk logs."""
    for handler in list(logger.handlers):
        try:
            handler.flush()
            handler.close()
        finally:
            logger.removeHandler(handler)


class DependencyEventFilter(logging.Filter):
    """Route dependency/requirement diagnostics to Dependencies.log only."""
    TOKENS = (
        "dependency", "dependencies", "requirement", "requirements",
        "mod-rule", "mod rule",
        "cyclic rules",
    )

    @classmethod
    def matches(cls, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage().casefold()
        except Exception:
            return False
        return any(token in message for token in cls.TOKENS)

    def filter(self, record: logging.LogRecord) -> bool:
        return self.matches(record)


class FomodEventFilter(logging.Filter):
    """Route installer/FOMOD diagnostics to FOMOD.log only."""
    TOKENS = (
        "fomod", "moduleconfig", "module config", "installerchoices",
        "installer choices", "installer selection", "installer selections",
    )

    @classmethod
    def matches(cls, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage().casefold()
        except Exception:
            return False
        return any(token in message for token in cls.TOKENS)

    def filter(self, record: logging.LogRecord) -> bool:
        return self.matches(record)


def _is_specialized_record(record: logging.LogRecord) -> bool:
    """Whether a record belongs in one of the dedicated diagnostic logs."""
    return DependencyEventFilter.matches(record) or FomodEventFilter.matches(record)


class TransferEventFilter(logging.Filter):
    """Route transfer-detail INFO records to transfer.log only."""
    TOKENS = (
        "active-only", "profile cloned", "profile created", "profile exported",
        "handoff prepared", "matched", "unmatched", "no unique", "duplicate",
        "metadata to mo2", "imported to",
        "archive", "transfer result", "starting transfer", "parsed vortex profile membership",
        "converted vortex export",
        "source=", "target=", "excluded disabled", "excluded non-active",
        "transfer sample trace", "preserved vortex rule metadata enrichment",
    )

    @classmethod
    def matches(cls, record: logging.LogRecord) -> bool:
        if record.levelno != logging.INFO or _is_specialized_record(record):
            return False
        message = record.getMessage().casefold()
        if message.startswith(("mod matching ", "vortex rule diagnostic:")):
            return False
        return any(token in message for token in cls.TOKENS)

    def filter(self, record: logging.LogRecord) -> bool:
        return self.matches(record)


class ModMatchingEventFilter(logging.Filter):
    """Route shared matcher results, except dedicated dependency/FOMOD traces."""
    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.INFO or _is_specialized_record(record):
            return False
        message = record.getMessage().casefold()
        return message.startswith((
            "mod matching ", "vortex rule diagnostic:", "vortex rule diagnostic summary:",
        ))


class ApplicationEventFilter(logging.Filter):
    """Keep application.log for non-transfer, non-matching INFO events."""
    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno != logging.INFO or _is_specialized_record(record):
            return False
        message = record.getMessage().casefold()
        if message.startswith(("mod matching ", "vortex rule diagnostic:", "vortex rule diagnostic summary:")):
            return False
        return not TransferEventFilter.matches(record)


class NonSpecializedEventFilter(logging.Filter):
    """Keep categorized dependency/FOMOD records out of the general debug log."""
    def filter(self, record: logging.LogRecord) -> bool:
        return not _is_specialized_record(record)


class ExactLevelFilter(logging.Filter):
    """Allow only one exact severity into a dedicated log stream."""
    def __init__(self, level: int) -> None:
        super().__init__()
        self.level = level

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno == self.level


class DebugAndExceptionTraceFilter(logging.Filter):
    """Keep DEBUG detail and full exception tracebacks out of summary.log."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno == logging.DEBUG or (
            record.levelno >= logging.WARNING and record.exc_info is not None
        )


def _version_header() -> str:
    return f"{app_display_name()} | Version: {APP_VERSION}\n\n"


def _initialize_log_file(path: Path) -> None:
    """Create an empty per-run log with the current version as its first line."""
    path.write_text(_version_header(), encoding="utf-8")


def _prune_old_logs(root: Path) -> int:
    """Remove old per-run logs; default retention is 30 days (0 disables)."""
    raw_days = os.environ.get("MVTB_LOG_RETENTION_DAYS", "30").strip()
    try:
        days = max(0, int(raw_days))
    except ValueError:
        days = 30
    if days == 0 or not root.is_dir():
        return 0
    cutoff = __import__("time").time() - days * 86400
    removed = 0
    for child in root.iterdir():
        try:
            if child.is_dir() and not child.is_symlink() and child.stat().st_mtime < cutoff:
                shutil.rmtree(child)
                removed += 1
        except OSError:
            continue
    return removed


def start_run(
    log_root: str | Path, operation: str = "phase1", *,
    deferred_scan_logs: list[dict[str, Any]] | None = None,
) -> RunContext:
    """Create per-run logs and optionally prepend buffered Scan Source details."""
    timestamp = datetime.now().astimezone().strftime("%Y-%m-%d_%H-%M-%S")
    run_id = f"{timestamp}_{uuid.uuid4().hex[:8]}"
    root = Path(log_root)
    root.mkdir(parents=True, exist_ok=True)
    removed_logs = _prune_old_logs(root)

    # Keep folders in their actual chronological order in Explorer. The mkdir
    # is the atomic reservation: if two workers choose the same next number,
    # the loser rescans and reserves the following number.
    while True:
        numbers = []
        for child in root.iterdir():
            if not child.is_dir():
                continue
            match = re.match(r"^(\d+)_", child.name)
            if match:
                numbers.append(int(match.group(1)))
        sequence = max(numbers, default=0) + 1
        run_dir = root / f"{sequence}_{run_id}"
        try:
            run_dir.mkdir(parents=False, exist_ok=False)
            break
        except FileExistsError:
            continue

    logger = logging.getLogger(f"mvtb.{run_id}")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )
    _initialize_log_file(run_dir / "application.log")
    application = logging.FileHandler(run_dir / "application.log", encoding="utf-8")
    application.setLevel(logging.INFO)
    application.setFormatter(formatter)
    application.addFilter(PrivacyRedactionFilter())
    application.addFilter(ApplicationEventFilter())
    logger.addHandler(application)

    _initialize_log_file(run_dir / "transfer.log")
    transfer = logging.FileHandler(run_dir / "transfer.log", encoding="utf-8")
    transfer.setLevel(logging.INFO)
    transfer.addFilter(PrivacyRedactionFilter())
    transfer.addFilter(TransferEventFilter())
    transfer.setFormatter(formatter)
    logger.addHandler(transfer)

    _initialize_log_file(run_dir / "debug.log")
    debug = logging.FileHandler(run_dir / "debug.log", encoding="utf-8")
    debug.setLevel(logging.DEBUG)
    debug.setFormatter(formatter)
    debug.addFilter(PrivacyRedactionFilter())
    debug.addFilter(DebugAndExceptionTraceFilter())
    debug.addFilter(NonSpecializedEventFilter())
    logger.addHandler(debug)

    # Dedicated domain logs receive every severity, including DEBUG. These
    # records are filtered out of the general application/transfer/debug and
    # Mod Matching files; WARNING+ remains additionally visible in summary.log.
    _initialize_log_file(run_dir / "Dependencies.log")
    dependencies = logging.FileHandler(run_dir / "Dependencies.log", encoding="utf-8")
    dependencies.setLevel(logging.DEBUG)
    dependencies.setFormatter(formatter)
    dependencies.addFilter(PrivacyRedactionFilter())
    dependencies.addFilter(DependencyEventFilter())
    logger.addHandler(dependencies)

    _initialize_log_file(run_dir / "FOMOD.log")
    fomod = logging.FileHandler(run_dir / "FOMOD.log", encoding="utf-8")
    fomod.setLevel(logging.DEBUG)
    fomod.setFormatter(formatter)
    fomod.addFilter(PrivacyRedactionFilter())
    fomod.addFilter(FomodEventFilter())
    logger.addHandler(fomod)

    # summary.log is the single consolidated issue stream for WARNING+.
    summary_handler = SummaryIssueHandler()
    summary_handler.setFormatter(ComponentLocationFormatter(
        "%(asctime)s %(levelname)s [%(name)s] [part=%(component_location)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    ))
    logger.addHandler(summary_handler)
    (run_dir / "summary.log").write_text(
        _version_header() + f"Operation: {operation}\nRun ID: {run_id}\nStatus: running\nProblems: none recorded yet\n",
        encoding="utf-8",
    )
    buffered_scan_entries = list(deferred_scan_logs or [])
    if buffered_scan_entries:
        scan_operations = sorted({
            str(entry.get("operation") or "source-scan")
            for entry in buffered_scan_entries if isinstance(entry, dict)
        })
        logger.info(
            "Deferred Scan Source diagnostics attached at the beginning of this run: scans=%d entries=%d operations=%s",
            len(scan_operations), len(buffered_scan_entries), ", ".join(scan_operations) or "unknown",
        )
        for entry in buffered_scan_entries:
            if not isinstance(entry, dict):
                continue
            try:
                level = int(entry.get("level", logging.INFO))
            except (TypeError, ValueError):
                level = logging.INFO
            if level < logging.DEBUG or level > logging.CRITICAL:
                level = logging.INFO
            logger.log(
                level, "DEFERRED SCAN SOURCE [%s | %s]: %s",
                str(entry.get("operation") or "source-scan"),
                str(entry.get("timestamp") or "time-unavailable"),
                str(entry.get("message") or ""),
            )
        logger.info("End of deferred Scan Source diagnostics")
    # Expose the exact per-run directory to specialized report exporters so
    # they can place structured sidecar artifacts alongside the text logs.
    setattr(logger, "_mvtb_run_dir", run_dir)
    logger.info("Run started: operation=%s run_id=%s sequence=%d", operation, run_id, sequence)
    logger.info("Log directory: %s", run_dir)
    if removed_logs:
        logger.info("Automatic log retention removed %d run folder(s) older than %s days", removed_logs, os.environ.get("MVTB_LOG_RETENTION_DAYS", "30"))
    return RunContext(run_id=run_id, run_dir=run_dir, logger=logger,
                      operation=operation, summary_handler=summary_handler)


def attach_mod_matching_log_handler(context: RunContext) -> logging.FileHandler:
    """Attach the per-run Mod Matching log exactly once."""
    target = (context.run_dir / "Mod Matching.log").resolve()
    for handler in context.logger.handlers:
        if isinstance(handler, logging.FileHandler):
            try:
                if Path(handler.baseFilename).resolve() == target:
                    return handler
            except (OSError, RuntimeError):
                continue

    if not target.exists() or target.stat().st_size == 0:
        _initialize_log_file(target)
    handler = logging.FileHandler(target, encoding="utf-8")
    handler.setLevel(logging.INFO)
    handler.setFormatter(ComponentLocationFormatter(
        "%(asctime)s %(levelname)s [part=%(component_location)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    handler.addFilter(PrivacyRedactionFilter())
    handler.addFilter(ModMatchingEventFilter())
    context.logger.addHandler(handler)
    return handler


def write_summary(context: RunContext, *, status: str,
                  source_manager: str | None = None,
                  target_manager: str | None = None,
                  source_active: int | None = None,
                  source_enabled: int | None = None,
                  transferred: int | None = None,
                  excluded: int | None = None,
                  failed: list[dict[str, Any]] | list[str] | None = None,
                  details: list[str] | None = None) -> None:
    """Store run metadata; only WARNING+ log records are written as problems."""
    del source_active, source_enabled, transferred, excluded, failed, details
    context.summary_data = {
        "status": status,
        "source_manager": source_manager,
        "target_manager": target_manager,
    }


def _write_summary_file(context: RunContext, status: str) -> None:
    data = context.summary_data
    source_manager = data.get("source_manager")
    target_manager = data.get("target_manager")
    lines = [
        f"{app_display_name()} | Version: {APP_VERSION}",
        "",
        f"Operation: {context.operation}",
    ]
    operation_details = getattr(context, "operation_details", {})
    if isinstance(operation_details, dict):
        for detail_name, detail_value in operation_details.items():
            name = str(detail_name).replace("\r", " ").replace("\n", " ").strip()
            value = str(detail_value).replace("\r", " ").replace("\n", " ").strip()
            if name and value:
                lines.append(f"{name}: {value}")
    lines.extend([f"Run ID: {context.run_id}", f"Status: {status}"])
    if source_manager or target_manager:
        lines.append(f"Direction: {source_manager or '?'} -> {target_manager or '?'}")

    fomod_methods = context.fomod_methods.summary()
    if fomod_methods:
        lines.append(f"FOMOD reconstruction (mods): {fomod_methods}")
    no_effect = context.fomod_methods.no_effect
    if no_effect:
        lines.append(NO_EFFECT_HEADING)
        lines.extend(f"  - {name} => {options}" for name, options in sorted(no_effect.items()))
    mod_tools = context.fomod_methods.mod_tools
    if mod_tools:
        lines.append(MOD_TOOLS_HEADING)
        lines.extend(f"  - {name} => {action}" for name, action in sorted(mod_tools.items()))

    problem_lines = list(context.summary_handler.issues)
    deduplicated_problem_lines: list[str] = []
    seen_problem_lines: set[str] = set()
    for problem in problem_lines:
        normalized = redact_sensitive_text(problem).strip()
        # Strip the severity/component envelope only for deduplication; keep
        # the original warning/error/critical record in the visible summary.
        fingerprint = re.sub(
            r"^\d{4}-\d{2}-\d{2}T\S+\s+(?:DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+\[[^]]+\]\s+\[part=[^]]+\]\s+",
            "", normalized,
        )
        fingerprint = re.sub(r"^-\s*", "", fingerprint).casefold()
        if normalized and fingerprint not in seen_problem_lines:
            seen_problem_lines.add(fingerprint)
            deduplicated_problem_lines.append(normalized)
    problem_lines = deduplicated_problem_lines
    if problem_lines:
        lines.append("Problems:")
        lines.extend(problem_lines)
    else:
        lines.append("Problems: none detected")

    mod_issue_lines = _render_mod_issue_sections(context.summary_handler.mod_issue_groups)
    if mod_issue_lines:
        issue_group_count = len(context.summary_handler.mod_issue_groups)
        affected_entries = sum(
            len(group.get("mods", {}))
            for group in context.summary_handler.mod_issue_groups.values()
        )
        lines.extend([
            "",
            f"Mod-specific issues: {issue_group_count} issue group(s), "
            f"{affected_entries} affected mod entry/entries.",
            "Full grouped mod lists: Mod Issues.log",
        ])

    safe_lines = [redact_sensitive_text(line) for line in lines]
    (context.run_dir / "summary.log").write_text("\n".join(safe_lines) + "\n", encoding="utf-8")
    if mod_issue_lines:
        sidecar_lines = [
            f"{app_display_name()} | Version: {APP_VERSION}",
            f"Operation: {context.operation}",
            f"Run ID: {context.run_id}",
            "",
            "MOD ISSUES BY TYPE AND SEVERITY",
            "Mods can appear in more than one section when they have multiple issues.",
            "",
            *mod_issue_lines,
        ]
        (context.run_dir / "Mod Issues.log").write_text(
            "\n".join(redact_sensitive_text(line) for line in sidecar_lines) + "\n",
            encoding="utf-8",
        )
    context.summary_written = True

def finish_run(context: RunContext, status: str) -> None:
    # A transfer can complete its data writes while source/API warnings were
    # emitted along the way. Do not label such a run as plain success: callers
    # still retain their detailed result status, while the run summary reflects
    # that it completed with reported issues. Hard failures keep their status.
    final_status = status
    if status in {"success", "completed"} and context.summary_handler.issues:
        final_status = "completed_with_warnings"
    context.logger.info("Run finished: status=%s", final_status)
    # Always write last, so warnings/errors emitted after write_summary() are
    # still included and summary.log never contains normal progress chatter.
    _write_summary_file(context, final_status)

    # The complete transfer sample is already written chronologically to
    # transfer.log. Append one copy as the final record in debug.log so the
    # source -> intermediate -> destination values are also available at the
    # end of the diagnostic stream, independent of transfer direction.
    trace_message = getattr(context.logger, "_mvtb_transfer_sample_trace_message", None)
    if trace_message and not context.debug_trace_written:
        context.logger.debug("END-OF-RUN TRANSFER SAMPLE TRACE (copy of transfer.log): %s", trace_message)
        context.debug_trace_written = True

    for handler in list(context.logger.handlers):
        handler.flush()
        handler.close()
        context.logger.removeHandler(handler)
