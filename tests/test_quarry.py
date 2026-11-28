"""No test here touches the network: the client's opener is always a fake."""

import io
import json
import urllib.parse
import urllib.request
import zipfile
from http.client import HTTPMessage

import pytest

from laterite_quarry import bgs, cli, rvo, store
from laterite_quarry.http import BudgetExceeded, PoliteClient, Refused, UpstreamError


class FakeBGS:
    """Boreholes as points; answers count and export the way the service does."""

    def __init__(self, points):
        self.points = points
        self.calls = []

    def __call__(self, url, timeout):
        self.calls.append(url)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        coords = q["polygon"][0].removeprefix("POLYGON((").removesuffix("))").split(",")
        xs = [float(c.split()[0]) for c in coords]
        ys = [float(c.split()[1]) for c in coords]
        inside = [
            p
            for p in self.points
            if min(xs) <= p[0] < max(xs) and min(ys) <= p[1] < max(ys)
        ]
        if "count_only" in q:
            return 200, json.dumps({"count": len(inside)}).encode(), {}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("proj.ags", f"{len(inside)} holes")
            z.writestr("../escape.txt", "nope")
        return 200, buf.getvalue(), {}


def client(opener, **kw):
    sleeps = []
    c = PoliteClient(opener=opener, sleep=sleeps.append, clock=lambda: 0.0, **kw)
    return c, sleeps


@pytest.fixture(autouse=True)
def quarry_home(tmp_path, monkeypatch):
    monkeypatch.setenv("QUARRY_HOME", str(tmp_path))
    return tmp_path


def test_requests_to_one_host_are_spaced():
    c, sleeps = client(lambda u, t: (200, b"x", {}), min_interval=2.0)
    c.get("https://agsapi.bgs.ac.uk/1")
    c.get("https://agsapi.bgs.ac.uk/2")
    assert sleeps == [2.0]


def test_retries_are_bounded_then_fail():
    c, _ = client(lambda u, t: (503, b"", {}), max_retries=2)
    with pytest.raises(UpstreamError):
        c.get("https://agsapi.bgs.ac.uk/")
    assert c.requests_made == 3


def test_client_refusal_is_not_retried():
    c, _ = client(lambda u, t: (404, b"", {}))
    with pytest.raises(UpstreamError):
        c.get("https://agsapi.bgs.ac.uk/")
    assert c.requests_made == 1


def test_budget_stops_the_run():
    c, _ = client(lambda u, t: (200, b"x", {}), budget=2)
    c.get("https://agsapi.bgs.ac.uk/1")
    c.get("https://agsapi.bgs.ac.uk/2")
    with pytest.raises(BudgetExceeded):
        c.get("https://agsapi.bgs.ac.uk/3")


def test_plan_splits_until_every_cell_fits():
    points = [(i / 100, i / 100) for i in range(1, 91)]  # 90 holes on a diagonal
    c, _ = client(FakeBGS(points))
    p = bgs.plan(c, (0.0, 0.0, 1.0, 1.0), max_holes=200)
    assert p.total == 90 and not p.skipped
    assert sum(n for _b, n in p.cells) == 90
    assert all(n <= bgs.EXPORT_LIMIT for _b, n in p.cells)


def test_plan_reports_a_cell_it_cannot_split():
    c, _ = client(FakeBGS([(0.5, 0.5)] * 60))  # 60 holes on one spot
    p = bgs.plan(c, (0.0, 0.0, 1.0, 1.0), max_holes=200)
    assert not p.cells and sum(n for _b, n in p.skipped) == 60


def test_oversized_area_is_refused_after_one_request():
    fake = FakeBGS([(0.5, 0.5)] * 300)
    c, _ = client(fake)
    assert (
        cli.main(["bgs", "pull", "big", "--bbox", "0,0,1,1"], client=c) == cli.BAD_ARGS
    )
    assert len(fake.calls) == 1


