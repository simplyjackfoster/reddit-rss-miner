import json

import pytest

from reddit_rss_miner import ArchiveScanner, ArchiveUnavailable, AuthorFlagger, ScanOptions, ScanState, entry_from_record
from reddit_rss_miner.crawl import JsonlAppender
from reddit_rss_miner.scan import load_state, save_state, state_path_for_rows

from conftest import FakeArchive, archive_client, rc, rs

T0 = 1_700_000_000

POSTS = [
    rs("k1", T0 + 1, "Things vs Todoist app", "which task app?", score=41, link_flair_text="Question"),
    rs("k2", T0 + 2, "Daily thread", "anything goes"),
    rs("k3", T0 + 3, "Obsidian vault review", "my obsidian setup", score=7),
]
COMMENTS = [
    rc("c1", T0 + 10, "k2", "I use the Things app for tasks", score=12),
    rc("c2", T0 + 11, "k2", "things to avoid!", parent="t1_c1"),
    rc("c3", T0 + 12, "k1", "no opinion", parent="t3_k1"),
    rc("c4", T0 + 13, "old1", "obsidian is great", retrieved_on=T0 + 20),
]


class ListSource:
    """An archive source over in-memory records. ``titles`` gives it a lookup_posts, as the API has."""
    origin = "dump"

    def __init__(self, posts, comments, titles=None):
        self._posts, self._comments = posts, comments
        if titles is not None:
            self.lookup_posts = lambda ids: {i: entry_from_record(rs(i[3:], 0, titles[i])) for i in ids if i in titles}

    def groups(self, subs): return [list(subs)]
    def posts(self, subs, after=None, before=None): return (entry_from_record(r, self.origin) for r in self._posts)
    def comments_in(self, subs, after=None, before=None): return (entry_from_record(r, self.origin) for r in self._comments)


class Mem:
    def __init__(self): self.rows = []
    def append(self, rows): self.rows.extend(rows)


def scan(source, terms=None, **opts):
    mem = Mem()
    stats = ArchiveScanner(source, terms, AuthorFlagger.from_specs(["official:bob"]), ScanOptions(progress_every=0, **opts),
                           clock=lambda: 0.0).scan(["x"], mem)
    return stats, [r.to_dict() for r in mem.rows]


def test_filtered_scan_keeps_only_items_that_name_the_product_and_counts_every_discard(terms):
    stats, rows = scan(ListSource(POSTS, COMMENTS), {k: terms[k] for k in ("Things", "Obsidian", "Tana")})
    kept = {r["item_id"]: r for r in rows}
    assert set(kept) == {"t3_k1", "t3_k3", "t1_c1", "t1_c4"}, "the megathread post is not a row; its mentioning comment is"
    assert kept["t1_c1"]["post_title"] == "Daily thread" and kept["t1_c1"]["matched_in"] == "comment"
    assert kept["t1_c1"]["score"] == 12 and kept["t1_c1"]["parent_id"] == "t3_k2" and kept["t1_c1"]["origin"] == "dump"
    assert kept["t1_c1"]["author_flags"] == ["official"] and kept["t1_c1"]["sub"] == "x" and kept["t1_c1"]["post_id"] == "t3_k2"
    assert kept["t3_k1"]["post_flair"] == "Question" and kept["t3_k1"]["num_comments"] == 3 and kept["t3_k1"]["score_final"] is True
    assert stats.posts_seen == 3 and stats.comments_seen == 4 and stats.rows == {"post": 2, "comment": 2, "thread_context": 0, "dedicated_subreddit": 0}
    assert stats.per_term["Things"] == {"posts_kept": 1, "comments_kept": 1, "verdict": "ok"} and stats.per_term["Tana"]["verdict"] == "no_matches"
    assert sum(stats.discarded.values()) == 7 * 3 - 4 and stats.discarded["excluded_pattern"] == 1
    assert stats.summary()["discard_rate"] == round(1 - 4 / 7, 4) and stats.complete
    assert stats.provisional_scores == 1 and kept["t1_c4"]["score_final"] is False
    assert stats.titles_missing == 1 and kept["t1_c4"]["post_title"] == "", "post old1 is outside the source and it has no lookup"


def test_thread_context_and_title_lookup(terms):
    source = ListSource(POSTS, COMMENTS, titles={"t3_old1": "Notes apps in 2019"})
    stats, rows = scan(source, {"Things": terms["Things"], "Obsidian": terms["Obsidian"]}, thread_context=True)
    by_id = {r["item_id"]: r for r in rows}
    assert by_id["t1_c3"]["matched_in"] == "thread_context" and by_id["t1_c3"]["matched_terms"] == ["Things"]
    assert "t1_c2" not in by_id, "context rows exist only under posts that matched"
    assert by_id["t1_c4"]["post_title"] == "Notes apps in 2019" and stats.titles_missing == 0


def test_unfiltered_scan_is_a_crawl_with_no_ceiling():
    posts = [rs(f"p{i:04d}", T0 + i, f"post {i}") for i in range(1500)]
    stats, rows = scan(ListSource(posts, COMMENTS[:1]))
    assert len(rows) == 1501 and {r["matched_in"] for r in rows} == {"dedicated_subreddit"} and stats.rows["dedicated_subreddit"] == 1501
    assert stats.summary()["discard_rate"] is None and not stats.filtered


@pytest.mark.parametrize("inclusive", [False, True])
def test_scan_resumes_after_an_archive_outage_with_nothing_lost_or_doubled(tmp_path, terms, inclusive):
    posts = [rs(f"p{i:03d}", T0 + i // 2, "Obsidian tips" if i % 3 == 0 else "misc") for i in range(260)]
    comments = [rc(f"c{i:03d}", T0 + 500 + i // 2, f"p{i % 260:03d}", "obsidian again" if i % 4 == 0 else "ok") for i in range(330)]
    only = {"Obsidian": terms["Obsidian"]}
    options = ScanOptions(chunk=50, progress_every=0)

    def run(fake, rows_path, state=None, resume=False):
        appender = JsonlAppender(rows_path, resume=resume)
        state = state or ScanState()
        try:
            ArchiveScanner(archive_client(fake), only, None, options, clock=lambda: 0.0).scan(
                ["x"], appender, state, lambda st: save_state(state_path_for_rows(rows_path), st))
        finally:
            appender.close()
        return state.stats

    whole = tmp_path / "whole.jsonl"
    expected = run(FakeArchive(posts, comments, inclusive=inclusive), whole)

    part = tmp_path / "part.jsonl"
    with pytest.raises(ArchiveUnavailable):
        run(FakeArchive(posts, comments, inclusive=inclusive, fail_after=5), part)
    saved = json.loads(state_path_for_rows(part).read_text())
    assert saved["complete"] is False and saved["checkpoint"]["phase"] == "comments" and saved["checkpoint"]["cursor"] is not None

    state = load_state(state_path_for_rows(part), part)
    resumed = run(FakeArchive(posts, comments, inclusive=inclusive), part, state, resume=True)
    ids = lambda p: [json.loads(l)["item_id"] for l in p.read_text().splitlines()]
    assert ids(part) == ids(whole) and len(set(ids(part))) == len(ids(part))
    assert resumed.complete and (resumed.posts_seen, resumed.comments_seen, resumed.rows, resumed.discarded) == \
        (expected.posts_seen, expected.comments_seen, expected.rows, expected.discarded)
    assert all(json.loads(l)["post_title"] for l in part.read_text().splitlines()), "titles survive the resume via the lookup"
