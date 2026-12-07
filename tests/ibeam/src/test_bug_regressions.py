"""Regression tests for T-006 (BUG-01~06 and selected upstream improvements)."""

from __future__ import annotations

import ast
import datetime
import io
import logging
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError, URLError

from tests.ibeam.src._stub_deps import REPO_ROOT, ensure_optional_deps_stubbed

ensure_optional_deps_stubbed()

from ibeam.src import logs, var
from ibeam.src.gateway_client import GatewayClient
from ibeam.src.handlers import login_handler as login_handler_mod
from ibeam.src.handlers import process_handler as process_handler_mod
from ibeam.src.handlers.http_handler import HttpHandler, Status
from ibeam.src.handlers.login_handler import AttemptException, LoginHandler, check_version
from ibeam.src.handlers.strategy_handler import StrategyHandler
from ibeam.src.login import driver as driver_mod
from ibeam.src.login.targets import Target, targets_from_versions
from ibeam.src.two_fa_handlers.notification_resend_handler import (
    NotificationResendTwoFaHandler,
    _NOTIFICATION_RESEND_EL,
)
from ibeam.src.two_fa_handlers.totp_handler import TotpTwoFaHandler, generate_totp
from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError


def _make_http_handler():
    handler = HttpHandler.__new__(HttpHandler)
    handler.base_url = "http://localhost:5000"
    handler.route_validate = "/v1/portal/sso/validate"
    handler.route_tickle = "/v1/api/tickle"
    handler.route_logout = "/v1/api/logout"
    handler.route_reauthenticate = "/v1/api/iserver/reauthenticate"
    handler.route_initialise = "/v1/api/iserver/auth/ssodh/init"
    handler.request_timeout = 10
    return handler


def _make_http_error(code: int, msg: str) -> HTTPError:
    return HTTPError("http://localhost:5000/v1/api/tickle", code, msg, {}, io.BytesIO(b""))


class Bug01TransientUpstreamTests(unittest.TestCase):
    def test_try_request_classifies_500_503_regardless_of_reason_text(self):
        handler = _make_http_handler()
        for code, msg, expected_type in [
            (500, "Gateway Boom", "upstream_error"),
            (503, "Maintenance Window", "upstream_unavailable"),
            (401, "Unauthorized", "unauthorized"),
        ]:
            handler.url_request = lambda *a, _c=code, _m=msg, **kw: (_ for _ in ()).throw(_make_http_error(_c, _m))
            status = handler.try_request("http://localhost:5000/v1/api/tickle")
            self.assertTrue(status.running)
            self.assertFalse(status.session)
            self.assertEqual(expected_type, status.error_type)
            self.assertEqual(code, status.error_code)

    def test_strategy_skips_browser_login_and_gateway_kill_on_transient_errors(self):
        for err_type, err_code in [
            ("upstream_error", 500),
            ("upstream_unavailable", 503),
            ("gateway_timeout", "timeout"),
        ]:
            http = mock.MagicMock()
            http.get_status.return_value = Status(running=True, session=False, error_type=err_type, error_code=err_code)
            login_h = mock.MagicMock()
            proc_h = mock.MagicMock()

            strategy = StrategyHandler(
                http_handler=http,
                login_handler=login_h,
                process_handler=proc_h,
                authentication_strategy="B",
                reauthenticate_wait=0,
                restart_failed_sessions=False,
                restart_wait=0,
                max_reauthenticate_retries=2,
                max_status_check_retries=2,
                status_check_timeout=5,
            )
            success, shutdown, status = strategy.try_authenticating()
            self.assertFalse(success)
            self.assertFalse(shutdown)
            self.assertEqual(err_type, status.error_type)
            login_h.login.assert_not_called()
            proc_h.kill_gateway.assert_not_called()

    def test_post_authentication_skips_kill_on_500_503(self):
        http = mock.MagicMock()
        http.get_status.return_value = Status(running=True, session=False, error_type="upstream_unavailable", error_code=503)
        proc_h = mock.MagicMock()
        strategy = StrategyHandler(
            http_handler=http,
            login_handler=mock.MagicMock(),
            process_handler=proc_h,
            authentication_strategy="B",
            reauthenticate_wait=0,
            restart_failed_sessions=False,
            restart_wait=0,
            max_reauthenticate_retries=2,
            max_status_check_retries=5,
            status_check_timeout=5,
        )
        success, shutdown, status = strategy._post_authentication()
        self.assertFalse(success)
        self.assertFalse(shutdown)
        self.assertEqual("upstream_unavailable", status.error_type)
        proc_h.kill_gateway.assert_not_called()


