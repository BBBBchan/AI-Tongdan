"""Supervise vision and clipping ASR in separate runtimes on one allocated GPU."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
CLIPPING = ROOT / "modules/clipping"


def plan(environment=None):
    env = dict(os.environ if environment is None else environment)
    data = Path(env.get("CLIPPER_DATA_DIR", str(CLIPPING / "data"))).expanduser().resolve()
    env.update(CUDA_VISIBLE_DEVICES="0", PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1")
    defaults = {
        "VISION_MODEL_DIR": ROOT / "data/models/Qwen3.8-27B-FP8",
        "AUDIO_MODEL_DIR": ROOT / "data/models/Qwen3-ASR-1.7B",
        "AUDIO_OFFLINE_MODEL_DIR": ROOT / "data/models/Qwen3-ASR-1.7B",
        "AUDIO_ALIGNER_MODEL_DIR": ROOT / "data/models/Qwen3-ForcedAligner-0.6B",
        "AUDIO_STATE_DIR": data / "audio-runtime",
        "VISION_API_KEY_FILE": ROOT / "data/secrets/vision_api_key.txt",
        "AUDIO_API_KEY_FILE": ROOT / "data/secrets/audio_api_key.txt",
    }
    for key, value in defaults.items():
        env.setdefault(key, str(value))
    env.setdefault("VISION_PORT", "8920")
    env.setdefault("AUDIO_SERVICE_PORT", "8921")
    env.setdefault("VISION_GPU_MEMORY_UTILIZATION", "0.50")
    env.setdefault("VISION_MAX_NUM_SEQS", "2")
    if float(env["VISION_GPU_MEMORY_UTILIZATION"]) > 0.50:
        raise ValueError("Single-GPU vision allocation must leave at least half the GPU for ASR")
    specs = []
    for component, script, port_key in (
        ("vision", ROOT / "deploy/vision/serve.py", "VISION_PORT"),
        ("audio", CLIPPING / "deploy/audio_service.py", "AUDIO_SERVICE_PORT"),
    ):
        python = env.get(component.upper() + "_PYTHON", sys.executable)
        specs.append({"component": component, "command": [python, "-B", "-u", str(script)],
                      "environment": dict(env), "port": int(env[port_key]),
                      "key_file": Path(env[component.upper() + "_API_KEY_FILE"])})
    return data, specs


def stop(process):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=10)
        except ProcessLookupError:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    data, specs = plan()
    if args.dry_run:
        print(json.dumps({"gpu_count": 1, "minimum_memory_mib": 130000,
                          "components": [{"name": s["component"], "command": s["command"],
                                          "port": s["port"]} for s in specs]}, indent=2))
        return
    memory = subprocess.check_output(["nvidia-smi", "--query-gpu=memory.total",
                                      "--format=csv,noheader,nounits"], text=True).splitlines()
    if len(memory) != 1 or int(memory[0].strip()) < 130000:
        raise SystemExit("This configuration requires exactly one GPU with at least 130000 MiB")
    sys.path.insert(0, str(CLIPPING))
    from clipper.runtime_paths import configure_runtime_environment
    children, logs = [], []
    stopping = False

    def request_stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    folder = data / "single-gpu"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        for spec in specs:
            key_file = spec["key_file"]
            if not key_file.is_file() or key_file.stat().st_mode & 0o077:
                raise RuntimeError("Create private model API keys before starting")
            key = key_file.read_text().strip()
            if len(key) < 20:
                raise RuntimeError("Model API key is too short")
            configure_runtime_environment(data, environ=spec["environment"])
            log = os.fdopen(os.open(folder / (spec["component"] + ".log"),
                                    os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab")
            logs.append(log)
            child = subprocess.Popen(spec["command"], cwd=ROOT, env=spec["environment"],
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                     start_new_session=True)
            children.append(child)
            deadline = time.monotonic() + 950
            while not stopping and time.monotonic() < deadline:
                if any(p.poll() is not None for p in children):
                    raise RuntimeError("A model worker exited; inspect its private runtime log")
                request = urllib.request.Request("http://127.0.0.1:" + str(spec["port"]) + "/health",
                                                 headers={"Authorization": "Bearer " + key})
                try:
                    with opener.open(request, timeout=3) as response:
                        if response.status == 200:
                            break
                except OSError:
                    pass
                time.sleep(2)
            else:
                if stopping:
                    return
                raise RuntimeError("Model startup timed out")
        while not stopping:
            if any(p.poll() is not None for p in children):
                raise RuntimeError("A model worker exited; stopping its companion")
            time.sleep(1)
    finally:
        for process in reversed(children):
            stop(process)
        for log in logs:
            log.close()


if __name__ == "__main__":
    main()
