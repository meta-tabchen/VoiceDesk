"""Install the pinned official Auday Windows link in this checkout only."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen
import zipfile

ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT / "vendor" / "auday-skill"
VENV = ROOT / ".sync-venv"
PYTHON = VENV / "Scripts" / "python.exe"
VERSION = "0.9.2"
ARCHIVE = f"https://codeload.github.com/666ghj/auday-skill/zip/refs/tags/v{VERSION}"
COMMIT = "ca598a86c326d144eb53bdfb69f361d3fae1c0f0"
SHA256 = "760cf1f82a638ce27acf361126568496ab51c04fe4dc557f117c000911a10273"


def official_source() -> dict[str, bytes]:
    # The cache is untrusted too. Never extract or execute unverified downloads.
    cache = ROOT / "data" / "cache" / f"auday-skill-{VERSION}.zip"
    blob = cache.read_bytes() if cache.is_file() and cache.stat().st_size < 4_000_000 else b""
    if hashlib.sha256(blob).hexdigest() != SHA256:
        print(f"Downloading official Auday client v{VERSION}...", flush=True)
        import time
        for attempt in range(4):
            try:
                with urlopen(ARCHIVE, timeout=60) as response:
                    blob = response.read(4_000_000)
                break
            except OSError:
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)
        if hashlib.sha256(blob).hexdigest() != SHA256:
            raise ValueError("Official Auday archive checksum mismatch. Installation cancelled.")
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(blob)
    files = {}
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        if package.comment != COMMIT.encode():
            raise ValueError("Unexpected Auday source revision.")
        for item in package.infolist():
            if item.is_dir():
                continue
            name = item.filename.removeprefix(f"auday-skill-{VERSION}/")
            if name not in {"LICENSE", "VERSION", "THIRD_PARTY_NOTICES.md"} and not name.startswith("scripts/"):
                continue
            if ".." in name.split("/") or "\\" in name or ":" in name:
                raise ValueError("Unsafe archive entry.")
            files[name] = package.read(item)
    return files


def install_source(files):
    if CLIENT.exists():
        for name, expected in files.items():
            path = CLIENT / name
            if not path.is_file() or path.read_bytes() != expected:
                raise ValueError(f"Existing vendor/auday-skill differs from v{VERSION}. "
                                 "Back up and move it aside before retrying. No files replaced.")
        return
    CLIENT.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=CLIENT.parent) as temp:
        stage = Path(temp) / "auday-skill"
        for name, body in files.items():
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        stage.rename(CLIENT)


def check_local_status():
    # Even without --live the upstream status command checks other user roots.
    # Give it an empty temporary Windows profile, never the user's paired archive.
    with tempfile.TemporaryDirectory(dir=ROOT / "data") as temp:
        profile = Path(temp)
        home = profile / "archive"
        env = dict(os.environ, USERPROFILE=temp, HOME=temp, APPDATA=temp, LOCALAPPDATA=temp,
                   AUDAY_HOME=str(home), AUDAY_RUNTIME_ROOT=str(profile / "runtime"),
                   PYTHONUTF8="1", PYTHONNOUSERSITE="1", PYTHONPATH="", PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run(
            [PYTHON, CLIENT / "scripts" / "auday.py", "--home", home, "status"],
            cwd=temp, env=env, encoding="utf-8", capture_output=True, timeout=30, check=True,
        )
        status = json.loads(result.stdout)
        if status["phone"] != "not_probed" or status["cache"] or Path(status["dataRoot"]).resolve() != home:
            raise ValueError("Unexpected local status from the isolated Auday check.")


def main():
    uv = shutil.which("uv.exe") or ROOT / "data" / "uv.exe"
    if not Path(uv).is_file():
        raise ValueError("Run Start-VoiceDesk.cmd -InstallOnly first.")
    install_source(official_source())
    if not PYTHON.exists():
        subprocess.run([uv, "venv", "--python", "3.13", "--no-project", VENV], check=True)
    requirements = CLIENT / "scripts" / "requirements-windows-link.txt"
    subprocess.run([uv, "pip", "install", "--python", PYTHON, "--link-mode", "copy",
                    "--only-binary", ":all:", "--require-hashes", "-r", requirements], check=True)
    subprocess.run([PYTHON, "-I", "-c", "import ssl, zeroconf, ifaddr; assert ssl.HAS_PSK"], check=True)
    check_local_status()
    print(f"Auday v{VERSION} is ready. Local status passed. No device was contacted.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        sys.exit(f"Auday setup failed. {exc}")
