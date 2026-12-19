"""Where the program keeps its files: program files and user data.

Two cases:

- Source copy (`python foam_studio.py`, «OpenFOAM Studio.bat»): the program
  folder is the repository folder, and the data (cases, projects, session,
  saved meshes) stays next to it, as before.
- Installed copy (PyInstaller, `sys.frozen`): the program folder is the
  install folder. The installer replaces it on an update and removes it on
  uninstall, so the data goes to the Documents folder of the user:
  Documents/OpenFOAM Studio/{cases,projects,session,meshes}. The settings
  file stays where fs_settings keeps it (%APPDATA%\\OpenFOAM Studio).

Environment:
    FS_DATA_DIR   a folder for the data (tests, portable use)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "OpenFOAM Studio"

# The folder of the program on a server and in WSL (bash text: the shell
# expands $HOME): the queue (.queue), the saved meshes (meshes) and foamdist
# (bin). fs_queue_runner, which lives alone on the server, has its own copy
# (tests/test_queue.py). The runs go into the runs folder (runs_root()); by
# default that is this folder too.
REMOTE_ROOT = "$HOME/openfoam-studio"
# The same folder in a text for the person.
REMOTE_SHOWN = "~/openfoam-studio"
FROZEN = bool(getattr(sys, "frozen", False))

# The setting with the runs folder on the server and in WSL («Settings →
# Server»). Empty: REMOTE_ROOT.
RUNS_KEY = "server_runs_dir"

# The first folder of an absolute path that cannot hold the runs: the
# program deletes and replaces run folders in the runs folder.
_SYSTEM_DIRS = {"bin", "boot", "dev", "etc", "lib", "lib32", "lib64",
                "libx32", "proc", "root", "run", "sbin", "sys", "usr", "var",
                "snap", "lost+found"}


def _part_ok(part: str) -> bool:
    """One folder name: a word character first, then word characters, dots
    and hyphens (no space, no quote, no «..»)."""
    import re
    return bool(re.fullmatch(r"[\w][\w.-]*", part, re.UNICODE))


def parse_runs_dir(text: str) -> str:
    """The runs folder as the person writes it («~/cfd/runs», «/data/cfd»),
    in a normal form. "" for the default (REMOTE_ROOT). ValueError with the
    reason for a folder that the program must not use."""
    from fs_i18n import tr
    t = str(text or "").strip()
    if not t:
        return ""
    if t.startswith("$HOME"):
        t = "~" + t[len("$HOME"):]
    if t.startswith("~"):
        head, rest = "~", t[1:]
    elif t.startswith("/"):
        head, rest = "", t
    else:
        raise ValueError(tr("Start the folder with ~/ (your home folder on "
                            "the server) or with / (a full path)."))
    if rest and not rest.startswith("/"):
        raise ValueError(tr("Start the folder with ~/ (your home folder on "
                            "the server) or with / (a full path)."))
    parts = [p for p in rest.split("/") if p]
    bad = [p for p in parts if not _part_ok(p)]
    if bad:
        raise ValueError(tr("“{part}” is not a valid folder name. Use "
                            "letters, digits, «_», «.» and «-»; no spaces.",
                            part=bad[0]))
    if head == "~" and not parts:
        raise ValueError(tr("Give a folder in your home folder, for example "
                            "~/cfd-runs: the program deletes and replaces "
                            "run folders in this folder."))
    if head == "":
        if len(parts) < 2 or parts[0] in _SYSTEM_DIRS or (
                parts[0] == "home" and len(parts) < 3):
            raise ValueError(tr("“{folder}” cannot hold the runs: the "
                                "program deletes and replaces run folders "
                                "in this folder. Give a folder for the runs "
                                "only, for example /data/cfd-runs.",
                                folder=t))
    shown = head + "/" + "/".join(parts)
    return "" if shown == REMOTE_SHOWN else shown


def _runs_setting() -> str:
    try:
        import fs_settings
        return parse_runs_dir(fs_settings.get(RUNS_KEY) or "")
    except Exception:                                      # noqa: BLE001
        # A bad value in the file: the default folder, not a run in a
        # folder that the check refuses.
        return ""


def runs_shown() -> str:
    """The runs folder in a text for the person (~/…)."""
    return _runs_setting() or REMOTE_SHOWN


def runs_root() -> str:
    """The runs folder as bash text ($HOME/…): each run is one folder
    directly in it."""
    shown = runs_shown()
    return "$HOME" + shown[1:] if shown.startswith("~") else shown


def run_roots() -> list:
    """The folders where runs can be (bash text): the runs folder and, when
    the setting gives another folder, REMOTE_ROOT (the runs from before the
    change stay visible, downloadable and removable)."""
    first = runs_root()
    return [first] if first == REMOTE_ROOT else [first, REMOTE_ROOT]


def program_dir() -> Path:
    """The folder of the program files (read only in an installed copy).

    Frozen: the folder of the bundled modules and data (PyInstaller
    `_MEIPASS`). Source: the folder of this file.
    """
    if FROZEN:
        return Path(getattr(sys, "_MEIPASS", os.path.dirname(sys.executable)))
    return Path(__file__).resolve().parent


def documents_dir() -> Path:
    """The Documents folder of the user (also when OneDrive moved it)."""
    try:
        from PySide6.QtCore import QStandardPaths
        loc = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.DocumentsLocation)
        if loc:
            return Path(loc)
    except Exception:                                      # noqa: BLE001
        pass
    return Path(os.path.expanduser("~")) / "Documents"


def data_dir() -> Path:
    """The folder for cases, projects, the session and saved meshes."""
    env = os.environ.get("FS_DATA_DIR", "").strip()
    if env:
        return Path(env)
    if FROZEN:
        return documents_dir() / APP_NAME
    return Path(__file__).resolve().parent

