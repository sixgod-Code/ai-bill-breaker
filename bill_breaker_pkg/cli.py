"""Command-line interface and terminal dashboard renderer for ai-bill-breaker."""

from __future__ import annotations

import argparse
import copy
import json
import signal
import socket
import sys
import threading
from pathlib import Path
from typing import Any

from bill_breaker_pkg import APP_NAME, __version__
from bill_breaker_pkg.config import (
    DEFAULT_CONFIG,
    PRESETS,
    expand_path,
    get_preset_config,
    load_config,
    load_json,
    now_utc,
    resolve_config_secrets,
    save_json_atomic,
    validate_config,
)
from bill_breaker_pkg.engine import (
    EXIT_BREAK,
    EXIT_CONFIG_ERROR,
    EXIT_OK,
    EXIT_WARN,
    evaluate,
    write_prometheus_metrics,
)
from bill_breaker_pkg.notify import send_notifications

_BUILTIN_PRESETS = (
    "default",
    "gcp-free-195g",
    "vultr-1tb",
    "ai-api-guard",
    "full-stack",
)


def _supports_unicode(stream: Any = None) -> bool:
    """Return True if the target output stream can encode Unicode box/bar glyphs."""
    target = stream if stream is not None else sys.stdout
    encoding = getattr(target, "encoding", None) or "utf-8"
    try:
        "█░─│┌┐└┘".encode(encoding)
        return True
    except (LookupError, UnicodeEncodeError):
        return False


def _progress_bar(percent: float, width: int = 20, unicode_ok: bool = True) -> str:
    """Render a clamped progress bar such as [█████░░░░░] 52.3%."""
    pct = max(0.0, float(percent))
    clamped = min(pct, 100.0)
    filled = int(round((clamped / 100.0) * width))
    filled = max(0, min(width, filled))
    fill_char = "█" if unicode_ok else "#"
    empty_char = "░" if unicode_ok else "-"
    bar = f"{fill_char * filled}{empty_char * (width - filled)}"
    return f"[{bar}] {pct:5.1f}%"


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _format_status_badge(status: str) -> str:
    norm = (status or "ok").lower()
    if norm == "break":
        return "BREAK [TRIPPED]"
    if norm == "warn":
        return "WARN  [ALERT]"
    return "OK    [NOMINAL]"


