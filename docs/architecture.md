# 架构与数据流

[返回首页](../README.zh-CN.md) · [安装与排错](guide.md) · [模型路径](models.md) · [开发调试](../CONTRIBUTING.md)

## 目录

| 目录 | 职责 |
| --- | --- |
| `voicedesk/` | FastAPI 服务、模型适配、同步、归档与后台任务 |
| `web/` | 浏览界面和阅读器，无需 Node.js |
| `tests/` | 离线回归和可选语音验收 |
| `scripts/` | 发布前隐私检查、独立模型测试 |
| `data/` · `models/` · `vendor/` | 本机生成或下载，不纳入版本控制 |

## 两个入口

```mermaid
flowchart TD
    UI["本机浏览器"] --> API["FastAPI · 127.0.0.1:18765"]
    API --> Local["本机录音"]
    Local --> Q["Qwen · 对齐 · 说话人分段"]
    Local --> M["MOSS · 带说话人的转录"]
    Q --> DB["原件、播放副本、转录与本机声纹"]
    M --> DB
    API --> Bridge["同步桥接程序"]
    Bridge --> CLI["独立 Python 环境 · Auday CLI"]
    CLI --> Archive["手机档案与已授权音频"]
    Archive --> Views["时光、搜索、人物与回顾"]
    Views -. 明确启用后 .-> LLM["本机文本模型服务"]
```

浏览器连接本机服务，手机通过同步客户端与电脑通信。配对不需要对局域网开放工作台端口。「本机录音」与「手机档案」的入口、数据库和处理流程不同，排查问题时先确认记录来自哪里。

## 代码导航

| 范围 | 入口 | 关键行为 |
| --- | --- | --- |
| 启动 | [Start-VoiceDesk.ps1](../Start-VoiceDesk.ps1) | 准备虚拟环境，核对端口所属进程，等待 UI 版本接口，尝试复用专用浏览器窗口 |
| 工作台 | [index.html](../web/index.html) · [ui_shell.py](../voicedesk/ui_shell.py) | 组合页面、样式与脚本。启动时计算界面版本，修改文件后重启服务 |
| 本机配置 | [local_settings.py](../voicedesk/local_settings.py) · [setup_routes.py](../voicedesk/setup_routes.py) | 读取 `data/setup.json`，保存前校验本机路径与请求来源 |
| 录音与声纹 | [voicedesk/app.py](../voicedesk/app.py) · [qwen_engine.py](../voicedesk/qwen_engine.py) | 解码为 16 kHz 单声道，转录并保存片段。声纹登记和相似候选查询是两个独立操作 |
| 同步 | [auday_bridge.py](../voicedesk/auday_bridge.py) · [auday_sync_fast.py](../voicedesk/auday_sync_fast.py) | 在独立进程调用上游客户端，按授权范围获取档案与音频 |
| 档案与人物 | [parity_routes.py](../voicedesk/parity_routes.py) · [person_context.py](../voicedesk/person_context.py) · [voice_visibility.py](../voicedesk/voice_visibility.py) | 读取档案、人物备注和处理状态，区分局部匿名分组与已确认身份 |
| 搜索与回顾 | [assistant_engine.py](../voicedesk/assistant_engine.py) · [insights_engine.py](../voicedesk/insights_engine.py) · [period_summaries.py](../voicedesk/period_summaries.py) | 检索引用、组织回顾材料、读取已保存的周期总结 |
| 导出 | [export_routes.py](../voicedesk/export_routes.py) · [archive_export.py](../voicedesk/archive_export.py) | 按选择范围生成明文导出文件 |

## 本机数据

- `data/voicedesk.sqlite` 保存直接导入的录音索引、转录片段和本机声纹。`data/originals/` 保存原件，`data/audio/` 保存播放副本。
- `data/auday/` 是本项目的手机同步工作区。历史重转录、人物归属和回顾会按需产生其他数据库。空库缺少这些文件是正常状态。
- `data/browser/`、`data/server.log`、`data/server-error.log` 和 `tmp/` 可能含本地活动痕迹。请遵守[数据保护说明](../SECURITY.md)。
- `models/`、`vendor/`、`.venv/` 和 `.sync-venv/` 由安装过程准备。不要将运行目录直接打包为源码。

## 预览范围

标准安装面向原生 Windows。本地短录音转录与手机档案的历史批处理使用不同运行路径。仓库保留部分 WSL 加速、历史队列、声纹实验和复核模块。完整安装不包含这些独立服务、验证产物或预先生成的人物关系。看到相关代码或入口，并不表示对应后台已就绪。
