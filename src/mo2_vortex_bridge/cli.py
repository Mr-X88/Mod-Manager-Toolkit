"""Command-line entry point for Phase 1 bundle inspection and validation."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from .bundle import BundleError, create_bundle, inspect_bundle
from .logging_setup import finish_run, start_run
from .validation import ManifestValidationError


def _load_json(path: Path) -> dict:
    with path.open("r", encoding="utf-8-sig") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ValueError("Manifest JSON root must be an object")
    # create_bundle performs Schema 2 canonicalization and strict validation.
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mmt",
        description="Create and validate portable Mod Manager Toolkit transfer bundles.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    validate_parser = sub.add_parser("validate", help="Validate a .mvtb bundle and its SHA-256 integrity table")
    validate_parser.add_argument("bundle", type=Path)
    validate_parser.add_argument("--log-dir", type=Path, default=Path("logs"))

    inspect_parser = sub.add_parser("inspect", help="Print a bundle summary")
    inspect_parser.add_argument("bundle", type=Path)
    inspect_parser.add_argument("--log-dir", type=Path, default=Path("logs"))

    create_parser = sub.add_parser("create", help="Create a .mvtb bundle from a manifest JSON file")
    create_parser.add_argument("manifest", type=Path)
    create_parser.add_argument("output", type=Path)
    create_parser.add_argument("--log-dir", type=Path, default=Path("logs"))

    args = parser.parse_args(argv)
    context = start_run(args.log_dir, operation=args.command)
    status = "success"
    try:
        if args.command in {"validate", "inspect"}:
            result = inspect_bundle(args.bundle, logger=context.logger)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.command == "create":
            manifest = _load_json(args.manifest)
            created = create_bundle(args.output, manifest, logger=context.logger)
            result = inspect_bundle(created, logger=context.logger)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (BundleError, ManifestValidationError, OSError, ValueError) as exc:
        status = "failed"
        context.logger.exception("Command failed: %s", exc)
        print(f"ERROR: {exc}", file=sys.stderr)
        print(f"Log files: {context.run_dir}", file=sys.stderr)
        return 2
    except Exception as exc:  # Defensive boundary: retain an actionable traceback.
        status = "crashed"
        context.logger.exception("Unexpected application failure: %s", exc)
        print(f"UNEXPECTED ERROR: {exc}", file=sys.stderr)
        print(f"Log files: {context.run_dir}", file=sys.stderr)
        return 3
    finally:
        finish_run(context, status)


if __name__ == "__main__":
    raise SystemExit(main())
