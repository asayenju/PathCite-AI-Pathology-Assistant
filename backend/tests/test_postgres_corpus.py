"""PostgresCorpus (app/corpus/postgres.py) against a fake pool, and the store factory (app/corpus/store.py).

No database needed: the fake records every statement and its parameters and returns canned rows or raises psycopg
errors. The live check against a real database is tests/test_postgres_live.py (`pytest -m pg -s`)."""

from __future__ import annotations

import json
from contextlib import contextmanager

import httpx
import psycopg
import psycopg.errors
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout

from app.check.search import EvidenceSearch, SearchUnavailable, SearchUpstreamError
from app.config import Settings
from app.corpus.postgres import PostgresCorpus
from app.corpus.store import StoreNotConfigured, missing_store_settings, open_corpus_store
from app.corpus.supabase import (
    SupabaseAuthError,
    SupabaseCorpus,
    SupabaseError,
    SupabaseRequestError,
    SupabaseUnreachable,
)

DSN = "postgresql://pathcite:pw-do-not-leak@db.example:5432/pathcite"
SECRET = "pw-do-not-leak"
CLAIM = "Breslow thickness of 1.2 mm is a T2 melanoma"
VECTOR = [0.25, -0.5, 0.125]
ROW = {
    "chunk_id": 7,
    "doc_id": "nice:ng14",
    "section": "Staging",
    "content": "Breslow thickness ...",
    "trust": "high",
    "source": "nice",
    "title": "Melanoma",
    "url": "https://example.org/ng14",
    "year": 2022,
    "vector_rank": 1,
    "text_rank": None,
    "rrf_score": 0.016,
    "similarity": 0.71,
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    def __init__(self, pool):
        self.pool = pool

    def execute(self, sql, params=None):
        self.pool.calls.append((" ".join(sql.split()), params))
        result = self.pool.respond(sql, params)
        if isinstance(result, BaseException):
            raise result
        return FakeCursor(result)

    @contextmanager
    def transaction(self):
        self.pool.transactions += 1
        yield


class FakePool:
    """`respond(sql, params)` returns rows (a list of dicts) or an exception to raise."""

    def __init__(self, respond=lambda sql, params: [], *, getconn_error: BaseException | None = None):
        self.respond = respond
        self.getconn_error = getconn_error
        self.calls: list[tuple[str, object]] = []
        self.transactions = 0
        self.closed = False
        self.timeouts: list[float | None] = []

    @contextmanager
    def connection(self, timeout=None):
        self.timeouts.append(timeout)
        if self.getconn_error is not None:
            raise self.getconn_error
        yield FakeConn(self)

    def close(self):
        self.closed = True


def store(respond=lambda sql, params: [], **kw) -> tuple[PostgresCorpus, FakePool]:
    pool = FakePool(respond, getconn_error=kw.pop("getconn_error", None))
    return PostgresCorpus(DSN, pool=pool, **kw), pool


def no_secrets(text: str) -> None:
    for s in (SECRET, DSN, CLAIM, "0.25", "Breslow"):
        assert s not in text


# --- RPCs ------------------------------------------------------------------------------------------------------------


def test_match_chunks_fused_sends_vector_text_ids_and_only_given_overrides():
    s, pool = store(lambda sql, params: [dict(ROW)])
    rows = s.match_chunks_fused(VECTOR, [5, 3], k=4, per_doc=None, min_similarity=0.4)
    assert rows == [ROW]
    [(sql, params)] = pool.calls
    assert sql.startswith("select * from public.match_chunks_fused(")
    assert "%(query_embedding)s::vector" in sql and "%(keyword_ids)s::bigint[]" in sql
    assert "k => %(k)s::int" in sql and "min_similarity => %(min_similarity)s::float8" in sql
    assert "per_doc" not in sql and "candidates" not in sql and "rrf_k" not in sql
    assert params == {"query_embedding": "[0.25,-0.5,0.125]", "keyword_ids": [5, 3], "k": 4, "min_similarity": 0.4}


def test_match_chunks_fused_without_overrides_uses_sql_defaults():
    s, pool = store()
    assert s.match_chunks_fused(VECTOR, []) == []
    [(sql, params)] = pool.calls
    assert "=>" not in sql
    assert params == {"query_embedding": "[0.25,-0.5,0.125]", "keyword_ids": []}


def test_match_chunks_sends_text_and_cancer_override():
    s, pool = store(lambda sql, params: [dict(ROW)])
    s.match_chunks(VECTOR, "breslow", k=8, cancer="melanoma", rrf_k=None)
    [(sql, params)] = pool.calls
    assert sql.startswith("select * from public.match_chunks(")
    assert "%(query_text)s::text" in sql and "cancer => %(cancer)s::text" in sql and "k => %(k)s::int" in sql
    assert "rrf_k" not in sql
    assert params == {"query_embedding": "[0.25,-0.5,0.125]", "query_text": "breslow", "k": 8, "cancer": "melanoma"}


def test_unknown_override_is_refused_before_any_call():
    s, pool = store()
    with pytest.raises(ValueError):
        s.match_chunks_fused(VECTOR, [1], drop_table=1)
    with pytest.raises(ValueError):
        s.match_chunks(VECTOR, "x", **{"k); drop table chunks; --": 1})
    assert pool.calls == []


def test_ingest_document_passes_jsonb_and_returns_the_count():
    s, pool = store(lambda sql, params: [{"n": 2}])
    doc = {"id": "pubmed:1", "source": "pubmed"}
    chunks = [{"content": "a", "embedding": [0.1]}, {"content": "b", "embedding": [0.2]}]
    assert s.ingest_document(doc, chunks) == 2
    [(sql, params)] = pool.calls
    assert "public.ingest_document(%s, %s)" in sql
    assert all(isinstance(p, Jsonb) for p in params)
    assert params[0].obj == doc and params[1].obj == chunks


def test_corpus_stats_returns_the_jsonb_object():
    stats = {"rows": {"chunks": 3}, "total_bytes": 10}
    s, _ = store(lambda sql, params: [{"stats": stats}])
    assert s.corpus_stats() == stats


# --- corpus_meta and reads --------------------------------------------------------------------------------------------


def test_read_meta_and_write_meta():
    s, pool = store(lambda sql, params: [{"key": "dims", "value": 1536}, {"key": "embedding_model", "value": "m"}])
    assert s.read_meta() == {"dims": 1536, "embedding_model": "m"}
    pool.calls.clear()
    s.write_meta({"dims": 1536, "chunker_config_hash": "abc"})
    assert pool.transactions == 1
    assert len(pool.calls) == 2
    for sql, params in pool.calls:
        assert "insert into public.corpus_meta" in sql and "on conflict (key) do update" in sql
        assert isinstance(params[1], Jsonb)
    assert [(p[0], p[1].obj) for _, p in pool.calls] == [("dims", 1536), ("chunker_config_hash", "abc")]


def test_existing_hashes_document_ids_and_chunk_keys():
    def respond(sql, params):
        if "content_hash" in sql:
            return [{"doc_id": "a", "content_hash": "h1"}, {"doc_id": "a", "content_hash": "h2"},
                    {"doc_id": "b", "content_hash": "h3"}]  # fmt: skip
        if "from public.documents" in sql:
            return [{"id": "a"}, {"id": "b"}]
        return [{"doc_id": "a", "ord": 0}, {"doc_id": "a", "ord": 1}]

    s, pool = store(respond)
    assert s.existing_hashes() == {"a": ["h1", "h2"], "b": ["h3"]}
    assert "order by doc_id, ord" in pool.calls[-1][0]
    assert s.document_ids() == ["a", "b"]
    assert s.chunk_keys() == [("a", 0), ("a", 1)]


def test_chunk_texts_reads_keyset_pages():
    data = [{"id": i, "section": "s", "content": f"c{i}", "cancers": ["melanoma"]} for i in (2, 5, 9, 11, 12)]

    def respond(sql, params):
        after = params["after"]
        return [r for r in data if after is None or r["id"] > after][: params["limit"]]

    s, pool = store(respond, page_size=2)
    assert list(s.chunk_texts()) == data
    assert [p["after"] for _, p in pool.calls] == [None, 5, 11, 12]


def test_chunk_count_and_max_id():
    s, _ = store(lambda sql, params: [{"n": 9543, "max_id": 12050}])
    assert s.chunk_count_and_max_id() == (9543, 12050)
    s, _ = store(lambda sql, params: [{"n": 0, "max_id": None}])
    assert s.chunk_count_and_max_id() == (0, None)


# --- deletes ----------------------------------------------------------------------------------------------------------


def test_delete_documents_batches_ids_as_parameters():
    s, pool = store()
    ids = [f'doc"{i}' for i in range(150)]
    s.delete_documents(ids)
    assert [len(p[0]) for _, p in pool.calls] == [100, 50]
    assert all("delete from public.documents where id = any(%s)" in sql for sql, _ in pool.calls)
    s.delete_documents([])
    assert len(pool.calls) == 2


def test_delete_all_is_one_transaction():
    s, pool = store()
    s.delete_all()
    assert pool.transactions == 1
    assert [sql for sql, _ in pool.calls] == [
        "delete from public.chunks",
        "delete from public.documents",
        "delete from public.corpus_meta",
    ]


# --- errors -----------------------------------------------------------------------------------------------------------


def raising(exc):
    return lambda sql, params: exc


@pytest.mark.parametrize(
    "exc, cls, code",
    [
        (psycopg.errors.UndefinedFunction(f"function match_chunks_fused({CLAIM}) does not exist"),
         SupabaseRequestError, "42883"),
        (psycopg.errors.QueryCanceled(f"canceling statement due to statement timeout {CLAIM}"),
         SupabaseRequestError, "57014"),
        (psycopg.errors.InvalidTextRepresentation(f"invalid input syntax for type vector: {VECTOR}"),
         SupabaseRequestError, "22P02"),
        (psycopg.errors.InsufficientPrivilege("permission denied for table chunks"), SupabaseAuthError, None),
        (psycopg.OperationalError(f"server closed the connection unexpectedly {DSN}"), SupabaseUnreachable, None),
        (psycopg.InterfaceError(f"the connection is closed {DSN}"), SupabaseUnreachable, None),
    ],
)
def test_sql_errors_map_to_the_store_error_classes(exc, cls, code):
    s, _ = store(raising(exc))
    with pytest.raises(cls) as e:
        s.match_chunks_fused(VECTOR, [1])
    assert type(e.value) is cls or issubclass(type(e.value), cls)
    if code is not None:
        assert e.value.code == code
    no_secrets(str(e.value))
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_pool_timeout_with_a_reachable_database_is_unreachable_without_secrets():
    s, _ = store(getconn_error=PoolTimeout(f"couldn't get a connection after 10 sec {DSN}"),
                 connect=lambda dsn, **kw: _Closable())  # fmt: skip
    with pytest.raises(SupabaseUnreachable) as e:
        s.read_meta()
    no_secrets(str(e.value))


@pytest.mark.parametrize(
    "message, cls",
    [
        (f'FATAL:  password authentication failed for user "pathcite" {DSN}', SupabaseAuthError),
        ('FATAL:  role "nosuchuser" does not exist', SupabaseAuthError),
        ("FATAL:  no pg_hba.conf entry for host", SupabaseAuthError),
        (f"connection refused {DSN}", SupabaseUnreachable),
    ],
)
def test_pool_timeout_is_diagnosed_with_one_direct_connect(message, cls):
    def connect(dsn, **kw):
        assert dsn == DSN and kw.get("connect_timeout")
        raise psycopg.OperationalError(message)

    s, _ = store(getconn_error=PoolTimeout("timeout"), connect=connect)
    with pytest.raises(cls) as e:
        s.chunk_count_and_max_id()
    no_secrets(str(e.value))
    assert e.value.__cause__ is None


class _Closable:
    def close(self):
        pass


def test_errors_are_supabase_errors_so_existing_except_clauses_catch_them():
    s, _ = store(raising(psycopg.errors.QueryCanceled("x")))
    with pytest.raises(SupabaseError):
        s.read_meta()


def test_repr_and_close():
    s, pool = store()
    assert SECRET not in repr(s) and "db.example" not in repr(s)
    with s:
        pass
    assert pool.closed


def test_shared_pool_is_not_closed_by_close():
    pool = FakePool()
    s = PostgresCorpus(DSN, pool=pool, owns_pool=False)
    s.close()
    assert not pool.closed


def test_real_pool_is_lazy_and_configured(monkeypatch):
    """No connection is opened until the first query; the pool gets autocommit, dict rows, the statement timeout
    and the search_path."""
    created = {}

    class SpyPool:
        def __init__(self, conninfo, **kw):
            created.update(conninfo=conninfo, **kw)

        @contextmanager
        def connection(self, timeout=None):
            yield FakeConn(FakePool(lambda sql, params: [{"key": "dims", "value": 1536}]))

        def close(self):
            created["closed"] = True

    import app.corpus.postgres as pg

    monkeypatch.setattr(pg, "ConnectionPool", SpyPool)
    s = PostgresCorpus(DSN, timeout_s=12, pool_size=3)
    assert created == {}
    assert s.read_meta() == {"dims": 1536}
    assert created["conninfo"] == DSN and created["max_size"] == 3 and created["open"] is True
    assert created["kwargs"]["autocommit"] is True

    executed = []

    class ConfConn:
        def execute(self, sql, params=None):
            executed.append(" ".join(sql.split()))

    created["configure"](ConfConn())
    assert "set search_path = public, extensions" in executed
    assert "set statement_timeout = 12000" in executed
    s.close()
    assert created["closed"]


# --- EvidenceSearch on Postgres ---------------------------------------------------------------------------------------


def _embedder():
    class E:
        def embed(self, texts):
            return [VECTOR for _ in texts]

        def close(self):
            pass

    return E()


class _Index:
    def search(self, text, k, cancer):
        return [(7, 1.0)]


class _Provider:
    def __init__(self):
        self.disabled = None

    def get(self, store):
        return None if self.disabled else _Index()

    def disable(self, why):
        self.disabled = why


@pytest.mark.anyio
async def test_search_falls_back_to_match_chunks_when_the_fused_function_is_missing():
    def respond(sql, params):
        if "match_chunks_fused" in sql:
            return psycopg.errors.UndefinedFunction("function public.match_chunks_fused does not exist")
        return [dict(ROW)]

    s, pool = store(respond)
    provider = _Provider()
    search = EvidenceSearch(_embedder(), s, provider)
    [hit] = await search.search(CLAIM)
    assert hit.chunk_id == 7
    assert provider.disabled == "rpc_missing"
    assert "match_chunks(" in pool.calls[-1][0]


@pytest.mark.anyio
async def test_search_maps_a_statement_timeout_to_upstream_error():
    s, _ = store(raising(psycopg.errors.QueryCanceled("canceling statement due to statement timeout")))
    with pytest.raises(SearchUpstreamError) as e:
        await EvidenceSearch(_embedder(), s, _Provider()).search(CLAIM)
    no_secrets(str(e.value))


@pytest.mark.anyio
async def test_search_maps_a_rejected_login_to_unavailable():
    s, _ = store(raising(psycopg.errors.InsufficientPrivilege("permission denied")))
    with pytest.raises(SearchUnavailable) as e:
        await EvidenceSearch(_embedder(), s, None).search(CLAIM)
    assert "DATABASE_URL" in str(e.value)


# --- factory ----------------------------------------------------------------------------------------------------------


def settings(**overrides) -> Settings:
    values = dict(database_url=None, supabase_url=None, supabase_secret_key=None, _env_file=None)
    values.update(overrides)
    return Settings(**values)


def test_factory_prefers_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    s = settings(database_url=DSN, supabase_url="https://x.supabase.co", supabase_secret_key="sb_secret_x")
    assert missing_store_settings(s) == []
    store_ = open_corpus_store(s, timeout_s=9, supabase_transport=httpx.MockTransport(lambda r: None))
    try:
        assert isinstance(store_, PostgresCorpus)
        assert store_._timeout_s == 9
    finally:
        store_.close()


def test_factory_reads_database_url_from_the_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", DSN)
    s = Settings(_env_file=None)
    assert s.database_url is not None and s.database_url.get_secret_value() == DSN
    assert SECRET not in repr(s)


def test_factory_falls_back_to_supabase_with_its_transport():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json=[{"key": "dims", "value": 1536}])

    s = settings(database_url="  ", supabase_url="https://x.supabase.co", supabase_secret_key="sb_secret_x")
    with open_corpus_store(s, supabase_transport=httpx.MockTransport(handler), sleep=lambda _: None) as store_:
        assert isinstance(store_, SupabaseCorpus)
        assert store_.read_meta() == {"dims": 1536}
    assert seen == ["/rest/v1/corpus_meta"]


