# 日常操作

## 启动与检查

入口在 `shortcuts\`。`Check Setup.cmd` 检查本地状态；`Check Authorization.cmd` 发送一条短请求验证上游。
已用 `Install.cmd -SignIn` 登录时不需要 Copilot 桌面版；仍沿用 Copilot 数据库且有多个账号数据库时，
交互启动器要求选择，非交互运行应显式设置 `COPILOT_PROXY_DB`。
不要在问题报告中粘贴数据库、Authorization header 或完整客户端配置。

## 升级

不需要退出 Claude。建议没有活动 session 时更新；活动中更新可能触发连接重试，
或中断正在生成的回答，需要手动重试。用户可自行选择更新时间。
运行 `Install.cmd`：拉取、升级、迁移、重启和验证一次完成，见 [安装与更新](UPDATE.md)。账号、日志、会话、运行状态不应提交到 Git。

## 诊断与停止

用量报告只统计经过本机代理的流量，不是账号全局额度或账单。
`Collect Diagnostics.cmd` 导出有界元数据，不自动上传。
401 运行 `shortcuts\Sign In.cmd` 重新登录；403、429、400 结合实际上游状态和兼容范围判断。
本地健康接口就绪并不证明推理成功。

### 检查上游 429

在仓库根目录读取最近一次 429（只读，不发送模型请求）：

```powershell
Get-ChildItem -File -Filter 'proxy.log*' |
    Select-String -SimpleMatch '"event": "upstream_http_error"' |
    ForEach-Object { $_.Line | ConvertFrom-Json } |
    Where-Object upstream_status -eq 429 |
    Sort-Object time -Descending | Select-Object -First 1 |
    Format-List time,request_id,upstream_status,upstream_error_type,upstream_error_code,retry_after*,anthropic_*,x_ratelimit_*
```

`upstream_status: 429` 表示 Copilot 网关返回了限流，不是本机代理拒绝；用 `request_id` 可关联同一请求的模型和状态。原生 Messages 接口不重试 429，直接将有效的上游 `Retry-After`（秒或 HTTP 日期；仅有 `retry-after-ms` 时向上取整为秒）返回客户端，由客户端自行退避。OpenAI Chat Completions 接口在尚未向客户端发送响应且上游给出有界正数冷却时间（`<= openai_rate_limit_retry_seconds`，默认 65 秒）时，会在监听客户端断开的同时按 `Retry-After` 等待并最多重试 3 次（记录 `upstream_429_retry` 与 `upstream_retry_wait_ms`）；超出范围或重试仍限流时同样将 `429` 与 `Retry-After` 返回客户端。`retry_after_kind` 为 `absent` 或 `invalid` 时不猜等待时间。

日志只记录上游实际提供的已知数字计数器：`anthropic_*` 可区分请求、总 token、输入和输出 token，`x_ratelimit_*` 可区分请求和总 token；`*_limit` 是上报的额度，`*_remaining` 是上报的余量。缺失不等于零；即使余量为零也不一定是唯一原因（部分 token 计数器会取整）。没有额度信息时，本机不能判断是账号、租户、模型还是共享容量限制，需由服务方核实。不保存原始响应头或错误正文。

`Stop Proxy.cmd` 停止代理与自动恢复；显式启动前保持停止。
`Restore Claude Defaults.cmd` 撤销 CLI/Agency 集成；`Restore Claude Desktop.cmd` 撤销 App 集成。
两者保留不属于本项目的设置和会话。恢复后重新打开终端或 App。
