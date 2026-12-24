#!/usr/bin/env python3
import argparse
import datetime as dt
import hashlib
import hmac
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path


APP = "bill_breaker"
DEFAULT_CONFIG = {
    "egress": {
        "interfaces": [],
        "monthly_gib_cap": 100.0,
        "warn_percent": 80,
        "break_percent": 95
    },
    "ai": {
        "log_paths": [],
        "usage_urls": [],
        "daily_usd_cap": 20.0,
        "monthly_usd_cap": 200.0,
        "input_usd_per_1k_tokens": 0.0,
        "output_usd_per_1k_tokens": 0.0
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


def now():
    return dt.datetime.now(dt.timezone.utc)


def period():
    n = now()
    return n.strftime("%Y-%m"), n.strftime("%Y-%m-%d")


def expand(path):
    return Path(os.path.expanduser(path))


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return default


def save_json(path, value):
    path = expand(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def merge(a, b):
    if isinstance(a, dict) and isinstance(b, dict):
        return {k: merge(a.get(k), v) if k in a else v for k, v in b.items()} | {
            k: v for k, v in a.items() if k not in b
        }
    return b


def command_output(args):
    try:
        return subprocess.check_output(args, stderr=subprocess.DEVNULL, text=True)
    except (OSError, subprocess.SubprocessError):
        return ""


def vnstat_bytes(interfaces):
    raw = command_output(["vnstat", "--json"])
    if not raw:
        return None
    try:
        data = json.loads(raw)
        total = 0
        found = False
        for iface in data.get("interfaces", []):
            name = iface.get("name", "")
            if interfaces and name not in interfaces:
                continue
            found = True
            for month in iface.get("traffic", {}).get("monthly", []):
                date = month.get("date", {})
                if f"{date.get('year', 0):04d}-{date.get('month', 0):02d}" == period()[0]:
                    total += int(month.get("tx", 0) or 0)
        return total if found else None
    except (ValueError, TypeError, KeyError):
        return None


def proc_bytes(interfaces):
    try:
        lines = Path("/proc/net/dev").read_text().splitlines()
    except OSError:
        return 0
    total = 0
    for line in lines:
        if ":" not in line:
            continue
        name, values = line.split(":", 1)
        name = name.strip()
        if interfaces and name not in interfaces:
            continue
        try:
            total += int(values.split()[8])
        except (ValueError, IndexError):
            pass
    return total


def read_costs(paths, rates):
    daily = monthly = 0.0
    today = period()[1]
    this_month = period()[0]
    for path in paths:
        try:
            fh = open(expand(path), "r", encoding="utf-8")
        except OSError:
            continue
        with fh:
            for line in fh:
                try:
                    item = json.loads(line)
                    stamp = str(item.get("timestamp", item.get("time", "")))
                    date = stamp[:10]
                    month = stamp[:7]
                    cost = item.get("cost_usd", item.get("cost"))
                    if cost is None:
                        usage = item.get("usage", item)
                        inp = float(usage.get("input_tokens", usage.get("prompt_tokens", 0)) or 0)
                        out = float(usage.get("output_tokens", usage.get("completion_tokens", 0)) or 0)
                        cost = inp / 1000 * rates[0] + out / 1000 * rates[1]
                    cost = float(cost)
                    if date == today:
                        daily += cost
                    if month == this_month:
                        monthly += cost
                except (ValueError, TypeError, AttributeError):
                    continue
    return daily, monthly


def fetch_costs(urls):
    daily = monthly = 0.0
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.load(r)
            items = data if isinstance(data, list) else data.get("data", data.get("usage", []))
            if isinstance(items, dict):
                items = [items]
            for x in items or []:
                cost = float(x.get("cost_usd", x.get("cost", 0)) or 0)
                stamp = str(x.get("timestamp", x.get("date", "")))
                if stamp[:10] == period()[1]:
                    daily += cost
                if stamp[:7] == period()[0]:
                    monthly += cost
        except (OSError, ValueError, TypeError, urllib.error.URLError):
            continue
    return daily, monthly


def notify(cfg, message):
    n = cfg["notifications"]
    payload = json.dumps({"text": message, "message": message}).encode()
    targets = [n.get("webhook_url"), n.get("discord_webhook_url"), n.get("slack_webhook_url")]
    for url in filter(None, targets):
        try:
            headers = {"Content-Type": "application/json"}
            secret = n.get("webhook_secret", "")
            if secret:
                sig = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
                headers["X-Bill-Breaker-Signature"] = "sha256=" + sig
            req = urllib.request.Request(url, payload, headers=headers, method="POST")
            urllib.request.urlopen(req, timeout=15).close()
        except OSError:
            pass
    if n.get("telegram_bot_token") and n.get("telegram_chat_id"):
        url = "https://api.telegram.org/bot%s/sendMessage" % n["telegram_bot_token"]
        body = json.dumps({"chat_id": n["telegram_chat_id"], "text": message}).encode()
        try:
            urllib.request.urlopen(urllib.request.Request(url, body, {"Content-Type": "application/json"}), timeout=15).close()
        except OSError:
            pass


def breaker(cfg, dry, arm):
    b = cfg["breaker"]
    action = b.get("action", "none")
    if action == "none" or dry or not arm:
        return "not executed"
    if action == "disable-container":
        cmd = ["docker", "update", "--restart=no", b["container"]]
        subprocess.run(cmd, check=False)
        subprocess.run(["docker", "stop", b["container"]], check=False)
    elif action == "ufw-egress-drop":
        subprocess.run(["ufw", "default", "deny", "outgoing"], check=False)
    elif action == "poweroff":
        subprocess.run(["systemctl", "poweroff", "--delay=%ss" % int(b.get("poweroff_delay_seconds", 60))], check=False)
    elif action == "command" and b.get("command"):
        subprocess.run(shlex.split(b["command"]), check=False)
    else:
        return "invalid action"
    return "executed"


def check(cfg, state, args):
    month, day = period()
    ebytes = vnstat_bytes(cfg["egress"].get("interfaces", []))
    if ebytes is None:
        ebytes = proc_bytes(cfg["egress"].get("interfaces", []))
    gib = ebytes / (1024 ** 3)
    daily, monthly = read_costs(
        cfg["ai"].get("log_paths", []),
        (cfg["ai"].get("input_usd_per_1k_tokens", 0), cfg["ai"].get("output_usd_per_1k_tokens", 0))
    )
    edcap = float(cfg["egress"].get("monthly_gib_cap", 0))
    acd = float(cfg["ai"].get("daily_usd_cap", 0))
    acm = float(cfg["ai"].get("monthly_usd_cap", 0))
    ud, um = fetch_costs(cfg["ai"].get("usage_urls", []))
    daily += ud
    monthly += um
    metrics = {"egress_gib": gib, "ai_daily_usd": daily, "ai_monthly_usd": monthly}
    events = []
    checks = [
        ("egress_warn", gib, edcap * cfg["egress"].get("warn_percent", 80) / 100),
        ("egress_break", gib, edcap * cfg["egress"].get("break_percent", 95) / 100),
        ("ai_daily_break", daily, acd),
        ("ai_monthly_break", monthly, acm)
    ]
    for key, value, limit in checks:
        if limit > 0 and value >= limit and state.get(key) != month + ":" + day:
            events.append("%s threshold breached: %.2f / %.2f" % (key, value, limit))
            state[key] = month + ":" + day
    for event in events:
        notify(cfg, event)
    if any(x.startswith(("egress_break", "ai_daily_break", "ai_monthly_break")) for x in events):
        breaker(cfg, args.dry_run, args.arm_breaker)
    return metrics, events


def main():
    p = argparse.ArgumentParser(description="AI & Cloud Bill Circuit Breaker")
    p.add_argument("--config", default="~/.bill_breaker.json")
    p.add_argument("--init-config", action="store_true")
    p.add_argument("--check-once", action="store_true")
    p.add_argument("--status", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--arm-breaker", action="store_true")
    args = p.parse_args()
    path = expand(args.config)
    if args.init_config:
        if path.exists():
            raise SystemExit("config already exists: " + str(path))
        save_json(path, DEFAULT_CONFIG)
        print(str(path))
        return
    cfg = merge(DEFAULT_CONFIG, load_json(path, {}))
    state_path = expand(cfg["state_file"])
    state = load_json(state_path, {})
    if args.status:
        print(json.dumps(state, indent=2, sort_keys=True) if args.json else json.dumps(state, indent=2))
        return
    while True:
        metrics, events = check(cfg, state, args)
        save_json(state_path, state)
        result = {"time": now().isoformat(), "metrics": metrics, "events": events}
        print(json.dumps(result, sort_keys=True) if args.json else json.dumps(result, indent=2))
        sys.stdout.flush()
        if args.check_once:
            break
        time.sleep(max(1, int(cfg.get("interval_seconds", 300))))


if __name__ == "__main__":
    main()
