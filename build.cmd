@echo off
rem Finds Python and passes everything on to build.py, for example: build.cmd source
setlocal
for %%V in (3.13 3.12) do (
    py -%%V -c "" >nul 2>&1 && (
        py -%%V "%~dp0build.py" %*
        goto end
    )
)
python -c "" >nul 2>&1 || (
    echo Python was not found. Install Python 3.13 ^(64-bit^) from https://www.python.org/
    exit /b 1
)
python "%~dp0build.py" %*
:end
exit /b %errorlevel%
