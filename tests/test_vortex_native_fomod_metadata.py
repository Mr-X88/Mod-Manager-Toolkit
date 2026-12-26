from mo2_vortex_bridge.vortex_direct import _metadata_selection_for_native_fomod


def test_native_installer_fomod_choices_are_not_overwritten_for_completed_job():
    selection = {"fomod": True, "mod_rules": True, "categories": True}
    result = _metadata_selection_for_native_fomod(selection, "source:alpha", {"source:alpha"})

    assert result == {"fomod": False, "mod_rules": True, "categories": True}
    assert selection["fomod"] is True
    assert result is not selection


def test_non_native_installs_keep_regular_fomod_metadata_selection():
    selection = {"fomod": True, "mod_rules": False}
    result = _metadata_selection_for_native_fomod(selection, "source:beta", {"source:alpha"})

    assert result is selection
    assert result["fomod"] is True


def test_target_fomod_matching_reconstructs_missing_installer_choices_from_linked_archive(tmp_path):
    import logging
    import zipfile
    from mo2_vortex_bridge.vortex_direct import _vortex_target_fomod_for_matching

    user_data = tmp_path / "vortex-user-data"
    download_root = user_data / "downloads"
    staging_root = user_data / "skyrimse" / "mods"
    (download_root / "skyrimse").mkdir(parents=True)
    mod_folder = staging_root / "Example Mod"
    (mod_folder / "textures").mkdir(parents=True)
    archive_path = download_root / "skyrimse" / "example.zip"
    xml = '''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Textures" type="SelectExactlyOne"><plugins>
<plugin name="2K"><files><file source="choices/2k.dds" destination="textures/armor.dds" /></files></plugin>
<plugin name="4K"><files><file source="choices/4k.dds" destination="textures/armor.dds" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", xml)
        archive.writestr("choices/2k.dds", b"2k-content")
        archive.writestr("choices/4k.dds", b"4k-content-is-longer")
    (mod_folder / "textures" / "armor.dds").write_bytes(b"2k-content")

    state = {
        "settings": {
            "downloads": {"path": str(download_root)},
            "mods": {"installPath": {"skyrimse": "{USERDATA}/{GAME}/mods"}},
        },
    }
    mod = {
        "id": "example-vortex-key",
        "archiveId": "download-1",
        "attributes": {"installationPath": "Example Mod"},
    }
    downloads = {"download-1": {"localPath": "skyrimse/example.zip"}}

    result = _vortex_target_fomod_for_matching(
        state, user_data, "skyrimse", "example-vortex-key", mod, downloads,
        logging.getLogger("test"),
    )

    assert result is not None
    assert result["selectionState"] == "known"
    assert result["selectionSource"] == "reconstructed_from_installed_files"
    assert result["selections"][0]["selectedPlugins"] == ["2K"]


def test_saved_vortex_choices_are_enriched_with_module_config_identity_when_required(tmp_path):
    import hashlib
    import logging
    import zipfile
    from mo2_vortex_bridge.vortex_direct import _vortex_target_fomod_for_matching

    user_data = tmp_path / "vortex-user-data"
    download_root = user_data / "downloads"
    (download_root / "skyrimse").mkdir(parents=True)
    archive_path = download_root / "skyrimse" / "saved-choices.zip"
    xml = b"<config><installSteps /></config>"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", xml)

    state = {"settings": {"downloads": {"path": str(download_root)}}}
    mod = {
        "id": "saved-vortex-key", "archiveId": "download-saved",
        "attributes": {
            "installationPath": "Saved Choices",
            "installerChoices": {"type": "fomod", "options": [{
                "name": "Main", "groups": [{
                    "name": "Textures", "type": "SelectExactlyOne",
                    "choices": [{"name": "2K", "selected": True}, {"name": "4K", "selected": False}],
                }],
            }]},
        },
    }
    downloads = {"download-saved": {"localPath": "skyrimse/saved-choices.zip"}}

    without_identity = _vortex_target_fomod_for_matching(
        state, user_data, "skyrimse", "saved-vortex-key", mod, downloads, logging.getLogger("test"),
    )
    assert without_identity is not None
    assert "moduleConfigSha256" not in without_identity

    with_identity = _vortex_target_fomod_for_matching(
        state, user_data, "skyrimse", "saved-vortex-key", mod, downloads, logging.getLogger("test"),
        require_module_config_identity=True,
    )
    assert with_identity is not None
    assert with_identity["moduleConfigIdentityState"] == "verified"
    assert with_identity["moduleConfigSha256"] == hashlib.sha256(xml).hexdigest()


def test_mo2_to_vortex_native_choices_are_written_only_after_target_archive_identity_check(tmp_path):
    import hashlib
    import logging
    import zipfile
    from mo2_vortex_bridge.vortex_direct import _apply_vortex_native_fomod_choices_for_verified_archive

    archive = tmp_path / "target-fomod.zip"
    xml = b'''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Textures" type="SelectExactlyOne"><plugins>
