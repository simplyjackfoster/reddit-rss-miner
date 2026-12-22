"""Archive scan: every post and comment of the named subreddits in a time window, from an archive
source (the Arctic Shift API or local dump files), through the same relevance filter batch mode uses.

Why a scan and not a search: the RSS source can only see what Reddit's search returns (it varies
between runs and stops at about 1,000 items). An archive lists everything, so the miner reads all of
it and lets the matcher decide. Coverage is then a property of the window, not of a search engine:
with terms, every item in the window was tested and every discard is counted; without terms every
item is a row, tagged ``dedicated_subreddit`` like a crawl.

Posts are read first so comment rows can carry their thread's title. A comment whose post was not
in the window gets its title from the source's ``lookup_posts`` when it has one (the API does);
otherwise the title is left empty and counted in ``titles_missing``.

Resume: after each chunk the scanner hands its stats and a checkpoint (phase, group, the timestamp
reached and the ids already handled at that second) to ``save``. A resumed scan asks the source for
items from one second before the checkpoint and drops what it already handled, so nothing is missed
or counted twice whichever way the source treats its ``after`` bound.
"""
from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Mapping, Protocol, Sequence

from .archive import bare_id
from .authors import AuthorFlagger
from .batch import MATCHED_IN_COMMENT, MATCHED_IN_POST, MATCHED_IN_THREAD_CONTEXT, Row
from .crawl import MATCHED_IN_DEDICATED, RowAppender
from .feed import Entry
from .terms import DISCARD_REASONS, Term

PHASES = ("posts", "comments")
PHASE_DONE = "done"
VERDICT_OK = "ok"
VERDICT_NO_MATCHES = "no_matches"


class ArchiveSource(Protocol):
    origin: str

    def groups(self, subs: Sequence[str]) -> list[list[str]]: ...
    def posts(self, subs: Sequence[str], after: int | None = None, before: int | None = None) -> Iterator[Entry]: ...
    def comments_in(self, subs: Sequence[str], after: int | None = None, before: int | None = None) -> Iterator[Entry]: ...


@dataclass(frozen=True)
class ScanOptions:
    after: int | None = None           # epoch seconds, UTC
    before: int | None = None
    thread_context: bool = False
    chunk: int = 500                   # items per write and per checkpoint
    progress_every: int = 10           # chunks between progress lines; 0 disables


@dataclass
class Checkpoint:
    phase: str = PHASES[0]
    group: int = 0
    cursor: int | None = None
    ids_at_cursor: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"phase": self.phase, "group": self.group, "cursor": self.cursor, "ids_at_cursor": list(self.ids_at_cursor)}

    @classmethod
    def from_dict(cls, d: Mapping) -> "Checkpoint":
        return cls(d.get("phase", PHASES[0]), int(d.get("group", 0)), d.get("cursor"), list(d.get("ids_at_cursor", [])))


@dataclass
class ScanStats:
    origin: str = ""
    subs: list[str] = field(default_factory=list)
    after: int | None = None
    before: int | None = None
    filtered: bool = False
    posts_seen: int = 0
    comments_seen: int = 0
    rows: dict[str, int] = field(default_factory=lambda: {
        MATCHED_IN_POST: 0, MATCHED_IN_COMMENT: 0, MATCHED_IN_THREAD_CONTEXT: 0, MATCHED_IN_DEDICATED: 0})
    discarded: dict[str, int] = field(default_factory=lambda: {r: 0 for r in DISCARD_REASONS})
    per_term: dict[str, dict] = field(default_factory=dict)
    provisional_scores: int = 0        # rows whose score the archive had not settled yet
    titles_missing: int = 0
    boundary_overflows: int = 0
    lines_unreadable: int = 0
    elapsed_seconds: float = 0.0
    complete: bool = False

    def summary(self) -> dict:
        seen = self.posts_seen + self.comments_seen
        kept = self.rows[MATCHED_IN_POST] + self.rows[MATCHED_IN_COMMENT] + self.rows[MATCHED_IN_DEDICATED]
        return {
            "items_evaluated": seen, "rows_kept": kept, "rows_thread_context": self.rows[MATCHED_IN_THREAD_CONTEXT],
            "discard_rate": round(1 - kept / seen, 4) if seen and self.filtered else None,
            "verdicts": {name: t["verdict"] for name, t in self.per_term.items()},
        }

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["rows"], d["discarded"] = dict(self.rows), dict(self.discarded)
        d["per_term"] = {k: dict(v) for k, v in self.per_term.items()}
        d["elapsed_seconds"] = round(self.elapsed_seconds, 1)
        d["summary"] = self.summary()
        return d

    @classmethod
    def from_dict(cls, d: Mapping) -> "ScanStats":
        s = cls()
        for key, value in d.items():
            if key != "summary" and hasattr(s, key):
                setattr(s, key, value)
        return s


