import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bill_breaker


class ParseSizeTests(unittest.TestCase):
    def test_parses_integer_bytes(self):
        self.assertEqual(bill_breaker.parse_size("123"), 123)

    def test_parses_binary_units(self):
        self.assertEqual(bill_breaker.parse_size("1 KiB"), 1024)
        self.assertEqual(bill_breaker.parse_size("2 MiB"), 2 * 1024**2)
        self.assertEqual(bill_breaker.parse_size("3 GiB"), 3 * 1024**3)

    def test_parses_decimal_units(self):
        self.assertEqual(bill_breaker.parse_size("1 KB"), 1000)
        self.assertEqual(bill_breaker.parse_size("1 MB"), 1000**2)
        self.assertEqual(bill_breaker.parse_size("1 GB"), 1000**3)

    def test_rejects_negative_or_malformed_values(self):
        for value in ("-1", "1 XB", "not-a-size", ""):
            with self.subTest(value=value):
                with self.assertRaises((TypeError, ValueError)):
                    bill_breaker.parse_size(value)


class ReadInterfaceBytesTests(unittest.TestCase):
    PROC_NET_DEV = """\
Inter-| Receive                                                | Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
  lo: 1000 10 0 0 0 0 0 0 2000 20 0 0 0 0 0 0
eth0: 3000 30 0 0 0 0 0 0 4000 40 0 0 0 0 0 0
"""

    def test_reads_transmitted_bytes_for_named_interface(self):
        with mock.patch("builtins.open", mock.mock_open(read_data=self.PROC_NET_DEV)):
            self.assertEqual(bill_breaker.read_interface_bytes("eth0"), 4000)

    def test_strips_interface_whitespace(self):
        data = self.PROC_NET_DEV.replace("eth0:", " eth0 :")
        with mock.patch("builtins.open", mock.mock_open(read_data=data)):
            self.assertEqual(bill_breaker.read_interface_bytes("eth0"), 4000)

    def test_missing_interface_raises(self):
        with mock.patch("builtins.open", mock.mock_open(read_data=self.PROC_NET_DEV)):
            with self.assertRaises((KeyError, ValueError, OSError)):
                bill_breaker.read_interface_bytes("wlan0")


class CalculateUsageTests(unittest.TestCase):
    def test_first_sample_counts_current_counter(self):
        self.assertEqual(
            bill_breaker.calculate_usage(previous_bytes=None, current_bytes=900),
            (900, 900),
        )

    def test_adds_counter_delta_to_existing_total(self):
        self.assertEqual(
            bill_breaker.calculate_usage(
                previous_bytes=1000,
                current_bytes=1300,
                total_bytes=5000,
            ),
            (1300, 5300),
        )

    def test_counter_reset_does_not_subtract_usage(self):
        self.assertEqual(
            bill_breaker.calculate_usage(
                previous_bytes=9000,
                current_bytes=100,
                total_bytes=12000,
            ),
            (100, 12000),
        )

    def test_rejects_negative_counters(self):
        with self.assertRaises((TypeError, ValueError)):
            bill_breaker.calculate_usage(previous_bytes=-1, current_bytes=10)


class ShouldTripTests(unittest.TestCase):
    def test_trips_at_egress_limit(self):
        self.assertTrue(
            bill_breaker.should_trip(
                egress_bytes=100,
                egress_limit_bytes=100,
                cost_usd=0,
                cost_limit_usd=None,
            )
        )

    def test_trips_at_cost_limit(self):
        self.assertTrue(
            bill_breaker.should_trip(
                egress_bytes=0,
                egress_limit_bytes=None,
                cost_usd=2.5,
                cost_limit_usd=2.5,
            )
        )

    def test_does_not_trip_below_limits(self):
        self.assertFalse(
            bill_breaker.should_trip(
                egress_bytes=99,
                egress_limit_bytes=100,
                cost_usd=1.0,
                cost_limit_usd=2.0,
            )
        )

    def test_either_limit_can_trip(self):
        self.assertTrue(
            bill_breaker.should_trip(
                egress_bytes=0,
                egress_limit_bytes=100,
                cost_usd=2.0,
                cost_limit_usd=1.0,
            )
        )

    def test_no_configured_limit_does_not_trip(self):
        self.assertFalse(
            bill_breaker.should_trip(
                egress_bytes=1000,
                egress_limit_bytes=None,
                cost_usd=1000,
                cost_limit_usd=None,
            )
        )


class LoadConfigTests(unittest.TestCase):
    def test_loads_valid_json_configuration(self):
        config = {
            "interface": "eth0",
            "period": "2025-01",
            "egress_limit_bytes": 1000,
            "state_file": "/tmp/bill-breaker-state.json",
            "trip_command": ["echo", "tripped"],
        }
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")

            loaded = bill_breaker.load_config(path)

        self.assertEqual(loaded["interface"], "eth0")
        self.assertEqual(loaded["egress_limit_bytes"], 1000)
        self.assertEqual(loaded["trip_command"], ["echo", "tripped"])

    def test_rejects_invalid_json(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "config.json"
            path.write_text("{invalid", encoding="utf-8")

            with self.assertRaises((ValueError, json.JSONDecodeError)):
                bill_breaker.load_config(path)

    def test_rejects_missing_interface(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "config.json"
            path.write_text(
                json.dumps({"state_file": "/tmp/state.json"}),
                encoding="utf-8",
            )

            with self.assertRaises((KeyError, ValueError)):
                bill_breaker.load_config(path)


class MainTests(unittest.TestCase):
    def test_main_returns_zero_when_below_limits(self):
        config = {
            "interface": "eth0",
            "period": "test-period",
            "egress_limit_bytes": 1000,
            "state_file": "/tmp/state.json",
            "trip_command": ["echo", "tripped"],
        }

        with mock.patch.object(bill_breaker, "load_config", return_value=config), \
             mock.patch.object(bill_breaker, "read_interface_bytes", return_value=10), \
             mock.patch.object(bill_breaker, "should_trip", return_value=False), \
             mock.patch.object(bill_breaker.subprocess, "run") as run:
            result = bill_breaker.main(["--config", "/unused/config.json"])

        self.assertEqual(result, 0)
        run.assert_not_called()

    def test_main_runs_trip_command_when_limit_is_crossed(self):
        config = {
            "interface": "eth0",
            "period": "test-period",
            "egress_limit_bytes": 1,
            "state_file": "/tmp/state.json",
            "trip_command": ["echo", "tripped"],
        }

        with mock.patch.object(bill_breaker, "load_config", return_value=config), \
             mock.patch.object(bill_breaker, "read_interface_bytes", return_value=10), \
             mock.patch.object(bill_breaker, "should_trip", return_value=True), \
             mock.patch.object(bill_breaker.subprocess, "run") as run:
            result = bill_breaker.main(["--config", "/unused/config.json"])

        self.assertEqual(result, 0)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["echo", "tripped"])
        self.assertFalse(run.call_args.kwargs.get("shell", False))

    def test_main_does_not_run_empty_trip_command(self):
        config = {
            "interface": "eth0",
            "period": "test-period",
            "egress_limit_bytes": 1,
            "state_file": "/tmp/state.json",
            "trip_command": [],
        }

        with mock.patch.object(bill_breaker, "load_config", return_value=config), \
             mock.patch.object(bill_breaker, "read_interface_bytes", return_value=10), \
             mock.patch.object(bill_breaker, "should_trip", return_value=True), \
             mock.patch.object(bill_breaker.subprocess, "run") as run:
            result = bill_breaker.main(["--config", "/unused/config.json"])

        self.assertEqual(result, 0)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