class Bug02PollingTimeoutAndStatusRefreshTests(unittest.TestCase):
    def test_status_check_timeout_stops_early_and_updates_callback(self):
        http = mock.MagicMock()
        http.get_status.return_value = Status(running=True, session=True, connected=False, authenticated=False)
        updates = []

        strategy = StrategyHandler(
            http_handler=http,
            login_handler=mock.MagicMock(),
            process_handler=mock.MagicMock(),
            authentication_strategy="B",
            reauthenticate_wait=0,
            restart_failed_sessions=False,
            restart_wait=0,
            max_reauthenticate_retries=1,
            max_status_check_retries=50,
            status_check_timeout=2,
            on_status_update=updates.append,
        )
        fake_clock = iter([0.0, 0.5, 2.1])
        with mock.patch("ibeam.src.handlers.strategy_handler.time.monotonic", side_effect=lambda: next(fake_clock)), \
             mock.patch("ibeam.src.handlers.strategy_handler.time.sleep"):
            strategy._repeatedly_check_status(max_attempts=50)

        self.assertEqual(2, len(updates))
        self.assertEqual(2, http.get_status.call_count)

    def test_strategy_handler_uses_correct_env_var_name_in_log(self):
        src = (REPO_ROOT / "ibeam" / "src" / "handlers" / "strategy_handler.py").read_text(encoding="utf-8")
        self.assertIn("IBEAM_MAX_STATUS_CHECK_RETRIES", src)
        self.assertNotIn("IBEAM_MAX_STATUS_CHECK_ATTEMPTS", src)


class Bug03FailedAuthCircuitBreakerTests(unittest.TestCase):
    def test_step_error_recognizes_modern_ibkr_error_messages_and_shuts_down(self):
        lh = LoginHandler(
            secrets_handler=mock.MagicMock(),
            two_fa_handler=None,
            driver_factory=mock.MagicMock(),
            targets={},
            base_url="http://localhost:5000",
            route_auth="/",
            two_fa_select_target="",
            strict_two_fa_code=True,
            max_immediate_attempts=5,
            oauth_timeout=5,
            max_presubmit_buffer=15,
            min_presubmit_buffer=0,
            max_failed_auth=2,
            outputs_dir="/tmp",
        )
        with mock.patch("ibeam.src.handlers.login_handler.save_screenshot"), \
             mock.patch("ibeam.src.handlers.login_handler.time.sleep"):
            # Unrelated message must not increment failed_attempts
            with self.assertRaises(AttemptException) as ctx0:
                lh.step_error(None, {"text": "Temporary maintenance banner"}, 15, 2, "/tmp")
            self.assertEqual("continue", ctx0.exception.cause)
            self.assertEqual(0, lh.failed_attempts)

            # First real failure
            with self.assertRaises(AttemptException) as ctx1:
                lh.step_error(None, {"text": "  Authentication failed "}, 15, 2, "/tmp")
            self.assertEqual("continue", ctx1.exception.cause)
            self.assertEqual(1, lh.failed_attempts)

            # Second real failure ("Action failed") trips max_failed_auth=2
            with self.assertRaises(AttemptException) as ctx2:
                lh.step_error(None, {"text": "Action failed"}, 15, 2, "/tmp")
            self.assertEqual("shutdown", ctx2.exception.cause)
            self.assertEqual(2, lh.failed_attempts)


