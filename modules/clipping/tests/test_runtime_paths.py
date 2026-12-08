import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

from clipper.runtime_paths import PATHS, configure_runtime_environment


def test_scratch_and_caches_override_container_paths_without_changing_home(tmp_path):
    env = {name: "/tmp/unsafe" for name in PATHS}
    env.update(HOME="/root", CODEX_HOME="/somewhere/else")
    result = configure_runtime_environment(tmp_path / "data", environ=env)
    assert env["HOME"] == "/root"
    assert env["CODEX_HOME"] == "/somewhere/else"
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    for name, path in result.items():
        assert env[name] == path
        assert Path(path).is_relative_to(tmp_path / "data/runtime")
        assert Path(path).is_dir()


def test_child_tempfile_uses_persistent_directory(tmp_path):
    env = dict(os.environ)
    configure_runtime_environment(tmp_path / "data", environ=env)
    child = subprocess.check_output([sys.executable, "-c", (
        "import json,tempfile;"
        "f=tempfile.NamedTemporaryFile();"
        "print(json.dumps({'temp':tempfile.gettempdir(),'file':f.name}))"
    )], env=env, text=True)
    value = json.loads(child)
    assert Path(value["file"]).parent == tmp_path / "data/runtime/tmp"
    assert value["temp"] == str(tmp_path / "data/runtime/tmp")


def test_refreshes_already_cached_tempfile_directory(tmp_path, monkeypatch):
    for name in [*PATHS, "PYTHONDONTWRITEBYTECODE"]:
        monkeypatch.setenv(name, os.environ.get(name, ""))
    monkeypatch.setattr(tempfile, "tempdir", "/tmp")
    configure_runtime_environment(tmp_path / "data")
    with tempfile.TemporaryFile() as handle:
        assert tempfile.gettempdir() == str(tmp_path / "data/runtime/tmp")
        assert handle.writable()


def test_rejects_symlink_outside_data_before_changing_environment(tmp_path):
    data, outside = tmp_path / "data", tmp_path / "outside"
    data.mkdir()
    outside.mkdir()
    (data / "runtime").symlink_to(outside, target_is_directory=True)
    env = {"TMPDIR": "/tmp"}
    with pytest.raises(ValueError, match="inside the data directory"):
        configure_runtime_environment(data, environ=env)
    assert env == {"TMPDIR": "/tmp"}
    assert list(outside.iterdir()) == []


def test_unwritable_runtime_does_not_fall_back_to_container_tmp(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "runtime").write_text("not a directory")
    env = {"TMPDIR": "/tmp"}
    with pytest.raises(OSError):
        configure_runtime_environment(data, environ=env)
    assert env == {"TMPDIR": "/tmp"}


def test_existing_directory_out_of_quota_fails_before_environment_update(tmp_path, monkeypatch):
    (tmp_path / "data/runtime/tmp").mkdir(parents=True)
    env = {"TMPDIR": "/tmp"}
    def unavailable(*args, **kwargs):
        assert Path(kwargs["dir"]).is_relative_to(tmp_path / "data/runtime")
        raise OSError("storage quota exceeded")
    monkeypatch.setattr(tempfile, "TemporaryFile", unavailable)
    with pytest.raises(OSError, match="quota exceeded"):
        configure_runtime_environment(tmp_path / "data", environ=env)
    assert env == {"TMPDIR": "/tmp"}


def test_standalone_tool_wrapper_inherits_persistent_storage(tmp_path):
    wrapper = Path(__file__).resolve().parents[1] / "scripts/with_runtime_storage.py"
    output = subprocess.check_output([
        sys.executable, "-B", str(wrapper), "--data-dir", str(tmp_path / "data"),
        "--", sys.executable, "-c",
        "import os,tempfile,json;print(json.dumps({'tmp':tempfile.gettempdir(),'pip':os.environ['PIP_CACHE_DIR']}))",
    ], text=True)
    value = json.loads(output)
    assert value["tmp"] == str(tmp_path / "data/runtime/tmp")
    assert value["pip"] == str(tmp_path / "data/runtime/cache/pip")
