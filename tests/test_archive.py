import pytest
import requests

from reddit_rss_miner import ArchiveError, ArchiveTransport, ArchiveUnavailable, entry_from_record, parse_when
from reddit_rss_miner.archive import post_id_of

from conftest import ArchiveResp, FakeArchive, archive_client, rc, rs

T0 = 1_700_000_000


def test_post_record_becomes_an_entry_in_the_miners_terms():
    e = entry_from_record(rs("abc", str(T0), "Chase &amp; Amex", "see https://example.org/a). and https://i.redd.it/p.png",
                             is_self=False, url="https://news.example.com/story", author="[deleted]",
                             link_flair_text="Discussion", author_flair_text="mod"))
    assert e.id == "t3_abc" and e.is_post and e.title == "Chase & Amex" and e.author is None
    assert e.url == "https://www.reddit.com/r/x/comments/abc/t/" and e.updated == "2023-11-14T22:13:20+00:00"
    assert e.created_utc == T0, "created_utc arrives as a number or a numeric string"
    assert e.links == ["https://news.example.com/story", "https://example.org/a"] and e.images == ["https://i.redd.it/p.png"]
    assert (e.score, e.num_comments, e.post_flair, e.author_flair, e.sub, e.origin) == (5, 3, "Discussion", "mod", "x", "arctic_api")


def test_comment_record_ids_parent_and_built_permalink():
    e = entry_from_record({"id": "c1", "subreddit": "x", "created_utc": T0, "link_id": "t3_abc", "parent_id": "t1_c0",
                           "body": "[removed]", "author": "bob", "score": None})
    assert e.id == "t1_c1" and e.is_comment and e.link_id == "t3_abc" and e.parent_id == "t1_c0"
    assert e.url == "https://www.reddit.com/r/x/comments/abc/_/c1/"
    assert e.score is None and e.num_comments is None and e.removal == "removed" and e.score_final is None


def test_score_is_final_only_once_the_archive_reread_it():
    fresh = entry_from_record(rc("a", T0, "p", "hi", retrieved_on=T0 + 5))
    settled = entry_from_record(rc("b", T0, "p", "hi", retrieved_on=T0 + 5, _meta={"retrieved_2nd_on": T0 + 130_000}))
    old = entry_from_record(rc("c", T0, "p", "hi", retrieved_on=T0 + 37 * 3600))
    assert (fresh.score_final, settled.score_final, old.score_final) == (False, True, True)
    assert entry_from_record(rc("d", T0, "p", "x", _meta={"removal_type": "moderator"})).removal == "moderator"


def transport(responses, **kw):
    class Scripted:
        def __init__(self): self.calls, self.headers = [], {}
        def get(self, url, params=None, timeout=None):
            self.calls.append((url, dict(params or {})))
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
    session, slept = Scripted(), []
    return ArchiveTransport(session=session, sleep=slept.append, **kw), session, slept


def test_transport_sends_no_credentials_and_an_honest_user_agent():
    t, s, _ = transport([ArchiveResp(200, {"data": [{"id": "a"}]})])
    assert t.get("/api/posts/search", {"subreddit": "x", "after": None}) == [{"id": "a"}]
    url, params = s.calls[0]
    assert url == "https://arctic-shift.photon-reddit.com/api/posts/search" and params == {"subreddit": "x"}
    assert "feed" not in params and "user" not in params and s.headers["User-Agent"].startswith("reddit-rss-miner/")


def test_transport_waits_out_a_rate_limit_and_accepts_a_bare_list():
    t, s, slept = transport([ArchiveResp(429, None, {"X-RateLimit-Reset": "7"}), ArchiveResp(200, [{"id": "a"}])])
    assert t.get("/p") == [{"id": "a"}] and slept == [8.0] and len(s.calls) == 2


def test_outage_is_retried_then_reported_with_what_to_do():
    t, s, slept = transport([ArchiveResp(530, None), requests.ConnectionError("x"), ArchiveResp(502, None)], max_attempts=3)
    with pytest.raises(ArchiveUnavailable) as ei:
        t.get("/api/posts/search")
    assert len(s.calls) == 3 and slept == [2.0, 4.0, 8.0]
    assert "HTTP 502" in str(ei.value) and "--import" in str(ei.value) and "--resume" in str(ei.value)


