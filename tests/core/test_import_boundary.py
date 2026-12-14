"""A17: Core never imports inference SDKs or PyTorch."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

FORBIDDEN = ("torch", "diffusers", "transformers", "stable_audio", "comfyui", "tensorrt")


def test_core_import_is_model_free() -> None:
    script = (
        "import sys\n"
        "import studio.app\n"
        "import studio.core.container\n"
        "forbidden = [name for name in sys.modules if name.split('.')[0] in "
        f"{FORBIDDEN!r}]\n"
        "assert not forbidden, forbidden\n"
        "print('ok')\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script], cwd=REPO_ROOT, capture_output=True, text=True
    )
    assert completed.returncode == 0, completed.stderr
    assert "ok" in completed.stdout
