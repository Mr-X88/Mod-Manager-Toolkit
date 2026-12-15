# Building Mod Manager Toolkit on Windows

This guide documents two separate local packaging workflows. The Windows application build creates a runnable application folder (including the EXE) and a portable ZIP containing that application. The source-package workflow creates a source-only ZIP with project files, tests, documentation and resources; it does not create an EXE or bundle a Python runtime.

## 1. Build methods and outputs

There are three ways to start a local source build:

1. **One-line .pyw bootstrap (recommended for most users).** The one-line PowerShell command downloads the Mod_Manager_Toolkit.pyw entry point and starts its build-bootstrap mode. It detects installed Python versions, lets you select Python 3.12 or 3.13 (64-bit), downloads the current source, and runs the normal project build script.
2. **Build a local checkout.** Clone the repository or download its source ZIP, then run build_windows.ps1 from the project directory.
3. **Run the latest-source PowerShell helper.** build_latest.ps1 remains available for users who prefer a PowerShell-only helper. It downloads the current main source and delegates to build_windows.ps1.

All methods build from source on the user's Windows machine. They do not use or download the ready-made GitHub Release ZIP as the build input.

A successful build creates **both** of these outputs in the Windows Downloads folder:

- **Runnable application folder:** Mod-Manager-Toolkit-vX.YZ-Windows-x64\Mod Manager Toolkit\, including Mod Manager Toolkit.exe and its bundled runtime/resources.
- **Portable ZIP archive:** Mod-Manager-Toolkit-vX.YZ-Windows-x64.zip, containing the same runnable application folder.

The .pyw file is the Python source entry point used by PyInstaller. It is not a replacement for the Python interpreter and is not the final portable executable. The portable EXE and ZIP are generated locally from the source.

## 2. Requirements

- Windows 10 or Windows 11, 64-bit.
- Windows PowerShell 5.1 or PowerShell 7.
- Python 3.12 or 3.13, 64-bit.
- The standard Python installation components, including Tcl/Tk, for the graphical .pyw bootstrap.
- Internet access for the source archive and Python package installation.
- Git is optional. It is only needed for the clone workflow.
- **Python Launcher (py.exe) is optional and is not required.**

