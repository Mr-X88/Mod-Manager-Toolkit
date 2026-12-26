# MMT – Plugin activation and File-Time load-order adapters

**Reference revision:** 0.1  
**MMT working base:** v0.152, archive r045  
**Implementation branch:** local archive working copy only  
**Status:** Morrowind manager-native adapter implemented in the working copy; live Windows manager round-trips remain open.

## 1. Design rule

MMT uses one common plugin-state model, but it does **not** assume one native file format for all games.

The shared state consists of a complete ordered plugin inventory and a separate activation state for each plugin. Disabled plugins remain in the order. The manager/game adapter determines where activation and order are stored, how plugin files are enumerated, and which native files receive timestamps.

| Backend ID | Games | Native profile representation |
|---|---|---|
| `morrowind_ini_filetime` | Morrowind | Full order in the MO2 profile `loadorder.txt` or Vortex `persistent.loadOrder[profileId]`; active list in `Morrowind.ini [Game Files]`; game order synchronized through plugin-file modification times |
| `classic_plugins_txt_filetime` | Oblivion, Fallout 3, Fallout: New Vegas, Skyrim Classic; classic Enderal domain | Active-only `plugins.txt` plus full `loadorder.txt`; the native manager/game integration maps the complete order to plugin file times |
| `bethesda_explicit_marker` | Skyrim SE/VR, Fallout 4/VR, Starfield and supported Enderal SE aliases | Explicit per-line activation markers in the Bethesda plugin list; separate order representation, with game-specific Creation/Blueprint rules |

The registry is deliberately strict. An unknown non-empty game ID is not treated as Fallout 4, Skyrim or Morrowind based on file extensions.

## 2. Morrowind backend

### 2.1 MO2 source capture

MMT captures:

- The complete plugin order from the selected MO2 profile's `loadorder.txt`.
- Activation from the profile's `Morrowind.ini [Game Files]` when MO2 `LocalSettings` is enabled, or from the effective game-root INI when that path is supplied to the capture adapter.
- The complete INI payload only when the user selected game settings, while retaining the separately captured activation facts in the plugin-order payload.

When the effective INI cannot be resolved, activation remains `unknown`. MMT does not infer that every plugin in `loadorder.txt` is active. The current MO2 export orchestration can read a profile-local INI; a global game-root INI is only captured when a trusted game-root path is provided. If unavailable, the export report records the limitation.

### 2.2 Vortex source capture

MMT reads only the selected source profile's exact `persistent.loadOrder[profileId]` array. The persisted entries carry both the full sequence and their separate `enabled` values. It does not substitute a load order from another/active profile and does not interpret generic profile-local `plugins.txt` / `loadorder.txt` as Morrowind state.

The game-root `Morrowind.ini` is optionally captured as the full game-settings payload when the user selected that category. It is not used to replace the selected profile Redux array during MMT source capture. A missing or unreadable per-entry `enabled` value remains unknown and is not reconstructed from mod membership.

### 2.3 MO2 target

MMT restores the complete ordered sequence to the new MO2 profile's `loadorder.txt`. If activation is known, it writes only active plugins to a profile-local `Morrowind.ini [Game Files]` and enables MO2 `LocalSettings` for that profile. This prevents a target profile from inheriting or overwriting another profile's global Morrowind activation list.

File-Time order is applied to the actual resolved plugin file origins:

1. Active target MO2 mod folders are ranked using the target profile's `modlist.txt` and MO2 pane priority.
2. MO2 Overwrite is considered as its own high-priority origin.
3. An explicitly resolved game `Data Files` folder is considered as the native/base-game origin.
4. Duplicate/ambiguous paths, missing origins and write/read-back errors are reported. MMT does not stamp an arbitrary same-named file in an inactive mod or archive.

In the live Vortex-to-MO2 Profile Transfer flow, MMT passes the selected Vortex source game's discovered game root as the native Data Files origin. Offline bundle/Collection imports that have no authoritative game root remain fail-closed and may report native plugin timestamps as incomplete. This is intentionally not presented as a fully verified native MO2 VFS API call; the resolver uses the target profile's modlist and safe filesystem origins and still requires live Windows validation.

