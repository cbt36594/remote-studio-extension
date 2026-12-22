"""Remote Studio output locations and optional, scoped media library."""
import asyncio
import os
from pathlib import Path
import time
from aiohttp import web
import folder_paths
from server import PromptServer

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
_cache = {}


def _toybox_roots(port):
    cached = _cache.get(port)
    if cached and time.monotonic() - cached[0] < 10:
        return cached[1]
    try:
        import psutil
    except ImportError:
        return {}
    candidates = []
    for process in psutil.process_iter(["name", "cmdline", "cwd"]):
        try:
            if "python" not in (process.info.get("name") or "").lower():
                continue
            args = process.info.get("cmdline") or []
            scripts = [x for x in args[1:] if isinstance(x, str) and Path(x).name.lower() == "server.py"]
            if len(scripts) != 1:
                continue
            cwd = Path(process.info.get("cwd") or ".")
            script = Path(scripts[0])
            if not script.is_absolute():
                script = cwd / script
            script = script.resolve()
            # Identify the Toybox data-directory contract before interpreting an environment value.
            with script.open("r", encoding="utf-8-sig") as handle:
                header = handle.read(16384)
            if not all(marker in header for marker in ("H3TOYBOX_DATA", "OUTPUTS", "LIBRARY")):
                continue
            environment = process.environ()
            if int(environment.get("H3TOYBOX_PORT") or 8190) != port:
                continue
            try:
                # psutil 5.9 exposes Process.connections; newer versions renamed it.
                read_connections = getattr(process, "net_connections", None) or process.connections
                connections = read_connections(kind="tcp")
                if not any(item.status == psutil.CONN_LISTEN and item.laddr and item.laddr.port == port for item in connections):
                    continue
            except psutil.AccessDenied:
                # Do not report a guessed directory when the listening process cannot be identified.
                continue
            data = Path(environment.get("H3TOYBOX_DATA") or script.parent)
            if not data.is_absolute():
                data = cwd / data
            data = data.resolve()
            candidates.append({"toybox_output": str(data / "outputs"), "toybox_library": str(data / "library")})
        except (OSError, ValueError, psutil.Error):
            continue
    result = candidates[0] if len(candidates) == 1 else {}
    # A process may still be starting. Never cache a failed detection.
    if result:
        _cache[port] = (time.monotonic(), result)
    return result


def _toybox_port(request):
    value = request.query.get("toybox_port", "")
    if not value:
        return None
    if not value.isdecimal() or len(value) > 5 or not 1 <= int(value) <= 65535:
        raise ValueError("Invalid Toybox port")
    # Both the listener lookup and its cache use integer port numbers.
    return int(value)


@PromptServer.instance.routes.get("/remote-studio/locations")
async def locations(request):
    roots = {
        "comfy_output": os.path.abspath(folder_paths.get_output_directory()),
        "comfy_input": os.path.abspath(folder_paths.get_input_directory()),
        "comfy_temp": os.path.abspath(folder_paths.get_temp_directory()),
    }
    include_media = request.query.get("include_media") == "1"
    if include_media:
        _check(request)
    try:
        port = _toybox_port(request)
    except ValueError:
        return web.json_response({"error": "Invalid Toybox port"}, status=400)
    if port is not None:
        roots.update(await asyncio.to_thread(_toybox_roots, port))
    response = {"protocol": 1, "roots": roots}
    if include_media and roots.get("toybox_output"):
        # Report the directory and list its contents from the same detection.
        root = _output_root(roots)
        response["media"] = await _page(request, root, indexed=True)
    return web.json_response(response, headers={"Cache-Control": "no-store"})

# Preserve the original read-only /locations contract for earlier phones.
import hashlib
import ipaddress
import re
from . import library

def _load_recycle():
    try:
        from send2trash import send2trash as recycle
        return recycle
    except ImportError:
        if os.name != "nt":
            return None
    # Use the pinned wheel supplied with the extension when ComfyUI's Python
    # environment does not already provide Send2Trash. No pip or environment changes.
    import sys
    wheel = Path(__file__).with_name("send2trash-2.2.0-py3-none-any.whl")
    if not wheel.is_file():
        return None
    sys.path.insert(0, str(wheel))
    try:
        from send2trash import send2trash as recycle
        return recycle
    except ImportError:
        return None
    finally:
        sys.path.remove(str(wheel))


