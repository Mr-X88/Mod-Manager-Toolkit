# Testing MMT with an AI client (MCP)

`mo2_vortex_bridge.mcp_server` lets an MCP client such as Claude start MMT runs without the window. It uses the same
worker functions as the GUI and needs no additional package.

## What the client receives

- `mmt_run` returns only the finished `summary.log` (at most about 6,000 characters) and the names and sizes of the
  other logs. There are no progress messages. Repeated warnings are shown twice and then counted; errors are all kept.
- `mmt_result` waits for a run that takes longer than 50 seconds, or repeats an earlier summary.
- `mmt_read_log` reads part of another log, by search text or line number (at most 200 lines or 8,000 characters).
  `result.json` in the run folder holds the complete technical result.
- `mmt_cancel` cancels the run; MMT rolls the target back.

## Setup

1. Create a folder only for tests, for example `D:\MMT-Test`.
2. Put **copies** of a small MO2 instance and/or a separate Vortex `--user-data` folder into it.
3. Close MO2 and Vortex. MMT refuses a run while they are open.
4. Register the server, for example in Claude Code:

```powershell
claude mcp add mmt -e PYTHONPATH="C:\path\to\Mod-Manager-Toolkit\src" -- python -m mo2_vortex_bridge.mcp_server --test-root "D:\MMT-Test"
```

Vortex databases need the package `plyvel-next`. Start MMT once normally so that it can install it; a test run never
downloads it.

## Safety limits

- Source and target must be inside the test root. This also applies to the folders configured in them: the Vortex
  staging and download folders and the MO2 mods, profiles, downloads and overwrite folders. A copied Vortex database
  often still points to the real staging folder; such a run is refused. A Collection file may be anywhere.
- Save games, game settings, Root Injector and the Archive File Installer are not available, because they use the real
  game folder or start the real mod managers.
- Existing profiles and Collections are replaced only with `overwrite: true`.
- As in the GUI, MMT asks the public Nexus Mods interface for file details of the mod IDs in the test profile. A test run
  is therefore not offline.
- `logs`, `backups`, `home` (redirected user folders) and `mcp` are created in the test root. Test logs are not deleted
  automatically.

The server does not check that Vortex can deploy the result. Do that once in Vortex itself.
