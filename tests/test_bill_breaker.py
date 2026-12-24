import argparse
import hashlib
import hmac
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import bill_breaker as bb


class TestBillBreaker(unittest.TestCase):
    def test_merge_deep_nested_config(self):
        merged = bb.merge(
            bb.DEFAULT_CONFIG,
            {"egress": {"monthly_gib_cap": 195.0}, "breaker": {"action": "command", "command": "echo tripped"}},
        )
        self.assertEqual(merged["egress"]["monthly_gib_cap"], 195.0)
        self.assertEqual(merged["egress"]["warn_percent"], 80)
        self.assertEqual(merged["breaker"]["action"], "command")
        self.assertEqual(merged["ai"]["daily_usd_cap"], 20.0)

    def test_vnstat_bytes_parses_current_month_and_filters_interface(self):
        month, _ = bb.period()
        year, mon = map(int, month.split("-"))
        sample = json.dumps({
            "interfaces": [
                {"name": "eth0", "traffic": {"monthly": [{"date": {"year": year, "month": mon}, "tx": 1024 * 1024}]}},
                {"name": "lo", "traffic": {"monthly": [{"date": {"year": year, "month": mon}, "tx": 9999999}]}},
            ]
        })
        with mock.patch.object(bb, "command_output", return_value=sample):
            self.assertEqual(bb.vnstat_bytes(["eth0"]), 1024 * 1024)
            self.assertEqual(bb.vnstat_bytes([]), 1024 * 1024 + 9999999)
            self.assertIsNone(bb.vnstat_bytes(["ens99"]))

    def test_proc_bytes_parses_tx_column(self):
        fake_dev = (
            "Inter-|   Receive |  Transmit\n"
            " face |bytes packets errs drop fifo frame compressed multicast|bytes packets\n"
            "  eth0: 100 1 0 0 0 0 0 0 5000 10 0 0 0 0 0 0\n"
            "    lo: 50  1 0 0 0 0 0 0 900  2  0 0 0 0 0 0\n"
        )
        with mock.patch.object(pathlib.Path, "read_text", return_value=fake_dev):
            self.assertEqual(bb.proc_bytes(["eth0"]), 5000)
            self.assertEqual(bb.proc_bytes([]), 5900)

    def test_read_costs_sums_direct_and_token_derived_costs(self):
        month, day = bb.period()
        with tempfile.TemporaryDirectory() as tmp:
            log_file = pathlib.Path(tmp) / "usage.jsonl"
            entries = [
                {"timestamp": f"{day}T08:00:00Z", "cost_usd": 1.25},
                {"timestamp": f"{day}T09:00:00Z", "usage": {"input_tokens": 1000, "output_tokens": 2000}},
                {"timestamp": f"{month}-01T00:00:00Z", "cost_usd": 3.00},
                {"timestamp": "2020-01-01T00:00:00Z", "cost_usd": 99.00},
            ]
            log_file.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
            daily, monthly = bb.read_costs([str(log_file)], (0.001, 0.002))
            expected_day_extra = 3.00 if day == f"{month}-01" else 0.0
            self.assertAlmostEqual(daily, 1.25 + 0.005 + expected_day_extra, places=6)
            self.assertAlmostEqual(monthly, 1.25 + 0.005 + 3.00, places=6)

    def test_breaker_respects_dry_run_and_arm_flag(self):
        cfg = bb.merge(bb.DEFAULT_CONFIG, {"breaker": {"action": "command", "command": "echo trip"}})
        with mock.patch.object(subprocess, "run") as mock_run:
            self.assertEqual(bb.breaker(cfg, dry=True, arm=True), "not executed")
            self.assertEqual(bb.breaker(cfg, dry=False, arm=False), "not executed")
            mock_run.assert_not_called()
            self.assertEqual(bb.breaker(cfg, dry=False, arm=True), "executed")
            mock_run.assert_called_once_with(["echo", "trip"], check=False)

    def test_notify_signs_webhook_with_hmac_sha256(self):
        cfg = bb.merge(
            bb.DEFAULT_CONFIG,
            {"notifications": {"webhook_url": "https://example.invalid/hook", "webhook_secret": "top-secret"}},
        )
        captured = {}

        def fake_urlopen(req, timeout=15):
            captured["url"] = req.full_url
            captured["sig"] = req.get_header("X-bill-breaker-signature")
            captured["data"] = req.data
            return mock.MagicMock()

        with mock.patch.object(bb.urllib.request, "urlopen", side_effect=fake_urlopen):
            bb.notify(cfg, "egress_warn threshold breached")

        expected_sig = "sha256=" + hmac.new(b"top-secret", captured["data"], hashlib.sha256).hexdigest()
        self.assertEqual(captured["url"], "https://example.invalid/hook")
        self.assertEqual(captured["sig"], expected_sig)

    def test_check_trips_once_per_day_and_deduplicates(self):
        cfg = bb.merge(
            bb.DEFAULT_CONFIG,
            {
                "egress": {"monthly_gib_cap": 100.0, "warn_percent": 80, "break_percent": 95},
                "ai": {"daily_usd_cap": 10.0, "monthly_usd_cap": 100.0},
                "breaker": {"action": "command", "command": "echo trip"},
            },
        )
        state = {}
        args = argparse.Namespace(dry_run=True, arm_breaker=False)
        with mock.patch.object(bb, "vnstat_bytes", return_value=int(96 * (1024 ** 3))), \
             mock.patch.object(bb, "read_costs", return_value=(12.5, 25.0)), \
             mock.patch.object(bb, "fetch_costs", return_value=(0.0, 0.0)), \
             mock.patch.object(bb, "notify") as mock_notify, \
             mock.patch.object(bb, "breaker") as mock_breaker:
            metrics, events = bb.check(cfg, state, args)
            self.assertAlmostEqual(metrics["egress_gib"], 96.0, places=2)
            self.assertEqual(len(events), 3)  # egress_warn, egress_break, ai_daily_break
            self.assertEqual(mock_notify.call_count, 3)
            mock_breaker.assert_called_once()

            # Second check on the same day should deduplicate already-fired events
            _, events_again = bb.check(cfg, state, args)
            self.assertEqual(events_again, [])

    def test_cli_init_config_and_check_once_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "breaker.json"
            state_path = pathlib.Path(tmp) / "state.json"
            init_proc = subprocess.run(
                [sys.executable, str(pathlib.Path(bb.__file__).resolve()), "--config", str(cfg_path), "--init-config"],
                capture_output=True, text=True, check=True,
            )
            self.assertTrue(cfg_path.exists())
            self.assertIn("breaker.json", init_proc.stdout)

            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            data["state_file"] = str(state_path)
            cfg_path.write_text(json.dumps(data), encoding="utf-8")

            run_proc = subprocess.run(
                [sys.executable, str(pathlib.Path(bb.__file__).resolve()), "--config", str(cfg_path), "--check-once", "--dry-run", "--json"],
                capture_output=True, text=True, check=True,
            )
            payload = json.loads(run_proc.stdout)
            self.assertIn("metrics", payload)
            self.assertIn("events", payload)
            self.assertTrue(state_path.exists())


if __name__ == "__main__":
    unittest.main()