class Bug04VersionAndTargetsIsolationTests(unittest.TestCase):
    def test_targets_from_versions_does_not_mutate_input_dict(self):
        base = {"PASSWORD": Target("NAME@@password")}
        resolved = targets_from_versions(base, LoginHandler._VERSIONS[2])
        self.assertNotIn("USER_NAME", base)
        self.assertNotIn("ERROR", base)
        self.assertEqual("NAME@@username", resolved["USER_NAME"].variable)

    def test_check_version_prefers_v2_before_v1(self):
        called_selectors = []

        class _Loc:
            def __init__(self, sel):
                self.sel = sel

            def wait_for(self, state=None, timeout=None):
                called_selectors.append(self.sel)
                if self.sel == '[name="username"]':
                    return None
                raise PlaywrightTimeoutError("missing")

        driver = SimpleNamespace(page=SimpleNamespace(locator=lambda sel: _Loc(sel)))
        version = check_version(driver)
        self.assertEqual(2, version)
        self.assertEqual(['[name="username"]'], called_selectors)

    def test_login_propagates_website_version_on_timeout_and_preserves_self_targets(self):
        base_targets = {"PASSWORD": Target("NAME@@password")}
        secrets = SimpleNamespace(account="u", password="p", key=None)
        lh = LoginHandler(
            secrets_handler=secrets,
            two_fa_handler=None,
            driver_factory=mock.MagicMock(),
            targets=base_targets,
            base_url="http://localhost:5000",
            route_auth="/",
            two_fa_select_target="",
            strict_two_fa_code=True,
            max_immediate_attempts=1,
            oauth_timeout=5,
            max_presubmit_buffer=15,
            min_presubmit_buffer=0,
            max_failed_auth=5,
            outputs_dir="/tmp",
            count_timeout_as_failed=False,
        )
        fake_driver = mock.MagicMock()
        resolved = {"USER_NAME": Target("NAME@@username"), "ERROR": Target("CSS_SELECTOR@@.xyz-errormessage")}
        fake_wait = mock.MagicMock(return_value=(None, None))
        captured = {}

        def fake_handle_timeout(e, targets, driver, website_version, route_auth, base_url, outputs_dir):
            captured["version"] = website_version
            captured["targets"] = targets

        with mock.patch("ibeam.src.handlers.login_handler.start_up_browser", return_value=(fake_driver, None)), \
             mock.patch("ibeam.src.handlers.login_handler.shut_down_browser"), \
             mock.patch.object(lh, "load_page", return_value=(fake_wait, resolved, 2)), \
             mock.patch.object(lh, "attempt", side_effect=PlaywrightTimeoutError("wait timeout")), \
             mock.patch.object(lh, "handle_timeout_exception", side_effect=fake_handle_timeout):
            success, shutdown = lh.login()

        self.assertFalse(success)
        self.assertFalse(shutdown)
        self.assertEqual(2, captured["version"])
        self.assertNotIn("USER_NAME", lh.targets)


class Bug05KillGatewaySigkillFallbackTests(unittest.TestCase):
    def test_kill_gateway_escalates_to_sigkill_when_sigterm_ignored(self):
        proc = mock.MagicMock()
        proc.pid = 4242
        # 1st: initial find -> [proc]; grace loop -> [proc], [proc]; post-grace -> [proc]; final check -> []
        find_results = [[proc], [proc], [proc], []]
        clock = iter([0.0, 0.2, 1.5])

        with mock.patch("ibeam.src.handlers.process_handler._find_procs_by_name", side_effect=find_results), \
             mock.patch("ibeam.src.handlers.process_handler.time.monotonic", side_effect=lambda: next(clock)), \
             mock.patch("ibeam.src.handlers.process_handler.time.sleep"):
            ok = process_handler_mod._kill_gateway("GatewayStart", grace_period=1.0)

        self.assertTrue(ok)
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        proc.wait.assert_called_once_with(timeout=3)


