"""The local mirror: raw files kept verbatim, plus one manifest that cites them.

Nothing is fetched twice. A dataset directory holding a ``dataset.json`` is the
record that the pull finished, and it carries the licence and attribution with
the data so neither can be separated from it later.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath


def home() -> Path:
    env = os.environ.get("QUARRY_HOME")
    if env:
        return Path(env)
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "laterite-quarry"


#: A dataset name is one plain path component. A pull replaces the directory
#: it names, so a name that could point anywhere else ("..", "a/b", an absolute
#: path, an empty string) must never reach the filesystem.
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
SOURCES = ("bgs", "rvo")


class BadName(ValueError):
    pass


def check_name(name: str) -> str:
    if not _NAME.fullmatch(name):
        raise BadName(
            f"{name!r} is not a dataset name: use 1-64 of a-z, 0-9, '-' and '_', "
            "starting with a letter or digit"
        )
    return name


def dataset_dir(source: str, name: str) -> Path:
    if source not in SOURCES:
        raise BadName(f"{source!r} is not a source: use one of {', '.join(SOURCES)}")
    return home() / source / check_name(name)


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


#: Most an archive may expand to. Archives come from the network, and a small
#: one can be built to unpack into far more than the disk holds.
MAX_UNPACKED_BYTES = 2 * 1024 * 1024 * 1024


class UnsafeArchive(Exception):
    pass


def staging(directory: Path) -> Path:
    """An empty sibling directory to build a dataset in before it replaces ``directory``."""
    # A leading dot cannot begin a dataset name, so staging never collides with one.
    stage = directory.with_name(f".{directory.name}.partial")
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    return stage


def commit(stage: Path, directory: Path) -> None:
    """Replace ``directory`` with the finished ``stage``.

    A pull that fails part-way leaves the previous mirror untouched, and a
    refresh cannot leave files behind from the pull it replaces.
    """
    if directory.exists():
        shutil.rmtree(directory)
    stage.replace(directory)


def write_record(directory: Path, record: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    tmp = directory / "dataset.json.tmp"
    tmp.write_text(json.dumps(record, indent=2) + "\n", "utf-8")
    tmp.replace(directory / "dataset.json")


_REQUIRED = ("source", "name", "files", "fetched_at", "licence", "attribution")


def read_record(directory: Path) -> dict | None:
    """The dataset's record, or None if it is missing or cannot be trusted.

    A record that is cut short or lacks its fields is treated as no record: the
    dataset then reads as not mirrored, and the next pull replaces it.
    """
    try:
        record = json.loads((directory / "dataset.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or any(k not in record for k in _REQUIRED):
        return None
    return record


def records() -> tuple[list[dict], int]:
    """Every readable record, and how many dataset directories had none."""
    good: list[dict] = []
    broken = 0
    for source in SOURCES:
        folder = home() / source
        if not folder.is_dir():
            continue
        for directory in sorted(folder.iterdir()):
            if not directory.is_dir() or not _NAME.fullmatch(directory.name):
                continue
            record = read_record(directory)
            if record is None:
                broken += 1
            else:
                good.append(record)
    return good, broken


def safe_member(name: str) -> PurePosixPath | None:
    """An archive member's path if it stays inside the extraction directory.

    Archives come from the network, so a member named ``../../x`` or ``/etc/x``
    is refused rather than trusted.
    """
    path = PurePosixPath(name.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts or not path.parts:
        return None
    # "C:\\x" is relative on POSIX but names a drive root on Windows.
    if PureWindowsPath(name).drive or ":" in path.parts[0]:
        return None
    return path
