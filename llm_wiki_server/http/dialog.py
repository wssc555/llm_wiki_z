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
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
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


class DirectoryDialogRequest(BaseModel):
    title: str = ""
    initialDir: str = ""


class DirectoryDialogResponse(BaseModel):
    path: str | None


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
