from __future__ import annotations

import difflib
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from pypinyin import lazy_pinyin

KNOWN_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}


def atomic_write_json(path: Path, data: Any) -> None:
    """原子写入 JSON，避免并发或中断损坏索引。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


def sha256_file(path: Path) -> str:
    """计算文件 SHA-256，用于群相册去重（一张图片只传一次）。"""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def strip_known_ext(name: str) -> str:
    """若误输入常见图片后缀，则自动剥离。"""
    if Path(name).suffix.lower() in KNOWN_IMAGE_EXTS:
        return Path(name).stem.strip()
    return name


def is_valid_name(name: str) -> bool:
    """阻止路径分隔符等危险字符。"""
    if not name or "\x00" in name:
        return False
    if "/" in name or "\\" in name or name in {".", ".."} or ".." in name:
        return False
    return True


class ImageStore:
    """管理各群的本地图片索引（index.json）与群相册元数据（album_meta.json）。"""

    def __init__(self, data_dir: Path) -> None:
        self.images_dir = data_dir / "images"
        self.images_dir.mkdir(parents=True, exist_ok=True)

    def get_group_dir(self, group_id: str) -> Path:
        path = self.images_dir / str(group_id)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def load_index(self, group_dir: Path) -> dict[str, str]:
        index_path = group_dir / "index.json"
        if not index_path.exists():
            return {}
        return json.loads(index_path.read_text(encoding="utf-8"))

    def save_index(self, group_dir: Path, data: dict[str, str]) -> None:
        atomic_write_json(group_dir / "index.json", data)

    def load_album_meta(self, group_dir: Path) -> dict[str, Any]:
        meta_path = group_dir / "album_meta.json"
        default: dict[str, Any] = {"album_id": "", "album_name": "", "uploaded_hashes": {}}
        if not meta_path.exists():
            return default
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default
        data.setdefault("album_id", "")
        data.setdefault("album_name", "")
        if not isinstance(data.get("uploaded_hashes"), dict):
            data["uploaded_hashes"] = {}
        return data

    def save_album_meta(self, group_dir: Path, data: dict[str, Any]) -> None:
        atomic_write_json(group_dir / "album_meta.json", data)

    def list_names(self, group_dir: Path) -> list[str]:
        def _pinyin_key(name: str) -> str:
            return "".join(lazy_pinyin(name))

        return sorted(self.load_index(group_dir).keys(), key=_pinyin_key)

    def get_image_path(self, group_dir: Path, name: str) -> Path | None:
        index = self.load_index(group_dir)
        filename = index.get(name)
        if not filename:
            return None
        return group_dir / filename

    def fuzzy_find(self, group_dir: Path, keyword: str) -> tuple[Path | None, str | None]:
        names = self.list_names(group_dir)
        if not names:
            return None, None
        matches = difflib.get_close_matches(keyword, names, n=1, cutoff=0.3)
        if not matches:
            return None, None
        name = matches[0]
        return self.get_image_path(group_dir, name), name
