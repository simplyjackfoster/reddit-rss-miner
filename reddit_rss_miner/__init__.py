"""reddit-rss-miner: search subreddits for product mentions, live via authenticated Reddit RSS feeds
and with full history from the Arctic Shift archive (API or local dump files).

Layers (each depends only on the ones above it):
    config     credentials                 transport  polite HTTP with 429 backoff
    feed       Atom parsing, HTML utils     client     Reddit URL shapes: search(), comments()
    terms      product terms + matcher      batch      runner, breaker, stats, reporting
    writers    JSONL/JSON sinks             cli        argparse + composition root
    archive    archive records + API client dumps      local .zst/.jsonl dump files
    scan       archive scan through the filter         enrich     scores/parents onto existing rows

Compatibility aliases for code written against the single-file version are kept below.
"""
from .archive import (ArchiveError, ArchiveTransport, ArchiveUnavailable, ArcticShiftClient, entry_from_record,
                      fullname, parse_when)
from .batch import (BatchOptions, BatchResult, BatchRunner, BatchStats, CircuitBreaker, NullReporter, Reporter,
                    Row, StderrReporter, TermStats, run_batch)
from .authors import AuthorFlagger
from .client import CommentFetcher, ListingReader, PostSearcher, RedditRSSClient, normalize_post_path
from .crawl import CrawlSummary, JsonlAppender, ResumeState, SubredditCrawler, read_resume_state
from .dumps import DumpSource, iter_records
from .enrich import EnrichStats, enrich_file
from .export import EXPORTED_COLUMNS, ROW_SCHEMA, connect, query, write_parquet
from .pacing import FileLockPacer, IntervalPacer, NoPacer, Pacer, state_path_for
from .config import Credentials, MissingCredentials, load_credentials
from .feed import Entry, extract_media, extract_media_text, parse_entries, strip_html
from .scan import ArchiveScanner, ScanOptions, ScanState, ScanStats
from .terms import MatchResult, Term, load_terms, match_term
from .transport import HttpError, RateLimitedTransport, Transport, redact
from .writers import InMemorySink, JsonlFileSink, RowSink

__version__ = "0.5.0"

RedditRSS = RedditRSSClient       # legacy name


def load_env() -> Credentials:    # legacy name
    return load_credentials()


__all__ = [
    "ArchiveError", "ArchiveTransport", "ArchiveUnavailable", "ArcticShiftClient", "entry_from_record", "fullname",
    "parse_when", "DumpSource", "iter_records", "EnrichStats", "enrich_file", "extract_media_text",
    "ArchiveScanner", "ScanOptions", "ScanState", "ScanStats",
    "EXPORTED_COLUMNS", "ROW_SCHEMA", "connect", "query", "write_parquet",
    "AuthorFlagger", "ListingReader", "CrawlSummary", "JsonlAppender", "ResumeState", "SubredditCrawler",
    "read_resume_state", "FileLockPacer", "IntervalPacer", "NoPacer", "Pacer", "state_path_for",
    "BatchOptions", "BatchResult", "BatchRunner", "BatchStats", "CircuitBreaker", "NullReporter", "Reporter",
    "Row", "StderrReporter", "TermStats", "run_batch", "CommentFetcher", "PostSearcher", "RedditRSSClient",
    "RedditRSS", "normalize_post_path", "Credentials", "MissingCredentials", "load_credentials", "load_env",
    "Entry", "extract_media", "parse_entries", "strip_html", "MatchResult", "Term", "load_terms", "match_term",
    "RateLimitedTransport", "Transport", "HttpError", "redact", "InMemorySink", "JsonlFileSink", "RowSink",
]
