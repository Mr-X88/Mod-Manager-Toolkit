# Bethesda plugin activation and load-order compatibility matrix

This matrix records MMT's file-format adapters and the separate manager/game-specific Morrowind integration. It does **not** claim that every manager/game combination has passed a live Windows round-trip.

## MMT adapter registry

| Backend ID | Vortex game ID / accepted aliases | Activation representation | Full order representation | Status in this archive working copy |
|---|---|---|---|---|
| `morrowind_ini_filetime` | `morrowind` | `Morrowind.ini [Game Files]` | MO2 profile `loadorder.txt`; Vortex `persistent.loadOrder[profileId]`; plugin file modification times | Dedicated MO2/Vortex adapter implemented; direct Vortex state read-back and MO2 origin checks covered synthetically; Windows live validation open |
| `classic_plugins_txt_filetime` | `skyrim`, `fallout3`, `falloutnv`, `newvegas`, `oblivion`, `enderal` | Original active-only `plugins.txt` (where supported by the game) | `loadorder.txt`; native manager persists game order through file times | Existing classic profile-file format adapter retained; native manager/game implementation provides File-Time semantics |
| `bethesda_explicit_marker` | `skyrimse`, `skyrimspecialedition`, `skyrimvr`, `fallout4`, `fallout4vr`, `falloutvr`, `starfield`, `starfieldsteam`, `starfieldepic`, `enderalspecialedition`, `enderal_se`, `enderalse` | Explicit per-line activation marker; `*` means active | `loadorder.txt` plus game-specific engine/manager ordering | Existing distinct explicit-marker path retained; Starfield Blueprint rules remain special |
| `unknown` | Any other non-empty ID | Unknown | Unknown | Fail closed; do not infer format from `.esm`/`.esp` extensions |

A missing game identity retains the historical explicit-marker compatibility default for legacy MMT packages. A present but unrecognized identity does **not** use that fallback.

## Classic group details

The following games are candidates for the shared classic File-Time profile-format family because their Vortex adapter uses the original active-only convention and MO2's Bethesda implementation uses the Gamebryo timestamp/order machinery:

- The Elder Scrolls IV: Oblivion
- Fallout 3
- Fallout: New Vegas
- The Elder Scrolls V: Skyrim (classic/Legendary Edition)

Classic Enderal is mapped to the original Vortex convention, but it remains a separate game identity and still needs an end-to-end MO2/Vortex fixture before its support can be treated as fully confirmed.

The shared principle does not mean these games use Morrowind's INI format. Their active list and full order remain the standard `plugins.txt` / `loadorder.txt` pair.

## Morrowind manager-specific handling

Morrowind is not a standard Bethesda `plugins.txt` game:

- Vortex's native Morrowind adapter deserializes activation from `Morrowind.ini [Game Files]`, stores complete order per profile in `persistent.loadOrder[profileId]`, and synchronizes enabled entries plus file timestamps when the profile is active. MMT reads the selected profile's stored Redux entries and their `enabled` values directly.
- MO2 uses a dedicated `MorrowindGamePlugins` implementation. It stores the complete order in the profile's `loadorder.txt`; activation comes from the effective `Morrowind.ini`, profile-local when `LocalSettings=true` and otherwise game-root. Its plugin timestamps are set against the actual virtual file origins.
- MMT's dedicated adapter stores full order and activation independently. It writes the Vortex profile Redux array through the direct LevelDB/CLI merge paths and verifies that exact profile key. The MO2 target writer restores profile order, creates a profile-local INI only when activation is known, and stamps resolved plugin origins; the Vortex-discovered game root is used in the live Vortex-to-MO2 path.
- Manual Vortex handoff does not write `state.v2`; the Morrowind sidecar is reported as not applied in that mode.

If activation is missing, MMT preserves the known order and keeps activation unknown. If a target plugin origin cannot be resolved safely, it is not timestamped and the transfer report marks File-Time order as incomplete.

See [File-Time Plugin Order Adapter](FILETIME_PLUGIN_ORDER_ADAPTER.md) for the architecture, source references, manager-specific read/write behavior, failure handling and regression coverage.

## Vortex-to-MO2 conversion rules

For the original-format Bethesda games, active plugins are represented by bare filenames in Vortex `plugins.txt`; disabled plugins may be absent from that file but remain in `loadorder.txt`. For explicit-marker games, only `*` means active. MMT constructs the target MO2 plugin list according to the source game's exact format and preserves the full order separately.

For Morrowind, the generic plugin-list conversion is prohibited. MMT reads the selected Vortex profile's `persistent.loadOrder[profileId]` and the game INI activation list through its dedicated backend.

## Verification boundary

Synthetic regression coverage verifies the registered formats, activation parsing, active-only versus explicit-marker semantics, unknown-game fail-closed behavior, Morrowind sidecar capture/restore, MO2 file-origin timestamp resolution, exact Vortex profile Redux write/read-back and manual-handoff warnings. Real Windows MO2/Vortex profile switches, actual Vortex synchronization to Morrowind.ini, NTFS timestamp ordering and launching each game remain release gates.
