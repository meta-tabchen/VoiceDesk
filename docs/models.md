# 模型、工具与许可

[返回首页](../README.zh-CN.md) · [按需安装](guide.md#按需安装) · [代码结构](architecture.md)

VoiceDesk 的 [MIT 许可证](../LICENSE) 覆盖本项目自有代码。模型权重、转换产物、第三方程序和运行库分别遵循上游条款。下载位置和原始模型项目可能不同。自行分发时，请分别检查对应版本的模型卡、许可文件、署名和第三方声明。

## 转录与对齐

| 本机目录 | 模型与用途 | 模型卡标注 |
| --- | --- | --- |
| `models/qwen17/` | [Qwen3-ASR-1.7B-hf](https://huggingface.co/Qwen/Qwen3-ASR-1.7B-hf) 将语音转为文字，支持 CPU 和 CUDA | Apache-2.0 |
| `models/aligner/` | [Qwen3-ForcedAligner-0.6B-hf](https://huggingface.co/Qwen/Qwen3-ForcedAligner-0.6B-hf) 结合音频与转录计算时间位置 | Apache-2.0 |
| `models/moss/` | [itazap/MOSS-Transcribe-Diarize-HF](https://huggingface.co/itazap/MOSS-Transcribe-Diarize-HF) 同时输出转录、时间和说话人标签。安装器仅为 CUDA 环境额外下载 | Apache-2.0 |

[voicedesk/install_asr.py](../voicedesk/install_asr.py) 列出各仓库固定的提交、文件大小与 SHA-256。Qwen 与对齐模型约占 6 GB，MOSS 另约 1.8 GB。安装器完成校验后写入就绪标记，请勿手工创建 `READY.txt` 跳过下载或验证。生成回顾使用另行配置的文本模型。

## 语音活动与说话人

| 组件 | 作用与下载来源 | 上游许可说明 |
| --- | --- | --- |
| CAMPPlus | [sherpa-onnx 说话人模型](https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-recongition-models)，提取用于相似度比较的声纹向量 | [3D-Speaker 项目](https://github.com/modelscope/3D-Speaker#license) 标注 Apache-2.0，具体转换文件请另核对来源 |
| pyannote segmentation 3.0 | [sherpa-onnx 说话人分段模型](https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-segmentation-models)，在 Qwen 路径中定位发言区间 | [原模型卡](https://huggingface.co/pyannote/segmentation-3.0) 标注 MIT，原站另有访问条件 |
| ReDimNet2+ | [suprim/redimnet2-plus-onnx](https://huggingface.co/suprim/redimnet2-plus-onnx)，用于档案声纹参考 | 模型卡标注 Apache-2.0，另见仓库的 LICENSE 和 NOTICE |
| Silero VAD | [sherpa-onnx 语音模型](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models)，检测语音区间 | [Silero VAD](https://github.com/snakers4/silero-vad) 标注 MIT |

安装位置为 `models/official/` 和 `models/vad/`。固定下载地址、预期摘要和可识别的旧版本见 [voicedesk/install_speaker.py](../voicedesk/install_speaker.py)。[sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) 的运行库许可与各权重的许可需要分别核对。

## 手机同步与运行环境

- [Auday Skill v0.9.2](https://github.com/666ghj/auday-skill/tree/v0.9.2) 提供 Windows 工作流连接。见 [MIT 许可](https://github.com/666ghj/auday-skill/blob/v0.9.2/LICENSE) 和 [第三方声明](https://github.com/666ghj/auday-skill/blob/v0.9.2/THIRD_PARTY_NOTICES.md)。[安装脚本](../voicedesk/install_sync.py) 检查源码包与提交标识，在 `.sync-venv/` 安装连接依赖。
- [uv](https://github.com/astral-sh/uv) 管理 Python 与依赖。安装器优先复用当前系统可找到的 uv，缺失时下载并检查 Windows x64 程序包。端口、运行环境及启动参数见 [Start-VoiceDesk.ps1](../Start-VoiceDesk.ps1)。
- 依赖版本见 [工作台依赖](../requirements.txt)、[转录依赖](../requirements-models.txt) 与 [组件安装器](../voicedesk/install_components.py)。PyTorch 由安装器从[上游分发源](https://download.pytorch.org/whl/)选择 CPU 或 cu128 构建。

更换模型根目录时，选择包含 `qwen17/`、`aligner/`、`official/` 等子目录的上级文件夹。安装器可能向指定目录写入文件，建议使用独立目录。
