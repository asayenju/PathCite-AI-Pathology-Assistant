"""Offline checks on the halfvec index migration (the vector index is half precision so it fits in the free tier's
memory). The SQL can't run in CI, so these parse the file text, like test_match_chunks_bm25_migration.py."""

import re
from pathlib import Path

import pytest

MIGRATIONS = Path(__file__).resolve().parents[2] / "supabase" / "migrations"
MIGRATION = MIGRATIONS / "20261128020000_halfvec_index.sql"
HALF_ORDER = "order by c.embedding::halfvec(1536) <=> query_embedding::halfvec(1536)"
FUNCTIONS = {
    "match_chunks_fused": "vector, bigint[], int, int, int, int, float8",
    "match_chunks": "vector, text, int, int, int, int, float8, text",
}


def _strip_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


@pytest.fixture(scope="module")
def raw() -> str:
    assert MIGRATION.exists(), f"missing {MIGRATION}"
    return MIGRATION.read_text()


@pytest.fixture(scope="module")
def sql(raw) -> str:
    return re.sub(r"\s+", " ", _strip_comments(raw)).lower()


def _function(sql: str, name: str) -> str:
    start = sql.index(f"create or replace function public.{name}(")
    return sql[start : sql.index("$$;", start)]


def test_is_the_latest_migration():
    names = sorted(p.name for p in MIGRATIONS.glob("*.sql"))
    assert names[-1] == MIGRATION.name
    assert "20261128010000_match_chunks_bm25.sql" in names


def test_header_explains_why(raw):
    head = raw.lower()[:2500]
    assert raw.startswith("--")
    assert "halfvec" in head and "85 mb" in head and "explain" in head


def test_creates_the_halfvec_index(sql):
    assert (
        "create index if not exists chunks_embedding_hnsw_half on public.chunks "
        "using hnsw ((embedding::halfvec(1536)) halfvec_cosine_ops);" in sql
    )


@pytest.mark.parametrize("name", FUNCTIONS)
def test_vector_list_uses_the_index_expression(sql, name):
    body = _function(sql, name)
    vec = body[body.index("vec as (") : body.index("kw as (")]
    assert HALF_ORDER in vec and "limit candidates" in vec
    # Floor and returned similarity stay full precision.
    assert "1 - (c.embedding <=> query_embedding) >= min_similarity" in body
    assert "(1 - (c.embedding <=> query_embedding))::float8" in body


def test_function_bodies_otherwise_match_the_previous_migrations(raw):
    old = {
        "match_chunks_fused": (MIGRATIONS / "20261128010000_match_chunks_bm25.sql").read_text(),
        "match_chunks": (MIGRATIONS / "20261128000000_match_chunks_filter.sql").read_text(),
    }
    cast = "::halfvec(1536)"
    for name, src in old.items():
        assert _function(raw.lower(), name).replace(cast, "") == _function(src.lower(), name)


def test_old_index_dropped_after_functions_replaced(sql):
    drop = sql.index("drop index if exists public.chunks_embedding_hnsw;")
    assert all(sql.index(f"create or replace function public.{n}(") < drop for n in FUNCTIONS)
    assert sql.index("create index if not exists chunks_embedding_hnsw_half") < drop


def test_no_bare_drop_and_idempotent_creates(sql):
    assert not re.search(r"\bdrop (table|index|function|policy|trigger) (?!if exists)", sql)
    for m in re.finditer(r"\bcreate ", sql):
        rest = sql[m.end() :]
        assert rest.startswith("or replace") or rest.startswith("index if not exists"), sql[m.start() : m.start() + 60]


@pytest.mark.parametrize("name,sig", FUNCTIONS.items())
def test_locked_down(sql, name, sig):
    header = _function(sql, name)
    header = header[: header.index(" as $$")]
    assert "security definer" in header and "stable" in header
    assert "set search_path = public, extensions" in header
    assert f"revoke execute on function public.{name}({sig}) from public, anon, authenticated;" in sql
    assert f"grant execute on function public.{name}({sig}) to service_role;" in sql
    assert "notify pgrst, 'reload schema';" in sql
