"""Local dump files as a source: Arctic Shift and Pushshift-format ``.zst`` dumps, and JSONL exports.

This is the source with no third party in the loop. Once a file is on disk it keeps working whatever
happens to the archive's server, needs no token, and has no rate limit and no listing ceiling.

Reads, without unpacking to disk:
  ``.zst``                       monthly ``RS_*``/``RC_*`` dumps and per-subreddit dumps (needs ``zstandard``)
  ``.jsonl`` ``.ndjson`` ``.txt``  one JSON object per line, e.g. the archive's download tool
  ``.gz``                        any of the above line formats, gzipped
  ``.json``                      one JSON array, or an object with a ``data`` array

A monthly dump holds all of Reddit, so when subreddits are named each line is tested with a regex
for its ``"subreddit"`` value before it is parsed as JSON. The old ``.zst_blocks`` format was
discontinued upstream in 2024 and is not read.
"""
from __future__ import annotations

import gzip
import io
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from .archive import entry_from_record, is_comment_record
from .feed import ORIGIN_DUMP, Entry

ZSTD_MAX_WINDOW = 2 ** 31            # the dumps are compressed with a long window; the default refuses them
KIND_POSTS, KIND_COMMENTS, KIND_MIXED = "posts", "comments", "mixed"


class ZstandardMissing(RuntimeError):
    pass


class UnsupportedDump(RuntimeError):
    pass


def _open_text(path: Path) -> io.TextIOBase:
    """A text stream over the file. Decoding is incremental, so a multi-byte character split across
    two decompressed chunks is read whole; undecodable bytes become U+FFFD instead of ending the run."""
    suffix = path.suffix.lower()
    if suffix == ".zst_blocks":
        raise UnsupportedDump(f"{path.name}: the .zst_blocks format was discontinued upstream; download the .zst release instead")
    if suffix == ".zst":
        try:
            import zstandard
        except ImportError as e:  # pragma: no cover
            raise ZstandardMissing("zstandard is not installed. Run: pip install zstandard   (or pip install 'reddit-rss-miner[dumps]')") from e
        raw = path.open("rb")
        reader = zstandard.ZstdDecompressor(max_window_size=ZSTD_MAX_WINDOW).stream_reader(raw, read_across_frames=True, closefd=True)   # dumps made by parallel zstd hold many frames
        return io.TextIOWrapper(io.BufferedReader(reader, buffer_size=1 << 22), encoding="utf-8", errors="replace")
    if suffix == ".gz":
        return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8", errors="replace")
    return path.open("r", encoding="utf-8", errors="replace")


def file_kind(path: str | Path) -> str:
    """What a dump holds, from its name alone. Anything unrecognised is read for both."""
    name = Path(path).name.lower()
    if name.startswith("rs_") or "submission" in name or "_posts" in name or name.startswith("posts"):
        return KIND_POSTS
    if name.startswith("rc_") or "comment" in name:
        return KIND_COMMENTS
    return KIND_MIXED


def subreddit_filter(subs: Sequence[str]) -> re.Pattern[str] | None:
    names = [re.escape(s.strip().removeprefix("r/")) for s in subs if s.strip()]
    return re.compile(r'"subreddit"\s*:\s*"(?:' + "|".join(names) + r')"', re.I) if names else None


@dataclass
class ReadCounts:
    lines: int = 0
    bad_lines: int = 0

    def to_dict(self) -> dict:
        return {"lines": self.lines, "bad_lines": self.bad_lines}


def iter_records(path: str | Path, line_filter: re.Pattern[str] | None = None,
                 counts: ReadCounts | None = None) -> Iterator[dict[str, Any]]:
    """JSON objects from one dump file. Lines that are not JSON objects are counted, not fatal."""
    path = Path(path)
    counts = counts if counts is not None else ReadCounts()
    if path.suffix.lower() == ".json":
        payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        for record in (payload.get("data", []) if isinstance(payload, dict) else payload):
            counts.lines += 1
            if isinstance(record, dict):
                yield record
            else:
                counts.bad_lines += 1
        return
    with _open_text(path) as stream:
        for line in stream:
            if not line.strip():
                continue
            counts.lines += 1
            if line_filter is not None and not line_filter.search(line):
                continue
            try:
                record = json.loads(line)
            except ValueError:
                counts.bad_lines += 1
                continue
            if isinstance(record, dict):
                yield record
            else:
                counts.bad_lines += 1


@dataclass
class DumpSource:
    """Posts and comments from local files, in the shape the archive scanner reads."""

    files: Sequence[str | Path]
    counts: ReadCounts = field(default_factory=ReadCounts)
    origin: str = ORIGIN_DUMP
    author: str | None = None            # only this author's items, any subreddit unless subs are named

    def groups(self, subs: Sequence[str]) -> list[list[str]]:
        """Files are read once for every subreddit together."""
        return [list(subs)]

    def posts(self, subs: Sequence[str], after: int | None = None, before: int | None = None) -> Iterator[Entry]:
        return self._entries(subs, after, before, comments=False)

    def comments_in(self, subs: Sequence[str], after: int | None = None, before: int | None = None) -> Iterator[Entry]:
        return self._entries(subs, after, before, comments=True)

    def _entries(self, subs: Sequence[str], after: int | None, before: int | None, comments: bool) -> Iterator[Entry]:
        line_filter = subreddit_filter(subs)
        wanted = {s.strip().removeprefix("r/").lower() for s in subs if s.strip()}
        skip = KIND_POSTS if comments else KIND_COMMENTS
        for path in self.files:
            if file_kind(path) == skip:
                continue
            for record in iter_records(path, line_filter, self.counts):
                if is_comment_record(record) != comments:
                    continue
                if wanted and str(record.get("subreddit") or "").lower() not in wanted:
                    continue
                if self.author and str(record.get("author") or "").lower() != self.author.lower():
                    continue
                entry = entry_from_record(record, self.origin)
                when = entry.created_utc
                if when is not None and ((after is not None and when < after) or (before is not None and when >= before)):
                    continue
                yield entry

    def by_ids(self, ids: Iterable[str], subs: Sequence[str] = ()) -> dict[str, Entry]:
        """Fullname -> Entry for the wanted ids found in the files. ``subs`` narrows the read."""
        wanted = set(ids)
        found: dict[str, Entry] = {}
        if not wanted:
            return found
        line_filter = subreddit_filter(subs)
        for path in self.files:
            for record in iter_records(path, line_filter, self.counts):
                prefix = "t1_" if is_comment_record(record) else "t3_"
                if f"{prefix}{record.get('id')}" not in wanted:
                    continue
                entry = entry_from_record(record, self.origin)
                kept = found.get(entry.id)
                if kept is None or (entry.score_final and not kept.score_final):
                    found[entry.id] = entry
        return found
