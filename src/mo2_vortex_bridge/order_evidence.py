"""Shared, manager-neutral order evidence contracts.

This module deliberately does not read manager state or write manager rules.
Source/workflow adapters provide verified inventories, activation and numeric
priority; destination adapters decide how accepted evidence is persisted.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
import logging
import re
from typing import Any


def normalize_relative_order_path(value: Any) -> str:
    """Normalize a relative path for exact, case-insensitive overlap checks.

    Empty and traversal-bearing paths are rejected rather than being allowed to
    collapse into a path outside the mod-relative namespace.
    """
    raw = str(value or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:/", raw):
        return ""
    parts = [part for part in raw.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        return ""
    return "/".join(part.casefold() for part in parts)


def _priority(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        candidate = value.strip()
        if candidate and (candidate.isdigit() or (candidate[0] in "+-" and candidate[1:].isdigit())):
            try:
                return int(candidate)
            except (TypeError, ValueError, OverflowError):
                return None
    return None


def _pair_matches_aliases(
    left_aliases: set[str], right_aliases: set[str], suppressed_pairs: set[frozenset[str]],
) -> bool:
    for left in left_aliases:
        for right in right_aliases:
            if left and right and left != right and frozenset((left, right)) in suppressed_pairs:
                return True
    return False


def build_priority_overlap_evidence(
    records: Iterable[Mapping[str, Any]],
    *,
    include_deactivated: bool = False,
    suppressed_pairs: Iterable[Iterable[str]] = (),
) -> dict[str, Any]:
    """Build deterministic pairwise winner evidence from complete inventories.

    Each source adapter supplies records shaped like::

        {"ref": "source-id", "ownerRef": "profile-member-id",
         "aliases": ["source-id", "other-stable-id"],
         "enabled": True, "priority": 12, "complete": True,
         "files": ["meshes/example.nif"]}

    Only explicitly enabled records are eligible by default. A caller may opt
    into explicitly disabled records, but unknown activation is never eligible.
    The higher numeric priority is the winner and therefore becomes ``after``
    the lower-priority owner. Equal priorities, same-owner overlaps, incomplete
    inventories, malformed paths and invalid priorities never create edges.

    Suppression is pair-based and alias-aware so Collection archive references
    and their owning profile-member IDs can represent the same explicit V1 pair.
    The return value contains evidence only; it performs no manager writes.
    """
    normalized_suppressions: set[frozenset[str]] = set()
    for raw_pair in suppressed_pairs:
        try:
            values = [str(value or "").strip() for value in raw_pair]
        except TypeError:
            continue
        values = list(dict.fromkeys(value for value in values if value))
        if len(values) == 2:
            normalized_suppressions.add(frozenset(values))

    rows = list(records)
    ref_counts: dict[str, int] = defaultdict(int)
    ref_display: dict[str, str] = {}
    for raw in rows:
        if isinstance(raw, Mapping):
            ref = str(raw.get("ref") or "").strip()
            if ref:
                ref_counts[ref.casefold()] += 1
                ref_display.setdefault(ref.casefold(), ref)
    duplicate_refs = {
        ref_display[key] for key, count in ref_counts.items() if count > 1
    }

    eligible: dict[str, dict[str, Any]] = {}
    invalid_records = 0
    inactive_records = 0
    incomplete_records = 0
    missing_priority_records = 0

    for raw in rows:
        if not isinstance(raw, Mapping):
            invalid_records += 1
            continue
        ref = str(raw.get("ref") or "").strip()
        owner_ref = str(raw.get("ownerRef") or ref).strip()
        if not ref or not owner_ref:
            invalid_records += 1
            continue
        key = ref.casefold()
        if key in ref_counts and ref_counts[key] > 1:
            continue
        enabled = raw.get("enabled")
        if enabled is not True and not (include_deactivated and enabled is False):
            inactive_records += 1
            continue
        priority = _priority(raw.get("priority"))
        if priority is None:
            missing_priority_records += 1
            continue
        if raw.get("complete") is not True:
            incomplete_records += 1
            continue
        files_value = raw.get("files")
        if not isinstance(files_value, (set, list, tuple, frozenset)):
            invalid_records += 1
            continue
        files = {
            normalized for normalized in (normalize_relative_order_path(item) for item in files_value)
            if normalized
        }
        aliases_value = raw.get("aliases")
        aliases = {ref, owner_ref}
        if isinstance(aliases_value, (set, list, tuple, frozenset)):
            aliases.update(str(item or "").strip() for item in aliases_value if str(item or "").strip())
        eligible[key] = {
            "ref": ref,
            "ownerRef": owner_ref,
            "priority": priority,
            "files": files,
            "aliases": aliases,
        }

    path_owners: dict[str, list[str]] = defaultdict(list)
    for ref, item in eligible.items():
        for relative_path in item["files"]:
            path_owners[relative_path].append(ref)

    pair_paths: dict[tuple[str, str], set[str]] = defaultdict(set)
    equal_priority_pairs: set[tuple[str, str]] = set()
    for relative_path, owner_refs in path_owners.items():
        unique_refs = sorted(set(owner_refs))
        for index, first_key in enumerate(unique_refs):
            first = eligible[first_key]
            for second_key in unique_refs[index + 1:]:
                second = eligible[second_key]
                if first["ownerRef"].casefold() == second["ownerRef"].casefold():
                    continue
                first_priority = first["priority"]
                second_priority = second["priority"]
                if first_priority == second_priority:
                    pair = tuple(sorted((first["ref"], second["ref"]), key=str.casefold))
                    equal_priority_pairs.add(pair)
                    continue
                winner, loser = (first, second) if first_priority > second_priority else (second, first)
                pair_paths[(winner["ref"], loser["ref"])].add(relative_path)

    candidates: list[dict[str, Any]] = []
    accepted: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    for (winner_ref, loser_ref), paths in sorted(
        pair_paths.items(), key=lambda item: (item[0][0].casefold(), item[0][1].casefold())
    ):
        winner = eligible[winner_ref.casefold()]
        loser = eligible[loser_ref.casefold()]
        item = {
            "winnerRef": winner_ref,
            "loserRef": loser_ref,
            "winnerOwnerRef": winner["ownerRef"],
            "loserOwnerRef": loser["ownerRef"],
            "winnerPriority": winner["priority"],
            "loserPriority": loser["priority"],
            "sharedPaths": tuple(sorted(paths, key=str.casefold)),
        }
        candidates.append(item)
        if _pair_matches_aliases(winner["aliases"], loser["aliases"], normalized_suppressions):
            suppressed.append(item)
        else:
            accepted.append(item)

    return {
        "pairs": accepted,
        "candidatePairs": candidates,
        "suppressedPairs": suppressed,
        "eligibleInventoryCount": len(eligible),
        "overlapPairCount": len(candidates),
        "samePriorityPairs": tuple(sorted(equal_priority_pairs, key=lambda pair: (pair[0].casefold(), pair[1].casefold()))),
        "samePriorityPairCount": len(equal_priority_pairs),
        "duplicateReferences": tuple(sorted(duplicate_refs, key=str.casefold)),
        "invalidRecords": invalid_records,
        "inactiveRecords": inactive_records,
        "incompleteRecords": incomplete_records,
        "missingPriorityRecords": missing_priority_records,
    }

def classify_explicit_file_winner_evidence(pair: Mapping[str, Any]) -> dict[str, Any]:
    """Classify one pairwise explicit file-winner summary.

    This is the second evidence strategy in the shared order contract. Unlike
    ``priority-overlap-v1``, it does not derive a winner from a numeric source
    priority: the source adapter supplies per-file winner counts established by
    a deployment manifest or explicit file overrides. The result is evidence
    only; destination-specific graph constraints are evaluated by the writer.

    A single consistent winner side may be returned as ``partial`` when some
    shared files remain unresolved. Consumers may use that direction only when
    an independent explicit global rule resolves every remaining file in the
    same direction.
    """
    if not isinstance(pair, Mapping):
        return {"status": "invalid", "reason": "pair_not_mapping"}
    if pair.get("inventoryComplete") is not True:
        return {"status": "incomplete", "reason": "inventory_incomplete"}

    def strict_count(key: str) -> int | None:
        value = pair.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        if value < 0:
            return None
        return value

    shared = strict_count("sharedFileCount")
    left_wins = strict_count("leftWinsCount")
    right_wins = strict_count("rightWinsCount")
    both = strict_count("bothOverrideCount")
    unresolved = strict_count("unresolvedCount")
    counts = (shared, left_wins, right_wins, both, unresolved)
    if any(value is None for value in counts):
        return {"status": "invalid", "reason": "invalid_or_missing_counts"}
    assert shared is not None and left_wins is not None and right_wins is not None
    assert both is not None and unresolved is not None
    if shared <= 0 or left_wins + right_wins + both + unresolved != shared:
        return {
            "status": "invalid", "reason": "counts_do_not_cover_shared_files",
            "sharedFileCount": shared, "leftWinsCount": left_wins,
            "rightWinsCount": right_wins, "bothOverrideCount": both,
            "unresolvedCount": unresolved,
        }
    if both > 0 or (left_wins > 0 and right_wins > 0):
        return {
            "status": "mixed", "reason": "multiple_or_double_winners",
            "sharedFileCount": shared, "leftWinsCount": left_wins,
            "rightWinsCount": right_wins, "bothOverrideCount": both,
            "unresolvedCount": unresolved,
        }
    if left_wins == 0 and right_wins == 0:
        return {
            "status": "unresolved", "reason": "no_explicit_winner",
            "sharedFileCount": shared, "leftWinsCount": left_wins,
            "rightWinsCount": right_wins, "bothOverrideCount": both,
            "unresolvedCount": unresolved,
        }
    winner_side = "left" if left_wins > 0 else "right"
    return {
        "status": "resolved" if unresolved == 0 else "partial",
        "reason": "consistent_explicit_winner" if unresolved == 0 else "winner_with_unresolved_files",
        "winnerSide": winner_side,
        "sharedFileCount": shared, "leftWinsCount": left_wins,
        "rightWinsCount": right_wins, "bothOverrideCount": both,
        "unresolvedCount": unresolved,
    }



def select_explicit_file_winner_evidence(
    pair: Mapping[str, Any], *, deployment_evidence_available: bool = False,
) -> tuple[dict[str, Any], str]:
    """Pick and classify the strongest file-winner evidence of one Vortex pair.

    Per-file ownership from the active profile's deployment manifest shows what
    Vortex really did and is preferred. Partial or contradictory deployment data
    cannot be bypassed; only a pair without any owner data falls back to explicit
    ``fileOverrides``. Returns the evidence and ``"deployment"``/``"override"``.
    """
    if deployment_evidence_available and isinstance(pair, Mapping):
        counts = {
            target: 0 if pair.get(source) in (None, "") else pair.get(source)
            for target, source in (
                ("leftWinsCount", "leftDeploymentWinsCount"),
                ("rightWinsCount", "rightDeploymentWinsCount"),
                ("unresolvedCount", "deploymentUnresolvedCount"),
            )
        }
        if any(isinstance(value, bool) or not isinstance(value, int) or value != 0
               for value in counts.values()):
            return classify_explicit_file_winner_evidence(
                {**pair, **counts, "bothOverrideCount": 0}
            ), "deployment"
    return classify_explicit_file_winner_evidence(pair), "override"


def log_order_pair_decision(
    logger: logging.Logger | None,
    *,
    source: str,
    left: str,
    right: str,
    result: str,
    shared_path_count: int | None = None,
    shared_paths: Iterable[str] = (),
    winner: str | None = None,
    loser: str | None = None,
    winner_priority: int | str | None = None,
    loser_priority: int | str | None = None,
    evidence: Mapping[str, Any] | None = None,
) -> None:
    """Write a compact INFO pair decision and path-level DEBUG evidence.

    Full relative file paths and detailed counters are deliberately restricted
    to DEBUG. They must never be copied into portable interchange metadata.
    """
    if logger is None:
        return
    paths = tuple(sorted(
        {str(value).strip() for value in shared_paths if value not in (None, "") and str(value).strip()},
        key=str.casefold,
    ))
    count = shared_path_count if shared_path_count is not None else len(paths)
    try:
        count_value = max(0, int(count or 0))
    except (TypeError, ValueError, OverflowError):
        count_value = len(paths)
    logger.info(
        "Order evidence: source=%s pair=%s/%s winner=%s loser=%s winner_priority=%s loser_priority=%s shared_paths=%d result=%s",
        str(source or "unknown"), str(left or "unknown"), str(right or "unknown"),
        str(winner or "none"), str(loser or "none"),
        winner_priority if winner_priority is not None else "n/a",
        loser_priority if loser_priority is not None else "n/a",
        count_value, str(result or "unknown"),
    )
    logger.debug(
        "Order evidence details: source=%s pair=%s/%s result=%s shared_relative_paths=%s evidence=%s",
        str(source or "unknown"), str(left or "unknown"), str(right or "unknown"),
        str(result or "unknown"), list(paths), dict(evidence or {}),
    )


def log_order_scan_summary(
    logger: logging.Logger | None,
    *,
    source: str,
    status: str,
    inventories_scanned: int,
    pairs_considered: int,
    pairs_applied: int,
    pairs_suppressed: int = 0,
    pairs_confirmed: int = 0,
    pairs_skipped: int = 0,
    pairs_unresolved: int = 0,
) -> None:
    """Write one compact INFO summary for an order-evidence scan."""
    if logger is None:
        return
    logger.info(
        "Order evidence scan: source=%s status=%s inventories=%d pairs=%d applied=%d suppressed=%d confirmed=%d skipped=%d unresolved=%d",
        str(source or "unknown"), str(status or "unknown"),
        max(0, int(inventories_scanned or 0)), max(0, int(pairs_considered or 0)),
        max(0, int(pairs_applied or 0)), max(0, int(pairs_suppressed or 0)),
        max(0, int(pairs_confirmed or 0)), max(0, int(pairs_skipped or 0)),
        max(0, int(pairs_unresolved or 0)),
    )
