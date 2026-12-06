# 账号、API key 与登录

这个仓库里没有任何密钥。安装器分三类处理 `opencode.jsonc` 引用的密钥文件：

| 类别 | 例子 | 怎么来 |
|---|---|---|
| **只连本机服务的口令** | OpenCode 服务密码（`service.json`）、各本地服务的 token | 安装器为这台机器新生成 |
| **账号类 key** | DeepSeek、Context7 | 安装器先放一个明显的占位值，让配置能加载；用到那个提供方时才会认证失败。用 `tools/keys.py` 填真的 |
| **登录** | 模型提供方（`opencode auth login`）、Antigravity（`agy`）、GitHub（`gh auth login`） | 你自己运行登录命令 |

## 一步到位

```bash
cd opencode-stack/workstation
```

```bash
python3 -I tools/keys.py
```

```bash
python3 -I tools/keys.py setup
```

第一条列出每一项的状态（已有 / 占位 / 缺失）和怎么补，不显示任何值；第二条逐项引导你登录或粘贴（输入不回显，以 0600 写入）。
单独设置一项：`python3 -I tools/keys.py set deepseek`。

## 模型

默认（没装 `gpu-host` 档时）用智谱 GLM 编程套餐：`zai-coding-plan/glm-5.3`，标题和轻量任务用 `glm-5.3-flash`。

```bash
opencode auth login
```

选 Z.AI Coding Plan，粘贴 key。

换成别的提供方（例如 Anthropic、OpenCode Zen、DeepSeek）：

1. `opencode auth login` 登录那个提供方。
2. 编辑 `~/.config/opencode/opencode.jsonc`：在 `providers.<提供方>.models.<模型>` 里去掉 `"disabled": true`。
3. 把顶层 `model`、`agents.build.model`、`agents.title.model` 改成 `{ "providerID": "<提供方>", "model": "<模型>" }`。
4. 新开一个 TUI 即可（服务会热加载配置）。

TUI 里也可以随时切模型（`/models`），子代理沿用你当前的选择（last-model 插件）。

## 可选

| 什么 | 用于 | 怎么配 |
|---|---|---|
| Context7 key | `libdocs` 类文档查询 | `tools/keys.py set context7` |
| DeepSeek key | DeepSeek 模型 | `tools/keys.py set deepseek` |
| `agy` 登录 | 经 Antigravity 用 Gemini 模型 | 运行 `agy`，按提示登录 |
| `gh auth login` | `github` MCP（还需要 docker） | `gh auth login` |
| 网页搜索 | `websearch` 默认 Exa，后备 tinyfish / parallel / tavily / firecrawl | 按各自文档设置环境变量或 key |

## GPU 节点与手表的令牌

- GPU 节点的客户端令牌由节点生成，`gpu-node/client-links/pair-workstation.sh` 经 SSH 复制到工作站（`~/.local/state/opencode-rag/client.token`、
  `~/.local/state/opencode-voice/asr.token`）。
- 手表不需要任何 key：Tailscale 登录在手表上扫码完成，配对在电脑上批准。
