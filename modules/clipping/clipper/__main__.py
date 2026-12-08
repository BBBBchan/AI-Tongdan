from .config import ROOT, configuration_environment, configured_path
from .runtime_paths import configure_runtime_environment

values, origins = configuration_environment()
configure_runtime_environment(configured_path(values, origins, "CLIPPER_DATA_DIR", str(ROOT / "data")))

import uvicorn

uvicorn.run("clipper.server:create_app", factory=True,
            host=values.get("CLIPPER_HOST") or values.get("HOST") or "127.0.0.1",
            port=int(values.get("CLIPPER_PORT") or "6880"))
