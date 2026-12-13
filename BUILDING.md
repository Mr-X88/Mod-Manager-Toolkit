# Building Mod Manager Toolkit on Windows

## Requirements

- Windows 10 or Windows 11
- Python 3.12 (64-bit recommended)
- PowerShell 5.1 or later
- Git

## Run from source

```powershell
git clone https://github.com/Mr-X88/Mod-Manager-Toolkit.git
Set-Location Mod-Manager-Toolkit
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[direct-vortex]"
python .\Mod_Manager_Toolkit.pyw
```

The `direct-vortex` extra enables direct Vortex LevelDB access where a compatible `plyvel-next` wheel is available.

## Create a portable Windows build

From the project root:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\build_windows.ps1 -PythonVersion 3.12
```

The script creates an isolated build environment, installs the application and build dependencies, runs PyInstaller in one-folder mode, copies the required data and license notices, and creates:

`dist\Mod-Manager-Toolkit-v0.111-Windows-x64.zip`

Extract the complete folder before running the executable.

## Run tests

```powershell
python -m pip install -e ".[direct-vortex]"
python -m unittest discover -s tests -v
```

## Automated GitHub release

The workflow at `.github/workflows/windows-release.yml` runs when the source archive is added under `source/`, or by manual dispatch. It extracts the source package, installs Python 3.12, runs the test suite, creates the portable Windows build, and publishes both the Windows ZIP and source ZIP to GitHub Releases. It uses the repository-scoped `GITHUB_TOKEN` with `contents: write` permission.

The workflow is ready for version 0.111. After publishing, update the version, source archive name, download links, and release tag together for subsequent releases.
