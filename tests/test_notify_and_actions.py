"""Tests for multi-channel notifications, HMAC signing/verification, and breaker actions."""

from __future__ import annotations

import io
import json
import subprocess
import unittest
import urllib.error
from unittest import mock

from bill_breaker_pkg import actions, config, notify


SAMPLE_EVENT = {
    "key": "egress_break",
    "severity": "break",
    "title": "Egress <limit> & breaker",
    "message": "Usage exceeded 95% on <prod-node> & triggered breaker",
    "hostname": "prod-node-1",
    "timestamp": "2026-12-26T08:00:00+00:00",
    "metrics": {
        "egress_gib": 195.5,
        "egress_percent": 97.75,
        "ai_daily_usd": 12.34,
    },
    "breaker_result": {
        "status": "executed",
        "armed": True,
        "dry_run": False,
        "results": [{"action": "systemd-stop", "ok": True}],
    },
}


class TestWebhookSigningAndVerification(unittest.TestCase):
    def test_v2_and_legacy_signing_and_verification_paths(self):
        payload = b'{"event":"egress_break","value":195.5}'
        secret = "unit-test-hmac-secret"
        ts = 1735200000

        headers = notify.build_webhook_headers(payload, secret, timestamp=ts)
        self.assertEqual(headers["X-Bill-Breaker-Timestamp"], str(ts))
        sig_legacy = headers["X-Bill-Breaker-Signature"]
        sig_v2 = headers["X-Bill-Breaker-Signature-V2"]
        self.assertTrue(sig_legacy.startswith("sha256="))
        self.assertTrue(sig_v2.startswith(f"t={ts},v1="))

        # Valid V2 within window
        self.assertTrue(
            notify.verify_webhook_signature(
                payload, secret, signature_v2=sig_v2, max_age_seconds=300, now_ts=ts + 120
            )
        )
        # Replay rejection (past & future outside window)
        self.assertFalse(
            notify.verify_webhook_signature(
                payload, secret, signature_v2=sig_v2, max_age_seconds=300, now_ts=ts + 301
            )
        )
        self.assertFalse(
            notify.verify_webhook_signature(
                payload, secret, signature_v2=sig_v2, max_age_seconds=300, now_ts=ts - 301
            )
        )
        # Downgrade rejection: expired/invalid V2 MUST NOT fall back to valid legacy!
        self.assertFalse(
            notify.verify_webhook_signature(
                payload,
                secret,
                signature_v2=sig_v2,
                signature_legacy=sig_legacy,
                max_age_seconds=300,
                now_ts=ts + 500,
            )
        )
        self.assertFalse(
            notify.verify_webhook_signature(
                payload,
                secret,
                signature_v2="t=1735200000,v1=deadbeef",
                signature_legacy=sig_legacy,
                max_age_seconds=300,
                now_ts=ts,
            )
        )
        # Tampered payload rejection
        self.assertFalse(
            notify.verify_webhook_signature(
                payload + b" ", secret, signature_v2=sig_v2, max_age_seconds=300, now_ts=ts
            )
        )
        self.assertFalse(
            notify.verify_webhook_signature(payload + b" ", secret, signature_legacy=sig_legacy)
        )
        # Duplicate timestamp rejection
        self.assertFalse(
            notify.verify_webhook_signature(
                payload, secret, signature_v2=f"t={ts},{sig_v2}", max_age_seconds=300, now_ts=ts
            )
        )
        # Valid legacy fallback when V2 is absent
        self.assertTrue(
            notify.verify_webhook_signature(payload, secret, signature_legacy=sig_legacy)
        )
        # Missing secret / missing sig
        self.assertFalse(notify.verify_webhook_signature(payload, "", signature_v2=sig_v2, now_ts=ts))
        self.assertFalse(notify.verify_webhook_signature(payload, secret))