@pytest.mark.parametrize(
    "overrides, missing",
    [
        ({}, ["SUPABASE_URL", "SUPABASE_SECRET_KEY"]),
        ({"supabase_url": "https://x.supabase.co"}, ["SUPABASE_SECRET_KEY"]),
        ({"supabase_secret_key": " "}, ["SUPABASE_URL", "SUPABASE_SECRET_KEY"]),
    ],
)
def test_factory_names_the_missing_variables(overrides, missing):
    s = settings(**overrides)
    assert missing_store_settings(s) == missing
    with pytest.raises(StoreNotConfigured) as e:
        open_corpus_store(s)
    assert e.value.missing == missing
    assert "DATABASE_URL" in str(e.value) and all(name in str(e.value) for name in missing)


def test_evidence_search_from_settings_uses_postgres_and_a_shared_pool(monkeypatch):
    import app.corpus.store as store_mod

    made = []

    class SpyCorpus:
        def __init__(self, dsn, **kw):
            made.append((dsn, kw))

        def close(self):
            pass

    monkeypatch.setattr(store_mod, "PostgresCorpus", SpyCorpus)
    s = settings(database_url=DSN, OPEN_AI_VECTOR_KEY="sk-test")
    with EvidenceSearch.from_settings(s):
        pass
    [(dsn, kw)] = made
    assert dsn == DSN and kw.get("shared") is True


