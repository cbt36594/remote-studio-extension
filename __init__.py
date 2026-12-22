"""Remote Studio thin hot-reload bootstrap shell for ComfyUI."""
import asyncio
import importlib.util
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import sys
import types
from aiohttp import web
from server import PromptServer

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

SHELL_VERSION = 1
PACKAGE_DIR = Path(__file__).resolve().parent
VERSIONS_DIR = PACKAGE_DIR / "versions"
CURRENT_FILE = VERSIONS_DIR / "current.json"

_logger = logging.getLogger("remote_studio_extension")
_SESSION_KEY = secrets.token_bytes(32)
_reload_lock = asyncio.Lock()
_generation = 0
_active = None
_active_pkg = None
_active_dir = PACKAGE_DIR
_disk_version = 0
_lifecycle_running = False
_checker_override = None


def _read_current_pointer():
    if not CURRENT_FILE.is_file():
        return None
    try:
        data = json.loads(CURRENT_FILE.read_text(encoding="utf-8"))
        name = data.get("dir")
        version = data.get("version")
        if (not isinstance(name, str) or not name or "/" in name or "\\" in name
                or name.startswith(".") or type(version) is not int or version < 1):
            return None
        candidate = (VERSIONS_DIR / name).resolve()
        if candidate.parent != VERSIONS_DIR.resolve() or not (candidate / "runtime.py").is_file():
            return None
        return {"dir": name, "path": candidate, "version": version}
    except Exception:
        return None


def _write_current_pointer(dir_name, version, manifest):
    VERSIONS_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "protocol": 1,
        "dir": dir_name,
        "version": int(version),
        "tag": manifest.get("tag", ""),
        "bundle_sha256": manifest.get("bundle_sha256", ""),
    }
    tmp = VERSIONS_DIR / f".current-{secrets.token_hex(4)}.json"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CURRENT_FILE)


def _unload_package(pkg_name):
    if not pkg_name:
        return
    prefix = pkg_name + "."
    for name in [k for k in list(sys.modules) if k == pkg_name or k.startswith(prefix)]:
        sys.modules.pop(name, None)