class Bug06StarterUnpackAndJsonSafetyTests(unittest.TestCase):
    def test_ibeam_starter_unpacks_three_values_from_try_authenticating(self):
        starter_src = (REPO_ROOT / "ibeam" / "ibeam_starter.py").read_text(encoding="utf-8")
        tree = ast.parse(starter_src)
        found = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                func = node.value.func
                if isinstance(func, ast.Attribute) and func.attr == "try_authenticating":
                    self.assertEqual(1, len(node.targets))
                    self.assertIsInstance(node.targets[0], ast.Tuple)
                    self.assertEqual(3, len(node.targets[0].elts))
                    found = True
        self.assertTrue(found, "Expected try_authenticating() assignment in ibeam_starter.py")

    def test_get_status_and_validate_handle_malformed_json_and_types(self):
        handler = _make_http_handler()
        for bad_body in ["<html>502</html>", "[]", '{"iserver": "bad"}', '{"iserver": {"authStatus": {"authenticated": true}}, "ssoExpires": "nan"}']:
            handler.tickle = lambda max_attempts=1, _b=bad_body: Status(running=True, session=True, response=_b)
            status = handler.get_status()
            if "authStatus" in bad_body:
                self.assertTrue(status.authenticated)
                self.assertIsNone(status.expires)
            else:
                self.assertFalse(status.authenticated)

        for bad_val in ["not-json", "[]", '{"OTHER": true}']:
            handler.try_request = lambda *a, _b=bad_val, **kw: Status(running=True, session=True, response=_b)
            self.assertFalse(handler.validate())

        handler.try_request = lambda *a, **kw: Status(running=True, session=True, response='{"RESULT": true}')
        self.assertTrue(handler.validate())


