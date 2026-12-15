# Building and packaging Mod Manager Toolkit on Windows

This guide puts the **source-only ZIP package first**. It is the recommended way to obtain, inspect, share or archive the project source. Creating a runnable Windows application (EXE plus portable ZIP) is a separate alternative for situations where a ready-to-run application is specifically needed.

## 1. Choose the right workflow

### Recommended: create a source-only ZIP package

Use the **One-line source-package bootstrap** when you want the actual project source code, for example to:

- inspect the implementation or review the project;
- keep a complete, verified copy of the source;
- share the source with another developer;
- modify or fork the project;
- build the Windows application later on your own PC.

It creates a source-only ZIP and a SHA256 checksum file. It does **not** create an EXE, install the application dependencies, run PyInstaller or bundle a Python runtime.

### Alternative: build the portable Windows application

Use the **One-line Windows application build** only when you specifically need a runnable Windows application, such as:

- you want to use or distribute the Toolkit without asking the recipient to install Python;
- you need the actual EXE and its bundled runtime/resources;
- you want to test the packaged Windows application rather than only inspect or package its source.

This alternative creates both an application folder containing the EXE and a portable ZIP. It requires Python 3.12 or 3.13 (64-bit), installs the build dependencies and runs PyInstaller. It is **not necessary** for creating, sharing or reviewing a source-only ZIP.

### Build from a local checkout

Developers who already have a clone or an extracted source tree can skip both one-line downloaders and run build_windows.ps1 directly. This is the manual application-build route, not the source-package workflow.

## 2. Requirements

### For the recommended source-only ZIP

- Windows 10 or Windows 11.
- Windows PowerShell 5.1 or PowerShell 7.
- Python 3.10 or later, including the standard Tcl/Tk component.
- A working Windows .pyw file association.
- Internet access to raw.githubusercontent.com for the bootstrap and codeload.github.com for the source snapshot.

Git, PyInstaller, the Python Launcher (py.exe), and third-party Python packages are **not required** for source-package creation.

### For the alternative Windows application build

- Windows 10 or Windows 11, 64-bit.
- Windows PowerShell 5.1 or PowerShell 7.
- Python 3.12 or 3.13, 64-bit.
- The standard Tcl/Tk component and a working .pyw file association for the graphical Python selector.
- Internet access for the source archive and Python package installation.

