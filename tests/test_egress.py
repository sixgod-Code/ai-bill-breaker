"""Tests for egress metering: vnstat v1/v2, /proc/net/dev accumulator, and burn-rate forecast."""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import tempfile
import unittest
from unittest import mock

from bill_breaker_pkg import config, egress


SAMPLE_PROC_NET_DEV = (
    "Inter-|   Receive                                                |  Transmit\n"
    " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n"
    "    lo: 1000 10 0 0 0 0 0 0 2000 10 0 0 0 0 0 0\n"
    "  eth0: 4000 20 0 0 0 0 0 0 10000 25 0 0 0 0 0 0\n"
    "docker0: 500 5 0 0 0 0 0 0 600 5 0 0 0 0 0 0\n"
    "veth9ab1: 700 7 0 0 0 0 0 0 800 7 0 0 0 0 0 0\n"
    "   wg0: 300 3 0 0 0 0 0 0 900 3 0 0 0 0 0 0\n"
    "  ens3: 1500 8 0 0 0 0 0 0 3500 9 0 0 0 0 0 0\n"
    "broken: 123 456\n"
)


class TestVnstatParsing(unittest.TestCase):
    def test_vnstat_v2_tx_rx_both_and_filters(self):
        payload = json.dumps(
            {
                "jsonversion": "2",
                "interfaces": [
                    {
                        "name": "eth0",
                        "traffic": {
                            "month": [
                                {"date": {"year": 2026, "month": 11}, "rx": 999, "tx": 999},
                                {"date": {"year": 2026, "month": 12}, "rx": 1000, "tx": 5000},
                            ]
                        },
                    },
                    {
                        "name": "lo",
                        "traffic": {
                            "month": [
                                {"date": {"year": 2026, "month": 12}, "rx": 100, "tx": 200},
                            ]
                        },
                    },
                    {
                        "name": "veth42",
                        "traffic": {
                            "month": [
                                {"date": {"year": 2026, "month": 12}, "rx": 300, "tx": 400},
                            ]
                        },
                    },
                    {
                        "name": "docker0",
                        "traffic": {
                            "month": [
                                {"date": {"year": 2026, "month": 12}, "rx": 50, "tx": 60},
                            ]
                        },
                    },
                ],
            }
        )
        excludes = ["lo", "docker*", "veth*"]
        with mock.patch.object(egress, "command_output", return_value=payload):
            self.assertEqual(egress.vnstat_bytes([], direction="tx", exclude_interfaces=excludes, month="2026-12"), 5000)
            self.assertEqual(egress.vnstat_bytes([], direction="rx", exclude_interfaces=excludes, month="2026-12"), 1000)
            self.assertEqual(egress.vnstat_bytes([], direction="both", exclude_interfaces=excludes, month="2026-12"), 6000)
            # Explicit allowlist overrides exclude_interfaces
            self.assertEqual(egress.vnstat_bytes(["lo"], direction="tx", exclude_interfaces=excludes, month="2026-12"), 200)
            self.assertIsNone(egress.vnstat_bytes(["nonexistent0"], direction="tx", month="2026-12"))

    def test_vnstat_v1_schema_fallback(self):
        v1_payload = json.dumps(
            {
                "jsonversion": "1",
                "interfaces": [
                    {
                        "id": "ens4",
                        "traffic": {
                            "months": [
                                {"year": 2026, "month": 12, "rx": 250, "tx": 750},
                            ]
                        },
                    }
                ],
            }
        )
        with mock.patch.object(egress, "command_output", return_value=v1_payload):
            self.assertEqual(egress.vnstat_bytes(["ens4"], direction="tx", month="2026-12"), 750)
            self.assertEqual(egress.vnstat_bytes(["ens4"], direction="both", month="2026-12"), 1000)

    def test_vnstat_handles_unavailable_or_corrupt_output(self):
        with mock.patch.object(egress, "command_output", return_value=""):
            self.assertIsNone(egress.vnstat_bytes([], month="2026-12"))
        with mock.patch.object(egress, "command_output", return_value="{bad json"):
            self.assertIsNone(egress.vnstat_bytes([], month="2026-12"))
        with mock.patch.object(egress, "command_output", return_value='{"interfaces": []}'):
            self.assertIsNone(egress.vnstat_bytes([], month="2026-12"))