def test_pull_mirrors_once_and_refuses_unsafe_members(capsys, quarry_home):
    fake = FakeBGS([(0.2, 0.2), (0.8, 0.8)])
    c, _ = client(fake)
    argv = ["bgs", "pull", "site", "--bbox", "0,0,1,1", "--agent"]
    assert cli.main(argv, client=c) == cli.OK
    out = json.loads(capsys.readouterr().out)
    assert out["meta"]["source"] == "live"
    assert out["results"]["files"] == ["cell000/proj.ags"]
    assert out["results"]["refused_archive_members"] == 1
    assert not (quarry_home / "bgs" / "escape.txt").exists()

    before = len(fake.calls)
    assert cli.main(argv, client=c) == cli.OK
    assert json.loads(capsys.readouterr().out)["meta"]["source"] == "local"
    assert len(fake.calls) == before


def test_cite_carries_the_licence(capsys):
    c, _ = client(FakeBGS([(0.2, 0.2)]))
    cli.main(["bgs", "pull", "site", "--bbox", "0,0,1,1"], client=c)
    capsys.readouterr()
    assert cli.main(["cite", "bgs/site"]) == cli.OK
    text = capsys.readouterr().out
    assert "British Geological Survey" in text and "Open Government Licence" in text
    assert cli.main(["cite", "bgs/nope"]) == cli.NOT_FOUND


def test_rvo_catalogue_holds_only_direct_file_links():
    for d in rvo.catalogue()["datasets"]:
        assert d["url"].startswith("https://offshorewind.rvo.nl/file/download/")
        assert "/search" not in d["url"]


def test_safe_member():
    assert store.safe_member("a/b.ags") is not None
    assert store.safe_member("../b.ags") is None
    assert store.safe_member("/etc/passwd") is None


def test_bbox_west_of_greenwich_parses(capsys):
    c, _ = client(FakeBGS([(-0.5, 51.5)]))
    assert cli.main(["bgs", "count", "--bbox", "-1,51,0,52"], client=c) == cli.OK
    assert "1 boreholes" in capsys.readouterr().out


@pytest.mark.parametrize(
    "url",
    ["http://agsapi.bgs.ac.uk/x", "https://example.com/x", "file:///etc/passwd"],
)
def test_only_https_to_known_hosts(url):
    c, _ = client(lambda u, t: (200, b"x", {}))
    with pytest.raises(Refused):
        c.get(url)
    assert c.requests_made == 0


def test_failed_refresh_keeps_the_previous_mirror(quarry_home):
    c, _ = client(FakeBGS([(0.2, 0.2)]))
    assert cli.main(["bgs", "pull", "site", "--bbox", "0,0,1,1"], client=c) == cli.OK
    kept = (quarry_home / "bgs" / "site" / "cell000" / "proj.ags").read_text()

    def flaky(url, timeout):
        if "count_only" in url:
            return 200, json.dumps({"count": 1}).encode(), {}
        return 404, b"", {}

    c2, _ = client(flaky)
    argv = ["bgs", "pull", "site", "--bbox", "0,0,1,1", "--refresh"]
    assert cli.main(argv, client=c2) == cli.UPSTREAM
    assert (quarry_home / "bgs" / "site" / "cell000" / "proj.ags").read_text() == kept


def test_rvo_pull_unpacks_a_7z_and_records_its_licence(capsys, tmp_path):
    py7zr = pytest.importorskip("py7zr")
    src = tmp_path / "BH01.AGS"
    src.write_text('"GROUP","PROJ"')
    buf = io.BytesIO()
    with py7zr.SevenZipFile(buf, "w") as z:
        z.write(src, "BH01.AGS")
    c, _ = client(lambda u, t: (200, buf.getvalue(), {}))
    assert cli.main(["rvo", "pull", "hkz-wfs3-bh", "--agent"], client=c) == cli.OK
    out = json.loads(capsys.readouterr().out)["results"]
    assert out["files"] == ["BH01.AGS"]
    assert "CC0" in out["licence"]
    assert c.requests_made == 1