def _load_runtime_from(directory):
    global _generation
    directory = Path(directory).resolve()
    runtime_path = directory / "runtime.py"
    if not runtime_path.is_file():
        raise FileNotFoundError(f"runtime.py not found in {directory}")
    _generation += 1
    pkg_name = f"_remote_studio_rt_{os.getpid()}_{_generation}_{secrets.token_hex(3)}"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(directory)]
    pkg.__package__ = pkg_name
    pkg.__file__ = str(directory / "__init__.py")
    sys.modules[pkg_name] = pkg
    try:
        spec = importlib.util.spec_from_file_location(f"{pkg_name}.runtime", runtime_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot create module spec for {runtime_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        for required in ("EXTENSION_VERSION", "dispatch_get", "dispatch_post", "start_background", "stop_background"):
            if not hasattr(module, required):
                raise RuntimeError(f"Runtime missing required attribute: {required}")
        if hasattr(module, "configure_shell"):
            module.configure_shell(_make_hooks())
        return pkg_name, module
    except Exception:
        _unload_package(pkg_name)
        raise


def _make_hooks():
    hooks = {
        "shell_version": SHELL_VERSION,
        "session_key": _SESSION_KEY,
        "package_dir": PACKAGE_DIR,
        "versions_dir": VERSIONS_DIR,
        "disk_version": lambda: _disk_version,
        "activate_version": _activate_version,
    }
    if _checker_override is not None:
        hooks["checker"] = _checker_override
    return hooks


async def _activate_version(staged_dir, target_version, manifest, hot_reload=True):
    global _active, _active_pkg, _active_dir, _disk_version
    staged_dir = Path(staged_dir).resolve()
    if staged_dir.parent != VERSIONS_DIR.resolve():
        raise ValueError("Invalid version directory")

    async with _reload_lock:
        previous_dir_name = _active_dir.name if _active_dir.parent == VERSIONS_DIR.resolve() else ""
        if not hot_reload:
            _write_current_pointer(staged_dir.name, target_version, manifest)
            _disk_version = max(_disk_version, int(target_version))
            return {"extension_version": _active.EXTENSION_VERSION, "disk_version": _disk_version}

        new_pkg, new_mod = _load_runtime_from(staged_dir)
        if int(new_mod.EXTENSION_VERSION) != int(target_version):
            _unload_package(new_pkg)
            shutil.rmtree(staged_dir, ignore_errors=True)
            raise ValueError(f"更新包版本不符（預期 v{target_version}，實際 v{new_mod.EXTENSION_VERSION}）。")

        old_mod = _active
        old_pkg = _active_pkg
        try:
            _write_current_pointer(staged_dir.name, target_version, manifest)
        except Exception:
            _unload_package(new_pkg)
            raise

        if old_mod is not None:
            try:
                await old_mod.stop_background()
            except Exception:
                pass

        _active = new_mod
        _active_pkg = new_pkg
        _active_dir = staged_dir
        _disk_version = max(_disk_version, int(target_version))

        if _lifecycle_running:
            try:
                _active.start_background()
            except Exception:
                pass

        _unload_package(old_pkg)
        try:
            keep = [staged_dir.name]
            if previous_dir_name:
                keep.append(previous_dir_name)
            _active.updater.prune_old_versions(VERSIONS_DIR, keep)
        except Exception:
            pass

        return {"extension_version": _active.EXTENSION_VERSION, "disk_version": _disk_version}


def _bootstrap():
    global _active, _active_pkg, _active_dir, _disk_version
    bundled_pkg, bundled_mod = _load_runtime_from(PACKAGE_DIR)
    bundled_version = int(bundled_mod.EXTENSION_VERSION)
    _active, _active_pkg, _active_dir, _disk_version = bundled_mod, bundled_pkg, PACKAGE_DIR, bundled_version

    pointer = _read_current_pointer()
    if pointer and pointer["version"] > bundled_version:
        try:
            hot_pkg, hot_mod = _load_runtime_from(pointer["path"])
            if int(hot_mod.EXTENSION_VERSION) > bundled_version:
                _unload_package(bundled_pkg)
                _active = hot_mod
                _active_pkg = hot_pkg
                _active_dir = pointer["path"]
                _disk_version = int(hot_mod.EXTENSION_VERSION)
            else:
                _unload_package(hot_pkg)
        except Exception as exc:
            _logger.warning("Remote Studio: failed to load hot-reloaded version %s, falling back to bundled v%s: %s",
                            pointer["dir"], bundled_version, exc)


def runtime():
    return _active


def _route_tail(request):
    match_info = getattr(request, "match_info", None)
    if isinstance(match_info, dict) and "tail" in match_info:
        return match_info["tail"].lstrip("/")
    if match_info is not None:
        try:
            return match_info["tail"].lstrip("/")
        except Exception:
            pass
    path = getattr(request, "path", "") or ""
    if path.startswith("/remote-studio/"):
        return path[len("/remote-studio/"):].lstrip("/")
    return ""


async def _dispatch_get(request):
    rt = _active
    if rt is None:
        raise web.HTTPServiceUnavailable()
    return await rt.dispatch_get(_route_tail(request), request)


async def _dispatch_post(request):
    rt = _active
    if rt is None:
        raise web.HTTPServiceUnavailable()
    return await rt.dispatch_post(_route_tail(request), request)


async def _lifecycle(app):
    global _lifecycle_running
    _lifecycle_running = True
    if _active is not None:
        _active.start_background()
    try:
        yield
    finally:
        _lifecycle_running = False
        if _active is not None:
            await _active.stop_background()


_bootstrap()

if getattr(PromptServer.instance, "_remote_studio_routes_registered", False):
    _logger.warning("Remote Studio: extension already loaded from %s; skipping duplicate registration from %s.",
                    getattr(PromptServer.instance, "_remote_studio_source", "unknown"), PACKAGE_DIR)
else:
    PromptServer.instance._remote_studio_routes_registered = True
    PromptServer.instance._remote_studio_source = str(PACKAGE_DIR)
    PromptServer.instance.routes.get("/remote-studio/{tail:.*}")(_dispatch_get)
    PromptServer.instance.routes.post("/remote-studio/{tail:.*}")(_dispatch_post)
    if hasattr(PromptServer.instance, "app") and hasattr(PromptServer.instance.app, "cleanup_ctx"):
        PromptServer.instance.app.cleanup_ctx.append(_lifecycle)
