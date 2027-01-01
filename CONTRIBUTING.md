# 参与 VoiceDesk

[项目首页](README.md) · [架构导览](docs/architecture.md) · [隐私与安全](SECURITY.md) · [版本变化](CHANGELOG.md)

欢迎用合成数据复现问题、改善安装体验、完善可访问性，或提交单一目的的修复。涉及真实录音、人物或安全风险时，请先阅读[问题报告规则](SECURITY.md)。

## 建立独立开发环境

使用新的项目副本，避免在日常资料库上开发。以下命令在 Windows x64 的项目根目录运行。基础测试无需模型或手机。

```powershell
.\Start-VoiceDesk.cmd -InstallOnly
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p "test_*.py" -v
```

手工检查页面时，启动服务并在浏览器打开 [127.0.0.1:18765](http://127.0.0.1:18765/)。服务端和界面资源都在进程启动时加载。修改后要等任务结束，再停服和重启。

```powershell
.\Start-VoiceDesk.cmd -NoBrowser
Invoke-RestMethod http://127.0.0.1:18765/api/ui-version
.\Start-VoiceDesk.cmd -Stop
```

`short_version` 来自实际加载的前端资源哈希，可用来判断旧窗口是否仍显示先前界面。它不代表 Git 提交或后端版本。后端异常先看本机 `data/server-error.log`，只摘录经过脱敏的必要错误名称。

## 验证真实模型

先用 `.\Start-VoiceDesk.cmd -InstallModels` 准备模型，或附加 `-CPU`。测试使用 Windows 的普通话或英语合成声音，生成两个不同句子，在临时副本运行 API，然后清理临时目录。不会为你下载缺失的模型。

| 检查 | 命令 |
| --- | --- |
| 仅检查系统语音合成 | `.\.venv\Scripts\python.exe -B tests\manual_speech.py --tts-only` |
| Qwen、时间对齐与说话人候选 | `.\.venv\Scripts\python.exe -B tests\manual_speech.py` |
| 强制 Qwen 使用 CPU | `.\.venv\Scripts\python.exe -B tests\manual_speech.py --cpu` |
| 另测 MOSS，需 CUDA 和对应权重 | `.\.venv\Scripts\python.exe -B tests\manual_speech.py --moss` |

可传 `--models-dir` 指定独立模型根目录。测试核对识别文字、时间区间、授权检查、声纹登记与第二条录音中的相似候选。只有一个合成声音，结果不能代表多人会议中的识别准确率。

## 报告普通问题

在 [Issues](https://github.com/meta-tabchen/VoiceDesk/issues) 中给出以下信息。请使用全新资料库和虚构内容。

- Windows 版本、安装方式、CPU 或 CUDA 模式，以及界面短版本号。
- 能触发问题的最少步骤，注明是「本机录音」还是「手机档案」。
- 预期行为、实际行为和已脱敏的错误类型。可附合成示例的局部截图。

请勿附加个人路径、连接信息、原始日志、录音、数据库或诊断压缩包。

## 提交改动前

1. 将界面、核心逻辑和本机设置分开。路径通过 [local_settings.py](voicedesk/local_settings.py) 解析，缺少可选组件时保留基础工作台。
2. 给修复补充可重复的测试。修改人物归属时检查匿名分组和人工确认，修改安装器时检查空目录、重复执行与中断恢复。
3. 对界面修改，在空库和合成数据下检查宽窄窗口、键盘操作、错误提示及重复启动。
4. 查看 `git status --short`、`git diff --cached --stat` 和 `git diff --cached`。逐个检查待提交文件，特别是截图和新增脚本。不要提交运行目录、设备标识或下载的模型。
5. 在合并请求中描述变更、验证结果和未覆盖场景。若引入第三方文件，请列出来源、版本、适用许可与署名要求。
