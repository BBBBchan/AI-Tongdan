import importlib.util
from pathlib import Path
import subprocess
import sys

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/single_gpu.py"
spec = importlib.util.spec_from_file_location("portable_single_gpu", SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_single_gpu_keeps_separate_runtimes_and_model_roles(tmp_path):
    data, specs = module.plan({"CLIPPER_DATA_DIR": str(tmp_path),
        "VISION_PYTHON": "/opt/vision/bin/python", "AUDIO_PYTHON": "/opt/audio/bin/python"})
    assert data == tmp_path
    assert specs[0]["command"][0] == "/opt/vision/bin/python"
    assert specs[1]["command"][0] == "/opt/audio/bin/python"
    assert all(s["environment"]["CUDA_VISIBLE_DEVICES"] == "0" for s in specs)
    assert specs[0]["environment"]["VISION_GPU_MEMORY_UTILIZATION"] == "0.50"
    assert specs[1]["environment"]["AUDIO_MODEL_DIR"].endswith("Qwen3-ASR-1.7B")
    assert specs[1]["environment"]["AUDIO_ALIGNER_MODEL_DIR"].endswith("Qwen3-ForcedAligner-0.6B")


def test_dry_run_does_not_load_models_or_reveal_key(tmp_path):
    import os
    env = dict(os.environ, CLIPPER_DATA_DIR=str(tmp_path), VLLM_API_KEY="private-test-marker")
    result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--dry-run"],
                            env=env, text=True, capture_output=True, check=True)
    assert "private-test-marker" not in result.stdout + result.stderr
    assert '"gpu_count": 1' in result.stdout
    assert not list(tmp_path.iterdir())
