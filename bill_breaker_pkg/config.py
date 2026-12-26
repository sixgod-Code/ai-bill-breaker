"""Configuration defaults, presets, secret resolution, persistence, and validation."""

from __future__ import annotations

import copy
import datetime as dt
import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any


VALID_DIRECTIONS: tuple[str, ...] = ("tx", "rx", "both")
VALID_ACTIONS: tuple[str, ...] = (
    "none",
    "disable-container",
    "systemd-stop",
    "ufw-egress-drop",
    "poweroff",
    "command",
)

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

DEFAULT_CONFIG: dict[str, Any] = {
    "egress": {
        "interfaces": [],
        "exclude_interfaces": [
            "lo",
            "docker*",
            "veth*",
            "br-*",
            "virbr*",
            "tailscale*",
            "wg*",
            "tun*",
        ],
        "direction": "tx",  # "tx" | "rx" | "both"
        "monthly_gib_cap": 100.0,
        "warn_percent": 80,
        "break_percent": 95,
        "forecast_warn_percent": 105,
        "billing_cycle_day": 1,
    },
    "ai": {
        "log_paths": [],
        "usage_urls": [],
        "providers": [],
        "daily_usd_cap": 20.0,
        "monthly_usd_cap": 200.0,
        "warn_percent": 80,
        "input_usd_per_1k_tokens": 0.0,
        "output_usd_per_1k_tokens": 0.0,
        "cached_input_usd_per_1k_tokens": 0.0,
        "model_pricing": {},
    },
    "notifications": {
        "webhook_url": "",
        "webhook_secret": "",
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        "discord_webhook_url": "",
        "slack_webhook_url": "",
        "ntfy_url": "",
        "ntfy_token": "",
        "timeout_seconds": 15,
        "retries": 2,
        "notify_on_recovery": True,
    },
    "breaker": {
        "action": "none",
        "actions": [],
        "container": "",
        "containers": [],
        "systemd_units": [],
        "command": "",
        "command_timeout_seconds": 30,
        "ufw_destination": "any",
        "ufw_preserve_ssh": True,
        "ufw_ssh_port": 22,
        "poweroff_delay_seconds": 60,
        "cooldown_seconds": 3600,
    },
    "state_file": "~/.bill_breaker_state.json",
    "interval_seconds": 300,
    "hostname": "",
    "prom_output_path": "",
}


def now_utc() -> dt.datetime:
    """Return the current timezone-aware UTC datetime."""
    return dt.datetime.now(dt.timezone.utc)


def current_period(now: dt.datetime | None = None) -> tuple[str, str]:
    """Return ``(YYYY-MM, YYYY-MM-DD)`` for *now* (defaults to UTC now)."""
    current = now if now is not None else now_utc()
    if current.tzinfo is not None:
        current = current.astimezone(dt.timezone.utc)
    return current.strftime("%Y-%m"), current.strftime("%Y-%m-%d")


def expand_path(path: str | Path) -> Path:
    """Expand ``~`` and return a :class:`pathlib.Path`."""
    return Path(os.path.expanduser(str(path)))


def deep_merge(base: Any, override: Any) -> Any:
    """Recursively merge *override* into *base* without mutating either input."""
    if isinstance(base, dict) and isinstance(override, dict):
        result = copy.deepcopy(base)
        for key, value in override.items():
            if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                result[key] = deep_merge(result[key], value)
            else:
                result[key] = copy.deepcopy(value)
        return result
    return copy.deepcopy(override)


