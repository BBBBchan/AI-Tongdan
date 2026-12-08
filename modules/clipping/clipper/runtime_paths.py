"""Keep process scratch files and third-party caches beside persistent data."""
from pathlib import Path
import os
import tempfile


PATHS = {
    "TMPDIR": "tmp", "TMP": "tmp", "TEMP": "tmp",
    "SQLITE_TMPDIR": "tmp/sqlite", "RAY_TMPDIR": "tmp/ray",
    "GRADIO_TEMP_DIR": "tmp/gradio", "XDG_RUNTIME_DIR": "run",
    "XDG_CACHE_HOME": "cache", "XDG_CONFIG_HOME": "config",
    "PIP_CACHE_DIR": "cache/pip", "UV_CACHE_DIR": "cache/uv",
    "npm_config_cache": "cache/npm", "YARN_CACHE_FOLDER": "cache/yarn",
    "HF_HOME": "cache/huggingface", "HF_HUB_CACHE": "cache/huggingface/hub",
    "HUGGINGFACE_HUB_CACHE": "cache/huggingface/hub",
    "HF_MODULES_CACHE": "cache/huggingface/modules",
    "TRANSFORMERS_CACHE": "cache/huggingface/transformers",
    "TORCH_HOME": "cache/torch", "TORCH_EXTENSIONS_DIR": "cache/torch/extensions",
    "TORCHINDUCTOR_CACHE_DIR": "cache/torch/inductor",
    "TRITON_CACHE_DIR": "cache/triton", "TRITON_DUMP_DIR": "cache/triton/dump",
    "TRITON_OVERRIDE_DIR": "cache/triton/override", "CUDA_CACHE_PATH": "cache/cuda",
    "NUMBA_CACHE_DIR": "cache/numba", "MPLCONFIGDIR": "cache/matplotlib",
    "VLLM_CACHE_ROOT": "cache/vllm", "VLLM_CONFIG_ROOT": "config/vllm",
    "FLASHINFER_WORKSPACE_BASE": "cache/flashinfer",
    "PLAYWRIGHT_BROWSERS_PATH": "cache/ms-playwright",
}


def configure_runtime_environment(data_dir, *, environ=None):
    """Configure this service and its children; fail instead of using /tmp.

    Call before importing model/browser libraries. Embedding applications opt
    in explicitly; importing this module never changes the parent process.
    The caller must put data_dir on persistent storage in a container.
    """
    data_dir = Path(data_dir).expanduser().resolve()
    runtime = data_dir / "runtime"
    paths = {name: (runtime / relative).resolve() for name, relative in PATHS.items()}
    if any(not path.is_relative_to(data_dir) for path in paths.values()):
        raise ValueError("Runtime storage must remain inside the data directory")
    for path in sorted(set(paths.values())):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A pre-existing directory may be read-only or out of quota. Probe it
        # explicitly so library tempfile selection cannot silently skip it.
        with tempfile.TemporaryFile(dir=path) as probe:
            probe.write(b"\0")
            probe.flush()
            os.fsync(probe.fileno())
    target = os.environ if environ is None else environ
    target.update({name: str(path) for name, path in paths.items()})
    target["PYTHONDONTWRITEBYTECODE"] = "1"
    target.setdefault("MALLOC_ARENA_MAX", "2")
    target.setdefault("OMP_NUM_THREADS", "2")
    target.setdefault("MKL_NUM_THREADS", "2")
    target.setdefault("OPENBLAS_NUM_THREADS", "2")
    if environ is None:
        # tempfile caches its first selected directory, including selections
        # made before our CLI entry point was loaded.
        tempfile.tempdir = str(paths["TMPDIR"])
    return {name: str(path) for name, path in paths.items()}
