"""Per-service job documents. Only the extension writes this directory."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time
import zipfile

_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_LOCK = threading.Lock()
FINAL = {"done", "error", "cancelled"}


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def atomic(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


@contextlib.contextmanager
def locked(root):
    with _LOCK:
        root.mkdir(parents=True, exist_ok=True)
        with (root / ".lock").open("a+b") as handle:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX)
            yield


def backup(root, stamp=None, refresh=False):
    folder = root / "backups"
    folder.mkdir(exist_ok=True)
    dest = folder / ((stamp or time.strftime("%Y-%m-%d")) + ".zip")
    if dest.exists() and not refresh:
        return
    files = [file for file in root.glob("*/*.json") if file.parent.name in ("comfyui", "toybox")]
    if not files:
        return
    tmp = dest.with_suffix(".tmp")
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as out:
            for file in files:
                out.write(file, file.relative_to(root))
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    for file in sorted(folder.glob("????-??-??.zip"))[:-30]:
        file.unlink()


def merge(old, incoming, current):
    # Stale phones may complete active jobs, never resurrect a removed record
    # or reset a finished job to queued. Preserve metadata absent on older apps.
    if not old:
        return incoming
    retry = (old.get("mp4_export") or {}).get("state") == "error" and current
    advances = incoming["state"] in FINAL and old["state"] not in FINAL
    if not advances and (not current or (old["state"] in FINAL and not retry and
                                        incoming["state"] != old["state"]) or
                         (old["state"] == "running" and incoming["state"] in ("unknown", "queued"))):
        return {**{k: v for k, v in incoming.items() if k not in
                   ("percent", "sampling", "estimated", "stage", "live_status")}, **old}
    result = {**old, **incoming}
    if not incoming.get("files") and old.get("files"):
        result["files"] = old["files"]
    if not incoming.get("created"):
        result["created"] = old.get("created", 0)
    for key in ("sampling", "percent", "estimated", "live_status"):
        if key not in incoming:
            result.pop(key, None)
    return result


class Store:
    def __init__(self, root, service, port):
        if service not in ("toybox", "comfyui") or not 1 <= port <= 65535:
            raise ValueError("invalid scope")
        self.root = Path(root)
        self.service = service
        self.port = port
        self.folder = self.root / service
        self.prefix = f"{service}:{port}:"

    def path(self, key):
        # Windows device names and case-insensitive collisions are impossible.
        return self.folder / (str(self.port) + "-" + hashlib.sha256(key.encode()).hexdigest() + ".json")

    def valid_document(self, doc, path):
        if not isinstance(doc, dict) or not isinstance(doc.get("id"), str) or not _ID.fullmatch(doc["id"]):
            return False
        if self.path(doc["id"]) != path or not isinstance(doc.get("rev"), str) or not doc["rev"]:
            return False
        if doc.get("deleted") is True:
            return "job" not in doc
        job = doc.get("job")
        return (isinstance(job, dict) and job.get("id") == doc["id"] and job.get("service") == self.service
                and job.get("state") in FINAL | {"queued", "running", "unknown"}
                and isinstance(doc.get("owner"), str))

    def index(self):
        index = self.root / "index.json"
        try:
            data = json.loads(index.read_bytes())
            if not isinstance(data, dict):
                raise ValueError()
        except (ValueError, FileNotFoundError):
            data = {}
        original = data.copy()
        broken = set()
        seen = set()
        for path in self.folder.glob(f"{self.port}-*.json"):
            stat = path.stat()
            tag = [stat.st_mtime_ns, stat.st_size]
            name = self.service + "/" + path.name
            seen.add(name)
            cached = data.get(name)
            if isinstance(cached, dict) and cached.get("tag") == tag and isinstance(cached.get("id"), str) and cached.get("rev") and self.path(cached["id"]) == path:
                continue
            try:
                doc = json.loads(path.read_bytes())
                if not self.valid_document(doc, path):
                    raise ValueError()
                data[name] = self.entry(doc, path)
            except (ValueError, TypeError, KeyError):
                broken.add(name)
                data.pop(name, None)
        for name in list(data):
            if name.startswith(f"{self.service}/{self.port}-") and name not in seen:
                del data[name]
        if data != original or not index.exists():
            atomic(index, encode(data))
        return data, broken

    @staticmethod
    def entry(doc, path):
        stat = path.stat()
        return dict(id=doc["id"], rev=doc["rev"], deleted=doc.get("deleted", False),
                    active=doc.get("job", {}).get("state") not in FINAL and "job" in doc,
                    tag=[stat.st_mtime_ns, stat.st_size])

    def exchange(self, body, owner, *, deleted_jobs=None):
        known = body.get("known", {})
        edits = body.get("updates", [])
        if not isinstance(body.get("deleted", []), list):
            raise ValueError()
        deleted = set(body.get("deleted", []))
        if not isinstance(known, dict) or not isinstance(edits, list) or len(edits) > 100:
            raise ValueError()
        updates = {}
        for job in edits:
            if not isinstance(job, dict) or job.get("state") not in FINAL | {"running","queued","unknown"}:
                raise ValueError()
            if job.get("service") != self.service or len(encode(job)) > 512*1024:
                raise ValueError()
            updates[job["id"]] = job
        if any(not isinstance(k, str) or not _ID.fullmatch(k) for k in set(known) | deleted | set(updates)):
            raise ValueError()
        with locked(self.root):
            self.folder.mkdir(exist_ok=True)
            index, broken = self.index()
            dirty = False
            # A lost response can cause the same deletion to be sent again.
            # Never replace the recovery copy with already deleted documents.
            targets = (self.service + "/" + self.path(key).name for key in deleted)
            if any(name in index and not index[name]["deleted"] for name in targets):
                backup(self.root, "before-delete", refresh=True)
                backup(self.root)
            for key in deleted | set(updates):
                path = self.path(key)
                name = self.service + "/" + path.name
                if name in broken:
                    continue
                old = json.loads(path.read_bytes()) if path.exists() else {}
                if old.get("deleted"):
                    continue
                doc = dict(id=key, rev=secrets.token_hex(16), updated=int(time.time()))
                if key in deleted:
                    doc["deleted"] = True
                    if deleted_jobs is not None:
                        old_job = old.get("job")
                        if isinstance(old_job, dict):
                            deleted_jobs.append(old_job)
                        else:
                            deleted_jobs.append({"id": key, "service": self.service, "files": []})
                else:
                    job = merge(old.get("job"), updates[key], known.get(key) == old.get("rev"))
                    if old.get("job") == job:
                        continue
                    doc.update(job=job, owner=old.get("owner", owner))
                atomic(path, encode(doc))
                index[name] = self.entry(doc, path)
                dirty = True
            if dirty:
                atomic(self.root / "index.json", encode(index))
            backup(self.root)
            changes, removed, size, more = [], [], 0, False
            for name, row in index.items():
                if not name.startswith(f"{self.service}/{self.port}-"):
                    continue
                key = row["id"]
                if row.get("deleted"):
                    if key in known or key in deleted or key in updates:
                        removed.append(key)
                elif row["rev"] != known.get(key) or key in updates:
                    if size >= 512*1024 or len(changes) >= 100:
                        more = True
                        continue
                    raw = self.path(key).read_bytes()
                    doc = json.loads(raw)
                    changes.append(dict(job=doc["job"], rev=doc["rev"], observer=doc["owner"] != owner))
                    size += len(raw)
            missing = []
            for key, revision in known.items():
                name = self.service + "/" + self.path(key).name
                if revision and name not in index and name not in broken:
                    missing.append(key)
            return dict(protocol=1, changes=changes, deleted=removed, more=more,
                        missing=missing, damaged=len(broken))

    def active(self):
        with locked(self.root):
            index, _ = self.index()
            return [json.loads(self.path(row["id"]).read_bytes()) for name, row in index.items()
                    if name.startswith(f"{self.service}/{self.port}-") and row.get("active")]

    def referenced_filenames(self):
        names = set()
        with locked(self.root):
            if not self.folder.is_dir():
                return names
            for path in self.folder.glob(f"{self.port}-*.json"):
                try:
                    doc = json.loads(path.read_bytes())
                except (OSError, ValueError):
                    continue
                if not isinstance(doc, dict) or doc.get("deleted"):
                    continue
                job = doc.get("job")
                if not isinstance(job, dict):
                    continue
                for entry in job.get("files") or []:
                    if not isinstance(entry, dict):
                        continue
                    for field in ("filename", "name", "path"):
                        val = entry.get(field)
                        if isinstance(val, str) and val:
                            names.add(Path(val).name.casefold())
        return names


def completed(job, row):
    """Take a read-only terminal snapshot even when the phone is suspended."""
    files = []
    def add(item):
        if not isinstance(item, dict):
            return
        name = item.get("filename", "")
        if not name or item.get("type", "output") != "output" or "/" in name or "\\" in name:
            return
        ext = Path(name).suffix.lower()
        kind = ("video" if ext in (".mp4", ".mov", ".webm", ".mkv", ".avi") else
                "image" if ext in (".png", ".jpeg", ".jpg", ".webp", ".gif") else
                "audio" if ext in (".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac") else "")
        if kind:
            entry = dict(name=name, kind=kind, filename=name, type="output",
                         subfolder=item.get("subfolder", ""), source="生成成果")
            if entry not in files:
                files.append(entry)

    result = job.copy()
    if job["service"] == "comfyui":
        status = row.get("status", {})
        state = "error" if status.get("status_str") == "error" else "done"
        messages = [item for item in status.get("messages", [])
                    if isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[1], dict)]
        # Explicit execution events are conclusive even before the summary updates.
        for event, _ in messages:
            if event == "execution_error":
                state = "error"
            elif event == "execution_interrupted":
                state = "cancelled"
        if state == "done" and not (status.get("completed") or status.get("status_str") == "success"):
            return None
        if state == "error":
            result["message"] = "工作流執行失敗"
        for output in row.get("outputs", {}).values():
            for field in ("images", "gifs", "videos", "video", "audio", "audios"):
                for item in output.get(field, []):
                    add(item)
        for event, detail in messages:
            if event == "execution_error" and state == "error":
                result["message"] = str(detail.get("exception_message") or "工作流執行失敗")
            if event in ("execution_start", "execution_success", "execution_error", "execution_interrupted") and detail.get("timestamp"):
                result["started_at" if event == "execution_start" else "finished_at"] = int(detail["timestamp"]) // 1000
        if result.get("started_at") and result.get("finished_at"):
            result["computer_elapsed"] = max(0, result["finished_at"] - result["started_at"])
    else:
        state = row.get("status")
        if state not in FINAL:
            return None
        if state == "error":
            result["message"] = str(row.get("error") or "生成失敗")
        add(row.get("image"))
        export = job.get("mp4_export")
        if export and state == "done":
            entry = (row.get("exports") or {}).get(export["kind"]) or {}
            name = entry.get("file", "")
            if entry.get("status") != "done" or not name.lower().endswith(".mp4") or Path(name).name != name:
                return None
            result["mp4_export"] = dict(export, state="done")
            files.append(dict(kind="video", name=name, path="/outputs/"+name, source="MP4"))
        for target, keys in (("started_at", ("started_at", "started")), ("finished_at", ("finished_at", "finished"))):
            for key in keys:
                stamp = row.get(key)
                if isinstance(stamp, (int, float)) and 0 < stamp < 32503680000000:
                    result[target] = int(stamp / 1000 if stamp > 1e12 else stamp)
                    break
        if isinstance(row.get("elapsed"), (int,float)) and row["elapsed"] >= 0:
            result["computer_elapsed"] = int(row["elapsed"])
    if not result.get("finished_at"):
        result["finished_at"] = int(time.time())
    result.update(state=state, files=files)
    result.pop("sampling", None)
    result.pop("percent", None)
    result.pop("live_status", None)
    result.pop("estimated", None)
    result["stage"] = {"done": "已完成", "error": "生成失敗", "cancelled": "已取消"}[state]
    if state == "cancelled" and job["service"] == "comfyui":
        result["stage"] = "執行已中斷"
        result["message"] = "ComfyUI 回報任務執行已中斷。"
    elif state != "error":
        result["message"] = result["stage"]
    return result
