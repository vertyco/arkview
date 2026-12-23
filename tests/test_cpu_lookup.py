"""The processor's name is looked up once, not on every /stats request."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from common import utils
from common.models import cache
from common.tasks import router


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(cache, "api_key", "")
    monkeypatch.setattr(utils, "cpu_brand", None, raising=False)
    monkeypatch.setattr(utils, "cpu_next_lookup", 0.0, raising=False)
    api = FastAPI()
    api.include_router(router)
    return TestClient(api)


def cpu_type(client: TestClient) -> str:
    response = client.get("/stats")
    assert response.status_code == 200
    return response.json()["cpu"]["type"]


def test_two_requests_look_up_once(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def look() -> dict:
        calls.append(1)
        return {"brand_raw": "Test CPU"}

    monkeypatch.setattr(utils.cpuinfo, "get_cpu_info", look)
    assert [cpu_type(client), cpu_type(client)] == ["Test CPU", "Test CPU"]
    assert len(calls) == 1


def test_failed_look_up_is_tried_again_later(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    answers: list = [OSError("no"), {"brand_raw": "Test CPU"}]

    def look() -> dict:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(utils, "monotonic", lambda: now[0], raising=False)
    monkeypatch.setattr(utils.cpuinfo, "get_cpu_info", look)
    assert [cpu_type(client), cpu_type(client)] == ["Unknown", "Unknown"]
    now[0] += 601
    assert cpu_type(client) == "Test CPU"
