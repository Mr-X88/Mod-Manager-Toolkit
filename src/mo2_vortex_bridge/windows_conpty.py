"""Minimal Windows ConPTY runner for console tools that emit TTY-only progress.

The child process is attached to a Windows pseudoconsole, not a visible console
window. Output is streamed to a callback and captured for diagnostics.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import ctypes
import os
import queue
import subprocess
import threading
import time
from typing import Callable, Sequence


class ConPtyUnavailable(OSError):
    """Raised when Windows pseudoconsole support cannot be initialized."""


def run_pseudoconsole(
    args: Sequence[str],
    *,
    cwd: str | None = None,
    timeout: float | None = None,
    on_output: Callable[[str], None] | None = None,
    columns: int = 120,
    rows: int = 40,
) -> subprocess.CompletedProcess[str]:
    """Run *args* inside an invisible ConPTY session and return captured text.

    This is deliberately Windows-only. It uses only kernel32 APIs and the
    standard library, so no additional Python package is required.
    """
    if os.name != "nt":
        raise ConPtyUnavailable("Windows pseudoconsole is available only on Windows")
    if not args:
        raise ValueError("A command is required")

    from ctypes import wintypes

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except (AttributeError, OSError) as exc:
        raise ConPtyUnavailable(f"Could not load Windows kernel APIs: {exc}") from exc
    HANDLE = wintypes.HANDLE
    DWORD = wintypes.DWORD
    BOOL = wintypes.BOOL
    ULONG_PTR = ctypes.c_size_t

    class COORD(ctypes.Structure):
        _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", DWORD),
            ("dwY", DWORD),
            ("dwXSize", DWORD),
            ("dwYSize", DWORD),
            ("dwXCountChars", DWORD),
            ("dwYCountChars", DWORD),
            ("dwFillAttribute", DWORD),
            ("dwFlags", DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_ubyte)),
            ("hStdInput", HANDLE),
            ("hStdOutput", HANDLE),
            ("hStdError", HANDLE),
        ]

    class STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", HANDLE),
            ("hThread", HANDLE),
            ("dwProcessId", DWORD),
            ("dwThreadId", DWORD),
        ]

    try:
        kernel32.CreatePipe.argtypes = [ctypes.POINTER(HANDLE), ctypes.POINTER(HANDLE), ctypes.c_void_p, DWORD]
        kernel32.CreatePipe.restype = BOOL
        kernel32.CloseHandle.argtypes = [HANDLE]
        kernel32.CloseHandle.restype = BOOL
        kernel32.ReadFile.argtypes = [HANDLE, ctypes.c_void_p, DWORD, ctypes.POINTER(DWORD), ctypes.c_void_p]
        kernel32.ReadFile.restype = BOOL
        kernel32.CreatePseudoConsole.argtypes = [COORD, HANDLE, HANDLE, DWORD, ctypes.POINTER(HANDLE)]
        kernel32.CreatePseudoConsole.restype = ctypes.c_long  # HRESULT
        kernel32.ClosePseudoConsole.argtypes = [HANDLE]
        kernel32.ClosePseudoConsole.restype = None
        kernel32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, DWORD, DWORD, ctypes.POINTER(ULONG_PTR)]
        kernel32.InitializeProcThreadAttributeList.restype = BOOL
        kernel32.UpdateProcThreadAttribute.argtypes = [
            ctypes.c_void_p, DWORD, ULONG_PTR, ctypes.c_void_p, ctypes.c_size_t,
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
        ]
        kernel32.UpdateProcThreadAttribute.restype = BOOL
        kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
        kernel32.DeleteProcThreadAttributeList.restype = None
        kernel32.CreateProcessW.argtypes = [
            wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
            BOOL, DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
            ctypes.POINTER(STARTUPINFOEXW), ctypes.POINTER(PROCESS_INFORMATION),
        ]
        kernel32.CreateProcessW.restype = BOOL
        kernel32.WaitForSingleObject.argtypes = [HANDLE, DWORD]
        kernel32.WaitForSingleObject.restype = DWORD
        kernel32.GetExitCodeProcess.argtypes = [HANDLE, ctypes.POINTER(DWORD)]
        kernel32.GetExitCodeProcess.restype = BOOL
        kernel32.TerminateProcess.argtypes = [HANDLE, wintypes.UINT]
        kernel32.TerminateProcess.restype = BOOL
    except AttributeError as exc:
        raise ConPtyUnavailable(
            "This Windows version does not expose the pseudoconsole API (Windows 10 version 1809 or newer is required)"
        ) from exc


    h_input_read = HANDLE()
    h_input_write = HANDLE()
    h_output_read = HANDLE()
    h_output_write = HANDLE()
    h_pseudo_console = HANDLE()
    process_info = PROCESS_INFORMATION()
    attribute_list = None
    attribute_list_initialized = False
    reader_thread: threading.Thread | None = None
    output_queue: queue.Queue[str | None] = queue.Queue()
    output_parts: list[str] = []
    process_created = False
    pseudo_console_closed = False

    def win_error(message: str) -> OSError:
        error = ctypes.WinError(ctypes.get_last_error(), message)
        if process_created:
            return error
        return ConPtyUnavailable(f"{message}: {error}")

    def close_handle(handle: HANDLE | int | None) -> None:
        # ctypes returns pointer fields from a Structure as plain integers on
        # some Python/Windows builds, while standalone HANDLE values retain
        # their `.value` attribute. Accept both representations.
        value = getattr(handle, "value", handle)
        if value:
            kernel32.CloseHandle(HANDLE(value))
            if hasattr(handle, "value"):
                handle.value = None

    def close_pseudo_console() -> None:
        nonlocal pseudo_console_closed
        if h_pseudo_console and h_pseudo_console.value and not pseudo_console_closed:
            kernel32.ClosePseudoConsole(h_pseudo_console)
            pseudo_console_closed = True
            h_pseudo_console.value = None

    try:
        if not kernel32.CreatePipe(ctypes.byref(h_input_read), ctypes.byref(h_input_write), None, 0):
            raise win_error("Could not create pseudoconsole input pipe")
        if not kernel32.CreatePipe(ctypes.byref(h_output_read), ctypes.byref(h_output_write), None, 0):
            raise win_error("Could not create pseudoconsole output pipe")

        hr = kernel32.CreatePseudoConsole(
            COORD(max(40, min(int(columns), 300)), max(10, min(int(rows), 120))),
            h_input_read, h_output_write, 0, ctypes.byref(h_pseudo_console),
        )
        if hr != 0:
            raise ConPtyUnavailable(f"CreatePseudoConsole failed with HRESULT 0x{hr & 0xFFFFFFFF:08X}")
        close_handle(h_input_read)
        close_handle(h_output_write)

        attribute_size = ULONG_PTR(0)
        # The first call is expected to fail with ERROR_INSUFFICIENT_BUFFER and
        # reports the size required for STARTUPINFOEX.lpAttributeList.
        kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attribute_size))
        if not attribute_size.value:
            raise win_error("Could not determine pseudoconsole attribute-list size")
        attribute_buffer = ctypes.create_string_buffer(attribute_size.value)
        attribute_list = ctypes.cast(attribute_buffer, ctypes.c_void_p)
        if not kernel32.InitializeProcThreadAttributeList(attribute_list, 1, 0, ctypes.byref(attribute_size)):
            raise win_error("Could not initialize pseudoconsole process attributes")
        attribute_list_initialized = True

        # PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE from processthreadsapi.h.
        proc_thread_attribute_pseudoconsole = 0x00020016
        if not kernel32.UpdateProcThreadAttribute(
            attribute_list, 0, proc_thread_attribute_pseudoconsole,
            ctypes.byref(h_pseudo_console), ctypes.sizeof(h_pseudo_console), None, None,
        ):
            raise win_error("Could not attach the process to the pseudoconsole")

        startup_info = STARTUPINFOEXW()
        startup_info.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
        startup_info.lpAttributeList = attribute_list
        command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline([str(value) for value in args]))
        application_name = os.path.abspath(str(args[0]))
        creation_flags = 0x00080000 | 0x00000400  # EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT
        if not kernel32.CreateProcessW(
            application_name, command_line, None, None, True, creation_flags,
            None, cwd, ctypes.byref(startup_info), ctypes.byref(process_info),
        ):
            raise win_error("Could not start the process inside the pseudoconsole")
        process_created = True
        close_handle(process_info.hThread)
        process_info.hThread = None
        close_handle(h_input_write)

        def read_output() -> None:
            try:
                while True:
                    buffer = ctypes.create_string_buffer(8192)
                    bytes_read = DWORD(0)
                    success = kernel32.ReadFile(
                        h_output_read, buffer, len(buffer), ctypes.byref(bytes_read), None,
                    )
                    if not success or bytes_read.value == 0:
                        break
                    chunk = buffer.raw[:bytes_read.value].decode("utf-8", errors="replace")
                    output_queue.put(chunk)
            finally:
                output_queue.put(None)

        reader_thread = threading.Thread(target=read_output, name="MVTB-ConPTY-reader", daemon=True)
        reader_thread.start()
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        reader_finished = False
        process_finished = False
        while not (reader_finished and process_finished):
            try:
                chunk = output_queue.get(timeout=0.05)
            except queue.Empty:
                chunk = ""
            if chunk is None:
                reader_finished = True
            elif chunk:
                output_parts.append(chunk)
                if on_output is not None:
                    on_output(chunk)

            wait_result = kernel32.WaitForSingleObject(process_info.hProcess, 0)
            if wait_result == 0:  # WAIT_OBJECT_0
                process_finished = True
                close_pseudo_console()
            elif wait_result not in (0x00000102,):  # WAIT_TIMEOUT
                raise win_error("Unexpected wait result for pseudoconsole process")

            if deadline is not None and time.monotonic() >= deadline and not process_finished:
                kernel32.TerminateProcess(process_info.hProcess, 1)
                kernel32.WaitForSingleObject(process_info.hProcess, 5000)
                close_pseudo_console()
                if reader_thread is not None:
                    reader_thread.join(timeout=3)
                captured = "".join(output_parts)
                raise subprocess.TimeoutExpired(list(args), timeout, output=captured)

        exit_code = DWORD(1)
        if not kernel32.GetExitCodeProcess(process_info.hProcess, ctypes.byref(exit_code)):
            raise win_error("Could not read pseudoconsole process exit code")
        if reader_thread is not None:
            reader_thread.join(timeout=1)
        return subprocess.CompletedProcess(list(args), int(exit_code.value), "".join(output_parts), "")
    finally:
        if process_created and process_info.hProcess:
            # On exceptional paths make sure the console child cannot remain
            # orphaned while its output pipe is still being drained.
            if not pseudo_console_closed:
                kernel32.TerminateProcess(process_info.hProcess, 1)
                kernel32.WaitForSingleObject(process_info.hProcess, 1000)
        close_pseudo_console()
        if reader_thread is not None and reader_thread.is_alive():
            reader_thread.join(timeout=1)
        if attribute_list_initialized and attribute_list:
            kernel32.DeleteProcThreadAttributeList(attribute_list)
        close_handle(h_input_read)
        close_handle(h_input_write)
        close_handle(h_output_write)
        close_handle(h_output_read)
        close_handle(process_info.hThread)
        process_info.hThread = None
        close_handle(process_info.hProcess)
        process_info.hProcess = None