@dataclass
class ScanState:
    """Everything a scan carries between chunks; persisted (minus the caches) to resume."""
    stats: ScanStats = field(default_factory=ScanStats)
    checkpoint: Checkpoint = field(default_factory=Checkpoint)
    threads: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)   # post id -> (title, flair); title None = looked up, not found
    post_terms: dict[str, list[str]] = field(default_factory=dict)             # matched post id -> term names
    written: set[str] = field(default_factory=set)                             # item ids already in the output


def state_path_for_rows(rows_path: str | Path) -> Path:
    text = str(rows_path)
    return Path((text[:-6] if text.endswith(".jsonl") else text[:-5] if text.endswith(".json") else text) + ".scan.json")


def save_state(path: str | Path, state: ScanState) -> None:
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps({**state.stats.to_dict(), "checkpoint": state.checkpoint.to_dict()}, indent=2))
    tmp.replace(path)


def load_state(state_path: str | Path, rows_path: str | Path) -> ScanState:
    """Stats and checkpoint from the state file; thread titles, matched posts and written ids from the rows."""
    raw = json.loads(Path(state_path).read_text())
    state = ScanState(stats=ScanStats.from_dict(raw), checkpoint=Checkpoint.from_dict(raw.get("checkpoint", {})))
    rows = Path(rows_path)
    if rows.exists():
        with rows.open(encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    state.written.add(row["item_id"])
                except (ValueError, KeyError, TypeError):
                    continue
                if row.get("post_title"):
                    state.threads.setdefault(row["post_id"], (row["post_title"], row.get("post_flair")))
                if row.get("item_type") == "post" and row.get("matched_in") == MATCHED_IN_POST:
                    state.post_terms[row["item_id"]] = list(row.get("matched_terms") or [])
    return state


class ScanReporter(Protocol):
    def progress(self, phase: str, subs: Sequence[str], stats: ScanStats, at: str) -> None: ...


class NullScanReporter:
    def progress(self, *a, **k) -> None: ...


class StderrScanReporter:
    def __init__(self, stream=None) -> None:
        self._stream = stream or sys.stderr

    def progress(self, phase, subs, stats, at):
        where = "+".join(subs) if subs else "all subreddits"
        print(f"[scan {phase} {where}] posts {stats.posts_seen} | comments {stats.comments_seen} | "
              f"rows {sum(stats.rows.values())} | at {at[:10] or '?'}", file=self._stream, flush=True)


class ArchiveScanner:
    def __init__(self, source: ArchiveSource, terms: Mapping[str, Term] | None = None,
                 flagger: AuthorFlagger | None = None, options: ScanOptions = ScanOptions(),
                 reporter: ScanReporter | None = None, clock: Callable[[], float] | None = None) -> None:
        self._source = source
        self._terms = dict(terms or {})
        self._flagger = flagger or AuthorFlagger()
        self._opt = options
        self._report = reporter or NullScanReporter()
        self._clock = clock or (lambda: time.time())

    def scan(self, subs: Sequence[str], out: RowAppender, state: ScanState | None = None,
             save: Callable[[ScanState], None] | None = None) -> ScanStats:
        """Raises whatever the source raises (an archive outage, say) *after* the last finished chunk
        has been written and saved, so the caller can report it and the run can be resumed."""
        started = self._clock()
        state = state or ScanState()
        stats, cp = state.stats, state.checkpoint
        base_elapsed, base_overflows, base_unreadable = stats.elapsed_seconds, stats.boundary_overflows, stats.lines_unreadable
        stats.origin, stats.subs = self._source.origin, list(subs)
        stats.after, stats.before, stats.filtered = self._opt.after, self._opt.before, bool(self._terms)
        for name in self._terms:
            stats.per_term.setdefault(name, {"posts_kept": 0, "comments_kept": 0, "verdict": None})
        groups = self._source.groups(subs)

        def checkpoint() -> None:
            stats.elapsed_seconds = base_elapsed + (self._clock() - started)
            stats.boundary_overflows = base_overflows + getattr(self._source, "boundary_overflows", 0)
            counts = getattr(self._source, "counts", None)
            stats.lines_unreadable = base_unreadable + (counts.bad_lines if counts is not None else 0)
            if save:
                save(state)

        try:
            for phase in PHASES:
                if cp.phase == PHASE_DONE or PHASES.index(phase) < PHASES.index(cp.phase):
                    continue
                for index, group in enumerate(groups):
                    if index < cp.group:
                        continue
                    self._scan_group(phase, group, state, out, checkpoint)
                    cp.group, cp.cursor, cp.ids_at_cursor = index + 1, None, []
                    checkpoint()
                cp.phase = PHASES[PHASES.index(phase) + 1] if phase != PHASES[-1] else PHASE_DONE
                cp.group = 0
            for name, t in stats.per_term.items():
                t["verdict"] = VERDICT_OK if t["posts_kept"] or t["comments_kept"] else VERDICT_NO_MATCHES
            stats.complete = True
        finally:
            checkpoint()
        return stats

    # ---- one (phase, group) stream, in chunks
    def _scan_group(self, phase: str, group: list[str], state: ScanState, out: RowAppender,
                    checkpoint: Callable[[], None]) -> None:
        cp = state.checkpoint
        after, floor, handled = self._opt.after, None, set()
        if cp.cursor is not None:                    # resuming inside this stream
            after, floor, handled = cp.cursor - 1, cp.cursor, set(cp.ids_at_cursor)
        read = self._source.posts if phase == "posts" else self._source.comments_in
        buffer: list[Entry] = []
        chunks = 0
        for entry in read(group, after, self._opt.before):
            when = entry.created_utc or 0
            if floor is not None and (when < floor or entry.id in handled):
                continue
            buffer.append(entry)
            if len(buffer) >= self._opt.chunk:
                self._flush(phase, buffer, state, out)
                chunks += 1
                checkpoint()
                if self._opt.progress_every and chunks % self._opt.progress_every == 0:
                    self._report.progress(phase, group, state.stats, buffer[-1].updated)
                buffer = []
        if buffer:
            self._flush(phase, buffer, state, out)
            self._report.progress(phase, group, state.stats, buffer[-1].updated)

    def _flush(self, phase: str, entries: list[Entry], state: ScanState, out: RowAppender) -> None:
        rows = self._post_rows(entries, state) if phase == "posts" else self._comment_rows(entries, state)
        fresh = [r for r in rows if r.item_id not in state.written]
        for row in fresh:
            state.stats.rows[row.matched_in] += 1
            if row.score_final is False:
                state.stats.provisional_scores += 1
        out.append(fresh)
        cp = state.checkpoint
        for entry in entries:
            when = entry.created_utc
            if when is None:
                continue
            if when != cp.cursor:
                cp.cursor, cp.ids_at_cursor = when, []
            cp.ids_at_cursor.append(entry.id)

    # ---- posts
    def _post_rows(self, posts: list[Entry], state: ScanState) -> list[Row]:
        rows: list[Row] = []
        for post in posts:
            state.stats.posts_seen += 1
            state.threads[post.id] = (post.title, post.post_flair)
            if not self._terms:
                rows.append(self._row(post, post, MATCHED_IN_DEDICATED, [], None))
                continue
            matched = self._match(f"{post.title}\n{post.body}", "posts_kept", state.stats)
            if matched:
                state.post_terms[post.id] = [name for name, _ in matched]
                rows.append(self._row(post, post, MATCHED_IN_POST, [name for name, _ in matched], matched[0][1]))
        return rows

    # ---- comments
    def _comment_rows(self, comments: list[Entry], state: ScanState) -> list[Row]:
        pending: list[tuple[Entry, str, list[str], str | None]] = []
        for comment in comments:
            state.stats.comments_seen += 1
            if not self._terms:
                pending.append((comment, MATCHED_IN_DEDICATED, [], None))
                continue
            matched = self._match(comment.body, "comments_kept", state.stats)
            if matched:
                pending.append((comment, MATCHED_IN_COMMENT, [name for name, _ in matched], matched[0][1]))
            elif self._opt.thread_context and comment.link_id in state.post_terms:
                pending.append((comment, MATCHED_IN_THREAD_CONTEXT, list(state.post_terms[comment.link_id]), None))
        self._fill_threads({c.link_id for c, *_ in pending if c.link_id and c.link_id not in state.threads}, state)
        rows: list[Row] = []
        for comment, matched_in, terms, snippet in pending:
            title, flair = state.threads.get(comment.link_id or "", (None, None))
            if title is None:
                state.stats.titles_missing += 1
            link = comment.link_id or ""
            thread_url = f"https://www.reddit.com/r/{comment.sub}/comments/{bare_id(link)}/" if comment.sub and link else None
            post = Entry(id=link, title=title or "", author=None, url=thread_url, updated="", body="",
                         sub=comment.sub, post_flair=flair, origin=comment.origin)
            rows.append(self._row(post, comment, matched_in, terms, snippet))
        return rows

    def _fill_threads(self, missing: set[str], state: ScanState) -> None:
        lookup = getattr(self._source, "lookup_posts", None)
        if not missing or lookup is None:
            return
        found = lookup(sorted(missing))
        for post_id in missing:
            post = found.get(post_id)
            state.threads[post_id] = (post.title, post.post_flair) if post else (None, None)

    # ---- shared
    def _match(self, text: str, counter: str, stats: ScanStats) -> list[tuple[str, str | None]]:
        matched: list[tuple[str, str | None]] = []
        for name, term in self._terms.items():
            result = term.match(text)
            if result.matched:
                matched.append((name, result.snippet))
                stats.per_term[name][counter] += 1
            else:
                stats.discarded[result.reason] += 1
        return matched

    def _row(self, post: Entry, item: Entry, matched_in: str, terms: list[str], snippet: str | None) -> Row:
        return Row.build(post, item, matched_in, terms, snippet, self._flagger.flags(item.author))
