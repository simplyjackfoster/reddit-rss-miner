import json

from reddit_rss_miner import entry_from_record
from reddit_rss_miner.batch import ROW_KEYS
from reddit_rss_miner.enrich import enrich_file, normalise_row, subs_in

from conftest import rc, rs

T0 = 1_700_000_000
OLD_ROW = {"sub": "x", "post_id": "t3_p", "post_title": "T", "item_id": "t1_c", "item_type": "comment", "author": "bob",
           "body": "live text", "url": "u", "updated": "", "links": [], "images": [], "matched_terms": ["Things"],
           "matched_in": "comment", "snippet": "s", "author_flags": []}


def lookup_from(records):
    entries = {e.id: e for e in map(entry_from_record, records)}
    calls = []

    def lookup(kind, ids):
        calls.append((kind, list(ids)))
        return {i: entries[i] for i in ids if i in entries}
    return lookup, calls


def write(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_rows_from_before_the_new_columns_gain_them_as_unknown():
    row = normalise_row({**OLD_ROW, "extra": 1})
    assert list(row)[:len(ROW_KEYS)] == list(ROW_KEYS) and row["score"] is None and row["origin"] == "rss" and row["extra"] == 1


def test_enrich_fills_gaps_keeps_the_live_text_and_never_drops_a_row(tmp_path):
    path = tmp_path / "rows.jsonl"
    write(path, [OLD_ROW, {**OLD_ROW, "item_id": "t3_p", "item_type": "post"}, {**OLD_ROW, "item_id": "t1_gone"}])
    path.write_text(path.read_text() + "not json\n")
    lookup, calls = lookup_from([rc("c", T0, "p", "archived text", parent="t1_up", score=14, author_flair_text="5/24"),
                                 rs("p", T0, "T", score=90, link_flair_text="Question")])
    stats = enrich_file(path, path, lookup)
    rows = [json.loads(l) for l in path.read_text().splitlines()]
    assert [r["item_id"] for r in rows] == ["t1_c", "t3_p", "t1_gone"], "in place, same order, the unknown row kept"
    c, p, gone = rows
    assert (c["score"], c["parent_id"], c["author_flair"], c["score_final"], c["body"]) == (14, "t1_up", "5/24", True, "live text")
    assert (p["score"], p["num_comments"], p["post_flair"]) == (90, 3, "Question") and gone["score"] is None
    assert calls == [("posts", ["t3_p"]), ("comments", ["t1_c", "t1_gone"])]
    assert (stats.rows, stats.found, stats.not_in_archive, stats.scores_final, stats.unreadable_lines) == (3, 2, 1, 2, 1)
    assert not (tmp_path / "rows.jsonl.enriching").exists() and subs_in(path) == ["x"]


def test_a_placeholder_score_is_marked_and_later_replaced_by_the_settled_one(tmp_path):
    path, out = tmp_path / "rows.jsonl", tmp_path / "out.jsonl"
    write(path, [OLD_ROW])
    first, _ = lookup_from([rc("c", T0, "p", "x", score=1, retrieved_on=T0 + 3)])
    s1 = enrich_file(path, out, first)
    row = json.loads(out.read_text())
    assert (row["score"], row["score_final"]) == (1, False) and s1.scores_provisional == 1 and json.loads(path.read_text()) == OLD_ROW
    later, _ = lookup_from([rc("c", T0, "p", "x", score=37, _meta={"retrieved_2nd_on": T0 + 140_000})])
    s2 = enrich_file(out, out, later)
    row = json.loads(out.read_text())
    assert (row["score"], row["score_final"]) == (37, True) and s2.scores_final == 1
    again, _ = lookup_from([rc("c", T0, "p", "x", score=1, retrieved_on=T0 + 3)])
    enrich_file(out, out, again)
    assert json.loads(out.read_text())["score"] == 37, "a placeholder never overwrites a settled score"
