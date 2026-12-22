# Query guide

Every row file the miner writes (batch `--rows`, crawl `--full-subreddit`, archive scans, `--enrich`) is newline-delimited
JSON with one schema. Convert to typed Parquet once, then query with SQL through DuckDB. No server,
no import step. Any shell with Python can do this, which makes the dataset usable by a person or an
agent without re-deriving the schema.

```bash
pip install duckdb                                     # or: pip install 'reddit-rss-miner[query]'
reddit-rss-miner --convert batch.jsonl crawl.jsonl --parquet rows.parquet     # merge N files into one
reddit-rss-miner --query "SELECT count(*) FROM rows" --from rows.parquet       # ad hoc SQL
```

`--from` accepts `.parquet` and `.jsonl` files together; they are unioned into one `rows` view.
Or from Python:

```python
from reddit_rss_miner import connect
con = connect(["rows.parquet"])
con.sql("SELECT matched_in, count(*) FROM rows GROUP BY 1").show()
```

## Schema

Types are declared, not inferred, so every file has exactly these columns and types even when a
column is empty in that file.

| column | type | meaning |
|---|---|---|
| `sub` | VARCHAR | subreddit the post lives in |
| `post_id` | VARCHAR | `t3_...` id of the thread |
| `post_title` | VARCHAR | thread title |
| `item_id` | VARCHAR | `t3_...` for the post row, `t1_...` for a comment |
| `item_type` | VARCHAR | `post` or `comment` |
| `author` | VARCHAR | username, NULL if deleted |
| `body` | VARCHAR | text with HTML stripped |
| `url` | VARCHAR | permalink |
| `updated` | VARCHAR | raw ISO-8601 string from the feed |
| `updated_at` | TIMESTAMPTZ | `updated` parsed; NULL when the feed had none. `--query` and `connect()` work in UTC |
| `links` | VARCHAR[] | outbound URLs the author wrote, or a link post's target |
| `images` | VARCHAR[] | image sources |
| `matched_terms` | VARCHAR[] | products this row mentions (batch mode); empty in crawl mode |
| `matched_in` | VARCHAR | `post`, `comment`, `thread_context`, or `dedicated_subreddit` |
| `snippet` | VARCHAR | text around the first mention (batch mode) |
| `author_flags` | VARCHAR[] | labels from `--flag-authors`, e.g. `official` |
| `score` | BIGINT | votes; NULL when unknown (every RSS row until `--enrich`) |
| `num_comments` | BIGINT | comment count, on post rows from an archive |
| `parent_id` | VARCHAR | what a comment replies to: `t1_...` comment or `t3_...` post |
| `author_flair` | VARCHAR | the author's flair in that subreddit |
| `post_flair` | VARCHAR | the thread's flair |
| `origin` | VARCHAR | `rss`, `arctic_api` or `dump`; files from before 0.5 read as `rss` |
| `score_final` | BOOLEAN | false while the archive still held its placeholder score |
| `removal` | VARCHAR | why the archive saw the item removed, when it knows |
| `source` | VARCHAR | file name the row came from |

### One row per item: the `items` view

`rows` has one row per line of every file, so a comment mined live and later read from the archive
is there twice. `items` folds the copies into one row per `item_id`: text and match from the best
copy (a strict match before a context row, the live copy before an archived one), `score`,
`parent_id` and flair from whichever copy has them, a settled score before a placeholder, and
`matched_terms` from all copies together. It adds `origins` (where the copies came from) and
`copies`. Count mentions from `items`, not `rows`, whenever more than one file is loaded.

Read `matched_in` before counting anything. `post` and `comment` rows passed the literal-mention
filter. `thread_context` rows did not mention the product themselves and exist only if the run used
`--thread-context`. `dedicated_subreddit` rows are unfiltered by design.

## Example queries

Rows per product, split by where the mention was found:

```sql
SELECT product, matched_in, count(*) AS n
FROM (SELECT unnest(matched_terms) AS product, matched_in FROM rows)
GROUP BY 1, 2 ORDER BY 1, 2;
```

Everything a company's own accounts said (after `--flag-authors official:acct1,acct2`):

```sql
SELECT updated_at, sub, author, left(body, 200) AS said, url
FROM rows WHERE list_contains(author_flags, 'official') ORDER BY updated_at DESC;
```

Threads where an official account replied, with the size of the thread:

```sql
SELECT post_id, any_value(post_title) AS title, count(*) AS rows_in_thread,
       sum(list_contains(author_flags, 'official')::int) AS official_replies
FROM rows GROUP BY post_id HAVING official_replies > 0 ORDER BY rows_in_thread DESC;
```

Mentions per month for one product:

