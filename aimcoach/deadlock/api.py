"""The one client for api.deadlock-api.com (unofficial). Everything it returns is validated.

Rate limits (no key, per the plan): about 3 salt fetches/h and 1 forced history refresh/h. The
limiter state lives in SQLite so it survives restarts. A 429/503 ``Retry-After`` is honoured.

UNVERIFIED (no network access to the API while this was written): exact salts/match-history
response fields and how an API key is passed. Validation is tolerant of a few shapes and the
key is sent as an ``X-API-Key`` header; check against https://api.deadlock-api.com/docs.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)

USER_AGENT = "AimCoach/0.1 (+local aim coach; replay download only)"


class ApiError(Exception):
    retryable = True


class ApiDisabled(ApiError):
    """Privacy toggle is off: the account id must not leave this machine."""

    retryable = False


class NotFound(ApiError):
    """404: the API (or Valve) does not have it yet, or never will."""


class ServerError(ApiError):
    pass


class RateLimited(ApiError):
    def __init__(self, retry_after_s: float, what: str = ""):
        super().__init__(f"rate limited ({what}); retry in {retry_after_s:.0f}s")
        self.retry_after_s = retry_after_s


class InvalidResponse(ApiError):
    retryable = False


@dataclass(frozen=True)
class HistoryMatch:
    match_id: int
    start_time: float  # unix seconds
    duration_s: float | None
    hero_id: int | None

    @property
    def end_time(self) -> float | None:
        return self.start_time + self.duration_s if self.duration_s else None


@dataclass(frozen=True)
class Salts:
    match_id: int
    cluster_id: int | None
    replay_salt: int | None
    metadata_salt: int | None
    demo_url: str | None

    def replay_url(self) -> str:
        if self.demo_url:
            return self.demo_url
        if self.cluster_id is None or self.replay_salt is None:
            raise InvalidResponse(f"salts for {self.match_id} have no demo url or replay salt")
        return replay_url(self.cluster_id, self.match_id, self.replay_salt)


def replay_url(cluster_id: int, match_id: int, replay_salt: int) -> str:
    # UNVERIFIED pattern from the plan; the API's demo_url wins when present.
    return f"http://replay{cluster_id}.valve.net/1422450/{match_id}_{replay_salt}.dem.bz2"


# ---- validation ------------------------------------------------------------------------------
def _int(v: Any, name: str, *, required: bool = True) -> int | None:
    if v is None:
        if required:
            raise InvalidResponse(f"missing {name}")
        return None
    if isinstance(v, bool):
        raise InvalidResponse(f"{name} is a bool")
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return int(v)
    raise InvalidResponse(f"{name} has unexpected type {type(v).__name__}")


def parse_history(data: Any) -> list[HistoryMatch]:
    if isinstance(data, dict):
        for k in ("matches", "data", "match_history"):
            if isinstance(data.get(k), list):
                data = data[k]
                break
    if not isinstance(data, list):
        raise InvalidResponse("match history is not a list")
    out = []
    for item in data:
        if not isinstance(item, dict):
            raise InvalidResponse("match history item is not an object")
        out.append(HistoryMatch(
            match_id=_int(item.get("match_id"), "match_id"),
            start_time=float(_int(item.get("start_time"), "start_time")),
            duration_s=_int(item.get("match_duration_s", item.get("duration_s")), "duration",
                            required=False),
            hero_id=_int(item.get("hero_id"), "hero_id", required=False),
        ))
    return out


def parse_salts(data: Any, match_id: int) -> Salts:
    if isinstance(data, list) and len(data) == 1:
        data = data[0]
    if not isinstance(data, dict):
        raise InvalidResponse("salts response is not an object")
    mid = _int(data.get("match_id", match_id), "match_id")
    if mid != match_id:
        raise InvalidResponse(f"salts are for match {mid}, asked for {match_id}")
    demo_url = data.get("demo_url") or data.get("replay_url")
    if demo_url is not None and not (isinstance(demo_url, str) and demo_url.startswith("http")):
        raise InvalidResponse("demo_url is not a URL")
    s = Salts(
        match_id=mid,
        cluster_id=_int(data.get("cluster_id"), "cluster_id", required=False),
        replay_salt=_int(data.get("replay_salt"), "replay_salt", required=False),
        metadata_salt=_int(data.get("metadata_salt"), "metadata_salt", required=False),
        demo_url=demo_url,
    )
    s.replay_url()  # raises if unusable
    return s


# ---- rate limiter ----------------------------------------------------------------------------
class RateLimiter:
    """Sliding one-hour window per bucket, persisted through ``store`` (get/set callables)."""

    def __init__(self, limits_per_hour: dict[str, int],
                 load: Callable[[str], list[float] | None] | None = None,
                 save: Callable[[str, list[float]], None] | None = None,
                 clock: Callable[[], float] = time.time):
        self.limits = limits_per_hour
        self._mem: dict[str, list[float]] = {}
        self._load = load or (lambda k: self._mem.get(k))
        self._save = save or (lambda k, v: self._mem.__setitem__(k, v))
        self.clock = clock

    def acquire(self, bucket: str) -> None:
        limit = self.limits.get(bucket)
        if not limit:
            return
        now = self.clock()
        hits = [t for t in (self._load(bucket) or []) if now - t < 3600]
        if len(hits) >= limit:
            raise RateLimited(3600 - (now - min(hits)) + 1, bucket)
        hits.append(now)
        self._save(bucket, hits)


NO_KEY_LIMITS = {"salts": 3, "history_force": 1, "history": 30}
KEY_LIMITS = {"salts": 60, "history_force": 10, "history": 300}


class DeadlockApi:
    def __init__(self, base_url: str = "https://api.deadlock-api.com", *, api_key: str = "",
                 enabled: bool = True, limiter: RateLimiter | None = None,
                 client: httpx.Client | None = None, timeout_s: float = 30):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.enabled = enabled
        self.limiter = limiter or RateLimiter(KEY_LIMITS if api_key else NO_KEY_LIMITS)
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if api_key:
            headers["X-API-Key"] = api_key
        self.client = client or httpx.Client(timeout=timeout_s, follow_redirects=True)
        self.headers = headers

    def _get(self, path: str, params: dict | None = None) -> Any:
        if not self.enabled:
            raise ApiDisabled("sharing the Steam account id with deadlock-api.com is turned off")
        try:
            r = self.client.get(self.base_url + path, params=params, headers=self.headers)
        except httpx.TransportError as e:
            raise ServerError(f"network error: {e}") from e
        if r.status_code == 404:
            raise NotFound(f"404 for {path}")
        if r.status_code in (429, 503):
            raise RateLimited(_retry_after(r), f"HTTP {r.status_code} {path}")
        if r.status_code >= 500:
            raise ServerError(f"HTTP {r.status_code} for {path}")
        if r.status_code >= 400:
            raise InvalidResponse(f"HTTP {r.status_code} for {path}: {r.text[:200]}")
        try:
            return r.json()
        except ValueError as e:
            raise InvalidResponse(f"non-JSON response for {path}") from e

    def match_history(self, account_id: int, *, force_refetch: bool = False) -> list[HistoryMatch]:
        self.limiter.acquire("history_force" if force_refetch else "history")
        params = {"force_refetch": "true"} if force_refetch else None
        return parse_history(self._get(f"/v1/players/{int(account_id)}/match-history", params))

    def salts(self, match_id: int) -> Salts:
        self.limiter.acquire("salts")
        return parse_salts(self._get(f"/v1/matches/{int(match_id)}/salts"), int(match_id))


def _retry_after(r: httpx.Response) -> float:
    try:
        return max(1.0, float(r.headers.get("Retry-After", "60")))
    except ValueError:
        return 60.0
