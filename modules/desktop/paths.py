"""Resolve Windows user folders, including folders redirected to OneDrive."""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path
from uuid import UUID


def get_desktop_path() -> Path:
    """Return the Windows-known Desktop path, honoring an explicit override."""
    override = os.getenv("JARVIS_DESKTOP", "").strip().strip('"')
    if override:
        return Path(os.path.expandvars(override)).expanduser()

    if sys.platform == "win32":
        # FOLDERID_Desktop: Windows reports the real path even when OneDrive
        # Known Folder backup has redirected it.
        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_ulong),
                ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        raw = UUID("B4BFCC3A-DB2C-424C-B029-7FE99A87C641").bytes_le
        folder_id = GUID.from_buffer_copy(raw)
        path_ptr = ctypes.c_void_p()
        result = ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(folder_id), 0, None, ctypes.byref(path_ptr)
        )
        if result == 0 and path_ptr.value:
            try:
                return Path(ctypes.cast(path_ptr, ctypes.c_wchar_p).value)
            finally:
                ctypes.windll.ole32.CoTaskMemFree(path_ptr)

    profile = Path(os.getenv("USERPROFILE") or Path.home())
    for key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        cloud_root = os.getenv(key, "").strip()
        if cloud_root:
            candidate = Path(os.path.expandvars(cloud_root)).expanduser() / "Desktop"
            if candidate.is_dir():
                return candidate
    return profile / "Desktop"
