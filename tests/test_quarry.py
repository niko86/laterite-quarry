"""No test here touches the network: the client's opener is always a fake."""

import io
import json
import urllib.parse
import zipfile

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
