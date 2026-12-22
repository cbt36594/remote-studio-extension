"""Build verified GitHub Release assets (ZIP + manifest.json) from this repository."""
import argparse
import hashlib
import json
from pathlib import Path
import re
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

SOURCE_DIR = Path(__file__).resolve().parent
RELEASE_FILES = [
    "__init__.py",
    "runtime.py",
    "library.py",
    "history.py",
    "updater.py",
    "requirements.txt",
    "send2trash-2.2.0-py3-none-any.whl",
]


def _extract_int(path: Path, name: str) -> int:
    match = re.search(rf"^{name}\s*=\s*(\d+)\s*$", path.read_text(encoding="utf-8"), re.MULTILINE)
    if not match:
        raise SystemExit(f"Could not find {name} in {path}")
    return int(match.group(1))


def build_release(source_dir: Path, out_dir: Path, tag: str | None = None) -> dict:
    ext_version = _extract_int(source_dir / "runtime.py", "EXTENSION_VERSION")
    shell_version = _extract_int(source_dir / "__init__.py", "SHELL_VERSION")
    release_tag = tag or f"v{ext_version}"
    if not re.fullmatch(r"v[0-9]+(?:\.[0-9]+)*", release_tag):
        raise SystemExit(f"Invalid release tag: {release_tag}")

    out_dir.mkdir(parents=True, exist_ok=True)
    bundle_name = f"remote-studio-extension-{release_tag}.zip"
    bundle_path = out_dir / bundle_name

    file_hashes = {}
    with ZipFile(bundle_path, "w") as archive:
        for name in RELEASE_FILES:
            raw = (source_dir / name).read_bytes()
            file_hashes[name] = hashlib.sha256(raw).hexdigest()
            info = ZipInfo(name)
            info.date_time = (2026, 1, 1, 0, 0, 0)
            info.external_attr = 0o100644 << 16
            archive.writestr(info, raw, compress_type=ZIP_DEFLATED)

    manifest = {
        "protocol": 1,
        "extension_version": ext_version,
        "shell_version": shell_version,
        "tag": release_tag,
        "bundle": bundle_name,
        "bundle_sha256": hashlib.sha256(bundle_path.read_bytes()).hexdigest(),
        "files": file_hashes,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def main():
    parser = argparse.ArgumentParser(description="Package remote-studio-extension GitHub Release assets.")
    parser.add_argument("--source", type=Path, default=SOURCE_DIR)
    parser.add_argument("--out", type=Path, default=SOURCE_DIR / "dist")
    parser.add_argument("--tag", type=str, default=None)
    args = parser.parse_args()
    manifest = build_release(args.source, args.out, args.tag)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