send2trash = _load_recycle()

_lock = asyncio.Lock()


def _check(request):
    # The desktop Tailscale Serve proxy connects to ComfyUI on loopback.
    # Do not expose the library to browsers or a public ComfyUI listener.
    if request.headers.get("Origin") or request.headers.get("Sec-Fetch-Site"):
        raise web.HTTPForbidden()
    try:
        if not ipaddress.ip_address(request.remote).is_loopback:
            raise web.HTTPForbidden()
    except ValueError:
        raise web.HTTPForbidden()


def _can_trash():
    return os.name == "nt" and send2trash is not None


EXTENSION_VERSION = 4


_audio_lock = asyncio.Lock()


def _extract_audio(port, asset_id):
    import http.client
    import json
    import shutil
    import subprocess
    import tempfile

    root = _toybox_roots(port).get("toybox_library")
    if not root or not library._ordinary(Path(root), directory=True):
        raise ValueError("無法確認 Toybox 素材庫。")

    def local(method, route, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        try:
            conn.request(method, route, body=body, headers=headers or {})
            response = conn.getresponse()
            if response.status not in (200, 201):
                raise ValueError("Toybox 素材庫操作失敗，請重新整理。")
            return json.loads(response.read(8 << 20))
        finally:
            conn.close()

    rows = local("GET", "/api/library")
    matches = [x for x in rows if x.get("id") == asset_id and x.get("kind") == "video"]
    if len(matches) != 1:
        raise ValueError("請重新選取素材庫中的影片。")
    filename = matches[0].get("file", "")
    if not filename or Path(filename).name != filename or any(c in filename for c in "/\\:") or filename.startswith("."):
        raise ValueError("影片路徑無效。")
    source = Path(root).resolve(strict=True) / filename
    import stat
    from urllib.parse import quote
    info = source.lstat()
    if (source.suffix.lower() not in library.VIDEO or not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or info.st_nlink < 1 or source.resolve(strict=True) != source):
        raise ValueError("無法讀取影片。")
    tool = shutil.which("ffmpeg", path=os.environ.get("PATH", ""))
    if not tool:
        try:
            import imageio_ffmpeg
            tool = imageio_ffmpeg.get_ffmpeg_exe()
        except (ImportError, RuntimeError):
            raise ValueError("電腦端找不到 FFmpeg。")
    with tempfile.TemporaryDirectory() as folder:
        # Imported works can share an inode with the output. Never open a
        # multiply linked input in FFmpeg or relax the library deletion checks.
        if info.st_nlink > 1:
            source = Path(folder) / ("input" + source.suffix.lower())
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            try:
                conn.request("GET", "/library/" + quote(filename, safe=""))
                response = conn.getresponse()
                if response.status != 200 or info.st_size <= 0:
                    raise ValueError("Toybox 無法提供影片，請重新整理素材庫。")
                remaining = info.st_size
                with source.open("xb") as target:
                    while remaining:
                        chunk = response.read(min(remaining, 1 << 20))
                        if not chunk:
                            raise ValueError("Toybox 影片傳輸不完整。")
                        target.write(chunk)
                        remaining -= len(chunk)
                    if response.read(1):
                        raise ValueError("Toybox 影片大小已變更。")
            finally:
                conn.close()
        out = Path(folder) / "audio.mp3"
        result = subprocess.run([tool, "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                                 "-format_whitelist", "mov,matroska,webm,avi", "-i", str(source),
                                 "-map", "0:a:0", "-vn", "-ac", "2", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "320k",
                                 "-fs", str(256 << 20), str(out)], timeout=90, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode or not out.exists() or out.stat().st_size <= 80:
            raise ValueError("影片沒有可讀取的音軌，或格式不支援。")
        if out.stat().st_size >= (256 << 20) - 65536:
            raise ValueError("音訊過大，請選擇較短的影片。")
        with out.open("rb") as stream:
            asset = local("POST", "/api/upload", stream, {
                "Content-Type": "application/octet-stream", "Content-Length": str(out.stat().st_size),
                "X-Filename": "audio-" + os.urandom(6).hex() + ".mp3"})
        if asset.get("kind") != "audio" or not asset.get("id") or not asset.get("file"):
            raise ValueError("無法確認音訊素材，請重新整理素材庫。")
        return {key: asset.get(key) for key in ("id", "name", "file", "kind", "duration")}


@PromptServer.instance.routes.post("/remote-studio/extract-audio")
async def extract_audio(request):
    _check(request)
    try:
        port = _toybox_port(request)
        if not port or request.content_type != "application/json":
            raise ValueError("無效的音訊請求。")
        asset_id = (await request.json()).get("asset_id")
        if not isinstance(asset_id, str) or not 1 <= len(asset_id) <= 256:
            raise ValueError("無效的素材。")
        if _audio_lock.locked():
            raise ValueError("電腦正在提取音訊，請稍後重試。")
        async with _audio_lock:
            return web.json_response(await asyncio.to_thread(_extract_audio, port, asset_id))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except Exception:
        return web.json_response({"error": "無法提取音訊，請確認影片與電腦連線。"}, status=502)


@PromptServer.instance.routes.get("/remote-studio/capabilities")
async def capabilities(request):
    _check(request)
    return web.json_response({"protocol": 2, "extension_version": EXTENSION_VERSION, "library": True, "toybox_index": True, "history": 1, "auto_history": True, "trash": _can_trash()},
                             headers={"Cache-Control": "no-store"})


def _output_root(roots):
    if not roots.get("toybox_output"):
        raise web.HTTPNotFound(text="Toybox output unavailable")
    path = Path(roots["toybox_output"])
    try:
        if path.is_absolute() and path.is_dir() and path.resolve(strict=True) == path and path != path.parent:
            return path
    except (OSError, RuntimeError):
        pass
    raise web.HTTPNotFound(text="Toybox output unavailable")


async def _root(request):
    _check(request)
    try:
        port = _toybox_port(request)
    except ValueError:
        raise web.HTTPBadRequest()
    if port is not None:
        roots = await asyncio.to_thread(_toybox_roots, port)
        return _output_root(roots)
    return Path(folder_paths.get_output_directory()).resolve()


@PromptServer.instance.routes.get("/remote-studio/media")
async def media(request):
    result = await _page(request, await _root(request))
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def _page(request, root, indexed=False):
    offset = request.query.get("offset", "0")
    kind = request.query.get("kind", "")
    if not offset.isdecimal() or len(offset) > 7 or kind not in ("", "video", "image", "audio"):
        raise web.HTTPBadRequest()
    async with _lock:
        result = await asyncio.to_thread(library.page, root, int(offset), kind,
                                         indexed=indexed and int(offset) == 0)
    result["extension_version"] = EXTENSION_VERSION
    result["history"] = 1
    result["auto_history"] = True
    result["trash"] = _can_trash()
    return result


def _media_id(request):
    key = request.query.get("id", "")
    if not re.fullmatch("[a-f0-9]{64}", key):
        raise web.HTTPBadRequest()
    return key


@PromptServer.instance.routes.get("/remote-studio/content")
async def content(request):
    root = await _root(request)
    try:
        path = await asyncio.to_thread(library.resolve, root, _media_id(request))
    except FileNotFoundError:
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "no-store"})


