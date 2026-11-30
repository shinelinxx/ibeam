"""Minimal conditional dependency stubs for host environments lacking runtime packages.

When real third-party packages (e.g. inside Docker / .venv) are present, this module
does NOT override them so tests execute against the real dependencies.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
STUBBED_MODULES: set[str] = set()


def _ensure_repo_root() -> None:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))


def _make_pkg(name: str) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.__path__ = []  # mark as package
    return mod


def _needs_stub(pkg: str) -> bool:
    return pkg not in sys.modules and importlib.util.find_spec(pkg) is None


def ensure_optional_deps_stubbed() -> set[str]:
    """Install minimal stubs in sys.modules ONLY for packages absent from the environment."""
    _ensure_repo_root()

    if _needs_stub("apscheduler"):
        STUBBED_MODULES.add("apscheduler")
        aps = _make_pkg("apscheduler")
        aps_exec = _make_pkg("apscheduler.executors")
        aps_pool = types.ModuleType("apscheduler.executors.pool")
        aps_sched = _make_pkg("apscheduler.schedulers")
        aps_bg = types.ModuleType("apscheduler.schedulers.background")
        aps_trig = _make_pkg("apscheduler.triggers")
        aps_int = types.ModuleType("apscheduler.triggers.interval")

        class _ThreadPoolExecutor:
            def __init__(self, *args, **kwargs):
                pass

        class _BackgroundScheduler:
            def __init__(self, *args, **kwargs):
                self.jobs = []

            def add_job(self, func, **kwargs):
                self.jobs.append((func, kwargs))

            def start(self):
                pass

            def remove_all_jobs(self):
                self.jobs.clear()

            def shutdown(self, wait=False):
                pass

        class _IntervalTrigger:
            def __init__(self, *args, **kwargs):
                pass

        aps_pool.ThreadPoolExecutor = _ThreadPoolExecutor
        aps_bg.BackgroundScheduler = _BackgroundScheduler
        aps_int.IntervalTrigger = _IntervalTrigger

        sys.modules["apscheduler"] = aps
        sys.modules["apscheduler.executors"] = aps_exec
        sys.modules["apscheduler.executors.pool"] = aps_pool
        sys.modules["apscheduler.schedulers"] = aps_sched
        sys.modules["apscheduler.schedulers.background"] = aps_bg
        sys.modules["apscheduler.triggers"] = aps_trig
        sys.modules["apscheduler.triggers.interval"] = aps_int

    if _needs_stub("playwright"):
        STUBBED_MODULES.add("playwright")
        pw = _make_pkg("playwright")
        pw_sync = types.ModuleType("playwright.sync_api")

        class PlaywrightError(Exception):
            pass

        class PlaywrightTimeoutError(PlaywrightError):
            pass

        class _Dummy:
            pass

        pw_sync.Error = PlaywrightError
        pw_sync.TimeoutError = PlaywrightTimeoutError
        pw_sync.Page = _Dummy
        pw_sync.Locator = _Dummy
        pw_sync.Browser = _Dummy
        pw_sync.BrowserContext = _Dummy
        pw_sync.Playwright = _Dummy
        pw_sync.expect = lambda *a, **kw: _Dummy()
        pw_sync.sync_playwright = lambda: _Dummy()

        sys.modules["playwright"] = pw
        sys.modules["playwright.sync_api"] = pw_sync

    if _needs_stub("psutil"):
        STUBBED_MODULES.add("psutil")
        ps = types.ModuleType("psutil")

        class NoSuchProcess(Exception):
            pass

        class AccessDenied(Exception):
            pass

        class ZombieProcess(Exception):
            pass

        class TimeoutExpired(Exception):
            pass

        ps.NoSuchProcess = NoSuchProcess
        ps.AccessDenied = AccessDenied
        ps.ZombieProcess = ZombieProcess
        ps.TimeoutExpired = TimeoutExpired
        ps.process_iter = lambda *a, **kw: iter(())
        sys.modules["psutil"] = ps

    if _needs_stub("cryptography"):
        STUBBED_MODULES.add("cryptography")
        crypto = _make_pkg("cryptography")
        fernet_mod = types.ModuleType("cryptography.fernet")

        class _Fernet:
            def __init__(self, key):
                self.key = key

            def decrypt(self, token):
                return token

        fernet_mod.Fernet = _Fernet
        sys.modules["cryptography"] = crypto
        sys.modules["cryptography.fernet"] = fernet_mod

    if _needs_stub("requests"):
        STUBBED_MODULES.add("requests")
        req = types.ModuleType("requests")
        req.get = lambda *a, **kw: None
        req.post = lambda *a, **kw: None
        sys.modules["requests"] = req

    return STUBBED_MODULES
