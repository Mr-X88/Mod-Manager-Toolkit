# Building Mod Manager Toolkit on Windows

## Current repository status

The GitHub repository currently contains the project documentation and release automation. The complete application source archive `source/Mod_Manager_Toolkit_v0.113_source.zip` has not yet been added, so this repository checkout alone cannot currently build the application.

Once the verified v0.113 source archive is committed under `source/`, the Windows release workflow will extract it, install dependencies, run the tests, build the portable package, and publish both ZIP assets as a GitHub Release.

## Requirements

- Windows 10 or Windows 11
- Python 3.12 (64-bit recommended)
- PowerShell 5.1 or later
- Git

## Build locally from the complete source archive

Extract the complete source archive and open PowerShell in the extracted project root:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip setuptools wheel
python -m pip install -e ".[direct-vortex]"
python .\Mod_Manager_Toolkit.pyw
```

Create the portable Windows build:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\build_windows.ps1 -PythonVersion 3.12
```

The build script creates an isolated build environment, installs the application and build dependencies, runs PyInstaller in one-folder mode, copies required data and license notices, and creates:

`dist\Mod-Manager-Toolkit-v0.113-Windows-x64.zip`

Extract the complete folder before running the executable.

## Run tests

```powershell
python -m unittest discover -s tests -v
```

## Automated GitHub release

The workflow at `.github/workflows/windows-release.yml` runs when `source/Mod_Manager_Toolkit_v0.113_source.zip` is added to the `main` branch, or by manual dispatch. It extracts the source archive, installs Python 3.12, runs the test suite, creates the portable Windows build, and publishes these assets:

- `Mod-Manager-Toolkit-v0.113-Windows-x64.zip`
- `Mod-Manager-Toolkit-v0.113-source.zip`

It uses the repository-scoped `GITHUB_TOKEN` with `contents: write` permission. A release is created only after the workflow has successfully built and tested the assets.