def render_dashboard(
    report: dict[str, Any], ascii_only: bool | None = None
) -> str:
    """Render a crisp, dependency-free terminal dashboard for an evaluation report."""
    unicode_ok = (not ascii_only) if ascii_only is not None else _supports_unicode()
    rule_char = "─" if unicode_ok else "-"
    sep = rule_char * 68

    status = str(report.get("status", "ok")).lower()
    host = str(report.get("host") or socket.gethostname())
    timestamp = str(report.get("time") or "")
    period_info = report.get("period") or {}
    period_str = (
        f"{period_info.get('month', '')} / {period_info.get('day', '')}".strip(" /")
        if isinstance(period_info, dict)
        else ""
    )

    dry_run = bool(report.get("dry_run", False))
    arm_breaker = bool(report.get("arm_breaker", False))
    if dry_run:
        mode = "DRY-RUN"
    elif arm_breaker:
        mode = "ARMED"
    else:
        mode = "ALERT-ONLY"

    metrics = report.get("metrics") or {}
    egress = metrics.get("egress") or {}
    ai = metrics.get("ai") or {}

    gib = _safe_float(egress.get("gib", metrics.get("egress_gib")), 0.0)
    cap_gib = _safe_float(egress.get("cap_gib"), 0.0)
    egress_pct = _safe_float(
        egress.get("percent"),
        (gib / cap_gib * 100.0) if cap_gib > 0 else 0.0,
    )
    egress_source = str(egress.get("source") or "n/a")
    egress_dir = str(egress.get("direction") or "tx")
    burn_gib = _safe_float(egress.get("daily_burn_gib"), 0.0)
    proj_gib = _safe_float(egress.get("projected_gib"), 0.0)
    proj_pct = _safe_float(egress.get("projected_percent"), 0.0)
    days_left = egress.get("days_until_break")
    days_left_str = (
        f"{_safe_float(days_left):.1f}d" if days_left is not None else "n/a"
    )

    daily_usd = _safe_float(ai.get("daily_usd", metrics.get("ai_daily_usd")), 0.0)
    daily_cap = _safe_float(ai.get("daily_cap_usd"), 0.0)
    daily_pct = _safe_float(
        ai.get("daily_percent"),
        (daily_usd / daily_cap * 100.0) if daily_cap > 0 else 0.0,
    )

    monthly_usd = _safe_float(
        ai.get("monthly_usd", metrics.get("ai_monthly_usd")), 0.0
    )
    monthly_cap = _safe_float(ai.get("monthly_cap_usd"), 0.0)
    monthly_pct = _safe_float(
        ai.get("monthly_percent"),
        (monthly_usd / monthly_cap * 100.0) if monthly_cap > 0 else 0.0,
    )

    lines: list[str] = [
        sep,
        f"  {APP_NAME} v{__version__}   |   STATUS: {_format_status_badge(status)}",
        sep,
        f"  Host   : {host}    Mode: {mode}",
        f"  Time   : {timestamp}" + (f"    Period: {period_str}" if period_str else ""),
        sep,
        "  NETWORK EGRESS",
    ]

    if cap_gib > 0:
        bar = _progress_bar(egress_pct, width=20, unicode_ok=unicode_ok)
        lines.append(
            f"    Monthly  {bar}  {gib:.2f} / {cap_gib:.2f} GiB "
            f"({egress_source}, {egress_dir})"
        )
    else:
        lines.append(
            f"    Monthly  {gib:.2f} GiB (cap disabled; {egress_source}, {egress_dir})"
        )
    lines.append(
        f"    Forecast Burn: {burn_gib:.2f} GiB/day | "
        f"Projected: {proj_gib:.2f} GiB ({proj_pct:.1f}%) | "
        f"Break ETA: {days_left_str}"
    )

    lines.append(sep)
    lines.append("  AI API SPEND")
    if daily_cap > 0:
        dbar = _progress_bar(daily_pct, width=20, unicode_ok=unicode_ok)
        lines.append(f"    Daily    {dbar}  ${daily_usd:.2f} / ${daily_cap:.2f}")
    else:
        lines.append(f"    Daily    ${daily_usd:.2f} (cap disabled)")

    if monthly_cap > 0:
        mbar = _progress_bar(monthly_pct, width=20, unicode_ok=unicode_ok)
        lines.append(f"    Monthly  {mbar}  ${monthly_usd:.2f} / ${monthly_cap:.2f}")
    else:
        lines.append(f"    Monthly  ${monthly_usd:.2f} (cap disabled)")

    by_provider = ai.get("by_provider") or {}
    if isinstance(by_provider, dict) and by_provider:
        def _prov_monthly(val: Any) -> float:
            if isinstance(val, dict):
                return _safe_float(val.get("monthly_usd", val.get("daily_usd")), 0.0)
            return _safe_float(val, 0.0)

        top_providers = sorted(
            by_provider.items(), key=lambda kv: _prov_monthly(kv[1]), reverse=True
        )[:4]
        parts: list[str] = []
        for name, val in top_providers:
            if isinstance(val, dict):
                d_val = _safe_float(val.get("daily_usd"), 0.0)
                m_val = _safe_float(val.get("monthly_usd"), 0.0)
                parts.append(f"{name}: ${d_val:.2f}/d, ${m_val:.2f}/mo")
            else:
                parts.append(f"{name}: ${_safe_float(val):.2f}")
        lines.append(f"    Providers: {', '.join(parts)}")

    by_model = ai.get("by_model") or {}
    if isinstance(by_model, dict) and by_model:
        top_models = sorted(
            by_model.items(), key=lambda kv: _safe_float(kv[1]), reverse=True
        )[:4]
        summary = ", ".join(
            f"{name}: ${_safe_float(cost):.2f}" for name, cost in top_models
        )
        lines.append(f"    Models   : {summary}")

    ai_errors = ai.get("errors") or []
    if ai_errors:
        lines.append(f"    Warnings : {len(ai_errors)} collector error(s)")
        for err in ai_errors[:3]:
            lines.append(f"      - {err}")

    active_alerts = report.get("active_alerts") or []
    events = report.get("events") or []
    breaker = report.get("breaker") or {}

    lines.append(sep)
    if active_alerts:
        lines.append(f"  ACTIVE ALERTS ({len(active_alerts)}): {', '.join(active_alerts)}")
    else:
        lines.append("  ACTIVE ALERTS: none")

    if events:
        lines.append(f"  EVENTS ({len(events)}):")
        for ev in events:
            if isinstance(ev, dict):
                sev = str(ev.get("severity", "info")).upper()
                msg = str(ev.get("message") or ev.get("key") or "")
                lines.append(f"    [{sev}] {msg}")
            else:
                lines.append(f"    - {ev}")

    breaker_status = str(breaker.get("status", "idle"))
    breaker_armed = bool(breaker.get("armed", False))
    breaker_line = (
        f"  BREAKER: status={breaker_status} | armed={'yes' if breaker_armed else 'no'}"
    )
    if breaker.get("cooldown_remaining_seconds"):
        breaker_line += f" | cooldown={breaker['cooldown_remaining_seconds']}s"
    lines.append(breaker_line)

    planned = breaker.get("planned") or []
    results = breaker.get("results") or []
    if results:
        for res in results:
            if isinstance(res, dict):
                act = res.get("action", "action")
                ok = res.get("ok")
                argv = res.get("argv") or []
                cmd_str = " ".join(str(x) for x in argv) if argv else ""
                detail = res.get("error") or res.get("detail") or cmd_str
                lines.append(f"    - {act}: ok={ok} {detail}".rstrip())
            else:
                lines.append(f"    - {res}")
    elif planned:
        for item in planned:
            if isinstance(item, dict):
                act = item.get("action", "action")
                argv = item.get("argv") or []
                cmd = " ".join(str(x) for x in argv) if argv else (
                    item.get("description") or item.get("command") or item.get("target") or ""
                )
                lines.append(f"    - planned {act}: {cmd}".rstrip())
            else:
                lines.append(f"    - planned: {item}")

    lines.append(sep)
    return "\n".join(lines)


