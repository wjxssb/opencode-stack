# 隐私：不包含什么、替换了什么、怎么检查的

这个仓库是从作者每天在用的机器上取出来的，所以发布前专门做了隐私处理。本页如实列出做了什么。

## 不包含

| 类别 | 例子 | 说明 |
|---|---|---|
| 密钥和登录 | API key、`auth.json`、服务密码、各服务 token、SSH 密钥、Tailscale 状态 | 安装时新生成或由你填 |
| 会话和工作数据 | `opencode.db`、`tasks.db`、Trace 账本、工作包 | 新机器从空开始 |
| 记忆 | `memory.db`、`profile/`（画像） | 只装了记忆插件的发布目录 |
| Kernel 账本与凭证 | `~/.local/state/cwk` | 新机器用普通模式 |
| 浏览器配置 | 代理浏览器的 Chrome 配置、你自己的 Chrome | 配对时新建 |
| 生成的内容 | ComfyUI 出的图、能力内核的工程和日志、`events.jsonl` | 只装了代码和配置 |
| 开发历史与证据 | 源码检出、构建与验收记录、截图、日志 | 在作者的私有仓库里 |
| 不相关的程序 | ZCode、Claude 桌面应用、UTP 安全实验室、个人脚本 | — |

快照工具只从**正在运行的东西出发**推导需要的文件（`workstation/tools/closure.py`），不是整个家目录；推导时跳过日志、历史、
注释和 Markdown 里提到的路径、`~/.local/state` 下的一切。

## 发布前替换的值

下面的文件在发布的副本里和作者机器上的不同（`workstation/curation.json` 的 `scrub` 一节，每条附原因）：

| 文件 | 替换 | 原因 |
|---|---|---|
| 代理浏览器 `policy/spec/policy.json`（两个发布） | 删掉作者学校的登录和课程网站域名 | 个人信息；换成你自己的 |
| `~/.config/opencode/*.md`（含 `AGENTS.md`） | 作者的名字 → 「the user」 | 个人信息 |
| `~/.config/opencode/devices.json` | 显卡 UUID 列表清空 | 只对那台机器有意义；填你自己的（`nvidia-smi -L`） |
| Figures 插件 `remote/figgen.py` | 作者的训练任务名 → 一个不会匹配的占位名 | 个人项目名 |
| Kernel `daemon.js` | 第二台主机的 tailnet 地址 → `127.0.0.1`，主机名 → `gpu-node` | 内网地址 |

记录了这些文件 sha256 的清单（浏览器发布的 `manifest.json`、Kernel 的 `release-manifest.json` 和 `PROVENANCE.json`、Figures 的
`RELEASE.json`）在发布时同步改成新哈希，所以发布的副本自洽。

## 仍然留着的

- **用户名 `frank`**：出现在很多绝对路径里（`/home/frank/...`）。安装时这些路径会改写成你的家目录；没有被改写的只是发布清单里
  指向作者开发目录的记录性字段（构建收据、来源路径），它们在你的机器上不存在，也不会被读取。
- **一个主机名** `dragonforge-baremetal`：在 Core 发布的代码助手清单里。Core 发布按字节原样发布（运行时会核对），所以没有改。
- 第三方软件自带的作者署名和邮箱（Node.js、Kdenlive、Qt、Python 包等），属于它们的许可证内容。

## 怎么检查的

`workstation/tools/snapshot.py` 对每个要离开作者机器的文件：

1. **真实密钥值比对**：收集作者机器上所有密钥文件、token 文件的真实值和 `gh` 的登录 token，在每个文件里逐字查找；命中任何一个就停止，
   不能豁免。
2. **密钥模式扫描**：私钥、各家 API key 格式、JWT、带口令的 URL、`password=` 一类的赋值；命中必须在 `manifest/secret-review.json`
   里写明理由（目前豁免的都是测试用例和第三方库的示例）。
3. **个人信息扫描**（发布前单独跑）：邮箱、学校、主机名、局域网和 tailnet 地址、Wi-Fi 名、手表节点名、个人项目名。结果逐条看过，
   处理方式就是上面两张表。

GPU 节点和手表部分做了同样的检查：GPU 节点的模板里没有地址、UUID、令牌和用户路径；手表仓库的工作树里没有，
但它的 git 历史里有作者的邮箱和旧的演示数据路径（历史没有改写）。

如果你发现漏掉的个人信息，请开 issue。
