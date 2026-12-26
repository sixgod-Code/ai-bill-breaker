# ai-bill-breaker

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![零外部依赖](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-2ECC71)](#)
[![MIT License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![默认安全](https://img.shields.io/badge/breaker-safe%20by%20default-orange)](#熔断动作与安全模型)

[English](README.md) | **简体中文**

**零外部依赖的 Linux 出站流量与 AI API 预算熔断器（`v2.0.0`）。**

`ai-bill-breaker` 用于保护自建服务器、代理节点与 AI 网关，防止月度出站流量超额计费或 AI API 费用失控。项目完全基于 Python 3.10+ 标准库实现，支持采集月度网络流量与多渠道 AI 费用、计算月度超支预测、通过五个通知渠道发送防重放告警、导出 Prometheus 指标，并在触发硬上限时按需执行安全熔断动作。

> **默认安全：** 所有具有破坏性的熔断动作（`disable-container`、`systemd-stop`、`ufw-egress-drop`、`poweroff`、`command`）**绝不会自动执行**，除非你同时显式传入 `--arm-breaker` **且**未启用 `--dry-run`。

---

## 系统架构

```mermaid
flowchart LR
    subgraph Collectors["数据采集器 (Collectors)"]
        E1["Linux 流量采集\nvnstat --json + 抗重启 /proc/net/dev\n自动排除虚拟网卡"]
        A1["本地 AI 日志\n.jsonl / .jsonl.gz + 通配符\n内置模型定价与缓存 Token 计费"]
        A2["远程 AI 账单接口\nOpenAI / OpenRouter / Anthropic\nPrism / 通用 usage_urls"]
    end

    subgraph Engine["评估引擎 (bill_breaker_pkg/engine.py)"]
        R["7 条阈值规则\n流量告警/熔断/超支预测\nAI 日/月度告警与熔断"]
        S["状态与安全护栏\n按 UTC 天去重 + 恢复通知\n熔断冷却期 (cooldown)\n纯内存密钥解析"]
        R --> S
    end

    subgraph Outputs["输出与熔断执行"]
        O1["终端仪表盘与 JSON\n进度条展示 + --json"]
        O2["Prometheus 指标导出\nnode_exporter .prom"]
        O3["多渠道告警通知\nWebhook HMAC-V2 / Discord\nSlack / Telegram / ntfy"]
        O4["安全熔断流水线\n多动作无 Shell argv 执行\n需显式 --arm-breaker"]
    end

    E1 --> R
    A1 --> R
    A2 --> R

    S --> O1
    S --> O2
    S --> O3
    S --> O4
```

---

## 快速开始

```bash
# 1. 克隆仓库
git clone https://github.com/sixgod-Code/ai-bill-breaker.git
cd ai-bill-breaker

# 2. 使用内置预设生成初始配置文件
python3 bill_breaker.py --config ~/.bill_breaker.json --init-config --preset gcp-free-195g

# 3. 校验配置语法、阈值合法性与密钥文件权限
python3 bill_breaker.py --config ~/.bill_breaker.json --validate-config

# 4. 演练通知渠道配置（安全：dry-run 不会发出真实 HTTP 请求）
python3 bill_breaker.py --config ~/.bill_breaker.json --test-notify --dry-run

# 5. 执行单次评估演练（安全：绝不触发熔断动作）
python3 bill_breaker.py --config ~/.bill_breaker.json --check-once --dry-run

# 6. 查看保存在 state_file 中的终端仪表盘状态
python3 bill_breaker.py --config ~/.bill_breaker.json --status
```

---

## 内置预设与配置示例

使用 `--init-config --preset <名称>` 快速生成任意预设：

| 预设名称 | 月流量上限 | 流量告警 / 熔断阈值 | AI 日 / 月预算上限 | 默认熔断动作 | 适用场景 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `default` | `100.0 GiB`（`tx`） | `80%` / `95%` | `$20.00` / `$200.00`（`warn 80%`） | `none` | 通用仅告警起步配置 |
| `gcp-free-195g` | `200.0 GiB`（`tx`） | `80%` / `97.5%`（`195 GiB`） | 关闭（`0.0`） | `poweroff`（延迟 `60s`） | 守护 GCP 免费层 200 GiB 出站流量 |
| `vultr-1tb` | `1024.0 GiB`（`tx`） | `80%` / `95%` | `$20.00` / `$200.00`（`warn 80%`） | `systemd-stop`（`sing-box`） | 1 TB 月流量 VPS 与代理服务保护 |
| `ai-api-guard` | 关闭（`0.0`） | — | `$10.00` / `$100.00`（`warn 80%`） | `disable-container`（`ai-gateway`） | AI 网关日志 + OpenRouter/OpenAI 预算控制 |
| `full-stack` | `1000.0 GiB`（`tx`） | `80%` / `95%` | `$20.00` / `$200.00`（`warn 80%`） | `["systemd-stop", "disable-container"]` | 服务器出站流量 + AI API 全栈联防 |

[`examples/`](examples/) 目录提供开箱即用的完整示例配置：

- [`examples/gcp-free-195g.json`](examples/gcp-free-195g.json) — GCP 免费额度 195 GiB 出站熔断（`poweroff` + 环境变量密钥引用）
- [`examples/ai-api-guard.json`](examples/ai-api-guard.json) — AI 网关 `.jsonl`/`.jsonl.gz` 日志 + OpenRouter/OpenAI/Anthropic 适配器与自定义 `model_pricing`
- [`examples/full-stack-guard.json`](examples/full-stack-guard.json) — 流量 + AI 预算 + Prometheus 导出 + 多动作串联熔断

---

## 密钥管理

请勿在 `config.json` 中硬编码 API Key、机器人 Token 或 Webhook 密钥。`ai-bill-breaker` 仅在评估阶段**纯内存解析**密钥引用，绝不会将明文密钥写入 `state_file` 或评估报告（HTTP 报错日志也会自动将密钥脱敏为 `***`）。

| 语法 | 行为说明 | 适用场景 |
| :--- | :--- | :--- |
| `"${ENV_VAR}"` | 内联环境变量替换（未设置时替换为空字符串 `""`） | `.env` 或 systemd `EnvironmentFile` |
| `"env:ENV_VAR"` | 读取指定环境变量的完整值 | 显式声明环境变量来源 |
| `"file:/path/to/secret"` | 读取磁盘 UTF-8 文件并去除首尾空白（支持 `~`） | systemd `LoadCredential` 或 Docker secrets |

支持密钥解析的配置字段：
- `notifications.*` 下的所有字符串字段
- `ai.providers[]` 中的 `api_key`、`bearer_token`、`token`、`url`、`base_url` 与 `headers.*`
- `ai.usage_urls[]` 中的纯 URL 字符串，或对象字段 `url`、`bearer_token`、`token`、`api_key` 与 `headers.*`

**POSIX 权限检查：** 在 Linux/macOS 上运行 `--validate-config` 时，若检测到配置文件包含明文密钥且存在同组/其他用户读写权限（`mode & 0o077`），工具会输出安全警告，提示执行 `chmod 600` 或改用密钥引用：

```bash
chmod 600 ~/.bill_breaker.json
```

---

## Linux 出站流量监控

1. **首选数据源（`vnstat --json`）：** 查询当月流量累计字节数，同时兼容 vnstat JSON v2（`name`、`traffic.month`/`traffic.monthly`）与 v1（`id`、`traffic.months`）。
2. **抗重启 `/proc/net/dev` 回退：** 当系统未安装 `vnstat` 或未匹配到网卡时，自动读取内核 RX（第 0 列）与 TX（第 8 列）字节计数器，并在 `state["egress_proc_tracker"]` 中维护持久化累加器：
   - **首次运行：** 以当前计数器之和初始化 `total_bytes`，使首次 `--check-once` 立即反映开机以来的流量。
   - **同月累计：** 正常累加 `curr - prev`；若 `curr < prev`（主机重启或计数器回绕），则累加 `curr`，避免重启前已消耗流量丢失。
   - **跨月切换：** 自动将 `total_bytes` 重置为 `0` 并以当前内核计数器作为新基线，避免上月流量泄漏到新账期。
3. **虚拟网卡自动排除：** 当 `egress.interfaces` 为空数组（`[]`）时，自动过滤匹配 `egress.exclude_interfaces` 通配符的虚拟接口：
   - 默认排除列表：`lo`、`docker*`、`veth*`、`br-*`、`virbr*`、`tailscale*`、`wg*`、`tun*`
   - 若指定 `egress.interfaces`（如 `["eth0"]`），则切换为严格白名单模式。
4. **方向控制（`egress.direction`）：** 支持 `"tx"`（出站，默认）、`"rx"`（入站）或 `"both"`（双向之和）。
5. **消耗速率与月末预测：** 计算 `daily_burn_gib`（为避免月初几分钟产生极端放大，已过天数下限钳制为 `0.25` 天）、`projected_gib`、`projected_percent` 与 `days_until_break`。当 `projected_percent >= egress.forecast_warn_percent`（默认 `105`）且实际流量尚未达到 `break_percent` 时，触发 `egress_forecast_warn` 预测告警。

---

## AI 费用追踪

`ai-bill-breaker` 会将以下三类来源的日度与月度美元开销汇总计算：

### 1. 本地 JSONL 与压缩日志（`ai.log_paths`）
- 原生支持 `.jsonl`、`.jsonl.gz`、`~` 路径展开以及通配符匹配（如 `/var/log/ai-gateway/usage-*.jsonl.gz`）。
- 自动解析 `timestamp`、`time`、`created_at`、`date` 字段（支持 ISO 8601、Unix 秒/毫秒时间戳、`YYYY-MM-DD`、`YYYY-MM`）。
- 若记录包含 `cost_usd` 或 `cost` 则直接使用；否则根据 `input_tokens`/`prompt_tokens`、`output_tokens`/`completion_tokens` 以及缓存 Token（`cached_tokens`、`cache_read_input_tokens`、`prompt_tokens_details.cached_tokens`、`input_tokens_details.cached_tokens`）自动核算费用（未命中缓存的输入 Token 为 `max(0, input - cached)`）。
- 内置每 1K Token 定价表（`DEFAULT_MODEL_PRICING`），采用最长前缀匹配并兼容厂商前缀与日期后缀（如 `openai/gpt-4o-mini`、`gpt-4o-2024-08-06`）：
  - `gpt-4o`、`gpt-4o-mini`、`gpt-4.1`、`gpt-4.1-mini`、`o3-mini`
  - `claude-3-7-sonnet`、`claude-sonnet-4`、`claude-haiku-3-5`
  - `gemini-2.5-pro`、`gemini-2.5-flash`
  - `deepseek-chat`、`deepseek-reasoner`
- 可通过 `ai.model_pricing` 覆盖或扩展模型单价，并通过 `input_usd_per_1k_tokens`、`output_usd_per_1k_tokens`、`cached_input_usd_per_1k_tokens` 配置兜底费率。

### 2. 官方与网关账单适配器（`ai.providers`）

| `type` | 请求接口 | 认证 / 请求头 | 说明 |
| :--- | :--- | :--- | :--- |
| `openai` | `GET {base_url}/v1/organization/costs?start_time=<月初时间戳>&bucket_width=1d&limit=31` | `Authorization: Bearer <api_key>` | 需使用 OpenAI Organization Admin Key |
| `openrouter` | `GET {base_url}/api/v1/key` | `Authorization: Bearer <api_key>` | 读取 `usage_daily` 与 `usage_monthly`（或 `usage`） |
| `anthropic` | `GET {base_url}/v1/organizations/cost_report?starting_at=<月初ISO时间>&bucket_width=1d` | `x-api-key`、`anthropic-version: 2023-06-01` | 可选 `amount_unit`：`"usd"`（默认）或 `"cents"` |
| `prism` / `generic` | `GET <url>`（或 `base_url`） | 可选 `Authorization: Bearer <api_key>` + 自定义 `headers` | 兼容汇总 JSON（`daily_usd`/`monthly_usd`）或明细数组 |

`ai.providers` 配置示例：

```json
{
  "ai": {
    "providers": [
      {
        "name": "openrouter",
        "type": "openrouter",
        "enabled": true,
        "api_key": "${OPENROUTER_API_KEY}"
      },
      {
        "name": "openai",
        "type": "openai",
        "enabled": true,
        "api_key": "${OPENAI_API_KEY}"
      },
      {
        "name": "anthropic",
        "type": "anthropic",
        "enabled": true,
        "api_key": "${ANTHROPIC_API_KEY}",
        "amount_unit": "usd"
      },
      {
        "name": "prism-gateway",
        "type": "prism",
        "enabled": true,
        "url": "https://gateway.example.com/v1/usage/summary",
        "api_key": "${PRISM_API_KEY}"
      }
    ]
  }
}
```

### 3. 通用费用接口（`ai.usage_urls`）
支持纯 URL 字符串或配置对象（`{"url": "...", "bearer_token": "${TOKEN}", "headers": {...}}`），可解析汇总对象（`daily_usd`/`today_usd`、`monthly_usd`/`month_usd`）或带时间戳的消费记录列表（`data`、`usage`、`items` 或顶层数组）。

---

## 通知渠道与 Webhook HMAC-V2 验签

在 `notifications` 下可同时启用任意多个渠道。每条告警规则按 UTC 日期（`YYYY-MM:YYYY-MM-DD`）去重，避免定时任务刷屏；当已触发告警恢复正常且 `notifications.notify_on_recovery` 为 `true`（默认）时，会自动发送 `recovery` 恢复通知。5xx 或网络异常最多重试 `notifications.retries` 次（默认 `2`，4xx 错误不重试）。

| 通知渠道 | 配置字段 | 消息格式 |
| :--- | :--- | :--- |
| **通用 Webhook** | `webhook_url`、`webhook_secret` | 标准 JSON 事件体 + HMAC-SHA256 V2 与兼容旧版签名头 |
| **Discord** | `discord_webhook_url` | 按级别着色的 Embed 卡片（`break` 红、`warn` 橙、`recovery` 绿、`test` 蓝） |
| **Slack** | `slack_webhook_url` | Block Kit 卡片（转义 `mrkdwn`）+ 纯文本回退 |
| **Telegram** | `telegram_bot_token`、`telegram_chat_id` | HTML 转义状态卡片（调用 `sendMessage` 并校验响应 `ok` 字段） |
| **ntfy** | `ntfy_url`、`ntfy_token`（可选） | 纯文本推送，按级别映射 `Priority` 与 `Tags` 请求头 |

### Webhook 签名请求头（HMAC-V2）

当配置了 `notifications.webhook_secret` 时，每次通用 Webhook `POST` 请求均会附加以下请求头：

- `X-Bill-Breaker-Timestamp`：`<unix_epoch_seconds>`
- `X-Bill-Breaker-Signature-V2`：`t=<ts>,v1=<hex>` —— 对 `f"{ts}.".encode("utf-8") + raw_body` 计算 `HMAC-SHA256`（防重放攻击）
- `X-Bill-Breaker-Signature`：`sha256=<hex>` —— 对 `raw_body` 计算 `HMAC-SHA256`（兼容旧版接收端）

> **严格失败关闭（Fail-Closed）：** 接收端应始终优先校验 `X-Bill-Breaker-Signature-V2`。只要存在 `X-Bill-Breaker-Signature-V2` 且验签失败或时间戳偏差超过容忍窗口，验证会直接拒绝，绝不降级回退到旧版签名。

### 使用 `scripts/verify-webhook-sig.py` 验证签名

仓库内置零依赖独立验签脚本，可用于接收端联调、CI 测试或故障排查：

```bash
# 从标准输入验证防重放 V2 签名（默认最大时间偏差 max-age 为 300 秒）
cat payload.json | python3 scripts/verify-webhook-sig.py \
  --secret "$BILL_BREAKER_WEBHOOK_SECRET" \
  --sig-v2 "t=1735200000,v1=<hex_digest>" \
  --max-age 300

# 从文件验证旧版兼容签名
python3 scripts/verify-webhook-sig.py payload.json \
  --secret "$BILL_BREAKER_WEBHOOK_SECRET" \
  --sig-legacy "sha256=<hex_digest>"
```

验签工具退出码：`0`（签名有效）、`1`（签名不匹配或时间戳过期）、`2`（缺少参数或无法读取载荷）。

---

## 熔断动作与安全模型

### 四重安全保障
1. **双重安全锁：** 除非同时显式传入 `--arm-breaker` **且**省略 `--dry-run`，否则任何熔断动作都**不会执行**。未武装时仅记录 `status="not_armed"` 并输出计划执行的命令。
2. **无 Shell 直接执行：** 所有动作均确定性地编译为 `argv` 数组，通过 `subprocess.run(argv, ...)` 直接调用（自定义 `command` 字符串使用 `shlex.split` 解析，不经由 shell，避免命令注入）。
3. **冷却期防抖（Cooldown）：** 熔断成功或部分执行（`executed` / `partial_failure`）后，在 `breaker.cooldown_seconds`（默认 `3600` 秒）内不会重复触发（返回 `status="cooldown"`）。
4. **防 SSH 失联保护：** 执行 `ufw-egress-drop` 时默认开启 `ufw_preserve_ssh: true`，会先执行 `ufw allow <ufw_ssh_port>/tcp`（默认端口 `22`），再应用出站拒绝策略。

### 支持的 6 种熔断动作

| 动作名称 | 配置字段 | 实际规划命令 |
| :--- | :--- | :--- |
| `none` | *（默认）* | 不执行任何命令（仅告警） |
| `disable-container` | `containers`（列表）和/或 `container` | 逐个执行 `docker update --restart=no <c>` 与 `docker stop <c>` |
| `systemd-stop` | `systemd_units`（列表） | 逐个执行 `systemctl stop <unit>` |
| `ufw-egress-drop` | `ufw_preserve_ssh`（`true`）、`ufw_ssh_port`（`22`）、`ufw_destination`（`"any"`） | 先放行 `ufw allow <port>/tcp`（若启用），再执行 `ufw default deny outgoing` 或 `ufw deny out to <dest>` |
| `poweroff` | `poweroff_delay_seconds`（`60`） | `> 0` 时执行 `shutdown -h +<分钟> "ai-bill-breaker threshold breached"`（可用 `shutdown -c` 取消）；`<= 0` 时执行 `systemctl poweroff` |
| `command` | `command`（字符串或数组） | 无 Shell 直接执行解析后的 `argv` |

### 多动作串联流水线
通过 `breaker.actions` 可按顺序编排多个熔断动作（当 `breaker.actions` 非空时，优先于单个 `breaker.action` 生效）：

```json
{
  "breaker": {
    "action": "none",
    "actions": ["systemd-stop", "disable-container"],
    "systemd_units": ["sing-box"],
    "containers": ["ai-gateway"],
    "cooldown_seconds": 3600
  }
}
```

---

## 生产部署（systemd + Prometheus）

### 使用 `scripts/install-systemd.sh` 一键部署

安装脚本会自动部署经过安全加固的 `oneshot` systemd 服务（启用 `UMask=0077`、`PrivateTmp=yes`、`ProtectHome=read-only`、`ProtectKernelTunables=yes`、`ProtectKernelModules=yes`、`LockPersonality=yes`）与定时触发器（默认每 `5min` 运行一次，`OnBootSec=1min`、`RandomizedDelaySec=15s`、`Persistent=true`）。

默认安装为**安全仅告警模式**（不带 `--arm-breaker`）：

```bash
# 1. 以安全仅告警模式安装（默认 5 分钟轮询）
sudo bash scripts/install-systemd.sh --preset gcp-free-195g

# 2. 在 /etc/ai-bill-breaker/env（权限 0600）中填入密钥，并按需调整 /etc/ai-bill-breaker/config.json
sudo chmod 600 /etc/ai-bill-breaker/env /etc/ai-bill-breaker/config.json

# 3. 可选：确认演练与告警无误后，追加 --arm 正式武装熔断器
sudo bash scripts/install-systemd.sh --preset gcp-free-195g --interval 5min --arm

# 4. 查看运行状态、定时器与日志
ai-bill-breaker --config /etc/ai-bill-breaker/config.json --status
systemctl status ai-bill-breaker.timer
journalctl -u ai-bill-breaker.service -n 50 --no-pager

# 5. 卸载（移除 systemd 单元与程序文件；自动保留 /etc/ai-bill-breaker 与 /var/lib/ai-bill-breaker）
sudo bash scripts/install-systemd.sh --uninstall
```

安装脚本支持参数：`--preset <名称>`、`--config-dir <路径>`（默认 `/etc/ai-bill-breaker`）、`--install-dir <路径>`（默认 `/usr/local/lib/ai-bill-breaker`）、`--interval <周期>`（默认 `5min`）、`--arm`、`--force`（覆盖前自动备份旧配置为 `.bak`）、`--uninstall`。

### Prometheus `node_exporter` Textfile 导出

通过命令行 `--prom-out` 或配置文件中的 `"prom_output_path"` 字段即可原子写入 `.prom` 指标文件：

```bash
python3 bill_breaker.py \
  --config /etc/ai-bill-breaker/config.json \
  --check-once \
  --prom-out /var/lib/node_exporter/textfile_collector/ai_bill_breaker.prom
```

导出指标清单：

| 指标名称 | 类型 | 说明 |
| :--- | :--- | :--- |
| `ai_bill_breaker_egress_gib` | `gauge` | 当月累计网络出站流量（GiB） |
| `ai_bill_breaker_egress_cap_gib` | `gauge` | 配置的月度网络出站流量上限（GiB） |
| `ai_bill_breaker_egress_projected_gib` | `gauge` | 预测的月末累计网络出站流量（GiB） |
| `ai_bill_breaker_ai_daily_usd` | `gauge` | 当日累计 AI API 费用（USD） |
| `ai_bill_breaker_ai_monthly_usd` | `gauge` | 当月累计 AI API 费用（USD） |
| `ai_bill_breaker_status_code` | `gauge` | 熔断器总体状态码（`0`=正常，`1`=告警，`2`=熔断） |
| `ai_bill_breaker_last_run_timestamp` | `gauge` | 最近一次评估的 Unix 时间戳 |

---

## CLI 参考与退出码约定

### CLI 参数一览

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--config <path>` | `~/.bill_breaker.json` | JSON 配置文件路径 |
| `--init-config` | `false` | 生成初始配置文件后退出 |
| `--preset <name>` | `default` | 与 `--init-config` 配合使用的预设（`default`、`gcp-free-195g`、`vultr-1tb`、`ai-api-guard`、`full-stack`） |
| `--force` | `false` | 与 `--init-config` 配合使用，覆盖已存在的配置文件 |
| `--validate-config` | `false` | 校验配置格式、阈值范围与密钥文件权限 |
| `--test-notify` | `false` | 向所有已配置渠道发送测试通知并输出投递结果表 |
| `--status` | `false` | 读取 `state_file` 展示最近一次仪表盘（加 `--json` 输出原始 JSON） |
| `--reset-state` | `false` | 清除已触发告警、活跃状态、报告与冷却时间（保留 `egress_proc_tracker`） |
| `--reset-all` | `false` | 清空整个状态文件（包括 `egress_proc_tracker`） |
| `--check-once` | `false` | 执行单次评估周期后退出 |
| `--watch` | `false` | 按 `interval_seconds` 持续运行，优雅响应 `SIGINT`/`SIGTERM` |
| `--strict-exit` | `false` | 与 `--check-once` 配合，按状态返回 `0`（正常）、`10`（告警）或 `20`（熔断） |
| `--dry-run` | `false` | 演练模式：规划动作与渲染通知，但不执行熔断且不发送网络请求 |
| `--arm-breaker` | `false` | 显式武装熔断器，允许在触发熔断规则时执行动作 |
| `--json` | `false` | 输出机器可读的 JSON 格式 |
| `--prom-out <path>` | `""` | 原子写入 Prometheus `node_exporter` `.prom` 指标文件 |
| `--version` | — | 打印版本号（`ai-bill-breaker 2.0.0`）并退出 |

### 退出码约定（Exit Codes）

| 退出码 | 常量名 | 含义 |
| :--- | :--- | :--- |
| `0` | `EXIT_OK` | 执行成功 / 正常状态（不加 `--strict-exit` 时 `--check-once` 默认返回 `0`） |
| `1` | — | 执行 `--test-notify` 时至少有一个通知渠道发送失败 |
| `2` | `EXIT_CONFIG_ERROR` | 配置文件缺失、JSON 语法错误、`--validate-config` 未通过，或 `--init-config` 目标已存在且未传 `--force` |
| `10` | `EXIT_WARN` | 使用 `--check-once --strict-exit` 时存在活跃告警（`egress_warn`、`egress_forecast_warn`、`ai_daily_warn`、`ai_monthly_warn`） |
| `20` | `EXIT_BREAK` | 使用 `--check-once --strict-exit` 时存在活跃熔断（`egress_break`、`ai_daily_break`、`ai_monthly_break`） |

---

## 测试与验证

运行完整的零依赖测试与校验套件（与 GitHub Actions CI 保持一致）：

```bash
# 1. Python 字节码编译检查
python3 -m py_compile bill_breaker.py bill_breaker_pkg/*.py scripts/verify-webhook-sig.py

# 2. systemd 安装脚本语法检查
bash -n scripts/install-systemd.sh

# 3. 运行标准库单元测试套件
python3 -m unittest discover -s tests -v

# 4. 校验全部示例配置
for cfg in examples/*.json; do
  python3 bill_breaker.py --config "$cfg" --validate-config
done
```

---

## 许可证

[MIT](LICENSE)