Install Python from [python.org/downloads/windows](https://www.python.org/downloads/windows/). The standard installer includes Tcl/Tk; keep that feature selected so the .pyw bootstrap can display the Python selection window. The bootstrap finds registered Python installations and common install locations; Python does not have to be selected through py.exe.

The supported build runtimes are Python 3.12 and 3.13, both 64-bit. When more than one supported installation is found, the .pyw bootstrap shows their version and full path and lets you choose which one to use. It prefers Python 3.13 in the initial selection but does not silently force that choice.

## 3. One-line bootstrap (recommended)

The following is intentionally **one physical line**. Copy the complete line and paste it at the PowerShell prompt. It works regardless of the current directory, including C:\Windows\System32.

~~~powershell
$ErrorActionPreference='Stop'; Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $p=Join-Path $env:TEMP 'Mod_Manager_Toolkit.pyw'; if(Test-Path -LiteralPath $p){Remove-Item -LiteralPath $p -Force}; Invoke-WebRequest -UseBasicParsing -Uri 'https://raw.githubusercontent.com/Mr-X88/Mod-Manager-Toolkit/main/Mod_Manager_Toolkit.pyw' -OutFile $p -ErrorAction Stop; if(-not(Test-Path -LiteralPath $p -PathType Leaf)){throw 'Build bootstrap download failed.'}; Start-Process -FilePath $p -ArgumentList '--build-bootstrap'
~~~

The command downloads the repository's current Mod_Manager_Toolkit.pyw entry point to the temporary directory and starts it using the Windows .pyw file association (normally pythonw.exe). It does **not** download or execute build_latest.ps1.

The .pyw build-bootstrap mode then:

1. Detects installed Python executables from the Windows Python registry entries, common installation folders, PATH, and py.exe when that optional launcher happens to be present.
2. Checks the actual interpreter version and architecture by running each candidate. Only Python 3.12 and 3.13, 64-bit, are offered.
3. Displays a selection window with the detected versions and installation paths. You choose which installation is used for the build.
4. Downloads the current main source ZIP from GitHub and extracts it to a unique temporary directory.
5. Starts the repository's build_windows.ps1 in a visible PowerShell window and passes the exact selected python.exe path using -PythonExe.
6. The build script creates an isolated .build-venv, installs the required packages, runs PyInstaller, and generates both the application folder and portable ZIP in Downloads.
7. On success, the temporary source tree is removed. If the build fails, the temporary source is retained so it can be inspected.

The one-line command relies on the normal Windows .pyw file association installed by Python. If Windows does not know how to open .pyw files, rerun the Python installer and restore the Python file associations. The selected build interpreter is independent of the interpreter that Windows initially uses to open the bootstrap.

### Why the command is one line

A long multi-line script pasted into the interactive Windows PowerShell console can be executed in separate chunks when the console decides that a block is complete. The user-facing command therefore stays on one physical line; the actual build logic is stored and versioned in the repository's .pyw and .ps1 files.

The command does not pipe downloaded text into Invoke-Expression. It saves the .pyw file and starts it through the Windows file association. Visual wrapping caused by a narrow console window does not insert a newline into the copied command.

## 4. Create a source-only ZIP package

The source-package mode is separate from the PyInstaller application build. It creates a source-only ZIP. **It does not run PyInstaller, create an EXE, install project dependencies or bundle Python.**

The `.pyw` bootstrap downloads the current `main` branch directly from GitHub's codeload service as one ZIP snapshot. It does not call the GitHub REST API, so GitHub API rate limits do not affect source packaging. The downloaded archive is hashed, then the bootstrap selects files through an explicit allowlist, verifies required source/resources, and creates a source-only ZIP plus its own SHA256 sidecar.

The success dialog displays both the SHA256 of the downloaded GitHub source snapshot and the SHA256 of the generated source package. The downloaded ZIP is one consistent input snapshot; if `main` changes later, a later run may of course contain newer files.

The archive includes the application entry point, `src/`, `languages/` (including `languages/de.json`), `cleanup_rules/`, `docs/`, `tests/`, the Windows workflow, build files, project metadata, licenses and English documentation. It excludes executables, PyInstaller output, Python runtimes, virtual environments, caches, Git internals and duplicate German project documentation.

### Requirements

- Windows 10/11.
- Python 3.10 or later with the standard Tcl/Tk component.
- Internet access to `raw.githubusercontent.com` for the one-line bootstrap and `codeload.github.com` for the source snapshot.
- No Git installation, Python Launcher, PyInstaller or third-party Python package is required.

### One-line source-package bootstrap

Copy this complete command as **one physical line** into Windows PowerShell. It works from any current directory.

~~~powershell
$ErrorActionPreference='Stop'; Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $p=Join-Path $env:TEMP 'Mod_Manager_Toolkit.pyw'; if(Test-Path -LiteralPath $p){Remove-Item -LiteralPath $p -Force}; Invoke-WebRequest -UseBasicParsing -Uri 'https://raw.githubusercontent.com/Mr-X88/Mod-Manager-Toolkit/main/Mod_Manager_Toolkit.pyw' -OutFile $p -ErrorAction Stop; if(-not(Test-Path -LiteralPath $p -PathType Leaf)){throw 'Source package bootstrap download failed.'}; Start-Process -FilePath $p -ArgumentList '--package-source'
~~~

### Normal instructions

1. Download `Mod_Manager_Toolkit.pyw` from the [main branch](https://raw.githubusercontent.com/Mr-X88/Mod-Manager-Toolkit/main/Mod_Manager_Toolkit.pyw).
2. Save it locally and open PowerShell in that folder.
3. Run:

~~~powershell
python .\Mod_Manager_Toolkit.pyw --package-source
~~~

4. Choose the output ZIP location in the Save dialog. The default filename is `Mod_Manager_Toolkit_vX.YZ_source.zip`.
5. Keep the matching `.sha256` file to verify the ZIP later.

The package represents the `main` branch ZIP snapshot downloaded when the bootstrap starts. It does not include uncommitted local changes. Commit and push changes before creating a package.

The output ZIP uses a maintained allowlist rather than copying the complete repository archive. File paths are sorted and ZIP timestamps are fixed, so repeated packaging of the same downloaded snapshot is deterministic. Its SHA256 is not expected to match the older v0.120 release asset because the selected revision, file set and ZIP metadata differ.

## 5. Build from a local source checkout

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
Test-Path .\Mod_Manager_Toolkit.pyw
~~~

All three commands should return **True**. Then run:

~~~powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\build_windows.ps1
~~~

The script detects registered Python installations and uses a supported 64-bit interpreter. To explicitly select a specific Python executable, pass its full path:

~~~powershell
.\build_windows.ps1 -PythonExe "C:\Users\YourName\AppData\Local\Programs\Python\Python313\python.exe"
~~~

You can also constrain automatic detection to one supported version:

~~~powershell
.\build_windows.ps1 -PythonVersion 3.13
~~~

py.exe is not required for either command. The direct Python executable is used to create the isolated build environment.

## 6. Build output

The build script resolves the actual Windows Downloads known folder, including redirected Downloads locations. For application version X.YZ, it creates both outputs:

- Application folder: Downloads\Mod-Manager-Toolkit-vX.YZ-Windows-x64\Mod Manager Toolkit\
- Portable archive: Downloads\Mod-Manager-Toolkit-vX.YZ-Windows-x64.zip

The folder contains Mod Manager Toolkit.exe and all files required by the PyInstaller onedir application. The ZIP contains the same runnable application folder. It is not a source archive.

The script prints the full paths after a successful build. Both outputs are created from the same source revision and build environment.

The build environment is isolated in .build-venv. PyInstaller temporary files are stored in .build-temp and removed after packaging. The .pyw bootstrap removes its temporary source tree after verifying that the build script completed successfully.

## 7. What the build script installs and runs

The repository's build_windows.ps1:

- Detects supported Python 3.12/3.13 x64 installations, or accepts an explicit -PythonExe path.
- Creates or reuses .build-venv using the selected python.exe.
- Verifies that the environment uses the selected Python version and 64-bit architecture.
- Updates pip, setuptools, and wheel.
- Installs the application with the direct-vortex optional dependency group.
- Installs packages listed in requirements-build.txt.
- Runs PyInstaller in onedir mode with the application resources.
- Creates the portable ZIP in the Windows Downloads folder.

No administrator rights are normally required. An internet connection is required to install Python packages.

## 8. GitHub Actions Windows build

The repository workflow is stored at [.github/workflows/build-windows.yml](.github/workflows/build-windows.yml). It uses a GitHub-hosted Windows runner and:

- Runs for pushes and pull requests targeting main, and can be started manually with workflow_dispatch.
- Checks out the current repository revision.
- Sets up 64-bit Python 3.13 and verifies it directly through python.exe.
- Parses the repository's PowerShell scripts to catch syntax errors.
- Builds the portable Windows application with the same build_windows.ps1 used by local users.
- Verifies that the EXE exists and that the ZIP contains it.
- Uploads the generated ZIP as a GitHub Actions artifact.

The workflow does **not** create or overwrite a GitHub Release. To get the artifact, open the repository's **Actions** tab, open a successful **Windows build** run, and download its artifact. Artifacts are temporary CI outputs and expire according to the retention setting in the workflow; they are not permanent release assets.

The Windows packaging workflow does not run the Python unit-test suite. The existing suite has platform-specific path assumptions and is intended to be handled in a separate cross-platform test workflow. A successful package build therefore confirms the Windows packaging path, not that every unit test has passed. The build workflow requests only contents: read and uses version-pinned GitHub-maintained actions.

## 9. PowerShell script authoring and copy/paste rules

The project uses these rules for Windows PowerShell compatibility and reliable copy/paste:

- Keep the real build logic in repository .ps1 and .pyw files. Do not ask beginners to paste a multi-page script into an interactive terminal.
- Keep the beginner launcher to one physical line. Do not include PS C:\...> prompts inside code samples.
- Do not use a backtick at the end of a line to continue a command. Microsoft recommends natural PowerShell line breaks or parameter splatting because trailing spaces after a backtick can break the command.
- Break long commands at pipes, opening braces, parentheses, and brackets, or use splatting.
- Keep scripts compatible with Windows PowerShell 5.1 unless a feature explicitly requires PowerShell 7.
- Keep PowerShell scripts ASCII-only when they must be downloaded and executed by Windows PowerShell 5.1 without a UTF-8 BOM. This avoids mojibake in string literals on systems using a legacy ANSI code page.
- Parse PowerShell files in CI before attempting the application build.
- Use explicit error handling and check native command exit codes immediately after the native command. Do not use a stale $LASTEXITCODE after invoking another PowerShell script.

The Git attributes set repository text files to normalized line endings. The one-line beginner launcher avoids any need to copy the contents of a multi-line PowerShell script out of Markdown.

## 10. Troubleshooting

**The Python selection window does not open**

Check that Python's standard Tcl/Tk component is installed and that Windows associates .pyw files with Python. Rerun the official Python installer and enable the Tcl/Tk and Python file-association features.

**No supported Python version is found**

Install Python 3.12 or 3.13, 64-bit, from [python.org](https://www.python.org/downloads/windows/). The bootstrap only offers those versions for building. It checks the real executable version and architecture, not just the folder name.

**A specific installation should be used**

Run the local build script with its complete executable path:

~~~powershell
.\build_windows.ps1 -PythonExe "C:\Path\To\Python313\python.exe"
~~~

**The download fails**

Check the internet connection, VPN, proxy, firewall, and access to github.com, raw.githubusercontent.com, and codeload.github.com.

**The build fails**

The PowerShell build window displays the error and the path to the temporary source directory. The .pyw bootstrap retains that directory on failure. Keep the folder and the PowerShell output when reporting a problem.

**PowerShell says scripts are disabled**

Use the one-line launcher above. It starts the build script in a PowerShell process with execution-policy bypass scoped to that process. For a manually extracted repository, run Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass in the same PowerShell window before starting the build.

## 11. References

- [GitHub Actions: choosing a runner](https://docs.github.com/en/actions/how-tos/write-workflows/choose-where-workflows-run/choose-the-runner-for-a-job)
- [GitHub Actions: building and testing Python](https://docs.github.com/en/actions/tutorials/build-and-test-code/python)
- [GitHub Actions: workflow syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax)
- [GitHub Actions: secure use and action pinning](https://docs.github.com/en/actions/reference/security/secure-use)
- [GitHub Actions: upload-artifact](https://github.com/actions/upload-artifact)
- [Microsoft PowerShell style guide](https://learn.microsoft.com/en-us/powershell/scripting/community/contributing/powershell-style-guide)
- [Microsoft PSScriptAnalyzer](https://learn.microsoft.com/en-us/powershell/utility-modules/psscriptanalyzer/overview)
- [Microsoft: avoiding Invoke-Expression](https://learn.microsoft.com/en-us/powershell/scripting/learn/deep-dives/avoid-using-invoke-expression)
