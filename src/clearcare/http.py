"""A polite HTTP client that records provenance for everything it fetches.

Rules it enforces (see CLAUDE.md):

* Identifies the project with a User-Agent.
* Respects robots.txt per RFC 9309: 2xx -> obey rules; 4xx -> no restrictions;
  5xx / unreachable -> treat the whole site as disallowed. Crawl-delay is honored
  (including a global Crawl-delay written outside any user-agent group).
* At most one in-flight request per host, and at least ``min_interval_s`` between request
  starts to the same host (raised to the site's Crawl-delay when that is larger).
* Retries 429/5xx and transport errors with capped exponential backoff and jitter, and
  honors Retry-After. Retries happen only before any body bytes are handed to the caller.
* Follows redirects itself so robots.txt and rate limits apply to every hop.
* Streams bodies, computing SHA-256 and a byte count as the caller reads, and refuses
  bodies larger than ``large_download_bytes`` unless the caller explicitly allows it.

Failures raise :class:`FetchError` with a machine-readable ``kind``; callers that audit
availability turn those into data rows, not crashes.
"""

from __future__ import annotations

import email.utils
import hashlib
import io
import logging
import random
import threading
import time
import urllib.robotparser
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit

import httpx

log = logging.getLogger(__name__)

RETRY_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
MAX_REDIRECTS = 10
ROBOTS_MAX_BYTES = 512 * 1024  # RFC 9309: parse at least 500 KiB
ROBOTS_TOKEN = "ClearCareIndex"
CHUNK = 1 << 20


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class FetchError(Exception):
    """A fetch that did not produce a usable body.

    ``kind`` is one of: http_status, timeout, connect, tls, protocol, robots_disallowed,
    robots_unreachable, too_large, too_many_redirects, invalid_url.
    """

    def __init__(
        self,
        kind: str,
        url: str,
        message: str = "",
        status_code: int | None = None,
        attempts: int = 0,
    ) -> None:
        super().__init__(f"{kind}: {url} {message}".strip())
        self.kind = kind
        self.url = url
        self.status_code = status_code
        self.message = message
        self.attempts = attempts


@dataclass(frozen=True)
class FetchRecord:
    """Provenance for one fetch. ``sha256`` is set once the body has been fully read.

    ``content_length`` is the raw header (the *encoded* size when the server compresses in
    transit); ``n_bytes`` and ``sha256`` describe the decoded body (D-007).
    """

    url: str
    final_url: str
    status_code: int
    fetched_at: str
    content_type: str | None
    content_length: int | None
    etag: str | None
    last_modified: str | None
    attempts: int
    redirects: tuple[str, ...] = ()
    sha256: str | None = None
    n_bytes: int = 0
    complete: bool = False

    def as_dict(self) -> dict:
        d = self.__dict__.copy()
        d["redirects"] = list(self.redirects)
        return d


@dataclass
class _HostState:
    lock: threading.RLock = field(default_factory=threading.RLock)
    next_allowed: float = 0.0


@dataclass(frozen=True)
class RobotsInfo:
    status: str  # ok | unavailable | unreachable
    http_status: int | None
    parser: urllib.robotparser.RobotFileParser | None
    crawl_delay: float | None

    def allows(self, url: str, token: str = ROBOTS_TOKEN) -> bool:
        if self.status == "unavailable":
            return True
        if self.status == "unreachable" or self.parser is None:
            return False
        return self.parser.can_fetch(token, url)


def parse_robots(text: str, token: str = ROBOTS_TOKEN) -> RobotsInfo:
    """Parse a robots.txt body. Exposed for tests."""
    lines = text.splitlines()
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(lines)
    delay: float | None = None
    try:
        d = rp.crawl_delay(token)
        if d is not None:
            delay = float(d)
    except (TypeError, ValueError):
        delay = None
    if delay is None:
        # A Crawl-delay written before any User-agent line (as data.cms.gov does) is ignored
        # by urllib.robotparser; we treat it as applying to everyone.
        for raw in lines:
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            key, _, value = line.partition(":")
            key = key.strip().lower()
            if key == "user-agent":
                break
            if key == "crawl-delay":
                with suppress(ValueError):
                    delay = float(value.strip())
                break
    return RobotsInfo(status="ok", http_status=200, parser=rp, crawl_delay=delay)


