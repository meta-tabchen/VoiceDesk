"""Install pinned, verified weights for VoiceDesk without loading CUDA.

Run python install_asr.py for Qwen3 ASR 1.7B and forced alignment.
For speaker diarization, run install_speaker.py separately.
Add --moss to also install MOSS. Only approved data files are fetched; no remote code.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import time
import urllib.request

from local_settings import MODELS


# Local subdirectory -> (upstream repository, revision, files with size and SHA-256).
MODELS_HF = {
    "qwen17": ("Qwen/Qwen3-ASR-1.7B-hf", "bcd2b5b7f32b480ab5790554cfa8347f246a14f3", {
        "chat_template.jinja": (1434, "f50e6b694fbf4a683206e37869990d68333fe95d285730f084c838a34b0d98c2"),
        "config.json": (2399, "117ac8e63e2af7cae3665e5a632d6eb03f5f384915519ceb6403c15ec6533f63"),
        "generation_config.json": (165, "9939fc9388b79bd70757f938b87381e817173d6a6158f5af6506c0b73e775c3c"),
        "model.safetensors": (4076193080, "2db53c7d81bd9b8cbc6a074e89be2c968a0d373fb4ee68bb1b1e14f7042dfee1"),
        "processor_config.json": (487, "bc0b230081b44e629dd5b9045b78495615c1831b4b9f4cffe97bd37e82a6156a"),
        "tokenizer.json": (11429653, "fe1fad59be22a41ee293363fcf95fdedbc7c93f3b49270b1d2e18bd1399a7a05"),
        "tokenizer_config.json": (998, "945e980986de2ca7768f3326bfdbb4fbea3406f972b8ae0be233089f2b253c11"),
    }),
    "aligner": ("Qwen/Qwen3-ForcedAligner-0.6B-hf", "c07281df297b9905d24a508279258cccf987a064", {
        "chat_template.jinja": (551, "59b5ae119bda7c00089bba5f49af775791ea67c7aeb7d2b828cddda9463121bf"),
        "config.json": (248029, "82ac390b36a8f80c5a0c4e202367debd149e5d8c30abe4cf5eed439101b1c5ce"),
        "model.safetensors": (1835545960, "00568245ceca5af1991d28562a75fe1ddc9bfeb041c27fda66947ea05c47fb86"),
        "processor_config.json": (487, "bc0b230081b44e629dd5b9045b78495615c1831b4b9f4cffe97bd37e82a6156a"),
        "tokenizer.json": (11429842, "cadfb9cbd9ff8f4e309075ec6a71b063295ff796afb4b5dbc0fd2873fbb301f2"),
        "tokenizer_config.json": (998, "945e980986de2ca7768f3326bfdbb4fbea3406f972b8ae0be233089f2b253c11"),
    }),
    "moss": ("itazap/MOSS-Transcribe-Diarize-HF", "df4bdbe3c5376de5029005b69a301286b1bb7f35", {
        "added_tokens.json": (707, "c0284b582e14987fbd3d5a2cb2bd139084371ed9acbae488829a1c900833c680"),
        "chat_template.jinja": (5693, "1754114da9a85e0a01ccf96f6d93f3b2185c249d5ed7379188651fb2b368f691"),
        "config.json": (2663, "deb955299b58827ab611c0958a0a983288b53917b35e248fa57ff906d909b791"),
        "generation_config.json": (148, "d58da7402f0a1468cbaa0f191c261974ff2fc75f05068c11b01dad801831d0c1"),
        "merges.txt": (1671853, "8831e4f1a044471340f7c0a83d7bd71306a5b867e95fd870f74d0c5308a904d5"),
        "model.safetensors": (1817111760, "2caea232f4ac46367ed97373542b92e4dc1fa11e4e30dfd5f6d874abb618d127"),
        "preprocessor_config.json": (315, "ba2e601484abc80f4cded977f9a4fd4a53175b7d35c2f2511f0cfc3a32ad2499"),
        "processor_config.json": (642, "a971ba57d7a0297899ae49b839e893f1e48bbcd967f426c7672c8bb744a7c7b5"),
        "special_tokens_map.json": (613, "76862e765266b85aa9459767e33cbaf13970f327a0e88d1c65846c2ddd3a1ecd"),
        "tokenizer.json": (11423344, "eb21895752d2380b32ae2e2c40905c7aa6c8e55c5e6ba33cd065bf77d4d53f74"),
        "tokenizer_config.json": (629, "c2b1d2044d9e24981d007980c849508ff61943ad84b9ec67fae6832ba1bf6e1b"),
        "vocab.json": (2776833, "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910"),
    }),
}

def verified(path, size, digest):
    if path.is_file() and path.stat().st_size == size:
        with path.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() == digest:
                return True
    return False


def fetch(url, path, size, digest):
    path.parent.mkdir(parents=True, exist_ok=True)
    if verified(path, size, digest):
        print(f"Verified {path.parent.name}/{path.name}", flush=True)
        return
    if path.exists():
        raise FileExistsError(f"Unexpected file {path}. Move it aside or select a clean model folder.")
    part = path.with_name(path.name + ".vd-part")
    label = f"{path.parent.name}/{path.name}"
    print(f"Downloading {label}", flush=True)
    for attempt in range(5):
        offset = part.stat().st_size if part.exists() else 0
        try:
            if offset < size:
                headers = {"Range": f"bytes={offset}-"} if offset else {}
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=60) as response:
                    if response.status == 200:
                        offset = 0
                    elif response.status != 206 or not response.headers.get("Content-Range", "").startswith(f"bytes {offset}-"):
                        raise OSError("Unexpected HTTP range")
                    last = time.monotonic()
                    with part.open("ab" if offset else "wb") as out:
                        while block := response.read(1024 * 1024):
                            if out.tell() + len(block) > size:
                                raise OSError("File larger than expected")
                            out.write(block)
                            if time.monotonic() - last > 10:
                                print(f"{label} {out.tell()/size:.1%}", flush=True)
                                last = time.monotonic()
            if part.stat().st_size < size:
                raise OSError("Incomplete download")
            if not verified(part, size, digest):
                part.unlink()
                raise OSError("SHA-256 verification failed")
            part.rename(path)
            return
        except (OSError, http.client.HTTPException) as e:
            if attempt == 4:
                raise RuntimeError(f"Failed to download {label}: {e}") from e
            print(f"Retry {label}: {e}", flush=True)
            time.sleep(2**attempt)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--moss", action="store_true", help="Also download MOSS")
    options = parser.parse_args()
    folders = ["qwen17", "aligner"] + (["moss"] if options.moss else [])
    print("Models:", MODELS, flush=True)
    with ThreadPoolExecutor(max_workers=5) as pool:
        jobs = {folder: [] for folder in folders}
        files = []
        for folder in folders:
            repo, revision, items = MODELS_HF[folder]
            for name, (size, sha) in items.items():
                files.append((size, f"https://huggingface.co/{repo}/resolve/{revision}/{name}",
                              MODELS / folder / name, sha))
        for size, url, path, sha in sorted(files, reverse=True):
            jobs[path.parent.name].append(pool.submit(fetch, url, path, size, sha))
        for folder in folders:
            for job in jobs[folder]:
                job.result()
            if folder == "moss":
                continue
            marker = MODELS / folder / "READY.txt"
            revision = MODELS_HF[folder][1]
            if not marker.exists() or marker.read_text().strip() != revision:
                marker.write_text(revision, encoding="ascii")
    print("Verified:", ", ".join(folders))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
