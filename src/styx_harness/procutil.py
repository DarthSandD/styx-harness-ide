"""Cross-platform process helpers.

Windows has no signal 0 probe: os.kill(pid, 0) there terminates the
target process instead of testing whether it exists. These helpers
use the Win32 API on Windows and POSIX signals elsewhere, so a
liveness check can never kill the process it is checking.
"""
from __future__ import annotations

import os
import signal


def pid_alive(pid) -> bool:
    if not pid:
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _pid_alive_windows(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    process_query_limited = 0x1000
    still_active = 259
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(process_query_limited, False, pid)
    if not handle:
        # Access denied means the process exists but is not ours.
        return ctypes.get_last_error() == 5
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(
                handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def terminate_pid(pid) -> None:
    """Terminate a process and, on POSIX, its process group."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return
    if pid <= 0:
        return
    if os.name != "nt" and hasattr(os, "killpg"):
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
            return
        except OSError:
            pass
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
