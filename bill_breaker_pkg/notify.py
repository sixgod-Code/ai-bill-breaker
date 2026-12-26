"""Multi-channel notification delivery and HMAC webhook signing/verification.

Pure Python 3.10+ standard library only (zero third-party dependencies).
Supports:
- Generic JSON webhooks with legacy HMAC-SHA256 + replay-protected V2 signatures
- Discord webhooks (embeds color-coded by severity)
- Slack incoming webhooks (Block Kit + plain-text fallback)
- Telegram Bot API (HTML-escaped status cards)
- ntfy push notifications (with optional Bearer auth)
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import html
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

USER_AGENT = "ai-bill-breaker/2.0"

DISCORD_COLORS: dict[str, int] = {
    "break": 0xE74C3C,
    "warn": 0xF39C12,
    "recovery": 0x2ECC71,
    "test": 0x3498DB,
}

SEVERITY_EMOJI: dict[str, str] = {
    "break": "\U0001f6a8",      # 🚨
    "warn": "\u26a0\ufe0f",     # ⚠️
    "recovery": "\u2705",       # ✅
    "test": "\U0001f9ea",       # 🧪
}

NTFY_PRIORITIES: dict[str, str] = {
    "break": "urgent",
    "warn": "high",
    "recovery": "default",
    "test": "low",
}

NTFY_TAGS: dict[str, str] = {
    "break": "rotating_light,money_with_wings",
    "warn": "warning",
    "recovery": "white_check_mark",
    "test": "test_tube",
}


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


def _escape_slack_mrkdwn(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _sanitize_header_value(text: str, limit: int = 200) -> str:
    """Keep HTTP header values single-line and latin-1 safe for http.client."""
    single_line = " ".join(str(text).splitlines()).strip()
    ascii_safe = single_line.encode("ascii", errors="ignore").decode("ascii").strip()
    return _truncate(ascii_safe or "ai-bill-breaker alert", limit)


def _format_metric_value(key: str, value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        lower = key.lower()
        if lower.endswith("_usd"):
            return f"${value:,.2f}"
        if lower.endswith("_gib"):
            return f"{value:,.2f} GiB"
        if lower.endswith(("_percent", "_pct")):
            return f"{value:.1f}%"
        if isinstance(value, float):
            return f"{value:,.2f}"
        return f"{value:,}"
    return str(value)


def _format_metric_label(key: str) -> str:
    return key.replace("_", " ").strip().title()


def _format_breaker_summary(breaker_result: Any) -> str | None:
    if breaker_result is None or breaker_result == "":
        return None
    if isinstance(breaker_result, dict):
        status = str(breaker_result.get("status", "unknown"))
        armed = breaker_result.get("armed")
        dry_run = breaker_result.get("dry_run")
        parts = [status]
        if dry_run is True:
            parts.append("dry-run")
        elif armed is True:
            parts.append("armed")
        elif armed is False:
            parts.append("disarmed")
        results = breaker_result.get("results")
        if isinstance(results, list) and results:
            ok_count = sum(1 for item in results if isinstance(item, dict) and item.get("ok"))
            parts.append(f"{ok_count}/{len(results)} ok")
        return " | ".join(parts)
    return str(breaker_result)


def _normalize_event(event: dict[str, Any]) -> dict[str, Any]:
    severity = str(event.get("severity") or "warn").strip().lower()
    key = str(event.get("key") or "alert").strip()
    title = str(event.get("title") or f"AI Bill Breaker: {key}").strip()
    message = str(event.get("message") or "").strip()
    hostname = str(event.get("hostname") or socket.gethostname()).strip()
    timestamp = event.get("timestamp")
    if timestamp is None or str(timestamp).strip() == "":
        timestamp_str = dt.datetime.now(dt.timezone.utc).isoformat()
    else:
        timestamp_str = str(timestamp).strip()
    raw_metrics = event.get("metrics")
    metrics = raw_metrics if isinstance(raw_metrics, dict) else {}
    breaker_result = event.get("breaker_result")
    return {
        "key": key,
        "severity": severity,
        "title": title,
        "message": message,
        "hostname": hostname,
        "timestamp": timestamp_str,
        "metrics": metrics,
        "breaker_result": breaker_result,
    }


def _iso_timestamp_for_discord(ts: str) -> str | None:
    """Return an ISO-8601 string Discord accepts, or None if unparseable."""
    candidate = ts.strip()
    if not candidate:
        return None
    try:
        parsed = dt.datetime.fromisoformat(candidate.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).isoformat()
    except ValueError:
        return None


def build_webhook_headers(
    payload_bytes: bytes,
    secret: str,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Build HTTP headers for a generic JSON webhook request.

    Always sets Content-Type and User-Agent. When ``secret`` is non-empty,
    adds:
    - ``X-Bill-Breaker-Timestamp``: Unix epoch seconds
    - ``X-Bill-Breaker-Signature``: legacy ``sha256=<hex>`` over raw payload
    - ``X-Bill-Breaker-Signature-V2``: replay-protected ``t=<ts>,v1=<hex>``
      over ``f"{ts}.".encode("utf-8") + payload_bytes``
    """
    if not isinstance(payload_bytes, (bytes, bytearray)):
        raise TypeError("payload_bytes must be bytes")
    raw_payload = bytes(payload_bytes)

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    if secret:
        ts = int(time.time()) if timestamp is None else int(timestamp)
        secret_bytes = secret.encode("utf-8")
        legacy_digest = hmac.new(secret_bytes, raw_payload, hashlib.sha256).hexdigest()
        v2_message = f"{ts}.".encode("utf-8") + raw_payload
        v2_digest = hmac.new(secret_bytes, v2_message, hashlib.sha256).hexdigest()
        headers["X-Bill-Breaker-Timestamp"] = str(ts)
        headers["X-Bill-Breaker-Signature"] = f"sha256={legacy_digest}"
        headers["X-Bill-Breaker-Signature-V2"] = f"t={ts},v1={v2_digest}"
    return headers


