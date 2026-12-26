# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
import unittest
from io import StringIO
from unittest.mock import patch

from mo2_vortex_bridge.mod_matching import ModMatchingContext, strip_mod_name_version_suffix, strip_mod_name_version_suffix_fields
from mo2_vortex_bridge.mod_order import (
    _order_and_split_separator_runs, vortex_rules_to_mo2_order,
)
from mo2_vortex_bridge.transfer import (
    _apply_preserved_mo2_priority_order, _build_vortex_requires_modlist_entries,
)
from mo2_vortex_bridge.vortex_direct import _log_vortex_rule_cycle_details, _map_preserved_vortex_rules as _map_preserved_vortex_rules_impl
from mo2_vortex_bridge.companion import (EXPORT_FORMAT, vortex_export_to_manifest,
                                         _enrich_preserved_vortex_rule_references)

def _map_preserved_vortex_rules(records_by_ref, legacy_projection, *args, **kwargs):
    """Adapt historical unit-test fixtures to the current central-map API."""
    if "mod_mapping_by_ref" not in kwargs:
        kwargs["mod_mapping_by_ref"] = {
            str(source_ref): {"target": {"storageKey": str(target_key)}}
            for source_ref, target_key in (legacy_projection or {}).items()
            if target_key not in (None, "")
        }
    kwargs.setdefault("include_requires_recommends", bool(kwargs.get("include_dependencies", True)))
    return _map_preserved_vortex_rules_impl(records_by_ref, *args, **kwargs)


LOGGER = logging.getLogger("test.shared-rule-matching")
LOGGER.addHandler(logging.NullHandler())
DEFAULT_ROWS = [["file_id", "nexus_mod_id"], ["archive_filename", "archive_file_size"], ["name", "version"]]


def _manifest_mod(name, version, archive, *, key=None, nexus_id=None, file_id=None, vortex_key=None, rules=None, game_id=None):
    key = key or name.replace(" ", "-")
    other = {"vortexModKey": vortex_key or key}
    if game_id is not None:
        other["gameId"] = game_id
    return {
        "id": key,
        "name": name,
        "version": version,
        "archive": {"fileName": archive, "format": archive.rsplit(".", 1)[-1]},
        "identifiers": {
            "nexusModId": nexus_id,
            "nexusFileId": file_id,
            "other": other,
        },
        "extensions": {"vortex": {"modAttributes": {
            "customFileName": name,
            "modName": name,
            "fileName": archive,
            "version": version,
        }, "modRules": list(rules or [])}},
    }


def _vortex_target(name, version, archive, *, nexus_id=None, file_id=None, game_id=None):
    record = {
        "attributes": {
            "customFileName": name,
            "modName": name,
            "version": version,
            "fileName": archive,
            "modId": nexus_id,
            "fileId": file_id,
        },
        "rules": [],
    }
    if game_id is not None:
        record["gameId"] = game_id
    return record


