"""Unit tests for GatewayClient and SecretsHandler (Playwright architecture)."""

from __future__ import annotations

import logging
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.ibeam.src._stub_deps import ensure_optional_deps_stubbed

ensure_optional_deps_stubbed()

from ibeam.src.gateway_client import GatewayClient
from ibeam.src.handlers.http_handler import Status
from ibeam.src.handlers.secrets_handler import (
    SECRETS_SOURCE_ENV,
    SECRETS_SOURCE_FS,
    SecretsHandler,
)


class _FakeHttpHandler:
    def __init__(self, validate_results=None):
        self._validate_results = list(validate_results or [True])
        self.validate_calls = 0
        self.reauthenticate_calls = 0
        self.logout_calls = 0

    def validate(self) -> bool:
        self.validate_calls += 1
        if self._validate_results:
            return self._validate_results.pop(0)
        return True

    def reauthenticate(self):
        self.reauthenticate_calls += 1
        return None

    def logout(self):
        self.logout_calls += 1
        return None


class _FakeStrategyHandler:
    def __init__(self, results=None):
        self.on_status_update = None
        self.login_handler = SimpleNamespace(failed_attempts=0)
        self._results = list(results or [])
        self.calls = 0

    def try_authenticating(self, request_retries=1):
        self.calls += 1
        if self._results:
            return self._results.pop(0)
        return True, False, Status(running=True, session=True, connected=True, authenticated=True, session_id="S1", server_name="Srv1")


class _FakeProcessHandler:
    def __init__(self, kill_result=True):
        self.start_calls = 0
        self.kill_calls = 0
        self.kill_result = kill_result

    def start_gateway(self):
        self.start_calls += 1
        return [101]

    def kill_gateway(self):
        self.kill_calls += 1
        return self.kill_result


def _make_client(
    *,
    http_handler=None,
    strategy_handler=None,
    process_handler=None,
    active=True,
    log_heartbeat_interval=600,
    validation_failure_reauth_threshold=3,
    gateway_timeout_restart_threshold=3,
    gateway_restart_cooldown=300,
):
    client = GatewayClient(
        http_handler=http_handler or _FakeHttpHandler(),
        strategy_handler=strategy_handler or _FakeStrategyHandler(),
        process_handler=process_handler or _FakeProcessHandler(),
        health_server_port=0,
        spawn_new_processes=False,
        maintenance_interval=60,
        request_retries=2,
        gateway_timeout_restart_threshold=gateway_timeout_restart_threshold,
        gateway_restart_cooldown=gateway_restart_cooldown,
        active=active,
        log_heartbeat_interval=log_heartbeat_interval,
        validation_failure_reauth_threshold=validation_failure_reauth_threshold,
    )
    client._scheduler = mock.MagicMock()
    return client


def _cleanup_client(client):
    client.shutdown()
    if getattr(client, "_health_server", None) is not None:
        client._health_server.server_close()


