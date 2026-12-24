"""Hot-reloadable runtime for Remote Studio ComfyUI extension (v6)."""
import asyncio
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import time
from aiohttp import web
import folder_paths
from server import PromptServer

from . import history
from . import library
from . import updater

EXTENSION_VERSION = 6

_cache = {}
_lock = asyncio.Lock()
_audio_lock = asyncio.Lock()
_update_lock = asyncio.Lock()
_watchers = {}
_bg_tasks = []
_bg_active = False
_shell_hooks = {}
_checker = updater.ReleaseChecker()


def configure_shell(hooks):
    """Inject thin-shell callbacks (hot-reload activation, session key, versions path)."""
    global _checker
    _shell_hooks.clear()
    _shell_hooks.update(hooks or {})
    session_key = _shell_hooks.get("session_key")
    if isinstance(session_key, (bytes, bytearray)) and len(session_key) == 32:
        library.SESSION = bytes(session_key)
    checker = _shell_hooks.get("checker")
    if checker is not None:
        _checker = checker


def _shell_version():
    return int(_shell_hooks.get("shell_version", 1))


def _disk_version():
    fn = _shell_hooks.get("disk_version")
    if callable(fn):
        try:
            return int(fn())
        except Exception:
            return EXTENSION_VERSION
    return EXTENSION_VERSION


def _load_recycle():
    if os.name != "nt":
        return None
    try:
        from send2trash import send2trash as recycle
        return recycle
    except ImportError:
        pass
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


def _schedule_update_check():
    if not _bg_active or not _checker.is_stale():
        return
    for pending in list(_bg_tasks):
        if pending.get_name() == "remote-studio-update-check" and not pending.done():
            return
    task = asyncio.create_task(
        asyncio.to_thread(_checker.refresh, EXTENSION_VERSION, _shell_version(), _disk_version(), False),
        name="remote-studio-update-check",
    )
    _bg_tasks.append(task)
    task.add_done_callback(lambda t: _bg_tasks.remove(t) if t in _bg_tasks else None)


def _update_summary():
    _schedule_update_check()
    info = _checker.cached(EXTENSION_VERSION, _shell_version(), _disk_version())
    out = {
        "self_update": True,
        "shell_version": info["shell_version"],
        "disk_version": info["disk_version"],
        "restart_required": info["restart_required"],
        "remote_update_available": info["update_available"],
    }
    if info["latest_version"] is not None:
        out["latest_version"] = info["latest_version"]
    if info["latest_tag"]:
        out["latest_tag"] = info["latest_tag"]
    return out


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


async def capabilities(request):
    _check(request)
    payload = {
        "protocol": 2,
        "extension_version": EXTENSION_VERSION,
        "library": True,
        "toybox_index": True,
        "history": 1,
        "auto_history": True,
        "trash": _can_trash(),
    }
    payload.update(_update_summary())
    return web.json_response(payload, headers={"Cache-Control": "no-store"})


async def update_check(request):
    _check(request)
    force = request.query.get("force") == "1"
    info = await asyncio.to_thread(
        _checker.refresh, EXTENSION_VERSION, _shell_version(), _disk_version(), force
    )
    response = {
        "self_update": True,
        "extension_version": EXTENSION_VERSION,
        "disk_version": info["disk_version"],
        "shell_version": info["shell_version"],
        "latest_version": info["latest_version"],
        "latest_tag": info["latest_tag"],
        "update_available": info["update_available"],
        "restart_required": info["restart_required"],
        "status": info["check_status"],
        "checked_at": info["checked_at"],
    }
    return web.json_response(response, headers={"Cache-Control": "no-store"})


