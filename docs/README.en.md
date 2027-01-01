# VoiceDesk for Windows

[中文首页](../README.md) · [Setup and FAQ](guide.md) · [Model sources](models.md) · [Architecture](architecture.md) · [Privacy](../SECURITY.md)

**v0.2.0-rc.1** is a community preview with a Chinese interface. VoiceDesk is an independent project unaffiliated with Auday.

![VoiceDesk home](images/home.png)

Import a recording, jump from a timestamp to the audio, correct a transcript and export Markdown. Optionally pair an iPhone to browse an Auday archive. Voice matches are suggestions. Confirm identities yourself and obtain consent before saving voiceprints.

## First run

1. Download the ZIP from [GitHub](https://github.com/meta-tabchen/VoiceDesk) and extract it into a new writable folder outside cloud sync on Windows x64. Initial setup needs internet access.
2. Double-click `Install-VoiceDesk.cmd` for the full setup. For CPU only, run `.\Install-VoiceDesk.cmd -CPU` in PowerShell. For a lightweight UI preview, double-click `Start-VoiceDesk.cmd` instead.
3. Open [the local workspace](http://127.0.0.1:18765/). After installing the models, choose **本机录音** and **导入音频** to try a short recording. No phone is required.

Qwen and its aligner require about 6 GB for model files. CUDA installation adds about 1.8 GB for MOSS. Allow more space for dependencies, caches and recordings. A local text generation service for reviews is optional and configured separately.

Launch with `Start-VoiceDesk.cmd`. Wait for jobs to finish, then run `.\Start-VoiceDesk.cmd -Stop` to stop the background server. Keep `data/`, logs, credentials, exports and recordings private. The app does not add encryption to the local files. Please use synthetic examples for [testing](../CONTRIBUTING.md).

Original project code is available under [MIT](../LICENSE). Third-party tools and models retain their own licenses. Maintained by [meta-tabchen](https://github.com/meta-tabchen) with engineering assistance from Codex (OpenAI).
