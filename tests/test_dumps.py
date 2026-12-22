import gzip
import json

import pytest

from reddit_rss_miner.dumps import DumpSource, ReadCounts, UnsupportedDump, file_kind, iter_records, subreddit_filter

from conftest import rc, rs

T0 = 1_700_000_000


def lines(records):
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def test_zst_dump_reads_whole_with_multibyte_text(tmp_path):
    """Multi-megabyte stream of 4-byte characters: a character split across decompressed chunks must survive."""
    zstandard = pytest.importorskip("zstandard")
    records = [rs(f"p{i}", T0 + i, f"post {i} " + "\U0001F4B3\u00e9\u6f22" * 40) for i in range(20_000)]
    path = tmp_path / "RS_2024-01.zst"
    path.write_bytes(zstandard.ZstdCompressor(level=3).compress(lines(records).encode("utf-8")))
    got = list(iter_records(path))
    assert len(got) == 20_000 and got == records and not any("\ufffd" in r["title"] for r in got)


def test_other_subreddits_are_skipped_before_parsing_and_bad_lines_are_counted(tmp_path):
    path = tmp_path / "all.jsonl"
    path.write_text(lines([rs("a", T0, "mine", sub="CreditCards"), rs("b", T0, "theirs", sub="aww")])
                    + '{"subreddit": "creditcards", "id": "trunc\n' + "\n")
    counts = ReadCounts()
    got = list(iter_records(path, subreddit_filter(["r/creditcards"]), counts))
    assert [r["id"] for r in got] == ["a"] and counts.lines == 3 and counts.bad_lines == 1
    assert subreddit_filter([]) is None


def test_plain_gzip_and_json_array_and_data_envelope(tmp_path):
    recs = [rs("a", T0, "one"), rc("c", T0 + 1, "a", "two")]
    (tmp_path / "d.ndjson").write_text(lines(recs))
    (tmp_path / "d.jsonl.gz").write_bytes(gzip.compress(lines(recs).encode()))
    (tmp_path / "arr.json").write_text(json.dumps(recs))
    (tmp_path / "env.json").write_text(json.dumps({"data": recs}))
    for name in ("d.ndjson", "d.jsonl.gz", "arr.json", "env.json"):
        assert list(iter_records(tmp_path / name)) == recs, name
    (tmp_path / "old.zst_blocks").write_bytes(b"x")
    with pytest.raises(UnsupportedDump):
        list(iter_records(tmp_path / "old.zst_blocks"))


def test_file_kind_from_name():
    assert [file_kind(n) for n in ("RS_2024-01.zst", "RC_2024-01.zst", "CreditCards_submissions.zst",
                                    "CreditCards_comments.zst", "r_x_posts.jsonl", "export.jsonl")] == \
        ["posts", "comments", "posts", "comments", "posts", "mixed"]


def test_dump_source_window_kinds_and_ids(tmp_path):
    posts = tmp_path / "x_submissions.jsonl"
    comments = tmp_path / "x_comments.jsonl"
    posts.write_text(lines([rs("p1", T0, "early"), rs("p2", T0 + 100, "in"), rs("p3", T0 + 200, "late"), rs("q", T0 + 100, "other", sub="y")]))
    comments.write_text(lines([rc("c1", T0 + 110, "p2", "hello"), rc("c1", T0 + 110, "p2", "hello", score=9, retrieved_on=T0 + 115)]))
    src = DumpSource([posts, comments])
    assert [e.id for e in src.posts(["x"], after=T0 + 100, before=T0 + 200)] == ["t3_p2"], "after inclusive, before exclusive"
    assert src.counts.lines == 4, "the comments file is not read for posts"
    assert [e.id for e in src.comments_in(["X"])] == ["t1_c1", "t1_c1"] and src.origin == "dump"
    found = src.by_ids({"t1_c1", "t3_p3", "t3_nope"}, ["x"])
    assert set(found) == {"t1_c1", "t3_p3"} and found["t1_c1"].score == 2, "the settled copy wins over the placeholder"
    assert src.groups(["a", "b"]) == [["a", "b"]]


def test_every_frame_of_a_multi_frame_zst_is_read(tmp_path):
    """Dumps compressed in parallel are many frames end to end; stopping after the first would be silent."""
    zstandard = pytest.importorskip("zstandard")
    c = zstandard.ZstdCompressor()
    parts = [[rs(f"a{i}", T0 + i, "one") for i in range(50)], [rs(f"b{i}", T0 + 99 + i, "two") for i in range(70)]]
    path = tmp_path / "x_submissions.zst"
    path.write_bytes(b"".join(c.compress(lines(p).encode()) for p in parts))
    assert len(list(iter_records(path))) == 120


def test_author_filter(tmp_path):
    f = tmp_path / "mixed.jsonl"
    f.write_text(lines([rs("p1", T0, "t", author="Acme_Support"), rs("p2", T0, "t"), rc("c1", T0, "p2", "hi", author="acme_support", sub="other")]))
    src = DumpSource([f], author="acme_support")
    assert [e.id for e in src.posts([])] == ["t3_p1"] and [e.id for e in src.comments_in([])] == ["t1_c1"]
