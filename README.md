# ai-bill-breaker

**Zero-dependency Python 3.10+ Linux egress & AI API budget circuit breaker.**
Monitors monthly outbound bandwidth (`vnstat --json` with `/proc/net/dev` fallback) plus daily/monthly AI API spend (JSONL logs and/or JSON usage endpoints), sends HMAC-signed webhook / Telegram / Discord / Slack alerts, and optionally executes a safety circuit-breaker action when hard limits are breached.

> **Safe by default:** Breaker actions (`disable-container`, `ufw-egress-drop`, `poweroff`, `command`) **never run** unless you explicitly pass `--arm-breaker` and omit `--dry-run`.

## Features
- **Zero External Dependencies**: Pure Python standard library (`bill_breaker.py`).
- **Dual-Track Cost Protection**:
  - **Linux Egress**: Reads current-month TX bytes from `vnstat --json` (falls back to `/proc/net/dev`), alerting at `warn_percent` (default `80%`) and tripping at `break_percent` (default `95%`) of `monthly_gib_cap`.
  - **AI API Spend**: Aggregates `cost_usd` (or calculates from `input_tokens`/`output_tokens` × per-1K rates) across local JSONL ledgers and remote JSON usage endpoints against `daily_usd_cap` and `monthly_usd_cap`.
- **Alert Deduplication**: Persists fired events in `state_file` (per UTC day) so alerts do not spam on every check cycle.
- **Signed Webhooks**: Signs generic webhook payloads with `X-Bill-Breaker-Signature: sha256=<hmac>` when `webhook_secret` is configured, plus native Discord, Slack, and Telegram Bot support.

## Quick Start

```bash
# 1. Generate default config file
python3 bill_breaker.py --config ~/.bill_breaker.json --init-config

# 2. Dry-run single check with JSON output (safe: never trips breaker)
python3 bill_breaker.py --config ~/.bill_breaker.json --check-once --dry-run --json

# 3. Inspect persisted alert state
python3 bill_breaker.py --config ~/.bill_breaker.json --status --json

# 4. Run armed check (e.g. from systemd timer or cron)
python3 bill_breaker.py --config ~/.bill_breaker.json --check-once --arm-breaker
```

## Configuration Schema (`~/.bill_breaker.json`)

```json
{
  "egress": {
    "interfaces": ["eth0"],
    "monthly_gib_cap": 100.0,
    "warn_percent": 80,
    "break_percent": 95
  },
  "ai": {
    "log_paths": ["/var/log/ai-gateway/usage.jsonl"],
    "usage_urls": [],
    "daily_usd_cap": 20.0,
    "monthly_usd_cap": 200.0,
    "input_usd_per_1k_tokens": 0.001,
    "output_usd_per_1k_tokens": 0.003
  },
  "notifications": {
    "webhook_url": "",
    "webhook_secret": "",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "discord_webhook_url": "",
    "slack_webhook_url": ""
  },
  "breaker": {
    "action": "none",
    "container": "",
    "command": "",
    "ufw_destination": "any",
    "poweroff_delay_seconds": 60
  },
  "state_file": "~/.bill_breaker_state.json",
  "interval_seconds": 300
}
```

### Supported `breaker.action` values
- `"none"` (default): Alert only, never execute a remediation command.
- `"disable-container"`: Runs `docker update --restart=no <container>` and `docker stop <container>`.
- `"ufw-egress-drop"`: Runs `ufw default deny outgoing`.
- `"poweroff"`: Schedules `systemctl poweroff --delay=<poweroff_delay_seconds>s`.
- `"command"`: Executes the argv-split `breaker.command` via `shlex.split(...)` without a shell.

## Testing

```bash
python3 -m py_compile bill_breaker.py
python3 -m unittest discover -s tests -v
```

## License
MIT
