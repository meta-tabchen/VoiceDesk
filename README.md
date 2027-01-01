# VoiceDesk

**Windows 上的个人语音档案。** 从一段录音或 Auday 档案开始，按时间找回原话，听清谁说了什么，再把值得记住的片段整理成回顾。

[快速开始](#快速开始) · [使用与排错](docs/guide.md) · [模型与许可](docs/models.md) · [架构](docs/architecture.md) · [English](docs/README.en.md)

![VoiceDesk 时光首页](docs/images/home.png)

> **v0.2.0-rc.1 · 社区预览版**　VoiceDesk 是独立开发的非官方项目，与 Auday 官方没有隶属关系。

## 从声音到回顾

| 想做什么 | 从哪里开始 |
| --- | --- |
| 核对一段原话 | 在「本机录音」导入音频，点击转录旁的时间戳回听，修改文字后导出 Markdown。 |
| 确认谁在说话 | 先用匿名编号区分发言。获得授权后可登记声纹，用另一段录音查看相似候选。档案中的关系、标签和备注可在「人物」管理。 |
| 找回某天的事 | 连接 iPhone 后，在「时光」按日、按小时浏览已同步的档案。用「搜索」查找出处，回到原始记录核对。 |
| 整理当天的回顾 | 「每日回顾」可查看已同步内容。要另生成本机版本，需要单独配置本地 AI 服务，默认关闭。 |

## 快速开始

在 [GitHub 仓库](https://github.com/meta-tabchen/VoiceDesk) 选择 **Code → Download ZIP**，解压到 Windows x64 上的独立可写目录。避免使用云盘同步目录，也不要覆盖现有资料库。首次安装需要联网，脚本会自动准备 uv 和 Python。

| 使用方式 | 在项目目录中操作 | 会安装什么 |
| --- | --- | --- |
| 完整安装 | 双击 **`Install-VoiceDesk.cmd`** | 工作台、手机同步、说话人模型、转录与时间对齐。检测到 NVIDIA 环境时另装 CUDA 版 PyTorch 和 MOSS。 |
| 仅用 CPU | 在 PowerShell 运行 `.\Install-VoiceDesk.cmd -CPU` | 使用 CPU 版 PyTorch 和 Qwen，跳过 MOSS。 |
| 先看界面 | 双击 **`Start-VoiceDesk.cmd`** | 仅准备工作台。初始资料库为空，后续可[按需安装组件](docs/guide.md#按需安装)。 |

安装完成后，打开 [本机工作台](http://127.0.0.1:18765/)。装好模型后，建议先导入一段 **10 到 20 秒**的清晰单人录音。看到转录后，点时间戳核对原声。没有手机也能走完这一步。

日常双击 `Start-VoiceDesk.cmd`。**关闭窗口后服务仍可能运行。** 等任务结束，再用 `.\Start-VoiceDesk.cmd -Stop` 停止本目录的服务。切换到 CPU 时用 `.\Start-VoiceDesk.cmd -CPU` 重新启动。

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

## 许可与致谢

VoiceDesk 自有代码采用 [MIT 许可证](LICENSE)。依赖和模型由安装程序按需获取，沿用各自的条款。感谢 [Auday Skill](https://github.com/666ghj/auday-skill)、[Qwen](https://huggingface.co/Qwen)、[sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) 及其他上游项目。详见[来源、版本与许可](docs/models.md)。

项目归维护者 [meta-tabchen](https://github.com/meta-tabchen) 所有，由 Codex（OpenAI）协助工程开发。VoiceDesk 非 Auday 官方产品。