def test_unknown_rvo_dataset_is_not_found():
    assert cli.main(["rvo", "pull", "nope"]) == cli.NOT_FOUND


@pytest.mark.parametrize(
    "name", ["../../precious", "/abs/path", "", "..", "a/b", "A", "x.partial"]
)
def test_a_dataset_name_cannot_leave_the_mirror(name, quarry_home, tmp_path_factory):
    outside = quarry_home.parent / "precious"
    outside.mkdir(exist_ok=True)
    (outside / "keep.txt").write_text("keep")
    fake = FakeBGS([(0.2, 0.2)])
    c, _ = client(fake)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["bgs", "pull", name, "--bbox", "0,0,1,1"], client=c)
    assert exit_info.value.code == 2
    assert not fake.calls
    assert (outside / "keep.txt").read_text() == "keep"
    with pytest.raises(store.BadName):
        store.dataset_dir("bgs", name)


def test_a_pull_does_not_disturb_other_datasets(quarry_home):
    c, _ = client(FakeBGS([(0.2, 0.2)]))
    for name in ("a-partial", "a"):
        assert cli.main(["bgs", "pull", name, "--bbox", "0,0,1,1"], client=c) == cli.OK
    assert (quarry_home / "bgs" / "a-partial" / "dataset.json").exists()
    assert not list((quarry_home / "bgs").glob(".*"))  # no staging folder left behind


def test_a_body_that_is_not_a_zip_is_an_upstream_failure(quarry_home):
    def not_a_zip(url, timeout):
        if "count_only" in url:
            return 200, json.dumps({"count": 1}).encode(), {}
        return 200, b"<html>maintenance</html>", {}

    c, _ = client(not_a_zip)
    assert (
        cli.main(["bgs", "pull", "site", "--bbox", "0,0,1,1"], client=c) == cli.UPSTREAM
    )
    assert not list((quarry_home / "bgs").iterdir())


def test_a_body_cut_short_is_retried():
    import http.client

    calls = []

    def flaky(url, timeout):
        calls.append(url)
        if len(calls) == 1:
            raise http.client.IncompleteRead(b"par")
        return 200, b"ok", {}

    c, _ = client(flaky)
    assert c.get("https://agsapi.bgs.ac.uk/x") == b"ok"


@pytest.mark.parametrize("value", ["nan", "-5", "inf", "soon"])
def test_a_nonsense_retry_after_is_ignored(value):
    replies = iter([(503, b"", {"Retry-After": value}), (200, b"ok", {})])
    c, sleeps = client(lambda u, t: next(replies))
    assert c.get("https://agsapi.bgs.ac.uk/x") == b"ok"
    assert all(s == s and 0 < s < 1e6 for s in sleeps)


def test_an_oversize_response_is_not_downloaded_again():
    def huge(url, timeout):
        raise UpstreamError("response larger than the cap")

    c, _ = client(huge)
    with pytest.raises(UpstreamError):
        c.get("https://agsapi.bgs.ac.uk/x")
    assert c.requests_made == 1


def test_a_redirect_off_the_allowed_hosts_is_refused():
    from laterite_quarry.http import _NoStrayRedirects

    request = urllib.request.Request("https://agsapi.bgs.ac.uk/x")
    args = (request, io.BytesIO(), 302, "Found", HTTPMessage())
    handler = _NoStrayRedirects()
    with pytest.raises(UpstreamError):
        handler.redirect_request(*args, "http://example.com/x")
    with pytest.raises(UpstreamError):
        handler.redirect_request(*args, "https://example.com/x")
    assert handler.redirect_request(*args, "https://agsapi.bgs.ac.uk/y") is not None


