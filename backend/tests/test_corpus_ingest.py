"""Ingest CLI (issue #45): guards, resume, per-document failures, --rebuild, --limit, the PostgREST client and the
report, against httpx.MockTransport fakes of OpenAI and PostgREST. No network."""

import json
import logging
from urllib.parse import parse_qs

import httpx
import pytest

from app.corpus import cli
from app.corpus.config import ChunkerConfig
from app.corpus.local_embedder import HashingEmbedder
from app.corpus.plan import load_or_build_plan
from app.corpus.quality import QualityFilterConfig
from app.corpus.supabase import SupabaseAuthError, SupabaseCorpus, SupabaseUnreachable

from .test_corpus_documents import abstract, guideline, write_corpus
from .test_corpus_embed import ok as openai_ok

OPENAI_KEY = "sk-openai-test-key-do-not-leak"
SB_KEY = "sb_secret_test-key-do-not-leak"
SB_URL = "https://fake-project.supabase.co"
CFG = ChunkerConfig()
GOOD_META = {"embedding_model": "text-embedding-3-small", "dims": 1536, "chunker_config_hash": CFG.config_hash()}
QF_HASH = QualityFilterConfig().filter_hash()


class FakePostgREST:
    """In-memory documents/chunks/corpus_meta behind the routes SupabaseCorpus uses. `max_rows` mimics the server
    cap; `fail_docs` makes ingest_document return 400 for those ids."""

    def __init__(self, *, max_rows: int = 1000, fail_docs=(), meta=None):
        self.documents: dict[str, dict] = {}
        self.chunks: dict[str, list[dict]] = {}
        self.meta: dict = dict(meta or {})
        self.max_rows = max_rows
        self.fail_docs = set(fail_docs)
        self.ingested: list[str] = []
        self.requests: list[httpx.Request] = []
        self.next_id = 1  # chunks.id is an identity column: a rewritten chunk gets a new id

    def _ids(self, n: int) -> list[int]:
        out = list(range(self.next_id, self.next_id + n))
        self.next_id += n
        return out

    def put(self, doc_id: str, hashes: list[str]) -> None:
        self.documents[doc_id] = {"id": doc_id}
        self.chunks[doc_id] = [{"id": cid, "doc_id": doc_id, "ord": i, "content_hash": h, "section": "",
                                "content": "stored", "cancers": []}
                               for cid, (i, h) in zip(self._ids(len(hashes)), enumerate(hashes))]  # fmt: skip

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["apikey"] == SB_KEY and "authorization" not in request.headers
        path = request.url.path.removeprefix("/rest/v1")
        q = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        m = request.method
        if m == "POST" and path == "/rpc/ingest_document":
            body = json.loads(request.content)
            doc, chunks = body["doc"], body["chunks"]
            if doc["id"] in self.fail_docs:
                return httpx.Response(400, json={"code": "22000", "message": "expected 1536 dimensions, not 3"})
            assert all(len(c["embedding"]) == 1536 for c in chunks)
            self.documents[doc["id"]] = doc
            self.chunks[doc["id"]] = [{"id": cid, "doc_id": doc["id"], "cancers": doc.get("cancers") or [], **c}
                                      for cid, c in zip(self._ids(len(chunks)), chunks)]  # fmt: skip
            self.ingested.append(doc["id"])
            return httpx.Response(200, json=len(chunks))
        if m == "POST" and path == "/rpc/corpus_stats":
            n = sum(len(v) for v in self.chunks.values())
            return httpx.Response(200, json={"rows": {"documents": len(self.documents), "chunks": n,
                                                      "corpus_meta": len(self.meta)},
                                             "total_bytes": 12345, "total_pretty": "12 kB"})  # fmt: skip
        if m == "GET" and path == "/corpus_meta":
            return httpx.Response(200, json=[{"key": k, "value": v} for k, v in self.meta.items()])
        if m == "POST" and path == "/corpus_meta":
            assert "merge-duplicates" in request.headers["prefer"]
            self.meta.update({r["key"]: r["value"] for r in json.loads(request.content)})
            return httpx.Response(201)
        if m == "GET" and path == "/chunks" and q.get("order") == "id.desc":  # BM25 fingerprint: count + max id
            assert "count=exact" in request.headers["prefer"]
            ids = sorted(r["id"] for rows in self.chunks.values() for r in rows)
            n = len(ids)
            return httpx.Response(200, json=[{"id": ids[-1]}] if ids else [],
                                  headers={"content-range": f"0-0/{n}" if n else "*/0"})  # fmt: skip
        if m == "GET" and path == "/chunks" and q.get("order") == "id.asc":  # BM25 build: keyset pages
            self.bm25_reads = getattr(self, "bm25_reads", 0) + 1
            after = int(q["id"].removeprefix("gt.")) if "id" in q else 0
            rows = sorted((r for rs in self.chunks.values() for r in rs), key=lambda r: r["id"])
            page = [r for r in rows if r["id"] > after][: min(int(q["limit"]), self.max_rows)]
            cols = q["select"].split(",")
            return httpx.Response(200, json=[{c: r[c] for c in cols} for r in page])
        if m == "GET" and path in ("/chunks", "/documents"):
            if path == "/chunks":
                rows = [r for d in sorted(self.chunks) for r in sorted(self.chunks[d], key=lambda r: r["ord"])]
                assert q["order"] == "doc_id.asc,ord.asc"
            else:
                rows = [{"id": d} for d in sorted(self.documents)]
            offset, limit = int(q.get("offset", 0)), min(int(q.get("limit", 10**9)), self.max_rows)
            cols = q["select"].split(",")
            return httpx.Response(200, json=[{c: r[c] for c in cols} for r in rows[offset : offset + limit]])
        if m == "DELETE":
            assert q, "PostgREST refuses an unfiltered delete"
            if path == "/documents":
                if q["id"].startswith("in."):
                    ids = [s.strip('"') for s in q["id"][4:-1].split(",")]
                else:
                    ids = list(self.documents)
                for d in ids:
                    self.documents.pop(d, None)
                    self.chunks.pop(d, None)
            elif path == "/chunks":
                self.chunks.clear()
            elif path == "/corpus_meta":
                self.meta.clear()
            return httpx.Response(204)
        return httpx.Response(404, json={"code": "PGRST", "message": f"no route {m} {path}"})


