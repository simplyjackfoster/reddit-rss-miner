import json

import pytest

from reddit_rss_miner.cli import build_parser, main

EXPECTED_FLAGS = {"--limit", "--sort", "--time", "--post", "--delay", "--out", "--subs", "--terms", "--rows", "--scope",
                  "--thread-context", "--breaker", "--progress", "--per-sub", "-h", "--help",
                  "--full-subreddit", "--listing-sort", "--max-posts", "--resume", "--flag-authors",
                  "--parquet", "--convert", "--query", "--from",
                  "--source", "--import", "--after", "--before", "--enrich", "--author"}


def test_flag_set_unchanged():
    flags = {opt for a in build_parser()._actions for opt in a.option_strings}
    assert flags == EXPECTED_FLAGS


def test_defaults():
    a = build_parser().parse_args([])
    assert (a.limit, a.sort, a.time, a.delay, a.rows, a.scope, a.breaker, a.progress) == (10, "relevance", "all", 1.0, "rows.jsonl", "all", 12, 10)
    assert not a.thread_context and not a.per_sub
    assert a.source == "rss" and a.dumps is None and a.after is None and a.enrich is None, "RSS stays the default"


def test_missing_credentials_exit_code(monkeypatch):
    from reddit_rss_miner.config import MissingCredentials

    def boom():
        raise MissingCredentials("none")
    monkeypatch.setattr("reddit_rss_miner.cli.load_credentials", boom)
    assert main(["--post", "r/x/comments/1"]) == 2


def test_batch_command_writes_files(monkeypatch, tmp_path, terms):
    from conftest import FakeClient
    monkeypatch.setattr("reddit_rss_miner.cli.build_client", lambda delay=1.0: FakeClient())
    monkeypatch.setattr("reddit_rss_miner.cli.load_terms", lambda p: terms)
    monkeypatch.setattr("reddit_rss_miner.batch.time.sleep", lambda s: None)
    rows = tmp_path / "r.jsonl"
    assert main(["--subs", "x", "--terms", "ignored", "--rows", str(rows), "--breaker", "5", "--progress", "0", "--delay", "0"]) == 0
    stats = json.loads((tmp_path / "r.stats.json").read_text())
    assert stats["summary"]["verdicts"]["x :: Craft"] == "breaker_tripped"
    assert rows.read_text().count("\n") == stats["summary"]["rows_kept_strict"]


def test_crawl_command_writes_rows_and_summary(monkeypatch, tmp_path):
    from test_crawl import ListingFake
    monkeypatch.setattr("reddit_rss_miner.cli.build_client", lambda delay=1.0: ListingFake(7, page=5))
    rows = tmp_path / "c.jsonl"
    assert main(["--full-subreddit", "x", "--rows", str(rows), "--progress", "0", "--flag-authors", "official:b"]) == 0
    summary = json.loads((tmp_path / "c.crawl.json").read_text())
    assert summary["posts_fetched"] == 7 and summary["exhausted"] and not summary["ceiling_suspected"]
    lines = [json.loads(l) for l in rows.read_text().splitlines()]
    assert len(lines) == 21 and all(l["matched_in"] == "dedicated_subreddit" for l in lines)
    assert sum(1 for l in lines if l["author_flags"] == ["official"]) == 14


def test_convert_and_query_need_no_credentials(monkeypatch, tmp_path, capsys):
    pytest.importorskip("duckdb")
    from reddit_rss_miner.config import MissingCredentials
    monkeypatch.setattr("reddit_rss_miner.cli.load_credentials", lambda: (_ for _ in ()).throw(MissingCredentials("none")))
    src = tmp_path / "r.jsonl"
    src.write_text(json.dumps({"sub": "x", "post_id": "t3_a", "post_title": "T", "item_id": "t3_a", "item_type": "post", "author": "a",
                               "body": "b", "url": "u", "updated": "", "links": [], "images": [], "matched_terms": [],
                               "matched_in": "dedicated_subreddit", "snippet": None, "author_flags": []}) + "\n")
    pq = tmp_path / "r.parquet"
    assert main(["--convert", str(src), "--parquet", str(pq)]) == 0 and pq.exists()
    assert main(["--query", "SELECT count(*) AS n FROM rows", "--from", str(pq)]) == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == "1"
    assert main(["--convert", str(src)]) == 2
    assert main(["--query", "SELECT 1"]) == 2
    assert main(["--query", "SELECT nope FROM rows", "--from", str(pq)]) == 1
    assert "query failed" in capsys.readouterr().err


