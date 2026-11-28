"""The one door to the network, so the good-citizen rules live in one place.

Every request this tool makes goes through :class:`PoliteClient`. That is what
makes the rules enforceable rather than aspirational: one request at a time, a
minimum gap per host, a bounded number of retries with backoff, a hard budget
per run, and a User-Agent that says who is calling and where to complain.
"""

from __future__ import annotations

import http.client
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPMessage
from pathlib import Path
from typing import IO

from . import REPO_URL, __version__

USER_AGENT = f"laterite-quarry/{__version__} (+{REPO_URL})"

#: The only hosts this tool may contact. A URL anywhere else is a bug or a
#: tampered catalogue, and is refused before any connection is made.
ALLOWED_HOSTS = frozenset({"agsapi.bgs.ac.uk", "offshorewind.rvo.nl"})
#: Largest response accepted. The archives fetched so far are far smaller; a
#: body past this is cut off and treated as an upstream fault, not saved.
MAX_BYTES = 256 * 1024 * 1024

#: Statuses worth retrying: the server is busy, not refusing.
_RETRYABLE = frozenset({429, 500, 502, 503, 504})


class UpstreamError(Exception):
    """The remote site failed or refused; never raised for our own misuse."""


class Refused(Exception):
    """This tool declined to make the request at all."""


class BudgetExceeded(Exception):
    """This run asked for more requests than it said it would make."""


def allowed(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "https" and parts.netloc in ALLOWED_HOSTS


class _NoStrayRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only if it stays on https and on an allowed host.

    Without this, the allow-list would cover only the first URL: urllib follows
    a redirect to anywhere, including plain http.
    """

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if not allowed(newurl):
            raise UpstreamError(f"refusing a redirect to {newurl!r}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_NoStrayRedirects)


def _urlopen(url: str, timeout: float) -> tuple[int, bytes, dict[str, str]]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            body = resp.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                # Not transient: asking again would only download it all again.
                raise UpstreamError(f"response larger than {MAX_BYTES} bytes ({url})")
            return resp.status, body, dict(resp.headers.items())
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers.items())


@dataclass
class PoliteClient:
    min_interval: float = 2.0
    max_retries: int = 3
    budget: int = 40
    timeout: float = 120.0
    opener: Callable[[str, float], tuple[int, bytes, dict[str, str]]] = _urlopen
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    stamps: Path | None = None  # where the time of the last request per host is kept
    requests_made: int = 0
    _last: dict[str, float] = field(default_factory=dict)

    def get(self, url: str) -> bytes:
        host = urllib.parse.urlsplit(url).netloc
        if not allowed(url):
            raise Refused(f"refusing {url!r}: only https to {sorted(ALLOWED_HOSTS)}")
        last_error = "no attempt made"
        for attempt in range(self.max_retries + 1):
            if self.requests_made >= self.budget:
                raise BudgetExceeded(
                    f"request budget of {self.budget} spent; raise it deliberately "
                    "with --budget rather than looping"
                )
            self._wait_turn(host)
            self.requests_made += 1
            retry_after = 0.0
            try:
                status, body, headers = self.opener(url, self.timeout)
            except (OSError, http.client.HTTPException) as e:
                # Resets, timeouts, DNS and bodies cut short: all transient here.
                last_error = f"{type(e).__name__}: {e}"
            else:
                if status == 200:
                    return body
                last_error = f"HTTP {status}"
                if status not in _RETRYABLE:
                    break
                retry_after = _retry_after(headers)
            if attempt < self.max_retries:
                self.sleep(max(retry_after, self.min_interval * 2 ** (attempt + 1)))
        raise UpstreamError(f"{host}: {last_error} ({url})")

    def _wait_turn(self, host: str) -> None:
        last = self._last.get(host)
        gap = 0.0 if last is None else self.min_interval - (self.clock() - last)
        if self.stamps is not None:
            # The gap also holds between runs: a script calling this tool in a
            # loop is one client to the site, however many processes it starts.
            since = self.wall() - _read_stamps(self.stamps).get(host, 0.0)
            if since >= 0:
                gap = max(gap, self.min_interval - since)
        if gap > 0:
            self.sleep(gap)
        self._last[host] = self.clock()
        if self.stamps is not None:
            _write_stamp(self.stamps, host, self.wall())


def _read_stamps(path: Path) -> dict[str, float]:
    try:
        data = json.loads(path.read_text("utf-8"))
        return {str(k): float(v) for k, v in data.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _write_stamp(path: Path, host: str, when: float) -> None:
    stamps = {**_read_stamps(path), host: when}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stamps), "utf-8")
    except OSError:
        pass  # spacing between runs is a courtesy; failing to record it must not stop a pull


def _retry_after(headers: dict[str, str]) -> float:
    for k, v in headers.items():
        if k.lower() == "retry-after":
            try:
                seconds = float(v)
            except ValueError:
                return 0.0
            return (
                min(seconds, 300.0) if math.isfinite(seconds) and seconds > 0 else 0.0
            )
    return 0.0