class SharedRuleMatchingContextTests(unittest.TestCase):

    def test_mo2_vortex_preflight_uses_nexus_file_and_mod_id_first(self):
        source = _manifest_mod(
            "(Body) PAN_NPCs", "1.4", "PAN_NPCs-19012-1-4-1632324450.rar",
            nexus_id=19012, file_id=229960, game_id="skyrimse",
        )
        # The target label and archive may have changed; the configured AND row
        # still finds the exact Nexus file without using a local Vortex key.
        target = _vortex_target(
            "Pandorable's NPCs", "1.4", "different-local-name.rar",
            nexus_id=19012, file_id=229960, game_id="skyrimspecialedition",
        )
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"PAN_NPCs-19012-1-4-1632324450": target})

        result = context.find_candidates_across_rows(source)

        self.assertEqual([item[0] for item in result], ["PAN_NPCs-19012-1-4-1632324450"])
        self.assertEqual(context.last_match_filters, ["file_id", "nexus_mod_id"])
        self.assertTrue(context.last_source_matching_fields["file_id"]["usedForMatching"])
        self.assertTrue(context.last_source_matching_fields["nexus_mod_id"]["usedForMatching"])
        self.assertFalse(context.last_source_matching_fields["file_id"]["automaticallyUsedForIdentity"])
        # All configured OR rows are evaluated; Name is available in its own
        # fallback row even though the first successful result is the Nexus pair.
        self.assertTrue(context.last_source_matching_fields["name"]["usedForMatching"])

    def test_mo2_vortex_preflight_does_not_use_a_preserved_local_key(self):
        source = _manifest_mod(
            "(Body) PAN_NPCs", "1.4", "PAN_NPCs.rar",
            nexus_id=19012, file_id=229960, vortex_key="PAN_NPCs-19012-1-4-1632324450",
            game_id="skyrimse",
        )
        target = _vortex_target(
            "Different target display label", "1.4", "different.rar",
            nexus_id=19012, file_id=229960, game_id="skyrimse",
        )
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"actual-target-key": target})
        result = context.find_candidates_across_rows(source)
        self.assertEqual([item[0] for item in result], ["actual-target-key"])
        self.assertEqual(context.last_match_filters, ["file_id", "nexus_mod_id"])
        self.assertNotIn("vortex_mod_id", context.last_source_matching_fields)

    def test_mo2_vortex_preflight_rejects_name_match_when_nexus_file_id_conflicts(self):
        source = _manifest_mod(
            "(Body) PAN_NPCs", "1.4", "PAN_NPCs.rar",
            nexus_id=19012, file_id=229960, game_id="skyrimse",
        )
        wrong_file_target = _vortex_target(
            "(Body) PAN_NPCs", "1.4", "different-archive.rar",
            nexus_id=19012, file_id=129704, game_id="skyrimse",
        )
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"wrong-file": wrong_file_target})
        result = context.find_candidates_across_rows(source)
        self.assertEqual(result, [])
        self.assertEqual(context.last_outcome, "nexus_file_identity_conflict")
        self.assertEqual(
            context.last_row_diagnostics[-1]["fileIdentityConflictingCandidateKeys"],
            ["wrong-file"],
        )

    def test_mo2_vortex_preflight_uses_portable_nexus_pair_when_source_key_is_stale(self):
        source = _manifest_mod(
            "(Body) PAN_NPCs", "1.4", "PAN_NPCs.rar",
            nexus_id=19012, file_id=229960,
            vortex_key="stale-old-key", game_id="skyrimse",
        )
        stale_target = _vortex_target(
            "Different local label", "9.0", "old-file.rar",
            nexus_id=19012, file_id=129704, game_id="skyrimse",
        )
        exact_target = _vortex_target(
            "Another target label", "1.4", "new-file.rar",
            nexus_id=19012, file_id=229960, game_id="skyrimse",
        )
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"stale-old-key": stale_target, "correct-target": exact_target})
        result = context.find_candidates_across_rows(source)
        self.assertEqual([item[0] for item in result], ["correct-target"])
        self.assertEqual(context.last_match_filters, ["file_id", "nexus_mod_id"])

    def test_nexus_mod_id_alone_does_not_create_an_automatic_match(self):
        source = _manifest_mod(
            "Source name not installed", "1.0", "source.7z",
            nexus_id=19012, file_id=None, game_id="skyrimse",
        )
        target = _vortex_target(
            "Another name", "2.0", "another.7z",
            nexus_id=19012, file_id=129704, game_id="skyrimse",
        )
        context = ModMatchingContext([["name", "version"]], LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"same-mod-page-different-file": target})

        result = context.find_candidates_across_rows(
            source,
        )

        self.assertEqual(result, [])
        self.assertEqual(context.last_outcome, "no_configured_matching_row")

    def test_mo2_vortex_preflight_uses_file_and_mod_id_as_one_and_row(self):
        source = _manifest_mod(
            "Low Priority Mod", "1.0", "low-100-1-0.7z",
            nexus_id=100, file_id=1, game_id="skyrimse",
        )
        correct_target = _vortex_target(
            "Low Priority Mod", "1.0", "low-100-1-0.7z",
            nexus_id=100, file_id=1, game_id="skyrimse",
        )
        other_mod_same_file_number = _vortex_target(
            "High Priority Mod", "1.0", "high-200-1-0.7z",
            nexus_id=200, file_id=1, game_id="skyrimse",
        )
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"target-low": correct_target, "target-high": other_mod_same_file_number})
        result = context.find_candidates_across_rows(source)
        self.assertEqual([item[0] for item in result], ["target-low"])
        self.assertEqual(context.last_match_filters, ["file_id", "nexus_mod_id"])
        self.assertEqual(context.last_row_diagnostics[0]["intersectionCandidateCount"], 1)

    def test_mo2_vortex_preflight_keeps_duplicate_game_file_identity_ambiguous(self):
        source = _manifest_mod(
            "(Body) PAN_NPCs", "1.4", "PAN_NPCs.rar",
            nexus_id=19012, file_id=229960,
            vortex_key="candidate-a", game_id="skyrimse",
        )
        target = _vortex_target(
            "(Body) PAN_NPCs", "1.4", "PAN_NPCs.rar",
            nexus_id=19012, file_id=229960, game_id="skyrimse",
        )
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"candidate-a": target, "candidate-b": dict(target)})

        result = context.find_candidates_across_rows(
            source,
        )

        self.assertEqual(result, [])
        self.assertTrue(context.last_ambiguous)
        self.assertEqual(
            {key for key, _payload in context.last_ambiguous_candidates},
            {"candidate-a", "candidate-b"},
        )

    def test_mo2_vortex_preflight_blocks_name_match_to_a_different_known_file(self):
        source = _manifest_mod(
            "(Body) HIMBO Core", "5.8", "HIMBO-Core.7z",
            nexus_id=46311, file_id=728971, game_id="skyrimse",
        )
        wrong_variant = _vortex_target(
            "(Body) HIMBO Core", "5.8", "HIMBO-Refits.7z",
            nexus_id=46311, file_id=731729, game_id="skyrimse",
        )
        context = ModMatchingContext([["name", "version"]], LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"wrong-variant": wrong_variant})

        result = context.find_candidates_across_rows(
            source,
        )

        self.assertEqual(result, [])
        self.assertEqual(context.last_outcome, "nexus_file_identity_conflict")
        self.assertTrue(any(
            "wrong-variant" in row.get("fileIdentityConflictingCandidateKeys", [])
            for row in context.last_row_diagnostics
        ))

    def test_ambiguous_portable_matches_are_not_resolved_by_preserved_vortex_key(self):
        source = _manifest_mod(
            "(UI Mods) Quick inventory - ESL", "1.1",
            "Quick inventory - ESL-47165-1-1-1616711733.1.7z",
            nexus_id=47165, file_id=193606,
            vortex_key="Quick inventory - ESL-47165-1-1-1616711733.1",
        )
        context = ModMatchingContext([["name", "version"]], LOGGER, game_id="skyrimse")
        context.add_vortex_targets({
            "candidate-a": _vortex_target(
                "(UI Mods) Quick inventory - ESL", "1.1",
                "Quick inventory - ESL-47165-1-1-1616711733.1.7z",
                nexus_id=47165, file_id=193606, game_id="skyrimse",
            ),
            "candidate-b": _vortex_target(
                "(UI Mods) Quick inventory - ESL", "1.1",
                "Quick inventory - ESL-47165-1-1-1616711733.1.7z",
                nexus_id=47165, file_id=193606, game_id="skyrimse",
            ),
        })
        result = context.find_candidates(source, configured_rules_only=True)
        self.assertEqual(result, [])
        self.assertTrue(context.last_ambiguous)
        self.assertIsNone(context.last_identity_disambiguation)

    def test_unmatched_preserved_vortex_key_does_not_guess_between_duplicate_candidates(self):
        source = _manifest_mod("Same Name", "1.0", "Same.7z", vortex_key="old-missing-key")
        context = ModMatchingContext([["name", "version"]], LOGGER, game_id="skyrimse")
        context.add_vortex_targets({
            "candidate-a": _vortex_target("Same Name", "1.0", "Same.7z", game_id="skyrimse"),
            "candidate-b": _vortex_target("Same Name", "1.0", "Same.7z", game_id="skyrimse"),
        })

        self.assertEqual(context.find_candidates(source, configured_rules_only=True), [])
        self.assertTrue(context.last_ambiguous)
        self.assertIsNone(context.last_identity_disambiguation)
    def test_preserved_vortex_key_cannot_override_a_configured_name_and_version_row(self):
        source = _manifest_mod(
            "Same Name", "1.0", "Same.7z", nexus_id=123, file_id=456,
            vortex_key="candidate-wrong-version",
        )
        context = ModMatchingContext([["name", "version"]], LOGGER, game_id="skyrimse")
        context.add_vortex_targets({
            "candidate-wrong-version": _vortex_target(
                "Same Name", "2.0", "Same.7z", nexus_id=123, file_id=456, game_id="skyrimse",
            ),
            "candidate-filter-match": _vortex_target(
                "Same Name", "1.0", "Same.7z", nexus_id=123, file_id=456, game_id="skyrimse",
            ),
        })

        result = context.find_candidates(source, configured_rules_only=True)

        self.assertEqual([item[0] for item in result], ["candidate-filter-match"])
        self.assertEqual(context.last_outcome, "matched")
        self.assertFalse(context.last_ambiguous)
        # The historical key points at a record excluded by the configured
        # Version filter; it must not be used to replace the user's filter row.

    def test_preserved_vortex_key_with_conflicting_version_does_not_resolve_name_only_ambiguity(self):
        source = _manifest_mod(
            "Same Name", "1.0", "Same.7z", nexus_id=123, file_id=456,
            vortex_key="candidate-wrong-version",
        )
        context = ModMatchingContext([["name"]], LOGGER, game_id="skyrimse")
        context.add_vortex_targets({
            "candidate-wrong-version": _vortex_target(
                "Same Name", "2.0", "Same.7z", nexus_id=123, file_id=456, game_id="skyrimse",
            ),
            "candidate-correct-version": _vortex_target(
                "Same Name", "1.0", "Same.7z", nexus_id=123, file_id=456, game_id="skyrimse",
            ),
        })

        result = context.find_candidates(source, configured_rules_only=True)

        self.assertEqual(result, [])
        self.assertTrue(context.last_ambiguous)
        self.assertIsNone(context.last_identity_disambiguation)

    def test_pre_import_cycle_details_are_diagnostic_not_error_level(self):
        stream = StringIO()
        test_logger = logging.getLogger("test.pre-import-cycle-detail-level")
        test_logger.handlers.clear()
        test_logger.setLevel(logging.DEBUG)
        handler = logging.StreamHandler(stream)
        test_logger.addHandler(handler)
        try:
            _log_vortex_rule_cycle_details(
                test_logger,
                {"global": [["A", "B"]], "files": {}},
                {
                    "A": {"attributes": {"modName": "A", "version": "1"},
                          "rules": [{"type": "after", "reference": {"id": "B"}}]},
                    "B": {"attributes": {"modName": "B", "version": "1"},
                          "rules": [{"type": "after", "reference": {"id": "A"}}]},
                },
                {"A", "B"},
                phase="existing-target-before-imported-rules",
            )
        finally:
            test_logger.removeHandler(handler)
            handler.close()
        self.assertNotIn("ERROR", stream.getvalue())
        self.assertIn("Vortex rule-cycle detail begin", stream.getvalue())

    def test_artificial_separator_cycle_is_resolved_by_splitting_only_cyclic_groups(self):
        runs = [
            {"level": 2, "rule_block": None, "refs": ["a", "b"], "stable_index": 0},
            {"level": 2, "rule_block": 1, "refs": ["c", "d"], "stable_index": 1},
            {"level": 3, "rule_block": None, "refs": ["e", "f"], "stable_index": 0},
        ]
        # The projected group graph is cyclic (run 0 -> run 1 -> run 0), but
        # the individual mod graph is acyclic: a -> c and d -> b.
        adjacency = {"a": {"c"}, "d": {"b"}}

        ordered_runs, diagnostics = _order_and_split_separator_runs(runs, adjacency)

        positions = {ref: index for index, run in enumerate(ordered_runs) for ref in run["refs"]}
        self.assertLess(positions["a"], positions["c"])
        self.assertLess(positions["d"], positions["b"])
        self.assertEqual(diagnostics["splitOriginalGroups"], 2)
        self.assertEqual(diagnostics["splitModRuns"], 4)
        self.assertEqual(diagnostics["residualCycles"], [])
        self.assertEqual(ordered_runs[-1]["refs"], ["e", "f"])
        self.assertEqual(sorted(ref for run in ordered_runs for ref in run["refs"]),
                         ["a", "b", "c", "d", "e", "f"])

    def test_real_mod_cycle_remains_diagnostic_after_separator_refinement(self):
        runs = [
            {"level": 2, "rule_block": None, "refs": ["a"]},
            {"level": 3, "rule_block": None, "refs": ["b"]},
            {"level": 4, "rule_block": None, "refs": ["c"]},
        ]

        ordered_runs, diagnostics = _order_and_split_separator_runs(
            runs, {"a": {"b"}, "b": {"a", "c"}},
        )

        self.assertEqual([run["refs"] for run in ordered_runs], [["a"], ["b"], ["c"]])
        self.assertEqual(len(diagnostics["residualCycles"]), 1)
        self.assertEqual(set(diagnostics["residualCycles"][0]), {0, 1})
        self.assertEqual(len(diagnostics["blockedRuns"]), 3)
        self.assertEqual(diagnostics["splitOriginalGroups"], 0)

    def test_separator_writer_keeps_split_segments_as_distinct_mo2_headings(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as temp:
            mods_dir = Path(temp) / "mods"
            mods_dir.mkdir()
            matched = [
                {"modRef": "a", "targetName": "Mod A", "enabled": True},
                {"modRef": "b", "targetName": "Mod B", "enabled": True},
                {"modRef": "c", "targetName": "Mod C", "enabled": True},
            ]
            details = {
                "requiresDisplayLevelByRef": {"a": 2, "b": 2, "c": 2},
                "requiresLevelSeparatorGroupByRef": {"a": 0, "b": 1, "c": 1},
                "requiresLevelGroupOrderByRef": {"a": 0, "b": 1, "c": 1},
            }

            lines, separators, created = _build_vortex_requires_modlist_entries(
                matched, details, mods_dir,
            )

            self.assertEqual([item["label"] for item in separators], [
                "Ebene 2 - Teilgruppe 1", "Ebene 2 - Teilgruppe 2",
            ])
            self.assertEqual([item["modCount"] for item in separators], [1, 2])
            self.assertEqual(len(created), 2)
            self.assertEqual(len([line for line in lines if line.endswith("_separator")]), 2)
            self.assertEqual([item["modRef"] for item in matched], ["a", "b", "c"])

    def test_rule_descriptor_is_only_field_extraction(self):
        archive = "The New Gentleman-104215-4.2.7.7z"
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        descriptor, reason = context.rule_descriptor({"reference": {
            "customFileName": "(Body) The New Gentleman",
            "versionMatch": "4.2.7",
            "fileExpression": archive,
            "id": "MUST_NOT_BE_USED",
        }})
        self.assertEqual(reason, "rule_fields_extracted")
        self.assertEqual(descriptor["name"], "(Body) The New Gentleman")
        self.assertEqual(descriptor["version"], "4.2.7")
        self.assertEqual(descriptor["archive"]["fileName"], archive)
        self.assertNotIn("other", descriptor["identifiers"])

    def test_dependency_descriptor_game_id_and_file_id_resolve_duplicate_targets(self):
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_targets({
            "cbbe-outfits": _vortex_target(
                "CBBE", "2.0.3", "outfits.7z", nexus_id=198, file_id=489055, game_id="skyrimse",
            ),
            "cbbe-main": _vortex_target(
                "CBBE", "2.0.3", "main.7z", nexus_id=198, file_id=489053, game_id="skyrimse",
            ),
        })
        descriptor, reason = context.rule_descriptor({"reference": {
            "name": "CBBE", "version": "2.0.3",
            "fileId": "489053", "modId": "198", "gameId": "skyrimspecialedition",
        }})

        self.assertEqual(reason, "rule_fields_extracted")
        self.assertEqual(descriptor["identifiers"]["nexusFileId"], "489053")
        self.assertEqual(descriptor["identifiers"]["other"]["gameId"], "skyrimse")
        self.assertEqual([item[0] for item in context.find_candidates(descriptor)], ["cbbe-main"])
        self.assertEqual(context.last_identity_resolution, "configured_matching_rows")
        self.assertEqual(context.last_match_filters, ["file_id", "nexus_mod_id"])

    def test_id_hint_is_never_promoted_to_a_mod_name(self):
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        descriptor, reason = context.rule_descriptor({"reference": {
            "idHint": "This is only a Vortex reference hint",
        }})
        self.assertIsNone(descriptor)
        self.assertEqual(reason, "no_fields_available_for_configured_matching")

    def test_id_only_reference_is_not_matchable_without_optional_filter(self):
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        descriptor, reason = context.rule_descriptor({"reference": {"id": "Vortex-Opaque-Key"}})
        self.assertIsNone(descriptor)
        self.assertEqual(reason, "no_fields_available_for_configured_matching")

    def test_reference_id_is_never_read_as_a_matching_field(self):
        class NoIdReadDict(dict):
            def get(self, key, default=None):
                if key == "id":
                    raise AssertionError("reference.id is a local pointer, not a matching field")
                return super().get(key, default)

        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        descriptor, _ = context.rule_descriptor({"reference": NoIdReadDict({"name": "Readable Name"})})
        self.assertEqual(descriptor["name"], "Readable Name")
        descriptor, reason = context.rule_descriptor({"reference": {"id": "Vortex-Local-Key"}})
        self.assertIsNone(descriptor)
        self.assertEqual(reason, "no_fields_available_for_configured_matching")

    def test_rows_use_and_within_each_row_and_or_between_rows(self):
        source = _manifest_mod("Preferred Name", "1.0", "Fallback.7z")
        same_name_wrong_version = _vortex_target("Preferred Name", "2.0", "Different.7z")
        archive_fallback = _vortex_target("Other Name", "9.0", "Fallback.7z")
        context = ModMatchingContext([["name", "version"], ["archive_filename"]], LOGGER)
        context.add_vortex_targets({
            "wrong-version": same_name_wrong_version,
            "archive-fallback": archive_fallback,
        })
        self.assertEqual([item[0] for item in context.find_candidates(source)], ["archive-fallback"])
        self.assertEqual(context.last_match_row, 2)
        self.assertEqual(context.last_match_filters, ["archive_filename"])

    def test_ambiguous_row_stops_before_weaker_or_rows(self):
        source = _manifest_mod("Same Name", "1.0", "Unique.7z")
        context = ModMatchingContext([["name", "version"], ["archive_filename"]], LOGGER)
        context.add_vortex_targets({
            "candidate-a": _vortex_target("Same Name", "1.0", "A.7z"),
            "candidate-b": _vortex_target("Same Name", "1.0", "B.7z"),
            "weaker-row": _vortex_target("Different Name", "8.0", "Unique.7z"),
        })
        self.assertEqual(context.find_candidates(source), [])
        self.assertTrue(context.last_ambiguous)
        self.assertEqual(context.last_match_row, 1)

    def test_default_nexus_pair_row_matches_even_when_name_and_archive_differ(self):
        source = _manifest_mod(
            "CBBE", "2.0.3", "CBBE-main.7z", nexus_id=198, file_id=489053, game_id="skyrimse",
        )
        outfits = _vortex_target(
            "CBBE", "2.0.3", "CBBE-outfits.7z", nexus_id=198, file_id=489055, game_id="skyrimspecialedition",
        )
        main = _vortex_target(
            "Different main label", "9.9", "Different-main.7z", nexus_id=198, file_id=489053, game_id="skyrimse",
        )
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimspecialedition")
        context.add_vortex_targets({"cbbe-outfits": outfits, "cbbe-main": main})
        candidates = context.find_candidates(source)
        self.assertEqual([item[0] for item in candidates], ["cbbe-main"])
        self.assertFalse(context.last_ambiguous)
        self.assertEqual(context.last_identity_resolution, "configured_matching_rows")
        self.assertEqual(context.last_match_row, 1)
        self.assertEqual(context.last_match_filters, ["file_id", "nexus_mod_id"])

    def test_default_nexus_pair_requires_both_ids(self):
        source = _manifest_mod(
            "Old display name", "1.0", "old-archive.7z",
            nexus_id=1001, file_id=990001, game_id="skyrimse",
        )
        target = _vortex_target(
            "New target name", "9.9", "new-archive.zip",
            nexus_id=2002, file_id=990001, game_id="skyrimse",
        )
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"wrong-mod-page": target})
        self.assertEqual(context.find_candidates(source), [])
        self.assertEqual(context.last_outcome, "no_configured_matching_row")

    def test_known_different_nexus_file_id_blocks_weaker_name_version_fallback(self):
        source = _manifest_mod(
            "HIMBO Core", "5.8", "HIMBO-Core.7z",
            nexus_id=46311, file_id=728971, game_id="skyrimse",
        )
        wrong_variant = _vortex_target(
            "HIMBO Core", "5.8", "HIMBO-Refits.7z",
            nexus_id=46311, file_id=731729, game_id="skyrimse",
        )
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"wrong-variant": wrong_variant})

        candidates = context.find_candidates(source)

        self.assertEqual(candidates, [])
        self.assertEqual(context.last_outcome, "nexus_file_identity_conflict")
        self.assertTrue(any(
            row.get("fileIdentityConflictingCandidateKeys") == ["wrong-variant"]
            for row in context.last_row_diagnostics
        ))

    def test_missing_target_file_id_still_allows_configured_fallback(self):
        source = _manifest_mod(
            "Core Mod", "1.0", "core.7z",
            nexus_id=101, file_id=501, game_id="skyrimse",
        )
        target_without_file_id = _vortex_target(
            "Core Mod", "1.0", "core.7z",
            nexus_id=101, game_id="skyrimse",
        )
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"target-without-file-id": target_without_file_id})

        candidates = context.find_candidates(source)

        self.assertEqual([item[0] for item in candidates], ["target-without-file-id"])
        self.assertEqual(context.last_identity_resolution, "configured_matching_rows")

    def test_missing_file_id_falls_back_to_configured_matching_rows(self):
        source = _manifest_mod(
            "Stable name", "1.0", "same.7z", game_id="skyrimse",
        )
        target = _vortex_target("Stable name", "1.0", "same.7z", game_id="skyrimse")
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"fallback-target": target})

        candidates = context.find_candidates(source)

        self.assertEqual([item[0] for item in candidates], ["fallback-target"])
        self.assertEqual(context.last_identity_resolution, "configured_matching_rows")

    def test_nexus_mod_page_requirement_uses_unique_primary_file_when_file_id_is_absent(self):
        main = _manifest_mod(
            "Caliente's Beautiful Bodies Enhancer -CBBE-", "2.0.3",
            "CBBE-main.7z", nexus_id=198, file_id=489053, game_id="skyrimse",
        )
        outfits = _manifest_mod(
            "Caliente's Beautiful Bodies Enhancer -CBBE-", "2.0.3",
            "CBBE-outfits.7z", nexus_id=198, file_id=489055, game_id="skyrimse",
        )
        main["nexusModPageRequirements"] = {
            "primaryFileLookupStatus": "fetched", "primaryFileIds": ["489053"],
        }
        outfits["nexusModPageRequirements"] = {
            "primaryFileLookupStatus": "fetched", "primaryFileIds": ["489053"],
        }
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_manifest_targets({"cbbe-main": main, "cbbe-outfits": outfits})
        descriptor = {
            "name": "Caliente's Beautiful Bodies Enhancer -CBBE-",
            "version": None,
            "archive": {},
            "identifiers": {
                "nexusModId": "198", "nexusFileId": None,
                "other": {"gameId": "skyrimse"},
            },
        }

        candidates = context.find_candidates(
            descriptor, target_label="Nexus mod-page requirement target",
            active_profile_keys={"cbbe-main", "cbbe-outfits"},
            mapped_target_keys={"cbbe-main", "cbbe-outfits"},
            allow_primary_file_disambiguation=True,
        )

        self.assertEqual([item[0] for item in candidates], ["cbbe-main"])
        self.assertFalse(context.last_ambiguous)
        self.assertEqual(context.last_identity_resolution, "gameId+nexusModId+primary")
        page_resolution = context.last_identity_disambiguation["pageRequirementDisambiguation"]
        self.assertEqual(page_resolution["primaryCandidateKeys"], ["cbbe-main"])
        self.assertEqual(page_resolution["reason"], "unique_primary_file")

    def test_nexus_mod_page_requirement_stays_ambiguous_without_primary_metadata(self):
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_manifest_targets({
            "cbbe-main": _manifest_mod(
                "CBBE", "2.0.3", "main.7z", nexus_id=198, file_id=489053, game_id="skyrimse",
            ),
            "cbbe-outfits": _manifest_mod(
                "CBBE", "2.0.3", "outfits.7z", nexus_id=198, file_id=489055, game_id="skyrimse",
            ),
        })
        descriptor = {
            "name": "CBBE", "version": None, "archive": {},
            "identifiers": {"nexusModId": "198", "nexusFileId": None,
                            "other": {"gameId": "skyrimse"}},
        }

        self.assertEqual(context.find_candidates(
            descriptor, active_profile_keys={"cbbe-main", "cbbe-outfits"},
            mapped_target_keys={"cbbe-main", "cbbe-outfits"},
            allow_primary_file_disambiguation=True,
        ), [])
        self.assertTrue(context.last_ambiguous)
        self.assertEqual(
            context.last_identity_disambiguation["pageRequirementDisambiguation"]["reason"],
            "primary_file_unavailable",
        )

    def test_file_id_does_not_disambiguate_when_game_id_differs(self):
        source = _manifest_mod(
            "CBBE", "2.0.3", "CBBE-main.7z", file_id=489053, game_id="skyrimse",
        )
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_targets({
            "wrong-game": _vortex_target(
                "CBBE", "2.0.3", "CBBE-wrong-game.7z", file_id=489053, game_id="fallout4",
            ),
            "other-file": _vortex_target(
                "CBBE", "2.0.3", "CBBE-other.7z", file_id=489055, game_id="skyrimse",
            ),
        })

        self.assertEqual(context.find_candidates(source), [])
        self.assertTrue(context.last_ambiguous)
        self.assertEqual(context.last_outcome, "ambiguous_matching_result")
        self.assertEqual(context.last_identity_disambiguation["matchingCandidateKeys"], [])

    def test_duplicate_game_id_and_file_id_remains_ambiguous(self):
        source = _manifest_mod(
            "CBBE", "2.0.3", "CBBE-main.7z", file_id=489053, game_id="skyrimse",
        )
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        context.add_vortex_targets({
            "candidate-a": _vortex_target("CBBE", "2.0.3", "A.7z", file_id=489053, game_id="skyrimse"),
            "candidate-b": _vortex_target("CBBE", "2.0.3", "B.7z", file_id=489053, game_id="skyrimse"),
        })

        self.assertEqual(context.find_candidates(source), [])
        self.assertTrue(context.last_ambiguous)
        self.assertFalse(context.last_identity_disambiguation["resolved"])
        self.assertEqual(context.last_identity_disambiguation["reason"], "identity_not_unique")

    def test_configured_name_and_version_are_not_blocked_by_conflicting_nexus_file_ids(self):
        source = _manifest_mod(
            "(SkyrimNet) BodyLanguage", "2.3.0", "BodyLanguage-198353-2.3.0.7z",
            nexus_id=198353, file_id=843623,
        )
        target = _vortex_target(
            "(SkyrimNet) BodyLanguage", "2.3.0", "BodyLanguage-198353-2.3.0.7z",
            nexus_id=198353, file_id=837054,
        )
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        context.add_vortex_targets({"BodyLanguage_v2.2.2": target})
        candidates = context.find_candidates(source, logger=LOGGER, target_label="BodyLanguage regression")
        self.assertEqual([candidate[0] for candidate in candidates], ["BodyLanguage_v2.2.2"])


    def test_archive_filename_row_does_not_apply_unselected_version_check(self):
        source = _manifest_mod("Source Mod", "1.0", "ExactArchive.7z")
        target = _vortex_target("Different Name", "9.9", "ExactArchive.7z")
        context = ModMatchingContext([["archive_filename"]], LOGGER)
        context.add_vortex_targets({"Target-Key": target})
        self.assertEqual([item[0] for item in context.find_candidates(source)], ["Target-Key"])

    def test_selected_version_filter_does_not_accept_missing_target_version(self):
        source = _manifest_mod("Same Name", "1.0", "Same.7z")
        target = _vortex_target("Same Name", None, "Same.7z")
        context = ModMatchingContext([["name", "version"]], LOGGER)
        context.add_vortex_targets({"Target-Key": target})
        self.assertEqual(context.find_candidates(source), [])

    def test_same_name_can_match_even_when_nexus_mod_id_differs(self):
        source = _manifest_mod("Same Display Name", "1.0", "Same-1.0.7z", nexus_id=111, file_id=222)
        target = _vortex_target("Same Display Name", "1.0", "Same-1.0.7z", nexus_id=999, file_id=888)
        context = ModMatchingContext([["name", "version"]], LOGGER)
        context.add_vortex_targets({"Target-Key": target})
        self.assertEqual([item[0] for item in context.find_candidates(source)], ["Target-Key"])

    def test_local_vortex_mod_id_is_not_a_matching_criterion(self):
        key = "Vortex-Source-Key"
        source = _manifest_mod("Source display name", "1.0", "source.7z", key=key, vortex_key=key)
        target = _vortex_target("Different display name", "9.0", "different.7z")
        context = ModMatchingContext([["vortex_mod_id"]], LOGGER)
        context.add_vortex_targets({key: target})
        descriptor, _ = context.rule_descriptor({"reference": {"id": key}})
        self.assertIsNone(descriptor)
        self.assertNotIn("vortex_mod_id", context.last_source_matching_fields)

    def test_trailing_side_by_side_version_tag_is_ignored_only_for_name_matching(self):
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        context.add_target('SkyUI [v6.11]', {}, name_aliases=['SkyUI [v6.11]'], version='6.11', archive_file_metadata={'fileName': 'SkyUI-6.11.7z', 'format': None, 'sizeBytes': None})

        same_release = {
            "name": "SkyUI", "version": "6.11",
            "archive": {"fileName": "SkyUI-6.11.7z"},
        }
        self.assertEqual([item[0] for item in context.find_candidates(same_release)], ["SkyUI [v6.11]"])

        different_release = {
            "name": "SkyUI [v6.12]", "version": "6.12",
            "archive": {"fileName": "SkyUI [v6.12].7z"},
        }
        self.assertEqual(context.find_candidates(different_release), [])
        self.assertEqual(context.last_source_matching_fields["name"]["value"], "SkyUI")
        self.assertEqual(
            context.last_source_matching_fields["archive_filename"]["value"],
            "SkyUI [v6.12].7z",
        )
        self.assertEqual(strip_mod_name_version_suffix("SkyUI [v6.12]"), "SkyUI")
        self.assertEqual(strip_mod_name_version_suffix("SkyUI [v6.12] Extra"), "SkyUI [v6.12] Extra")

    def test_mod_mapping_name_normalizer_does_not_change_archive_paths_or_ids(self):
        payload = {
            "source": {
                "name": "SkyUI [v6.12]",
                "mo2SourceFolderName": "SkyUI [v6.12]",
                "archiveFileName": "SkyUI Archive [v6.12].7z",
                "archive": {"fileName": "SkyUI Archive [v6.12].7z"},
                "sourceRecordSnapshot": {
                    "name": "SkyUI [v6.12]",
                    "extensions": {"mo2": {"sourceFolderName": "SkyUI [v6.12]"}},
                    "archive": {"fileName": "SkyUI Archive [v6.12].7z"},
                },
                "allIdentifiers": {"nexusFileId": "file-[v6.12]-123"},
            }
        }
        cleaned = strip_mod_name_version_suffix_fields(payload)
        self.assertEqual(cleaned["source"]["name"], "SkyUI")
        self.assertEqual(cleaned["source"]["mo2SourceFolderName"], "SkyUI")
        self.assertEqual(cleaned["source"]["sourceRecordSnapshot"]["name"], "SkyUI")
        self.assertEqual(
            cleaned["source"]["sourceRecordSnapshot"]["extensions"]["mo2"]["sourceFolderName"],
            "SkyUI [v6.12]",
        )
        self.assertEqual(cleaned["source"]["archiveFileName"], "SkyUI Archive [v6.12].7z")
        self.assertEqual(cleaned["source"]["archive"]["fileName"], "SkyUI Archive [v6.12].7z")
        self.assertEqual(cleaned["source"]["allIdentifiers"]["nexusFileId"], "file-[v6.12]-123")

    def test_vortex_custom_file_name_is_the_matching_name_not_internal_key(self):
        context = ModMatchingContext([["name"]], LOGGER)
        context.add_vortex_targets({
            "internal-vortex-database-key-123": _vortex_target("(Body) User Assigned Name", "1.0", "x.7z")
        })
        self.assertEqual(
            [item[0] for item in context.find_candidates({"name": "(Body) User Assigned Name"})],
            ["internal-vortex-database-key-123"],
        )
        self.assertEqual(context.find_candidates({"name": "internal-vortex-database-key-123"}), [])

    def test_preserved_mo2_to_vortex_rule_uses_only_configured_matcher(self):
        owner = _manifest_mod("Owner Mod", "1.0", "Owner-1.0.7z", key="owner-ref", rules=[
            {"type": "after", "reference": {
                "customFileName": "(Body) The New Gentleman", "version": "4.2.7",
                "id": "source-tng-vortex-key",
            }}
        ])
        source_target = _manifest_mod(
            "(Body) The New Gentleman", "4.2.7", "TNG-4.2.7.7z",
            key="source-tng-ref", vortex_key="source-tng-vortex-key",
        )
        destination = "Vortex-TNG-Current"
        new_mods = {"Vortex-Owner": {"rules": []}}
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        context.add_vortex_targets({destination: _vortex_target("(Body) The New Gentleman", "4.2.7", "TNG-4.2.7.7z")})
        context.add_vortex_targets(new_mods)
        added, skipped = _map_preserved_vortex_rules(
            {"owner-ref": owner, "target-ref": source_target},
            {"owner-ref": "Vortex-Owner", "target-ref": destination}, new_mods, {}, True, LOGGER,
            active_source_refs={"owner-ref", "target-ref"}, matching_context=context,
        )
        self.assertEqual((added, skipped), (1, 0))
        self.assertEqual(new_mods["Vortex-Owner"]["rules"][0]["reference"]["id"], destination)

    def test_mo2_to_vortex_policy_clears_mapped_destination_rules_without_restoring_source_vortex_rules(self):
        owner = _manifest_mod("Owner Mod", "1.0", "Owner.7z", key="owner-ref", rules=[{
            "type": "after", "reference": {
                "id": "old-target-vortex-key", "customFileName": "Target Mod", "version": "2.0",
            },
        }])
        target = _manifest_mod("Target Mod", "2.0", "Target.7z", key="target-ref", vortex_key="old-target-vortex-key")
        owner_key = "destination-owner"
        target_key = "destination-target"
        new_mods = {
            owner_key: {"rules": [
                {"type": "after", "reference": {"id": target_key}},
                {"type": "requires", "reference": {"id": target_key}},
                {"type": "custom-extension-rule", "reference": {"id": target_key}},
                {"type": "after", "reference": {"id": "external-unmapped-target"}},
            ]},
            target_key: {"rules": []},
        }
        mapping_table = {
            "owner-ref": {"status": "matched_existing_vortex_mod", "target": {"storageKey": owner_key}},
            "target-ref": {"status": "matched_existing_vortex_mod", "target": {"storageKey": target_key}},
        }
        diagnostics = {}
        added, skipped = _map_preserved_vortex_rules(
            {"owner-ref": owner, "target-ref": target},
            {"owner-ref": owner_key, "target-ref": target_key},
            new_mods, {}, True, LOGGER,
            active_source_refs={"owner-ref", "target-ref"},
            matching_context=ModMatchingContext(DEFAULT_ROWS, LOGGER),
            target_profile_mod_ids={owner_key, target_key},
            mod_mapping_by_ref=mapping_table,
            rule_rebuild_diagnostics=diagnostics,
            restore_source_rules=False,
        )
        self.assertEqual((added, skipped), (0, 1))
        self.assertEqual(new_mods[owner_key]["rules"], [
            {"type": "custom-extension-rule", "reference": {"id": target_key}},
            {"type": "after", "reference": {"id": "external-unmapped-target"}},
        ])
        self.assertFalse(diagnostics["sourceVortexRulesRestored"])
        self.assertTrue(diagnostics["sourceVortexRulesIgnoredByDirection"])
        self.assertFalse(diagnostics["sourceVortexOrderRulesRestored"])
        self.assertTrue(diagnostics["sourceVortexDependencyRulesSelected"])
        self.assertEqual(diagnostics["sourceVortexOrderRulesSkippedByDirection"], 1)

    def test_preserved_rule_uses_authoritative_central_mapping_table_without_second_matching_pass(self):
        owner = _manifest_mod("Owner Mod", "1.0", "Owner.7z", key="owner-ref", rules=[{
            "type": "after",
            "reference": {
                "id": "old-target-vortex-key",
                "customFileName": "Target Mod",
                "version": "2.0",
            },
        }])
        target = _manifest_mod(
            "Target Mod", "2.0", "Target.7z", key="target-source-ref",
            vortex_key="old-target-vortex-key",
        )
        destination_owner = "new-owner-vortex-key"
        authoritative_target = "new-target-from-central-table"
        stale_projection_target = "stale-target-from-legacy-projection"
        new_mods = {
            destination_owner: {"rules": []},
            authoritative_target: {"rules": []},
            stale_projection_target: {"rules": []},
        }
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        mapping_table = {
            "owner-ref": {
                "status": "matched_existing_vortex_mod",
                "target": {"storageKey": destination_owner},
            },
            "target-source-ref": {
                "status": "matched_existing_vortex_mod",
                "target": {"storageKey": authoritative_target},
            },
        }

        # The pointer identifies the exact source record. The target key must
        # come from the already-built mapping table, not a second MM call or
        # the legacy sourceRef -> key projection.
        with patch.object(
            ModMatchingContext, "find_candidates",
            side_effect=AssertionError("Unexpected second Mod Matching pass"),
        ):
            added, skipped = _map_preserved_vortex_rules(
                {"owner-ref": owner, "target-source-ref": target},
                {"owner-ref": destination_owner, "target-source-ref": stale_projection_target},
                new_mods, {}, True, LOGGER,
                active_source_refs={"owner-ref", "target-source-ref"},
                matching_context=context,
                target_profile_mod_ids={destination_owner, authoritative_target},
                mod_mapping_by_ref=mapping_table,
            )

        self.assertEqual((added, skipped), (1, 0))
        self.assertEqual(new_mods[destination_owner]["rules"], [{
            "type": "after", "reference": {
                "id": authoritative_target,
                "customFileName": "Target Mod", "version": "2.0",
            },
        }])
        self.assertEqual(new_mods[stale_projection_target]["rules"], [])

    def test_central_mapping_table_is_required_for_owner_and_endpoint_and_ambiguous_endpoint_stays_unmapped(self):
        owner = _manifest_mod("Owner Mod", "1.0", "Owner.7z", key="owner-ref", rules=[
            {"type": "after", "reference": {"id": "old-target-vortex-key", "customFileName": "Target Mod"}},
            {"type": "after", "reference": {"id": "legacy-unresolvable-id", "customFileName": "Target Mod", "version": "2.0"}},
        ])
        target = _manifest_mod("Target Mod", "2.0", "Target.7z", key="target-ref", vortex_key="old-target-vortex-key")
        destination_owner = "destination-owner"
        new_mods = {destination_owner: {"rules": []}}
        mapping_table = {
            "owner-ref": {"status": "matched_existing_vortex_mod", "target": {"storageKey": destination_owner}},
            "target-ref": {"status": "ambiguous_multiple_vortex_targets", "target": None},
        }
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        added, skipped = _map_preserved_vortex_rules(
            {"owner-ref": owner, "target-ref": target},
            {"owner-ref": destination_owner}, new_mods, {}, True, LOGGER,
            active_source_refs={"owner-ref", "target-ref"}, matching_context=context,
            target_profile_mod_ids={destination_owner}, mod_mapping_by_ref=mapping_table,
        )
        self.assertEqual((added, skipped), (0, 2))
        self.assertEqual(new_mods[destination_owner]["rules"], [])
        self.assertIsNone(mapping_table["target-ref"]["target"])

    def test_unresolved_legacy_pointer_uses_saved_descriptor_to_lookup_central_mapping_only(self):
        owner = _manifest_mod("Owner Mod", "1.0", "Owner.7z", key="owner-ref", rules=[{
            "type": "after",
            "reference": {
                "id": "obsolete-vortex-storage-key",
                "customFileName": "Current Active Target",
                "version": "3.4",
            },
        }])
        target = _manifest_mod(
            "Current Active Target", "3.4", "Current-Target.7z", key="target-source-ref",
            vortex_key="different-current-vortex-provenance",
        )
        destination_owner = "new-owner-vortex-key"
        authoritative_target = "destination-key-from-central-map"
        stale_projection_target = "stale-legacy-projection-key"
        new_mods = {
            destination_owner: {"rules": []},
            authoritative_target: {"rules": []},
            stale_projection_target: {"rules": []},
        }
        mapping_table = {
            "owner-ref": {
                "status": "matched_existing_vortex_mod",
                "target": {"storageKey": destination_owner},
            },
            "target-source-ref": {
                "status": "matched_existing_vortex_mod",
                "target": {"storageKey": authoritative_target},
            },
        }
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)

        added, skipped = _map_preserved_vortex_rules(
            {"owner-ref": owner, "target-source-ref": target},
            {"owner-ref": destination_owner, "target-source-ref": stale_projection_target},
            new_mods, {}, True, LOGGER,
            active_source_refs={"owner-ref", "target-source-ref"},
            matching_context=context,
            target_profile_mod_ids={destination_owner, authoritative_target},
            mod_mapping_by_ref=mapping_table,
        )

        self.assertEqual((added, skipped), (1, 0))
        self.assertEqual(
            new_mods[destination_owner]["rules"][0]["reference"]["id"],
            authoritative_target,
        )
        self.assertNotEqual(
            new_mods[destination_owner]["rules"][0]["reference"]["id"],
            stale_projection_target,
        )

    def test_unresolved_legacy_pointer_with_ambiguous_descriptor_is_not_guessed(self):
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key="owner-ref", rules=[{
            "type": "after",
            "reference": {
                "id": "obsolete-vortex-key",
                "customFileName": "Duplicate Target",
                "version": "1.0",
            },
        }])
        first = _manifest_mod("Duplicate Target", "1.0", "First.7z", key="first-ref")
        second = _manifest_mod("Duplicate Target", "1.0", "Second.7z", key="second-ref")
        destination_owner = "destination-owner"
        first_target = "destination-first"
        second_target = "destination-second"
        new_mods = {
            destination_owner: {"rules": []},
            first_target: {"rules": []},
            second_target: {"rules": []},
        }
        mapping_table = {
            "owner-ref": {"target": {"storageKey": destination_owner}},
            "first-ref": {"target": {"storageKey": first_target}},
            "second-ref": {"target": {"storageKey": second_target}},
        }
        added, skipped = _map_preserved_vortex_rules(
            {"owner-ref": owner, "first-ref": first, "second-ref": second},
            {"owner-ref": destination_owner, "first-ref": first_target, "second-ref": second_target},
            new_mods, {}, True, LOGGER,
            active_source_refs={"owner-ref", "first-ref", "second-ref"},
            matching_context=ModMatchingContext(DEFAULT_ROWS, LOGGER),
            target_profile_mod_ids={destination_owner, first_target, second_target},
            mod_mapping_by_ref=mapping_table,
        )
        self.assertEqual((added, skipped), (0, 1))
        self.assertEqual(new_mods[destination_owner]["rules"], [])

    def test_targeted_rule_rebuild_clears_only_selected_rule_families(self):
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key="owner-ref")
        destination = "destination-owner"
        mapped_required = "destination-required"
        new_mods = {
            destination: {"rules": [
                {"type": "after", "reference": {"id": mapped_required}},
                {"type": "requires", "reference": {"id": mapped_required}},
                {"type": "after", "reference": {"id": "external-mod"}},
                {"type": "custom-extension-rule", "reference": {"id": "keep-me"}},
            ]},
            mapped_required: {"rules": [{"type": "after", "reference": {"id": destination}}]},
        }
        mapping_table = {
            "owner-ref": {"status": "matched_existing_vortex_mod", "target": {"storageKey": destination}},
            "required-ref": {"status": "matched_existing_vortex_mod", "target": {"storageKey": mapped_required}},
        }
        diagnostics = {}
        added, skipped = _map_preserved_vortex_rules(
            {"owner-ref": owner, "required-ref": _manifest_mod("Required", "1.0", "Required.7z", key="required-ref")},
            {"owner-ref": destination, "required-ref": mapped_required}, new_mods, {}, True, LOGGER,
            active_source_refs={"owner-ref", "required-ref"}, matching_context=ModMatchingContext(DEFAULT_ROWS, LOGGER),
            target_profile_mod_ids={destination, mapped_required}, mod_mapping_by_ref=mapping_table,
            rule_rebuild_diagnostics=diagnostics,
        )
        self.assertEqual((added, skipped), (0, 0))
        self.assertEqual(new_mods[destination]["rules"], [
            {"type": "after", "reference": {"id": "external-mod"}},
            {"type": "custom-extension-rule", "reference": {"id": "keep-me"}},
        ])
        self.assertEqual(new_mods[mapped_required]["rules"], [])
        self.assertEqual(diagnostics["preImportGlobalCycles"], 1)
        self.assertEqual(diagnostics["preImportCyclesFullyMappedAndReplaceable"], 1)
        self.assertEqual(diagnostics["finalGlobalCycles"], 0)

    def test_full_vortex_export_to_empty_vortex_reverse_uses_source_ids_then_matching(self):
        exported, _members = vortex_export_to_manifest({
            "format": EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim Special Edition"},
            "profile": {"id": "original-profile", "name": "Original Vortex Profile"},
            "activeOnly": True,
            "mods": [
                {
                    "id": "old-vortex-owner", "name": "Owner A", "enabled": True,
                    "version": "1.0", "archiveName": "Owner-A.7z", "archiveFormat": "7z",
                    "modRules": [{"type": "before", "reference": {"id": "old-vortex-target"}}],
                },
                {
                    "id": "old-vortex-target", "name": "Target B", "enabled": True,
                    "version": "2.0", "archiveName": "Target-B.7z", "archiveFormat": "7z",
                    "vortexAttributes": {"customFileName": "Target B"},
                },
            ],
        }, LOGGER)
        records_by_ref = {str(record["id"]): record for record in exported["mods"]}
        active_refs = {
            str(entry["modRef"]) for entry in exported["profiles"][0]["mods"]
        }
        owner_ref = next(ref for ref, record in records_by_ref.items() if record["name"] == "Owner A")
        target_ref = next(ref for ref, record in records_by_ref.items() if record["name"] == "Target B")
        new_owner = "new-vortex-owner-key"
        new_target = "new-vortex-target-key"
        new_mods = {new_owner: {"rules": []}, new_target: {"rules": []}}

        added, skipped = _map_preserved_vortex_rules(
            records_by_ref,
            {owner_ref: new_owner, target_ref: new_target},
            new_mods, {}, True, LOGGER,
            active_source_refs=active_refs,
            matching_context=ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse"),
            target_profile_mod_ids={new_owner, new_target},
        )

        self.assertEqual((added, skipped), (1, 0))
        self.assertEqual(new_mods[new_owner]["rules"], [])
        self.assertEqual(new_mods[new_target]["rules"], [{
            "type": "after", "reference": {"id": new_owner, "modRef": new_owner},
        }])

    def test_reverse_restores_before_as_after_with_swapped_endpoints_in_empty_vortex_database(self):
        owner = _manifest_mod("Owner A", "1.0", "Owner-A.7z", key="mo2-owner-a", rules=[{
            "type": "before",
            "reference": {
                # Forward-path semantics: an unknown idHint falls through to
                # the known legacy id, which identifies the source MO2 record.
                "idHint": "obsolete-vortex-hint",
                "id": "old-vortex-key-b",
                "customFileName": "Target B",
                "version": "2.0",
            },
        }])
        target = _manifest_mod(
            "Target B", "2.0", "Target-B.7z", key="mo2-target-b",
            vortex_key="old-vortex-key-b",
        )
        new_owner_key = "fresh-vortex-owner-001"
        new_target_key = "fresh-vortex-target-002"
        new_mods = {
            new_owner_key: {"rules": []},
            new_target_key: {"rules": []},
        }
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        added, skipped = _map_preserved_vortex_rules(
            {"mo2-owner-a": owner, "mo2-target-b": target},
            {"mo2-owner-a": new_owner_key, "mo2-target-b": new_target_key},
            new_mods, {}, True, LOGGER,
            active_source_refs={"mo2-owner-a", "mo2-target-b"},
            matching_context=context,
            target_profile_mod_ids={new_owner_key, new_target_key},
        )

        self.assertEqual((added, skipped), (1, 0))
        self.assertEqual(new_mods[new_owner_key]["rules"], [])
        self.assertEqual(new_mods[new_target_key]["rules"], [{
            "type": "after",
            "reference": {
                "idHint": new_owner_key,
                "id": new_owner_key,
                "customFileName": "Target B",
                "version": "2.0",
            },
        }])
        # The source Vortex database/key is not required in the target database.
        self.assertEqual(set(new_mods), {new_owner_key, new_target_key})

    def test_preserved_direct_vortex_rule_is_added_even_when_same_direction_is_transitively_implied(self):
        owner = _manifest_mod("Owner A", "1.0", "Owner-A.7z", key="source-a", rules=[{
            "type": "after",
            "reference": {"id": "source-c-vortex-key", "customFileName": "Target C", "version": "1.0"},
        }])
        target = _manifest_mod(
            "Target C", "1.0", "Target-C.7z", key="source-c",
            vortex_key="source-c-vortex-key",
        )
        target_owner = "target-a"
        target_endpoint = "target-c"
        retained_middle = "external-middle"
        new_mods = {
            target_owner: {"rules": [{"type": "after", "reference": {"id": retained_middle}}]},
            target_endpoint: {"rules": []},
        }
        existing_mods = {
            retained_middle: {"rules": [{"type": "after", "reference": {"id": target_endpoint}}]},
        }
        diagnostics = {}
        added, skipped = _map_preserved_vortex_rules(
            {"source-a": owner, "source-c": target},
            {"source-a": target_owner, "source-c": target_endpoint},
            new_mods, existing_mods, True, LOGGER,
            active_source_refs={"source-a", "source-c"},
            matching_context=ModMatchingContext(DEFAULT_ROWS, LOGGER),
            target_profile_mod_ids={target_owner, target_endpoint, retained_middle},
            rule_rebuild_diagnostics=diagnostics,
        )

        self.assertEqual((added, skipped), (1, 0))
        self.assertIn(
            {"type": "after", "reference": {"id": target_endpoint,
                                                    "customFileName": "Target C", "version": "1.0"}},
            new_mods[target_owner]["rules"],
        )
        self.assertEqual(diagnostics["sourceVortexOrderRulesAddedDespiteTransitivePath"], 1)
        self.assertEqual(diagnostics["sourceVortexOrderRulesSkippedByCycle"], 0)

    def test_reverse_defaults_unknown_order_direction_to_after(self):
        owner = _manifest_mod("Owner A", "1.0", "Owner-A.7z", key="owner-a", rules=[{
            "reference": {
                "id": "old-vortex-key-b",
                "customFileName": "Target B",
                "version": "2.0",
            },
        }])
        target = _manifest_mod(
            "Target B", "2.0", "Target-B.7z", key="target-b",
            vortex_key="old-vortex-key-b",
        )
        new_mods = {"new-owner-a": {"rules": []}, "new-target-b": {"rules": []}}
        added, skipped = _map_preserved_vortex_rules(
            {"owner-a": owner, "target-b": target},
            {"owner-a": "new-owner-a", "target-b": "new-target-b"},
            new_mods, {}, True, LOGGER,
            active_source_refs={"owner-a", "target-b"},
            matching_context=ModMatchingContext(DEFAULT_ROWS, LOGGER),
            target_profile_mod_ids={"new-owner-a", "new-target-b"},
        )
        self.assertEqual((added, skipped), (1, 0))
        self.assertEqual(new_mods["new-owner-a"]["rules"][0]["type"], "after")
        self.assertEqual(new_mods["new-owner-a"]["rules"][0]["reference"]["id"], "new-target-b")

    def test_vortex_to_mo2_rule_uses_the_same_configured_matcher(self):
        target_key = "vortex-target"
        owner_key = "vortex-owner"
        owner = _manifest_mod("Owner Mod", "1.0", "Owner-1.0.7z", key=owner_key, rules=[
            {"type": "after", "reference": {
                "customFileName": "(Body) Target Mod", "version": "2.0",
                "id": "MUST_NOT_BE_USED",
            }}
        ])
        target = _manifest_mod("(Body) Target Mod", "2.0", "Target-2.0.7z", key=target_key)
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": target_key, "targetName": "MO2 Target"},
        ]
        ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, target_key: target}, LOGGER,
            matching_rows=DEFAULT_ROWS,
        )
        # Vortex "Owner after Target" means Target is lower in MO2's list
        # and Owner receives the later/higher MO2 priority.
        self.assertEqual([item["modRef"] for item in ordered], [target_key, owner_key])
        self.assertEqual(stats["orderingEdgesApplied"], 1)
        self.assertEqual(stats["matchingRows"], DEFAULT_ROWS)



    def test_native_vortex_recommends_is_a_weak_within_group_preference(self):
        owner_key = "recommender-a"
        target_key = "recommended-b"
        owner = _manifest_mod("Recommender A", "1.0", "A.7z", key=owner_key, rules=[
            {"type": "recommends", "reference": {"id": target_key}},
        ])
        target = _manifest_mod("Recommended B", "1.0", "B.7z", key=target_key)
        matched = [
            {"modRef": owner_key, "targetName": "MO2 A"},
            {"modRef": target_key, "targetName": "MO2 B"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, target_key: target}, LOGGER,
            matching_rows=DEFAULT_ROWS,
            active_profile_refs={owner_key, target_key},
        )

        self.assertEqual([item["modRef"] for item in ordered], [target_key, owner_key])
        self.assertEqual(stats["nativeVortexRecommendsRulesAnalyzed"], 1)
        self.assertEqual(stats["nativeVortexRecommendsRulesRecognized"], 1)
        self.assertEqual(stats["nativeVortexRecommendsEdgesApplied"], 1)
        self.assertEqual(stats["nativeVortexRecommendsOverriddenByStrongerConstraints"], 0)
        self.assertIn("native_vortex_recommends_soft_preferences", stats["orderBasis"])

    def test_native_vortex_recommends_skips_file_scoped_rules(self):
        owner_key = "recommend-file-scoped-owner"
        target_key = "recommend-file-scoped-target"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "recommends", "reference": {"id": target_key}, "file": "meshes\\armor\\body.nif"},
        ])
        target = _manifest_mod("Target", "1.0", "Target.7z", key=target_key)
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": target_key, "targetName": "MO2 Target"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, target_key: target}, LOGGER,
            matching_rows=DEFAULT_ROWS,
            active_profile_refs={owner_key, target_key},
        )

        self.assertEqual([item["modRef"] for item in ordered], [owner_key, target_key])
        self.assertEqual(stats["nativeVortexRecommendsRulesAnalyzed"], 1)
        self.assertEqual(stats["nativeVortexRecommendsRulesRecognized"], 0)
        self.assertEqual(stats["nativeVortexRecommendsSkippedFileScoped"], 1)
        self.assertEqual(stats["nativeVortexRecommendsEdgesApplied"], 0)

    def test_native_vortex_recommends_cannot_cross_requirement_groups(self):
        owner_key = "recommend-group-owner"
        target_key = "recommend-group-target"
        required_key = "recommend-group-required"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "recommends", "reference": {"id": target_key}},
            {"type": "requires", "reference": {
                "id": required_key, "customFileName": "Required", "version": "1.0",
            }},
        ])
        target = _manifest_mod("Target", "1.0", "Target.7z", key=target_key)
        required = _manifest_mod("Required", "1.0", "Required.7z", key=required_key)
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": target_key, "targetName": "MO2 Target"},
            {"modRef": required_key, "targetName": "MO2 Required"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, target_key: target, required_key: required}, LOGGER,
            matching_rows=DEFAULT_ROWS,
            active_profile_refs={owner_key, target_key, required_key},
        )

        final_refs = [item["modRef"] for item in ordered]
        self.assertLess(final_refs.index(owner_key), final_refs.index(target_key))
        self.assertLess(final_refs.index(required_key), final_refs.index(target_key))
        self.assertEqual(stats["nativeVortexRecommendsRulesRecognized"], 1)
        self.assertEqual(stats["nativeVortexRecommendsEdgesApplied"], 0)
        self.assertEqual(stats["nativeVortexRecommendsOverriddenByStrongerConstraints"], 1)
        self.assertTrue(any(
            item.get("reason") == "stronger_group_order"
            for item in stats["nativeVortexRecommendsDiagnostics"]
        ))

    def test_native_vortex_recommends_never_overrides_explicit_before_after(self):
        owner_key = "strong-owner-a"
        target_key = "strong-target-b"
        owner = _manifest_mod("Owner A", "1.0", "A.7z", key=owner_key, rules=[
            {"type": "before", "reference": {
                "id": target_key, "customFileName": "Target B", "version": "1.0",
            }},
            {"type": "recommends", "reference": {"id": target_key}},
        ])
        target = _manifest_mod("Target B", "1.0", "B.7z", key=target_key)
        matched = [
            {"modRef": owner_key, "targetName": "MO2 A"},
            {"modRef": target_key, "targetName": "MO2 B"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, target_key: target}, LOGGER,
            matching_rows=DEFAULT_ROWS,
            active_profile_refs={owner_key, target_key},
        )

        self.assertEqual([item["modRef"] for item in ordered], [owner_key, target_key])
        self.assertEqual(stats["orderingEdgesApplied"], 1)
        self.assertEqual(stats["nativeVortexRecommendsEdgesApplied"], 0)
        self.assertEqual(stats["nativeVortexRecommendsOverriddenByStrongerConstraints"], 1)

    def test_native_vortex_recommends_never_overrides_actual_file_winner(self):
        owner_key = "recommend-file-winner-owner"
        target_key = "recommend-file-winner-target"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "recommends", "reference": {"id": target_key}},
        ])
        target = _manifest_mod("Target", "1.0", "Target.7z", key=target_key)
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": target_key, "targetName": "MO2 Target"},
        ]
        file_winner = {
            "status": "complete",
            "pairs": [{
                "leftVortexModId": target_key,
                "rightVortexModId": owner_key,
                "leftName": "Target",
                "rightName": "Owner",
                "inventoryComplete": True,
                "sharedFileCount": 1,
                "leftWinsCount": 1,
                "rightWinsCount": 0,
                "bothOverrideCount": 0,
                "unresolvedCount": 0,
            }],
        }

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, target_key: target}, LOGGER,
            matching_rows=DEFAULT_ROWS,
            active_profile_refs={owner_key, target_key},
            file_conflict_analysis=file_winner,
        )

        self.assertEqual([item["modRef"] for item in ordered], [owner_key, target_key])
        self.assertEqual(stats["fileConflictEdgesApplied"], 1)
        self.assertEqual(stats["nativeVortexRecommendsRulesRecognized"], 1)
        self.assertEqual(stats["nativeVortexRecommendsEdgesApplied"], 0)
        self.assertEqual(stats["nativeVortexRecommendsOverriddenByStrongerConstraints"], 1)

    def test_native_vortex_recommends_rejects_duplicate_active_and_inactive_pointer_matches(self):
        owner_key = "recommend-duplicate-owner"
        active_target_key = "recommend-duplicate-active"
        inactive_target_key = "recommend-duplicate-inactive"
        shared_vortex_key = "duplicate-vortex-target-key"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "recommends", "reference": {"id": shared_vortex_key}},
        ])
        active_target = _manifest_mod(
            "Target", "1.0", "Target-1.0.7z", key=active_target_key,
            vortex_key=shared_vortex_key,
        )
        inactive_target = _manifest_mod(
            "Target", "2.0", "Target-2.0.7z", key=inactive_target_key,
            vortex_key=shared_vortex_key,
        )
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": active_target_key, "targetName": "MO2 Active Target"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched,
            {owner_key: owner, active_target_key: active_target, inactive_target_key: inactive_target},
            LOGGER, matching_rows=DEFAULT_ROWS,
            active_profile_refs={owner_key, active_target_key},
        )

        self.assertEqual([item["modRef"] for item in ordered], [owner_key, active_target_key])
        self.assertEqual(stats["nativeVortexRecommendsRulesRecognized"], 0)
        self.assertEqual(stats["nativeVortexRecommendsSkippedAmbiguousReference"], 1)
        self.assertEqual(stats["nativeVortexRecommendsEdgesApplied"], 0)

    def test_native_vortex_recommends_cycle_keeps_stable_non_cyclic_result(self):
        a_key = "recommend-cycle-a"
        b_key = "recommend-cycle-b"
        a = _manifest_mod("A", "1.0", "A.7z", key=a_key, rules=[
            {"type": "recommends", "reference": {"id": b_key}},
        ])
        b = _manifest_mod("B", "1.0", "B.7z", key=b_key, rules=[
            {"type": "recommends", "reference": {"id": a_key}},
        ])
        matched = [
            {"modRef": a_key, "targetName": "MO2 A"},
            {"modRef": b_key, "targetName": "MO2 B"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {a_key: a, b_key: b}, LOGGER,
            matching_rows=DEFAULT_ROWS,
            active_profile_refs={a_key, b_key},
        )

        self.assertEqual([item["modRef"] for item in ordered], [b_key, a_key])
        self.assertEqual(stats["nativeVortexRecommendsEdgesApplied"], 1)
        self.assertEqual(stats["nativeVortexRecommendsSkippedForCycle"], 1)

    def test_native_vortex_recommends_is_applied_when_explicit_rules_are_disabled(self):
        owner_key = "recommend-disabled-owner"
        target_key = "recommend-disabled-target"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "recommends", "reference": {"id": target_key}},
        ])
        target = _manifest_mod("Target", "1.0", "Target.7z", key=target_key)
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": target_key, "targetName": "MO2 Target"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, target_key: target}, LOGGER,
            enabled=False, matching_rows=DEFAULT_ROWS,
            active_profile_refs={owner_key, target_key},
        )

        self.assertEqual([item["modRef"] for item in ordered], [target_key, owner_key])
        self.assertEqual(stats["orderingEdgesApplied"], 0)
        self.assertEqual(stats["nativeVortexRecommendsEdgesApplied"], 1)
        self.assertIn("native_vortex_recommends_considered", stats["orderBasis"])

    def test_non_native_recommendation_metadata_does_not_create_sort_edges(self):
        owner_key = "external-recommendation-owner"
        target_key = "external-recommendation-target"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key)
        owner["dependencies"] = [{"type": "recommends", "reference": {"id": target_key}}]
        owner["nexusModPageRecommendations"] = [{"modId": "123", "modName": "Target"}]
        target = _manifest_mod("Target", "1.0", "Target.7z", key=target_key)
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": target_key, "targetName": "MO2 Target"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, target_key: target}, LOGGER,
            matching_rows=DEFAULT_ROWS,
            active_profile_refs={owner_key, target_key},
        )

        self.assertEqual([item["modRef"] for item in ordered], [owner_key, target_key])
        self.assertEqual(stats["nativeVortexRecommendsRulesAnalyzed"], 0)
        self.assertEqual(stats["nativeVortexRecommendsEdgesApplied"], 0)

    def test_vortex_requires_establishes_base_order_with_required_mod_first(self):
        required_key = "required-ref"
        dependent_key = "dependent-ref"
        dependent = _manifest_mod(
            "Dependent", "1.0", "Dependent.7z", key=dependent_key, rules=[
                {"type": "requires", "reference": {
                    "id": required_key, "customFileName": "Required", "version": "2.0",
                }}
            ],
        )
        required = _manifest_mod("Required", "2.0", "Required.7z", key=required_key)
        matched = [
            {"modRef": dependent_key, "targetName": "MO2 Dependent"},
            {"modRef": required_key, "targetName": "MO2 Required"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {dependent_key: dependent, required_key: required}, LOGGER,
            matching_rows=DEFAULT_ROWS, active_profile_refs={dependent_key, required_key},
        )

        self.assertEqual([item["modRef"] for item in ordered], [required_key, dependent_key])
        self.assertEqual(stats["requirementEdgesApplied"], 1)
        self.assertEqual(stats["orderingEdgesApplied"], 0)
        self.assertEqual(stats["orderBasis"], "common_requirement_hierarchical_levels_then_no_requirement_tail")
        self.assertEqual(stats["requiresLevelByRef"], {required_key: 1, dependent_key: 2})
        self.assertEqual([item["level"] for item in stats["requiresLevels"]], [1, 2])

    def test_native_requires_base_order_remains_active_when_explicit_rules_are_disabled(self):
        required_key = "required-with-rules-disabled"
        dependent_key = "dependent-with-rules-disabled"
        dependent = _manifest_mod(
            "Dependent", "1.0", "Dependent.7z", key=dependent_key, rules=[
                {"type": "requires", "reference": {
                    "id": required_key, "customFileName": "Required", "version": "2.0",
                }},
                {"type": "after", "reference": {
                    "id": required_key, "customFileName": "Required", "version": "2.0",
                }},
            ],
        )
        required = _manifest_mod("Required", "2.0", "Required.7z", key=required_key)
        matched = [
            {"modRef": dependent_key, "targetName": "MO2 Dependent"},
            {"modRef": required_key, "targetName": "MO2 Required"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {dependent_key: dependent, required_key: required}, LOGGER,
            enabled=False, matching_rows=DEFAULT_ROWS,
            active_profile_refs={dependent_key, required_key},
        )

        self.assertEqual([item["modRef"] for item in ordered], [required_key, dependent_key])
        self.assertEqual(stats["requirementEdgesApplied"], 1)
        self.assertEqual(stats["orderingEdgesApplied"], 0)
        self.assertEqual(stats["orderBasis"],
                         "common_requirements_hierarchical_levels_then_no_requirement_tail_explicit_rules_not_selected")


    def test_promoted_requirement_predecessor_pushes_dependent_to_later_effective_level(self):
        root_key = "effective-root"
        middle_key = "effective-middle"
        rule_predecessor_key = "effective-rule-predecessor"
        promoted_key = "effective-promoted"
        dependent_key = "effective-dependent"
        records = {
            root_key: _manifest_mod("Root", "1.0", "Root.7z", key=root_key),
            middle_key: _manifest_mod("Middle", "1.0", "Middle.7z", key=middle_key, rules=[
                {"type": "requires", "reference": {
                    "id": root_key, "customFileName": "Root", "version": "1.0",
                }}
            ]),
            rule_predecessor_key: _manifest_mod(
                "Rule Predecessor", "1.0", "Rule-Predecessor.7z", key=rule_predecessor_key, rules=[
                    {"type": "requires", "reference": {
                        "id": middle_key, "customFileName": "Middle", "version": "1.0",
                    }}
                ],
            ),
            promoted_key: _manifest_mod(
                "Promoted", "1.0", "Promoted.7z", key=promoted_key, rules=[
                    {"type": "requires", "reference": {
                        "id": root_key, "customFileName": "Root", "version": "1.0",
                    }},
                    {"type": "after", "reference": {
                        "id": rule_predecessor_key,
                        "customFileName": "Rule Predecessor", "version": "1.0",
                    }},
                ],
            ),
            dependent_key: _manifest_mod(
                "Dependent", "1.0", "Dependent.7z", key=dependent_key, rules=[
                    {"type": "requires", "reference": {
                        "id": promoted_key, "customFileName": "Promoted", "version": "1.0",
                    }}
                ],
            ),
        }
        matched = [
            {"modRef": ref, "targetName": f"MO2 {records[ref]['name']}", "enabled": True}
            for ref in (dependent_key, promoted_key, rule_predecessor_key, middle_key, root_key)
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, records, LOGGER, matching_rows=DEFAULT_ROWS,
            active_profile_refs=set(records),
        )

        self.assertEqual([item["modRef"] for item in ordered], [
            root_key, middle_key, rule_predecessor_key, promoted_key, dependent_key,
        ])
        self.assertEqual(stats["requiresLevelByRef"][promoted_key], 2)
        self.assertEqual(stats["requiresDisplayLevelByRef"][promoted_key], 3)
        self.assertEqual(stats["requiresLevelByRef"][dependent_key], 3)
        self.assertEqual(stats["requiresDisplayLevelByRef"][dependent_key], 4)
        self.assertNotIn(dependent_key, stats["requiresLevelBlockByRef"])
        self.assertEqual(stats["requirementEdgesOverriddenByRequirementLevelGrouping"], 0)

    def test_after_rule_crosses_levels_and_successor_joins_predecessor_level_block(self):
        required_key = "required-ref"
        dependent_key = "dependent-ref"
        # The dependent requires Required, so Required is natively at level 1
        # and Dependent is natively at level 2.
        dependent = _manifest_mod(
            "Dependent", "1.0", "Dependent.7z", key=dependent_key, rules=[
                {"type": "requires", "reference": {
                    "id": required_key, "customFileName": "Required", "version": "2.0",
                }}
            ],
        )
        # Required after Dependent means Dependent -> Required. The successor
        # therefore joins Dependent's display level in Rule-Block 1.
        required = _manifest_mod(
            "Required", "2.0", "Required.7z", key=required_key, rules=[
                {"type": "after", "reference": {
                    "id": dependent_key, "customFileName": "Dependent", "version": "1.0",
                }}
            ],
        )
        matched = [
            {"modRef": dependent_key, "targetName": "MO2 Dependent"},
            {"modRef": required_key, "targetName": "MO2 Required"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {dependent_key: dependent, required_key: required}, LOGGER,
            matching_rows=DEFAULT_ROWS, active_profile_refs={dependent_key, required_key},
        )

        self.assertEqual([item["modRef"] for item in ordered], [dependent_key, required_key])
        self.assertEqual(stats["requirementEdgesApplied"], 1)
        self.assertEqual(stats["orderingEdgesApplied"], 1)
        self.assertEqual(stats["requiresLevelByRef"], {dependent_key: 2, required_key: 1})
        self.assertEqual(stats["requiresDisplayLevelByRef"], {dependent_key: 2, required_key: 2})
        self.assertEqual(stats["requiresLevelBlockByRef"], {required_key: 1})
        self.assertEqual(stats["sameLevelBeforeAfterRuleEdges"], 0)
        self.assertEqual(stats["crossLevelBeforeAfterRuleEdges"], 1)
        self.assertEqual(stats["crossLevelBeforeAfterRuleMovedMods"], 1)
        self.assertEqual(stats["beforeAfterEdgesOverriddenByRequirementLevelGrouping"], 0)
        self.assertFalse(stats["priorityOrderReasons"][1]["predecessors"][0]["overriddenByRequirementLevelGrouping"])
        self.assertEqual(
            stats["orderBasis"],
            "vortex_before_after_corrected_common_requirement_level_baseline",
        )

    def test_cross_level_after_rule_successor_joins_next_block_after_level_three_block_one(self):
        root_key = "cross-level-root"
        middle_key = "cross-level-middle"
        level_three_first_key = "cross-level-level3-first"
        level_three_block_one_key = "cross-level-level3-block-one"
        level_two_successor_key = "cross-level-level2-successor"
        records = {
            root_key: _manifest_mod("Root", "1.0", "Root.7z", key=root_key),
            middle_key: _manifest_mod("Middle", "1.0", "Middle.7z", key=middle_key, rules=[
                {"type": "requires", "reference": {
                    "id": root_key, "customFileName": "Root", "version": "1.0",
                }}
            ]),
            level_three_first_key: _manifest_mod(
                "Level 3 First", "1.0", "Level-3-First.7z", key=level_three_first_key, rules=[
                    {"type": "requires", "reference": {
                        "id": middle_key, "customFileName": "Middle", "version": "1.0",
                    }}
                ],
            ),
            level_three_block_one_key: _manifest_mod(
                "Level 3 Block One", "1.0", "Level-3-Block-One.7z", key=level_three_block_one_key, rules=[
                    {"type": "requires", "reference": {
                        "id": middle_key, "customFileName": "Middle", "version": "1.0",
                    }},
                    {"type": "after", "reference": {
                        "id": level_three_first_key, "customFileName": "Level 3 First", "version": "1.0",
                    }},
                    # This reciprocal before declaration expresses the same
                    # cross-level edge as Level 2 Successor's after rule.
                    {"type": "before", "reference": {
                        "id": level_two_successor_key,
                        "customFileName": "Level 2 Successor", "version": "1.0",
                    }},
                ],
            ),
            level_two_successor_key: _manifest_mod(
                "Level 2 Successor", "1.0", "Level-2-Successor.7z", key=level_two_successor_key, rules=[
                    {"type": "requires", "reference": {
                        "id": root_key, "customFileName": "Root", "version": "1.0",
                    }},
                    {"type": "after", "reference": {
                        "id": level_three_block_one_key,
                        "customFileName": "Level 3 Block One", "version": "1.0",
                    }},
                ],
            ),
        }
        matched = [
            {"modRef": ref, "targetName": f"MO2 {records[ref]['name']}", "enabled": True}
            for ref in (
                level_two_successor_key, level_three_block_one_key,
                level_three_first_key, middle_key, root_key,
            )
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, records, LOGGER, matching_rows=DEFAULT_ROWS,
            active_profile_refs=set(records),
        )

        self.assertEqual([item["modRef"] for item in ordered], [
            root_key, middle_key, level_three_first_key,
            level_three_block_one_key, level_two_successor_key,
        ])
        self.assertEqual(stats["requiresLevelByRef"][level_two_successor_key], 2)
        self.assertEqual(stats["requiresLevelByRef"][level_three_block_one_key], 3)
        self.assertEqual(stats["requiresDisplayLevelByRef"][level_two_successor_key], 3)
        self.assertEqual(stats["requiresLevelBlockByRef"], {
            level_three_block_one_key: 1,
            level_two_successor_key: 2,
        })
        self.assertEqual(stats["crossLevelBeforeAfterRuleEdges"], 1)
        self.assertEqual(stats["crossLevelBeforeAfterRuleMovedMods"], 1)
        self.assertEqual(stats["beforeAfterEdgesOverriddenByRequirementLevelGrouping"], 0)

    def test_before_from_no_requirement_mod_reorders_tail_group_before_numbered_target(self):
        root_key = "no-requires-before-root"
        level_two_key = "no-requires-before-level-two"
        level_three_key = "no-requires-before-level-three"
        no_requires_key = "no-requires-before-owner"
        records = {
            root_key: _manifest_mod("Root", "1.0", "Root.7z", key=root_key),
            level_two_key: _manifest_mod("Level Two", "1.0", "Level-Two.7z", key=level_two_key, rules=[
                {"type": "requires", "reference": {
                    "id": root_key, "customFileName": "Root", "version": "1.0",
                }}
            ]),
            level_three_key: _manifest_mod("Level Three", "1.0", "Level-Three.7z", key=level_three_key, rules=[
                {"type": "requires", "reference": {
                    "id": level_two_key, "customFileName": "Level Two", "version": "1.0",
                }}
            ]),
            no_requires_key: _manifest_mod("No Requires Before", "1.0", "No-Requires.7z", key=no_requires_key, rules=[
                {"type": "before", "reference": {
                    "id": level_three_key, "customFileName": "Level Three", "version": "1.0",
                }}
            ]),
        }
        matched = [
            {"modRef": ref, "targetName": f"MO2 {records[ref]['name']}", "enabled": True}
            for ref in (level_three_key, no_requires_key, level_two_key, root_key)
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, records, LOGGER, matching_rows=DEFAULT_ROWS,
            active_profile_refs=set(records),
        )

        self.assertEqual([item["modRef"] for item in ordered], [
            root_key, level_two_key, no_requires_key, level_three_key,
        ])
        self.assertEqual(stats["requiresLevelByRef"], {
            root_key: 1, level_two_key: 2, level_three_key: 3,
        })
        self.assertEqual(stats["beforeAfterEdgesOverriddenByRequirementLevelGrouping"], 0)
        self.assertEqual(stats["requirementLevelGroupingOverrides"], [])

    def test_cross_level_after_rule_never_demotes_successor_below_native_requirement_level(self):
        root_key = "no-demotion-root"
        middle_key = "no-demotion-middle"
        level_three_key = "no-demotion-level-three"
        level_four_key = "no-demotion-level-four"
        records = {
            root_key: _manifest_mod("Root", "1.0", "Root.7z", key=root_key),
            middle_key: _manifest_mod("Middle", "1.0", "Middle.7z", key=middle_key, rules=[
                {"type": "requires", "reference": {
                    "id": root_key, "customFileName": "Root", "version": "1.0",
                }}
            ]),
            level_three_key: _manifest_mod("Level Three", "1.0", "Level-Three.7z", key=level_three_key, rules=[
                {"type": "requires", "reference": {
                    "id": middle_key, "customFileName": "Middle", "version": "1.0",
                }}
            ]),
            level_four_key: _manifest_mod("Level Four", "1.0", "Level-Four.7z", key=level_four_key, rules=[
                {"type": "requires", "reference": {
                    "id": level_three_key, "customFileName": "Level Three", "version": "1.0",
                }},
                {"type": "after", "reference": {
                    "id": middle_key, "customFileName": "Middle", "version": "1.0",
                }},
            ]),
        }
        matched = [
            {"modRef": ref, "targetName": f"MO2 {records[ref]['name']}", "enabled": True}
            for ref in (level_four_key, level_three_key, middle_key, root_key)
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, records, LOGGER, matching_rows=DEFAULT_ROWS,
            active_profile_refs=set(records),
        )

        self.assertEqual([item["modRef"] for item in ordered], [
            root_key, middle_key, level_three_key, level_four_key,
        ])
        self.assertEqual(stats["requiresLevelByRef"][level_four_key], 4)
        self.assertEqual(stats["requiresDisplayLevelByRef"][level_four_key], 4)
        self.assertNotIn(level_four_key, stats["requiresLevelBlockByRef"])
        self.assertEqual(stats["requirementEdgesOverriddenByRequirementLevelGrouping"], 0)
        self.assertEqual(stats["requirementLevelGroupingOverrides"], [])

    def test_rule_blocks_include_only_same_level_before_after_participants(self):
        root_key = "same-level-root"
        a_key, b_key, c_key = "same-level-a", "same-level-b", "same-level-c"
        d_key, e_key, f_key = "same-level-d", "same-level-e", "same-level-f"
        records = {
            root_key: _manifest_mod("Root", "1.0", "Root.7z", key=root_key),
            a_key: _manifest_mod("Peer A", "1.0", "Peer-A.7z", key=a_key, rules=[
                {"type": "requires", "reference": {"id": root_key, "customFileName": "Root", "version": "1.0"}},
                {"type": "before", "reference": {"id": b_key, "customFileName": "Peer B", "version": "1.0"}},
            ]),
            b_key: _manifest_mod("Peer B", "1.0", "Peer-B.7z", key=b_key, rules=[
                {"type": "requires", "reference": {"id": root_key, "customFileName": "Root", "version": "1.0"}},
            ]),
            c_key: _manifest_mod("Peer C", "1.0", "Peer-C.7z", key=c_key, rules=[
                {"type": "requires", "reference": {"id": root_key, "customFileName": "Root", "version": "1.0"}},
            ]),
            d_key: _manifest_mod("Peer D", "1.0", "Peer-D.7z", key=d_key, rules=[
                {"type": "requires", "reference": {"id": root_key, "customFileName": "Root", "version": "1.0"}},
                {"type": "before", "reference": {"id": e_key, "customFileName": "Peer E", "version": "1.0"}},
            ]),
            e_key: _manifest_mod("Peer E", "1.0", "Peer-E.7z", key=e_key, rules=[
                {"type": "requires", "reference": {"id": root_key, "customFileName": "Root", "version": "1.0"}},
            ]),
            f_key: _manifest_mod("Peer F", "1.0", "Peer-F.7z", key=f_key, rules=[
                {"type": "requires", "reference": {"id": root_key, "customFileName": "Root", "version": "1.0"}},
                {"type": "after", "reference": {"id": b_key, "customFileName": "Peer B", "version": "1.0"}},
            ]),
        }
        matched = [
            {"modRef": ref, "targetName": f"MO2 {records[ref]['name']}", "enabled": True}
            for ref in (a_key, b_key, c_key, d_key, e_key, f_key, root_key)
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, records, LOGGER, matching_rows=DEFAULT_ROWS,
            active_profile_refs=set(records),
        )

        self.assertEqual(stats["requiresLevelByRef"], {
            root_key: 1, a_key: 2, b_key: 2, c_key: 2, d_key: 2, e_key: 2, f_key: 2,
        })
        # Only the successor of each directed before/after edge is moved
        # into a Rule-Block. Peer C, A and E remain in the ordinary group.
        self.assertEqual(stats["requiresLevelBlockByRef"], {
            b_key: 1, e_key: 1, f_key: 2,
        })
        self.assertEqual(stats["sameLevelBeforeAfterRuleEdges"], 3)
        self.assertEqual(stats["sameLevelBeforeAfterRuleParticipantMods"], 3)
        self.assertEqual(stats["sameLevelBeforeAfterRuleBlocks"], 2)
        self.assertEqual([item["modRef"] for item in ordered], [
            root_key, a_key, c_key, d_key, b_key, e_key, f_key,
        ])

    def test_mods_without_requires_receive_rule_blocks_when_after_rules_need_them(self):
        a_key, b_key, c_key = "no-req-a", "no-req-b", "no-req-c"
        d_key, e_key, f_key = "no-req-d", "no-req-e", "no-req-f"
        records = {
            a_key: _manifest_mod("No-Req A", "1.0", "A.7z", key=a_key, rules=[
                {"type": "before", "reference": {
                    "id": b_key, "customFileName": "No-Req B", "version": "1.0",
                }},
            ]),
            b_key: _manifest_mod("No-Req B", "1.0", "B.7z", key=b_key, rules=[
                {"type": "after", "reference": {
                    "id": a_key, "customFileName": "No-Req A", "version": "1.0",
                }},
            ]),
            c_key: _manifest_mod("No-Req C", "1.0", "C.7z", key=c_key),
            d_key: _manifest_mod("No-Req D", "1.0", "D.7z", key=d_key, rules=[
                {"type": "before", "reference": {
                    "id": e_key, "customFileName": "No-Req E", "version": "1.0",
                }},
            ]),
            e_key: _manifest_mod("No-Req E", "1.0", "E.7z", key=e_key, rules=[
                {"type": "after", "reference": {
                    "id": d_key, "customFileName": "No-Req D", "version": "1.0",
                }},
            ]),
            f_key: _manifest_mod("No-Req F", "1.0", "F.7z", key=f_key, rules=[
                {"type": "after", "reference": {
                    "id": b_key, "customFileName": "No-Req B", "version": "1.0",
                }},
            ]),
        }
        matched = [
            {"modRef": ref, "targetName": f"MO2 {records[ref]['name']}", "enabled": True}
            for ref in (a_key, b_key, c_key, d_key, e_key, f_key)
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, records, LOGGER, matching_rows=DEFAULT_ROWS,
            active_profile_refs=set(records),
        )

        self.assertEqual(stats["requiresLevelByRef"], {})
        self.assertEqual(stats["requiresLevelBlockByRef"], {})
        self.assertEqual(stats["requiresNoRequirementBlockByRef"], {
            b_key: 1, e_key: 1, f_key: 2,
        })
        self.assertEqual(stats["noRequirementBeforeAfterRuleEdges"], 3)
        self.assertEqual(stats["noRequirementBeforeAfterRuleParticipantMods"], 3)
        self.assertEqual(stats["noRequirementBeforeAfterRuleBlocks"], 2)
        self.assertEqual([item["modRef"] for item in ordered], [
            a_key, c_key, d_key, b_key, e_key, f_key,
        ])

    def test_no_requirement_rule_block_continues_depth_from_requirement_level_block(self):
        root_key = "no-req-cross-root"
        level_two_base_key = "no-req-cross-level-two-base"
        level_two_block_one_key = "no-req-cross-level-two-block-one"
        no_requirement_successor_key = "no-req-cross-successor"
        records = {
            root_key: _manifest_mod("Cross Root", "1.0", "Cross-Root.7z", key=root_key),
            level_two_base_key: _manifest_mod(
                "Level Two Base", "1.0", "Level-Two-Base.7z", key=level_two_base_key,
                rules=[{"type": "requires", "reference": {
                    "id": root_key, "customFileName": "Cross Root", "version": "1.0",
                }}],
            ),
            level_two_block_one_key: _manifest_mod(
                "Level Two Block One", "1.0", "Level-Two-Block-One.7z",
                key=level_two_block_one_key, rules=[
                    {"type": "requires", "reference": {
                        "id": root_key, "customFileName": "Cross Root", "version": "1.0",
                    }},
                    {"type": "after", "reference": {
                        "id": level_two_base_key,
                        "customFileName": "Level Two Base", "version": "1.0",
                    }},
                ],
            ),
            no_requirement_successor_key: _manifest_mod(
                "No Requirement Successor", "1.0", "No-Requirement-Successor.7z",
                key=no_requirement_successor_key, rules=[
                    {"type": "after", "reference": {
                        "id": level_two_block_one_key,
                        "customFileName": "Level Two Block One", "version": "1.0",
                    }},
                ],
            ),
        }
        matched = [
            {"modRef": ref, "targetName": f"MO2 {records[ref]['name']}", "enabled": True}
            for ref in (
                no_requirement_successor_key, level_two_block_one_key,
                level_two_base_key, root_key,
            )
        ]

        _ordered, stats = vortex_rules_to_mo2_order(
            matched, records, LOGGER, matching_rows=DEFAULT_ROWS,
            active_profile_refs=set(records),
        )

        self.assertEqual(stats["requiresLevelBlockByRef"], {
            level_two_block_one_key: 1,
        })
        self.assertEqual(stats["requiresNoRequirementBlockByRef"], {
            no_requirement_successor_key: 2,
        })

    def test_vortex_requires_participants_are_grouped_before_all_non_requires_mods(self):
        required_key = "required-group-ref"
        dependent_key = "dependent-group-ref"
        unrelated_key = "unrelated-tail-ref"
        dependent = _manifest_mod(
            "Dependent Group", "1.0", "Dependent-Group.7z", key=dependent_key, rules=[
                {"type": "requires", "reference": {
                    "id": required_key, "customFileName": "Required Group", "version": "2.0",
                }}
            ],
        )
        required = _manifest_mod("Required Group", "2.0", "Required-Group.7z", key=required_key)
        unrelated = _manifest_mod("Unrelated", "1.0", "Unrelated.7z", key=unrelated_key)
        # A Nexus mod-page requirement is deliberately not a Vortex-native
        # requires rule and must not pull this entry into the first-stage group.
        unrelated["nexusModPageRequirements"] = {
            "status": "fetched", "gameId": "skyrimse",
            "nexusRequirements": [{"modId": "123", "modName": "Required Group"}],
        }
        matched = [
            {"modRef": unrelated_key, "targetName": "MO2 Unrelated"},
            {"modRef": dependent_key, "targetName": "MO2 Dependent"},
            {"modRef": required_key, "targetName": "MO2 Required"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {dependent_key: dependent, required_key: required, unrelated_key: unrelated},
            LOGGER, matching_rows=DEFAULT_ROWS,
            active_profile_refs={dependent_key, required_key, unrelated_key},
        )

        self.assertEqual(
            [item["modRef"] for item in ordered],
            [required_key, dependent_key, unrelated_key],
        )
        self.assertEqual(stats["requiresGroupMods"], 2)
        self.assertEqual(stats["nonRequiresModsAppended"], 1)
        self.assertEqual(stats["nexusModPageRequirementEdges"], 0)

    def test_vortex_requires_dependency_roots_are_promoted_above_dependent_mods(self):
        root_key = "foundation-ref"
        middle_key = "middle-ref"
        dependent_key = "top-dependent-ref"
        unrelated_key = "unrelated-ref"

        dependent = _manifest_mod(
            "Top Dependent", "1.0", "Top-Dependent.7z", key=dependent_key, rules=[
                {"type": "requires", "reference": {
                    "id": middle_key, "customFileName": "Middle Dependency", "version": "1.0",
                }}
            ],
        )
        middle = _manifest_mod(
            "Middle Dependency", "1.0", "Middle.7z", key=middle_key, rules=[
                {"type": "requires", "reference": {
                    "id": root_key, "customFileName": "Foundation", "version": "1.0",
                }}
            ],
        )
        # Foundation is required by Middle, but Foundation itself requires none.
        foundation = _manifest_mod("Foundation", "1.0", "Foundation.7z", key=root_key)
        unrelated = _manifest_mod("Unrelated", "1.0", "Unrelated.7z", key=unrelated_key)
        matched = [
            {"modRef": dependent_key, "targetName": "MO2 Top Dependent"},
            {"modRef": unrelated_key, "targetName": "MO2 Unrelated"},
            {"modRef": middle_key, "targetName": "MO2 Middle Dependency"},
            {"modRef": root_key, "targetName": "MO2 Foundation"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched,
            {dependent_key: dependent, middle_key: middle, root_key: foundation, unrelated_key: unrelated},
            LOGGER, matching_rows=DEFAULT_ROWS,
            active_profile_refs={dependent_key, middle_key, root_key, unrelated_key},
        )

        self.assertEqual(
            [item["modRef"] for item in ordered],
            [root_key, middle_key, dependent_key, unrelated_key],
        )
        self.assertEqual(stats["requiresDependencyRootMods"], 1)
        self.assertEqual(stats["requiresOtherParticipantMods"], 2)
        self.assertEqual(stats["requiresGroupMods"], 3)
        self.assertEqual(stats["nonRequiresModsAppended"], 1)
        self.assertEqual(stats["requiresLevelByRef"], {
            root_key: 1, middle_key: 2, dependent_key: 3,
        })
        self.assertEqual(
            [(item["level"], item["count"]) for item in stats["requiresLevels"]],
            [(1, 1), (2, 1), (3, 1)],
        )

    def test_vortex_requires_multiple_prerequisites_use_highest_dependency_level(self):
        root_a, root_b = "root-a", "root-b"
        middle_a, middle_b = "middle-a", "middle-b"
        top = "top-dependent"
        unrelated = "unrelated"
        records = {
            root_a: _manifest_mod("Root A", "1", "Root-A.7z", key=root_a),
            root_b: _manifest_mod("Root B", "1", "Root-B.7z", key=root_b),
            middle_a: _manifest_mod("Middle A", "1", "Middle-A.7z", key=middle_a, rules=[
                {"type": "requires", "reference": {"id": root_a, "customFileName": "Root A", "version": "1"}},
            ]),
            middle_b: _manifest_mod("Middle B", "1", "Middle-B.7z", key=middle_b, rules=[
                {"type": "requires", "reference": {"id": root_b, "customFileName": "Root B", "version": "1"}},
            ]),
            top: _manifest_mod("Top", "1", "Top.7z", key=top, rules=[
                {"type": "requires", "reference": {"id": middle_a, "customFileName": "Middle A", "version": "1"}},
                {"type": "requires", "reference": {"id": middle_b, "customFileName": "Middle B", "version": "1"}},
            ]),
            unrelated: _manifest_mod("Unrelated", "1", "Unrelated.7z", key=unrelated),
        }
        matched = [{"modRef": ref, "targetName": f"MO2 {records[ref]['name']}"}
                   for ref in (top, unrelated, middle_b, root_a, middle_a, root_b)]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, records, LOGGER, matching_rows=DEFAULT_ROWS,
            active_profile_refs=set(records),
        )

        self.assertEqual([item["modRef"] for item in ordered], [root_a, root_b, middle_a, middle_b, top, unrelated])
        self.assertEqual(stats["requiresLevelByRef"], {
            root_a: 1, root_b: 1, middle_a: 2, middle_b: 2, top: 3,
        })
        self.assertEqual(
            [(item["level"], item["count"]) for item in stats["requiresLevels"]],
            [(1, 2), (2, 2), (3, 1)],
        )

    def test_configured_rules_only_does_not_bypass_rows_with_game_file_identity(self):
        source = {
            "name": "Source mod name", "version": "1.0",
            "archive": {"fileName": "SourceArchive.7z"},
            "gameId": "skyrimse",
            "identifiers": {"nexusModId": 47165, "nexusFileId": 193606,
                          "other": {"gameId": "skyrimse"}},
        }
        context = ModMatchingContext([["name"]], LOGGER, game_id="skyrimse")
        context.add_target('target-mod', {}, name_aliases=['Different target name'], version='9.9', nexus_mod_id=47165, file_id=193606, game_id='skyrimse', archive_file_metadata={'fileName': 'DifferentTarget.7z', 'format': None, 'sizeBytes': None})
        self.assertEqual(context.find_candidates(source, configured_rules_only=True), [])
        self.assertEqual(context.last_outcome, "no_configured_matching_row")

        pair_context = ModMatchingContext([["file_id", "nexus_mod_id"]], LOGGER, game_id="skyrimse")
        pair_context.add_target('target-mod', {}, name_aliases=['Different target name'], version='9.9', nexus_mod_id=47165, file_id=193606, game_id='skyrimse', archive_file_metadata={'fileName': 'DifferentTarget.7z', 'format': None, 'sizeBytes': None})
        self.assertEqual(
            [item[0] for item in pair_context.find_candidates(source, configured_rules_only=True)],
            ["target-mod"],
        )

    def test_configured_rules_only_keeps_ambiguous_rows_ambiguous(self):
        context = ModMatchingContext([["name", "version"]], LOGGER, game_id="skyrimse")
        for key in ("candidate-a", "candidate-b"):
            context.add_target(key, {}, name_aliases=['Same Mod'], version='1.0', nexus_mod_id=47165, file_id=193606, game_id='skyrimse', archive_file_metadata={'fileName': f'{key}.7z', 'format': None, 'sizeBytes': None})
        source = {
            "name": "Same Mod", "version": "1.0", "archive": {},
            "gameId": "skyrimse",
            "identifiers": {"nexusModId": 47165, "nexusFileId": 193606},
        }
        candidates = context.find_candidates(
            source, configured_rules_only=True,
            native_reference={"idHint": "candidate-a", "fileMD5": "a" * 32},
        )
        self.assertEqual(candidates, [])
        self.assertTrue(context.last_ambiguous)
        self.assertEqual(context.last_outcome, "ambiguous_matching_result")
        self.assertEqual(
            [item[0] for item in context.last_ambiguous_candidates],
            ["candidate-a", "candidate-b"],
        )
        self.assertEqual(context.diagnostic_snapshot()["matchingReturn"], [])
        self.assertEqual(
            [item["targetKey"] for item in context.diagnostic_snapshot()["ambiguousCandidateGroup"]],
            ["candidate-a", "candidate-b"],
        )

    def test_native_vortex_file_md5_disambiguates_only_inside_configured_match_candidates(self):
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        shared_name = "Native Hint Mod"
        shared_version = "1.0"
        context.add_target('native-a', {}, name_aliases=[shared_name], version=shared_version, file_md5='aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', game_id='skyrimse', archive_file_metadata={'fileName': 'A.7z', 'format': '7z', 'sizeBytes': None})
        context.add_target('native-b', {}, name_aliases=[shared_name], version=shared_version, file_md5='bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', game_id='skyrimse', archive_file_metadata={'fileName': 'B.7z', 'format': '7z', 'sizeBytes': None})
        descriptor = {
            "name": shared_name, "version": shared_version, "archive": {},
            "identifiers": {},
        }
        candidates = context.find_candidates(
            descriptor, active_profile_keys={"native-a", "native-b"},
            mapped_target_keys={"native-a", "native-b"},
            native_reference={"fileMD5": "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"},
        )
        self.assertEqual([item[0] for item in candidates], ["native-b"])
        self.assertEqual(context.last_identity_resolution, "vortex_fileMD5")

    def test_native_vortex_id_hint_has_precedence_over_archive_md5_when_unique(self):
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER, game_id="skyrimse")
        for key, md5 in (("native-a", "a" * 32), ("native-b", "b" * 32)):
            context.add_target(key, {}, name_aliases=['Native Hint Mod'], version='1.0', file_md5=md5, game_id='skyrimse', archive_file_metadata={'fileName': f'{key}.7z', 'format': '7z', 'sizeBytes': None})
        candidates = context.find_candidates(
            {"name": "Native Hint Mod", "version": "1.0", "archive": {}, "identifiers": {}},
            active_profile_keys={"native-a", "native-b"},
            mapped_target_keys={"native-a", "native-b"},
            native_reference={"idHint": "native-a", "fileMD5": "b" * 32},
        )
        self.assertEqual([item[0] for item in candidates], ["native-b"])
        self.assertEqual(context.last_identity_resolution, "vortex_fileMD5")

    def test_explicit_vortex_rules_override_saved_mo2_priority_baseline(self):
        a_key = "snapshot-a-ref"
        b_key = "snapshot-b-ref"
        a = _manifest_mod("Snapshot A", "1.0", "A.7z", key=a_key)
        # B explicitly loads after A, so A must be earlier regardless of the
        # reversed saved MO2 snapshot baseline.
        b = _manifest_mod("Snapshot B", "1.0", "B.7z", key=b_key, rules=[
            {"type": "after", "reference": {
                "id": a_key, "customFileName": "Snapshot A", "version": "1.0",
            }}
        ])
        snapshot_id = "e" * 64
        snapshot = {"snapshotId": snapshot_id, "entries": [
            {"name": "Snapshot A", "marker": "+", "sourceOrderIndex": 0},
            {"name": "Snapshot B", "marker": "+", "sourceOrderIndex": 1},
        ]}
        matched = [
            {"modRef": a_key, "targetName": "MO2 Snapshot A", "preservedMo2Priority": 1},
            {"modRef": b_key, "targetName": "MO2 Snapshot B", "preservedMo2Priority": 0},
        ]
        baseline, basis, count = _apply_preserved_mo2_priority_order(
            matched, snapshot, snapshot_id, LOGGER,
        )
        self.assertEqual([item["modRef"] for item in baseline], [b_key, a_key])
        self.assertEqual(basis, "preserved_mo2_profile_priority_baseline")
        self.assertEqual(count, 2)

        ordered, stats = vortex_rules_to_mo2_order(
            baseline, {a_key: a, b_key: b}, LOGGER,
            matching_rows=DEFAULT_ROWS, active_profile_refs={a_key, b_key},
        )
        self.assertEqual([item["modRef"] for item in ordered], [a_key, b_key])
        self.assertEqual(stats["orderingEdgesApplied"], 1)

    def test_native_id_hint_enriches_reference_before_legacy_id(self):
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key="owner-id-hint", rules=[
            {"type": "requires", "reference": {
                "idHint": "native-target-key", "id": "stale-target-key",
            }}
        ])
        target = _manifest_mod(
            "Native Target", "2.0", "Native-Target.7z",
            key="target-manifest-id", vortex_key="native-target-key",
        )
        stale = _manifest_mod(
            "Stale Target", "2.0", "Stale-Target.7z",
            key="stale-manifest-id", vortex_key="stale-target-key",
        )
        _owners, enriched, unresolved = _enrich_preserved_vortex_rule_references(
            [owner, target, stale], LOGGER,
            active_profile_refs={"owner-id-hint", "target-manifest-id", "stale-manifest-id"},
        )
        self.assertEqual((enriched, unresolved), (1, 0))
        reference = owner["extensions"]["vortex"]["modRules"][0]["reference"]
        self.assertEqual(reference["mvtbTargetDescriptor"]["customFileName"], "Native Target")
        self.assertTrue(reference["mvtbTargetProfileMember"])

    def test_unique_archive_file_md5_can_enrich_reference_when_native_id_is_missing(self):
        md5 = "1234567890abcdef1234567890abcdef"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key="owner-md5", rules=[
            {"type": "requires", "reference": {"fileMD5": md5}}
        ])
        target = _manifest_mod(
            "MD5 Target", "2.0", "MD5-Target.7z",
            key="target-md5", vortex_key="native-md5-target",
        )
        target["extensions"]["vortex"]["modAttributes"]["fileMD5"] = md5
        _owners, enriched, unresolved = _enrich_preserved_vortex_rule_references(
            [owner, target], LOGGER, active_profile_refs={"owner-md5", "target-md5"},
        )
        self.assertEqual((enriched, unresolved), (1, 0))
        reference = owner["extensions"]["vortex"]["modRules"][0]["reference"]
        self.assertEqual(reference["mvtbTargetDescriptor"]["customFileName"], "MD5 Target")

    def test_vortex_requires_ignores_inactive_target(self):
        owner_key = "owner-ref"
        inactive_key = "inactive-ref"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "requires", "reference": {
                "id": inactive_key, "customFileName": "Inactive", "version": "1.0",
            }}
        ])
        inactive = _manifest_mod("Inactive", "1.0", "Inactive.7z", key=inactive_key)
        matched = [{"modRef": owner_key, "targetName": "MO2 Owner"}]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, inactive_key: inactive}, LOGGER,
            matching_rows=DEFAULT_ROWS, active_profile_refs={owner_key},
        )

        self.assertEqual([item["modRef"] for item in ordered], [owner_key])
        self.assertEqual(stats["requirementEdgesApplied"], 0)
        self.assertEqual(stats["requirementsSkippedTargetNotInActiveProfile"], 1)


    def test_versionless_vortex_requirement_uses_only_one_selected_active_mod(self):
        dependent_key = "versionless-dependent"
        required_key = "versionless-required-active"
        dependent = _manifest_mod("Dependent", "1.0", "Dependent.7z", key=dependent_key, rules=[
            {"rule": {"type": "required", "reference": {
                "id": required_key, "mvtbTargetProfileMember": True,
                "mvtbTargetDescriptor": {
                    "customFileName": "(Core) Required", "modName": "Required",
                    "version": "", "archive": {"fileName": "", "format": ""},
                },
            }}}
        ])
        required = _manifest_mod("Internal Required", "3.0", "Required-3.0.7z", key=required_key)
        required["extensions"]["vortex"]["modAttributes"]["customFileName"] = "(Core) Required"
        inactive_duplicate = _manifest_mod(
            "Internal Required Old", "2.0", "Required-2.0.7z", key="versionless-required-inactive",
        )
        inactive_duplicate["extensions"]["vortex"]["modAttributes"]["customFileName"] = "(Core) Required"
        matched = [
            {"modRef": dependent_key, "targetName": "MO2 Dependent"},
            {"modRef": required_key, "targetName": "MO2 Required"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {
                dependent_key: dependent, required_key: required,
                "versionless-required-inactive": inactive_duplicate,
            }, LOGGER, matching_rows=DEFAULT_ROWS,
            active_profile_refs={dependent_key, required_key},
        )

        self.assertEqual([item["modRef"] for item in ordered], [required_key, dependent_key])
        self.assertEqual(stats["requirementEdgesApplied"], 1)
        self.assertEqual(stats["requirementsSkippedTargetNotInActiveProfile"], 0)

    def test_vortex_requires_cycles_are_reported_without_dropping_mods(self):
        a_key, b_key = "a-ref", "b-ref"
        a = _manifest_mod("A", "1.0", "A.7z", key=a_key, rules=[
            {"type": "requires", "reference": {"id": b_key, "customFileName": "B", "version": "1.0"}}
        ])
        b = _manifest_mod("B", "1.0", "B.7z", key=b_key, rules=[
            {"type": "requires", "reference": {"id": a_key, "customFileName": "A", "version": "1.0"}}
        ])
        matched = [
            {"modRef": b_key, "targetName": "MO2 B"},
            {"modRef": a_key, "targetName": "MO2 A"},
        ]

        ordered, stats = vortex_rules_to_mo2_order(
            matched, {a_key: a, b_key: b}, LOGGER,
            matching_rows=DEFAULT_ROWS, active_profile_refs={a_key, b_key},
        )

        self.assertEqual({item["modRef"] for item in ordered}, {a_key, b_key})
        self.assertEqual(len(stats["requirementCycles"]), 1)
        self.assertEqual(stats["requirementEdgesApplied"], 2)

    def test_scanned_rule_reference_is_enriched_with_actual_source_custom_name_version_and_archive(self):
        owner = _manifest_mod("Owner Mod", "1.0", "Owner.7z", key="owner-key", rules=[
            {"type": "after", "reference": {"id": "old-vortex-target-key"}}
        ])
        target = _manifest_mod(
            "Internal Target Record Name", "4.2.7", "The-New-Gentleman-4.2.7.7z",
            key="target-key", vortex_key="old-vortex-target-key",
        )
        target["extensions"]["vortex"]["modAttributes"].update({
            "customFileName": "(Body) The New Gentleman",
            "modName": "The New Gentleman",
            "version": "4.2.7",
            "fileName": "The-New-Gentleman-4.2.7.7z",
        })
        owners, enriched, unresolved = _enrich_preserved_vortex_rule_references([owner, target], LOGGER)
        self.assertEqual((owners, enriched, unresolved), (1, 1, 0))

        rule = owner["extensions"]["vortex"]["modRules"][0]
        descriptor, reason = ModMatchingContext(DEFAULT_ROWS, LOGGER).rule_descriptor(rule)
        self.assertEqual(reason, "rule_fields_extracted")
        self.assertEqual(descriptor["name"], "(Body) The New Gentleman")
        self.assertEqual(descriptor["version"], "4.2.7")
        self.assertEqual(descriptor["archive"]["fileName"], "The-New-Gentleman-4.2.7.7z")
        self.assertNotIn("other", descriptor["identifiers"])

        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        context.add_vortex_targets({"new-target-created-this-run": _vortex_target(
            "(Body) The New Gentleman", "4.2.7", "The-New-Gentleman-4.2.7.7z"
        )})
        self.assertEqual(
            [key for key, _ in context.find_candidates(descriptor)],
            ["new-target-created-this-run"],
        )

    def test_reference_id_is_not_available_as_an_optional_match_filter_after_enrichment(self):
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key="owner-key", rules=[
            {"type": "after", "reference": {"id": "old-target-key"}}
        ])
        target = _manifest_mod("Target", "2.0", "Target.7z", key="target-ref", vortex_key="old-target-key")
        _enrich_preserved_vortex_rule_references([owner, target], LOGGER)
        rule = owner["extensions"]["vortex"]["modRules"][0]
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        descriptor, reason = context.rule_descriptor(rule)
        self.assertEqual(reason, "rule_fields_extracted")
        self.assertNotIn("other", descriptor["identifiers"])
        self.assertNotIn("vortexModKey", descriptor["identifiers"].get("other", {}))

    def test_mo2_to_vortex_skips_rules_with_inactive_source_target_even_if_hints_match(self):
        owner = {
            "id": "owner-ref", "name": "Owner",
            "extensions": {"vortex": {"modRules": [{
                "type": "after",
                "reference": {
                    "id": "inactive-internal-key",
                    "mvtbTargetProfileMember": False,
                    # These fields would otherwise match the destination. They
                    # must not revive a rule whose source endpoint is inactive.
                    "versionMatch": "1.0",
                    "fileExpression": "InactiveTarget-1.0.7z",
                },
            }]}},
        }
        new_mods = {"owner-target": {"rules": []}}
        matching_context = ModMatchingContext([["archive_filename"]], LOGGER)
        matching_context.add_vortex_targets({
            "destination-target": _vortex_target("Inactive Target", "1.0", "InactiveTarget-1.0.7z")
        })

        added, skipped = _map_preserved_vortex_rules(
            {"owner-ref": owner}, {"owner-ref": "owner-target"},
            new_mods, {}, True, LOGGER, active_source_refs={"owner-ref"},
            matching_context=matching_context,
        )

        self.assertEqual(added, 0)
        self.assertEqual(skipped, 1)
        self.assertEqual(new_mods["owner-target"]["rules"], [])
        # The manifest is not mutated: the transfer-only marker is consumed
        # from the deep-copied rule before any destination write.
        self.assertIs(
            owner["extensions"]["vortex"]["modRules"][0]["reference"]["mvtbTargetProfileMember"],
            False,
        )

    def test_mo2_to_vortex_requires_current_active_source_membership_even_if_hints_match(self):
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key="owner-ref", rules=[{
            "type": "after",
            "reference": {
                "id": "inactive-vortex-key",
                "mvtbTargetProfileMember": True,
                "mvtbTargetDescriptor": {
                    "customFileName": "(Body) Target", "modName": "Target",
                    "version": "1.0", "archive": {"fileName": "Target-1.0.7z", "format": "7z"},
                },
            },
        }])
        inactive_target = _manifest_mod(
            "(Body) Target", "1.0", "Target-1.0.7z", key="inactive-target-ref",
            vortex_key="inactive-vortex-key",
        )
        new_mods = {"owner-target": {"rules": []}}
        context = ModMatchingContext([["name", "version"]], LOGGER)
        context.add_vortex_targets({
            "destination-target": _vortex_target("(Body) Target", "1.0", "Target-1.0.7z")
        })

        added, skipped = _map_preserved_vortex_rules(
            {"owner-ref": owner, "inactive-target-ref": inactive_target},
            {"owner-ref": "owner-target"}, new_mods, {}, True, LOGGER,
            active_source_refs={"owner-ref"}, matching_context=context,
        )

        self.assertEqual((added, skipped), (0, 1))
        self.assertEqual(new_mods["owner-target"]["rules"], [])

    def test_current_active_membership_overrides_stale_false_marker(self):
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key="owner-ref", rules=[{
            "type": "after",
            "reference": {
                "id": "active-vortex-key",
                "mvtbTargetProfileMember": False,
                "customFileName": "(Body) Target", "version": "1.0",
            },
        }])
        active_target = _manifest_mod(
            "(Body) Target", "1.0", "Target-1.0.7z", key="active-target-ref",
            vortex_key="active-vortex-key",
        )
        new_mods = {"owner-target": {"rules": []}}
        context = ModMatchingContext([["name", "version"]], LOGGER)
        context.add_vortex_targets({
            "destination-target": _vortex_target("(Body) Target", "1.0", "Target-1.0.7z")
        })

        added, skipped = _map_preserved_vortex_rules(
            {"owner-ref": owner, "active-target-ref": active_target},
            {"owner-ref": "owner-target", "active-target-ref": "destination-target"}, new_mods, {}, True, LOGGER,
            active_source_refs={"owner-ref", "active-target-ref"}, matching_context=context,
        )

        self.assertEqual((added, skipped), (1, 0))
        self.assertEqual(new_mods["owner-target"]["rules"][0]["reference"]["id"], "destination-target")

    def test_duplicate_original_vortex_key_in_active_profile_is_skipped_as_ambiguous(self):
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key="owner-ref", rules=[{
            "type": "after",
            "reference": {"id": "duplicate-vortex-key", "customFileName": "Target", "version": "1.0"},
        }])
        target_a = _manifest_mod("Target", "1.0", "Target-A.7z", key="target-a", vortex_key="duplicate-vortex-key")
        target_b = _manifest_mod("Target", "1.0", "Target-B.7z", key="target-b", vortex_key="duplicate-vortex-key")
        new_mods = {"owner-target": {"rules": []}}
        context = ModMatchingContext([["name", "version"]], LOGGER)
        context.add_vortex_targets({
            "destination-target": _vortex_target("Target", "1.0", "Target.7z")
        })

        added, skipped = _map_preserved_vortex_rules(
            {"owner-ref": owner, "target-a": target_a, "target-b": target_b},
            {"owner-ref": "owner-target"}, new_mods, {}, True, LOGGER,
            active_source_refs={"owner-ref", "target-a", "target-b"}, matching_context=context,
        )

        self.assertEqual((added, skipped), (0, 1))
        self.assertEqual(new_mods["owner-target"]["rules"], [])

    def test_transfer_created_mods_are_added_to_the_same_catalog_before_rule_matching(self):
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        created_during_transfer = {
            "created-target": _vortex_target("(Body) Created Target", "3.0", "Created-3.0.7z")
        }
        context.add_vortex_targets(created_during_transfer)
        descriptor = {
            "name": "(Body) Created Target", "version": "3.0",
            "archive": {"fileName": "Created-3.0.7z", "format": "7z"},
        }
        self.assertEqual([key for key, _ in context.find_candidates(descriptor)], ["created-target"])

    def test_vortex_export_preserves_rule_metadata_without_secondary_filter(self):
        raw_rule = {
            "type": "after",
            "reference": {"id": "opaque-vortex-reference", "versionMatch": "1.0"},
        }
        exported, _ = vortex_export_to_manifest({
            "format": EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim Special Edition"},
            "profile": {"id": "profile-1", "name": "Matching Test"},
            "activeOnly": True,
            "mods": [{
                "id": "vortex-owner-key",
                "name": "(Test) Owner", "enabled": True, "version": "1.0",
                "archiveName": "Owner-1.0.7z", "archiveFormat": "7z",
                "vortexAttributes": {"customFileName": "(Test) Owner"},
                "modRules": [raw_rule],
            }],
        }, LOGGER)
        record = exported["mods"][0]
        preserved = record["extensions"]["vortex"]["modRules"]
        self.assertEqual(len(preserved), 1)
        # An unknown source-local pointer cannot be shipped in a portable
        # package. Preserve the rule and its version semantics, but not the
        # unresolved Vortex-local ID.
        self.assertNotIn("id", preserved[0]["reference"])
        self.assertEqual(preserved[0]["reference"]["versionMatch"], "1.0")
        self.assertIs(preserved[0]["reference"]["mvtbTargetProfileMember"], False)
        export_meta = exported["extensions"]["vortexExport"]
        self.assertFalse(export_meta["ruleMetadataPreservedUnchanged"])
        self.assertEqual(export_meta["preservedRuleCount"], 1)
        self.assertEqual(export_meta["ruleTargetMatching"], "shared_configured_mod_matching")

    def test_vortex_export_enriches_rule_targets_from_full_scanned_mod_metadata(self):
        exported, _ = vortex_export_to_manifest({
            "format": EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim Special Edition"},
            "profile": {"id": "profile-1", "name": "Rule Descriptor Export"},
            "activeOnly": True,
            "mods": [
                {
                    "id": "owner-key", "name": "Owner", "enabled": True,
                    "version": "1.0", "archiveName": "Owner.7z", "archiveFormat": "7z",
                    "modRules": [{"type": "after", "reference": {"id": "target-key"}}],
                },
                {
                    "id": "target-key", "name": "Internal Target", "enabled": True,
                    "version": "4.2.7", "archiveName": "TNG-4.2.7.7z", "archiveFormat": "7z",
                    "vortexAttributes": {"customFileName": "(Body) The New Gentleman"},
                },
            ],
        }, LOGGER)
        owner = next(item for item in exported["mods"] if item["name"] == "Owner")
        rule = owner["extensions"]["vortex"]["modRules"][0]
        self.assertEqual(
            rule["reference"]["mvtbTargetDescriptor"]["customFileName"],
            "(Body) The New Gentleman",
        )
        self.assertEqual(
            rule["reference"]["mvtbTargetDescriptor"]["version"], "4.2.7",
        )
        vortex_export_meta = exported["extensions"]["vortexExport"]
        self.assertEqual(vortex_export_meta["ruleTargetDescriptorsEnriched"], 1)
        self.assertFalse(vortex_export_meta["ruleMetadataPreservedUnchanged"])

    def test_vortex_to_mo2_id_only_rule_cannot_match_by_local_key(self):
        owner_key = "vortex-owner"
        target_key = "vortex-target"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "after", "reference": {"id": target_key}}
        ])
        target = _manifest_mod("Target", "2.0", "Target.7z", key=target_key)
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": target_key, "targetName": "MO2 Target"},
        ]
        for rows in (DEFAULT_ROWS, [["vortex_mod_id"]]):
            ordered, stats = vortex_rules_to_mo2_order(
                matched, {owner_key: owner, target_key: target}, LOGGER,
                matching_rows=rows,
            )
            self.assertEqual(stats["orderingEdgesApplied"], 0)
            self.assertEqual([item["modRef"] for item in ordered], [owner_key, target_key])

    def test_rule_candidate_scope_prefers_only_active_transferred_profile_targets(self):
        owner_key = "owner-ref"
        active_key = "active-target-ref"
        inactive_duplicate_key = "inactive-duplicate-ref"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "after", "reference": {
                "customFileName": "Scoped Target", "version": "2.0",
                "fileExpression": "Scoped-2.0.7z",
            }}
        ])
        active_target = _manifest_mod("Scoped Target", "2.0", "Scoped-2.0.7z", key=active_key)
        inactive_duplicate = _manifest_mod(
            "Scoped Target", "2.0", "Scoped-2.0.7z", key=inactive_duplicate_key,
        )
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": active_key, "targetName": "MO2 Active Target"},
        ]
        ordered, stats = vortex_rules_to_mo2_order(
            matched,
            {owner_key: owner, active_key: active_target,
             inactive_duplicate_key: inactive_duplicate},
            LOGGER,
            matching_rows=DEFAULT_ROWS,
            active_profile_refs={owner_key, active_key},
        )
        self.assertEqual(stats["orderingEdgesApplied"], 1)
        self.assertEqual(stats["activeProfileReferences"], 2)
        self.assertEqual(stats["mappedActiveReferences"], 2)
        self.assertEqual({item["modRef"] for item in ordered}, {owner_key, active_key})
        self.assertNotIn(inactive_duplicate_key, {item["modRef"] for item in ordered})


    def test_vortex_rule_enrichment_uses_only_the_selected_active_source_version(self):
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key="owner-ref", rules=[
            {"type": "after", "reference": {"id": "active-vortex-key"}},
            {"type": "after", "reference": {"id": "inactive-vortex-key"}},
        ])
        active_target = _manifest_mod(
            "Internal Active Name", "2.5", "Active-2.5.7z", key="active-ref",
            vortex_key="active-vortex-key",
        )
        active_target["extensions"]["vortex"]["modAttributes"].update({
            "customFileName": "(Body) Active Target", "modName": "Active Target",
        })
        inactive_target = _manifest_mod(
            "Internal Old Name", "1.0", "Old-1.0.7z", key="inactive-ref",
            vortex_key="inactive-vortex-key",
        )
        owners, enriched, unresolved = _enrich_preserved_vortex_rule_references(
            [owner, active_target, inactive_target], LOGGER,
            active_profile_refs={"owner-ref", "active-ref"},
        )
        self.assertEqual((owners, enriched, unresolved), (1, 1, 1))
        active_reference = owner["extensions"]["vortex"]["modRules"][0]["reference"]
        inactive_reference = owner["extensions"]["vortex"]["modRules"][1]["reference"]
        self.assertIs(active_reference["mvtbTargetProfileMember"], True)
        self.assertEqual(active_reference["mvtbTargetDescriptor"]["customFileName"], "(Body) Active Target")
        self.assertEqual(active_reference["mvtbTargetDescriptor"]["version"], "2.5")
        self.assertIs(inactive_reference["mvtbTargetProfileMember"], False)
        self.assertNotIn("mvtbTargetDescriptor", inactive_reference)

    def test_missing_rule_version_uses_only_a_unique_selected_active_entry(self):
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        context.add_vortex_manifest_targets({
            "active-only-version": _manifest_mod(
                "(Body) Single Version", "3.0", "Single-3.0.7z", key="active-only-version",
            ),
            "inactive-old-version": _manifest_mod(
                "(Body) Single Version", "2.0", "Single-2.0.7z", key="inactive-old-version",
            ),
        })
        source = {"name": "(Body) Single Version", "version": "", "archive": {}}
        found = context.find_candidates(
            source, active_profile_keys={"active-only-version"},
            mapped_target_keys={"active-only-version"},
        )
        self.assertEqual([key for key, _ in found], ["active-only-version"])
        self.assertTrue(context.last_row_diagnostics[-1]["missingVersionUsesSelectedActiveEntry"])

        duplicate = _manifest_mod(
            "(Body) Single Version", "3.1", "Single-3.1.7z", key="active-second-version",
        )
        context.add_vortex_manifest_targets({"active-second-version": duplicate})
        found = context.find_candidates(
            source, active_profile_keys={"active-only-version", "active-second-version"},
            mapped_target_keys={"active-only-version", "active-second-version"},
        )
        self.assertEqual(found, [])
        self.assertTrue(context.last_ambiguous)

    def test_versionless_rule_uses_the_only_selected_active_mod_and_existing_mapping(self):
        owner_key = "versionless-owner"
        target_key = "versionless-target-active"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "after", "reference": {
                "mvtbTargetProfileMember": True,
                "mvtbTargetDescriptor": {
                    "customFileName": "(Body) Single Version Target",
                    "modName": "Single Version Target", "version": "",
                    "archive": {"fileName": "", "format": ""},
                },
            }}
        ])
        active_target = _manifest_mod(
            "Internal Target", "3.0", "Target-3.0.7z", key=target_key,
        )
        active_target["extensions"]["vortex"]["modAttributes"]["customFileName"] = "(Body) Single Version Target"
        inactive_target = _manifest_mod(
            "Internal Target Old", "2.0", "Target-2.0.7z", key="versionless-target-inactive",
        )
        inactive_target["extensions"]["vortex"]["modAttributes"]["customFileName"] = "(Body) Single Version Target"
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": target_key, "targetName": "MO2 Active Target"},
        ]
        ordered, stats = vortex_rules_to_mo2_order(
            matched,
            {owner_key: owner, target_key: active_target,
             "versionless-target-inactive": inactive_target},
            LOGGER, matching_rows=DEFAULT_ROWS,
            active_profile_refs={owner_key, target_key},
        )
        self.assertEqual(stats["orderingEdgesApplied"], 1)
        self.assertEqual({item["modRef"] for item in ordered}, {owner_key, target_key})

    def test_known_inactive_rule_reference_is_not_rebound_to_active_duplicate(self):
        owner_key = "owner-ref"
        inactive_ref = _manifest_mod("Target", "1.0", "Old.7z", key="inactive-ref")
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "after", "reference": {
                "id": "inactive-vortex-key",
                "mvtbTargetProfileMember": False,
                "mvtbTargetDescriptor": {
                    "customFileName": "Target", "modName": "Target", "version": "1.0",
                    "archive": {"fileName": "Old.7z", "format": "7z"},
                },
            }}
        ])
        active_target = _manifest_mod("Target", "2.0", "Current.7z", key="active-ref")
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": "active-ref", "targetName": "MO2 Target"},
        ]
        ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, "inactive-ref": inactive_ref, "active-ref": active_target},
            LOGGER, matching_rows=DEFAULT_ROWS,
            active_profile_refs={owner_key, "active-ref"},
        )
        self.assertEqual(stats["orderingEdgesApplied"], 0)
        self.assertEqual(stats["rulesSkippedTargetNotInActiveProfile"], 1)
        self.assertEqual([item["modRef"] for item in ordered], [owner_key, "active-ref"])
        self.assertNotIn("mvtbTargetProfileMember", owner["extensions"]["vortex"]["modRules"][0]["reference"])

    def test_stale_cached_rule_descriptor_is_removed_when_target_is_not_active(self):
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key="owner-record", rules=[
            {"type": "after", "reference": {
                "id": "inactive-vortex-key",
                "mvtbTargetDescriptor": {
                    "customFileName": "Old Target", "modName": "Old Target",
                    "version": "1.0", "archive": {"fileName": "Old.7z"},
                },
            }}
        ])
        active_target = _manifest_mod(
            "Current Target", "2.0", "Current.7z", key="active-target-record",
        )
        _enrich_preserved_vortex_rule_references(
            [owner, active_target], LOGGER,
            active_profile_refs={"owner-record", "active-target-record"},
        )
        reference = owner["extensions"]["vortex"]["modRules"][0]["reference"]
        self.assertIs(reference.get("mvtbTargetProfileMember"), False)
        self.assertNotIn("mvtbTargetDescriptor", reference)

    def test_rule_target_outside_selected_active_profile_is_classified(self):
        owner_key = "owner-ref"
        inactive_key = "inactive-target-ref"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "after", "reference": {
                "customFileName": "Inactive Target", "version": "2.0",
                "fileExpression": "Inactive-2.0.7z",
            }}
        ])
        inactive_target = _manifest_mod("Inactive Target", "2.0", "Inactive-2.0.7z", key=inactive_key)
        matched = [{"modRef": owner_key, "targetName": "MO2 Owner"}]
        ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, inactive_key: inactive_target}, LOGGER,
            matching_rows=DEFAULT_ROWS, active_profile_refs={owner_key},
        )
        self.assertEqual(stats["orderingEdgesApplied"], 0)
        self.assertEqual(stats["rulesSkippedTargetNotInActiveProfile"], 1)
        self.assertEqual(stats["ruleSkipReasons"].get("target_not_in_active_profile"), 1)
        self.assertEqual([item["modRef"] for item in ordered], [owner_key])

    def test_active_profile_rule_target_without_mo2_mapping_is_not_used(self):
        owner_key = "owner-ref"
        active_unmapped_key = "active-unmapped-ref"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "after", "reference": {
                "customFileName": "Active But Unmapped", "version": "2.0",
                "fileExpression": "Active-Unmapped-2.0.7z",
            }}
        ])
        target = _manifest_mod(
            "Active But Unmapped", "2.0", "Active-Unmapped-2.0.7z", key=active_unmapped_key,
        )
        matched = [{"modRef": owner_key, "targetName": "MO2 Owner"}]
        ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, active_unmapped_key: target}, LOGGER,
            matching_rows=DEFAULT_ROWS,
            active_profile_refs={owner_key, active_unmapped_key},
        )
        self.assertEqual(stats["orderingEdgesApplied"], 0)
        self.assertEqual(stats["rulesSkippedTargetNotTransferred"], 1)
        self.assertEqual(stats["ruleSkipReasons"].get("target_not_transferred"), 1)
        self.assertEqual([item["modRef"] for item in ordered], [owner_key])

    def test_rule_match_diagnostics_record_per_filter_and_candidate_details(self):
        context = ModMatchingContext([["name", "version"]], LOGGER)
        context.add_vortex_manifest_targets({
            "in-profile": _manifest_mod("Target", "2.0", "Target.7z", key="in-profile"),
            "outside-profile": _manifest_mod("Target", "2.0", "Target.7z", key="outside-profile"),
        })
        source = _manifest_mod("Target", "2.0", "Target.7z")
        found = context.find_candidates(
            source, active_profile_keys={"in-profile"}, mapped_target_keys={"in-profile"},
        )
        self.assertEqual([key for key, _ in found], ["in-profile"])
        row = context.last_row_diagnostics[0]
        self.assertEqual(row["filterCandidateCounts"], {"name": 2, "version": 2})
        self.assertEqual(row["intersectionCandidateCount"], 2)
        self.assertEqual(row["activeProfileCandidateCount"], 1)
        self.assertEqual(row["mappedTargetCandidateCount"], 1)
        self.assertEqual(row["candidates"][1]["activeProfileMember"], False)

    def test_rule_descriptor_failure_reason_is_source_unresolved_when_required_fields_missing(self):
        owner_key = "owner-ref"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "after", "reference": {"name": "Only A Name"}}
        ])
        matched = [{"modRef": owner_key, "targetName": "MO2 Owner"}]
        ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner}, LOGGER,
            matching_rows=DEFAULT_ROWS, active_profile_refs={owner_key},
        )
        self.assertEqual(stats["orderingEdgesApplied"], 0)
        self.assertEqual(stats["ruleSkipReasons"].get("source_descriptor_unresolved"), 1)
        self.assertEqual([item["modRef"] for item in ordered], [owner_key])



    def test_vortex_rule_diagnostics_classify_name_version_and_archive_failures(self):
        owner_key = "owner-ref"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "after", "reference": {
                "customFileName": "A Known Name", "version": "9.9",
            }},
            {"type": "after", "reference": {"customFileName": "Archive Missing"}},
        ])
        installed = _manifest_mod("A Known Name", "1.0", "A-Known-Name.7z", key="installed")
        matched = [{"modRef": owner_key, "targetName": "MO2 Owner"}]
        _ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, "installed": installed}, LOGGER,
            matching_rows=DEFAULT_ROWS, active_profile_refs={owner_key, "installed"},
        )
        self.assertEqual(stats["ruleSkipReasons"].get("name_version_mismatch"), 1)
        self.assertEqual(stats["ruleSkipReasons"].get("archive_filename_unavailable"), 2)
        self.assertEqual(stats["ruleSkipReasons"].get("source_descriptor_unresolved"), 1)

    def test_vortex_rule_diagnostics_classify_ambiguous_configured_match(self):
        owner_key = "owner-ref"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "after", "reference": {
                "customFileName": "Duplicate Target", "version": "2.0",
                "fileExpression": "Duplicate-2.0.7z",
            }}
        ])
        target_a = _manifest_mod("Duplicate Target", "2.0", "A.7z", key="target-a")
        target_b = _manifest_mod("Duplicate Target", "2.0", "B.7z", key="target-b")
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": "target-a", "targetName": "MO2 Target A"},
            {"modRef": "target-b", "targetName": "MO2 Target B"},
        ]
        _ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, "target-a": target_a, "target-b": target_b}, LOGGER,
            matching_rows=DEFAULT_ROWS,
            active_profile_refs={owner_key, "target-a", "target-b"},
        )
        self.assertEqual(stats["rulesSkippedAmbiguousReference"], 1)
        self.assertEqual(stats["ruleSkipReasons"].get("ambiguous_matching_result"), 1)



    def test_active_unmapped_duplicate_prevents_false_unique_rule_mapping(self):
        owner_key = "owner-ref"
        mapped_key = "mapped-target-ref"
        unmapped_key = "unmapped-duplicate-ref"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[
            {"type": "after", "reference": {
                "customFileName": "Duplicate Active Target", "version": "2.0",
                "fileExpression": "Duplicate-2.0.7z",
            }}
        ])
        mapped = _manifest_mod("Duplicate Active Target", "2.0", "Mapped.7z", key=mapped_key)
        unmapped = _manifest_mod("Duplicate Active Target", "2.0", "Unmapped.7z", key=unmapped_key)
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": mapped_key, "targetName": "MO2 Target"},
        ]
        _ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, mapped_key: mapped, unmapped_key: unmapped}, LOGGER,
            matching_rows=DEFAULT_ROWS,
            active_profile_refs={owner_key, mapped_key, unmapped_key},
        )
        self.assertEqual(stats["orderingEdgesApplied"], 0)
        self.assertEqual(stats["rulesSkippedAmbiguousReference"], 1)
        self.assertEqual(stats["ruleSkipReasons"].get("ambiguous_matching_result"), 1)


    def test_successful_bulk_match_can_skip_expensive_candidate_diagnostics(self):
        source = _manifest_mod("Compact Match", "1.0", "Compact-1.0.7z")
        context = ModMatchingContext([["name", "version"]], LOGGER)
        context.add_vortex_targets({
            "compact-target": _vortex_target("Compact Match", "1.0", "Compact-1.0.7z")
        })

        candidates = context.find_candidates(source, include_diagnostics=False)

        self.assertEqual([item[0] for item in candidates], ["compact-target"])
        self.assertEqual(context.last_outcome, "matched")
        self.assertEqual(context.last_match_row, 1)
        self.assertEqual(context.last_match_filters, ["name", "version"])
        self.assertEqual(context.last_candidate_diagnostics, [])
        self.assertNotIn("candidates", context.last_row_diagnostics[0])


if __name__ == "__main__":
    unittest.main()