# --------------------------------------------------------------------------- archive modes

T0 = 1_700_000_000


def no_token(monkeypatch):
    """Archive modes must never ask for the Reddit feed token."""
    from reddit_rss_miner.config import MissingCredentials
    monkeypatch.setattr("reddit_rss_miner.cli.load_credentials", lambda: (_ for _ in ()).throw(MissingCredentials("none")))
    monkeypatch.setattr("reddit_rss_miner.cli.build_client", lambda delay=1.0: (_ for _ in ()).throw(AssertionError("RSS client built")))


def terms_file(tmp_path):
    p = tmp_path / "terms.json"
    p.write_text(json.dumps({"Obsidian": {"aliases": ["obsidian"]}}))
    return p


def test_import_dump_files_end_to_end_without_a_token(monkeypatch, tmp_path, capsys):
    from conftest import rc, rs
    no_token(monkeypatch)
    posts, comments = tmp_path / "x_submissions.jsonl", tmp_path / "x_comments.jsonl"
    posts.write_text("".join(json.dumps(r) + "\n" for r in [
        rs("p1", T0, "Obsidian vault", score=30), rs("p2", T0 + 5, "misc"), rs("p3", T0 + 9000, "Obsidian later"),
        rs("q1", T0, "Obsidian elsewhere", sub="other")]))
    comments.write_text("".join(json.dumps(r) + "\n" for r in [
        rc("c1", T0 + 6, "p2", "try obsidian", score=8), rc("c2", T0 + 7, "p2", "nah", parent="t1_c1")]) + '{"subreddit": "x", "id": "cut off\n')
    rows = tmp_path / "out.jsonl"
    code = main(["--import", str(posts), str(comments), "--subs", "r/x", "--terms", str(terms_file(tmp_path)), "--rows", str(rows),
                 "--after", str(T0), "--before", "2023-11-15", "--progress", "0"])
    assert code == 0
    got = [json.loads(l) for l in rows.read_text().splitlines()]
    assert [(r["item_id"], r["score"], r["origin"]) for r in got] == [("t3_p1", 30, "dump"), ("t1_c1", 8, "dump")]
    assert got[1]["post_title"] == "misc" and got[1]["matched_in"] == "comment"
    stats = json.loads((tmp_path / "out.scan.json").read_text())
    assert stats["complete"] and stats["posts_seen"] == 2 and stats["comments_seen"] == 2 and stats["lines_unreadable"] == 1
    assert stats["summary"]["verdicts"] == {"Obsidian": "ok"} and "dump lines were not readable" in capsys.readouterr().out
    assert main(["--import", str(tmp_path / "missing.zst"), "--rows", str(rows)]) == 2


