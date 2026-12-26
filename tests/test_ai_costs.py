"""Tests for AI cost tracking: JSONL/.gz logs, model pricing, usage URLs, and provider adapters."""

from __future__ import annotations

import datetime as dt
import gzip
import io
import json
import pathlib
import tempfile
import unittest
import urllib.error
from unittest import mock

from bill_breaker_pkg import ai_costs, config


def _fake_http_response(payload: object) -> mock.MagicMock:
    raw = json.dumps(payload).encode("utf-8")
    resp = mock.MagicMock()
    resp.__enter__.return_value = io.BytesIO(raw)
    resp.__exit__.return_value = False
    return resp


class TestModelPricingResolution(unittest.TestCase):
    def test_longest_prefix_provider_prefix_and_overrides(self):
        defaults = (0.001, 0.002, 0.0005)

        # Longest prefix: gpt-4o-mini-2024-07-18 matches gpt-4o-mini, not gpt-4o
        self.assertEqual(
            ai_costs.resolve_model_rates("gpt-4o-mini-2024-07-18", defaults),
            (0.00015, 0.0006, 0.000075),
        )
        # Provider prefix stripped cleanly
        self.assertEqual(
            ai_costs.resolve_model_rates("openai/gpt-4o-mini", defaults),
            (0.00015, 0.0006, 0.000075),
        )
        # Exact match
        self.assertEqual(
            ai_costs.resolve_model_rates("claude-sonnet-4", defaults),
            (0.003, 0.015, 0.0003),
        )
        # Unknown model falls back to defaults
        self.assertEqual(
            ai_costs.resolve_model_rates("custom-unlisted-model", defaults),
            defaults,
        )
        # Full custom override
        custom = {"custom-model": {"input": 0.05, "output": 0.10, "cached_input": 0.01}}
        self.assertEqual(
            ai_costs.resolve_model_rates("custom-model-v2", defaults, model_pricing=custom),
            (0.05, 0.10, 0.01),
        )
        # Partial override on built-in model preserves remaining built-in fields
        partial = {"gpt-4o": {"input": 0.005}}
        self.assertEqual(
            ai_costs.resolve_model_rates("gpt-4o", defaults, model_pricing=partial),
            (0.005, 0.01, 0.00125),
        )


