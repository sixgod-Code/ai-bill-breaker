"""Core evaluation engine and Prometheus textfile exporter for ai-bill-breaker."""

from __future__ import annotations

import datetime as dt
import os
import socket
from pathlib import Path
from typing import Any

from bill_breaker_pkg.actions import execute_breaker
from bill_breaker_pkg.ai_costs import collect_ai_costs
from bill_breaker_pkg.config import (
    current_period,
    expand_path,
    now_utc,
    resolve_config_secrets,
)
from bill_breaker_pkg.egress import collect_egress
from bill_breaker_pkg.notify import send_notifications

EXIT_OK = 0
EXIT_CONFIG_ERROR = 2
EXIT_WARN = 10
EXIT_BREAK = 20

_BREAK_KEYS = frozenset({"egress_break", "ai_daily_break", "ai_monthly_break"})
_WARN_KEYS = frozenset(
    {"egress_warn", "egress_forecast_warn", "ai_daily_warn", "ai_monthly_warn"}
)
_STATUS_TO_PROM = {"ok": 0, "warn": 1, "break": 2}


def _period_for(ts: dt.datetime) -> tuple[str, str]:
    """Return (YYYY-MM, YYYY-MM-DD) for the given timestamp."""
    try:
        return current_period(ts)
    except TypeError:
        return ts.strftime("%Y-%m"), ts.strftime("%Y-%m-%d")


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _build_event(
    *,
    key: str,
    severity: str,
    title: str,
    message: str,
    value: float,
    limit: float,
    unit: str,
    hostname: str,
    timestamp: str,
    metrics: dict[str, Any] | None = None,
    breaker_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "key": key,
        "severity": severity,
        "title": title,
        "message": message,
        "value": round(value, 4),
        "limit": round(limit, 4),
        "unit": unit,
        "hostname": hostname,
        "host": hostname,
        "timestamp": timestamp,
        "time": timestamp,
        "metrics": dict(metrics or {}),
    }
    if breaker_result is not None:
        event["breaker_result"] = breaker_result
    return event


