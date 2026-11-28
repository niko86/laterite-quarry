"""Netherlands Enterprise Agency (RVO): offshore wind site-investigation data.

RVO has no data API and its robots.txt disallows ``/search``, so this source is
a hand-curated catalogue of direct file links and nothing else. Coverage is
whatever the catalogue lists; extending it is a reviewed edit, not a crawl.
"""

from __future__ import annotations

import io
import json
import shutil
from importlib import resources

from . import holes, layout, store
from .http import PoliteClient, UpstreamError


class MissingExtra(Exception):
    pass


def catalogue() -> dict:
    text = (
        resources.files(__package__).joinpath("rvo_catalogue.json").read_text("utf-8")
    )
    return json.loads(text)


def entry(name: str) -> dict | None:
    return next((d for d in catalogue()["datasets"] if d["name"] == name), None)


def pull(client: PoliteClient, item: dict, files_as: str = "as-sent") -> dict:
    if item["format"] != "7z":
        raise ValueError(f"unsupported archive format: {item['format']}")
    try:
        import py7zr
    except ImportError as e:
        raise MissingExtra(
            "RVO archives are .7z; install the extra: pip install 'laterite-quarry[rvo]'"
        ) from e
    cat = catalogue()
    directory = store.dataset_dir("rvo", item["name"])
    body = client.get(item["url"])
    stage = store.staging(directory)
    try:
        with py7zr.SevenZipFile(io.BytesIO(body)) as archive:
            members = [m for m in archive.list() if not m.is_directory]
            wanted = [
                m.filename for m in members if store.safe_member(m.filename) is not None
            ]
            refused = len(members) - len(wanted)
            if sum(m.uncompressed for m in members) > store.MAX_UNPACKED_BYTES:
                raise store.UnsafeArchive(
                    f"{item['name']} expands past the unpack limit"
                )
            if wanted:
                archive.extract(path=stage, targets=wanted)
    except py7zr.exceptions.ArchiveError as e:
        shutil.rmtree(stage, ignore_errors=True)
        raise UpstreamError(
            f"{item['name']}: RVO sent a file that is not a 7z archive"
        ) from e
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    files = sorted(str(p.relative_to(stage)) for p in stage.rglob("*") if p.is_file())
    unmerged: dict[str, str] = {}
    if files_as == "per-project":
        # An RVO deliverable is one project, delivered as a file per borehole.
        parts = [rel for rel in files if rel.lower().endswith(".ags")]
        _merged, unmerged = layout.merge_groups(stage, {f"{item['name']}.ags": parts})
        files = layout.files_in(stage)
    index = holes.build(stage, files)
    holes.write(stage, index)
    record = {
        "source": "rvo",
        "layout": files_as,
        "unmerged_projects": unmerged,
        "boreholes_unique": sum(r["duplicate_of"] is None for r in index["holes"]),
        "unindexed_files": sorted(index["unreadable"]),
        "name": item["name"],
        "title": item["title"],
        "files": files,
        "refused_archive_members": refused,
        "fetched_at": store.now(),
        "requests": client.requests_made,
        "licence": cat["licence"],
        "licence_url": cat["licence_url"],
        "attribution": f"Source: Netherlands Enterprise Agency (RVO), data by {item['contractor']}",
        "origin": item["listed_on"],
    }
    store.write_record(stage, record)
    store.commit(stage, directory)
    return record