class TestProcNetDevAndAccumulator(unittest.TestCase):
    def test_proc_net_dev_snapshot_directions_and_globs(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc_file = pathlib.Path(tmp) / "dev"
            proc_file.write_text(SAMPLE_PROC_NET_DEV, encoding="utf-8")

            excludes = config.DEFAULT_CONFIG["egress"]["exclude_interfaces"]
            tx_snap = egress.proc_net_dev_snapshot([], direction="tx", exclude_interfaces=excludes, proc_path=proc_file)
            self.assertEqual(tx_snap, {"eth0": 10000, "ens3": 3500})

            rx_snap = egress.proc_net_dev_snapshot([], direction="rx", exclude_interfaces=excludes, proc_path=proc_file)
            self.assertEqual(rx_snap, {"eth0": 4000, "ens3": 1500})

            both_snap = egress.proc_net_dev_snapshot(["eth0"], direction="both", exclude_interfaces=excludes, proc_path=proc_file)
            self.assertEqual(both_snap, {"eth0": 14000})

            missing = egress.proc_net_dev_snapshot([], proc_path=pathlib.Path(tmp) / "missing")
            self.assertEqual(missing, {})

    def test_accumulator_normal_increment_reboot_drop_and_month_rollover(self):
        state: dict = {}

        # 1. First-ever run initializes from current kernel counters
        t1 = egress.update_proc_accumulator({"eth0": 1000, "ens3": 500}, state, "2026-11")
        self.assertEqual(t1, 1500)

        # 2. Normal same-month increment (+400 on eth0, +100 on ens3)
        t2 = egress.update_proc_accumulator({"eth0": 1400, "ens3": 600}, state, "2026-11")
        self.assertEqual(t2, 2000)

        # 3. Host reboot: kernel counters reset below previous values (eth0: 1400 -> 250, ens3: 600 -> 50)
        t3 = egress.update_proc_accumulator({"eth0": 250, "ens3": 50}, state, "2026-11")
        self.assertEqual(t3, 2300)

        # 4. New interface appears mid-month
        t4 = egress.update_proc_accumulator({"eth0": 350, "ens3": 50, "eth1": 100}, state, "2026-11")
        self.assertEqual(t4, 2500)

        # 5. Month boundary rollover: resets monthly total to 0 without leaking prior uptime bytes
        t5 = egress.update_proc_accumulator({"eth0": 350, "ens3": 50, "eth1": 100}, state, "2026-12")
        self.assertEqual(t5, 0)
        self.assertEqual(state["egress_proc_tracker"]["month"], "2026-12")

        # 6. Next sample in new month counts only delta since rollover baseline
        t6 = egress.update_proc_accumulator({"eth0": 850, "ens3": 150, "eth1": 100}, state, "2026-12")
        self.assertEqual(t6, 600)

    def test_accumulator_resilient_to_corrupt_state(self):
        state = {
            "egress_proc_tracker": {
                "month": "2026-12",
                "total_bytes": "not-an-int",
                "last_counters": {"eth0": "corrupt"},
            }
        }
        total = egress.update_proc_accumulator({"eth0": 500}, state, "2026-12")
        self.assertEqual(total, 500)


class TestCollectEgressForecast(unittest.TestCase):
    def test_collect_egress_vnstat_burn_rate_and_days_until_break(self):
        cfg = config.deep_merge(
            config.DEFAULT_CONFIG,
            {"egress": {"monthly_gib_cap": 100.0, "break_percent": 95.0, "direction": "tx"}},
        )
        state: dict = {}
        # Dec 11 00:00 UTC -> exactly 10.0 elapsed days in a 31-day month
        now = dt.datetime(2026, 12, 11, 0, 0, 0, tzinfo=dt.timezone.utc)
        gib_40 = int(40 * egress.BYTES_PER_GIB)

        with mock.patch.object(egress, "vnstat_bytes", return_value=gib_40):
            res = egress.collect_egress(cfg, state, now=now)

        self.assertEqual(res["source"], "vnstat")
        self.assertAlmostEqual(res["gib"], 40.0, places=4)
        self.assertAlmostEqual(res["percent"], 40.0, places=4)
        self.assertAlmostEqual(res["daily_burn_gib"], 4.0, places=4)
        self.assertAlmostEqual(res["projected_gib"], 124.0, places=4)
        self.assertAlmostEqual(res["projected_percent"], 124.0, places=4)
        # Break limit = 95 GiB; remaining = 55 GiB at 4 GiB/day = 13.75 days
        self.assertAlmostEqual(res["days_until_break"], 13.75, places=4)

    def test_collect_egress_proc_fallback_and_early_month_floor(self):
        cfg = config.deep_merge(
            config.DEFAULT_CONFIG,
            {"egress": {"monthly_gib_cap": 200.0, "break_percent": 95.0}},
        )
        state: dict = {}
        # 5 minutes into the month -> elapsed_days floored to 0.25
        now = dt.datetime(2026, 12, 1, 0, 5, 0, tzinfo=dt.timezone.utc)
        gib_1 = int(1 * egress.BYTES_PER_GIB)

        with mock.patch.object(egress, "vnstat_bytes", return_value=None), \
             mock.patch.object(egress, "proc_net_dev_snapshot", return_value={"eth0": gib_1}):
            res = egress.collect_egress(cfg, state, now=now)

        self.assertEqual(res["source"], "proc_net_dev")
        self.assertAlmostEqual(res["daily_burn_gib"], 4.0, places=4)
        self.assertIn("egress_proc_tracker", state)

    def test_collect_egress_days_until_break_none_when_disabled_or_already_broken(self):
        now = dt.datetime(2026, 12, 11, 0, 0, 0, tzinfo=dt.timezone.utc)

        # Already breached
        cfg = config.deep_merge(config.DEFAULT_CONFIG, {"egress": {"monthly_gib_cap": 100.0, "break_percent": 95.0}})
        with mock.patch.object(egress, "vnstat_bytes", return_value=int(96 * egress.BYTES_PER_GIB)):
            res = egress.collect_egress(cfg, {}, now=now)
        self.assertIsNone(res["days_until_break"])

        # Cap disabled (0)
        cfg_zero = config.deep_merge(config.DEFAULT_CONFIG, {"egress": {"monthly_gib_cap": 0.0}})
        with mock.patch.object(egress, "vnstat_bytes", return_value=int(10 * egress.BYTES_PER_GIB)):
            res_zero = egress.collect_egress(cfg_zero, {}, now=now)
        self.assertIsNone(res_zero["days_until_break"])
        self.assertEqual(res_zero["percent"], 0.0)

        # Explicit break_percent == 0 must not silently turn into 95%
        cfg_nobreak = config.deep_merge(config.DEFAULT_CONFIG, {"egress": {"monthly_gib_cap": 100.0, "break_percent": 0}})
        with mock.patch.object(egress, "vnstat_bytes", return_value=int(10 * egress.BYTES_PER_GIB)):
            res_nb = egress.collect_egress(cfg_nobreak, {}, now=now)
        self.assertIsNone(res_nb["days_until_break"])


if __name__ == "__main__":
    unittest.main()
