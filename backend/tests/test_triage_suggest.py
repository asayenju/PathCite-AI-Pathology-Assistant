"""Tests for POST /triage/suggest with a fake Luna (OpenAI) client. No network."""

import logging

import pytest
from fastapi.testclient import TestClient

from app.check.llm import LLMAuthError, LLMRateLimited, LLMUpstreamError, Usage
from app.main import app

QUOTE = "The growth in your sigmoid colin is small."  # must never be logged
CORRECT = "The growth in your sigmoid colon is small."
CONTEXT = ["Zorblaxian context one.", "Zorblaxian context two."]


class FakeLLM:
    def __init__(self, answer=None, error=None):
        self.answer = answer if answer is not None else {"suggestion": CORRECT, "changed": True, "reason": "colin → colon"}
        self.error = error
        self.model = "gpt-6-luna-test"
        self.calls, self.closed = [], False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True

    async def structured(self, *, instructions, input, schema, name):
        self.calls.append({"instructions": instructions, "input": input, "schema": schema, "name": name})
        if self.error:
            raise self.error
        return self.answer, Usage(10, 0, 5, 2)


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("MODEL_PATH", str(tmp_path / "missing.pt"))
    with TestClient(app) as c:
        yield c


def configure(c, llm=None):
    llm = llm or FakeLLM()
    c.app.state.suggest_llm_factory = lambda s: llm
    return llm


def post(c, quote=QUOTE, context=CONTEXT, turn_id="t0001"):
    return c.post("/triage/suggest", json={"turn_id": turn_id, "quote": quote, "context": list(context)})


def test_returns_luna_suggestion(client):
    llm = configure(client)
    r = post(client)
    assert r.status_code == 200
    assert r.json() == {"suggestion": CORRECT, "changed": True, "reason": "colin → colon", "model": "gpt-6-luna-test"}
    assert llm.closed
    call = llm.calls[0]
    assert QUOTE in call["input"]
    assert call["schema"]["additionalProperties"] is False
    assert set(call["schema"]["required"]) == {"suggestion", "changed", "reason"}


def test_unchanged_when_suggestion_equals_quote(client):
    configure(client, FakeLLM({"suggestion": " the growth in your sigmoid colon is small. ", "changed": True, "reason": "x"}))
    r = post(client, quote=CORRECT)
    assert r.status_code == 200
    body = r.json()
    assert body["changed"] is False
    assert body["suggestion"] == CORRECT


def test_changed_false_returns_quote(client):
    configure(client, FakeLLM({"suggestion": "Something else entirely.", "changed": False, "reason": "reads fine"}))
    body = post(client).json()
    assert body["changed"] is False
    assert body["suggestion"] == QUOTE


def test_overlong_suggestion_treated_as_unchanged(client):
    from app.check.schemas import MAX_QUOTE_CHARS

    configure(client, FakeLLM({"suggestion": "x" * (MAX_QUOTE_CHARS + 1), "changed": True, "reason": "too long"}))
    body = post(client).json()
    assert body["changed"] is False
    assert body["suggestion"] == QUOTE


def test_reason_truncated(client):
    configure(client, FakeLLM({"suggestion": CORRECT, "changed": True, "reason": "r" * 500}))
    assert len(post(client).json()["reason"]) == 200


def test_only_last_two_context_turns_sent(client):
    llm = configure(client)
    assert post(client, context=["alpha-turn", "bravo-turn", "charlie-turn"]).status_code == 200
    sent = llm.calls[0]["input"]
    assert "bravo-turn" in sent and "charlie-turn" in sent
    assert "alpha-turn" not in sent


@pytest.mark.parametrize(
    "body",
    [
        {"turn_id": "t1", "quote": "   ", "context": []},
        {"turn_id": "t1", "quote": "", "context": []},
        {"turn_id": "t1", "quote": "x" * 2001, "context": []},
        {"turn_id": "t1", "quote": "ok", "context": ["x" * 5001]},
        {"turn_id": "t1", "quote": "ok", "context": ["x"] * 51},
        {"quote": "ok"},
    ],
)
def test_blank_or_too_long_quote_is_422(client, body):
    llm = configure(client)
    r = client.post("/triage/suggest", json=body)
    assert r.status_code == 422
    assert r.json()["code"] == "invalid_suggest_request"
    assert llm.calls == []


@pytest.mark.parametrize(
    "llm, status, code",
    [
        (FakeLLM(error=LLMAuthError("no key")), 503, "suggest_unavailable"),
        (FakeLLM(error=LLMRateLimited("slow down")), 429, "suggest_rate_limited"),
        (FakeLLM(error=LLMUpstreamError("bad")), 502, "suggest_upstream_error"),
        (FakeLLM({"changed": True, "reason": "missing suggestion"}), 502, "suggest_upstream_error"),
        (FakeLLM({"suggestion": 3, "changed": "yes", "reason": None}), 502, "suggest_upstream_error"),
    ],
)
def test_error_mapping(client, llm, status, code):
    configure(client, llm)
    r = post(client)
    assert r.status_code == status
    assert r.json()["code"] == code
    assert set(r.json()) == {"detail", "code"}


def test_factory_failure_is_mapped(client):
    def factory(settings):
        raise LLMAuthError("No OpenAI key")

    client.app.state.suggest_llm_factory = factory
    r = post(client)
    assert r.status_code == 503
    assert r.json()["code"] == "suggest_unavailable"


def test_nothing_sensitive_logged(client, caplog):
    caplog.set_level(logging.DEBUG)
    configure(client)
    assert post(client).status_code == 200
    configure(client, FakeLLM(error=LLMUpstreamError("bad")))
    assert post(client).status_code == 502
    configure(client, FakeLLM(error=RuntimeError("boom")))
    assert post(client).status_code == 502
    text = "\n".join(r.getMessage() for r in caplog.records)
    for secret in [QUOTE, CORRECT, *CONTEXT, "colin"]:
        assert secret not in text
