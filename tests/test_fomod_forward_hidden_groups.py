from __future__ import annotations

import zipfile
from pathlib import Path

from mo2_vortex_bridge.fomod_matching import MATCH, compare_fomod_selections
from mo2_vortex_bridge.fomod_reconstruction import reconstruct_fomod_from_installed_files


def _archive(path: Path) -> None:
    xml = '''<config>
      <installSteps>
        <installStep name="Base">
          <optionalFileGroups>
            <group name="Mode" type="SelectExactlyOne"><plugins>
              <plugin name="Underwear Off">
                <conditionFlags><flag name="bUnderwear">Off</flag></conditionFlags>
                <files><file source="base.txt" destination="Data/base.txt" /></files>
              </plugin>
              <plugin name="Underwear On">
                <conditionFlags><flag name="bUnderwear">On</flag></conditionFlags>
                <files><file source="base-on.txt" destination="Data/base.txt" /></files>
              </plugin>
            </plugins></group>
          </optionalFileGroups>
        </installStep>
        <installStep name="Underwear Options">
          <visible><dependencies><flagDependency flag="bUnderwear" value="On" /></dependencies></visible>
          <optionalFileGroups>
            <group name="Mesh" type="SelectExactlyOne"><plugins>
              <plugin name="Mesh A"><files><file source="mesh-a.txt" destination="Data/mesh.txt" /></files></plugin>
              <plugin name="Mesh B"><files><file source="mesh-b.txt" destination="Data/mesh.txt" /></files></plugin>
            </plugins></group>
            <group name="Color" type="SelectExactlyOne"><plugins>
              <plugin name="Color A"><files><file source="color-a.txt" destination="Data/color.txt" /></files></plugin>
              <plugin name="Color B"><files><file source="color-b.txt" destination="Data/color.txt" /></files></plugin>
            </plugins></group>
          </optionalFileGroups>
        </installStep>
      </installSteps>
    </config>'''
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('fomod/ModuleConfig.xml', xml)
        archive.writestr('base.txt', b'base-off')
        archive.writestr('base-on.txt', b'base-on')
        archive.writestr('mesh-a.txt', b'mesh-a')
        archive.writestr('mesh-b.txt', b'mesh-b')
        archive.writestr('color-a.txt', b'color-a')
        archive.writestr('color-b.txt', b'color-b')


def test_forward_reconstruction_emits_explicit_empty_hidden_groups_and_vortex_comparison_matches(tmp_path: Path) -> None:
    archive_path = tmp_path / 'hidden-step.zip'
    _archive(archive_path)
    mod_dir = tmp_path / 'Installed Mod'
    (mod_dir / 'Data').mkdir(parents=True)
    (mod_dir / 'Data' / 'base.txt').write_bytes(b'base-off')

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result['selectionState'] == 'known'
    assert len(result['reconstruction']['hiddenGroups']) == 2
    assert result['reconstruction']['groupsResolved'] == 1
    assert result['reconstruction']['groupsChecked'] == 1
    assert result['reconstruction']['hiddenGroupCount'] == 2
    assert result['reconstruction']['allWizardGroups'] == 3
    by_name = {row['groupName']: row for row in result['selections']}
    assert set(by_name) == {'Mode', 'Mesh', 'Color'}
    assert by_name['Mode']['selectedPlugins'] == ['Underwear Off']
    for name in ('Mesh', 'Color'):
        assert by_name[name]['visibility'] is False
        assert by_name[name]['selectionCompleteness'] == 'not_applicable_hidden'
        assert by_name[name]['selectedPlugins'] == []

    vortex_saved = {
        'installerType': 'fomod',
        'selectionState': 'known',
        'selections': [
            {'stepName': 'Base', 'groupName': 'Mode', 'selectedPlugins': ['Underwear Off']},
            {'stepName': 'Underwear Options', 'groupName': 'Mesh', 'selectedPlugins': []},
            {'stepName': 'Underwear Options', 'groupName': 'Color', 'selectedPlugins': []},
        ],
    }
    vortex_candidate = dict(result)
    vortex_candidate.pop('moduleConfigSha256', None)
    vortex_candidate.pop('moduleConfigIdentityState', None)
    assert compare_fomod_selections(vortex_saved, vortex_candidate) == MATCH


def test_unknown_visibility_is_not_collapsed_to_hidden(tmp_path: Path) -> None:
    archive_path = tmp_path / 'unknown-visibility.zip'
    xml = '''<config><installSteps>
      <installStep name="Base"><optionalFileGroups><group name="Mode" type="SelectExactlyOne"><plugins>
        <plugin name="A"><conditionFlags><flag name="feature">On</flag></conditionFlags><files><file source="a.txt" destination="Data/base.txt"/></files></plugin>
        <plugin name="B"><files><file source="b.txt" destination="Data/base.txt"/></files></plugin>
      </plugins></group></optionalFileGroups></installStep>
      <installStep name="Conditional"><visible><dependencies><flagDependency flag="feature" value="On"/></dependencies></visible>
        <optionalFileGroups><group name="Optional" type="SelectAtMostOne"><plugins>
          <plugin name="Patch"><files><file source="patch.txt" destination="Data/patch.txt"/></files></plugin>
        </plugins></group></optionalFileGroups>
      </installStep>
    </installSteps></config>'''
    with zipfile.ZipFile(archive_path, 'w') as archive:
        archive.writestr('fomod/ModuleConfig.xml', xml)
        archive.writestr('a.txt', b'same')
        archive.writestr('b.txt', b'same')
        archive.writestr('patch.txt', b'patch')
    mod_dir = tmp_path / 'Installed Mod'
    (mod_dir / 'Data').mkdir(parents=True)
    (mod_dir / 'Data' / 'base.txt').write_bytes(b'same')

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    conditional = [row for row in result['selections'] if row.get('groupName') == 'Optional']
    unresolved = [row for row in result['reconstruction']['forwardSimulation']['unresolvedGroups'] if row.get('groupName') == 'Optional']
    assert unresolved or any(row.get('visibility') is not False for row in conditional)
    assert result['selectionState'] != 'known'
