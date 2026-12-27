"""Partner sites: who may run partner compute, and when (docs/compute/partner.md).

A site is one partner's set of machines. Krater knows it only by its code, `PTN-` and four random digits: random, so
the codes don't count the partners, and never used again after a site ends. Which partner a code means is kept out of
this repository; it lives only in the private sites file (`KRATER_PARTNER_SITES_FILE`), with:

- the sha256 of the site's agent token (the agent on each machine sends the token; Krater keeps only the hash);
- the site's time zone and its weekly windows, when its machines are free for Krater;
- one-off blackouts, when they aren't (the partner's own scheduled use);
- optionally a busy source: `module:function`, a private module on the Python path that returns more busy times (the
  partner's calendar, say). It is called as `function(code, start, end)` with UTC datetimes and returns
  `(start, end)` pairs.

The file is JSON:

    {"sites": [{"code": "PTN-1234", "token_sha256": "...", "timezone": "America/New_York",
                "windows": [{"days": ["mon", "tue"], "start": "22:00", "end": "07:00"}],
                "blackouts": [{"start": "2027-01-10T18:00:00-05:00", "end": "2027-01-10T23:00:00-05:00"}],
                "busy_source": "private_module:busy", "ended": false}]}

A window starts on each of its `days` and ends at `end` that day, or the next day when `end` is at or before `start`.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import logging
import os
import re
import secrets
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from threading import Event, Lock, Thread
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

CODE_RE = re.compile(r"^PTN-\d{4}$")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
#: How far ahead Krater looks for a window's end: a site open for longer than this is treated as closing then.
HORIZON = timedelta(days=8)
#: How long one answer from a busy source is used.
BUSY_CACHE = timedelta(minutes=10)

#: How long a busy source may take: a pass and every site's polls wait for it.
BUSY_TIMEOUT = timedelta(seconds=15)

#: How old a source's last answer may get while it fails or hangs. Then the site's busy times are unknown again.
BUSY_STALE = timedelta(hours=1)

#: How many calls to one source may be open: each that never returns keeps its thread until the process restarts.
MAX_ASKS = 3

#: How many callers may wait for a call someone else made, over all sites: they hold the portal's request threads.
MAX_WAITING = 4

#: What a site's entry may hold. Any other key is an error: a misspelt `blackouts` would run jobs during one.
SITE_KEYS = frozenset({"code", "token_sha256", "timezone", "windows", "blackouts", "busy_source", "ended", "shells"})

#: `(start, end)` in UTC.
Span = tuple[datetime, datetime]
BusyFunction = Callable[[str, datetime, datetime], Iterable[tuple[datetime, datetime]]]


class SitesError(ValueError):
    """The sites file is missing, unreadable or wrong. The message never holds a token."""


@dataclass(frozen=True)
class Window:
    days: frozenset[int]  # 0 is Monday
    start: time
    end: time


@dataclass(frozen=True)
class Site:
    code: str
    token_sha256: str = field(repr=False)
    timezone: ZoneInfo
    windows: tuple[Window, ...]
    blackouts: tuple[Span, ...] = ()
    busy_source: str | None = None
    ended: bool = False
    #: The partner agreed to shells in jobs there (docs/compute/shell.md).
    shells: bool = False

    def windows_between(self, start: datetime, end: datetime) -> list[Span]:
        """The weekly windows that overlap `start` to `end`, in UTC, before blackouts and busy times."""
        found: list[Span] = []
        day = start.astimezone(self.timezone).date() - timedelta(days=1)
        last = end.astimezone(self.timezone).date()
        while day <= last:
            for window in self.windows:
                if day.weekday() not in window.days:
                    continue
                opens = datetime.combine(day, window.start, self.timezone)
                closes_on = day if window.end > window.start else day + timedelta(days=1)
                closes = datetime.combine(closes_on, window.end, self.timezone)
                span = (opens.astimezone(UTC), closes.astimezone(UTC))
                if span[1] > start and span[0] < end:
                    found.append(span)
            day += timedelta(days=1)
        return found

    def open_spans(self, start: datetime, end: datetime, busy: Iterable[Span] = ()) -> list[Span]:
        """When the site is free for Krater between `start` and `end`: its windows, joined where they touch, less its
        blackouts and `busy`."""
        return _subtract(_merge(self.windows_between(start, end)), [*self.blackouts, *busy])

    def open_until(self, at: datetime, busy: Iterable[Span] = ()) -> datetime | None:
        """When the open span `at` is in ends, or `None` when the site isn't open at `at`. A span that runs past the
        horizon ends at the horizon."""
        for opens, closes in self.open_spans(at, at + HORIZON, busy):
            if opens <= at < closes:
                return closes
        return None

    def token_matches(self, token: str) -> bool:
        digest = hashlib.sha256(token.encode()).hexdigest()
        return hmac.compare_digest(digest, self.token_sha256)


@dataclass(frozen=True)
class Sites:
    sites: tuple[Site, ...] = ()

    def get(self, code: str) -> Site | None:
        return next((site for site in self.sites if site.code == code), None)

    def for_token(self, token: str) -> Site | None:
        """The live site whose agent token is `token`, or `None`. An ended site's token no longer works."""
        if not token or len(token) > 200:
            return None
        for site in self.sites:
            if not site.ended and site.token_matches(token):
                return site
        return None

    @property
    def codes(self) -> set[str]:
        """Every code in the file, ended sites included: none of them is given out again."""
        return {site.code for site in self.sites}


