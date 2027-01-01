# VoiceDesk

**English** · [简体中文](README.zh-CN.md)

**An open-source Windows companion for Auday. Sync recordings, manage speaker profiles and jump from a quote to the original audio.**

[![Windows checks](https://github.com/meta-tabchen/VoiceDesk/actions/workflows/windows.yml/badge.svg)](https://github.com/meta-tabchen/VoiceDesk/actions/workflows/windows.yml) [![License MIT](https://img.shields.io/badge/license-MIT-25785b)](LICENSE)

**[Download for Windows x64](https://github.com/meta-tabchen/VoiceDesk/releases/download/v0.2.0-rc.3/VoiceDesk-v0.2.0-rc.3.zip)** · [Quick start](#quick-start) · [Model experiments](docs/experiments.en.md) · [Release notes](https://github.com/meta-tabchen/VoiceDesk/releases/tag/v0.2.0-rc.3)

Who promised a first draft by Friday? Search your synced archive for “first draft”, open the matching hour and click a timestamp to hear the conversation around it. If you remember the person better than the wording, start from their profile.

![VoiceDesk timeline with an hourly recording overview](docs/images/home.png)

## Why VoiceDesk?

- **Open the connection screen, skip the file juggling.** Pair once and opt into automatic sync. VoiceDesk discovers your phone on the same network, checks for changes and resumes interrupted audio transfers.
- **Give recurring voices a name.** Review anonymous groups, add relationship tags and notes, then check suggested matches across recordings. Manual corrections take priority.
- **Trace a recap back to the source.** Browse by day or hour, read synced reflections and replay the exact passage. New recaps require a separately configured local AI service.
- **Start with a single file.** Transcribe locally, correct the text and export Markdown without an Auday account or cloud API key. Try Qwen on CPU or MOSS on compatible NVIDIA hardware.

> **v0.2.0-rc.3 · Community preview** with a Chinese interface. VoiceDesk is independent of Auday. Phone sync has been tested with simulated records. End-to-end pairing with a physical phone still needs verification.

## Which desktop tool fits?

| If you want to… | Start with |
| --- | --- |
| Use the official desktop app on an Apple silicon Mac | [Auday Desktop](https://auday.cn/desktop) |
| Ask a desktop agent to work with Auday sources on Mac or Windows | [Auday Skill](https://github.com/666ghj/auday-skill) |
| Browse a Windows timeline, review voices and edit transcripts directly | **VoiceDesk** uses Auday Skill for connectivity. No desktop AI agent is required for everyday use. |

### From “Speaker 03” to a person you can find again

1. Listen to several clips. A speaker number can change between recordings, and a group may contain more than one voice.
2. Add a name, relationship, tags and notes. With consent, enroll a voice manually or opt into reference selection from multiple named recordings.
3. Check suggested matches against the audio. Weak matches can stay anonymous. You can review past utterances by person and correct mistakes.
4. Turning off automatic enrollment clears automatic references and matches while keeping manual annotations. Do not use similarity scores for authentication.

### How much is automatic?

| When | What you do | What VoiceDesk does |
| --- | --- | --- |
| First connection | Pair on the same LAN, grant read-only access to text and audio, enable automatic sync | Remembers the paired service. Automatic sync is off by default. |
| Each session | Keep VoiceDesk running and open the Auday connection screen on your phone | Detects changes, fetches new recordings or resumes missing audio without duplicating active jobs. |
| After audio verification | Disconnect your phone if you like | A configured archive worker can continue locally. Explicit pauses are respected. |

Automatic archive re-transcription needs a separate GPU worker and a verified BF16 task plan. Standard setup does not provision this worker. Files imported directly stay separate from the phone timeline.

## Quick start

[Download the ZIP](https://github.com/meta-tabchen/VoiceDesk/releases/download/v0.2.0-rc.3/VoiceDesk-v0.2.0-rc.3.zip) and extract it to a new writable folder outside cloud sync. Initial setup needs internet access and prepares uv and Python.

| Goal | Run | Installs |
| --- | --- | --- |
| Full setup | Double-click `Install-VoiceDesk.cmd` | Workspace, phone sync, speaker models, Qwen and alignment. Adds CUDA PyTorch and MOSS on supported NVIDIA systems. |
| CPU only | `.\Install-VoiceDesk.cmd -CPU` in PowerShell | CPU PyTorch and Qwen, skips MOSS. |
| Preview the UI | Double-click `Start-VoiceDesk.cmd` | Workspace only, initially empty. |

Open [the local workspace](http://127.0.0.1:18765/). Once the models are ready, select **本机录音 → 导入音频** and import 10–20 seconds of clear speech you have permission to process. Click a timestamp to check the audio.

Use `Start-VoiceDesk.cmd` for later launches. Closing the window can leave the service running. After jobs finish, run `.\Start-VoiceDesk.cmd -Stop` to stop it.

### Does it use my GPU while idle?

Opening VoiceDesk or reading the status page does not load PyTorch or reserve a CUDA context. The dedicated desktop window requests software rendering. Sync checks and file transfers do not need model inference. New audio can trigger GPU work when automatic processing is configured. Running transcription or starting a local AI server can keep models in memory after a job. To release them, stop the AI service and close the workspace server once tasks finish.

The GPU name is a driver hint. A real transcription job verifies CUDA support. [How to check idle GPU use](docs/experiments.en.md#idle-gpu-check)

## Hardware and privacy

Windows x64, Python 3.12 and a separate Python 3.13 environment for sync. Qwen and the aligner need about 6 GB of weights. MOSS adds about 1.8 GB and needs BF16 support and a compatible CUDA 12.8 driver. Allow extra space for libraries, caches and recordings.

![Local settings and component status](docs/images/settings.png)

The workspace listens on loopback. Keep the entire project folder private after setup. Audio, transcripts, voiceprints and settings under `data/` are not encrypted by VoiceDesk. Check how any AI service handles your input before enabling it.

Developers can run `python scripts/check_summary.py` with `OPENAI_BASE_URL`, `OPENAI_MODEL` and `OPENAI_API_KEY` in the process environment. It makes two potentially billable requests with fictional text and does not read the recording library.

## Help improve VoiceDesk

If VoiceDesk helped you find a conversation, a **Star** helps other Windows users discover it. For [bug reports](https://github.com/meta-tabchen/VoiceDesk/issues), share your system, hardware and reproducible steps using synthetic data. Never attach private audio, transcripts, voiceprints or pairing files.

[Model experiments](docs/experiments.en.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [Setup guide (中文)](docs/guide.md) · [Architecture (中文)](docs/architecture.md)

## License and credits

Original VoiceDesk code is available under [MIT](LICENSE). Dependencies and models retain their own [licenses](docs/models.md). Thanks to [Auday Skill](https://github.com/666ghj/auday-skill), [Qwen](https://huggingface.co/Qwen) and [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx).

Maintained by [meta-tabchen](https://github.com/meta-tabchen) with engineering assistance from Codex (OpenAI).
