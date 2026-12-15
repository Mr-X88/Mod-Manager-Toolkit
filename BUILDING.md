# Building Mod Manager Toolkit on Windows

This document describes the supported Windows source-build process, the repository build scripts, and the GitHub Actions workflow.

For a beginner-friendly, one-line PowerShell command in German, see [BUILDING_SIMPLE_DE.md](BUILDING_SIMPLE_DE.md).

## 1. Build methods

There are two supported ways to build the portable Windows application:

1. **Build the latest GitHub source with the bootstrap script.** This is intended for users who want the current version without installing Git or manually extracting the repository. The one-line launcher downloads **build_latest.ps1**, which downloads the current source archive for the **main** branch and runs the project's **build_windows.ps1**.
2. **Build a local checkout.** Developers can clone the repository or download the source ZIP, then run **build_windows.ps1** from the project directory.

Both methods build from source on the user's Windows machine. They do not download the ready-made **Mod_Manager_Toolkit_v0.120.zip** release asset.

## 2. Requirements

- Windows 10 or Windows 11, 64-bit.
- Windows PowerShell 5.1 or PowerShell 7.
- Python 3.12 or 3.13, 64-bit.
- Python Launcher (**py.exe**), installed with Python.
- Internet access for the source archive and Python package installation.
- Git is optional. It is only needed for the clone workflow.