def _merge(spans: list[Span]) -> list[Span]:
    merged: list[Span] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _subtract(spans: list[Span], holes: list[Span]) -> list[Span]:
    result = spans
    for hole_start, hole_end in holes:
        if hole_end <= hole_start:
            continue
        cut: list[Span] = []
        for start, end in result:
            if hole_end <= start or hole_start >= end:
                cut.append((start, end))
                continue
            if start < hole_start:
                cut.append((start, hole_start))
            if hole_end < end:
                cut.append((hole_end, end))
        result = cut
    return result


def new_code(taken: Iterable[str]) -> str:
    """A fresh site code that isn't in `taken` (every code ever given, ended sites included)."""
    used = set(taken)
    if len(used) >= 10_000:
        raise SitesError("every PTN- code is taken")
    while True:
        code = f"PTN-{secrets.randbelow(10_000):04d}"
        if code not in used:
            return code


# -- Reading the file --------------------------------------------------------------------------------------------


def _clock(text: object, where: str) -> time:
    if not isinstance(text, str) or not re.fullmatch(r"\d{2}:\d{2}", text):
        raise SitesError(f"{where}: give times as HH:MM")
    try:
        return time.fromisoformat(text)
    except ValueError:
        raise SitesError(f"{where}: {text!r} isn't a time of day") from None


def _instant(text: object, where: str) -> datetime:
    try:
        value = datetime.fromisoformat(str(text))
    except ValueError:
        raise SitesError(f"{where}: {text!r} isn't a date and time") from None
    if value.tzinfo is None:
        raise SitesError(f"{where}: give a UTC offset with {text!r}")
    try:
        return _utc(value)
    except OverflowError:
        raise SitesError(f"{where}: {text!r} is too long ago") from None


def _list(raw: dict, key: str, code: str) -> list:
    value = raw.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise SitesError(f"{code}: {key} must be a list")
    return value


def _entry(raw: object, index: int) -> Site:
    """`_site`, whose every failure is a `SitesError`: one entry must never stop the file, and with it every site."""
    try:
        return _site(raw, index)
    except SitesError:
        raise
    except Exception as exc:  # noqa: BLE001 - its text may quote the entry, so only its kind is kept
        code = raw.get("code") if isinstance(raw, dict) else None
        name = code if isinstance(code, str) and CODE_RE.fullmatch(code) else f"site {index}"
        raise SitesError(f"{name}: can't read the entry ({type(exc).__name__})") from None


