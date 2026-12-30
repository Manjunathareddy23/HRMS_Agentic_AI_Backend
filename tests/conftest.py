import os
import tempfile
from pathlib import Path

_tmp = Path(tempfile.mkdtemp(prefix="hiredesk-test-"))
_url = os.environ.get("TEST_DATABASE_URL", "")
# The suite drops every table, so it only runs against a database that is clearly disposable.
if _url and "test" not in _url.rsplit("/", 1)[-1]:
    raise RuntimeError("TEST_DATABASE_URL must name a database containing 'test'.")
# Must be set before the application is imported. TEST_DATABASE_URL runs the suite against PostgreSQL.
os.environ.update(
    APP_ENV="dev", AUTH_MODE="dev", PORTKEY_API_KEY="", REDIS_URL="", REQUESTS_PER_MINUTE="1000",
    # Keep a developer's .env from changing what the tests exercise.
    PORTKEY_BASE_URL="https://api.portkey.ai/v1", PORTKEY_PROVIDER="", PORTKEY_VIRTUAL_KEY="", ANTHROPIC_API_KEY="",
    LLM_MODEL_HAIKU="claude-haiku-5-5", LLM_MODEL_SONNET="claude-sonnet-5-6",
    DATABASE_URL=os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{(_tmp / 'test.db').as_posix()}",
    UPLOAD_DIR=str(_tmp / "uploads"), SCHEDULER_INTERVAL_SECONDS="3600",
)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import Base, SessionLocal, engine, init_db  # noqa: E402
from app.llm import gateway  # noqa: E402
from app.main import app  # noqa: E402
from app.security import _hits  # noqa: E402
from app.seed import seed_base  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_database():
    Base.metadata.drop_all(engine)
    init_db()
    with SessionLocal() as db:
        seed_base(db)
    gateway.reset_state()
    _hits.clear()
    yield


@pytest.fixture
def db():
    with SessionLocal() as session:
        yield session


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


class Actor:
    def __init__(self, client: TestClient, who: str):
        self.client = client
        response = client.post("/api/auth/dev-login", json={"email": f"{who}@hiredesk.example"})
        assert response.status_code == 200, response.text
        self.user = response.json()["user"]
        self.headers = {"Authorization": f"Bearer {response.json()['access_token']}"}

    def request(self, method: str, url: str, expect: int = 200, **kwargs):
        kwargs["headers"] = {**self.headers, **kwargs.get("headers", {})}
        response = self.client.request(method, f"/api{url}", **kwargs)
        assert response.status_code == expect, f"{method} {url}: {response.status_code} {response.text}"
        return response.json() if "json" in response.headers.get("content-type", "") else response

    def get(self, url, expect=200, **kw):
        return self.request("GET", url, expect, **kw)

    def post(self, url, expect=200, **kw):
        return self.request("POST", url, expect, **kw)

    def ticket(self, title: str, description: str, **extra) -> dict:
        return self.post("/tickets", 201, json={"title": title, "description": description, **extra})["ticket"]


@pytest.fixture
def actor(client):
    return lambda who: Actor(client, who)


@pytest.fixture
def people(actor):
    return {name: actor(name) for name in ("admin", "priya", "tom", "nina", "ravi", "asha", "marco")}
