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
