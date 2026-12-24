## `README.md`

```markdown
# AI Bill Breaker

**A runaway agent should hit a circuit breaker—not your cloud bill.**

A zero-dependency Linux guard for **network egress and AI API spend**. Set limits, check usage on a timer, and run your own stop command when a limit is crossed.

> Inspired by a very real constraint: GCP’s 195 GiB free-tier egress allowance is not a license for an agent loop to quietly turn into an overage bill.

---

## 中文简介

**别让失控的 Agent 循环，变成失控的账单。**

AI Bill Breaker 是一个面向 Linux 的零第三方依赖守护工具，可监控网络接口的累计出站流量，以及你记录的 AI API 费用。超过阈值时，它可以触发你配置的停止命令。

它不会猜测云厂商账单，也不会自动拦截网络流量。请将它与可信的用量数据源、合适的阈值和经过测试的停止命令一起使用。

---

## The expensive kind of surprise

An agent gets stuck retrying. A coding assistant keeps calling tools. A worker repeatedly downloads artifacts or streams data out of a VM. You notice after the run—not before—when the provider’s usage page or invoice finally catches up.

The failure mode is simple: **the workload can spend or send faster than a human can notice**.

AI Bill Breaker is a small last-resort guard. It checks local counters and a local cost ledger, then invokes a command you control when configured limits are exceeded. It is not a billing oracle, and it does not replace provider quotas, budget alerts, or workload-level limits.

---

## What it does

- Reads Linux interface counters from `/proc/net/dev`.
- Tracks outbound bytes across checks using a local state file.
- Reads AI costs from a newline-delimited JSON ledger that your integration writes.
- Compares usage against configured egress and cost limits.
- Runs a configured command once when a limit trips.
- Uses only Python’s standard library.

## What it does not do

- Fetch or reconcile GCP, AWS, Azure, or AI-provider billing data.
- Attribute interface traffic or ledger entries to a particular process.
- Automatically block packets, disable an API key, or stop a service unless your configured command does so.
- Guarantee exact billing-period accounting. Interface counters reset on reboot; state and ledger handling are local.

**Treat this as a local tripwire, not a billing guarantee.** Use provider-side budgets, quotas, and alerts as well.

---

## Requirements

- Linux with `/proc/net/dev`
- Python 3.9+
- Read access to `/proc/net/dev`
- Write access to the configured state file
- Permission to run the configured trip command, if one is set

There are no third-party Python dependencies.

---

## Quickstart

Clone the repository:

```sh
git clone https://github.com/sixgod-Code/ai-bill-breaker.git
cd ai-bill-breaker
```

Create `bill-breaker.json`:

```json
{
  "interface": "eth0",
  "period": "2025-01",
  "egress_limit_bytes": 209379655680,
  "cost_limit_usd": 20.0,
  "cost_ledger": "/var/lib/ai-bill-breaker/costs.jsonl",
  "state_file": "/var/lib/ai-bill-breaker/state.json",
  "trip_command": ["systemctl", "stop", "my-agent.service"]
}
```

The byte limit above is 195 GiB (`195 * 1024 ** 3`). Choose the interface and limits that match your environment. The example period is illustrative: change it to the period you are monitoring.

Create the directories and ledger:

```sh
sudo install -d -m 0750 /var/lib/ai-bill-breaker
sudo install -m 0640 /dev/null /var/lib/ai-bill-breaker/costs.jsonl
```

Add cost records as newline-delimited JSON. Each record must contain a non-negative `cost_usd` number:

```json
{"cost_usd":0.0123,"source":"my-agent","timestamp":"2025-01-01T12:00:00Z"}
```

Run a check:

```sh
sudo python3 bill_breaker.py --config ./bill-breaker.json
```

A check exits successfully when no configured limit is crossed. When a limit is crossed, the configured command is invoked. Keep the command narrow and test it manually before relying on it.

### Egress accounting

The monitor reads the interface’s cumulative **transmitted-byte** counter from `/proc/net/dev`. It adds counter increases since the last saved state to the configured period’s total. A counter decrease (for example, after reboot or interface reset) is treated as a reset; bytes before that reset cannot be recovered from the kernel counter.

For reliable period totals, keep the state file persistent and consider how your host’s interface counters behave across reboot, interface recreation, and container or VM networking. The counter measures the selected interface, not provider-billed egress.

### AI cost accounting

The monitor sums `cost_usd` values in the configured JSONL ledger. Your application, proxy, or usage exporter must write the records. Do not assume that a provider’s reported usage is available locally or immediately. Avoid writing duplicate records, and rotate or archive the ledger only with an explicit accounting plan.

---

## Configuration

| Key | Meaning |
| --- | --- |
| `interface` | Linux interface name, such as `eth0`. |
| `period` | Identifier for the accounting period. Change it when starting a new period. |
| `egress_limit_bytes` | Optional non-negative integer limit for tracked transmitted bytes. |
| `cost_limit_usd` | Optional non-negative numeric limit for ledger costs. |
| `cost_ledger` | Optional path to the JSONL cost ledger. Required when a cost limit is configured. |
| `state_file` | Path to persistent state. |
| `trip_command` | Optional non-empty argument array, executed without a shell when a limit trips. |

Configure at least one limit. Set file permissions so untrusted users cannot modify the config, state, ledger, or trip command.

---

## systemd timer setup

The timer runs the checker once per minute. Use a dedicated service account where possible. The example below runs as root because the trip command uses `systemctl`; adapt the user and permissions for your setup.

Create `/etc/ai-bill-breaker/config.json` with your real interface, paths, limits, and trip command. Then create:

`/etc/systemd/system/ai-bill-breaker.service`

```ini
[Unit]
Description=Check egress and AI API cost limits

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /opt/ai-bill-breaker/bill_breaker.py --config /etc/ai-bill-breaker/config.json
```

`/etc/systemd/system/ai-bill-breaker.timer`

```ini
[Unit]
Description=Run AI Bill Breaker periodically

