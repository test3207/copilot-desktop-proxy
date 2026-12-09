# 安装与更新

如果是新 Dev Box 且只需要 VS Code + LiteLLM，请按[新 Dev Box 快速上手](../README.md#新-dev-box-快速上手)操作；下面不带参数的安装会配置 Claude 客户端。

**首次安装和以后每次更新都只运行一个命令：**

```powershell
.\Install.cmd
```

（在仓库根目录；也可以双击。命令行 / AI 执行时用
`powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1`，它没有结尾的“按任意键”暂停。）
想让 AI 执行：让它按 [更新 skill](../.agents/skills/copilot-proxy-update/SKILL.md) 操作。

## 它会做什么

脚本按顺序完成以下步骤，已完成的部分会跳过，所以重复运行是安全的：

1. **检查正在运行的代理**：如有进行中的请求，先提示再决定是否重启（重启会中断正在生成的回答，Claude 会重连，历史不受影响）。
2. **更新文件**：Git 目录执行 `git pull --ff-only`，然后用拉取到的新版安装脚本继续。
   有未提交的修改时会停止并说明，不会覆盖你的修改。
3. **运行时**：按 `config/package-lock.json` 安装或升级 Python 与 Claude Code。
   已在用 `COPILOT_PROXY_PYTHON`、PATH 上的 Python 或已装的 Claude Code 时沿用，不重复下载。
4. **微软登录**：安装/更新固定版本的登录依赖；旧版“依赖 Copilot 数据库”的配置会静默切换为独立模式。
   没有任何登录配置、也没有 Copilot 桌面版时，会打开一次微软登录窗口。
5. **配置客户端网关**：默认首次配置 Claude Code CLI 和 Claude 桌面 App。
   CLI 合并用户设置并添加启动钩子；App 创建本地 Gateway 配置和凭据脚本。
   已有配置重复运行不会重复添加；已有其他网关、企业策略或用户修改导致冲突时会保留并说明。
   同时迁移旧版的脚本路径。
6. **重启并验证**：原来在运行就重启；原来被手动停止就保持停止；按需启动模式保持按需。
   最后检查运行版本、本地就绪，并发送一次短请求确认上游可用。

结束时会打印汇总和 **Needs your attention**（需要你处理的事项）。退出码：0 成功，1 失败，2 仅短请求失败。

## 常用选项

| 选项 | 作用 |
| --- | --- |
| `-SignIn [-Username name@contoso.com]` | 进行一次微软账号登录（首次、换账号、或持续 401） |
| `-StartupMode OnDemand` / `AtLogon` | 改为只在 Claude 需要时启动 / 恢复为登录 Windows 时启动 |
| `-Clients Both` / `Code` / `Desktop` / `Keep` | 默认配置 CLI 与 App；或仅配置 CLI、仅配置 App、仅迁移原有配置 |
| `-Force` | 有进行中的请求也直接重启 |
| `-NoPull` | 不拉取，直接安装当前文件（例如本地有修改时） |
| `-NoStart` | 只更新文件和配置，不停止 / 启动代理，也不发送验证请求 |
| `-SkipInferenceCheck` | 不发送最后的短请求 |
| `-BundledRuntime` / `-SkipClaude` | 强制在 `runtime\` 安装固定版本 / 不下载 Claude Code |
| `-AuthPython <python.exe>` | 指定用于创建登录环境的完整 Python |
| `-UpstreamProxy http://host:port` / `none` | 出站 HTTP 代理（网关请求、微软登录、运行时下载和 pip），`none` 恢复直连 |
| `-SignInBypassProxy On` / `Off` | 设置了出站代理时，微软登录是否绕过代理直连 |
| `-Port <端口>` | 本地监听端口（默认 8787），同时迁移已配置的 Claude 网关 |
| `-ThinkingCacheTtlSeconds <秒>` | `-1` 启用本机加密持久化；`0` 关闭；正整数为滑动内存 TTL（默认 `604800` 秒） |

端口、出站代理、登录绕过和续接缓存设置保存在 `proxy-options.json`，下次不传时保留。

### 长期续聊

在可信 Windows 机器上运行 `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1 -Clients Keep -ThinkingCacheTtlSeconds -1`。启用后，新记录可跨代理重启且不按年龄过期；旧进程的内存不会迁移。每个安装最多保留 8,192 条、64 MiB 加密载荷，达到任一上限按最近使用时间淘汰。

数据库位于 `%USERPROFILE%\.copilot-desktop-proxy\continuations\<安装标识>\cache.sqlite3`，按 Windows 当前用户用 DPAPI 加密续接块（可能包含思考摘要、签名或不透明数据）。键是本地范围和消息前缀的摘要，不保存完整提问、普通回答、登录令牌或明文会话 ID；数据库不进 Git、发布包或诊断包。关闭后不会自动擦除旧数据；需清理时先停止代理，只删除对应安装的 `continuations` 子目录，不要删除 `auth`。其他机器或 Windows 用户不应复制或复用此库。

**OpenAI 兼容客户端**：每个聊天新建 UUID（v4 或 v7），恢复同一聊天时沿用。三种等价传法：本机 Base URL `http://127.0.0.1:8787/sessions/<UUID>/v1`、请求头 `X-Proxy-Session-Id: <UUID>`（或 `X-LiteLLM-Session-Id`）、请求体 `metadata.session_id`。不要给所有聊天配同一个固定 UUID；相互冲突的标识不读写缓存，分叉聊天应换 UUID。会话 URL 的前缀不会发送给网关。

本机 Copilot CLI 的 OpenAI BYOK 示例（仅设置当前终端）：

```powershell
$chatId = [guid]::NewGuid().ToString()  # 新聊天生成；续聊复用原值
$env:COPILOT_PROVIDER_BASE_URL = "http://127.0.0.1:8787/sessions/$chatId/v1"
$env:COPILOT_PROVIDER_TYPE = 'openai'
$env:COPILOT_PROVIDER_WIRE_API = 'completions'
$env:COPILOT_MODEL = 'claude-opus-5-5[1m]'
$env:COPILOT_PROVIDER_MAX_PROMPT_TOKENS = '968000'
$env:COPILOT_PROVIDER_MAX_OUTPUT_TOKENS = '32000'
copilot
```

下次使用原来的 Base URL 和 CLI 自己的 `copilot --resume`：前者选择续接缓存，后者加载实际消息历史。CLI 默认 GitHub 路由不经过本代理。中间还有 LiteLLM 网关时，需要确认它把会话标识传到本代理，并保留工具调用 ID 和消息顺序。

**自动工具续接**：LiteLLM VS Code 的 `vscode-chat-*` 是窗口和开场消息的派生值，不能独立区分聊天。对此模式，或显式设置 `X-Proxy-Session-Id: auto` 的客户端，代理给适合的工具 ID 附上随机标识（本机保留 `__cdp1_` 后缀格式），网关收到的仍是原始 ID。两个相同开场的聊天不会共享标识。客户端必须把带标识的 ID 在历史中原样带回；纯文字、ID 被改写或历史被压缩时应使用显式 UUID。没有可靠标识或账号绑定时仍正常转发，不恢复其他会话的数据。`request_finished.thinking_cache_scoped` 表示有隔离范围；`thinking_cache_restored_count` 才表示实际恢复。两者都不代表后端提示缓存命中，也不保证消除 429。

## 需要你注意的情况

### 监听端口

用 `Install.cmd -Port 18787` 修改监听端口（整数 1–65535，默认 8787）。设置保存在安装目录的
`proxy-options.json` 的 `port` 中，启动脚本、Claude 配置生成、模型刷新和计划任务恢复都会使用该端口。
代理正在运行时，安装器会重启它；原来被手动停止或按需启动的保持不变。

已有的 Claude 网关仅在归属和内容校验通过后迁移；其他网关或被修改的 App 配置会保留并报错。
迁移后完整重开 Claude App、CLI 新开会话；其他手工配置的 API 客户端也需更新 base URL。
无需重新登录。Windows 保留或其他进程占用端口时，启动会报告具体端口及错误码，避免反复启动失败。

### 出站代理

需要通过 HTTP 代理访问外网时，安装时带上代理地址，例如：

```powershell
.\Install.cmd -UpstreamProxy http://proxy.example:8080
```

网关请求、模型目录、微软登录、Python/Claude Code 下载和登录依赖的 pip 安装都会经过该代理。只支持 `http://` 代理，HTTPS 通过 CONNECT 隧道，TLS 仍然端到端。需要认证时写成 `http://user:password@host:port`，特殊字符用百分号编码；代理地址不会出现在日志和诊断中。微软登录要直连时再加 `-SignInBypassProxy On`。恢复直连：`.\Install.cmd -UpstreamProxy none`。详见 [COMPATIBILITY.md](COMPATIBILITY.md#outbound-proxy)。

### 其他注意事项

- **不需要退出 Claude**，但建议在没有活动 session 时更新。
- **首次接入网关**：在普通 PowerShell 或资源管理器运行安装器。CLI 新开一个会话使用新设置；
  App 首次配置后保存工作并完整重开一次，欢迎页选择已配置网关的 Continue。
  普通更新不要求退出 Claude。自定义 CLI 目录会遵循 `CLAUDE_CONFIG_DIR`。
- **Codex 等应用中的终端**：若配置实际路径被重定向到应用私有目录，App 配置会报错，
  不再将私有目录内的写入报告为本机配置成功。请改用普通 PowerShell；只配置 CLI 可用 `-Clients Code`。
- **首次微软登录需要完整 Python 3.11+**（python.org 安装版，含 pip）。内置的嵌入式 Python 不能创建登录环境；
  脚本找不到时会提示并继续完成其余步骤。
- **从 1.1.19 及更早版本更新**：根目录的脚本已移到 `scripts/`、`shortcuts/` 等文件夹，
  旧的 `.\stop.ps1`、`.\start.ps1`、`setup-runtime.ps1` 命令不再存在，请改用 `Install.cmd`。
  脚本会自动迁移计划任务和客户端配置。若 Claude App 之后报网关凭据错误，保存工作后完全退出 App 再打开一次。
- **ZIP 安装或换目录**：新目录是一个新的安装（登录缓存、计划任务按目录区分），需要重新运行 `Install.cmd -SignIn`。
  先在旧目录运行 `shortcuts\Stop Proxy.cmd`，避免端口冲突。
- 登录只证明身份，不授予模型权限；403 表示账号或组织没有对应权限。
- 不要从别的机器复制认证缓存，不要手动升级登录依赖中固定的 MSAL 版本。
- 验证失败时运行 `shortcuts\Collect Diagnostics.cmd` 导出脱敏诊断；不要提交数据库、token、认证缓存或 Claude 数据目录。
