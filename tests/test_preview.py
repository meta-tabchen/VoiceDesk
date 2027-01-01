"""Smoke-test a disposable copy. Does not start a server or use paired devices."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

def test_clean_install():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(__file__).resolve().parents[1]
        for group in ("voicedesk", "web"):
            shutil.copytree(root/group, Path(temp)/group, ignore=shutil.ignore_patterns("__pycache__"))
        subprocess.run([sys.executable, "-B", "-c", CHECK], cwd=temp, check=True,
                       env={**os.environ, "PYTHONPATH":str(Path(temp)/"voicedesk"), "PYTHONUTF8":"1"})

CHECK = """
import sys
import app
from fastapi.testclient import TestClient
from pathlib import Path
origin = "http://127.0.0.1:18765"
with TestClient(app.app,base_url=origin) as c:
    assert c.get("/").status_code == 200
    assert c.get("/api/status").json()["archive_ready"] is False
    assert not c.get("/api/status").json()["moss_loaded"]
    assert "torch" not in sys.modules
    assert c.get("/api/recordings").json() == []
    assert c.get("/api/voice-terms").json()["lines"] == []
    assert c.get("/api/setup",headers={"Host":"invalid.example"}).status_code == 403
    assert c.get("/api/setup",headers={"Origin":"https://invalid.example"}).status_code == 403
    data = c.get("/api/setup").json()
    assert not data.pop("ready")["sync"]
    assert data["models_dir"] == data["auday_cli"] == data["sync_python"] == ""
    data["media_tags"] = ["demo", "demo"]
    assert c.put("/api/setup", json=data).status_code == 403
    assert c.put("/api/setup", json=data, headers={"Origin":origin}).status_code == 200
    assert c.get("/api/setup").json()["media_tags"] == ["demo"]
    assert c.put("/api/setup",json=dict(data,auday_cli="../invalid.py"),headers={"Origin":origin}).status_code == 422
    assert not Path("data/auday/default/connection.json").exists()
"""

if __name__ == "__main__":
    test_clean_install()
    print("Clean-install checks passed.")
