"""Multi-source AI API spend tracking: JSONL logs, custom usage URLs, and provider APIs."""

from __future__ import annotations

import datetime as dt
import glob
import gzip
import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import APP_NAME, __version__
from .config import current_period, expand_path, now_utc


# USD per 1,000 tokens for major 2025-2026 foundation models.
DEFAULT_MODEL_PRICING: dict[str, dict[str, float]] = {
    "gpt-4o": {"input": 0.0025, "output": 0.01, "cached_input": 0.00125},
    "gpt-4o-mini": {"input": 0.00015, "output": 0.0006, "cached_input": 0.000075},
    "gpt-4.1": {"input": 0.002, "output": 0.008, "cached_input": 0.0005},
    "gpt-4.1-mini": {"input": 0.0004, "output": 0.0016, "cached_input": 0.0001},
    "o3-mini": {"input": 0.0011, "output": 0.0044, "cached_input": 0.00055},
    "claude-3-7-sonnet": {"input": 0.003, "output": 0.015, "cached_input": 0.0003},
    "claude-sonnet-4": {"input": 0.003, "output": 0.015, "cached_input": 0.0003},
    "claude-haiku-3-5": {"input": 0.0008, "output": 0.004, "cached_input": 0.00008},
    "gemini-2.5-pro": {"input": 0.00125, "output": 0.01, "cached_input": 0.0003125},
    "gemini-2.5-flash": {"input": 0.00015, "output": 0.0006, "cached_input": 0.0000375},
    "deepseek-chat": {"input": 0.00027, "output": 0.0011, "cached_input": 0.00007},
    "deepseek-reasoner": {"input": 0.00055, "output": 0.00219, "cached_input": 0.00014},
}

_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2})-(\d{2})")
_MONTH_ONLY_RE = re.compile(r"^(\d{4}-\d{2})$")
_NUMERIC_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_GLOB_CHARS = frozenset("*?[")
_USER_AGENT = f"{APP_NAME}/{__version__}"


def _normalize_rates(rates: tuple[float, ...]) -> tuple[float, float, float]:
    r0 = float(rates[0]) if len(rates) > 0 else 0.0
    r1 = float(rates[1]) if len(rates) > 1 else 0.0
    r2 = float(rates[2]) if len(rates) > 2 else 0.0
    return (r0, r1, r2)


def _match_model_entry(
    model_norm: str,
    pricing_table: dict[str, dict[str, float]],
) -> dict[str, float] | None:
    if model_norm in pricing_table:
        return pricing_table[model_norm]

    best_key = ""
    best_entry: dict[str, float] | None = None
    for key, entry in pricing_table.items():
        if not key or not model_norm.startswith(key):
            continue
        if len(model_norm) > len(key) and model_norm[len(key)] not in ("-", ":", ".", "_", "@", "/"):
            continue
        if len(key) > len(best_key):
            best_key = key
            best_entry = entry
    return best_entry


def resolve_model_rates(
    model: str | None,
    default_rates: tuple[float, float, float],
    model_pricing: dict[str, Any] | None = None,
) -> tuple[float, float, float]:
    """Resolve ``(input, output, cached_input)`` USD-per-1K-token rates for *model*.

    Uses longest-prefix matching against :data:`DEFAULT_MODEL_PRICING` overlaid
    with any user-provided *model_pricing* overrides. Also handles provider-prefixed
    names such as ``openai/gpt-4o-mini``.
    """
    defaults = _normalize_rates(default_rates)
    if not model or not isinstance(model, str):
        return defaults

    merged: dict[str, dict[str, float]] = {
        k.lower(): dict(v) for k, v in DEFAULT_MODEL_PRICING.items()
    }
    if isinstance(model_pricing, dict):
        for k, v in model_pricing.items():
            if isinstance(k, str) and isinstance(v, dict):
                norm_k = k.strip().lower()
                base = merged.get(
                    norm_k,
                    {"input": defaults[0], "output": defaults[1], "cached_input": defaults[2]},
                )
                merged[norm_k] = {
                    "input": float(v["input"]) if v.get("input") is not None else float(base["input"]),
                    "output": float(v["output"]) if v.get("output") is not None else float(base["output"]),
                    "cached_input": (
                        float(v["cached_input"])
                        if v.get("cached_input") is not None
                        else float(base["cached_input"])
                    ),
                }

    model_norm = model.strip().lower()
    entry = _match_model_entry(model_norm, merged)
    if entry is None and "/" in model_norm:
        entry = _match_model_entry(model_norm.split("/", 1)[1], merged)

    if entry is None:
        return defaults

    return (
        float(entry.get("input", defaults[0]) or 0.0),
        float(entry.get("output", defaults[1]) or 0.0),
        float(entry.get("cached_input", defaults[2]) or 0.0),
    )


