from __future__ import annotations

import json
import shutil
import subprocess


def codex_models() -> tuple[str, ...]:
    executable = shutil.which("codex")
    if executable is None:
        return ()
    try:
        result = subprocess.run(
            [executable, "debug", "models"],
            text=True,
            capture_output=True,
            check=False,
            timeout=5,
        )
        if result.returncode != 0:
            return ()
        payload = json.loads(result.stdout)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return ()
    models = payload.get("models", []) if isinstance(payload, dict) else []
    return (
        tuple(
            model["slug"]
            for model in models
            if isinstance(model, dict)
            and model.get("visibility") == "list"
            and isinstance(model.get("slug"), str)
            and model["slug"]
        )
        if isinstance(models, list)
        else ()
    )