class FakeOpenAI:
    def __init__(self):
        self.inputs: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {OPENAI_KEY}"
        body = json.loads(request.content)
        self.inputs.extend(body["input"])
        return openai_ok(request, body)


DOCS = [
    guideline("nice:a", text="# Staging\nOffer sentinel lymph node biopsy to people with stage IB melanoma after "
                             "a discussion of the benefits and risks.\n# Follow-up\nOffer follow-up every 3 months "
                             "for the first 3 years to people who had stage IIC melanoma."),  # fmt: skip
    guideline("wikidoc:b", source="wikidoc", text="Colorectal cancer screening with colonoscopy every 10 years is "
                                                    "recommended for average-risk adults from age 45."),  # fmt: skip
    abstract("123", text="BACKGROUND: Breast cancer screening with mammography reduces mortality in women aged 50 "
                         "to 69. CONCLUSIONS: Biennial screening is recommended in this group."),  # fmt: skip
]


@pytest.fixture
def corpus(tmp_path):
    """A corpus with a cached plan (breakpoints from the offline embedder under the OpenAI id, so no API calls)."""
    d = write_corpus(tmp_path / "corpus", DOCS[:2], DOCS[2:])
    plan, _ = load_or_build_plan(d, HashingEmbedder(), embedder_id=cli.EMBEDDER_ID, config=CFG, rechunk=False)
    env = tmp_path / ".env"
    env.write_text(f"SUPABASE_URL={SB_URL}\nSUPABASE_SECRET_KEY={SB_KEY}\nOPEN_AI_VECTOR_KEY={OPENAI_KEY}\n")
    return d, env, plan


@pytest.fixture(autouse=True)
def bm25_dir(tmp_path, monkeypatch):
    """Every CLI run here rebuilds its BM25 index into tmp, never backend/.cache."""
    d = tmp_path / "bm25"
    monkeypatch.setattr(cli, "DEFAULT_BM25_DIR", d)
    return d


def hashes(plan, doc_id):
    return [c.content_hash for c in sorted(plan.chunks, key=lambda c: c.ord) if c.doc_id == doc_id]


