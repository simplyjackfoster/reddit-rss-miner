"""Enrichment: fill in what RSS cannot carry (score, comment count, parent comment, flair) on rows
already mined, by looking each row's id up in an archive.

Only empty fields are filled, plus the score when the archive's is settled and the row's is not.
The row's own text, author and timestamps are left alone: the RSS copy is the live one, and an
archive copy can predate an edit. A row the archive does not have is written back unchanged and
counted, never dropped. The archive stores a placeholder score (1 or 0) for about 36 hours after a
post is made; those rows come back with ``score_final: false`` so they can be enriched again later.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping

from .batch import ROW_KEYS
from .feed import Entry

FILLED_FIELDS = ("score", "num_comments", "parent_id", "author_flair", "post_flair", "removal")
BATCH = 500

Lookup = Callable[[str, list[str]], Mapping[str, Entry]]     # ("posts" | "comments", fullnames) -> fullname -> Entry


@dataclass
class EnrichStats:
    rows: int = 0
    found: int = 0
    not_in_archive: int = 0
    fields_filled: int = 0
    scores_final: int = 0
    scores_provisional: int = 0
    unreadable_lines: int = 0

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def normalise_row(row: Mapping) -> dict:
    """Every schema key, in schema order, then anything else the row carried. Rows written before
    0.5 gain the new keys as unknown (``None``) and ``origin: "rss"``, which is what they were."""
    out = {key: row.get(key) for key in ROW_KEYS}
    out["origin"] = out["origin"] or "rss"
    for key in ("links", "images", "matched_terms", "author_flags"):
        out[key] = out[key] or []
    out.update({k: v for k, v in row.items() if k not in out})
    return out


def apply_entry(row: dict, entry: Entry) -> int:
    """Fill ``row`` from the archive's copy. Returns how many fields changed."""
    filled = 0
    settle = bool(entry.score_final) and not row.get("score_final") and entry.score is not None
    for name in FILLED_FIELDS:
        value = getattr(entry, name)
        if value is None:
            continue
        if row.get(name) is None or (name == "score" and settle):
            if row.get(name) != value:
                row[name] = value
                filled += 1
    if entry.score is not None and (row.get("score_final") is None or settle):
        row["score_final"] = entry.score_final
    return filled


def _batches(lines: Iterable[str], size: int, stats: EnrichStats) -> Iterable[list[dict]]:
    batch: list[dict] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            row["item_id"]
        except (ValueError, KeyError, TypeError):
            stats.unreadable_lines += 1
            continue
        batch.append(normalise_row(row))
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def enrich_file(in_path: str | Path, out_path: str | Path, lookup: Lookup, batch: int = BATCH) -> EnrichStats:
    """Stream ``in_path`` through ``lookup`` into ``out_path``. The two may be the same file: output
    goes to a temporary file that replaces the target only once every row has been written."""
    stats = EnrichStats()
    in_path, out_path = Path(in_path), Path(out_path)
    tmp = out_path.with_name(out_path.name + ".enriching")
    try:
        with in_path.open(encoding="utf-8") as src, tmp.open("w", encoding="utf-8") as dst:
            for rows in _batches(src, batch, stats):
                found: dict[str, Entry] = {}
                for kind, prefix in (("posts", "t3_"), ("comments", "t1_")):
                    ids = sorted({r["item_id"] for r in rows if str(r["item_id"]).startswith(prefix)})
                    if ids:
                        found.update(lookup(kind, ids))
                for row in rows:
                    stats.rows += 1
                    entry = found.get(row["item_id"])
                    if entry is None:
                        stats.not_in_archive += 1
                    else:
                        stats.found += 1
                        stats.fields_filled += apply_entry(row, entry)
                    if row.get("score") is not None:
                        if row.get("score_final"):
                            stats.scores_final += 1
                        else:
                            stats.scores_provisional += 1
                    dst.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.replace(tmp, out_path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return stats


def subs_in(path: str | Path) -> list[str]:
    """Distinct subreddits named in a rows file, to narrow a dump read."""
    subs: set[str] = set()
    with Path(path).open(encoding="utf-8") as f:
        for line in f:
            try:
                sub = json.loads(line).get("sub")
            except (ValueError, AttributeError):
                continue
            if sub:
                subs.add(sub)
    return sorted(subs)
