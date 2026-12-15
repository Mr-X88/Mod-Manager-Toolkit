# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import unittest

from mo2_vortex_bridge.vortex_direct import _canonical_game_id, _vortex_game_domain
from mo2_vortex_bridge.game_identity import (
    identity_from_mo2,
    identity_from_vortex,
    normalize_game_domain,
    vortex_id_for_domain,
)


class GameIdentityTests(unittest.TestCase):
    def test_skyrim_se_display_name_maps_to_separate_manager_ids(self):
        identity = identity_from_mo2("Skyrim Special Edition")
        self.assertEqual(identity.domain, "skyrimspecialedition")
        self.assertEqual(identity.vortex_id, "skyrimse")
        self.assertEqual(identity.display_name, "Skyrim Special Edition")

    def test_fallout_new_vegas_maps_to_different_vortex_id(self):
        identity = identity_from_mo2("newvegas")
        self.assertEqual(identity.domain, "newvegas")
        self.assertEqual(identity.vortex_id, "falloutnv")

    def test_vortex_metadata_domain_takes_precedence_over_id_fallback(self):
        identity = identity_from_vortex(
            "skyrimse", {"name": "Skyrim Special Edition", "domainName": "skyrimspecialedition"}
        )
        self.assertEqual(identity.domain, "skyrimspecialedition")
        self.assertEqual(identity.vortex_id, "skyrimse")
        self.assertEqual(identity.display_name, "Skyrim Special Edition")

    def test_unknown_valid_domain_uses_same_internal_id_without_guessing_name(self):
        identity = identity_from_mo2("somegame_slug")
        self.assertEqual(identity.domain, "somegame_slug")
        self.assertEqual(identity.vortex_id, "somegame_slug")

    def test_unknown_display_name_is_not_guessed(self):
        self.assertIsNone(normalize_game_domain("A Game We Do Not Know"))
        with self.assertRaises(ValueError):
            identity_from_mo2("A Game We Do Not Know")

    def test_skyrim_legendary_edition_maps_to_original_skyrim_domain(self):
        for source_name in ("Skyrim", "Skyrim LE", "Skyrim Legendary Edition", "skyrim"):
            with self.subTest(source_name=source_name):
                identity = identity_from_mo2(source_name)
                self.assertEqual(identity.domain, "skyrim")
                self.assertEqual(identity.vortex_id, "skyrim")

    def test_skyrim_vr_uses_shared_special_edition_nexus_domain(self):
        identity = identity_from_mo2("Skyrim VR")
        self.assertEqual(identity.domain, "skyrimspecialedition")
        self.assertEqual(identity.vortex_id, "skyrimvr")
        self.assertEqual(identity.display_name, "Skyrim VR")

    def test_skyrim_vr_vortex_fallback_uses_shared_special_edition_domain(self):
        identity = identity_from_vortex("skyrimvr")
        self.assertEqual(identity.domain, "skyrimspecialedition")
        self.assertEqual(identity.vortex_id, "skyrimvr")

    def test_fallout_4_vr_uses_fallout_4_nexus_domain(self):
        identity = identity_from_mo2("Fallout 4 VR")
        self.assertEqual(identity.domain, "fallout4")
        self.assertEqual(identity.vortex_id, "fallout4vr")

    def test_additional_common_mo2_and_vortex_games_are_recognized(self):
        samples = {
            "Morrowind": ("morrowind", "morrowind"),
            "Dragon Age: Origins": ("dragonage", "dragonage"),
            "Darkest Dungeon": ("darkestdungeon", "darkestdungeon"),
            "Dark Souls": ("darksouls", "darksouls"),
            "Kerbal Space Program": ("kerbalspaceprogram", "kerbalspaceprogram"),
            "Kingdom Come: Deliverance": ("kingdomcomedeliverance", "kingdomcomedeliverance"),
            "Mount & Blade II: Bannerlord": ("mountandblade2bannerlord", "mountandblade2bannerlord"),
            "No Man's Sky": ("nomanssky", "nomanssky"),
            "Stardew Valley": ("stardewvalley", "stardewvalley"),
            "The Witcher 3: Wild Hunt": ("witcher3", "witcher3"),
        }
        for name, expected in samples.items():
            with self.subTest(name=name):
                identity = identity_from_mo2(name)
                self.assertEqual((identity.domain, identity.vortex_id), expected)

    def test_teso_uses_nexus_domain_not_vortex_internal_id(self):
        identity = identity_from_mo2("The Elder Scrolls Online")
        self.assertEqual(identity.domain, "elderscrollsonline")
        self.assertEqual(identity.vortex_id, "teso")

    def test_vortex_id_helper_keeps_variant_identity(self):
        self.assertEqual(vortex_id_for_domain("skyrimvr"), "skyrimvr")
        self.assertEqual(vortex_id_for_domain("fallout4vr"), "fallout4vr")

    def test_direct_vortex_matching_normalizes_game_aliases(self):
        self.assertEqual(_canonical_game_id("Skyrim LE"), "skyrim")
        self.assertEqual(_canonical_game_id("Skyrim VR"), "skyrimvr")
        self.assertEqual(_canonical_game_id("Fallout 4 VR"), "fallout4vr")
        self.assertEqual(_canonical_game_id("Tale of Two Wastelands"), "falloutnv")

    def test_direct_vortex_domain_normalizes_vr_variants(self):
        self.assertEqual(_vortex_game_domain("skyrimvr", {}), "skyrimspecialedition")
        self.assertEqual(_vortex_game_domain("fallout4vr", {}), "fallout4")
        self.assertEqual(
            _vortex_game_domain("skyrimvr", {"domainName": "skyrimvr"}),
            "skyrimspecialedition",
        )

    def test_vortex_game_id_mapper_uses_known_alias(self):
        self.assertEqual(vortex_id_for_domain("skyrimspecialedition"), "skyrimse")
