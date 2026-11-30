import logging
import sys
import threading
import time

from datetime import datetime, timezone
from pathlib import Path
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from ibeam.src.health_server import new_health_server
from ibeam.src.handlers.http_handler import HttpHandler, Status
from ibeam.src.handlers.process_handler import ProcessHandler
from ibeam.src.handlers.strategy_handler import StrategyHandler

sys.path.insert(0, str(Path(__file__).parent.parent))

_LOGGER = logging.getLogger('ibeam.' + Path(__file__).stem)

class GatewayClient():

    def __init__(self,
                 http_handler: HttpHandler,
                 strategy_handler: StrategyHandler,
                 process_handler: ProcessHandler,
                 health_server_port: int,
                 spawn_new_processes: bool,
                 maintenance_interval: int,
                 request_retries: int,
                 gateway_timeout_restart_threshold: int = 3,
                 gateway_restart_cooldown: int = 300,
                 active:bool=True,
                 log_heartbeat_interval: int = 600,
                 validation_failure_reauth_threshold: int = 3,
                 ):

        self._should_shutdown = False

        self.http_handler = http_handler
        self.strategy_handler = strategy_handler
        self.process_handler = process_handler

        self.health_server_port = health_server_port
        self.spawn_new_processes = spawn_new_processes
        self.maintenance_interval = maintenance_interval
        self.request_retries = request_retries
        self.gateway_timeout_restart_threshold = max(gateway_timeout_restart_threshold, 0)
        self.gateway_restart_cooldown = max(gateway_restart_cooldown, 0)
        self.log_heartbeat_interval = max(int(log_heartbeat_interval), 0)
        self.validation_failure_reauth_threshold = max(int(validation_failure_reauth_threshold), 0)

        self._concurrent_maintenance_attempts = 1
        self._authenticating = False
        self._authentication_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._active = active
        self._last_status = Status()
        self._last_status_checked_at = None
        self._cached_ready = False
        self._consecutive_failures = 0
        self._last_failure_reason = 'not_checked'
        self._gateway_timeout_streak = 0
        self._last_gateway_restart_at = 0.0
        self._last_session_id = None
        self._session_change_count = 0
        self._consecutive_validation_failures = 0
        self._last_heartbeat_log_at = 0.0

        if hasattr(self.strategy_handler, 'on_status_update') and self.strategy_handler.on_status_update is None:
            self.strategy_handler.on_status_update = self._record_status

        self._health_server = new_health_server(
            self.health_server_port,
            self.is_ready,
            self.get_shutdown_status,
            self.on_activate,
            self.on_deactivate,
            self.on_authenticate,
            self.get_status_json,
        )

    def get_shutdown_status(self) -> bool:
        return self._should_shutdown

    def _status_is_ready(self, status: Status) -> bool:
        return bool(status and status.authenticated and status.connected and not status.competing)

    def _status_reason(self, status: Status) -> str:
        if status is None:
            return 'unknown'
        if status.error_type:
            return status.error_type
        if not status.running:
            return 'gateway_not_running'
        if not status.session:
            return 'no_session'
        if status.competing:
            return 'competing_session'
        if not status.connected:
            return 'not_connected'
        if not status.authenticated:
            return 'not_authenticated'
        return 'healthy'

    def _record_status(self, status: Status):
        ready = self._status_is_ready(status)
        with self._status_lock:
            self._last_status = status or Status()
            self._last_status_checked_at = time.time()
            self._cached_ready = ready
            if ready:
                self._consecutive_failures = 0
                self._last_failure_reason = None
            else:
                self._consecutive_failures += 1
                self._last_failure_reason = self._status_reason(status)

    def _record_failure(self, reason: str):
        with self._status_lock:
            self._last_status_checked_at = time.time()
            self._cached_ready = False
            self._consecutive_failures += 1
            self._last_failure_reason = reason

    def is_ready(self) -> bool:
        with self._status_lock:
            checked_at = self._last_status_checked_at
            cached_ready = self._cached_ready
        if checked_at is None:
            return False
        max_age = max(self.maintenance_interval * 2, 30)
        fresh = time.time() - checked_at <= max_age
        return bool(self._active and not self._should_shutdown and cached_ready and fresh)

    def get_status_json(self) -> dict:
        """Return the cached IBeam status without blocking on the Gateway."""
        now = time.time()
        with self._status_lock:
            status = self._last_status
            checked_at = self._last_status_checked_at
            age_seconds = None if checked_at is None else round(now - checked_at, 3)
            max_age = max(self.maintenance_interval * 2, 30)
            stale = checked_at is None or age_seconds > max_age
            ready = bool(
                self._active and not self._should_shutdown
                and self._cached_ready and not stale
            )
            return {
                'active': self._active,
                'authenticating': self._authenticating,
                'shutdown': self._should_shutdown,
                'ready': ready,
                'stale': stale,
                'checkedAt': None if checked_at is None else datetime.fromtimestamp(checked_at, timezone.utc).isoformat(),
                'ageSeconds': age_seconds,
                'consecutiveFailures': self._consecutive_failures,
                'reason': self._last_failure_reason,
                'authenticated': status.authenticated,
                'connected': status.connected,
                'competing': status.competing,
                'session': status.session,
                'serverName': status.server_name,
                'sessionId': status.session_id,
                'sessionChangeCount': getattr(self, '_session_change_count', 0),
            }

    def start_and_authenticate(self, request_retries=1) -> (bool, bool, Status):
        """Starts the gateway and authenticates using the credentials stored."""

        self.process_handler.start_gateway()

        success, shutdown, status = self.strategy_handler.try_authenticating(request_retries=request_retries)
        self._should_shutdown = shutdown
        self._record_status(status)
        return success, shutdown, status

    def on_authenticate(self) -> dict:
        """Manually trigger authentication. Activates if dormant, then authenticates immediately.

        Unlike maintenance-triggered auth, manual auth:
        - Does NOT propagate shutdown (wrong password shouldn't kill ibeam)
        - Resets the failed-auth counter so user can retry after fixing credentials
        - Resets shutdown state if previously shut down
        """
        _LOGGER.info('Manual authentication triggered')

        if not self._authentication_lock.acquire(blocking=False):
            _LOGGER.info('Authentication already in progress, skipping')
            return {'success': False, 'message': 'Authentication already in progress'}

        if not self._active:
            _LOGGER.info('Activating before manual authentication')
            self._active = True

        # Reset shutdown state so manual auth can recover from previous failures
        if self._should_shutdown:
            _LOGGER.info('Resetting shutdown state for manual authentication')
            self._should_shutdown = False

        # Reset the login_handler's failed attempt counter
        self.strategy_handler.login_handler.failed_attempts = 0

        self._authenticating = True
        try:
            success, shutdown, status = self.start_and_authenticate(request_retries=self.request_retries)

            if shutdown:
                # Don't propagate shutdown from manual auth — just report the error
                self._should_shutdown = False
                _LOGGER.warning('Manual authentication hit max failed attempts, but shutdown is suppressed for manual mode')
                # Reset counter again so next manual attempt is possible
                self.strategy_handler.login_handler.failed_attempts = 0
                return {'success': False, 'message': 'Authentication failed: invalid credentials or max attempts reached'}
            elif success:
                _LOGGER.info(f'Manual authentication successful, session id: {status.session_id}')
                if not self.http_handler.validate():
                    self._record_failure('validation_failed')
                return {'success': True, 'message': 'Authenticated successfully'}
            else:
                return {'success': False, 'message': 'Authentication failed'}
        except Exception as e:
            _LOGGER.error(f'Manual authentication error: {e}')
            return {'success': False, 'message': str(e)}
        finally:
            self._authenticating = False
            self._authentication_lock.release()

    def on_activate(self) -> bool:
        if self._active:
            return True

        _LOGGER.info('Activating')
        self._active = True
        return True

    def on_deactivate(self) -> bool:
        if not self._active:
            return True

        _LOGGER.info('Deactivating')
        self._active = False
        self._record_failure('inactive')
        self.http_handler.logout()
        self.process_handler.kill_gateway()
        return True

    def build_scheduler(self):
        if self.spawn_new_processes:
            _LOGGER.warning(
                'IBEAM_SPAWN_NEW_PROCESSES is incompatible with shared health state; '
                'using threads for maintenance instead.'
            )
        executors = {'default': ThreadPoolExecutor(self._concurrent_maintenance_attempts)}
        job_defaults = {'coalesce': True, 'max_instances': self._concurrent_maintenance_attempts}
        self._scheduler = BackgroundScheduler(executors=executors, job_defaults=job_defaults, timezone='UTC')
        self._scheduler.add_job(self._maintenance, trigger=IntervalTrigger(seconds=self.maintenance_interval))

    def maintain(self):
        self.build_scheduler()
        _LOGGER.info(f'Starting maintenance with interval {self.maintenance_interval} seconds')
        self._scheduler.start()
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt as e:
            _LOGGER.info('Keyboard interrupt, shutting down.')
            pass
        self._scheduler.remove_all_jobs()
        self._scheduler.shutdown(wait=False)
        self.shutdown()

    def _maintenance(self):
        if not self._active:
            _LOGGER.info('Maintenance skipped, GatewayClient is not active.')
            return

        if not self._authentication_lock.acquire(blocking=False):
            _LOGGER.info('Maintenance skipped, authentication in progress.')
            return

        heartbeat_interval = getattr(self, 'log_heartbeat_interval', 600)
        now = time.monotonic()
        last_heartbeat = getattr(self, '_last_heartbeat_log_at', 0.0)
        was_ready = getattr(self, '_cached_ready', False)
        should_log_info = (
            not was_ready
            or heartbeat_interval == 0
            or last_heartbeat == 0.0
            or (now - last_heartbeat) >= heartbeat_interval
        )

        if should_log_info:
            _LOGGER.info('Maintenance')
        else:
            _LOGGER.debug('Maintenance')

        self._authenticating = True
        try:
            success, shutdown, status = self.start_and_authenticate(request_retries=self.request_retries)
        except Exception:
            self._record_failure('maintenance_error')
            _LOGGER.exception('Unexpected maintenance error')
            return
        finally:
            self._authenticating = False
            self._authentication_lock.release()

        if self._maybe_restart_unresponsive_gateway(status):
            return

        if shutdown:
            _LOGGER.warning('Shutting IBeam down due to critical error.')
            self._scheduler.remove_all_jobs()
            self._scheduler.shutdown(False)
            if self._health_server:
                self._health_server.shutdown()
        elif success:
            prev_session_id = getattr(self, '_last_session_id', None)
            session_changed = bool(
                prev_session_id and status.session_id and status.session_id != prev_session_id
            )
            if session_changed:
                self._session_change_count = getattr(self, '_session_change_count', 0) + 1
                _LOGGER.warning(
                    f'Session ID changed without relogin: {prev_session_id} -> {status.session_id} '
                    f'(changes={self._session_change_count}, server={status.server_name})'
                )
            if status.session_id:
                self._last_session_id = status.session_id

            if should_log_info or session_changed:
                _LOGGER.info(f'Gateway running and authenticated, session id: {status.session_id}, server name: {status.server_name}')
                self._last_heartbeat_log_at = now
            else:
                _LOGGER.debug(f'Gateway running and authenticated, session id: {status.session_id}, server name: {status.server_name}')

            validate_success = self.http_handler.validate()
            if validate_success:
                self._consecutive_validation_failures = 0
            else:
                self._consecutive_validation_failures = getattr(self, '_consecutive_validation_failures', 0) + 1
                self._record_failure('validation_failed')
                _LOGGER.warning(
                    f'Validation result is False when IBeam attempted to extend the SSO token '
                    f'(consecutive={self._consecutive_validation_failures}). This could indicate token authentication issues.'
                )
                reauth_threshold = getattr(self, 'validation_failure_reauth_threshold', 3)
                if reauth_threshold > 0 and self._consecutive_validation_failures >= reauth_threshold:
                    _LOGGER.warning(
                        f'SSO validation failed {self._consecutive_validation_failures} consecutive times; '
                        f'triggering lightweight reauthenticate to converge session state.'
                    )
                    try:
                        self.http_handler.reauthenticate()
                    except Exception as e:
                        _LOGGER.error(f'Lightweight reauthenticate after validation failures raised error: {e}')
                    self._consecutive_validation_failures = 0

    def _maybe_restart_unresponsive_gateway(self, status: Status) -> bool:
        """Restart only after repeated local Gateway timeouts, never for HTTP 401/503."""
        if status.error_type != 'gateway_timeout':
            self._gateway_timeout_streak = 0
            return False

        self._gateway_timeout_streak += 1
        threshold = self.gateway_timeout_restart_threshold
        if threshold == 0 or self._gateway_timeout_streak < threshold:
            return False

        now = time.time()
        since_restart = now - self._last_gateway_restart_at
        if self._last_gateway_restart_at and since_restart < self.gateway_restart_cooldown:
            _LOGGER.warning(
                f'Gateway timeout restart suppressed by cooldown; '
                f'{round(self.gateway_restart_cooldown - since_restart)}s remaining')
            return False

        _LOGGER.error(
            f'Gateway timed out for {self._gateway_timeout_streak} consecutive maintenance cycles; '
            f'restarting the local Gateway process')
        if not self.process_handler.kill_gateway():
            self._record_failure('gateway_restart_failed')
            _LOGGER.error('Failed to stop the unresponsive Gateway process')
            return False

        self._last_gateway_restart_at = now
        self._gateway_timeout_streak = 0
        self._record_failure('gateway_restarting')
        self.process_handler.start_gateway()
        return True

    def shutdown(self):
        if hasattr(self, '_health_server') and self._health_server:
            self._health_server.shutdown()

    def __getstate__(self):
        state = self.__dict__.copy()

        # APS schedulers and health_server can't be pickled
        state.pop('_scheduler', None)
        state.pop('_health_server', None)
        state.pop('_authentication_lock', None)
        state.pop('_status_lock', None)
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self._authentication_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self.build_scheduler()

    @property
    def active(self):
        return self._active
