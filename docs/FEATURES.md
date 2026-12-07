# 功能介绍

这份文档按「你会用到的东西」介绍整套环境：每样东西是什么、怎么用、背后是哪个组件、依赖什么、没有依赖时会怎样。
安装见 [WORKSTATION.md](WORKSTATION.md)、[GPU-NODE.md](GPU-NODE.md)、[WATCH.md](WATCH.md)。

> 版本以快照为准（2026-12-07）：Core `2.0.48+local.ckptpolicy.20261207.5.123`，各插件的版本是目录名里的那一段（例如
> `opencode-memory/releases/2.5.4-…`）。完整的组件与文件清单在 `workstation/manifest/components.json` 和 `workstation/manifest/index/`。

---

## 1. OpenCode Core（工作站）

上游 [sst/opencode](https://github.com/sst/opencode) 的 fork，用 Bun 原生编译成单个可执行文件，放在
`~/.local/share/opencode-runtime/releases/<release>/bin/opencode`，`~/.local/bin/opencode` 指向当前版本。

**一个后台服务，多个终端。** `opencode.service`（systemd 用户服务，随桌面会话启动）运行 `opencode serve --service`，监听
`127.0.0.1:29374`，所有终端里的 TUI、手表、SSH 远端都连同一个服务。密码在 `~/.config/opencode/service.json`（安装时新生成）。

**终端界面（TUI）**里，相对上游多出来的：
- LaTeX 公式真正排版（`$…$`、`$$…$$`，含中文 `\text{}`、矩阵、上下标在基线上），Mermaid 图（流程图、状态图、时序图、计算图）在终端里布局。
- 图片预览：区域平均的四分块字符画，可缩放平移；粘贴截图、拖入图片。
- 会话侧栏：Kernel 里登记的后台 shell、子代理、研究、审查，按会话归属显示；MCP 服务器的健康状态；上下文占用条（按类别着色）。
- 底栏：模型、代理、记忆状态点，Memory 芯片可切换记忆用的模型。
- 切换标签、重新打开终端都保持阅读位置；长输出不会把你拉回末尾。

**工具层**（agent 能调用的）：
- **自检与测量（qa MCP，2026-12-06）**：`scene_audit` 把任意网页动画（three.js/SVG/canvas/CSS）用假时钟停在固定时刻，从固定机位
  渲染，并从 three.js 场景自身的网格算穿插（区分「滑动穿过」「只在部分时刻出现」「关节」「刚性重叠」）、SVG 元素重叠，自动拍近景；
  `media_probe`/`media_motion`/`media_sheet` 看本地视频和 GIF 的每一帧（跳帧、闪烁、卡住、循环接缝、帧延迟陷阱，带时间戳）；
  `audio_analyze`（电平、削波、静音、声音事件、whisper.cpp 转写）、`av_sync`（音画偏差）；`image_measure`（像素放大、取色、线宽、
  亚像素边缘、笔画与目标路径的偏差、差异区域）。网页和 UI 设计：`scene_audit` 的 `viewports`（手机/平板/桌面）同时查文字压文字、
  文字被截断、页面横向溢出、图片没加载、对比度不足、点击目标过小。任何工具返回的图片（桌面、网页、沙盒截图、渲染、画布导出）
  都有 `media:` 句柄，qa 工具直接吃句柄，所以 computer use 的每一步都能「之前 vs 之后」逐像素比较。全部是测量，不调模型，
  经 mcp-lazy 进 Code Mode。
- **按名字瞄准**：agent 屏幕（appsandbox）每张截图带标签网格，点击说格子名，小目标先放大那一格；按下前回读指针真实位置。
  原因是实测：本地 Qwen 给像素坐标时 36 次 0 中（它用自己的 0–1000 坐标或混用尺度），按格两级瞄准 18 个目标 11 中。
- **清晰度自检（金丝雀，qa `vision_check`/`vision_verify`）**：在图片的一份临时测试副本（与 agent 看到的同尺寸同缩放，标为 ephemeral，Core 不存档）角上放一块白底黑字、逐级变小的随机四位数；数字只在 qa 进程内存里，agent 读完一次作答，主机核对后得出「此视图下能看清多少原图像素」。不够细就拒绝并给出需要的放大倍数；通过只对同一图片、缩放、裁剪、模型 10 分钟有效，任何变化都要重测。凡是「凭视觉瞄准」的指针输入都走同一条规则 `aim_gate.py`（qa、appsandbox 1.8.18、desktop 0.4.4 三份字节相同）：appsandbox 在解析目标的唯一入口 `point()`、desktop 在 `aim()` 调用，点击、悬停、拖动两端、指向某点的滚动、格子、`[x, y]`、「整格」都一样；目标处要看清的尺寸按屏幕像素实测（文字高度，否则点下的标记大小）；看到的图被缩小（含 Host 按模型上限再缩）时，需要同一位置、缩放、模型、会话 10 分钟内的通过，否则不发送任何输入并直接给出该处的全尺寸放大图。desktop 的 `[x, y]` 绑定读出它的那次 look，窗口移动/缩放/内容变化即失效；`look` 的 `vision_check`/`vision_verify` 是桌面上的金丝雀。shell 守卫把 `ocu`（open-computer-use）收成白名单：只读窗口、按名称/角色操作。实测（真实 X + 生产本地模型，12 个 4K 小按钮）：门禁关 0/12 达成，开 8/12。
- **任务账本**（goal 0.5.0）：不设 /goal 也能记验收里程碑、缺陷（修了又坏会计数并升级诊断）、失败方案、用户否定；子代理只读继承。
- shell 在 bwrap 沙箱里运行，命令和 MCP 服务器的文件变更由 `trc-exec`（seccomp 通知，`/usr/local/lib/opencode-trc/trc-exec`，需要
  `cap_sys_ptrace`）记录；没有这个能力时 Core 会在状态里标注 UNPROTECTED。
- 后台命令没有隐含超时，靠进程证据判断是否还活着；`supervisor_wait` 等待时你发消息会让它让出。
- `read` / `grep` / `glob` / `edit` / `write` 的结果更精确（总行数、原因、编辑片段、格式化提示）；大文件按名称报告而不是被截断。
- `checkpoint`：在删除或大改之前给用户授权的目录做快照，可以恢复。
- MCP 懒加载（`opencode-mcp-lazy`）：重量级 MCP 只在第一次用到时启动，闲置后回收；本地 MCP 启动串行化并自动重试。
- 新装的 MCP 自动进入 Trace（回执记服务器、工具、调用的代理）、执行日志、变更记录、上下文压缩和目标；每个 MCP 服务器可设
  `roots: false` 或列出目录，不再把权限范围静默放大到工作目录。
- 视觉核对：`read` 的 `image:{compare:"<另一张图>"}` 把两张图放进同一画框、同一网格并排，给差异图、逐格差异和亮度分带；
  附件、截图、渲染、导出都有路径或 `media:` 句柄，可以再看、可以对照。网页里放大一张旧截图会标明 `stale_capture`。
- 绘图：`draw` MCP（Excalidraw，本地），画布在 http://127.0.0.1:3271 实时可看（用户单元 `opencode-excalidraw-canvas`，
  只接受本机来源的请求）。
- 不卡死、不在暗处做事（2026-12-06）：用户占着的页面或沙盒，调用最多等 90 秒，之后 agent 先做别的（不报错，什么都不发送），
  交还时的改动随下一次调用给它；页面没了、或占用是重启前的适配器留下的，等待立即结束或被接管。用户单元
  `opencode-sight-warden` 看实际运行的进程：agent 命令启动的无头浏览器、自建的屏幕、无窗口的模拟器，不管是脚本、库还是全路径
  启动的，一出现就结束，原因写进那条命令的输出。
- 卡片和通知分清「谁做、谁说」：卡片里「你」是用户、按钮是用户的话；宿主的续写、恢复、重复提醒不当作用户的话。
- 同一个服务也服务 SSH 远端：`opencode-remote-pack` 把精简运行时装到另一台机器，模型请求可经本机转发。

**命令**：`/research`、`/deepresearch`、`/review`、`/review-subtask`、`/security-review`、`/debug`、`/verify`、`/doc`、`/files`、
`/mission`、`/ship`、`/study`、`/goal`。
**代理**：`build`（默认）、`plan`（只读，禁止编辑和删除类命令），子代理 `research`、`reviewer`、`code-reviewer`、`debugger`、
`security-auditor`、`test-auditor`、`scene-looker`。
**技能**：`document-router`、`document-author-docx/pdf/pptx/xlsx`、`visible-web-task`、`self-improve`。

全局行为规则在 `~/.config/opencode/AGENTS.md` 和 `~/.config/opencode/guidance/`：什么任务先用哪个工具、文件放哪、何时需要你确认
（花钱、发送、删除、root 安装）、什么时候委派子代理。

## 2. 插件（`opencode.jsonc` 里的 15 个）

| 插件 | 作用 | 依赖 |
|---|---|---|
| **Trace** | 每个会话的工作账本：目标、每一轮、每个调用、文件和媒体（绝对路径 + sha256）；按需（不是每次请求）把相关账本交给模型；保留 30 天、上限 6 GiB。`opencode-replay <会话>` 把一个会话的「来时路」导出成可读的目录。 | 无 |
| **行内审查**（inline-reviewer） | `/review` 由 `review` 工具自己作答：读改动、跑检查、给出发现；只在你要求时运行。 | 用会话的模型 |
| **安全防护**（safety-guard） | 拒绝危险的写入：生产数据库（`opencode.db*`、`tasks.db*`）只能由 Core 写，文件工具和 shell 引用一律拒绝；网页内容对后续操作的影响有记录。 | 无 |
| **last-model** | 子代理和后台任务沿用你当前选的模型，而不是配置里写死的。 | 无 |
| **Kernel 客户端** | 把会话、后台 shell、子代理登记到 Kernel，侧栏据此显示「正在运行」。 | Kernel 守护进程（见第 6 节） |
| **SuperTask** | 任务生命周期：串行/并行/后台委派、等待、超时由证据决定、任务数据库 `tasks.db`。 | Kernel |
| **Visual** | 统一的视觉时间线：网页、图片、GIF/视频、PDF/PPTX、桌面窗口；截取结构和像素、回放有限的操作、比较证据、请求明确指定模型的视觉审核。 | 代理浏览器；Node（随包） |
| **文档**（document） | 读、渲染、写 PDF / Word / PPT / Excel：按页渲染成图、表格按工作表、OCR（tesseract）、pandoc / typst 生成。 | 随包的 `author/`、`bin/`；OCR 可选用 GPU 节点 |
| **Blender** | 建模：每一步的历史和精确恢复、每次编辑出帧、材质分支、旋转维度、渲染审核（出图后裁切检查）、`blender_audit` 关卡。 | 随包的 Blender 4.5.14 |
| **能力内核**（capability-kernel） | 桌面程序作为「能力」按需启动和回收：GIMP 3.2.8、Kdenlive 26.08.3、媒体比较等；每个能力一个 systemd 单元，用完就停。 | 随包的 GIMP、Kdenlive |
| **文件**（opencode-files） | 工作包与产物：稳定的产物身份、移动/归档/恢复、`doctor` / `reconcile`；规定新文件放哪（`files-policy.json`）。命令行 `opencode-files`。 | 无 |
| **Goal** | `/goal <终点>`：会话一轮接一轮地做，直到终点被验证（可带 `check:` 命令由框架自己跑）、被你卡住、或预算用完。 | 无 |
| **Figures** | 出图：图表、示意图；需要生成式图片时把任务交给 GPU 节点上的 ComfyUI + FLUX。 | GPU 节点（可选） |
| **代理屏幕**（agent-screens） | 侧栏的服务端：`panel` 工具在侧栏开标签（文件、网页、程序、终端），`glance` 告诉代理你在看什么、标了什么。 | 私有显示（见第 4 节） |
| **记忆** | 见第 5 节。 | CPU 嵌入服务或 GPU 节点 |

插件的发布目录都带内容哈希（例如 `trace/conversation-ledger-9b664cfe5dbeed72`），配置引用的就是那一个目录；升级是新目录 + 改配置，旧目录用于回滚。

## 3. 代理浏览器（tier1 / bsk）

代理上网**只用**这一个浏览器：Google Chrome 的独立配置（profile 名 `agent`，状态在 `~/.local/state/opencode-browser-agent/chrome`），
永远不是你自己的 Chrome 配置，也不是无头浏览器。

- 跑在一个私有 X 显示上（`opencode-browser-private-display.service` + openbox），不打扰你的桌面；声音只进一个没有硬件输出的私有
  PipeWire 图（`opencode-browser-audio-*`），手表或侧栏需要时再单独接出来。
- 需要你的时候（登录、验证码、付款确认）把页面**交给你**：侧栏里出现这一页，输入屏蔽解除，你操作完点「交还」，代理继续。
- 看视频：截帧（每次编辑/固定间隔），字幕或 Bilibili 字幕，没有字幕时用 whisper.cpp 在 CPU 上转写声音（模型随包：large-v3-turbo / small）。
- 读网页时把页面重排成正文，处理点击延迟、过期引用、打字流程；按站点授权（`policy/spec/policy.json` 里的 `allowed_domains` 等，
  发布版里是空的，加你自己的）。
- 第一次装完要配对一次：`python3 -I workstation/tools/pair-browser.py`（加载扩展、命名配置、授权、固定实例）。

## 4. 侧栏与代理屏幕

会话旁边的侧栏是展示一切的默认位置：文件、文件夹、网页、程序、终端、沙箱、GIMP、Blender。
- 任何一页都能**画标记**（框、箭头、高亮）再交给代理；代理在同一个窗口里看、指、动手。
- 程序在「代理屏幕」上运行（私有显示 `:418`），你看到的是实时画面；点「我来操作」接管，「交还 Agent」还回去。
- 终端和程序一样能交给代理操作：你把终端标签随消息发给它（或它自己开的终端），它就在同一个终端里打字、按键（Ctrl+C、回车、方向键），回答里带上终端此刻的样子。在 shell 提示符上回车的命令先按 shell 工具同样的规则判定；sudo 工具的密码终端它永远不碰。若这个会话的 shell 规则只放行部分命令，代理在终端或程序里的每一步都要你逐条确认（提示里逐行列出要发的键）。
- 代理看到的是现在：终端的标题、前台程序、目录、屏幕直接从终端读取；看你交过来的页面时会说明「这是交出那一刻的画面」，并告诉它这个标签现在怎样（终端此刻的屏幕、改名、跳转、你后来动过、已关闭）。
- 按坐标点击/拖动同样走统一视力门禁：`panel act` 里任何 `[x, y]` 坐标必须对应本会话当前保持的画面（`L#`），缩放或局部区域按真实显示比例和视力检验（`vision_check` / `vision_verify` / 1:1 局部放大）判定清晰度后才能触发审批和执行；拖动还同时校验终点仍与定格画面一致（`to_still`）。
- `desktop_look` / `desktop_act`：代理看你自己的桌面（只读），要动手时一次一步、先问你。
- 你已经开着的程序会被镜像，不会再开第二份；手表上的「工作台」用的是同一套机制。

## 5. 记忆 v2.5

人层面的记忆：画像、偏好、习惯、情绪与类型模式、事实、决定。从对话里有依据地抽取，混合召回（向量 + 关键词 + 重排），
每次请求带上画像。工具：`memory_search`（以前的决定和修复）、`conversation_search`（以前说过的话）。

- 数据在 `~/.local/share/opencode-memory/`（`memory.db` 和 `profile/`）——**只在你自己的机器上**，不在这个仓库里。新装从空开始。
- 嵌入（Qwen3-Embedding-0.6B）默认在本机 CPU 上跑：`opencode-rag-cpu.service`（torch CPU 版，约 3.3 GB，模型随包）。
  有 GPU 节点时可以改用它（`opencode-rag-link`），两边是同一个模型，分数可以互换。
- 选择用哪个模型做抽取：TUI 底栏的 Memory 芯片。

## 6. Kernel 与 SuperTask

CodeWhale Kernel（`cwk`，`~/.local/share/cwk/releases/0.8.4-…`）是后台工作的权威账本：哪个会话启动了什么、还在不在跑、
谁能停它。侧栏的「正在运行」、手表上的子代理/后台脚本切换器都读它。

- 参考机上运行的是**受保护**模式（系统单元 `cwkd-protected.service` + AppArmor，账本和凭证绑定在那台机器的实例上，无法从零生成）。
- **新机器上运行普通模式**：安装器检测到没有受保护的状态时，写一个用户单元 `cwk-plain.service`，把 Kernel 插件和 SuperTask 指过去，
  SuperTask 不启用需要受保护状态的「规范模式」（沙箱化、经审查的执行）。功能上侧栏和后台任务照常可用。

## 7. 模型

`opencode.jsonc` 里配置了这些提供方：智谱 GLM 编程套餐（`zai-coding-plan`）、OpenCode Zen（`opencode`、`opencode-go`）、
Anthropic、Antigravity（`antigravity`，经 `agy` 网关用 Gemini）、本地 Qwen（`local-qwen-auto`，`127.0.0.1:18080`）。

- 参考机只启用了本地 Qwen。**没装 `gpu-host` 档时**，安装器把默认模型、Build、标题和视觉推理改成 `zai-coding-plan/glm-5.3`，
  并启用 GLM-5.3 / GLM-5.3-Flash（记录在 `host-adjustments.json`，`--verify` 认这个改动）。登录：`opencode auth login`。
- 换别家：在 `opencode.jsonc` 的 `providers.<名字>.models.<模型>` 去掉 `"disabled": true`，再把 `model` 和 `agents.*.model` 指过去。
  见 [KEYS.md](KEYS.md)。
- `agy`（Antigravity CLI）网关 `agy-native-provider.service` 把 Gemini 模型变成一个 OpenAI 兼容的本地端点，并能让它们用 OpenCode 的工具。

## 8. 本地大模型（`--with gpu-host`，只适用于相同硬件）

两张 RTX 5070 Ti 上的 Qwen4 Strata 推理栈（作者自己的推理引擎 Strata、4 路并行、512K 上下文）、模型切换网关 `local-model-switch`、
GPU 基线（降压、功耗上限）、PCIe P2P 检查、`gpu-mode`（显卡在本地模型和游戏之间切换，手表的游戏功能也用它）。

- 权重不在包里（几十 GB），清单在 `workstation/manifest/externals.json`。
- 里面有改显卡电压和 PCIe ACS 的系统脚本，**不要装在别的硬件上**。

## 9. GPU 节点（另一台机器）

详见 [GPU-NODE.md](GPU-NODE.md)。

| 服务 | 模型 | 给工作站提供 |
|---|---|---|
| `opencode-asr` | Qwen3-ASR-1.7B + 强制对齐 + VAD | 语音输入（TUI 的语音键、手表的语音） |
| `opencode-rag` | Qwen3-Embedding / Reranker 0.6B、GLM-OCR、PP-DocLayoutV3 | 记忆召回的嵌入和重排、文档的版面分析与 OCR |
| `opencode-figures-comfy` | FLUX 3 Klein（ComfyUI，按需启动，空闲即停） | Figures 插件的生成式图片 |
| `logcap` | — | 日志限额 |

工作站经 SSH 把节点上的 Unix 套接字转到本机（`opencode-asr-link@<主机>`、`opencode-rag-link@<主机>`），令牌在两边各存一份，
节点不监听任何网络端口。显存不够时 RAG 会让路给语音；V100 有温度保护和功耗节流。

## 10. 手表

详见 [WATCH.md](WATCH.md) 和 `watch/README.md`。在 Galaxy Watch 上完整使用 OpenCode：会话与流式转录（Markdown、代码、表格、公式、
图片）、确认与表单、语音或键盘输入、终端、工作台（桌面窗口实时画面、文件、文档、网页）、每个窗口只出自己的声音、
电脑游戏和整个桌面（Sunshine + 内置 Moonlight）。手表内嵌 Tailscale 节点直连你的电脑，不经过任何云服务。

## 11. 服务与自愈

| 单元 | 作用 |
|---|---|
| `opencode.service` | OpenCode 服务（随桌面会话启动） |
| `opencode-stack-heal.timer` | 每 2 分钟检查该运行的单元，停了就拉起（只拉起已启用的；更新进行中不动 OpenCode） |
| `ocsvc-beside.path` / `ocsvc` | 服务管理：`ocsvc update` 在所有会话空闲后才激活新版本，失败自动回滚；`restart/stop` 默认禁用，防止打断正在跑的会话 |
| `logcap.timer` | 给不自己限制大小的日志设上限（规则在 `~/.config/logcap/rules.json`） |
| `opencode-browser-*` | 代理浏览器、私有显示与窗口管理、私有声音 |
| `opencode-agent-screens.service` | 代理屏幕与侧栏后端 |
| `opencode-rag-cpu.service` | 记忆的 CPU 嵌入 |
| `agy-native-provider.service` | Antigravity 网关 |
| `cwk-kernel-socket-link.service` / `cwk-plain.service` | Kernel 套接字和普通模式守护进程 |

`loginctl enable-linger` 让用户服务开机即启动、登出后继续运行；需要桌面的单元挂在 `graphical-session.target` 上。

## 12. 没有包含的东西

- **UTP**（安全测试平台，配置里的 `security` MCP）：需要单独的引擎、镜像和签名的任务状态，不在这里；`security` MCP 在新机器上会报不可用。
- **ZCode、Claude 桌面应用**等别的应用。
- 你的数据：会话（`opencode.db`）、记忆、Trace、Kernel 账本、浏览器配置、密钥。
- 开发用的源码检出和验收证据（在作者的私有仓库里）。
