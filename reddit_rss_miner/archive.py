"""Archive records (Arctic Shift, Pushshift-format dumps) and the Arctic Shift API client.

Two rules this module exists to keep:

* **The Reddit feed token never goes here.** ``ArchiveTransport`` has no credentials at all, so an
  archive request cannot carry ``feed=``/``user=``. Archive modes run without a token.
* **Meaning, not just shape.** Archive ids are bare base36 (``abc123``) and become ``t3_``/``t1_``
  fullnames so they dedupe against RSS rows. A score read less than ``SCORE_SETTLE_SECONDS`` after
  posting is a placeholder (Arctic Shift stores 1 or 0 until its second retrieval about 36 hours
  later), so it is marked ``score_final = False`` instead of being passed off as the real number.

The API is a free service run by one person with no uptime guarantee. Server errors are retried
briefly and then raised as ``ArchiveUnavailable`` with what to do instead; dump files
(``dumps.py``) are the source that keeps working when it is down.
"""
from __future__ import annotations

import html
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

import requests

from .feed import ORIGIN_ARCTIC_API, Entry, extract_media_text
from .pacing import NoPacer, Pacer

ARCTIC_BASE_URL = "https://arctic-shift.photon-reddit.com"
ARCHIVE_USER_AGENT = "reddit-rss-miner/0.5"
PAGE_MAX = 100
IDS_MAX = 500
SCORE_SETTLE_SECONDS = 36 * 3600
REDDIT_URL = "https://www.reddit.com"

_DELETED = {"[deleted]", "[removed]"}
_POST_ID = re.compile(r"/comments/([a-z0-9]+)", re.I)
_TIME_WINDOWS = {"hour": 3600, "day": 86400, "week": 7 * 86400, "month": 31 * 86400, "year": 366 * 86400}


class ArchiveError(RuntimeError):
    """The archive answered, and the answer was an error (bad parameter, query timed out)."""


class ArchiveUnavailable(ArchiveError):
    """The archive did not answer usefully after retries: outage, tunnel error, timeout."""


# --------------------------------------------------------------------------- ids and times


def fullname(kind: str, thing_id: str | None) -> str | None:
    """``("t3", "abc")`` -> ``"t3_abc"``. Ids that already carry a prefix are kept."""
    if not thing_id:
        return None
    thing_id = str(thing_id)
    return thing_id if re.match(r"^t\d_", thing_id) else f"{kind}_{thing_id}"


def bare_id(thing_id: str) -> str:
    return re.sub(r"^t\d_", "", thing_id)


def post_id_of(post_url_or_path: str) -> str:
    """Bare post id from a URL, a ``r/x/comments/abc`` path, a fullname or a bare id."""
    m = _POST_ID.search(post_url_or_path)
    return m.group(1).lower() if m else bare_id(post_url_or_path.strip().strip("/"))


def parse_when(value: str | int | float | None) -> int | None:
    """``2024-01-31``, an ISO timestamp, or epoch seconds/milliseconds -> epoch seconds (UTC)."""
    if value is None or value == "":
        return None
    text = str(value).strip()
    if re.fullmatch(r"\d+(\.\d+)?", text):
        number = float(text)
        return int(number / 1000 if number > 1e11 else number)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as e:
        raise ValueError(f"cannot read {value!r} as a date: use YYYY-MM-DD, an ISO timestamp or epoch seconds") from e
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _epoch(value: Any) -> int | None:
    try:
        return int(float(value))       # dumps hold created_utc as a number or a numeric string
    except (TypeError, ValueError):
        return None


def _iso(epoch: int | None) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat() if epoch is not None else ""


# --------------------------------------------------------------------------- record -> Entry


def is_comment_record(record: Mapping[str, Any]) -> bool:
    name = str(record.get("name") or "")
    if name.startswith("t1_"):
        return True
    if name.startswith("t3_"):
        return False
    return "title" not in record and ("link_id" in record or "body" in record)


def _score_final(record: Mapping[str, Any], created: int | None) -> bool | None:
    meta = record.get("_meta") or {}
    if meta.get("retrieved_2nd_on"):
        return True
    retrieved = _epoch(record.get("retrieved_on")) or _epoch(record.get("retrieved_utc"))
    if retrieved is None or created is None:
        return None
    return retrieved - created >= SCORE_SETTLE_SECONDS


def _removal(record: Mapping[str, Any], text: str) -> str | None:
    meta = record.get("_meta") or {}
    known = meta.get("removal_type") or record.get("removed_by_category")
    if known:
        return str(known)
    if text.strip() == "[removed]":
        return "removed"
    if text.strip() == "[deleted]":
        return "deleted"
    return None


