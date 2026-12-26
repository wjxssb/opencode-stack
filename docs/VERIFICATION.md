# 验证记录

如实记录哪些已经实测、哪些没有。

## 2026-12-25 Core 5.295

- 历史图片索引保存在会话数据库。首次按需建立，写入原消息时同步失效，损坏时按原记录重建。原图和归档回溯保留内容校验。
- 同库隔离脚本模型回放 16 轮压缩从 28.816 秒降至 13.616 秒，Core 进程峰值由 1,083 MiB 降至 929 MiB。保留数据库和归档后换进程，首轮无新增压缩，耗时从 2.842 秒降至 1.929 秒，峰值由 763 MiB 降至 594 MiB。
- 重启后复用 732 张，重新索引 0 张。逐张核对全部 732 张，脱离实时历史从归档恢复 657 张，其余 75 张仍在会话。主请求的 10 张图片字节和顺序不变。
- 1,392 项定向测试、Core 类型检查、数据库迁移检查和隔离升级回退通过。全仓 lint 有 3 处与 5.294 相同的 TUI Reflect 报错。
- 参考机已验证 ELF、120 个活跃插件、11 个 MCP 和一轮本地 Qwen 对话。长期负载随实际使用观察。

## 2026-12-25 Core 5.294

- 大幅历史图片按需读取。相同脚本模型回放 16 轮压缩，Core 峰值从 4.98 GiB 降至 1,021 MiB，耗时从 141.24 秒降至 33.07 秒。重开已压缩的历史，补压缩一轮用了 5.45 秒，下一轮用了 0.83 秒。
- 732 张图片逐张核对，单独读取压缩归档恢复了其中的 657 张，其余 75 张保留在当前会话。模型主请求的 10 张图片顺序和字节哈希与旧版相同。
- 1,384 项定向测试、Core 类型检查和隔离升级回滚通过。仓库全量 lint 仍有与 5.293 相同的 3 处 TUI 报错。
- 参考机已验证运行中的 ELF、120 个活跃插件、11 个 MCP 和一轮本地 Qwen 对话。日常负载继续由 systemd 计量。

## 2026-12-25 Core 5.293

- 626 项定向测试与 Core 类型检查通过。隔离升级和回滚可继续原会话。
- 参考机已启用 5.293，核对了运行中的 ELF、120 个插件、11 个 MCP 和一轮本地 Qwen 对话。
- 隔离回放曾含大量图片的旧会话，Core 峰值为 4.98 GiB，空闲 60 秒时约为 554 MiB。线上使用现有 systemd 计量观察日常负载。

## 工作站（2026-12-05 基线全量实测）

**全新 Ubuntu 24.04 虚拟机，用户 `alice`（uid 1001，家目录 `/home/alice`）**——和快照的 `/home/frank`、uid 1000 都不同，专门测换用户名：

| 检查 | 结果 |
|---|---|
| `./install.sh`（apt → pip → 下载包并校验 → 写入 → 重定位 → 系统文件 → 模型文件 → key 清单） | 完成；193,505 个条目，`verify: 0 problems` |
| 重定位 | 378 个文件改写为 `/home/alice`，73 个清单重新封装 |
| 主机调整 | 5 个角色从本地模型改为 `zai-coding-plan/glm-5.3`；Kernel 普通模式；`security` MCP 关闭 |
| 生成的口令 | OpenCode 服务密码、CPU 嵌入令牌、私有显示的 Xauthority |
| 模型文件（Hugging Face 固定版本） | 3 个文件、4.2 GB，全部 sha256 通过 |
| 重启后自动启动 | 16 个用户单元全部 active，没有 failed（`opencode.service` 按设计等桌面登录，手动启动后正常） |
| OpenCode 服务 | 加载重定位后的配置；15 个代理；Kernel 插件连上 `cwk-plain` |
| MCP | `codesearch`、`desktop`、`gimp`、`scene`、`web` 连上；`security` 关闭；`appsandbox` 等浏览器配对；`github` 等 `gh auth login` |
| CPU 嵌入 | 模型身份校验通过，服务就绪 |
| Ubuntu 更新 python3.12 之后 | 服务启动前自动重新核对代码助手（`60-requalify.conf`），照常启动 |

