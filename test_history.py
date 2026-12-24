import concurrent.futures
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).parent))
import history


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = history.Store(self.root, "comfyui", 8188)
        self.job = dict(id="j1", service="comfyui", prompt="原始\n提示", state="queued", seed=9007199254740993)

    def test_offline_conflict_and_delete(self):
        first = self.store.exchange(dict(updates=[self.job]), "a")["changes"][0]
        second = self.store.exchange({}, "b")["changes"][0]
        self.assertTrue(second["observer"])
        self.assertEqual(first["job"], second["job"])
        known = {"j1": first["rev"]}
        self.assertFalse(self.store.exchange(dict(known=known), "a")["changes"])
        self.store.exchange(dict(known=known, updates=[dict(self.job, state="done", files=[{"name":"out.png"}])]), "a")
        stale = self.store.exchange(dict(known=known, updates=[dict(self.job, state="running")]), "b")
        self.assertEqual(stale["changes"][0]["job"]["state"], "done")
        self.assertEqual(self.store.exchange(dict(deleted=["j1"]), "b")["deleted"], ["j1"])
        self.store.exchange(dict(deleted=["j1"]), "b")
        with zipfile.ZipFile(self.root / "backups/before-delete.zip") as recovery:
            self.assertEqual(json.loads(recovery.read(recovery.namelist()[0]))["job"]["state"], "done")
        replay = self.store.exchange(dict(updates=[self.job]), "a")
        self.assertEqual((replay["changes"], replay["deleted"]), ([], ["j1"]))
        self.assertNotIn("prompt", self.store.path("j1").read_text())
        with zipfile.ZipFile(next(self.root.glob("backups/????-??-??.zip"))) as backup:
            self.assertEqual(json.loads(backup.read(backup.namelist()[0]))["job"], self.job)

    def test_isolation_rebuild_and_corruption(self):
        self.store.exchange(dict(updates=[self.job, dict(self.job, id="J1")]), "a")
        for service, port in (("toybox", 8190), ("comfyui", 9999)):
            self.assertFalse(history.Store(self.root, service, port).exchange({}, "b")["changes"])
        (self.root / "index.json").write_text("bad")
        self.assertEqual(len(self.store.exchange({}, "b")["changes"]), 2)
        self.store.path("j1").write_text("{")
        result = self.store.exchange(dict(updates=[self.job]), "a")
        self.assertEqual((result["damaged"], len(result["changes"])), (1, 1))
        self.assertEqual(self.store.path("j1").read_text(), "{")
        with self.assertRaises(ValueError):
            self.store.exchange(dict(deleted=["../x"]), "a")

    def test_missing_is_distinct_from_deleted_or_damaged(self):
        changes = self.store.exchange(dict(updates=[dict(self.job, id=i) for i in ("a", "b", "c")]), "a")["changes"]
        known = {r["job"]["id"]: r["rev"] for r in changes}
        self.store.path("a").unlink()
        self.store.path("b").write_text("{}")
        result = self.store.exchange(dict(known=known, deleted=["c"]), "a")
        self.assertEqual((result["missing"], result["damaged"], result["deleted"]), (["a"], 1, ["c"]))
        self.assertTrue((self.root / "backups/before-delete.zip").exists())

    def test_concurrent_and_retention(self):
        def submit(i):
            self.store.exchange(dict(updates=[dict(self.job, id=str(i))]), str(i))
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            list(pool.map(submit, range(15)))
        self.assertEqual(len(self.store.exchange({}, "a")["changes"]), 15)
        for i in range(1, 32):
            history.backup(self.root, f"2025-01-{i:02}")
        self.assertEqual(len(list(self.root.glob("backups/*.zip"))), 30)

    def test_completion_without_phone(self):
        status = dict(completed=True, messages=[["execution_start", {"timestamp": 3000}],
                                               ["execution_success", {"timestamp": 43000}]])
        job = history.completed(self.job, dict(status=status, outputs={"1":{"images":[{"filename":"test.png"}]}}))
        self.assertEqual((job["state"],job["computer_elapsed"],job["files"][0]["name"]), ("done",40,"test.png"))
        toy = dict(self.job, service="toybox", mp4_export={"kind":"part","state":"pending"})
        self.assertIsNone(history.completed(toy, dict(status="done")))
        done = history.completed(toy, dict(status="done", exports={"part":{"status":"done","file":"ok.mp4"}}))
        self.assertEqual(done["files"][0]["path"], "/outputs/ok.mp4")

    def test_route_automatically_syncs_over_private_proxy(self):
        import asyncio
        import hashlib
        import importlib.util
        import os
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        route = lambda name: lambda handler: handler
        host = SimpleNamespace(routes=SimpleNamespace(get=route, post=route))
        server = SimpleNamespace(PromptServer=SimpleNamespace(instance=host))
        web = SimpleNamespace(json_response=lambda data, **kw: data, HTTPForbidden=PermissionError,
                              HTTPBadRequest=ValueError, HTTPNotFound=KeyError, HTTPConflict=RuntimeError)
        path = Path(__file__).parent / "__init__.py"
        spec = importlib.util.spec_from_file_location("history_host", path)
        shell = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"history_host": shell, "server": server, "folder_paths": SimpleNamespace(),
                                      "aiohttp": SimpleNamespace(web=web)}):
            spec.loader.exec_module(shell)
        ext = shell.runtime()

        secret = "a" * 64
        digest = hashlib.sha256(secret.encode()).hexdigest()
        root = self.root / "RemoteStudio"
        (root / "devices").mkdir(parents=True)
        (root / "devices" / digest).touch()
        body = dict(service="comfyui", protocol=1, port="8188", updates=[self.job])
        req = SimpleNamespace(remote="127.0.0.1", content_type="application/json",
                              headers={"X-Studio-Device": secret}, json=AsyncMock(return_value=body))
        with patch.dict(os.environ, LOCALAPPDATA=str(self.root)), patch.object(ext, "_watch"):
            with self.assertRaises(PermissionError):
                asyncio.run(ext.history_sync(SimpleNamespace(**{**vars(req), "headers": {}})))
            with self.assertRaises(PermissionError):
                asyncio.run(ext.history_sync(SimpleNamespace(**{**vars(req), "remote": "192.0.2.1"})))
            with patch.dict(req.headers, Origin="https://example.org"), self.assertRaises(PermissionError):
                asyncio.run(ext.history_sync(req))
            body["probe"] = True
            self.assertEqual(asyncio.run(ext.history_sync(req)), dict(protocol=1, approved=True))
            self.assertFalse((root / "history").exists())
            del body["probe"]
            first = asyncio.run(ext.history_sync(req))["changes"][0]
            self.assertEqual(first["job"], self.job)
            req.headers["X-Studio-Device"] = "b" * 64
            second = asyncio.run(ext.history_sync(req))["changes"][0]
            self.assertTrue(second["observer"])
            self.assertEqual(first["job"], second["job"])
            self.assertFalse((root / "history-devices").exists())
            body["updates"] = []
            body["deleted"] = ["j1"]
            self.assertEqual(asyncio.run(ext.history_sync(req))["deleted"], ["j1"])
            self.assertFalse((root / "history-devices").exists())

    def test_delete_history_cleans_up_toybox_and_comfy_files(self):
        import asyncio
        import http.server
        import importlib.util
        import os
        import threading
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        # Start a local mock Toybox server on an ephemeral port.
        toybox_state = {"jobs": [{"id": "tb1", "image": {"filename": "in_toybox.png"}}],
                        "library": [{"id": "l1", "name": "img_orphan.png", "kind": "image"},
                                    {"id": "l2", "name": "lib_video.mp4", "kind": "video"}],
                        "removed_calls": [], "fail_ids": {"tb_busy"}}

        class FakeToybox(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/jobs":
                    payload = json.dumps(toybox_state["jobs"]).encode()
                elif self.path == "/api/library":
                    payload = json.dumps(toybox_state["library"]).encode()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                jid = body.get("id")
                toybox_state["removed_calls"].append(jid)
                if jid in toybox_state["fail_ids"]:
                    payload = json.dumps({"error": "busy"}).encode()
                    self.send_response(400)
                else:
                    before = len(toybox_state["jobs"])
                    toybox_state["jobs"] = [j for j in toybox_state["jobs"] if j["id"] != jid]
                    removed = before - len(toybox_state["jobs"])
                    payload = json.dumps({"ok": True, "removed": removed}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, fmt, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeToybox)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        tb_port = srv.server_address[1]

        tb_out = (self.root / "tb_out").resolve()
        (tb_out / "H3Toybox").mkdir(parents=True)
        comfy_out = (self.root / "comfy_out").resolve()
        comfy_out.mkdir(parents=True)

        orphan_png = tb_out / "H3Toybox" / "img_orphan.png"
        orphan_png.write_bytes(b"PNG1")
        tb_comfy_png = comfy_out / "tb_comfy_orphan.png"
        tb_comfy_png.write_bytes(b"TBC1")
        shared_png = tb_out / "H3Toybox" / "img_shared.png"
        shared_png.write_bytes(b"PNG2")
        lib_vid = tb_out / "lib_video.mp4"
        lib_vid.write_bytes(b"MP4")
        busy_png = tb_out / "H3Toybox" / "img_busy.png"
        busy_png.write_bytes(b"BUSY")
        comfy_png = comfy_out / "comfy_res.png"
        comfy_png.write_bytes(b"COMFY")
        outside_png = self.root / "outside.png"
        outside_png.write_bytes(b"SAFE")

        route = lambda name: lambda handler: handler
        host = SimpleNamespace(routes=SimpleNamespace(get=route, post=route))
        server = SimpleNamespace(PromptServer=SimpleNamespace(instance=host))
        paths = SimpleNamespace(get_output_directory=lambda: str(comfy_out))
        web = SimpleNamespace(json_response=lambda data, **kw: data, HTTPForbidden=PermissionError,
                              HTTPBadRequest=ValueError, HTTPNotFound=KeyError, HTTPConflict=RuntimeError)
        path = Path(__file__).parent / "__init__.py"
        spec = importlib.util.spec_from_file_location("history_delete_host", path)
        shell = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"history_delete_host": shell, "server": server, "folder_paths": paths,
                                      "aiohttp": SimpleNamespace(web=web)}):
            spec.loader.exec_module(shell)
        ext = shell.runtime()

        removed_files = []

        def fake_remove(p):
            removed_files.append(p)
            p.unlink(missing_ok=True)

        secret = "c" * 64
        tb_jobs = [
            dict(id="tb1", service="toybox", state="done", files=[dict(filename="in_toybox.png", subfolder="H3Toybox", type="output")]),
            dict(id="tb_orphan", service="toybox", state="done", files=[
                dict(filename="img_orphan.png", subfolder="H3Toybox", type="output"),
                dict(filename="tb_comfy_orphan.png", subfolder="", type="output"),
                dict(filename="img_shared.png", subfolder="H3Toybox", type="output"),
                dict(path="/outputs/lib_video.mp4"),
                dict(filename="../outside.png", subfolder="", type="output"),
            ]),
            dict(id="tb_keep", service="toybox", state="done", files=[dict(filename="img_shared.png", subfolder="H3Toybox", type="output")]),
            dict(id="tb_busy", service="toybox", state="done", files=[dict(filename="img_busy.png", subfolder="H3Toybox", type="output")]),
        ]
        with (patch.dict(os.environ, LOCALAPPDATA=str(self.root)),
              patch.object(ext, "_watch"),
              patch.object(ext, "_toybox_roots", return_value={"toybox_output": str(tb_out)}),
              patch.object(ext, "_remove_media_file", side_effect=fake_remove)):
            def call(service, port, updates=None, deleted=None):
                body = dict(service=service, protocol=1, port=port, updates=updates or [], deleted=deleted or [])
                req = SimpleNamespace(remote="127.0.0.1", content_type="application/json",
                                      headers={"X-Studio-Device": secret}, json=AsyncMock(return_value=body))
                return asyncio.run(ext.history_sync(req))

            call("toybox", tb_port, updates=tb_jobs)
            res = call("toybox", tb_port, deleted=["tb1", "tb_orphan", "tb_busy"])
            self.assertEqual(set(res["deleted"]), {"tb1", "tb_orphan", "tb_busy"})
            # tb1 was removed via Toybox API
            self.assertIn("tb1", toybox_state["removed_calls"])
            self.assertEqual(toybox_state["jobs"], [])
            # tb_orphan fell back to safe local removal: orphan_png deleted (even though library has display name),
            # shared_png preserved (referenced by tb_keep), lib_video preserved (referenced by library), outside untouched!
            self.assertFalse(orphan_png.exists())
            self.assertFalse(tb_comfy_png.exists())
            self.assertTrue(shared_png.exists())
            self.assertTrue(lib_vid.exists())
            self.assertTrue(outside_png.exists())
            # tb_busy got HTTP 400 from Toybox -> must NOT trigger orphan deletion!
            self.assertTrue(busy_png.exists())
            # Duplicate delete sync must NOT call Toybox API again.
            calls_before = len(toybox_state["removed_calls"])
            call("toybox", tb_port, deleted=["tb1", "tb_orphan"])
            self.assertEqual(len(toybox_state["removed_calls"]), calls_before)

            # ComfyUI history deletion cleans up unreferenced output inside comfy_out.
            call("comfyui", 8188, updates=[
                dict(id="c1", service="comfyui", state="done", files=[dict(filename="comfy_res.png", subfolder="", type="output")])
            ])
            call("comfyui", 8188, deleted=["c1"])
            self.assertFalse(comfy_png.exists())