PRESETS: dict[str, dict[str, Any]] = {
    "gcp-free-195g": deep_merge(
        DEFAULT_CONFIG,
        {
            "egress": {
                "monthly_gib_cap": 200.0,
                "warn_percent": 80,
                "break_percent": 97.5,
                "direction": "tx",
            },
            "ai": {
                "daily_usd_cap": 0.0,
                "monthly_usd_cap": 0.0,
            },
            "breaker": {
                "action": "poweroff",
                "poweroff_delay_seconds": 60,
            },
        },
    ),
    "vultr-1tb": deep_merge(
        DEFAULT_CONFIG,
        {
            "egress": {
                "monthly_gib_cap": 1024.0,
                "warn_percent": 80,
                "break_percent": 95,
                "direction": "tx",
            },
            "breaker": {
                "action": "systemd-stop",
                "systemd_units": ["sing-box"],
            },
        },
    ),
    "ai-api-guard": deep_merge(
        DEFAULT_CONFIG,
        {
            "egress": {
                "monthly_gib_cap": 0.0,
            },
            "ai": {
                "log_paths": ["/var/log/ai-gateway/usage.jsonl"],
                "providers": [
                    {
                        "name": "openrouter",
                        "type": "openrouter",
                        "enabled": False,
                        "api_key": "${OPENROUTER_API_KEY}",
                    },
                    {
                        "name": "openai",
                        "type": "openai",
                        "enabled": False,
                        "api_key": "${OPENAI_API_KEY}",
                    },
                ],
                "daily_usd_cap": 10.0,
                "monthly_usd_cap": 100.0,
                "warn_percent": 80,
            },
            "breaker": {
                "action": "disable-container",
                "containers": ["ai-gateway"],
            },
        },
    ),
    "full-stack": deep_merge(
        DEFAULT_CONFIG,
        {
            "egress": {
                "monthly_gib_cap": 1000.0,
                "warn_percent": 80,
                "break_percent": 95,
                "direction": "tx",
            },
            "ai": {
                "log_paths": ["/var/log/ai-gateway/usage.jsonl"],
                "providers": [
                    {
                        "name": "openrouter",
                        "type": "openrouter",
                        "enabled": False,
                        "api_key": "${OPENROUTER_API_KEY}",
                    },
                ],
                "daily_usd_cap": 20.0,
                "monthly_usd_cap": 200.0,
                "warn_percent": 80,
            },
            "breaker": {
                "action": "none",
                "actions": ["systemd-stop", "disable-container"],
                "systemd_units": ["sing-box"],
                "containers": ["ai-gateway"],
            },
        },
    ),
}


def resolve_secret(value: str) -> str:
    """Resolve secret references from environment variables or files.

    Supported formats:
    - ``env:ENV_VAR`` -> value of ``ENV_VAR`` (or ``""`` if unset)
    - ``file:/path/to/secret`` -> stripped file contents (or ``""`` if unreadable)
    - ``${ENV_VAR}`` inline substitution (missing vars substitute as ``""``)
    """
    if not isinstance(value, str) or not value:
        return ""
    if value.startswith("env:"):
        var_name = value[4:].strip()
        return os.environ.get(var_name, "") if var_name else ""
    if value.startswith("file:"):
        raw_path = value[5:].strip()
        if not raw_path:
            return ""
        try:
            return expand_path(raw_path).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return ""
    if "${" in value:
        return _ENV_VAR_RE.sub(lambda m: os.environ.get(m.group(1), ""), value)
    return value


def _resolve_headers_dict(headers: Any) -> Any:
    if not isinstance(headers, dict):
        return headers
    return {
        k: resolve_secret(v) if isinstance(v, str) else v
        for k, v in headers.items()
    }


def resolve_config_secrets(cfg: dict[str, Any]) -> dict[str, Any]:
    """Return a deep copy of *cfg* with secret references resolved."""
    resolved: dict[str, Any] = copy.deepcopy(cfg)

    notifications = resolved.get("notifications")
    if isinstance(notifications, dict):
        for key, val in list(notifications.items()):
            if isinstance(val, str):
                notifications[key] = resolve_secret(val)

    ai_cfg = resolved.get("ai")
    if isinstance(ai_cfg, dict):
        providers = ai_cfg.get("providers")
        if isinstance(providers, list):
            for provider in providers:
                if not isinstance(provider, dict):
                    continue
                for field in ("api_key", "bearer_token", "token", "url", "base_url"):
                    if isinstance(provider.get(field), str):
                        provider[field] = resolve_secret(provider[field])
                if "headers" in provider:
                    provider["headers"] = _resolve_headers_dict(provider["headers"])

        usage_urls = ai_cfg.get("usage_urls")
        if isinstance(usage_urls, list):
            for idx, entry in enumerate(usage_urls):
                if isinstance(entry, str):
                    usage_urls[idx] = resolve_secret(entry)
                elif isinstance(entry, dict):
                    for field in ("url", "bearer_token", "token", "api_key"):
                        if isinstance(entry.get(field), str):
                            entry[field] = resolve_secret(entry[field])
                    if "headers" in entry:
                        entry["headers"] = _resolve_headers_dict(entry["headers"])

    return resolved


def load_json(path: str | Path, default: Any) -> Any:
    """Load JSON from *path*, returning a deep copy of *default* on error."""
    try:
        with open(expand_path(path), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError, TypeError):
        return copy.deepcopy(default)