def test_a_broken_record_reads_as_not_mirrored_and_is_reported(capsys, quarry_home):
    c, _ = client(FakeBGS([(0.2, 0.2)]))
    cli.main(["bgs", "pull", "good", "--bbox", "0,0,1,1"], client=c)
    for name, text in (("cut", '{"source": "bgs", "na'), ("empty", "{}")):
        (quarry_home / "bgs" / name).mkdir()
        (quarry_home / "bgs" / name / "dataset.json").write_text(text)
    capsys.readouterr()
    assert cli.main(["list", "--agent"]) == cli.OK
    out = json.loads(capsys.readouterr().out)
    assert [r["name"] for r in out["results"]] == ["good"]
    assert out["meta"]["unreadable_records"] == 2
    assert cli.main(["cite", "bgs/cut"]) == cli.NOT_FOUND
    assert cli.main(["doctor"]) == cli.OK


def test_check_reports_an_unreadable_file_and_carries_on(capsys):
    c, _ = client(FakeBGS([(0.2, 0.2)]))  # the fake's "proj.ags" is not AGS4
    cli.main(["bgs", "pull", "site", "--bbox", "0,0,1,1"], client=c)
    capsys.readouterr()
    assert cli.main(["check", "bgs/site", "--agent"]) == cli.BAD_DATA
    out = json.loads(capsys.readouterr().out)
    assert out["meta"]["unreadable"] == 1 and "unreadable" in out["results"][0]


def test_select_works_on_a_single_result_and_implies_json(capsys):
    assert cli.main(["doctor", "--select", "version"]) == cli.OK
    assert list(json.loads(capsys.readouterr().out)["results"]) == ["version"]


def test_bbox_may_be_given_twice_and_flags_are_not_abbreviated(capsys):
    c, _ = client(FakeBGS([(-0.5, 51.5)]))
    argv = ["bgs", "count", "--bbox", "-9,51,-8,52", "--bbox", "-1,51,0,52"]
    assert cli.main(argv, client=c) == cli.OK
    assert "1 boreholes" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["bgs", "count", "--bb", "-1,51,0,52"], client=c)


def test_a_duplicate_archive_member_is_kept_once(capsys):
    def twice(url, timeout):
        if "count_only" in url:
            return 200, json.dumps({"count": 1}).encode(), {}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("p.ags", "one")
            with pytest.warns(UserWarning, match="Duplicate name"):
                z.writestr("p.ags", "two")
        return 200, buf.getvalue(), {}

    c, _ = client(twice)
    assert (
        cli.main(["bgs", "pull", "site", "--bbox", "0,0,1,1", "--agent"], client=c)
        == cli.OK
    )
    out = json.loads(capsys.readouterr().out)["results"]
    assert out["files"] == ["cell000/p.ags"] and out["refused_archive_members"] == 1


def test_safe_member_refuses_a_windows_drive():
    assert store.safe_member("C:\\x.ags") is None
    assert store.safe_member("C:/x.ags") is None


def ags_text(project, holes):
    """A small AGS4 file as BGS exports one: PROJ, then LOCA with BGS_LOCA_ID."""

    def group(code, headings, rows):
        quote = lambda cells: ",".join(f'"{c}"' for c in cells)  # noqa: E731
        lines = [quote(["GROUP", code]), quote(["HEADING", *headings])]
        lines += [
            quote(["UNIT"] + [""] * len(headings)),
            quote(["TYPE"] + ["X"] * len(headings)),
        ]
        lines += [quote(["DATA", *row]) for row in rows]
        return "\r\n".join(lines) + "\r\n"

    return "\r\n".join(
        [
            group(
                "PROJ",
                ["PROJ_ID", "PROJ_NAME", "BGS_PROJ_ID"],
                [["P", project, project]],
            ),
            group(
                "LOCA",
                ["LOCA_ID", "LOCA_TYPE", "LOCA_FDEP", "BGS_LOCA_ID"],
                [[name, "CP", "12.50", bgs_id] for name, bgs_id in holes],
            ),
            group(
                "GEOL", ["LOCA_ID", "GEOL_TOP", "GEOL_BASE"], [[holes[0][0], "0", "3"]]
            ),
        ]
    )


