# Copilot Desktop Proxy

A Windows loopback proxy that connects **Claude Code**, **Claude Desktop** and
**OpenAI-compatible clients** to the model gateway available to your Microsoft
Copilot **Code** account.

**Windows x64 / ARM64 · Python standard library · MIT-licensed proxy source**

这是完整代理源码，包含 Claude App / Claude Code 接入、模型发现、流式响应、
用量统计、后台恢复、诊断、恢复默认配置和离线测试。
第三方运行时不随 Git 仓库分发；安装脚本会从 Python / Anthropic 官方地址下载。

## 新 Dev Box 快速上手

目标：在一台新的 **Windows x64 Dev Box** 上，用 VS Code 的 LiteLLM 扩展连接本机代理。准备好 Git、VS Code 和完整的 Python 3.11+（含 pip），并使用有 Copilot **Code** 权限、且组织允许用于此客户端的工作账号。每台机器单独登录，不要从旧机器复制凭据或整份 VS Code 设置。

**1. 安装代理。** 在新 Dev Box 的 PowerShell 执行。选本 fork 的 `main`（含 LiteLLM 补丁），不要选只镜像上游的 `upstream-main`。

```powershell
Set-Location $HOME
git clone --branch main https://github.com/test3207/copilot-desktop-proxy.git
if ($LASTEXITCODE -ne 0) { throw 'Clone failed; stop before installing.' }
Set-Location .\copilot-desktop-proxy
.\Install.cmd -SignIn -Clients Keep -SkipClaude -SkipInferenceCheck
```

按提示完成微软工作账号登录。安装汇总应显示 `Sign-in: standalone` 和 `Local check: ready`。这组参数不会新增 Claude 客户端配置，也不会发送计费测试请求。以后更新时，在同一目录运行 `.\Install.cmd -Clients Keep -SkipClaude -SkipInferenceCheck`，无需重新克隆。

**2. 验证本机状态。** 以下命令不调用模型：

```powershell
Invoke-RestMethod 'http://127.0.0.1:8787/diagnostics' |
    Select-Object service, credential_source, token_refresh_enabled, token_refresh_state
```

预期依次为 `copilot-desktop-proxy`、`standalone`、`True`、`ready`。如果不符，先检查安装汇总；不要在 VS Code 中填写微软令牌。

**3. 接入 VS Code。** 在新 Dev Box 安装扩展：

```powershell
code --install-extension vivswan.litellm-vscode-chat
```

在**同一台 Dev Box 的 VS Code 窗口**按 `Ctrl+Shift+P`，运行 `LiteLLM: Open Dashboard`，添加并保存下面的服务器。它是机器级配置，不能依赖 Settings Sync 自动带过来。

| 字段 | 值 |
| --- | --- |
| 名称 | `copilot-local` |
| Base URL | `http://127.0.0.1:8787/v1` |
| API key | 留空 |

运行 `LiteLLM: Sync Models Now`（中文：`LiteLLM: 立即同步模型`）。在聊天模型选择器的 `copilot-local` 分组里选 `claude-opus-5-5[1m]`（账号目录提供时）。上下文和推理档位由代理发布，不用手填。最后在**新会话**发一句短消息；收到回复才算端到端验收，这一步会产生模型用量。

**粘贴图片：** 同步后，在 LiteLLM Dashboard 展开模型，确认 **Vision: yes**。代理优先使用上游模型目录的 `capabilities.supports.vision`；若目录没有这个字段，已用 PNG 实测的 Opus 5.5、Sonnet 5.5 及当前指向它们的别名仍会声明图片输入。上游显式禁用时不会覆盖，也不会自动给未知版本开启。`Prompt caching` 是独立能力，不影响识图。

## 前置条件

- Windows 10/11 x64 或 ARM64（原生运行时），以及当前用户可写的安装目录。
- 一个具备 Copilot **Code** 模型访问权限的微软工作账号。
  完成一次微软账号登录后，**不再需要安装或打开 Copilot 桌面版**；
  已安装并登录 Copilot Code 的机器也可以直接沿用其登录信息。
