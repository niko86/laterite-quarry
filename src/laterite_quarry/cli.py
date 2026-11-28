"""``quarry``: pull public AGS4 datasets into a local mirror, politely.

Exit codes follow ``lat`` where the meaning is shared: 0 ok · 1 findings
(``check``) · 2 usage error · 3 not found, or a file could not be read or
written · 4 ``check`` met a file it could not read as AGS4 · 5 a pull refused
by its own size cap, or a missing optional dependency · 7 the upstream site
failed, the request budget ran out, or a request or archive was refused.

Every command prints a provenance envelope under ``--json``:
``{"meta": {"source": "live" | "local", ...}, "results": ...}``. ``--agent`` is
``--json`` in compact form, for a caller that pays per token.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__, bgs, holes, layout, rvo, store
from .http import USER_AGENT, BudgetExceeded, PoliteClient, Refused, UpstreamError

MIN_INTERVAL = 1.0  # seconds; the floor on --interval
OK, FINDINGS, NOT_FOUND, BAD_DATA, BAD_ARGS, UPSTREAM = 0, 1, 3, 4, 5, 7


def _name(text: str) -> str:
    try:
        return store.check_name(text)
    except store.BadName as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _interval(text: str) -> float:
    try:
        seconds = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a number of seconds") from None
    if not seconds >= MIN_INTERVAL:
        raise argparse.ArgumentTypeError(
            f"the gap between requests may not be under {MIN_INTERVAL:g} s: "
            "neither site publishes a rate limit, so this tool keeps its own"
        )
    return seconds


def _bbox(text: str) -> bgs.Bbox:
    try:
        w, s, e, n = (float(x) for x in text.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(
            "expected west,south,east,north in decimal degrees"
        ) from None
    if not (-180 <= w < e <= 180 and -90 <= s < n <= 90):
        raise argparse.ArgumentTypeError(
            "bbox must be lon/lat with west<east, south<north"
        )
    return (w, s, e, n)


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print a JSON envelope")
    common.add_argument("--agent", action="store_true", help="compact JSON, no prose")
    common.add_argument("--select", help="comma-separated fields to keep in results")
    net = argparse.ArgumentParser(add_help=False)
    net.add_argument(
        "--interval",
        type=_interval,
        default=2.0,
        help="seconds between requests to one host",
    )
    net.add_argument(
        "--budget", type=int, default=40, help="most requests this run may make"
    )

    p = argparse.ArgumentParser(
        prog="quarry", description=__doc__.split("\n\n")[0], allow_abbrev=False
    )
    p.add_argument("--version", action="version", version=f"quarry {__version__}")
    sub = p.add_subparsers(dest="verb", required=True)

    b = sub.add_parser(
        "bgs", allow_abbrev=False, help="British Geological Survey AGS export"
    ).add_subparsers(dest="action", required=True)
    c = b.add_parser(
        "count",
        allow_abbrev=False,
        parents=[common, net],
        help="count boreholes in an area",
    )
    c.add_argument("--bbox", type=_bbox, required=True)
    pl = b.add_parser(
        "pull",
        allow_abbrev=False,
        parents=[common, net],
        help="download an area into the mirror",
    )
    pl.add_argument("name", type=_name, help="what to call this dataset locally")
    pl.add_argument("--bbox", type=_bbox, required=True)
    pl.add_argument(
        "--max-holes", type=int, default=200, help="refuse areas holding more than this"
    )
    pl.add_argument(
        "--dry-run", action="store_true", help="plan and report, download nothing"
    )
    pl.add_argument(
        "--refresh", action="store_true", help="fetch again even if mirrored"
    )
    pl.add_argument(
        "--files",
        choices=layout.LAYOUTS,
        default="as-sent",
        help="as-sent: files exactly as BGS supplied them (default); per-project: "
        "one merged AGS4 file per project; archives: the downloaded zips, unopened",
    )

    r = sub.add_parser(
        "rvo", allow_abbrev=False, help="RVO offshore wind datasets (curated list)"
    ).add_subparsers(dest="action", required=True)
    r.add_parser(
        "list", allow_abbrev=False, parents=[common], help="list the catalogue"
    )
    rp = r.add_parser(
        "pull",
        allow_abbrev=False,
        parents=[common, net],
        help="download one catalogue dataset",
    )
    rp.add_argument("name")
    rp.add_argument("--dry-run", action="store_true")
    rp.add_argument("--refresh", action="store_true")
    rp.add_argument(
        "--files",
        choices=layout.LAYOUTS[:2],
        default="as-sent",
        help="as-sent: one file per borehole, as supplied (default); per-project: "
        "one merged AGS4 file",
    )

    sub.add_parser(
        "list", allow_abbrev=False, parents=[common], help="list mirrored datasets"
    )
    ho = sub.add_parser(
        "holes", allow_abbrev=False, parents=[common], help="list a dataset's boreholes"
    )
    ho.add_argument("dataset", help="source/name, e.g. bgs/euston")
    ho.add_argument(
        "--all", action="store_true", help="include second copies of a hole"
    )
    ci = sub.add_parser(
        "cite",
        allow_abbrev=False,
        parents=[common],
        help="licence and attribution for a dataset",
    )
    ci.add_argument("dataset", help="source/name, e.g. bgs/euston")
    ch = sub.add_parser(
        "check",
        allow_abbrev=False,
        parents=[common],
        help="validate a mirrored dataset with laterite",
    )
    ch.add_argument("dataset")
    sub.add_parser(
        "doctor",
        allow_abbrev=False,
        parents=[common],
        help="show configuration; makes no requests",
    )
    return p


def _emit(args: argparse.Namespace, meta: dict, results: object, text: str) -> None:
    if args.select:
        keep = args.select.split(",")
        if isinstance(results, list):
            results = [{k: row[k] for k in keep if k in row} for row in results]
        elif isinstance(results, dict):
            results = {k: results[k] for k in keep if k in results}
    if args.agent:
        print(json.dumps({"meta": meta, "results": results}, separators=(",", ":")))
    elif args.json or args.select:  # selecting fields only means something as JSON
        print(json.dumps({"meta": meta, "results": results}, indent=2))
    else:
        print(text)


def _client(args: argparse.Namespace) -> PoliteClient:
    return PoliteClient(
        min_interval=args.interval,
        budget=args.budget,
        stamps=store.home() / ".last-requests.json",
    )


def _find(dataset: str) -> tuple[Path, dict] | None:
    source, _, name = dataset.partition("/")
    try:
        directory = store.dataset_dir(source, name)
    except store.BadName:
        return None
    record = store.read_record(directory)
    return (directory, record) if record else None


def _live(client: PoliteClient) -> dict:
    return {
        "source": "live",
        "fetched_at": store.now(),
        "requests": client.requests_made,
    }


def _run(args: argparse.Namespace, client: PoliteClient | None = None) -> int:
    local = {"source": "local"}

    if args.verb == "bgs" and args.action == "count":
        client = client or _client(args)
        n = bgs.count(client, args.bbox)
        _emit(args, _live(client), {"boreholes": n}, f"{n} boreholes")
        return OK

    if args.verb == "bgs" and args.action == "pull":
        directory = store.dataset_dir("bgs", args.name)
        have = store.read_record(directory)
        if have and not args.refresh:
            _emit(
                args,
                {**local, "synced_at": have["fetched_at"]},
                have,
                f"bgs/{args.name} already mirrored ({have['fetched_at']}, files {have.get('layout', 'as-sent')}); --refresh to fetch again",
            )
            return OK
        client = client or _client(args)
        try:
            p = bgs.plan(client, args.bbox, args.max_holes)
        except bgs.TooLarge as e:
            print(f"quarry: {e}", file=sys.stderr)
            return BAD_ARGS
        skipped = sum(n for _c, n in p.skipped)
        summary = f"{p.total} boreholes in {len(p.cells)} download(s)"
        if p.skipped:  # said only when it happened; it is in the JSON either way
            summary += (
                f"; {len(p.skipped)} cell(s) skipped holding {skipped} borehole(s)"
            )
        if args.dry_run:
            plan = {
                "boreholes": p.total,
                "downloads": len(p.cells),
                "skipped_boreholes": skipped,
            }
            _emit(args, _live(client), plan, f"would fetch {summary}")
            return OK
        record = bgs.pull(client, args.name, args.bbox, p, args.files)
        _emit(
            args,
            _live(client),
            record,
            f"mirrored bgs/{args.name}: {summary}\n"
            + "".join(
                f"  {line}\n"
                for line in (
                    f"{record['duplicate_holes']} second cop(ies) of a hole marked"
                    if record["duplicate_holes"]
                    else "",
                    f"{record['duplicate_files_removed']} duplicate file(s) removed"
                    if record["duplicate_files_removed"]
                    else "",
                    f"{len(record['unmerged_projects'])} project(s) could not be merged, kept as sent"
                    if record["unmerged_projects"]
                    else "",
                )
                if line
            )
            + f"  {record['boreholes_unique']} hole(s) in {len(record['files'])} file(s), "
            f"{record['layout']}: {directory}",
        )
        return OK

    if args.verb == "rvo" and args.action == "list":
        rows = rvo.catalogue()["datasets"]
        _emit(
            args, local, rows, "\n".join(f"{d['name']:<14} {d['title']}" for d in rows)
        )
        return OK

    if args.verb == "rvo" and args.action == "pull":
        item = rvo.entry(args.name)
        if item is None:
            print(
                f"quarry: no RVO dataset named {args.name!r}; see `quarry rvo list`",
                file=sys.stderr,
            )
            return NOT_FOUND
        have = store.read_record(store.dataset_dir("rvo", args.name))
        if have and not args.refresh:
            _emit(
                args,
                {**local, "synced_at": have["fetched_at"]},
                have,
                f"rvo/{args.name} already mirrored ({have['fetched_at']}, files {have.get('layout', 'as-sent')}); --refresh to fetch again",
            )
            return OK
        if args.dry_run:
            _emit(
                args,
                local,
                {"downloads": 1, "url": item["url"]},
                f"would fetch 1 archive: {item['url']}",
            )
            return OK
        client = client or _client(args)
        try:
            record = rvo.pull(client, item, args.files)
        except rvo.MissingExtra as e:
            print(f"quarry: {e}", file=sys.stderr)
            return BAD_ARGS
        _emit(
            args,
            _live(client),
            record,
            f"mirrored rvo/{args.name}: {len(record['files'])} file(s)",
        )
        return OK

    if args.verb == "list":
        rows, broken = store.records()
        text = "\n".join(
            f"{r['source']}/{r['name']:<20} {len(r['files']):>4} files  {r['fetched_at']}"
            for r in rows
        )
        note = (
            f"\n{broken} dataset folder(s) without a readable record" if broken else ""
        )
        _emit(
            args,
            {**local, "unreadable_records": broken},
            rows,
            (text or "nothing mirrored yet") + note,
        )
        return OK

    if args.verb == "doctor":
        info = {
            "version": __version__,
            "home": str(store.home()),
            "user_agent": USER_AGENT,
            "mirrored": len(store.records()[0]),
        }
        _emit(args, local, info, "\n".join(f"{k}: {v}" for k, v in info.items()))
        return OK

    found = _find(args.dataset)
    if found is None:
        print(
            f"quarry: {args.dataset!r} is not mirrored; see `quarry list`",
            file=sys.stderr,
        )
        return NOT_FOUND
    directory, record = found

    if args.verb == "holes":
        index = holes.read(directory)
        if index is None:
            print(
                f"quarry: {args.dataset} has no hole index; pull it again with --refresh",
                file=sys.stderr,
            )
            return NOT_FOUND
        rows = [r for r in index["holes"] if args.all or r["duplicate_of"] is None]
        hidden = len(index["holes"]) - len(rows)
        lines = [f"{'HOLE':<12} {'TYPE':<6} {'DEPTH':>7}  {'GROUPS':<26} PROJECT"]
        for r in rows:
            depth = "" if r["fdep"] is None else f"{float(r['fdep']):.2f}"
            mark = " (copy)" if r["duplicate_of"] else ""
            lines.append(
                f"{str(r['hole'] or '-')[:12]:<12} {str(r['type'] or '-')[:6]:<6} {depth:>7}  "
                f"{' '.join(r['groups'])[:26]:<26} {str(r['project'] or '-')[:60]}{mark}"
            )
        lines.append(
            f"{len(rows)} hole(s); {hidden} second cop(ies) hidden; "
            f"{len(index['unreadable'])} file(s) could not be indexed"
        )
        meta = {
            **local,
            "hidden_copies": hidden,
            "unindexed_files": len(index["unreadable"]),
        }
        _emit(args, meta, rows, "\n".join(lines))
        return OK

    if args.verb == "cite":
        cite = {
            k: record[k]
            for k in ("attribution", "licence", "licence_url", "origin", "fetched_at")
        }
        text = f"{cite['attribution']}. Licence: {cite['licence']} ({cite['licence_url']}). Retrieved {cite['fetched_at'][:10]} from {cite['origin']}"
        _emit(args, local, cite, text)
        return OK

    # check
    import laterite

    rows, errors, skipped, unreadable = [], 0, 0, 0
    for rel in record["files"]:
        if not rel.lower().endswith(".ags"):
            skipped += 1
            continue
        try:
            report = laterite.read(directory / rel).validate().report
        except Exception as e:
            unreadable += 1
            rows.append({"file": rel, "unreadable": f"{type(e).__name__}: {e}"})
            continue
        errors += report.errors
        rows.append(
            {
                "file": rel,
                "errors": report.errors,
                "warnings": report.warnings,
                "rules": {k: len(v) for k, v in report.by_rule().items()},
            }
        )
    text = "\n".join(
        f"  unreadable: {r['unreadable']}  {r['file']}"
        if "unreadable" in r
        else f"{r['errors']:>6} errors {r['warnings']:>4} warnings  {r['file']}"
        for r in rows
    )
    _emit(
        args,
        {**local, "skipped_non_ags": skipped, "unreadable": unreadable},
        rows,
        f"{text}\n{len(rows) - unreadable} AGS file(s) checked, {unreadable} unreadable, "
        f"{skipped} non-AGS file(s) skipped",
    )
    if unreadable:
        return BAD_DATA
    return FINDINGS if errors else OK


def main(argv: list[str] | None = None, client: PoliteClient | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Most of Britain is west of Greenwich, so a bbox usually starts with a minus
    # sign, which argparse would read as an option. Bind the value to its flag.
    i = 0
    while i < len(argv) - 1:
        if argv[i] == "--bbox":
            argv[i : i + 2] = [f"--bbox={argv[i + 1]}"]
        i += 1
    args = _build_parser().parse_args(argv)
    try:
        return _run(args, client)
    except (UpstreamError, BudgetExceeded, Refused, store.UnsafeArchive) as e:
        print(f"quarry: {e}", file=sys.stderr)
        return UPSTREAM
    except OSError as e:
        print(f"quarry: {e}", file=sys.stderr)
        return NOT_FOUND


if __name__ == "__main__":
    sys.exit(main())
