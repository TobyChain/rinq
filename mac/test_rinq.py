from __future__ import annotations

import io
import os
import json
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from contextlib import redirect_stderr
from pathlib import Path

os.environ["RINQ_HOME"] = tempfile.mkdtemp(prefix="rinq-test-")
# Isolate collector tests from the user's real credentials/network.
os.environ["RINQ_CCSWITCH_DB"] = os.path.join(os.environ["RINQ_HOME"], "no-ccswitch.db")
os.environ["RINQ_CODEX_AUTH"] = os.path.join(os.environ["RINQ_HOME"], "no-auth.json")
os.environ["ZCODE_HOME"] = os.path.join(os.environ["RINQ_HOME"], "no-zcode")
os.environ["PI_CODING_AGENT_DIR"] = os.path.join(os.environ["RINQ_HOME"], "no-omp")

from rinq import collectors, events, focus, integrations, sources, state as state_mod  # noqa: E402
from rinq import usage
from rinq.server import Handler, ThreadingHTTPServer  # noqa: E402


class EventTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = {"push": {}}

    def test_invalid_state(self) -> None:
        s = state_mod.blank_state()
        with self.assertRaises(ValueError):
            events.apply_event(s, {"state": "nope", "title": "x"}, self.cfg)

    def test_focus_countdown(self) -> None:
        s = state_mod.blank_state()
        focus.start_focus(s)
        cfg = {"focus": {"breakEveryMins": 50}}
        f = focus.current_focus(s, cfg)
        self.assertEqual(f["mode"], "focus")
        self.assertLessEqual(f["remainingMins"], 50)

    def test_clamp(self) -> None:
        self.assertEqual(state_mod.clamp_pct(140), 100)
        self.assertEqual(state_mod.clamp_pct(-5), 0)
        self.assertIsNone(state_mod.clamp_pct(None))

    def test_codex_hook_posts_turn_complete(self) -> None:
        from rinq import cli

        recorded = {}
        original_post = cli._post
        cli._post = lambda _path, payload: recorded.update(payload) or {"ok": True}
        try:
            args = type("Args", (), {"payload": json.dumps({
                "type": "agent-turn-complete",
                "thread-id": "codex-thread-1",
                "cwd": "/tmp/codex-thread",
            })})()
            self.assertEqual(cli.cmd_hook_codex(args), 0)
        finally:
            cli._post = original_post

        self.assertEqual(recorded["state"], "idle")
        self.assertEqual(recorded["source"], "codex")


