import json

import pytest

duckdb = pytest.importorskip("duckdb")

from reddit_rss_miner.export import EXPORTED_COLUMNS, ROW_SCHEMA, connect, query, rows_query, write_parquet


def row(**over):
    base = {"sub": "x", "post_id": "t3_a", "post_title": "T", "item_id": "t1_1", "item_type": "comment", "author": "bob",
            "body": "hello", "url": "https://www.reddit.com/r/x/comments/a/", "updated": "2026-01-02T03:04:05+00:00",
            "links": [], "images": [], "matched_terms": [], "matched_in": "dedicated_subreddit", "snippet": None, "author_flags": []}
    base.update(over)
    return base


def write(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def test_parquet_schema_is_declared_not_inferred(tmp_path):
    """A crawl file (all lists empty, snippet null) and a batch file must produce identical column types."""
    crawl = write(tmp_path / "crawl.jsonl", [row(), row(item_id="t1_2", updated="")])
    batch = write(tmp_path / "batch.jsonl", [row(matched_terms=["Things"], matched_in="comment", snippet="s",
                                                 links=["https://e.org"], author_flags=["official"])])
    n1 = write_parquet([crawl], tmp_path / "c.parquet")
    n2 = write_parquet([batch], tmp_path / "b.parquet")
    assert (n1, n2) == (2, 1)
    con = duckdb.connect()
    types_c = con.execute(f"DESCRIBE SELECT * FROM read_parquet('{tmp_path}/c.parquet')").fetchall()
    types_b = con.execute(f"DESCRIBE SELECT * FROM read_parquet('{tmp_path}/b.parquet')").fetchall()
    assert [(n, t) for n, t, *_ in types_c] == [(n, t) for n, t, *_ in types_b]
    got = {n: t for n, t, *_ in types_c}
    assert got["links"] == "VARCHAR[]" and got["author_flags"] == "VARCHAR[]" and got["snippet"] == "VARCHAR"
    assert got["updated_at"] == "TIMESTAMP WITH TIME ZONE" and got["source"] == "VARCHAR"
    assert list(got) == list(EXPORTED_COLUMNS) and set(ROW_SCHEMA) < set(EXPORTED_COLUMNS)


def test_merge_adds_source_and_casts_updated(tmp_path):
    a = write(tmp_path / "a.jsonl", [row()])
    b = write(tmp_path / "b.jsonl", [row(item_id="t1_9", updated="")])
    write_parquet([a, b], tmp_path / "m.parquet")
    cols, rows = query([tmp_path / "m.parquet"], "SELECT source, item_id, updated_at IS NULL AS no_ts FROM rows ORDER BY source")
    assert cols == ["source", "item_id", "no_ts"] and rows == [("a.jsonl", "t1_1", False), ("b.jsonl", "t1_9", True)]


def test_connect_unions_parquet_and_jsonl(tmp_path):
    a = write(tmp_path / "a.jsonl", [row()])
    write_parquet([a], tmp_path / "a.parquet")
    b = write(tmp_path / "b.jsonl", [row(item_id="t1_2", author="Alice", author_flags=["official"])])
    con = connect([tmp_path / "a.parquet", b])
    assert con.execute("SELECT count(*) FROM rows").fetchone()[0] == 2
    assert con.execute("SELECT author FROM rows WHERE list_contains(author_flags, 'official')").fetchall() == [("Alice",)]


def test_rows_query_escapes_paths():
    assert "it''s.jsonl" in rows_query(["it's.jsonl"])


OLD_KEYS = ["sub", "post_id", "post_title", "item_id", "item_type", "author", "body", "url", "updated", "links", "images",
            "matched_terms", "matched_in", "snippet", "author_flags"]


def test_files_written_before_the_new_columns_still_convert_and_query(tmp_path):
    """A 0.4 JSONL file and a 0.4 Parquet file (15 columns) beside a 0.5 file: one table, unknowns as NULL."""
    old = write(tmp_path / "old.jsonl", [row()])
    assert list(json.loads(old.read_text())) == OLD_KEYS
    con = duckdb.connect()
    con.execute(f"COPY (SELECT {', '.join(OLD_KEYS)}, try_cast(updated AS TIMESTAMPTZ) AS updated_at, 'old.jsonl' AS source "
                f"FROM read_json('{old}', format='newline_delimited')) TO '{tmp_path}/old.parquet' (FORMAT PARQUET)")
    new = write(tmp_path / "new.jsonl", [row(item_id="t1_2", score=14, num_comments=None, parent_id="t3_a", author_flair="5/24",
                                             post_flair=None, origin="arctic_api", score_final=True, removal=None)])
    assert write_parquet([old, new], tmp_path / "m.parquet") == 2
    for sources in ([tmp_path / "m.parquet"], [tmp_path / "old.parquet", new], [old, new]):
        cols, rows = query(sources, "SELECT item_id, score, origin, score_final, parent_id FROM rows ORDER BY item_id")
        assert rows == [("t1_1", None, "rss", None, None), ("t1_2", 14, "arctic_api", True, "t3_a")], sources
    got = {n: t for n, t, *_ in duckdb.connect().execute(f"DESCRIBE SELECT * FROM read_parquet('{tmp_path}/m.parquet')").fetchall()}
    assert got["score"] == "BIGINT" and got["score_final"] == "BOOLEAN" and list(got) == list(EXPORTED_COLUMNS)


def test_items_view_folds_copies_of_one_item_from_several_sources(tmp_path):
    """The same comment mined live (text, product match, no score) and read from the archive (score, parent)."""
    rss = write(tmp_path / "a_rss.jsonl", [row(body="live text", matched_terms=["Things"], matched_in="comment", snippet="s"),
                                           row(item_id="t1_only_rss")])
    arc = write(tmp_path / "b_arctic.jsonl", [
        row(body="archived text", score=1, score_final=False, parent_id="t1_up", origin="arctic_api"),
        row(body="archived text", score=37, score_final=True, parent_id="t1_up", origin="dump", matched_terms=["Obsidian"],
            matched_in="thread_context"),
        row(item_id="t1_only_archive", score=5, score_final=True, origin="dump")])
    con = connect([rss, arc])
    assert con.execute("SELECT count(*) FROM rows").fetchone()[0] == 5 and con.execute("SELECT count(*) FROM items").fetchone()[0] == 3
    got = con.execute("SELECT body, score, score_final, parent_id, matched_terms, matched_in, origins, copies "
                      "FROM items WHERE item_id = 't1_1'").fetchone()
    assert got == ("live text", 37, True, "t1_up", ["Obsidian", "Things"], "comment", ["arctic_api", "dump", "rss"], 3)
    assert con.execute("SELECT score, copies FROM items WHERE item_id = 't1_only_rss'").fetchone() == (None, 1)


def test_times_are_read_in_utc_whatever_the_machine_zone(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    a = write(tmp_path / "a.jsonl", [row(updated="2024-06-01T00:30:00+00:00")])
    _, rows = query([a], "SELECT strftime(date_trunc('month', updated_at), '%Y-%m-%d %H') FROM rows")
    assert rows == [("2024-06-01 00",)]
