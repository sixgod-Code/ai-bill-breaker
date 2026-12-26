"""Safe, non-destructive-by-default circuit-breaker action planning and execution.

Pure Python 3.10+ standard library only (zero third-party dependencies).
Actions are planned deterministically into argv lists (never invoking a shell)
and are NEVER executed unless ``dry_run=False`` AND ``arm=True``.
"""

from __future__ import annotations

import shlex
import subprocess
from typing import Any

SUPPORTED_ACTIONS: tuple[str, ...] = (
    "none",
    "disable-container",
    "systemd-stop",
    "ufw-egress-drop",
    "poweroff",
    "command",
)


def _unique_nonempty_strings(items: list[Any]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in items:
        if raw is None:
            continue
        val = str(raw).strip()
        if not val or val in seen:
            continue
        seen.add(val)
        ordered.append(val)
    return ordered


def _ordered_action_names(breaker_cfg: dict[str, Any]) -> list[str]:
    raw_actions = breaker_cfg.get("actions")
    if isinstance(raw_actions, (list, tuple)) and len(raw_actions) > 0:
        selected = [str(a).strip() for a in raw_actions if a is not None and str(a).strip()]
        return [a for a in selected if a != "none"]

    single = str(breaker_cfg.get("action") or "none").strip()
    if not single or single == "none":
        return []
    return [single]


def plan_breaker_actions(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Translate breaker configuration into an ordered list of planned steps.

    Each step dict contains:
      - ``action``: action name
      - ``argv``: command argument vector (never executed through a shell)
      - ``description``: human-readable summary of the step
      - ``warning``: optional operator safety warning (or ``None``)
      - ``error`` (only when misconfigured/unsupported): diagnostic string with ``argv=[]``
    """
    breaker_cfg = cfg.get("breaker") or {}
    actions = _ordered_action_names(breaker_cfg)
    planned: list[dict[str, Any]] = []

    for action in actions:
        if action == "disable-container":
            raw_list = breaker_cfg.get("containers")
            candidates: list[Any] = list(raw_list) if isinstance(raw_list, (list, tuple)) else []
            single_container = breaker_cfg.get("container")
            if single_container:
                candidates.append(single_container)
            containers = _unique_nonempty_strings(candidates)
            if not containers:
                planned.append(
                    {
                        "action": action,
                        "argv": [],
                        "description": "Disable and stop Docker container(s)",
                        "warning": None,
                        "error": "missing required 'containers' or 'container' for disable-container",
                    }
                )
                continue
            for container in containers:
                planned.append(
                    {
                        "action": action,
                        "argv": ["docker", "update", "--restart=no", container],
                        "description": f"Disable restart policy for Docker container '{container}'",
                        "warning": None,
                    }
                )
                planned.append(
                    {
                        "action": action,
                        "argv": ["docker", "stop", container],
                        "description": f"Stop Docker container '{container}'",
                        "warning": None,
                    }
                )

        elif action == "systemd-stop":
            raw_units = breaker_cfg.get("systemd_units")
            candidates = list(raw_units) if isinstance(raw_units, (list, tuple)) else []
            single_unit = breaker_cfg.get("systemd_unit")
            if single_unit:
                candidates.append(single_unit)
            units = _unique_nonempty_strings(candidates)
            if not units:
                planned.append(
                    {
                        "action": action,
                        "argv": [],
                        "description": "Stop systemd service unit(s)",
                        "warning": None,
                        "error": "missing required 'systemd_units' for systemd-stop",
                    }
                )
                continue
            for unit in units:
                planned.append(
                    {
                        "action": action,
                        "argv": ["systemctl", "stop", unit],
                        "description": f"Stop systemd unit '{unit}'",
                        "warning": None,
                    }
                )

        elif action == "ufw-egress-drop":
            preserve_ssh_raw = breaker_cfg.get("ufw_preserve_ssh", True)
            preserve_ssh = True if preserve_ssh_raw is None else bool(preserve_ssh_raw)

            if preserve_ssh:
                ssh_port_raw = breaker_cfg.get("ufw_ssh_port", 22)
                if isinstance(ssh_port_raw, bool):
                    ssh_port = -1
                else:
                    try:
                        ssh_port = int(22 if ssh_port_raw is None else ssh_port_raw)
                    except (TypeError, ValueError):
                        ssh_port = -1
                if not (1 <= ssh_port <= 65535):
                    planned.append(
                        {
                            "action": action,
                            "argv": [],
                            "description": "Preserve SSH port via UFW before dropping egress",
                            "warning": None,
                            "error": f"invalid 'ufw_ssh_port': {ssh_port_raw!r} (must be 1..65535)",
                        }
                    )
                    continue
                planned.append(
                    {
                        "action": action,
                        "argv": ["ufw", "allow", f"{ssh_port}/tcp"],
                        "description": f"Allow inbound SSH on TCP port {ssh_port} before blocking egress",
                        "warning": None,
                    }
                )

            dest = str(breaker_cfg.get("ufw_destination") or "any").strip()
            if dest and dest.lower() != "any":
                planned.append(
                    {
                        "action": action,
                        "argv": ["ufw", "deny", "out", "to", dest],
                        "description": f"Deny outbound traffic to '{dest}' via UFW",
                        "warning": (
                            None
                            if preserve_ssh
                            else "ufw_preserve_ssh is False; ensure remote management access remains reachable"
                        ),
                    }
                )
            else:
                planned.append(
                    {
                        "action": action,
                        "argv": ["ufw", "default", "deny", "outgoing"],
                        "description": "Set UFW default outgoing policy to deny",
                        "warning": (
                            "Blocks all new outbound connections (including webhook notifications) until UFW rules are reverted"
                            if preserve_ssh
                            else "Blocks all new outbound connections AND ufw_preserve_ssh is False — risk of SSH lockout"
                        ),
                    }
                )

        elif action == "poweroff":
            delay_raw = breaker_cfg.get("poweroff_delay_seconds", 60)
            if isinstance(delay_raw, bool):
                planned.append(
                    {
                        "action": action,
                        "argv": [],
                        "description": "Power off host",
                        "warning": None,
                        "error": f"invalid 'poweroff_delay_seconds': {delay_raw!r}",
                    }
                )
                continue
            try:
                delay = int(60 if delay_raw is None else delay_raw)
            except (TypeError, ValueError):
                planned.append(
                    {
                        "action": action,
                        "argv": [],
                        "description": "Power off host",
                        "warning": None,
                        "error": f"invalid 'poweroff_delay_seconds': {delay_raw!r}",
                    }
                )
                continue

            if delay <= 0:
                planned.append(
                    {
                        "action": action,
                        "argv": ["systemctl", "poweroff"],
                        "description": "Immediately power off the host via systemctl",
                        "warning": "Immediate host poweroff; active processes will be terminated without grace window",
                    }
                )
            else:
                minutes = max(1, (delay + 59) // 60)
                planned.append(
                    {
                        "action": action,
                        "argv": [
                            "shutdown",
                            "-h",
                            f"+{minutes}",
                            "ai-bill-breaker threshold breached",
                        ],
                        "description": f"Schedule host poweroff in {minutes} minute(s)",
                        "warning": f"Host will power off in {minutes} minute(s); run 'shutdown -c' to cancel",
                    }
                )

        elif action == "command":
            raw_cmd = breaker_cfg.get("command")
            if isinstance(raw_cmd, (list, tuple)):
                argv = [str(part) for part in raw_cmd if str(part)]
                if not argv:
                    planned.append(
                        {
                            "action": action,
                            "argv": [],
                            "description": "Run custom breaker command",
                            "warning": None,
                            "error": "missing required 'command' for command action",
                        }
                    )
                    continue
            else:
                cmd_str = str(raw_cmd or "").strip()
                if not cmd_str:
                    planned.append(
                        {
                            "action": action,
                            "argv": [],
                            "description": "Run custom breaker command",
                            "warning": None,
                            "error": "missing required 'command' for command action",
                        }
                    )
                    continue
                try:
                    argv = shlex.split(cmd_str)
                except ValueError as exc:
                    planned.append(
                        {
                            "action": action,
                            "argv": [],
                            "description": "Run custom breaker command",
                            "warning": None,
                            "error": f"invalid command syntax: {exc}",
                        }
                    )
                    continue
                if not argv:
                    planned.append(
                        {
                            "action": action,
                            "argv": [],
                            "description": "Run custom breaker command",
                            "warning": None,
                            "error": "missing required 'command' for command action",
                        }
                    )
                    continue

            planned.append(
                {
                    "action": action,
                    "argv": argv,
                    "description": f"Execute custom command '{argv[0]}' (no shell)",
                    "warning": "Executes custom user-configured command directly without a shell",
                }
            )

        else:
            planned.append(
                {
                    "action": action,
                    "argv": [],
                    "description": f"Unsupported breaker action '{action}'",
                    "warning": None,
                    "error": f"unsupported breaker action: {action!r}",
                }
            )

    return planned


def _decode_stream(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def execute_breaker(
    cfg: dict[str, Any],
    dry_run: bool = True,
    arm: bool = False,
) -> dict[str, Any]:
    """Plan and (only when armed and not dry-run) execute breaker actions."""
    planned = plan_breaker_actions(cfg)

    if not planned:
        return {
            "status": "skipped_none",
            "armed": bool(arm),
            "dry_run": bool(dry_run),
            "planned": [],
            "results": [],
        }

    if dry_run:
        return {
            "status": "dry_run",
            "armed": bool(arm),
            "dry_run": True,
            "planned": planned,
            "results": [],
        }

    if not arm:
        return {
            "status": "not_armed",
            "armed": False,
            "dry_run": False,
            "planned": planned,
            "results": [],
        }

    breaker_cfg = cfg.get("breaker") or {}
    raw_timeout = breaker_cfg.get("command_timeout_seconds")
    if raw_timeout is None:
        raw_timeout = breaker_cfg.get("timeout_seconds", 30)
    if isinstance(raw_timeout, bool):
        timeout = 30.0
    else:
        try:
            timeout = max(1.0, float(raw_timeout))
        except (TypeError, ValueError):
            timeout = 30.0

    results: list[dict[str, Any]] = []
    for step in planned:
        argv = step.get("argv") or []
        step_error = step.get("error")
        if step_error or not argv:
            results.append(
                {
                    "action": step.get("action", "unknown"),
                    "argv": list(argv),
                    "returncode": None,
                    "ok": False,
                    "stdout": "",
                    "stderr": "",
                    "error": str(step_error or "missing command argv"),
                }
            )
            continue

        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            ok = proc.returncode == 0
            results.append(
                {
                    "action": step["action"],
                    "argv": list(argv),
                    "returncode": proc.returncode,
                    "ok": ok,
                    "stdout": proc.stdout,
                    "stderr": proc.stderr,
                    "error": None if ok else f"exited with code {proc.returncode}",
                }
            )
        except subprocess.TimeoutExpired as exc:
            results.append(
                {
                    "action": step["action"],
                    "argv": list(argv),
                    "returncode": None,
                    "ok": False,
                    "stdout": _decode_stream(exc.stdout),
                    "stderr": _decode_stream(exc.stderr),
                    "error": f"timed out after {timeout:.1f}s",
                }
            )
        except OSError as exc:
            results.append(
                {
                    "action": step["action"],
                    "argv": list(argv),
                    "returncode": None,
                    "ok": False,
                    "stdout": "",
                    "stderr": "",
                    "error": str(exc),
                }
            )

    ok_count = sum(1 for item in results if item["ok"])
    if ok_count == len(results):
        overall_status = "executed"
    elif ok_count > 0:
        overall_status = "partial_failure"
    else:
        overall_status = "failed"

    return {
        "status": overall_status,
        "armed": True,
        "dry_run": False,
        "planned": planned,
        "results": results,
    }