def test_error_answers_raise_and_a_query_timeout_is_retried_once_more():
    t, _, _ = transport([ArchiveResp(400, {"error": "Invalid subreddit"})])
    with pytest.raises(ArchiveError, match="Invalid subreddit"):
        t.get("/p")
    t, s, _ = transport([ArchiveResp(200, {"error": "Query timed out"}), ArchiveResp(200, {"data": []})])
    assert t.get("/p") == [] and len(s.calls) == 2
    t, _, _ = transport([ArchiveResp(200, {"data": "nope"})])
    with pytest.raises(ArchiveError):
        t.get("/p")


@pytest.mark.parametrize("inclusive", [False, True])
def test_paging_neither_skips_nor_repeats_items_that_share_a_second(inclusive):
    """250 posts, three per second, so every page edge falls inside a second."""
    posts = [rs(f"p{i:03d}", T0 + i // 3, f"post {i}") for i in range(250)]
    fake = FakeArchive(posts, inclusive=inclusive)
    client = archive_client(fake)
    got = [e.id for e in client.posts(["x"])]
    assert got == [f"t3_p{i:03d}" for i in range(250)] and client.boundary_overflows == 0
    windowed = [e.id for e in client.posts(["x"], after=T0 + 10, before=T0 + 20)]
    assert len(windowed) == len(set(windowed)) and all(T0 + 10 <= T0 + int(i[4:]) // 3 < T0 + 20 for i in windowed)


def test_more_than_a_page_in_one_second_terminates_and_is_counted():
    fake = FakeArchive([rs(f"p{i:03d}", T0, "same second") for i in range(230)] + [rs("later", T0 + 50, "later")])
    client = archive_client(fake)
    got = [e.id for e in client.posts(["x"])]
    assert "t3_later" in got and len(got) == len(set(got)) and client.boundary_overflows >= 1


def test_by_ids_chunks_and_thread_and_comments():
    posts = [rs(f"{i}", T0 + i, f"t{i}") for i in range(620)]
    comments = [rc(f"c{i}", T0 + 100 + i, "7", f"reply {i}", parent="t1_c0" if i else None) for i in range(130)]
    fake = FakeArchive(posts, comments)
    client = archive_client(fake)
    found = client.by_ids("posts", [f"t3_{i}" for i in range(620)] + ["t3_missing"])
    assert len(found) == 620 and sum(1 for u, _ in fake.calls if u.endswith("/posts/ids")) == 2
    post, thread = client.comments("https://www.reddit.com/r/x/comments/7/slug/")
    assert post.id == "t3_7" and len(thread) == 130 and thread[5].parent_id == "t1_c0" and thread[0].parent_id == "t3_7"


def test_search_sends_plain_words_not_reddit_syntax():
    fake = FakeArchive([rs("a", T0, "Things 3 review"), rs("b", T0 + 1, "other")])
    got = list(archive_client(fake).search("x", 'title:"things 3"', limit=5, t="all"))
    assert [e.id for e in got] == ["t3_a"] and fake.calls[0][1]["query"] == "things 3"


def test_parse_when_and_post_id_of():
    assert parse_when("2024-01-01") == 1704067200 and parse_when("2024-01-01T00:00:00Z") == 1704067200
    assert parse_when("1704067200") == 1704067200 and parse_when(1704067200000) == 1704067200 and parse_when(None) is None
    with pytest.raises(ValueError):
        parse_when("last tuesday")
    assert post_id_of("r/x/comments/AbC1/slug") == "abc1" and post_id_of("t3_zz9") == "zz9" and post_id_of("zz9") == "zz9"


def test_author_listing_across_reddit_and_the_guard_against_listing_everything():
    from reddit_rss_miner import ArchiveTransport, ArcticShiftClient
    fake = FakeArchive([rs("a", T0, "t", sub="x"), rs("b", T0 + 1, "t", sub="y", author="acme")])
    client = ArcticShiftClient(ArchiveTransport(session=fake, sleep=lambda s: None), author="acme")
    assert client.groups([]) == [[]] and client.groups(["x"]) == [["x"]]
    list(client.posts([]))
    assert fake.calls[-1][1]["author"] == "acme" and "subreddit" not in fake.calls[-1][1]
    with pytest.raises(ArchiveError):
        archive_client(fake).groups([])
