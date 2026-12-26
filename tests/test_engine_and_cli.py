"""Tests for evaluation engine, Prometheus exporter, CLI subcommands, and verify-webhook-sig.py."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from bill_breaker_pkg import __version__, cli, config, engine, notify


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
ENTRY_SCRIPT = REPO_ROOT / "bill_breaker.py"
VERIFY_SCRIPT = REPO_ROOT / "scripts" / "verify-webhook-sig.py"


def _make_egress(
    gib: float = 0.0,
    cap_gib: float = 100.0,
    projected_gib: float = 0.0,
    projected_percent: float = 0.0,
) -> dict:
    return {
        "bytes": int(gib * (1024 ** 3)),
        "gib": gib,
        "source": "vnstat",
        "direction": "tx",
        "cap_gib": cap_gib,
        "percent": (gib / cap_gib * 100.0) if cap_gib > 0 else 0.0,
        "daily_burn_gib": gib / 10.0,
        "projected_gib": projected_gib,
        "projected_percent": projected_percent,
        "days_until_break": None,
    }


def _make_ai(
    daily_usd: float = 0.0,
    monthly_usd: float = 0.0,
    daily_cap: float = 20.0,
    monthly_cap: float = 200.0,
) -> dict:
    return {
        "daily_usd": daily_usd,
        "monthly_usd": monthly_usd,
        "daily_cap_usd": daily_cap,
        "monthly_cap_usd": monthly_cap,
        "daily_percent": (daily_usd / daily_cap * 100.0) if daily_cap > 0 else 0.0,
        "monthly_percent": (monthly_usd / monthly_cap * 100.0) if monthly_cap > 0 else 0.0,
        "by_model": {},
        "by_provider": {},
        "errors": [],
    }


class TestEvaluationEngine(unittest.TestCase):
    def test_all_seven_threshold_rules_and_exit_codes(self):
        cfg = config.deep_merge(
            config.DEFAULT_CONFIG,
            {
                "egress": {
                    "monthly_gib_cap": 100.0,
                    "warn_percent": 80,
                    "break_percent": 95,
                    "forecast_warn_percent": 105,
                },
                "ai": {
                    "daily_usd_cap": 20.0,
                    "monthly_usd_cap": 200.0,
                    "warn_percent": 80,
                },
            },
        )
        now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.timezone.utc)

        cases = [
            ("ok", _make_egress(10.0, 100.0, 30.0, 30.0), _make_ai(1.0, 10.0), [], "ok", engine.EXIT_OK),
            ("egress_forecast_warn", _make_egress(40.0, 100.0, 110.0, 110.0), _make_ai(0.0, 0.0), ["egress_forecast_warn"], "warn", engine.EXIT_WARN),
            ("egress_warn", _make_egress(85.0, 100.0, 90.0, 90.0), _make_ai(0.0, 0.0), ["egress_warn"], "warn", engine.EXIT_WARN),
            ("egress_break", _make_egress(96.0, 100.0, 180.0, 180.0), _make_ai(0.0, 0.0), ["egress_warn", "egress_break"], "break", engine.EXIT_BREAK),
            ("ai_daily_warn", _make_egress(0.0), _make_ai(16.0, 16.0), ["ai_daily_warn"], "warn", engine.EXIT_WARN),
            ("ai_daily_break", _make_egress(0.0), _make_ai(21.0, 21.0), ["ai_daily_warn", "ai_daily_break"], "break", engine.EXIT_BREAK),
            ("ai_monthly_warn", _make_egress(0.0), _make_ai(1.0, 165.0), ["ai_monthly_warn"], "warn", engine.EXIT_WARN),
            ("ai_monthly_break", _make_egress(0.0), _make_ai(1.0, 210.0), ["ai_monthly_warn", "ai_monthly_break"], "break", engine.EXIT_BREAK),
        ]

        for label, eg, ai_val, expected_keys, expected_status, expected_code in cases:
            with self.subTest(case=label):
                state: dict = {}
                with mock.patch.object(engine, "collect_egress", return_value=eg), \
                     mock.patch.object(engine, "collect_ai_costs", return_value=ai_val), \
                     mock.patch.object(engine, "send_notifications", return_value=[]):
                    report = engine.evaluate(cfg, state, dry_run=True, arm_breaker=False, now=now)
                self.assertEqual([ev["key"] for ev in report["events"]], expected_keys)
                self.assertEqual(report["status"], expected_status)
                self.assertEqual(report["exit_code"], expected_code)

    def test_daily_dedup_recovery_clears_fired_and_allows_rebreach(self):
        cfg = config.deep_merge(
            config.DEFAULT_CONFIG,
            {
                "egress": {"monthly_gib_cap": 0.0},
                "ai": {"daily_usd_cap": 10.0, "monthly_usd_cap": 0.0, "warn_percent": 80},
                "notifications": {"notify_on_recovery": True},
                "breaker": {"action": "command", "command": "/bin/true", "cooldown_seconds": 0},
            },
        )
        state: dict = {}
        t1 = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.timezone.utc)
        t2 = dt.datetime(2026, 12, 15, 10, 5, 0, tzinfo=dt.timezone.utc)
        t3 = dt.datetime(2026, 12, 15, 10, 10, 0, tzinfo=dt.timezone.utc)
        t4 = dt.datetime(2026, 12, 15, 10, 15, 0, tzinfo=dt.timezone.utc)
        t_next_day = dt.datetime(2026, 12, 16, 10, 0, 0, tzinfo=dt.timezone.utc)

        with mock.patch.object(engine, "collect_egress", return_value=_make_egress(0.0, 0.0)), \
             mock.patch.object(engine, "send_notifications", return_value=[]), \
             mock.patch.object(engine, "execute_breaker", return_value={"status": "executed", "armed": True, "dry_run": False, "planned": [], "results": []}) as mock_exec:
            # 1. Breach emits warn + break and trips breaker
            with mock.patch.object(engine, "collect_ai_costs", return_value=_make_ai(12.0, 12.0, 10.0, 0.0)):
                r1 = engine.evaluate(cfg, state, dry_run=False, arm_breaker=True, now=t1)
            self.assertEqual({e["key"] for e in r1["events"]}, {"ai_daily_warn", "ai_daily_break"})
            self.assertEqual(mock_exec.call_count, 1)

            # 2. Same day still breached -> deduplicated (0 events, breaker not re-run)
            with mock.patch.object(engine, "collect_ai_costs", return_value=_make_ai(13.0, 13.0, 10.0, 0.0)):
                r2 = engine.evaluate(cfg, state, dry_run=False, arm_breaker=True, now=t2)
            self.assertEqual(r2["events"], [])
            self.assertEqual(r2["status"], "break")
            self.assertEqual(mock_exec.call_count, 1)

            # 3. Recovery (e.g., cap raised to $25) -> emits recovery alerts and clears active AND fired!
            cfg_raised = config.deep_merge(cfg, {"ai": {"daily_usd_cap": 25.0}})
            with mock.patch.object(engine, "collect_ai_costs", return_value=_make_ai(13.0, 13.0, 25.0, 0.0)):
                r3 = engine.evaluate(cfg_raised, state, dry_run=False, arm_breaker=True, now=t3)
            self.assertTrue(all(e["severity"] == "recovery" for e in r3["events"]))
            self.assertEqual({e["key"] for e in r3["events"]}, {"ai_daily_warn", "ai_daily_break"})
            self.assertEqual(state["active"], {})
            self.assertEqual(state["fired"], {})

            # 4. Same day re-breach of the NEW $25 cap MUST fire and trip breaker again!
            with mock.patch.object(engine, "collect_ai_costs", return_value=_make_ai(26.0, 26.0, 25.0, 0.0)):
                r4 = engine.evaluate(cfg_raised, state, dry_run=False, arm_breaker=True, now=t4)
            self.assertEqual({e["key"] for e in r4["events"]}, {"ai_daily_warn", "ai_daily_break"})
            self.assertEqual(mock_exec.call_count, 2)

            # 5. Next day still breached -> daily dedup resets and alerts again
            with mock.patch.object(engine, "collect_ai_costs", return_value=_make_ai(27.0, 27.0, 25.0, 0.0)):
                r5 = engine.evaluate(cfg_raised, state, dry_run=False, arm_breaker=True, now=t_next_day)
            self.assertEqual({e["key"] for e in r5["events"]}, {"ai_daily_warn", "ai_daily_break"})

    def test_forecast_warn_escalating_to_egress_break_does_not_emit_false_recovery(self):
        cfg = config.deep_merge(
            config.DEFAULT_CONFIG,
            {"egress": {"monthly_gib_cap": 100.0, "warn_percent": 80, "break_percent": 95, "forecast_warn_percent": 105}},
        )
        state: dict = {}
        t1 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.timezone.utc)
        t2 = dt.datetime(2026, 12, 10, 12, 5, 0, tzinfo=dt.timezone.utc)

        with mock.patch.object(engine, "collect_ai_costs", return_value=_make_ai(0.0, 0.0)), \
             mock.patch.object(engine, "send_notifications", return_value=[]):
            # First run: forecast warns
            with mock.patch.object(engine, "collect_egress", return_value=_make_egress(50.0, 100.0, 150.0, 150.0)):
                r1 = engine.evaluate(cfg, state, dry_run=True, now=t1)
            self.assertEqual([e["key"] for e in r1["events"]], ["egress_forecast_warn"])

            # Second run: escalates to egress_break -> must NOT emit bogus recovery for egress_forecast_warn
            with mock.patch.object(engine, "collect_egress", return_value=_make_egress(96.0, 100.0, 288.0, 288.0)):
                r2 = engine.evaluate(cfg, state, dry_run=True, now=t2)
            severities = [e["severity"] for e in r2["events"]]
            self.assertNotIn("recovery", severities)
            self.assertIn("egress_break", [e["key"] for e in r2["events"]])

    def test_breaker_cooldown_enforcement_and_expiry_and_no_secret_in_state(self):
        cfg = config.deep_merge(
            config.DEFAULT_CONFIG,
            {
                "egress": {"monthly_gib_cap": 100.0, "warn_percent": 80, "break_percent": 95},
                "ai": {"daily_usd_cap": 10.0, "monthly_usd_cap": 100.0},
                "notifications": {"webhook_secret": "${TEST_WH_SEC}"},
                "breaker": {"action": "command", "command": "/bin/true", "cooldown_seconds": 3600},
            },
        )
        state: dict = {}
        t0 = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.timezone.utc)
        t_within = t0 + dt.timedelta(seconds=600)
        t_after = t0 + dt.timedelta(seconds=3601)

        with mock.patch.dict(os.environ, {"TEST_WH_SEC": "ULTRA_SECRET_DO_NOT_SAVE"}, clear=False), \
             mock.patch.object(engine, "send_notifications", return_value=[]), \
             mock.patch.object(
                 engine,
                 "execute_breaker",
                 return_value={"status": "executed", "armed": True, "dry_run": False, "planned": [], "results": []},
             ) as mock_exec:
            # 1. First break (ai_daily_break) executes breaker and sets last_breaker_ts
            with mock.patch.object(engine, "collect_egress", return_value=_make_egress(10.0)), \
                 mock.patch.object(engine, "collect_ai_costs", return_value=_make_ai(15.0, 15.0, 10.0, 100.0)):
                r1 = engine.evaluate(cfg, state, dry_run=False, arm_breaker=True, now=t0)
            self.assertEqual(r1["breaker"]["status"], "executed")
            self.assertEqual(mock_exec.call_count, 1)

            # 2. Second distinct break (egress_break) within cooldown -> skipped with status="cooldown"
            with mock.patch.object(engine, "collect_egress", return_value=_make_egress(96.0)), \
                 mock.patch.object(engine, "collect_ai_costs", return_value=_make_ai(15.0, 15.0, 10.0, 100.0)):
                r2 = engine.evaluate(cfg, state, dry_run=False, arm_breaker=True, now=t_within)
            self.assertEqual(r2["breaker"]["status"], "cooldown")
            self.assertEqual(r2["breaker"]["cooldown_remaining_seconds"], 3000)
            self.assertEqual(mock_exec.call_count, 1)

            # 3. Third distinct break (ai_monthly_break) AFTER cooldown expiry -> executes again
            with mock.patch.object(engine, "collect_egress", return_value=_make_egress(96.0)), \
                 mock.patch.object(engine, "collect_ai_costs", return_value=_make_ai(15.0, 120.0, 10.0, 100.0)):
                r3 = engine.evaluate(cfg, state, dry_run=False, arm_breaker=True, now=t_after)
            self.assertEqual(r3["breaker"]["status"], "executed")
            self.assertEqual(mock_exec.call_count, 2)

        # Ensure resolved secrets NEVER leak into persisted state or report
        self.assertNotIn("ULTRA_SECRET_DO_NOT_SAVE", json.dumps(state))
        self.assertNotIn("ULTRA_SECRET_DO_NOT_SAVE", json.dumps(r3))


class TestPrometheusMetrics(unittest.TestCase):
    def test_write_prometheus_metrics_format_and_status_codes(self):
        report = {
            "time": "2026-12-26T08:00:00+00:00",
            "status": "warn",
            "metrics": {
                "egress_gib": 85.5,
                "ai_daily_usd": 12.25,
                "ai_monthly_usd": 99.75,
                "egress": {"gib": 85.5, "cap_gib": 100.0, "projected_gib": 115.0},
                "ai": {"daily_usd": 12.25, "monthly_usd": 99.75},
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            prom_path = pathlib.Path(tmp) / "metrics.prom"
            engine.write_prometheus_metrics(report, prom_path)
            content = prom_path.read_text(encoding="utf-8")

        for expected_line in (
            "# TYPE ai_bill_breaker_egress_gib gauge",
            "ai_bill_breaker_egress_gib 85.500000",
            "ai_bill_breaker_egress_cap_gib 100.000000",
            "ai_bill_breaker_egress_projected_gib 115.000000",
            "ai_bill_breaker_ai_daily_usd 12.250000",
            "ai_bill_breaker_ai_monthly_usd 99.750000",
            "ai_bill_breaker_status_code 1",
            "ai_bill_breaker_last_run_timestamp ",
        ):
            self.assertIn(expected_line, content)


class TestCLIAndVerifyScript(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_cli_init_config_preset_validate_and_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "cfg.json"
            code, out, _ = self._run_cli(["--config", str(cfg_path), "--init-config", "--preset", "gcp-free-195g"])
            self.assertEqual(code, 0)
            self.assertTrue(cfg_path.exists())
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(data["egress"]["monthly_gib_cap"], 200.0)
            self.assertEqual(data["breaker"]["action"], "poweroff")

            # Refuses overwrite without --force
            code2, _, err2 = self._run_cli(["--config", str(cfg_path), "--init-config", "--preset", "vultr-1tb"])
            self.assertEqual(code2, engine.EXIT_CONFIG_ERROR)
            self.assertIn("already exists", err2)

            # Succeeds with --force
            code3, _, _ = self._run_cli(["--config", str(cfg_path), "--init-config", "--preset", "vultr-1tb", "--force"])
            self.assertEqual(code3, 0)
            self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["egress"]["monthly_gib_cap"], 1024.0)

            # --validate-config passes
            code_v, out_v, _ = self._run_cli(["--config", str(cfg_path), "--validate-config", "--json"])
            self.assertEqual(code_v, 0)
            self.assertTrue(json.loads(out_v)["valid"])

            # Invalid config returns exit code 2
            cfg_path.write_text(json.dumps({"egress": {"monthly_gib_cap": -5}}), encoding="utf-8")
            code_bad, out_bad, _ = self._run_cli(["--config", str(cfg_path), "--validate-config", "--json"])
            self.assertEqual(code_bad, engine.EXIT_CONFIG_ERROR)
            self.assertFalse(json.loads(out_bad)["valid"])

            # Missing config returns exit code 2
            code_miss, _, _ = self._run_cli(["--config", str(pathlib.Path(tmp) / "nope.json"), "--validate-config"])
            self.assertEqual(code_miss, engine.EXIT_CONFIG_ERROR)

    def test_cli_test_notify_status_reset_and_strict_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "cfg.json"
            state_path = pathlib.Path(tmp) / "state.json"
            prom_path = pathlib.Path(tmp) / "out.prom"
            cfg = config.deep_merge(
                config.DEFAULT_CONFIG,
                {
                    "egress": {"monthly_gib_cap": 100.0, "warn_percent": 80, "break_percent": 95},
                    "ai": {"daily_usd_cap": 10.0, "monthly_usd_cap": 100.0},
                    "notifications": {"ntfy_url": "https://ntfy.example.invalid/test"},
                    "state_file": str(state_path),
                },
            )
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

            # --test-notify --dry-run (zero HTTP)
            with mock.patch.object(notify.urllib.request, "urlopen") as mock_open:
                code_tn, out_tn, _ = self._run_cli(["--config", str(cfg_path), "--test-notify", "--dry-run", "--json"])
                mock_open.assert_not_called()
            self.assertEqual(code_tn, 0)
            tn_data = json.loads(out_tn)
            self.assertEqual(tn_data["deliveries"][0]["channel"], "ntfy")
            self.assertTrue(tn_data["deliveries"][0]["dry_run"])

            # --check-once --strict-exit: OK (0), WARN (10), BREAK (20)
            with mock.patch.object(engine, "collect_ai_costs", return_value=_make_ai(0.0, 0.0, 10.0, 100.0)):
                with mock.patch.object(engine, "collect_egress", return_value=_make_egress(10.0, 100.0, 20.0, 20.0)):
                    c0, o0, _ = self._run_cli(
                        ["--config", str(cfg_path), "--check-once", "--dry-run", "--strict-exit", "--json", "--prom-out", str(prom_path)]
                    )
                self.assertEqual(c0, engine.EXIT_OK)
                self.assertEqual(json.loads(o0)["status"], "ok")
                self.assertTrue(prom_path.exists())

                with mock.patch.object(engine, "collect_egress", return_value=_make_egress(85.0, 100.0, 90.0, 90.0)):
                    c10, o10, _ = self._run_cli(
                        ["--config", str(cfg_path), "--check-once", "--dry-run", "--strict-exit", "--json"]
                    )
                self.assertEqual(c10, engine.EXIT_WARN)
                self.assertEqual(json.loads(o10)["status"], "warn")

                with mock.patch.object(engine, "collect_egress", return_value=_make_egress(98.0, 100.0, 150.0, 150.0)):
                    c20, o20, _ = self._run_cli(
                        ["--config", str(cfg_path), "--check-once", "--dry-run", "--strict-exit", "--json"]
                    )
                self.assertEqual(c20, engine.EXIT_BREAK)
                self.assertEqual(json.loads(o20)["status"], "break")

            # --status renders dashboard and JSON
            c_st, o_st, _ = self._run_cli(["--config", str(cfg_path), "--status"])
            self.assertEqual(c_st, 0)
            self.assertIn("BREAK [TRIPPED]", o_st)

            # Seed egress_proc_tracker then test --reset-state preserves it, while --reset-all wipes it
            st = json.loads(state_path.read_text(encoding="utf-8"))
            st["egress_proc_tracker"] = {"month": "2026-12", "total_bytes": 12345, "last_counters": {"eth0": 12345}}
            state_path.write_text(json.dumps(st), encoding="utf-8")

            c_rs, _, _ = self._run_cli(["--config", str(cfg_path), "--reset-state"])
            self.assertEqual(c_rs, 0)
            after_rs = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn("egress_proc_tracker", after_rs)
            self.assertNotIn("fired", after_rs)
            self.assertNotIn("active", after_rs)

            c_ra, _, _ = self._run_cli(["--config", str(cfg_path), "--reset-all"])
            self.assertEqual(c_ra, 0)
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), {})

    def test_cli_version_subprocess(self):
        proc = subprocess.run(
            [sys.executable, str(ENTRY_SCRIPT), "--version"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn(f"ai-bill-breaker {__version__}", proc.stdout)

    def test_verify_webhook_sig_cli(self):
        payload = b'{"key":"egress_break","severity":"break"}'
        secret = "cli-verify-secret"
        ts = 1735200000
        hdrs = notify.build_webhook_headers(payload, secret, timestamp=ts)
        sig_v2 = hdrs["X-Bill-Breaker-Signature-V2"]
        sig_legacy = hdrs["X-Bill-Breaker-Signature"]

        # 1. Valid V2 via stdin -> exit 0
        p_ok = subprocess.run(
            [sys.executable, str(VERIFY_SCRIPT), "--secret", secret, "--sig-v2", sig_v2, "--now", str(ts + 60)],
            input=payload,
            capture_output=True,
        )
        self.assertEqual(p_ok.returncode, 0)
        self.assertIn(b"OK:", p_ok.stdout)

        # 2. Replay window rejection -> exit 1
        p_replay = subprocess.run(
            [sys.executable, str(VERIFY_SCRIPT), "--secret", secret, "--sig-v2", sig_v2, "--max-age", "300", "--now", str(ts + 500)],
            input=payload,
            capture_output=True,
        )
        self.assertEqual(p_replay.returncode, 1)
        self.assertIn(b"replay", p_replay.stderr)

        # 3. Downgrade rejection (expired V2 + valid legacy) -> exit 1
        p_downgrade = subprocess.run(
            [
                sys.executable,
                str(VERIFY_SCRIPT),
                "--secret",
                secret,
                "--sig-v2",
                sig_v2,
                "--sig-legacy",
                sig_legacy,
                "--now",
                str(ts + 500),
            ],
            input=payload,
            capture_output=True,
        )
        self.assertEqual(p_downgrade.returncode, 1)

        # 4. Valid legacy fallback from file -> exit 0
        with tempfile.TemporaryDirectory() as tmp:
            pf = pathlib.Path(tmp) / "payload.json"
            pf.write_bytes(payload)
            p_leg = subprocess.run(
                [sys.executable, str(VERIFY_SCRIPT), str(pf), "--secret", secret, "--sig-legacy", sig_legacy],
                capture_output=True,
            )
            self.assertEqual(p_leg.returncode, 0)

        # 5. Negative --max-age rejected with exit 2 (fail closed!)
        p_neg = subprocess.run(
            [sys.executable, str(VERIFY_SCRIPT), "--secret", secret, "--sig-v2", sig_v2, "--max-age", "-1", "--now", str(ts)],
            input=payload,
            capture_output=True,
        )
        self.assertEqual(p_neg.returncode, 2)


if __name__ == "__main__":
    unittest.main()
