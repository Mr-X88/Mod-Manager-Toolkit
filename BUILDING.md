# Building Mod Manager Toolkit on Windows

## Requirements

- Windows 10 or Windows 11
- Python 3.12 or 3.13, 64-bit (3.13 recommended)
- PowerShell 5.1 or later
- Git (to clone the repository)

## Run from source

```powershell
git clone https://github.com/Mr-X88/Mod-Manager-Toolkit.git
Set-Location Mod-Manager-Toolkit
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[direct-vortex]"
python .\Mod_Manager_Toolkit.pyw
```

The `direct-vortex` extra enables direct Vortex LevelDB access where a compatible `plyvel-next` wheel is available. Python 3.12 is also supported.

## Create a portable Windows build

From the project root: 

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\build_windows.ps1 -PythonVersion 3.13
```

The script creates or reuses an isolated `.build-venv`, installs the application and PyInstaller dependencies, runs PyInstaller in one-folder mode, copies the required data and license notices, and creates a versioned ZIP under `dist`. For this source version the expected archive is:

`dist\Mod-Manager-Toolkit-v0.152-Windows-x64.zip`

The portable build is a ZIP containing the application executable and its supporting files. Extract the complete folder before running the executable. Test it on a clean Windows machine before publishing it.

## Build the clean source package

```powershell
python .\tools\build_release_packages.py --output-dir .\dist
```

This creates `Mod_Manager_Toolkit_v<version>_source.zip` and a matching `.sha256` file. The package uses an explicit project allowlist. It includes the application source, language catalogs, documentation, tests, build files and the localization worklists needed by development checks. It excludes generated audit reports, caches, virtual environments and build output.

## Run focused regression tests

```powershell
python -m pip install -e ".[direct-vortex]"
python -m unittest -v tests.test_release_packaging tests.test_project_layout tests.test_localization tests.test_cleanup_ui_layout tests.test_requires_recommends_warning_label tests.test_manager_close_prompt
```

The GitHub Windows build workflow runs these regression areas plus the localization-worklist integrity checks before creating the portable application. The broader test suite can also be run with `python -m unittest discover -s tests -v`; some localization-completeness assertions may report untranslated catalog entries that are tracked separately in the localization audit.

## Audit translations

Run the localization audit from the project root:

```powershell
$env:PYTHONPATH = "src"
python .\scripts\audit_localizations.py
```

The audit discovers static translation keys and content-addressed worker messages directly from the Python source. It checks every locale for missing active keys, unchanged English text, placeholder mismatches, invalid format strings, duplicate JSON keys, invalid JSON, and translation keys outside the `translations` object. Use `--strict` in a release check; it returns a non-zero exit code until every active UI string is translated. Use `--json` to print the detailed report or `--full-catalog` to include unused legacy catalog entries in the completeness check.

The audit worklists are stored in `localization/worklists/`. Generated audit snapshots and development reports belong in `reports/localization/`; they are not application runtime data.

## Automated GitHub workflows

- `.github/workflows/build-windows.yml` runs focused regression tests, validates the PowerShell build script and builds the portable Windows application on pushes, pull requests and manual dispatch.
- `.github/workflows/release.yml` builds the deterministic source ZIP and portable Windows ZIP, calculates SHA-256 sidecars, and creates or updates the release matching `vAPP_VERSION`. It runs for version tags (`v*`) or a manual dispatch.

Update `APP_VERSION` in `src/mo2_vortex_bridge/version.py` before creating a subsequent release.