def verify_webhook_signature(
    payload_bytes: bytes,
    secret: str,
    signature_v2: str | None = None,
    signature_legacy: str | None = None,
    max_age_seconds: int = 300,
    now_ts: int | None = None,
) -> bool:
    """Verify an incoming webhook signature using constant-time comparison.

    When ``signature_v2`` is provided, validates its timestamp skew against
    ``max_age_seconds`` and verifies the ``v1`` HMAC-SHA256 digest (failing
    closed without downgrading to legacy). Otherwise falls back to verifying
    ``signature_legacy`` (``sha256=<hex>``).
    """
    if not secret or not isinstance(payload_bytes, (bytes, bytearray)):
        return False

    raw_payload = bytes(payload_bytes)
    secret_bytes = secret.encode("utf-8")

    if signature_v2 is not None and signature_v2.strip() != "":
        ts_val: int | None = None
        v1_sigs: list[str] = []
        for part in signature_v2.split(","):
            item = part.strip()
            if "=" not in item:
                continue
            k, v = item.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k == "t":
                if ts_val is not None:
                    return False
                try:
                    ts_val = int(v)
                except ValueError:
                    return False
            elif k == "v1" and v:
                v1_sigs.append(v)

        if ts_val is None or not v1_sigs:
            return False

        now = int(time.time()) if now_ts is None else int(now_ts)
        if max_age_seconds is not None and abs(now - ts_val) > int(max_age_seconds):
            return False

        expected = hmac.new(
            secret_bytes,
            f"{ts_val}.".encode("utf-8") + raw_payload,
            hashlib.sha256,
        ).hexdigest()
        return any(hmac.compare_digest(expected, sig) for sig in v1_sigs)

    if signature_legacy is not None and signature_legacy.strip() != "":
        sig = signature_legacy.strip()
        prefix = "sha256="
        if not sig.startswith(prefix):
            return False
        provided = sig[len(prefix) :].strip()
        if not provided:
            return False
        expected = hmac.new(secret_bytes, raw_payload, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, provided)

    return False


