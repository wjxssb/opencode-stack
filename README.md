# OpenCode Stack

一整套日常在用的 OpenCode 工作环境，拆成三个可以分开安装的部分：

| 部分 | 跑在哪 | 做什么 | 安装 |
|---|---|---|---|
| **工作站** `workstation/` | 一台 Ubuntu 24.04 桌面电脑（x86_64） | 自编译的 OpenCode Core 和全部插件、MCP、代理浏览器、侧栏与代理屏幕、记忆、Kernel、桌面程序（GIMP / Kdenlive / Blender）、所有 systemd 服务和配置 | [docs/WORKSTATION.md](docs/WORKSTATION.md) |
| **GPU 节点** `gpu-node/` | 另一台带 NVIDIA 显卡的 Linux（参考机：Debian 13 + Tesla V100 16 GB） | 语音识别（语音输入）、向量嵌入/重排/文档解析（记忆召回和文档）、FLUX 出图 | [docs/GPU-NODE.md](docs/GPU-NODE.md) |
| **手表** `watch/` | 三星 Galaxy Watch（Wear OS）+ 工作站上的网关 | 在手表上用 OpenCode：会话、确认、终端、工作台窗口、文件、电脑游戏与桌面串流 | [docs/WATCH.md](docs/WATCH.md) |

三部分是**分开的服务**：只装工作站就是一套完整可用的 OpenCode；GPU 节点和手表是加上去的能力，没有它们时对应功能会说明不可用，其余照常工作。

```mermaid
flowchart LR
  subgraph W["工作站（Ubuntu 24.04）"]
    TUI["OpenCode TUI / 侧栏"] --> CORE["opencode serve :29374<br/>Core + 15 个插件"]
    CORE --> MCP["MCP：scene · security（经 mcp-lazy）<br/>能力内核：GIMP / Kdenlive / Blender"]
    CORE --> BR["代理浏览器（独立 Chrome 配置 + 私有显示/声音）"]
    CORE --> MEM["记忆 v2.5<br/>CPU 嵌入 opencode-rag-cpu"]
    CORE --> K["Kernel（cwk）· SuperTask"]
    GW["手表网关 :29380"] --> CORE
    SUN["Sunshine（可选）"]
  end
  subgraph G["GPU 节点（可选）"]
    ASR["opencode-asr<br/>Qwen3-ASR"]
    RAG["opencode-rag<br/>嵌入 / 重排 / OCR"]
    FIG["ComfyUI + FLUX（按需启动）"]
  end
  subgraph T["手表（可选）"]
    APP["OpenCode Watch<br/>内嵌 Tailscale"]
  end
  CORE -- "SSH 转发 Unix 套接字" --> ASR
  MEM -- "SSH 转发（不可用时用本机 CPU）" --> RAG
  CORE -- "SSH" --> FIG
  APP -- "tailnet" --> GW
  APP -- "tailnet（Moonlight）" --> SUN
```

## 最快的开始

只装工作站时，需下载约 5.62 GiB 的发布包和 4.17 GiB 的模型文件。安装时建议预留约 40 GB 空间。

```bash
git clone --recurse-submodules https://github.com/wjxssb/opencode-stack.git
```

```bash
cd opencode-stack/workstation && ./install.sh
```

```bash
python3 -I tools/keys.py setup
```

安装器会：装 apt 依赖 → 从本仓库的 Releases 下载按内容去重的包并逐个校验 sha256 → 把每个文件按快照写回（权限、时间、链接）→
**把快照里写死的家目录、uid、用户名改成你的**，并重新封装记录了这些文件哈希的清单 → 装 `/etc` 下的几个系统文件（会问 sudo）→
登记 systemd 用户服务。之后重新登录一次桌面，运行 `python3 -I tools/pair-browser.py` 给代理浏览器配对。细节、选项和每一步做了什么见
[docs/WORKSTATION.md](docs/WORKSTATION.md)。

要你自己提供的只有账号类的东西：模型服务的登录或 API key（默认用智谱 GLM 编程套餐 `opencode auth login`，也可以换成别家）、
可选的 Context7 / DeepSeek key、可选的 Antigravity（`agy`）登录。见 [docs/KEYS.md](docs/KEYS.md)。

GPU 节点：

```bash
cd opencode-stack/gpu-node && ./install.sh
```