class TestNotificationFormattersAndDelivery(unittest.TestCase):
    def test_discord_slack_and_telegram_formatters(self):
        # Discord
        discord_payload = notify.format_discord_payload(SAMPLE_EVENT)
        self.assertIn("embeds", discord_payload)
        embed = discord_payload["embeds"][0]
        self.assertEqual(embed["color"], notify.DISCORD_COLORS["break"])
        self.assertEqual(embed["footer"]["text"], notify.USER_AGENT)
        self.assertEqual(embed["timestamp"], "2026-12-26T08:00:00+00:00")
        field_names = [f["name"] for f in embed["fields"]]
        self.assertIn("Host", field_names)
        self.assertIn("Breaker", field_names)

        # Slack Block Kit + mrkdwn escaping
        slack_payload = notify.format_slack_payload(SAMPLE_EVENT)
        self.assertIn("text", slack_payload)
        self.assertIn("blocks", slack_payload)
        self.assertEqual(slack_payload["blocks"][0]["type"], "header")
        msg_block = slack_payload["blocks"][1]["text"]["text"]
        self.assertIn("&lt;prod-node&gt;", msg_block)
        self.assertIn("&amp;", msg_block)

        # Telegram HTML escaping
        tg_html = notify.format_telegram_html(SAMPLE_EVENT)
        self.assertIn("&lt;limit&gt;", tg_html)
        self.assertIn("&lt;prod-node&gt;", tg_html)
        self.assertIn("&amp;", tg_html)
        self.assertNotIn("<limit>", tg_html)
        self.assertNotIn("<prod-node>", tg_html)

    def test_send_notifications_all_channels_and_ntfy_headers(self):
        cfg = config.deep_merge(
            config.DEFAULT_CONFIG,
            {
                "notifications": {
                    "webhook_url": "https://hooks.example.invalid/events",
                    "webhook_secret": "wh-secret-123",
                    "discord_webhook_url": "https://discord.example.invalid/api/webhooks/1/tok",
                    "slack_webhook_url": "https://hooks.slack.example.invalid/services/T/B/X",
                    "telegram_bot_token": "12345:tg-secret-token",
                    "telegram_chat_id": "99999",
                    "ntfy_url": "https://ntfy.example.invalid/alerts",
                    "ntfy_token": "tk_ntfy_secret",
                    "retries": 1,
                }
            },
        )
        sent = []

        def fake_urlopen(req, timeout=15):
            sent.append((req.full_url, {k.lower(): v for k, v in req.header_items()}, req.data))
            resp = mock.MagicMock()
            resp.status = 200
            resp.read.return_value = b'{"ok": true}'
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        with mock.patch.object(notify.urllib.request, "urlopen", side_effect=fake_urlopen):
            results = notify.send_notifications(cfg, SAMPLE_EVENT, dry_run=False)

        self.assertEqual(len(results), 5)
        self.assertTrue(all(r["ok"] and not r["dry_run"] for r in results))
        self.assertEqual([r["channel"] for r in results], ["webhook", "discord", "slack", "telegram", "ntfy"])

        # Verify ntfy Bearer header, Priority, Tags
        ntfy_url, ntfy_hdrs, _ = sent[4]
        self.assertEqual(ntfy_url, "https://ntfy.example.invalid/alerts")
        self.assertEqual(ntfy_hdrs["authorization"], "Bearer tk_ntfy_secret")
        self.assertEqual(ntfy_hdrs["priority"], "urgent")
        self.assertIn("rotating_light", ntfy_hdrs["tags"])

        # Verify Telegram JSON body
        tg_url, _, tg_body = sent[3]
        self.assertIn("/bot12345:tg-secret-token/sendMessage", tg_url)
        tg_json = json.loads(tg_body.decode("utf-8"))
        self.assertEqual(tg_json["parse_mode"], "HTML")
        self.assertEqual(tg_json["chat_id"], "99999")

    def test_retry_on_502_vs_no_retry_on_400_and_secret_redaction(self):
        # 502 retries and succeeds on 2nd attempt
        cfg_502 = config.deep_merge(
            config.DEFAULT_CONFIG,
            {"notifications": {"webhook_url": "https://hooks.example.invalid/retry", "retries": 2}},
        )
        attempts = {"n": 0}

        def flake_502(req, timeout=15):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"upstream down"))
            resp = mock.MagicMock()
            resp.status = 200
            resp.read.return_value = b"ok"
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        with mock.patch.object(notify.urllib.request, "urlopen", side_effect=flake_502), \
             mock.patch.object(notify.time, "sleep") as mock_sleep:
            res = notify.send_notifications(cfg_502, SAMPLE_EVENT, dry_run=False)
        self.assertEqual(attempts["n"], 2)
        self.assertTrue(res[0]["ok"])
        mock_sleep.assert_called_once()

        # 400 NEVER retries AND redacts secrets in error string
        cfg_400 = config.deep_merge(
            config.DEFAULT_CONFIG,
            {
                "notifications": {
                    "telegram_bot_token": "SECRET_BOT_TOK_987",
                    "telegram_chat_id": "123",
                    "discord_webhook_url": "https://discord.example.invalid/api/webhooks/1/SECRET_DISCORD_TOK",
                    "retries": 3,
                }
            },
        )
        calls_400 = {"n": 0}

        def fail_400(req, timeout=15):
            calls_400["n"] += 1
            body = f"bad request for {req.full_url}".encode("utf-8")
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(body))

        with mock.patch.object(notify.urllib.request, "urlopen", side_effect=fail_400), \
             mock.patch.object(notify.time, "sleep") as mock_sleep:
            res400 = notify.send_notifications(cfg_400, SAMPLE_EVENT, dry_run=False)

        # Exactly 1 attempt per channel (2 channels -> 2 calls, 0 retries, 0 sleeps)
        self.assertEqual(calls_400["n"], 2)
        mock_sleep.assert_not_called()
        for item in res400:
            self.assertFalse(item["ok"])
            self.assertEqual(item["status"], 400)
            self.assertNotIn("SECRET_BOT_TOK_987", item["error"])
            self.assertNotIn("SECRET_DISCORD_TOK", item["error"])

    def test_telegram_ok_false_body_and_dry_run_zero_io(self):
        cfg = config.deep_merge(
            config.DEFAULT_CONFIG,
            {
                "notifications": {
                    "telegram_bot_token": "BOT_SECRET_XYZ",
                    "telegram_chat_id": "555",
                    "ntfy_url": "https://ntfy.example.invalid/topic",
                }
            },
        )

        # Dry run performs ZERO urlopen calls
        with mock.patch.object(notify.urllib.request, "urlopen") as mock_open:
            dry_res = notify.send_notifications(cfg, SAMPLE_EVENT, dry_run=True)
            mock_open.assert_not_called()
        self.assertEqual(len(dry_res), 2)
        self.assertTrue(all(r["ok"] and r["dry_run"] for r in dry_res))

        # Telegram returning HTTP 200 with ok=false must report ok=False and redact token
        def tg_ok_false(req, timeout=15):
            resp = mock.MagicMock()
            resp.status = 200
            resp.read.return_value = b'{"ok": false, "description": "Forbidden for BOT_SECRET_XYZ"}'
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        cfg_tg_only = config.deep_merge(
            config.DEFAULT_CONFIG,
            {"notifications": {"telegram_bot_token": "BOT_SECRET_XYZ", "telegram_chat_id": "555"}},
        )
        with mock.patch.object(notify.urllib.request, "urlopen", side_effect=tg_ok_false):
            tg_res = notify.send_notifications(cfg_tg_only, SAMPLE_EVENT, dry_run=False)
        self.assertFalse(tg_res[0]["ok"])
        self.assertNotIn("BOT_SECRET_XYZ", tg_res[0]["error"])
        self.assertIn("***", tg_res[0]["error"])


