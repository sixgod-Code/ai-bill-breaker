"""Linux network egress metering via vnstat and reboot-safe /proc/net/dev tracking."""

from __future__ import annotations

import calendar
import datetime as dt
import fnmatch
import json
import subprocess
from pathlib import Path
from typing import Any

from .config import DEFAULT_CONFIG, current_period, now_utc


BYTES_PER_GIB = float(1024 ** 3)


def command_output(args: list[str], timeout: int = 10) -> str:
    """Run *args* and return stdout text, or ``""`` on any error."""
    try:
        return subprocess.check_output(
            args,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return ""


def is_excluded_interface(name: str, patterns: list[str]) -> bool:
    """Return True if interface *name* matches any glob pattern in *patterns*."""
    return any(fnmatch.fnmatch(name, pattern) for pattern in patterns)


def _interface_allowed(
    name: str,
    interfaces: list[str],
    exclude_interfaces: list[str] | None,
) -> bool:
    if not name:
        return False
    if interfaces:
        return name in interfaces
    return not is_excluded_interface(name, exclude_interfaces or [])


def _select_direction(tx: int, rx: int, direction: str) -> int:
    norm = (direction or "tx").lower()
    if norm == "rx":
        return rx
    if norm == "both":
        return tx + rx
    return tx


def vnstat_bytes(
    interfaces: list[str],
    direction: str = "tx",
    exclude_interfaces: list[str] | None = None,
    month: str | None = None,
) -> int | None:
    """Query ``vnstat --json`` for monthly bytes matching the interface filter.

    Supports vnstat JSON v2 (``name``, ``traffic.month`` / ``traffic.monthly``)
    and v1 fallback (``id``, ``traffic.months``, top-level ``year``/``month``).
    Returns ``None`` if vnstat is unavailable, produces invalid JSON, or matches
    no interfaces.
    """
    raw = command_output(["vnstat", "--json"])
    if not raw:
        return None
    target_month = month or current_period()[0]
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        total = 0
        found = False
        for iface in data.get("interfaces", []):
            if not isinstance(iface, dict):
                continue
            name = str(iface.get("name") or iface.get("id") or "").strip()
            if not _interface_allowed(name, interfaces, exclude_interfaces):
                continue
            found = True
            traffic = iface.get("traffic")
            if not isinstance(traffic, dict):
                continue
            monthly_entries = (
                traffic.get("month")
                or traffic.get("monthly")
                or traffic.get("months")
                or []
            )
            for entry in monthly_entries:
                if not isinstance(entry, dict):
                    continue
                date_obj = entry.get("date")
                if isinstance(date_obj, dict):
                    year_val = date_obj.get("year", entry.get("year", 0))
                    month_val = date_obj.get("month", entry.get("month", 0))
                else:
                    year_val = entry.get("year", 0)
                    month_val = entry.get("month", 0)
                try:
                    entry_ym = f"{int(year_val):04d}-{int(month_val):02d}"
                except (ValueError, TypeError):
                    continue
                if entry_ym == target_month:
                    tx = int(entry.get("tx", 0) or 0)
                    rx = int(entry.get("rx", 0) or 0)
                    total += _select_direction(tx, rx, direction)
        return total if found else None
    except (ValueError, TypeError, KeyError):
        return None


def proc_net_dev_snapshot(
    interfaces: list[str],
    direction: str = "tx",
    exclude_interfaces: list[str] | None = None,
    proc_path: Path = Path("/proc/net/dev"),
) -> dict[str, int]:
    """Read per-interface byte counters from ``/proc/net/dev``.

    Column 0 after ``:`` is RX bytes and column 8 is TX bytes. Applies the
    interface allowlist when *interfaces* is non-empty, otherwise filters out
    interfaces matching *exclude_interfaces*.
    """
    try:
        lines = Path(proc_path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}

    snapshot: dict[str, int] = {}
    for line in lines:
        if ":" not in line:
            continue
        name, raw_values = line.split(":", 1)
        name = name.strip()
        if not _interface_allowed(name, interfaces, exclude_interfaces):
            continue
        parts = raw_values.split()
        if len(parts) < 9:
            continue
        try:
            rx = int(parts[0])
            tx = int(parts[8])
        except ValueError:
            continue
        snapshot[name] = _select_direction(tx, rx, direction)
    return snapshot


def _safe_nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        return max(0, int(val))
    except (ValueError, TypeError):
        return 0


def update_proc_accumulator(
    snapshot: dict[str, int],
    state: dict[str, Any],
    month: str,
) -> int:
    """Update and return reboot-safe monthly byte totals in ``state["egress_proc_tracker"]``.

    Semantics:
    - **First-ever run** (no existing tracker in *state*): initializes
      ``total_bytes`` to ``sum(snapshot.values())`` and records ``last_counters``
      so ``--check-once`` on a fresh host immediately reflects traffic since boot.
    - **New month rollover** (``tracker["month"] != month``): resets
      ``total_bytes`` to ``0`` and records the current *snapshot* as the baseline
      so prior-month kernel uptime counters do not leak into the new billing month.
    - **Same month**: for each interface, adds ``curr - prev`` when
      ``curr >= prev``; if ``curr < prev`` (reboot or counter wrap/reset),
      adds ``curr`` so pre-reboot bytes are preserved and post-reboot bytes are
      counted cleanly. Newly appearing interfaces add ``curr``.
    """
    tracker = state.get("egress_proc_tracker")
    clean_snap = {str(k): _safe_nonneg_int(v) for k, v in snapshot.items()}

    if not isinstance(tracker, dict) or "month" not in tracker:
        total_bytes = sum(clean_snap.values())
        state["egress_proc_tracker"] = {
            "month": month,
            "total_bytes": total_bytes,
            "last_counters": dict(clean_snap),
        }
        return total_bytes

    if tracker.get("month") != month:
        state["egress_proc_tracker"] = {
            "month": month,
            "total_bytes": 0,
            "last_counters": dict(clean_snap),
        }
        return 0

    total_bytes = _safe_nonneg_int(tracker.get("total_bytes", 0))
    last_counters_raw = tracker.get("last_counters")
    last_counters: dict[str, int] = (
        {str(k): _safe_nonneg_int(v) for k, v in last_counters_raw.items()}
        if isinstance(last_counters_raw, dict)
        else {}
    )

    for iface, curr in clean_snap.items():
        if iface in last_counters:
            prev = last_counters[iface]
            delta = (curr - prev) if curr >= prev else curr
        else:
            delta = curr
        total_bytes += max(0, delta)
        last_counters[iface] = curr

    state["egress_proc_tracker"] = {
        "month": month,
        "total_bytes": total_bytes,
        "last_counters": last_counters,
    }
    return total_bytes


def collect_egress(
    cfg: dict[str, Any],
    state: dict[str, Any],
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Collect current-month egress metrics, burn rate, and month-end forecast."""
    now_dt = now if now is not None else now_utc()
    if now_dt.tzinfo is not None:
        now_dt = now_dt.astimezone(dt.timezone.utc)
    month_str, _ = current_period(now_dt)

    egress_cfg = cfg.get("egress") if isinstance(cfg.get("egress"), dict) else {}
    interfaces = list(egress_cfg.get("interfaces") or [])
    if "exclude_interfaces" in egress_cfg:
        exclude_interfaces = list(egress_cfg.get("exclude_interfaces") or [])
    else:
        exclude_interfaces = list(DEFAULT_CONFIG["egress"]["exclude_interfaces"])
    direction = str(egress_cfg.get("direction", "tx") or "tx").lower()
    cap_gib = max(0.0, float(egress_cfg.get("monthly_gib_cap", 0.0) or 0.0))
    raw_break_pct = egress_cfg.get("break_percent")
    break_percent = 95.0 if raw_break_pct is None else float(raw_break_pct)

    total_bytes = vnstat_bytes(
        interfaces,
        direction=direction,
        exclude_interfaces=exclude_interfaces,
        month=month_str,
    )
    if total_bytes is not None:
        source = "vnstat"
    else:
        snapshot = proc_net_dev_snapshot(
            interfaces,
            direction=direction,
            exclude_interfaces=exclude_interfaces,
        )
        total_bytes = update_proc_accumulator(snapshot, state, month_str)
        source = "proc_net_dev"

    gib = total_bytes / BYTES_PER_GIB
    percent = (gib / cap_gib * 100.0) if cap_gib > 0 else 0.0

    days_in_month = calendar.monthrange(now_dt.year, now_dt.month)[1]
    month_start = now_dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    elapsed_days = max(0.25, (now_dt - month_start).total_seconds() / 86400.0)

    daily_burn_gib = gib / elapsed_days
    projected_gib = daily_burn_gib * days_in_month
    projected_percent = (projected_gib / cap_gib * 100.0) if cap_gib > 0 else 0.0

    break_gib = cap_gib * (break_percent / 100.0)
    if cap_gib <= 0 or break_percent <= 0 or daily_burn_gib <= 0 or gib >= break_gib:
        days_until_break: float | None = None
    else:
        days_until_break = (break_gib - gib) / daily_burn_gib

    return {
        "bytes": int(total_bytes),
        "gib": gib,
        "source": source,
        "direction": direction,
        "cap_gib": cap_gib,
        "percent": percent,
        "daily_burn_gib": daily_burn_gib,
        "projected_gib": projected_gib,
        "projected_percent": projected_percent,
        "days_until_break": days_until_break,
    }
