# Notices: attribution, modified versions, third-party components

**Project:** Mod Manager Toolkit  
**SPDX license identifier:** `GPL-3.0-or-later`  
**Original repository:** https://github.com/Mr-X88/Mod-Manager-Toolkit

Mod Manager Toolkit is distributed under the GNU General Public License, version 3 or (at your option) any later version. In addition, the original project requires preservation of the reasonable attribution notice and clear identification of modified versions, as described in sections 7(b) and 7(c) of GPLv3.

## Original-project attribution

Every source or binary distribution of this project, including a modified distribution, must preserve this notice and a working link to the original project:

**Original project:** Mod Manager Toolkit  
**Original GitHub repository:** https://github.com/Mr-X88/Mod-Manager-Toolkit

## Modified and unofficial versions

Anyone who redistributes a modified version must, in a prominent and reasonably visible place (for example the application title or About screen, release page, and/or accompanying README):

1. clearly identify the build as a **modified / unofficial version**;
2. identify the person or organization responsible for the modifications;
3. state the modification or release date; and
4. preserve a working link to the original GitHub repository above.

A modified version must not be presented as an official upstream release or imply endorsement by the original project maintainer.

These notices do not prohibit forking, changing, building, or redistributing the software. All other rights and obligations are governed by GPL-3.0-or-later. This notice is intended to state attribution and origin-identification terms permitted by GPLv3 section 7; it does not replace the GPL text in [LICENSE.txt](LICENSE.txt).

## How to publish a modified version

You may fork, modify, build, and redistribute the project. If you distribute a modified version:

1. Set `APP_MODIFICATION_LABEL` in `src/mo2_vortex_bridge/version.py` to a clear label, for example: `Modified version by Example Maintainer — 2026-12-13`.
2. Keep the application title and run-log header visibly distinct from the original release.
3. Preserve `LICENSE.txt` and this file with the original-project URL.
4. Include a working link to the original repository: https://github.com/Mr-X88/Mod-Manager-Toolkit.
5. Identify your own fork/release and provide the corresponding modified source code under GPL-3.0-or-later, with build instructions and license notices.
6. Do not describe a fork as an official Mod Manager Toolkit release or imply upstream endorsement.

Example label:

`Mod Manager Toolkit — Modified version by Example Maintainer (2026-12-13)`

## Third-party components and trademarks

Mod Manager Toolkit does not relicense third-party software. Dependencies and external tools remain under their own licenses.

### Python dependencies

- **plyvel-next** (`plyvel-next>=2.1.2`, optional direct-Vortex database support on supported Python versions) — the package metadata declares BSD-3-Clause and MIT licensing. Source and license notices: https://pypi.org/project/plyvel-next/

These dependencies are installed separately by the Python package manager in the source-based setup; their source code is not copied into this repository.

The Standalone App contains these programs in binary form:

- **Python** and its standard library, PSF License: https://docs.python.org/3/license.html
- **Tcl/Tk**, Tcl/Tk License: https://www.tcl-lang.org/software/tcltk/license.html
- **plyvel-next** with **LevelDB**, see above
- The start program of **PyInstaller**, GPL-2.0-or-later with an exception that allows its use in programs of any license: https://pyinstaller.org/en/stable/license.html

### Ported source code

- **Wabbajack** (https://github.com/wabbajack-tools/wabbajack, GPL-3.0) — `src/mo2_vortex_bridge/wabbajack_formats.py`, `wabbajack_installer.py`, `wabbajack_fetch.py` and the download pages in `wabbajack_downloads.py` are Python re-implementations that follow Wabbajack's installer, Octodiff patching, BSA/BA2 and downloader code. They are distributed under GPL-3.0-or-later like the Toolkit. Wabbajack is not affiliated with this project. Modlists keep their own license (CC BY-NC-SA 4.0).

### External applications and tools

Depending on enabled features and the local installation, the Toolkit may interact with Mod Organizer 2, Vortex, 7-Zip, Skyrim patch utilities, and Nexus Mods services. Those products, tools, services, names, and trademarks belong to their respective owners and are not included in or relicensed by this project. Their own license terms apply.

### Platform policies and content rights

Nexus Mods API and website access is subject to the current [Nexus API Acceptable Use Policy](https://help.nexusmods.com/article/114-api-acceptable-use-policy) and [Nexus Terms of Service](https://help.nexusmods.com/article/18-terms-of-service). The Toolkit does not read pages of the Nexus Mods website automatically; an earlier parser for the Files page was removed. Pages open only in the user's browser, and mod files are downloaded there by the user. The Toolkit uses the public Nexus GraphQL API without an API key; whether this use needs an application registration has to be confirmed with Nexus Mods. See [POLICY_COMPLIANCE.md](docs/POLICY_COMPLIANCE.md).

The Toolkit does not grant rights to redistribute mods, archives, or other user-generated content obtained from Nexus Mods or other sites. Users are responsible for the permissions and licenses of each content author.

### No affiliation

Mod Manager Toolkit is an independent community utility. It is not an official product of Nexus Mods, Mod Organizer 2, Vortex, Bethesda, or the authors of the external tools it can interact with.