Install Python from [python.org/downloads/windows](https://www.python.org/downloads/windows/). During setup, include the Python Launcher. Open a new PowerShell window after installing Python.

The build script checks the installed Python versions using **py.exe -0p**. It prefers Python 3.12 and otherwise selects Python 3.13. The selected virtual environment is checked to ensure it is 64-bit.

## 3. One-line bootstrap (latest source)

The following is intentionally **one physical line**. Copy the complete line and paste it at the PowerShell prompt. It works regardless of the current directory, including **C:\Windows\System32**.

~~~powershell
$ErrorActionPreference='Stop'; Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $p=Join-Path $env:TEMP 'MMT-Build.ps1'; if(Test-Path -LiteralPath $p){Remove-Item -LiteralPath $p -Force}; Invoke-WebRequest -UseBasicParsing -Uri 'https://raw.githubusercontent.com/Mr-X88/Mod-Manager-Toolkit/main/build_latest.ps1' -OutFile $p -ErrorAction Stop; if(-not(Test-Path -LiteralPath $p -PathType Leaf)){throw 'Build helper download failed.'}; & $p
~~~

The command does the following:

1. Sets the execution policy to Bypass for this PowerShell process only. It does not change the machine-wide or user-wide policy.
2. Downloads the maintained **build_latest.ps1** file from this repository's **main** branch to the user's temporary directory.
3. Runs that saved script as a normal PowerShell file. It does not pipe downloaded text into Invoke-Expression.
4. The helper downloads the current **main** source ZIP from GitHub's codeload endpoint, extracts it to a unique temporary directory, and locates the project by its **pyproject.toml** and **build_windows.ps1** files.
5. It reads the application version from **src/mo2_vortex_bridge/version.py**, runs **build_windows.ps1**, and verifies that the expected EXE and ZIP exist.
6. On success, it deletes the temporary source tree and build virtual environment. On failure, it preserves the temporary directory and prints its path.

The helper downloads the branch archive directly. It does not parse a Git commit ID, so it is not affected by whether the repository uses SHA-1 or SHA-256 Git object IDs.

### Why the command is one line

A long multi-line script pasted into the interactive Windows PowerShell console can be executed in separate chunks when the console decides that a block is complete. This is especially confusing with constructs such as try/catch/finally. The user-facing command therefore stays on one physical line; the actual build logic is stored and versioned as a standalone **.ps1** file in the repository.

The **& $p** expression uses PowerShell's call operator to run the script at the path stored in **$p**. It is not a line-continuation character. The command contains no backticks and no continuation prompts. Visual wrapping caused by a narrow console window does not insert a newline into the copied command.

## 4. Build from a local source checkout

### Option A: clone the repository

~~~powershell
git clone https://github.com/Mr-X88/Mod-Manager-Toolkit.git
Set-Location .\Mod-Manager-Toolkit
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\build_windows.ps1
~~~

### Option B: use GitHub's source ZIP

Open the repository page, select **Code > Download ZIP**, extract the archive, and open PowerShell in the extracted project root. Confirm that these files exist:

~~~powershell
Test-Path .\pyproject.toml
Test-Path .\build_windows.ps1
~~~

Both commands should return **True**. Then run:

~~~powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\build_windows.ps1
~~~

You can explicitly select a Python version:

~~~powershell
.\build_windows.ps1 -PythonVersion 3.13
~~~

## 5. Build output

The build script resolves the actual Windows Downloads known folder, including redirected Downloads locations. For application version X.YZ, it creates:

- Application folder: **Downloads\Mod-Manager-Toolkit-vX.YZ-Windows-x64\Mod Manager Toolkit\**
- Portable archive: **Downloads\Mod-Manager-Toolkit-vX.YZ-Windows-x64.zip**

The archive contains the portable PyInstaller onedir application. It is not a source archive. The script prints the full paths after a successful build.

The build environment is isolated in **.build-venv**. PyInstaller temporary files are stored in **.build-temp** and removed after packaging. The bootstrap removes the complete temporary source tree after verifying the output.

## 6. What the build script installs and runs

The repository's **build_windows.ps1**:

- Creates or reuses **.build-venv**.
- Verifies that the environment uses the selected Python version and 64-bit architecture.
- Updates pip, setuptools, and wheel.
- Installs the application with the **direct-vortex** optional dependency group.
- Installs packages listed in **requirements-build.txt**.
- Runs PyInstaller in **onedir** mode with the application resources.
- Creates the portable ZIP in the Windows Downloads folder.

No administrator rights are normally required. An internet connection is required to install Python packages.

## 7. GitHub Actions Windows build

The repository workflow is stored at [**.github/workflows/build-windows.yml**](.github/workflows/build-windows.yml). It uses a GitHub-hosted Windows runner and:

- Runs for pushes and pull requests targeting **main**, and can be started manually with **workflow_dispatch**.
- Checks out the current repository revision.
- Sets up 64-bit Python 3.13.
- Parses the repository's PowerShell scripts to catch syntax errors.
- Installs application dependencies and runs the unit test suite.
- Builds the portable Windows application with the same **build_windows.ps1** used by local users.
- Uploads the generated ZIP as a GitHub Actions artifact.

The workflow does **not** create or overwrite a GitHub Release. To get the artifact, open the repository's **Actions** tab, open a successful **Windows build** run, and download its artifact. Artifacts are temporary CI outputs and expire according to the retention setting in the workflow; they are not permanent release assets.

The Windows workflow intentionally focuses on validating the PowerShell scripts and producing the portable application. It runs on **windows-latest**, verifies Python 3.13 x64, parses every repository PowerShell script, runs the same **build_windows.ps1** used by local users, checks that the EXE exists, verifies that the ZIP contains the EXE, and uploads the ZIP as a temporary GitHub Actions artifact.

The Python unit-test suite is not part of this packaging workflow. The existing suite contains platform-specific path assumptions that caused failures when run on the Windows-hosted runner; it should be addressed and tested in a separate cross-platform test workflow. The build workflow requests only **contents: read** and uses version-pinned GitHub-maintained actions. See the references below.

## 8. PowerShell script authoring and copy/paste rules

The project uses these rules for Windows PowerShell compatibility and reliable copy/paste:

- Keep the real build logic in repository **.ps1** files. Do not ask beginners to paste a multi-page script into an interactive terminal.
- Keep the beginner launcher to one physical line. Do not include **PS C:\...>** prompts inside code samples.
- Do not use a backtick at the end of a line to continue a command. Microsoft recommends natural PowerShell line breaks or parameter splatting because trailing spaces after a backtick can break the command.
- Break long commands at pipes, opening braces, parentheses, and brackets, or use splatting.
- Keep scripts compatible with Windows PowerShell 5.1 unless a feature explicitly requires PowerShell 7.
- Keep scripts ASCII-only when they must be downloaded and executed by Windows PowerShell 5.1 without a UTF-8 BOM. This avoids mojibake in string literals on systems using a legacy ANSI code page.
- Parse PowerShell files in CI before attempting the application build.
- Use explicit error handling and check native command exit codes immediately after the native command. Do not use a stale **$LASTEXITCODE** after invoking another PowerShell script.

The Git attributes set repository text files to normalized line endings. The one-line beginner launcher avoids any need to copy the contents of a multi-line PowerShell script out of Markdown.

## 9. Troubleshooting

**Python Launcher not found**

Re-run the Python installer and enable the Python Launcher option. Open a new PowerShell window after installation. Python 3.12 or 3.13, 64-bit, is required.

**No supported Python version found**

Check the launcher output:

~~~powershell
py.exe -0p
~~~

Install Python 3.12 or 3.13, 64-bit, if neither is listed.

**The download fails**

Check the internet connection, VPN, proxy, firewall, and access to **github.com**, **raw.githubusercontent.com**, and **codeload.github.com**.

**The build fails**

The bootstrap prints the path to its temporary source directory. Keep that folder and its output when reporting a problem. The original source is preserved there for troubleshooting.

**PowerShell says scripts are disabled**

Use the one-line launcher above. It sets Bypass only for the current PowerShell process. For a manually extracted repository, run **Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass** in the same PowerShell window before starting the build.

## 10. References

- [GitHub Actions: choosing a runner](https://docs.github.com/en/actions/how-tos/write-workflows/choose-where-workflows-run/choose-the-runner-for-a-job)
- [GitHub Actions: building and testing Python](https://docs.github.com/en/actions/tutorials/build-and-test-code/python)
- [GitHub Actions: workflow syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax)
- [GitHub Actions: secure use and action pinning](https://docs.github.com/en/actions/reference/security/secure-use)
- [GitHub Actions: upload-artifact](https://github.com/actions/upload-artifact)
- [Microsoft PowerShell style guide](https://learn.microsoft.com/en-us/powershell/scripting/community/contributing/powershell-style-guide)
- [Microsoft PSScriptAnalyzer](https://learn.microsoft.com/en-us/powershell/utility-modules/psscriptanalyzer/overview)
- [Microsoft: avoiding Invoke-Expression](https://learn.microsoft.com/en-us/powershell/scripting/learn/deep-dives/avoid-using-invoke-expression)
