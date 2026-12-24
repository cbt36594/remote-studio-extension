"""Verified GitHub Release checker and atomic versioned-bundle updater."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

GITHUB_REPO = "cbt36594/remote-studio-extension"
MANIFEST_URL = f"https://github.com/{GITHUB_REPO}/releases/latest/download/manifest.json"
RELEASE_BASE_URL = f"https://github.com/{GITHUB_REPO}/releases/download"
ALLOWED_DOWNLOAD_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})

MAX_MANIFEST_BYTES = 128 * 1024
MAX_BUNDLE_BYTES = 16 * 1024 * 1024
CHECK_TTL_SECONDS = 1800
ERROR_TTL_SECONDS = 300
FORCE_COOLDOWN_SECONDS = 5

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_TAG_RE = re.compile(r"^v[0-9]+(?:\.[0-9]+)*$")
_BUNDLE_RE = re.compile(r"^remote-studio-extension-v[0-9]+(?:\.[0-9]+)*\.zip$")
_WHEEL_RE = re.compile(r"^send2trash-[0-9]+(?:\.[0-9]+)*-py3-none-any\.whl$")
_HELPER_PY_RE = re.compile(r"^remote_studio_[a-z0-9_]+\.py$")
_ALLOWED_FILES = frozenset({
    "__init__.py",
    "runtime.py",
    "library.py",
    "history.py",
    "updater.py",
    "requirements.txt",
    "THIRD_PARTY_NOTICES.md",
    "pyproject.toml",
})
_REQUIRED_RUNTIME_FILES = frozenset({
    "runtime.py",
    "library.py",
    "history.py",
    "updater.py",
    "requirements.txt",
})


def allowed_filename(name):
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or name.startswith("."):
        return False
    if name in _ALLOWED_FILES:
        return True
    return bool(_WHEEL_RE.fullmatch(name) or _HELPER_PY_RE.fullmatch(name))


def _check_url(url, allow_hosts):
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if allow_hosts is None:
        return parsed
    if parsed.scheme != "https" or host not in allow_hosts:
        raise ValueError(f"不允許的更新來源網址：{parsed.scheme}://{host}")
    return parsed


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_hosts):
        super().__init__()
        self._allow_hosts = allow_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _check_url(resolved, self._allow_hosts)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _http_get_bytes(url, max_bytes, timeout=20, allow_hosts=ALLOWED_DOWNLOAD_HOSTS):
    _check_url(url, allow_hosts)
    opener = urllib.request.build_opener(_SafeRedirectHandler(allow_hosts))
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "RemoteStudio-Extension-Updater/7",
            "Accept": "application/json, application/octet-stream, */*",
        },
        method="GET",
    )
    with opener.open(request, timeout=timeout) as response:
        final_url = getattr(response, "geturl", lambda: url)()
        if final_url:
            _check_url(final_url, allow_hosts)
        status = getattr(response, "status", 200)
        if status != 200:
            raise ValueError(f"更新伺服器回應異常（HTTP {status}）。")
        chunks = []
        total = 0
        while True:
            chunk = response.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("更新檔案超過大小上限。")
            chunks.append(chunk)
        return b"".join(chunks)


def validate_manifest(data):
    if not isinstance(data, dict):
        raise ValueError("更新清單格式不正確。")
    if data.get("protocol") != 1:
        raise ValueError("不支援的更新清單協定版本。")
    version = data.get("extension_version")
    if type(version) is not int or not 1 <= version <= 100000:
        raise ValueError("更新清單版本號無效。")
    shell_version = data.get("shell_version", 1)
    if type(shell_version) is not int or not 1 <= shell_version <= 100000:
        raise ValueError("更新清單外殼版本號無效。")
    tag = data.get("tag")
    if not isinstance(tag, str) or not _TAG_RE.fullmatch(tag):
        raise ValueError("更新清單標籤格式無效。")
    bundle = data.get("bundle")
    if not isinstance(bundle, str) or not _BUNDLE_RE.fullmatch(bundle):
        raise ValueError("更新壓縮檔名稱無效。")
    bundle_sha = data.get("bundle_sha256")
    if not isinstance(bundle_sha, str) or not _HEX64.fullmatch(bundle_sha):
        raise ValueError("更新壓縮檔校驗碼無效。")
    files = data.get("files")
    if not isinstance(files, dict) or not files or len(files) > 32:
        raise ValueError("更新檔案清單無效。")
    normalized_files = {}
    for name, digest in files.items():
        if not allowed_filename(name) or not isinstance(digest, str) or not _HEX64.fullmatch(digest):
            raise ValueError(f"更新清單包含不受允許的檔案或校驗碼：{name}")
        normalized_files[name] = digest
    if not _REQUIRED_RUNTIME_FILES.issubset(normalized_files):
        raise ValueError("更新清單缺少必要執行檔案。")
    return {
        "protocol": 1,
        "extension_version": version,
        "shell_version": shell_version,
        "tag": tag,
        "bundle": bundle,
        "bundle_sha256": bundle_sha,
        "files": normalized_files,
    }


def _bundle_url(manifest, base_url=None):
    prefix = (base_url or RELEASE_BASE_URL).rstrip("/")
    return f"{prefix}/{manifest['tag']}/{manifest['bundle']}"


def extract_verified_bundle(zip_bytes, manifest, versions_dir):
    """Verify bundle hash, member whitelist, per-file SHA-256 and Python syntax."""
    actual_bundle_sha = hashlib.sha256(zip_bytes).hexdigest()
    if actual_bundle_sha != manifest["bundle_sha256"]:
        raise ValueError("更新壓縮檔 SHA-256 校驗失敗，已中止更新。")

    expected_files = manifest["files"]
    versions_dir = Path(versions_dir)
    versions_dir.mkdir(parents=True, exist_ok=True)
    nonce = secrets.token_hex(4)
    stage_dir = versions_dir / f".stage-v{manifest['extension_version']}-{nonce}"
    final_dir = versions_dir / f"v{manifest['extension_version']}-{nonce}"
    stage_dir.mkdir(parents=False, exist_ok=False)

    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as archive:
            seen = {}
            for info in archive.infolist():
                if info.is_dir():
                    raise ValueError("更新壓縮檔不可包含子資料夾。")
                # Reject symlinks or special Unix file types embedded in ZIP.
                mode = (info.external_attr >> 16) & 0o170000
                if mode not in (0, 0o100000):
                    raise ValueError(f"更新壓縮檔包含不受允許的檔案型態：{info.filename}")
                name = info.filename
                if not allowed_filename(name) or name not in expected_files:
                    raise ValueError(f"更新壓縮檔包含未核准的檔案：{name}")
                if name in seen:
                    raise ValueError(f"更新壓縮檔包含重複檔案：{name}")
                if info.file_size > MAX_BUNDLE_BYTES:
                    raise ValueError(f"更新檔案過大：{name}")
                raw = archive.read(info)
                digest = hashlib.sha256(raw).hexdigest()
                if digest != expected_files[name]:
                    raise ValueError(f"檔案校驗失敗：{name}")
                if name.endswith(".py"):
                    try:
                        compile(raw.decode("utf-8"), name, "exec")
                    except (UnicodeDecodeError, SyntaxError) as exc:
                        raise ValueError(f"更新檔案語法檢查失敗（{name}）：{exc}") from exc
                seen[name] = raw

            if set(seen) != set(expected_files):
                missing = sorted(set(expected_files) - set(seen))
                raise ValueError(f"更新壓縮檔缺少檔案：{', '.join(missing)}")

            for name, raw in seen.items():
                (stage_dir / name).write_bytes(raw)

        os.replace(stage_dir, final_dir)
        return final_dir
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        shutil.rmtree(final_dir, ignore_errors=True)
        raise


def update_shell_file(package_dir, staged_dir):
    """Safely back up and replace root __init__.py when a future shell upgrade is required."""
    source = Path(staged_dir) / "__init__.py"
    target = Path(package_dir) / "__init__.py"
    if not source.is_file():
        return False
    new_bytes = source.read_bytes()
    if target.is_file() and target.read_bytes() == new_bytes:
        return False
    backup = Path(package_dir) / f"__init__.py.bak-{int(time.time())}"
    if target.is_file():
        shutil.copy2(target, backup)
    temp = Path(package_dir) / f".__init__.py.tmp-{secrets.token_hex(4)}"
    temp.write_bytes(new_bytes)
    os.replace(temp, target)
    return True


def prune_old_versions(versions_dir, keep_names):
    """Keep active and previous fallback version directories; tolerate Windows locks."""
    versions_dir = Path(versions_dir)
    if not versions_dir.is_dir():
        return
    keep = set(keep_names)
    candidates = []
    for entry in versions_dir.iterdir():
        if entry.name == "current.json" or entry.name in keep:
            continue
        if entry.is_dir() and (entry.name.startswith("v") or entry.name.startswith(".stage-")):
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                mtime = 0
            candidates.append((mtime, entry))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    # Keep at most 1 extra recent fallback directory besides keep_names.
    for _, entry in candidates[1:]:
        shutil.rmtree(entry, ignore_errors=True)


class ReleaseChecker:
    """In-memory cached checker for the fixed GitHub Releases manifest."""

    def __init__(self, manifest_url=None, release_base_url=None, allow_hosts=ALLOWED_DOWNLOAD_HOSTS):
        self.manifest_url = manifest_url or MANIFEST_URL
        self.release_base_url = release_base_url or RELEASE_BASE_URL
        self.allow_hosts = allow_hosts
        self._last_checked = 0.0
        self._last_ok = False
        self._status = "unchecked"
        self._manifest = None

    def cached(self, running_version, shell_version, disk_version=None):
        manifest = self._manifest
        latest_version = manifest["extension_version"] if manifest else None
        latest_tag = manifest["tag"] if manifest else ""
        effective = max(running_version, disk_version or 0)
        available = bool(latest_version is not None and latest_version > effective)
        restart_required = bool(disk_version is not None and disk_version > running_version)
        return {
            "running_version": running_version,
            "disk_version": disk_version or running_version,
            "shell_version": shell_version,
            "latest_version": latest_version,
            "latest_tag": latest_tag,
            "update_available": available,
            "restart_required": restart_required,
            "check_status": self._status,
            "checked_at": int(self._last_checked) if self._last_checked else 0,
            "manifest": manifest,
        }

    def is_stale(self):
        if self._last_checked <= 0:
            return True
        ttl = CHECK_TTL_SECONDS if self._last_ok else ERROR_TTL_SECONDS
        return (time.time() - self._last_checked) >= ttl

    def fetch_manifest(self, timeout=15):
        raw = _http_get_bytes(self.manifest_url, MAX_MANIFEST_BYTES, timeout=timeout, allow_hosts=self.allow_hosts)
        parsed = json.loads(raw.decode("utf-8"))
        return validate_manifest(parsed)

    def refresh(self, running_version, shell_version, disk_version=None, force=False, timeout=15):
        now = time.time()
        if not force and not self.is_stale():
            return self.cached(running_version, shell_version, disk_version)
        if force and self._last_checked > 0 and (now - self._last_checked) < FORCE_COOLDOWN_SECONDS and self._last_ok:
            return self.cached(running_version, shell_version, disk_version)
        try:
            manifest = self.fetch_manifest(timeout=timeout)
            self._manifest = manifest
            self._last_ok = True
            self._status = "ok"
            self._last_checked = time.time()
        except urllib.error.HTTPError as exc:
            self._last_checked = time.time()
            self._last_ok = False
            if exc.code == 404:
                self._manifest = None
                self._status = "no_release"
            else:
                self._status = f"http_{exc.code}"
        except Exception:
            self._last_checked = time.time()
            self._last_ok = False
            self._status = "offline"
        return self.cached(running_version, shell_version, disk_version)

    def download_bundle(self, manifest, timeout=60):
        url = _bundle_url(manifest, self.release_base_url)
        return _http_get_bytes(url, MAX_BUNDLE_BYTES, timeout=timeout, allow_hosts=self.allow_hosts)