def _unpack_validation(result: Any) -> tuple[list[str], list[str]]:
    """Normalize validate_config return values into (errors, warnings)."""
    if isinstance(result, tuple) and len(result) == 2:
        return [str(e) for e in (result[0] or [])], [str(w) for w in (result[1] or [])]
    if isinstance(result, dict):
        return (
            [str(e) for e in (result.get("errors") or [])],
            [str(w) for w in (result.get("warnings") or [])],
        )
    if isinstance(result, list):
        return [str(e) for e in result], []
    return [], []


def _available_presets() -> list[str]:
    names = list(_BUILTIN_PRESETS)
    if isinstance(PRESETS, dict):
        for key in sorted(PRESETS.keys()):
            if key not in names:
                names.append(key)
    return names


def _resolve_preset(name: str) -> dict[str, Any]:
    if name == "default":
        try:
            return get_preset_config("default")
        except (KeyError, ValueError):
            return copy.deepcopy(DEFAULT_CONFIG)
    return get_preset_config(name)


def _render_delivery_table(deliveries: list[dict[str, Any]]) -> str:
    if not deliveries:
        return "No notification channels configured."
    header = f"{'CHANNEL':<14} {'STATUS':<10} {'MODE':<10} DETAIL"
    sep = "-" * 64
    rows = [header, sep]
    for item in deliveries:
        channel = str(item.get("channel", "unknown"))
        ok = bool(item.get("ok", False))
        dry = bool(item.get("dry_run", False))
        status = "OK" if ok else "FAILED"
        mode = "dry-run" if dry else "live"
        detail = str(item.get("error") or item.get("status") or "")
        rows.append(f"{channel:<14} {status:<10} {mode:<10} {detail}".rstrip())
    return "\n".join(rows)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=APP_NAME,
        description="Zero-dependency AI & Cloud Bill Circuit Breaker",
    )
    parser.add_argument(
        "--config",
        default="~/.bill_breaker.json",
        help="Path to JSON configuration file (default: ~/.bill_breaker.json)",
    )
    parser.add_argument(
        "--init-config",
        action="store_true",
        help="Write a starter configuration file and exit",
    )
    parser.add_argument(
        "--preset",
        choices=_available_presets(),
        default="default",
        help="Configuration preset to use with --init-config (default: default)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing config file when used with --init-config",
    )
    parser.add_argument(
        "--validate-config",
        action="store_true",
        help="Validate the configuration file and exit (0=valid, 2=invalid)",
    )
    parser.add_argument(
        "--test-notify",
        action="store_true",
        help="Send a test notification to all configured channels and print results",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show the last recorded status dashboard (or raw JSON with --json)",
    )
    parser.add_argument(
        "--reset-state",
        action="store_true",
        help="Clear fired/active alerts and breaker cooldown (preserves proc tracker)",
    )
    parser.add_argument(
        "--reset-all",
        action="store_true",
        help="Clear entire state file including egress_proc_tracker",
    )
    parser.add_argument(
        "--check-once",
        action="store_true",
        help="Run a single evaluation cycle and exit",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Run continuously on the configured interval until interrupted",
    )
    parser.add_argument(
        "--strict-exit",
        action="store_true",
        help="With --check-once, exit with 0 (ok), 10 (warn), or 20 (break)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not execute breaker actions or send live notifications",
    )
    parser.add_argument(
        "--arm-breaker",
        action="store_true",
        help="Explicitly arm circuit breaker actions when a break threshold trips",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    parser.add_argument(
        "--prom-out",
        default="",
        help="Write Prometheus node_exporter .prom textfile metrics to this path",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{APP_NAME} {__version__}",
    )
    return parser


def _cmd_init_config(args: argparse.Namespace, cfg_path: Path) -> int:
    if cfg_path.exists() and not args.force:
        print(
            f"config already exists: {cfg_path} (use --force to overwrite)",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR
    preset_cfg = _resolve_preset(args.preset)
    save_json_atomic(cfg_path, preset_cfg, mode=0o600)
    print(str(cfg_path))
    return EXIT_OK


def _cmd_validate_config(args: argparse.Namespace, cfg_path: Path) -> int:
    if not cfg_path.exists():
        msg = f"config file not found: {cfg_path}"
        if args.json:
            print(json.dumps({"valid": False, "errors": [msg], "warnings": []}))
        else:
            print(f"ERROR: {msg}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    try:
        with open(cfg_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            raise ValueError("top-level JSON value must be an object")
    except (OSError, ValueError) as exc:
        msg = f"failed to parse config JSON: {exc}"
        if args.json:
            print(json.dumps({"valid": False, "errors": [msg], "warnings": []}))
        else:
            print(f"ERROR: {msg}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    cfg = load_config(cfg_path)
    try:
        validation_result = validate_config(cfg, config_path=cfg_path)
    except TypeError:
        validation_result = validate_config(cfg)
    errors, warnings = _unpack_validation(validation_result)
    valid = len(errors) == 0

    if args.json:
        print(
            json.dumps(
                {"valid": valid, "errors": errors, "warnings": warnings},
                indent=2,
                sort_keys=True,
            )
        )
    else:
        for warning in warnings:
            print(f"WARN : {warning}")
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        if valid:
            print(f"OK: configuration valid ({cfg_path})")

    return EXIT_OK if valid else EXIT_CONFIG_ERROR


def _cmd_test_notify(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    resolved_cfg = resolve_config_secrets(cfg)
    host = str(cfg.get("hostname") or "").strip() or socket.gethostname()
    ts = now_utc().isoformat()
    event = {
        "key": "test_notification",
        "severity": "test",
        "title": f"{APP_NAME} test notification",
        "message": f"Test notification from {APP_NAME} v{__version__} on {host}",
        "value": 0.0,
        "limit": 0.0,
        "unit": "",
        "hostname": host,
        "host": host,
        "timestamp": ts,
        "time": ts,
        "metrics": {},
    }
    deliveries = send_notifications(resolved_cfg, event, dry_run=args.dry_run)
    if args.json:
        print(
            json.dumps(
                {"event": event, "deliveries": deliveries},
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(_render_delivery_table(deliveries))

    if any(not d.get("ok", False) for d in deliveries):
        return 1
    return EXIT_OK


def _cmd_status(args: argparse.Namespace, state_path: Path) -> int:
    state = load_json(state_path, {})
    if args.json:
        print(json.dumps(state, indent=2, sort_keys=True))
        return EXIT_OK

    last_report = state.get("last_report") if isinstance(state, dict) else None
    if isinstance(last_report, dict) and last_report:
        print(render_dashboard(last_report))
    else:
        print(
            f"No status recorded yet at {state_path}.\n"
            f"Run `{APP_NAME} --check-once --dry-run` to populate initial state."
        )
    return EXIT_OK


def _cmd_reset_state(args: argparse.Namespace, state_path: Path) -> int:
    state = load_json(state_path, {})
    if not isinstance(state, dict):
        state = {}

    if args.reset_all:
        new_state: dict[str, Any] = {}
        preserved = False
    else:
        new_state = {}
        if "egress_proc_tracker" in state:
            new_state["egress_proc_tracker"] = state["egress_proc_tracker"]
            preserved = True
        else:
            preserved = False

    save_json_atomic(state_path, new_state, mode=0o600)
    if args.json:
        print(
            json.dumps(
                {
                    "reset": True,
                    "reset_all": bool(args.reset_all),
                    "preserved_proc_tracker": preserved,
                    "state_file": str(state_path),
                },
                sort_keys=True,
            )
        )
    else:
        suffix = (
            " (full wipe)"
            if args.reset_all
            else " (preserved egress_proc_tracker)" if preserved else ""
        )
        print(f"State reset: {state_path}{suffix}")
    return EXIT_OK


def _resolve_prom_path(args: argparse.Namespace, cfg: dict[str, Any]) -> str:
    if args.prom_out:
        return args.prom_out
    if cfg.get("prom_output_path"):
        return str(cfg["prom_output_path"])
    prom_cfg = cfg.get("prometheus") or {}
    if isinstance(prom_cfg, dict):
        return str(prom_cfg.get("textfile_path") or "")
    return ""


def _run_cycle(
    cfg: dict[str, Any],
    state: dict[str, Any],
    state_path: Path,
    args: argparse.Namespace,
) -> dict[str, Any]:
    report = evaluate(
        cfg,
        state,
        dry_run=args.dry_run,
        arm_breaker=args.arm_breaker,
    )
    save_json_atomic(state_path, state, mode=0o600)

    prom_path = _resolve_prom_path(args, cfg)
    if prom_path:
        write_prometheus_metrics(report, prom_path)

    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        print(render_dashboard(report))
    sys.stdout.flush()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg_path = expand_path(args.config)

    if args.init_config:
        return _cmd_init_config(args, cfg_path)

    if args.validate_config:
        return _cmd_validate_config(args, cfg_path)

    cfg = load_config(cfg_path)
    state_path = expand_path(str(cfg.get("state_file", "~/.bill_breaker_state.json")))

    if args.reset_state or args.reset_all:
        return _cmd_reset_state(args, state_path)

    if args.status:
        return _cmd_status(args, state_path)

    if args.test_notify:
        return _cmd_test_notify(args, cfg)

    state = load_json(state_path, {})
    if not isinstance(state, dict):
        state = {}

    if args.check_once and not args.watch:
        report = _run_cycle(cfg, state, state_path, args)
        if args.strict_exit:
            return int(report.get("exit_code", EXIT_OK))
        return EXIT_OK

    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = (
        signal.getsignal(signal.SIGTERM) if hasattr(signal, "SIGTERM") else None
    )
    try:
        signal.signal(signal.SIGINT, _handle_signal)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_signal)
    except (ValueError, OSError):
        pass

    interval = max(1, int(cfg.get("interval_seconds", 300) or 300))
    try:
        while not stop_event.is_set():
            _run_cycle(cfg, state, state_path, args)
            if stop_event.wait(timeout=interval):
                break
    except KeyboardInterrupt:
        pass
    finally:
        try:
            signal.signal(signal.SIGINT, prev_sigint)
            if prev_sigterm is not None and hasattr(signal, "SIGTERM"):
                signal.signal(signal.SIGTERM, prev_sigterm)
        except (ValueError, OSError):
            pass

    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
