-- Half-precision HNSW index for the vector search (docs/PRD-rag-checker.md, "v5 halfvec index").
--
-- Run once in the Supabase SQL editor after 20261128010000_match_chunks_bm25.sql. Safe to run again. Needs pgvector
-- 0.7+ for halfvec (Supabase ships newer).
--
-- Why: the full-precision HNSW index (chunks_embedding_hnsw, vector_cosine_ops) was 85 MB for 9,543 chunks, more than
-- the free tier's shared_buffers, so graph hops read from disk and used up the disk IO budget (statement timeouts).
-- Indexing the embeddings cast to halfvec (16-bit floats) halves the index (~43 MB) with practically the same recall.
-- The stored column stays vector(1536); only the index is half precision.
--
-- The index is on an expression, so a query only uses it when its ORDER BY is the same expression:
--   order by c.embedding::halfvec(1536) <=> query_embedding::halfvec(1536)
-- Both search functions are recreated with exactly that in the vector list (otherwise identical to
-- 20261128010000_match_chunks_bm25.sql and 20261128000000_match_chunks_filter.sql). The similarity floor and the
-- returned similarity are still computed in full precision. Then the old index is dropped.
--
-- To check: run a function body with a real embedding under EXPLAIN (ANALYZE, BUFFERS) and look for
-- "Index Scan using chunks_embedding_hnsw_half" (a Seq Scan means the cast doesn't match the index).

set search_path = public, extensions;

create index if not exists chunks_embedding_hnsw_half
  on public.chunks using hnsw ((embedding::halfvec(1536)) halfvec_cosine_ops);

-- Same signatures as before, so create or replace keeps the grants; they're repeated below anyway.

create or replace function public.match_chunks_fused(
  query_embedding vector(1536),
  keyword_ids     bigint[],
  k               int default 8,
  candidates      int default 40,
  per_doc         int default 2,
  rrf_k           int default 60,
  min_similarity  float8 default 0.35
)
returns table (
  chunk_id    bigint,
  doc_id      text,
  section     text,
  content     text,
  trust       text,
  source      text,
  title       text,
  url         text,
  year        int,
  vector_rank int,
  text_rank   int,
  rrf_score   float8,
  similarity  float8
)
language sql
stable
security definer
set search_path = public, extensions
as $$
  with vec as (
    -- Order + limit in the inner query so the HNSW index is used; rank afterwards.
    select s.id, s.dist, row_number() over (order by s.dist)::int as r
    from (
      select c.id, c.embedding::halfvec(1536) <=> query_embedding::halfvec(1536) as dist
      from public.chunks c
      order by c.embedding::halfvec(1536) <=> query_embedding::halfvec(1536)
      limit candidates
    ) s
  ),
  kw as (
    -- The backend's BM25 ranking: position in the array.
    select u.id, min(u.pos)::int as r
    from unnest(coalesce(keyword_ids, '{}'::bigint[])) with ordinality as u(id, pos)
    where u.pos <= candidates and u.id is not null
    group by u.id
  ),
  fused as (
    select
      coalesce(vec.id, kw.id) as id,
      vec.r as vector_rank,
      kw.r  as text_rank,
      coalesce(1.0 / (rrf_k + vec.r), 0) + coalesce(1.0 / (rrf_k + kw.r), 0) as score
    from vec full outer join kw on kw.id = vec.id
  ),
  ranked as (
    select
      f.*, c.doc_id,
      row_number() over (partition by c.doc_id order by f.score desc, f.id) as nth_in_doc
    from fused f
    join public.chunks c on c.id = f.id
    where 1 - (c.embedding <=> query_embedding) >= min_similarity
  )
  select
    c.id, c.doc_id, c.section, c.content, c.trust, c.source, d.title, d.url, d.year,
    r.vector_rank, r.text_rank, r.score::float8,
    (1 - (c.embedding <=> query_embedding))::float8
  from ranked r
  join public.chunks c on c.id = r.id
  join public.documents d on d.id = c.doc_id
  where r.nth_in_doc <= per_doc
  order by r.score desc, c.id
  limit k;
$$;

create or replace function public.match_chunks(
  query_embedding vector(1536),
  query_text      text,
  k               int default 8,
  candidates      int default 40,
  per_doc         int default 2,
  rrf_k           int default 60,
  min_similarity  float8 default 0.35,
  cancer          text default null
)
returns table (
  chunk_id    bigint,
  doc_id      text,
  section     text,
  content     text,
  trust       text,
  source      text,
  title       text,
  url         text,
  year        int,
  vector_rank int,
  text_rank   int,
  rrf_score   float8,
  similarity  float8
)
language sql
stable
security definer
set search_path = public, extensions
as $$
  with q as (
    -- Lexemes of the query text, OR-ed. Casting text to tsquery keeps the already-stemmed lexemes as they are.
    select (
      select string_agg(quote_literal(l), ' | ')
      from unnest(tsvector_to_array(to_tsvector('english', coalesce(query_text, '')))) as l
    )::tsquery as tsq
  ),
  vec as (
    -- Order + limit in the inner query so the HNSW index is used; rank afterwards. Not filtered by cancer.
    select s.id, s.dist, row_number() over (order by s.dist)::int as r
    from (
      select c.id, c.embedding::halfvec(1536) <=> query_embedding::halfvec(1536) as dist
      from public.chunks c
      order by c.embedding::halfvec(1536) <=> query_embedding::halfvec(1536)
      limit candidates
    ) s
  ),
  kw as (
    select s.id, row_number() over (order by s.rank desc, s.id)::int as r
    from (
      select c.id, ts_rank_cd(c.fts, q.tsq, 1) as rank
      from public.chunks c, q
      where q.tsq is not null
        and c.fts @@ q.tsq
        and (cancer is null or c.cancers @> array[cancer])
      order by rank desc, c.id
      limit candidates
    ) s
  ),
  fused as (
    select
      coalesce(vec.id, kw.id) as id,
      vec.r as vector_rank,
      kw.r  as text_rank,
      coalesce(1.0 / (rrf_k + vec.r), 0) + coalesce(1.0 / (rrf_k + kw.r), 0) as score
    from vec full outer join kw on kw.id = vec.id
  ),
  ranked as (
    select
      f.*, c.doc_id,
      row_number() over (partition by c.doc_id order by f.score desc, f.id) as nth_in_doc
    from fused f
    join public.chunks c on c.id = f.id
    where 1 - (c.embedding <=> query_embedding) >= min_similarity
  )
  select
    c.id, c.doc_id, c.section, c.content, c.trust, c.source, d.title, d.url, d.year,
    r.vector_rank, r.text_rank, r.score::float8,
    (1 - (c.embedding <=> query_embedding))::float8
  from ranked r
  join public.chunks c on c.id = r.id
  join public.documents d on d.id = c.doc_id
  where r.nth_in_doc <= per_doc
  order by r.score desc, c.id
  limit k;
$$;

revoke execute on function public.match_chunks_fused(vector, bigint[], int, int, int, int, float8) from public, anon, authenticated;
grant execute on function public.match_chunks_fused(vector, bigint[], int, int, int, int, float8) to service_role;
revoke execute on function public.match_chunks(vector, text, int, int, int, int, float8, text) from public, anon, authenticated;
grant execute on function public.match_chunks(vector, text, int, int, int, int, float8, text) to service_role;

-- Only after both functions use the halfvec index.
drop index if exists public.chunks_embedding_hnsw;

analyze public.chunks;

notify pgrst, 'reload schema';