class UpstreamHardeningTests(unittest.TestCase):
    def test_driver_passes_disable_dev_shm_usage_when_enabled(self):
        captured_args = []

        class _FakeBrowser:
            def new_context(self, **kwargs):
                ctx = mock.MagicMock()
                ctx.new_page.return_value = mock.MagicMock()
                return ctx

        class _FakePW:
            def __init__(self):
                self.chromium = self

            def launch(self, headless=True, args=None):
                captured_args.append(list(args or []))
                return _FakeBrowser()

        fake_pw_cm = mock.MagicMock()
        fake_pw_cm.start.return_value = _FakePW()

        with mock.patch("ibeam.src.login.driver.sync_playwright", return_value=fake_pw_cm):
            driver_mod.start_driver(disable_dev_shm_usage=True)
            driver_mod.start_driver(disable_dev_shm_usage=False)

        self.assertIn("--disable-dev-shm-usage", captured_args[0])
        self.assertNotIn("--disable-dev-shm-usage", captured_args[1])

    def test_totp_waits_when_remaining_below_threshold(self):
        handler = TotpTwoFaHandler(secret="JBSWY3DPEHPK3PXP", digits=6, period=30, min_remaining_seconds=5, outputs_dir="/tmp")
        # time.time() % 30 == 27.0 -> remaining == 3.0 < 5 -> sleeps 3.5s
        with mock.patch("ibeam.src.two_fa_handlers.totp_handler.time.time", side_effect=[27.0, 31.0]), \
             mock.patch("ibeam.src.two_fa_handlers.totp_handler.time.sleep") as sleep_mock:
            code = handler.get_two_fa_code(None)
        with mock.patch("ibeam.src.two_fa_handlers.totp_handler.time.time", return_value=31.0):
            expected = generate_totp("JBSWY3DPEHPK3PXP")
        sleep_mock.assert_called_once()
        self.assertAlmostEqual(3.5, sleep_mock.call_args[0][0], places=3)
        self.assertEqual(6, len(code))
        self.assertTrue(code.isdigit())
        self.assertEqual(code, expected)

    def test_notification_handler_skips_click_at_depth0_and_retries_click_at_depth1(self):
        self.assertIn("a[onclick*='resendNotification()']", _NOTIFICATION_RESEND_EL)
        self.assertIn("a.xyz-resendnotification", _NOTIFICATION_RESEND_EL)

        resend_loc = mock.MagicMock()
        resend_loc.first = resend_loc
        # Fail first click with PlaywrightError, succeed on second click
        resend_loc.click.side_effect = [PlaywrightError("intercepted"), None]

        err_loc = SimpleNamespace(first=SimpleNamespace(is_visible=lambda: False))

        wait_calls = {"n": 0}

        def fake_wait_for(state=None, timeout=None):
            wait_calls["n"] += 1
            if wait_calls["n"] == 1:
                raise PlaywrightTimeoutError("not yet")
            return None

        def strict_violation(*args, **kwargs):
            raise PlaywrightError("strict mode violation: locator('pre, body') resolved to 2 elements")

        filtered_loc = SimpleNamespace(
            wait_for=strict_violation,
            first=SimpleNamespace(wait_for=fake_wait_for, is_visible=lambda: False),
        )
        success_loc = mock.MagicMock()
        success_loc.filter.return_value = filtered_loc

        def fake_locator(sel):
            if sel == "pre, body":
                return success_loc
            if sel == _NOTIFICATION_RESEND_EL:
                return resend_loc
            return err_loc

        driver = SimpleNamespace(page=SimpleNamespace(locator=fake_locator))
        handler = NotificationResendTwoFaHandler(outputs_dir="/tmp")
        with mock.patch("ibeam.src.two_fa_handlers.notification_resend_handler.time.sleep"):
            ok = handler.check_and_resend(driver, "Client login succeeds", depth=0)

        self.assertTrue(ok)
        self.assertEqual(2, resend_loc.click.call_count)

    def test_target_identify_complex_css_dom_and_dict_fallback(self):
        t = Target(var.TWO_FA_EL_ID)
        self.assertIn("#xyz-field-bronze-response:visible", var.TWO_FA_EL_ID)
        self.assertIn('input[placeholder="Mobile Authenticator App Code"]:visible', var.TWO_FA_EL_ID)
        self.assertIn("login-step-notification", var.TWO_FA_NOTIFICATION_EL)
        self.assertIn(".xyzblock-notification", var.TWO_FA_NOTIFICATION_EL)

        # Dict fallback matches placeholder input
        self.assertTrue(t.identify({"tag": "input", "placeholder": "Mobile Authenticator App Code"}))
        self.assertFalse(t.identify({"tag": "div", "class": "xyz-errormessage"}))

        # DOM locator evaluate strips :visible
        loc = mock.MagicMock()
        loc.evaluate.return_value = True
        self.assertTrue(t.identify({"_locator": loc}))
        called_sel = loc.evaluate.call_args[0][1]
        self.assertNotIn(":visible", called_sel)

    def test_daily_log_retention_deletes_only_expired_date_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            today = datetime.date.today()
            old_file = tmp_path / f"ibeam_log__{(today - datetime.timedelta(days=20)).strftime('%Y-%m-%d')}.txt"
            keep_file = tmp_path / f"ibeam_log__{(today - datetime.timedelta(days=5)).strftime('%Y-%m-%d')}.txt"
            non_date = tmp_path / "ibeam_log__notes.txt"
            for f in (old_file, keep_file, non_date):
                f.write_text("x", encoding="utf-8")

            handler = logs.DailyRotatingFileHandler(str(tmp_path / "ibeam_log"), retention_days=14)
            handler.close()

            self.assertFalse(old_file.exists())
            self.assertTrue(keep_file.exists())
            self.assertTrue(non_date.exists())

    def test_requirements_keeps_playwright_and_security_pins(self):
        req_text = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("playwright>=", req_text)
        self.assertIn("certifi>=2026.10.19", req_text)
        self.assertIn("urllib3>=2.8.0,<3.0", req_text)
        self.assertNotIn("selenium", req_text.lower())
        self.assertNotIn("pyvirtualdisplay", req_text.lower())


