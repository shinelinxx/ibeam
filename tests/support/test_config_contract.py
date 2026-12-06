"""Backward-compatibility contract tests for config_loader, var defaults, and compose/Docker."""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ibeam.src import config_loader, var


def _minimal_yaml_safe_load(text: str) -> dict:
    """Parse simple nested mapping YAML (used only when PyYAML is absent on host)."""
    root: dict = {}
    stack: list[tuple[int, dict]] = [(-1, root)]
    for raw_line in text.splitlines():
        stripped = raw_line.split("#", 1)[0].rstrip()
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        line = stripped.lstrip(" ")
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if val == "":
            child: dict = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            elif val.lower() == "true":
                val = True
            elif val.lower() == "false":
                val = False
            elif val.isdigit():
                val = int(val)
            parent[key] = val
    return root


def _ensure_yaml_module():
    try:
        import yaml  # type: ignore
        return contextlib.nullcontext()
    except ImportError:
        fake_yaml = types.ModuleType("yaml")
        fake_yaml.safe_load = lambda fh: _minimal_yaml_safe_load(fh.read())
        return mock.patch.dict(sys.modules, {"yaml": fake_yaml})


class ConfigBackwardCompatTests(unittest.TestCase):
    """Verify ibAcct / ibeam. prefixes, /srv/ibeam/config.yaml:ro, and port 5000 contract."""

    def test_both_bare_and_ibeam_prefixed_keys_mapped(self):
        required_pairs = [
            ("ibAcct.username", "IBEAM_ACCOUNT"),
            ("ibeam.ibAcct.username", "IBEAM_ACCOUNT"),
            ("ibAcct.password", "IBEAM_PASSWORD"),
            ("ibeam.ibAcct.password", "IBEAM_PASSWORD"),
            ("ibgw_account.username", "IBEAM_ACCOUNT"),
            ("ibeam.ibgw_account.username", "IBEAM_ACCOUNT"),
            ("twoFa.handler", "IBEAM_TWO_FA_HANDLER"),
            ("ibeam.twoFa.handler", "IBEAM_TWO_FA_HANDLER"),
            ("twoFa.totpSecret", "IBEAM_TOTP_SECRET"),
            ("ibeam.twoFa.totpSecret", "IBEAM_TOTP_SECRET"),
            ("service.startActive", "IBEAM_START_ACTIVE"),
            ("ibeam.service.startActive", "IBEAM_START_ACTIVE"),
            ("gateway.baseUrl", "IBEAM_GATEWAY_BASE_URL"),
            ("ibeam.gateway.baseUrl", "IBEAM_GATEWAY_BASE_URL"),
            ("auth.countTimeoutAsFailed", "IBEAM_COUNT_TIMEOUT_AS_FAILED"),
            ("ibeam.auth.countTimeoutAsFailed", "IBEAM_COUNT_TIMEOUT_AS_FAILED"),
            ("driver.disableDevShmUsage", "IBEAM_DISABLE_DEV_SHM_USAGE"),
            ("ibeam.driver.disableDevShmUsage", "IBEAM_DISABLE_DEV_SHM_USAGE"),
            ("twoFa.totpMinRemainingSeconds", "IBEAM_TOTP_MIN_REMAINING_SECONDS"),
            ("ibeam.twoFa.totpMinRemainingSeconds", "IBEAM_TOTP_MIN_REMAINING_SECONDS"),
            ("service.statusCheckTimeout", "IBEAM_STATUS_CHECK_TIMEOUT"),
            ("ibeam.service.statusCheckTimeout", "IBEAM_STATUS_CHECK_TIMEOUT"),
            ("service.validationFailureReauthThreshold", "IBEAM_VALIDATION_FAILURE_REAUTH_THRESHOLD"),
            ("ibeam.service.validationFailureReauthThreshold", "IBEAM_VALIDATION_FAILURE_REAUTH_THRESHOLD"),
            ("logging.retentionDays", "IBEAM_LOG_RETENTION_DAYS"),
            ("ibeam.logging.retentionDays", "IBEAM_LOG_RETENTION_DAYS"),
            ("logging.heartbeatInterval", "IBEAM_LOG_HEARTBEAT_INTERVAL"),
            ("ibeam.logging.heartbeatInterval", "IBEAM_LOG_HEARTBEAT_INTERVAL"),
        ]
        for yaml_key, env_key in required_pairs:
            self.assertEqual(env_key, config_loader._YAML_TO_ENV.get(yaml_key))

    def test_load_yaml_config_ibeam_prefix_and_env_precedence(self):
        sample_yaml = """\
common:
  env: test
service:
  name: ibkr-trader
ibeam:
  ibAcct:
    username: demo_user_placeholder
    password: demo_pass_placeholder
  twoFa:
    handler: TOTP
  service:
    startActive: false
"""
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("IBEAM_")}
        clean_env["IBEAM_ACCOUNT"] = "preset_env_account"
        clean_env.pop("CONFIG_FILE", None)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.yaml"
            cfg.write_text(sample_yaml, encoding="utf-8")
            with _ensure_yaml_module(), mock.patch.dict(os.environ, clean_env, clear=True):
                loaded = config_loader.load_yaml_config(str(cfg))
                self.assertEqual(3, loaded)
                # Existing env var must NOT be overwritten
                self.assertEqual("preset_env_account", os.environ["IBEAM_ACCOUNT"])
                self.assertEqual("demo_pass_placeholder", os.environ["IBEAM_PASSWORD"])
                self.assertEqual("TOTP", os.environ["IBEAM_TWO_FA_HANDLER"])
                self.assertEqual("False", os.environ["IBEAM_START_ACTIVE"])

    def test_load_yaml_config_cwd_config_yaml_discovery(self):
        sample_yaml = "ibAcct:\n  username: standalone_user\n"
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("IBEAM_")}
        clean_env.pop("CONFIG_FILE", None)

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "config.yaml").write_text(sample_yaml, encoding="utf-8")
            orig_cwd = os.getcwd()
            try:
                os.chdir(tmp)
                with _ensure_yaml_module(), mock.patch.dict(os.environ, clean_env, clear=True):
                    loaded = config_loader.load_yaml_config()
                    self.assertEqual(1, loaded)
                    self.assertEqual("standalone_user", os.environ["IBEAM_ACCOUNT"])
            finally:
                os.chdir(orig_cwd)

    def test_ensure_yaml_module_works_when_yaml_installed(self):
        fake_yaml = types.ModuleType("yaml")
        with mock.patch.dict(sys.modules, {"yaml": fake_yaml}):
            with _ensure_yaml_module() as ctx:
                self.assertIsNone(ctx)

    def test_default_ports_and_docker_contracts(self):
        self.assertEqual("http://localhost:5000", var.GATEWAY_BASE_URL)
        self.assertEqual(5001, var.HEALTH_SERVER_PORT)

        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn('IBEAM_GATEWAY_DIR="/srv/clientportal.gw"', dockerfile)
        self.assertRegex(
            dockerfile,
            r"COPY\s+--chown=ibeam:ibeam\s+clientportal\.gw\s+/srv/clientportal\.gw",
        )
        self.assertRegex(
            dockerfile,
            r"COPY\s+--chown=ibeam:ibeam\s+ibeam\s+/srv/ibeam",
        )
        self.assertIn("chown ibeam:ibeam /srv/outputs /srv/clientportal.gw /srv/ibeam", dockerfile)
        self.assertLess(
            dockerfile.index("chown ibeam:ibeam /srv/outputs /srv/clientportal.gw /srv/ibeam"),
            dockerfile.index("COPY --chown=ibeam:ibeam clientportal.gw /srv/clientportal.gw"),
        )
        self.assertIn("playwright install chromium --only-shell", dockerfile)
        self.assertIn(
            "java.base,java.compiler,java.desktop,java.management,java.naming,java.sql,jdk.crypto.ec,jdk.unsupported",
            dockerfile,
        )
        self.assertIn("--output /opt/jre", dockerfile)
        self.assertIn("cp -L /etc/ssl/certs/java/cacerts /opt/jre/lib/security/cacerts", dockerfile)
        self.assertIn("test ! -L /opt/jre/lib/security/cacerts", dockerfile)
        self.assertIn("COPY --from=builder /opt/jre /opt/jre", dockerfile)
        self.assertIn('JAVA_HOME="/opt/jre"', dockerfile)
        self.assertIn('PATH="/opt/venv/bin:/opt/jre/bin:$PATH"', dockerfile)
        self.assertIn("ln -sf /opt/jre/bin/java /usr/local/bin/java", dockerfile)
        self.assertIn("ln -sf /opt/jre/bin/java /usr/bin/java", dockerfile)
        self.assertIn('PATH="/usr/local/bin:/usr/bin:/bin" java -version', dockerfile)
        self.assertLess(
            dockerfile.index("COPY --from=builder /opt/jre /opt/jre"),
            dockerfile.index("ln -sf /opt/jre/bin/java /usr/local/bin/java"),
        )
        self.assertLess(
            dockerfile.index("ln -sf /opt/jre/bin/java /usr/bin/java"),
            dockerfile.index('PATH="/usr/local/bin:/usr/bin:/bin" java -version'),
        )
        self.assertIn("ca-certificates libatomic1", dockerfile)
        self.assertIn("! -name 'en-US.pak'", dockerfile)
        self.assertNotIn("default-jre-headless", dockerfile)
        self.assertNotIn("fonts-noto-cjk", dockerfile)
        self.assertIn("WORKDIR /srv/ibeam", dockerfile)
        self.assertGreaterEqual(dockerfile.count("libatomic1"), 2)

        req_text = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
        self.assertNotIn("pillow", req_text.lower())

        for compose_name in ("docker-compose.yaml", "docker-compose.dev.yaml"):
            compose = (REPO_ROOT / compose_name).read_text(encoding="utf-8")
            self.assertIn(":/srv/ibeam/config.yaml:ro", compose)
            self.assertIn(":5000", compose)
            self.assertIn("5001:5001", compose)
            for env_line in (
                "IBEAM_RESTART_WAIT=120",
                "IBEAM_REAUTHENTICATE_WAIT=60",
                "IBEAM_MAX_REAUTHENTICATE_RETRIES=10",
                "IBEAM_MAX_FAILED_AUTH=10",
            ):
                self.assertIn(env_line, compose)


if __name__ == "__main__":
    unittest.main()
