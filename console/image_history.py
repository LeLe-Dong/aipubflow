#!/usr/bin/env python3
"""跨文章图片去重登记。

同时记录来源 ID、规范化 URL、文件 SHA-256 和 dHash。精确哈希阻止同一文件，
感知哈希阻止缩放、重新编码或轻微裁剪后的同一张图再次进入另一篇文章。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import re
import time
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from PIL import Image, ImageOps

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
ROOT = Path("/root/wechat-skill")
WORK = ROOT / "work"
SLOTS = ROOT / "work-slots"
SNAPSHOTS = HERE / "runs"
CONFIG = DATA / "image-history.json"
LOCK = DATA / ".image-history.lock"
MAX_NEAR_DISTANCE = 6


def _dhash(image_bytes: bytes) -> str:
    try:
        image = Image.open(BytesIO(image_bytes))
        image = ImageOps.exif_transpose(image).convert("L").resize((17, 16))
        pixels = list(image.getdata())
        bits = []
        for y in range(16):
            row = pixels[y * 17:(y + 1) * 17]
            bits.extend(1 if row[x] > row[x + 1] else 0 for x in range(16))
        return "".join(
            format(int("".join(str(x) for x in bits[i:i + 4]), 2), "04b")
            for i in range(0, 256, 4))
    except Exception:
        return ""


def _distance(left: str, right: str) -> int:
    if not left or not right or len(left) != len(right):
        return 999
    return sum(a != b for a, b in zip(left, right))


def canonical_url(value: str) -> str:
    try:
        parsed = urlsplit(value or "")
        path = re.sub(r"!.*$", "", parsed.path)
        return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(),
                           path, "", "")).rstrip("/")
    except Exception:
        return (value or "").split("?", 1)[0].split("!", 1)[0]


def fingerprint(image_bytes: bytes) -> dict:
    return {
        "sha256": hashlib.sha256(image_bytes).hexdigest(),
        "dhash": _dhash(image_bytes),
    }


class ImageHistory:
    """跨进程全局锁定后读写；实例在进程结束前持有整轮去重锁。"""

    def __init__(self, config: Path = CONFIG, lock: Path = LOCK):
        self.config = config
        self.lock_path = lock
        self._lock_file = None
        self.data = {"version": 1, "items": []}

    def acquire(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_file = self.lock_path.open("a+")
        fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX)
        self._load()
        self._seed_existing()
        return self

    def close(self):
        if self._lock_file is not None:
            try:
                fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._lock_file.close()
            except OSError:
                pass
            self._lock_file = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *args):
        self.close()
        return False

    def _load(self):
        try:
            value = json.loads(self.config.read_text(encoding="utf-8"))
            if isinstance(value, dict) and isinstance(value.get("items"), list):
                self.data = value
        except (OSError, ValueError):
            pass

    def _add(self, row: dict):
        sha = row.get("sha256") or ""
        url_key = row.get("url_key") or ""
        source_id = row.get("source_id") or ""
        for old in self.data["items"]:
            if ((sha and old.get("sha256") == sha)
                    or (url_key and old.get("url_key") == url_key)
                    or (source_id and old.get("source_id") == source_id)):
                return False
        self.data["items"].append(row)
        return True

    def _seed_existing(self):
        if self.data.get("version", 0) >= 3:
            return
        maps = list(SLOTS.glob("slot*/*/current/image-map.json"))
        maps += list(WORK.glob("*/current/image-map.json"))
        maps += list(SNAPSHOTS.glob("*/image-map.json"))
        seen_map = set()
        for mapping_path in maps:
            if mapping_path in seen_map:
                continue
            seen_map.add(mapping_path)
            try:
                mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            job_dir = mapping_path.parent
            job = {}
            try:
                job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            for item in mapping.get("images") or []:
                file_rel = item.get("file") or ""
                path = job_dir / file_rel
                if not file_rel or not path.is_file():
                    continue
                try:
                    fp = fingerprint(path.read_bytes())
                except OSError:
                    continue
                self._add({
                    **fp,
                    "source_id": item.get("id") or "",
                    "url_key": hashlib.sha256(
                        canonical_url(item.get("full") or item.get("url") or "").encode("utf-8")
                    ).hexdigest() if (item.get("full") or item.get("url")) else "",
                    "source": item.get("source") or "",
                    "file": file_rel,
                    "account": job.get("account") or "",
                    "run_id": job.get("run_id") or "",
                    "recorded_at": "seed",
                })
        cover_dirs = list(SLOTS.glob("slot*/*/current/cover"))
        cover_dirs += list(WORK.glob("*/current/cover"))
        cover_dirs += list(SNAPSHOTS.glob("*/cover"))
        for cover_dir in cover_dirs:
            meta_path = cover_dir / "cover.json"
            if not meta_path.is_file():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            job_dir = cover_dir.parent
            try:
                job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                job = {}
            source_rel = meta.get("file") or ""
            source_path = job_dir / source_rel if source_rel else Path()
            if source_rel and source_path.is_file():
                try:
                    fp = fingerprint(source_path.read_bytes())
                except OSError:
                    fp = {}
                if fp:
                    self._add({
                        **fp,
                        "source_id": "",
                        "url_key": hashlib.sha256(
                            canonical_url(meta.get("link") or "").encode("utf-8")
                        ).hexdigest() if meta.get("link") else "",
                        "source": meta.get("source") or "cover",
                        "file": source_rel,
                        "account": job.get("account") or "",
                        "run_id": job.get("run_id") or "",
                        "kind": "cover_background",
                        "recorded_at": "seed",
                    })
        self.data["version"] = 3
        self.data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        self.save()

    def seen_candidate(self, item: dict, exclude_run_id: str = "") -> bool:
        source_id = str(item.get("id") or "")
        url = canonical_url(item.get("full") or item.get("url") or "")
        url_key = hashlib.sha256(url.encode("utf-8")).hexdigest() if url else ""
        for old in self.data["items"]:
            if exclude_run_id and old.get("run_id") == exclude_run_id:
                continue
            if source_id and old.get("source_id") == source_id:
                return True
            if url_key and old.get("url_key") == url_key:
                return True
        return False

    def seen_blob(self, image_bytes: bytes,
                  exclude_run_id: str = "") -> tuple[bool, dict]:
        fp = fingerprint(image_bytes)
        for old in self.data["items"]:
            if exclude_run_id and old.get("run_id") == exclude_run_id:
                continue
            if fp["sha256"] and fp["sha256"] == old.get("sha256"):
                return True, fp
            if _distance(fp["dhash"], old.get("dhash") or "") <= MAX_NEAR_DISTANCE:
                return True, fp
        return False, fp

    def remember(self, fp: dict, item: dict, job: dict, file_rel: str,
                 kind: str = "inline"):
        url = canonical_url(item.get("full") or item.get("url") or "")
        self._add({
            **fp,
            "source_id": str(item.get("id") or item.get("_id") or ""),
            "url_key": hashlib.sha256(url.encode("utf-8")).hexdigest() if url else "",
            "source": item.get("source") or "",
            "file": file_rel,
            "account": job.get("account") or "",
            "run_id": job.get("run_id") or "",
            "kind": kind,
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        })

    def save(self):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config.with_name(self.config.name + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        tmp.replace(self.config)