class Bug08NotificationStrictModeAndShortCircuitTests(unittest.TestCase):
    """ISS-012 / BUG-08: strict mode multi-node <body><pre>, explicit False return, and short-circuits."""

    @staticmethod
    def _make_dom_page(nodes: list[dict]):
        """Simulate a minimal DOM supporting locator('pre, body').filter(has_text=...) with strict mode."""
        class _MultiNodeLocator:
            def __init__(self, matched):
                self._matched = matched

            def filter(self, has_text: str = ""):
                return _MultiNodeLocator([n for n in self._matched if has_text in n.get("text", "")])

            @property
            def first(self):
                return _MultiNodeLocator(self._matched[:1])

            def is_visible(self):
                return bool(self._matched and self._matched[0].get("visible", False))

            def inner_text(self, timeout=None):
                return self._matched[0].get("text", "") if self._matched else ""

            def wait_for(self, state=None, timeout=None):
                if len(self._matched) > 1:
                    raise PlaywrightError(
                        f"Locator.wait_for: Error: strict mode violation: "
                        f"resolved to {len(self._matched)} elements"
                    )
                if len(self._matched) == 1 and (state != "visible" or self._matched[0].get("visible")):
                    return None
                raise PlaywrightTimeoutError("element not visible")

            def click(self, timeout=None):
                return None

        def _locator(sel: str):
            selectors = [s.strip() for s in sel.split(",")]
            matched = [
                n for n in nodes
                if any(
                    n.get("tag") == s
                    or (s.startswith(".") and s[1:] in n.get("classes", ()))
                    or s == n.get("selector")
                    for s in selectors
                )
            ]
            return _MultiNodeLocator(matched)

        return SimpleNamespace(locator=_locator)

    def test_strict_mode_multi_element_body_pre_succeeds_via_first(self):
        page = self._make_dom_page([
            {"tag": "body", "text": "Client login succeeds", "visible": True},
            {"tag": "pre", "text": "Client login succeeds", "visible": True},
        ])
        driver = SimpleNamespace(page=page)
        handler = NotificationResendTwoFaHandler(outputs_dir="/tmp")

        ok = handler.check_and_resend(driver, "Client login succeeds", depth=0)
        self.assertTrue(ok)

    def test_interact_with_notification_returns_false_explicitly_on_exception(self):
        handler = NotificationResendTwoFaHandler(outputs_dir="/tmp")
        driver = SimpleNamespace(page=SimpleNamespace())

        with mock.patch.object(handler, "check_and_resend", side_effect=RuntimeError("boom")), \
             mock.patch("ibeam.src.two_fa_handlers.notification_resend_handler.time.sleep"), \
             mock.patch("ibeam.src.two_fa_handlers.notification_resend_handler.save_screenshot") as shot_mock:
            ok = handler.interact_with_notification(driver, "Client login succeeds")

        self.assertIs(ok, False)
        shot_mock.assert_called_once()

    def test_check_and_resend_short_circuits_on_success_before_resend(self):
        nodes = [
            {"tag": "body", "text": "Waiting for 2FA", "visible": True},
            {"tag": "a", "selector": _NOTIFICATION_RESEND_EL, "visible": True},
        ]
        page = self._make_dom_page(nodes)
        resend_clicks = {"n": 0}
        orig_locator = page.locator

        def wrapped_locator(sel):
            loc = orig_locator(sel)
            if sel == "pre, body":
                orig_filter = loc.filter

                def mutating_filter(has_text=""):
                    res = orig_filter(has_text=has_text)
                    # After depth=0 wait_for fails once, success page arrives before depth=1 resend
                    orig_wait = res.first.wait_for

                    def fake_wait(state=None, timeout=None):
                        try:
                            return orig_wait(state=state, timeout=timeout)
                        except PlaywrightTimeoutError:
                            nodes[0]["text"] = "Client login succeeds"
                            nodes.append({"tag": "pre", "text": "Client login succeeds", "visible": True})
                            raise

                    return SimpleNamespace(
                        first=SimpleNamespace(wait_for=fake_wait, is_visible=res.first.is_visible)
                    )

                return SimpleNamespace(filter=mutating_filter)
            if sel == _NOTIFICATION_RESEND_EL:
                return SimpleNamespace(
                    first=SimpleNamespace(
                        wait_for=lambda **kw: None,
                        click=lambda **kw: resend_clicks.__setitem__("n", resend_clicks["n"] + 1),
                    )
                )
            return loc

        driver = SimpleNamespace(page=SimpleNamespace(locator=wrapped_locator))
        handler = NotificationResendTwoFaHandler(outputs_dir="/tmp")
        ok = handler.check_and_resend(driver, "Client login succeeds", depth=0)
        self.assertTrue(ok)
        self.assertEqual(0, resend_clicks["n"])

    def test_check_and_resend_short_circuits_on_error_element(self):
        page = self._make_dom_page([
            {"tag": "body", "text": "Error page", "visible": True},
            {"tag": "div", "classes": ("xyz-errormessage",), "text": "Authentication failed", "visible": True},
        ])
        driver = SimpleNamespace(page=page)
        handler = NotificationResendTwoFaHandler(outputs_dir="/tmp")

        with mock.patch("ibeam.src.two_fa_handlers.notification_resend_handler._NOTIFICATION_RESEND_INTERVAL", 0):
            ok = handler.check_and_resend(driver, "Client login succeeds", depth=0)

        self.assertIs(ok, False)


