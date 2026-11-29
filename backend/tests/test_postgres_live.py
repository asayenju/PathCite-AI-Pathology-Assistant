"""Opt-in live check of the direct Postgres corpus store (app/corpus/postgres.py): `pytest -m pg -s`.

Needs DATABASE_URL (environment or the repo-root .env) pointing at a loaded corpus. Read-only: corpus_meta, the chunk
count and one match_chunks_fused call with a stored chunk's own embedding, which must rank that chunk first.
EXPECT_CHUNKS / EXPECT_MAX_ID, when set, pin the corpus size (9543 / 12050 for the corpus as of 2026-11-28).
"""

from __future__ import annotations

import json
import os
import time

import pytest

from app.config import Settings
from app.corpus.postgres import PostgresCorpus
from app.corpus.store import database_url

pytestmark = pytest.mark.pg


def test_live_postgres_store():
    dsn = database_url(Settings())
    if not dsn:
        pytest.skip("DATABASE_URL is not set")
    with PostgresCorpus(dsn, timeout_s=30) as store:
        meta = store.read_meta()
        assert meta.get("embedding_model") and meta.get("dims") == 1536
        n, max_id = store.chunk_count_and_max_id()
        print(f"\ncorpus_meta keys: {sorted(meta)}; chunks {n:,}, max id {max_id}")
        assert n > 0 and max_id is not None
        if os.environ.get("EXPECT_CHUNKS"):
            assert n == int(os.environ["EXPECT_CHUNKS"])
        if os.environ.get("EXPECT_MAX_ID"):
            assert max_id == int(os.environ["EXPECT_MAX_ID"])

        # A stored chunk's own embedding, read as pgvector text, must find that chunk first.
        with store._conn() as conn:
            row = conn.execute(
                "select id, embedding::text as e from public.chunks order by id limit 1 offset 100"
            ).fetchone()
        chunk_id, vector = row["id"], json.loads(row["e"])
        assert len(vector) == 1536
        t0 = time.perf_counter()
        rows = store.match_chunks_fused(vector, [chunk_id], k=8)
        ms = (time.perf_counter() - t0) * 1000
        print(f"match_chunks_fused: {len(rows)} rows in {ms:.0f} ms; top chunk {rows[0]['chunk_id']} "
              f"(similarity {rows[0]['similarity']:.4f}, vector rank {rows[0]['vector_rank']}, "
              f"text rank {rows[0]['text_rank']})")  # fmt: skip
        assert rows[0]["chunk_id"] == chunk_id
        assert rows[0]["similarity"] == pytest.approx(1.0, abs=1e-3)
        assert isinstance(rows[0]["rrf_score"], float) and isinstance(rows[0]["year"], (int, type(None)))
