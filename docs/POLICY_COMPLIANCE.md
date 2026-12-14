# External platform policy and integration review

**Project:** Mod Manager Toolkit · **Documented release:** 0.113 · **Update date:** 2026-12-14

This is a technical source-code and public-policy review, not legal advice or an approval by Nexus Mods or Vortex maintainers. Recheck the linked policies before each public release.

## Executive summary

| Platform | Current documented state | Release impact |
|---|---|---|
| Nexus API | The GUI API-key workflow, `MVTB_NEXUS_API_KEY` path and key-based REST lookup path described in the older review were removed. Keyless GraphQL v2 metadata access remains for selected profile/Collection data. | Do not claim Nexus approval. Verify the current AUP and public application registration/approval requirements before broad distribution. |
| Nexus website | The automated Files-page/widget parser and automatic reachability request were removed from the documented v0.112/v0.113 changes. Version 0.113 uses a bundled offline catalog with 18 selected SSEVSS patch mappings. | The catalog is a local curated subset, not an automated Nexus scraper or a full mirror. Browser-based manual download remains user-initiated. |
| Vortex | Uses Vortex CLI operations where supported and an offline direct LevelDB compatibility path for older Vortex state stores. | No direct prohibition was identified in the earlier review; the LevelDB path remains unofficial, version-sensitive and safety-critical. |
| Mod-file redistribution | The Toolkit can package installed mod files locally but does not grant redistribution rights. | Do not distribute third-party mod payloads unless author permissions/licenses allow it. |

This page records the v0.113 behavior and the previously documented policy findings. The complete v0.113 application source archive is not yet present in this repository, so the v0.113 source changes have **not been independently re-audited from the repository contents**. This document is not legal advice or an approval by Nexus Mods or Vortex maintainers. Recheck the linked policies before each public release.

## 1. Nexus Mods integration

### 1.1 Current implementation as documented for v0.113

The v0.112/v0.113 project changes remove the following older paths:

- GUI entry for a Nexus API key.
- Reading `MVTB_NEXUS_API_KEY` from the environment.
- API-key-based REST lookups for the Skyrim Files list and related optional metadata.
- Automated requests to the Nexus Files page and the `Core/Libs/Common/Widgets/ModFilesTab` endpoint, including HTML/JSON parsing for file IDs.
- The automated HTTP HEAD reachability probe against the Nexus Files page.

Version 0.113 adds a bundled **offline SSEVSS patch catalog** with 18 selected source-to-target mappings (12 Steam and 6 GOG). It stores only the data required by the Skyrim Special Edition Version Manager, including the relevant Nexus mod/file identity and patch metadata. Existing user-defined File-ID mappings take precedence over built-in entries.

The catalog is a curated local dataset, not a full copy of the 65-entry SSEVSS file listing. The Toolkit uses the bundled entries locally and does not periodically retrieve or scrape the Nexus Files page. For a known catalog entry it opens the corresponding file page in the user's browser; the user performs the manual download there. Non-catalog entries continue to use a normal browser/manual-selection path.

**Important verification limitation:** the full v0.113 source archive has not yet been committed to this GitHub repository. The removal/addition statements above reflect the recorded v0.112/v0.113 project changes and still need source-archive verification before a formal release audit.

### 1.2 Remaining API and public-application questions

The current application is still documented as using keyless Nexus GraphQL v2 for selected profile/Collection metadata. The earlier review found no evidence in the repository of Nexus application registration or approval. The fact that the API-key UI and API-key environment variable have been removed does not itself establish that GraphQL use is approved or exempt from Nexus policies.

Before broad public distribution, verify the current API documentation and Acceptable Use Policy, and contact Nexus support if the public-facing application registration or permission requirements are unclear. Do not describe the integration as officially approved unless Nexus has confirmed that status.

Policy: https://help.nexusmods.com/article/114-api-acceptable-use-policy

### 1.3 User data and manual downloads

