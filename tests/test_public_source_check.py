from scripts.check_public_source import inspect


def test_release_check_rejects_credentials_and_recordings_without_echoing_values():
    assert "session_cookie" in inspect("example.py", b"SESSDATA=" + b"a" * 40)
    assert "github_token" in inspect("example.py", b"ghp_" + b"b" * 36)
    assert "runtime_or_private_artifact" in inspect("modules/clipping/data/clip.mp4", b"video")
    assert "runtime_or_private_artifact" in inspect("local_endpoint.json", b"{}")


def test_release_check_allows_templates_and_public_source():
    assert not inspect("modules/clipping/.env.example", b"BILIBILI_COOKIE_FILE=\nMODEL_API_KEY=\n")
    assert not inspect("deploy/models.json", b'{"model":"Qwen3-ASR-1.7B"}')