def evaluate(
    cfg: dict[str, Any],
    state: dict[str, Any],
    dry_run: bool = True,
    arm_breaker: bool = False,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Run one full evaluation cycle against egress and AI spend thresholds.

    Resolves secret placeholders only in memory for network calls and breaker
    actions; never writes resolved secret values into ``state`` or the returned
    report.
    """
    current_time = now if now is not None else now_utc()
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=dt.timezone.utc)

    month, day = _period_for(current_time)
    today_token = f"{month}:{day}"
    timestamp_iso = current_time.isoformat()
    host = str(cfg.get("hostname") or "").strip() or socket.gethostname()

    resolved_cfg = resolve_config_secrets(cfg)

    egress = collect_egress(resolved_cfg, state, now=current_time) or {}
    ai = collect_ai_costs(resolved_cfg, now=current_time) or {}

    egress_cfg = cfg.get("egress") or {}
    ai_cfg = cfg.get("ai") or {}
    notif_cfg = cfg.get("notifications") or {}
    breaker_cfg = cfg.get("breaker") or {}

    gib = _safe_float(egress.get("gib"), 0.0)
    cap_gib = _safe_float(
        egress.get("cap_gib", egress_cfg.get("monthly_gib_cap")), 0.0
    )
    warn_percent = _safe_float(egress_cfg.get("warn_percent"), 80.0)
    break_percent = _safe_float(egress_cfg.get("break_percent"), 95.0)
    forecast_warn_percent = _safe_float(
        egress_cfg.get("forecast_warn_percent"), 100.0
    )
    projected_gib = _safe_float(egress.get("projected_gib"), 0.0)
    projected_percent = _safe_float(egress.get("projected_percent"), 0.0)

    daily_usd = _safe_float(ai.get("daily_usd"), 0.0)
    monthly_usd = _safe_float(ai.get("monthly_usd"), 0.0)
    daily_cap = _safe_float(
        ai.get("daily_cap_usd", ai_cfg.get("daily_usd_cap")), 0.0
    )
    monthly_cap = _safe_float(
        ai.get("monthly_cap_usd", ai_cfg.get("monthly_usd_cap")), 0.0
    )
    ai_warn_pct = _safe_float(ai_cfg.get("warn_percent"), 80.0)

    egress_warn_limit = cap_gib * warn_percent / 100.0 if cap_gib > 0 else 0.0
    egress_break_limit = cap_gib * break_percent / 100.0 if cap_gib > 0 else 0.0
    egress_forecast_limit = (
        cap_gib * forecast_warn_percent / 100.0 if cap_gib > 0 else 0.0
    )
    ai_daily_warn_limit = daily_cap * ai_warn_pct / 100.0 if daily_cap > 0 else 0.0
    ai_monthly_warn_limit = (
        monthly_cap * ai_warn_pct / 100.0 if monthly_cap > 0 else 0.0
    )

    egress_below_break = break_percent <= 0 or gib < egress_break_limit

    rules: list[dict[str, Any]] = [
        {
            "key": "egress_warn",
            "severity": "warn",
            "breached": cap_gib > 0 and warn_percent > 0 and gib >= egress_warn_limit,
            "value": gib,
            "limit": egress_warn_limit,
            "unit": "GiB",
            "title": "Egress warning threshold reached",
            "message": (
                f"egress_warn threshold breached: {gib:.2f} GiB / "
                f"{egress_warn_limit:.2f} GiB ({warn_percent:.0f}% of {cap_gib:.2f} GiB cap)"
            ),
            "recovery_message": (
                f"egress_warn recovered: {gib:.2f} GiB is below "
                f"{egress_warn_limit:.2f} GiB"
            ),
        },
        {
            "key": "egress_break",
            "severity": "break",
            "breached": cap_gib > 0 and break_percent > 0 and gib >= egress_break_limit,
            "value": gib,
            "limit": egress_break_limit,
            "unit": "GiB",
            "title": "Egress circuit breaker tripped",
            "message": (
                f"egress_break threshold breached: {gib:.2f} GiB / "
                f"{egress_break_limit:.2f} GiB ({break_percent:.0f}% of {cap_gib:.2f} GiB cap)"
            ),
            "recovery_message": (
                f"egress_break recovered: {gib:.2f} GiB is below "
                f"{egress_break_limit:.2f} GiB"
            ),
        },
        {
            "key": "egress_forecast_warn",
            "severity": "warn",
            "breached": (
                cap_gib > 0
                and forecast_warn_percent > 0
                and projected_percent >= forecast_warn_percent
                and egress_below_break
            ),
            "suppress_recovery": not egress_below_break,
            "value": projected_gib,
            "limit": egress_forecast_limit,
            "unit": "GiB (projected)",
            "title": "Projected monthly egress exceeds forecast limit",
            "message": (
                f"egress_forecast_warn breached: projected {projected_gib:.2f} GiB "
                f"({projected_percent:.1f}% of {cap_gib:.2f} GiB cap, "
                f"threshold {forecast_warn_percent:.0f}%)"
            ),
            "recovery_message": (
                f"egress_forecast_warn recovered: projected {projected_gib:.2f} GiB "
                f"({projected_percent:.1f}%) is below {forecast_warn_percent:.0f}%"
            ),
        },
        {
            "key": "ai_daily_warn",
            "severity": "warn",
            "breached": (
                daily_cap > 0 and ai_warn_pct > 0 and daily_usd >= ai_daily_warn_limit
            ),
            "value": daily_usd,
            "limit": ai_daily_warn_limit,
            "unit": "USD",
            "title": "Daily AI spend warning threshold reached",
            "message": (
                f"ai_daily_warn threshold breached: ${daily_usd:.2f} / "
                f"${ai_daily_warn_limit:.2f} ({ai_warn_pct:.0f}% of ${daily_cap:.2f} daily cap)"
            ),
            "recovery_message": (
                f"ai_daily_warn recovered: ${daily_usd:.2f} is below "
                f"${ai_daily_warn_limit:.2f}"
            ),
        },
        {
            "key": "ai_daily_break",
            "severity": "break",
            "breached": daily_cap > 0 and daily_usd >= daily_cap,
            "value": daily_usd,
            "limit": daily_cap,
            "unit": "USD",
            "title": "Daily AI spend circuit breaker tripped",
            "message": (
                f"ai_daily_break threshold breached: ${daily_usd:.2f} / "
                f"${daily_cap:.2f} daily cap"
            ),
            "recovery_message": (
                f"ai_daily_break recovered: ${daily_usd:.2f} is below "
                f"${daily_cap:.2f}"
            ),
        },
        {
            "key": "ai_monthly_warn",
            "severity": "warn",
            "breached": (
                monthly_cap > 0
                and ai_warn_pct > 0
                and monthly_usd >= ai_monthly_warn_limit
            ),
            "value": monthly_usd,
            "limit": ai_monthly_warn_limit,
            "unit": "USD",
            "title": "Monthly AI spend warning threshold reached",
            "message": (
                f"ai_monthly_warn threshold breached: ${monthly_usd:.2f} / "
                f"${ai_monthly_warn_limit:.2f} ({ai_warn_pct:.0f}% of ${monthly_cap:.2f} monthly cap)"
            ),
            "recovery_message": (
                f"ai_monthly_warn recovered: ${monthly_usd:.2f} is below "
                f"${ai_monthly_warn_limit:.2f}"
            ),
        },
        {
            "key": "ai_monthly_break",
            "severity": "break",
            "breached": monthly_cap > 0 and monthly_usd >= monthly_cap,
            "value": monthly_usd,
            "limit": monthly_cap,
            "unit": "USD",
            "title": "Monthly AI spend circuit breaker tripped",
            "message": (
                f"ai_monthly_break threshold breached: ${monthly_usd:.2f} / "
                f"${monthly_cap:.2f} monthly cap"
            ),
            "recovery_message": (
                f"ai_monthly_break recovered: ${monthly_usd:.2f} is below "
                f"${monthly_cap:.2f}"
            ),
        },
    ]

    fired = state.setdefault("fired", {})
    if not isinstance(fired, dict):
        fired = {}
        state["fired"] = fired

    active = state.setdefault("active", {})
    if not isinstance(active, dict):
        active = {}
        state["active"] = active

    notify_on_recovery = bool(notif_cfg.get("notify_on_recovery", True))
    event_metrics: dict[str, Any] = {
        "egress_gib": round(gib, 4),
        "egress_percent": round(_safe_float(egress.get("percent"), 0.0), 2),
        "egress_projected_gib": round(projected_gib, 4),
        "ai_daily_usd": round(daily_usd, 4),
        "ai_monthly_usd": round(monthly_usd, 4),
    }
    events: list[dict[str, Any]] = []

    for rule in rules:
        key = rule["key"]
        if rule["breached"]:
            active[key] = True
            if fired.get(key) != today_token:
                fired[key] = today_token
                events.append(
                    _build_event(
                        key=key,
                        severity=rule["severity"],
                        title=rule["title"],
                        message=rule["message"],
                        value=rule["value"],
                        limit=rule["limit"],
                        unit=rule["unit"],
                        hostname=host,
                        timestamp=timestamp_iso,
                        metrics=event_metrics,
                    )
                )
        else:
            if active.get(key):
                active.pop(key, None)
                fired.pop(key, None)
                if notify_on_recovery and not rule.get("suppress_recovery", False):
                    events.append(
                        _build_event(
                            key=key,
                            severity="recovery",
                            title=f"Recovered: {key}",
                            message=rule["recovery_message"],
                            value=rule["value"],
                            limit=rule["limit"],
                            unit=rule["unit"],
                            hostname=host,
                            timestamp=timestamp_iso,
                            metrics=event_metrics,
                        )
                    )

    breaker_result: dict[str, Any] = {
        "status": "idle",
        "armed": bool(arm_breaker),
        "dry_run": bool(dry_run),
        "planned": [],
        "results": [],
    }
    if any(ev["severity"] == "break" for ev in events):
        cooldown_seconds = max(
            0, _safe_int(breaker_cfg.get("cooldown_seconds"), 3600)
        )
        now_ts = current_time.timestamp()
        last_breaker_ts = _safe_float(state.get("last_breaker_ts"), 0.0)
        elapsed = now_ts - last_breaker_ts

        if last_breaker_ts <= 0 or cooldown_seconds == 0 or elapsed >= cooldown_seconds:
            breaker_result = execute_breaker(
                resolved_cfg, dry_run=dry_run, arm=arm_breaker
            )
            if breaker_result.get("status") in ("executed", "partial_failure"):
                state["last_breaker_ts"] = now_ts
        else:
            remaining = min(cooldown_seconds, max(0, int(cooldown_seconds - elapsed)))
            breaker_result = {
                "status": "cooldown",
                "armed": bool(arm_breaker),
                "dry_run": bool(dry_run),
                "cooldown_remaining_seconds": remaining,
                "planned": [],
                "results": [],
            }

    notifications: list[dict[str, Any]] = []
    for ev in events:
        if ev["severity"] == "break":
            ev["breaker_result"] = breaker_result
        deliveries = send_notifications(resolved_cfg, ev, dry_run=dry_run)
        notifications.append(
            {
                "event_key": ev["key"],
                "severity": ev["severity"],
                "deliveries": deliveries,
            }
        )

    active_keys = sorted(k for k, v in active.items() if v)
    if any(k in _BREAK_KEYS for k in active_keys):
        status = "break"
        exit_code = EXIT_BREAK
    elif any(k in _WARN_KEYS for k in active_keys):
        status = "warn"
        exit_code = EXIT_WARN
    else:
        status = "ok"
        exit_code = EXIT_OK

    metrics: dict[str, Any] = {
        "egress_gib": round(gib, 4),
        "ai_daily_usd": round(daily_usd, 4),
        "ai_monthly_usd": round(monthly_usd, 4),
        "egress": egress,
        "ai": ai,
    }

    report: dict[str, Any] = {
        "time": timestamp_iso,
        "period": {"month": month, "day": day},
        "host": host,
        "status": status,
        "exit_code": exit_code,
        "dry_run": bool(dry_run),
        "arm_breaker": bool(arm_breaker),
        "metrics": metrics,
        "active_alerts": active_keys,
        "events": events,
        "notifications": notifications,
        "breaker": breaker_result,
    }

    state["last_report"] = {
        "time": timestamp_iso,
        "period": {"month": month, "day": day},
        "host": host,
        "status": status,
        "exit_code": exit_code,
        "dry_run": bool(dry_run),
        "arm_breaker": bool(arm_breaker),
        "metrics": metrics,
        "active_alerts": active_keys,
        "events": events,
        "breaker": breaker_result,
    }

    return report


def write_prometheus_metrics(report: dict[str, Any], path: str | Path) -> None:
    """Atomically write a Prometheus node_exporter textfile (.prom) snapshot."""
    target = expand_path(str(path))
    target.parent.mkdir(parents=True, exist_ok=True)

    metrics = report.get("metrics") or {}
    egress = metrics.get("egress") or {}
    ai = metrics.get("ai") or {}

    egress_gib = _safe_float(egress.get("gib", metrics.get("egress_gib")), 0.0)
    egress_cap_gib = _safe_float(egress.get("cap_gib"), 0.0)
    egress_projected_gib = _safe_float(egress.get("projected_gib"), 0.0)
    ai_daily_usd = _safe_float(
        ai.get("daily_usd", metrics.get("ai_daily_usd")), 0.0
    )
    ai_monthly_usd = _safe_float(
        ai.get("monthly_usd", metrics.get("ai_monthly_usd")), 0.0
    )

    status_str = str(report.get("status", "ok")).lower()
    status_code = _STATUS_TO_PROM.get(status_str, 0)

    run_ts = now_utc().timestamp()
    raw_time = report.get("time")
    if isinstance(raw_time, str) and raw_time:
        try:
            parsed = dt.datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            run_ts = parsed.timestamp()
        except ValueError:
            pass

    lines = [
        "# HELP ai_bill_breaker_egress_gib Current monthly network egress in GiB.",
        "# TYPE ai_bill_breaker_egress_gib gauge",
        f"ai_bill_breaker_egress_gib {egress_gib:.6f}",
        "# HELP ai_bill_breaker_egress_cap_gib Configured monthly network egress cap in GiB.",
        "# TYPE ai_bill_breaker_egress_cap_gib gauge",
        f"ai_bill_breaker_egress_cap_gib {egress_cap_gib:.6f}",
        "# HELP ai_bill_breaker_egress_projected_gib Projected end-of-month network egress in GiB.",
        "# TYPE ai_bill_breaker_egress_projected_gib gauge",
        f"ai_bill_breaker_egress_projected_gib {egress_projected_gib:.6f}",
        "# HELP ai_bill_breaker_ai_daily_usd Current daily AI API spend in USD.",
        "# TYPE ai_bill_breaker_ai_daily_usd gauge",
        f"ai_bill_breaker_ai_daily_usd {ai_daily_usd:.6f}",
        "# HELP ai_bill_breaker_ai_monthly_usd Current monthly AI API spend in USD.",
        "# TYPE ai_bill_breaker_ai_monthly_usd gauge",
        f"ai_bill_breaker_ai_monthly_usd {ai_monthly_usd:.6f}",
        "# HELP ai_bill_breaker_status_code Overall breaker status (0=ok, 1=warn, 2=break).",
        "# TYPE ai_bill_breaker_status_code gauge",
        f"ai_bill_breaker_status_code {status_code}",
        "# HELP ai_bill_breaker_last_run_timestamp Unix timestamp of the last evaluation.",
        "# TYPE ai_bill_breaker_last_run_timestamp gauge",
        f"ai_bill_breaker_last_run_timestamp {run_ts:.3f}",
        "",
    ]

    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines))
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
