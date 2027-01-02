# External platform policy and integration review

**Project:** Mod Manager Toolkit · **Reviewed release:** 0.112, API sections updated for 0.200 · **Review date:** 2027-01-02

This is a technical source-code and public-policy review, not legal advice or approval by Nexus Mods or Vortex maintainers. Policies can change; recheck them before each public release.

## Executive summary

| Platform | Current state | Finding |
|---|---|---|
| Nexus website | No automated Files-page, widget or Nexus HEAD requests remain in the Skyrim version workflow. The official page opens only in the user's browser after an explicit action. | The previously identified website-scraping path has been removed. |
| Nexus API | MMT neither asks for nor uses a personal API key. The keyless GraphQL v2 lookup of mod pages and archive file lists remains. | Confirm with Nexus whether the remaining GraphQL use needs a registration. |
| Vortex | Uses Vortex CLI where supported and an offline local LevelDB compatibility path for older versions. | No direct violation of the public Vortex rules reviewed was identified; direct database access remains unofficial and version-sensitive. |
| Mod files | Mod-file transfer/backup is described in the UI as a local operation between the user's own managers on the same PC. | This notice does not grant redistribution rights; users remain responsible for mod-author licenses. |

## 1. Nexus Mods

### 1.1 Automated website access

The previous automated SSEVSS public Files-page fetch, internal `ModFilesTab` widget request and HTML/JSON response parser have been removed from the Skyrim version workflow. The former HTTP HEAD reachability probe against Nexus pages has also been removed: `test_https_source()` rejects Nexus URLs rather than sending a request.

The current SSEVSS flow uses an offline file-ID catalog:

- `src/mo2_vortex_bridge/data/ssevss-file-id-map.json` is the bundled catalog file. It intentionally contains no guessed IDs or IDs copied from unit-test fixtures.
- The application also reads the user's existing local `ssevss-file-id-map.json` in the Toolkit's user-data folder, preserving mappings from prior local installations.
- When no mapping exists, a user action opens the official Nexus Files page in the normal browser. The user selects the exact patch, copies its numeric `file_id` from the URL and can enter it once in the Toolkit. After confirmation, only the store/source-version/target-version/File-ID/filename mapping is written to the local cache.
- On later runs, the saved mapping is used without a network lookup. The Toolkit opens the official file-specific Manual Download page in the browser (`?tab=files&file_id=...&nmm=0`). It does not retrieve the mod archive through that browser link.

Opening an official page in the user's normal browser after an explicit action is technically different from an automated page fetch and parser. Nexus Terms section 11 prohibits automated web scraping and data mining. The previously implemented automated Files-page/widget access was removed for that reason. Browser activity performed by the user is not a request sent by the Toolkit itself.

Policy: https://help.nexusmods.com/article/18-terms-of-service (section 11).

### 1.2 Personal API key and remaining GraphQL usage

Removed from the application since 0.112:

- Reading the `MVTB_NEXUS_API_KEY` environment variable.
- The key field for Wabbajack downloads that development builds of 0.152 had, with its encrypted store.
- API-key validation and key-backed REST lookups for optional file/dependency details.
- The `nexus_dependencies.py` implementation and key-backed Skyrim REST download/File-list functions.

**Remaining:** `src/mo2_vortex_bridge/nexus_mod_requirements.py` uses the Nexus GraphQL v2 endpoint without a personal API key when an MO2 profile is transferred or exported and **Dependencies** is selected, which is the default. It retrieves mod-page requirements and the file identities needed for exact mapping. A Vortex profile is transferred without this request. `nexus_file_contents.py` asks the same endpoint for the file list of archives that a Wabbajack list needs and that are not on the PC. This remains Nexus API usage.

Nexus' API Acceptable Use Policy describes personal API keys as intended for experimentation and tolerated for development/testing or personal-use applications. For public-facing applications intended for a wider audience, the policy describes an application registration process and contacting Nexus support. Because this Toolkit still makes GraphQL requests, the developer should confirm with Nexus whether and how the application needs to be registered before general public distribution. Removing personal API keys does not automatically remove potential registration requirements.

Policy: https://help.nexusmods.com/article/114-api-acceptable-use-policy

### 1.3 Download and entitlement behavior

