# VoiceDesk

[English](README.md) · **简体中文**

**Windows 上的开源语音工作台，支持 Auday 自动同步、本地转录和跨录音声纹管理。**

[![Windows checks](https://github.com/meta-tabchen/VoiceDesk/actions/workflows/windows.yml/badge.svg)](https://github.com/meta-tabchen/VoiceDesk/actions/workflows/windows.yml) [![License MIT](https://img.shields.io/badge/license-MIT-25785b)](LICENSE)

**[下载 Windows 预览版](https://github.com/meta-tabchen/VoiceDesk/releases/download/v0.2.0-rc.3/VoiceDesk-v0.2.0-rc.3.zip)** · [快速开始](#快速开始) · [模型怎么选](docs/experiments.md)

用 iPhone 录了一天，在 Windows 上怎么找到某个人说的那句话？配对后打开 Auday 接入页，VoiceDesk 会自动同步新增录音。打开「人物」，选中已命名的说话人，沿时间线点回原声。

开完会，只记得有人提过“周五前发第一版”。打开同步后的档案，搜“第一版”，点时间戳听前后两句，就能核对是谁说的、当时答应了什么。

![VoiceDesk 时光首页，按日期和小时浏览录音](docs/images/home.png)

## 为什么用 VoiceDesk

- **录音留在电脑上。** 装好模型后，本机转录、分段和回听无需云端 API Key。没有 Auday 账号也能导入文件、校对文字、导出 Markdown。
- **名字可以慢慢补。** 先用编号区分发言，再给常遇到的人加姓名、关系和备注。经授权可登记声纹，在另一段录音里查看相似候选，人工纠正优先。
- **从一天缩小到一句话。** 用 Auday 的人可以按天、按小时浏览同步档案，读回顾，再回到原话核对。生成新回顾需要另配本地 AI 服务。
- **普通电脑也能开始。** CPU 可用 Qwen，兼容的 NVIDIA 显卡可选 MOSS。两条路径怎么选，见[实测结果与复测步骤](docs/experiments.md)。

> **v0.2.0-rc.3 · 独立社区项目**　与 Auday 官方无隶属关系。手机同步已做模拟测试，真机配对仍待验证。单独导入的文件和手机时间线分开管理。

## 已经在用 Auday，为什么还要装 VoiceDesk？

| 你的使用习惯 | 适合的工具 |
| --- | --- |
| 在 Apple 芯片 Mac 上用官方桌面应用同步和分析 | [Auday Desktop](https://auday.cn/desktop) |
| 在 Windows 或 Mac 上让桌面 AI 助手查询 Auday 档案、引用出处 | [Auday Skill](https://github.com/666ghj/auday-skill) |
| 在 Windows x64 上直接看时间线、管理人物和声纹、校对转录 | **VoiceDesk**，沿用 Auday Skill 的连接能力，日常操作无需启动 AI 助手 |

### 从「说话人 03」到能查找的人物档案

1. **先核对。** 点开匿名编号，听几段原音。同一编号可能混入不同的人，跨录音也可能换号。
2. **再登记。** 为确认过的人填写姓名、关系、标签和人物备注。得到本人授权后，可手动登记声纹，或让系统从多段已命名录音里筛选参考片段。
3. **下次再见。** 在另一段录音中检查候选，区分声纹推测与人工确认。证据不足时保留匿名。按人物回看发言，发现错误可纠正。
4. **随时收回。** 关闭自动登记会清除自动参考和匹配记录，保留人工标注。请勿将相似度用于身份认证。

### 自动同步，每次都要做什么？

| 什么时候 | 你做什么 | VoiceDesk 做什么 |
| --- | --- | --- |
| 第一次 | 在同一局域网配对 iPhone，授予文字和音频只读权限，开启「自动同步与处理」 | 记住已配对的服务。自动同步默认关闭 |
| 日常 | 保持电脑服务运行，在手机上打开接入页 | 发现设备，检查变化，增量下载或续传。已有同步任务时不会重复启动 |
| 原音校验完成后 | 可以断开手机 | 已配置兼容 GPU 历史任务的电脑可继续本地处理。手动暂停的任务保持暂停 |

标准安装支持自动同步。**自动批量重转录需要另行配置历史处理环境和已验证的 BF16 任务计划**，只安装桌面版不会自动重跑全部录音。详见[同步说明](docs/guide.md)和[实验验证](docs/experiments.md)。

## 快速开始

[下载 ZIP](https://github.com/meta-tabchen/VoiceDesk/releases/download/v0.2.0-rc.3/VoiceDesk-v0.2.0-rc.3.zip)，解压到 Windows x64 上的独立可写目录。避免使用云盘同步目录，也不要覆盖现有资料库。首次安装需要联网，脚本会自动准备 uv 和 Python。

| 使用方式 | 在项目目录中操作 | 会安装什么 |
| --- | --- | --- |
| 完整安装 | 双击 **`Install-VoiceDesk.cmd`** | 工作台、手机同步、说话人模型、转录与时间对齐。检测到 NVIDIA 环境时另装 CUDA 版 PyTorch 和 MOSS。 |
| 仅用 CPU | 在 PowerShell 运行 `.\Install-VoiceDesk.cmd -CPU` | 使用 CPU 版 PyTorch 和 Qwen，跳过 MOSS。 |
| 先看界面 | 双击 **`Start-VoiceDesk.cmd`** | 仅准备工作台。初始资料库为空，后续可[按需安装组件](docs/guide.md#按需安装)。 |

安装完成后，打开 [本机工作台](http://127.0.0.1:18765/)。装好模型后，建议先导入一段 **10 到 20 秒**的清晰单人录音。看到转录后，点时间戳核对原声。没有手机也能走完这一步。

日常双击 `Start-VoiceDesk.cmd`。**关闭窗口后服务仍可能运行。** 等任务结束，再用 `.\Start-VoiceDesk.cmd -Stop` 停止本目录的服务。切换到 CPU 时用 `.\Start-VoiceDesk.cmd -CPU` 重新启动。

### 开着工作台会占显存吗？

启动和刷新状态页时，服务不会加载 PyTorch 或创建 CUDA 上下文。独立窗口请求使用软件渲染。检查同步状态和传输文件无需模型推理。已配置自动处理时，新增录音可触发 GPU 任务。转录或启动本地 AI 后，模型可能继续驻留。需要释放显存时，先停本地 AI 服务，再等任务完成后关闭工作台服务。

界面中的显卡型号来自驱动查询，实际 CUDA 能力在运行任务时验证。[如何检查待机显存](docs/experiments.md#待机显存检查)

## 设备与空间

- **系统**　Windows x64、Windows PowerShell。工作台使用 Python 3.12，手机同步使用单独的 Python 3.13 环境。启动器优先使用 Edge 或 Chrome。
- **转录**　Qwen 支持 CPU，处理长录音会更慢。MOSS 需要支持 BF16 的 NVIDIA 显卡和兼容 CUDA 12.8 版 PyTorch 的驱动。尚未建立最低内存或显存配置表。
- **存储**　Qwen 和对齐模型约 6 GB，MOSS 另需约 1.8 GB。还要预留运行库、下载缓存、音频原件和处理副本的空间。
- **可选服务**　手机同步需要支持工作流连接的 Auday 和同一局域网。完整安装不包含生成回顾的语言模型服务。

![设置中的本机配置与组件状态](docs/images/settings.png)

## 数据在哪里

服务只监听 `127.0.0.1:18765`。录音、声纹、转录和设置保存在项目下的 `data/`。请把整个工作目录视为私人资料，导出的明文文件也一样。手机配对和本地 AI 需要分别启用。使用第三方本地服务前，请确认它如何处理输入。

[数据保护与问题报告](SECURITY.md) · [常见问题](docs/guide.md#常见问题) · [开发与测试](CONTRIBUTING.md) · [版本变化](CHANGELOG.md)

## 声纹与隐私

在「本机配置」中手动开启自动登记前，请取得相关人员的授权。VoiceDesk 会在已命名人物的多段录音中排除重叠、削波与低质量片段，比较两种声纹模型。跨录音证据不足时保留匿名编号。关闭此选项会清除自动参考和匹配记录，保留人工标注。

应用的回顾功能默认使用本机服务。开发者可另行运行 `python scripts/check_summary.py`，用虚构文本检查外部兼容接口的小时和全天总结。该脚本只读取进程环境中的 `OPENAI_BASE_URL`、`OPENAI_MODEL` 和 `OPENAI_API_KEY`，可能产生两次调用费用，不读取录音库。

## 一起改进

如果 VoiceDesk 帮你找回了一段重要的对话，欢迎点亮 **Star**。试用中遇到问题，请在 [Issues](https://github.com/meta-tabchen/VoiceDesk/issues) 留下系统版本、CPU 或显卡型号和复现步骤。请勿上传私人录音、转录、声纹或配对文件。

[使用与排错](docs/guide.md) · [模型与许可](docs/models.md) · [架构](docs/architecture.md) · [贡献指南](CONTRIBUTING.md) · [安全反馈](SECURITY.md)

## 许可与致谢

VoiceDesk 自有代码采用 [MIT 许可证](LICENSE)。依赖和模型由安装程序按需获取，沿用各自的条款。感谢 [Auday Skill](https://github.com/666ghj/auday-skill)、[Qwen](https://huggingface.co/Qwen)、[sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) 及其他上游项目。详见[来源、版本与许可](docs/models.md)。

项目归维护者 [meta-tabchen](https://github.com/meta-tabchen) 所有，由 Codex（OpenAI）协助工程开发。VoiceDesk 非 Auday 官方产品。
