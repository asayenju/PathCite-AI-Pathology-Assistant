"""Direct Postgres client for the corpus tables and functions (supabase/migrations/*.sql), selected by DATABASE_URL.

A drop-in for `SupabaseCorpus` (same public methods and return shapes; rows are dicts with the keys and Python types
PostgREST's JSON had: ints, floats, lists for arrays, jsonb as Python objects), for a plain Postgres + pgvector with
the repo's migrations run: local Homebrew Postgres, Railway, or any `postgresql://user:pass@host:port/db` URL.

- **Connections:** a lazily opened `psycopg_pool.ConnectionPool` (search runs concurrently in worker threads), in
  autocommit; each new connection gets `search_path = public, extensions` (where Supabase keeps pgvector) and a
  `statement_timeout` of `timeout_s`. `shared=True` reuses one pool per (DSN, timeout, size) for the process, so the
  per-request store of /check doesn't reconnect every time; `close()` then leaves the pool open.
- **Errors** reuse the Supabase classes, so every existing except clause keeps working: a SQL error raises
  `SupabaseRequestError` with `code` = its SQLSTATE (42883 undefined function, 57014 statement timeout, ...);
  insufficient privilege or a rejected login `SupabaseAuthError`; a lost connection or a database that can't be
  reached `SupabaseUnreachable`. When the pool can't hand out a connection, one direct connect tells a rejected login
  apart from an unreachable server.

Privacy: the DSN (and its password), chunk text, claims and embeddings are never logged or put in exception
messages: only the exception type and SQLSTATE are, and psycopg errors are raised `from None` (their messages can
echo parameter values). psycopg_pool's own warnings are filtered to exception/connection type names.
"""

from __future__ import annotations

import atexit
import json
import logging
import threading
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout

from app.corpus.supabase import SupabaseAuthError, SupabaseRequestError, SupabaseUnreachable

PAGE_SIZE = 1000
UNREACHABLE = "Postgres corpus database unreachable — check DATABASE_URL and that the server is running"
AUTH = "Postgres corpus database rejected the login or the role lacks privileges: check DATABASE_URL"
DIAGNOSE_CONNECT_TIMEOUT_S = 5
_AUTH_SQLSTATES = frozenset({"28000", "28P01", "42501"})
_AUTH_HINTS = ("authentication failed", "pg_hba.conf", "role \"")  # libpq connect errors carry no SQLSTATE

# Named overrides of the search functions and their SQL types (also the whitelist of names interpolated into SQL).
_FUSED_OVERRIDES = {"k": "int", "candidates": "int", "per_doc": "int", "rrf_k": "int", "min_similarity": "float8"}
_MATCH_OVERRIDES = {**_FUSED_OVERRIDES, "cancer": "text"}

_CHECK_CONNECTION = ConnectionPool.check_connection  # drops connections the server or a proxy closed while idle
_shared_pools: dict[tuple, Any] = {}
_shared_lock = threading.Lock()


def close_shared_pools() -> None:
    """Closes the process-wide pools (registered with atexit, so their worker threads stop before shutdown)."""
    with _shared_lock:
        pools = list(_shared_pools.values())
        _shared_pools.clear()
    for pool in pools:
        pool.close()


atexit.register(close_shared_pools)


