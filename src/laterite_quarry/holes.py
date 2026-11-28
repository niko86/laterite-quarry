"""An index of the boreholes in a mirrored dataset, one row per hole.

BGS gives every borehole it holds its own identifier, ``BGS_LOCA_ID``, unique
across all projects. A large area is fetched as several cells, and a borehole
on a shared cell edge can come back in both; the identifier is what tells the
second copy from a different hole. The index keeps the first copy of each and
marks the rest.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

#: The columns worth having when choosing a hole, where the file has them.
_WANTED = ("LOCA_TYPE", "LOCA_FDEP", "LOCA_NATE", "LOCA_NATN", "LOCA_GL")


def _clean(value: object) -> object:
    return None if value is None or value == "" or value != value else value


def _read(path: Path) -> tuple[list[dict[str, Any]], str | None]:
    import laterite

    try:
        ags = laterite.read(path)
        if "LOCA" not in ags.groups:
            return [], "no LOCA group"
        loca = ags["LOCA"]
        proj = ags["PROJ"].row(0, named=True) if "PROJ" in ags.groups else {}
        counts = {
            code: dict(ags[code].group_by("LOCA_ID").len().iter_rows())
            for code in ags.groups
            if code != "LOCA" and "LOCA_ID" in ags[code].columns
        }
    except Exception as e:
        return [], f"{type(e).__name__}: {e}"
    rows = []
    for row in loca.iter_rows(named=True):
        hole = _clean(row.get("LOCA_ID"))
        rows.append(
            {
                # BGS's own identifier where the file has one, else the hole's ID
                # qualified by its project, which is as unique as the data allows.
                "id": str(
                    _clean(row.get("BGS_LOCA_ID"))
                    or f"{_clean(proj.get('PROJ_ID'))}:{hole}"
                ),
                "hole": hole,
                "project": _clean(proj.get("PROJ_NAME")) or _clean(proj.get("PROJ_ID")),
                "project_id": _clean(proj.get("BGS_PROJ_ID"))
                or _clean(proj.get("PROJ_ID")),
                **{
                    k.removeprefix("LOCA_").lower(): _clean(row.get(k)) for k in _WANTED
                },
                "groups": sorted(c for c, per in counts.items() if per.get(hole)),
            }
        )
    return rows, None


def build(directory: Path, files: list[str]) -> dict[str, Any]:
    """Index every hole in ``files`` (paths under ``directory``), first copy first."""
    seen: dict[str, str] = {}
    holes: list[dict[str, Any]] = []
    unreadable: dict[str, str] = {}
    for rel in files:
        if not rel.lower().endswith(".ags"):
            continue
        rows, error = _read(directory / rel)
        if error:
            unreadable[rel] = error
        for row in rows:
            row["file"] = rel
            row["duplicate_of"] = seen.get(row["id"])
            seen.setdefault(row["id"], rel)
            holes.append(row)
    return {"holes": holes, "unreadable": unreadable}


def drop_duplicate_files(
    directory: Path, index: dict[str, Any], files: list[str]
) -> list[str]:
    """Delete each file whose every hole is a second copy; return the files kept.

    A file with even one hole seen nowhere else is kept whole: this tool never
    rewrites the data it mirrors, so its duplicates stay marked in the index.
    """
    per_file: dict[str, list[bool]] = {}
    for row in index["holes"]:
        per_file.setdefault(row["file"], []).append(row["duplicate_of"] is not None)
    gone = {rel for rel, flags in per_file.items() if flags and all(flags)}
    for rel in gone:
        (directory / rel).unlink()
    index["holes"] = [row for row in index["holes"] if row["file"] not in gone]
    return [rel for rel in files if rel not in gone]


def write(directory: Path, index: dict[str, Any]) -> None:
    (directory / "holes.json").write_text(
        json.dumps(index, indent=1, default=str) + "\n", "utf-8"
    )


def read(directory: Path) -> dict[str, Any] | None:
    try:
        return json.loads((directory / "holes.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
