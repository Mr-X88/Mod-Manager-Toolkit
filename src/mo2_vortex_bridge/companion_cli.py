"""CLI for the independent metadata/LOOT companion adapter."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from .bundle import create_bundle
from .companion import apply_to_mo2, export_mo2, extract_loot_userlist, vortex_export_to_manifest
from .vortex_files import discover_vortex_state_file, load_vortex_state, summarize_vortex_state, vortex_state_to_export
from .logging_setup import finish_run, start_run
from .validation import ManifestValidationError
from .bundle import BundleError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mmt-companion",
        description="Optional metadata and LOOT user-rule conversion utility.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    vx = sub.add_parser("import-vortex", help="Convert a prepared/legacy Vortex metadata JSON export into a validated .mvtb bundle")
    vx.add_argument("export", type=Path, help="Previously normalized Vortex metadata JSON file (legacy import path)")
    vx.add_argument("--output", required=True, type=Path, help="Output .mvtb bundle")
    vx.add_argument("--loot-userlist", type=Path, help="Optional LOOT userlist.yaml to include unchanged")
    vx.add_argument("--log-dir", type=Path, default=Path("logs"))

    vxf = sub.add_parser("import-vortex-files", help="Read Vortex JSON state files directly (no Vortex API or extension required)")
    vxf.add_argument("--vortex-dir", "--user-data", dest="vortex_dir", type=Path, help="Vortex user-data root folder (same directory passed to Vortex --user-data)")
    vxf.add_argument("--state-file", type=Path, help="Explicit full-state JSON snapshot; otherwise newest valid snapshot is discovered")
    vxf.add_argument("--game-id", help="Vortex game ID; defaults to active game in the snapshot")
    vxf.add_argument("--profile-id", help="Vortex profile ID; defaults to active profile in the snapshot")
    vxf.add_argument("--loot-userlist", type=Path, help="Optional LOOT userlist.yaml to include unchanged")
    vxf.add_argument("--output", required=True, type=Path, help="Output .mvtb bundle")
    vxf.add_argument("--log-dir", type=Path, default=Path("logs"))

    vxi = sub.add_parser("inspect-vortex-files", help="List games/profiles in the newest Vortex JSON state snapshot")
    vxi.add_argument("--vortex-dir", "--user-data", dest="vortex_dir", type=Path, help="Vortex user-data root folder (same directory passed to Vortex --user-data)")
    vxi.add_argument("--state-file", type=Path, help="Explicit full-state JSON snapshot")
    vxi.add_argument("--log-dir", type=Path, default=Path("logs"))

    mo2 = sub.add_parser("export-mo2", help="Export MO2 metadata/profile order into a .mvtb bundle")
    mo2.add_argument("--mods-dir", required=True, type=Path)
    mo2.add_argument("--profile-dir", type=Path)
    mo2.add_argument("--profile-name", default="MO2 Profile")
    mo2.add_argument("--game-domain", required=True, help="Canonical Vortex/Nexus game id, e.g. skyrimspecialedition")
    mo2.add_argument("--downloads-dir", type=Path)
    mo2.add_argument("--loot-userlist", type=Path)
    mo2.add_argument("--output", required=True, type=Path)
    mo2.add_argument("--log-dir", type=Path, default=Path("logs"))

    apply = sub.add_parser("apply-to-mo2", help="Preview or apply metadata from an .mvtb bundle to matching MO2 mods")
    apply.add_argument("bundle", type=Path)
    apply.add_argument("--mods-dir", required=True, type=Path)
    apply.add_argument("--loot-target", type=Path, help="Destination LOOT userlist.yaml for this game")
    apply.add_argument("--apply", action="store_true", help="Write changes. Without this flag, the command is a dry run.")
    apply.add_argument("--replace-loot-userlist", action="store_true", help="Allow replacing an existing LOOT userlist.yaml; a timestamped backup is created.")
    apply.add_argument("--overwrite-existing-metadata", action="store_true", help="Overwrite existing MO2 [General] metadata instead of filling missing values only.")
    apply.add_argument("--log-dir", type=Path, default=Path("logs"))

    loot = sub.add_parser("extract-loot", help="Preview or extract the original LOOT userlist.yaml from a verified .mvtb bundle")
    loot.add_argument("bundle", type=Path)
    loot.add_argument("--target", required=True, type=Path, help="Destination userlist.yaml path for the correct game")
    loot.add_argument("--apply", action="store_true", help="Write the file. Without this flag, the command is a dry run.")
    loot.add_argument("--replace-existing", action="store_true", help="Allow replacing an existing target; a timestamped backup is created.")
    loot.add_argument("--log-dir", type=Path, default=Path("logs"))

    args = parser.parse_args(argv)
    context = start_run(args.log_dir, operation=args.command)
    status = "success"
    try:
        if args.command == "import-vortex":
            context.logger.info("Reading prepared Vortex export: %s", args.export)
            manifest, extras = vortex_export_to_manifest(args.export, args.loot_userlist, context.logger)
            create_bundle(args.output, manifest, extra_files=extras, logger=context.logger)
            result = {"output": str(args.output), "mods": len(manifest["mods"]), "extraFiles": sorted(extras)}
        elif args.command == "inspect-vortex-files":
            snapshot = discover_vortex_state_file(args.vortex_dir, args.state_file, context.logger)
            state = load_vortex_state(snapshot, context.logger)
            result = summarize_vortex_state(state, snapshot)
            result["apiUsed"] = False
            result["readOnly"] = True
        elif args.command == "import-vortex-files":
            snapshot = discover_vortex_state_file(args.vortex_dir, args.state_file, context.logger)
            state = load_vortex_state(snapshot, context.logger)
            export_data = vortex_state_to_export(state, context.logger, args.game_id, args.profile_id, snapshot)
            manifest, extras = vortex_export_to_manifest(export_data, args.loot_userlist, context.logger)
            create_bundle(args.output, manifest, extra_files=extras, logger=context.logger)
            result = {
                "output": str(args.output),
                "mods": len(manifest["mods"]),
                "extraFiles": sorted(extras),
                "sourceFile": str(snapshot.path),
                "sourceKind": snapshot.kind,
                "snapshotAgeHours": round(snapshot.age_seconds / 3600.0, 2),
                "game": manifest["game"]["domain"],
                "profile": manifest["profiles"][0]["name"] if manifest.get("profiles") else None,
                "apiUsed": False,
                "readOnly": True,
            }
        elif args.command == "export-mo2":
            result = export_mo2(args.mods_dir, args.profile_dir, args.game_domain, args.profile_name,
                                args.downloads_dir, args.loot_userlist, args.output, context.logger)
        elif args.command == "apply-to-mo2":
            result = apply_to_mo2(args.bundle, args.mods_dir, args.loot_target,
                                  args.replace_loot_userlist, args.overwrite_existing_metadata,
                                  args.apply, context.logger)
        elif args.command == "extract-loot":
            result = extract_loot_userlist(args.bundle, args.target, args.replace_existing, args.apply, context.logger)
        else:
            raise RuntimeError(f"Unhandled command: {args.command}")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.command in {"apply-to-mo2", "extract-loot"} and not args.apply:
            print("\nDRY RUN ONLY. Re-run with --apply to write changes.")
        return 0
    except (BundleError, ManifestValidationError, OSError, ValueError, KeyError, RuntimeError) as exc:
        status = "failed"
        context.logger.exception("Command failed: %s", exc)
        print(f"ERROR: {exc}\nLog directory: {context.run_dir}", file=sys.stderr)
        return 2
    except Exception as exc:
        status = "crashed"
        context.logger.exception("Unexpected companion failure: %s", exc)
        print(f"UNEXPECTED ERROR: {exc}\nLog directory: {context.run_dir}", file=sys.stderr)
        return 3
    finally:
        finish_run(context, status)


if __name__ == "__main__":
    raise SystemExit(main())
