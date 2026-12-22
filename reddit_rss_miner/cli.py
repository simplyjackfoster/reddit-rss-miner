"""Command line: argument parsing and the composition root where concrete classes are wired."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Sequence

from .archive import ArchiveError, ArchiveTransport, ArcticShiftClient, parse_when
from .authors import AuthorFlagger
from .batch import BatchOptions, BatchRunner, StderrReporter
from .client import RedditRSSClient
from .crawl import JsonlAppender, StderrCrawlReporter, SubredditCrawler, read_resume_state
from .dumps import DumpSource, UnsupportedDump, ZstandardMissing
from .enrich import enrich_file, subs_in
from .export import DuckDBMissing, query, write_parquet
from .config import MissingCredentials, load_credentials
from .pacing import DEFAULT_STATE_DIR, FileLockPacer, state_path_for
from .scan import (ArchiveScanner, ScanOptions, ScanState, StderrScanReporter, load_state, save_state,
                   state_path_for_rows)
from .terms import load_terms
from .transport import RateLimitedTransport
from .writers import JsonlFileSink, write_simple_results

PROG = "reddit-rss-miner"


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog=PROG,
        description="Search subreddits for product mentions and pull matching posts and comments: live via "
                    "authenticated RSS, or with full history, scores and reply structure from the Arctic Shift archive.",
    )
    ap.add_argument("subreddit", nargs="?")
    ap.add_argument("query", nargs="?")
    ap.add_argument("--limit", type=int, default=10, help="posts per search (paginates past 100)")
    ap.add_argument("--sort", default="relevance", choices=["relevance", "hot", "top", "new", "comments"])
    ap.add_argument("--time", default="all", choices=["hour", "day", "week", "month", "year", "all"])
    ap.add_argument("--post", help="skip search; fetch this post (URL or r/sub/comments/id)")
    ap.add_argument("--delay", type=float, default=1.0,
                    help="minimum seconds between requests, enforced across every process using the same token")
    ap.add_argument("--out", help="simple mode: write [{post, comments}] JSON here")
    ap.add_argument("--subs", help="BATCH: comma-separated subreddits, e.g. productivity,macapps")
    ap.add_argument("--terms", help="BATCH: terms.json (see terms.example.json)")
    ap.add_argument("--rows", default="rows.jsonl", help="BATCH: JSONL output (stats -> <rows>.stats.json)")
    ap.add_argument("--scope", default="all", choices=["all", "title", "selftext"],
                    help="BATCH: server-side pre-scope via Reddit title:/selftext: operators")
    ap.add_argument("--thread-context", action="store_true",
                    help="BATCH: also keep non-matching comments under matched posts (tagged thread_context)")
    ap.add_argument("--breaker", type=int, default=12,
                    help="BATCH: trip a term after this many fully-evaluated posts with zero rows; 0 disables")
    ap.add_argument("--progress", type=int, default=10, help="BATCH: progress line to stderr every N posts; 0 disables")
    ap.add_argument("--per-sub", action="store_true",
                    help="BATCH: one search per (subreddit, term) so --limit applies per subreddit, instead of one pooled r/a+b search")
    ap.add_argument("--full-subreddit", metavar="NAME",
                    help="CRAWL: every post + comment thread of one subreddit, unfiltered, rows tagged dedicated_subreddit; writes --rows")
    ap.add_argument("--listing-sort", default="new", choices=["new", "hot", "top", "rising"], help="CRAWL: listing order")
    ap.add_argument("--max-posts", type=int, default=0, help="CRAWL: cap on total posts in the --rows file (resumed ones count); 0 = until the listing ends")
    ap.add_argument("--resume", action="store_true", help="CRAWL: continue an interrupted crawl using the existing --rows file as the checkpoint")
    ap.add_argument("--parquet", metavar="FILE", help="BATCH/CRAWL: also write the rows as typed Parquet (needs duckdb)")
    ap.add_argument("--convert", nargs="+", metavar="ROWS.jsonl",
                    help="convert/merge one or more row JSONL files into --parquet FILE (typed, with a source column)")
    ap.add_argument("--query", dest="sql", metavar="SQL", help="run SQL against a `rows` view over --from files and print the result")
    ap.add_argument("--from", dest="sources", nargs="+", metavar="FILE", help="--query: .parquet and/or .jsonl row files")
    ap.add_argument("--flag-authors", action="append", default=[], metavar="[LABEL:]NAME,NAME",
                    help="tag rows by these authors in author_flags (repeatable; default label 'flagged'). Explicit only: RSS has no flair data")
    ap.add_argument("--source", default="rss", choices=["rss", "arctic"],
                    help="rss: live Reddit feeds (needs the feed token). arctic: the Arctic Shift archive API: full history, "
                         "scores, parent ids; no token; every item in the --after/--before window is read and filtered here")
    ap.add_argument("--import", dest="dumps", nargs="+", metavar="DUMP",
                    help="ARCHIVE: read local dump files (.zst .jsonl .ndjson .gz .json) instead of the network; "
                         "use with --subs and optionally --terms. No token, no rate limit, works offline")
    ap.add_argument("--after", metavar="DATE", help="ARCHIVE: only items posted at or after this (YYYY-MM-DD, ISO or epoch seconds, UTC)")
    ap.add_argument("--before", metavar="DATE", help="ARCHIVE: only items posted before this")
    ap.add_argument("--author", metavar="NAME",
                    help="ARCHIVE: only this author's posts and comments; with --source arctic and no --subs, everywhere on Reddit")
    ap.add_argument("--enrich", metavar="ROWS.jsonl",
                    help="fill score, comment count, parent id and flair on existing rows from the archive API, or from "
                         "--import dump files. Rewrites the file in place unless --out names another")
    return ap


def build_archive_client(delay: float = 1.0, author: str | None = None) -> ArcticShiftClient:
    """No credentials are loaded or sent: the archive is a different host from Reddit."""
    pacer = FileLockPacer(DEFAULT_STATE_DIR / "arctic-shift.pace", interval=delay)
    return ArcticShiftClient(ArchiveTransport(pacer=pacer), author=author)


def build_client(delay: float = 1.0) -> RedditRSSClient:
    creds = load_credentials()
    pacer = FileLockPacer(state_path_for(creds.token), interval=delay)   # shared across processes on this token
    return RedditRSSClient(RateLimitedTransport(creds, pacer=pacer))


def _maybe_parquet(args: argparse.Namespace, rows_path: str | None = None) -> None:
    if args.parquet:
        n = write_parquet([rows_path or args.rows], args.parquet)
        print(f"parquet -> {args.parquet} ({n} rows, typed schema)")


def _split(value: str | None) -> list[str]:
    return [x.strip().removeprefix("r/") for x in (value or "").split(",") if x.strip()]


def run_scan(args: argparse.Namespace, source, subs: list[str], resumable: bool) -> int:
    """Archive scan (API or dump files): every item in the window, filtered by --terms when given."""
    state_path = state_path_for_rows(args.rows)
    state = None
    resuming = bool(args.resume and resumable and state_path.exists() and Path(args.rows).exists())
    if args.resume and not resumable:
        print("--resume is ignored with --import: a dump read is local, so it simply starts again", file=sys.stderr)
    if args.resume and resumable and not resuming and Path(args.rows).exists():
        print(f"refusing to --resume into {args.rows}: it exists but {state_path} does not, so it was not written by an "
              "archive scan and starting one would erase it. Give this scan its own --rows file.", file=sys.stderr)
        return 2
    if resumable and args.after is None and not resuming:
        print("note: no --after given, so this walks the whole history at 100 items per request. For a busy "
              "subreddit that is a very long pull from a free service: set --after, or use --import with dump files.",
              file=sys.stderr)
    if resuming:
        state = load_state(state_path, args.rows)
        if state.stats.complete:
            print(f"nothing to resume: {state_path} says the scan finished", file=sys.stderr)
            return 0
        print(f"resuming: {len(state.written)} rows already in {args.rows}, at {state.checkpoint.phase} "
              f"group {state.checkpoint.group}", file=sys.stderr)
    state = state or ScanState()
    options = ScanOptions(after=args.after, before=args.before, thread_context=args.thread_context,
                          progress_every=args.progress)
    scanner = ArchiveScanner(source, load_terms(args.terms) if args.terms else None,
                             AuthorFlagger.from_specs(args.flag_authors), options, StderrScanReporter())
    appender = JsonlAppender(args.rows, resume=resuming)
    failure: Exception | None = None
    try:
        scanner.scan(subs, appender, state, lambda st: save_state(state_path, st))
    except ArchiveError as e:
        failure = e
    finally:
        appender.close()
    stats, summary = state.stats, state.stats.summary()
    print(f"rows -> {args.rows}   stats -> {state_path}")
    print(f"evaluated: {summary['items_evaluated']} (posts {stats.posts_seen} + comments {stats.comments_seen}), "
          f"kept: {summary['rows_kept']}, thread_context: {summary['rows_thread_context']}, "
          f"discard rate: {summary['discard_rate']}")
    if stats.filtered:
        print(f"discards by reason: {stats.discarded}")
        for name, t in stats.per_term.items():
            print(f"  {str(t['verdict']):12s} {name:34s} posts_kept={t['posts_kept']} comments_kept={t['comments_kept']}")
    notes = [(stats.provisional_scores, "rows carry a placeholder score (posted under ~36 h before the archive read them); "
                                        "run --enrich later to settle them"),
             (stats.titles_missing, "comment rows have no thread title (their post was not in the source)"),
             (stats.lines_unreadable, "dump lines were not readable JSON and were skipped"),
             (stats.boundary_overflows, "times more than a page of items shared one second; some of those may be missing")]
    for count, text in notes:
        if count:
            print(f"note: {count} {text}")
    if failure is not None:
        print(f"stopped early: {failure}", file=sys.stderr)
        if resumable:
            print("progress is saved. Rerun the same command with --resume to continue.", file=sys.stderr)
        return 3
    _maybe_parquet(args)
    return 0


def run_import_command(args: argparse.Namespace) -> int:
    missing = [f for f in args.dumps if not Path(f).exists()]
    if missing:
        print(f"no such dump file: {', '.join(missing)}", file=sys.stderr)
        return 2
    subs = _split(args.subs) or _split(args.full_subreddit)
    if not subs:
        print("note: no --subs given, so every subreddit in the files is read", file=sys.stderr)
    return run_scan(args, DumpSource(args.dumps, author=(args.author or "").removeprefix("u/") or None), subs, resumable=False)


def run_archive_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    author = (args.author or "").removeprefix("u/") or None
    client = build_archive_client(args.delay, author) if author else build_archive_client(args.delay)
    subs = _split(args.full_subreddit) or _split(args.subs)
    try:
        if subs or author:
            return run_scan(args, client, subs, resumable=True)
        return run_simple_command(args, client, parser)
    except ArchiveError as e:
        print(f"archive error: {e}", file=sys.stderr)
        return 3


def run_enrich_command(args: argparse.Namespace) -> int:
    source_path = Path(args.enrich)
    if not source_path.exists():
        print(f"no such rows file: {source_path}", file=sys.stderr)
        return 2
    target = args.out or str(source_path)
    if args.dumps:
        wanted = set()
        with source_path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    wanted.add(json.loads(line)["item_id"])
                except (ValueError, KeyError, TypeError):
                    continue
        found = DumpSource(args.dumps).by_ids(wanted, subs_in(source_path))     # one pass over the files
        lookup = lambda kind, ids: {i: found[i] for i in ids if i in found}
        where = f"{len(args.dumps)} dump file(s)"
    else:
        client = build_archive_client(args.delay)
        lookup = client.by_ids
        where = "the Arctic Shift API"
    try:
        stats = enrich_file(source_path, target, lookup)
    except ArchiveError as e:
        print(f"archive error: {e}\n{source_path} was left unchanged.", file=sys.stderr)
        return 3
    print(f"enriched from {where}: {stats.rows} rows -> {target}")
    print(f"found: {stats.found}, not in archive: {stats.not_in_archive}, fields filled: {stats.fields_filled}, "
          f"scores settled: {stats.scores_final}, scores still provisional: {stats.scores_provisional}")
    if stats.unreadable_lines:
        print(f"note: {stats.unreadable_lines} unreadable lines were dropped")
    _maybe_parquet(args, target)
    return 0


def run_convert_command(args: argparse.Namespace) -> int:
    if not args.parquet:
        print("--convert needs --parquet FILE", file=sys.stderr)
        return 2
    n = write_parquet(args.convert, args.parquet)
    print(f"parquet -> {args.parquet} ({n} rows from {len(args.convert)} file(s))")
    return 0


def run_query_command(args: argparse.Namespace) -> int:
    if not args.sources:
        print("--query needs --from FILE [FILE...]", file=sys.stderr)
        return 2
    try:
        columns, rows = query(args.sources, args.sql)
    except Exception as e:                       # duckdb.Error subclasses; keep the message, drop the traceback
        print(f"query failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print("\t".join(columns))
    for r in rows:
        print("\t".join("" if v is None else str(v) for v in r))
    return 0


def run_crawl_command(args: argparse.Namespace, client: RedditRSSClient) -> int:
    resume = read_resume_state(args.rows) if args.resume else None
    if resume and resume.done_post_ids:
        print(f"resuming: {len(resume.done_post_ids)} posts already in {args.rows}, continuing after {resume.last_post_id}", file=sys.stderr)
    appender = JsonlAppender(args.rows, resume=bool(args.resume))
    try:
        summary = SubredditCrawler(client, appender, AuthorFlagger.from_specs(args.flag_authors),
                                   StderrCrawlReporter(every=args.progress)).crawl(
            args.full_subreddit, args.listing_sort, args.max_posts, resume)
    finally:
        appender.close()
    summary_path = re.sub(r"\.jsonl?$", "", str(args.rows)) + ".crawl.json"
    Path(summary_path).write_text(json.dumps(summary.to_dict(), indent=2))
    print(f"rows -> {args.rows}   summary -> {summary_path}")
    print(f"posts fetched: {summary.posts_fetched}, comments: {summary.comments_total}, rows: {summary.rows_written}, "
          f"fetch errors: {summary.fetch_errors}, ceiling suspected: {summary.ceiling_suspected}")
    _maybe_parquet(args)
    return 0


def run_batch_command(args: argparse.Namespace, client: RedditRSSClient) -> int:
    subs = [x.strip() for x in args.subs.split(",") if x.strip()]
    options = BatchOptions(limit=args.limit, sort=args.sort, time_filter=args.time, delay=args.delay,
                           thread_context=args.thread_context, scope=args.scope, breaker_after=args.breaker,
                           progress_every=args.progress, per_sub=args.per_sub)
    result = BatchRunner(client, load_terms(args.terms), options, StderrReporter(),
                         flagger=AuthorFlagger.from_specs(args.flag_authors)).run(subs)
    sink = JsonlFileSink(args.rows)
    sink.write_rows(result.rows)
    sink.write_stats(result.stats)

    stats, summary = result.stats, result.stats.summary()
    print(f"rows: {len(result.rows)} -> {sink.rows_path}")
    print(f"candidates: {summary['candidates_evaluated']} (posts {summary['unique_posts']} + comments "
          f"{summary['comments_total']}), kept strict: {summary['rows_kept_strict']}, thread_context: "
          f"{summary['rows_thread_context']}, discard rate: {summary['discard_rate_strict']}")
    print(f"discards by reason: {stats.discarded}")
    print("per-term verdicts:")
    for key, ts in stats.per_search.items():
        tripped = f" (tripped after {ts.breaker_tripped_after_posts} posts)" if ts.breaker_tripped else ""
        print(f"  {ts.verdict:24s} {key:34s} hits={ts.search_hits} post_precision={ts.post_level_precision} "
              f"posts_kept={ts.posts_kept} comments_kept={ts.comments_kept}/{ts.comments_fetched}{tripped}")
    print(f"stats -> {sink.stats_path}")
    _maybe_parquet(args)
    return 0


def run_simple_command(args: argparse.Namespace, client, parser: argparse.ArgumentParser) -> int:
    results: list[dict] = []
    if args.post:
        post, comments = client.comments(args.post)
        results.append({"post": post.to_dict() if post else None, "comments": [c.to_dict() for c in comments]})
    else:
        if not (args.subreddit and args.query):
            parser.error("need subreddit and query, or --post, or --subs + --terms")
        for post in client.search(args.subreddit, args.query, args.limit, args.sort, args.time):
            print(f"{post.id}  {post.title[:80]}")
            full, comments = client.comments(post.url or "")
            results.append({"post": (full or post).to_dict(), "comments": [c.to_dict() for c in comments]})

    for r in results:
        p = r["post"] or {}
        votes = f"  score {p['score']}" if p.get("score") is not None else ""
        print(f"\n=== {p.get('title')}  by u/{p.get('author')}  ({len(r['comments'])} comments){votes}")
        print((p.get("body") or "")[:400])
        for c in r["comments"]:
            print(f"  - u/{c['author']}: {c['body'][:120]!r}")
    if args.out:
        write_simple_results(args.out, results)
        print(f"\nwrote {args.out}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.convert:                       # offline: no credentials needed
            return run_convert_command(args)
        if args.sql:
            return run_query_command(args)
    except DuckDBMissing as e:
        print(str(e), file=sys.stderr)
        return 2
    try:
        args.after, args.before = parse_when(args.after), parse_when(args.before)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    try:
        if args.enrich:                        # archive modes: no Reddit token is loaded or needed
            return run_enrich_command(args)
        if args.dumps:
            return run_import_command(args)
        if args.source == "arctic":
            return run_archive_command(args, parser)
    except (ZstandardMissing, UnsupportedDump, DuckDBMissing) as e:
        print(str(e), file=sys.stderr)
        return 2
    if args.after is not None or args.before is not None or args.author:
        print("--after/--before/--author need an archive source: add --source arctic or --import FILES "
              "(the RSS source has --time instead)", file=sys.stderr)
        return 2
    try:
        client = build_client(args.delay)
    except MissingCredentials as e:
        print(f"missing credentials: {e}", file=sys.stderr)
        print("No token? The archive modes need none: add --source arctic, or --import dump files.", file=sys.stderr)
        return 2
    if args.full_subreddit:
        return run_crawl_command(args, client)
    if args.subs and args.terms:
        return run_batch_command(args, client)
    return run_simple_command(args, client, parser)
