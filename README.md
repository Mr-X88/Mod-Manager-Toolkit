# Mod Manager Toolkit

**Version 0.111** · Windows 10/11 · Python 3.12 recommended

Mod Manager Toolkit is an open-source toolkit for managing mod-manager setups. It supports profile transfer between Mod Organizer 2 (MO2) and Vortex, Collection export/import, backup and restore, cleanup, and Skyrim version management.

## Downloads

- **Ready-to-use Windows build:** [Latest portable Windows release](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases/latest/download/Mod-Manager-Toolkit-v0.111-Windows-x64.zip)
- **Complete source package:** [Source release](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases/latest/download/Mod-Manager-Toolkit-v0.111-source.zip)
- **All releases:** [GitHub Releases](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases)

The Windows release is a portable folder distributed as a ZIP. Extract the complete ZIP and start `Mod Manager Toolkit.exe`. Keep its supporting files in the same folder.

## Build it yourself

Requirements: Windows 10/11, Git, and Python 3.12.

```powershell
git clone https://github.com/Mr-X88/Mod-Manager-Toolkit.git
Set-Location Mod-Manager-Toolkit
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[direct-vortex]"
python .\Mod_Manager_Toolkit.pyw
```

Create a portable Windows build:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\build_windows.ps1 -PythonVersion 3.12
```

See [BUILDING.md](BUILDING.md). The Windows release workflow runs tests, creates the portable build, and publishes both source and Windows ZIP assets after the source package is added under [source/](source/).

## Features

- Transfer profiles and mod-manager data between Mod Organizer 2 and Vortex.
- Export and import Vortex Collections and portable Toolkit collection packages.
- Back up and restore manager state, with optional separate archives for installed mod files and downloads.
- Clean manager-managed mod data with preview and safety checks.
- Manage supported Skyrim game-version and patch workflows.

## License and modified versions

Mod Manager Toolkit is licensed under **GNU GPL-3.0-or-later**. The project also carries attribution and modified-version terms in [NOTICE.md](NOTICE.md).

You may use, build, share, modify, and redistribute the project. Anyone redistributing a modified version must clearly identify it as modified/unofficial, identify the modifier and relevant date, and preserve a working link to the original repository:

**Original project:** https://github.com/Mr-X88/Mod-Manager-Toolkit

See [FORKING.md](FORKING.md). Third-party packages and external tools retain their own licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Compatibility

The project was renamed from **MO2 ↔ Vortex Transfer Bridge**. Existing `.mvtb` and `.mvtbackup` data formats and legacy internal package identifiers are intentionally retained for compatibility with existing user data.

## Disclaimer

This is an independent community project. It is not affiliated with or endorsed by Nexus Mods, Mod Organizer 2, Vortex, or Bethesda. Keep independent backups of important mod-manager data before transferring or cleaning an installation.