Order timestamping is independent of activation. Even when the source INI is unavailable and enabled states remain unknown, MMT still stamps every resolved plugin origin according to the complete order. It does not generate an INI with guessed activation values.

### 2.4 Vortex target

MMT writes the new target profile's complete plugin order and activation to the exact Vortex Redux state key:

`persistent.loadOrder[profileId]`

It does not create a synthetic Morrowind `plugins.txt` or `loadorder.txt` profile-file pair. The source `modId` pointer is not reused in the target installation; Vortex can rebuild target associations from the deployed plugin inventory when the profile is activated.

Both supported direct Vortex write methods are covered:

- Native LevelDB write: the state patch adds only the new profile's `persistent.loadOrder[profileId]` entry, then reads that exact prefix back from `state.v2`.
- Vortex CLI `--merge`: the state merge includes the exact new profile key, then the native read-back path verifies the stored array. The CLI `--get` path also supports contiguous numeric child keys when the CLI flattens an array.

Read-back checks plugin count, order, plugin filename and enabled state. The target profile is not silently activated; the user's existing active profile remains unchanged. When the user later activates the imported profile, Vortex's native Morrowind integration synchronizes its stored profile order with `Morrowind.ini [Game Files]` and plugin-file timestamps.

**Manual handoff limitation:** a file/archive-only Vortex handoff intentionally does not write `state.v2`. For Morrowind, its sidecar is included as reference data only; the handoff report now explicitly says `not_applied_manual_handoff`. A verified manager-native Morrowind import requires the direct Vortex CLI/LevelDB profile-import route.

## 3. Shared File-Time model and additional games

The investigated MO2/Vortex integrations establish a shared timestamp convention for older File-Time load-order games: rank zero starts at 2000-01-01 UTC and each successive rank advances by one day. MMT's helper uses the equivalent Unix timestamp values and verifies the timestamp after writing.

The recommended first game group is:

- Morrowind – its own INI + File-Time + profile-state backend.
- Oblivion, Fallout 3, Fallout: New Vegas and Skyrim Classic – the existing classic `plugins.txt` / `loadorder.txt` format family, whose native manager/game support uses plugin File-Time ordering.

These four additional games share the **principle**, not Morrowind's INI format. Their existing profile-file transfer logic remains in place. The common backend registry identifies them as `classic_plugins_txt_filetime`; MMT does not rewrite their activation data as Morrowind INI entries.

Skyrim SE/VR, Fallout 4/VR and Starfield remain separate explicit-marker/Creation-format cases. They are not added to the Morrowind File-Time writer. Starfield Blueprint plugin handling remains game-specific.

## 4. Failure and safety behavior

- Never derive activation from order membership.
- Never remove disabled entries from the full order.
- Never reuse source Vortex `modId` values in a new target installation.
- Never treat Morrowind `Morrowind.ini` as a generic game-settings file on the Vortex target; Vortex owns the synchronization from its profile-specific Redux order.
- Never write directly to global MO2 `Morrowind.ini` when the selected target profile can be isolated with `LocalSettings`.
- Never stamp a plugin when its owning file origin is ambiguous, missing, unsafe or not part of the selected target profile's active virtual view.
- If activation is unknown, still transfer the separately known order where possible, but do not synthesize an activation list.
- If Vortex Redux read-back fails, the transfer must not report Morrowind plugin activation/order as verified.
- If timestamp writes are incomplete, report them separately from successful MO2 profile-file read-back.

## 5. Verification coverage

The archive r046 regression suite adds coverage for:

- backend/game alias registration and unknown-game rejection;
- independent complete order and enabled/disabled/unknown state;
- duplicate/unsafe plugin-name rejection;
- INI `[Game Files]` replacement while preserving other sections;
- Morrowind sidecar encoding/decoding and full INI payload boundary;
- MO2 profile-local source activation, unknown activation and selected `loadorder.txt`;
- MO2 target order/INI restoration, `LocalSettings=true`, origin resolution, priority collisions, unknown-activation timestamping and native Data Files timestamping;
- Vortex source capture from the exact selected `profileId`;
- Vortex target Redux state preparation without generic Morrowind text files;
- targeted Vortex state read-back and rejection of gapped/ambiguous numeric arrays;
- direct Vortex LevelDB and CLI-merge profile-order read-back;
- manual handoff reporting that Morrowind order was not applied.