def _site(raw: object, index: int) -> Site:
    if not isinstance(raw, dict):
        raise SitesError(f"site {index}: expected an object")
    code = raw.get("code")
    if not isinstance(code, str) or not CODE_RE.fullmatch(code):
        raise SitesError(f"site {index}: the code must be PTN- and four digits")
    unknown = sorted(str(key) for key in raw.keys() - SITE_KEYS)
    if unknown:
        raise SitesError(f"{code}: unknown keys: {', '.join(unknown)}")
    token_sha256 = raw.get("token_sha256")
    if not isinstance(token_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", token_sha256):
        raise SitesError(f"{code}: token_sha256 must be a lowercase hex sha256")
    try:
        zone = ZoneInfo(str(raw.get("timezone", "")))
    except (ZoneInfoNotFoundError, ValueError, OSError):  # OSError: a folder of zones
        raise SitesError(f"{code}: unknown timezone {raw.get('timezone')!r}") from None
    windows = []
    for n, item in enumerate(_list(raw, "windows", code)):
        where = f"{code} window {n}"
        days = item.get("days") if isinstance(item, dict) else None
        if not isinstance(days, list) or not days or any(day not in DAYS for day in days):
            raise SitesError(f"{where}: days must be a list of {', '.join(DAYS)}")
        start, end = _clock(item.get("start"), where), _clock(item.get("end"), where)
        windows.append(Window(days=frozenset(DAYS.index(day) for day in days), start=start, end=end))
    blackouts = []
    for n, item in enumerate(_list(raw, "blackouts", code)):
        where = f"{code} blackout {n}"
        if not isinstance(item, dict):
            raise SitesError(f"{where}: expected an object")
        start, end = _instant(item.get("start"), where), _instant(item.get("end"), where)
        if end <= start:
            raise SitesError(f"{where}: it ends before it starts")
        blackouts.append((start, end))
    busy_source = raw.get("busy_source") or None
    if busy_source is not None and (not isinstance(busy_source, str) or ":" not in busy_source):
        raise SitesError(f"{code}: busy_source must be module:function")
    if not isinstance(raw.get("shells", False), bool):
        raise SitesError(f"{code}: shells must be true or false")
    return Site(
        code=code,
        token_sha256=token_sha256,
        timezone=zone,
        windows=tuple(windows),
        blackouts=tuple(blackouts),
        busy_source=busy_source,
        ended=bool(raw.get("ended", False)),
        shells=raw.get("shells", False),
    )


def parse(data: object) -> Sites:
    if not isinstance(data, dict) or not isinstance(data.get("sites", []), list):
        raise SitesError('the sites file must be {"sites": [...]}')
    sites = tuple(_entry(raw, index) for index, raw in enumerate(data.get("sites", [])))
    codes = [site.code for site in sites]
    if len(set(codes)) != len(codes):
        raise SitesError("a code is listed twice")
    hashes = [site.token_sha256 for site in sites]
    if len(set(hashes)) != len(hashes):
        raise SitesError("two sites share a token")
    return Sites(sites)


def parse_each(data: object, last: Sites) -> Sites:
    """`parse` for a running Krater: a wrong entry affects its own site only. That site keeps its entry from `last`,
    the sites used so far, or isn't live when there is none. An entry that says it ended ends its site whatever else is
    wrong with it.

    A code or token listed twice belongs to the entry that already had both in `last`, wherever it is in the file: a
    copied token must not hand one site's machines and jobs to another. The other entry is a wrong one, and when `last`
    can't tell, so are both. A wrong entry's code and token count as listed too: what Krater can't use must not make
    them another site's."""
    if not isinstance(data, dict) or not isinstance(data.get("sites", []), list):
        raise SitesError('the sites file must be {"sites": [...]}')
    entries: list[Site] = []
    listed: list[tuple[object, str]] = []  # every entry's code (its place in the file without one) and token
    ended: dict[str, str] = {}
    for index, raw in enumerate(data.get("sites", [])):
        code, token = (raw.get("code"), raw.get("token_sha256")) if isinstance(raw, dict) else (None, None)
        token = token.strip().lower() if isinstance(token, str) else ""
        valid = isinstance(code, str) and CODE_RE.fullmatch(code) is not None
        listed.append((code if valid else index, token))
        if valid and raw.get("ended"):
            ended[code] = token
        try:
            entries.append(_entry(raw, index))
        except SitesError as exc:
            logger.error("krater.partner: %s; the other sites aren't affected", exc)
            before = last.get(code) if isinstance(code, str) else None
            if before is not None:
                entries.append(before)
    # Whose each token was: a live site's before an ended one's.
    owners = {site.token_sha256: site.code for site in sorted(last.sites, key=lambda site: not site.ended)}
    found = []
    for code in dict.fromkeys([*(site.code for site in entries), *ended]):
        candidates = [site for site in entries if site.code == code]
        others = {site.token_sha256 for site in entries if site.code != code}
        others |= {token for owner, token in listed if owner != code}
        if sum(owner == code for owner, _ in listed) > 1:
            logger.error("krater.partner: %s is listed twice; the other sites aren't affected", code)
            candidates = [site for site in candidates if owners.get(site.token_sha256) == code]
        site = candidates[0] if len(candidates) == 1 else None
        if site is not None and site.token_sha256 in others and owners.get(site.token_sha256) != code:
            logger.error("krater.partner: %s: its token is another site's too; not using this entry", code)
            site = None
        if site is None:
            before = last.get(code)
            if before is not None and before.token_sha256 not in others:
                site = before
        if code in ended:
            # Kept with nothing but its code and token when its entry is wrong: neither is ever used again.
            site = replace(site, ended=True) if site else Site(code, ended[code], ZoneInfo("UTC"), (), ended=True)
        if site is not None:
            found.append(site)
    return Sites(tuple(found))


def load(path: str) -> Sites:
    """The sites in the file at `path`, every entry checked; none when `path` is blank."""
    return parse(_read(path)) if path else Sites()


def _read(path: str) -> object:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise SitesError(f"can't read the partner sites file: {exc.strerror}") from None
    except json.JSONDecodeError as exc:
        raise SitesError(f"the partner sites file isn't JSON: line {exc.lineno}") from None
    except (ValueError, RecursionError):  # not UTF-8, or nested without end
        raise SitesError("the partner sites file isn't JSON") from None


_loaded: tuple[str, float, Sites] | None = None


def current(path: str) -> Sites:
    """The sites file at `path`, read again when it changes, so a new window takes effect without a restart. A file
    that stops parsing keeps the last good one, with an error in the log; one wrong entry affects its own site only
    (`parse_each`)."""
    global _loaded
    if not path:
        return Sites()
    try:
        mtime = Path(path).stat().st_mtime
    except OSError:
        mtime = -1.0
    if _loaded is not None and _loaded[0] == path and _loaded[1] == mtime:
        return _loaded[2]
    try:
        sites = parse_each(_read(path), _loaded[2] if _loaded is not None and _loaded[0] == path else Sites())
    except SitesError as exc:
        if _loaded is not None and _loaded[0] == path:
            logger.error("krater.partner: %s; keeping the last good sites file", exc)
            return _loaded[2]
        raise
    _loaded = (path, mtime, sites)
    return sites


# -- Busy sources ------------------------------------------------------------------------------------------------


class _Ask:
    """One call to a busy source, on its own thread."""

    def __init__(self) -> None:
        self.over = Event()  # answered, failed, or given up on after `BUSY_TIMEOUT`


class BusyTimes:
    """Busy times from each site's busy source, cached for `BUSY_CACHE`. `known` is false while Krater can't say when
    the site is busy: the source never answered, or its last answer is older than `BUSY_STALE`. Then the caller starts
    nothing there; the times given are still the last ones known. A failure is not tried again for `BUSY_CACHE`, so a
    source that can't be imported doesn't fill the log.

    A caller waits at most `BUSY_TIMEOUT`: a source that hangs must not hold up every other site and provider. Each
    source is asked once at a time. Until it answers, others get its last answer at once, or when there is none a few
    of them (`MAX_WAITING`) wait for it too. A call that hangs is left behind and the source asked again after
    `BUSY_CACHE`, until `MAX_ASKS` calls are left behind."""

    def __init__(self, resolve: Callable[[str], BusyFunction] | None = None) -> None:
        self._resolve = resolve or _import_source
        self._lock = Lock()
        # By site code and source, so a corrected source starts afresh.
        self._cache: dict[tuple[str, str], tuple[datetime, list[Span]]] = {}
        self._failed: dict[tuple[str, str], datetime] = {}
        self._current: dict[tuple[str, str], _Ask] = {}
        self._open: dict[tuple[str, str], int] = {}
        self._waiting = 0

    def get(self, site: Site, now: datetime) -> tuple[list[Span], bool]:
        if site.busy_source is None:
            return [], True
        key = (site.code, site.busy_source)
        with self._lock:
            cached, failed = self._cache.get(key), self._failed.get(key)
            if cached is not None and now - cached[0] < BUSY_CACHE:
                return cached[1], True
            if failed is not None and now - failed < BUSY_CACHE:
                return self._last(key, now)
            ask = self._current.get(key)
            mine = ask is None
            if mine:
                ask = self._start(key, site, now)
                if ask is None:
                    return self._last(key, now)
            else:
                last = self._last(key, now)
                if last[1] or self._waiting >= MAX_WAITING:
                    return last
                self._waiting += 1
        ask.over.wait(BUSY_TIMEOUT.total_seconds())
        with self._lock:
            if not mine:
                self._waiting -= 1
            elif self._current.get(key) is ask:
                self._current.pop(key)
                self._failed[key] = now
                ask.over.set()
                seconds = BUSY_TIMEOUT.total_seconds()
                logger.error("krater.partner: %s: the busy source gave no answer in %.0f seconds", site.code, seconds)
            return self._last(key, now)

    def _last(self, key: tuple[str, str], now: datetime) -> tuple[list[Span], bool]:
        cached = self._cache.get(key)
        return (cached[1], now - cached[0] < BUSY_STALE) if cached is not None else ([], False)

    def _start(self, key: tuple[str, str], site: Site, now: datetime) -> _Ask | None:
        """Ask the source on a new thread, or note a failure when it can't have one. Under the lock."""
        if self._open.get(key, 0) >= MAX_ASKS:
            self._failed[key] = now
            logger.error(
                "krater.partner: %s: %d calls to the busy source never returned; restart Krater once it works",
                site.code,
                MAX_ASKS,
            )
            return None
        ask = _Ask()
        try:
            Thread(target=self._run, args=(ask, key, site, now), name="krater-partner-busy", daemon=True).start()
        except RuntimeError:  # the process has no thread left
            self._failed[key] = now
            logger.exception("krater.partner: %s: can't ask the busy source", site.code)
            return None
        self._current[key] = ask
        self._open[key] = self._open.get(key, 0) + 1
        return ask

    def _run(self, ask: _Ask, key: tuple[str, str], site: Site, now: datetime) -> None:
        """Ask the source and keep its answer, also one that comes after its caller stopped waiting."""
        spans = None
        try:
            spans = self._ask(site, now)
        except BaseException:  # noqa: BLE001 - a private module may raise anything, `SystemExit` too
            logger.exception("krater.partner: %s: the busy source failed", site.code)
        with self._lock:
            self._open[key] -= 1
            cached = self._cache.get(key)
            if spans is None:
                if self._current.get(key) is ask:
                    self._failed[key] = now
            elif cached is None or cached[0] < now:  # not over the answer of a later call
                self._cache[key] = (now, spans)
                self._failed.pop(key, None)
            if self._current.get(key) is ask:
                self._current.pop(key)
            ask.over.set()

    def _ask(self, site: Site, now: datetime) -> list[Span]:
        source = self._resolve(site.busy_source)
        return [
            (_utc(start), _utc(end))
            for start, end in source(site.code, now - timedelta(days=1), now + HORIZON)
            if _utc(end) > _utc(start)
        ]


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("a time without a time zone")
    if value.year == datetime.max.year:
        return datetime.max.replace(tzinfo=UTC)  # "until further notice": its last hours don't fit in UTC
    return value.astimezone(UTC)


def _import_source(spec: str) -> BusyFunction:
    module_name, _, attr = spec.partition(":")
    return getattr(importlib.import_module(module_name), attr)


def new_site(path: str) -> tuple[str, str, dict]:
    """A new site for the file at `path` (blank: no file yet): its code, its agent token, and the entry to add to the
    file. The token is shown once; the file keeps only its hash."""
    code = new_code(load(path).codes if path and os.path.exists(path) else ())
    token = secrets.token_urlsafe(32)
    entry = {
        "code": code,
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "timezone": "UTC",
        "windows": [],
        "blackouts": [],
    }
    return code, token, entry


def main(argv: list[str] | None = None) -> int:
    """`python -m krater.partner.sites new [FILE]`: print a new site's entry and its agent token."""
    import sys

    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] != "new" or len(args) > 2:
        print("usage: python -m krater.partner.sites new [SITES_FILE]", file=sys.stderr)
        return 2
    code, token, entry = new_site(args[1] if len(args) == 2 else "")
    print(f"Add this to the sites file, then give {code}'s agents the token below.")
    print(json.dumps(entry, indent=2))
    print(f"Agent token (shown once): {token}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "BUSY_CACHE",
    "BUSY_STALE",
    "CODE_RE",
    "HORIZON",
    "BusyTimes",
    "Site",
    "Sites",
    "SitesError",
    "Span",
    "Window",
    "current",
    "load",
    "new_code",
    "parse",
    "parse_each",
]