class SecretsHandlerTests(unittest.TestCase):
    def test_env_and_fs_secret_reading_with_stripping(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret_file = Path(tmp) / "IBEAM_PASSWORD"
            secret_file.write_text("\tmy-secret-pass\r\n", encoding="utf-8")

            env_handler = SecretsHandler(secrets_source=SECRETS_SOURCE_ENV)
            with mock.patch.dict(
                os.environ,
                {"IBEAM_ACCOUNT": "alice\r\n", "IBEAM_PASSWORD": "  pass  ", "IBEAM_KEY": "k1"},
                clear=True,
            ):
                self.assertEqual("alice", env_handler.account)
                self.assertEqual("pass  ", env_handler.secret_value("utf-8", "IBEAM_PASSWORD", lstrip=" ", rstrip="\r\n"))
                self.assertEqual("k1", env_handler.key)

            fs_handler = SecretsHandler(secrets_source=SECRETS_SOURCE_FS)
            with mock.patch.dict(
                os.environ,
                {"IBEAM_PASSWORD": str(secret_file), "IBEAM_ACCOUNT": str(Path(tmp) / "missing")},
                clear=True,
            ):
                self.assertEqual("my-secret-pass", fs_handler.secret_value("utf-8", "IBEAM_PASSWORD", lstrip="\t", rstrip="\r\n"))
                self.assertIsNone(fs_handler.account)


class GatewayClientMaintenanceTests(unittest.TestCase):
    def test_init_binds_on_status_update_and_handles_activate_deactivate(self):
        strategy = _FakeStrategyHandler()
        http = _FakeHttpHandler()
        proc = _FakeProcessHandler()
        client = _make_client(http_handler=http, strategy_handler=strategy, process_handler=proc, active=False)
        try:
            self.assertEqual(client._record_status, strategy.on_status_update)
            self.assertFalse(client.active)
            self.assertFalse(client.is_ready())

            self.assertTrue(client.on_activate())
            self.assertTrue(client.active)

            self.assertTrue(client.on_deactivate())
            self.assertFalse(client.active)
            self.assertEqual(1, http.logout_calls)
            self.assertEqual(1, proc.kill_calls)
        finally:
            _cleanup_client(client)

    def test_session_id_change_tracked_and_logged_without_false_positives(self):
        statuses = [
            (True, False, Status(running=True, session=True, connected=True, authenticated=True, session_id="S_A", server_name="JifH1")),
            (True, False, Status(running=True, session=True, connected=True, authenticated=True, session_id="S_A", server_name="JifH1")),
            (True, False, Status(running=True, session=True, connected=True, authenticated=True, session_id="S_B", server_name="JifH1")),
        ]
        client = _make_client(
            http_handler=_FakeHttpHandler([True, True, True]),
            strategy_handler=_FakeStrategyHandler(statuses),
            log_heartbeat_interval=600,
        )
        try:
            with self.assertLogs("ibeam.gateway_client", level="DEBUG") as cm:
                client._maintenance()
                self.assertEqual(0, client.get_status_json()["sessionChangeCount"])
                client._maintenance()
                self.assertEqual(0, client.get_status_json()["sessionChangeCount"])
                client._maintenance()
                self.assertEqual(1, client.get_status_json()["sessionChangeCount"])

            output = "\n".join(cm.output)
            self.assertIn("Session ID changed without relogin: S_A -> S_B", output)
            # Second cycle is steady-state within heartbeat interval -> Maintenance logged at DEBUG, not INFO
            self.assertIn("DEBUG:ibeam.gateway_client:Maintenance", output)
            # Third cycle changed session_id -> Gateway running logged at INFO again
            self.assertIn("INFO:ibeam.gateway_client:Gateway running and authenticated, session id: S_B", output)
        finally:
            _cleanup_client(client)

    def test_validation_failures_trigger_lightweight_reauthenticate_at_threshold(self):
        statuses = [
            (True, False, Status(running=True, session=True, connected=True, authenticated=True, session_id="S1")),
            (True, False, Status(running=True, session=True, connected=True, authenticated=True, session_id="S1")),
            (True, False, Status(running=True, session=True, connected=True, authenticated=True, session_id="S1")),
        ]
        http = _FakeHttpHandler([False, False, False])
        client = _make_client(
            http_handler=http,
            strategy_handler=_FakeStrategyHandler(statuses),
            validation_failure_reauth_threshold=3,
        )
        try:
            client._maintenance()
            self.assertEqual(0, http.reauthenticate_calls)
            self.assertFalse(client.is_ready())
            client._maintenance()
            self.assertEqual(0, http.reauthenticate_calls)
            client._maintenance()
            self.assertEqual(1, http.reauthenticate_calls)
            self.assertEqual(0, client._consecutive_validation_failures)
        finally:
            _cleanup_client(client)

    def test_manual_authenticate_suppresses_shutdown_and_resets_failed_attempts(self):
        strategy = _FakeStrategyHandler([
            (False, True, Status(running=True, session=False)),
        ])
        strategy.login_handler.failed_attempts = 4
        client = _make_client(strategy_handler=strategy, active=False)
        try:
            client._should_shutdown = True
            res = client.on_authenticate()
            self.assertFalse(res["success"])
            self.assertFalse(client.get_shutdown_status())
            self.assertTrue(client.active)
            self.assertEqual(0, strategy.login_handler.failed_attempts)
        finally:
            _cleanup_client(client)

    def test_timeout_streak_respects_cooldown(self):
        client = _make_client(gateway_timeout_restart_threshold=2, gateway_restart_cooldown=300)
        try:
            t_status = Status(running=True, error_type="gateway_timeout")
            self.assertFalse(client._maybe_restart_unresponsive_gateway(t_status))
            self.assertTrue(client._maybe_restart_unresponsive_gateway(t_status))
            self.assertEqual(1, client.process_handler.kill_calls)
            # Immediate next streak hits cooldown
            self.assertFalse(client._maybe_restart_unresponsive_gateway(t_status))
            self.assertFalse(client._maybe_restart_unresponsive_gateway(t_status))
            self.assertEqual(1, client.process_handler.kill_calls)
        finally:
            _cleanup_client(client)


if __name__ == "__main__":
    unittest.main()