[Timer]
OnBootSec=30s
OnUnitActiveSec=1min
AccuracySec=10s
Unit=ai-bill-breaker.service

[Install]
WantedBy=timers.target
```

Enable and inspect it:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now ai-bill-breaker.timer
systemctl list-timers ai-bill-breaker.timer
sudo systemctl start ai-bill-breaker.service
sudo journalctl -u ai-bill-breaker.service
```

Test your trip command with a harmless command before connecting it to a production workload. A timer can only react as often as it runs; it is not a real-time network filter.

---

## Development and tests

Run the standard-library test suite:

```sh
python3 -m unittest discover -s tests -v
```

The suite exercises the helper API expected in `bill_breaker.py`: `parse_size`, `read_interface_bytes`, `calculate_usage`, `should_trip`, `load_config`, and `main`. Tests do not require root, a live network interface, or third-party packages.

---

## Safety notes

- Provider billing can include traffic that this host cannot see, and host traffic can differ from billable egress.
- Network counters and local ledgers are not tamper-proof. A compromised workload may be able to alter local inputs unless you isolate permissions.
- A trip command is powerful. Store it in a root-owned configuration file and avoid shell strings or untrusted interpolation.
- Keep provider budgets, quotas, API-key restrictions, and alerts enabled.
- This project is provided as-is, without a guarantee that it will prevent charges.

## License

See the repository’s `LICENSE` file.
```

## `tests/test_bill_breaker.py`

```python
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
```

## `.github/workflows/ci.yml`

```yaml
name: CI

on:
  push:
  pull_request:
  workflow_dispatch:

permissions:
  contents: read

jobs:
  unittest:
    name: Python ${{ matrix.python-version }} unit tests
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        python-version: ["3.9", "3.11", "3.13"]

    steps:
      - name: Check out repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: ${{ matrix.python-version }}

      - name: Run standard-library unittest suite
        run: python -m unittest discover -s tests -v
```
