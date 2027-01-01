"""Detect optional hardware without loading PyTorch or allocating a CUDA context."""
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
import os
import subprocess


@lru_cache(maxsize=1)
def idle_hardware():
    """Return (torch installed, NVIDIA name hint). Inference validates actual CUDA availability."""
    try:
        build = version("torch")
    except PackageNotFoundError:
        return False, None
    visible = os.getenv("CUDA_VISIBLE_DEVICES")
    if os.getenv("VOICEDESK_OSS_CPU") == "1" or "+cpu" in build or visible in ("", "-1"):
        return True, None
    command = ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"]
    if visible:
        first = visible.split(",")[0].strip()
        if first.isdecimal() or first.startswith("GPU-"):
            command.append("--id=" + first)
        else:
            return True, None
    try:
        names = subprocess.check_output(
            command, timeout=3, stderr=subprocess.DEVNULL, text=True, errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return True, None
    return True, next((s.strip() for s in names.splitlines() if s.strip()), None)
