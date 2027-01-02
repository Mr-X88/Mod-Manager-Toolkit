<p align="center"><img src="docs/images/banner.jpg" alt="Mod Manager Toolkit: Transfer, Backup, Organize, Maintain" width="820"></p>

# Mod Manager Toolkit

**Version 0.200** · Windows 10/11 · free and open source (GPL-3.0-or-later)

Mod Manager Toolkit (MMT) is a companion for **Mod Organizer 2 (MO2)** and **Vortex**. It moves complete mod profiles between the two managers, exports and imports Collections and Wabbajack lists, makes backups, cleans up, and switches the version of **Skyrim Special Edition**.

MMT does not replace MO2 or Vortex, and it installs no plugin or extension into them.

[Download](#download) · [What it can do](#what-it-can-do) · [Games](#games) · [Good to know](#good-to-know) · [Build it yourself](#build-it-yourself) · [Changelog](CHANGELOG.md)

## Download

All files are on the [Releases page](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases).

| Package | For whom | Start |
|---|---|---|
| `..._Standalone.exe` | Everyone. One file, no Python needed. | Put it into a folder of its own and double-click it. |
| `..._Source.zip` | You have Python and want to see what runs. | Unpack it and double-click `Mod_Manager_Toolkit.pyw`. |
| `..._Single-File.pyw` | You have Python and want the whole program in one readable file. | Put it into a folder of its own and double-click it. |
| `..._Developer.zip` | You want to change MMT. Contains tests and tools. | See [BUILDING.md](BUILDING.md). |

MMT stores its logs, backups and exports in its own folder. Every file has a `.sha256` file to check the download.

**If a virus scanner reports the `.exe`:** programs that are packed into one file are sometimes reported by mistake, above all when they are new and have no paid signature. Compare the checksum, or use the Source or Single-File package, which contain readable Python code instead of an `.exe`. Download MMT only from this page.

## What it can do

### Transfer profiles between MO2 and Vortex

![Profile Transfer](docs/images/profile-transfer.png)

Choose a source profile, and MMT builds the same profile in the other manager. MO2 → Vortex, Vortex → MO2, and from one instance to another of the same manager all work.

- **Mods:** names, versions, archives, Nexus IDs, web pages, categories, mod types, and whether a mod is enabled.
- **Order:** MO2 priorities and separators become Vortex before/after rules, and the other way round.
- **Plugins:** active plugins and load order, in the format of each game.
- **FOMOD choices:** they are transferred, and worked out from the installed files if they are missing. MMT does not guess: what stays unclear is reported.
- **Profile data:** game settings (INI), saves and LOOT rules, if the profile has them.
- **Mod files:** copied between the managers, or installed from their archives by the **Archive file Installer**. It lists missing archives with their web pages and recognizes finished downloads.
- **Mod matching:** you decide by which data a mod is recognized as the same one.
- **Tools:** known modding tools are entered as programs in the target manager.

A transfer creates a new profile, by default after a backup. Your other profiles stay as they are.

### Collections

![Collections](docs/images/collections.png)

- **Export** an MO2 profile, a Vortex profile or a Vortex Collection to a readable JSON file, if you like with the mod files in a separate `.mods.zip`.
- **Import** it as an MO2 profile, a Vortex profile or a **native Vortex Collection** with its rules. Vortex can then fetch missing mods of the Collection itself.
- Vortex `collection.json` files are supported, too, also inside a ZIP or 7z archive.

### Wabbajack lists

![Wabbajack](docs/images/wabbajack.png)

Browse the public catalogue and import a list into MO2, Vortex or a native Vortex Collection. MMT uses archives and mods that you already have and lists the other downloads with their pages. It can also export the data of a list as JSON without downloading its mods.

### Backup and restore

![Backup and Restore](docs/images/backup-restore.png)

Save the state of MO2 or Vortex in one `.mvtbackup` file. Installed mods and download archives are optional and go into a separate ZIP. When restoring, you choose what comes back.

### Skyrim Special Edition versions

![Skyrim versions](docs/images/skyrim-versions.png)

Recognize the installed version and switch to another one: complete Steam builds through [Reliquary](https://github.com/halgari/reliquary), or matching SSEVSS patches for Steam and GOG. Only files that fit your version and store are offered, and replaced files can be backed up. See [the details](docs/SKYRIM_VERSION_MANAGER.md).

### Delete and clean

![Delete and Clean](docs/images/delete-and-clean.png)

Remove mods that no profile uses, archives of mods that are not installed, a complete game category, or leftovers in the game folder. A preview shows first what stays and what goes. MMT checks other instances that share the same download folder, and [a protection list](docs/GAME_FOLDER_PROTECTION.md) keeps the files of the game.

### After every run

MMT shows a summary with warnings, errors and **User Notifications**: things you should know or do next, such as deploying the mods in Vortex. The complete log is saved.

The program is available in **20 languages**. Some texts are still in English. [Help with translations is welcome](BUILDING.md#contribute).

## Games

![Overview](docs/images/overview.png)

- **The Elder Scrolls:** Morrowind, Oblivion, Skyrim, Skyrim Special Edition, Skyrim VR, The Elder Scrolls Online
- **Fallout:** Fallout 3, New Vegas, Fallout 4, Fallout 4 VR
- **Other games:** Starfield, Cyberpunk 2077, Enderal (both editions), Dragon Age: Origins, Darkest Dungeon, Dark Souls, Divinity: Original Sin 2, Kerbal Space Program, Kingdom Come: Deliverance, Mount & Blade II: Bannerlord, No Man's Sky, Stardew Valley, The Witcher 3, Valheim

MMT knows these games in both managers. Not every function works for every game: plugins, saves and settings depend on the game and on its extension in MO2 or Vortex. The version manager is only for Skyrim Special Edition.

## Good to know

- Close MO2 and Vortex before MMT writes to them. MMT asks you if one is still running.
- After a transfer to Vortex, choose the new profile there and deploy the mods. MMT leaves this step to Vortex.
- MMT can only transfer what is there. It cannot restore lost mod files or unknown data, and it names settings that the other manager does not have.
- MMT reads and writes the Vortex database directly. This is faster, but it is not an official interface of Vortex. The command line of Vortex can be used instead.
- 7-Zip is needed for 7z and RAR archives.
- The Source and Single-File packages need Python 3.12 to 3.14 (64-bit). At the first start MMT installs `plyvel-next`, which reads the Vortex database.

### Privacy and Nexus Mods

- MMT collects no usage data and uploads nothing. Logs stay on your PC.
- It asks for no Nexus account and no API key. Pages on Nexus Mods open in your normal browser, where you download yourself.
- MMT asks the public Nexus interface in two cases: for the requirements and file lists of your mods when an MO2 profile is transferred or exported with **Dependencies** selected (this is the default), and for the file list of archives that a Wabbajack list needs. It sends only the game and public mod and file numbers.
- Other functions that go online: the first start of the Source and Single-File packages (`plyvel-next`), Wabbajack lists with their files that need no account, and the Skyrim version switcher (Reliquary, or an address that you enter).
- Mod files are meant for your own PC. Share them only if their authors allow it.

More in the [policy review](docs/POLICY_COMPLIANCE.md).

## Build it yourself

You need Windows and Python 3.13 or 3.12 (64-bit) from https://www.python.org/. Every box below has a copy button at its right edge. Copy one command, paste it and press Enter.

### Download and build everything with one command

It saves the project in your **Downloads** folder and builds all four packages. The finished files are then in `Downloads\Mod-Manager-Toolkit-main\dist`. Choose **one** of the two:

Command Prompt (CMD):

```bat
cd /d "%USERPROFILE%\Downloads" && curl.exe -L -o MMT.zip https://github.com/Mr-X88/Mod-Manager-Toolkit/archive/refs/heads/main.zip && tar -xf MMT.zip && cd Mod-Manager-Toolkit-main && .\build.cmd all
```

PowerShell:

```powershell
cd "$env:USERPROFILE\Downloads"; curl.exe -L -o MMT.zip https://github.com/Mr-X88/Mod-Manager-Toolkit/archive/refs/heads/main.zip; tar -xf MMT.zip; cd Mod-Manager-Toolkit-main; powershell -ExecutionPolicy Bypass -File .\build.ps1 all
```

### If you already have the project

Open the Command Prompt or PowerShell in the project folder. Python, CMD and PowerShell give the same result, so **one** command is enough.

**All four packages**

Python:

```text
python build.py all
```

Command Prompt (CMD):

```bat
.\build.cmd all
```

PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1 all
```

<details>
<summary><b>Only Source</b> (the program for people who have Python)</summary>

Python:

```text
python build.py source
```

Command Prompt (CMD):

```bat
.\build.cmd source
```

PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1 source
```

</details>

<details>
<summary><b>Only Single-File</b> (one readable .pyw file with the whole program)</summary>

Python:

```text
python build.py single
```

Command Prompt (CMD):

```bat
.\build.cmd single
```

PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1 single
```

</details>

<details>
<summary><b>Only Developer</b> (the complete project with tests)</summary>

Python:

```text
python build.py developer
```

Command Prompt (CMD):

```bat
.\build.cmd developer
```

PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1 developer
```

</details>

<details>
<summary><b>Only Standalone</b> (one .exe file, no Python needed to run it)</summary>

Python:

```text
python build.py standalone
```

Command Prompt (CMD):

```bat
.\build.cmd standalone
```

PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1 standalone
```

</details>

The finished files are in the folder `dist`. `standalone` and `all` download PyInstaller and `plyvel-next` into the project folder; your Python stays unchanged. Details, tests and releases are in [BUILDING.md](BUILDING.md).

There is also an [MCP server for automated tests](docs/MCP_TESTING.md), and the [feature overview](docs/FEATURES.md) leads to the technical documents.

## License

GNU GPL-3.0-or-later, with the additional terms in [NOTICE.md](NOTICE.md). You may use, change and share MMT. A changed version must be marked as modified and unofficial, name who changed it and when, and link to the original project: https://github.com/Mr-X88/Mod-Manager-Toolkit. NOTICE.md also names the programs of others that MMT uses. The full license is in [LICENSE.txt](LICENSE.txt).

MMT is an independent community project. It is not affiliated with or endorsed by Nexus Mods, Mod Organizer 2, Vortex, Wabbajack, Bethesda, Steam or GOG. Product names belong to their owners.