def run(corpus, sb, oa, *extra):
    d, env, _ = corpus
    return cli.main(["--corpus-dir", str(d), "--env", str(env), *extra],
                    openai_transport=httpx.MockTransport(oa), supabase_transport=httpx.MockTransport(sb),
                    sleep=lambda s: None)  # fmt: skip


def test_first_run_ingests_every_document_and_writes_the_locks(corpus, capsys):
    _, _, plan = corpus
    sb, oa = FakePostgREST(), FakeOpenAI()
    assert run(corpus, sb, oa) == 0
    assert sb.meta == {**GOOD_META, "quality_filter_hash": QF_HASH}
    assert set(sb.ingested) == {"nice:a", "wikidoc:b", "pubmed:123"}
    assert len(oa.inputs) == len(plan.chunks)
    assert sorted(oa.inputs) == sorted(c.embed_text for c in plan.chunks)
    for doc_id in sb.ingested:
        assert [c["content_hash"] for c in sb.chunks[doc_id]] == hashes(plan, doc_id)
    doc = sb.documents["pubmed:123"]
    assert doc["url"] == "https://pubmed.ncbi.nlm.nih.gov/123/" and doc["trust"] == "medium" and doc["year"] == 2023
    assert set(doc) == {"id", "source", "trust", "title", "url", "pmid", "journal", "year", "pub_types", "cancers"}
    out = capsys.readouterr().out
    assert "3 planned: 0 skipped (unchanged), 3 written, 0 failed" in out
    assert "melanoma" in out and "breast" in out and "wikidoc (low)" in out and "pubmed (medium)" in out
    assert "corpus_stats()     documents 3" in out and "12 kB" in out
    assert "actual cost $0.0000" in out


def test_second_run_embeds_nothing(corpus, capsys):
    sb, oa = FakePostgREST(), FakeOpenAI()
    assert run(corpus, sb, oa) == 0
    capsys.readouterr()
    oa2 = FakeOpenAI()
    assert run(corpus, sb, oa2) == 0
    assert oa2.inputs == []
    out = capsys.readouterr().out
    assert "3 skipped (unchanged), 0 written" in out and "Chunks written     0" in out
    assert "Tokens embedded    0 this run" in out


def test_resume_skips_unchanged_documents_and_rewrites_changed_ones(corpus, capsys):
    _, _, plan = corpus
    sb = FakePostgREST(meta=GOOD_META)
    sb.put("nice:a", hashes(plan, "nice:a"))  # unchanged
    sb.put("wikidoc:b", ["stale-hash"])  # changed
    oa = FakeOpenAI()
    assert run(corpus, sb, oa) == 0
    assert sorted(sb.ingested) == ["pubmed:123", "wikidoc:b"]
    assert len(oa.inputs) == len(plan.chunks) - len(hashes(plan, "nice:a"))
    assert "1 skipped (unchanged), 2 written" in capsys.readouterr().out


def test_a_failing_document_is_reported_and_the_others_continue(corpus, capsys):
    sb, oa = FakePostgREST(fail_docs={"nice:a"}), FakeOpenAI()
    assert run(corpus, sb, oa) == 1
    assert sorted(sb.ingested) == ["pubmed:123", "wikidoc:b"]
    out = capsys.readouterr().out
    assert "2 written, 1 failed" in out
    assert "FAILED             nice:a: POST /rpc/ingest_document failed: HTTP 400 22000" in out
    # Next run retries only the failed document.
    sb.fail_docs.clear()
    oa2 = FakeOpenAI()
    assert run(corpus, sb, oa2) == 0
    assert sb.ingested[-1] == "nice:a" and len(sb.ingested) == 3


@pytest.mark.parametrize("key", ["embedding_model", "dims", "chunker_config_hash"])
def test_guard_refuses_a_model_or_config_mismatch(corpus, capsys, key):
    sb = FakePostgREST(meta={**GOOD_META, key: "something-else"})
    sb.put("nice:a", ["old"])
    oa = FakeOpenAI()
    assert run(corpus, sb, oa) == 2
    assert oa.inputs == [] and sb.ingested == []
    err = capsys.readouterr().err
    assert "Refused" in err and key in err and "--rebuild" in err


def test_guard_refuses_documents_without_locks(corpus, capsys):
    sb = FakePostgREST()
    sb.put("nice:a", ["old"])
    assert run(corpus, sb, FakeOpenAI()) == 2
    assert "no corpus_meta locks" in capsys.readouterr().err


