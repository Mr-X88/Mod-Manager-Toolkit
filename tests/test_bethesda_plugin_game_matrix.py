# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.profile_data import (
    _build_mo2_plugin_payloads,
    _normalize_mo2_plugins_for_vortex,
    _vortex_plugins_txt_format,
    capture_mo2_profile_payload,
    capture_vortex_profile_payload,
    write_profile_payload_to_mo2,
    write_profile_payload_to_vortex,
)
from mo2_vortex_bridge.transfer import _vortex_requirement_plugin_inputs


LOGGER = logging.getLogger("test.bethesda-plugin-game-matrix")
LOGGER.addHandler(logging.NullHandler())


# Vortex game IDs/domains whose plugins.txt conventions have been explicitly
# checked in the Toolkit adapters. Keep the two formats separate: old games
# list only active plugins; modern games use explicit '*' activation markers.
LEGACY_ACTIVE_ONLY_GAMES = (
    "skyrim",
    "fallout3",
    "falloutnv",
    "newvegas",
    "oblivion",
    "enderal",
)
EXPLICIT_MARKER_GAMES = (
    "skyrimse",
    "skyrimspecialedition",
    "skyrimvr",
    "fallout4",
    "fallout4vr",
    "falloutvr",
    "starfield",
    "starfieldsteam",
    "starfieldepic",
    "enderalspecialedition",
    "enderal_se",
    "enderalse",
)