class Bug09GatewayStartupReadinessTests(unittest.TestCase):
    """ISS-013 / BUG-09: Phase 2 must wait past Connection refused and suppress premature hints."""

    def test_try_starting_gateway_waits_past_connection_refused_until_serving(self):
        http_handler = _make_http_handler()
        probe_calls = {"n": 0}

        def fake_url_request(url, method="GET"):
            probe_calls["n"] += 1
            if probe_calls["n"] <= 2:
                raise URLError(ConnectionRefusedError(111, "Connection refused"))
            return io.BytesIO(b"OK")

        http_handler.url_request = fake_url_request
        fake_proc = SimpleNamespace(pid=9527)

        with mock.patch.object(process_handler_mod, "_find_procs_by_name", side_effect=[[], [fake_proc]]), \
             mock.patch.object(process_handler_mod, "_start_gateway"), \
             mock.patch.object(process_handler_mod.time, "sleep") as sleep_mock, \
             self.assertLogs("ibeam.http_handler", level="DEBUG") as http_logs, \
             self.assertLogs("ibeam.process_handler", level="INFO") as proc_logs:
            pids = process_handler_mod._try_starting_gateway(
                gateway_process_match="GatewayStart",
                gateway_dir="/srv/clientportal.gw",
                gateway_startup=30,
                verify_connection=http_handler.base_route,
            )

        self.assertEqual([9527], pids)
        self.assertEqual(3, probe_calls["n"])
        self.assertEqual(2, sleep_mock.call_count)
        # Startup probes must NOT emit noisy INFO "Consider increasing IBEAM_GATEWAY_STARTUP"
        info_records = [r for r in http_logs.records if r.levelno >= logging.INFO]
        self.assertEqual([], info_records)
        self.assertTrue(any("Gateway connection established" in m for m in proc_logs.output))

    def test_try_starting_gateway_logs_error_when_startup_budget_exhausted(self):
        http_handler = _make_http_handler()
        http_handler.url_request = lambda *a, **kw: (_ for _ in ()).throw(
            URLError(ConnectionRefusedError(111, "Connection refused"))
        )
        fake_proc = SimpleNamespace(pid=9528)
        clock = {"t": 100.0}

        def fake_time():
            clock["t"] += 2.0
            return clock["t"]

        with mock.patch.object(process_handler_mod, "_find_procs_by_name", side_effect=[[], [fake_proc]]), \
             mock.patch.object(process_handler_mod, "_start_gateway"), \
             mock.patch.object(process_handler_mod.time, "sleep"), \
             mock.patch.object(process_handler_mod.time, "time", side_effect=fake_time), \
             self.assertLogs("ibeam.process_handler", level="ERROR") as err_logs:
            pids = process_handler_mod._try_starting_gateway(
                gateway_process_match="GatewayStart",
                gateway_dir="/srv/clientportal.gw",
                gateway_startup=5,
                verify_connection=http_handler.base_route,
            )

        self.assertEqual([9528], pids)
        self.assertTrue(any("Consider increasing IBEAM_GATEWAY_STARTUP timeout" in m for m in err_logs.output))

    def test_strategy_skips_browser_login_on_gateway_unavailable(self):
        http_handler = mock.MagicMock()
        unavailable = Status(
            running=True,
            session=False,
            error_type="gateway_unavailable",
            error_code="connection_refused",
        )
        http_handler.get_status.return_value = unavailable
        login_handler = mock.MagicMock()
        process_handler = mock.MagicMock()

        strategy = StrategyHandler(
            http_handler=http_handler,
            login_handler=login_handler,
            process_handler=process_handler,
            authentication_strategy="B",
            reauthenticate_wait=1,
            restart_failed_sessions=True,
            restart_wait=1,
            max_reauthenticate_retries=1,
            max_status_check_retries=1,
        )

        success, shutdown, returned = strategy.try_authenticating()
        self.assertFalse(success)
        self.assertFalse(shutdown)
        self.assertEqual("gateway_unavailable", returned.error_type)
        login_handler.login.assert_not_called()