def save_json_atomic(path: str | Path, value: Any, mode: int | None = None) -> None:
    """Atomically write *value* as pretty JSON to *path* using temp file + ``os.replace``."""
    target = expand_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            json.dump(value, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if mode is not None and os.name == "posix":
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def load_config(path: str | Path) -> dict[str, Any]:
    """Load configuration from *path* and merge with :data:`DEFAULT_CONFIG`."""
    raw = load_json(path, {})
    if not isinstance(raw, dict):
        raw = {}
    return deep_merge(DEFAULT_CONFIG, raw)


def get_preset_config(preset_name: str) -> dict[str, Any]:
    """Return a deep copy of a named preset configuration."""
    if preset_name not in PRESETS:
        available = ", ".join(sorted(PRESETS))
        raise ValueError(f"Unknown preset {preset_name!r}. Available presets: {available}")
    return copy.deepcopy(PRESETS[preset_name])


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_literal_secret(val: Any) -> bool:
    if not isinstance(val, str):
        return False
    stripped = val.strip()
    if not stripped:
        return False
    if stripped.startswith(("env:", "file:")):
        return False
    if _ENV_VAR_RE.search(stripped):
        return False
    return True


def _has_literal_secrets(cfg: dict[str, Any]) -> bool:
    notifications = cfg.get("notifications")
    if isinstance(notifications, dict):
        secret_keys = (
            "webhook_secret",
            "telegram_bot_token",
            "discord_webhook_url",
            "slack_webhook_url",
            "ntfy_token",
            "webhook_url",
        )
        for key in secret_keys:
            if _is_literal_secret(notifications.get(key)):
                return True

    ai_cfg = cfg.get("ai")
    if isinstance(ai_cfg, dict):
        for provider in ai_cfg.get("providers") or []:
            if not isinstance(provider, dict):
                continue
            for key in ("api_key", "bearer_token", "token"):
                if _is_literal_secret(provider.get(key)):
                    return True
            headers = provider.get("headers")
            if isinstance(headers, dict):
                for hval in headers.values():
                    if _is_literal_secret(hval):
                        return True
        for entry in ai_cfg.get("usage_urls") or []:
            if not isinstance(entry, dict):
                continue
            for key in ("bearer_token", "token", "api_key"):
                if _is_literal_secret(entry.get(key)):
                    return True
            headers = entry.get("headers")
            if isinstance(headers, dict):
                for hval in headers.values():
                    if _is_literal_secret(hval):
                        return True
    return False


def validate_config(
    cfg: dict[str, Any],
    config_path: str | Path | None = None,
) -> tuple[list[str], list[str]]:
    """Validate configuration dict and return ``(errors, warnings)``."""
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(cfg, dict):
        return (["Configuration root must be a JSON object."], warnings)

    # --- Egress validation ---
    egress = cfg.get("egress", {})
    if not isinstance(egress, dict):
        errors.append("egress must be an object.")
        egress = {}

    cap = egress.get("monthly_gib_cap", 0.0)
    if not _is_number(cap) or cap < 0:
        errors.append("egress.monthly_gib_cap must be a number >= 0.")
        cap = 0.0

    warn_pct = egress.get("warn_percent", 80)
    break_pct = egress.get("break_percent", 95)
    forecast_pct = egress.get("forecast_warn_percent", 105)

    if not _is_number(warn_pct):
        errors.append("egress.warn_percent must be a number.")
    if not _is_number(break_pct):
        errors.append("egress.break_percent must be a number.")
    if not _is_number(forecast_pct) or forecast_pct < 0:
        errors.append("egress.forecast_warn_percent must be a number >= 0.")

    if cap > 0 and _is_number(warn_pct) and _is_number(break_pct):
        if not (0 < warn_pct < break_pct <= 100):
            errors.append(
                "egress thresholds must satisfy 0 < warn_percent < break_percent <= 100 "
                f"when monthly_gib_cap > 0 (got warn={warn_pct}, break={break_pct})."
            )

    direction = egress.get("direction", "tx")
    if direction not in VALID_DIRECTIONS:
        errors.append(
            f"egress.direction must be one of {VALID_DIRECTIONS} (got {direction!r})."
        )

    cycle_day = egress.get("billing_cycle_day", 1)
    if not _is_int(cycle_day) or not (1 <= cycle_day <= 28):
        errors.append(
            f"egress.billing_cycle_day must be an integer between 1 and 28 (got {cycle_day!r})."
        )

    for list_key in ("interfaces", "exclude_interfaces"):
        if list_key in egress and not isinstance(egress[list_key], list):
            errors.append(f"egress.{list_key} must be a list.")

    # --- AI validation ---
    ai_cfg = cfg.get("ai", {})
    if not isinstance(ai_cfg, dict):
        errors.append("ai must be an object.")
        ai_cfg = {}

    for list_key in ("log_paths", "usage_urls", "providers"):
        if list_key in ai_cfg and not isinstance(ai_cfg[list_key], list):
            errors.append(f"ai.{list_key} must be a list.")

    daily_cap = ai_cfg.get("daily_usd_cap", 0.0)
    monthly_cap = ai_cfg.get("monthly_usd_cap", 0.0)
    if not _is_number(daily_cap) or daily_cap < 0:
        errors.append("ai.daily_usd_cap must be a number >= 0.")
        daily_cap = 0.0
    if not _is_number(monthly_cap) or monthly_cap < 0:
        errors.append("ai.monthly_usd_cap must be a number >= 0.")
        monthly_cap = 0.0

    ai_warn = ai_cfg.get("warn_percent", 80)
    if not _is_number(ai_warn):
        errors.append("ai.warn_percent must be a number.")
    elif (daily_cap > 0 or monthly_cap > 0) and not (0 < ai_warn <= 100):
        errors.append(
            f"ai.warn_percent must satisfy 0 < warn_percent <= 100 when AI caps > 0 (got {ai_warn})."
        )

    for rate_key in (
        "input_usd_per_1k_tokens",
        "output_usd_per_1k_tokens",
        "cached_input_usd_per_1k_tokens",
    ):
        rate_val = ai_cfg.get(rate_key, 0.0)
        if not _is_number(rate_val) or rate_val < 0:
            errors.append(f"ai.{rate_key} must be a number >= 0.")

    # --- Breaker validation ---
    breaker = cfg.get("breaker", {})
    if not isinstance(breaker, dict):
        errors.append("breaker must be an object.")
        breaker = {}

    action = breaker.get("action", "none")
    if not isinstance(action, str) or action not in VALID_ACTIONS:
        errors.append(
            f"breaker.action must be one of {VALID_ACTIONS} (got {action!r})."
        )

    actions = breaker.get("actions", [])
    if not isinstance(actions, list):
        errors.append("breaker.actions must be a list.")
        actions = []
    else:
        for idx, act in enumerate(actions):
            if not isinstance(act, str) or act not in VALID_ACTIONS:
                errors.append(
                    f"breaker.actions[{idx}] must be one of {VALID_ACTIONS} (got {act!r})."
                )

    effective_actions: set[str] = {
        act for act in actions if isinstance(act, str) and act != "none"
    }
    if isinstance(action, str) and action != "none":
        effective_actions.add(action)

    single_container = str(breaker.get("container", "") or "").strip()
    containers = [
        str(c).strip()
        for c in (breaker.get("containers") or [])
        if isinstance(c, str) and str(c).strip()
    ]
    if "disable-container" in effective_actions and not (single_container or containers):
        warnings.append(
            "breaker action 'disable-container' is configured but no container/containers are specified."
        )

    systemd_units = [
        str(u).strip()
        for u in (breaker.get("systemd_units") or [])
        if isinstance(u, str) and str(u).strip()
    ]
    if "systemd-stop" in effective_actions and not systemd_units:
        warnings.append(
            "breaker action 'systemd-stop' is configured but breaker.systemd_units is empty."
        )

    command_str = str(breaker.get("command", "") or "").strip()
    if "command" in effective_actions and not command_str:
        warnings.append(
            "breaker action 'command' is configured but breaker.command is empty."
        )

    for num_key in ("poweroff_delay_seconds", "cooldown_seconds", "command_timeout_seconds"):
        num_val = breaker.get(num_key, 0)
        if not _is_number(num_val) or num_val < 0:
            errors.append(f"breaker.{num_key} must be a number >= 0.")

    ssh_port = breaker.get("ufw_ssh_port", 22)
    if not _is_int(ssh_port) or not (1 <= ssh_port <= 65535):
        errors.append(
            f"breaker.ufw_ssh_port must be an integer between 1 and 65535 (got {ssh_port!r})."
        )

    notifications = cfg.get("notifications", {})
    if not isinstance(notifications, dict):
        errors.append("notifications must be an object.")
    else:
        notif_timeout = notifications.get("timeout_seconds", 15)
        if not _is_number(notif_timeout) or notif_timeout < 1:
            errors.append("notifications.timeout_seconds must be a number >= 1.")
        notif_retries = notifications.get("retries", 2)
        if not _is_int(notif_retries) or notif_retries < 0:
            errors.append("notifications.retries must be an integer >= 0.")

    interval = cfg.get("interval_seconds", 300)
    if not _is_number(interval) or interval < 1:
        errors.append("interval_seconds must be a number >= 1.")

    # --- File permission check for literal secrets on POSIX ---
    if config_path is not None and os.name == "posix":
        cpath = expand_path(config_path)
        try:
            if cpath.exists():
                st_mode = cpath.stat().st_mode
                if (st_mode & 0o077) and _has_literal_secrets(cfg):
                    warnings.append(
                        f"Config file {cpath} is group/world readable (mode {oct(st_mode & 0o777)}) "
                        "and contains literal secrets; run 'chmod 600' or use ${ENV_VAR} / env: / file: references."
                    )
        except OSError:
            pass

    return errors, warnings