class EdgeBGS:
    """Sixty holes in a line, one of them on a cell edge and returned by both cells."""

    def __init__(self, inclusive_edges=True):
        self.points = [
            (0.005 + i * 0.0165, 0.25, f"BH{i}", f"9{i:03d}") for i in range(60)
        ]
        self.points[30] = (0.5, 0.25, "BH30", "9030")  # exactly on the x = 0.5 edge
        self.inclusive = inclusive_edges

    def __call__(self, url, timeout):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        coords = q["polygon"][0].removeprefix("POLYGON((").removesuffix("))").split(",")
        xs = [float(c.split()[0]) for c in coords]
        ys = [float(c.split()[1]) for c in coords]
        upper = (lambda v, hi: v <= hi) if self.inclusive else (lambda v, hi: v < hi)
        inside = [
            p
            for p in self.points
            if min(xs) <= p[0] and upper(p[0], max(xs)) and min(ys) <= p[1] < max(ys)
        ]
        if "count_only" in q:
            return 200, json.dumps({"count": len(inside)}).encode(), {}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            if inside:
                z.writestr(
                    "proj1.ags", ags_text("proj1", [(p[2], p[3]) for p in inside])
                )
        return 200, buf.getvalue(), {}


def test_a_hole_on_a_cell_edge_is_indexed_once(capsys):
    c, _ = client(EdgeBGS(), budget=100)
    assert (
        cli.main(["bgs", "pull", "line", "--bbox", "0,0,1,1", "--agent"], client=c)
        == cli.OK
    )
    record = json.loads(capsys.readouterr().out)["results"]
    assert record["boreholes_unique"] == 60
    assert record["duplicate_holes"] == 1
    assert cli.main(["holes", "bgs/line", "--agent"]) == cli.OK
    out = json.loads(capsys.readouterr().out)
    assert len(out["results"]) == 60 and out["meta"]["hidden_copies"] == 1
    assert len({r["id"] for r in out["results"]}) == 60
    assert (
        out["results"][0]["groups"] == ["GEOL"] and out["results"][0]["fdep"] == "12.50"
    )
    assert cli.main(["holes", "bgs/line", "--all", "--agent"]) == cli.OK
    assert len(json.loads(capsys.readouterr().out)["results"]) == 61


def test_a_file_holding_only_second_copies_is_removed(capsys, quarry_home):
    class Twice(EdgeBGS):
        def __init__(self):
            super().__init__()
            # A second project file in the right-hand cells repeating one left-hand hole.
            self.extra = ags_text("proj2", [("BH0", "9000")])

        def __call__(self, url, timeout):
            status, body, headers = super().__call__(url, timeout)
            if "count_only" in url or not body:
                return status, body, headers
            buf = io.BytesIO(body)
            with zipfile.ZipFile(buf, "a") as z:
                if "proj1.ags" in z.namelist():
                    z.writestr("copy.ags", self.extra)
            return status, buf.getvalue(), headers

    c, _ = client(Twice(), budget=100)
    assert (
        cli.main(["bgs", "pull", "line", "--bbox", "0,0,1,1", "--agent"], client=c)
        == cli.OK
    )
    record = json.loads(capsys.readouterr().out)["results"]
    assert record["duplicate_files_removed"] >= 1
    # Every copy.ags repeats a hole proj1 already supplied, so none is kept.
    assert not [f for f in record["files"] if f.endswith("copy.ags")]
    assert not list((quarry_home / "bgs" / "line").rglob("copy.ags"))
    assert record["boreholes_unique"] == 60


def test_holes_needs_an_index(capsys, quarry_home):
    c, _ = client(FakeBGS([(0.2, 0.2)]))
    cli.main(["bgs", "pull", "site", "--bbox", "0,0,1,1"], client=c)
    (quarry_home / "bgs" / "site" / "holes.json").unlink()
    assert cli.main(["holes", "bgs/site"]) == cli.NOT_FOUND