def _approved(device, kind="video"):
    # Never pop a PC dialog for a read. Windows approval is per phone and
    # revocable by removing its grant. The secret itself is not stored here.
    import ctypes
    digest = hashlib.sha256(device.encode()).hexdigest()
    grant = Path(os.environ["LOCALAPPDATA"]) / "RemoteStudio" / "devices" / (digest if kind == "video" else "media-" + digest)
    if grant.is_file():
        return True
    label = "影片" if kind == "video" else "圖片及音訊"
    message = (f"允許這支手機將電腦輸出的{label}移至資源回收筒？\n"
               "請比對手機識別碼 " + digest[:8] + "。若非本人操作請拒絕。")
    if ctypes.windll.user32.MessageBoxW(None, message, "Remote Studio", 0x124) != 6:
        return False
    grant.parent.mkdir(parents=True, exist_ok=True)
    grant.touch()
    return True


def _saved_outputs(job_id, port):
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "RemoteStudio" / "history"
    if not isinstance(job_id, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,128}", job_id):
        raise ValueError("Invalid job ID")
    store = history.Store(root, "comfyui", int(port))
    path = store.path(job_id)
    with history.locked(root):
        import json
        doc = json.loads(path.read_bytes())
        if not store.valid_document(doc, path) or doc.get("deleted"):
            raise ValueError("Invalid saved job")
        job = doc["job"]
        if job.get("state") not in history.FINAL:
            raise ValueError("Active saved job")
        entries = job.get("files")
        finished = job.get("finished_at")
        if not isinstance(entries, list) or not entries or not isinstance(finished, (float, int)) or finished <= 0:
            raise ValueError("Saved job lacks output timing or files")
        # Reuse the recorded, service-relative output descriptors. Absolute paths are never read.
        if any(not isinstance(f, dict) or f.get("type") != "output" or
               not f.get("filename") for f in entries):
            raise ValueError("Unverified saved outputs")
        return entries, int(finished), doc["rev"]


