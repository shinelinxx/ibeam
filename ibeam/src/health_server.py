import json
import threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
import logging

_LOGGER = logging.getLogger('ibeam.' + Path(__file__).stem)


def new_health_server(port: int, check_ready, get_shutdown_status,
                      activate_callback: callable,
                      deactivate_callback: callable,
                      authenticate_callback: callable,
                      get_status_json: callable):
    class HealthzHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == '/livez':
                return self._live()
            elif self.path == '/readyz':
                return self._ready()
            elif self.path == '/activate':
                return self._activate()
            elif self.path == '/deactivate':
                return self._deactivate()
            elif self.path == '/authenticate':
                return self._authenticate()
            elif self.path == '/status':
                return self._status()
            self.send_error(404, 'Not Found')

        def _live(self):
            if get_shutdown_status():
                self._send_500()
            else:
                self._send_ok()

        def _ready(self):
            if not check_ready():
                return self._not_ready()
            self._send_ok()

        def _activate(self):
            if activate_callback():
                return self._send_ok()
            else:
                return self._send_500()

        def _deactivate(self):
            if deactivate_callback():
                return self._send_ok()
            else:
                return self._send_500()

        def _authenticate(self):
            result = authenticate_callback()
            self._send_json(200 if result.get('success') else 500, result)

        def _status(self):
            result = get_status_json()
            self._send_json(200 if result.get('ready') else 503, result)

        def _write_body(self, body: bytes):
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                _LOGGER.debug('Health check client disconnected before the response was written')

        def _send_ok(self):
            self.send_response(200)
            self.send_header('Content-type', 'text/html')
            self.end_headers()
            self._write_body(b'OK')

        def _send_500(self):
            self.send_response(500)
            self.send_header('Content-type', 'text/html')
            self.end_headers()
            self._write_body(b'Internal Error')

        def _not_ready(self):
            self.send_response(503)
            self.send_header('Content-type', 'text/html')
            self.end_headers()
            self._write_body(b'Not Ready')

        def _send_json(self, code, data):
            self.send_response(code)
            self.send_header('Content-type', 'application/json')
            self.end_headers()
            self._write_body(json.dumps(data).encode())

        def log_message(self, format, *args):
            # Suppress default request logging for /livez and /readyz
            if len(args) > 0 and isinstance(args[0], str):
                if '/livez' in args[0] or '/readyz' in args[0]:
                    return
            _LOGGER.debug(format % args)

    server = ThreadingHTTPServer(('', port), HealthzHandler)
    server.daemon_threads = True
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    _LOGGER.info(f'Health server started at port={port}')
    return server
