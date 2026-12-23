"""Local, bounded station snapshots. Recovery always targets a fresh directory."""

import hashlib
import json
import os
import re
import secrets
import threading
import time
import zipfile
from pathlib import Path

FILES = (
    "site.json",
    "devices.json",
    "settings.json",
    "stations.json",
    "pairing.key",
    "lan-access.key",
    "lan-manage.key",
)
NAME = re.compile(r"site-\d{8}-\d{6}-[a-f0-9]{8}\.zip")
LOCK = threading.Lock()


def inventory(root):
    folder = Path(root) / "private-backups"
    return sorted(
        [
            p
            for p in folder.glob("site-*.zip")
            if NAME.fullmatch(p.name) and p.is_file() and not p.is_symlink()
        ],
        key=lambda p: (p.stat().st_mtime_ns, p.name),
        reverse=True,
    )


def verified(path):
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        if len(names) != len(set(names)) or "manifest.json" not in names:
            raise ValueError("备份清单无效")
        names.remove("manifest.json")
        if not {"site.json", "devices.json", "pairing.key"} <= set(names) <= set(FILES):
            raise ValueError("备份缺少站点文件或包含非站点文件")
        manifest = json.loads(z.read("manifest.json"))
        if not isinstance(manifest, dict) or set(manifest) != set(names):
            raise ValueError("文件列表不符")
        content = {}
        for name in names:
            data = z.read(name)
            if hashlib.sha256(data).hexdigest() != manifest[name]:
                raise ValueError("校验失败 " + name)
            if name.endswith(".json"):
                obj = json.loads(data.decode("utf-8-sig"))
                if not isinstance(obj, list if name in ("devices.json", "stations.json") else dict):
                    raise ValueError("配置格式无效 " + name)
            if name == "pairing.key" and len(data) != 32:
                raise ValueError("配对文件异常")
            content[name] = data
        return content


def create(root, state_lock, auto=False):
    with LOCK:
        folder = Path(root) / "private-backups"
        folder.mkdir(exist_ok=True)
        if folder.is_symlink():
            raise ValueError("备份目录不可为符号链接")
        prefix = time.strftime("site-%Y%m%d-")
        if auto and any(p.name.startswith(prefix) for p in inventory(root)):
            return None
        with state_lock:
            content = {
                name: (root / name).read_bytes() for name in FILES if (root / name).is_file()
            }
        final = folder / (prefix + time.strftime("%H%M%S-") + secrets.token_hex(4) + ".zip")
        temp = final.with_suffix(".tmp")
        with temp.open("xb") as out:
            with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=2) as z:
                for name, b in content.items():
                    z.writestr(name, b)
                z.writestr(
                    "manifest.json",
                    json.dumps({k: hashlib.sha256(v).hexdigest() for k, v in content.items()}),
                )
            out.flush()
            os.fsync(out.fileno())
        try:
            verified(temp)
            temp.replace(final)
        finally:
            temp.unlink(missing_ok=True)
        for old in inventory(root)[14:]:
            old.unlink(missing_ok=True)
        return final.name


def restore(root, name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError("请选择已有备份")
    with LOCK:
        source = next(p for p in inventory(root) if p.name == name)
        content = verified(source)
        dest = root / ("restored-" + time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(4))
        dest.mkdir()
        for key, value in content.items():
            (dest / key).write_bytes(value)
        return str(dest)
