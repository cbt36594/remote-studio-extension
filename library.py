"""Only completed media below the two output roots. No user supplied paths."""
import base64
import hashlib
import io
import os
from pathlib import Path
import secrets
import stat
import time

SESSION = secrets.token_bytes(32)
VIDEO = {".mp4", ".mov", ".webm", ".mkv", ".avi"}
IMAGE = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
AUDIO = {".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac"}


def _ordinary(path, directory=False):
    info = path.lstat()
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    return stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def item(root, path):
    relative = path.relative_to(root)
    current = root
    for name in relative.parts:
        if name.startswith(".") or any(c in name for c in "\\:\x00\r\n"):
            return
        current /= name
        if not _ordinary(current, current != path):
            return
    if not relative.parts or path.resolve(strict=True) != path:
        return
    suffix = path.suffix.lower()
    kind = "video" if suffix in VIDEO else "image" if suffix in IMAGE else "audio" if suffix in AUDIO else None
    if not kind:
        return
    st = path.stat()
    if not st.st_size or st.st_mtime > time.time() - 5:
        return
    signature = repr((str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))
    key = hashlib.blake2s(signature.encode(), key=SESSION).hexdigest()
    return dict(media_id=key, name=path.name, filename=path.name, type="output",
                subfolder="" if path.parent == root else relative.parent.as_posix(),
                computer_path=str(path), kind=kind, size=st.st_size,
                modified=int(st.st_mtime), source="電腦輸出")


def scan(root):
    if not root.is_dir() or root.parent == root:
        return
    for directory, folders, files in os.walk(root, followlinks=False):
        base = Path(directory)
        safe = []
        for name in folders:
            try:
                if not name.startswith(".") and _ordinary(base / name, True):
                    safe.append(name)
            except OSError:
                pass
        folders[:] = safe
        for file in files:
            try:
                entry = item(root, base / file)
                if entry:
                    yield entry
            except (OSError, RuntimeError, ValueError):
                continue


def thumbnail(entry):
    try:
        from PIL import Image
        if entry["kind"] == "video":
            import av
            with av.open(entry["computer_path"], options={"protocol_whitelist": "file"}) as video:
                stream = video.streams.video[0]
                entry.update(width=stream.width, height=stream.height,
                             seconds=round((video.duration or 0) / av.time_base, 1))
                image = next(video.decode(video=0)).to_image()
        elif entry["kind"] == "image":
            image = Image.open(entry["computer_path"])
        else:
            return
        with image:
            image.thumbnail((256, 144))
            buffer = io.BytesIO()
            image.convert("RGB").save(buffer, format="JPEG", quality=75)
            entry["preview"] = base64.b64encode(buffer.getvalue()).decode()
    except Exception:
        # Unsupported codec or optional decoder unavailable. Keep the media row.
        pass


def page(root, offset, kind, previews=True, indexed=False):
    rows = sorted((x for x in scan(root) if not kind or x["kind"] == kind),
                  key=lambda x: (-x["modified"], x["computer_path"]))
    result = rows[offset:offset + 12]
    if previews:
        for x in result:
            thumbnail(x)
    page_data = {"files": result, "total": len(rows), "has_more": offset + len(result) < len(rows)}
    if indexed:
        # Fixed-size fingerprints for matching native tasks across all pages.
        # Keep within the mobile JSON limit even for large output directories.
        page_data["output_keys"] = [
            hashlib.sha256("/".join(filter(None, (row["subfolder"], row["filename"]))).encode()).hexdigest()
            for row in rows[:40000]
        ]
    return page_data


def resolve(root, key):
    for entry in scan(root):
        if secrets.compare_digest(entry["media_id"], key):
            return Path(entry["computer_path"])
    raise FileNotFoundError("Media changed or missing")


def recycle(root, key, send, kind="video"):
    path = resolve(root, key)
    fresh = item(root, path)
    if not fresh or fresh["kind"] != kind or fresh["media_id"] != key:
        raise ValueError("Only unchanged output media of the selected kind may be recycled")
    send(str(path))

def lookup_output(root, filename, subfolder, kind, finished_at=0):
    """Resolve exact native output descriptors to fresh media IDs; never accept absolute paths."""
    if kind not in ("image", "video", "audio") or not isinstance(filename, str) or not isinstance(subfolder, str):
        raise ValueError("Invalid output descriptor")
    parts = (subfolder.split("/") if subfolder else []) + [filename]
    if any(not part or part.startswith(".") or part.endswith((" ", ".")) or
           any(c in part for c in '/\\:\x00\r\n') for part in parts):
        raise ValueError("Invalid output name")
    if not root.is_dir() or root.parent == root or not _ordinary(root, True) or root.resolve(strict=True) != root:
        raise ValueError("Unverified output root")
    path = root
    for index, part in enumerate(parts):
        path = path / part
        try:
            if not _ordinary(path, directory=index < len(parts)-1):
                raise ValueError("Output is not an ordinary file or directory")
        except FileNotFoundError:
            return {"state": "missing"}
    fresh = item(root, path)
    if not fresh or fresh["kind"] != kind:
        raise ValueError("Output not stable or media kind does not match")
    if finished_at and fresh["modified"] > finished_at + 1:
        raise ValueError("Output was modified after the recorded generation")
    return {"state": "found", "media_id": fresh["media_id"], "kind": fresh["kind"]}
