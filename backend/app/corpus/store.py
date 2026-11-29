"""Which corpus store to use: a direct Postgres connection when DATABASE_URL is set, else Supabase over PostgREST.

Both clients have the same methods and raise the same exception classes (app/corpus/supabase.py), so callers don't
care which one they get. The DSN and keys are never logged or put in messages; StoreNotConfigured names only the
missing variables.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx

from app.config import Settings
from app.corpus.postgres import PostgresCorpus
from app.corpus.supabase import SupabaseCorpus


class StoreNotConfigured(Exception):
    """Neither DATABASE_URL nor both Supabase variables are set. `missing`: the Supabase variable names."""

    def __init__(self, missing: list[str]):
        super().__init__(f"set DATABASE_URL, or {' and '.join(missing)} for Supabase")
        self.missing = missing


def _text(value) -> str:
    if value is None:
        return ""
    raw = value.get_secret_value() if hasattr(value, "get_secret_value") else str(value)
    return raw.strip()


def database_url(settings: Settings) -> str | None:
    return _text(settings.database_url) or None


def missing_store_settings(settings: Settings) -> list[str]:
    """[] when a store is configured (DATABASE_URL, or SUPABASE_URL + SUPABASE_SECRET_KEY), else the missing
    Supabase variable names, in that order."""
    if database_url(settings):
        return []
    return [name for name, v in (("SUPABASE_URL", settings.supabase_url),
                                 ("SUPABASE_SECRET_KEY", settings.supabase_secret_key)) if not _text(v)]  # fmt: skip


def open_corpus_store(
    settings: Settings,
    *,
    timeout_s: float | None = None,
    shared: bool = False,
    supabase_transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] | None = None,
    max_retries: int | None = None,
) -> PostgresCorpus | SupabaseCorpus:
    """PostgresCorpus if DATABASE_URL is set (`shared`: reuse the process-wide connection pool, for per-request
    stores), else SupabaseCorpus (`supabase_transport`, `sleep`, `max_retries` apply only to it). Raises
    StoreNotConfigured otherwise."""
    missing = missing_store_settings(settings)
    if missing:
        raise StoreNotConfigured(missing)
    timeout = {} if timeout_s is None else {"timeout_s": timeout_s}
    dsn = database_url(settings)
    if dsn:
        return PostgresCorpus(dsn, shared=shared, **timeout)
    extra = {
        name: value
        for name, value in (("transport", supabase_transport), ("sleep", sleep), ("max_retries", max_retries))
        if value is not None
    }
    return SupabaseCorpus(settings.supabase_url, _text(settings.supabase_secret_key), **timeout, **extra)
