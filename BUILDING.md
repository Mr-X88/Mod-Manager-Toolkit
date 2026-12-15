# Building Mod Manager Toolkit from the GitHub repository

The complete Mod Manager Toolkit v0.120 application source is stored directly in the repository root. You can build from either a Git clone or the ZIP downloaded using **Code > Download ZIP**.

## Requirements

- Windows 10 or Windows 11
- Python 3.12 or 3.13, 64-bit
- PowerShell 5.1 or later
- Internet access to install Python dependencies

The build script automatically selects Python 3.12 if installed; otherwise it selects Python 3.13. You can also explicitly select either version.

## Get the source

Either clone the repository:

```powershell
git clone https://github.com/Mr-X88/Mod-Manager-Toolkit.git
Set-Location .\Mod-Manager-Toolkit
```

Or use **Code > Download ZIP**, extract the archive, and open PowerShell in the extracted `Mod-Manager-Toolkit-main` folder.

**Important:** Build commands must be run from the project directory, not from `C:\Windows\System32`. Verify that PowerShell is in the correct directory:

```powershell
Get-Location
Test-Path .\pyproject.toml
Test-Path .\build_windows.ps1
```

Both `Test-Path` commands must return `True`.

## Build the portable Windows package

No manual virtual-environment creation or dependency installation is needed for the build. The project build script creates its own isolated `.build-venv`, installs the required dependencies and creates the portable package.

Run from the extracted project directory:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\build_windows.ps1
```

To select a specific Python version explicitly:

```powershell
.\build_windows.ps1 -PythonVersion 3.13
```

Or use Python 3.12:

```powershell
.\build_windows.ps1 -PythonVersion 3.12
```

The build script detects the Windows Downloads known folder (including a redirected Downloads location) and saves both outputs there. For version 0.120, the results are:

- Portable application folder: `Downloads\Mod-Manager-Toolkit-v0.120-Windows-x64\Mod Manager Toolkit\`
- Portable ZIP package: `Downloads\Mod-Manager-Toolkit-v0.120-Windows-x64.zip`

The version number in both names is read automatically from the application source. When the build succeeds, PowerShell prints the full paths to the build folder, ZIP archive, and Downloads folder.

## Run the application from source (optional)

This is separate from building the portable package. For Python 3.13:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip setuptools wheel
python -m pip install -e ".[direct-vortex]"
python .\Mod_Manager_Toolkit.pyw
```

For Python 3.12, replace `3.13` with `3.12`.

## Run the tests (optional)

With the source environment activated:

```powershell
python -m unittest discover -s tests -v
```

Build output, virtual environments, Python bytecode and test caches are excluded from the repository. See the project README and LICENSE/NOTICE files for feature, license and attribution details.
