"""CORS is off unless CORS_ORIGINS lists the deployed frontend's origin(s) (comma-separated)."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.main import add_cors

ORIGIN = "https://pathcite.example.app"


def _app(origins: str) -> TestClient:
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"status": "ok"}

    add_cors(app, origins)
    return TestClient(app)


def test_no_cors_headers_by_default():
    r = _app("").get("/health", headers={"Origin": ORIGIN})
    assert "access-control-allow-origin" not in r.headers


def test_listed_origin_is_allowed_including_preflight():
    client = _app(f"{ORIGIN}, http://localhost:5173 ")
    assert client.get("/health", headers={"Origin": ORIGIN}).headers["access-control-allow-origin"] == ORIGIN
    pre = client.options(
        "/health",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST"},
    )
    assert pre.status_code == 200
    assert pre.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_other_origin_is_not_allowed():
    r = _app(ORIGIN).get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers
