import json
import socket
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import urlopen

from tests.ibeam.src._stub_deps import ensure_optional_deps_stubbed

ensure_optional_deps_stubbed()

from ibeam.src.gateway_client import GatewayClient
from ibeam.src.health_server import new_health_server
from ibeam.src.handlers.http_handler import HttpHandler, Status


class FakeProcessHandler:
    def __init__(self):
        self.kill_calls = 0
        self.start_calls = 0

    def kill_gateway(self):
        self.kill_calls += 1
        return True

    def start_gateway(self):
        self.start_calls += 1
        return [123]


def bare_client():
    client = GatewayClient.__new__(GatewayClient)
    client._active = True
    client._should_shutdown = False
    client._authenticating = False
    client._status_lock = threading.Lock()
    client._last_status = Status()
    client._last_status_checked_at = None
    client._cached_ready = False
    client._consecutive_failures = 0
    client._last_failure_reason = 'not_checked'
    client._gateway_timeout_streak = 0
    client._last_gateway_restart_at = 0.0
    client.maintenance_interval = 60
    client.gateway_timeout_restart_threshold = 3
    client.gateway_restart_cooldown = 300
    client.process_handler = FakeProcessHandler()
    return client


class ResilienceTests(unittest.TestCase):
    def test_cached_status_does_not_call_gateway(self):
        client = bare_client()
        status = Status(running=True, session=True, connected=True, authenticated=True)
        client._record_status(status)
        result = client.get_status_json()
        self.assertTrue(result['ready'])
        self.assertFalse(result['stale'])
        self.assertEqual(0, result['consecutiveFailures'])

    def test_gateway_timeout_is_classified(self):
        handler = HttpHandler.__new__(HttpHandler)
        handler.request_timeout = 1
        handler.url_request = lambda *args, **kwargs: (_ for _ in ()).throw(socket.timeout('timed out'))
        status = handler.try_request('http://localhost:5000/tickle')
        self.assertEqual('gateway_timeout', status.error_type)
        self.assertEqual('timeout', status.error_code)

    def test_restart_requires_three_consecutive_timeouts(self):
        client = bare_client()
        timeout_status = Status(running=True, error_type='gateway_timeout')
        self.assertFalse(client._maybe_restart_unresponsive_gateway(timeout_status))
        self.assertFalse(client._maybe_restart_unresponsive_gateway(timeout_status))
        self.assertTrue(client._maybe_restart_unresponsive_gateway(timeout_status))
        self.assertEqual(1, client.process_handler.kill_calls)
        self.assertEqual(1, client.process_handler.start_calls)

        upstream_status = Status(running=True, error_type='upstream_unavailable', error_code=503)
        self.assertFalse(client._maybe_restart_unresponsive_gateway(upstream_status))
        self.assertEqual(1, client.process_handler.kill_calls)

    def test_status_endpoint_returns_cached_503_quickly(self):
        server = new_health_server(
            0,
            lambda: False,
            lambda: False,
            lambda: True,
            lambda: True,
            lambda: {'success': False},
            lambda: {'ready': False, 'reason': 'gateway_timeout'},
        )
        try:
            started = time.monotonic()
            with self.assertRaises(HTTPError) as raised:
                urlopen(f'http://127.0.0.1:{server.server_port}/status', timeout=1)
            self.assertEqual(503, raised.exception.code)
            payload = json.loads(raised.exception.read().decode())
            self.assertEqual('gateway_timeout', payload['reason'])
            self.assertLess(time.monotonic() - started, 0.5)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    unittest.main()
