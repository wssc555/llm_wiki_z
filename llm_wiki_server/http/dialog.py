"""Native folder picker for the WebUI runtime.

The browser cannot open OS file dialogs itself, but the headless service
usually runs on the same desktop as the browser tab — so it opens the picker
on the server machine instead. Implemented with tkinter, which ships with
CPython on Windows and macOS (Linux needs the ``python3-tk`` package; when
missing the route answers 501 so the frontend can show a hint rather than
failing silently).

``POST /api/v1/dialog/directory`` ``{"title": ..., "initialDir": ...}``
→ ``{"path": "<chosen dir>"}`` or ``{"path": null}`` when cancelled.

``POST /api/v1/dialog/open-folder`` ``{"path": ...}`` reveals a folder in the
OS file manager on the server machine — the browser cannot do this itself
(the desktop command ``open_project_folder`` was shell-only).

``GET /api/v1/dialog/directories?path=...`` lists subdirectories of a server
path so the browser can offer its own folder picker when tkinter is missing
(cloud servers / headless installs). ``path`` empty → the user's home
directory; ``/drives`` (Windows only) → the drive list. Each response carries
the resolved ``path``, the ``parent`` to navigate up to (``null`` at the top)
and the ``directories`` below it.
"""

from __future__ import annotations

import asyncio
import os
import string
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel

from ..errors import ApiError

API_PREFIX = "/api/v1"

router = APIRouter()

#: One native dialog at a time — a second browser tab should get a clear
#: error instead of stacking invisible dialogs on the desktop.
_dialog_lock = threading.Lock()

_PICKER_UNAVAILABLE = (
    "Native folder picker is unavailable on this Python install "
    "(tkinter not found). Type the path manually or use the desktop app."
)

#: Virtual path whose listing shows the Windows drives (the "up" target for
#: drive roots, where a real parent does not exist).
DRIVES_PATH = "/drives"


class DirectoryDialogRequest(BaseModel):
    title: str = ""
    initialDir: str = ""


class DirectoryDialogResponse(BaseModel):
    path: str | None


class DirectoryEntry(BaseModel):
    name: str
    path: str


class DirectoryListing(BaseModel):
    path: str
    parent: str | None
    directories: list[DirectoryEntry]


def _ask_directory_blocking(title: str, initial_dir: str) -> str | None:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    try:
        root.withdraw()
        # Keep the picker above every other window; without this it can open
        # behind the browser and look exactly like "nothing happened".
        root.attributes("-topmost", True)
        root.update()
        options: dict[str, Any] = {"parent": root}
        if title:
            options["title"] = title
        if initial_dir:
            options["initialdir"] = initial_dir
        return filedialog.askdirectory(**options) or None
    finally:
        root.destroy()


@router.post(f"{API_PREFIX}/dialog/directory")
async def pick_directory(body: DirectoryDialogRequest) -> DirectoryDialogResponse:
    if not _dialog_lock.acquire(blocking=False):
        raise ApiError(409, "A folder picker dialog is already open")
    try:
        try:
            path = await asyncio.to_thread(
                _ask_directory_blocking, body.title, body.initialDir
            )
        except ImportError as err:
            raise ApiError(501, _PICKER_UNAVAILABLE) from err
        except Exception as err:  # noqa: BLE001 - tk can fail per-platform/display
            raise ApiError(500, f"Folder picker failed: {err}") from err
        return DirectoryDialogResponse(path=path)
    finally:
        _dialog_lock.release()


class OpenFolderRequest(BaseModel):
    path: str


# ── Browser-side fallback picker (tkinter-less installs) ───────────────────

def _list_drives() -> list[DirectoryEntry]:
    drives: list[DirectoryEntry] = []
    if hasattr(os, "listdrives"):  # Python 3.12+
        for drive in os.listdrives():
            drives.append(DirectoryEntry(name=drive, path=drive))
        return drives
    for letter in string.ascii_uppercase:
        drive = f"{letter}:\\"
        if os.path.exists(drive):
            drives.append(DirectoryEntry(name=drive, path=drive))
    return drives


def _parent_of(base: Path) -> str | None:
    """Path whose listing the "up" button shows; ``None`` at the very top.

    Windows drive roots have no real parent — their up target is the virtual
    ``/drives`` view instead.
    """
    if sys.platform == "win32":
        if base.parent == base:  # drive root, e.g. C:\
            return DRIVES_PATH
        return str(base.parent)
    if base.parent == base:  # POSIX filesystem root
        return None
    return str(base.parent)


def _list_directories_blocking(path: str) -> DirectoryListing:
    if path == DRIVES_PATH:
        if sys.platform != "win32":
            raise ApiError(400, "Drive listing is only available on Windows")
        return DirectoryListing(
            path=DRIVES_PATH, parent=None, directories=_list_drives()
        )
    base = Path.home() if path == "" else Path(path)
    if not base.is_absolute():
        raise ApiError(400, "Directory path must be absolute")
    if not base.is_dir():
        raise ApiError(404, f"Not a directory: {path}")
    directories: list[DirectoryEntry] = []
    for child in sorted(base.iterdir(), key=lambda c: c.name.lower()):
        try:
            if child.is_dir():
                directories.append(DirectoryEntry(name=child.name, path=str(child)))
        except OSError:
            continue  # unreadable entries (recycle bins, ACL-locked dirs) — skip
    return DirectoryListing(
        path=str(base), parent=_parent_of(base), directories=directories
    )


@router.get(f"{API_PREFIX}/dialog/directories")
async def list_directories(path: str = "") -> DirectoryListing:
    try:
        return await asyncio.to_thread(_list_directories_blocking, path)
    except ApiError:
        raise
    except PermissionError as err:
        raise ApiError(403, f"Permission denied: {err}") from err
    except OSError as err:
        raise ApiError(500, f"Directory listing failed: {err}") from err


def _reveal_folder_blocking(path: str) -> None:
    """Open ``path`` in the OS file manager; must be an existing directory."""
    from pathlib import Path

    resolved = Path(path)
    if not resolved.is_absolute():
        raise ApiError(400, "Folder path must be absolute")
    if not resolved.is_dir():
        raise ApiError(404, f"Not a directory: {path}")
    if sys.platform == "win32":
        os.startfile(str(resolved))  # noqa: S606 - explorer, intentional
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(resolved)])  # noqa: S603
    else:
        subprocess.Popen(["xdg-open", str(resolved)])  # noqa: S603


@router.post(f"{API_PREFIX}/dialog/open-folder")
async def open_folder(body: OpenFolderRequest) -> dict:
    try:
        await asyncio.to_thread(_reveal_folder_blocking, body.path)
    except ApiError:
        raise
    except Exception as err:  # noqa: BLE001 - platform openers vary widely
        raise ApiError(500, f"Failed to open folder: {err}") from err
    return {"ok": True}
