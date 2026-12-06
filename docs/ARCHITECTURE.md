# 架构：三部分怎么连起来

## 主机与角色

| 主机 | 角色 | 必需？ |
|---|---|---|
| 工作站 | 跑 OpenCode 的一切：服务、TUI、插件、MCP、浏览器、桌面程序；手表网关；Sunshine | 必需 |
| GPU 节点 | 只做 GPU 推理：语音识别、嵌入/重排/文档解析、FLUX 出图。不跑 OpenCode，不存你的会话 | 可选 |
| 手表 | 远程界面：经 Tailscale 连工作站的网关 | 可选 |

设计原则：**状态只在工作站上**。GPU 节点是无状态的计算后端（模型和缓存除外），断开时工作站降级（记忆嵌入改用本机 CPU，
语音输入和生成式出图显示不可用），不会丢数据。手表只是界面。

## 工作站上的进程

```mermaid
flowchart TB
  subgraph session["桌面会话（graphical-session.target）"]
    OC["opencode.service<br/>opencode serve --service<br/>127.0.0.1:29374"]
    SUN["Sunshine（可选）<br/>47984/47989/47990/48010"]
  end
  subgraph user["用户服务（default.target，linger，开机即起）"]
    PD["opencode-browser-private-display<br/>私有 X 显示 + openbox"]
    AS["opencode-agent-screens<br/>侧栏 / 代理屏幕 :418"]
    BSK["opencode-browser-agent-bsk<br/>opencode-browser-isolated-bsk"]
    AUD["opencode-browser-audio-{pipewire,pulse,policy}<br/>私有声音图"]
    RAGC["opencode-rag-cpu<br/>Unix 套接字 /run/user/UID/opencode-rag-cpu/rag.sock"]
    AGY["agy-native-provider<br/>127.0.0.1:18200/18201"]
    CWK["cwk-plain（新机器）或 cwkd-protected（参考机）<br/>Kernel 套接字"]
    GW["opencode-watch-gateway :29380<br/>（回环 + 本机 Tailscale 地址）"]
    HEAL["opencode-stack-heal.timer（2 分钟）"]
    LOG["logcap.timer"]
  end
  OC --> PD & AS & BSK & RAGC & AGY & CWK
  PD --> AS
  BSK --> AUD
  GW --> OC
  HEAL -.拉起.-> OC & AS & GW
```

TUI（`opencode`）是客户端：它读 `~/.config/opencode/service.json` 里的地址和密码，连 `127.0.0.1:29374`。你可以开很多个终端，
它们共享同一个服务、同一批会话。

### 文件放在哪

| 路径 | 内容 | 在仓库里？ |
|---|---|---|
| `~/.local/share/opencode-runtime/releases/<id>/` | Core 发布：二进制、工具链（Bun、Python 依赖）、LSP、代码助手、SSH 载荷 | 是（包） |
| `~/.local/share/opencode-runtime/current` | 指向当前发布 | 是 |
| `~/.local/share/opencode-plugins/<插件>/<发布>/` 等 | 插件发布目录 | 是 |
| `~/.config/opencode/` | 配置：`opencode.jsonc`、`AGENTS.md`、`guidance/`、代理、命令、技能、主题、`files-policy.json` 等 | 是（git） |
| `~/.config/opencode/service.json`、`secrets/` | 服务密码、API key | **否**（安装时生成或你填） |
| `~/.local/share/opencode/` | 会话数据库 `opencode.db`、任务库 `tasks.db`、登录 `auth.json` | **否** |
| `~/.local/share/opencode-memory/` | 记忆数据库和画像 | **否**（只装了发布目录） |
| `~/.local/share/opencode-trace/` | Trace 账本 | **否** |
| `~/.local/state/…` | 各服务的运行状态、令牌、日志 | **否** |
| `/etc/systemd/system/cwkd-protected.service`、`/etc/apparmor.d/…`、`/usr/local/lib/opencode-trc/trc-exec` | 系统文件 | 是（`workstation/system/`） |

## 工作站 ↔ GPU 节点

```mermaid
sequenceDiagram
  participant M as 记忆插件（工作站）
  participant L as opencode-rag-link@gpu（工作站，ssh -L）
  participant R as opencode-rag（GPU 节点）
  M->>L: /run/user/UID/opencode-rag/rag.sock（本机）
  L->>R: SSH 转发到节点的 /run/user/UID/opencode-rag/rag.sock
  R-->>M: 嵌入 / 重排结果
  Note over M: 链路断开时自动改用<br/>opencode-rag-cpu（同一个模型）
```