def test_evidence_search_from_settings_without_any_store_mentions_both_options():
    s = settings(OPEN_AI_VECTOR_KEY="sk-test")
    with pytest.raises(SearchUnavailable) as e:
        EvidenceSearch.from_settings(s)
    assert "DATABASE_URL" in str(e.value) and "SUPABASE_URL" in str(e.value)


def test_no_secret_in_the_settings_json():
    s = settings(database_url=DSN)
    assert SECRET not in json.dumps(s.model_dump(mode="json"))


# --- callers ----------------------------------------------------------------------------------------------------------


def test_ingest_cli_uses_postgres_when_database_url_is_set(tmp_path, monkeypatch):
    from app.corpus import cli

    monkeypatch.delenv("DATABASE_URL", raising=False)
    env = tmp_path / ".env"
    env.write_text(f"DATABASE_URL={DSN}\nOPEN_AI_VECTOR_KEY=sk-test\n")
    embedder, store_ = cli._clients(env, None, None, {})
    with embedder, store_:
        assert isinstance(store_, PostgresCorpus)


def test_ingest_cli_without_a_store_names_both_options(tmp_path, monkeypatch):
    from app.corpus import cli

    monkeypatch.delenv("DATABASE_URL", raising=False)
    env = tmp_path / ".env"
    env.write_text("OPEN_AI_VECTOR_KEY=sk-test\n")
    with pytest.raises(cli._ConfigError) as e:
        cli._clients(env, None, None, {})
    assert "SUPABASE_URL" in str(e.value) and "DATABASE_URL" in str(e.value)


