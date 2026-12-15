# Building Mod Manager Toolkit from the GitHub repository

The complete Mod Manager Toolkit v0.120 application source is stored directly in the repository root. You can build from either a Git clone or the ZIP downloaded using Code > Download ZIP.

## Requirements

- Windows 10 or Windows 11
- Python 3.12, 64-bit
- PowerShell 5.1 or later
- Internet access to install Python dependencies

## Get the source

Either clone the repository:

    git clone https://github.com/Mr-X88/Mod-Manager-Toolkit.git
    cd Mod-Manager-Toolkit

Or use Code > Download ZIP, extract the archive, and open PowerShell in the extracted project directory.

## Install and run from source

    py -3.12 -m venv .venv
    .\.venv\Scripts\Activate.ps1
    python -m pip install --upgrade pip setuptools wheel
    python -m pip install -e ".[direct-vortex]"
    python .\Mod_Manager_Toolkit.pyw

## Build the portable Windows package

    Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
    .\build_windows.ps1 -PythonVersion 3.12

The script creates the portable one-folder application with PyInstaller and packages it as:

    dist\Mod-Manager-Toolkit-v0.120-Windows-x64.zip

## Run the tests

    python -m unittest discover -s tests -v

Build output, virtual environments, Python bytecode and test caches are excluded from the repository. See the project README and LICENSE/NOTICE files for feature, license and attribution details.