def format_discord_payload(event: dict[str, Any]) -> dict[str, Any]:
    """Format an event into a valid Discord incoming webhook JSON payload."""
    ev = _normalize_event(event)
    severity = ev["severity"]
    emoji = SEVERITY_EMOJI.get(severity, "\u2139\ufe0f")
    color = DISCORD_COLORS.get(severity, 0x95A5A6)

    fields: list[dict[str, Any]] = [
        {"name": "Host", "value": _truncate(f"`{ev['hostname']}`", 1024), "inline": True},
        {"name": "Severity", "value": severity.upper(), "inline": True},
        {"name": "Event", "value": _truncate(f"`{ev['key']}`", 1024), "inline": True},
    ]

    for m_key, m_val in ev["metrics"].items():
        if len(fields) >= 24:
            break
        fields.append(
            {
                "name": _truncate(_format_metric_label(str(m_key)), 256),
                "value": _truncate(_format_metric_value(str(m_key), m_val), 1024),
                "inline": True,
            }
        )

    breaker_summary = _format_breaker_summary(ev["breaker_result"])
    if breaker_summary and len(fields) < 25:
        fields.append(
            {
                "name": "Breaker",
                "value": _truncate(breaker_summary, 1024),
                "inline": False,
            }
        )

    embed: dict[str, Any] = {
        "title": _truncate(f"{emoji} {ev['title']}", 256),
        "description": _truncate(ev["message"] or ev["title"], 4096),
        "color": color,
        "fields": fields,
        "footer": {"text": USER_AGENT},
    }
    discord_ts = _iso_timestamp_for_discord(ev["timestamp"])
    if discord_ts:
        embed["timestamp"] = discord_ts

    content = _truncate(
        f"{emoji} [{severity.upper()}] {ev['title']} ({ev['hostname']})",
        2000,
    )
    return {
        "content": content,
        "embeds": [embed],
    }


def format_slack_payload(event: dict[str, Any]) -> dict[str, Any]:
    """Format an event into a valid Slack Incoming Webhook Block Kit payload."""
    ev = _normalize_event(event)
    severity = ev["severity"]
    emoji = SEVERITY_EMOJI.get(severity, "\u2139\ufe0f")

    fallback_text = f"{emoji} [{severity.upper()}] {ev['title']} on {ev['hostname']}"
    if ev["message"]:
        fallback_text = f"{fallback_text} - {ev['message']}"

    header_text = _truncate(f"{emoji} [{severity.upper()}] {ev['title']}", 150)

    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": header_text,
                "emoji": True,
            },
        }
    ]

    if ev["message"]:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": _truncate(_escape_slack_mrkdwn(ev["message"]), 3000),
                },
            }
        )

    field_items: list[dict[str, str]] = [
        {"type": "mrkdwn", "text": f"*Host:*\n`{_escape_slack_mrkdwn(ev['hostname'])}`"},
        {"type": "mrkdwn", "text": f"*Event:*\n`{_escape_slack_mrkdwn(ev['key'])}`"},
    ]
    for m_key, m_val in ev["metrics"].items():
        if len(field_items) >= 9:
            break
        label = _escape_slack_mrkdwn(_format_metric_label(str(m_key)))
        val = _escape_slack_mrkdwn(_format_metric_value(str(m_key), m_val))
        field_items.append({"type": "mrkdwn", "text": f"*{label}:*\n{val}"})

    breaker_summary = _format_breaker_summary(ev["breaker_result"])
    if breaker_summary and len(field_items) < 10:
        field_items.append(
            {
                "type": "mrkdwn",
                "text": f"*Breaker:*\n{_escape_slack_mrkdwn(breaker_summary)}",
            }
        )

    blocks.append({"type": "section", "fields": field_items})
    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        f"{USER_AGENT} | "
                        f"{_escape_slack_mrkdwn(ev['timestamp'])}"
                    ),
                }
            ],
        }
    )

    return {
        "text": _truncate(fallback_text, 3000),
        "blocks": blocks,
    }


