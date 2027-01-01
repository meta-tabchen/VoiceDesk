"""Install optional runtimes in the app environment. Run via Install-VoiceDesk.cmd."""
import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def main():
    if Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        sys.exit("Use Install-VoiceDesk.cmd in the application directory.")
    parser = argparse.ArgumentParser()
    for name in ("sync", "speaker", "models"):
        parser.add_argument("--" + name, action="store_true")
    args = parser.parse_args()
    uv = shutil.which("uv.exe") or ROOT/"data"/"uv.exe"
    py = sys.executable
    failed = []
    def run(title, *cmd):
        print(f"\n--- {title} ---", flush=True)
        try:
            subprocess.run(cmd, cwd=ROOT, check=True)
        except (OSError, subprocess.CalledProcessError):
            failed.append(title)
            return False
        return True
    if args.sync:
        run("Auday phone sync", py, "-B", "voicedesk/install_sync.py")
    if args.speaker:
        run("Speaker models and CPU check", py, "-B", "voicedesk/install_speaker.py")
    if args.models:
        gpu = shutil.which("nvidia-smi.exe")
        cuda = bool(os.getenv("VOICEDESK_OSS_CPU") != "1" and gpu and
                    subprocess.run([gpu, "-L"], capture_output=True).returncode == 0)
        variant = "cu128" if cuda else "cpu"
        pip = (uv, "pip", "install", "--python", py)
        if run("PyTorch " + variant, *pip, "--index", "https://download.pytorch.org/whl/" + variant,
               "torch==2.11.0+" + variant, "torchaudio==2.11.0+" + variant):
            if run("Transcription libraries", *pip, "-r", "requirements-models.txt"):
                run("Runtime check", py, "-I", "-c",
                    "import torch,torchaudio; from transformers import AutoProcessor, AutoModelForMultimodalLM, AutoModelForTokenClassification; print(torch.__version__,torch.cuda.is_available())" +
                    ("; assert torch.cuda.is_available(), 'Check NVIDIA driver or rerun with -CPU'" if cuda else ""))
        run("Download and verify ASR weights", py, "-B", "voicedesk/install_asr.py", *(["--moss"] if cuda else []))
    if failed:
        sys.exit("Incomplete components: " + ", ".join(failed) + ". Run again to resume.")
    print("Selected components verified.", flush=True)

if __name__ == "__main__":
    main()