手表：从 [Releases](https://github.com/wjxssb/opencode-stack/releases) 下载 APK 侧载到手表，电脑端运行 `watch/scripts/install-pc.sh`，见 [docs/WATCH.md](docs/WATCH.md)。

## 这套环境里有什么

完整说明（每个组件是什么、怎么用、靠什么实现、依赖什么）在 [docs/FEATURES.md](docs/FEATURES.md)。概要：

- **Core**：OpenCode 的 fork，原生编译（版本 `2.0.48+local.fusion.5.294`）。终端里排版 LaTeX 公式和 Mermaid 图、图片预览、
  会话侧栏（Kernel 的后台任务、子代理、研究、审查）、上下文占用、底栏状态点、可靠的长时间后台命令、MCP 懒加载和自愈、
  沙箱化的 shell（bwrap + seccomp 变更记录 `trc-exec`）。
- **插件**：Trace（工作账本、变更证据）、行内审查（`/review`）、安全防护（拒绝危险写入，保护数据库）、
  last-model（子代理沿用模型）、Kernel 客户端、SuperTask（任务生命周期、等待与后台）、Visual（看图、看网页、看视频、判图）、
  文档（PDF / Office 读写与渲染）、Blender（建模、逐步历史、渲染审核）、能力内核（GIMP、Kdenlive 等桌面程序按需启动）、
  文件（工作包、产物身份、移动/归档/恢复）、Goal（目标与差距）、Figures（出图，经 GPU 节点）、代理屏幕（侧栏）、记忆。
- **代理浏览器**：代理专用的 Chrome 配置（profile `agent`），跑在私有显示上，声音只进一个没有硬件设备的私有 PipeWire 图；
  能交给你登录、过验证，再交还；能看视频（截帧 + 字幕/转写）。
- **侧栏与代理屏幕**：会话旁边的侧栏打开文件、网页、程序、终端；任何一页都能画标记交给代理；代理在同一个窗口里看、指、动手，
  你随时「我来操作」接管。
- **记忆 v2.5**：对话记忆和召回，嵌入在本机 CPU（或 GPU 节点）上跑。
- **研究代理、审查代理、调试/测试/安全审计子代理**，以及 `/research`、`/review`、`/debug`、`/doc`、`/files`、`/mission` 等命令。
- **服务管理**：`ocsvc`（排空后再更新、可回滚）、`opencode-stack-heal`（每 2 分钟检查并拉起该运行的服务）、`logcap`（日志限额）。
- **可选的本地大模型**（`--with gpu-host`）：两张 RTX 5070 Ti 上的 Qwen4 Strata 推理栈、模型切换网关、`gpu-mode`（显卡在模型和游戏之间切换）。
  只适用于相同硬件。

## 系统要求

| | 工作站 | GPU 节点 | 手表 |
|---|---|---|---|
| 系统 | Ubuntu 24.04 x86_64，GNOME（X11）桌面 | Debian 13 或 Ubuntu 24.04 | Wear OS 5+（参考：Galaxy Watch8，Wear OS 6） |
| 内存 | 16 GB 起，建议 32 GB+ | 16 GB+ | — |
| 显卡 | 不需要（`gpu-host` 档需要两张 RTX 5070 Ti） | NVIDIA，≥ 16 GB 显存，驱动 ≥ 550 | — |
| 磁盘 | ~35 GB 空闲（装完约 21 GB，下载缓存可删） | ~60 GB 空闲（模型 23 GB + venv） | — |
| 其他 | Google Chrome、sudo 权限、网络 | sudo 权限 | 一个 Tailscale 账号；电脑上装 Tailscale |

## 隐私：这个仓库里**没有**什么

- 没有任何密钥、token、密码、登录状态；没有会话、记忆、Trace、Kernel 账本等运行数据；没有浏览器配置；没有开发历史和验收证据。
- 发布前做了三道检查：已知密钥值逐字比对（命中即停止）、密钥模式扫描（每条豁免附理由）、个人信息扫描；个别个人化的值（学校网站、
  人名、显卡 UUID、第二台主机的地址）在发布的副本里被替换，替换记录和原因在 [docs/PRIVACY.md](docs/PRIVACY.md)。

## 目录

| 路径 | 内容 |
|---|---|
| `workstation/` | 工作站快照：`home/`（文本源码与配置，按家目录相对路径）、`system/`（/etc 与 /usr/local 下的文件）、`manifest/`（每个条目的权限/时间/大小/sha256，包清单）、`tools/`（安装、校验、回滚、快照、闭包推导） |
| `gpu-node/` | GPU 节点：服务源码、锁定的依赖、模型清单（Hugging Face 固定版本 + sha256）、单元模板、安装器、测试 |
| `watch/` | 手表项目（子模块 → [wjxssb/watch](https://github.com/wjxssb/watch)），APK 在本仓库 Releases |
| `docs/` | 全部文档 |

## 文档

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — 三部分怎么连起来：进程、端口、套接字、令牌、数据放在哪
- [docs/FEATURES.md](docs/FEATURES.md) — 每个组件的功能介绍
- [docs/WORKSTATION.md](docs/WORKSTATION.md) — 工作站安装、换用户名的原理、可选档、校验、回滚、升级
- [docs/GPU-NODE.md](docs/GPU-NODE.md) — GPU 节点安装与连接
- [docs/WATCH.md](docs/WATCH.md) — 手表安装与使用
- [docs/KEYS.md](docs/KEYS.md) — 模型账号、API key、登录
- [docs/PRIVACY.md](docs/PRIVACY.md) — 不包含什么、发布前替换了什么、怎么检查的
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) — 常见问题
- [docs/VERIFICATION.md](docs/VERIFICATION.md) — 哪些已经实测、哪些没有

## 来源

快照取自作者自己的工作站（2026-12-25，Core `5.294` / Watch `v1.6.21`），文件逐字节与那台机器一致，只有 [docs/PRIVACY.md](docs/PRIVACY.md) 列出的替换。
OpenCode 上游：<https://github.com/sst/opencode>。各组件自带的第三方软件保留各自的许可证。
