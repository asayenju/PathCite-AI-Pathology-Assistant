"""Suite-wide safety net: no test may write to the real local caches under backend/.cache/.

The real BM25 keyword index (backend/.cache/corpus/bm25/, ~9.5k chunks) takes a full Supabase read to build. A test
once rebuilt it from a fixture corpus, leaving the running backend with a stale index (so /check fell back to the slow
match_chunks keyword search). Every default location is pointed at a tmp dir, and Bm25Index.save refuses the real
cache outright, so a test that forgets (or undoes) its own redirect fails loudly instead of overwriting it.

The guard uses its own MonkeyPatch, so a test calling `monkeypatch.undo()` can't switch it off.
"""

from pathlib import Path

import pytest

from app.check import bm25

REAL_CACHE = (Path(__file__).resolve().parents[1] / ".cache").resolve()
REAL_BM25_DIR = Path(bm25.DEFAULT_DIR).resolve()


def inside_real_cache(path) -> bool:
    p = Path(path).resolve()
    return p == REAL_CACHE or REAL_CACHE in p.parents


def _is_real_bm25_dir(value) -> bool:
    return isinstance(value, Path) and value.resolve() == REAL_BM25_DIR


@pytest.fixture(autouse=True)
def safe_cache(tmp_path_factory):
    """Yields the tmp dir standing in for backend/.cache (its BM25 index dir is `<it>/corpus/bm25`)."""
    safe = tmp_path_factory.mktemp("safe-cache")
    safe_bm25 = safe / "corpus" / "bm25"
    with pytest.MonkeyPatch.context() as mp:
        # Module-level defaults, read at call time.
        mp.setattr(bm25, "DEFAULT_DIR", safe_bm25)
        try:
            from app.corpus import cli
        except Exception:  # noqa: BLE001 - a broken cli import is for the cli tests to report, not this guard
            cli = None
        if cli is not None:
            mp.setattr(cli, "DEFAULT_BM25_DIR", safe_bm25, raising=False)
            mp.setattr(cli, "DEFAULT_CORPUS_DIR", safe / "corpus", raising=False)

        # Default arguments, bound when the functions were defined.
        for fn in (bm25.build_from_store, bm25.refresh_from_store, bm25.KeywordIndexProvider.__init__):
            if fn.__defaults__:
                mp.setattr(fn, "__defaults__",
                           tuple(safe_bm25 if _is_real_bm25_dir(d) else d for d in fn.__defaults__))  # fmt: skip

        # Settings().bm25_index_dir (the /check provider); an explicit Settings(bm25_index_dir=...) still wins.
        mp.setenv("BM25_INDEX_DIR", str(safe_bm25))

        # Last line of defence: whatever path a test ends up with, the real cache is never written.
        real_save = bm25.Bm25Index.save

        def guarded_save(self, directory, *args, **kwargs):
            if inside_real_cache(directory):
                raise AssertionError(f"a test tried to write the BM25 index into the real cache: {directory}")
            return real_save(self, directory, *args, **kwargs)

        mp.setattr(bm25.Bm25Index, "save", guarded_save)
        yield safe
