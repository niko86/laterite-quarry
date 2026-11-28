"""The one door to the network, so the good-citizen rules live in one place.

Every request this tool makes goes through :class:`PoliteClient`. That is what
makes the rules enforceable rather than aspirational: one request at a time, a
minimum gap per host, a bounded number of retries with backoff, a hard budget
per run, and a User-Agent that says who is calling and where to complain.
"""

from __future__ import annotations

import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field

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


def _urlopen(url: str, timeout: float) -> tuple[int, bytes, dict[str, str]]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise OSError(f"response larger than {MAX_BYTES} bytes")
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
    requests_made: int = 0
    _last: dict[str, float] = field(default_factory=dict)

    def get(self, url: str) -> bytes:
        parts = urllib.parse.urlsplit(url)
        host = parts.netloc
        if parts.scheme != "https" or host not in ALLOWED_HOSTS:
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
            except OSError as e:  # resets, timeouts, DNS: all transient here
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
        if last is not None:
            gap = self.min_interval - (self.clock() - last)
            if gap > 0:
                self.sleep(gap)
        self._last[host] = self.clock()


def _retry_after(headers: dict[str, str]) -> float:
    for k, v in headers.items():
        if k.lower() == "retry-after":
            try:
                return min(float(v), 300.0)
            except ValueError:
                return 0.0
    return 0.0