class _RedactPoolLog(logging.Filter):
    """psycopg_pool's own warnings put the error or the connection (host, port, user, database) in the message:
    keep only their type names."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                type(a).__name__ if isinstance(a, (BaseException, psycopg.BaseConnection)) else a for a in record.args
            )
        return True


logging.getLogger("psycopg.pool").addFilter(_RedactPoolLog())


def _vector_text(embedding: list[float]) -> str:
    return json.dumps([float(x) for x in embedding], separators=(",", ":"))


def _overrides(allowed: dict[str, str], overrides: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """`, name => %(name)s::type` for each override given and not None (the rest take the SQL defaults)."""
    unknown = sorted(set(overrides) - set(allowed))
    if unknown:
        raise ValueError(f"unknown search override(s): {len(unknown)}")
    given = {name: value for name, value in overrides.items() if value is not None}
    sql = "".join(f", {name} => %({name})s::{allowed[name]}" for name in allowed if name in given)
    return sql, given


def _is_auth_message(message: str) -> bool:
    m = message.lower()
    return any(h in m for h in _AUTH_HINTS)


def _mapped(e: psycopg.Error) -> Exception:
    state = getattr(e, "sqlstate", None)
    name = type(e).__name__
    if state in _AUTH_SQLSTATES:
        return SupabaseAuthError(f"{AUTH} ({name})")
    if isinstance(e, (psycopg.OperationalError, psycopg.InterfaceError)) and not state:
        return SupabaseUnreachable(f"{UNREACHABLE} ({name})")
    return SupabaseRequestError(f"Postgres query failed: {name} (SQLSTATE {state})", code=state)


class PostgresCorpus:
    def __init__(
        self,
        dsn: str,
        *,
        timeout_s: float = 120,
        pool_size: int = 8,
        page_size: int = PAGE_SIZE,
        shared: bool = False,
        pool: Any = None,
        owns_pool: bool = True,
        connect: Callable[..., Any] = psycopg.connect,
    ):
        """`pool`/`connect` are for tests. `shared`: use the process-wide pool for this DSN (not closed by close())."""
        self._dsn = dsn
        self._timeout_s = timeout_s
        self._pool_size = pool_size
        self._page_size = page_size
        self._shared = shared
        self._pool = pool
        self._owns_pool = owns_pool and not shared
        self._connect = connect
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return "PostgresCorpus()"

    def __enter__(self) -> PostgresCorpus:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self) -> None:
        if self._pool is not None and self._owns_pool:
            self._pool.close()

    # --- connections -------------------------------------------------------

    def _new_pool(self):
        timeout_ms = int(self._timeout_s * 1000)

        def configure(conn) -> None:
            conn.execute("set search_path = public, extensions")
            conn.execute(f"set statement_timeout = {timeout_ms}")

        return ConnectionPool(
            self._dsn,
            min_size=1,
            max_size=self._pool_size,
            kwargs={"autocommit": True, "row_factory": dict_row, "connect_timeout": 10},
            configure=configure,
            check=_CHECK_CONNECTION,
            name="corpus",
            open=True,
        )

    def _get_pool(self):
        if self._pool is not None:
            return self._pool
        with self._lock:
            if self._pool is None:
                if self._shared:
                    key = (self._dsn, self._timeout_s, self._pool_size)
                    with _shared_lock:
                        if key not in _shared_pools:
                            _shared_pools[key] = self._new_pool()
                        self._pool = _shared_pools[key]
                else:
                    self._pool = self._new_pool()
        return self._pool

    @contextmanager
    def _conn(self):
        try:
            with self._get_pool().connection(timeout=min(self._timeout_s, 30)) as conn:
                yield conn
        except (PoolTimeout, PoolClosed):
            raise self._diagnose() from None
        except psycopg.Error as e:
            raise _mapped(e) from None

    def _diagnose(self) -> Exception:
        """The pool gave no connection in time: one direct connect says whether the login is rejected."""
        try:
            conn = self._connect(self._dsn, connect_timeout=DIAGNOSE_CONNECT_TIMEOUT_S)
        except psycopg.Error as e:
            if getattr(e, "sqlstate", None) in _AUTH_SQLSTATES or _is_auth_message(str(e)):
                return SupabaseAuthError(AUTH)
            return SupabaseUnreachable(f"{UNREACHABLE} ({type(e).__name__})")
        conn.close()
        return SupabaseUnreachable(f"{UNREACHABLE} (no free connection in the pool)")

    def _rows(self, sql: str, params: Any = None) -> list[dict]:
        with self._conn() as conn:
            return conn.execute(sql, params).fetchall()

    # --- RPCs --------------------------------------------------------------

    def ingest_document(self, doc: dict, chunks: list[dict]) -> int:
        """Upserts the document and replaces all its chunks in one transaction. Returns the chunks written."""
        [row] = self._rows("select public.ingest_document(%s, %s) as n", (Jsonb(doc), Jsonb(chunks)))
        return int(row["n"])

    def corpus_stats(self) -> dict:
        [row] = self._rows("select public.corpus_stats() as stats")
        return row["stats"]

    def match_chunks(self, query_embedding: list[float], query_text: str, **overrides: Any) -> Any:
        """Hybrid search with Postgres full-text search (match_chunks); see SupabaseCorpus.match_chunks."""
        extra, given = _overrides(_MATCH_OVERRIDES, overrides)
        sql = (
            "select * from public.match_chunks(%(query_embedding)s::vector, %(query_text)s::text"
            f"{extra})"
        )
        return self._rows(sql, {"query_embedding": _vector_text(query_embedding), "query_text": query_text, **given})

    def match_chunks_fused(self, query_embedding: list[float], keyword_ids: list[int], **overrides: Any) -> Any:
        """Vector search + fusion with the backend's BM25 keyword ranks; see SupabaseCorpus.match_chunks_fused."""
        extra, given = _overrides(_FUSED_OVERRIDES, overrides)
        sql = (
            "select * from public.match_chunks_fused(%(query_embedding)s::vector, %(keyword_ids)s::bigint[]"
            f"{extra})"
        )
        params = {"query_embedding": _vector_text(query_embedding), "keyword_ids": [int(i) for i in keyword_ids]}
        return self._rows(sql, {**params, **given})

    # --- corpus_meta -------------------------------------------------------

    def read_meta(self) -> dict[str, Any]:
        return {row["key"]: row["value"] for row in self._rows("select key, value from public.corpus_meta")}

    def write_meta(self, values: dict[str, Any]) -> None:
        with self._conn() as conn, conn.transaction():
            for key, value in values.items():
                conn.execute(
                    "insert into public.corpus_meta (key, value) values (%s, %s) "
                    "on conflict (key) do update set value = excluded.value",
                    (key, Jsonb(value)),
                )

    # --- reads -------------------------------------------------------------

    def existing_hashes(self) -> dict[str, list[str]]:
        """doc_id -> its stored chunks' content_hash, in `ord` order."""
        out: dict[str, list[str]] = {}
        for row in self._rows("select doc_id, content_hash from public.chunks order by doc_id, ord"):
            out.setdefault(row["doc_id"], []).append(row["content_hash"])
        return out

    def document_ids(self) -> list[str]:
        return [row["id"] for row in self._rows("select id from public.documents order by id")]

    def chunk_keys(self) -> list[tuple[str, int]]:
        """Every stored (doc_id, ord), for duplicate and orphan checks."""
        return [(r["doc_id"], r["ord"]) for r in self._rows("select doc_id, ord from public.chunks order by doc_id, ord")]

    def chunk_texts(self):
        """Yields every chunk's {id, section, content, cancers}, by id, in keyset pages (no connection is held
        between pages)."""
        last = None
        while True:
            page = self._rows(
                "select id, section, content, cancers from public.chunks "
                "where (%(after)s::bigint is null or id > %(after)s::bigint) order by id limit %(limit)s",
                {"after": last, "limit": self._page_size},
            )
            if not page:
                return
            yield from page
            last = page[-1]["id"]

    def chunk_count_and_max_id(self) -> tuple[int, int | None]:
        [row] = self._rows("select count(*) as n, max(id) as max_id from public.chunks")
        return int(row["n"]), (int(row["max_id"]) if row["max_id"] is not None else None)

    # --- deletes -----------------------------------------------------------

    def delete_documents(self, ids: list[str]) -> None:
        """Their chunks go too (on delete cascade)."""
        for i in range(0, len(ids), 100):
            self._rows_none("delete from public.documents where id = any(%s)", (list(ids[i : i + 100]),))

    def delete_all(self) -> None:
        """For --rebuild: every document (chunks cascade) and corpus_meta, in one transaction."""
        with self._conn() as conn, conn.transaction():
            conn.execute("delete from public.chunks")
            conn.execute("delete from public.documents")
            conn.execute("delete from public.corpus_meta")

    def _rows_none(self, sql: str, params: Any = None) -> None:
        with self._conn() as conn:
            conn.execute(sql, params)