<plugin name="2K"/><plugin name="4K"/>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("fomod/ModuleConfig.xml", xml)
    source = {
        "name": "Example Mod",
        "fomod": {
            "selectionState": "known",
            "moduleConfigSha256": hashlib.sha256(xml).hexdigest(),
            "selections": [{
                "stepName": "Main", "groupName": "Textures", "selectedPlugins": ["2K"],
            }],
        },
    }
    target = {"attributes": {"installerChoices": {"type": "fomod", "options": [{"name": "old"}]}}}
    result = _apply_vortex_native_fomod_choices_for_verified_archive(
        source, target, {"targetPath": str(archive)}, logging.getLogger("test"),
    )

    assert result["status"] == "written"
    assert result["sourceModuleConfigIdentityCompared"] is True
    assert target["attributes"]["installerChoices"] == {
        "type": "fomod",
        "options": [{"name": "Main", "groups": [{
            "name": "Textures", "choices": [{"name": "2K", "idx": 0}],
        }]}],
    }


def test_vortex_native_choices_preserve_existing_data_when_target_module_config_differs(tmp_path):
    import hashlib
    import logging
    import zipfile
    from mo2_vortex_bridge.vortex_direct import _apply_vortex_native_fomod_choices_for_verified_archive

    archive = tmp_path / "different-target.zip"
    xml = b'''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Textures" type="SelectExactlyOne"><plugins>
<plugin name="2K"/><plugin name="4K"/>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("fomod/ModuleConfig.xml", xml)
    source = {
        "name": "Example Mod",
        "fomod": {
            "selectionState": "known",
            "moduleConfigSha256": hashlib.sha256(b"different source config").hexdigest(),
            "selections": [{
                "stepName": "Main", "groupName": "Textures", "selectedPlugins": ["2K"],
            }],
        },
    }
    existing = {"type": "fomod", "options": [{"name": "preserve-me"}]}
    target = {"attributes": {"installerChoices": existing}}
    result = _apply_vortex_native_fomod_choices_for_verified_archive(
        source, target, {"targetPath": str(archive)}, logging.getLogger("test"),
    )

    assert result["status"] == "skipped"
    assert result["reason"] == "source_and_destination_module_config_identity_mismatch"
    assert target["attributes"]["installerChoices"] == existing


def test_vortex_native_choices_do_not_copy_source_numeric_indexes_without_verified_target_archive():
    import logging
    from mo2_vortex_bridge.vortex_direct import _apply_vortex_native_fomod_choices_for_verified_archive

    source = {
        "fomod": {
            "selectionState": "known",
            "rawVortexChoices": {"type": "fomod", "options": [{"name": "source-step", "groups": []}]},
        },
    }
    existing = {"type": "fomod", "options": [{"name": "keep-target"}]}
    target = {"attributes": {"installerChoices": existing}}
    result = _apply_vortex_native_fomod_choices_for_verified_archive(
        source, target, {"status": "queued_placeholder_created", "targetPath": None},
        logging.getLogger("test"),
    )

    assert result["status"] == "skipped"
    assert result["reason"] == "verified_destination_archive_path_unavailable"
    assert target["attributes"]["installerChoices"] == existing


def test_vortex_metadata_merge_never_copies_source_installer_choice_indices_verbatim():
    from mo2_vortex_bridge.vortex_direct import _merge_selected_vortex_metadata

    existing_choices = {"type": "fomod", "options": [{"name": "target-step", "groups": []}]}
    source_choices = {"type": "fomod", "options": [{"name": "source-step", "groups": []}]}
    existing = {"id": "target", "attributes": {"name": "target", "installerChoices": existing_choices}}
    source = {
        "id": "source", "name": "Example Mod", "metadata": {"installerChoices": source_choices},
        "archive": {"fileName": "example.zip"},
    }

    merged = _merge_selected_vortex_metadata(
        existing, source, "skyrimse", 1, "target", {"fomod": True},
    )

    assert merged["attributes"]["installerChoices"] == existing_choices
