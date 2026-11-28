"""The local mirror: raw files kept verbatim, plus one manifest that cites them.

Nothing is fetched twice. A dataset directory holding a ``dataset.json`` is the
record that the pull finished, and it carries the licence and attribution with
the data so neither can be separated from it later.
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath


def home() -> Path:
    env = os.environ.get("QUARRY_HOME")
    if env:
        return Path(env)
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "laterite-quarry"


def dataset_dir(source: str, name: str) -> Path:
    return home() / source / name


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


#: Most an archive may expand to. Archives come from the network, and a small
#: one can be built to unpack into far more than the disk holds.
MAX_UNPACKED_BYTES = 2 * 1024 * 1024 * 1024


class UnsafeArchive(Exception):
    pass


def staging(directory: Path) -> Path:
    """An empty sibling directory to build a dataset in before it replaces ``directory``."""
    stage = directory.with_name(directory.name + ".partial")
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


def read_record(directory: Path) -> dict | None:
    path = directory / "dataset.json"
    return json.loads(path.read_text("utf-8")) if path.exists() else None


def records() -> list[dict]:
    root = home()
    if not root.exists():
        return []
    return [
        json.loads(p.read_text("utf-8")) for p in sorted(root.glob("*/*/dataset.json"))
    ]


def safe_member(name: str) -> PurePosixPath | None:
    """An archive member's path if it stays inside the extraction directory.

    Archives come from the network, so a member named ``../../x`` or ``/etc/x``
    is refused rather than trusted.
    """
    path = PurePosixPath(name.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts or not path.parts:
        return None
    return path