The Python Launcher (py.exe) is optional. The build bootstrap detects registered Python installations and common install locations and lets you choose the exact supported interpreter. Install Python from [python.org/downloads/windows](https://www.python.org/downloads/windows/). Keep Tcl/Tk and Python file associations selected in the standard installer.

## 3. One-line source-package bootstrap (recommended)

The source-package mode is independent of the PyInstaller application build. It downloads one ZIP snapshot of the current GitHub main branch from codeload, selects approved files through an explicit allowlist, checks for required project files and resources, and creates a source-only ZIP.

It does not call the GitHub REST API, so GitHub API rate limits do not affect this process. The bootstrap calculates the SHA256 hash of the downloaded snapshot and the generated source package. It also writes a sidecar checksum file next to the output ZIP.

### One-line PowerShell command

Copy this complete command as **one physical line** into Windows PowerShell. It works from any current directory, including C:\Windows\System32.

~~~powershell
$ErrorActionPreference='Stop'; Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $p=Join-Path $env:TEMP 'Mod_Manager_Toolkit.pyw'; if(Test-Path -LiteralPath $p){Remove-Item -LiteralPath $p -Force}; Invoke-WebRequest -UseBasicParsing -Uri 'https://raw.githubusercontent.com/Mr-X88/Mod-Manager-Toolkit/main/Mod_Manager_Toolkit.pyw' -OutFile $p -ErrorAction Stop; if(-not(Test-Path -LiteralPath $p -PathType Leaf)){throw 'Source package bootstrap download failed.'}; Start-Process -FilePath $p -ArgumentList '--package-source'
~~~

The command downloads the current Mod_Manager_Toolkit.pyw entry point to the temporary directory and starts it using the Windows .pyw file association. The bootstrap then downloads the current main-branch source snapshot and opens a Save dialog for the generated source ZIP.

The output consists of:

- Mod_Manager_Toolkit_vX.YZ_source.zip
- Mod_Manager_Toolkit_vX.YZ_source.zip.sha256

The success dialog displays the hash of the downloaded GitHub source snapshot and the hash of the generated ZIP. The downloaded archive is one consistent input snapshot; a later run may contain newer files if main has changed.

### What the source package contains

The archive includes the application entry point, src/, languages/ (including languages/de.json), cleanup_rules/, docs/, tests/, the Windows workflow, build files, project metadata, licenses and English documentation.

It excludes executables, PyInstaller output, Python runtimes, virtual environments, caches, Git internals and duplicate German project documentation. It does not include the generated source ZIP itself or uncommitted changes from a developer's local working tree.

### Normal instructions

1. Download Mod_Manager_Toolkit.pyw from the [main branch](https://raw.githubusercontent.com/Mr-X88/Mod-Manager-Toolkit/main/Mod_Manager_Toolkit.pyw).
2. Save it locally and open PowerShell in that folder.
3. Run:

~~~powershell
python .\Mod_Manager_Toolkit.pyw --package-source
~~~

4. Choose the output ZIP location in the Save dialog. The default filename is Mod_Manager_Toolkit_vX.YZ_source.zip.
5. Keep the matching .sha256 file to verify the ZIP later.

Commit and push local changes before creating a package. The bootstrap downloads the GitHub main branch; it does not package uncommitted local changes.

The output ZIP uses a maintained allowlist rather than copying the complete repository archive. File paths are sorted and ZIP timestamps are fixed, so repeated packaging of the same downloaded snapshot is deterministic. Its SHA256 is not expected to match an older source release asset if the selected revision, file set or ZIP metadata differ.

## 4. One-line Windows application build (alternative)

Use this method only for the scenario described in section 1: you need a runnable Windows application with an EXE and bundled runtime. For normal source inspection, source sharing, archiving or modification, use the recommended source-package method in section 3 instead.

### One-line PowerShell command

Copy this complete command as one physical line into Windows PowerShell.

~~~powershell
$ErrorActionPreference='Stop'; Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $p=Join-Path $env:TEMP 'Mod_Manager_Toolkit.pyw'; if(Test-Path -LiteralPath $p){Remove-Item -LiteralPath $p -Force}; Invoke-WebRequest -UseBasicParsing -Uri 'https://raw.githubusercontent.com/Mr-X88/Mod-Manager-Toolkit/main/Mod_Manager_Toolkit.pyw' -OutFile $p -ErrorAction Stop; if(-not(Test-Path -LiteralPath $p -PathType Leaf)){throw 'Windows application build bootstrap download failed.'}; Start-Process -FilePath $p -ArgumentList '--build-bootstrap'
~~~

The command downloads the current Mod_Manager_Toolkit.pyw entry point and starts its Windows application build mode through the .pyw file association. It does not use a separate PowerShell wrapper; after downloading the project source, the bootstrap starts build_windows.ps1 directly.

The build bootstrap then:

1. Detects installed Python executables from the Windows Python registry entries, common installation folders, PATH, and py.exe when that optional launcher happens to be present.
2. Checks each candidate's actual interpreter version and architecture. Only Python 3.12 and 3.13, 64-bit, are offered.
3. Displays a selection window with the detected versions and installation paths. You choose which installation is used for the build.
4. Downloads the current main source ZIP from GitHub and extracts it to a unique temporary directory.
5. Starts the repository's build_windows.ps1 in a visible PowerShell window and passes the exact selected python.exe path using -PythonExe.
6. The build script creates an isolated .build-venv, installs the required packages, runs PyInstaller, and generates both the application folder and portable ZIP in Downloads.
7. On success, the temporary source tree is removed. If the build fails, the temporary source is retained so it can be inspected.

This alternative relies on the normal Windows .pyw file association installed by Python. If Windows does not know how to open .pyw files, rerun the Python installer and restore the Python file associations. The selected build interpreter is independent of the interpreter that Windows initially uses to open the bootstrap.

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

## 6. Windows application build output

The application build script resolves the actual Windows Downloads known folder, including redirected Downloads locations. For application version X.YZ, it creates both outputs:

- Application folder: Downloads\Mod-Manager-Toolkit-vX.YZ-Windows-x64\Mod Manager Toolkit\
- Portable archive: Downloads\Mod-Manager-Toolkit-vX.YZ-Windows-x64.zip

The folder contains Mod Manager Toolkit.exe and all files required by the PyInstaller onedir application. The ZIP contains the same runnable application folder. It is not a source archive.

The script prints the full paths after a successful build. Both outputs are created from the same source revision and build environment.

The build environment is isolated in .build-venv. PyInstaller temporary files are stored in .build-temp and removed after packaging. The .pyw application-build bootstrap removes its temporary source tree after verifying that the build script completed successfully.

## 7. What build_windows.ps1 installs and runs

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

## 9. Publishing a GitHub Release

The repository includes an automated **Publish release assets** workflow. It creates a source-only ZIP using the same maintained allowlist as the source-package bootstrap, builds the portable Windows application, generates SHA256 sidecars and attaches the four standard assets to a GitHub Release.

### Standard asset names

Every release must use these exact, version-independent filenames:

- `Mod_Manager_Toolkit_source.zip`
- `Mod_Manager_Toolkit_source.zip.sha256`
- `Mod_Manager_Toolkit_Windows-x64.zip`
- `Mod_Manager_Toolkit_Windows-x64.zip.sha256`

The version is recorded in the Git tag and release title, not in the asset filename. This allows README download links to stay unchanged:

- [Latest source ZIP](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases/latest/download/Mod_Manager_Toolkit_source.zip)
- [Latest source checksum](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases/latest/download/Mod_Manager_Toolkit_source.zip.sha256)
- [Latest Windows ZIP](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases/latest/download/Mod_Manager_Toolkit_Windows-x64.zip)
- [Latest Windows checksum](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases/latest/download/Mod_Manager_Toolkit_Windows-x64.zip.sha256)

### Steps for each new version

1. Update `APP_VERSION` in `src/mo2_vortex_bridge/version.py`.
2. Update the current-version line and latest-change summary in `README.md`.
3. Update the current documented version and release notes in `docs/FEATURES.md`.
4. Update the expected version in `tests/test_project_identity_and_license.py`.
5. Review version-specific documentation. Update `docs/POLICY_COMPLIANCE.md` only after a new policy review; retain historical version references that describe older feature changes.
6. Run the tests and verify the source-package and Windows build workflows on the new commit.
7. Commit and push the release-ready code to `main`.
8. Create and push a version tag matching `APP_VERSION`, for example:

~~~powershell
git tag v0.121
git push origin v0.121
~~~

9. The `Publish release assets` workflow runs automatically. It creates or updates the release for that tag, attaches the four standard assets and generates release notes for a new release.
10. Open the release page and verify all four assets and their SHA256 sidecars. Then test the four `releases/latest/download/` links.

Do not rename the standard assets to include a version number. Each release has its own tag, so previous versions remain available in the release history while the same stable download URLs resolve to the latest release.

### One-time migration for the existing v0.120 release

The current v0.120 release has the legacy tag `Mod_Manager_Toolkit_v0.120.zip` and an older version-specific source asset. To add the four standard assets without deleting that historical file:

1. Open the repository's **Actions** tab.
2. Select **Publish release assets** and choose **Run workflow** from the `main` branch.
3. Enter `Mod_Manager_Toolkit_v0.120.zip` in the `release_tag` field.
4. Start the workflow and verify that it completes successfully.
5. Check that the four standard assets appear on the existing v0.120 release page.

This one-time run adds the stable asset names to the existing release. Afterward, normal `vX.YZ` tags will publish the stable assets automatically.

## 10. PowerShell script authoring and copy/paste rules

The project uses these rules for Windows PowerShell compatibility and reliable copy/paste:

- Keep the real build logic in repository .ps1 and .pyw files. Do not ask beginners to paste a multi-page script into an interactive terminal.
- Keep the beginner launcher to one physical line. Do not include PS C:\...> prompts inside code samples.
- Do not use a backtick at the end of a line to continue a command. Microsoft recommends natural PowerShell line breaks or parameter splatting because trailing spaces after a backtick can break the command.
- Break long commands at pipes, opening braces, parentheses, and brackets, or use splatting.
- Keep scripts compatible with Windows PowerShell 5.1 unless a feature explicitly requires PowerShell 7.
- Keep PowerShell scripts ASCII-only when they must be downloaded and executed by Windows PowerShell 5.1 without a UTF-8 BOM. This avoids mojibake in string literals on systems using a legacy ANSI code page.
- Parse PowerShell files in CI before attempting the application build.
- Use explicit error handling and check native command exit codes immediately after the native command. Do not use a stale $LASTEXITCODE after invoking another PowerShell script.

The Git attributes set repository text files to normalized line endings. The one-line commands avoid any need to copy the contents of a multi-line PowerShell script out of Markdown.

## 11. Troubleshooting

**The source-package dialog does not open**

Check that Python's standard Tcl/Tk component is installed and that Windows associates .pyw files with Python. Rerun the official Python installer and enable the Tcl/Tk and Python file-association features.

**The source-package download fails**

Check the internet connection, VPN, proxy, firewall, and access to raw.githubusercontent.com and codeload.github.com.

**The Python selection window for the application build does not open**

Check that Python's standard Tcl/Tk component is installed and that Windows associates .pyw files with Python. Rerun the official Python installer and restore the Python file associations.

**No supported Python version is found for the application build**

Install Python 3.12 or 3.13, 64-bit, from [python.org](https://www.python.org/downloads/windows/). The bootstrap only offers those versions for building. It checks the real executable version and architecture, not just the folder name.

**A specific installation should be used**

Run the local build script with its complete executable path:

~~~powershell
.\build_windows.ps1 -PythonExe "C:\Path\To\Python313\python.exe"
~~~

**The build fails**

The PowerShell build window displays the error and the path to the temporary source directory. The .pyw application-build bootstrap retains that directory on failure. Keep the folder and the PowerShell output when reporting a problem.

**PowerShell says scripts are disabled**

For the one-line Windows application build, use the command in section 4; it scopes execution-policy bypass to the spawned PowerShell process. For a manually extracted repository, run Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass in the same PowerShell window before starting build_windows.ps1.

## 12. References

- [GitHub Actions: choosing a runner](https://docs.github.com/en/actions/how-tos/write-workflows/choose-where-workflows-run/choose-the-runner-for-a-job)
- [GitHub Actions: building and testing Python](https://docs.github.com/en/actions/tutorials/build-and-test-code/python)
- [GitHub Actions: workflow syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax)
- [GitHub Actions: secure use and action pinning](https://docs.github.com/en/actions/reference/security/secure-use)
- [GitHub Actions: upload-artifact](https://github.com/actions/upload-artifact)
- [Microsoft PowerShell style guide](https://learn.microsoft.com/en-us/powershell/scripting/community/contributing/powershell-style-guide)
- [Microsoft PSScriptAnalyzer](https://learn.microsoft.com/en-us/powershell/utility-modules/psscriptanalyzer/overview)
- [Microsoft: avoiding Invoke-Expression](https://learn.microsoft.com/en-us/powershell/scripting/learn/deep-dives/avoid-using-invoke-expression)