def entry_from_record(record: Mapping[str, Any], origin: str = ORIGIN_ARCTIC_API) -> Entry:
    """One archive JSON object (post or comment) as an ``Entry`` in the miner's own terms."""
    comment = is_comment_record(record)
    created = _epoch(record.get("created_utc"))
    sub = record.get("subreddit") or None
    author = record.get("author")
    author = None if author in (None, "", "[deleted]") else str(author)
    thing = str(record.get("id") or "")
    text = html.unescape(str(record.get("body" if comment else "selftext") or ""))

    if comment:
        link = fullname("t3", record.get("link_id"))
        permalink = record.get("permalink") or (f"/r/{sub}/comments/{bare_id(link)}/_/{thing}/" if sub and link else None)
        media = extract_media_text(text)
        title = ""
        parent = fullname("t1", record.get("parent_id"))
    else:
        link = None
        permalink = record.get("permalink") or (f"/r/{sub}/comments/{thing}/" if sub else None)
        target = None if record.get("is_self") else record.get("url")
        media = extract_media_text(text, str(target) if target else None)
        title = html.unescape(str(record.get("title") or ""))
        parent = None

    score = record.get("score")
    comments = record.get("num_comments")
    return Entry(
        id=fullname("t1" if comment else "t3", thing) or "",
        title=title,
        author=author,
        url=f"{REDDIT_URL}{permalink}" if permalink and str(permalink).startswith("/") else (permalink or None),
        updated=_iso(created),
        body=text,
        score=int(score) if isinstance(score, (int, float)) and not isinstance(score, bool) else None,
        num_comments=int(comments) if not comment and isinstance(comments, (int, float)) and not isinstance(comments, bool) else None,
        parent_id=parent,
        link_id=link,
        sub=str(sub) if sub else None,
        author_flair=record.get("author_flair_text") or None,
        post_flair=None if comment else (record.get("link_flair_text") or None),
        score_final=_score_final(record, created),
        removal=_removal(record, text),
        created_utc=created,
        origin=origin,
        **media,
    )


# --------------------------------------------------------------------------- transport


class ArchiveTransport:
    """GET JSON from the archive. Carries no credentials, by construction."""

    def __init__(
        self,
        session: requests.Session | None = None,
        base_url: str = ARCTIC_BASE_URL,
        user_agent: str = ARCHIVE_USER_AGENT,
        timeout: float = 60.0,
        max_attempts: int = 4,
        sleep: Callable[[float], None] = time.sleep,
        pacer: Pacer | None = None,
    ) -> None:
        self._session = session or requests.Session()
        self._session.headers["User-Agent"] = user_agent
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._pacer = pacer or NoPacer()

    def get(self, path: str, params: Mapping[str, Any] | None = None) -> list[dict]:
        query = {k: v for k, v in (params or {}).items() if v is not None}
        last = "no response"
        for attempt in range(self._max_attempts):
            self._pacer.acquire()
            try:
                response = self._session.get(f"{self._base_url}{path}", params=query, timeout=self._timeout)
            except requests.RequestException as e:
                last = type(e).__name__
                self._sleep(2.0 * 2 ** attempt)
                continue
            status = response.status_code
            if status == 429:
                wait = _header_seconds(response.headers, 30.0) + 1
                self._pacer.penalize(wait)
                self._sleep(wait)
                last = "HTTP 429"
                continue
            if status >= 500:
                last = f"HTTP {status}"
                self._sleep(2.0 * 2 ** attempt)
                continue
            payload = _json(response)
            message = _error_message(payload)
            if message and "timed out" in message.lower():
                last = message                  # their docs: a cold database often answers on the second try
                self._sleep(2.0 * 2 ** attempt)
                continue
            if status >= 400 or message:
                raise ArchiveError(f"archive refused {path}: {message or f'HTTP {status}'}")
            return _records(payload, path)
        raise ArchiveUnavailable(
            f"the archive did not answer {path} after {self._max_attempts} attempts (last: {last}). "
            "Arctic Shift is a free service with no uptime guarantee. Rerun with --resume when it is back, "
            "use --import with downloaded dump files, or use the live RSS source."
        )


def _header_seconds(headers: Mapping[str, str], default: float) -> float:
    for name in ("X-RateLimit-Reset", "X-Ratelimit-Reset", "Retry-After"):
        try:
            return float(headers[name])
        except (KeyError, TypeError, ValueError):
            continue
    return default


def _json(response: Any) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _error_message(payload: Any) -> str | None:
    if isinstance(payload, dict):
        error = payload.get("error")
        if error:
            return str(error)
        if "data" not in payload and isinstance(payload.get("message"), str):
            return payload["message"]
    return None


def _records(payload: Any, path: str) -> list[dict]:
    data = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(data, list):
        raise ArchiveError(f"archive answered {path} with something that is not a list of records")
    return [r for r in data if isinstance(r, dict)]


# --------------------------------------------------------------------------- client