class PoliteClient:
    """See module docstring. Thread-safe; share one instance per run."""

    def __init__(
        self,
        user_agent: str,
        *,
        min_interval_s: float = 1.0,
        max_crawl_delay_s: float = 30.0,
        timeout_s: float = 60.0,
        max_retries: int = 4,
        backoff_base_s: float = 2.0,
        backoff_max_s: float = 120.0,
        large_download_bytes: int = 2 * 1024**3,
        respect_robots: bool = True,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        verify: bool = True,
        on_fetch: Callable[[dict], None] | None = None,
    ) -> None:
        if not user_agent or "ClearCareIndex" not in user_agent:
            raise ValueError("user_agent must identify the project (contain 'ClearCareIndex')")
        self.user_agent = user_agent
        self.min_interval_s = min_interval_s
        self.max_crawl_delay_s = max_crawl_delay_s
        self.max_retries = max_retries
        self.backoff_base_s = backoff_base_s
        self.backoff_max_s = backoff_max_s
        self.large_download_bytes = large_download_bytes
        self.respect_robots = respect_robots
        self._clock = clock
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._hosts: dict[str, _HostState] = {}
        self._hosts_lock = threading.Lock()
        self._robots: dict[str, RobotsInfo] = {}
        self._robots_lock = threading.Lock()
        self.events: list[dict] = []  # notable politeness events (long crawl delays, etc.)
        # Called once per stream() with the final FetchRecord (or the error), for the run's
        # fetch log. Must not raise.
        self.on_fetch = on_fetch
        self._client = httpx.Client(
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
            follow_redirects=False,
            timeout=httpx.Timeout(timeout_s, connect=min(30.0, timeout_s)),
            transport=transport,
            verify=verify,
        )

    # ------------------------------------------------------------------ lifecycle

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> PoliteClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @classmethod
    def from_settings(cls, http_settings, **overrides) -> PoliteClient:  # type: ignore[no-untyped-def]
        kw = dict(
            min_interval_s=http_settings.min_interval_s,
            max_crawl_delay_s=http_settings.max_crawl_delay_s,
            timeout_s=http_settings.timeout_s,
            max_retries=http_settings.max_retries,
            backoff_base_s=http_settings.backoff_base_s,
            backoff_max_s=http_settings.backoff_max_s,
            large_download_bytes=http_settings.large_download_bytes,
        )
        kw.update(overrides)
        return cls(http_settings.rendered_user_agent(), **kw)

    # ------------------------------------------------------------- host bookkeeping

    @staticmethod
    def _host_key(url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise FetchError("invalid_url", url, "only absolute http(s) URLs are supported")
        return f"{parts.scheme}://{parts.netloc.lower()}"

    def _host(self, key: str) -> _HostState:
        with self._hosts_lock:
            st = self._hosts.get(key)
            if st is None:
                st = self._hosts[key] = _HostState()
            return st

    def _interval_for(self, key: str) -> float:
        info = self._robots.get(key)
        delay = info.crawl_delay if info and info.crawl_delay else 0.0
        return max(self.min_interval_s, delay)

    def _wait_turn(self, key: str, st: _HostState) -> None:
        now = self._clock()
        if st.next_allowed > now:
            self._sleep(st.next_allowed - now)
        st.next_allowed = self._clock() + self._interval_for(key)

    # ---------------------------------------------------------------------- robots

    def robots_for(self, url: str) -> RobotsInfo:
        key = self._host_key(url)
        with self._robots_lock:
            cached = self._robots.get(key)
        if cached is not None:
            return cached
        info = self._fetch_robots(key)
        if info.crawl_delay and info.crawl_delay > self.max_crawl_delay_s:
            self.events.append(
                {"event": "long_crawl_delay", "host": key, "crawl_delay_s": info.crawl_delay}
            )
            log.warning("%s asks for Crawl-delay %.0fs; honoring it", key, info.crawl_delay)
        with self._robots_lock:
            self._robots[key] = info
        return info

    def _fetch_robots(self, key: str) -> RobotsInfo:
        url = f"{key}/robots.txt"
        try:
            resp, _attempts, _hops = self._request_with_retries(url, check_robots=False)
        except FetchError as e:
            if e.kind == "http_status" and e.status_code and 400 <= e.status_code < 500:
                return RobotsInfo("unavailable", e.status_code, None, None)
            return RobotsInfo("unreachable", e.status_code, None, None)
        try:
            body = b""
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) >= ROBOTS_MAX_BYTES:
                    break
        except httpx.HTTPError:
            return RobotsInfo("unreachable", resp.status_code, None, None)
        finally:
            resp.close()
        info = parse_robots(body.decode("utf-8", errors="replace"))
        return replace(info, http_status=resp.status_code)

    # -------------------------------------------------------------------- requests

    def _backoff(self, attempt: int, retry_after: str | None) -> float:
        if retry_after:
            secs: float | None = None
            try:
                secs = float(retry_after)
            except ValueError:
                try:
                    dt = email.utils.parsedate_to_datetime(retry_after)
                    secs = (dt - datetime.now(UTC)).total_seconds()
                except (TypeError, ValueError):
                    secs = None
            if secs is not None:
                return min(max(secs, 0.0), self.backoff_max_s)
        cap = min(self.backoff_max_s, self.backoff_base_s * (2**attempt))
        return cap / 2 + self._rng.random() * cap / 2

    def _send_once(self, url: str) -> httpx.Response:
        req = self._client.build_request("GET", url)
        return self._client.send(req, stream=True)

    def _request_with_retries(
        self, url: str, *, check_robots: bool = True
    ) -> tuple[httpx.Response, int, tuple[str, ...]]:
        """GET `url`, following redirects manually. Returns an open streaming response."""
        hops: list[str] = []
        current = url.strip()
        attempts = 0
        for _ in range(MAX_REDIRECTS + 1):
            key = self._host_key(current)
            if check_robots and self.respect_robots:
                info = self.robots_for(current)
                if not info.allows(current):
                    kind = (
                        "robots_unreachable"
                        if info.status == "unreachable"
                        else "robots_disallowed"
                    )
                    raise FetchError(
                        kind, current, "blocked by robots.txt policy", attempts=attempts
                    )
            st = self._host(key)
            resp: httpx.Response | None = None
            for attempt in range(self.max_retries + 1):
                attempts += 1
                with st.lock:
                    self._wait_turn(key, st)
                    try:
                        resp = self._send_once(current)
                    except httpx.TimeoutException as e:
                        err: FetchError | None = FetchError(
                            "timeout", current, str(e), attempts=attempts
                        )
                    except httpx.ConnectError as e:
                        kind = (
                            "tls"
                            if "SSL" in str(e) or "certificate" in str(e).lower()
                            else "connect"
                        )
                        err = FetchError(kind, current, str(e), attempts=attempts)
                    except (httpx.RemoteProtocolError, httpx.ReadError) as e:
                        err = FetchError("protocol", current, str(e), attempts=attempts)
                    except (httpx.InvalidURL, httpx.UnsupportedProtocol, ValueError) as e:
                        raise FetchError("invalid_url", current, str(e), attempts=attempts) from e
                    except httpx.HTTPError as e:
                        err = FetchError("protocol", current, str(e), attempts=attempts)
                    else:
                        err = None
                if err is not None:
                    if err.kind == "tls" or attempt == self.max_retries:
                        raise err
                    self._sleep(self._backoff(attempt, None))
                    continue
                assert resp is not None
                if resp.status_code in RETRY_STATUSES and attempt < self.max_retries:
                    retry_after = resp.headers.get("retry-after")
                    resp.close()
                    self._sleep(self._backoff(attempt, retry_after))
                    continue
                break
            assert resp is not None
            if resp.status_code in REDIRECT_STATUSES:
                location = resp.headers.get("location")
                resp.close()
                if not location:
                    raise FetchError(
                        "protocol", current, "redirect without Location", resp.status_code, attempts
                    )
                hops.append(current)
                current = urljoin(current, location)
                continue
            if resp.status_code >= 400:
                status = resp.status_code
                resp.close()
                raise FetchError("http_status", current, f"HTTP {status}", status, attempts)
            return resp, attempts, tuple(hops)
        raise FetchError(
            "too_many_redirects", url, f"more than {MAX_REDIRECTS} redirects", attempts=attempts
        )

    # ------------------------------------------------------------------ public API

    @contextmanager
    def stream(self, url: str, *, allow_large: bool = False) -> Iterator[Download]:
        """Open `url` for streaming. Holds the host's single connection slot while open."""
        try:
            resp, attempts, hops = self._request_with_retries(url)
        except FetchError as e:
            self._emit(
                {
                    "url": url,
                    "fetched_at": utc_now_iso(),
                    "complete": False,
                    "error_kind": e.kind,
                    "status_code": e.status_code,
                    "attempts": e.attempts,
                    "message": str(e)[:500],
                }
            )
            raise
        key = self._host_key(str(resp.url))
        st = self._host(key)
        clen_raw = resp.headers.get("content-length")
        clen = int(clen_raw) if clen_raw and clen_raw.isdigit() else None
        record = FetchRecord(
            url=url,
            final_url=str(resp.url),
            status_code=resp.status_code,
            fetched_at=utc_now_iso(),
            content_type=resp.headers.get("content-type"),
            content_length=clen,
            etag=resp.headers.get("etag"),
            last_modified=resp.headers.get("last-modified"),
            attempts=attempts,
            redirects=hops,
        )
        limit = None if allow_large else self.large_download_bytes
        if limit is not None and clen is not None and clen > limit:
            resp.close()
            self._emit({**record.as_dict(), "error_kind": "too_large"})
            raise FetchError(
                "too_large",
                url,
                f"Content-Length {clen} exceeds {limit}",
                resp.status_code,
                attempts,
            )
        with st.lock:
            dl = Download(resp, record, limit)
            error_kind: str | None = None
            try:
                yield dl
            except FetchError as e:
                error_kind = e.kind
                raise
            except BaseException as e:
                error_kind = f"consumer:{type(e).__name__}"
                raise
            finally:
                resp.close()
                entry = dl.record.as_dict()
                if error_kind:
                    entry["error_kind"] = error_kind
                self._emit(entry)

    def _emit(self, entry: dict) -> None:
        if self.on_fetch is None:
            return
        try:
            self.on_fetch(entry)
        except Exception:  # the log must never break a fetch
            log.exception("fetch log hook failed")

    def get_bytes(self, url: str, *, max_bytes: int = 256 * 1024**2) -> tuple[bytes, FetchRecord]:
        """Fetch a small resource fully into memory."""
        with self.stream(url) as dl:
            dl.limit = min(dl.limit or max_bytes, max_bytes)
            body = b"".join(dl.iter_bytes())
            return body, dl.record