class CollectorTests(unittest.TestCase):
    def test_no_key_returns_no_rings(self) -> None:
        os.environ.pop("DEEPSEEK_API_KEY", None)
        self.assertEqual(collectors._deepseek({"balanceFull": {"deepseek": 20.0}}), [])
        self.assertEqual(collectors._minimax({}), [])
        self.assertEqual(collectors._codex({}), [])

    def test_unconfigured_collectors_are_hidden_and_sorted(self) -> None:
        # No credentials in the test env -> real collectors emit nothing.
        cfg = {"collectors": ["codex", "minimax", "deepseek"], "ringOrder": ["deepseek-balance"]}
        rings = collectors.collect(cfg)
        self.assertEqual(rings, [])

    def test_cancelled_vendor_is_not_collected_even_with_a_credential(self) -> None:
        from rinq import settings_api
        cfg = {"collectors": ["anthropic"], "keys": {"anthropic": "test-key"},
               "trackingOff": ["anthropic"]}
        self.assertEqual(collectors.collect(cfg), [])
        original = integrations.discover_integrations
        integrations.discover_integrations = lambda **_kwargs: []
        try:
            vendor = next(v for v in settings_api.public_settings(cfg)["vendors"]
                          if v["id"] == "anthropic")
        finally:
            integrations.discover_integrations = original
        # The credential is still reported so the UI can offer "Resume".
        self.assertTrue(vendor["hasCredential"])
        self.assertFalse(vendor["tracking"])
        self.assertNotIn("test-key", json.dumps(vendor))

    def test_cancel_flag_only_affects_the_named_vendor(self) -> None:
        cfg = {"collectors": [], "keys": {"anthropic": "test-key", "xiaomi": "test-key"},
               "trackingOff": ["anthropic"], "ringOrder": []}
        self.assertEqual([r["id"] for r in collectors.collect(cfg)], ["xiaomi-status"])

    def test_mock_rings_respect_the_cancel_flag(self) -> None:
        cfg = {"collectors": ["mock"], "trackingOff": ["deepseek"]}
        ids = [r["id"] for r in collectors.collect(cfg)]
        self.assertNotIn("deepseek-balance", ids)
        self.assertIn("openai-api", ids)

    def test_legacy_enabled_provider_without_credential_stays_hidden(self) -> None:
        cfg = {"collectors": ["anthropic"], "enabled": {"anthropic": True}, "ringOrder": []}
        rings = collectors.collect(cfg)
        self.assertEqual(rings, [])

    def test_cancel_and_resume_patch_write_only_the_cancellation(self) -> None:
        from rinq import settings_api
        cfg = {"keys": {}, "trackingOff": [], "ringOrder": []}
        settings_api.apply_public_settings(cfg, {"tracking": {"jina": False}})
        self.assertEqual(cfg["trackingOff"], ["jina"])
        settings_api.apply_public_settings(cfg, {"tracking": {"jina": True}})
        self.assertEqual(cfg["trackingOff"], [])

    def test_saving_a_key_resumes_cancelled_tracking(self) -> None:
        from rinq import settings_api
        cfg = {"keys": {}, "trackingOff": ["jina"], "ringOrder": []}
        settings_api.apply_public_settings(cfg, {"keys": {"jina": "new-key"}})
        self.assertEqual(cfg["keys"], {"jina": "new-key"})
        self.assertEqual(cfg["trackingOff"], [])

    def test_retired_enabled_map_does_not_cancel_tracking(self) -> None:
        # Older builds wrote enabled: {vendor: false} for the removed toggle;
        # those values must stay inert instead of silently hiding a vendor.
        cfg = {"collectors": ["anthropic"], "keys": {"anthropic": "test-key"},
               "enabled": {"anthropic": False}, "ringOrder": []}
        self.assertEqual([r["id"] for r in collectors.collect(cfg)], ["anthropic-status"])

    def test_credentialed_provider_with_failed_quota_has_unavailable_status(self) -> None:
        cfg = {
            "collectors": ["zhipu"],
            "keys": {"zhipu": "test-key"}, "ringOrder": [],
        }
        original = collectors._get_json
        collectors._get_json = lambda *_args, **_kwargs: None
        try:
            rings = collectors.collect(cfg)
        finally:
            collectors._get_json = original
        self.assertEqual([ring["id"] for ring in rings], ["zhipu-status"])
        self.assertEqual(rings[0]["status"], "quota_unavailable")

    def test_collector_exception_is_isolated_and_logged(self) -> None:
        # One provider raising must not fail the whole status build: the
        # remaining providers still report, the failed one degrades to its
        # unavailable status ring, and the cause lands on stderr.
        def boom(_cfg: dict) -> list:
            raise RuntimeError("provider exploded")

        cfg = {
            "collectors": ["deepseek", "mock"],
            "keys": {"deepseek": "test-key"},
            "ringOrder": [],
        }
        sentinel = collectors._COLLECTORS.get("deepseek")
        collectors._COLLECTORS["deepseek"] = boom
        try:
            buf = io.StringIO()
            with redirect_stderr(buf):
                rings = collectors.collect(cfg)
        finally:
            if sentinel is None:
                collectors._COLLECTORS.pop("deepseek", None)
            else:
                collectors._COLLECTORS["deepseek"] = sentinel
        ids = [ring["id"] for ring in rings]
        self.assertIn("deepseek-status", ids)
        self.assertEqual(
            rings[ids.index("deepseek-status")]["status"], "quota_unavailable"
        )
        self.assertIn("codex-5h", ids)  # a mock demo ring survived the failure
        out = buf.getvalue()
        self.assertIn("collector deepseek failed", out)
        self.assertIn("RuntimeError", out)

    def test_failed_fetch_logs_cause_without_key_material(self) -> None:
        # A long-lived daemon once lost its outbound network after sleep/wake
        # and showed "quota unavailable" for hours with nothing in the logs;
        # fetch failures must log the URL and exception class (never the key).
        buf = io.StringIO()
        with redirect_stderr(buf):
            data = collectors._get_json(
                "http://127.0.0.1:1/none?api_key=query-secret-must-not-leak",
                "secret-key-that-must-not-leak"
            )
        self.assertIsNone(data)
        out = buf.getvalue()
        self.assertIn("collector fetch failed", out)
        self.assertIn("127.0.0.1:1", out)
        self.assertNotIn("secret-key-that-must-not-leak", out)
        self.assertNotIn("query-secret-must-not-leak", out)

    def test_credential_adds_provider_missing_from_legacy_collector_list(self) -> None:
        cfg = {"collectors": ["codex"], "keys": {"anthropic": "test-key"}, "ringOrder": []}
        rings = collectors.collect(cfg)
        self.assertIn("anthropic-status", [ring["id"] for ring in rings])

    def test_ring_order_applied(self) -> None:
        cfg = {"collectors": ["mock"], "ringOrder": ["openai-api", "codex-5h"]}
        ids = [r["id"] for r in collectors.collect(cfg)]
        self.assertEqual(ids[:2], ["openai-api", "codex-5h"])

    def test_balance_percent_from_reference(self) -> None:
        cfg = {"balanceFull": {"deepseek": 10.0}}
        ring = collectors._balance_ring(
            cfg, vid="deepseek", label="DeepSeek", accent="teal",
            remaining=6.6, currency="CNY",
        )
        self.assertEqual(ring["remainingPercent"], 66)
        self.assertEqual(ring["usedPercent"], 34)
        self.assertEqual(ring["remaining"], 6.6)
        self.assertEqual(ring["usedValue"], 3.4)
        self.assertEqual(ring["totalValue"], 10.0)
        self.assertEqual(ring["valueUnit"], "CNY")

    def test_balance_no_reference_shows_unknown_pct(self) -> None:
        ring = collectors._balance_ring(
            {}, vid="moonshot", label="Kimi", accent="purple",
            remaining=22.5, currency="CNY",
        )
        self.assertIsNone(ring["remainingPercent"])
        self.assertEqual(ring["remaining"], 22.5)

    def test_mock_includes_balance_ring(self) -> None:
        rings = collectors.collect({"collectors": ["mock"]})
        ids = [r["id"] for r in rings]
        self.assertIn("deepseek-balance", ids)
        for ring in rings:
            if ring.get("usedValue") is None or ring.get("totalValue") is None:
                continue
            expected = state_mod.clamp_pct(ring["usedValue"] / ring["totalValue"] * 100)
            self.assertEqual(ring["usedPercent"], expected, ring["id"])

    def test_collect_dispatch_unknown_name_ignored(self) -> None:
        self.assertEqual(collectors.collect({"collectors": ["nope"]}), [])

    def test_sources_missing_ccswitch_db(self) -> None:
        self.assertIsNone(sources.ccswitch_provider_key(app_type="codex", name="MiniMax"))

    def test_sources_missing_codex_auth(self) -> None:
        token, account = sources.codex_chatgpt_token()
        self.assertIsNone(token)
        self.assertIsNone(account)

    def test_codex_no_login_returns_no_rings(self) -> None:
        self.assertEqual(collectors._codex({}), [])

    def test_minimax_no_key_returns_no_rings(self) -> None:
        os.environ.pop("MINIMAX_API_KEY", None)
        self.assertEqual(collectors._minimax({}), [])

    def test_minimax_parses_window_and_week_percent(self) -> None:
        data = {
            "model_remains": [
                {
                    "model_name": "general",
                    "end_time": 1788868800000,
                    "current_interval_remaining_percent": 100,
                    "weekly_end_time": 1789315200000,
                    "current_weekly_remaining_percent": 87,
                }
            ]
        }
        rings = {r["id"]: r for r in collectors._minimax_rings(data)}
        self.assertEqual(rings["minimax-5h"]["usedPercent"], 0)
        self.assertEqual(rings["minimax-5h"]["resetsAt"], 1788868800)
        self.assertEqual(rings["minimax-week"]["usedPercent"], 13)
        self.assertEqual(rings["minimax-week"]["resetsAt"], 1789315200)
        self.assertEqual(rings["minimax-week"]["usedValue"], 13)
        self.assertEqual(rings["minimax-week"]["totalValue"], 100)

    def test_codex_parses_rate_limit_windows(self) -> None:
        data = {
            "rate_limit": {
                "primary_window": {"used_percent": 1, "reset_at": 1000, "limit_window_seconds": 18000},
                "secondary_window": {"used_percent": 0, "reset_at": 2000, "limit_window_seconds": 604800},
            }
        }
        rings = {r["id"]: r for r in collectors._codex_rings(data)}
        self.assertEqual(rings["codex-5h"]["usedPercent"], 1)
        self.assertEqual(rings["codex-5h"]["windowMins"], 300)
        self.assertEqual(rings["codex-5h"]["usedValue"], 1)
        self.assertEqual(rings["codex-5h"]["totalValue"], 100)
        self.assertEqual(rings["codex-week"]["usedPercent"], 0)
        self.assertEqual(rings["codex-week"]["windowMins"], 10080)

    def test_codex_pro_only_weekly_window_is_a_week_ring(self) -> None:
        data = {
            "rate_limit": {
                "primary_window": {
                    "used_percent": 12,
                    "reset_at": 1000,
                    "limit_window_seconds": 604800,
                },
                "secondary_window": None,
            }
        }
        rings = {r["id"]: r for r in collectors._codex_rings(data)}
        self.assertNotIn("codex-5h", rings)
        self.assertEqual(rings["codex-week"]["label"], "Codex week")
        self.assertEqual(rings["codex-week"]["usedPercent"], 12)
        self.assertEqual(rings["codex-week"]["windowMins"], 10080)

    def test_zhipu_parses_credit_limit_windows(self) -> None:
        # GLM coding-plan keys return rolling CREDIT_LIMIT windows, not a balance.
        data = {"data": {"level": "max", "limits": [
            {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "usage": 28000,
             "remaining": 27499, "nextResetTime": 1789755038034},
            {"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "usage": 140000,
             "remaining": 139499, "nextResetTime": 1790340034980},
        ]}}
        cfg = {"keys": {"zhipu": "id.secret"}}
        original = collectors._get_json
        collectors._get_json = lambda *_a, **_k: data
        try:
            rings = {r["id"]: r for r in collectors._zhipu(cfg)}
        finally:
            collectors._get_json = original
        self.assertIn("zhipu-5h", rings)
        self.assertIn("zhipu-week", rings)
        self.assertEqual(rings["zhipu-5h"]["kind"], "window")
        self.assertEqual(rings["zhipu-5h"]["usedValue"], 501)
        self.assertEqual(rings["zhipu-5h"]["totalValue"], 28000)
        self.assertEqual(rings["zhipu-5h"]["usedPercent"], 2)
        self.assertEqual(rings["zhipu-5h"]["windowMins"], 300)
        self.assertEqual(rings["zhipu-5h"]["resetsAt"], 1789755038)
        self.assertEqual(rings["zhipu-week"]["windowMins"], 10080)
        self.assertEqual(rings["zhipu-week"]["usedValue"], 501)
        self.assertEqual(rings["zhipu-week"]["totalValue"], 140000)

    def test_zhipu_falls_back_to_balance_when_no_windows(self) -> None:
        # A pay-as-you-go key returns a prepaid balance; render as a balance ring.
        data = {"data": {"balance": 42.5}}
        cfg = {"keys": {"zhipu": "id.secret"}, "balanceFull": {"zhipu": 100.0}}
        original = collectors._get_json
        collectors._get_json = lambda *_a, **_k: data
        try:
            rings = collectors._zhipu(cfg)
        finally:
            collectors._get_json = original
        self.assertEqual(rings[0]["id"], "zhipu-balance")
        self.assertEqual(rings[0]["remaining"], 42.5)

    def test_minimax_falls_back_to_first_model_without_general(self) -> None:
        data = {"model_remains": [{
            "model_name": "abab6.5", "end_time": 1788868800000,
            "current_interval_remaining_percent": 40,
            "weekly_end_time": 1789315200000,
            "current_weekly_remaining_percent": 90,
        }]}
        rings = {r["id"]: r for r in collectors._minimax_rings(data)}
        self.assertEqual(rings["minimax-5h"]["usedPercent"], 60)
        self.assertEqual(rings["minimax-week"]["usedPercent"], 10)

    def test_jina_parses_wallet_token_balance(self) -> None:
        data = {"wallet": {"total_balance": 8_200_000, "total_amount": 10_000_000}}
        cfg = {"keys": {"jina": "jina_test_key"}}
        original = collectors._get_json
        captured = {}
        def fake(url, key, *a, **k):
            captured["url"] = url
            return data
        collectors._get_json = fake
        try:
            rings = collectors._jina(cfg)
        finally:
            collectors._get_json = original
        self.assertEqual(rings[0]["id"], "jina-balance")
        self.assertEqual(rings[0]["remaining"], 8_200_000)
        self.assertEqual(rings[0]["usedValue"], 1_800_000)
        self.assertEqual(rings[0]["totalValue"], 10_000_000)
        self.assertEqual(rings[0]["usedPercent"], 18)
        self.assertEqual(rings[0]["valueUnit"], "tokens")
        # Default host is the .cn mirror and the key rides in the query string.
        self.assertIn("embeddings-dashboard-api.jinaai.cn", captured["url"])
        self.assertIn("api_key=jina_test_key", captured["url"])

    def test_jina_host_is_overridable(self) -> None:
        cfg = {"keys": {"jina": "k"}, "hosts": {"jina": "embeddings-dashboard-api.jina.ai"}}
        original = collectors._get_json
        captured = {}
        collectors._get_json = lambda url, *a, **k: (captured.__setitem__("url", url), {"wallet": {"total_balance": 1}})[1]
        try:
            collectors._jina(cfg)
        finally:
            collectors._get_json = original
        self.assertIn("embeddings-dashboard-api.jina.ai", captured["url"])

    def test_jina_no_key_returns_no_rings(self) -> None:
        os.environ.pop("JINA_API_KEY", None)
        self.assertEqual(collectors._jina({}), [])

    def test_unsupported_vendor_shows_not_supported_status(self) -> None:
        # anthropic/xiaomi have no live-quota route; a key must not claim
        # "quota unavailable" (which implies a transient failure).
        cfg = {
            "collectors": ["xiaomi"],
            "keys": {"xiaomi": "test-key"}, "ringOrder": [],
        }
        rings = collectors.collect(cfg)
        self.assertEqual([r["id"] for r in rings], ["xiaomi-status"])
        self.assertEqual(rings[0]["status"], "quota_unsupported")

