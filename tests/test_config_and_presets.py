"""Tests for configuration defaults, merging, presets, secret resolution, and validation."""

from __future__ import annotations

import copy
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from bill_breaker_pkg import config


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


class TestConfigMergeAndIO(unittest.TestCase):
    def test_deep_merge_preserves_inputs_and_merges_nested_dicts(self):
        base = {"a": {"x": 1, "y": 2}, "b": [1, 2]}
        override = {"a": {"y": 99, "z": 3}, "b": [4]}
        base_copy = copy.deepcopy(base)
        override_copy = copy.deepcopy(override)

        merged = config.deep_merge(base, override)
        self.assertEqual(merged, {"a": {"x": 1, "y": 99, "z": 3}, "b": [4]})
        self.assertEqual(base, base_copy)
        self.assertEqual(override, override_copy)

        # Mutating merged must not affect base or override
        merged["a"]["x"] = 999
        merged["b"].append(5)
        self.assertEqual(base["a"]["x"], 1)
        self.assertEqual(override["b"], [4])

    def test_deep_merge_replaces_non_dict_with_dict_and_vice_versa(self):
        self.assertEqual(config.deep_merge({"a": 1}, {"a": {"nested": True}}), {"a": {"nested": True}})
        self.assertEqual(config.deep_merge({"a": {"nested": True}}, {"a": "flat"}), {"a": "flat"})

    def test_save_json_atomic_and_load_json_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = pathlib.Path(tmp) / "sub" / "cfg.json"
            payload = {"hello": "world", "nested": {"n": 42}}
            config.save_json_atomic(target, payload)
            self.assertTrue(target.exists())
            loaded = config.load_json(target, {})
            self.assertEqual(loaded, payload)

    def test_load_json_returns_default_copy_on_missing_or_corrupt_file(self):
        default = {"fallback": [1]}
        with tempfile.TemporaryDirectory() as tmp:
            missing = pathlib.Path(tmp) / "does_not_exist.json"
            res = config.load_json(missing, default)
            self.assertEqual(res, default)
            res["fallback"].append(2)
            self.assertEqual(default["fallback"], [1])

            corrupt = pathlib.Path(tmp) / "bad.json"
            corrupt.write_text("{not valid json", encoding="utf-8")
            self.assertEqual(config.load_json(corrupt, default), default)

    def test_load_config_merges_over_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "cfg.json"
            cfg_path.write_text(json.dumps({"egress": {"monthly_gib_cap": 500.0}}), encoding="utf-8")
            loaded = config.load_config(cfg_path)
            self.assertEqual(loaded["egress"]["monthly_gib_cap"], 500.0)
            self.assertEqual(loaded["egress"]["warn_percent"], config.DEFAULT_CONFIG["egress"]["warn_percent"])
            self.assertEqual(loaded["ai"]["daily_usd_cap"], config.DEFAULT_CONFIG["ai"]["daily_usd_cap"])


