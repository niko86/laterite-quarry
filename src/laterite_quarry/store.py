"""The local mirror: raw files kept verbatim, plus one manifest that cites them.

Nothing is fetched twice. A dataset directory holding a ``dataset.json`` is the
record that the pull finished, and it carries the licence and attribution with
the data so neither can be separated from it later.
"""

from __future__ import annotations

import json
import os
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
