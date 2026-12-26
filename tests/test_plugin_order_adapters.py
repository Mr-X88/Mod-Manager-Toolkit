# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import configparser
import logging
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.plugin_order_adapters import (
    CLASSIC_FILETIME_BACKEND,
    MORROWIND_BACKEND,
    apply_mo2_morrowind_filetime_order,
    decode_morrowind_order_payload,
    encode_morrowind_order_payload,
    filetime_timestamp_for_rank,
    normalize_morrowind_entries,
    parse_morrowind_ini_game_files,
    plugin_backend_for_game,
    replace_morrowind_ini_game_files,
)
from mo2_vortex_bridge.profile_data import (
    MORROWIND_ORDER_MEMBER,
    capture_mo2_profile_payload,
    capture_vortex_profile_payload,
    write_profile_payload_to_mo2,
    write_profile_payload_to_vortex,
)
from mo2_vortex_bridge.vortex_direct import (
    _apply_vortex_profile_loadorder_restore,
    _verify_vortex_profile_loadorder,
)


LOGGER = logging.getLogger("test.plugin-order-adapters")
LOGGER.addHandler(logging.NullHandler())


class PluginOrderAdapterPrimitiveTests(unittest.TestCase):
    def test_game_backend_registry_keeps_legacy_and_marker_formats_separate(self):
        self.assertEqual(plugin_backend_for_game("morrowind"), MORROWIND_BACKEND)
        for game in ("oblivion", "fallout3", "falloutnv", "newvegas", "skyrim"):
            with self.subTest(game=game):
                self.assertEqual(plugin_backend_for_game(game), CLASSIC_FILETIME_BACKEND)
        self.assertEqual(plugin_backend_for_game("skyrimse"), "bethesda_explicit_marker")
        self.assertEqual(plugin_backend_for_game("unregistered-game"), "unknown")

    def test_full_order_and_activation_are_normalized_independently(self):
        entries = normalize_morrowind_entries([
            {"id": "First.esm", "name": "First.esm", "enabled": True, "modId": "mod-a"},
            {"id": "Disabled.esp", "name": "Disabled.esp", "enabled": False},
            {"id": "Unknown.esp", "name": "Unknown.esp"},
        ])
        self.assertEqual([entry["name"] for entry in entries], ["First.esm", "Disabled.esp", "Unknown.esp"])
        self.assertEqual([entry["enabled"] for entry in entries], [True, False, None])
        with self.assertRaisesRegex(ValueError, "activation is unknown"):
            normalize_morrowind_entries(entries, require_activation=True)
        with self.assertRaisesRegex(ValueError, "duplicate filename"):
            normalize_morrowind_entries(["One.esp", "one.ESP"])
        with self.assertRaisesRegex(ValueError, "invalid .esm/.esp filename"):
            normalize_morrowind_entries(["..\\outside\\One.esp"])

    def test_morrowind_ini_rewrite_only_replaces_game_files_and_keeps_other_sections(self):
        original = (
            b"[General]\r\nLanguage=English\r\n\r\n"
            b"[Game Files]\r\nGameFile0=Old.esm\r\nOtherValue=keep-me\r\n\r\n"
            b"[Archives]\r\nbsa=base.bsa\r\n"
        )
        entries = normalize_morrowind_entries([
            {"name": "Master.esm", "enabled": True},
            {"name": "Patch.esp", "enabled": False},
        ], require_activation=True)
        changed = replace_morrowind_ini_game_files(original, entries)
        self.assertEqual(parse_morrowind_ini_game_files(changed), ["Master.esm"])
        decoded = changed.decode("utf-8")
        self.assertIn("Language=English", decoded)
        self.assertIn("OtherValue=keep-me", decoded)
        self.assertIn("bsa=base.bsa", decoded)
        self.assertNotIn("Old.esm", decoded)
        self.assertEqual(filetime_timestamp_for_rank(0), 946684800.0)
        self.assertEqual(filetime_timestamp_for_rank(2), 946857600.0)

    def test_morrowind_payload_roundtrip_validates_manager_state_and_optional_ini(self):
        entries = normalize_morrowind_entries([
            {"name": "Master.esm", "enabled": True, "modId": "mod-1"},
            {"name": "Inactive.esp", "enabled": False},
        ])
        encoded = encode_morrowind_order_payload(
            entries, source="test-fixture", game_ini_payload=b"[Game Files]\nGameFile0=Master.esm\n",
        )
        decoded = decode_morrowind_order_payload(encoded, require_activation=True)
        self.assertEqual(decoded["entries"], entries)
        self.assertEqual(decoded["gameIniPayload"], b"[Game Files]\nGameFile0=Master.esm\n")
        with self.assertRaisesRegex(ValueError, "unsupported schema or backend"):
            decode_morrowind_order_payload(b'{"schemaVersion":2,"backend":"other","entries":[]}')