class IntegrationTests(unittest.TestCase):
    def test_undetected_integrations_are_hidden(self) -> None:
        home = Path(tempfile.mkdtemp(prefix="rinq-no-integrations-"))
        app_root = Path(tempfile.mkdtemp(prefix="rinq-no-apps-"))
        self.assertEqual(
            integrations.discover_integrations(home=home, app_dirs=(app_root,), process_text=""),
            [],
        )

    def test_zcode_metadata_is_discovered_without_reading_credentials(self) -> None:
        home = Path(tempfile.mkdtemp(prefix="rinq-zcode-"))
        root = home / ".zcode" / "v2"
        root.mkdir(parents=True)
        (root / "setting.json").write_text(json.dumps({
            "modelProviderFamilyModes": {"zai": "oauth"},
            "modelProviderFamilySelectedKeys": {"zai": "coding-plan:builtin:zai-start-plan"},
        }))
        (root / "coding-plan-cache.json").write_text(json.dumps({
            "entryStatus": {"items": {"plan": {"status": "available"}}}
        }))
        (root / "credentials.json").write_text("encrypted-secret-must-not-be-read")
        app_root = Path(tempfile.mkdtemp(prefix="rinq-apps-"))
        app = app_root / "ZCode.app" / "Contents"
        app.mkdir(parents=True)
        (app / "Info.plist").write_bytes(__import__("plistlib").dumps({
            "CFBundleIdentifier": "dev.zcode.app",
            "CFBundleShortVersionString": "test",
        }))
        result = integrations.discover_integrations(
            home=home, app_dirs=(app_root,), process_text="ZCode Helper"
        )
        zcode = next(item for item in result if item["id"] == "zcode")
        self.assertTrue(zcode["installed"])
        self.assertTrue(zcode["configured"])
        self.assertTrue(zcode["running"])
        self.assertEqual(zcode["authState"], "connected")
        self.assertEqual(zcode["authMethod"], "oauth")
        self.assertEqual(zcode["planState"], "available")
        self.assertNotIn("credentials", json.dumps(zcode))

    def test_cancelled_integration_is_listed_but_not_probed(self) -> None:
        home = Path(tempfile.mkdtemp(prefix="rinq-cancel-integration-"))
        app_root = Path(tempfile.mkdtemp(prefix="rinq-cancel-apps-"))
        app = app_root / "ZCode.app" / "Contents"
        app.mkdir(parents=True)
        (app / "Info.plist").write_bytes(__import__("plistlib").dumps({
            "CFBundleIdentifier": "dev.zcode.app",
            "CFBundleShortVersionString": "test",
        }))

        result = integrations.discover_integrations(
            home=home, app_dirs=(app_root,), process_text="ZCode Helper",
            cancelled={"zcode"},
        )
        zcode = next(item for item in result if item["id"] == "zcode")
        # The row survives so monitoring can be resumed, but nothing was read.
        self.assertFalse(zcode["monitored"])
        self.assertFalse(zcode["installed"])
        self.assertFalse(zcode["running"])
        self.assertIsNone(zcode["appPath"])
        self.assertEqual(zcode["authState"], "unknown")
        self.assertFalse(zcode["usageAvailable"])

    def test_monitored_integrations_default_to_true(self) -> None:
        home = Path(tempfile.mkdtemp(prefix="rinq-monitored-"))
        app_root = Path(tempfile.mkdtemp(prefix="rinq-monitored-apps-"))
        app = app_root / "ZCode.app" / "Contents"
        app.mkdir(parents=True)
        (app / "Info.plist").write_bytes(__import__("plistlib").dumps({
            "CFBundleIdentifier": "dev.zcode.app",
        }))
        result = integrations.discover_integrations(
            home=home, app_dirs=(app_root,), process_text=""
        )
        zcode = next(item for item in result if item["id"] == "zcode")
        self.assertTrue(zcode["monitored"])
        self.assertTrue(zcode["installed"])

    def test_claude_code_version_comes_from_the_native_install(self) -> None:
        home = Path(tempfile.mkdtemp(prefix="rinq-claude-version-"))
        target = home / ".local" / "share" / "claude" / "versions" / "9.9.9"
        target.parent.mkdir(parents=True)
        target.write_text("")
        launcher = home / ".local" / "bin" / "claude"
        launcher.parent.mkdir(parents=True)
        launcher.symlink_to(target)
        changelog = home / ".claude" / "cache" / "changelog.md"
        changelog.parent.mkdir(parents=True)
        changelog.write_text("# Changelog\n\n## 10.0.0\n\n- newer\n\n## 9.9.9\n")

        app_root = Path(tempfile.mkdtemp(prefix="rinq-claude-apps-"))
        result = integrations.discover_integrations(
            home=home, app_dirs=(app_root,), process_text="claude"
        )
        claude = next(item for item in result if item["id"] == "claude-code")
        self.assertEqual(claude["version"], "9.9.9")
        self.assertEqual(claude["latestVersion"], "10.0.0")
        self.assertTrue(claude["updateAvailable"])

    def test_claude_code_reports_no_update_when_current(self) -> None:
        home = Path(tempfile.mkdtemp(prefix="rinq-claude-current-"))
        target = home / ".local" / "share" / "claude" / "versions" / "9.9.9"
        target.parent.mkdir(parents=True)
        target.write_text("")
        launcher = home / ".local" / "bin" / "claude"
        launcher.parent.mkdir(parents=True)
        launcher.symlink_to(target)
        changelog = home / ".claude" / "cache" / "changelog.md"
        changelog.parent.mkdir(parents=True)
        changelog.write_text("# Changelog\n\n## 9.9.9\n")

        app_root = Path(tempfile.mkdtemp(prefix="rinq-claude-apps-"))
        result = integrations.discover_integrations(
            home=home, app_dirs=(app_root,), process_text="claude"
        )
        claude = next(item for item in result if item["id"] == "claude-code")
        self.assertEqual(claude["version"], "9.9.9")
        self.assertFalse(claude["updateAvailable"])

    def test_integrations_without_a_local_version_source_report_none(self) -> None:
        home = Path(tempfile.mkdtemp(prefix="rinq-no-version-"))
        app_root = Path(tempfile.mkdtemp(prefix="rinq-no-version-apps-"))
        result = integrations.discover_integrations(
            home=home, app_dirs=(app_root,), process_text="", include_undetected=True
        )
        cursor = next(item for item in result if item["id"] == "cursor")
        self.assertIsNone(cursor["version"])
        self.assertIsNone(cursor["latestVersion"])
        self.assertFalse(cursor["updateAvailable"])

    def test_cancel_and_resume_monitoring_patch(self) -> None:
        from rinq import settings_api
        cfg = {"keys": {}, "integrationOff": [], "ringOrder": []}
        settings_api.apply_public_settings(cfg, {"monitored": {"zcode": False}})
        self.assertEqual(cfg["integrationOff"], ["zcode"])
        settings_api.apply_public_settings(cfg, {"monitored": {"zcode": True}})
        self.assertEqual(cfg["integrationOff"], [])

    def test_public_settings_passes_cancelled_integrations(self) -> None:
        from rinq import settings_api
        seen = {}
        original = integrations.discover_integrations

        def capture(**kwargs):
            seen.update(kwargs)
            return []

        integrations.discover_integrations = capture
        try:
            settings_api.public_settings({"keys": {}, "integrationOff": ["cursor"]})
        finally:
            integrations.discover_integrations = original
        self.assertEqual(seen["cancelled"], {"cursor"})


