import asyncio
import builtins
import hashlib
import importlib.util
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch
import os
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("library", Path(__file__).parent / "library.py")
lib = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lib)


class MediaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "output"
        self.root.mkdir()

    def file(self, name):
        target = self.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"fixture")
        os.utime(target, (100, 100))
        return target

    def test_scoped_listing(self):
        self.file("sub/movie.mp4")
        hidden = self.file("../other.mp4")
        (self.root / "link.mp4").symlink_to(hidden)
        self.file(".hidden.mp4")
        self.file("not-media.py")
        self.file("pic.jpg")
        self.assertEqual(len(list(lib.scan(self.root))), 2)
        self.assertEqual(lib.page(self.root, 0, "video", False)["total"], 1)

    def test_page(self):
        for i in range(13):
            self.file(f"{i}.mp4")
        self.assertTrue(lib.page(self.root, 0, "", False)["has_more"])
        self.assertEqual(len(lib.page(self.root, 12, "", False)["files"]), 1)

    def _audio_checks(self, ext):
        import io
        import json
        import shutil
        import subprocess
        import os
        tool = shutil.which("ffmpeg")
        if not tool:
            return
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "source.mkv"
            subprocess.run([tool, "-v", "error", "-f", "lavfi", "-i", "color=size=64x64:duration=1",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                            "-c:v", "ffv1", "-c:a", "pcm_s16le", str(video)], check=True)
            conn = Mock()
            conn.getresponse.return_value.status = 200
            rows = [{"id": "clip", "kind": "video", "file": video.name}]
            uploaded = []
            def request(method, route, body=None, headers=None):
                if route.startswith("/library/"):
                    self.assertEqual((method, route), ("GET", "/library/source.mkv"))
                    conn.getresponse.return_value.read.side_effect = io.BytesIO(video.read_bytes()).read
                    return
                conn.getresponse.return_value.read.side_effect = None
                if method == "GET":
                    self.assertEqual(route, "/api/library")
                    result = rows
                else:
                    self.assertEqual((method, route), ("POST", "/api/upload"))
                    self.assertTrue(headers["X-Filename"].endswith(".mp3"))
                    data = body.read()
                    self.assertTrue(39000 < len(data) < 45000)
                    pcm = subprocess.run([tool, "-v", "error", "-f", "mp3", "-i", "pipe:0",
                                          "-f", "s16le", "pipe:1"], input=data, capture_output=True, check=True)
                    self.assertTrue(any(pcm.stdout))
                    uploaded.append(True)
                    result = {"kind":"audio","id":"track","file":"track.mp3"}
                conn.getresponse.return_value.read.return_value = json.dumps(result).encode()
            conn.request.side_effect = request
            with patch.object(ext, "_toybox_roots", return_value={"toybox_library":tmp}), \
                    patch("http.client.HTTPConnection", return_value=conn):
                self.assertEqual(ext._extract_audio(8190, "clip")["id"], "track")
                original = video.read_bytes()
                linked = Path(tmp) / "output.mkv"
                os.link(video, linked)
                self.assertFalse(lib._ordinary(video))
                self.assertEqual(ext._extract_audio(8190, "clip")["id"], "track")
                self.assertEqual(linked.read_bytes(), original)
                self.assertEqual(video.stat().st_nlink, 2)
                rows[0]["file"] = "../source.mkv"
                with self.assertRaises(ValueError):
                    ext._extract_audio(8190, "clip")
                rows[0]["file"] = "silent.mp4"
                subprocess.run([tool, "-v", "error", "-f", "lavfi", "-i", "color=size=64x64:duration=1",
                                "-c:v", "mpeg4", str(Path(tmp) / "silent.mp4")], check=True)
                with self.assertRaises(ValueError):
                    ext._extract_audio(8190, "clip")
                self.assertEqual(uploaded, [True, True])

    def test_combined_toybox_page(self):
        # Invoke the real route with a fake ComfyUI host. No running PC required.
        route = lambda name: lambda handler: handler
        routes = SimpleNamespace(get=route, post=route)
        server = SimpleNamespace(PromptServer=SimpleNamespace(instance=SimpleNamespace(routes=routes)))
        paths = SimpleNamespace(get_output_directory=lambda: "/other", get_input_directory=lambda: "/in",
                                get_temp_directory=lambda: "/tmp")
        web = SimpleNamespace(json_response=lambda data, **kw: data, HTTPForbidden=PermissionError,
                              HTTPBadRequest=ValueError, HTTPNotFound=KeyError,
                              HTTPServiceUnavailable=RuntimeError, FileResponse=lambda path, **kw: path)
        package = Path(__file__).parent
        spec = importlib.util.spec_from_file_location("test_studio", package / "__init__.py")
        shell = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"test_studio": shell, "server": server, "folder_paths": paths,
                                      "aiohttp": SimpleNamespace(web=web)}):
            spec.loader.exec_module(shell)
        ext = shell.runtime()
        self._audio_checks(ext)
        original_import = builtins.__import__
        mocked_recycle = Mock()
        wheel = str(package / "send2trash-2.2.0-py3-none-any.whl")
        def fallback_import(name, *args, **kwargs):
            if name == "send2trash":
                if wheel in sys.path:
                    return SimpleNamespace(send2trash=mocked_recycle)
                raise ImportError("simulated missing optional dependency")
            return original_import(name, *args, **kwargs)
        with patch.object(ext, "os", SimpleNamespace(name="nt")), patch("builtins.__import__", side_effect=fallback_import):
            self.assertIs(ext._load_recycle(), mocked_recycle)
        self.assertNotIn(wheel, sys.path)
        for i in range(13):
            self.file(f"H3Toybox/{i}.mkv")
        self.file("other.jpg")
        detect = Mock(return_value={"toybox_output": str(self.root)})
        ext._toybox_roots = detect
        ext.library.thumbnail = lambda entry: entry.update(preview="sample")
        request = SimpleNamespace(query={"toybox_port": "12345", "include_media": "1", "kind": "video"},
                                  remote="127.0.0.1", headers={})
        data = asyncio.run(ext.locations(request))
        detect.assert_called_once_with(12345)
        page = data["media"]
        self.assertEqual((page["total"], len(page["files"]), len(page["output_keys"])), (13, 12, 13))
        self.assertIn(hashlib.sha256(b"H3Toybox/9.mkv").hexdigest(), page["output_keys"])
        self.assertEqual(page["files"][0]["preview"], "sample")
        self.assertEqual(Path(page["files"][0]["computer_path"]).parent, self.root / "H3Toybox")
        detect.reset_mock()
        legacy = asyncio.run(ext.media(request))
        detect.assert_called_once_with(12345)
        self.assertEqual(legacy["files"][0]["media_id"], page["files"][0]["media_id"])
        request.query["id"] = page["files"][0]["media_id"]
        detect.reset_mock()
        path = asyncio.run(ext.content(request))
        detect.assert_called_once_with(12345)
        self.assertEqual(path.read_bytes(), b"fixture")
        for invalid in ("0", "65536", "../"):
            request.query["toybox_port"] = invalid
            with self.assertRaises(ValueError):
                asyncio.run(ext.media(request))
        request.query["toybox_port"] = "12345"
        request.query["offset"] = "12"
        last = asyncio.run(ext.locations(request))["media"]
        self.assertNotIn("output_keys", last)
        self.assertEqual(len(last["files"]), 1)
        request.headers["Origin"] = "https://example.test"
        with self.assertRaises(PermissionError):
            asyncio.run(ext.locations(request))
        request.headers.clear()
        request.remote = "192.0.2.1"
        with self.assertRaises(PermissionError):
            asyncio.run(ext.locations(request))
        request.query.pop("include_media")
        self.assertNotIn("media", asyncio.run(ext.locations(request)))
        request.remote = "127.0.0.1"
        request.query = {"kind": "image"}
        request.content_type = "application/json"
        pic = self.root / "other.jpg"
        # Use the same loaded extension library when deriving its session-bound ID.
        request.query["id"] = ext.library.item(self.root, pic)["media_id"]
        request.headers["X-Studio-Device"] = "a" * 64
        paths.get_output_directory = lambda: str(self.root)
        ext._can_trash = lambda: True
        self.assertFalse(hasattr(ext, "_approved"))
        moved = self.root.parent / "recycled.jpg"
        ext.send2trash = lambda path: Path(path).rename(moved)
        self.assertTrue(asyncio.run(ext.trash(request))["trashed"])
        self.assertFalse(pic.exists())
        self.assertEqual(moved.read_bytes(), b"fixture")
        vid = self.file("clip.mp4")
        request.query = {"kind": "video", "id": ext.library.item(self.root, vid)["media_id"], "filename": "clip.mp4", "subfolder": ""}
        moved_vid = self.root.parent / "recycled.mp4"
        ext.send2trash = lambda path: Path(path).rename(moved_vid)
        self.assertTrue(asyncio.run(ext.trash(request))["trashed"])
        self.assertFalse(vid.exists())
        self.assertEqual(moved_vid.read_bytes(), b"fixture")
        old = self.file("sub/old.png")
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root.parent)}):
            store = ext.history.Store(self.root.parent / "RemoteStudio/history", "comfyui", 8188)
            store.exchange(dict(updates=[dict(id="old", service="comfyui", state="done", finished_at=120,
                                             files=[dict(name="old.png", filename="old.png", subfolder="sub",
                                                         type="output", kind="image")])]), "fixture")
            async def body():
                return {"job_id":"old", "port":8188}
            request.json = body
            request.query = {}
            result = asyncio.run(ext.lookup_output(request))
            self.assertTrue(result["revision"])
            self.assertEqual(result["files"][0]["media_id"], ext.library.item(self.root, old)["media_id"])

    def test_stale_and_recycle(self):
        path = self.file("demo.mp4")
        key = lib.item(self.root, path)["media_id"]
        sent = []
        lib.recycle(self.root, key, sent.append)
        self.assertEqual(sent, [str(path)])
        path.write_bytes(b"changed")
        with self.assertRaises(FileNotFoundError):
            lib.recycle(self.root, key, sent.append)
        self.assertEqual(len(sent), 1)

    def test_non_video(self):
        path = self.file("a.png")
        key = lib.item(self.root, path)["media_id"]
        with self.assertRaises(ValueError):
            lib.recycle(self.root, key, self.fail)
        sent = []
        lib.recycle(self.root, key, sent.append, "image")
        self.assertEqual(sent, [str(path)])

    def test_exact_output_lookup(self):
        path = self.file("sub/clip.mp4")
        self.file("other/clip.mp4")
        result = lib.lookup_output(self.root, "clip.mp4", "sub", "video")
        self.assertEqual(result["media_id"], lib.item(self.root, path)["media_id"])
        with self.assertRaises(ValueError):
            lib.lookup_output(self.root, "clip.mp4", "sub", "video", finished_at=10)
        self.assertEqual(lib.lookup_output(self.root, "missing.png", "sub", "image"), {"state": "missing"})
        for sub in ("..", "/tmp", "sub/../other", "C:", "sub/"):
            with self.assertRaises(ValueError):
                lib.lookup_output(self.root, "clip.mp4", sub, "video")
        with self.assertRaises(ValueError):
            lib.lookup_output(self.root, "clip.mp4", "sub", "image")
        link = self.root / "link.mp4"
        link.symlink_to(path)
        with self.assertRaises(ValueError):
            lib.lookup_output(self.root, "link.mp4", "", "video")


if __name__ == "__main__":
    unittest.main()
