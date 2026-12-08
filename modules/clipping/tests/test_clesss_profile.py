import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from clipper.config import Settings
from clipper.server import create_app


def configured(tmp_path):
    folder = tmp_path / "model-profiles"
    folder.mkdir()
    paths = {}
    for component in ("model", "audio"):
        key = folder / (component + ".key")
        key.write_text("independent-test-key")
        endpoint = folder / (component + ".json")
        endpoint.write_text(json.dumps({"base_url": "https://clesss-" + component + ".example",
            "api_key_file": str(key)}))
        paths[component + "_endpoint"] = str(endpoint)
    (folder / "clesss.json").write_text(json.dumps({"version": 1, "profile": "clesss", "owner_uid": 90873, "room_id": 5424, **paths}))
    return Settings(data_dir=tmp_path)


def test_clesss_endpoints_stay_isolated_from_main(tmp_path, monkeypatch):
    settings = configured(tmp_path)
    monkeypatch.setenv("AUDIO_BASE_URL", "https://main.example")
    scoped = settings.for_session({"model_profile": "clesss"})
    assert scoped.audio_config()["base_url"] == "https://clesss-audio.example"
    assert settings.audio_config()["base_url"] == "https://main.example"
    assert settings.model_profile == "default"


@pytest.mark.parametrize("overrides", [{"room": "27183290"}, {"streamer_uid": 3493139945884106},
                                         {"capture_owner": ""}])
def test_clesss_wrong_identity_rejected_before_creating_session(tmp_path, overrides):
    app = create_app(configured(tmp_path))
    with TestClient(app) as client:
        response = client.post("/api/sessions/live", json={"room": "5424", "streamer_uid": 90873,
            "model_profile": "clesss", "capture_owner": "extra-clesss", **overrides})
        assert response.status_code == 422
        assert not app.state.store.sessions()


def test_clesss_extra_capture_allows_other_main_room_but_refuses_duplicate(tmp_path, monkeypatch):
    class Capture:
        def __init__(self, *args): self.done = asyncio.Event()
        async def run(self, room): await self.done.wait()
        async def stop(self): self.done.set()
    monkeypatch.setattr("clipper.ingest.LiveCapture", Capture)
    app = create_app(configured(tmp_path))
    with TestClient(app) as client:
        payload = {"room": "5424", "streamer_uid": 90873, "model_profile": "clesss",
                   "capture_owner": "extra-clesss"}
        response = client.post("/api/sessions/live", json=payload)
        assert response.status_code == 200
        extra = response.json()["session"]
        assert extra["capture_lane"] == "extra"
        assert client.post("/api/sessions/live", json=payload).json()["reused"]
        assert client.post("/api/sessions/live", json={"room": "5424"}).status_code == 409
        main = client.post("/api/sessions/live", json={"room": "123", "capture_owner": "main"})
        assert main.status_code == 200 and main.json()["session"]["capture_lane"] == "main"
        assert len(app.state.store.sessions()) == 2
