# Third-party components and trademarks

Mod Manager Toolkit does not relicense third-party software. Dependencies and external tools remain under their own licenses.

## Python dependencies

- **PyYAML** (`PyYAML>=6.0`) — MIT License. Source: https://github.com/yaml/pyyaml
- **plyvel-next** (`plyvel-next>=2.1.2`, optional direct-Vortex database support on supported Python versions) — the package metadata declares BSD-3-Clause and MIT licensing. Source and license notices: https://pypi.org/project/plyvel-next/

These dependencies are installed separately by the Python package manager in the source-based setup; their source code is not copied into this repository.

## External applications and tools

Depending on enabled features and the local installation, the Toolkit may interact with Mod Organizer 2, Vortex, 7-Zip, LOOT, Skyrim patch utilities, and Nexus Mods services. Those products, tools, services, names, and trademarks belong to their respective owners and are not included in or relicensed by this project. Their own license terms apply.

## Platform policies and content rights

Nexus Mods API and website access is subject to the current [Nexus API Acceptable Use Policy](https://help.nexusmods.com/article/114-api-acceptable-use-policy) and [Nexus Terms of Service](https://help.nexusmods.com/article/18-terms-of-service). The Toolkit no longer automatically fetches or parses Nexus Files pages and no longer sends automated Nexus-page reachability probes. Skyrim SSEVSS patch mappings are maintained in an offline catalog; when a mapping is missing, the user opens the relevant Nexus page in the normal browser and records the File ID manually. The application still performs optional keyless Nexus GraphQL v2 lookups for selected profile/Collection metadata. The remaining API-use and public-application registration question is documented in [POLICY_COMPLIANCE.md](docs/POLICY_COMPLIANCE.md).

The Toolkit does not grant rights to redistribute mods, archives, or other user-generated content obtained from Nexus Mods or other sites. Users are responsible for the permissions and licenses of each content author.

## No affiliation

Mod Manager Toolkit is an independent community utility. It is not an official product of Nexus Mods, Mod Organizer 2, Vortex, Bethesda, or the authors of the external tools it can interact with.
