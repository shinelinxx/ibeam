"""Unit and contract tests for support/gateway_sync.py and clientportal.gw/VERSION.json."""

from __future__ import annotations

import hashlib
import http.server
import importlib.util
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _load_gateway_sync():
    module_path = REPO_ROOT / "support" / "gateway_sync.py"
    spec = importlib.util.spec_from_file_location("repo_support_gateway_sync", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gateway_sync = _load_gateway_sync()
REAL_GATEWAY_DIR = REPO_ROOT / "clientportal.gw"
REAL_VERSION_FILE = REAL_GATEWAY_DIR / "VERSION.json"
REAL_CONF_YAML = REAL_GATEWAY_DIR / "root" / "conf.yaml"

VALID_CONF_YAML = """\
ip2loc: "US"
proxyRemoteSsl: true
proxyRemoteHost: "https://api.ibkr.com"
listenPort: 5000
listenSsl: false # container uses plain HTTP on localhost:5000
svcEnvironment: "v1"
# ips.allow: must remain disabled in comments
"""


def _build_fake_gateway_zip(
    zip_path: Path,
    *,
    impl_version: str = "ibgroup.web.core.iblink.router.clientportal.gw-20261201000000",
    when_built: str = "2026-12-01T00:00:00-0500",
    jar_payload: bytes = b"fake-jar-content-v2",
    include_hostile_conf: bool = True,
    include_excluded: bool = True,
    runtime_jars: tuple[str, ...] = ("new-dep.jar",),
) -> str:
    """Create a realistic Client Portal Gateway zip archive and return its core JAR sha256."""
    jar_buf_path = zip_path.parent / "_tmp_core.jar"
    manifest_text = (
        "Manifest-Version: 1.0\r\n"
        f"When-Built: {when_built}\r\n"
        "Name: common\r\n"
        # Deliberately split across 72-byte continuation line like real IBKR JAR
        f"Implementation-Version: {impl_version[:30]}\r\n"
        f" {impl_version[30:]}\r\n"
        "\r\n"
    )
    with zipfile.ZipFile(jar_buf_path, "w") as jf:
        jf.writestr("META-INF/MANIFEST.MF", manifest_text.encode("utf-8"))
        jf.writestr("ibgroup/web/core/Dummy.class", jar_payload)

    core_jar_bytes = jar_buf_path.read_bytes()
    core_jar_sha256 = hashlib.sha256(core_jar_bytes).hexdigest()
    jar_buf_path.unlink()

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(gateway_sync.DEFAULT_CORE_JAR_REL, core_jar_bytes)
        zf.writestr("bin/run.sh", "#!/bin/bash\necho running\n")
        for jar_name in runtime_jars:
            zf.writestr(f"build/lib/runtime/{jar_name}", b"dep-bytes")
        if include_hostile_conf:
            zf.writestr(
                "root/conf.yaml",
                "listenPort: 5000\nlistenSsl: true\nips:\n  allow:\n    - 127.0.0.1\n",
            )
        else:
            zf.writestr("root/conf.yaml", VALID_CONF_YAML)
        if include_excluded:
            zf.writestr("root/webapps/demo/gateway.demo.js", "// redundant 1MB demo")
            zf.writestr("root/conf.alpha.yaml", "listenSsl: true\n")
            zf.writestr("root/conf.api.alpha.yaml", "listenSsl: true\n")
            zf.writestr("root/conf.tws.yaml", "listenSsl: true\n")

    return core_jar_sha256


class GatewaySyncRepoVerificationTests(unittest.TestCase):
    """Verify the real repository gateway artifacts and VERSION.json lock."""

    def test_real_repo_verify_local_passes(self):
        ok, res = gateway_sync.verify_local(REAL_GATEWAY_DIR, REAL_VERSION_FILE)
        self.assertTrue(ok, f"verify_local failed: {res}")
        self.assertEqual("OK", res["status"])
        self.assertEqual([], res["checks"]["excludedFilesPresent"])
        self.assertTrue(res["checks"]["confContractOk"])
        self.assertEqual(
            "ibgroup.web.core.iblink.router.clientportal.gw-20230424154245",
            res["checks"]["implementationVersion"],
        )

    def test_real_version_manifest_schema(self):
        manifest = gateway_sync.load_version_manifest(REAL_VERSION_FILE)
        for key in (
            "schemaVersion",
            "channel",
            "sourceUrl",
            "etag",
            "lastModified",
            "contentLength",
            "zipSha256",
            "coreJar",
            "preservedFiles",
            "excludedFiles",
            "verifiedAt",
        ):
            self.assertIn(key, manifest)
        self.assertEqual(1, manifest["schemaVersion"])
        self.assertEqual("stable", manifest["channel"])
        self.assertIn("root/conf.yaml", manifest["preservedFiles"])
        self.assertIn("root/webapps/demo/gateway.demo.js", manifest["excludedFiles"])
        self.assertEqual(64, len(manifest["zipSha256"]))
        self.assertEqual(64, len(manifest["coreJar"]["sha256"]))

    def test_cli_verify_json_exit_zero(self):
        code = gateway_sync.main(
            [
                "--verify",
                "--gateway-dir",
                str(REAL_GATEWAY_DIR),
                "--version-file",
                str(REAL_VERSION_FILE),
                "--json",
            ]
        )
        self.assertEqual(0, code)


class ConfYamlContractTests(unittest.TestCase):
    """Validate root/conf.yaml container contract positive and negative cases."""

    def test_real_repo_conf_yaml_valid(self):
        self.assertEqual([], gateway_sync.validate_conf_yaml(REAL_CONF_YAML))

    def test_conf_yaml_rejects_violations(self):
        cases = {
            "missing_file": None,
            "ssl_enabled": "listenPort: 5000\nlistenSsl: true\n",
            "ssl_quoted_true": 'listenPort: 5000\nlistenSsl: "True"\n',
            "wrong_port": "listenPort: 5001\nlistenSsl: false\n",
            "missing_port": "listenSsl: false\n",
            "missing_ssl": "listenPort: 5000\n",
            "ips_allow_nested": "listenPort: 5000\nlistenSsl: false\nips:\n  allow:\n    - 127.0.0.1\n",
            "ips_allow_dotted": "listenPort: 5000\nlistenSsl: false\nips.allow: 127.0.0.1\n",
            "ips_block_indented_beta": "    listenPort: 5000\n    listenSsl: true\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            for name, content in cases.items():
                conf_path = Path(tmp) / f"{name}.yaml"
                if content is not None:
                    conf_path.write_text(content, encoding="utf-8")
                errors = gateway_sync.validate_conf_yaml(conf_path)
                self.assertGreater(len(errors), 0, f"Expected error for {name}")

    def test_conf_yaml_ignores_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf_path = Path(tmp) / "conf.yaml"
            conf_path.write_text(VALID_CONF_YAML, encoding="utf-8")
            self.assertEqual([], gateway_sync.validate_conf_yaml(conf_path))


class SafeZipAndVerifyTests(unittest.TestCase):
    """Test Zip-Slip rejection, JAR tamper detection, and excluded file checks."""

    def test_zip_slip_rejected(self):
        malicious_entries = [
            "../evil.txt",
            "sub/../../evil.txt",
            "/etc/passwd",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            for idx, entry in enumerate(malicious_entries):
                zpath = tmp_dir / f"bad_{idx}.zip"
                dest = tmp_dir / f"dest_{idx}"
                dest.mkdir()
                with zipfile.ZipFile(zpath, "w") as zf:
                    zf.writestr(entry, "pwn")
                with self.assertRaises(ValueError):
                    gateway_sync._safe_extract_zip(zpath, dest)

    def test_verify_detects_tampered_jar_and_excluded_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            gw_dir = tmp_dir / "gw"
            zpath = tmp_dir / "gw.zip"
            jar_sha = _build_fake_gateway_zip(zpath, include_hostile_conf=False, include_excluded=False)
            gateway_sync._safe_extract_zip(zpath, gw_dir)
            vfile = gw_dir / "VERSION.json"
            vfile.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "sourceUrl": "https://example.invalid/clientportal.gw.zip",
                        "coreJar": {
                            "path": gateway_sync.DEFAULT_CORE_JAR_REL,
                            "implementationVersion": "ibgroup.web.core.iblink.router.clientportal.gw-20261201000000",
                            "sha256": jar_sha,
                        },
                        "excludedFiles": ["root/webapps/demo/gateway.demo.js"],
                    }
                ),
                encoding="utf-8",
            )
            ok, _ = gateway_sync.verify_local(gw_dir, vfile)
            self.assertTrue(ok)

            # Inject excluded file
            demo_js = gw_dir / "root" / "webapps" / "demo" / "gateway.demo.js"
            demo_js.parent.mkdir(parents=True, exist_ok=True)
            demo_js.write_text("demo", encoding="utf-8")
            ok_excl, res_excl = gateway_sync.verify_local(gw_dir, vfile)
            self.assertFalse(ok_excl)
            self.assertIn("root/webapps/demo/gateway.demo.js", res_excl["checks"]["excludedFilesPresent"])
            demo_js.unlink()

            # Corrupt core JAR
            core_jar = gw_dir / gateway_sync.DEFAULT_CORE_JAR_REL
            core_jar.write_bytes(b"corrupted")
            ok_bad, res_bad = gateway_sync.verify_local(gw_dir, vfile)
            self.assertFalse(ok_bad)
            self.assertTrue(any("SHA256 mismatch" in e for e in res_bad["errors"]))


