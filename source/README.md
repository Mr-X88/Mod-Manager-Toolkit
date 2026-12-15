# Source package generation

The source-only ZIP is generated from one download of the current GitHub `main` branch by the standalone `Mod_Manager_Toolkit.pyw` bootstrap.

Run the bootstrap with `--package-source` to download the codeload source ZIP, select the approved source files, and create:

- `Mod_Manager_Toolkit_vX.YZ_source.zip`
- `Mod_Manager_Toolkit_vX.YZ_source.zip.sha256`

The bootstrap does not call the GitHub REST API, so GitHub API rate limits do not affect this process. It displays the SHA256 of the downloaded source snapshot and the generated ZIP.

The package contains source code, tests, translations, documentation, build configuration and required resources. It does not contain a Windows executable, a bundled Python runtime, virtual environments, caches or Git internals.

See [BUILDING.md](../BUILDING.md), section 4, for the one-line bootstrap and manual instructions. The generated ZIP is an output and should not be committed into this directory.
