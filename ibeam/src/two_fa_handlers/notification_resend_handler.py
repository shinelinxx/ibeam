import logging
import os
import time
from pathlib import Path
from typing import Optional

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, Error as PlaywrightError

from ibeam.src.login.driver import save_screenshot, BrowserSession
from ibeam.src.two_fa_handlers.two_fa_handler import TwoFaHandler

_NOTIFICATION_RESEND_RETRIES = int(os.environ.get('IBEAM_NOTIFICATION_RESEND_RETRIES', 10))
"""How many times to resend the notification."""

_NOTIFICATION_RESEND_INTERVAL = int(os.environ.get('IBEAM_NOTIFICATION_RESEND_INTERVAL', 10))
"""How many seconds between resend attempts."""

_NOTIFICATION_RESEND_EL = os.environ.get(
    'IBEAM_NOTIFICATION_RESEND_EL',
    "a[onclick*='resendNotification()'], a.xyz-resendnotification",
)
"""CSS selector for the resend notification button."""

_DEFAULT_ERROR_EL = '.xyz-errormessage, .alert.alert-danger.margin-top-10'
_LOGGER = logging.getLogger('ibeam.' + Path(__file__).stem)


def _normalize_css_selector(raw: Optional[str], default: str) -> str:
    if not raw or not isinstance(raw, str):
        return default
    raw = raw.strip()
    if raw.startswith('CSS_SELECTOR@@'):
        raw = raw[len('CSS_SELECTOR@@'):].strip()
    elif '@@' in raw:
        return default
    return raw or default


class NotificationResendTwoFaHandler(TwoFaHandler):
    """This 2FA handler will repeatedly resend notifications to user's phone."""

    def _error_selector(self) -> str:
        return _normalize_css_selector(os.environ.get('IBEAM_ERROR_EL'), _DEFAULT_ERROR_EL)

    def _has_success_text(self, page, success_text: str) -> bool:
        try:
            loc = page.locator('pre, body').filter(has_text=success_text).first
            return loc.is_visible() is True
        except Exception:
            return False

    def _has_error_element(self, page) -> bool:
        try:
            err_loc = page.locator(self._error_selector()).first
            if err_loc.is_visible() is True:
                err_text = ''
                try:
                    raw_text = err_loc.inner_text(timeout=1000)
                    if isinstance(raw_text, str):
                        err_text = raw_text.strip()
                except Exception:
                    pass
                if err_text:
                    _LOGGER.warning(
                        f'Error element detected during 2FA notification wait: "{err_text}". Aborting resend.'
                    )
                else:
                    _LOGGER.warning('Error element detected during 2FA notification wait. Aborting resend.')
                return True
        except Exception:
            pass
        return False

    def check_and_resend(self, driver: BrowserSession, success_text: str, depth=0):
        if depth >= _NOTIFICATION_RESEND_RETRIES:
            _LOGGER.error(
                f'Reached maximum number of notification resend retries: {_NOTIFICATION_RESEND_RETRIES}. Aborting.')
            return False

        page = driver.page
        if depth > 0:
            if self._has_success_text(page, success_text):
                _LOGGER.info('Success text already visible before resending 2FA notification.')
                return True
            if self._has_error_element(page):
                return False

            wait_time_ms = max(30, _NOTIFICATION_RESEND_INTERVAL) * 1000
            try:
                resend_loc = page.locator(_NOTIFICATION_RESEND_EL).first
                resend_loc.wait_for(state='visible', timeout=wait_time_ms)
            except PlaywrightTimeoutError:
                if self._has_success_text(page, success_text):
                    _LOGGER.info('Success text appeared while waiting for notification resend element.')
                    return True
                _LOGGER.error(f'Notification resend element not found: {_NOTIFICATION_RESEND_EL}. Aborting.')
                return False

            # Retry click in case transient overlays or animations intercept the pointer
            for attempt in range(5):
                try:
                    resend_loc.click(timeout=5000)
                    break
                except PlaywrightError as e:
                    if attempt == 4:
                        raise RuntimeError(f'Failed to click notification resend element after 5 retries: {e}') from e
                    time.sleep(1)

        try:
            # Wait for success text to appear (.first avoids Playwright strict mode violation on <body><pre>...)
            page.locator('pre, body').filter(has_text=success_text).first.wait_for(
                state='visible', timeout=_NOTIFICATION_RESEND_INTERVAL * 1000
            )
            return True
        except PlaywrightTimeoutError:
            if self._has_error_element(page):
                return False
            _LOGGER.info(
                f'Success condition was not found when waiting for 2FA notification. '
                f'Reattempting {_NOTIFICATION_RESEND_RETRIES - depth - 1} more times.')
            return self.check_and_resend(driver, success_text, depth + 1)

    def get_two_fa_code(self, driver) -> Optional[bool]:
        raise NotImplementedError()

    def interact_with_notification(self, driver: BrowserSession, success_text: str) -> bool:
        time.sleep(2)
        try:
            return self.check_and_resend(driver, success_text)
        except Exception as e:
            _LOGGER.exception(f'Exception while handling notification resend 2FA: {e}')
            save_screenshot(driver, self.outputs_dir, postfix='__notification_2fa')
            return False

    def __str__(self):
        return "NotificationResendTwoFaHandler()"