class ConfigEndpointTests(unittest.TestCase):
    def test_usage_endpoint_returns_contract(self) -> None:
        previous = {
            name: os.environ.get(name)
            for name in ("CODEX_HOME", "TRAE_HOME", "TRAECLI_HOME", "CLAUDE_CONFIG_DIR", "ZCODE_HOME", "PI_AGENT_DIR")
        }
        previous_db_path = usage.USAGE_DB_PATH
        isolated_root = tempfile.mkdtemp(prefix="rinq-usage-http-")
        usage.USAGE_DB_PATH = Path(isolated_root) / "usage.sqlite3"
        for name in previous:
            os.environ[name] = os.path.join(isolated_root, name.lower())
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_address[1]}/usage", timeout=5
            ) as response:
                body = json.loads(response.read().decode())
                self.assertIsNone(response.headers.get("Access-Control-Allow-Origin"))
                self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            self.assertEqual(response.status, 200)
            self.assertEqual(body["version"], 1)
            self.assertIn("today", body)
            self.assertIn("week", body)
            self.assertEqual(body["month"]["startDate"], body["today"]["date"][:8] + "01")
            self.assertEqual(body["month"]["endDate"], body["today"]["date"])
            self.assertIn("daily", body)
            self.assertIn("apps", body)
            self.assertIn("sources", body)
        finally:
            server.shutdown()
            server.server_close()
            usage.USAGE_DB_PATH = previous_db_path
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_local_config_update_is_allowed(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            data = b'{"ringOrder":["codex-week","codex-5h"]}'
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/config",
                data=data,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=2) as response:
                self.assertEqual(response.status, 200)
        finally:
            server.shutdown()
            server.server_close()

    def test_remote_config_update_is_rejected(self) -> None:
        handler = object.__new__(Handler)
        handler.client_address = ("192.0.2.10", 12345)
        handler.path = "/config"
        handler.headers = {"Content-Length": "2"}
        handler.rfile = type("Reader", (), {"read": lambda self, _: b"{}"})()
        response = {}
        handler._send_json = lambda code, body: response.update(code=code, body=body)

        handler.do_POST()

        self.assertEqual(response["code"], 403)
        self.assertEqual(response["body"]["error"], "config changes are local-only")

