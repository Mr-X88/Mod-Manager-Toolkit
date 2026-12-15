# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import unittest

from mo2_vortex_bridge.transfer import _vortex_requirement_plugin_inputs


LOGGER = logging.getLogger("test.vortex-plugin-activation")
LOGGER.addHandler(logging.NullHandler())


class VortexRequirementPluginActivationTests(unittest.TestCase):
    def test_reads_enabled_plugins_and_engine_managed_game_masters_from_selected_profile(self):
        profile = {
            "extensions": {
                "transferBridge": {
                    "profileData": {
                        "pluginOrderFiles": ["profile-data/plugin-order/plugins.txt"],
                        "implicitPluginNames": [
                            "Skyrim.esm",
                            "ccbgssse001-fish.esm",
                        ],
                    }
                }
            }
        }
        members = {
            "profile-data/plugin-order/plugins.txt": (
                b"# Vortex selected profile\n"
                b"*ActivePatch.esp\n"
                b"InactiveOptionalPatch.esp\n"
            )
        }

        enabled, game_masters = _vortex_requirement_plugin_inputs(profile, members, LOGGER)

        self.assertEqual(enabled, {"activepatch.esp"})
        self.assertEqual(
            game_masters,
            {"skyrim.esm", "ccbgssse001-fish.esm"},
        )

    def test_uses_legacy_profile_settings_plugins_txt_fallback(self):
        profile = {
            "settings": {"pluginsTxt": "*Enabled.esp\nDisabled.esp\n"},
            "extensions": {"transferBridge": {"profileData": {}}},
        }

        enabled, game_masters = _vortex_requirement_plugin_inputs(profile, {}, LOGGER)

        self.assertEqual(enabled, {"enabled.esp"})
        self.assertEqual(game_masters, set())

    def test_missing_explicit_activation_list_returns_unknown_not_empty_guess(self):
        profile = {"extensions": {"transferBridge": {"profileData": {
            "pluginOrderFiles": [],
            "implicitPluginNames": ["Skyrim.esm"],
        }}}}

        enabled, game_masters = _vortex_requirement_plugin_inputs(profile, {}, LOGGER)

        self.assertIsNone(enabled)
        self.assertEqual(game_masters, {"skyrim.esm"})


if __name__ == "__main__":
    unittest.main()
