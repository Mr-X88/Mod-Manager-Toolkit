# Building and changing Mod Manager Toolkit

## Requirements

- Windows 10 or Windows 11
- Python 3.13 or 3.12, 64-bit, from https://www.python.org/

## The four packages

| Package | File in `dist` | Content |
|---|---|---|
| Source | `Mod_Manager_Toolkit_v<version>_Source.zip` | The program with its language files, `README.md`, `CHANGELOG.md` and `LICENSE.txt`. Nothing else. |
| Single-File | `Mod_Manager_Toolkit_v<version>_Single-File.pyw` | The same program in one readable file. Needs Python. |
| Developer | `Mod_Manager_Toolkit_v<version>_Developer.zip` | The complete project: program, tests, build files, translation worklists. The documents of `docs` are only on GitHub. |
| Standalone | `Mod_Manager_Toolkit_v<version>_Standalone.exe` | The whole program in one file. Runs without Python. |

Each file gets a `.sha256` file with its checksum.

`build.py` does the work. `build.cmd` and `build.ps1` look for a suitable Python and start it, so the three ways give the same result:

```powershell
python build.py all
```

```bat
.\build.cmd all
```

```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1 all
```

Instead of `all`, name one package: `source`, `single`, `developer` or `standalone`. `--output <folder>` chooses another target folder.

Windows blocks PowerShell scripts by default. `-ExecutionPolicy Bypass` allows only this one start and changes no setting. If scripts are already allowed, `.\build.ps1 all` is enough.

Source, Single-File and Developer need nothing but Python, and the same files always give the same package. The lists at the top of `build.py` name the files and folders that go into a package. Anything else stays out. The build adds the text of `NOTICE.md` to the end of `LICENSE.txt`, because these notices belong into every package.

## The Single-File package

`single` puts `Mod_Manager_Toolkit.pyw`, all files of `src` and `languages`, the license and the notices into one `.pyw` file. The files are in it as readable comment lines:

```text
#@file mo2_vortex_bridge/version.py
#|APP_NAME = "Mod Manager Toolkit"
```

The short loader at the top, `scripts/single_file_loader.py`, hands a file to Python when the program asks for it. The program is not unpacked. Only the icon is encoded, and it is a temporary file for a moment because Windows cannot read it otherwise. Change the normal source files and build again instead of editing the finished file.

## The Standalone App

`standalone` creates the folder `.build-venv`, downloads `plyvel-next` and the fixed PyInstaller version of `requirements-build.txt` into it, and packs the program. Your normal Python stays unchanged. Then the `.exe` has to pass its self-test: it loads every module, the language files and the database module and opens the main window. You can repeat this test:

```powershell
.\Mod_Manager_Toolkit_v0.200_Standalone.exe --self-test result.json
```

Logs, backups, exports and editable lists are stored beside the `.exe`. If Windows does not allow writing there, they are stored in `%LOCALAPPDATA%\Mod Manager Toolkit`.

### Virus scanners

Scanners often report small programs made with PyInstaller by mistake, because harmful programs use it as well. The build avoids what makes this more likely:

- no compression with UPX,
- a product name, version and icon in the file,
- no request for administrator rights,
- no parts of Python that MMT does not need,
- with `--compile-bootloader`, a start program that is compiled during the build. The ready-made one of PyInstaller is known to scanners from other programs. This needs the Visual Studio Build Tools; the releases on GitHub are built this way.

This lowers the risk but cannot rule out a false alarm. A code-signing certificate helps most. If a scanner reports a release, send the file to its maker as a false positive, for Microsoft at https://www.microsoft.com/wdsi/filesubmission.

Nexus Mods may hold back an upload with an `.exe`, a similar file type or an archive inside an archive until it has been checked. The Source package contains no `.exe`, no `.cmd` or `.ps1` file and no nested archive. Its start file `Mod_Manager_Toolkit.pyw` is a readable Python file.

## Contribute

Bug reports and improvement suggestions are welcome through the repository's GitHub Issues.

For code changes:

1. Fork the repository and create a topic branch.
2. Keep changes focused and include regression tests for behavior changes.
3. Run all tests with `python .\tests\run_all_tests.py` on Windows (needs `python -m pip install pytest`).
4. Describe the change in [CHANGELOG.md](CHANGELOG.md).
5. Build the program with `python build.py standalone` where possible. The build tests the finished `.exe` itself.
6. Preserve the GPL license and the attribution/modified-version notice.

For changes distributed from a fork, follow [NOTICE.md](NOTICE.md#how-to-publish-a-modified-version).

## Work on the program

```powershell
git clone https://github.com/Mr-X88/Mod-Manager-Toolkit.git
Set-Location Mod-Manager-Toolkit
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[direct-vortex,test]"
.\.venv\Scripts\python.exe .\Mod_Manager_Toolkit.pyw
```

The pictures in `docs/images` show an invented demo setup. Do not add pictures with real user names, paths or mod lists.

## Run focused regression tests

```powershell
python -m pip install -e ".[direct-vortex]"
python -m unittest -v tests.test_release_packaging tests.test_project_layout tests.test_localization tests.test_cleanup_ui_layout tests.test_requires_recommends_warning_label tests.test_manager_close_prompt
```

The GitHub workflows run these tests and the localization-worklist checks before they build the packages.

## Run all tests

```powershell
python -m pip install -e ".[direct-vortex,test]"
python .\tests\run_all_tests.py
```

The script runs every test file in its own process, several at a time, and shows the result: passed, failed and skipped tests, the reason of every failure and the duration. The same text is saved as `reports/tests/latest.txt`. The exit code is 0 only if no test failed. Give names to run only some files, for example `python .\tests\run_all_tests.py cleanup fomod`.

The tests get an empty user folder of their own. They do not read or change your MO2 and Vortex data. `python -m unittest discover` is not enough: it finds only the tests that are written as `unittest` classes.

## Audit translations

Run the localization audit from the project root:

```powershell
$env:PYTHONPATH = "src"
python .\scripts\audit_localizations.py
```

The audit discovers static translation keys and content-addressed worker messages directly from the Python source. It checks every locale for missing active keys, unchanged English text, placeholder mismatches, invalid format strings, duplicate JSON keys, invalid JSON, and translation keys outside the `translations` object. Use `--strict` in a release check; it returns a non-zero exit code until every active UI string is translated. Use `--json` to print the detailed report or `--full-catalog` to include unused legacy catalog entries in the completeness check.

The audit worklists are stored in `localization/worklists/`. Generated audit snapshots and development reports belong in `reports/localization/`; they are not application runtime data.

## Automated GitHub workflows

- `.github/workflows/build.yml` runs on pushes to `main`, pull requests and by hand. It tests the program, builds Source and Single-File with Python, Developer with `build.cmd` and Standalone with `build.ps1`, and keeps the files for download at the run.
- `.github/workflows/release.yml` does the same for version tags (`v*`) or by hand and publishes the files as a release. The tag must be `v` and `APP_VERSION`.

Before a release, change `APP_VERSION` in `src/mo2_vortex_bridge/version.py` and the version in `README.md`, and describe the changes in `CHANGELOG.md`.