class TestSecretResolution(unittest.TestCase):
    def test_resolve_secret_env_prefix_and_inline_placeholders(self):
        with mock.patch.dict(os.environ, {"TEST_TOKEN": "tok-123", "TEST_HOST": "alerts.example.invalid"}, clear=False):
            self.assertEqual(config.resolve_secret("env:TEST_TOKEN"), "tok-123")
            self.assertEqual(config.resolve_secret("env:UNSET_VAR_XYZ_999"), "")
            self.assertEqual(config.resolve_secret("env:"), "")
            self.assertEqual(
                config.resolve_secret("https://${TEST_HOST}/hook?k=${TEST_TOKEN}"),
                "https://alerts.example.invalid/hook?k=tok-123",
            )
            self.assertEqual(config.resolve_secret("${UNSET_VAR_XYZ_999}"), "")
            self.assertEqual(config.resolve_secret("plain-literal"), "plain-literal")
            self.assertEqual(config.resolve_secret(""), "")

    def test_resolve_secret_file_reference(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret_file = pathlib.Path(tmp) / "secret.txt"
            secret_file.write_text("  super-secret-value\n", encoding="utf-8")
            self.assertEqual(config.resolve_secret(f"file:{secret_file}"), "super-secret-value")
            self.assertEqual(config.resolve_secret(f"file:{tmp}/missing.txt"), "")
            self.assertEqual(config.resolve_secret("file:"), "")

    def test_resolve_config_secrets_resolves_all_supported_fields_without_mutating_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec_path = pathlib.Path(tmp) / "hook.secret"
            sec_path.write_text("file-hmac-secret\n", encoding="utf-8")

            raw_cfg = config.deep_merge(
                config.DEFAULT_CONFIG,
                {
                    "notifications": {
                        "webhook_url": "https://hooks.example.invalid/${HOOK_ID}",
                        "webhook_secret": f"file:{sec_path}",
                        "ntfy_token": "env:NTFY_TOK",
                    },
                    "ai": {
                        "providers": [
                            {
                                "name": "openai",
                                "type": "openai",
                                "api_key": "${OPENAI_KEY}",
                                "headers": {"X-Org": "env:ORG_ID"},
                            }
                        ],
                        "usage_urls": [
                            "https://usage.example.invalid/${USAGE_PATH}",
                            {
                                "url": "https://usage.example.invalid/v2",
                                "bearer_token": "env:USAGE_TOK",
                                "headers": {"X-Api-Key": "${USAGE_HDR}"},
                            },
                        ],
                    },
                },
            )
            before = copy.deepcopy(raw_cfg)
            env_vars = {
                "HOOK_ID": "abc",
                "NTFY_TOK": "ntfy-99",
                "OPENAI_KEY": "sk-test-openai",
                "ORG_ID": "org-77",
                "USAGE_PATH": "daily",
                "USAGE_TOK": "bearer-44",
                "USAGE_HDR": "hdr-55",
            }
            with mock.patch.dict(os.environ, env_vars, clear=False):
                resolved = config.resolve_config_secrets(raw_cfg)

            self.assertEqual(raw_cfg, before)
            self.assertEqual(resolved["notifications"]["webhook_url"], "https://hooks.example.invalid/abc")
            self.assertEqual(resolved["notifications"]["webhook_secret"], "file-hmac-secret")
            self.assertEqual(resolved["notifications"]["ntfy_token"], "ntfy-99")
            self.assertEqual(resolved["ai"]["providers"][0]["api_key"], "sk-test-openai")
            self.assertEqual(resolved["ai"]["providers"][0]["headers"]["X-Org"], "org-77")
            self.assertEqual(resolved["ai"]["usage_urls"][0], "https://usage.example.invalid/daily")
            self.assertEqual(resolved["ai"]["usage_urls"][1]["bearer_token"], "bearer-44")
            self.assertEqual(resolved["ai"]["usage_urls"][1]["headers"]["X-Api-Key"], "hdr-55")


class TestPresetsAndValidation(unittest.TestCase):
    def test_all_four_presets_valid_and_isolated(self):
        expected_presets = ("gcp-free-195g", "vultr-1tb", "ai-api-guard", "full-stack")
        for name in expected_presets:
            with self.subTest(preset=name):
                preset_cfg = config.get_preset_config(name)
                errors, warnings = config.validate_config(preset_cfg)
                self.assertEqual(errors, [], f"Preset {name} had errors: {errors}")
                self.assertEqual(warnings, [], f"Preset {name} had warnings: {warnings}")
                # Mutating returned dict does not pollute PRESETS
                preset_cfg["egress"]["monthly_gib_cap"] = -999
                fresh = config.get_preset_config(name)
                self.assertNotEqual(fresh["egress"]["monthly_gib_cap"], -999)

        with self.assertRaises(ValueError):
            config.get_preset_config("nonexistent-preset")

    def test_all_example_configs_validate_with_zero_errors(self):
        example_files = sorted((REPO_ROOT / "examples").glob("*.json"))
        self.assertEqual(len(example_files), 3)
        for path in example_files:
            with self.subTest(example=path.name):
                cfg = config.load_config(path)
                errors, warnings = config.validate_config(cfg)
                self.assertEqual(errors, [], f"{path.name} errors: {errors}")
                self.assertEqual(warnings, [], f"{path.name} warnings: {warnings}")

    def test_validate_config_catches_errors(self):
        errors, _ = config.validate_config("not-a-dict")  # type: ignore[arg-type]
        self.assertTrue(errors)

        bad_cfg = config.deep_merge(
            config.DEFAULT_CONFIG,
            {
                "egress": {
                    "monthly_gib_cap": -10,
                    "warn_percent": 95,
                    "break_percent": 80,
                    "forecast_warn_percent": -5,
                    "direction": "sideways",
                    "billing_cycle_day": 31,
                    "interfaces": "eth0",
                },
                "ai": {
                    "daily_usd_cap": -1,
                    "monthly_usd_cap": float("nan"),
                    "warn_percent": 150,
                    "input_usd_per_1k_tokens": -0.01,
                    "providers": "not-a-list",
                },
                "breaker": {
                    "action": "nuke-planet",
                    "actions": ["valid-nope"],
                    "cooldown_seconds": -1,
                    "command_timeout_seconds": float("inf"),
                    "ufw_ssh_port": 70000,
                },
                "notifications": {
                    "timeout_seconds": 0,
                    "retries": -2,
                },
                "interval_seconds": 0,
            },
        )
        errors, _ = config.validate_config(bad_cfg)
        joined = "\n".join(errors)
        for expected_substr in (
            "monthly_gib_cap",
            "forecast_warn_percent",
            "egress.direction",
            "billing_cycle_day",
            "egress.interfaces",
            "daily_usd_cap",
            "monthly_usd_cap",
            "input_usd_per_1k_tokens",
            "ai.providers",
            "breaker.action",
            "breaker.actions[0]",
            "breaker.cooldown_seconds",
            "breaker.command_timeout_seconds",
            "breaker.ufw_ssh_port",
            "notifications.timeout_seconds",
            "notifications.retries",
            "interval_seconds",
        ):
            self.assertIn(expected_substr, joined)

    def test_validate_config_threshold_ordering_and_ai_warn_range(self):
        cfg = config.deep_merge(
            config.DEFAULT_CONFIG,
            {
                "egress": {"monthly_gib_cap": 100, "warn_percent": 95, "break_percent": 90},
                "ai": {"daily_usd_cap": 10, "warn_percent": 0},
            },
        )
        errors, _ = config.validate_config(cfg)
        self.assertEqual(len(errors), 2)
        self.assertTrue(any("0 < warn_percent < break_percent <= 100" in e for e in errors))
        self.assertTrue(any("ai.warn_percent" in e for e in errors))

    def test_validate_config_warnings_for_incomplete_breaker_targets(self):
        cfg = config.deep_merge(
            config.DEFAULT_CONFIG,
            {
                "breaker": {
                    "action": "none",
                    "actions": ["disable-container", "systemd-stop", "command"],
                    "container": "",
                    "containers": [],
                    "systemd_units": [],
                    "command": "",
                }
            },
        )
        errors, warnings = config.validate_config(cfg)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 3)

    def test_validate_config_warns_on_world_readable_literal_secrets_on_posix(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "cfg.json"
            cfg_path.write_text("{}", encoding="utf-8")

            literal_cfg = config.deep_merge(
                config.DEFAULT_CONFIG,
                {"notifications": {"webhook_secret": "hardcoded-secret-value"}},
            )
            env_cfg = config.deep_merge(
                config.DEFAULT_CONFIG,
                {"notifications": {"webhook_secret": "${WEBHOOK_SECRET}"}},
            )

            fake_stat_644 = mock.MagicMock(st_mode=0o100644)
            fake_stat_600 = mock.MagicMock(st_mode=0o100600)

            with mock.patch.object(config.os, "name", "posix"):
                with mock.patch.object(pathlib.Path, "stat", return_value=fake_stat_644):
                    _, warnings_644 = config.validate_config(literal_cfg, config_path=cfg_path)
                    self.assertTrue(any("chmod 600" in w for w in warnings_644))

                    _, warnings_env = config.validate_config(env_cfg, config_path=cfg_path)
                    self.assertEqual(warnings_env, [])

                with mock.patch.object(pathlib.Path, "stat", return_value=fake_stat_600):
                    _, warnings_600 = config.validate_config(literal_cfg, config_path=cfg_path)
                    self.assertEqual(warnings_600, [])


if __name__ == "__main__":
    unittest.main()