def test_rebuild_clears_everything_then_ingests(corpus, capsys):
    sb = FakePostgREST(meta={**GOOD_META, "embedding_model": "text-embedding-ada-002"})
    sb.put("old:gone", ["x", "y"])
    sb.put("nice:a", ["old"])
    oa = FakeOpenAI()
    assert run(corpus, sb, oa, "--rebuild") == 0
    assert sb.meta == {**GOOD_META, "quality_filter_hash": QF_HASH}
    assert sorted(sb.documents) == ["nice:a", "pubmed:123", "wikidoc:b"]
    assert "old:gone" not in sb.chunks
    assert "--rebuild: deleted" in capsys.readouterr().out


def test_stale_documents_are_reported_not_deleted(corpus, capsys):
    sb = FakePostgREST(meta=GOOD_META)
    sb.put("old:gone", ["x"])
    assert run(corpus, sb, FakeOpenAI()) == 0
    assert "old:gone" in sb.documents
    assert "Not in the plan    1 documents in the database (kept; --prune or --rebuild removes them): old:gone" in (
        capsys.readouterr().out
    )


def test_limit_ingests_only_the_first_n_documents(corpus, capsys):
    sb = FakePostgREST()
    assert run(corpus, sb, FakeOpenAI(), "--limit", "1") == 0
    assert len(sb.ingested) == 1
    assert "1 planned" in capsys.readouterr().out


def test_documents_are_embedded_in_groups_but_written_one_by_one(corpus):
    from app.corpus.embed import OpenAIEmbedder
    from app.corpus.ingest import ingest

    _, _, plan = corpus
    sb, oa = FakePostgREST(), FakeOpenAI()
    calls = []
    with OpenAIEmbedder(OPENAI_KEY, transport=httpx.MockTransport(oa)) as emb:
        real = emb.embed
        emb.embed = lambda texts: calls.append(len(texts)) or real(texts)
        with SupabaseCorpus(SB_URL, SB_KEY, transport=httpx.MockTransport(sb)) as store:
            result = ingest(plan, emb, store, group_chunks=1)
    assert len(calls) == 3 and sum(calls) == len(plan.chunks)  # one group per document at this size
    assert result.written == 3 and len(sb.ingested) == 3


