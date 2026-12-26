# ai-bill-breaker

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-2ECC71)](#)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Safe by Default](https://img.shields.io/badge/breaker-safe%20by%20default-orange)](#circuit-breaker-actions--safety-model)

**English** | [简体中文](README_CN.md)

**Zero-dependency Linux egress & AI API budget circuit breaker (`v2.0.0`).**

`ai-bill-breaker` protects self-hosted servers, proxies, and AI gateways from runaway bandwidth bills and API spend spikes. Built exclusively on the Python 3.10+ standard library, it collects monthly network egress and multi-provider AI spend, forecasts end-of-month overruns, dispatches replay-protected alerts across five notification channels, exports Prometheus metrics, and optionally trips a safe circuit-breaker action when hard limits are breached.

> **Safe by default:** Destructive circuit-breaker actions (`disable-container`, `systemd-stop`, `ufw-egress-drop`, `poweroff`, `command`) **never execute** unless you explicitly pass `--arm-breaker` **and** omit `--dry-run`.

---

## Architecture

```mermaid
flowchart LR
    subgraph Collectors["Collectors"]
        E1["Linux Egress\nvnstat --json + reboot-safe /proc/net/dev\nvirtual iface exclusion"]
        A1["Local AI Logs\n.jsonl / .jsonl.gz + globs\nbuilt-in model & cached pricing"]
        A2["Remote AI APIs\nOpenAI / OpenRouter / Anthropic\nPrism / Generic usage_urls"]
    end

    subgraph Engine["Evaluation Engine (bill_breaker_pkg/engine.py)"]
        R["7 Threshold Rules\negress warn/break/forecast\nai daily & monthly warn/break"]
        S["State & Guardrails\nper-UTC-day dedup\nrecovery events + cooldown\nin-memory secret resolution"]
        R --> S
    end

    subgraph Outputs["Outputs & Remediation"]
        O1["Terminal Dashboard & JSON\nprogress bars + --json"]
        O2["Prometheus Textfile\nnode_exporter .prom"]
        O3["Multi-Channel Alerts\nWebhook HMAC-V2 / Discord\nSlack / Telegram / ntfy"]
        O4["Safe Circuit Breaker\nmulti-action argv pipeline\nrequires --arm-breaker"]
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

## Quickstart

```bash
# 1. Clone the repository
git clone https://github.com/sixgod-Code/ai-bill-breaker.git
cd ai-bill-breaker

# 2. Generate a starter configuration from a built-in preset
python3 bill_breaker.py --config ~/.bill_breaker.json --init-config --preset gcp-free-195g

# 3. Validate syntax, thresholds, and secret permissions
python3 bill_breaker.py --config ~/.bill_breaker.json --validate-config

# 4. Dry-run notification channel check (safe: sends no network requests)
python3 bill_breaker.py --config ~/.bill_breaker.json --test-notify --dry-run

# 5. Run a single evaluation cycle in dry-run mode (safe: never trips breaker)
python3 bill_breaker.py --config ~/.bill_breaker.json --check-once --dry-run

# 6. Inspect the persisted terminal dashboard from state_file
python3 bill_breaker.py --config ~/.bill_breaker.json --status
```

---

## Built-in Presets & Examples

Generate any preset with `--init-config --preset <name>`.

| Preset | Egress Cap | Egress Warn / Break | AI Daily / Monthly Cap | Default Breaker Action(s) | Intended Use Case |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `default` | `100.0 GiB` (`tx`) | `80%` / `95%` | `$20.00` / `$200.00` (`warn 80%`) | `none` | Balanced alert-only starter |
| `gcp-free-195g` | `200.0 GiB` (`tx`) | `80%` / `97.5%` (`195 GiB`) | Disabled (`0.0`) | `poweroff` (`60s` delay) | Protect GCP Always Free egress tier |
| `vultr-1tb` | `1024.0 GiB` (`tx`) | `80%` / `95%` | `$20.00` / `$200.00` (`warn 80%`) | `systemd-stop` (`sing-box`) | Guard 1 TB VPS egress & proxy service |
| `ai-api-guard` | Disabled (`0.0`) | — | `$10.00` / `$100.00` (`warn 80%`) | `disable-container` (`ai-gateway`) | Cap AI gateway logs + OpenRouter/OpenAI |
| `full-stack` | `1000.0 GiB` (`tx`) | `80%` / `95%` | `$20.00` / `$200.00` (`warn 80%`) | `["systemd-stop", "disable-container"]` | Combined VPS egress + AI spend guard |

Ready-to-use annotated configuration templates in [`examples/`](examples/):

- [`examples/gcp-free-195g.json`](examples/gcp-free-195g.json) — GCP free-tier 195 GiB egress guard with `poweroff` breaker and env-referenced alerts
- [`examples/ai-api-guard.json`](examples/ai-api-guard.json) — AI gateway `.jsonl`/`.jsonl.gz` + OpenRouter/OpenAI/Anthropic billing adapters with custom `model_pricing`
- [`examples/full-stack-guard.json`](examples/full-stack-guard.json) — Combined egress + AI spend + Prometheus textfile export + multi-action breaker pipeline

---

## Secret Management

Avoid hardcoding API keys, bot tokens, or webhook secrets directly in `config.json`. `ai-bill-breaker` resolves secret references **in memory only** during evaluation and never writes resolved secrets into `state_file` or reports (HTTP error strings also redact configured secrets as `***`).

| Syntax | Behavior | Best For |
| :--- | :--- | :--- |
| `"${ENV_VAR}"` | Inline environment variable substitution (unset variables resolve to `""`) | `.env` / systemd `EnvironmentFile` |
| `"env:ENV_VAR"` | Reads the full value of `ENV_VAR` | Explicit env-only references |
| `"file:/path/to/secret"` | Reads and trims UTF-8 contents from disk (supports `~`) | systemd `LoadCredential` / Docker secrets |

Supported fields for secret resolution:
- All string fields under `notifications.*`
- `ai.providers[]`: `api_key`, `bearer_token`, `token`, `url`, `base_url`, and `headers.*`
- `ai.usage_urls[]`: plain URL strings, or object fields `url`, `bearer_token`, `token`, `api_key`, and `headers.*`

**POSIX permission check:** When running `--validate-config` on Linux/macOS, if `config.json` contains literal secrets and has group/world permissions (`mode & 0o077`), a warning is emitted advising `chmod 600` or switching to secret references:

```bash
chmod 600 ~/.bill_breaker.json
```

---

## Linux Egress Tracking

1. **Primary collector (`vnstat --json`):** Queries current-month byte totals from `vnstat` (supporting both vnstat JSON v2 `name` / `traffic.month` / `traffic.monthly` and v1 `id` / `traffic.months`).
2. **Reboot-safe `/proc/net/dev` fallback:** If `vnstat` is not installed or returns no matching interfaces, `ai-bill-breaker` reads kernel RX (column 0) and TX (column 8) counters and maintains a persistent accumulator in `state["egress_proc_tracker"]`:
   - **First run:** Seeds `total_bytes` from current counters so `--check-once` reflects traffic since boot immediately.
   - **Same month:** Adds `curr - prev` normally; if `curr < prev` (host reboot or counter wrap), adds `curr` so pre-reboot bytes are preserved.
   - **Month rollover:** Resets `total_bytes` to `0` and baselines current counters so prior-month uptime traffic does not leak into the new billing month.
3. **Virtual interface auto-exclusion:** When `egress.interfaces` is empty (`[]`), interfaces matching `egress.exclude_interfaces` globs are excluded automatically:
   - Default exclusions: `lo`, `docker*`, `veth*`, `br-*`, `virbr*`, `tailscale*`, `wg*`, `tun*`
   - Set `egress.interfaces` (e.g. `["eth0"]`) to switch to an explicit allowlist.
4. **Direction (`egress.direction`):** `"tx"` (outbound, default), `"rx"` (inbound), or `"both"` (`tx + rx`).
5. **Burn-rate & month-end forecast:** Calculates `daily_burn_gib` (clamping elapsed month time to `>= 0.25` days to avoid early-month spikes), `projected_gib`, `projected_percent`, and `days_until_break`. When `projected_percent >= egress.forecast_warn_percent` (default `105`) and actual usage is still below `break_percent`, rule `egress_forecast_warn` fires.

---

## AI Spend Tracking

`ai-bill-breaker` sums daily and monthly USD spend across all three configured AI sources:

### 1. Local JSONL & Gzip Logs (`ai.log_paths`)
- Supports plain `.jsonl`, gzipped `.jsonl.gz`, `~` expansion, and glob patterns (e.g. `/var/log/ai-gateway/usage-*.jsonl.gz`).
- Parses timestamps from `timestamp`, `time`, `created_at`, or `date` (ISO 8601, Unix seconds/ms, `YYYY-MM-DD`, `YYYY-MM`).
- Uses `cost_usd` / `cost` directly when present; otherwise computes cost from `input_tokens`/`prompt_tokens`, `output_tokens`/`completion_tokens`, and cached tokens (`cached_tokens`, `cache_read_input_tokens`, `prompt_tokens_details.cached_tokens`, `input_tokens_details.cached_tokens`), subtracting cached tokens from uncached input tokens.
- Built-in per-1K-token pricing (`DEFAULT_MODEL_PRICING`) with longest-prefix & provider-prefix (`openai/gpt-4o-mini`, `gpt-4o-2024-08-06`) matching:
  - `gpt-4o`, `gpt-4o-mini`, `gpt-4.1`, `gpt-4.1-mini`, `o3-mini`
  - `claude-3-7-sonnet`, `claude-sonnet-4`, `claude-haiku-3-5`
  - `gemini-2.5-pro`, `gemini-2.5-flash`
  - `deepseek-chat`, `deepseek-reasoner`
- Override or add custom models via `ai.model_pricing` and set fallback rates with `input_usd_per_1k_tokens`, `output_usd_per_1k_tokens`, and `cached_input_usd_per_1k_tokens`.

### 2. Provider Billing API Adapters (`ai.providers`)

| `type` | Endpoint Queried | Auth / Headers | Notes |
| :--- | :--- | :--- | :--- |
| `openai` | `GET {base_url}/v1/organization/costs?start_time=<month_start>&bucket_width=1d&limit=31` | `Authorization: Bearer <api_key>` | Requires an OpenAI Organization Admin key |
| `openrouter` | `GET {base_url}/api/v1/key` | `Authorization: Bearer <api_key>` | Reads `usage_daily` and `usage_monthly` (or `usage`) |
| `anthropic` | `GET {base_url}/v1/organizations/cost_report?starting_at=<month_start_iso>&bucket_width=1d` | `x-api-key`, `anthropic-version: 2023-06-01` | Supports optional `amount_unit`: `"usd"` (default) or `"cents"` |
| `prism` / `generic` | `GET <url>` (or `base_url`) | Optional `Authorization: Bearer <api_key>` + `headers` | Parses summary JSON (`daily_usd`/`monthly_usd`) or record arrays |

Example `ai.providers` configuration:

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

### 3. Generic Usage Endpoints (`ai.usage_urls`)
Accepts either plain URL strings or objects (`{"url": "...", "bearer_token": "${TOKEN}", "headers": {...}}`) returning either a summary JSON object (`daily_usd`/`today_usd`, `monthly_usd`/`month_usd`) or a list of timestamped cost records (`data`, `usage`, `items`, or top-level array).

---

## Notification Channels & Webhook HMAC-V2 Verification

Configure any combination of channels under `notifications`. Each alert rule is deduplicated once per UTC day (`YYYY-MM:YYYY-MM-DD`). When a previously breached alert clears and `notifications.notify_on_recovery` is `true` (default), a `recovery` event is sent. Failed 5xx or network deliveries retry up to `notifications.retries` times (default `2`, 4xx errors are not retried).

| Channel | Config Keys | Payload Format |
| :--- | :--- | :--- |
| **Generic Webhook** | `webhook_url`, `webhook_secret` | JSON event payload + HMAC-SHA256 V2 & legacy headers |
| **Discord** | `discord_webhook_url` | Color-coded embeds (`break` red, `warn` amber, `recovery` green, `test` blue) |
| **Slack** | `slack_webhook_url` | Block Kit cards (escaped `mrkdwn`) + plain-text fallback |
| **Telegram** | `telegram_bot_token`, `telegram_chat_id` | HTML-escaped status card via `sendMessage` |
| **ntfy** | `ntfy_url`, `ntfy_token` (optional) | Plain-text body with severity-mapped `Priority` & `Tags` headers |

### Webhook Signing Headers (HMAC-V2)

When `notifications.webhook_secret` is configured, every generic webhook `POST` includes:

- `X-Bill-Breaker-Timestamp`: `<unix_epoch_seconds>`
- `X-Bill-Breaker-Signature-V2`: `t=<ts>,v1=<hex>` — `HMAC-SHA256(secret, f"{ts}.".encode("utf-8") + raw_body)` (replay-protected)
- `X-Bill-Breaker-Signature`: `sha256=<hex>` — `HMAC-SHA256(secret, raw_body)` (legacy compatibility)

> **Fail-closed verification:** Receivers should always prefer `X-Bill-Breaker-Signature-V2`. If `X-Bill-Breaker-Signature-V2` is present and fails verification or exceeds max timestamp skew, verification fails closed and never downgrades to the legacy header.

### Verifying Webhooks with `scripts/verify-webhook-sig.py`

Use the standalone zero-dependency verifier to validate incoming webhook requests in CI, receivers, or incident debugging:

```bash
# Verify a V2 replay-protected signature from stdin (default max-age: 300s)
cat payload.json | python3 scripts/verify-webhook-sig.py \
  --secret "$BILL_BREAKER_WEBHOOK_SECRET" \
  --sig-v2 "t=1735200000,v1=<hex_digest>" \
  --max-age 300

# Verify a legacy signature from a file
python3 scripts/verify-webhook-sig.py payload.json \
  --secret "$BILL_BREAKER_WEBHOOK_SECRET" \
  --sig-legacy "sha256=<hex_digest>"
```

Verifier exit codes: `0` (valid), `1` (invalid signature or expired timestamp), `2` (missing arguments or unreadable payload).

---

## Circuit-Breaker Actions & Safety Model

### Safety Guarantees
1. **Double safety lock:** Breaker actions **never execute** unless `--arm-breaker` is explicitly passed **and** `--dry-run` is omitted. Without `--arm-breaker`, tripped breakers report `status="not_armed"` and print the planned steps only.
2. **No shell execution:** Every action is compiled into an explicit `argv` list and run via `subprocess.run(argv, ...)` without a shell (custom `command` strings are split with `shlex.split`).
3. **Cooldown window:** After a breaker executes (`executed` or `partial_failure`), `breaker.cooldown_seconds` (default `3600` seconds) prevents re-execution on subsequent cycles (`status="cooldown"`).
4. **SSH lockout protection:** For `ufw-egress-drop`, `ufw_preserve_ssh` defaults to `true`, inserting `ufw allow <ufw_ssh_port>/tcp` (default `22`) before applying the outbound deny rule.

### Supported Actions

| Action | Config Keys | Planned Command(s) |
| :--- | :--- | :--- |
| `none` | *(default)* | No command executed (alert only) |
| `disable-container` | `containers` (list) and/or `container` | `docker update --restart=no <c>` then `docker stop <c>` for each container |
| `systemd-stop` | `systemd_units` (list) | `systemctl stop <unit>` for each unit |
| `ufw-egress-drop` | `ufw_preserve_ssh` (`true`), `ufw_ssh_port` (`22`), `ufw_destination` (`"any"`) | `ufw allow <port>/tcp` (if enabled), then `ufw default deny outgoing` or `ufw deny out to <dest>` |
| `poweroff` | `poweroff_delay_seconds` (`60`) | If `> 0`: `shutdown -h +<min> "ai-bill-breaker threshold breached"` (cancel with `shutdown -c`); if `<= 0`: `systemctl poweroff` |
| `command` | `command` (string or argv list) | Executes parsed `argv` directly without a shell |

### Multi-Action Pipeline
Configure `breaker.actions` as an ordered list to chain multiple actions (when non-empty, `breaker.actions` takes precedence over `breaker.action`):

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

## Production Deployment (systemd + Prometheus)

### Install via `scripts/install-systemd.sh`

The installer deploys a hardened `oneshot` systemd service (`UMask=0077`, `PrivateTmp=yes`, `ProtectHome=read-only`, `ProtectKernelTunables=yes`, `ProtectKernelModules=yes`, `LockPersonality=yes`) and a periodic timer (default every `5min`, `OnBootSec=1min`, `RandomizedDelaySec=15s`, `Persistent=true`).

By default it installs in **safe alert-only mode** (without `--arm-breaker`).

```bash
# 1. Install in safe alert-only mode with a preset (default interval: 5min)
sudo bash scripts/install-systemd.sh --preset gcp-free-195g

# 2. Add secrets to /etc/ai-bill-breaker/env (mode 0600) and edit /etc/ai-bill-breaker/config.json
sudo chmod 600 /etc/ai-bill-breaker/env /etc/ai-bill-breaker/config.json

# 3. Optional: re-run with --arm once dry-run checks and notifications are verified
sudo bash scripts/install-systemd.sh --preset gcp-free-195g --interval 5min --arm

# 4. Inspect live status, timer, and logs
ai-bill-breaker --config /etc/ai-bill-breaker/config.json --status
systemctl status ai-bill-breaker.timer
journalctl -u ai-bill-breaker.service -n 50 --no-pager

# 5. Uninstall (removes units & binaries; preserves /etc/ai-bill-breaker and /var/lib/ai-bill-breaker)
sudo bash scripts/install-systemd.sh --uninstall
```

Installer options: `--preset <name>`, `--config-dir <path>` (default `/etc/ai-bill-breaker`), `--install-dir <path>` (default `/usr/local/lib/ai-bill-breaker`), `--interval <timespan>` (default `5min`), `--arm`, `--force` (backs up existing `config.json` to `.bak`), `--uninstall`.

### Prometheus `node_exporter` Textfile Export

Export metrics atomically via `--prom-out` or by setting `"prom_output_path"` in `config.json`:

```bash
python3 bill_breaker.py \
  --config /etc/ai-bill-breaker/config.json \
  --check-once \
  --prom-out /var/lib/node_exporter/textfile_collector/ai_bill_breaker.prom
```

Exported Prometheus gauges:

| Metric | Type | Description |
| :--- | :--- | :--- |
| `ai_bill_breaker_egress_gib` | `gauge` | Current monthly network egress in GiB |
| `ai_bill_breaker_egress_cap_gib` | `gauge` | Configured monthly network egress cap in GiB |
| `ai_bill_breaker_egress_projected_gib` | `gauge` | Projected end-of-month network egress in GiB |
| `ai_bill_breaker_ai_daily_usd` | `gauge` | Current daily AI API spend in USD |
| `ai_bill_breaker_ai_monthly_usd` | `gauge` | Current monthly AI API spend in USD |
| `ai_bill_breaker_status_code` | `gauge` | Overall breaker status (`0` = ok, `1` = warn, `2` = break) |
| `ai_bill_breaker_last_run_timestamp` | `gauge` | Unix timestamp of the last evaluation |

---

## CLI Reference & Exit Codes

### CLI Flags

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--config <path>` | `~/.bill_breaker.json` | Path to JSON configuration file |
| `--init-config` | `false` | Write a starter configuration file and exit |
| `--preset <name>` | `default` | Preset for `--init-config` (`default`, `gcp-free-195g`, `vultr-1tb`, `ai-api-guard`, `full-stack`) |
| `--force` | `false` | Overwrite existing config file when used with `--init-config` |
| `--validate-config` | `false` | Validate configuration syntax, thresholds, and secret permissions |
| `--test-notify` | `false` | Send a test notification to all configured channels and print delivery table |
| `--status` | `false` | Render the last recorded dashboard from `state_file` (or raw JSON with `--json`) |
| `--reset-state` | `false` | Clear fired/active alerts, last report, and cooldown (preserves `egress_proc_tracker`) |
| `--reset-all` | `false` | Wipe the entire `state_file` including `egress_proc_tracker` |
| `--check-once` | `false` | Run a single evaluation cycle and exit |
| `--watch` | `false` | Run continuously on `interval_seconds` until `SIGINT`/`SIGTERM` |
| `--strict-exit` | `false` | With `--check-once`, exit with `0` (ok), `10` (warn), or `20` (break) |
| `--dry-run` | `false` | Plan actions and format notifications without executing actions or sending HTTP requests |
| `--arm-breaker` | `false` | Explicitly arm circuit-breaker execution when a break rule trips |
| `--json` | `false` | Emit machine-readable JSON output |
| `--prom-out <path>` | `""` | Atomically write Prometheus `.prom` textfile metrics to this path |
| `--version` | — | Print version (`ai-bill-breaker 2.0.0`) and exit |

### Exit Code Contract

| Exit Code | Constant | Meaning |
| :--- | :--- | :--- |
| `0` | `EXIT_OK` | Success / nominal status (also default for `--check-once` without `--strict-exit`) |
| `1` | — | One or more notification channels failed during `--test-notify` |
| `2` | `EXIT_CONFIG_ERROR` | Configuration missing, invalid JSON, failed `--validate-config`, or `--init-config` target exists without `--force` |
| `10` | `EXIT_WARN` | Active warning alert (`egress_warn`, `egress_forecast_warn`, `ai_daily_warn`, `ai_monthly_warn`) under `--check-once --strict-exit` |
| `20` | `EXIT_BREAK` | Active break alert (`egress_break`, `ai_daily_break`, `ai_monthly_break`) under `--check-once --strict-exit` |

---

## Testing & Verification

Run the full zero-dependency verification suite (matching GitHub Actions CI):

```bash
# 1. Bytecode compile check
python3 -m py_compile bill_breaker.py bill_breaker_pkg/*.py scripts/verify-webhook-sig.py

# 2. Shell syntax check for systemd installer
bash -n scripts/install-systemd.sh

# 3. Run unit test suite
python3 -m unittest discover -s tests -v

# 4. Validate all example configurations
for cfg in examples/*.json; do
  python3 bill_breaker.py --config "$cfg" --validate-config
done
```

---

## License

[MIT](LICENSE)