@PromptServer.instance.routes.post("/remote-studio/lookup-output")
async def lookup_output(request):
    _check(request)
    root = Path(folder_paths.get_output_directory()).resolve()
    if request.query.get("toybox_port") or request.content_type != "application/json":
        raise web.HTTPBadRequest()
    try:
        payload = await request.json()
        revision = ""
        if "job_id" in payload:
            entries, finished_at, revision = await asyncio.to_thread(_saved_outputs, payload["job_id"], payload["port"])
        else:
            entries = payload["files"]
            finished_at = int(payload.get("finished_at", 0))
        if not isinstance(entries, list) or not 1 <= len(entries) <= 200 or finished_at < 0:
            raise ValueError("Invalid output list")
        def lookup():
            results = []
            for entry in entries:
                try:
                    item = library.lookup_output(root, entry["filename"], entry.get("subfolder", ""), entry["kind"], finished_at)
                    if revision:
                        item.update(filename=entry["filename"], subfolder=entry.get("subfolder", ""), kind=entry["kind"])
                    results.append(item)
                except (KeyError, TypeError, ValueError, OSError):
                    results.append({"state": "blocked"})
            return results
        results = await asyncio.to_thread(lookup)
    except (KeyError, TypeError, ValueError, OSError):
        raise web.HTTPBadRequest(text="無法確認電腦保存的任務或輸出檔案。")
    return web.json_response({"files": results, "revision": revision}, headers={"Cache-Control": "no-store"})


@PromptServer.instance.routes.post("/remote-studio/trash")
async def trash(request):
    root = await _root(request)
    key = _media_id(request)
    kind = request.query.get("kind", "video")
    if kind not in ("video", "image", "audio"):
        raise web.HTTPBadRequest()
    device = request.headers.get("X-Studio-Device", "")
    if not _can_trash() or not re.fullmatch("[a-f0-9]{64}", device) or request.content_type != "application/json":
        raise web.HTTPForbidden()
    if _lock.locked():
        raise web.HTTPConflict()
    async with _lock:
        try:
            path = await asyncio.to_thread(library.resolve, root, key)
            fresh = await asyncio.to_thread(library.item, root, path)
            if not fresh or fresh["kind"] != kind:
                raise web.HTTPForbidden()
            if request.query.get("filename") is not None and (
                    request.query["filename"] != fresh["filename"] or request.query.get("subfolder", "") != fresh["subfolder"]):
                raise web.HTTPForbidden()
            if not await asyncio.to_thread(_approved, device, kind):
                raise web.HTTPForbidden()
            await asyncio.to_thread(library.recycle, root, key, send2trash, kind)
            if path.exists():
                raise OSError("Recycle was not confirmed")
        except (OSError, ValueError):
            raise web.HTTPConflict(text="File unavailable or changed; refresh the list")
    return web.json_response({"trashed": True, "message": "電腦作品已移至資源回收筒。"})


