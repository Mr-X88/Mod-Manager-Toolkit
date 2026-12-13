# External platform policy and integration review

**Project:** Mod Manager Toolkit · **Reviewed release:** 0.111 · **Review date:** 2026-12-13

This is a technical source-code and public-policy review, not legal advice or an approval by Nexus Mods or Vortex maintainers. Recheck the linked policies before each public release.

## Executive summary

| Platform | Finding | Release impact |
|---|---|---|
| Nexus API | Correct Application-Name/Application-Version headers are present and user keys remain local. However, the source does not establish that the public application has been registered. Nexus says public-facing apps must be registered; personal keys are tolerated only for testing or personal use. | Confirm registration before public API use; do not rely on personal keys for a public app. |
| Nexus website | The Skyrim Version Manager automatically requests a Nexus Files page and a Nexus widget, then parses HTML/JSON for file IDs. Nexus Terms section 11 expressly prohibits automated scraping unless an exemption applies. | Concrete policy conflict under the published wording. Remove the scraper or obtain written permission before enabling it publicly. |
| Vortex | Uses Vortex CLI operations where supported and an offline direct LevelDB compatibility path for older Vortex state stores. No public Vortex rule reviewed here expressly prohibits a standalone tool managing a local installation. | No direct prohibition identified; the LevelDB path remains unofficial, version-sensitive and safety-critical. |
| Mod-file redistribution | The Toolkit can package installed mod files locally but does not grant redistribution rights. | Do not distribute third-party mod payloads unless author permissions/licenses allow it. |

## 1. Nexus Mods integration

The source uses Nexus GraphQL v2 for selected metadata, API v3 for optional dependency/file lookups, and API v1 for selected Skyrim patch metadata and download-link requests. API calls identify the application with Application-Name and Application-Version headers. A GUI-entered API key is held in process memory; optional lookups can read MVTB_NEXUS_API_KEY from the user's environment. The inspected key path does not write keys to settings, bundles or logs.

The reviewed code uses fixed endpoints and bounded requests. It does not show bulk harvesting of the Nexus catalogue or rehosting a Nexus database on a Toolkit server. The Skyrim workflow defaults to the official browser manual-download page where direct API download is not available; it does not intentionally bypass Premium entitlements.

### 1.1 Public API registration

Nexus' API Acceptable Use Policy says personal API keys are intended for experimentation and are tolerated for applications in development/testing or personal-use applications. When an application is public-facing and intended for a wider audience, the developer should contact Nexus support and register it. Personal keys are not a supported substitute for an application's registered key in a public release. Registered applications can use Nexus SSO.

The Toolkit has a public GitHub repository and is intended for general users, but this repository/source does not prove that Nexus has registered or approved it.

**Required before general public distribution of the Nexus-enabled build:** contact support@nexusmods.com, submit a test build and source, complete the requested registration process, and use the registered application's supported authentication method (SSO where applicable). Until then, keep personal-key API use limited to private testing/personal use or disable those API-backed features in a broadly distributed build.

Policy: https://help.nexusmods.com/article/114-api-acceptable-use-policy

### 1.2 Automated Nexus Files-page scraping

The source function list_public_nexus_mod_files() in src/mo2_vortex_bridge/skyrim_patch_sources.py automatically requests the SSEVSS Files page and, as a fallback, the Nexus Core/Libs/Common/Widgets/ModFilesTab endpoint. It parses returned HTML or serialized JSON to extract file names and file IDs. The GUI calls this function from src/mo2_vortex_bridge/skyrim_version_gui.py.

This is automated retrieval and parsing of the Nexus website, not a normal API call. In addition, the no-key source test calls test_https_source(), which sends an automated HTTP HEAD request to the same Nexus page to test reachability; it does not parse the response, but it is another automated website request that should be included in any permission request. Nexus Terms section 11 says users must not conduct, facilitate, authorize or permit text/data mining or web scraping in relation to its site or associated services. It explicitly includes automated programs or tools used to access, obtain or copy site data and directs developers to support@nexusmods.com to request an exemption.

The route only reads one selected mod's file list and does not itself download the mod payload. That limited scope does not remove the automated scraping behavior under the plain wording of section 11.

**Finding: this path has a concrete policy conflict unless Nexus grants written permission/exemption.** Do not describe Nexus integration as approved while it is enabled without an exemption.

Recommended remediation:
- Replace it with an officially documented and permitted Nexus API endpoint, subject to registration and usage limits.
- If no permitted endpoint supplies the required data, open the official Files page in a normal browser and let the user select/copy the file ID manually. Do not automatically request the page/widget.
- Keep manual download as the default. Do not automate browser sessions, circumvent Cloudflare, bypass Premium restrictions or infer hidden CDN URLs.
- Remove or gate the function and GUI call until the approved replacement is ready.

Policy: https://help.nexusmods.com/article/18-terms-of-service (section 11).

### 1.3 Additional Nexus considerations

- API v1 is used for selected Skyrim file metadata/download-link operations. The reviewed AUP does not itself prohibit API v1, but these endpoints should be checked against current official API documentation and migrated where a supported replacement exists.
- Keep requests user-initiated, bounded and rate-limit aware. Do not bulk-fetch catalogue data or mirror Nexus content.
- Keep Application-Name and Application-Version accurate.
- Never write API keys to logs, bundles, backups or telemetry.
- Users must not share exported mod payloads unless the respective mod authors' permissions allow redistribution. Nexus Terms section 22 requires uploaders to have the rights and permissions needed for uploaded material.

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
- [ ] Replace public personal-key use with the registered application's approved authentication method.
- [ ] Remove the automated Nexus website/widget scraper or obtain a written exemption.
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

The Nexus integration is **not cleared for unrestricted public use**. The main blockers are public-application registration and an active automated website-scraping route that conflicts with the plain wording of Nexus Terms section 11 unless an exemption is granted.

## Official sources

- Nexus API Acceptable Use Policy: https://help.nexusmods.com/article/114-api-acceptable-use-policy
- Nexus Terms of Service: https://help.nexusmods.com/article/18-terms-of-service
- Vortex repository: https://github.com/Nexus-Mods/Vortex