class MorrowindMO2AdapterTests(unittest.TestCase):
    def test_mo2_capture_uses_profile_loadorder_and_separate_local_ini_activation(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            (profile / "settings.ini").write_text(
                "[General]\nLocalSaves=false\nLocalSettings=true\n", encoding="utf-8",
            )
            (profile / "loadorder.txt").write_text(
                "Master.esm\nActivePatch.esp\nDisabledPatch.esp\n", encoding="utf-8",
            )
            (profile / "Morrowind.ini").write_text(
                "[General]\nLanguage=English\n[Game Files]\nGameFile0=Master.esm\nGameFile1=ActivePatch.esp\n",
                encoding="utf-8",
            )
            metadata, members = capture_mo2_profile_payload(
                profile, "morrowind",
                {"plugin_order": True, "profile_membership": False, "save_games": False, "game_settings": True},
                LOGGER,
            )
            self.assertEqual(metadata["pluginOrderBackend"], MORROWIND_BACKEND)
            self.assertEqual(metadata["pluginOrderFiles"], [MORROWIND_ORDER_MEMBER])
            payload = decode_morrowind_order_payload(members[MORROWIND_ORDER_MEMBER])
            self.assertEqual([row["name"] for row in payload["entries"]], [
                "Master.esm", "ActivePatch.esp", "DisabledPatch.esp",
            ])
            self.assertEqual([row["enabled"] for row in payload["entries"]], [True, True, False])
            self.assertIn(b"Language=English", payload["gameIniPayload"])
            self.assertEqual(metadata["gameSettingsFiles"], [])

    def test_mo2_capture_does_not_export_unselected_non_plugin_ini_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            (profile / "settings.ini").write_text(
                "[General]\nLocalSaves=false\nLocalSettings=true\n", encoding="utf-8",
            )
            (profile / "loadorder.txt").write_text("Master.esm\n", encoding="utf-8")
            (profile / "Morrowind.ini").write_text(
                "[General]\nLanguage=German\n[Game Files]\nGameFile0=Master.esm\n", encoding="utf-8",
            )
            _meta, members = capture_mo2_profile_payload(
                profile, "morrowind",
                {"plugin_order": True, "profile_membership": False, "save_games": False, "game_settings": False},
                LOGGER,
            )
            payload = decode_morrowind_order_payload(members[MORROWIND_ORDER_MEMBER])
            self.assertIsNone(payload["gameIniPayload"])
            self.assertEqual(payload["entries"][0]["enabled"], True)

    def test_mo2_target_restores_full_order_activation_and_local_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "profiles" / "Imported"
            target.mkdir(parents=True)
            entries = normalize_morrowind_entries([
                {"name": "Master.esm", "enabled": True},
                {"name": "Optional.esp", "enabled": False},
            ])
            ini = b"[General]\nLanguage=English\n[Game Files]\nGameFile0=Master.esm\n"
            sidecar = encode_morrowind_order_payload(entries, source="fixture", game_ini_payload=ini)
            profile = {"gameDomain": "morrowind", "extensions": {"transferBridge": {"profileData": {
                "localSaves": False, "localSettings": False, "saveFiles": [], "gameSettingsFiles": [],
                "pluginOrderFiles": [MORROWIND_ORDER_MEMBER],
            }}}}
            stats = write_profile_payload_to_mo2(
                target, profile, {MORROWIND_ORDER_MEMBER: sidecar},
                {"plugin_order": True, "save_games": False, "game_settings": False}, LOGGER,
                source_manager="vortex", game_id="morrowind",
            )
            self.assertEqual((target / "loadorder.txt").read_text(encoding="utf-8").splitlines(),
                             ["Master.esm", "Optional.esp"])
            self.assertEqual(parse_morrowind_ini_game_files((target / "Morrowind.ini").read_bytes()),
                             ["Master.esm"])
            settings = configparser.ConfigParser()
            settings.read(target / "settings.ini", encoding="utf-8")
            self.assertTrue(settings.getboolean("General", "LocalSettings"))
            self.assertTrue(stats["pluginOrderVerified"])
            self.assertTrue(stats["pluginActivationVerified"])
            self.assertFalse(stats["pluginFileTimeOrderVerified"])

    def test_mo2_target_does_not_create_partial_ini_when_settings_are_excluded_and_no_target_base_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "profiles" / "Imported"
            target.mkdir(parents=True)
            entries = normalize_morrowind_entries([
                {"name": "Master.esm", "enabled": True},
                {"name": "Patch.esp", "enabled": False},
            ])
            sidecar = encode_morrowind_order_payload(entries, source="activation-known-no-ini")
            profile = {"gameDomain": "morrowind", "extensions": {"transferBridge": {"profileData": {
                "localSaves": False, "localSettings": False, "saveFiles": [], "gameSettingsFiles": [],
                "pluginOrderFiles": [MORROWIND_ORDER_MEMBER],
            }}}}
            stats = write_profile_payload_to_mo2(
                target, profile, {MORROWIND_ORDER_MEMBER: sidecar},
                {"plugin_order": True, "save_games": False, "game_settings": False}, LOGGER,
                source_manager="vortex", game_id="morrowind",
            )
            self.assertTrue(stats["pluginOrderVerified"])
            self.assertFalse(stats["pluginActivationImported"])
            self.assertFalse(stats["pluginActivationVerified"])
            self.assertFalse((target / "Morrowind.ini").exists())
            self.assertIn("no complete source INI payload", stats["pluginActivationUnsupportedReason"])
            settings = configparser.ConfigParser()
            settings.read(target / "settings.ini", encoding="utf-8")
            self.assertFalse(settings.getboolean("General", "LocalSettings"))

    def test_mo2_target_uses_existing_game_ini_as_base_when_source_game_settings_are_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "profiles" / "Imported"
            game = root / "Morrowind"
            target.mkdir(parents=True)
            game.mkdir()
            (game / "Morrowind.ini").write_bytes(
                b"[General]\r\nLanguage=German\r\n[Game Files]\r\nGameFile0=Old.esp\r\n[Display]\r\nResolution=1920x1080\r\n"
            )
            entries = normalize_morrowind_entries([
                {"name": "Master.esm", "enabled": True},
                {"name": "Patch.esp", "enabled": False},
            ])
            sidecar = encode_morrowind_order_payload(entries, source="activation-known-no-source-ini")
            profile = {"gameDomain": "morrowind", "extensions": {"transferBridge": {"profileData": {
                "localSaves": False, "localSettings": False, "saveFiles": [], "gameSettingsFiles": [],
                "pluginOrderFiles": [MORROWIND_ORDER_MEMBER],
            }}}}
            stats = write_profile_payload_to_mo2(
                target, profile, {MORROWIND_ORDER_MEMBER: sidecar},
                {"plugin_order": True, "save_games": False, "game_settings": False}, LOGGER,
                source_manager="vortex", game_id="morrowind", mo2_game_data_root=game,
            )
            payload = (target / "Morrowind.ini").read_bytes()
            self.assertEqual(parse_morrowind_ini_game_files(payload), ["Master.esm"])
            self.assertIn(b"Language=German", payload)
            self.assertIn(b"Resolution=1920x1080", payload)
            self.assertEqual(stats["morrowindIniBaseSource"], "target_game_root_ini")
            self.assertTrue(stats["pluginActivationVerified"])
            self.assertTrue(configparser.ConfigParser().read(target / "settings.ini", encoding="utf-8"))

    def test_mo2_timestamps_are_written_even_when_activation_is_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mods = root / "mods"
            profile = root / "profiles" / "Imported"
            (mods / "CoreMod").mkdir(parents=True)
            (mods / "CoreMod" / "Morrowind.esm").write_bytes(b"master")
            profile.mkdir(parents=True)
            (profile / "modlist.txt").write_text("+CoreMod\n", encoding="utf-8")
            entries = normalize_morrowind_entries([{"name": "Morrowind.esm", "enabled": None}])
            sidecar = encode_morrowind_order_payload(entries, source="activation-unknown")
            payload = {MORROWIND_ORDER_MEMBER: sidecar}
            profile_data = {"gameDomain": "morrowind", "extensions": {"transferBridge": {"profileData": {
                "localSaves": False, "localSettings": False, "saveFiles": [], "gameSettingsFiles": [],
                "pluginOrderFiles": [MORROWIND_ORDER_MEMBER],
            }}}}
            stats = write_profile_payload_to_mo2(
                profile, profile_data, payload,
                {"plugin_order": True, "save_games": False, "game_settings": False}, LOGGER,
                source_manager="vortex", game_id="morrowind", mo2_mods_root=mods,
            )
            self.assertTrue(stats["pluginOrderVerified"])
            self.assertFalse(stats["pluginActivationVerified"])
            self.assertTrue(stats["pluginFileTimeOrderVerified"])
            self.assertFalse((profile / "Morrowind.ini").exists())
            self.assertAlmostEqual((mods / "CoreMod" / "Morrowind.esm").stat().st_mtime,
                                   filetime_timestamp_for_rank(0), delta=1.0)

    def test_mo2_filetime_writer_stamps_native_game_data_files_when_root_is_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mods = root / "mods"
            profile = root / "profiles" / "Imported"
            game = root / "Morrowind"
            (mods / "PatchMod" / "Data Files").mkdir(parents=True)
            (game / "Data Files").mkdir(parents=True)
            (mods / "PatchMod" / "Data Files" / "Patch.esp").write_bytes(b"patch")
            native_master = game / "Data Files" / "Morrowind.esm"
            native_master.write_bytes(b"native master")
            profile.mkdir(parents=True)
            (profile / "modlist.txt").write_text("+PatchMod\n", encoding="utf-8")
            entries = normalize_morrowind_entries([
                {"name": "Morrowind.esm", "enabled": True},
                {"name": "Patch.esp", "enabled": True},
            ])
            sidecar = encode_morrowind_order_payload(entries, source="game-data-fixture")
            profile_data = {"gameDomain": "morrowind", "extensions": {"transferBridge": {"profileData": {
                "localSaves": False, "localSettings": False, "saveFiles": [], "gameSettingsFiles": [],
                "pluginOrderFiles": [MORROWIND_ORDER_MEMBER],
            }}}}
            stats = write_profile_payload_to_mo2(
                profile, profile_data, {MORROWIND_ORDER_MEMBER: sidecar},
                {"plugin_order": True, "save_games": False, "game_settings": False}, LOGGER,
                source_manager="vortex", game_id="morrowind", mo2_mods_root=mods,
                mo2_game_data_root=game,
            )
            self.assertTrue(stats["pluginFileTimeOrderVerified"])
            self.assertAlmostEqual(native_master.stat().st_mtime, filetime_timestamp_for_rank(0), delta=1.0)
            self.assertAlmostEqual(
                (mods / "PatchMod" / "Data Files" / "Patch.esp").stat().st_mtime,
                filetime_timestamp_for_rank(1), delta=1.0,
            )
            self.assertEqual(
                stats["pluginFileTimeDiagnostics"]["originSourceCounts"],
                {"mo2_mod": 1, "overwrite": 0, "game_data": 1},
            )

    def test_mo2_filetime_writer_resolves_the_highest_priority_origin_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mods = root / "mods"
            profile = root / "profiles" / "Test"
            (mods / "LowPriority").mkdir(parents=True)
            (mods / "HighPriority").mkdir(parents=True)
            (mods / "LowPriority" / "Shared.esp").write_bytes(b"low")
            high_file = mods / "HighPriority" / "Shared.esp"
            high_file.write_bytes(b"high")
            (mods / "HighPriority" / "Unique.esm").write_bytes(b"unique")
            profile.mkdir(parents=True)
            # modlist.txt is stored in reverse visible pane order; HighPriority is the higher-priority winner.
            (profile / "modlist.txt").write_text(
                "-Disabled\n+HighPriority\n+LowPriority\n", encoding="utf-8",
            )
            result = apply_mo2_morrowind_filetime_order(
                mods, profile, ["Shared.esp", "Unique.esm"],
            )
            self.assertEqual(result["timestampsWritten"], ["Shared.esp", "Unique.esm"])
            self.assertTrue(result["fileTimeOrderVerified"])
            expected_first = filetime_timestamp_for_rank(0)
            expected_second = filetime_timestamp_for_rank(1)
            self.assertAlmostEqual(high_file.stat().st_mtime, expected_first, delta=1.0)
            self.assertAlmostEqual((mods / "HighPriority" / "Unique.esm").stat().st_mtime,
                                   expected_second, delta=1.0)
            # The lower-priority same-name provider is not modified.
            self.assertNotAlmostEqual((mods / "LowPriority" / "Shared.esp").stat().st_mtime,
                                      expected_first, delta=1.0)


class MorrowindVortexAdapterTests(unittest.TestCase):
    def test_vortex_capture_reads_only_selected_profile_persistent_loadorder(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_data = Path(tmp)
            profile_dir = user_data / "morrowind" / "profiles" / "profile-1"
            profile_dir.mkdir(parents=True)
            (profile_dir / "plugins.txt").write_text("WrongFallback.esm\n", encoding="utf-8")
            state = {"persistent": {"loadOrder": {
                "profile-1": [
                    {"id": "Master.esm", "name": "Master.esm", "enabled": True, "modId": "vmod-1"},
                    {"id": "Patch.esp", "name": "Patch.esp", "enabled": False, "modId": "vmod-2"},
                ],
                "other-profile": [{"id": "Wrong.esm", "name": "Wrong.esm", "enabled": True}],
            }}}
            meta, members = capture_vortex_profile_payload(
                user_data, "morrowind", "Morrowind", "profile-1", {},
                {"plugin_order": True, "save_games": False, "game_settings": False}, LOGGER,
                state=state,
            )
            payload = decode_morrowind_order_payload(members[MORROWIND_ORDER_MEMBER], require_activation=True)
            self.assertEqual([row["name"] for row in payload["entries"]], ["Master.esm", "Patch.esp"])
            self.assertEqual([row["enabled"] for row in payload["entries"]], [True, False])
            self.assertEqual(payload["entries"][0]["modId"], "vmod-1")
            self.assertNotIn("plugins.txt", [Path(item).name for item in meta["pluginOrderFiles"]])

    def test_vortex_capture_does_not_synthesize_a_partial_ini_when_game_root_ini_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_data = Path(tmp)
            profile_dir = user_data / "morrowind" / "profiles" / "profile-1"
            profile_dir.mkdir(parents=True)
            state = {"persistent": {"loadOrder": {"profile-1": [
                {"id": "Master.esm", "name": "Master.esm", "enabled": True},
                {"id": "Patch.esp", "name": "Patch.esp", "enabled": False},
            ]}}}
            meta, members = capture_vortex_profile_payload(
                user_data, "morrowind", "Morrowind", "profile-1", {},
                {"plugin_order": True, "save_games": False, "game_settings": True}, LOGGER,
                state=state,
            )
            payload = decode_morrowind_order_payload(members[MORROWIND_ORDER_MEMBER], require_activation=True)
            self.assertIsNone(payload["gameIniPayload"])
            self.assertEqual([item["enabled"] for item in payload["entries"]], [True, False])
            self.assertIn("Morrowind.ini could not be read", meta["gameSettingsUnsupportedReason"])
            self.assertNotIn("pluginOrderUnsupportedReason", meta)
            self.assertEqual(meta["gameSettingsFiles"], [])

    def test_vortex_target_prepares_exact_persistent_loadorder_without_profile_text_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_data = Path(tmp)
            profile_dir = user_data / "morrowind" / "profiles" / "profile-target"
            profile_dir.mkdir(parents=True)
            entries = normalize_morrowind_entries([
                {"name": "Master.esm", "enabled": True, "modId": "vmod-1"},
                {"name": "Optional.esp", "enabled": False, "modId": "vmod-2"},
            ])
            sidecar = encode_morrowind_order_payload(entries, source="MO2")
            profile = {"gameDomain": "morrowind", "extensions": {"transferBridge": {"profileData": {
                "localSaves": False, "localSettings": False, "saveFiles": [], "gameSettingsFiles": [],
                "pluginOrderFiles": [MORROWIND_ORDER_MEMBER],
            }}}}
            stats = write_profile_payload_to_vortex(
                user_data, "morrowind", "Morrowind", "profile-target", profile_dir,
                profile, {MORROWIND_ORDER_MEMBER: sidecar},
                {"plugin_order": True, "save_games": False, "game_settings": False}, LOGGER,
            )
            self.assertFalse((profile_dir / "plugins.txt").exists())
            self.assertFalse((profile_dir / "loadorder.txt").exists())
            self.assertEqual(stats["vortexPersistentLoadOrder"], [
                {"id": "Master.esm", "name": "Master.esm", "enabled": True},
                {"id": "Optional.esp", "name": "Optional.esp", "enabled": False},
            ])
            self.assertTrue(stats["morrowindVortexLoadOrderPrepared"])
            self.assertFalse(stats["pluginOrderVerified"])

    def test_vortex_readback_accepts_only_contiguous_numeric_cli_array_rows(self):
        expected = normalize_morrowind_entries([
            {"name": "Master.esm", "enabled": True},
            {"name": "Patch.esp", "enabled": False},
        ], require_activation=True)
        flattened = {"persistent": {"loadOrder": {"profile": {
            "0": {"id": "Master.esm", "name": "Master.esm", "enabled": True},
            "1": {"id": "Patch.esp", "name": "Patch.esp", "enabled": False},
        }}}}
        ok, mismatches = _verify_vortex_profile_loadorder(flattened, "profile", expected)
        self.assertTrue(ok, mismatches)
        with_gap = {"persistent": {"loadOrder": {"profile": {
            "0": {"id": "Master.esm", "name": "Master.esm", "enabled": True},
            "2": {"id": "Patch.esp", "name": "Patch.esp", "enabled": False},
        }}}}
        ok, _mismatches = _verify_vortex_profile_loadorder(with_gap, "profile", expected)
        self.assertFalse(ok)

    def test_vortex_direct_patch_and_readback_use_only_target_profile_id(self):
        entries = normalize_morrowind_entries([
            {"name": "Master.esm", "enabled": True},
            {"name": "Patch.esp", "enabled": False},
        ])
        patch = {"persistent": {"profiles": {"target-profile": {"name": "Target"}}}}
        prepared = {"vortexPersistentLoadOrder": entries}
        expected = _apply_vortex_profile_loadorder_restore(patch, "target-profile", prepared, LOGGER)
        self.assertEqual(patch["persistent"]["loadOrder"]["target-profile"], expected)
        self.assertNotIn("activeProfileId", patch["persistent"])
        ok, mismatches = _verify_vortex_profile_loadorder(patch, "target-profile", expected)
        self.assertTrue(ok, mismatches)
        other = {"persistent": {"loadOrder": {"other-profile": expected}}}
        ok, mismatches = _verify_vortex_profile_loadorder(other, "target-profile", expected)
        self.assertFalse(ok)
        self.assertIn("persistent.loadOrder[profileId] missing or unreadable", mismatches)


if __name__ == "__main__":
    unittest.main()
