r"""Actual local ASR and speaker API smoke test in a disposable copy.

Run with .venv\Scripts\python.exe -B tests/manual_speech.py [--models-dir PATH] [--moss].
Only generated speech is uploaded to the in-process FastAPI test client.
"""
import argparse
import difflib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import wave

ROOT = Path(__file__).resolve().parents[1]
QWEN = "Qwen/Qwen3-ASR-1.7B"
MOSS = "itazap/MOSS-Transcribe-Diarize-HF"
NAME = "Synthetic narrator"
TEXT = {
    "zh": [
        "今天早上，小狐狸坐着蓝色的小船，穿过安静的森林。它在河边发现了一座木桥，桥的另一边开满了金黄色的花。",
        "明天下午，月亮图书馆会举办一场音乐会。小兔子准备演奏钢琴，小熊带来一把吉他，朋友们都很期待这次表演。",
    ],
    "en": [
        "This morning a little fox took a blue boat through the quiet forest. A wooden bridge crossed the river, and golden flowers covered the far shore.",
        "Tomorrow afternoon the library on the moon will host a concert. A rabbit will play the piano, a bear will bring a guitar, and all their friends are excited.",
    ],
}

TTS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$reader = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $voices = $reader.GetInstalledVoices() | Where-Object Enabled | ForEach-Object VoiceInfo
    $voice = $voices | Where-Object { $_.Culture.Name -eq 'zh-CN' } | Select-Object -First 1
    if (!$voice) { $voice = $voices | Where-Object { $_.Culture.Name -like 'en-*' } | Select-Object -First 1 }
    if (!$voice) { throw 'Please install a Windows Mandarin or English speech voice.' }
    $reader.SelectVoice($voice.Name)
    $lang = $voice.Culture.TwoLetterISOLanguageName
    $lines = (Get-Content -LiteralPath .\lines.json -Raw -Encoding UTF8 | ConvertFrom-Json).$lang
    for ($i=0; $i -lt 2; $i++) {
        $reader.SetOutputToWaveFile((Join-Path (Get-Location) "voice$i.wav"))
        $reader.Speak($lines[$i])
        $reader.SetOutputToNull()
    }
    Write-Output $lang
} finally { $reader.Dispose() }
"""


def synthesize(folder):
    (folder / "lines.json").write_text(json.dumps(TEXT), encoding="utf-8")
    proc = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", TTS],
                          cwd=folder, stdout=subprocess.PIPE, check=True, timeout=60)
    lang = proc.stdout.decode("ascii").strip()
    assert lang in TEXT
    for i in range(2):
        with wave.open(str(folder / f"voice{i}.wav"), "rb") as wav:
            duration = wav.getnframes() / wav.getframerate()
            assert 4 < duration < 30, duration
            print(f"Windows TTS {lang} clip {i + 1}: {duration:.2f}s", flush=True)
    assert (folder / "voice0.wav").read_bytes() != (folder / "voice1.wav").read_bytes()
    return lang


def checked(response):
    if response.status_code != 200:
        raise RuntimeError(f"{response.request.url.path} HTTP {response.status_code} {response.text[:800]}")
    return response.json()


def upload(client, model, index, reference):
    wav = Path(f"voice{index}.wav")
    recording = checked(client.post("/api/recordings", data={"model": model},
                                    files={"file": (wav.name, wav.read_bytes(), "audio/wav")}))
    assert recording["status"] == "completed" and recording["engine"] == model
    segments = recording["segments"]
    assert segments, "No transcribed segments"
    durations = {}
    for segment in segments:
        start, end = segment["start"], segment["end"]
        assert 0 <= start < end <= recording["duration"] + .1, (start, end)
        label = segment["speaker"]
        if label and label != "未知":
            durations[label] = durations.get(label, 0) + end - start
    transcript = "".join(s["text"] for s in segments)
    def normalize(text):
        return "".join(c for c in text.casefold() if c.isalnum())
    similarity = difflib.SequenceMatcher(None, normalize(reference), normalize(transcript)).ratio()
    print(f"{model} clip {index + 1}: {len(segments)} segments, text similarity {similarity:.3f}, "
          f"speaker seconds {durations}, transcript {transcript}", flush=True)
    assert similarity >= .45, "Transcript diverged from the synthetic prompt"
    assert durations and max(durations.values()) >= 3, "No three-second speaker cluster"
    return "/api/recordings/" + recording["id"], max(durations, key=durations.get)


def exercise(model, lang):
    # Executed only in a new interpreter in the temporary project.
    from fastapi.testclient import TestClient
    import app
    assert app.ROOT == Path.cwd().resolve() and app.DATA == Path.cwd().resolve() / "data"
    assert not app.ACCEL_ENABLED
    origin = "http://127.0.0.1:18765"
    with TestClient(app.app, base_url=origin, headers={"Origin": origin}) as client:
        assert checked(client.get("/api/recordings")) == []
        assert checked(client.get("/api/profiles")) == []
        first, speaker = upload(client, model, 0, TEXT[lang][0])
        if model == QWEN:
            import qwen_engine
            assert qwen_engine._align is not None and qwen_engine._current == QWEN
        enrollment = dict(speaker=speaker, name=NAME, enroll=True)
        assert client.post(first + "/identify", json=enrollment).status_code == 400
        assert checked(client.get("/api/profiles")) == []
        named = checked(client.post(first + "/identify", json={**enrollment, "consent": True}))
        assert any(s["confirmed_name"] == NAME for s in named["segments"])
        profiles = checked(client.get("/api/profiles"))
        assert len(profiles) == 1 and profiles[0]["name"] == NAME and profiles[0]["samples"] == 1
        second, label = upload(client, model, 1, TEXT[lang][1])
        assert second != first
        suggestions = checked(client.get(second + "/suggest", params={"speaker": label}))["suggestions"]
        assert suggestions and suggestions[0]["name"] == NAME, suggestions
        score = suggestions[0]["score"]
        print(f"{model} independent clip speaker cosine {score:.4f}", flush=True)
        # One synthetic voice is a smoke check, not a calibrated identification benchmark.
        assert math.isfinite(score) and .35 <= score <= 1.0001, score
        assert all(not s["confirmed_name"] for s in checked(client.get(second))["segments"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models-dir", "--models", type=Path, default=ROOT / "models")
    parser.add_argument("--moss", action="store_true", help="Also run MOSS on CUDA")
    parser.add_argument("--cpu", action="store_true", help="Force Qwen onto the CPU")
    parser.add_argument("--tts-only", action="store_true", help="Check Windows voices without loading models")
    args = parser.parse_args()
    if args.moss and args.cpu:
        parser.error("--moss requires CUDA")
    with tempfile.TemporaryDirectory(prefix="voicedesk-speech-") as temp:
        base = Path(temp)
        lang = synthesize(base)
        if args.tts_only:
            return
        for model in ([QWEN, MOSS] if args.moss else [QWEN]):
            folder = base / ("qwen" if model == QWEN else "moss")
            data = folder / "data"
            data.mkdir(parents=True)
            shutil.copyfile(__file__, folder / "test_speech.py")
            for group in ("voicedesk","web"):
                shutil.copytree(ROOT/group,folder/group,ignore=shutil.ignore_patterns("__pycache__"))
            for wav in base.glob("voice*.wav"):
                shutil.copyfile(wav, folder / wav.name)
            config = {"models_dir": str(args.models_dir.resolve())}
            (data / "setup.json").write_text(json.dumps(config), encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith(("VOICEDESK_", "AUDAY_"))}
            env.update(PYTHONUTF8="1", PYTHONPATH=str(folder/"voicedesk"), PYTHONNOUSERSITE="1", HF_HUB_OFFLINE="1",
                       HF_HOME=str(data / "hf"), TORCH_HOME=str(data / "torch"))
            if args.cpu:
                env.update(VOICEDESK_OSS_CPU="1", CUDA_VISIBLE_DEVICES="")
            check = "import sys; from test_speech import exercise; exercise(*sys.argv[1:])"
            subprocess.run([sys.executable, "-B", "-c", check, model, lang],
                           cwd=folder, env=env, check=True)
    print("Synthetic speech checks passed.")


if __name__ == "__main__":
    main()