**安装器单元测试**：`python3 -m unittest discover -s tools -t tools -p 'test_*.py'` → 73 个全部通过，包括新增的重定位测试
（路径改写、两级清单重新封装、绝对符号链接、`--verify`、重复安装不产生备份、同一家目录时不改任何东西）。

**没有测到的**（虚拟机没有桌面、没有你的账号）：
- 真正的一轮模型对话（需要模型账号）；
- 代理浏览器配对和网页操作、侧栏和代理屏幕的画面、GIMP / Kdenlive / Blender 的界面操作（需要 X11 桌面和 Google Chrome）；
- `gpu-host` 档（需要两张 RTX 5070 Ti）；
- Docker / `github` MCP。

## GPU 节点

在一次性的 `debian:trixie` 和 `ubuntu:24.04` 容器里各 51 项通过：`--dry-run` 不写任何东西、拒绝 root、普通用户安装、`--check`、
重复安装不改动、手改的配置被备份、自定义 `--prefix`、生成的套接字和令牌能被假的 ASR 守护进程正确认证并拒绝错误令牌；shellcheck、
`systemd-analyze verify`、源码哈希与 `SOURCES.json` 一致、隐私扫描。所有模型文件的哈希与 Hugging Face 一致（FLUX 门控，哈希取自参考机副本）。

**没有测到的**：在显卡上真正创建 venv、下载模型、编译 llama.cpp、GGUF 转换、推理、`pair-workstation.sh` 的完整流程。

## 手表

`gateway` 的 `bun test` 37 个通过；Android 单元测试 82 个通过；游戏脚本测试（81 + 29 + 5）在独立 PID 命名空间里通过；
`install-pc.sh` 在一次性 HOME 里安装、重复安装、备份、卸载、清除都通过；发布版 APK 用 apkanalyzer 检查过 R8 没有删掉 BouncyCastle 和
Moonlight 的类。APK 是作者手表上实际在用的同一套代码（1.6.10）。

**没有测到的**：在另一块手表上从零安装。

## 2026-12-25 增量核验（Core 5.290 / Watch 1.6.21）

- **参考机候选版验收**（2026-12-25）：Core / server / tui / codemode / sandbox / screens（711 项：708 过、3 跳过）/ 2 小时长稳 / 演练 / 本地模型实测全部在参考机跑通并正式启用 Core `2.0.48+local.fusion.5.290`。
- **安装器单元测试**：`python3 -m unittest discover -s tools -t tools -p 'test_*.py'` → 73 个全部通过。
- **发布快照与隐私扫描**：`snapshot.py --tag stack-20261225` → 27,358 个进 git 的文件、84,050 个去重二进制块（仅 1 个新包）、21 个已知密钥值零命中、14 个脱敏文件检查通过、闭合校验全部通过。
- **全新安装**：在 QEMU Ubuntu 24.04.5 上，以 `/home/stackaudit`（UID 1105）从 GitHub 克隆并运行 `./install.sh`。完成默认工作站档的 10 个正式发布包的下载和哈希校验，重定位 431 个文件并重新封装 85 个清单，`verify: 200959 entries, 0 problems`。三个外置模型通过固定版本的 SHA-256 校验。
- **首次浏览器配对**：在同一虚拟机用全新的隔离 Chrome 配置验证。配对工具从安装用户的目录找 Node，给 Chrome 和文件选择器使用相同的私有 GTK 设置，并自动启动私有显示和窗口管理器。配对后 `--check` 返回 `files_consistent: true` 和 `paired: true`。
- **重启与 QA**：虚拟机重启后，侧栏、浏览器私有显示、语音、媒体网关、CPU 检索和普通模式 Kernel 自动启动。按无桌面的验证流程启动 Core，确认本机 API、插件和已配对的浏览器。安装清单补齐 QA 使用的 OpenCV 后，`qa` MCP 连通，并用 `media_probe` 正确读出本地测试图的尺寸。GitHub MCP 需要单独授权账号。