- Skyrim SSEVSS file pages are opened only in the normal browser after user action.
- The Toolkit does not discover a hidden CDN URL or use an automated browser session to fetch a Nexus payload.
- Wabbajack imports: MMT requests no download links from Nexus. It lists the pages and the user downloads each file in the browser.
- No intentional bypass of Nexus Premium download entitlement was identified.
- The GraphQL requests belong to an operation that the user starts and are limited to the mod and file IDs of that operation; it does not mirror the Nexus catalogue or host a Nexus mod database on a Toolkit server.

## 2. Vortex integration

The Toolkit is a standalone Windows companion, not a Vortex extension and not an official Vortex component.

For supported file-backed Vortex databases, the code uses Vortex CLI commands such as `--get` and `--merge`. For older Vortex versions with a LevelDB directory under `state.v2`, it also has direct local access through the optional `plyvel-next` dependency. That path is used only when Vortex is closed and includes snapshots/backups, targeted patches, read-after-write verification and lock-file checks.

No public Vortex rule reviewed for this audit expressly prohibits a standalone local utility from invoking the Vortex CLI or managing a closed local database. The Toolkit does not bundle Vortex or redistribute its source code.

**Finding: no direct Vortex policy violation was identified.** This is not official support or endorsement. Direct LevelDB writes are an unofficial, version-sensitive compatibility layer, not a documented public extension API.

Safety requirements:
- Prefer Vortex CLI operations for supported file-backed databases.
- Limit direct LevelDB writes to specifically tested legacy Vortex versions.
- Require Vortex to be fully closed before modifying its database.
- Create a verified snapshot before changes and verify the data after writes.
- Stop safely on an unknown database format.

Reference: https://github.com/Nexus-Mods/Vortex

## 3. Mod files and user-generated content

Collection `.mods.zip` files and optional backup sidecars can contain third-party installed mod files. Visible notices in Transfer, Collections and Backup/Restore explain that these options are intended for local transfer and personal backup between mod managers used on the same PC. The application does not upload those mod payloads to Nexus Mods or another third-party server, and it does not publish them.

This application notice does not replace a mod license or grant redistribution rights. The Toolkit's GPL license applies to Toolkit code, not third-party mod files. Permission to download a mod does not automatically permit redistribution or public sharing. Nexus Terms require uploaders to have the rights and permissions needed for material they upload.

Do not include third-party mod payloads in public GitHub releases unless the relevant rights holders explicitly allow it. Users should keep `.mods.zip` and backup sidecars local unless they have permission to share them.

Policy: https://help.nexusmods.com/article/18-terms-of-service (section 22).

## 4. Release checklist

- [x] Removed automated Nexus Files-page/widget requests and HTML/JSON parsing from the Skyrim version workflow.
- [x] Removed automated HEAD probes against Nexus pages.
- [x] SSEVSS File-ID mappings are loaded locally and saved locally after manual user confirmation.
- [x] Removed the API-key environment variable and key-backed REST metadata lookups.
- [x] Removed the personal API-key field.
- [ ] Confirm with Nexus Mods whether the remaining public GraphQL API use requires application registration.
- [x] Added a UI notice identifying mod-file transfer as a local operation between the user's own managers on the same PC.
- [x] Added a notice that mod-author licenses and redistribution rights still apply.

For Vortex:
- [ ] Limit direct LevelDB writes to specifically tested legacy Vortex versions.
- [ ] Close Vortex and snapshot/verify its database around write operations.
- [ ] Stop safely on unknown database formats.

## 5. Conclusion

The previous automated Nexus Files-page request and parser have been removed. Official Files/Manual Download pages are opened only in the user's normal browser after a user action; exact File IDs come from a local mapping that the user confirms once. MMT does not use a personal Nexus API key.

Keyless GraphQL API use remains. The application should therefore not be described as unconditionally approved by Nexus; registration requirements for public use of this API should be confirmed with Nexus. No direct Vortex policy violation was found in the reviewed material, but the local LevelDB compatibility path remains unofficial and version-sensitive.

## Official sources

- Nexus API Acceptable Use Policy: https://help.nexusmods.com/article/114-api-acceptable-use-policy
- Nexus Terms of Service: https://help.nexusmods.com/article/18-terms-of-service
- Vortex repository: https://github.com/Nexus-Mods/Vortex