```sql
SELECT date_trunc('month', updated_at) AS month, count(*) AS mentions
FROM rows WHERE list_contains(matched_terms, 'Things') AND matched_in IN ('post', 'comment')
GROUP BY 1 ORDER BY 1;
```

Rows mentioning two products in the same item (direct comparisons):

```sql
SELECT sub, left(body, 240) AS text, url
FROM rows WHERE list_contains(matched_terms, 'Things') AND list_contains(matched_terms, 'Obsidian');
```

Outbound links people share, by domain:

```sql
SELECT regexp_extract(link, '^https?://([^/]+)', 1) AS domain, count(*) AS n
FROM (SELECT unnest(links) AS link FROM rows)
GROUP BY 1 ORDER BY n DESC LIMIT 20;
```

Most active commenters in a dedicated subreddit crawl:

```sql
SELECT author, count(*) AS comments
FROM rows WHERE matched_in = 'dedicated_subreddit' AND item_type = 'comment' AND author IS NOT NULL
GROUP BY 1 ORDER BY 2 DESC LIMIT 15;
```

Keyword search inside bodies (case-insensitive):

```sql
SELECT sub, author, left(body, 200) AS text, url
FROM rows WHERE body ILIKE '%refund%' OR body ILIKE '%cancel%' ORDER BY updated_at DESC;
```

Full-text search with ranking, when `ILIKE` is not enough:

```sql
INSTALL fts; LOAD fts;
CREATE TABLE r AS SELECT * FROM rows;
PRAGMA create_fts_index('r', 'item_id', 'body', 'post_title');
SELECT item_id, fts_main_r.match_bm25(item_id, 'sync conflict lost notes') AS score, left(body, 160) AS text
FROM r WHERE score IS NOT NULL ORDER BY score DESC LIMIT 20;
```

The best-received mentions of a product (needs scores: an archive source, or `--enrich`):

```sql
SELECT score, sub, left(body, 200) AS text, url
FROM items WHERE list_contains(matched_terms, 'Things') AND score_final ORDER BY score DESC LIMIT 20;
```

Mentions and their votes per month:

```sql
SELECT date_trunc('month', updated_at) AS month, count(*) AS mentions, sum(score) AS votes, round(avg(score), 1) AS avg_score
FROM items WHERE list_contains(matched_terms, 'Things') GROUP BY 1 ORDER BY 1;
```

A thread as a tree, with depth (needs `parent_id`):

```sql
WITH RECURSIVE tree AS (
    SELECT item_id, parent_id, author, score, body, 0 AS depth, item_id AS path
    FROM items WHERE post_id = 't3_abc123' AND parent_id = 't3_abc123'
    UNION ALL
    SELECT c.item_id, c.parent_id, c.author, c.score, c.body, t.depth + 1, t.path || '/' || c.item_id
    FROM items c JOIN tree t ON c.parent_id = t.item_id
)
SELECT repeat('  ', depth) || coalesce(author, '[deleted]') AS who, score, left(body, 100) AS text FROM tree ORDER BY path;
```

Who replies to whom:

```sql
SELECT c.author AS replier, p.author AS replied_to, count(*) AS n
FROM items c JOIN items p ON c.parent_id = p.item_id
WHERE c.author IS NOT NULL AND p.author IS NOT NULL GROUP BY 1, 2 ORDER BY n DESC LIMIT 20;
```

Where an author is active, and what flair they carry:

```sql
SELECT sub, any_value(author_flair) AS flair, count(*) AS n FROM items WHERE author = 'someone' GROUP BY 1 ORDER BY n DESC;
```

Rows whose score is still a placeholder (run `--enrich` on the file again later):

```sql
SELECT source, count(*) FROM rows WHERE score_final = false GROUP BY 1;
```

## Caveats that travel with the data

- RSS carries no scores. A row with `score` NULL has an unknown score, not zero: `sum(score)` skips it, so
  check `count(score)` against `count(*)` before reading a total. `--enrich` fills them.
- A score with `score_final = false` is the archive's placeholder (1 or 0), not the real number.
- An RSS crawl is the newest ~1,000 posts. Check `ceiling_suspected` in the crawl summary. An archive
  scan (`--source arctic`, `--import`) has no ceiling; its window is in `<rows>.scan.json`.
- An archive copy shows an item as the archive saw it, which can predate an edit or include text later
  deleted. `removal` says when the archive knows an item was removed.
- Which posts Reddit's search surfaced is not controllable and varies between runs. The per-term
  `verdict`, `post_level_precision`, and discard counts in the batch `stats.json` are the disclosure.
- RSS comments are flat: `parent_id` is NULL until the row is enriched or read from an archive.
