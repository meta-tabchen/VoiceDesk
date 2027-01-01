"""Install VoiceDesk speaker models from public sources and test on synthetic audio."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.request import urlopen

from local_settings import MODELS, ROOT

SHERPA = "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
SEGMENT = "sherpa-onnx-pyannote-segmentation-3-0"
# File, public URL, expected bytes and SHA-256. The pyannote digest here is for
# the FP32 model. Its bzip2 container is checked separately before parsing.
ASSETS = [
    ("official/campplus-zh-en-16k-advanced.onnx",
     SHERPA + "speaker-recongition-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
     28281165, "53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b"),
    ("official/pyannote-segmentation-3.0-fp32.onnx",
     SHERPA + f"speaker-segmentation-models/{SEGMENT}.tar.bz2",
     5992913, "220ad67ca923bef2fa91f2390c786097bf305bceb5e261d4af67b38e938e1079"),
    ("vad/silero_vad.onnx", SHERPA + "asr-models/silero_vad.onnx",
     643854, "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6"),
    # Lab260 ReDimNet2+ LMFT, FP32. VoiceDesk applies L2 normalization.
    ("official/redimnet2plus-lmft-16k-4s.onnx",
     "https://huggingface.co/suprim/redimnet2-plus-onnx/resolve/"
     "9a2023b6956223baf85591b2db7ee62ae63c3603/speaker/redimnet2_plus_fp32.onnx",
     50994943, "567e20568262b39b1d78fb34d0b783759ce33a8033fb6fdc0436a6bd315e17ec"),
]
ARCHIVE = (6958444, "24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488")
# Accept the previous verified CAMPPlus export and the original fixed-length
# ReDimNet2+ ONNX when checking a user-supplied model folder.
ALTERNATES = {
    "campplus-zh-en-16k-advanced.onnx":
        (28281164, "aa3cfc16963a10586a9393f5035d6d6b57e98d358b347f80c2a30bf4f00ceba2"),
    "redimnet2plus-lmft-16k-4s.onnx":
        (50988621, "5fdfa3984b1e93e31d9995adb94ba85eb62be44805075ff2f38b1ab9259500f1"),
}
RUNTIME = {"sherpa-onnx": "2.0.4", "onnxruntime": "1.24.4"}


def runtime(check):
    needed = []
    for package, pin in RUNTIME.items():
        try:
            if version(package) == pin:
                continue
        except PackageNotFoundError:
            pass
        needed.append(f"{package}=={pin}")
    if not needed:
        return
    if check:
        raise RuntimeError(f"Missing dependencies: {needed}")
    if Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        raise RuntimeError(r"Use .venv\Scripts\python.exe install_speaker.py")
    uv = shutil.which("uv") or ROOT / "data/uv.exe"
    if not Path(uv).is_file():
        raise RuntimeError("Run Start-VoiceDesk.cmd -InstallOnly first.")
    subprocess.run([uv, "pip", "install", "--link-mode", "copy", "--python",
                    sys.executable, *needed], check=True)


def verify(path, size, digest):
    alternate = ALTERNATES.get(path.name)
    if alternate and path.is_file() and path.stat().st_size == alternate[0]:
        size, digest = alternate
    if path.is_file() and path.stat().st_size == size:
        with path.open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() == digest:
                return
    raise ValueError(f"Size or SHA-256 mismatch for {path.name}. Existing files are preserved.")


def fetch(url, path, size, digest):
    for attempt in range(3):
        try:
            with urlopen(url, timeout=90) as source, path.open("wb") as dest:
                while block := source.read(1024 * 256):
                    if dest.tell() + len(block) > size:
                        raise ValueError(f"Unexpected size for {path.name}")
                    dest.write(block)
            verify(path, size, digest)
            return
        except OSError:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def install(asset, check=False):
    name, url, size, digest = asset
    target = MODELS / name
    if target.exists() or check:
        if not target.is_file():
            raise FileNotFoundError(name)
        verify(target, size, digest)
    else:
        print(f"Downloading {name}", flush=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            model = Path(tmp) / target.name
            if url.endswith(".tar.bz2"):
                archive = Path(tmp) / "segmentation.tar.bz2"
                fetch(url, archive, *ARCHIVE)
                with tarfile.open(archive, "r:bz2") as bundle:
                    member = bundle.getmember(SEGMENT + "/model.onnx")
                    if not member.isfile() or member.size != size:
                        raise ValueError("Unexpected segmentation file")
                    with bundle.extractfile(member) as src, model.open("wb") as out:
                        shutil.copyfileobj(src, out)
                verify(model, size, digest)
            else:
                fetch(url, model, size, digest)
            model.rename(target)
    print(f"Verified {name}", flush=True)


def smoke_test():
    import numpy as np
    from history_worker import embed
    from long_audio import speech_spans
    from qwen_engine import diarize

    samples = np.random.default_rng(17).normal(0, .02, 64000).astype(np.float32)
    pair = embed(samples)
    if (pair is None or pair.shape != (2, 192) or
            not np.allclose(np.linalg.norm(pair, axis=1), 1., atol=1e-5)):
        raise RuntimeError("Invalid speaker embeddings")
    silence = np.zeros(16000 * 12, dtype=np.float32)
    if speech_spans(silence) or diarize(silence):
        raise RuntimeError("Unexpected speech on silence")
    print("CPU check passed: two 192-dimensional embeddings, segmentation and VAD.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Offline verification only")
    args = parser.parse_args()
    runtime(args.check)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda asset: install(asset, args.check), ASSETS))
    smoke_test()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        sys.exit(f"Speaker setup failed: {exc}")