- **传输**：SSH 的 Unix 套接字转发（`ssh -L 本地套接字:远端套接字`），节点不开任何 TCP 端口。主机名是你 `~/.ssh/config` 里的别名，
  作为模板单元的实例名传入（`opencode-rag-link@gpu.service`）。
- **认证**：每个服务一个客户端令牌（节点上安装时生成，0600），配对脚本 `gpu-node/client-links/pair-workstation.sh` 复制到工作站。
- **语音**：TUI 的语音键和手表的语音把音频发到 `opencode-asr`（同样经 SSH 转发）。
- **出图**：Figures 插件经 SSH 在节点上运行 `figgen.py`，它按需启动 `opencode-figures-comfy.service`、出图、空闲后停掉。
- **共用一张卡**：RAG 有显存上限（默认 3 GB），语音识别要显存时 RAG 让路；V100 有温度保护（86 °C 暂停、80 °C 恢复）和功耗节流。

协议细节、令牌文件名、套接字路径见 [GPU-NODE.md 第 5 节](GPU-NODE.md)。

## 手表 ↔ 工作站

```
手表应用（内嵌 Tailscale 节点，tsnet） ──tailnet──▶ 工作站网关 :29380 ──回环──▶ opencode serve :29374
                                          └──tailnet──▶ Sunshine（游戏与桌面，Moonlight 协议）
```

- 手表应用里内嵌一个用户态 Tailscale 节点（官方 Tailscale 应用在 Wear OS 上无法使用），只有这个应用的流量走它。
- 网关只监听回环和本机 Tailscale 地址；对方必须是同一个 Tailscale 用户的设备，并且在电脑上批准过（6 位配对码，桌面弹窗或
  `opencode-watch approve <码>`）。OpenCode 的服务密码只留在电脑上，由网关代为注入。
- 网关把 `/api`（HTTP、SSE、WebSocket）转给 OpenCode，另外提供工作台（代理屏幕的画面、窗口、终端、声音路由）和游戏控制。
- 手表上的窗口画面来自代理屏幕的 feed 套接字（`$XDG_RUNTIME_DIR/opencode-agent-screens/feed.sock`），每个窗口的声音由网关按
  程序的进程单独接出来。

## 端口一览（工作站）

| 端口 / 套接字 | 谁 | 监听在 |
|---|---|---|
| 29374 | OpenCode 服务 | 127.0.0.1 |
| 29380 | 手表网关 | 127.0.0.1 + 本机 Tailscale IP |
| 18080 | 本地模型网关（`gpu-host` 档） | 127.0.0.1 |
| 18200 / 18201 | agy 网关 | 127.0.0.1 |
| 47984 / 47989 / 47990 / 48010 | Sunshine（可选） | 所有接口（网页界面只允许本机） |
| `/run/user/UID/opencode-rag-cpu/rag.sock` | CPU 嵌入 | Unix 套接字 |
| `/run/user/UID/opencode-rag/rag.sock`、`…/opencode-asr/asr.sock` | 到 GPU 节点的转发 | Unix 套接字 |
| `/run/user/UID/cwk/kernel.sock` | Kernel | Unix 套接字 |

## 为什么能换用户名

快照是从一台家目录为 `/home/frank`、uid 1000 的机器上取的，很多文件写着这个绝对路径（单元、配置、发布清单）；有些发布清单
还记录了这些文件的 sha256，运行时会核对。安装器的做法：

1. 先按快照原样写入每个文件，逐个核对 sha256（证明下载完整、没被改过）。
2. 快照时已标记出所有提到家目录、`/run/user/1000`、`user@1000.service` 的文本文件（`rl`），安装器把它们改成你的。
3. 快照时也已标记出所有**记录了这些文件哈希**的文本文件（`seal`，例如发布清单、绑定文件），安装器算出改写后的新哈希，写回这些清单；
   清单自己的哈希变了，引用它的上一级清单也跟着改——一直到不再变化。
4. 每个改动记在 `~/.local/state/opencode-setup/host-adjustments.json`（改之前和之后的哈希、原因），`--verify` 认这些改动。
5. 系统单元里的 `User=frank` 用一个 drop-in 换成你的用户名，单元本身不动。

二进制文件里出现的家目录路径不改（快照工具会列出来；它们是编译时的路径，不影响运行）。