- Keep manual downloads user-initiated in the normal browser.
- Do not automate browser sessions, circumvent Cloudflare, bypass Premium restrictions or infer hidden CDN URLs.
- Do not reintroduce automatic Files-page/widget scraping without written permission from Nexus.
- Keep any future API requests bounded and rate-limit aware, and follow the current registered-application requirements if they apply.
- Users must not share exported mod payloads unless the respective mod authors' permissions allow redistribution. Nexus Terms section 22 requires uploaders to have the rights and permissions needed for uploaded material.

Policy: https://help.nexusmods.com/article/18-terms-of-service

## 2. Vortex integration

## 2. Vortex integration

The Toolkit is a standalone Windows companion, not a Vortex extension and not an official Vortex component.

For supported file-backed Vortex state, the code uses Vortex CLI commands such as --get and --merge. For older Vortex installations with a LevelDB directory under state.v2, it also has a direct local database implementation via optional plyvel-next. That path operates only after Vortex is confirmed closed and includes snapshots/backups, targeted patches, read-after-write verification and lock-file checks.

No public Vortex policy or license provision reviewed for this audit expressly prohibits a standalone local utility from invoking the Vortex CLI or managing a closed local Vortex database. The Toolkit does not appear to bundle Vortex itself or redistribute its source code.

**Finding: no direct Vortex policy violation was identified.** This is not official support or endorsement. Directly writing Vortex's internal LevelDB representation is an implementation-level integration, not the same as using a documented public extension API. It can become incompatible when Vortex changes its internal schema or storage engine.

Safety requirements:
- Prefer Vortex CLI operations for supported file-backed databases.
- Restrict direct LevelDB writes to specifically tested legacy Vortex versions.
- Require Vortex to be fully closed.
- Create a verified snapshot before writes and read back/verify afterward.
- Stop safely on an unknown database format rather than guessing.
- Do not redistribute Vortex binaries or source without following its license.

Reference: https://github.com/Nexus-Mods/Vortex

## 3. Mod files and user-generated content

Collection .mods.zip files and Backup/Restore payload sidecars can contain complete third-party mods. The Toolkit's GPL license applies to Toolkit code, not to mod files created by other authors. A user's ability to download a mod does not automatically grant redistribution rights.

Do not include third-party mod files or downloads in public GitHub Releases. Users should only share payload archives where the relevant authors' permissions and licenses allow it. Nexus Terms section 22 requires uploaders to ensure they have the rights and permissions needed for uploaded content.

## 4. Release checklist

Before describing Nexus integration as public-release compliant:
- [ ] Obtain Nexus application registration or written confirmation from Nexus support.
- [ ] Verify whether the remaining keyless GraphQL v2 use requires application registration or further approval.
- [ ] Confirm from the complete v0.113 source archive that the Files-page/widget scraper, reachability probe and API-key paths are absent.
- [ ] Recheck API versions and endpoints against current official documentation.
- [ ] Keep requests bounded, user-initiated and rate-limit aware.
- [ ] Keep API keys local and out of logs, backups and exports.
- [ ] Keep mod payloads out of public release assets unless authors explicitly allow redistribution.

For Vortex:
- [ ] Prefer Vortex CLI for supported file-backed state.
- [ ] Limit direct LevelDB writes to tested legacy versions.
- [ ] Close Vortex and snapshot/verify state before and after writes.
- [ ] Abort safely on unknown database formats.

## 5. Conclusion

Based on the public Vortex material reviewed, the local MO2/Vortex functionality shows no obvious direct Vortex policy violation; the legacy direct database path remains unofficial and version-sensitive.

The Nexus integration is **not yet cleared for unrestricted public use**. The previously documented website-scraping path has been removed according to the v0.112/v0.113 change record, but this still requires verification against the complete source archive. Keyless GraphQL v2 access remains, and public application registration/permission requirements have not been confirmed.

## Official sources

- Nexus API Acceptable Use Policy: https://help.nexusmods.com/article/114-api-acceptable-use-policy
- Nexus Terms of Service: https://help.nexusmods.com/article/18-terms-of-service
- Vortex repository: https://github.com/Nexus-Mods/Vortex
