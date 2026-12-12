from copy import deepcopy

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api_view.api import preferences
from api_view.auth import require_user


class FakePreferences:
    def __init__(self):
        self.saved = {}
        self.changes = []

    async def get(self):
        return deepcopy(self.saved)

    async def update(self, changes):
        self.changes.append(deepcopy(changes))
        for key, value in changes.items():
            if value is None:
                self.saved.pop(key, None)
            else:
                self.saved[key] = value
        return deepcopy(self.saved)

    async def clear(self):
        self.saved.clear()


@pytest.fixture
def api(monkeypatch):
    repository = FakePreferences()
    actor = {"name": "alice"}
    monkeypatch.setattr(preferences, "UserPreferencesRepository", lambda storage, user: repository)

    async def current_user():
        return actor["name"]

    app = FastAPI()
    app.include_router(preferences.router, prefix="/api")
    app.dependency_overrides[require_user] = current_user
    yield TestClient(app), repository, actor, app


def test_preferences_read_patch_and_reset_without_cache(api):
    client, repository, _actor, _app = api
    initial = client.get("/api/preferences")
    assert initial.status_code == 200
    assert initial.headers["cache-control"] == "no-store"
    assert initial.json()["effective"]["preferred_output"] == "table"
    assert initial.json()["effective"]["preferred_chart_type"] is None

    saved = client.patch(
        "/api/preferences",
        json={"preferred_output": "chart", "preferred_chart_type": "bar"},
        headers={"X-Requested-With": "DeepAgent"},
    )
    assert saved.status_code == 200
    assert saved.headers["cache-control"] == "no-store"
    assert saved.json()["effective"]["preferred_chart_type"] == "bar"

    reset_one = client.patch(
        "/api/preferences",
        json={"preferred_chart_type": None},
        headers={"X-Requested-With": "DeepAgent"},
    )
    assert reset_one.status_code == 200
    assert repository.changes[-1] == {"preferred_chart_type": None}
    assert reset_one.json()["effective"]["preferred_chart_type"] is None

    reset_all = client.delete("/api/preferences", headers={"X-Requested-With": "DeepAgent"})
    assert reset_all.status_code == 200
    assert reset_all.headers["cache-control"] == "no-store"
    assert reset_all.json()["preferences"] == {}


def test_preferences_reject_write_without_same_origin_marker(api):
    client, _repository, _actor, _app = api
    assert client.patch("/api/preferences", json={"preferred_output": "text"}).status_code == 403
    assert client.delete("/api/preferences").status_code == 403


def test_preferences_require_authentication(api):
    client, _repository, _actor, app = api

    async def unauthenticated():
        raise HTTPException(401, "请先登录")

    app.dependency_overrides[require_user] = unauthenticated
    assert client.get("/api/preferences").status_code == 401