def test_build_bm25_script_reads_from_postgres(tmp_path, monkeypatch, capsys):
    import importlib.util
    from pathlib import Path

    import app.corpus.store as store_mod

    meta = {"chunker_config_hash": "c", "quality_filter_hash": "q"}
    data = [{"id": i, "section": "Staging", "content": f"Breslow thickness {i}", "cancers": ["melanoma"]}
            for i in (1, 2, 3)]  # fmt: skip

    def respond(sql, params):
        if "corpus_meta" in sql:
            return [{"key": k, "value": v} for k, v in meta.items()]
        if "count(*)" in sql:
            return [{"n": 3, "max_id": 3}]
        assert sql.startswith("select id, section, content, cancers")  # read-only
        return [r for r in data if params["after"] is None or r["id"] > params["after"]][: params["limit"]]

    pool = FakePool(respond)
    monkeypatch.setattr(store_mod, "PostgresCorpus", lambda dsn, **kw: PostgresCorpus(dsn, pool=pool))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    env = tmp_path / ".env"
    env.write_text(f"DATABASE_URL={DSN}\n")
    path = Path(__file__).resolve().parents[1] / "scripts" / "build_bm25_index.py"
    spec = importlib.util.spec_from_file_location("build_bm25_index_pg", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    out = tmp_path / "bm25"
    assert script.main(["--env", str(env), "--out", str(out)]) == 0
    printed = capsys.readouterr()
    assert "3 chunks" in printed.out
    no_secrets(printed.out + printed.err)


def test_shared_pools_are_reused_and_closed_at_exit(monkeypatch):
    import app.corpus.postgres as pg

    made = []

    class SpyPool:
        def __init__(self, conninfo, **kw):
            self.closed = False
            made.append(self)

        @contextmanager
        def connection(self, timeout=None):
            yield FakeConn(FakePool(lambda sql, params: []))

        def close(self):
            self.closed = True

    monkeypatch.setattr(pg, "ConnectionPool", SpyPool)
    monkeypatch.setattr(pg, "_shared_pools", {})
    for _ in range(3):
        with PostgresCorpus(DSN, shared=True, timeout_s=30) as s:
            s.read_meta()
    assert len(made) == 1 and not made[0].closed
    pg.close_shared_pools()
    assert made[0].closed and pg._shared_pools == {}


def test_pool_warnings_show_only_exception_types(caplog):
    import logging

    import app.corpus.postgres  # noqa: F401 - installs the filter

    log = logging.getLogger("psycopg.pool")
    with caplog.at_level(logging.WARNING, logger="psycopg.pool"):
        log.warning("error connecting in %r: %s", "corpus", psycopg.OperationalError(f"failed for {DSN} db.example"))
    assert "error connecting in 'corpus': OperationalError" in caplog.text
    assert "db.example" not in caplog.text and SECRET not in caplog.text