# History inherits private service access. Device IDs identify record ownership.
from . import history

_watchers = {}


@PromptServer.instance.routes.post("/remote-studio/history")
async def history_sync(request):
    _check(request)
    secret = request.headers.get("X-Studio-Device", "")
    if not re.fullmatch("[a-f0-9]{64}", secret) or request.content_type != "application/json":
        raise web.HTTPForbidden()
    device = hashlib.sha256(secret.encode()).hexdigest()
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "RemoteStudio"
    try:
        body = await request.json()
        if not isinstance(body, dict) or body.get("protocol") != 1:
            raise ValueError()
        store = history.Store(root / "history", body["service"], int(body["port"]))
        # Compatibility probe for previous phone builds, without prompting.
        if body.get("probe"):
            return web.json_response(dict(protocol=1, approved=True))
        result = await asyncio.to_thread(store.exchange, body, device)
        _watch(store)
        return web.json_response(result, headers={"Cache-Control": "no-store"})
    except (ValueError, TypeError, KeyError):
        raise web.HTTPBadRequest(text="Invalid history request")
    except OSError:
        raise web.HTTPConflict(text="History storage unavailable")


def _watch(store):
    task = _watchers.get(store.prefix)
    if task is None or task.done():
        _watchers[store.prefix] = asyncio.create_task(_refresh_jobs(store))


async def _refresh_jobs(store):
    # Inspect only submitted IDs. Never enqueue, retry, export or delete media.
    import aiohttp
    while True:
        await asyncio.sleep(8)
        try:
            active = await asyncio.to_thread(store.active)
            if not active:
                return
            if store.service == "toybox":
                if not await asyncio.to_thread(_toybox_roots, store.port):
                    continue
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as session:
                    async with session.get(f"http://127.0.0.1:{store.port}/api/jobs", allow_redirects=False) as response:
                        if response.status != 200:
                            continue
                        items = {item["id"]: item for item in await response.json()}
            for doc in active:
                key = doc["id"]
                if store.service == "comfyui":
                    queue = PromptServer.instance.prompt_queue
                    items = await asyncio.to_thread(queue.get_history, prompt_id=key)
                if key in items:
                    updated = history.completed(doc["job"], items[key])
                    if updated:
                        await asyncio.to_thread(store.exchange, {"known": {key: doc["rev"]},
                                              "updates": [updated]}, doc["owner"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError, asyncio.TimeoutError, aiohttp.ClientError):
            continue


async def _history_maintenance(app):
    # Resume existing scopes after an extension restart. The same user can
    # have more than one ComfyUI runtime on this machine.
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "RemoteStudio" / "history"

    def maintain():
        if not root.is_dir():
            return []
        with history.locked(root):
            history.backup(root)
            return {(p.parent.name, int(p.name.split("-", 1)[0])) for p in root.glob("*/*.json")
                    if p.parent.name in ("toybox", "comfyui")
                    and re.fullmatch("[1-9][0-9]{0,4}-[a-f0-9]{64}[.]json", p.name)}

    async def run():
        while True:
            try:
                scopes = await asyncio.to_thread(maintain)
                for service, port in scopes:
                    if service == "toybox" or port == getattr(PromptServer.instance, "port", None):
                        _watch(history.Store(root, service, port))
            except (OSError, ValueError):
                pass  # A storage error is also reported on the next phone exchange.
            await asyncio.sleep(3600)

    task = asyncio.create_task(run())
    try:
        yield
    finally:
        tasks = [task, *_watchers.values()]
        for pending in tasks:
            pending.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


if hasattr(PromptServer.instance, "app"):
    PromptServer.instance.app.cleanup_ctx.append(_history_maintenance)