def test_per_project_merges_a_projects_pieces_into_one_file(capsys, quarry_home):
    c, _ = client(EdgeBGS(), budget=100)
    argv = [
        "bgs",
        "pull",
        "line",
        "--bbox",
        "0,0,1,1",
        "--files",
        "per-project",
        "--agent",
    ]
    assert cli.main(argv, client=c) == cli.OK
    record = json.loads(capsys.readouterr().out)["results"]
    assert record["layout"] == "per-project" and record["unmerged_projects"] == {}
    assert [f for f in record["files"] if f.endswith(".ags")] == ["projects/proj1.ags"]
    assert record["boreholes_unique"] == 60 and record["duplicate_holes"] == 0
    assert not list((quarry_home / "bgs" / "line").rglob("cell*/*.ags"))


def test_a_project_that_will_not_merge_is_left_as_sent(
    capsys, quarry_home, monkeypatch
):
    import laterite

    def refuse(*sources, **options):
        raise laterite.MergeConflictError("types differ")

    monkeypatch.setattr(laterite, "merge", refuse)
    c, _ = client(EdgeBGS(), budget=100)
    argv = [
        "bgs",
        "pull",
        "line",
        "--bbox",
        "0,0,1,1",
        "--files",
        "per-project",
        "--agent",
    ]
    assert cli.main(argv, client=c) == cli.OK
    record = json.loads(capsys.readouterr().out)["results"]
    assert "proj1.ags" in record["unmerged_projects"]
    assert len([f for f in record["files"] if f.endswith("proj1.ags")]) > 1


def test_archives_keeps_the_downloads_unopened(capsys, quarry_home):
    c, _ = client(FakeBGS([(0.2, 0.2)]))
    argv = [
        "bgs",
        "pull",
        "site",
        "--bbox",
        "0,0,1,1",
        "--files",
        "archives",
        "--agent",
    ]
    assert cli.main(argv, client=c) == cli.OK
    record = json.loads(capsys.readouterr().out)["results"]
    assert record["files"] == ["cell000.zip"]
    assert zipfile.is_zipfile(quarry_home / "bgs" / "site" / "cell000.zip")


def test_rvo_per_project_merges_the_borehole_files(capsys, tmp_path):
    py7zr = pytest.importorskip("py7zr")
    buf = io.BytesIO()
    with py7zr.SevenZipFile(buf, "w") as z:
        for hole in ("BH01", "BH02"):
            src = tmp_path / f"{hole}.AGS"
            src.write_text(ags_text("N1", [(hole, hole)]))
            z.write(src, f"{hole}.AGS")
    c, _ = client(lambda u, t: (200, buf.getvalue(), {}))
    argv = ["rvo", "pull", "hkz-wfs3-bh", "--files", "per-project", "--agent"]
    assert cli.main(argv, client=c) == cli.OK
    record = json.loads(capsys.readouterr().out)["results"]
    assert record["files"] == ["projects/hkz-wfs3-bh.ags"]
    assert record["boreholes_unique"] == 2


def test_the_gap_between_requests_has_a_floor():
    with pytest.raises(SystemExit):
        cli.main(["bgs", "count", "--bbox", "0,0,1,1", "--interval", "0.1"])


def test_the_gap_holds_between_runs(tmp_path):
    stamps = tmp_path / "last.json"
    now = [1000.0]
    slept = []

    def make():
        return PoliteClient(
            opener=lambda u, t: (200, b"x", {}), sleep=slept.append,
            clock=lambda: 0.0, wall=lambda: now[0], stamps=stamps, min_interval=2.0,
        )  # fmt: skip

    make().get("https://agsapi.bgs.ac.uk/1")
    now[0] += 0.5  # a second process starts half a second later
    make().get("https://agsapi.bgs.ac.uk/2")
    assert slept == [1.5]
    now[0] += 60
    make().get(
        "https://offshorewind.rvo.nl/file/download/x"
    )  # another host waits for nobody
    assert slept == [1.5]
