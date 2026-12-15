# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import json
import logging
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.vortex_direct import (
    inspect_vortex_deployment_manifest, inspect_vortex_deployment_manifest_structure,
)


class VortexDeploymentManifestTests(unittest.TestCase):
    def test_reads_manifest_and_reports_missing_staging_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / 'Game'
            data = game / 'Data'
            data.mkdir(parents=True)
            staging = root / 'Mods'
            staging.mkdir()
            (staging / 'PresentMod' / 'meshes').mkdir(parents=True)
            (staging / 'PresentMod' / 'meshes' / 'a.nif').write_bytes(b'expected')
            manifest = {
                'files': [
                    {'relPath': 'meshes/a.nif', 'source': 'PresentMod'},
                    {'relPath': 'textures/b.dds', 'source': 'MissingMod'},
                    {'relPath': 'meshes/not-present.nif', 'source': 'PresentMod'},
                ]
            }
            path = data / 'vortex.deployment.json'
            path.write_text(json.dumps(manifest), encoding='utf-8')
            before = path.read_bytes()
            result = inspect_vortex_deployment_manifest(game, staging, logging.getLogger('test.manifest'))
            self.assertEqual(result['status'], 'valid')
            self.assertEqual(result['fileCount'], 3)
            self.assertEqual(result['sourceCount'], 2)
            self.assertEqual(result['missingSourceFolders'], ['MissingMod'])
            self.assertEqual(result['missingStagedFiles'], 1)
            self.assertEqual(path.read_bytes(), before)

    def test_rejects_manifest_source_path_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / 'Game'
            (game / 'Data').mkdir(parents=True)
            staging = root / 'Mods'
            staging.mkdir()
            (game / 'Data' / 'vortex.deployment.json').write_text(
                json.dumps({'files': [{'relPath': 'x', 'source': '..\\outside'}]}), encoding='utf-8'
            )
            result = inspect_vortex_deployment_manifest(game, staging, logging.getLogger('test.manifest.escape'))
            self.assertEqual(result['status'], 'valid')
            self.assertEqual(len(result['missingSourceFolders']), 1)

    def test_missing_manifest_is_informational(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = inspect_vortex_deployment_manifest(
                Path(tmp) / 'Game', Path(tmp) / 'Mods', logging.getLogger('test.manifest.missing')
            )
            self.assertEqual(result['status'], 'not_found')

    def test_quick_structure_check_validates_manifest_and_each_source_folder_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / 'Game'
            data = game / 'Data'
            data.mkdir(parents=True)
            staging = root / 'Mods'
            staging.mkdir()
            (staging / 'PresentMod').mkdir()
            manifest = {
                'files': [
                    {'relPath': 'meshes/a.nif', 'source': 'PresentMod'},
                    {'relPath': 'textures/b.dds', 'source': 'MissingMod'},
                    {'relPath': 'meshes/not-present.nif', 'source': 'PresentMod'},
                ]
            }
            path = data / 'vortex.deployment.json'
            path.write_text(json.dumps(manifest), encoding='utf-8')
            before = path.read_bytes()
            updates = []
            result = inspect_vortex_deployment_manifest_structure(
                game, staging, logging.getLogger('test.manifest.quick'),
                progress_callback=lambda current, total: updates.append((current, total)),
            )
            self.assertEqual(result['status'], 'valid')
            self.assertEqual(result['verificationLevel'], 'structure_only')
            self.assertEqual(result['fileCount'], 3)
            self.assertEqual(result['sourceCount'], 2)
            self.assertEqual(result['sourceFoldersChecked'], 2)
            self.assertEqual(result['missingSourceFolders'], ['MissingMod'])
            self.assertIsNone(result['missingStagedFiles'])
            self.assertIsNone(result['missingDeployedFiles'])
            self.assertEqual(result['perFileChecks'], 'skipped')
            self.assertEqual(updates, [(0, 2), (1, 2), (2, 2)])
            self.assertEqual(path.read_bytes(), before)

    def test_quick_structure_check_rejects_unsafe_source_and_relative_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / 'Game'
            data = game / 'Data'
            data.mkdir(parents=True)
            staging = root / 'Mods'
            staging.mkdir()
            (data / 'vortex.deployment.json').write_text(
                json.dumps({'files': [
                    {'relPath': 'meshes/a.nif', 'source': '../outside'},
                    {'relPath': '../outside.nif', 'source': 'PresentMod'},
                    {'relPath': 'safe.nif', 'source': 'PresentMod'},
                ]}), encoding='utf-8',
            )
            result = inspect_vortex_deployment_manifest_structure(
                game, staging, logging.getLogger('test.manifest.quick.escape'),
            )
            self.assertEqual(result['status'], 'valid')
            self.assertEqual(result['malformedEntries'], 2)
            self.assertEqual(result['sourceCount'], 1)
            self.assertEqual(result['missingSourceFolders'], ['PresentMod'])

    def test_quick_structure_check_reports_missing_manifest_without_failing(self):
        with tempfile.TemporaryDirectory() as tmp:
            updates = []
            result = inspect_vortex_deployment_manifest_structure(
                Path(tmp) / 'Game', Path(tmp) / 'Mods', logging.getLogger('test.manifest.quick.missing'),
                progress_callback=lambda current, total: updates.append((current, total)),
            )
            self.assertEqual(result['status'], 'not_found')
            self.assertEqual(result['verificationLevel'], 'structure_only')
            self.assertEqual(updates, [(0, 0)])


if __name__ == '__main__':
    unittest.main()