async def update_apply(request):
    _check(request)
    if request.content_type != "application/json":
        raise web.HTTPBadRequest(text="Invalid update request")
    if _update_lock.locked():
        return web.json_response({"error": "電腦正在更新擴充，請稍候。"}, status=409)
    activate = _shell_hooks.get("activate_version")
    versions_dir = _shell_hooks.get("versions_dir")
    package_dir = _shell_hooks.get("package_dir")
    if not callable(activate) or not versions_dir or not package_dir:
        return web.json_response({"error": "目前啟動環境未提供熱更新外殼，請重新安裝新版擴充。"}, status=501)

    async with _update_lock:
        try:
            manifest = await asyncio.to_thread(_checker.fetch_manifest, 20)
        except Exception as exc:
            return web.json_response({"error": f"無法讀取 GitHub 擴充更新清單：{exc}"}, status=502)

        target_version = manifest["extension_version"]
        disk_ver = _disk_version()
        if target_version <= EXTENSION_VERSION and target_version <= disk_ver:
            _checker._manifest = manifest
            _checker._last_ok = True
            _checker._status = "ok"
            _checker._last_checked = time.time()
            return web.json_response({
                "updated": False,
                "already_current": True,
                "reloaded": False,
                "restart_required": False,
                "extension_version": EXTENSION_VERSION,
                "latest_version": target_version,
                "tag": manifest["tag"],
                "message": f"電腦擴充已是最新版本（v{EXTENSION_VERSION}）。",
            }, headers={"Cache-Control": "no-store"})

        if target_version <= disk_ver and disk_ver > EXTENSION_VERSION:
            return web.json_response({
                "updated": False,
                "already_current": False,
                "reloaded": False,
                "restart_required": True,
                "extension_version": EXTENSION_VERSION,
                "disk_version": disk_ver,
                "latest_version": target_version,
                "tag": manifest["tag"],
                "message": f"電腦端已下載 v{disk_ver}，請在空閒時重啟 ComfyUI 使其生效。",
            }, headers={"Cache-Control": "no-store"})

        try:
            zip_bytes = await asyncio.to_thread(_checker.download_bundle, manifest, 60)
            staged_dir = await asyncio.to_thread(
                updater.extract_verified_bundle, zip_bytes, manifest, versions_dir
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            return web.json_response({"error": f"下載或驗證更新包失敗：{exc}"}, status=502)

        shell_needs_restart = manifest["shell_version"] > _shell_version()
        if shell_needs_restart:
            try:
                await asyncio.to_thread(updater.update_shell_file, package_dir, staged_dir)
                result = await activate(staged_dir, target_version, manifest, hot_reload=False)
            except Exception as exc:
                return web.json_response({"error": f"寫入更新檔案失敗，已保留原版：{exc}"}, status=500)
            return web.json_response({
                "updated": True,
                "reloaded": False,
                "restart_required": True,
                "previous_version": EXTENSION_VERSION,
                "extension_version": EXTENSION_VERSION,
                "disk_version": result.get("disk_version", target_version),
                "tag": manifest["tag"],
                "message": f"電腦擴充已更新至 v{target_version}，因包含外殼變更，請在空閒時重啟 ComfyUI 後生效。",
            }, headers={"Cache-Control": "no-store"})

        try:
            result = await activate(staged_dir, target_version, manifest, hot_reload=True)
        except Exception as exc:
            return web.json_response({"error": f"熱重載新版擴充失敗，已自動保留原版 v{EXTENSION_VERSION}：{exc}"}, status=500)

        return web.json_response({
            "updated": True,
            "reloaded": True,
            "restart_required": False,
            "previous_version": EXTENSION_VERSION,
            "extension_version": result.get("extension_version", target_version),
            "disk_version": result.get("disk_version", target_version),
            "tag": manifest["tag"],
            "message": f"電腦擴充已自動更新至 v{target_version} 並立即生效，無需重啟 ComfyUI。",
        }, headers={"Cache-Control": "no-store"})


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
    result.update(_update_summary())
    return result


def _media_id(request):
    key = request.query.get("id", "")
    if not re.fullmatch("[a-f0-9]{64}", key):
        raise web.HTTPBadRequest()
    return key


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


def _delete_toybox_job(port, job_id):
    """Ask the verified local Toybox on `port` to remove `job_id` and its exclusive output files.

    Returns removed count (0 means not in Toybox jobs.json), or None if Toybox refused/failed.
    """
    import http.client
    import json

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        payload = json.dumps({"id": job_id}).encode("utf-8")
        conn.request("POST", "/api/jobs/remove-with-video", body=payload,
                     headers={"Content-Type": "application/json", "Content-Length": str(len(payload))})
        response = conn.getresponse()
        raw = response.read(65536)
        if response.status != 200:
            return None
        data = json.loads(raw)
        return int(data.get("removed", 0)) if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def _collect_string_filenames(value, exts, out):
    if isinstance(value, dict):
        for child in value.values():
            _collect_string_filenames(child, exts, out)
    elif isinstance(value, list):
        for child in value:
            _collect_string_filenames(child, exts, out)
    elif isinstance(value, str) and value:
        name = Path(value).name
        if Path(name).suffix.lower() in exts:
            out.add(name.casefold())


def _toybox_referenced_names(port):
    """Return (job_refs, library_video_refs) from local Toybox, or (None, None) on error."""
    import http.client
    import json

    all_media = library.VIDEO | library.IMAGE | library.AUDIO | {".safetensors"}
    video_media = library.VIDEO | {".safetensors"}
    job_refs = set()
    lib_video_refs = set()
    for route, target, exts in (("/api/jobs", job_refs, all_media),
                                ("/api/library", lib_video_refs, video_media)):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", route)
            response = conn.getresponse()
            if response.status != 200:
                return None, None
            data = json.loads(response.read(16 << 20))
            _collect_string_filenames(data, exts, target)
        except (OSError, ValueError, TypeError, http.client.HTTPException):
            return None, None
        finally:
            conn.close()
    return job_refs, lib_video_refs


def _safe_output_path(root, entry):
    """Resolve a recorded output file descriptor strictly inside `root` without trusting absolute paths."""
    if not isinstance(entry, dict):
        return None
    parts = None
    filename = entry.get("filename")
    if isinstance(filename, str) and filename and entry.get("type", "output") == "output":
        subfolder = entry.get("subfolder") or ""
        if not isinstance(subfolder, str):
            return None
        parts = ([p for p in subfolder.split("/") if p] if subfolder else []) + [filename]
    else:
        rel_path = entry.get("path")
        if isinstance(rel_path, str) and rel_path.startswith("/outputs/"):
            tail = rel_path[len("/outputs/"):]
            if tail and "/" not in tail and "\\" not in tail:
                parts = [tail]
    if not parts:
        return None
    if any(not part or part.startswith(".") or part.endswith((" ", "."))
           or any(c in part for c in '/\\:\x00\r\n') for part in parts):
        return None
    try:
        if not root.is_dir() or root.parent == root or not library._ordinary(root, True) or root.resolve(strict=True) != root:
            return None
        path = root
        for index, part in enumerate(parts):
            path = path / part
            if not library._ordinary(path, directory=index < len(parts) - 1):
                return None
        if path.resolve(strict=True) != path or root not in path.parents:
            return None
    except OSError:
        return None
    if path.suffix.lower() not in (library.VIDEO | library.IMAGE | library.AUDIO):
        return None
    return path


def _remove_media_file(path):
    """Move `path` to the Windows Recycle Bin when available, otherwise unlink."""
    try:
        if _can_trash():
            send2trash(str(path))
            return
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _cleanup_deleted_jobs(store, deleted_jobs):
    """Best-effort cleanup of output files belonging to newly deleted history entries."""
    if not deleted_jobs:
        return
    if store.service == "toybox":
        roots = _toybox_roots(store.port)
        output_str = roots.get("toybox_output")
        if not output_str:
            return
        orphan_jobs = []
        for job in deleted_jobs:
            job_id = job.get("id")
            removed = _delete_toybox_job(store.port, job_id) if isinstance(job_id, str) and job_id else 0
            if removed == 0 and job.get("files"):
                orphan_jobs.append(job)
        if not orphan_jobs:
            return
        job_refs, lib_video_refs = _toybox_referenced_names(store.port)
        if job_refs is None:
            return
        keep_all = job_refs | store.referenced_filenames()
        keep_videos = keep_all | lib_video_refs
        output_root = Path(output_str)
        seen = set()
        for job in orphan_jobs:
            for entry in job.get("files") or []:
                path = _safe_output_path(output_root, entry)
                if path is None or path in seen:
                    continue
                seen.add(path)
                name_key = path.name.casefold()
                if path.suffix.lower() in library.IMAGE:
                    if name_key in keep_all:
                        continue
                elif name_key in keep_videos:
                    continue
                _remove_media_file(path)
    elif store.service == "comfyui":
        get_out = getattr(folder_paths, "get_output_directory", None)
        if not callable(get_out):
            return
        try:
            output_root = Path(get_out()).resolve()
        except OSError:
            return
        keep = store.referenced_filenames()
        seen = set()
        for job in deleted_jobs:
            for entry in job.get("files") or []:
                path = _safe_output_path(output_root, entry)
                if path is None or path in seen or path.name.casefold() in keep:
                    continue
                seen.add(path)
                _remove_media_file(path)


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
        deleted_jobs = []
        result = await asyncio.to_thread(store.exchange, body, device, deleted_jobs=deleted_jobs)
        if deleted_jobs:
            await asyncio.to_thread(_cleanup_deleted_jobs, store, deleted_jobs)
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


async def _maintenance_loop():
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "RemoteStudio" / "history"

    def maintain():
        if not root.is_dir():
            return []
        with history.locked(root):
            history.backup(root)
            return {(p.parent.name, int(p.name.split("-", 1)[0])) for p in root.glob("*/*.json")
                    if p.parent.name in ("toybox", "comfyui")
                    and re.fullmatch("[1-9][0-9]{0,4}-[a-f0-9]{64}[.]json", p.name)}

    while True:
        try:
            scopes = await asyncio.to_thread(maintain)
            for service, port in scopes:
                if service == "toybox" or port == getattr(PromptServer.instance, "port", None):
                    _watch(history.Store(root, service, port))
        except (OSError, ValueError):
            pass  # A storage error is also reported on the next phone exchange.
        await asyncio.sleep(3600)


async def _release_check_loop():
    await asyncio.sleep(1)
    while True:
        try:
            await asyncio.to_thread(_checker.refresh, EXTENSION_VERSION, _shell_version(), _disk_version(), False)
        except Exception:
            pass
        await asyncio.sleep(21600)


def start_background():
    global _bg_active
    _bg_active = True
    if not any(t.get_name() == "remote-studio-history" and not t.done() for t in _bg_tasks):
        _bg_tasks.append(asyncio.create_task(_maintenance_loop(), name="remote-studio-history"))
    if not any(t.get_name() == "remote-studio-release-loop" and not t.done() for t in _bg_tasks):
        _bg_tasks.append(asyncio.create_task(_release_check_loop(), name="remote-studio-release-loop"))


async def stop_background():
    global _bg_active
    _bg_active = False
    pending = list(_bg_tasks) + list(_watchers.values())
    _bg_tasks.clear()
    _watchers.clear()
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


_GET_ROUTES = {
    "locations": locations,
    "capabilities": capabilities,
    "media": media,
    "content": content,
    "update/check": update_check,
}

_POST_ROUTES = {
    "extract-audio": extract_audio,
    "lookup-output": lookup_output,
    "trash": trash,
    "history": history_sync,
    "update/apply": update_apply,
}


async def dispatch_get(tail, request):
    handler = _GET_ROUTES.get(tail)
    if handler is None:
        raise web.HTTPNotFound()
    return await handler(request)


async def dispatch_post(tail, request):
    handler = _POST_ROUTES.get(tail)
    if handler is None:
        raise web.HTTPNotFound()
    return await handler(request)