- 账号和组织策略允许使用对应模型。普通 Copilot 网页聊天可用，并不代表 Code 网关可用。
- 微软登录需要一次完整的 [Python 3.11+](https://www.python.org/downloads/windows/)（含 pip），
  用于创建独立的登录环境；代理本身使用本目录的内置运行时即可。
- 如使用 Claude App，另行安装支持第三方推理模式的官方桌面客户端。

本项目不提供账号、模型权限或订阅，不开启受控的 Code 功能入口。
请只在你有权使用的账号和设备上运行，并遵循服务条款及组织策略。
它不是 Microsoft 或 Anthropic 的官方产品；客户端和上游协议更新可能影响兼容性。

## 安装与更新：一个入口

```powershell
git clone --branch main https://github.com/test3207/copilot-desktop-proxy.git
cd copilot-desktop-proxy
.\Install.cmd
```

以后更新也只运行 **Install.cmd**：它会 `git pull`、按需升级运行时和依赖、迁移旧配置、
重启代理（保留你的启动方式和“已停止”状态）并发送一次短请求验证，最后列出需要你处理的事项。
重复运行是安全的。没有 Copilot 桌面版的机器，首次运行会弹出一次微软账号登录；
已有 Copilot Code 的机器可随时运行 `Install.cmd -SignIn` 改为独立登录。
选项和细节见 [安装与更新](docs/UPDATE.md)，AI 执行请用 [更新 skill](.agents/skills/copilot-proxy-update/SKILL.md)。

默认安装会把 Claude Code CLI 和 Claude 桌面 App 接入本地网关；也可以用
`Install.cmd -Clients Code` 只配置 CLI，或 `-Clients Desktop` 只配置 App。
已有其他网关或企业策略时会报告冲突并保留设置。`-Clients Keep` 只迁移旧配置。

ZIP 用户：在 GitHub 选择 **Code → Download ZIP**，完整解压后双击 **Install.cmd**。

## 使用

日常入口都在 [`shortcuts/`](shortcuts) 文件夹，双击即可：

| 入口 | 作用 |
| --- | --- |
| `Launch Claude.cmd` | 启动代理并打开 Claude Code（可把项目文件夹拖到它上面） |
| `Launch Claude Desktop.cmd` | 配置并打开 Claude App（第三方网关模式） |
| `Enable Claude Clients.cmd` | 一次配置 CLI/Agency 与 App |
| `Start API.cmd` / `Stop Proxy.cmd` | 启动 / 停止代理与自动恢复 |
| `Sign In.cmd` | 微软账号登录（换账号或 401 时） |
| `Check Setup.cmd` / `Check Authorization.cmd` | 本地就绪检查 / 发送一次短请求验证上游 |
| `Open Report.cmd` / `Collect Diagnostics.cmd` | 用量报告 / 导出脱敏诊断 |
| `Restore Claude Defaults.cmd` / `Restore Claude Desktop.cmd` | 撤销本项目的 CLI / App 设置 |

### Claude Code

`Launch Claude.cmd` 为本次 CLI 配置代理，默认模型 **Copilot Auto (1M)**，跟随账号模型目录中的最新 Opus。
`/model` 可选择具体模型；`/context` 可检查客户端窗口预算。
1M 是客户端窗口配置，不代表所有上游模型都已通过满窗口验证。
安装器默认也配置普通 `claude`（合并用户设置并添加 SessionStart 启动钩子），新开 CLI 会话生效。

### Claude 桌面 App

1. 单独安装 [官方 Claude App](https://claude.ai/download)。
2. 双击 `Launch Claude Desktop.cmd`；已有 App 进程时，先保存工作并完整退出，再重新打开。
3. 选择已配置的第三方推理 / 自定义网关；欢迎页显示该配置时点击 **Continue**。

第三方网关模式无需 Claude.ai 登录。详细配置、策略冲突及撤销方式见 [Claude App 接入](docs/CLAUDE-DESKTOP.md)。
可选：只在 Claude 需要时启动代理，运行 `Install.cmd -StartupMode OnDemand`，见 [认证与按需启动](docs/TOKEN-REFRESH.md)。

### API 与用量

| 用途 | 地址 |
| --- | --- |
| Claude Code / Anthropic Messages base URL | `http://127.0.0.1:8787` |
| Claude App gateway base URL | `http://127.0.0.1:8787/desktop` |
| OpenAI Chat Completions base URL | `http://127.0.0.1:8787/v1` |
| LiteLLM 模型能力 / 推理档位（只读） | `http://127.0.0.1:8787/v1/model/info`、`http://127.0.0.1:8787/model_group/info` |
| 用量报告 | `http://127.0.0.1:8787/usage-viewer` |
| 本地就绪状态 | `http://127.0.0.1:8787/health` |

客户端若要求 API key，可使用非敏感占位字符串 `local-copilot-placeholder`。
真实 token 只存在于代理进程内存中；代理只监听 `127.0.0.1`，不应暴露到局域网或公网。
OpenAI 接口支持 Chat Completions，不宣称实现所有 OpenAI API（例如 Responses API）。

在 VS Code 的 LiteLLM 扩展中，将服务器地址设为 `http://127.0.0.1:8787/v1` 后同步模型即可，无需全局能力覆盖。推理档位取自当前模型目录，别名跟随它实际指向的模型；不选择档位时仍使用代理原有的默认策略。带 `[1m]` 的条目发布 1,000,000 token 的客户端总窗口，`copilot-auto`（无后缀）发布 200,000。

Opus 5.5、Opus 5 及当前指向它们的别名显式上报 `max_output_tokens: 32000`，推理与正文共用该额度。`[1m]` 条目因此上报 968,000 输入（放行 900K+ 长对话，同时避免扩展默认每轮请求 128,000 输出额度）；200K 的 `copilot-auto` 指向上述模型时上报 168,000 输入。其他模型不声明输出上限，仍为 LiteLLM 的默认输出额度预留 16,000。这是客户端预算，并非 Copilot 网关对最大输出的保证。

代理为 Opus 5.5 及指向它的别名声明提示缓存能力。开启 LiteLLM 的 `chat.promptCaching` 后，代理将内容块、工具定义和工具结果上的短时 `cache_control` 转为 Anthropic 标记。可在 5 分钟内发送相同的足够长前缀，比较 `/usage` 中的 `cache_creation_input_tokens`（写入）和 `cache_read_input_tokens`（命中）。这是**后端提示缓存**，不能通过本机延长 TTL，也不减少客户端发送的请求体大小。

OpenAI 流式转发只合写一次上游读取中已到达的事件（每次最多 16 帧），不会为了凑批而等待下一次读取；首个文字、推理和工具增量各自立即写出。`proxy.log` 的 `request_finished` 记录相对请求开始的毫秒数：`upstream_headers_ms` 是收到响应头，`upstream_first_event_ms` 是首次读到完整 SSE 事件；`upstream_first_text_ms` 与 `client_first_text_ms` 分别表示读到首个文字增量、写入本机 socket 完成。推理与工具对应 `reasoning`、`tool` 同名字段；未出现的类型不记时间。`stream_write_ms` 是累计 socket 写入时间，不含上游等待，也不代表 VS Code 的渲染时间。日志只记时间和计数，不记内容。

上游 POST 的 `upstream_connect_ms`、`upstream_send_ms`、`upstream_header_wait_ms` 分别是建连（含 DNS、TCP、可选代理隧道和 TLS）、发送请求、等待响应头的耗时，使用高精度单调时钟，单位毫秒。未进入的阶段不记录；已进入的阶段即使失败也计时。`upstream_attempts` 大于 1 时，三段耗时分别跨尝试累加，冷却等待记入 `upstream_retry_wait_ms`；`upstream_headers_ms` 则从本地请求开始计至最近一次收到响应头。`body_bytes` 与 `upstream_body_bytes` 分别是客户端请求体和单次转发请求体的字节数，不含 HTTP 头。OpenAI 转换后只序列化一次，使用紧凑 UTF-8；原生 Messages 的字节透传和既有兼容处理不变。

**本机续接缓存**只处理 OpenAI Chat Completions：客户端带回的签名 `thinking_blocks` 优先；若客户端省略，代理可恢复同一后端、账号、模型、会话和匹配历史前缀下的块。完整的上游回复也可提供这些块；不保存部分流或超过捕获上限的流，不补造未知内容。默认是 7 天滑动内存缓存。可信机器可选择[长期加密保存及 CLI 续聊](docs/UPDATE.md#长期续聊)。它不是聊天历史备份，原生 Messages 不经过此转换。

验证时可比较成功流 `request_finished` 的 `stream_signed_blocks_out`、`stream_redacted_blocks_out`，以及后续请求 `upstream_response` 的 `content_thinking_count`、`content_redacted_thinking_count`。这些是计数，不是块内容；后两项统计整个请求历史，不与上一轮逐一对应。LiteLLM 1.0.0 支持两种块，但 VS Code 1.148 的 BYOK `encrypted_content` 编码保留 `signature`，不保留 LiteLLM 的 `{type: "redacted_thinking", data}` 形状。代理已发送不等于客户端一定会回传。

默认启动时会启用后台 watchdog 和当前用户的 Windows 恢复任务；关闭 Claude 不会停止代理，
需要停用请运行 `Stop Proxy.cmd`。见 [自动恢复](docs/RECOVERY.md)。

## 常见问题

- **401 / 未就绪**：运行 `shortcuts\Sign In.cmd` 重新登录微软账号。Claude `/login` 不影响本代理。
- **403 / 模型不存在**：账号或组织策略没有该模型权限；`Check Authorization.cmd` 可区分本地与上游问题。
- **400 Long-lived prompt caching**：见 [兼容性说明](docs/COMPATIBILITY.md)。
- **“ToolSearch is no longer available”，MCP 工具全部完整声明**：1.1.21 起代理已兼容（新开会话生效），原因与验证方法见 [MCP tool search](docs/TOOL-SEARCH.md)。
- **VS Code 提示 “The model only supports 128 tools”**：VS Code 1.148 的 Copilot BYOK 桥在发送请求前最多保留 128 个工具。使用 **Configure Tools** 减少本次任务不需要的工具；调高 LiteLLM 的 `chat.maxToolsPerRequest` 无法恢复此前已被宿主裁掉的工具。
- **长会话报 “Request too large (max 32MB)”，不自动压缩**：上游的提示词扫描上限（约 2 MB 文本）返回 413；1.1.21 起代理把它改为 Claude Code 会自动压缩的 400 “prompt is too long”，见 [兼容性说明](docs/COMPATIBILITY.md)。
- **App 仍走 Claude.ai**：完整退出重开，选择第三方网关模式；CLI 环境变量不能替代 App 配置。
- **端口被另一目录占用**：先从旧目录运行 `Stop Proxy.cmd`，再在本目录运行 `Install.cmd`。
- **需要经代理访问上游**：见 [出站代理](docs/COMPATIBILITY.md#outbound-proxy)。

## 目录结构

| 路径 | 内容 |
| --- | --- |
| `Install.cmd` | 安装 / 更新的唯一入口 |
| `shortcuts/` | 双击使用的日常入口 |
| `scripts/` | PowerShell 启动、停止、恢复、安装脚本 |
| `src/` | 代理源码（Python 标准库）与用量页面 `web/` |
| `config/` | 运行时版本锁、登录依赖、Claude 设置模板、打包清单 |
| `docs/` | 详细文档 |
| `tests/` | 离线测试与单独运行的实际上游检查 |

运行状态（`runtime/`、`.run/`、`.data/`、日志）留在根目录且不进入 Git。
日志只有元数据，不含请求或响应正文：`proxy.log` 约保留一天的请求事件，
`proxy-errors.log` 只记失败事件（上游错误、超时、连接错误等），共约 10 MB，保留数周。
根目录的 `claude-gateway-auth.ps1` 只是兼容旧版 Claude App 配置的转发脚本。

## 开发与打包

```powershell
python -B -X utf8 -m unittest discover -s tests -t . -q
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\build-portable.ps1
```

离线测试使用合成数据与本地假上游，不能当作账号可用证明。
更多说明：[快速开始](docs/QUICKSTART.md) · [安装与更新](docs/UPDATE.md) · [日常操作](docs/SOP.md) ·
[开发](docs/DEVELOPMENT.md) · [自动恢复](docs/RECOVERY.md)。

## 许可证与第三方软件

代理源码采用 [MIT License](LICENSE)。Python、Claude Code、Claude App 和 Microsoft Copilot
仍适用各自许可证或服务条款；本项目不重新许可这些软件。见 [THIRD-PARTY.md](docs/THIRD-PARTY.md)。