class Download:
    """A streaming body that hashes as it is read."""

    def __init__(self, resp: httpx.Response, record: FetchRecord, limit: int | None) -> None:
        self._resp = resp
        self._record = record
        self.limit = limit
        self._hash = hashlib.sha256()
        self._n = 0
        self._done = False
        self._started = False

    @property
    def record(self) -> FetchRecord:
        if self._done:
            return replace(
                self._record, sha256=self._hash.hexdigest(), n_bytes=self._n, complete=True
            )
        return replace(self._record, n_bytes=self._n, complete=False)

    def iter_bytes(self, chunk_size: int = CHUNK) -> Iterator[bytes]:
        if self._started:
            raise RuntimeError("a Download can only be iterated once")
        self._started = True
        try:
            for chunk in self._resp.iter_bytes(chunk_size):
                self._n += len(chunk)
                if self.limit is not None and self._n > self.limit:
                    raise FetchError(
                        "too_large", self._record.url, f"body exceeds {self.limit} bytes"
                    )
                self._hash.update(chunk)
                yield chunk
        except httpx.TimeoutException as e:
            raise FetchError("timeout", self._record.url, f"mid-stream: {e}") from e
        except (httpx.RemoteProtocolError, httpx.ReadError) as e:
            raise FetchError("protocol", self._record.url, f"mid-stream: {e}") from e
        self._done = True

    def reader(self) -> io.BufferedReader:
        """A binary file-like object over the body (for csv / ijson / gzip)."""
        return io.BufferedReader(_IterReader(self.iter_bytes()), buffer_size=CHUNK)

    def drain(self) -> FetchRecord:
        """Read and discard the rest of the body so the SHA-256 covers the whole file."""
        if not self._started:
            for _ in self.iter_bytes():
                pass
        return self.record


class _IterReader(io.RawIOBase):
    def __init__(self, it: Iterator[bytes]) -> None:
        self._it = it
        self._buf = b""

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:  # type: ignore[no-untyped-def]
        while not self._buf:
            try:
                self._buf = next(self._it)
            except StopIteration:
                return 0
        n = min(len(b), len(self._buf))
        b[:n] = self._buf[:n]
        self._buf = self._buf[n:]
        return n


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()