class TestJsonlCosts(unittest.TestCase):
    def test_jsonl_gz_glob_cached_tokens_and_corrupt_lines(self):
        now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.timezone.utc)
        epoch_today_ms = int(dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            # Subdirectory matching glob must be ignored without error
            (root / "usage-subdir.jsonl").mkdir()

            plain_log = root / "usage-1.jsonl"
            plain_lines = [
                # Direct cost today
                json.dumps({"timestamp": "2026-12-15T01:00:00Z", "model": "gpt-4o", "cost_usd": 2.50}),
                # Token-derived with cached tokens (OpenAI prompt_tokens_details)
                # gpt-4o: uncached=600*0.0025/1000=0.0015, cached=400*0.00125/1000=0.0005, out=1000*0.01/1000=0.01 -> 0.012
                json.dumps(
                    {
                        "created_at": epoch_today_ms,
                        "model": "gpt-4o-2024-08-06",
                        "usage": {
                            "prompt_tokens": 1000,
                            "completion_tokens": 1000,
                            "prompt_tokens_details": {"cached_tokens": 400},
                        },
                    }
                ),
                # Corrupt lines that must be safely skipped (never poison totals!)
                "{not valid json",
                json.dumps(["a", "list"]),
                json.dumps({"timestamp": "2026-12-15T02:00:00Z", "cost_usd": "NaN"}),
                json.dumps({"timestamp": "2026-12-15T02:00:00Z", "cost_usd": "Infinity"}),
                json.dumps({"cost_usd": 99.0}),  # missing timestamp
            ]
            plain_log.write_text("\n".join(plain_lines) + "\n", encoding="utf-8")

            gz_log = root / "usage-2.jsonl.gz"
            gz_lines = [
                # Earlier this month (not today) with cache_read_input_tokens
                # claude-sonnet-4: uncached=0 (1000-1000), cached=1000*0.0003/1000=0.0003, out=1000*0.015/1000=0.015 -> 0.0153
                json.dumps(
                    {
                        "time": "2026-12-02T10:00:00Z",
                        "model": "claude-sonnet-4",
                        "usage": {
                            "input_tokens": 1000,
                            "output_tokens": 1000,
                            "cache_read_input_tokens": 1000,
                        },
                    }
                ),
                # Prior month -> ignored for both daily and monthly
                json.dumps({"date": "2026-11-30", "model": "gpt-4o", "cost": 50.0}),
                # Timezone offset crossing into UTC 2026-12-15
                json.dumps({"timestamp": "2026-12-14T23:30:00-02:00", "model": "gpt-4o", "cost_usd": 1.0}),
            ]
            with gzip.open(gz_log, "wt", encoding="utf-8") as fh:
                fh.write("\n".join(gz_lines) + "\n")

            res = ai_costs.read_jsonl_costs(
                [str(root / "usage-*.jsonl*")],
                (0.0, 0.0, 0.0),
                now=now,
            )

            self.assertEqual(res["errors"], [])
            self.assertAlmostEqual(res["daily_usd"], 2.50 + 0.012 + 1.0, places=6)
            self.assertAlmostEqual(res["monthly_usd"], 2.50 + 0.012 + 1.0 + 0.0153, places=6)
            self.assertIn("gpt-4o", res["by_model"])
            self.assertIn("claude-sonnet-4", res["by_model"])

    def test_corrupt_gzip_file_records_error_without_crashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_gz = pathlib.Path(tmp) / "broken.jsonl.gz"
            bad_gz.write_bytes(b"not a valid gzip stream")
            res = ai_costs.read_jsonl_costs([str(bad_gz)], (0.0, 0.0, 0.0))
            self.assertEqual(res["daily_usd"], 0.0)
            self.assertEqual(len(res["errors"]), 1)


class TestUsageUrlsAndProviders(unittest.TestCase):
    def test_fetch_usage_urls_string_and_authenticated_dict_and_error_redaction(self):
        now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.timezone.utc)
        seen_requests = []

        def fake_urlopen(req, timeout=15):
            seen_requests.append((req.full_url, dict(req.header_items())))
            if "summary" in req.full_url:
                return _fake_http_response({"daily_usd": 3.5, "monthly_usd": 20.0})
            if "records" in req.full_url:
                return _fake_http_response(
                    {
                        "items": [
                            {"timestamp": "2026-12-15T08:00:00Z", "cost_usd": 1.25},
                            {"timestamp": "2026-12-03T08:00:00Z", "cost": 4.75},
                            {"timestamp": "2026-11-01T08:00:00Z", "cost_usd": 100.0},
                        ]
                    }
                )
            raise urllib.error.URLError("upstream failed for secret-tok-xyz")

        urls = [
            "https://usage.example.invalid/summary",
            {
                "url": "https://usage.example.invalid/records",
                "bearer_token": "my-usage-bearer",
                "headers": {"X-Custom": "val"},
            },
            {
                "url": "https://user:pass@usage.example.invalid/fail?api_key=query-secret-999",
                "token": "secret-tok-xyz",
            },
            "file:///etc/passwd",
        ]

        with mock.patch.object(ai_costs.urllib.request, "urlopen", side_effect=fake_urlopen):
            res = ai_costs.fetch_usage_url_costs(urls, now=now)

        self.assertAlmostEqual(res["daily_usd"], 4.75, places=6)
        self.assertAlmostEqual(res["monthly_usd"], 26.0, places=6)
        self.assertEqual(len(res["errors"]), 2)
        joined_errors = "\n".join(res["errors"])
        # Secrets & URL credentials/query params MUST be redacted!
        self.assertNotIn("query-secret-999", joined_errors)
        self.assertNotIn("user:pass", joined_errors)
        self.assertNotIn("secret-tok-xyz", joined_errors)
        self.assertIn("http/https", joined_errors)
        # Verify bearer header sent on dict entry
        rec_headers = {k.lower(): v for k, v in seen_requests[1][1].items()}
        self.assertEqual(rec_headers.get("authorization"), "Bearer my-usage-bearer")
        self.assertEqual(rec_headers.get("x-custom"), "val")

    def test_fetch_provider_costs_all_adapters_disabled_and_errors(self):
        now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.timezone.utc)
        day_ts = int(dt.datetime(2026, 12, 15, 0, 0, 0, tzinfo=dt.timezone.utc).timestamp())
        earlier_ts = int(dt.datetime(2026, 12, 5, 0, 0, 0, tzinfo=dt.timezone.utc).timestamp())

        captured_headers: dict[str, dict[str, str]] = {}

        def fake_urlopen(req, timeout=15):
            hdrs = {k.lower(): v for k, v in req.header_items()}
            if "api.openai.com" in req.full_url:
                captured_headers["openai"] = hdrs
                return _fake_http_response(
                    {
                        "data": [
                            {"start_time": earlier_ts, "results": [{"amount": {"value": 4.0}}]},
                            {"start_time": day_ts, "results": [{"amount": {"value": 1.5}}]},
                        ]
                    }
                )
            if "openrouter.ai" in req.full_url:
                captured_headers["openrouter"] = hdrs
                return _fake_http_response({"data": {"usage_daily": 2.0, "usage_monthly": 10.0}})
            if "api.anthropic.com" in req.full_url:
                captured_headers["anthropic"] = hdrs
                return _fake_http_response(
                    {
                        "data": [
                            {
                                "starting_at": "2026-12-15T00:00:00Z",
                                "results": [{"amount": 350, "unit": "cents"}],
                            },
                            {
                                "starting_at": "2026-12-04T00:00:00Z",
                                "results": [{"amount_usd": 6.5}],
                            },
                        ]
                    }
                )
            if "prism.example.invalid" in req.full_url:
                captured_headers["prism"] = hdrs
                return _fake_http_response({"data": {"today_usd": 0.75, "month_usd": 3.25}})
            if "broken.example.invalid" in req.full_url:
                raise urllib.error.HTTPError(
                    req.full_url, 502, "Bad Gateway sk-broken-secret", {}, None
                )
            raise AssertionError(f"Unexpected URL called: {req.full_url}")

        providers = [
            {"name": "openai", "type": "openai", "enabled": True, "api_key": "sk-openai-test"},
            {"name": "openrouter", "type": "openrouter", "enabled": True, "api_key": "sk-or-test"},
            {"name": "anthropic", "type": "anthropic", "enabled": True, "api_key": "sk-ant-test"},
            {
                "name": "prism-gw",
                "type": "prism",
                "enabled": True,
                "url": "https://prism.example.invalid/usage",
                "bearer_token": "prism-tok",
            },
            # Disabled provider MUST NOT be called
            {
                "name": "disabled-prov",
                "type": "openai",
                "enabled": False,
                "base_url": "https://never-called.example.invalid",
                "api_key": "sk-never",
            },
            # Missing key -> error without HTTP call
            {"name": "no-key", "type": "openai", "enabled": True, "api_key": ""},
            # HTTP error with secret -> error with secret redacted
            {
                "name": "broken",
                "type": "openai",
                "enabled": True,
                "base_url": "https://broken.example.invalid",
                "api_key": "sk-broken-secret",
            },
            # Unsupported provider type -> error
            {"name": "mystery", "type": "unsupported-xyz", "enabled": True},
        ]

        with mock.patch.object(ai_costs.urllib.request, "urlopen", side_effect=fake_urlopen):
            res = ai_costs.fetch_provider_costs(providers, now=now)

        # Totals:
        # openai: 1.5 / 5.5
        # openrouter: 2.0 / 10.0
        # anthropic: 3.5 / 10.0
        # prism: 0.75 / 3.25
        self.assertAlmostEqual(res["daily_usd"], 7.75, places=6)
        self.assertAlmostEqual(res["monthly_usd"], 28.75, places=6)
        self.assertEqual(set(res["by_provider"].keys()), {"openai", "openrouter", "anthropic", "prism-gw"})
        self.assertEqual(captured_headers["openai"]["authorization"], "Bearer sk-openai-test")
        self.assertEqual(captured_headers["openrouter"]["authorization"], "Bearer sk-or-test")
        self.assertEqual(captured_headers["anthropic"]["x-api-key"], "sk-ant-test")
        self.assertEqual(captured_headers["anthropic"]["anthropic-version"], "2023-06-01")
        self.assertEqual(captured_headers["prism"]["authorization"], "Bearer prism-tok")
        self.assertEqual(len(res["errors"]), 3)
        self.assertNotIn("sk-broken-secret", "\n".join(res["errors"]))

    def test_collect_ai_costs_combines_all_sources_and_computes_percentages(self):
        cfg = config.deep_merge(
            config.DEFAULT_CONFIG,
            {"ai": {"daily_usd_cap": 20.0, "monthly_usd_cap": 100.0}},
        )
        with mock.patch.object(
            ai_costs,
            "read_jsonl_costs",
            return_value={"daily_usd": 2.0, "monthly_usd": 10.0, "by_model": {"gpt-4o": 10.0}, "records_parsed": 1, "errors": []},
        ), mock.patch.object(
            ai_costs,
            "fetch_usage_url_costs",
            return_value={"daily_usd": 3.0, "monthly_usd": 15.0, "errors": []},
        ), mock.patch.object(
            ai_costs,
            "fetch_provider_costs",
            return_value={"daily_usd": 5.0, "monthly_usd": 25.0, "by_provider": {"openrouter": {"daily_usd": 5.0, "monthly_usd": 25.0}}, "errors": []},
        ):
            res = ai_costs.collect_ai_costs(cfg)

        self.assertAlmostEqual(res["daily_usd"], 10.0)
        self.assertAlmostEqual(res["monthly_usd"], 50.0)
        self.assertAlmostEqual(res["daily_percent"], 50.0)
        self.assertAlmostEqual(res["monthly_percent"], 50.0)
        self.assertEqual(res["by_model"], {"gpt-4o": 10.0})
        self.assertIn("openrouter", res["by_provider"])


if __name__ == "__main__":
    unittest.main()