def test_arctic_source_scans_resumes_after_an_outage_and_enriches(monkeypatch, tmp_path, capsys):
    from conftest import FakeArchive, archive_client, rc, rs
    no_token(monkeypatch)
    posts = [rs(f"p{i:03d}", T0 + i, "Obsidian tips" if i % 2 else "misc", score=i) for i in range(140)]
    comments = [rc(f"c{i:03d}", T0 + 900 + i, "p001", "obsidian yes") for i in range(120)]
    fakes = [FakeArchive(posts, comments, fail_after=2)] + [FakeArchive(posts, comments) for _ in range(3)]
    monkeypatch.setattr("reddit_rss_miner.cli.build_archive_client", lambda delay=1.0: archive_client(fakes.pop(0)))
    rows = tmp_path / "a.jsonl"
    args = ["--source", "arctic", "--subs", "x", "--terms", str(terms_file(tmp_path)), "--rows", str(rows), "--progress", "0"]
    assert main(args) == 3
    assert "Rerun the same command with --resume" in capsys.readouterr().err and rows.exists()
    assert main(args + ["--resume"]) == 0
    ids = [json.loads(l)["item_id"] for l in rows.read_text().splitlines()]
    assert len(ids) == 70 + 120 and len(set(ids)) == len(ids)
    assert main(args + ["--resume"]) == 0 and "nothing to resume" in capsys.readouterr().err

    live = tmp_path / "live.jsonl"            # rows as the RSS source writes them: no score
    live.write_text(json.dumps({"sub": "x", "post_id": "t3_p001", "post_title": "Obsidian tips", "item_id": "t3_p001", "item_type": "post",
                                "author": "a", "body": "b", "url": "u", "updated": "", "links": [], "images": [],
                                "matched_terms": ["Obsidian"], "matched_in": "post", "snippet": None, "author_flags": []}) + "\n")
    assert main(["--enrich", str(live)]) == 0
    assert json.loads(live.read_text())["score"] == 1 and "scores settled: 1" in capsys.readouterr().out


def test_enrich_from_dump_files_and_guard_rails(monkeypatch, tmp_path, capsys):
    from conftest import rs
    no_token(monkeypatch)
    dump = tmp_path / "x_submissions.jsonl"
    dump.write_text(json.dumps(rs("p1", T0, "T", score=55)) + "\n")
    live = tmp_path / "live.jsonl"
    live.write_text(json.dumps({"sub": "x", "post_id": "t3_p1", "item_id": "t3_p1", "item_type": "post"}) + "\n")
    out = tmp_path / "enriched.jsonl"
    assert main(["--enrich", str(live), "--import", str(dump), "--out", str(out)]) == 0
    assert json.loads(out.read_text())["score"] == 55 and "score" not in json.loads(live.read_text())
    assert main(["--enrich", str(tmp_path / "nope.jsonl")]) == 2
    assert main(["--subs", "x", "--terms", "t", "--after", "2024-01-01"]) == 2
    assert "--source arctic" in capsys.readouterr().err, "the RSS source cannot do date windows; say what can"
    assert main(["--source", "arctic", "--subs", "x", "--after", "someday"]) == 2


def test_archive_outage_in_simple_mode_is_a_clean_exit(monkeypatch, capsys):
    from conftest import FakeArchive, archive_client
    no_token(monkeypatch)
    monkeypatch.setattr("reddit_rss_miner.cli.build_archive_client", lambda delay=1.0: archive_client(FakeArchive(fail_after=0)))
    assert main(["--source", "arctic", "--post", "r/x/comments/abc"]) == 3
    assert "archive error" in capsys.readouterr().err


def test_resume_never_erases_a_rows_file_it_did_not_write(monkeypatch, tmp_path, capsys):
    """An RSS crawl leaves no scan state; pointing an archive --resume at its file must not truncate it."""
    from conftest import FakeArchive, archive_client, rs
    no_token(monkeypatch)
    monkeypatch.setattr("reddit_rss_miner.cli.build_archive_client", lambda delay=1.0: archive_client(FakeArchive([rs("p", T0, "t")])))
    crawl = tmp_path / "crawl.jsonl"
    crawl.write_text('{"post_id": "t3_old", "item_id": "t3_old"}\n')
    assert main(["--source", "arctic", "--full-subreddit", "x", "--rows", str(crawl), "--resume"]) == 2
    assert crawl.read_text() == '{"post_id": "t3_old", "item_id": "t3_old"}\n' and "refusing to --resume" in capsys.readouterr().err
    fresh = tmp_path / "fresh.jsonl"
    assert main(["--source", "arctic", "--full-subreddit", "x", "--rows", str(fresh), "--resume"]) == 0
    assert "walks the whole history" in capsys.readouterr().err and len(fresh.read_text().splitlines()) == 1
