# Third-party components and trademarks

Mod Manager Toolkit does not relicense third-party software. Dependencies and external tools remain under their own licenses.

## Python dependencies

- **plyvel-next** (`plyvel-next>=2.1.2`, optional direct-Vortex database support on supported Python versions) — the package metadata declares BSD-3-Clause and MIT licensing. Source and license notices: https://pypi.org/project/plyvel-next/

These dependencies are installed separately by the Python package manager in the source-based setup; their source code is not copied into this repository.

The Standalone App contains these programs in binary form:

- **Python** and its standard library, PSF License: https://docs.python.org/3/license.html
- **Tcl/Tk**, Tcl/Tk License: https://www.tcl-lang.org/software/tcltk/license.html
- **plyvel-next** with **LevelDB**, see above
- The start program of **PyInstaller**, GPL-2.0-or-later with an exception that allows its use in programs of any license: https://pyinstaller.org/en/stable/license.html

## Ported source code

- **Wabbajack** (https://github.com/wabbajack-tools/wabbajack, GPL-3.0) — `src/mo2_vortex_bridge/wabbajack_formats.py`, `wabbajack_installer.py`, `wabbajack_fetch.py` and the download pages in `wabbajack_downloads.py` are Python re-implementations that follow Wabbajack's installer, Octodiff patching, BSA/BA2 and downloader code. They are distributed under GPL-3.0-or-later like the Toolkit. Wabbajack is not affiliated with this project. Modlists keep their own license (CC BY-NC-SA 4.0).

## External applications and tools

Depending on enabled features and the local installation, the Toolkit may interact with Mod Organizer 2, Vortex, 7-Zip, Skyrim patch utilities, and Nexus Mods services. Those products, tools, services, names, and trademarks belong to their respective owners and are not included in or relicensed by this project. Their own license terms apply.

## Platform policies and content rights

Nexus Mods API and website access is subject to the current [Nexus API Acceptable Use Policy](https://help.nexusmods.com/article/114-api-acceptable-use-policy) and [Nexus Terms of Service](https://help.nexusmods.com/article/18-terms-of-service). The Toolkit source currently contains an automated Nexus Files-page/widget parser; its use requires removal or explicit permission under section 11. Public Nexus API use also requires application registration when the software is intended for a wider audience. See [POLICY_COMPLIANCE.md](docs/POLICY_COMPLIANCE.md).

The Toolkit does not grant rights to redistribute mods, archives, or other user-generated content obtained from Nexus Mods or other sites. Users are responsible for the permissions and licenses of each content author.

## No affiliation

Mod Manager Toolkit is an independent community utility. It is not an official product of Nexus Mods, Mod Organizer 2, Vortex, Bethesda, or the authors of the external tools it can interact with.
