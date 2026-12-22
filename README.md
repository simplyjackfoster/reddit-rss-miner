# reddit-rss-miner

Search subreddits for product mentions and pull the matching posts and comments into a clean
JSONL file, with the filtering stats disclosed alongside. No OAuth app, no browser automation.

It reads from three sources and writes one row format, so their output merges:

| source | flag | what it is for | needs |
|---|---|---|---|
| Live Reddit RSS | default | what people are saying now, found through Reddit's own search | your feed token |
| Arctic Shift API | `--source arctic` | full history of a subreddit, with scores and reply structure | nothing |
| Dump files | `--import FILES` | the same history from files on your disk: offline, no rate limit | the files |

The archive sources come from [Arctic Shift](https://github.com/ArthurHeitmann/arctic_shift), a
public archive of Reddit. See [Archive sources](#archive-sources) and
[How this compares with using Arctic Shift directly](#how-this-compares-with-using-arctic-shift-directly).

## Why RSS

- Reddit's anonymous `.json` endpoints return a "blocked by network security" 403 from
  residential IPs, and anonymous `.rss` gets one request and then rolling 429s.
- New script-type OAuth apps are not being approved.
- The classic RSS feeds (`search.rss`, thread `.rss`) work when authenticated with the account's
  private feed token from <https://www.reddit.com/prefs/feeds>. That is Reddit's sanctioned auth
  path for RSS readers: append `?feed=TOKEN&user=USERNAME` to any `.rss` URL.
- Measured: 14 consecutive authenticated requests at one per second with zero 429s. A
  352-comment thread returned 347 comments (the gap is deleted comments).

## Setup

```bash
pip install -e .          # installs the `reddit-rss-miner` command; or: pip install -r requirements.txt
cp .env.example .env      # fill REDDIT_FEED_TOKEN and REDDIT_FEED_USER
cp terms.example.json terms.json
reddit-rss-miner --post r/productivity/comments/qpfrdk   # smoke test: one post, 14 comments
```

Without installing, every command below also works as `python3 -m reddit_rss_miner ...`.

Get the token from <https://www.reddit.com/prefs/feeds>: open any RSS link on that page and copy
the `feed=` and `user=` query parameters. Credentials resolve from environment variables, then
`./.env`, then `~/.reddit_feed.env`. They are never stored in the script.

**The token grants read access to that account's private feeds, including inbox and saved posts.**
Never commit `.env`. Changing the account password invalidates the token immediately.

## Usage

Simple mode: one subreddit, one query, every comment dumped.

```bash
reddit-rss-miner productivity '"things 3"' --limit 5 --out out.json
```

**Running two instances at once is safe.** Reddit's rate limit is per account, so every process
using the same token shares one request stream through a small lock file in
`~/.cache/reddit-rss-miner/` (named by a hash of the token, never the token). `--delay` is the shared
minimum interval. A 429 seen by one process makes the others back off too. POSIX only (`fcntl`).

Batch mode: subreddits × products, filtered for relevance, with stats.

```bash
reddit-rss-miner --subs productivity,macapps --terms terms.json --limit 100 --rows rows.jsonl
```

Writes `rows.jsonl` (one line per matched post or comment) and `rows.stats.json`.

Crawl mode: one dedicated subreddit, every post and comment thread, no filtering.

```bash
reddit-rss-miner --full-subreddit productivity --rows productivity.jsonl
reddit-rss-miner --full-subreddit productivity --rows productivity.jsonl --resume   # after an interruption
```

A product's own subreddit is on-topic by construction, so rows are written unfiltered with
`matched_in: "dedicated_subreddit"` in the same schema as batch mode, which keeps both outputs
mergeable. Rows for each post are appended in one write, so a kill loses at most the post in flight,
and the output file is its own checkpoint: `--resume` skips posts already present and continues the
listing after the last one. `--max-posts N` caps the total posts in the file, `--listing-sort` picks
the listing (`new` by default). A `<rows>.crawl.json` summary is written at the end.

**The 1,000-item ceiling.** Reddit listings end after about 1,000 items (fewer once removed posts
drop out; measured 988 on a large subreddit) no matter how old the subreddit is. When the listing
exhausts at or above 900 posts the crawl prints a distinct `[ceiling]` line and sets
`ceiling_suspected: true` in the summary. That is a platform limit, not confirmation that no older
history exists. Search mode with `--time year` or `--time month` reaches further back.

### Archive sources

History, scores and reply structure, without the feed token. Every post and comment in the date
window is read and tested here with the same `terms.json` filter batch mode uses, so coverage
depends on the window and not on what a search engine chose to return.

```bash
# every mention of your products in two subreddits during 2024, from the archive API
reddit-rss-miner --source arctic --subs CreditCards,churning --terms terms.json \
                 --after 2024-01-01 --before 2025-01-01 --rows 2024.jsonl

# a whole subreddit, unfiltered, past the 1,000-item ceiling
reddit-rss-miner --source arctic --full-subreddit productivity --rows productivity.jsonl

# the same from dump files on disk (monthly RS_/RC_ dumps, per-subreddit dumps, JSONL exports)
pip install zstandard        # only for .zst files; or: pip install 'reddit-rss-miner[dumps]'
reddit-rss-miner --import RS_2024-06.zst RC_2024-06.zst --subs CreditCards --terms terms.json --rows june.jsonl

# one thread with scores and parent ids
reddit-rss-miner --source arctic --post r/productivity/comments/qpfrdk --out thread.json

# everything one account posted, anywhere on Reddit (a company's support account, say)
reddit-rss-miner --source arctic --author AcmeSupport --after 2024-01-01 --rows acme.jsonl
```

Each scan writes `<rows>.scan.json` beside the rows: items evaluated, rows kept, discards by reason,
a verdict per term, and the notes below. Leave out `--terms` and every item is a row, tagged
`dedicated_subreddit` like a crawl. `--thread-context` and `--flag-authors` work as in batch mode.

**If the archive goes down mid-run, nothing is lost.** The API is a free service run by one person
and has outages. Requests are retried briefly, then the scan stops with exit code 3 after saving
its place. Run the same command again with `--resume` and it continues from the last item handled,
with no row missed or written twice. `--resume` refuses to touch a rows file that an archive scan
did not write, so it cannot erase an RSS crawl. Dump files have no such risk: once downloaded they keep
working whatever happens to the server. Get them from Arctic Shift's
[download links](https://github.com/ArthurHeitmann/arctic_shift/blob/master/download_links.md).

**Use dump files for large windows.** Always give the API an `--after` date: without one it walks
the whole history, and says so. The API returns 100 items per request, so a busy subreddit
over several years is tens of thousands of requests against a volunteer's server. A monthly dump
holds all of Reddit; naming `--subs` makes the reader skip other subreddits before parsing them.
Give the posts file and the comments file together so comment rows can carry their thread's title.

#### Add scores to rows you already mined

RSS carries no score, comment count, parent comment or flair. `--enrich` looks each row's id up in
the archive and fills those in. The row's own text is kept, since the live copy is the current one.

```bash
reddit-rss-miner --enrich rows.jsonl                               # from the archive API, in place
reddit-rss-miner --enrich rows.jsonl --import RC_2024-06.zst --out rows.scored.jsonl   # from dump files
```

Rows the archive does not have are kept as they are and counted. The archive holds a placeholder
score (1 or 0) for about 36 hours after something is posted. Those rows come back with
`score_final: false`; run `--enrich` again later and the settled score replaces the placeholder.

### Query the output with SQL

```bash
pip install duckdb
reddit-rss-miner --convert batch.jsonl crawl.jsonl --parquet rows.parquet   # typed, merged, with a source column
reddit-rss-miner --query "SELECT matched_in, count(*) FROM rows GROUP BY 1" --from rows.parquet
```

Add `--parquet FILE` to any batch or crawl run to write Parquet alongside the JSONL. Column types
are declared rather than inferred, so every file has the same schema even when a column is empty in
it. See [QUERY_GUIDE.md](QUERY_GUIDE.md) for the schema and example queries. DuckDB is optional; the
miner itself needs only `requests`.

### Row schema

`sub, post_id, post_title, item_id, item_type (post|comment), author, body, url, updated,
links, images, matched_terms, matched_in (post|comment|thread_context|dedicated_subreddit), snippet,
author_flags, score, num_comments, parent_id, author_flair, post_flair, origin (rss|arctic_api|dump),
score_final, removal`

The last eight were added in 0.5, after `author_flags`, so the first fifteen keep their order. They
are `null` when unknown: a row from RSS has `score: null`, never `0`, until `--enrich` fills it.
`parent_id` is the comment or post a comment replies to. `removal` says why the archive saw an item
removed (`deleted`, `moderator`, ...). Files written before 0.5 still convert and query; their
missing columns read as NULL and their `origin` as `rss`.

The same post or comment can appear in several files (mined live, then read from the archive).
`--query` exposes an `items` view with one row per item, taking the text from the live copy and the
score from whichever copy has a settled one. See [QUERY_GUIDE.md](QUERY_GUIDE.md).

`author_flags` is filled from `--flag-authors` (repeatable, `name1,name2` or `label:name1,name2`,
case-insensitive). RSS exposes no flair or moderator status, so nothing is inferred: a company's
account is flagged only if you list it. Works in batch and crawl mode.

`links` holds outbound URLs the author wrote, or the target of a link post. `images` holds `<img>`
sources. Reddit-internal anchors (user pages, the thread itself, relative paths) are stripped.
Simple-mode posts and comments also carry `videos` (YouTube, v.redd.it, Vimeo, Streamable).

### Why the filter exists

Reddit search matches comment text, so a 500-comment "Daily Question Thread" becomes a hit when
one comment names your product, and every comment in it looks like data. Product names also
collide with ordinary English ("Things" is a task manager and a word people say). A naive pass
without this filter produced 6,800 rows that were 98% noise.

Rule: a post is a row only if its own title or body names the product. A comment is a row only if
the comment itself does. Every discard is counted in the stats file by reason
(`no_mention`, `excluded_pattern`, `missing_required_context`). Report the discard rate from the
stats file; do not hand-clean rows.

### terms.json

One entry per product. See `terms.example.json`.

| key | meaning |
|---|---|
| `search` | query sent to Reddit. Quote multi-word names. `title:`, `selftext:`, OR, and phrases are honored. Defaults to `"<Name>"`. |
| `aliases` | how the product appears in text, matched on word boundaries |
| `strong_aliases` | unambiguous forms (domain, "things app") that count without context words |
| `require` | context words, one of which must co-occur for a plain alias to count |
| `exclude` | regexes for false-positive phrases such as `things to\b` |
| `case_sensitive` | default false. Weak heuristic on Reddit; prefer `require`/`exclude`. |

A distinctive name (Obsidian) needs only `search` and `aliases`. A common-word name (Things) needs all of them.

### Data-integrity safeguards

- A search returning zero hits is retried once after 8 s. Stats record `search_attempts` and
  `zero_hits_recovered_on_retry`.
- Each term gets a `verdict`: `ok`, `confirmed_zero_presence` (0 hits on both attempts),
  `hits_but_no_matches` (Reddit matched posts but the aliases never did: fix the query),
  `breaker_tripped` (same, caught early).
- Circuit breaker: after `--breaker` fully evaluated posts with zero rows (default 12, `0` disables),
  the term trips and its remaining posts are not fetched. Posts shared with an active term are still
  fetched. See `posts_skipped_by_breaker`. When tripped, `discard_rate` covers fetched items only.
- `post_level_precision` per term (share of search hits whose title/body names the product) is
  computed before any comment fetch. Cheapest signal of query quality.
- A failed comment fetch (5xx, timeout, malformed feed) is logged and recorded in `failed_posts`;
  the run continues. Re-run those ids with `--post`.
- Progress to stderr every `--progress` posts (default 10): rows, fetches, elapsed, ETA.

### Things that bite

- `--limit` is total across the subs listed (one pooled `r/a+b` search per product). Add `--per-sub`
  to run one search per (subreddit, term) with the limit applied per sub; stats keys then read
  `<sub> :: <term>`. Every row carries `sub` either way.
- Each post costs one request for its comments, paced at `--delay` seconds (default 1) across all
  processes on the token. Ten products at 100 posts each is roughly 20 minutes worst case.
- Strict filtering is the default. `--thread-context` also keeps non-matching comments under
  matched posts, tagged `thread_context`.
- RSS carries no score, parent id, depth, or total comment count. Use `--enrich`, or an archive
  source, to get them.
- The archive is behind real time. New items usually appear within minutes, but it has stalled for
  days before. For "what was said this week", use the RSS source.
- An archive `--after`/`--before` window is in UTC. With dump files `--after` includes its instant
  and `--before` does not. The API applies its own rule at the exact boundary second.
- Simple mode's query on `--source arctic` is plain keywords in one subreddit. Reddit operators
  (`title:`, OR, quoted phrases) only mean something to the RSS source.
- If more than 100 items in one subreddit share the same second, the API scan can miss some of
  them. It is counted as `boundary_overflows` in the stats. Dump files do not have this limit.
- Stats count discards per (item, term) pair but the discard rate per item; they only sum exactly
  when no post is hit by more than one term.

## How this compares with using Arctic Shift directly

| | Arctic Shift alone | this tool |
|---|---|---|
| History before the newest ~1,000 items | yes | yes, through `--source arctic` or `--import` |
| Scores, comment counts, parent ids, flair | yes | yes, and `--enrich` adds them to live rows |
| Posts from the last few minutes, or while the archive is stalled or down | no | yes, through RSS |
| Reddit's own search (phrases, OR, `title:`), busy subreddits included | no: keyword search is limited and refuses busy subreddits | yes, through RSS |
| Relevance filter with every discard counted | no: you write your own | yes, on all three sources |
| Works with no account or token | yes | yes, for the archive sources |
| Works with the archive's server offline | only with dumps and your own script | yes: RSS, and `--import` reads the dumps |
| Outage in the middle of a long pull | start again | `--resume` continues exactly |
| One typed table across sources, with SQL | no | yes: Parquet, DuckDB, the `items` view |
| One author's posts and comments across Reddit | yes | yes: `--source arctic --author NAME` |
| Counts over time, top authors, who replies to whom | API endpoints, which time out on busy subreddits | SQL, over the rows you pulled; see the query guide |

What stays true and cannot be engineered away:

- History still comes from Arctic Shift's data. This tool reads it; it does not collect its own
  archive. Dump files you have downloaded are yours to keep.
- Live data still uses your Reddit account's feed token, at about one request per second.
- Anything that needs all of Reddit at once is still Arctic Shift's: counts across every subreddit,
  subscriber numbers over time, finding posts by the URL they link to, and its subreddit directory,
  rules, wiki pages, user directory and short-link lookup. This tool answers questions about the
  subreddits, authors and dates you pulled.
- The archive API client here is tested against a stand-in that follows Arctic Shift's published
  schemas. The real service was offline while it was written (HTTP 530 on every attempt), so the
  first live run is the first real check; the dump reader does not depend on it.
- Reddit's terms apply to what you do with the data whichever source it came from.

## Programmatic use

```python
from reddit_rss_miner import (BatchOptions, BatchRunner, RateLimitedTransport, RedditRSSClient,
                              StderrReporter, load_credentials, load_terms)

client = RedditRSSClient(RateLimitedTransport(load_credentials()))
for post in client.search("productivity", '"things 3"', limit=20):     # Entry objects
    post, comments = client.comments(post.url)

result = BatchRunner(client, load_terms("terms.json"), BatchOptions(limit=100), StderrReporter()).run(["productivity", "macapps"])
result.rows            # list[Row]      -> row.to_dict()
result.stats           # BatchStats     -> stats.to_dict(), stats.summary()
```

The archive sources plug into the same pieces:

```python
from reddit_rss_miner import (ArchiveScanner, ArchiveTransport, ArcticShiftClient, DumpSource, ScanOptions,
                              load_terms, parse_when)
from reddit_rss_miner.crawl import JsonlAppender

source = ArcticShiftClient(ArchiveTransport())              # or DumpSource(["RS_2024-06.zst", "RC_2024-06.zst"])
out = JsonlAppender("rows.jsonl", resume=False)
stats = ArchiveScanner(source, load_terms("terms.json"), options=ScanOptions(after=parse_when("2024-06-01"))).scan(["CreditCards"], out)
out.close()

post, comments = source.comments("r/CreditCards/comments/abc123")     # Entry objects with score and parent_id
```

`run_batch(...)`, `RedditRSS`, `load_env` and `match_term` are kept as aliases for code written
against the earlier single-file version; `run_batch` returns plain dicts.

## Architecture

```
reddit_rss_miner/
  config.py     Credentials + load_credentials()      env > ./.env > ~/.reddit_feed.env; never in code
  transport.py  RateLimitedTransport (Transport)      UA, auth params, 429 backoff, bounded retries
  feed.py       Entry, parse_entries, strip_html,     Atom parsing and content-HTML utilities; no network
                extract_media
  client.py     RedditRSSClient (PostSearcher,        Reddit URL shapes: search.rss pagination, thread .rss
                CommentFetcher)
  terms.py      Term, MatchResult, load_terms         product definitions and the per-item matcher
  pacing.py     Pacer, IntervalPacer, FileLockPacer    per-token request stream shared across processes
  authors.py    AuthorFlagger                          explicit username -> label flags; no inference
  crawl.py      SubredditCrawler, JsonlAppender,       dedicated-subreddit crawl, resume from the
                read_resume_state, CrawlSummary        output file, ceiling detection
  batch.py      BatchOptions, BatchRunner,            search phase (zero-hit retry), comment phase
                CircuitBreaker, Row/TermStats/         (breaker, fetch-error tolerance), verdicts,
                BatchStats, Reporter                   progress reporting via a Reporter protocol
  writers.py    JsonlFileSink, InMemorySink (RowSink)  output; the runner never touches the filesystem
  export.py     ROW_SCHEMA, write_parquet, connect,     typed Parquet export and SQL over rows via DuckDB
                query                                   (optional dependency); the de-duplicated items view
  archive.py    entry_from_record, ArchiveTransport,    archive records as Entry objects; the Arctic Shift
                ArcticShiftClient                       API client. Holds no credentials, by construction
  dumps.py      iter_records, DumpSource                local .zst/.jsonl/.gz dump files as a source
                                                        (zstandard is an optional dependency)
  scan.py       ArchiveScanner, ScanState, ScanStats    every item in a window through the filter;
                                                        checkpoint and exact resume
  enrich.py     enrich_file                             score, parent and flair onto existing rows
  cli.py        build_parser(), main()                 argument parsing and the composition root
```

Each module has one job and depends only on the layers above it. The runner takes any object
satisfying `PostSearcher` + `CommentFetcher`, any `Reporter`, and injectable `sleep`/`clock`, so the
whole batch pipeline is tested offline with a fake client and no monkeypatching. Concrete classes are
wired together only in `cli.py`.

The feed token cannot reach the archive. `RateLimitedTransport` adds it to requests for reddit.com;
`ArchiveTransport` is a separate class with no credentials in it, and the archive commands never
load them. A test asserts that an archive request carries no `feed` or `user` parameter.

## Credits

Outbound link/image/video extraction from feed HTML and the per-subreddit fetch option were adapted
from ideas in [sametcn99/reddit-rss-api](https://github.com/sametcn99/reddit-rss-api), a Deno
service that serves subreddit listing feeds as JSON. Re-implemented here in stdlib Python.

History, scores and reply structure come from [Arctic Shift](https://github.com/ArthurHeitmann/arctic_shift)
by Arthur Heitmann, through its public API and dump files. No code from that project is used here;
the dump reader and API client were written against its published format notes and schemas. It is a
free service: keep `--delay` at one second or more, and use dump files for large pulls.

## Tests

Offline, no network:

```bash
python3 -m pytest
```

Install the test extras first (`pip install -e '.[test]'`); the DuckDB and zstandard tests skip
themselves when those are missing. Modules are tested individually (`tests/test_<module>.py`);
`tests/conftest.py` holds the shared fake client scenario and a fake archive that answers like the
Arctic Shift API, including an outage. The batch tests assert the exact row schema and `stats.json` key layout, since
downstream consumers depend on them.

## License

MIT. See [LICENSE](LICENSE).