def test_missing_keys_are_refused(tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text(f"SUPABASE_URL={SB_URL}\n")
    assert cli.main(["--corpus-dir", str(tmp_path), "--env", str(env)]) == 2
    err = capsys.readouterr().err
    assert "SUPABASE_SECRET_KEY" in err and "OPEN_AI_VECTOR_KEY" in err


def test_unreachable_project_gives_a_clear_message(corpus, capsys):
    def down(request):
        raise httpx.ConnectError("connection refused")

    assert run(corpus, down, FakeOpenAI()) == 2
    err = capsys.readouterr().err
    assert "Supabase project unreachable or paused — open the dashboard to resume it" in err


@pytest.mark.parametrize("response", [
    httpx.Response(540, text="project paused"),
    httpx.Response(503, headers={"content-type": "text/html"}, text="<html>paused</html>"),
    httpx.Response(200, headers={"content-type": "text/html"}, text="<html>resume your project</html>"),
])  # fmt: skip
def test_paused_project_responses_are_unreachable(response):
    sleeps = []
    store = SupabaseCorpus(SB_URL, SB_KEY, transport=httpx.MockTransport(lambda r: response), sleep=sleeps.append)
    with pytest.raises(SupabaseUnreachable, match="open the dashboard to resume it"):
        store.corpus_stats()


def test_retries_with_backoff_then_succeeds():
    sleeps, responses = [], [httpx.Response(503, json={}), httpx.ReadTimeout("slow"), httpx.Response(200, json={})]

    def handler(request):
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    store = SupabaseCorpus(SB_URL, SB_KEY, transport=httpx.MockTransport(handler), sleep=sleeps.append)
    assert store.corpus_stats() == {}
    assert sleeps == [1.0, 2.0]


def test_401_is_a_key_message_without_the_key():
    store = SupabaseCorpus(SB_URL, SB_KEY, transport=httpx.MockTransport(
        lambda r: httpx.Response(401, json={"message": "Invalid API key"})))  # fmt: skip
    with pytest.raises(SupabaseAuthError) as e:
        store.read_meta()
    assert "SUPABASE_SECRET_KEY" in str(e.value) and SB_KEY not in str(e.value)


def test_existing_hashes_paginates_past_the_server_row_cap():
    sb = FakePostgREST(max_rows=2)
    sb.put("a", ["a0", "a1", "a2"])
    sb.put("b", ["b0", "b1"])
    sb.put("c", ["c0"])
    store = SupabaseCorpus(SB_URL, SB_KEY, transport=httpx.MockTransport(sb))
    assert store.existing_hashes() == {"a": ["a0", "a1", "a2"], "b": ["b0", "b1"], "c": ["c0"]}
    assert store.document_ids() == ["a", "b", "c"]
    offsets = [r.url.params["offset"] for r in sb.requests if r.url.path.endswith("/chunks")]
    assert offsets == ["0", "2", "4", "6"]


def test_delete_documents_quotes_ids_with_colons():
    sb = FakePostgREST()
    sb.put("pubmed:1", ["x"])
    sb.put("nice:2", ["y"])
    SupabaseCorpus(SB_URL, SB_KEY, transport=httpx.MockTransport(sb)).delete_documents(["pubmed:1"])
    assert list(sb.documents) == ["nice:2"]


def test_keys_never_appear_in_output_or_logs(corpus, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    sb, oa = FakePostgREST(fail_docs={"wikidoc:b"}), FakeOpenAI()
    run(corpus, sb, oa)

    def down(request):
        raise httpx.ConnectError("connection refused")

    run(corpus, down, oa)
    run(corpus, lambda r: httpx.Response(401, json={"message": "bad key"}), oa)
    out = capsys.readouterr()
    for text in (out.out, out.err, caplog.text):
        assert SB_KEY not in text and OPENAI_KEY not in text


# --- quality filter and --prune (issue #46) ------------------------------------------------------------------------

JUNK_DOCS = [
    guideline("nice:ta", text="# Clinical effectiveness\nIn CheckMate 067, nivolumab plus ipilimumab improved overall "
                              "survival compared with ipilimumab alone in people with advanced melanoma.\n"
                              "# Innovation\nThe company considered nivolumab to be innovative because it offers a "
                              "new mechanism of action for people with advanced melanoma."),  # fmt: skip
    {**guideline("wikidoc:sandbox", source="wikidoc", text="Breast abscess is a collection of pus in the breast that "
                                                            "is treated with drainage and antibiotics."),
     "title": "Sandbox: Breast Abscess"},  # fmt: skip
]


@pytest.fixture
def junk_corpus(tmp_path):
    d = write_corpus(tmp_path / "corpus", [*DOCS[:2], *JUNK_DOCS], DOCS[2:])
    plan, _ = load_or_build_plan(d, HashingEmbedder(), embedder_id=cli.EMBEDDER_ID, config=CFG, rechunk=False)
    env = tmp_path / ".env"
    env.write_text(f"SUPABASE_URL={SB_URL}\nSUPABASE_SECRET_KEY={SB_KEY}\nOPEN_AI_VECTOR_KEY={OPENAI_KEY}\n")
    return d, env, plan


def test_filtered_chunks_are_never_embedded_and_the_filter_hash_is_recorded(junk_corpus, capsys):
    _, _, plan = junk_corpus
    assert any("Innovation" in c.section for c in plan.chunks)  # the cached plan is untouched
    sb, oa = FakePostgREST(), FakeOpenAI()
    assert run(junk_corpus, sb, oa) == 0
    assert "wikidoc:sandbox" not in sb.documents
    assert [c["section"] for c in sb.chunks["nice:ta"]] == ["Title nice:ta › Clinical effectiveness"]
    assert not any("innovative" in t or "abscess" in t for t in oa.inputs)
    assert sb.meta["quality_filter_hash"] == QF_HASH
    out = capsys.readouterr().out
    assert "Quality filter     2 chunks removed (7 -> 5)" in out
    assert "sandbox               1  (wikidoc 1)" in out and "nice_economic         1  (nice 1)" in out
    assert "documents emptied 1 (no longer planned): wikidoc:sandbox" in out
    assert "recorded in corpus_meta (was None)" in out


def test_a_changed_filter_reingests_only_the_documents_it_changes_and_is_not_refused(junk_corpus, monkeypatch, capsys):
    from dataclasses import replace

    lenient = replace(QualityFilterConfig(), nice_economic_headings=(), sandbox_title=r"^$")
    sb = FakePostgREST()
    # A scoped patch, not monkeypatch.undo(): undo() also reverted the autouse bm25_dir redirect, so the second
    # run rebuilt the real backend/.cache/corpus/bm25 index from this 5-chunk fixture corpus.
    with monkeypatch.context() as m:
        m.setattr(cli, "QualityFilterConfig", lambda: lenient)
        assert run(junk_corpus, sb, FakeOpenAI()) == 0
    assert sb.meta["quality_filter_hash"] == lenient.filter_hash() != QF_HASH
    assert len(sb.chunks["nice:ta"]) == 2 and "wikidoc:sandbox" in sb.documents
    capsys.readouterr()

    sb.ingested.clear()
    oa = FakeOpenAI()
    assert run(junk_corpus, sb, oa, "--prune") == 0
    assert sb.ingested == ["nice:ta"]  # only the document whose chunk set changed
    assert [c["ord"] for c in sb.chunks["nice:ta"]] == [0]
    assert len(oa.inputs) == 1
    assert "wikidoc:sandbox" not in sb.documents and "wikidoc:sandbox" not in sb.chunks
    assert sb.meta["quality_filter_hash"] == QF_HASH and sb.meta["chunker_config_hash"] == CFG.config_hash()
    out = capsys.readouterr().out
    assert "1 written" in out and "deleted by --prune): wikidoc:sandbox" in out


def test_prune_deletes_stale_documents_and_a_second_run_does_nothing(corpus, capsys):
    sb = FakePostgREST(meta=GOOD_META)
    sb.put("old:gone", ["x", "y"])
    assert run(corpus, sb, FakeOpenAI(), "--prune") == 0
    assert "old:gone" not in sb.documents and "old:gone" not in sb.chunks
    assert sorted(sb.documents) == ["nice:a", "pubmed:123", "wikidoc:b"]
    out = capsys.readouterr().out
    assert "--prune: deleted 1 documents not in the plan" in out
    assert "Not in the plan    1 documents in the database (deleted by --prune): old:gone" in out

    oa = FakeOpenAI()
    deletes = len([r for r in sb.requests if r.method == "DELETE"])
    assert run(corpus, sb, oa, "--prune") == 0
    assert oa.inputs == [] and len([r for r in sb.requests if r.method == "DELETE"]) == deletes
    out = capsys.readouterr().out
    assert "3 skipped (unchanged), 0 written" in out and "Not in the plan" not in out
    assert "(unchanged in corpus_meta)" in out


def test_without_prune_an_emptied_document_is_kept_and_reported(junk_corpus, capsys):
    sb = FakePostgREST(meta=GOOD_META)
    sb.put("wikidoc:sandbox", ["old"])
    assert run(junk_corpus, sb, FakeOpenAI()) == 0
    assert "wikidoc:sandbox" in sb.documents
    assert "(kept; --prune or --rebuild removes them): wikidoc:sandbox" in capsys.readouterr().out


def test_a_limit_run_does_not_record_a_new_filter_hash(junk_corpus, capsys):
    sb = FakePostgREST(meta={**GOOD_META, "quality_filter_hash": "old"})
    assert run(junk_corpus, sb, FakeOpenAI(), "--limit", "1") == 0
    assert sb.meta["quality_filter_hash"] == "old"
    assert "not recorded" in capsys.readouterr().out


def test_dry_run_reports_the_filter_by_rule_and_source(junk_corpus, capsys):
    d, _, _ = junk_corpus
    assert cli.main(["--dry-run", "--corpus-dir", str(d)]) == 0
    out = capsys.readouterr().out
    assert "Quality filter     2 chunks removed (7 -> 5)" in out
    assert "by source         nice 1, wikidoc 1" in out
    assert "Chunks             5 " in out  # the stats are after the filter
    assert "nice economic heading" in out and r"\binnovation\b" in out


# --- the BM25 keyword index is rebuilt after an ingest (issue #56) ------------------------------------------------


def test_ingest_builds_the_bm25_index(corpus, capsys, bm25_dir):
    from app.check.bm25 import Bm25Index, store_fingerprint

    sb, oa = FakePostgREST(), FakeOpenAI()
    assert run(corpus, sb, oa) == 0
    out = capsys.readouterr().out
    assert "BM25" in out
    index = Bm25Index.load(bm25_dir)
    n = sum(len(v) for v in sb.chunks.values())
    assert len(index) == n
    with SupabaseCorpus(SB_URL, SB_KEY, transport=httpx.MockTransport(sb)) as store:
        assert index.matches(store_fingerprint(store))
    hits = index.search("sentinel biopsy", cancer=None)
    assert hits and {cid for cid, _ in hits} <= {r["id"] for r in sb.chunks["nice:a"]}


def test_unchanged_corpus_keeps_the_index(corpus, capsys, bm25_dir):
    sb, oa = FakePostgREST(), FakeOpenAI()
    run(corpus, sb, oa)
    reads = sb.bm25_reads
    stamp = (bm25_dir / "manifest.json").stat().st_mtime_ns
    capsys.readouterr()
    assert run(corpus, sb, oa) == 0
    assert "up to date" in capsys.readouterr().out
    assert sb.bm25_reads == reads
    assert (bm25_dir / "manifest.json").stat().st_mtime_ns == stamp


def test_prune_rebuilds_the_index(corpus, bm25_dir):
    from app.check.bm25 import Bm25Index

    sb, oa = FakePostgREST(), FakeOpenAI()
    run(corpus, sb, oa)
    sb.put("old:doc", ["h1", "h2"])
    run(corpus, sb, oa)  # the index now covers old:doc too
    assert len(Bm25Index.load(bm25_dir)) == sum(len(v) for v in sb.chunks.values())
    assert run(corpus, sb, oa, "--prune") == 0
    assert "old:doc" not in sb.documents
    assert len(Bm25Index.load(bm25_dir)) == sum(len(v) for v in sb.chunks.values())


def test_dry_run_and_refused_runs_do_not_build_the_index(corpus, bm25_dir):
    d, _, _ = corpus
    assert cli.main(["--dry-run", "--corpus-dir", str(d)]) == 0
    assert not bm25_dir.exists()
    sb, oa = FakePostgREST(meta={**GOOD_META, "dims": 3}), FakeOpenAI()
    assert run(corpus, sb, oa) == 2
    assert not bm25_dir.exists()


def test_a_failed_index_build_warns_but_keeps_the_ingest_exit_code(corpus, capsys, monkeypatch):
    from app.check import bm25

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(bm25, "build_from_store", boom)
    sb, oa = FakePostgREST(), FakeOpenAI()
    assert run(corpus, sb, oa) == 0
    err = capsys.readouterr().err
    assert "BM25" in err and "build_bm25_index.py" in err


# --- the suite never writes the real backend/.cache BM25 index (tests/conftest.py) ----------------------------------


def _real_manifest_snapshot():
    from .conftest import REAL_BM25_DIR

    p = REAL_BM25_DIR / "manifest.json"
    return (p.stat().st_mtime_ns, p.read_bytes()) if p.exists() else None


def test_an_ingest_after_monkeypatch_undo_leaves_the_real_index_alone(corpus, monkeypatch, safe_cache):
    """The old bug: monkeypatch.undo() dropped the bm25_dir redirect and the next run rebuilt the real index."""
    from app.check.bm25 import Bm25Index

    before = _real_manifest_snapshot()
    monkeypatch.undo()  # the per-file redirect is gone; the conftest guard must still hold
    sb, oa = FakePostgREST(), FakeOpenAI()
    assert run(corpus, sb, oa) == 0
    assert _real_manifest_snapshot() == before
    assert len(Bm25Index.load(safe_cache / "corpus" / "bm25")) == sum(len(v) for v in sb.chunks.values())


def test_saving_into_the_real_cache_is_refused(tmp_path):
    from app.check.bm25 import Bm25Index, IndexRow

    from .conftest import REAL_BM25_DIR

    before = _real_manifest_snapshot()
    index = Bm25Index.build([IndexRow(1, "", "melanoma", ())], {**GOOD_META, "quality_filter_hash": QF_HASH})
    with pytest.raises(AssertionError, match="real cache"):
        index.save(REAL_BM25_DIR)
    assert _real_manifest_snapshot() == before