def _parse_timestamp(value: Any) -> tuple[str, str] | None:
    """Parse an ISO 8601 string or Unix epoch timestamp into ``(YYYY-MM, YYYY-MM-DD)`` UTC."""
    if value is None or isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            d = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc)
            return d.strftime("%Y-%m"), d.strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            return None

    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        if _NUMERIC_RE.match(s):
            return _parse_timestamp(float(s))

        iso_candidate = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
        try:
            parsed = dt.datetime.fromisoformat(iso_candidate)
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(dt.timezone.utc)
            return parsed.strftime("%Y-%m"), parsed.strftime("%Y-%m-%d")
        except ValueError:
            pass

        date_match = _DATE_PREFIX_RE.match(s)
        if date_match:
            return date_match.group(1), f"{date_match.group(1)}-{date_match.group(2)}"
        month_match = _MONTH_ONLY_RE.match(s)
        if month_match:
            return month_match.group(1), ""

    return None


def _extract_cached_tokens(usage: dict[str, Any]) -> float:
    for key in ("cached_tokens", "cache_read_input_tokens"):
        val = usage.get(key)
        if val is not None:
            try:
                return max(0.0, float(val))
            except (ValueError, TypeError):
                pass
    for details_key in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(details_key)
        if isinstance(details, dict) and details.get("cached_tokens") is not None:
            try:
                return max(0.0, float(details["cached_tokens"]))
            except (ValueError, TypeError):
                pass
    return 0.0


def _expand_log_files(paths: list[str]) -> list[Path]:
    files: list[Path] = []
    seen: set[str] = set()
    for raw_path in paths:
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        expanded = str(expand_path(raw_path.strip()))
        if any(ch in expanded for ch in _GLOB_CHARS):
            matches = sorted(glob.glob(expanded))
        else:
            p = Path(expanded)
            matches = [str(p)] if p.exists() else []
        for match in matches:
            p_match = Path(match)
            if match not in seen and p_match.is_file():
                seen.add(match)
                files.append(p_match)
    return files