def format_telegram_html(event: dict[str, Any]) -> str:
    """Format an event into an HTML-escaped Telegram status card."""
    ev = _normalize_event(event)
    severity = ev["severity"]
    emoji = SEVERITY_EMOJI.get(severity, "\u2139\ufe0f")

    esc_title = html.escape(_truncate(ev["title"], 256))
    esc_host = html.escape(_truncate(ev["hostname"], 128))
    esc_key = html.escape(_truncate(ev["key"], 128))
    esc_sev = html.escape(severity.upper())

    lines: list[str] = [
        f"{emoji} <b>[{esc_sev}] {esc_title}</b>",
        f"<b>Host:</b> <code>{esc_host}</code>",
        f"<b>Event:</b> <code>{esc_key}</code>",
    ]

    if ev["message"]:
        esc_msg = html.escape(_truncate(ev["message"], 1500))
        lines.append("")
        lines.append(esc_msg)

    if ev["metrics"]:
        lines.append("")
        lines.append("<b>Metrics:</b>")
        for m_key, m_val in list(ev["metrics"].items())[:20]:
            label = html.escape(_format_metric_label(str(m_key)))
            val = html.escape(_format_metric_value(str(m_key), m_val))
            lines.append(f"\u2022 {label}: <code>{val}</code>")

    breaker_summary = _format_breaker_summary(ev["breaker_result"])
    if breaker_summary:
        lines.append("")
        lines.append(f"<b>Breaker:</b> <code>{html.escape(_truncate(breaker_summary, 256))}</code>")

    lines.append("")
    lines.append(f"<i>{html.escape(ev['timestamp'])}</i>")

    return "\n".join(lines)


def _format_ntfy_body(event: dict[str, Any]) -> bytes:
    ev = _normalize_event(event)
    lines = [
        f"Host: {ev['hostname']}",
        f"Event: {ev['key']} ({ev['severity'].upper()})",
    ]
    if ev["message"]:
        lines.append("")
        lines.append(ev["message"])
    if ev["metrics"]:
        lines.append("")
        for m_key, m_val in ev["metrics"].items():
            lines.append(
                f"- {_format_metric_label(str(m_key))}: {_format_metric_value(str(m_key), m_val)}"
            )
    breaker_summary = _format_breaker_summary(ev["breaker_result"])
    if breaker_summary:
        lines.append(f"\nBreaker: {breaker_summary}")
    return "\n".join(lines).encode("utf-8")


def _redact_secret(text: str, secrets: tuple[str, ...]) -> str:
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def _post_with_retry(
    channel: str,
    url: str,
    body: bytes,
    headers: dict[str, str],
    timeout: float,
    retries: int,
    redact_secrets: tuple[str, ...] = (),
) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {
            "channel": channel,
            "ok": False,
            "status": None,
            "error": "invalid or unsupported URL scheme (only http/https allowed)",
            "dry_run": False,
        }

    max_attempts = max(1, int(retries) + 1)
    last_status: int | None = None
    last_error: str | None = None

    for attempt in range(max_attempts):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", None)
                if status is None:
                    status = resp.getcode()
                raw_resp = resp.read(2048)

                if channel == "telegram" and raw_resp:
                    try:
                        parsed_json = json.loads(raw_resp.decode("utf-8", errors="replace"))
                        if isinstance(parsed_json, dict) and parsed_json.get("ok") is False:
                            desc = str(parsed_json.get("description") or "Telegram API returned ok=false")
                            return {
                                "channel": channel,
                                "ok": False,
                                "status": status,
                                "error": _redact_secret(desc, redact_secrets),
                                "dry_run": False,
                            }
                    except ValueError:
                        pass

                return {
                    "channel": channel,
                    "ok": 200 <= int(status) < 300 if status is not None else True,
                    "status": int(status) if status is not None else None,
                    "error": None,
                    "dry_run": False,
                }
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            last_status = status
            detail = ""
            try:
                snippet = exc.read(300).decode("utf-8", errors="replace").strip()
                if snippet:
                    detail = f" - {_truncate(snippet, 200)}"
            except OSError:
                pass
            last_error = _redact_secret(f"HTTP {status} {exc.reason}{detail}", redact_secrets)
            # Never retry 4xx client errors; only retry 5xx server errors.
            if 400 <= status < 500:
                break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_status = None
            reason = getattr(exc, "reason", exc)
            last_error = _redact_secret(f"{type(exc).__name__}: {reason}", redact_secrets)

        if attempt + 1 < max_attempts:
            time.sleep(0.5 * (attempt + 1))

    return {
        "channel": channel,
        "ok": False,
        "status": last_status,
        "error": last_error or "unknown delivery error",
        "dry_run": False,
    }