class ArcticShiftClient:
    """Posts and comments from the Arctic Shift API, as ``Entry`` objects.

    Listing is by subreddit and time, oldest first, with no item ceiling. Filtering is left to the
    miner's own matcher: Reddit search syntax means nothing here, and the archive's keyword search is
    limited and refuses busy subreddits.
    """

    origin = ORIGIN_ARCTIC_API

    def __init__(self, transport: ArchiveTransport, clock: Callable[[], float] = time.time,
                 author: str | None = None) -> None:
        self._transport = transport
        self._clock = clock
        self.author = author             # listing is narrowed to this author; with no subreddit, across Reddit
        self.boundary_overflows = 0      # times more than a page of items shared one second (some may be missed)

    # ---- time-ordered listing
    def groups(self, subs: Sequence[str]) -> list[list[str]]:
        """The API lists one subreddit per request. With an author and no subreddit: one listing, all of Reddit."""
        if not subs and not self.author:
            raise ArchiveError("name at least one subreddit or an author: the API cannot list all of Reddit")
        return [[s] for s in subs] or [[]]

    def posts(self, subs: Sequence[str], after: int | None = None, before: int | None = None) -> Iterator[Entry]:
        for sub in (subs or [None]):
            yield from self._paged("/api/posts/search", {"subreddit": sub, "author": self.author}, after, before)

    def comments_in(self, subs: Sequence[str], after: int | None = None, before: int | None = None) -> Iterator[Entry]:
        for sub in (subs or [None]):
            yield from self._paged("/api/comments/search", {"subreddit": sub, "author": self.author}, after, before)

    def _paged(self, path: str, params: Mapping[str, Any], after: int | None, before: int | None,
               limit: int | None = None) -> Iterator[Entry]:
        """Oldest first. Each next page starts one second *before* the last item seen and drops the
        ids already yielded, so nothing is lost whether the archive treats ``after`` as inclusive or
        exclusive, and items sharing a second across a page edge are neither skipped nor repeated."""
        cursor = after
        recent: set[str] = set()         # ids yielded at or after cursor
        yielded = 0
        while True:
            page = [entry_from_record(r, self.origin) for r in self._transport.get(
                path, {**params, "sort": "asc", "limit": PAGE_MAX, "after": cursor, "before": before})]
            fresh = [e for e in page if e.id not in recent]
            for entry in fresh:
                yield entry
                yielded += 1
                if limit and yielded >= limit:
                    return
            if len(page) < PAGE_MAX:
                return
            last = max((e.created_utc or 0) for e in page)
            if not last:
                return                                 # no timestamps to page on
            step = last - 1
            if cursor is not None and step <= cursor:
                self.boundary_overflows += 1           # a full page inside two seconds: force progress
                step = cursor + 1
            recent = {e.id for e in page if (e.created_utc or 0) >= step}
            cursor = step

    # ---- single things
    def by_ids(self, kind: str, ids: Iterable[str]) -> dict[str, Entry]:
        """``kind`` is ``posts`` or ``comments``. Returns fullname -> Entry for the ids the archive has."""
        wanted = sorted({bare_id(i) for i in ids if i})
        found: dict[str, Entry] = {}
        for start in range(0, len(wanted), IDS_MAX):
            for record in self._transport.get(f"/api/{kind}/ids", {"ids": ",".join(wanted[start:start + IDS_MAX])}):
                entry = entry_from_record(record, self.origin)
                found[entry.id] = entry
        return found

    def lookup_posts(self, ids: Iterable[str]) -> dict[str, Entry]:
        return self.by_ids("posts", ids)

    def thread(self, post_id: str) -> list[Entry]:
        """Every archived comment under a post, oldest first, each with ``parent_id`` and ``score``."""
        return list(self._paged("/api/comments/search", {"link_id": bare_id(post_id)}, None, None))

    # ---- the RSS client's shape, so simple mode works on either source
    def comments(self, post_url_or_path: str) -> tuple[Entry | None, list[Entry]]:
        pid = post_id_of(post_url_or_path)
        post = self.by_ids("posts", [pid]).get(f"t3_{pid}")
        comments = self.thread(pid)
        if post:
            for c in comments:
                c.sub = c.sub or post.sub
        return post, comments

    def search(self, subreddit: str, query: str, limit: int = 25, sort: str = "relevance", t: str = "all") -> Iterator[Entry]:
        """Newest posts whose title or body contains the plain words of ``query``.

        A convenience for simple mode. The archive supports only plain keyword search within one
        subreddit and refuses it on very active ones; batch mining over the archive does not use this
        and scans by time instead.
        """
        words = " ".join(re.findall(r"[\w.'-]+", re.sub(r"\b(?:title|selftext):", "", query)))
        after = int(self._clock()) - _TIME_WINDOWS[t] if t in _TIME_WINDOWS else None
        got = 0
        for sub in [s for s in subreddit.split("+") if s]:
            records = self._transport.get("/api/posts/search", {
                "subreddit": sub, "query": words or None, "sort": "desc", "after": after,
                "limit": min(PAGE_MAX, limit - got)})
            for record in records:
                yield entry_from_record(record, self.origin)
                got += 1
                if got >= limit:
                    return