class UpdateAndUpstreamProbeTests(unittest.TestCase):
    """Test offline --update, --dry-run, and HTTP HEAD --check against local server."""

    def test_offline_dry_run_and_update_preserves_conf_and_cleans_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            gw_dir = tmp_dir / "clientportal.gw"
            (gw_dir / "root").mkdir(parents=True)
            (gw_dir / "build" / "lib" / "runtime").mkdir(parents=True)

            custom_conf = VALID_CONF_YAML + "# custom-local-marker\n"
            (gw_dir / "root" / "conf.yaml").write_text(custom_conf, encoding="utf-8")
            stale_jar = gw_dir / "build" / "lib" / "runtime" / "stale-old.jar"
            stale_jar.write_bytes(b"old")

            vfile = gw_dir / "VERSION.json"
            vfile.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "channel": "stable",
                        "sourceUrl": "https://example.invalid/clientportal.gw.zip",
                        "etag": '"old-etag"',
                        "lastModified": "Mon, 24 Apr 2023 19:44:58 GMT",
                        "contentLength": 123,
                        "zipSha256": "0" * 64,
                        "coreJar": {
                            "path": gateway_sync.DEFAULT_CORE_JAR_REL,
                            "implementationVersion": "old",
                            "sha256": "0" * 64,
                        },
                        "preservedFiles": ["root/conf.yaml"],
                        "excludedFiles": list(gateway_sync.DEFAULT_EXCLUDED_FILES),
                    }
                ),
                encoding="utf-8",
            )

            zip_path = tmp_dir / "new.zip"
            expected_jar_sha = _build_fake_gateway_zip(
                zip_path,
                include_hostile_conf=True,
                include_excluded=True,
                runtime_jars=("new-runtime.jar",),
            )

            # Dry run must not mutate stale_jar or VERSION.json
            dry_code, dry_res = gateway_sync.update_gateway(
                gw_dir, vfile, zip_file=zip_path, dry_run=True
            )
            self.assertEqual(0, dry_code)
            self.assertEqual("DRY_RUN_OK", dry_res["status"])
            self.assertTrue(stale_jar.exists())
            self.assertEqual("0" * 64, json.loads(vfile.read_text())["zipSha256"])

            # Real offline update
            code, res = gateway_sync.update_gateway(
                gw_dir, vfile, zip_file=zip_path, dry_run=False
            )
            self.assertEqual(0, code, f"update failed: {res}")
            self.assertEqual("UPDATED", res["status"])
            self.assertEqual(expected_jar_sha, res["coreJarSha256"])

            # Customized root/conf.yaml preserved byte-for-byte
            self.assertEqual(custom_conf, (gw_dir / "root" / "conf.yaml").read_text(encoding="utf-8"))

            # Stale JAR cleaned, new JAR copied
            self.assertFalse(stale_jar.exists())
            self.assertTrue((gw_dir / "build" / "lib" / "runtime" / "new-runtime.jar").is_file())

            # Excluded files stripped
            for rel in gateway_sync.DEFAULT_EXCLUDED_FILES:
                self.assertFalse((gw_dir / rel).exists(), f"Excluded file leaked: {rel}")

            # bin/run.sh executable
            run_sh = gw_dir / "bin" / "run.sh"
            self.assertTrue(bool(run_sh.stat().st_mode & stat.S_IXUSR))

            # verify_local passes after update
            ok, _ = gateway_sync.verify_local(gw_dir, vfile)
            self.assertTrue(ok)

    def test_http_check_up_to_date_and_update_available_and_error(self):
        state = {
            "etag": '"etag-v1"',
            "last_mod": "Mon, 24 Apr 2023 19:44:58 GMT",
            "length": "10542956",
            "status": 200,
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self):
                if state["status"] != 200:
                    self.send_response(state["status"])
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("ETag", state["etag"])
                self.send_header("Last-Modified", state["last_mod"])
                self.send_header("Content-Length", state["length"])
                self.end_headers()

            def log_message(self, format, *args):
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/clientportal.gw.zip"
            with tempfile.TemporaryDirectory() as tmp:
                vfile = Path(tmp) / "VERSION.json"
                vfile.write_text(
                    json.dumps(
                        {
                            "sourceUrl": url,
                            "etag": '"etag-v1"',
                            "lastModified": "Mon, 24 Apr 2023 19:44:58 GMT",
                            "contentLength": 10542956,
                        }
                    ),
                    encoding="utf-8",
                )

                code0, res0 = gateway_sync.check_upstream(vfile, timeout=5)
                self.assertEqual(0, code0)
                self.assertEqual("UP_TO_DATE", res0["status"])

                state["etag"] = '"etag-v2"'
                code2, res2 = gateway_sync.check_upstream(vfile, timeout=5)
                self.assertEqual(2, code2)
                self.assertEqual("UPDATE_AVAILABLE", res2["status"])
                self.assertIn("etag", res2["diffs"])

                state["status"] = 503
                code1, res1 = gateway_sync.check_upstream(vfile, timeout=5)
                self.assertEqual(1, code1)
                self.assertEqual("ERROR", res1["status"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