class BethesdaPluginGameFormatMatrixTests(unittest.TestCase):
    def test_vortex_source_format_is_explicit_for_each_supported_game_alias(self):
        for game_id in LEGACY_ACTIVE_ONLY_GAMES:
            with self.subTest(game_id=game_id):
                self.assertEqual(_vortex_plugins_txt_format(game_id), "original")
        for game_id in EXPLICIT_MARKER_GAMES:
            with self.subTest(game_id=game_id):
                self.assertEqual(_vortex_plugins_txt_format(game_id), "fallout4")

    def test_vortex_to_mo2_activation_and_order_roundtrip_for_each_standard_game(self):
        for game_id in LEGACY_ACTIVE_ONLY_GAMES:
            with self.subTest(game_id=game_id):
                plugins, order, diagnostics = _build_mo2_plugin_payloads(
                    b"Active.esm\n",
                    b"Master.esm\nActive.esm\nDisabled.esp\n",
                    game_id=game_id,
                )
                # MO2 activates every line of this list and takes a '*' as part of the file name.
                self.assertEqual(
                    [line for line in plugins.decode("utf-8").splitlines() if not line.startswith("#")],
                    ["Active.esm"],
                )
                self.assertEqual(
                    order.decode("utf-8").splitlines(),
                    ["Master.esm", "Active.esm", "Disabled.esp"],
                )
                self.assertEqual(diagnostics["sourcePluginFormat"], "original")
                self.assertEqual(diagnostics["sourceEnabledPlugins"], 1)

        for game_id in EXPLICIT_MARKER_GAMES:
            with self.subTest(game_id=game_id):
                plugins, order, diagnostics = _build_mo2_plugin_payloads(
                    b"*Active.esm\nDisabled.esp\n",
                    b"Master.esm\nActive.esm\nDisabled.esp\n",
                    game_id=game_id,
                )
                plugin_lines = plugins.decode("utf-8").splitlines()
                self.assertIn("*Active.esm", plugin_lines)
                self.assertIn("Disabled.esp", plugin_lines)
                self.assertNotIn("*Disabled.esp", plugin_lines)
                self.assertEqual(
                    order.decode("utf-8").splitlines(),
                    ["Master.esm", "Active.esm", "Disabled.esp"],
                )
                self.assertEqual(diagnostics["sourcePluginFormat"], "fallout4")
                self.assertEqual(diagnostics["sourceEnabledPlugins"], 1)

    def test_mo2_to_vortex_activation_conversion_matrix(self):
        # A list without any marker names only active plugins. Vortex marks them
        # for newer games; for older games a '*' would belong to the file name.
        # Starfield carries explicit per-line state.
        for game_id in (*LEGACY_ACTIVE_ONLY_GAMES, *EXPLICIT_MARKER_GAMES):
            with self.subTest(game_id=game_id):
                if game_id.startswith("starfield"):
                    source = b"*Active.esm\nDisabled.esp\n"
                    expected = b"*Active.esm\nDisabled.esp\n"
                    expected_enabled = 1
                else:
                    source = b"Active.esm\nPatch.esp\n"
                    expected = source if game_id in LEGACY_ACTIVE_ONLY_GAMES else b"*Active.esm\n*Patch.esp\n"
                    expected_enabled = 2
                result, diagnostics = _normalize_mo2_plugins_for_vortex(source, game_id)
                self.assertEqual(result, expected)
                self.assertEqual(diagnostics["enabledPlugins"], expected_enabled)
        # Earlier versions of MMT wrote markers for older games, too.
        result, diagnostics = _normalize_mo2_plugins_for_vortex(b"*Active.esm\nDisabled.esp\n", "skyrim")
        self.assertEqual(result, b"Active.esm\n")
        self.assertEqual((diagnostics["enabledPlugins"], diagnostics["disabledPlugins"]), (1, 1))

    def test_plugin_master_dependency_activation_uses_game_specific_vortex_format(self):
        # This used to parse all Vortex sources as Fallout-4-style and silently
        # treated unmarked active plugins from legacy games as disabled.
        for game_id in LEGACY_ACTIVE_ONLY_GAMES:
            with self.subTest(game_id=game_id):
                profile = {"gameDomain": game_id, "extensions": {"transferBridge": {
                    "profileData": {"pluginOrderFiles": ["profile-data/plugin-order/plugins.txt"]}
                }}}
                enabled, _masters = _vortex_requirement_plugin_inputs(
                    profile, {"profile-data/plugin-order/plugins.txt": b"ActiveMaster.esm\n"}, LOGGER,
                )
                self.assertEqual(enabled, {"activemaster.esm"})

        for game_id in EXPLICIT_MARKER_GAMES:
            with self.subTest(game_id=game_id):
                profile = {"gameDomain": game_id, "extensions": {"transferBridge": {
                    "profileData": {"pluginOrderFiles": ["profile-data/plugin-order/plugins.txt"]}
                }}}
                enabled, _masters = _vortex_requirement_plugin_inputs(
                    profile,
                    {"profile-data/plugin-order/plugins.txt": b"*ActiveMaster.esm\nDisabledMaster.esm\n"},
                    LOGGER,
                )
                self.assertEqual(enabled, {"activemaster.esm"})

    def test_morrowind_uses_its_separate_game_files_model_not_plugins_txt(self):
        self.assertEqual(_vortex_plugins_txt_format("morrowind"), "morrowind_game_files")
        profile = {"gameDomain": "morrowind", "extensions": {"transferBridge": {
            "profileData": {"pluginOrderFiles": ["profile-data/plugin-order/plugins.txt"]}
        }}}
        enabled, masters = _vortex_requirement_plugin_inputs(
            profile,
            {"profile-data/plugin-order/plugins.txt": b"Morrowind.esm\nOptional.esp\n"},
            LOGGER,
        )
        self.assertIsNone(enabled)
        self.assertEqual(masters, set())
        with self.assertRaisesRegex(ValueError, "Morrowind.ini \\[Game Files\\]"):
            _build_mo2_plugin_payloads(
                b"Morrowind.esm\n", b"Morrowind.esm\n", game_id="morrowind",
            )


    def test_morrowind_vortex_capture_does_not_read_generic_profile_plugin_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_data = Path(tmp)
            profile_dir = user_data / "morrowind" / "profiles" / "profile123"
            profile_dir.mkdir(parents=True)
            (profile_dir / "plugins.txt").write_bytes(b"*Morrowind.esm\n")
            (profile_dir / "loadorder.txt").write_bytes(b"Morrowind.esm\n")

            metadata, members = capture_vortex_profile_payload(
                user_data, "morrowind", "Morrowind", "profile123", {},
                {"plugin_order": True, "save_games": False, "game_settings": False}, LOGGER,
            )

            self.assertEqual(metadata["pluginOrderFiles"], [])
            self.assertIn("persistent.loadOrder[profileId]", metadata["pluginOrderUnsupportedReason"])
            self.assertFalse(any(name.startswith("profile-data/plugin-order/") for name in members))

    def test_morrowind_mo2_capture_does_not_read_generic_profile_plugin_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = Path(tmp)
            (profile_dir / "settings.ini").write_text(
                "[General]\nLocalSaves=false\nLocalSettings=false\n", encoding="utf-8"
            )
            (profile_dir / "plugins.txt").write_bytes(b"*Morrowind.esm\n")
            (profile_dir / "loadorder.txt").write_bytes(b"Morrowind.esm\n")

            metadata, members = capture_mo2_profile_payload(
                profile_dir, "morrowind",
                {"plugin_order": True, "profile_membership": False, "save_games": False, "game_settings": False},
                LOGGER,
            )

            self.assertEqual(metadata["pluginOrderFiles"], ["profile-data/plugin-order/morrowind-loadorder.json"])
            self.assertIn("activation remains unknown", metadata["pluginOrderUnsupportedReason"])
            sidecar = members["profile-data/plugin-order/morrowind-loadorder.json"]
            from mo2_vortex_bridge.plugin_order_adapters import decode_morrowind_order_payload
            decoded = decode_morrowind_order_payload(sidecar)
            self.assertEqual([item["name"] for item in decoded["entries"]], ["Morrowind.esm"])
            self.assertIsNone(decoded["entries"][0]["enabled"])

    def test_morrowind_vortex_target_does_not_write_profile_local_plugin_files(self):
        profile = {
            "manager": "mo2",
            "settings": {"pluginsTxt": "*Morrowind.esm\n", "pluginOrder": ["Morrowind.esm"]},
            "extensions": {"transferBridge": {"profileData": {
                "localSaves": False, "localSettings": False, "saveFiles": [], "gameSettingsFiles": [],
                "pluginOrderFiles": [
                    "profile-data/plugin-order/plugins.txt",
                    "profile-data/plugin-order/loadorder.txt",
                ],
            }}},
        }
        members = {
            "profile-data/plugin-order/plugins.txt": b"*Morrowind.esm\n",
            "profile-data/plugin-order/loadorder.txt": b"Morrowind.esm\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            user_data = Path(tmp)
            target = user_data / "morrowind" / "profiles" / "imported"
            target.mkdir(parents=True)
            stats = write_profile_payload_to_vortex(
                user_data, "morrowind", "Morrowind", "imported", target, profile, members,
                {"plugin_order": True, "save_games": False, "game_settings": False}, LOGGER,
            )
            self.assertFalse((target / "plugins.txt").exists())
            self.assertFalse((target / "loadorder.txt").exists())
            self.assertEqual(stats["pluginOrderFilesWritten"], 0)
            self.assertIn("no validated profile-scoped load-order payload", stats["pluginOrderUnsupportedReason"])
            self.assertFalse(stats["pluginOrderVerified"])

    def test_morrowind_mo2_target_does_not_write_generic_plugin_files_from_vortex(self):
        profile = {
            "manager": "vortex", "gameDomain": "morrowind",
            "extensions": {"transferBridge": {"profileData": {
                "localSaves": False, "localSettings": False, "saveFiles": [], "gameSettingsFiles": [],
                "pluginOrderFiles": [
                    "profile-data/plugin-order/plugins.txt",
                    "profile-data/plugin-order/loadorder.txt",
                ],
            }}},
        }
        members = {
            "profile-data/plugin-order/plugins.txt": b"Morrowind.esm\n",
            "profile-data/plugin-order/loadorder.txt": b"Morrowind.esm\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            stats = write_profile_payload_to_mo2(
                target, profile, members,
                {"plugin_order": True, "save_games": False, "game_settings": False},
                LOGGER, source_manager="vortex", game_id="morrowind",
            )
            self.assertFalse((target / "plugins.txt").exists())
            self.assertFalse((target / "loadorder.txt").exists())
            self.assertEqual(stats["pluginOrderFilesWritten"], 0)
            self.assertIn("no validated Morrowind INI/File-Time adapter payload", stats["pluginOrderUnsupportedReason"])

    def test_unknown_vortex_target_game_format_is_not_assumed_during_mo2_export(self):
        with self.assertRaisesRegex(ValueError, "No verified Vortex plugins.txt target format"):
            _normalize_mo2_plugins_for_vortex(b"*A.esm\n", "unknown-bethesda-game")
        with self.assertRaisesRegex(ValueError, "Morrowind.ini \\[Game Files\\]"):
            _normalize_mo2_plugins_for_vortex(b"*Morrowind.esm\n", "morrowind")

    def test_unknown_nonempty_game_id_is_not_guessed(self):
        self.assertEqual(_vortex_plugins_txt_format("unknown-bethesda-game"), "unknown")
        profile = {"gameDomain": "unknown-bethesda-game", "extensions": {"transferBridge": {
            "profileData": {"pluginOrderFiles": ["profile-data/plugin-order/plugins.txt"]}
        }}}
        enabled, _masters = _vortex_requirement_plugin_inputs(
            profile,
            {"profile-data/plugin-order/plugins.txt": b"*Active.esm\n"},
            LOGGER,
        )
        self.assertIsNone(enabled)


if __name__ == "__main__":
    unittest.main()
