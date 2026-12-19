# Remote Experiment Operations (`kevin@192.168.188.2`)

本地仓库仅负责编写与审阅代码；全部在线实验在远程 Linux 服务器上运行。

## 1. 安全原则

- **禁止提交或上传 `.env`**：`.env` 仅在远程服务器上手动创建（`chmod 600 ~/ConcPlanVerify/.env`），严禁 `scp`、`git add` 或写入任何脚本。
- **禁止硬编码地址/密钥/模型名**：代码与配置文件（如 [remote_experiment.example.json](file:///E:/local-repos/ConcPlanVerify/experiments/remote_experiment.example.json)）仅声明环境变量名（`base_url_env`、`api_key_env`、`model_id_env`）。
- **自动脱敏**：`redact_secrets()` 会自动擦除所有含 `KEY`/`TOKEN`/`SECRET`/`AUTH` 环境变量的值，以及 `Authorization: Bearer ...`、`x-api-key: ...`、`sk-...` 片段，覆盖 `LlmError`、`llm_trace/`、`run.log` 和 `events.jsonl`。

## 2. 磁盘空间提示（`192.168.188.2`）

实测根分区 `/` 仅剩约 **2.6 GB**（`/dev/shm` 可用约 **15 GB** RAM tmpfs）：
- [remote_setup.sh](file:///E:/local-repos/ConcPlanVerify/scripts/remote/remote_setup.sh) 默认在 `/dev/shm/concplan-build-$USER` 下编译 `concir-backend`，只把最终 release 二进制拷入 `backends/concir/target/release/`，随后立即清理构建缓存。
- 在 `/` 清理出更多空间且安装匹配 `rustc-dev` 的 nightly 工具链之前，默认不安装新的 nightly、也不默认构建 `spn`（需要时显式传 `-BuildSpn`）。

## 3. 支持的 Provider 协议（纯标准库 HTTP，远程免装 SDK）

| `provider` 值（含别名） | 端点 | 默认认证头 | 关键说明 |
| --- | --- | --- | --- |
| `responses`（`response`, `openai-responses`） | `POST <base>/responses` | `Authorization: Bearer <key>` | 使用 `instructions` + `input`；若网关不接受顶层 `instructions`，设置 `CONCPLAN_RESPONSES_INLINE_SYSTEM=1` |
| `anthropic`（`anthropic-messages`, `messages`, `claude`） | `POST <base>/messages` | `x-api-key: <key>`（可设 `auth_mode: "bearer"` 或 `"both"`） | 发送 `anthropic-version`（默认 `2023-06-01`）；开启 `thinking_enabled` 时自动省略 `temperature` |
| `chat_completions`（`chat-completions`, `openai`） | `POST <base>/chat/completions` | `Authorization: Bearer <key>` | OpenAI 兼容 Chat Completions 回退通道 |

`<base>` 结尾有无 `/` 或 `/v1` 均可自动规范化，避免重复拼接 `/v1/v1`。

## 4. 远程 `.env` 配置示例

在远程服务器 `~/ConcPlanVerify/.env` 手动创建（`chmod 600`），可参照 [.env.example](file:///E:/local-repos/ConcPlanVerify/.env.example)。若你的网关使用自定义变量名，无需改代码，直接通过 CLI 覆盖：

```powershell
# 例：在远程用自定义环境变量名执行 Responses + Anthropic 预检
.\scripts\remote\remote_ctl.ps1 -Action preflight -RunId check1 `
  -ExtraArgs "--base-url-env MY_URL_VAR --api-key-env MY_KEY_VAR --model-spec m_resp:MY_RESP_MODEL:responses --model-spec m_ant:MY_ANT_MODEL:anthropic:x-api-key"
```

## 5. 超时、重试、断点续跑与日志复核

- **HTTP 层**：同时强制单次请求超时（`request_timeout_s`）与重试总超时（`total_request_timeout_s`）。分类处理 `401/403`（不重试）、`400/404/422`（不重试）、`408`（重试）、`429`（按 `Retry-After` 重试）、`5xx`/网络/超时（指数退避 + 抖动重试）。
- **Cell 隔离**：每个 `(task, model, arm, rep)` 在独立子进程运行，受 `cell_timeout_s` 硬超时保护；超时直接终止整个进程组（防止残留 `concir-backend` 进程）。
- **熔断与信号**：连续基础设施故障达到 `max_consecutive_failures` 自动熔断；收到 `SIGINT`/`SIGTERM` 会保存已完成结果并标记为 `interrupted_resumable`。
- **断点续跑**：`--resume` 跳过已有 `record.json` 的 cell；`--retry-failed` 仅重跑可重试故障（`cell_timeout`/`timeout`/`rate_limit`/`server_error`/`network_error`/`interrupted`）。
- **产出文件**：`run.log`、`events.jsonl`、`preflight.json`、`matrix_manifest.json`、`effective_config.json`、`results.jsonl`、`fairness_check.json`、`summary.json`、`cells/<cell_id>/record.json` 及 `cells/<cell_id>/llm_trace/trace_summary.json`。

## 6. 本地一键控制命令

```powershell
# 1) 远程初始化并编译 concir-backend（/dev/shm）+ 跑离线冒烟测试
.\scripts\remote\remote_ctl.ps1 -Action setup

# 2) 代码推送后同步到远程
.\scripts\remote\remote_ctl.ps1 -Action sync

# 3) 空跑（检查环境变量名是否存在、磁盘、二进制与 manifest）
.\scripts\remote\remote_ctl.ps1 -Action dry-run -RunId dry1

# 4) 连通性预检（每个模型发送一条 max_tokens=16 的 ping）
.\scripts\remote\remote_ctl.ps1 -Action preflight -RunId pf1

# 5) 后台 tmux 启动实验
.\scripts\remote\remote_ctl.ps1 -Action start -RunId exp1

# 6) 查看状态 / 日志 / 优雅停止 / 拉取脱敏结果到 results/remote/exp1/
.\scripts\remote\remote_ctl.ps1 -Action status
.\scripts\remote\remote_ctl.ps1 -Action logs -RunId exp1 -LogLines 100
.\scripts\remote\remote_ctl.ps1 -Action stop -RunId exp1
.\scripts\remote\remote_ctl.ps1 -Action fetch -RunId exp1
```
