"""Atomic JSON persistence for bridge profiles."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .models import DeviceProfile

APP_DIR_NAME = "ByNavSerialLanBridge"


def default_config_path() -> Path:
    """Return the per-user configuration file location."""
    base = os.environ.get("APPDATA")
    if base:
        return Path(base) / APP_DIR_NAME / "devices.json"
    return Path.home() / ".config" / "serial-lan-bridge" / "devices.json"


class ConfigStore:
    """Load and save device profiles without exposing partially written JSON."""

    def __init__(self, path: str | os.PathLike[str] | None = None):
        self.path = Path(path) if path is not None else default_config_path()

    def load(self) -> list[DeviceProfile]:
        if not self.path.exists():
            return []
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(f"无法读取配置文件 {self.path}: {error}") from error
        raw_devices = payload.get("devices", []) if isinstance(payload, dict) else payload
        if not isinstance(raw_devices, list):
            raise ValueError("配置文件中的 devices 必须是数组")
        profiles: list[DeviceProfile] = []
        seen_ids: set[str] = set()
        for index, raw in enumerate(raw_devices):
            if not isinstance(raw, dict):
                raise ValueError(f"第 {index + 1} 个设备配置不是对象")
            profile = DeviceProfile.from_dict(raw)
            if profile.id in seen_ids:
                raise ValueError(f"设备 ID 重复: {profile.id}")
            seen_ids.add(profile.id)
            profiles.append(profile)
        return profiles

    def save(self, profiles: list[DeviceProfile]) -> None:
        for profile in profiles:
            profile.validate()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "devices": [profile.to_dict() for profile in profiles],
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        file_descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            dir=str(self.path.parent),
        )
        try:
            with os.fdopen(file_descriptor, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_name, self.path)
        except BaseException:
            try:
                os.unlink(temporary_name)
            except OSError:
                pass
            raise