class Def03NotificationHandlerGuardTests(unittest.TestCase):
    """ISS-014 / DEF-03: step_two_fa_notification must guard handlers lacking interact_with_notification."""

    def test_step_two_fa_notification_handles_handler_without_interact_method(self):
        lh = LoginHandler(
            secrets_handler=mock.MagicMock(),
            two_fa_handler=TotpTwoFaHandler(secret="JBSWY3DPEHPK3PXP", outputs_dir="/tmp"),
            driver_factory=mock.MagicMock(),
            targets={},
            base_url="http://localhost:5000",
            route_auth="/sso/Login",
            two_fa_select_target="IB Key",
            strict_two_fa_code=True,
            max_immediate_attempts=3,
            oauth_timeout=5,
            max_presubmit_buffer=30,
            min_presubmit_buffer=5,
            max_failed_auth=5,
            outputs_dir="/tmp",
        )
        targets = {
            "SUCCESS": Target("TAG_NAME@@Client login succeeds"),
            "IBKEY_PROMO": Target("CLASS_NAME@@ibkey-promo-skip"),
            "ERROR": Target("CSS_SELECTOR@@.xyz-errormessage"),
        }
        wait_mock = mock.MagicMock(return_value=({"text": "Client login succeeds"}, targets["SUCCESS"]))
        driver = SimpleNamespace(refresh=mock.MagicMock())

        with self.assertLogs("ibeam.login_handler", level="WARNING") as warn_logs:
            trigger, target = lh.step_two_fa_notification(
                targets=targets,
                wait_and_identify_trigger=wait_mock,
                driver=driver,
                two_fa_handler=lh.two_fa_handler,
            )

        self.assertEqual(targets["SUCCESS"], target)
        self.assertEqual("Client login succeeds", trigger["text"])
        driver.refresh.assert_not_called()
        wait_mock.assert_called_once()
        self.assertTrue(any("interact_with_notification()" in m for m in warn_logs.output))


if __name__ == "__main__":
    unittest.main()