class UsageTests(unittest.TestCase):
    def test_discovers_omp_sessions_from_agent_dir(self) -> None:
        agent_dir = tempfile.mkdtemp(prefix="rinq-omp-agent-")
        sessions = os.path.join(agent_dir, "sessions")
        os.makedirs(sessions)
        previous = os.environ.get("PI_CODING_AGENT_DIR")
        os.environ["PI_CODING_AGENT_DIR"] = agent_dir
        try:
            sources_found = usage.discover_sources()
        finally:
            if previous is None:
                os.environ.pop("PI_CODING_AGENT_DIR", None)
            else:
                os.environ["PI_CODING_AGENT_DIR"] = previous

        self.assertIn(usage.UsageSource("omp", Path(sessions)), sources_found)

    def test_omp_assistant_usage_shape(self) -> None:
        line = json.dumps({
            "type": "message",
            "id": "assistant-1",
            "timestamp": "2026-09-16T01:00:00Z",
            "message": {
                "role": "assistant",
                "provider": "minimax-code-cn",
                "model": "MiniMax-M3",
                "timestamp": 1789520399123,
                "content": [{"type": "text", "text": "token_count is ordinary text"}],
                "usage": {
                    "input": 120, "output": 30, "cacheRead": 80,
                    "cacheWrite": 4, "reasoningTokens": 5, "totalTokens": 239,
                },
            },
        }).encode()
        event = usage._token_event(
            "omp", line, "OMP", None, None, __import__("datetime").timezone.utc
        )

        self.assertIsNotNone(event)
        self.assertEqual(event[0], 1789520399)
        self.assertEqual(event[2:5], ("OMP", "minimax-code-cn", "MiniMax-M3"))
        self.assertEqual(event[5:10], (120, 30, 80, 4, 5))
        self.assertEqual(event[10], "omp:assistant-1:2026-09-16T01:00:00Z")

    def test_pi_assistant_usage_shape(self) -> None:
        line = json.dumps({
            "type": "message",
            "id": "pi-1",
            "timestamp": "2026-10-19T01:00:00Z",
            "message": {
                "role": "assistant",
                "provider": "pi-cn",
                "model": "Pi Max",
                "usage": {
                    "inputTokens": 55,
                    "outputTokens": 21,
                    "cacheReadTokens": 13,
                    "cacheWriteTokens": 2,
                    "reasoningTokens": 3,
                },
            },
        }).encode()
        event = usage._token_event(
            "pi", line, "Pi", None, None, __import__("datetime").timezone.utc
        )

        self.assertIsNotNone(event)
        self.assertEqual(event[0], 1792371600)
        self.assertEqual(event[2:5], ("Pi", "pi-cn", "Pi Max"))
        self.assertEqual(event[5:10], (55, 21, 13, 2, 3))
        self.assertEqual(event[10], "pi:pi-1:2026-10-19T01:00:00Z")

    def test_omp_ignores_non_assistant_and_unidentified_messages(self) -> None:
        base = {
            "type": "message", "timestamp": "2026-09-16T01:00:00Z",
            "message": {"provider": "devin", "model": "swe-2", "usage": {"input": 10}},
        }
        user = {**base, "id": "user-1", "message": {**base["message"], "role": "user"}}
        assistant_without_id = {**base, "message": {**base["message"], "role": "assistant"}}

        for row in (user, assistant_without_id):
            event = usage._token_event(
                "omp", json.dumps(row).encode(), "OMP", None, None,
                __import__("datetime").timezone.utc,
            )
            self.assertIsNone(event)

    def test_omp_forked_messages_are_counted_once(self) -> None:
        agent_dir = tempfile.mkdtemp(prefix="rinq-omp-fork-")
        sessions = os.path.join(agent_dir, "sessions", "project")
        os.makedirs(os.path.join(sessions, "child"))
        shared = {
            "type": "message", "id": "shared-assistant",
            "timestamp": "2026-09-16T01:00:00Z",
            "message": {
                "role": "assistant", "provider": "devin", "model": "swe-2",
                "usage": {"input": 100, "output": 20, "cacheRead": 50, "cacheWrite": 0},
                "content": [{"type": "text", "text": "must never be retained"}],
            },
        }
        unique = {
            "type": "message", "id": "child-assistant",
            "timestamp": "2026-09-16T01:01:00Z",
            "message": {
                "role": "assistant", "provider": "devin", "model": "swe-2",
                "usage": {"input": 40, "output": 10, "cacheRead": 25, "cacheWrite": 2},
            },
        }
        for path, rows in (
            (os.path.join(sessions, "parent.jsonl"), [shared]),
            (os.path.join(sessions, "child", "worker.jsonl"), [shared, unique]),
        ):
            with open(path, "w", encoding="utf-8") as stream:
                for row in rows:
                    stream.write(json.dumps(row) + "\n")

        previous = {name: os.environ.get(name) for name in (
            "CODEX_HOME", "TRAECLI_HOME", "CLAUDE_CONFIG_DIR", "ZCODE_HOME",
            "PI_CODING_AGENT_DIR", "PI_AGENT_DIR",
        )}
        test_home = tempfile.mkdtemp(prefix="rinq-omp-db-")
        previous_db_path = usage.USAGE_DB_PATH
        for name in ("CODEX_HOME", "TRAECLI_HOME", "CLAUDE_CONFIG_DIR", "ZCODE_HOME"):
            os.environ[name] = os.path.join(test_home, f"missing-{name.lower()}")
        os.environ["PI_AGENT_DIR"] = os.path.join(test_home, "missing-pi")
        os.environ["PI_CODING_AGENT_DIR"] = agent_dir
        usage.USAGE_DB_PATH = Path(test_home) / "usage.sqlite3"
        try:
            from datetime import datetime, timezone
            now = datetime(2026, 9, 16, 12, tzinfo=timezone.utc)
            first = usage.build_usage_summary(now)
            second = usage.build_usage_summary(now)
        finally:
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            usage.USAGE_DB_PATH = previous_db_path

        self.assertEqual(first["today"]["inputTokens"], 140)
        self.assertEqual(first["today"]["outputTokens"], 30)
        self.assertEqual(first["today"]["cachedInputTokens"], 75)
        self.assertEqual(first["today"]["requests"], 2)
        self.assertEqual(first["apps"][0]["app"], "OMP")
        self.assertEqual(second["today"], first["today"])
        self.assertEqual(first["sources"], [{"adapter": "omp", "available": True}])

        with sqlite3.connect(os.path.join(test_home, "usage.sqlite3")) as db:
            columns = [row[1] for row in db.execute("PRAGMA table_info(usage_events)")]
            self.assertNotIn("content", columns)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0], 3)

    def test_usage_schema_adds_event_key_to_existing_index(self) -> None:
        db = sqlite3.connect(":memory:")
        db.executescript(
            """
            CREATE TABLE usage_events (
                path TEXT NOT NULL, byte_offset INTEGER NOT NULL, occurred_at INTEGER NOT NULL,
                local_date TEXT NOT NULL, app TEXT NOT NULL, provider TEXT, model TEXT,
                input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
                cached_input_tokens INTEGER NOT NULL, cache_write_input_tokens INTEGER NOT NULL,
                reasoning_output_tokens INTEGER NOT NULL, PRIMARY KEY (path, byte_offset)
            );
            INSERT INTO usage_events VALUES (
                'old.jsonl', 0, 1789520400, '2026-09-16', 'TraeX', 'trae', 'model',
                10, 2, 0, 0, 0
            );
            """
        )

        usage._ensure_schema(db)

        columns = [row[1] for row in db.execute("PRAGMA table_info(usage_events)")]
        self.assertIn("event_key", columns)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0], 1)

    def test_month_backfills_legacy_index_without_changing_recent_usage(self) -> None:
        from datetime import datetime

        now = datetime(2026, 9, 18, 12)
        with tempfile.TemporaryDirectory() as root:
            db_path = Path(root) / "usage.sqlite3"
            log = Path(root) / "session.jsonl"
            entries = [
                {"type": "message", "id": day, "timestamp": f"{day}T10:00:00",
                 "message": {"role": "assistant", "usage": {"input": count, "output": 2}}}
                for day, count in [("2026-08-31", 10), ("2026-09-01", 20), ("2026-09-18", 30),
                                   ("2026-09-19", 40)]
            ]
            log.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")
            os.utime(log, (now.timestamp(), now.timestamp()))
            with patch.object(usage, "USAGE_DB_PATH", db_path), patch.object(
                usage, "discover_sources", return_value=[usage.UsageSource("pi", Path(root))]
            ), patch.object(usage, "load_config", return_value={"usage": {"lookbackDays": 7}}):
                usage.build_usage_summary(now)
                with sqlite3.connect(db_path) as db:
                    db.execute("DELETE FROM usage_events WHERE local_date < '2026-09-12'")
                    db.execute("PRAGMA user_version = 0")
                result = usage.build_usage_summary(now)
                repeat = usage.build_usage_summary(now)
                next_month = usage.build_usage_summary(datetime(2026, 10, 1, 12))

        self.assertEqual(result["month"]["startDate"], "2026-09-01")
        self.assertEqual(result["month"]["endDate"], "2026-09-18")
        self.assertEqual(result["month"]["inputTokens"], 50)
        self.assertEqual(result["month"]["outputTokens"], 4)
        self.assertEqual(result["month"]["requests"], 2)
        self.assertEqual(result["week"]["inputTokens"], 30)
        self.assertEqual(result["apps"][0]["inputTokens"], 30)
        self.assertEqual(len(result["daily"]), 7)
        self.assertEqual(repeat["month"], result["month"])
        self.assertEqual(next_month["month"]["requests"], 0)

    def test_claude_code_usage_shape(self) -> None:
        line = json.dumps({
            "type": "assistant",
            "timestamp": "2026-09-09T01:00:00Z",
            "message": {
                "model": "claude-sonnet",
                "usage": {
                    "input_tokens": 90,
                    "output_tokens": 15,
                    "cache_read_input_tokens": 30,
                    "cache_creation_input_tokens": 4,
                },
            },
        }).encode()
        event = usage._token_event(
            "claude_code", line, "Claude Code", "anthropic", None, __import__("datetime").timezone.utc
        )
        self.assertIsNotNone(event)
        self.assertEqual(event[5:10], (90, 15, 30, 4, 0))

    def test_zcode_usage_shape(self) -> None:
        line = json.dumps({
            "event": "model.sdk.stream.completed",
            "timestamp": "2026-09-09T01:00:00Z",
            "context": {
                "providerId": "builtin:zai-start-plan",
                "modelId": "GLM-5.3",
                "usage": {
                    "inputTokens": "120", "outputTokens": "30",
                    "cacheReadTokens": "80", "cacheWriteTokens": "4",
                    "reasoningTokens": "5",
                },
            },
        }).encode()
        event = usage._token_event(
            "zcode", line, "ZCode", "zai", None, __import__("datetime").timezone.utc
        )
        self.assertIsNotNone(event)
        self.assertEqual(event[5:10], (120, 30, 80, 4, 5))

    def test_native_jsonl_usage_is_incremental_and_excludes_content(self) -> None:
        root = tempfile.mkdtemp(prefix="rinq-usage-source-")
        sessions = os.path.join(root, "sessions", "2026", "09", "09")
        os.makedirs(sessions)
        path = os.path.join(sessions, "session.jsonl")
        rows = [
            {"type": "session_meta", "payload": {"originator": "codex_work_desktop", "source": "vscode"}},
            {"timestamp": "2026-09-09T01:00:00Z", "type": "event_msg", "payload": {
                "type": "token_count", "info": {"last_token_usage": {
                    "input_tokens": 120, "cached_input_tokens": 80,
                    "output_tokens": 30, "reasoning_output_tokens": 5,
                }}}, "secret_prompt": "must never be retained",
            },
            {"timestamp": "2026-09-09T01:01:00Z", "type": "event_msg", "payload": {
                "type": "token_count", "info": {"last_token_usage": {
                    "input_tokens": 40, "output_tokens": 10,
                }}}, "assistant_text": "must never be retained",
            },
            {"timestamp": "2026-09-09T01:02:00Z", "type": "event_msg", "payload": {
                "type": "token_count", "info": {"last_token_usage": {
                    "input_tokens": 20, "output_tokens": 5,
                }}, "note": "session_meta and turn_context are ordinary text"},
            },
        ]
        with open(path, "w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")

        previous = {name: os.environ.get(name) for name in (
            "RINQ_HOME", "CODEX_HOME", "TRAECLI_HOME", "CLAUDE_CONFIG_DIR",
            "ZCODE_HOME", "PI_CODING_AGENT_DIR", "PI_AGENT_DIR",
        )}
        test_home = tempfile.mkdtemp(prefix="rinq-usage-db-")
        previous_db_path = usage.USAGE_DB_PATH
        os.environ["RINQ_HOME"] = test_home
        usage.USAGE_DB_PATH = Path(test_home) / "usage.sqlite3"
        os.environ["CODEX_HOME"] = root
        os.environ["TRAECLI_HOME"] = os.path.join(root, "missing-trae")
        os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(root, "missing-claude")
        os.environ["ZCODE_HOME"] = os.path.join(root, "missing-zcode")
        os.environ["PI_CODING_AGENT_DIR"] = os.path.join(root, "missing-omp")
        os.environ["PI_AGENT_DIR"] = os.path.join(root, "missing-pi")
        try:
            from datetime import datetime, timezone
            now = datetime(2026, 9, 9, 12, tzinfo=timezone.utc)
            first = usage.build_usage_summary(now)
            second = usage.build_usage_summary(now)
        finally:
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            usage.USAGE_DB_PATH = previous_db_path

        self.assertEqual(first["today"]["inputTokens"], 180)
        self.assertEqual(first["today"]["outputTokens"], 45)
        self.assertEqual(first["today"]["requests"], 3)
        self.assertEqual(second["today"], first["today"])
        self.assertEqual(second["apps"][0]["app"], "Codex Desktop")

        with sqlite3.connect(os.path.join(test_home, "usage.sqlite3")) as db:
            columns = [row[1] for row in db.execute("PRAGMA table_info(usage_events)")]
            self.assertNotIn("secret_prompt", columns)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0], 3)



if __name__ == "__main__":
    unittest.main()
