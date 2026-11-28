"""British Geological Survey: the AGS export service at agsapi.bgs.ac.uk.

The service exports at most ``EXPORT_LIMIT`` boreholes per polygon request, so
an area holding more is planned as a set of smaller cells first. Planning uses
the service's own count-only call, which costs one small request per cell and
lets a pull say what it will do before it downloads anything.
"""

from __future__ import annotations

import io
import json
import shutil
import urllib.parse
import zipfile
from dataclasses import dataclass
from pathlib import Path

from . import holes, layout, store
from .http import PoliteClient, UpstreamError

API = "https://agsapi.bgs.ac.uk/v7/ags_export_by_polygon/"
EXPORT_LIMIT = 50
#: Deep enough to separate boreholes a few metres apart; a cell still over the
#: limit at this depth is reported as skipped instead of being split forever.
MAX_DEPTH = 8
LICENCE = "Open Government Licence v3.0"
LICENCE_URL = (
    "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/"
)

Bbox = tuple[float, float, float, float]  # west, south, east, north (lon/lat)


def attribution(year: int) -> str:
    return f"Contains British Geological Survey materials ©NERC {year}"


def wkt(b: Bbox) -> str:
    w, s, e, n = b
    return f"POLYGON(({w} {s},{e} {s},{e} {n},{w} {n},{w} {s}))"


def _url(b: Bbox, count_only: bool) -> str:
    params = {"polygon": wkt(b)}
    if count_only:
        params["count_only"] = "true"
    return API + "?" + urllib.parse.urlencode(params)


def count(client: PoliteClient, b: Bbox) -> int:
    body = client.get(_url(b, count_only=True))
    try:
        return int(json.loads(body)["count"])
    except (ValueError, KeyError, TypeError) as e:
        raise UpstreamError(f"unexpected count response: {body[:200]!r}") from e


@dataclass
class Plan:
    cells: list[tuple[Bbox, int]]
    skipped: list[tuple[Bbox, int]]
    total: int


class TooLarge(Exception):
    def __init__(self, total: int, max_holes: int) -> None:
        super().__init__(
            f"area holds {total} boreholes, over the --max-holes cap of {max_holes}; "
            "narrow the area or raise the cap deliberately"
        )
        self.total = total


def plan(client: PoliteClient, b: Bbox, max_holes: int) -> Plan:
    total = count(client, b)
    if total > max_holes:
        raise TooLarge(total, max_holes)
    out = Plan(cells=[], skipped=[], total=total)
    _split(client, b, total, 0, out)
    return out


def _split(client: PoliteClient, b: Bbox, n: int, depth: int, out: Plan) -> None:
    if n == 0:
        return
    if n <= EXPORT_LIMIT:
        out.cells.append((b, n))
        return
    if depth >= MAX_DEPTH:
        out.skipped.append((b, n))
        return
    w, s, e, nn = b
    mx, my = (w + e) / 2, (s + nn) / 2
    for q in ((w, s, mx, my), (mx, s, e, my), (w, my, mx, nn), (mx, my, e, nn)):
        _split(client, q, count(client, q), depth + 1, out)


def _unpack_cells(
    client: PoliteClient, p: Plan, stage: Path, keep_archives: bool
) -> tuple[list[str], int]:
    files: list[str] = []
    refused = 0
    unpacked = 0
    for i, (cell, _n) in enumerate(p.cells):
        body = client.get(_url(cell, False))
        try:
            archive = zipfile.ZipFile(io.BytesIO(body))
        except zipfile.BadZipFile as e:
            raise UpstreamError("BGS answered with something that is not a zip") from e
        if keep_archives:
            stage.mkdir(parents=True, exist_ok=True)
            (stage / f"cell{i:03d}.zip").write_bytes(body)
            files.append(f"cell{i:03d}.zip")
            continue
        seen: set[str] = set()
        for info in archive.infolist():
            if info.is_dir():
                continue
            member = store.safe_member(info.filename)
            # A second member of the same name would overwrite the first.
            if member is None or str(member) in seen:
                refused += 1
                continue
            seen.add(str(member))
            unpacked += info.file_size
            if unpacked > store.MAX_UNPACKED_BYTES:
                raise store.UnsafeArchive("BGS export expands past the unpack limit")
            target = stage / f"cell{i:03d}" / member
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(info))
            files.append(str(target.relative_to(stage)))
    return files, refused


def pull(
    client: PoliteClient, name: str, b: Bbox, p: Plan, files_as: str = "as-sent"
) -> dict:
    """Download every planned cell into the mirror and write its record.

    One project can span several cells, and each cell's export of it holds only
    that cell's boreholes under the same file name, so cells are kept in their
    own directories rather than overwriting one another.
    """
    directory = store.dataset_dir("bgs", name)
    stage = store.staging(directory)
    try:
        files, refused = _unpack_cells(client, p, stage, files_as == "archives")
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    unmerged: dict[str, str] = {}
    if files_as == "per-project":
        # BGS names each project's file after the project, so the same name in
        # two cells is the same project in two pieces.
        groups: dict[str, list[str]] = {}
        for rel in files:
            if rel.lower().endswith(".ags"):
                groups.setdefault(Path(rel).name, []).append(rel)
        _merged, unmerged = layout.merge_groups(stage, groups)
        files = layout.files_in(stage)
    index = holes.build(stage, files)
    before = len(files)
    files = holes.drop_duplicate_files(stage, index, files)
    holes.write(stage, index)
    unique = sum(row["duplicate_of"] is None for row in index["holes"])
    fetched = store.now()
    record = {
        "source": "bgs",
        "name": name,
        "layout": files_as,
        "unmerged_projects": unmerged,
        "bbox": list(b),
        "boreholes": p.total,
        # Counted from the files by BGS_LOCA_ID. A hole on a shared cell edge can
        # arrive in both cells; the second copy is marked, never counted.
        "boreholes_unique": unique,
        "duplicate_holes": len(index["holes"]) - unique,
        "duplicate_files_removed": before - len(files),
        "unindexed_files": sorted(index["unreadable"]),
        "cells": len(p.cells),
        "skipped_cells": [{"bbox": list(c), "boreholes": n} for c, n in p.skipped],
        "refused_archive_members": refused,
        "files": files,
        "fetched_at": fetched,
        "requests": client.requests_made,
        "licence": LICENCE,
        "licence_url": LICENCE_URL,
        "attribution": attribution(int(fetched[:4])),
        "origin": "https://agsapi.bgs.ac.uk/",
    }
    store.write_record(stage, record)
    store.commit(stage, directory)
    return record