def read_jsonl_costs(
    paths: list[str],
    default_rates: tuple[float, float, float],
    model_pricing: dict[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Read local ``.jsonl`` and ``.jsonl.gz`` AI usage logs and aggregate spend."""
    this_month, today = current_period(now)
    rates = _normalize_rates(default_rates)

    daily_usd = 0.0
    monthly_usd = 0.0
    by_model: dict[str, float] = {}
    records_parsed = 0
    errors: list[str] = []

    for file_path in _expand_log_files(paths):
        is_gz = file_path.name.endswith(".gz")
        try:
            opener = (
                gzip.open(file_path, "rt", encoding="utf-8", errors="replace")
                if is_gz
                else open(file_path, "r", encoding="utf-8", errors="replace")
            )
            with opener as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        item = json.loads(stripped)
                    except ValueError:
                        continue
                    if not isinstance(item, dict):
                        continue

                    raw_ts = (
                        item.get("timestamp")
                        if item.get("timestamp") is not None
                        else item.get("time")
                        if item.get("time") is not None
                        else item.get("created_at")
                        if item.get("created_at") is not None
                        else item.get("date")
                    )
                    parsed_ts = _parse_timestamp(raw_ts)
                    if parsed_ts is None:
                        continue
                    rec_month, rec_day = parsed_ts

                    usage = item.get("usage") if isinstance(item.get("usage"), dict) else item
                    model = item.get("model") or (
                        usage.get("model") if isinstance(usage, dict) else None
                    )
                    model_str = str(model).strip() if isinstance(model, str) and model.strip() else None

                    raw_cost = (
                        item.get("cost_usd")
                        if item.get("cost_usd") is not None
                        else item.get("cost")
                    )
                    try:
                        if raw_cost is not None:
                            cost_val = float(raw_cost)
                        else:
                            inp = max(
                                0.0,
                                float(usage.get("input_tokens", usage.get("prompt_tokens", 0)) or 0),
                            )
                            out = max(
                                0.0,
                                float(
                                    usage.get("output_tokens", usage.get("completion_tokens", 0)) or 0
                                ),
                            )
                            cached = _extract_cached_tokens(usage)
                            uncached_inp = max(0.0, inp - cached)
                            in_rate, out_rate, cached_rate = resolve_model_rates(
                                model_str, rates, model_pricing
                            )
                            cost_val = (
                                (uncached_inp / 1000.0) * in_rate
                                + (cached / 1000.0) * cached_rate
                                + (out / 1000.0) * out_rate
                            )
                        if not math.isfinite(cost_val):
                            continue
                    except (ValueError, TypeError):
                        continue

                    records_parsed += 1
                    if rec_day == today:
                        daily_usd += cost_val
                    if rec_month == this_month:
                        monthly_usd += cost_val
                        model_key = model_str or "unknown"
                        by_model[model_key] = by_model.get(model_key, 0.0) + cost_val
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            errors.append(f"Failed reading log file {file_path}: {exc}")

    return {
        "daily_usd": daily_usd,
        "monthly_usd": monthly_usd,
        "by_model": by_model,
        "records_parsed": records_parsed,
        "errors": errors,
    }


def _sanitize_url_for_log(url: str) -> str:
    """Strip credentials, query parameters, and fragments from a URL for safe error logging."""
    try:
        parsed = urllib.parse.urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return "<invalid-url>"
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parsed.port}" if parsed.port else host
        return f"{parsed.scheme}://{netloc}{parsed.path}"
    except ValueError:
        return "<invalid-url>"


def _redact_error(text: str, secrets: tuple[str, ...]) -> str:
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def _finite_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val if val is not None else default)
        return f if math.isfinite(f) else default
    except (ValueError, TypeError):
        return default


def _http_get_json(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 15,
) -> Any:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("invalid or unsupported URL scheme (only http/https allowed)")
    req_headers: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _extract_generic_usage(
    data: Any,
    this_month: str,
    today: str,
) -> tuple[float, float]:
    """Extract ``(daily_usd, monthly_usd)`` from a summary object or record list."""
    if isinstance(data, dict):
        summary_keys = ("daily_usd", "monthly_usd", "today_usd", "month_usd")
        if any(k in data for k in summary_keys):
            daily = _finite_float(data.get("daily_usd", data.get("today_usd", 0.0)))
            monthly = _finite_float(data.get("monthly_usd", data.get("month_usd", daily)))
            return daily, monthly
        inner = data.get("data")
        if isinstance(inner, dict) and any(k in inner for k in summary_keys):
            daily = _finite_float(inner.get("daily_usd", inner.get("today_usd", 0.0)))
            monthly = _finite_float(inner.get("monthly_usd", inner.get("month_usd", daily)))
            return daily, monthly
        items = data.get("data", data.get("usage", data.get("items", [])))
    elif isinstance(data, list):
        items = data
    else:
        return 0.0, 0.0

    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return 0.0, 0.0

    daily = 0.0
    monthly = 0.0
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_cost = (
            item.get("cost_usd")
            if item.get("cost_usd") is not None
            else item.get("cost")
            if item.get("cost") is not None
            else item.get("amount", 0.0)
        )
        try:
            cost_val = float(raw_cost or 0.0)
            if not math.isfinite(cost_val):
                continue
        except (ValueError, TypeError):
            continue
        raw_ts = (
            item.get("timestamp")
            if item.get("timestamp") is not None
            else item.get("date")
            if item.get("date") is not None
            else item.get("time")
            if item.get("time") is not None
            else item.get("created_at")
        )
        parsed_ts = _parse_timestamp(raw_ts)
        if parsed_ts is None:
            continue
        rec_month, rec_day = parsed_ts
        if rec_day == today:
            daily += cost_val
        if rec_month == this_month:
            monthly += cost_val
    return daily, monthly


def fetch_usage_url_costs(
    usage_urls: list[Any],
    now: dt.datetime | None = None,
    timeout: int = 15,
) -> dict[str, Any]:
    """Fetch AI spend from generic HTTP JSON usage endpoints."""
    this_month, today = current_period(now)
    daily_usd = 0.0
    monthly_usd = 0.0
    errors: list[str] = []

    for entry in usage_urls:
        headers: dict[str, str] = {}
        bearer = ""
        if isinstance(entry, str):
            url = entry.strip()
        elif isinstance(entry, dict):
            url = str(entry.get("url", "") or "").strip()
            raw_headers = entry.get("headers")
            if isinstance(raw_headers, dict):
                headers = {str(k): str(v) for k, v in raw_headers.items() if v is not None}
            bearer = str(
                entry.get("bearer_token") or entry.get("token") or entry.get("api_key") or ""
            ).strip()
            if bearer and "authorization" not in {k.lower() for k in headers}:
                headers["Authorization"] = f"Bearer {bearer}"
        else:
            continue

        if not url:
            continue

        secrets_to_redact = tuple(
            s
            for s in (
                url if ("?" in url or "@" in url) else "",
                bearer,
                *headers.values(),
            )
            if s
        )
        try:
            data = _http_get_json(url, headers=headers, timeout=timeout)
            d_usd, m_usd = _extract_generic_usage(data, this_month, today)
            daily_usd += d_usd
            monthly_usd += m_usd
        except (OSError, urllib.error.URLError, ValueError, TypeError) as exc:
            safe_url = _sanitize_url_for_log(url)
            safe_exc = _redact_error(str(exc), secrets_to_redact)
            errors.append(f"usage_url {safe_url}: {safe_exc}")

    return {
        "daily_usd": daily_usd,
        "monthly_usd": monthly_usd,
        "errors": errors,
    }


def _parse_openai_costs(
    payload: Any,
    this_month: str,
    today: str,
) -> tuple[float, float]:
    daily = 0.0
    monthly = 0.0
    if not isinstance(payload, dict):
        return daily, monthly
    for bucket in payload.get("data") or []:
        if not isinstance(bucket, dict):
            continue
        parsed_ts = _parse_timestamp(bucket.get("start_time"))
        if parsed_ts is None:
            continue
        b_month, b_day = parsed_ts
        bucket_total = 0.0
        for result in bucket.get("results") or []:
            if not isinstance(result, dict):
                continue
            amount = result.get("amount")
            if isinstance(amount, dict):
                val = amount.get("value", 0.0)
            else:
                val = amount
            try:
                num = float(val or 0.0)
                if math.isfinite(num):
                    bucket_total += num
            except (ValueError, TypeError):
                continue
        if b_month == this_month:
            monthly += bucket_total
        if b_day == today:
            daily += bucket_total
    return daily, monthly


def _parse_anthropic_costs(
    payload: Any,
    this_month: str,
    today: str,
    default_unit: str = "usd",
) -> tuple[float, float]:
    daily = 0.0
    monthly = 0.0
    if not isinstance(payload, dict):
        return daily, monthly
    for bucket in payload.get("data") or []:
        if not isinstance(bucket, dict):
            continue
        raw_ts = (
            bucket.get("starting_at")
            if bucket.get("starting_at") is not None
            else bucket.get("start_time")
            if bucket.get("start_time") is not None
            else bucket.get("date")
        )
        parsed_ts = _parse_timestamp(raw_ts)
        if parsed_ts is None:
            continue
        b_month, b_day = parsed_ts
        bucket_total = 0.0
        for result in bucket.get("results") or []:
            if not isinstance(result, dict):
                continue
            if result.get("amount_usd") is not None:
                try:
                    num = float(result["amount_usd"])
                    if math.isfinite(num):
                        bucket_total += num
                except (ValueError, TypeError):
                    pass
                continue
            raw_amt = result.get("amount", 0.0)
            if isinstance(raw_amt, dict):
                raw_amt = raw_amt.get("value", 0.0)
            try:
                val = float(raw_amt or 0.0)
                if not math.isfinite(val):
                    continue
            except (ValueError, TypeError):
                continue
            unit = str(result.get("unit", default_unit) or default_unit).lower()
            if unit == "cents":
                val /= 100.0
            bucket_total += val
        if b_month == this_month:
            monthly += bucket_total
        if b_day == today:
            daily += bucket_total
    return daily, monthly


def fetch_provider_costs(
    providers: list[dict[str, Any]],
    now: dt.datetime | None = None,
    timeout: int = 15,
) -> dict[str, Any]:
    """Query configured AI provider billing/cost APIs (OpenAI, OpenRouter, Anthropic, Prism/generic)."""
    now_dt = now if now is not None else now_utc()
    if now_dt.tzinfo is not None:
        now_dt = now_dt.astimezone(dt.timezone.utc)
    this_month, today = current_period(now_dt)

    month_start = dt.datetime(now_dt.year, now_dt.month, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    month_start_ts = int(month_start.timestamp())
    month_start_iso = month_start.strftime("%Y-%m-%dT%H:%M:%SZ")

    total_daily = 0.0
    total_monthly = 0.0
    by_provider: dict[str, dict[str, float]] = {}
    errors: list[str] = []

    for provider in providers:
        if not isinstance(provider, dict):
            continue
        if provider.get("enabled", True) is False:
            continue

        ptype = str(provider.get("type", provider.get("provider", "")) or "").strip().lower()
        pname = str(provider.get("name", ptype or "unknown") or "unknown").strip()
        api_key = str(
            provider.get("api_key")
            or provider.get("bearer_token")
            or provider.get("token")
            or ""
        ).strip()
        raw_headers = provider.get("headers")
        custom_headers: dict[str, str] = (
            {str(k): str(v) for k, v in raw_headers.items() if v is not None}
            if isinstance(raw_headers, dict)
            else {}
        )
        secrets_to_redact = tuple(s for s in (api_key, *custom_headers.values()) if s)

        if ptype in ("openai", "openrouter", "anthropic") and not api_key:
            errors.append(f"provider '{pname}' ({ptype}): missing api_key")
            continue

        try:
            if ptype == "openai":
                base_url = str(provider.get("base_url") or "https://api.openai.com").rstrip("/")
                url = (
                    f"{base_url}/v1/organization/costs"
                    f"?start_time={month_start_ts}&bucket_width=1d&limit=31"
                )
                headers = {"Authorization": f"Bearer {api_key}", **custom_headers}
                payload = _http_get_json(url, headers=headers, timeout=timeout)
                p_daily, p_monthly = _parse_openai_costs(payload, this_month, today)

            elif ptype == "openrouter":
                base_url = str(provider.get("base_url") or "https://openrouter.ai").rstrip("/")
                url = f"{base_url}/api/v1/key"
                headers = {"Authorization": f"Bearer {api_key}", **custom_headers}
                payload = _http_get_json(url, headers=headers, timeout=timeout)
                info = payload.get("data", payload) if isinstance(payload, dict) else {}
                if not isinstance(info, dict):
                    info = {}
                p_daily = _finite_float(info.get("usage_daily", 0.0))
                p_monthly = _finite_float(info.get("usage_monthly", info.get("usage", 0.0)))

            elif ptype == "anthropic":
                base_url = str(provider.get("base_url") or "https://api.anthropic.com").rstrip("/")
                encoded_start = urllib.parse.quote(month_start_iso, safe="")
                url = (
                    f"{base_url}/v1/organizations/cost_report"
                    f"?starting_at={encoded_start}&bucket_width=1d"
                )
                headers = {
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    **custom_headers,
                }
                payload = _http_get_json(url, headers=headers, timeout=timeout)
                amount_unit = str(provider.get("amount_unit", "usd") or "usd").lower()
                p_daily, p_monthly = _parse_anthropic_costs(
                    payload, this_month, today, default_unit=amount_unit
                )

            elif ptype in ("prism", "generic"):
                url = str(provider.get("url") or provider.get("base_url") or "").strip()
                if not url:
                    errors.append(f"provider '{pname}' ({ptype}): missing url")
                    continue
                headers = dict(custom_headers)
                if api_key and "authorization" not in {k.lower() for k in headers}:
                    headers["Authorization"] = f"Bearer {api_key}"
                payload = _http_get_json(url, headers=headers, timeout=timeout)
                p_daily, p_monthly = _extract_generic_usage(payload, this_month, today)

            else:
                errors.append(f"provider '{pname}': unsupported provider type {ptype!r}")
                continue

            by_provider[pname] = {
                "daily_usd": p_daily,
                "monthly_usd": p_monthly,
            }
            total_daily += p_daily
            total_monthly += p_monthly
        except (OSError, urllib.error.URLError, ValueError, TypeError) as exc:
            safe_exc = _redact_error(str(exc), secrets_to_redact)
            errors.append(f"provider '{pname}' ({ptype}): {safe_exc}")

    return {
        "daily_usd": total_daily,
        "monthly_usd": total_monthly,
        "by_provider": by_provider,
        "errors": errors,
    }


def collect_ai_costs(
    cfg: dict[str, Any],
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Collect and combine AI costs across JSONL logs, usage URLs, and provider APIs."""
    ai_cfg = cfg.get("ai") if isinstance(cfg.get("ai"), dict) else {}
    notif_cfg = cfg.get("notifications") if isinstance(cfg.get("notifications"), dict) else {}
    try:
        timeout = max(1, int(notif_cfg.get("timeout_seconds", 15) or 15))
    except (ValueError, TypeError):
        timeout = 15

    default_rates = (
        float(ai_cfg.get("input_usd_per_1k_tokens", 0.0) or 0.0),
        float(ai_cfg.get("output_usd_per_1k_tokens", 0.0) or 0.0),
        float(ai_cfg.get("cached_input_usd_per_1k_tokens", 0.0) or 0.0),
    )
    model_pricing = ai_cfg.get("model_pricing") if isinstance(ai_cfg.get("model_pricing"), dict) else {}

    jsonl_res = read_jsonl_costs(
        list(ai_cfg.get("log_paths") or []),
        default_rates,
        model_pricing=model_pricing,
        now=now,
    )
    url_res = fetch_usage_url_costs(
        list(ai_cfg.get("usage_urls") or []),
        now=now,
        timeout=timeout,
    )
    prov_res = fetch_provider_costs(
        list(ai_cfg.get("providers") or []),
        now=now,
        timeout=timeout,
    )

    daily_usd = jsonl_res["daily_usd"] + url_res["daily_usd"] + prov_res["daily_usd"]
    monthly_usd = jsonl_res["monthly_usd"] + url_res["monthly_usd"] + prov_res["monthly_usd"]

    daily_cap_usd = float(ai_cfg.get("daily_usd_cap", 0.0) or 0.0)
    monthly_cap_usd = float(ai_cfg.get("monthly_usd_cap", 0.0) or 0.0)

    daily_percent = (daily_usd / daily_cap_usd * 100.0) if daily_cap_usd > 0 else 0.0
    monthly_percent = (monthly_usd / monthly_cap_usd * 100.0) if monthly_cap_usd > 0 else 0.0

    errors = [*jsonl_res["errors"], *url_res["errors"], *prov_res["errors"]]

    return {
        "daily_usd": daily_usd,
        "monthly_usd": monthly_usd,
        "daily_cap_usd": daily_cap_usd,
        "monthly_cap_usd": monthly_cap_usd,
        "daily_percent": daily_percent,
        "monthly_percent": monthly_percent,
        "by_model": jsonl_res["by_model"],
        "by_provider": prov_res["by_provider"],
        "errors": errors,
    }
