"""Isolated unit and hot-reload tests for Remote Studio v5 shell and updater."""
import asyncio
import hashlib
import http.server
import importlib.util
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

PACKAGE_SRC = Path(__file__).parent


def _load_updater_module():
    spec = importlib.util.spec_from_file_location("test_updater_mod", PACKAGE_SRC / "updater.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_bundle(files_map, version, tag=None, shell_version=1):
    tag = tag or f"v{version}"
    bundle_name = f"remote-studio-extension-{tag}.zip"
    buf = io.BytesIO()
    hashes = {}
    with ZipFile(buf, "w") as archive:
        for name, raw in files_map.items():
            if isinstance(raw, str):
                raw = raw.encode("utf-8")
            hashes[name] = hashlib.sha256(raw).hexdigest()
            info = ZipInfo(name)
            info.external_attr = 0o100644 << 16
            archive.writestr(info, raw, compress_type=ZIP_DEFLATED)
    zip_bytes = buf.getvalue()
    manifest = {
        "protocol": 1,
        "extension_version": version,
        "shell_version": shell_version,
        "tag": tag,
        "bundle": bundle_name,
        "bundle_sha256": hashlib.sha256(zip_bytes).hexdigest(),
        "files": hashes,
    }
    return manifest, zip_bytes


def _base_files_from_dir(folder):
    names = ["__init__.py", "runtime.py", "library.py", "history.py", "updater.py",
             "requirements.txt", "send2trash-2.2.0-py3-none-any.whl"]
    return {n: (folder / n).read_bytes() for n in names}


class _MockReleaseServer:
    def __init__(self):
        self.routes = {}
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                entry = parent.routes.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                status, body = entry
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}"

    def publish(self, manifest, zip_bytes):
        self.routes["/releases/latest/download/manifest.json"] = (200, json.dumps(manifest).encode("utf-8"))
        self.routes[f"/releases/download/{manifest['tag']}/{manifest['bundle']}"] = (200, zip_bytes)

    def clear(self):
        self.routes.clear()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class _FakeResponse(dict):
    def __init__(self, data, status=200, **kw):
        super().__init__(data)
        self.status = status


def _fake_comfy_modules(pkg_dir, server_instance=None):
    registered = {"GET": {}, "POST": {}}
    if server_instance is None:
        routes = SimpleNamespace(
            get=lambda p: (lambda fn: registered["GET"].__setitem__(p, fn) or fn),
            post=lambda p: (lambda fn: registered["POST"].__setitem__(p, fn) or fn),
        )
        app = SimpleNamespace(cleanup_ctx=[])
        server_instance = SimpleNamespace(routes=routes, app=app)
    server = SimpleNamespace(PromptServer=SimpleNamespace(instance=server_instance))
    paths = SimpleNamespace(
        get_output_directory=lambda: str(pkg_dir),
        get_input_directory=lambda: str(pkg_dir),
        get_temp_directory=lambda: str(pkg_dir),
    )
    class _FakeBadRequest(ValueError):
        def __init__(self, *args, text="", **kw):
            super().__init__(text or (args[0] if args else ""))

    web = SimpleNamespace(
        json_response=lambda data, status=200, **kw: _FakeResponse(data, status=status),
        HTTPForbidden=PermissionError,
        HTTPBadRequest=_FakeBadRequest,
        HTTPNotFound=KeyError,
        HTTPConflict=RuntimeError,
        HTTPServiceUnavailable=RuntimeError,
        FileResponse=lambda path, **kw: path,
    )
    mods = {"server": server, "folder_paths": paths, "aiohttp": SimpleNamespace(web=web)}
    return mods, registered, server_instance


def _load_shell(pkg_dir, mods=None, server_instance=None):
    if mods is None:
        mods, registered, server_instance = _fake_comfy_modules(pkg_dir, server_instance=server_instance)
    else:
        registered = {"GET": {}, "POST": {}}
    mod_name = f"remote_studio_shell_test_{id(pkg_dir)}_{id(server_instance)}_{len(sys.modules)}"
    spec = importlib.util.spec_from_file_location(mod_name, pkg_dir / "__init__.py")
    shell = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {**mods, mod_name: shell}):
        spec.loader.exec_module(shell)
    return shell, registered, server_instance, mods


class UpdaterAndHotReloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.pkg_dir = self.root / "custom_nodes" / "remote_studio_locations"
        self.pkg_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(PACKAGE_SRC, self.pkg_dir, ignore=shutil.ignore_patterns("__pycache__", "versions", ".git", "dist", "test_*.py"))
        self.srv = _MockReleaseServer()
        self.addCleanup(self.srv.close)

    def test_validation_and_security_rejections(self):
        upd = _load_updater_module()
        with self.assertRaises(ValueError):
            upd._check_url("http://github.com/cbt36594/remote-studio-extension", upd.ALLOWED_DOWNLOAD_HOSTS)
        with self.assertRaises(ValueError):
            upd._check_url("https://evil.example/manifest.json", upd.ALLOWED_DOWNLOAD_HOSTS)
        upd._check_url("https://github.com/cbt36594/remote-studio-extension/releases/latest/download/manifest.json",
                       upd.ALLOWED_DOWNLOAD_HOSTS)

        files = _base_files_from_dir(self.pkg_dir)
        manifest, zip_bytes = _make_bundle(files, 6)
        upd.validate_manifest(manifest)

        # Reject wrong bundle hash.
        bad_manifest = dict(manifest, bundle_sha256="0" * 64)
        with self.assertRaises(ValueError):
            upd.extract_verified_bundle(zip_bytes, bad_manifest, self.pkg_dir / "versions")

        # Reject unlisted file or Zip Slip.
        evil_buf = io.BytesIO()
        with ZipFile(evil_buf, "w") as zf:
            for k, v in files.items():
                zf.writestr(k, v)
            zf.writestr("../escape.py", b"x=1")
        evil_bytes = evil_buf.getvalue()
        evil_manifest = dict(manifest, bundle_sha256=hashlib.sha256(evil_bytes).hexdigest())
        with self.assertRaises(ValueError):
            upd.extract_verified_bundle(evil_bytes, evil_manifest, self.pkg_dir / "versions")

        # Reject symlink inside ZIP.
        sym_buf = io.BytesIO()
        with ZipFile(sym_buf, "w") as zf:
            for k, v in files.items():
                info = ZipInfo(k)
                info.external_attr = (0o120777 if k == "runtime.py" else 0o100644) << 16
                zf.writestr(info, v)
        sym_bytes = sym_buf.getvalue()
        sym_manifest = dict(manifest, bundle_sha256=hashlib.sha256(sym_bytes).hexdigest())
        with self.assertRaises(ValueError):
            upd.extract_verified_bundle(sym_bytes, sym_manifest, self.pkg_dir / "versions")

        # Reject syntax error in Python file.
        bad_py = dict(files)
        bad_py["runtime.py"] = b"def broken(:\n"
        bad_py_manifest, bad_py_zip = _make_bundle(bad_py, 6)
        with self.assertRaises(ValueError):
            upd.extract_verified_bundle(bad_py_zip, bad_py_manifest, self.pkg_dir / "versions")

    def test_hot_reload_end_to_end_and_rollback(self):
        mods, registered, host = _fake_comfy_modules(self.pkg_dir)
        with patch.dict(sys.modules, mods):
            shell, _, _, _ = _load_shell(self.pkg_dir, mods=mods, server_instance=host)
            self.assertIn("/remote-studio/{tail:.*}", registered["GET"])
            self.assertIn("/remote-studio/{tail:.*}", registered["POST"])

            # Duplicate load on the same PromptServer instance must not re-register routes.
            prev_ctx_len = len(host.app.cleanup_ctx)
            _load_shell(self.pkg_dir, mods=mods, server_instance=host)
            self.assertEqual(len(host.app.cleanup_ctx), prev_ctx_len)

            # Configure checker against local mock release server (no real internet access).
            upd = shell.runtime().updater
            checker = upd.ReleaseChecker(
                manifest_url=self.srv.base_url + "/releases/latest/download/manifest.json",
                release_base_url=self.srv.base_url + "/releases/download",
                allow_hosts=None,
            )
            shell._checker_override = checker
            shell.runtime().configure_shell(shell._make_hooks())
            initial_session = shell.runtime().library.SESSION

            def mk_req(tail, method="GET", query=None, remote="127.0.0.1", headers=None, content_type="application/json"):
                return SimpleNamespace(
                    match_info={"tail": tail},
                    path="/remote-studio/" + tail,
                    query=query or {},
                    remote=remote,
                    headers=headers or {},
                    content_type=content_type,
                )

            # No GitHub release yet -> clean no_release, no false update alarm.
            cap7 = asyncio.run(shell._dispatch_get(mk_req("capabilities")))
            self.assertEqual(cap7["extension_version"], 7)
            self.assertTrue(cap7["self_update"])
            self.assertFalse(cap7["remote_update_available"])

            chk0 = asyncio.run(shell._dispatch_get(mk_req("update/check", query={"force": "1"})))
            self.assertEqual(chk0["status"], "no_release")
            self.assertFalse(chk0["update_available"])

            # Publish v8 with a brand-new route /remote-studio/ping-v8!
            files_v8 = _base_files_from_dir(self.pkg_dir)
            rt_v8 = files_v8["runtime.py"].decode("utf-8").replace("EXTENSION_VERSION = 7", "EXTENSION_VERSION = 8")
            rt_v8 += (
                "\nasync def ping_v8(request):\n"
                "    _check(request)\n"
                "    return web.json_response({'pong': 8})\n"
                "_GET_ROUTES['ping-v8'] = ping_v8\n"
            )
            files_v8["runtime.py"] = rt_v8.encode("utf-8")
            manifest_v8, zip_v8 = _make_bundle(files_v8, 8, tag="v8", shell_version=1)
            self.srv.publish(manifest_v8, zip_v8)

            # Force check detects v8.
            chk8 = asyncio.run(shell._dispatch_get(mk_req("update/check", query={"force": "1"})))
            self.assertTrue(chk8["update_available"])
            self.assertEqual(chk8["latest_version"], 8)
            self.assertEqual(chk8["latest_tag"], "v8")

            # Security check: browser Origin & non-loopback rejected on update endpoints.
            with self.assertRaises(PermissionError):
                asyncio.run(shell._dispatch_post(mk_req("update/apply", headers={"Origin": "https://evil.test"})))
            with self.assertRaises(PermissionError):
                asyncio.run(shell._dispatch_post(mk_req("update/apply", remote="192.0.2.9")))
            with self.assertRaises(ValueError):
                asyncio.run(shell._dispatch_post(mk_req("update/apply", content_type="text/plain")))

            # Apply hot-reload update to v8 inside active lifecycle!
            async def run_hot_reload():
                gen = shell._lifecycle(host.app)
                await gen.__anext__()
                try:
                    old_rt = shell.runtime()
                    self.assertTrue(old_rt._bg_active)
                    res = await shell._dispatch_post(mk_req("update/apply"))
                    self.assertEqual(res.status, 200)
                    self.assertTrue(res["updated"])
                    self.assertTrue(res["reloaded"])
                    self.assertFalse(res["restart_required"])
                    self.assertEqual(res["extension_version"], 8)
                    self.assertFalse(old_rt._bg_active)
                    self.assertTrue(shell.runtime()._bg_active)
                    # Verify session key preserved across hot-reload!
                    self.assertEqual(shell.runtime().library.SESSION, initial_session)
                    # Capabilities & brand-new v8 route immediately active without restart!
                    cap8 = await shell._dispatch_get(mk_req("capabilities"))
                    self.assertEqual(cap8["extension_version"], 8)
                    self.assertFalse(cap8["remote_update_available"])
                    self.assertFalse(cap8["restart_required"])
                    pong = await shell._dispatch_get(mk_req("ping-v8"))
                    self.assertEqual(pong["pong"], 8)
                    # Calling update/apply again reports already_current.
                    again = await shell._dispatch_post(mk_req("update/apply"))
                    self.assertFalse(again["updated"])
                    self.assertTrue(again["already_current"])
                finally:
                    try:
                        await gen.__anext__()
                    except StopAsyncIteration:
                        pass

            asyncio.run(run_hot_reload())

            # Fresh ComfyUI restart boots directly into v8 via versions/current.json!
            fresh_mods, _, fresh_host = _fake_comfy_modules(self.pkg_dir)
            restarted_shell, _, _, _ = _load_shell(self.pkg_dir, mods=fresh_mods, server_instance=fresh_host)
            self.assertEqual(restarted_shell.runtime().EXTENSION_VERSION, 8)

            # Publish broken v9 (raises at import time) -> rollback preserves v8!
            files_v9 = dict(files_v8)
            files_v9["runtime.py"] = b"EXTENSION_VERSION = 9\nraise RuntimeError('broken runtime')\n"
            manifest_v9, zip_v9 = _make_bundle(files_v9, 9, tag="v9", shell_version=1)
            self.srv.publish(manifest_v9, zip_v9)
            fail_res = asyncio.run(shell._dispatch_post(mk_req("update/apply")))
            self.assertEqual(fail_res.status, 500)
            self.assertEqual(shell.runtime().EXTENSION_VERSION, 8)

            # Publish v10 requiring shell_version=2 -> updates __init__.py with backup & sets restart_required=True!
            files_v10 = dict(files_v8)
            files_v10["runtime.py"] = files_v8["runtime.py"].decode("utf-8").replace("EXTENSION_VERSION = 8", "EXTENSION_VERSION = 10").encode("utf-8")
            files_v10["__init__.py"] = files_v8["__init__.py"].decode("utf-8").replace("SHELL_VERSION = 1", "SHELL_VERSION = 2").encode("utf-8")
            manifest_v10, zip_v10 = _make_bundle(files_v10, 10, tag="v10", shell_version=2)
            self.srv.publish(manifest_v10, zip_v10)
            shell_res = asyncio.run(shell._dispatch_post(mk_req("update/apply")))
            self.assertEqual(shell_res.status, 200)
            self.assertTrue(shell_res["updated"])
            self.assertFalse(shell_res["reloaded"])
            self.assertTrue(shell_res["restart_required"])
            self.assertIn("SHELL_VERSION = 2", (self.pkg_dir / "__init__.py").read_text(encoding="utf-8"))
            self.assertTrue(list(self.pkg_dir.glob("__init__.py.bak-*")))

    def test_release_builder_script_produces_valid_bundle(self):
        spec = importlib.util.spec_from_file_location("build_release", PACKAGE_SRC / "build_release.py")
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        out_dir = self.root / "release-out"
        manifest = builder.build_release(PACKAGE_SRC, out_dir)
        upd = _load_updater_module()
        validated = upd.validate_manifest(manifest)
        self.assertEqual(validated["extension_version"], 7)
        zip_bytes = (out_dir / validated["bundle"]).read_bytes()
        extracted = upd.extract_verified_bundle(zip_bytes, validated, self.root / "verify-versions")
        self.assertTrue((extracted / "runtime.py").is_file())


if __name__ == "__main__":
    unittest.main()