class TestBreakerActions(unittest.TestCase):
    def test_plan_none_disable_container_and_systemd_stop(self):
        self.assertEqual(actions.plan_breaker_actions(config.DEFAULT_CONFIG), [])

        # Single + multi container deduplication
        cfg_docker = config.deep_merge(
            config.DEFAULT_CONFIG,
            {
                "breaker": {
                    "action": "disable-container",
                    "container": "app-b",
                    "containers": ["app-a", "app-b"],
                }
            },
        )
        steps = actions.plan_breaker_actions(cfg_docker)
        self.assertEqual(
            [s["argv"] for s in steps],
            [
                ["docker", "update", "--restart=no", "app-a"],
                ["docker", "stop", "app-a"],
                ["docker", "update", "--restart=no", "app-b"],
                ["docker", "stop", "app-b"],
            ],
        )

        # systemd-stop
        cfg_sysd = config.deep_merge(
            config.DEFAULT_CONFIG,
            {"breaker": {"action": "systemd-stop", "systemd_units": ["sing-box", "nginx"]}},
        )
        self.assertEqual(
            [s["argv"] for s in actions.plan_breaker_actions(cfg_sysd)],
            [["systemctl", "stop", "sing-box"], ["systemctl", "stop", "nginx"]],
        )

    def test_plan_ufw_egress_drop_and_poweroff_and_command_and_pipeline(self):
        # UFW preserving SSH + specific destination
        cfg_ufw_dest = config.deep_merge(
            config.DEFAULT_CONFIG,
            {
                "breaker": {
                    "action": "ufw-egress-drop",
                    "ufw_preserve_ssh": True,
                    "ufw_ssh_port": 2222,
                    "ufw_destination": "203.0.113.0/24",
                }
            },
        )
        self.assertEqual(
            [s["argv"] for s in actions.plan_breaker_actions(cfg_ufw_dest)],
            [["ufw", "allow", "2222/tcp"], ["ufw", "deny", "out", "to", "203.0.113.0/24"]],
        )

        # UFW default any without SSH preservation
        cfg_ufw_any = config.deep_merge(
            config.DEFAULT_CONFIG,
            {
                "breaker": {
                    "action": "ufw-egress-drop",
                    "ufw_preserve_ssh": False,
                    "ufw_destination": "any",
                }
            },
        )
        ufw_steps = actions.plan_breaker_actions(cfg_ufw_any)
        self.assertEqual([s["argv"] for s in ufw_steps], [["ufw", "default", "deny", "outgoing"]])
        self.assertIn("SSH lockout", ufw_steps[0]["warning"])

        # Poweroff with delay (90s -> +2 min) vs immediate (0 -> systemctl poweroff)
        cfg_po_delay = config.deep_merge(
            config.DEFAULT_CONFIG,
            {"breaker": {"action": "poweroff", "poweroff_delay_seconds": 90}},
        )
        self.assertEqual(
            actions.plan_breaker_actions(cfg_po_delay)[0]["argv"],
            ["shutdown", "-h", "+2", "ai-bill-breaker threshold breached"],
        )

        cfg_po_now = config.deep_merge(
            config.DEFAULT_CONFIG,
            {"breaker": {"action": "poweroff", "poweroff_delay_seconds": 0}},
        )
        self.assertEqual(
            actions.plan_breaker_actions(cfg_po_now)[0]["argv"],
            ["systemctl", "poweroff"],
        )

        # Multi-action pipeline
        cfg_pipe = config.deep_merge(
            config.DEFAULT_CONFIG,
            {
                "breaker": {
                    "action": "none",
                    "actions": ["systemd-stop", "disable-container", "command"],
                    "systemd_units": ["sing-box"],
                    "containers": ["ai-gateway"],
                    "command": "/usr/local/bin/freeze-keys --reason 'cap hit'",
                }
            },
        )
        self.assertEqual(
            [s["argv"] for s in actions.plan_breaker_actions(cfg_pipe)],
            [
                ["systemctl", "stop", "sing-box"],
                ["docker", "update", "--restart=no", "ai-gateway"],
                ["docker", "stop", "ai-gateway"],
                ["/usr/local/bin/freeze-keys", "--reason", "cap hit"],
            ],
        )

    def test_execute_breaker_safety_gates_timeout_and_partial_failure(self):
        cfg = config.deep_merge(
            config.DEFAULT_CONFIG,
            {
                "breaker": {
                    "action": "command",
                    "command": "/bin/true --flag",
                    "command_timeout_seconds": 7,
                }
            },
        )

        # Safety gates: dry_run and not-armed NEVER invoke subprocess.run
        with mock.patch.object(actions.subprocess, "run") as mock_run:
            r_dry = actions.execute_breaker(cfg, dry_run=True, arm=True)
            r_disarmed = actions.execute_breaker(cfg, dry_run=False, arm=False)
            mock_run.assert_not_called()
        self.assertEqual(r_dry["status"], "dry_run")
        self.assertEqual(r_disarmed["status"], "not_armed")

        # Armed execution honors command_timeout_seconds
        with mock.patch.object(
            actions.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["/bin/true", "--flag"], 0, "ok\n", ""),
        ) as mock_run:
            r_exec = actions.execute_breaker(cfg, dry_run=False, arm=True)
        self.assertEqual(r_exec["status"], "executed")
        self.assertEqual(mock_run.call_args.kwargs["timeout"], 7.0)

        # TimeoutExpired handling
        with mock.patch.object(
            actions.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["/bin/true", "--flag"], 7.0),
        ):
            r_to = actions.execute_breaker(cfg, dry_run=False, arm=True)
        self.assertEqual(r_to["status"], "failed")
        self.assertIn("timed out", r_to["results"][0]["error"])

        # Partial failure in multi-step pipeline
        cfg_multi = config.deep_merge(
            config.DEFAULT_CONFIG,
            {"breaker": {"action": "systemd-stop", "systemd_units": ["svc-a", "svc-b"]}},
        )
        outcomes = [
            subprocess.CompletedProcess(["systemctl", "stop", "svc-a"], 0, "", ""),
            subprocess.CompletedProcess(["systemctl", "stop", "svc-b"], 5, "", "not found"),
        ]
        with mock.patch.object(actions.subprocess, "run", side_effect=outcomes):
            r_part = actions.execute_breaker(cfg_multi, dry_run=False, arm=True)
        self.assertEqual(r_part["status"], "partial_failure")
        self.assertTrue(r_part["results"][0]["ok"])
        self.assertFalse(r_part["results"][1]["ok"])


if __name__ == "__main__":
    unittest.main()
