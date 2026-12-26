#!/usr/bin/env python3
"""Executable entrypoint and v1-compatible facade for ai-bill-breaker v2."""

from __future__ import annotations

import subprocess
import urllib.request
from typing import Any

from bill_breaker_pkg import APP_NAME, __version__
from bill_breaker_pkg import actions as _actions
from bill_breaker_pkg import ai_costs as _ai_costs
from bill_breaker_pkg import cli as _cli
from bill_breaker_pkg import config as _config
from bill_breaker_pkg import egress as _egress
from bill_breaker_pkg import engine as _engine
from bill_breaker_pkg import notify as _notify

APP = APP_NAME
DEFAULT_CONFIG = _config.DEFAULT_CONFIG

now = _config.now_utc
period = _config.current_period
expand = _config.expand_path
load_json = _config.load_json
save_json = _config.save_json_atomic
merge = _config.deep_merge
command_output = _egress.command_output
evaluate = _engine.evaluate
main = _cli.main


def vnstat_bytes(
    interfaces: list[str],
    direction: str = "tx",
    exclude_interfaces: list[str] | None = None,
    month: str | None = None,
) -> int | None:
    """Backward-compatible wrapper around :func:`bill_breaker_pkg.egress.vnstat_bytes`."""
    orig = _egress.command_output
    if command_output is not orig:
        _egress.command_output = command_output
        try:
            return _egress.vnstat_bytes(
                interfaces,
                direction=direction,
                exclude_interfaces=exclude_interfaces,
                month=month,
            )
        finally:
            _egress.command_output = orig
    return _egress.vnstat_bytes(
        interfaces,
        direction=direction,
        exclude_interfaces=exclude_interfaces,
        month=month,
    )


def proc_bytes(
    interfaces: list[str],
    direction: str = "tx",
    exclude_interfaces: list[str] | None = None,
) -> int:
    """Backward-compatible total byte count from ``/proc/net/dev``."""
    snapshot = _egress.proc_net_dev_snapshot(
        interfaces,
        direction=direction,
        exclude_interfaces=exclude_interfaces,
    )
    return sum(snapshot.values())


def read_costs(
    paths: list[str],
    rates: tuple[float, ...],
) -> tuple[float, float]:
    """Backward-compatible wrapper returning ``(daily_usd, monthly_usd)`` from JSONL logs."""
    result = _ai_costs.read_jsonl_costs(paths, rates)
    return float(result["daily_usd"]), float(result["monthly_usd"])


def fetch_costs(urls: list[Any]) -> tuple[float, float]:
    """Backward-compatible wrapper returning ``(daily_usd, monthly_usd)`` from usage URLs."""
    result = _ai_costs.fetch_usage_url_costs(urls)
    return float(result["daily_usd"]), float(result["monthly_usd"])


def notify(cfg: dict[str, Any], message: str) -> list[dict[str, Any]]:
    """Backward-compatible notification wrapper delegating to v2 notify channels."""
    resolved_cfg = _config.resolve_config_secrets(cfg)
    event = {
        "key": "alert",
        "severity": "warn",
        "title": "ai-bill-breaker alert",
        "message": str(message),
        "timestamp": _config.now_utc().isoformat(),
        "metrics": {},
    }
    return _notify.send_notifications(resolved_cfg, event, dry_run=False)


def breaker(cfg: dict[str, Any], dry: bool, arm: bool) -> str:
    """Backward-compatible breaker wrapper using the v2 action planner."""
    planned = _actions.plan_breaker_actions(cfg)
    if not planned or dry or not arm:
        return "not executed"
    if any(step.get("error") or not step.get("argv") for step in planned):
        return "invalid action"
    for step in planned:
        subprocess.run(step["argv"], check=False)
    return "executed"


def check(
    cfg: dict[str, Any],
    state: dict[str, Any],
    args: Any,
) -> tuple[dict[str, float], list[str]]:
    """Backward-compatible v1 single-cycle check helper returning ``(metrics, events)``."""
    month, day = period()
    ebytes = vnstat_bytes(cfg["egress"].get("interfaces", []))
    if ebytes is None:
        ebytes = proc_bytes(cfg["egress"].get("interfaces", []))
    gib = ebytes / (1024 ** 3)
    daily, monthly = read_costs(
        cfg["ai"].get("log_paths", []),
        (
            cfg["ai"].get("input_usd_per_1k_tokens", 0),
            cfg["ai"].get("output_usd_per_1k_tokens", 0),
        ),
    )
    edcap = float(cfg["egress"].get("monthly_gib_cap", 0))
    acd = float(cfg["ai"].get("daily_usd_cap", 0))
    acm = float(cfg["ai"].get("monthly_usd_cap", 0))
    ud, um = fetch_costs(cfg["ai"].get("usage_urls", []))
    daily += ud
    monthly += um
    metrics = {"egress_gib": gib, "ai_daily_usd": daily, "ai_monthly_usd": monthly}
    events: list[str] = []
    checks = [
        ("egress_warn", gib, edcap * cfg["egress"].get("warn_percent", 80) / 100),
        ("egress_break", gib, edcap * cfg["egress"].get("break_percent", 95) / 100),
        ("ai_daily_break", daily, acd),
        ("ai_monthly_break", monthly, acm),
    ]
    today_token = f"{month}:{day}"
    for key, value, limit in checks:
        if limit > 0 and value >= limit and state.get(key) != today_token:
            events.append(f"{key} threshold breached: {value:.2f} / {limit:.2f}")
            state[key] = today_token
    for event in events:
        notify(cfg, event)
    if any(
        x.startswith(("egress_break", "ai_daily_break", "ai_monthly_break"))
        for x in events
    ):
        breaker(cfg, bool(getattr(args, "dry_run", True)), bool(getattr(args, "arm_breaker", False)))
    return metrics, events


__all__ = [
    "APP",
    "APP_NAME",
    "DEFAULT_CONFIG",
    "__version__",
    "breaker",
    "check",
    "command_output",
    "evaluate",
    "expand",
    "fetch_costs",
    "load_json",
    "main",
    "merge",
    "notify",
    "now",
    "period",
    "proc_bytes",
    "read_costs",
    "save_json",
    "subprocess",
    "urllib",
    "vnstat_bytes",
]


if __name__ == "__main__":
    raise SystemExit(main())
