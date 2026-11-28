"""How a pull's files are laid out in the mirror.

``as-sent`` keeps every file exactly as the source supplied it. ``per-project``
merges the pieces of one project into a single AGS4 file with laterite's merge,
which matches rows by their KEY headings, so a borehole supplied twice lands
once. ``archives`` (BGS only) keeps the downloaded zips and unpacks nothing.
"""

from __future__ import annotations

from pathlib import Path

LAYOUTS = ("as-sent", "per-project", "archives")


def merge_groups(
    stage: Path, groups: dict[str, list[str]]
) -> tuple[list[str], dict[str, str]]:
    """Merge each group's files into ``projects/<name>``; return what merged and what did not.

    ``groups`` maps an output file name to the files (paths under ``stage``)
    that make it up. A group that will not merge is left exactly as it was and
    reported with the reason: a partial or guessed merge is worse than none.
    """
    import laterite

    merged: list[str] = []
    failed: dict[str, str] = {}
    out = stage / "projects"
    for name, parts in sorted(groups.items()):
        target = out / name
        try:
            if len(parts) == 1:
                data = (stage / parts[0]).read_bytes()
            else:
                data = laterite.merge(*[stage / part for part in parts]).bytes
        except Exception as e:
            failed[name] = f"{type(e).__name__}: {e}"
            continue
        out.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        for part in parts:
            (stage / part).unlink()
        merged.append(str(target.relative_to(stage)))
    return merged, failed


def files_in(stage: Path) -> list[str]:
    return sorted(
        str(p.relative_to(stage))
        for p in stage.rglob("*")
        if p.is_file() and p.name not in ("dataset.json", "holes.json")
    )