def send_notifications(
    cfg: dict[str, Any],
    event: dict[str, Any],
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Send an event notification to every configured channel.

    Never silently swallows delivery errors: returns a structured result dict
    for every configured channel.
    """
    notifications = cfg.get("notifications") or {}
    ev = _normalize_event(event)

    try:
        timeout = max(1.0, float(notifications.get("timeout_seconds", 15)))
    except (TypeError, ValueError):
        timeout = 15.0

    try:
        retries = max(0, int(notifications.get("retries", 2)))
    except (TypeError, ValueError):
        retries = 2

    results: list[dict[str, Any]] = []

    def _dispatch(
        channel: str,
        url: str,
        body: bytes,
        headers: dict[str, str],
        redact_secrets: tuple[str, ...] = (),
    ) -> None:
        if dry_run:
            results.append(
                {
                    "channel": channel,
                    "ok": True,
                    "status": None,
                    "error": None,
                    "dry_run": True,
                }
            )
            return
        results.append(
            _post_with_retry(
                channel=channel,
                url=url,
                body=body,
                headers=headers,
                timeout=timeout,
                retries=retries,
                redact_secrets=redact_secrets,
            )
        )

    # 1. Generic JSON Webhook (with legacy + V2 HMAC signatures)
    webhook_url = str(notifications.get("webhook_url") or "").strip()
    if webhook_url:
        webhook_secret = str(notifications.get("webhook_secret") or "")
        webhook_payload = {
            **ev,
            "text": ev["message"] or ev["title"],
            "source": USER_AGENT,
        }
        payload_bytes = json.dumps(
            webhook_payload, sort_keys=True, ensure_ascii=False
        ).encode("utf-8")
        headers = build_webhook_headers(payload_bytes, webhook_secret)
        _dispatch(
            "webhook",
            webhook_url,
            payload_bytes,
            headers,
            redact_secrets=tuple(
                s for s in (webhook_secret, webhook_url if ("?" in webhook_url or "@" in webhook_url) else "") if s
            ),
        )

    # 2. Discord Webhook
    discord_url = str(notifications.get("discord_webhook_url") or "").strip()
    if discord_url:
        discord_bytes = json.dumps(
            format_discord_payload(ev), ensure_ascii=False
        ).encode("utf-8")
        _dispatch(
            "discord",
            discord_url,
            discord_bytes,
            {"Content-Type": "application/json", "User-Agent": USER_AGENT},
            redact_secrets=(discord_url,),
        )

    # 3. Slack Incoming Webhook
    slack_url = str(notifications.get("slack_webhook_url") or "").strip()
    if slack_url:
        slack_bytes = json.dumps(
            format_slack_payload(ev), ensure_ascii=False
        ).encode("utf-8")
        _dispatch(
            "slack",
            slack_url,
            slack_bytes,
            {"Content-Type": "application/json", "User-Agent": USER_AGENT},
            redact_secrets=(slack_url,),
        )

    # 4. Telegram Bot API
    tg_token = str(notifications.get("telegram_bot_token") or "").strip()
    tg_chat_id = str(notifications.get("telegram_chat_id") or "").strip()
    if tg_token and tg_chat_id:
        tg_url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
        tg_body = json.dumps(
            {
                "chat_id": tg_chat_id,
                "text": format_telegram_html(ev),
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        _dispatch(
            "telegram",
            tg_url,
            tg_body,
            {"Content-Type": "application/json", "User-Agent": USER_AGENT},
            redact_secrets=(tg_token,),
        )

    # 5. ntfy
    ntfy_url = str(notifications.get("ntfy_url") or "").strip()
    if ntfy_url:
        ntfy_token = str(notifications.get("ntfy_token") or "").strip()
        severity = ev["severity"]
        ntfy_headers: dict[str, str] = {
            "Content-Type": "text/plain; charset=utf-8",
            "User-Agent": USER_AGENT,
            "Title": _sanitize_header_value(f"[{severity.upper()}] {ev['title']}"),
            "Priority": NTFY_PRIORITIES.get(severity, "default"),
            "Tags": NTFY_TAGS.get(severity, "information_source"),
        }
        if ntfy_token:
            ntfy_headers["Authorization"] = f"Bearer {ntfy_token}"
        _dispatch(
            "ntfy",
            ntfy_url,
            _format_ntfy_body(ev),
            ntfy_headers,
            redact_secrets=(ntfy_token,) if ntfy_token else (),
        )

    return results
