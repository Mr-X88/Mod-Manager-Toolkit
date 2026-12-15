# Building Mod Manager Toolkit from the GitHub repository

The complete Mod Manager Toolkit v0.120 application source is stored directly in the repository root. You can build from either a Git clone or the ZIP downloaded using **Code > Download ZIP**.

## Requirements

- Windows 10 or Windows 11
- Python 3.12 or 3.13, 64-bit (Python 3.12 remains the release-workflow baseline; 3.13 is supported for local builds)
- PowerShell 5.1 or later
- Internet access to install Python dependencies

## Get the source

Either clone the repository and enter the project folder:

```powershell
git clone https://github.com/Mr-X88/Mod-Manager-Toolkit.git
Set-Location .\Mod-Manager-Toolkit
```

Or use **Code > Download ZIP**, extract the archive, and open PowerShell in the extracted `Mod-Manager-Toolkit-main` folder.

**Important:** Do not run the project build commands from `C:\Windows\System32`. First change to the extracted project directory. Verify that you are in the right folder:

```powershell
Get-Location
Test-Path .\pyproject.toml
Test-Path .\build_windows.ps1
```

Both `Test-Path` commands should return `True`.

## Install and run from source

Use the Python version that is installed. For Python 3.13:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip setuptools wheel
python -m pip install -e ".[direct-vortex]"
python .\Mod_Manager_Toolkit.pyw
```

For Python 3.12, replace `3.13` with `3.12` in the first command.

## Build the portable Windows package

For Python 3.13:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\build_windows.ps1 -PythonVersion 3.13
```

For Python 3.12, use `-PythonVersion 3.12`.

The script creates the portable one-folder application with PyInstaller and packages it as:

`dist\Mod-Manager-Toolkit-v0.120-Windows-x64.zip`

## Run the tests

```powershell
python -m unittest discover -s tests -v
```

Build output, virtual environments, Python bytecode and test caches are excluded from the repository. See the project README and LICENSE/NOTICE files for feature, license and attribution details.

## Run the standalone build helper

A separate PowerShell helper can download the current GitHub `main` branch, detect an installed supported Python runtime, build the application, and copy the resulting ZIP to the Windows Downloads folder. Unlike the project-local build command, the helper can be started from any working directory, including `C:\Windows\System32`.
