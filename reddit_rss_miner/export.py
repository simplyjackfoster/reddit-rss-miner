"""Typed Parquet export and ad-hoc SQL over miner output, via DuckDB (optional dependency).

Why declared types: DuckDB infers JSONL column types from the data, so a file whose rows never
carry links, flags or snippets comes out with generic JSON columns and queries written against one
file break on another. ``ROW_SCHEMA`` pins every column's type; every Parquet file this module writes
has the same schema regardless of content, and several JSONL files (batch runs, crawls) merge into
one table with a ``source`` column naming the file each row came from.

Install with ``pip install 'reddit-rss-miner[query]'`` or ``pip install duckdb``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable, Sequence

ROW_SCHEMA: dict[str, str] = {
    "sub": "VARCHAR",
    "post_id": "VARCHAR",
    "post_title": "VARCHAR",
    "item_id": "VARCHAR",
    "item_type": "VARCHAR",
    "author": "VARCHAR",
    "body": "VARCHAR",
    "url": "VARCHAR",
    "updated": "VARCHAR",          # ISO-8601 string in JSONL; exported as updated_at TIMESTAMPTZ as well
    "links": "VARCHAR[]",
    "images": "VARCHAR[]",
    "matched_terms": "VARCHAR[]",
    "matched_in": "VARCHAR",
    "snippet": "VARCHAR",
    "author_flags": "VARCHAR[]",
    # 0.5: NULL means unknown. Files written before 0.5 have none of these and read as NULL.
    "score": "BIGINT",
    "num_comments": "BIGINT",
    "parent_id": "VARCHAR",
    "author_flair": "VARCHAR",
    "post_flair": "VARCHAR",
    "origin": "VARCHAR",           # rss | arctic_api | dump; rows from before 0.5 are rss
    "score_final": "BOOLEAN",      # false while the archive still held its placeholder score
    "removal": "VARCHAR",
}

EXPORTED_COLUMNS: tuple[str, ...] = tuple(ROW_SCHEMA) + ("updated_at", "source")
_EXPORTED_TYPES: dict[str, str] = {**ROW_SCHEMA, "updated_at": "TIMESTAMPTZ", "source": "VARCHAR"}

# One row per item across every source file. The text comes from the best copy (a strict match
# before context rows, the live RSS copy before an archive copy); the facts RSS cannot carry come
# from whichever copy has them, preferring a settled score over a placeholder.
ITEMS_VIEW_SQL = """
CREATE VIEW items AS
WITH best AS (
    SELECT * FROM rows
    QUALIFY row_number() OVER (
        PARTITION BY item_id
        ORDER BY (matched_in IN ('post', 'comment')) DESC, len(matched_terms) DESC, (origin = 'rss') DESC, source
    ) = 1
), facts AS (
    SELECT item_id,
           arg_max(score, coalesce(score_final, false)::INT) FILTER (WHERE score IS NOT NULL) AS score,
           bool_or(coalesce(score_final, false)) FILTER (WHERE score IS NOT NULL) AS score_final,
           max(num_comments) AS num_comments,
           any_value(parent_id) AS parent_id,
           any_value(author_flair) AS author_flair,
           any_value(post_flair) AS post_flair,
           any_value(removal) AS removal,
           list_sort(list_distinct(flatten(list(matched_terms)))) AS matched_terms,
           list_sort(list_distinct(list(origin))) AS origins,
           count(*) AS copies
    FROM rows GROUP BY item_id
)
SELECT best.* REPLACE (facts.score AS score, facts.score_final AS score_final, facts.num_comments AS num_comments,
                       facts.parent_id AS parent_id, facts.author_flair AS author_flair,
                       facts.post_flair AS post_flair, facts.removal AS removal,
                       facts.matched_terms AS matched_terms),
       facts.origins, facts.copies
FROM best JOIN facts ON best.item_id = facts.item_id
"""


class DuckDBMissing(RuntimeError):
    pass


def _duckdb():
    try:
        import duckdb
    except ImportError as e:  # pragma: no cover
        raise DuckDBMissing("DuckDB is not installed. Run: pip install duckdb   (or pip install 'reddit-rss-miner[query]')") from e
    return duckdb


def _sql_str(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _columns_literal() -> str:
    return "{" + ", ".join(f"{name}: {_sql_str(typ)}" for name, typ in ROW_SCHEMA.items()) + "}"


def _row_select() -> list[str]:
    return ["coalesce(origin, 'rss') AS origin" if name == "origin" else name for name in ROW_SCHEMA]


def _parquet_select(con, path: str) -> str:
    """Every exported column from one Parquet file, with the ones an older file lacks as typed NULLs."""
    present = {row[0] for row in con.execute(f"DESCRIBE SELECT * FROM read_parquet({_sql_str(path)})").fetchall()}
    columns = []
    for name, typ in _EXPORTED_TYPES.items():
        if name == "origin":
            columns.append("coalesce(origin, 'rss') AS origin" if name in present else "'rss' AS origin")
        else:
            columns.append(name if name in present else f"CAST(NULL AS {typ}) AS {name}")
    return f"SELECT {', '.join(columns)} FROM read_parquet({_sql_str(path)})"


def rows_query(jsonl_paths: Sequence[str | Path]) -> str:
    """SQL producing the typed, unioned row table for the given JSONL files."""
    parts = []
    for p in jsonl_paths:
        path = Path(p)
        parts.append(
            f"SELECT {', '.join(_row_select())}, "
            f"try_cast(nullif(updated, '') AS TIMESTAMPTZ) AS updated_at, {_sql_str(path.name)} AS source "
            f"FROM read_json({_sql_str(str(path))}, format='newline_delimited', columns={_columns_literal()})"
        )
    return " UNION ALL ".join(parts)


def write_parquet(jsonl_paths: Sequence[str | Path], parquet_path: str | Path) -> int:
    """Convert one or more row JSONL files into a single typed Parquet file. Returns the row count."""
    duckdb = _duckdb()
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")      # Reddit times are UTC; a local zone would move midnight posts into the wrong day
    con.execute(f"COPY ({rows_query(jsonl_paths)}) TO {_sql_str(str(parquet_path))} (FORMAT PARQUET)")
    return con.execute(f"SELECT count(*) FROM read_parquet({_sql_str(str(parquet_path))})").fetchone()[0]


def connect(sources: Iterable[str | Path]):
    """DuckDB connection with a ``rows`` view over the given .parquet and/or .jsonl files, and an
    ``items`` view that folds the copies of one post or comment from several files into one row."""
    duckdb = _duckdb()
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")      # Reddit times are UTC; a local zone would move midnight posts into the wrong day
    parquet = [str(p) for p in sources if str(p).endswith(".parquet")]
    jsonl = [p for p in sources if not str(p).endswith(".parquet")]
    selects = [_parquet_select(con, p) for p in parquet]
    if jsonl:
        selects.append(rows_query(jsonl))
    if not selects:
        raise ValueError("no sources given")
    con.execute(f"CREATE VIEW rows AS {' UNION ALL '.join(selects)}")
    con.execute(ITEMS_VIEW_SQL)
    return con


def query(sources: Iterable[str | Path], sql: str) -> tuple[list[str], list[tuple]]:
    """Run ``sql`` against the ``rows`` view. Returns (column names, rows)."""
    con = connect(sources)
    cur = con.execute(sql)
    return [d[0] for d in cur.description], cur.fetchall()
