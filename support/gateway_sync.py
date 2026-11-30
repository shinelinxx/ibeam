#!/usr/bin/env python3
"""Zero-dependency IBKR Client Portal Gateway version check, verification, and safe sync tool.

Supports:
  --check   : 0-Token HTTP HEAD probe against IBKR official distribution URL.
              Exit codes: 0 = up-to-date, 2 = upstream update available, 1 = error.
  --verify  : Verify local VERSION.json, core JAR SHA256/Manifest, excluded files,
              and root/conf.yaml container contract (listenPort: 5000, listenSsl: false,
              no ips.allow whitelist).
  --update  : Safely download (or read --zip-file), extract with Zip-Slip protection,
              strip redundant files (e.g. demo/gateway.demo.js), preserve customized
              root/conf.yaml, refresh VERSION.json, and run --verify.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_GATEWAY_DIR = Path(__file__).resolve().parent.parent / "clientportal.gw"
DEFAULT_CORE_JAR_REL = "dist/ibgroup.web.core.iblink.router.clientportal.gw.jar"
DEFAULT_PRESERVED_FILES = ["root/conf.yaml"]
DEFAULT_EXCLUDED_FILES = [
    "root/webapps/demo/gateway.demo.js",
    "root/conf.alpha.yaml",
    "root/conf.api.alpha.yaml",
    "root/conf.tws.yaml",
]
USER_AGENT = "ibeam-gateway-sync/1.0"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_version_manifest(version_file: Path) -> Dict[str, Any]:
    if not version_file.is_file():
        raise FileNotFoundError(f"VERSION.json not found: {version_file}")
    with version_file.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("VERSION.json root must be a JSON object")
    return data


def read_jar_manifest(jar_path: Path) -> Dict[str, str]:
    """Read META-INF/MANIFEST.MF from a JAR file, unfolding RFC/JAR 72-byte continuation lines."""
    if not jar_path.is_file():
        raise FileNotFoundError(f"Core JAR not found: {jar_path}")
    with zipfile.ZipFile(jar_path, "r") as zf:
        raw = zf.read("META-INF/MANIFEST.MF").decode("utf-8", errors="replace")

    unfolded_lines: List[str] = []
    for line in raw.splitlines():
        if line.startswith(" ") and unfolded_lines:
            unfolded_lines[-1] += line[1:]
        else:
            unfolded_lines.append(line)

    fields: Dict[str, str] = {}
    for line in unfolded_lines:
        if ":" in line:
            key, val = line.split(":", 1)
            fields[key.strip()] = val.strip()
    return fields


def _strip_yaml_comment(line: str) -> str:
    """Strip unquoted '#' comments from a YAML line."""
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _unquote_yaml_scalar(value: str) -> str:
    v = value.strip()
    if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
        return v[1:-1]
    return v


def validate_conf_yaml(conf_path: Path) -> List[str]:
    """Validate root/conf.yaml against IBeam container contract without external YAML deps.

    Required contract:
      - listenPort == 5000
      - listenSsl == false
      - No ips / ips.allow whitelist (which would block Docker bridge subnets)
    """
    errors: List[str] = []
    if not conf_path.is_file():
        return [f"Missing required Gateway config: {conf_path}"]

    text = conf_path.read_text(encoding="utf-8")
    top_level: Dict[str, str] = {}
    current_top_key: Optional[str] = None
    has_ips_allow = False

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue

        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.lstrip(" ")

        if indent == 0:
            if ":" in stripped:
                key, val = stripped.split(":", 1)
                key = key.strip()
                val = val.strip()
                current_top_key = key
                top_level[key] = val
                if key == "ips.allow":
                    has_ips_allow = True
            else:
                current_top_key = None
        else:
            if ":" in stripped:
                subkey, _ = stripped.split(":", 1)
                subkey = subkey.strip()
                if subkey == "ips.allow" or (current_top_key == "ips" and subkey == "allow"):
                    has_ips_allow = True

    if "listenPort" not in top_level:
        errors.append("root/conf.yaml missing required key: listenPort")
    else:
        port_val = _unquote_yaml_scalar(top_level["listenPort"])
        if port_val != "5000":
            errors.append(f"root/conf.yaml contract violation: listenPort={port_val!r} (expected 5000)")

    if "listenSsl" not in top_level:
        errors.append("root/conf.yaml missing required key: listenSsl")
    else:
        ssl_val = _unquote_yaml_scalar(top_level["listenSsl"]).lower()
        if ssl_val != "false":
            errors.append(f"root/conf.yaml contract violation: listenSsl={top_level['listenSsl']!r} (expected false)")

    if has_ips_allow or "ips" in top_level:
        errors.append("root/conf.yaml contract violation: ips / ips.allow whitelist must not be set")

    return errors


def verify_local(gateway_dir: Path, version_file: Path) -> Tuple[bool, Dict[str, Any]]:
    errors: List[str] = []
    checks: Dict[str, Any] = {}

    try:
        manifest = load_version_manifest(version_file)
    except Exception as exc:
        return False, {"status": "FAILED", "errors": [str(exc)], "checks": checks}

    core_jar_meta = manifest.get("coreJar") or {}
    core_jar_rel = core_jar_meta.get("path", DEFAULT_CORE_JAR_REL)
    core_jar_path = gateway_dir / core_jar_rel

    # 1. Core JAR SHA256
    expected_sha256 = core_jar_meta.get("sha256", "")
    if not core_jar_path.is_file():
        errors.append(f"Core JAR missing: {core_jar_path}")
    else:
        actual_sha256 = sha256_file(core_jar_path)
        checks["coreJarSha256"] = actual_sha256
        if not expected_sha256:
            errors.append("VERSION.json missing coreJar.sha256")
        elif actual_sha256 != expected_sha256:
            errors.append(
                f"Core JAR SHA256 mismatch: local={actual_sha256}, expected={expected_sha256}"
            )

        # 2. Core JAR MANIFEST.MF Implementation-Version
        try:
            jar_mf = read_jar_manifest(core_jar_path)
            actual_impl_ver = jar_mf.get("Implementation-Version", "")
            checks["implementationVersion"] = actual_impl_ver
            expected_impl_ver = core_jar_meta.get("implementationVersion", "")
            if expected_impl_ver and actual_impl_ver != expected_impl_ver:
                errors.append(
                    f"Core JAR Implementation-Version mismatch: local={actual_impl_ver!r}, "
                    f"expected={expected_impl_ver!r}"
                )
        except Exception as exc:
            errors.append(f"Failed to read JAR manifest: {exc}")

    # 3. Excluded redundant files must not exist
    excluded = manifest.get("excludedFiles", DEFAULT_EXCLUDED_FILES)
    unexpected_files = [rel for rel in excluded if (gateway_dir / rel).exists()]
    checks["excludedFilesPresent"] = unexpected_files
    if unexpected_files:
        errors.append(f"Excluded redundant files present: {', '.join(unexpected_files)}")

    # 4. root/conf.yaml container contract
    conf_errors = validate_conf_yaml(gateway_dir / "root" / "conf.yaml")
    checks["confContractOk"] = len(conf_errors) == 0
    errors.extend(conf_errors)

    ok = len(errors) == 0
    return ok, {
        "status": "OK" if ok else "FAILED",
        "gatewayDir": str(gateway_dir),
        "versionFile": str(version_file),
        "checks": checks,
        "errors": errors,
    }


def check_upstream(version_file: Path, url_override: Optional[str] = None, timeout: int = 15) -> Tuple[int, Dict[str, Any]]:
    try:
        manifest = load_version_manifest(version_file)
    except Exception as exc:
        return 1, {"status": "ERROR", "error": str(exc)}

    url = url_override or manifest.get("sourceUrl")
    if not url:
        return 1, {"status": "ERROR", "error": "VERSION.json missing sourceUrl"}

    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            headers = resp.headers
            remote_etag = headers.get("ETag", "")
            remote_last_mod = headers.get("Last-Modified", "")
            remote_len_raw = headers.get("Content-Length", "")
            remote_len = int(remote_len_raw) if remote_len_raw.isdigit() else None
    except urllib.error.URLError as exc:
        return 1, {"status": "ERROR", "sourceUrl": url, "error": f"Network error: {exc}"}
    except Exception as exc:
        return 1, {"status": "ERROR", "sourceUrl": url, "error": str(exc)}

    local_etag = manifest.get("etag", "")
    local_last_mod = manifest.get("lastModified", "")
    local_len = manifest.get("contentLength")

    diffs: Dict[str, Dict[str, Any]] = {}
    if remote_etag and local_etag and remote_etag != local_etag:
        diffs["etag"] = {"local": local_etag, "remote": remote_etag}
    if remote_last_mod and local_last_mod and remote_last_mod != local_last_mod:
        diffs["lastModified"] = {"local": local_last_mod, "remote": remote_last_mod}
    if remote_len is not None and local_len is not None and remote_len != local_len:
        diffs["contentLength"] = {"local": local_len, "remote": remote_len}

    if diffs:
        return 2, {
            "status": "UPDATE_AVAILABLE",
            "sourceUrl": url,
            "diffs": diffs,
            "remote": {
                "etag": remote_etag,
                "lastModified": remote_last_mod,
                "contentLength": remote_len,
            },
        }

    return 0, {
        "status": "UP_TO_DATE",
        "sourceUrl": url,
        "remote": {
            "etag": remote_etag,
            "lastModified": remote_last_mod,
            "contentLength": remote_len,
        },
    }


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    """Extract zip safely, rejecting absolute paths and Zip-Slip '..' traversals."""
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            member_path = Path(info.filename)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"Unsafe zip entry rejected: {info.filename}")
            target = (dest_resolved / member_path).resolve()
            if dest_resolved != target and dest_resolved not in target.parents:
                raise ValueError(f"Zip-Slip path escape rejected: {info.filename}")
        zf.extractall(dest_resolved)


def update_gateway(
    gateway_dir: Path,
    version_file: Path,
    url_override: Optional[str] = None,
    zip_file: Optional[Path] = None,
    timeout: int = 30,
    dry_run: bool = False,
) -> Tuple[int, Dict[str, Any]]:
    try:
        manifest = load_version_manifest(version_file)
    except Exception as exc:
        return 1, {"status": "ERROR", "error": str(exc)}

    url = url_override or manifest.get("sourceUrl", "")
    preserved = list(manifest.get("preservedFiles", DEFAULT_PRESERVED_FILES))
    excluded = list(manifest.get("excludedFiles", DEFAULT_EXCLUDED_FILES))
    core_jar_rel = (manifest.get("coreJar") or {}).get("path", DEFAULT_CORE_JAR_REL)

    remote_etag = manifest.get("etag", "")
    remote_last_mod = manifest.get("lastModified", "")
    remote_len: Optional[int] = manifest.get("contentLength")

    with tempfile.TemporaryDirectory(prefix="ibeam-gw-sync-") as tmp_str:
        tmp_dir = Path(tmp_str)
        downloaded_zip = tmp_dir / "clientportal.gw.zip"

        if zip_file is not None:
            if not zip_file.is_file():
                return 1, {"status": "ERROR", "error": f"Zip file not found: {zip_file}"}
            shutil.copy2(zip_file, downloaded_zip)
            remote_len = downloaded_zip.stat().st_size
        else:
            if not url:
                return 1, {"status": "ERROR", "error": "VERSION.json missing sourceUrl"}
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    remote_etag = resp.headers.get("ETag", remote_etag)
                    remote_last_mod = resp.headers.get("Last-Modified", remote_last_mod)
                    cl = resp.headers.get("Content-Length", "")
                    with downloaded_zip.open("wb") as out_fh:
                        shutil.copyfileobj(resp, out_fh)
                    remote_len = int(cl) if cl.isdigit() else downloaded_zip.stat().st_size
            except Exception as exc:
                return 1, {"status": "ERROR", "sourceUrl": url, "error": f"Download failed: {exc}"}

        zip_sha256 = sha256_file(downloaded_zip)

        staging_dir = tmp_dir / "staging"
        staging_dir.mkdir(parents=True, exist_ok=True)
        try:
            _safe_extract_zip(downloaded_zip, staging_dir)
        except Exception as exc:
            return 1, {"status": "ERROR", "error": f"Extraction failed: {exc}"}

        staged_core_jar = staging_dir / core_jar_rel
        if not staged_core_jar.is_file():
            return 1, {
                "status": "ERROR",
                "error": f"Extracted zip missing core JAR: {core_jar_rel}",
            }

        new_jar_sha256 = sha256_file(staged_core_jar)
        new_jar_mf = read_jar_manifest(staged_core_jar)
        new_impl_ver = new_jar_mf.get("Implementation-Version", "")
        new_when_built = new_jar_mf.get("When-Built", "")

        # Remove excluded redundant files from staging
        removed_excluded: List[str] = []
        for rel in excluded:
            target = staging_dir / rel
            if target.is_file():
                target.unlink()
                removed_excluded.append(rel)
            elif target.is_dir():
                shutil.rmtree(target)
                removed_excluded.append(rel)

        # Backup preserved files from current gateway_dir
        preserved_backups: Dict[str, bytes] = {}
        for rel in preserved:
            existing = gateway_dir / rel
            if existing.is_file():
                preserved_backups[rel] = existing.read_bytes()

        if dry_run:
            return 0, {
                "status": "DRY_RUN_OK",
                "zipSha256": zip_sha256,
                "coreJarSha256": new_jar_sha256,
                "implementationVersion": new_impl_ver,
                "whenBuilt": new_when_built,
                "preservedFiles": list(preserved_backups.keys()),
                "excludedRemoved": removed_excluded,
            }

        # Clean old runtime JARs to avoid stale dependency conflicts
        runtime_dir = gateway_dir / "build" / "lib" / "runtime"
        if runtime_dir.is_dir():
            for old_jar in runtime_dir.glob("*.jar"):
                old_jar.unlink()

        # Copy staged files into gateway_dir
        for root, _, files in os.walk(staging_dir):
            rel_root = Path(root).relative_to(staging_dir)
            dest_root = gateway_dir / rel_root
            dest_root.mkdir(parents=True, exist_ok=True)
            for fname in files:
                rel_file = (rel_root / fname).as_posix()
                if rel_file in preserved_backups:
                    continue
                src_file = Path(root) / fname
                dst_file = dest_root / fname
                shutil.copy2(src_file, dst_file)

        # Restore preserved files (e.g. customized root/conf.yaml)
        for rel, content in preserved_backups.items():
            dst_file = gateway_dir / rel
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            dst_file.write_bytes(content)

        # Ensure bin/run.sh remains executable
        run_sh = gateway_dir / "bin" / "run.sh"
        if run_sh.is_file():
            run_sh.chmod(run_sh.stat().st_mode | 0o111)

        # Refresh VERSION.json
        updated_manifest = dict(manifest)
        updated_manifest["sourceUrl"] = url
        updated_manifest["etag"] = remote_etag
        updated_manifest["lastModified"] = remote_last_mod
        updated_manifest["contentLength"] = remote_len
        updated_manifest["zipSha256"] = zip_sha256
        updated_manifest["coreJar"] = {
            "path": core_jar_rel,
            "implementationVersion": new_impl_ver,
            "whenBuilt": new_when_built,
            "sha256": new_jar_sha256,
        }
        updated_manifest["preservedFiles"] = preserved
        updated_manifest["excludedFiles"] = excluded
        updated_manifest["verifiedAt"] = datetime.date.today().isoformat()

        version_file.write_text(
            json.dumps(updated_manifest, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    ok, verify_result = verify_local(gateway_dir, version_file)
    if not ok:
        return 1, {
            "status": "UPDATE_VERIFY_FAILED",
            "verify": verify_result,
        }

    return 0, {
        "status": "UPDATED",
        "zipSha256": zip_sha256,
        "coreJarSha256": new_jar_sha256,
        "implementationVersion": new_impl_ver,
        "preservedFiles": list(preserved_backups.keys()),
        "excludedRemoved": removed_excluded,
        "verify": verify_result,
    }


def _print_result(result: Dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return

    status = result.get("status", "UNKNOWN")
    print(f"[gateway_sync] status={status}")
    for key, val in result.items():
        if key == "status":
            continue
        if isinstance(val, (dict, list)):
            print(f"  {key}: {json.dumps(val, ensure_ascii=False)}")
        else:
            print(f"  {key}: {val}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="IBKR Client Portal Gateway version check, verification, and safe sync tool."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check",
        action="store_true",
        help="0-Token HTTP HEAD probe against IBKR official clientportal.gw.zip",
    )
    mode.add_argument(
        "--verify",
        action="store_true",
        help="Verify local VERSION.json, core JAR SHA256/Manifest, excluded files, and root/conf.yaml contract",
    )
    mode.add_argument(
        "--update",
        action="store_true",
        help="Safely sync Gateway zip while preserving customized root/conf.yaml and stripping excluded files",
    )
    parser.add_argument(
        "--gateway-dir",
        type=Path,
        default=DEFAULT_GATEWAY_DIR,
        help=f"Path to clientportal.gw directory (default: {DEFAULT_GATEWAY_DIR})",
    )
    parser.add_argument(
        "--version-file",
        type=Path,
        default=None,
        help="Path to VERSION.json (default: <gateway-dir>/VERSION.json)",
    )
    parser.add_argument(
        "--url",
        type=str,
        default=None,
        help="Override upstream zip URL for --check or --update",
    )
    parser.add_argument(
        "--zip-file",
        type=Path,
        default=None,
        help="Local zip file path for offline --update",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="For --update: validate and preview without modifying local files",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=15,
        help="HTTP timeout in seconds (default: 15)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    gateway_dir: Path = args.gateway_dir
    version_file: Path = args.version_file or (gateway_dir / "VERSION.json")

    if args.verify:
        ok, res = verify_local(gateway_dir, version_file)
        _print_result(res, args.json)
        return 0 if ok else 1

    if args.check:
        code, res = check_upstream(version_file, url_override=args.url, timeout=args.timeout)
        _print_result(res, args.json)
        return code

    if args.update:
        code, res = update_gateway(
            gateway_dir=gateway_dir,
            version_file=version_file,
            url_override=args.url,
            zip_file=args.zip_file,
            timeout=args.timeout,
            dry_run=args.dry_run,
        )
        _print_result(res, args.json)
        return code

    return 1


if __name__ == "__main__":
    sys.exit(main())
