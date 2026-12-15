# Game-folder protection inventory (v0.116)

The game-folder cleanup is intentionally allow-list based: files matching an explicit `keep=` rule are preserved; other files in the selected game installation are presented as cleanup candidates. The inventory is limited to shipped game files confirmed in known Steam depot manifests / vanilla file lists. It is not a blanket protection for everything that happens to be in a game folder.

## Included inventories

- **Skyrim Special Edition (Steam and Epic):** game executable / launcher and storefront runtime, both supported Bink DLL names (`binkw64.dll` for older SE runtimes and `bink2w64.dll` for newer runtimes), shipped quality presets, `Skyrim_Default.ini`, `Skyrim/SkyrimPrefs.ini`, official masters and exact base archive families, `Skyrim.ccc`, Steam install script and logo video. The Steam inventory is checked against public depot manifests and vanilla file lists; Epic uses the shared game-file set plus its EOS runtime, because an independently readable Epic depot manifest was not available for this review.
- **Skyrim VR (Steam):** VR executable and runtime DLLs, the depot-shipped root `Skyrim.ini`, official masters / BSA archives, shipped language interface / string tables and logo video.
- **Skyrim Legendary Edition (Steam):** executable / launcher, legacy runtime DLLs, shipped quality presets, `Skyrim/SkyrimPrefs.ini`, base and update archives, DLC files and logo video.
- **Fallout: New Vegas (Steam):** executable / launcher, official runtime libraries, shipped quality presets, install script, masters and official archive families.
- **Skyrim SE optional Anniversary / Creation Club / Marketplace:** a separate add-on category for `Data/cc*`, `_ResourcePack` and Marketplace textures.

## Explicit exclusions

The built-in rules do **not** protect arbitrary INI or DLL files, arbitrary BSA files, broad `Data/Strings/*` content, SKSE loaders, SKSE plugins, Engine Fixes preloader files, `dinput8.dll`, `d3dx9_42.dll`, TBB runtime copies, logs, crash dumps, caches, temporary files or generated mod data.

User settings created on first launch normally live under the user's profile (for example `Documents/My Games/Skyrim Special Edition`) and are not part of the selected game installation folder. They are outside the scope of these rules. Some named default templates are protected only where the official depot explicitly ships them. Skyrim VR's root `Skyrim.ini` is one such depot-shipped file; this does not create a general `*.ini` rule.

## Upgrade behavior

On startup, the editable `cleanup_rules/gamefolder_protection.txt` is created from the built-in inventory or safely upgraded. Missing built-in `keep=` patterns are added to matching game/store sections; existing custom `keep=` rules, `require=` checks, comments and other user content are preserved. The updater does not add broad wildcard rules.

The preview remains authoritative: review it before applying cleanup. A protection rule is not a substitute for a backup or for verifying the exact game/store edition.

## Inventory references

The inventory review used these public file inventories as cross-checks:

- Skyrim Special Edition: [SteamDB core depot 489832](https://steamdb.info/depot/489832/), [disk depot 489831](https://steamdb.info/depot/489831/), [executable depot 489833](https://steamdb.info/depot/489833/), [Steam depot overview](https://steamdb.info/app/489830/depots/) and the [vanilla file list](https://www.nexusmods.com/skyrimspecialedition/articles/6627).
- Skyrim VR: [SteamDB base depot 611671](https://steamdb.info/depot/611671/) and [depot overview](https://steamdb.info/app/611670/depots/).
- Skyrim Legendary Edition: [SteamDB content depot 72851](https://steamdb.info/depot/72851/) and [depot overview](https://steamdb.info/app/72850/depots/).
- Fallout: New Vegas: [SteamDB base depot 22381](https://steamdb.info/depot/22381/), [binary depot 22393](https://steamdb.info/depot/22393/) and [depot overview](https://steamdb.info/app/22380/depots/).

These inventories are used to identify shipped file names, not to assert that every optional language or DLC file is installed on every PC. Only files actually present and matching a rule are retained.