These are synthetic/automated tests. A real Windows MO2/Vortex two-profile round-trip, game launch, actual Morrowind.ini synchronization and timestamp validation on NTFS remain open release gates.

## 6. Source implementation map

- `src/mo2_vortex_bridge/plugin_order_adapters.py` – game registry, canonical entries, INI parser/writer, sidecar, timestamp and MO2 origin resolution.
- `src/mo2_vortex_bridge/profile_data.py` – MO2/Vortex source capture and manager-specific target restoration.
- `src/mo2_vortex_bridge/vortex_direct.py` – target Redux patch; `vortex_transfer_steps.py` – exact-profile read-back for direct LevelDB (`vortex_database.py`) and CLI merge (`vortex_cli.py`).
- `src/mo2_vortex_bridge/transfer.py` – passes the Vortex-discovered native game root to MO2 target File-Time resolution; explicit manual-handoff limitation.
- `tests/test_plugin_order_adapters.py` – new focused adapter tests.
- `tests/test_bethesda_plugin_game_matrix.py` – cross-game parser/guard regression tests.

## 7. Upstream source references used for the design

Vortex was inspected at commit `5e89845ceb5b760f1dfa13e69a827647a2cc0884`:

- [Morrowind game adapter](https://github.com/Nexus-Mods/Vortex/blob/5e89845ceb5b760f1dfa13e69a827647a2cc0884/extensions/games/game-morrowind/src/loadorder.js)
- [Morrowind load-order registration](https://github.com/Nexus-Mods/Vortex/blob/5e89845ceb5b760f1dfa13e69a827647a2cc0884/extensions/games/game-morrowind/src/index.ts#L175-L185)
- [Profile-keyed persistent load order](https://github.com/Nexus-Mods/Vortex/blob/5e89845ceb5b760f1dfa13e69a827647a2cc0884/src/renderer/src/extensions/file_based_loadorder/reducers/loadOrder.ts#L38-L66)
- [Profile selector](https://github.com/Nexus-Mods/Vortex/blob/5e89845ceb5b760f1dfa13e69a827647a2cc0884/src/renderer/src/extensions/file_based_loadorder/selectors.ts#L15-L46)
- [Profile synchronization handlers](https://github.com/Nexus-Mods/Vortex/blob/5e89845ceb5b760f1dfa13e69a827647a2cc0884/src/renderer/src/extensions/file_based_loadorder/handlers.ts#L260-L283)

MO2 was inspected at Core commit `4ba22f0d8b6f9e08e44008b8395cd774551b4ebe` and Bethesda game plugin commit `a6a23403134afe08645aa97d6d376aab9d2ba861`:

- [Morrowind plugin adapter](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/games/morrowind/morrowindgameplugins.cpp)
- [Shared Gamebryo plugin adapter](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/gamebryo/gamebryogameplugins.cpp)
- [Gamebryo File-Time mechanism](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/gamebryo/gamegamebryo.cpp#L119-L125)
- [MO2 Core timestamp/origin resolution](https://github.com/ModOrganizer2/modorganizer/blob/4ba22f0d8b6f9e08e44008b8395cd774551b4ebe/src/pluginlist.cpp#L812-L860)
- [Oblivion](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/games/oblivion/gameoblivion.cpp)
- [Fallout 3](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/games/fallout3/gamefallout3.cpp)
- [Fallout: New Vegas](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/games/falloutnv/gamefalloutnv.cpp)
- [Skyrim Classic](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/games/skyrim/skyrimgameplugins.cpp)

## 8. Implementation boundary

This reference documents the local r045-based working-copy implementation. It does not claim that every backend has passed a live manager round-trip. In particular, Morrowind source activation remains unknown when an MO2 profile uses global settings and no explicit effective game-root INI is supplied; offline imports without a trusted native game root may leave native game plugin timestamps unresolved; and manual Vortex handoff does not write Redux profile state. These limitations are surfaced rather than guessed away.
