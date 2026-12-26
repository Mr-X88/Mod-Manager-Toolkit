"""Small Windows API calls that replace tasklist and PowerShell processes.

Everything here runs inside this process through ``ctypes``. All failures are
raised as ``OSError`` so callers can decide how to fail closed.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


def list_processes() -> list[tuple[str, int]]:
    """Return ``(executable name, PID)`` of every process in all sessions.

    The snapshot needs no access to the processes themselves, so elevated ones
    are listed too. An incomplete listing raises instead of looking complete.
    """
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for function in (kernel32.Process32FirstW, kernel32.Process32NextW):
        function.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
        function.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if snapshot in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        processes: list[tuple[str, int]] = []
        found = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while found:
            processes.append((entry.szExeFile, int(entry.th32ProcessID)))
            found = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        error = ctypes.get_last_error()
        if error != 18:  # ERROR_NO_MORE_FILES marks the regular end of the list
            raise ctypes.WinError(error)
        return processes
    finally:
        kernel32.CloseHandle(snapshot)


# Method positions in the COM interfaces IUnknown, IShellLinkW and IPersistFile.
_QUERY_INTERFACE, _RELEASE = 0, 2
_GET_PATH, _SET_DESCRIPTION, _SET_WORKING_DIRECTORY = 3, 7, 9
_GET_ARGUMENTS, _SET_ARGUMENTS, _SET_ICON_LOCATION, _SET_PATH = 10, 11, 17, 20
_FILE_LOAD, _FILE_SAVE = 5, 6
_TEXT_LENGTH = 32768


def _com_call(pointer: Any, index: int, argtypes: tuple[Any, ...], *args: Any) -> None:
    """Call one COM method; a failing HRESULT is raised as OSError by ctypes."""
    import ctypes

    ctypes.WINFUNCTYPE(ctypes.HRESULT, *argtypes)(index, f"COM method {index}")(pointer, *args)


def _com_release(pointer: Any) -> None:
    import ctypes

    ctypes.WINFUNCTYPE(ctypes.c_ulong)(_RELEASE, "Release")(pointer)


@contextmanager
def _shell_link() -> Iterator[tuple[Any, Any]]:
    """Yield the IShellLinkW and IPersistFile pointers of one new Shell link."""
    import ctypes
    from uuid import UUID

    def guid(text: str) -> Any:
        return ctypes.create_string_buffer(UUID(text).bytes_le, 16)

    ole32 = ctypes.OleDLL("ole32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p,
    ]
    try:
        ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        initialized = True
    except OSError as exc:
        # RPC_E_CHANGED_MODE: this thread already uses COM in the other mode.
        if (exc.winerror or 0) & 0xFFFFFFFF != 0x80010106:
            raise
        initialized = False
    link, persist = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        ole32.CoCreateInstance(
            guid("00021401-0000-0000-C000-000000000046"), None, 0x1,  # in-process server
            guid("000214F9-0000-0000-C000-000000000046"), ctypes.byref(link),
        )
        _com_call(link, _QUERY_INTERFACE, (ctypes.c_void_p, ctypes.c_void_p),
                  guid("0000010B-0000-0000-C000-000000000046"), ctypes.byref(persist))
        yield link, persist
    finally:
        for pointer in (persist, link):
            if pointer:
                _com_release(pointer)
        if initialized:
            ole32.CoUninitialize()


def create_shortcut(
    shortcut_path: str | Path, target: str | Path, *, arguments: str = "",
    working_directory: str | Path = "", description: str = "",
) -> None:
    """Create or replace a ``.lnk`` file that uses the target's own icon."""
    import ctypes

    text = (ctypes.c_wchar_p,)
    with _shell_link() as (link, persist):
        _com_call(link, _SET_PATH, text, str(target))
        _com_call(link, _SET_ARGUMENTS, text, arguments)
        _com_call(link, _SET_WORKING_DIRECTORY, text, str(working_directory))
        _com_call(link, _SET_DESCRIPTION, text, description)
        _com_call(link, _SET_ICON_LOCATION, (ctypes.c_wchar_p, ctypes.c_int), str(target), 0)
        _com_call(persist, _FILE_SAVE, (ctypes.c_wchar_p, ctypes.c_int), os.path.abspath(shortcut_path), 1)


def read_shortcut(shortcut_path: str | Path) -> tuple[str, str]:
    """Return ``(target path, arguments)`` without opening or repairing the link."""
    import ctypes

    with _shell_link() as (link, persist):
        _com_call(persist, _FILE_LOAD, (ctypes.c_wchar_p, ctypes.c_ulong), os.path.abspath(shortcut_path), 0)
        target = ctypes.create_unicode_buffer(_TEXT_LENGTH)
        arguments = ctypes.create_unicode_buffer(_TEXT_LENGTH)
        _com_call(link, _GET_PATH, (ctypes.c_wchar_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong),
                  target, _TEXT_LENGTH, None, 0)
        _com_call(link, _GET_ARGUMENTS, (ctypes.c_wchar_p, ctypes.c_int), arguments, _TEXT_LENGTH)
        return target.value, arguments.value
