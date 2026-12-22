"""Data models for serial-to-LAN bridge profiles."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

DEFAULT_BAUD_RATES: tuple[int, ...] = (
    9600,
    19200,
    38400,
    57600,
    115200,
    230400,
    460800,
    921600,
)
DEVICE_KIND_SERIAL = "serial"
DEVICE_KIND_TCP = "tcp"
DEVICE_KINDS = (DEVICE_KIND_SERIAL, DEVICE_KIND_TCP)


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise ValueError(f"无效的布尔值: {value!r}")


@dataclass(frozen=True)
class DeviceProfile:
    """One persistent serial-to-TCP mapping."""

    id: str
    name: str
    serial_port: str
    baudrate: int
    kind: str = DEVICE_KIND_SERIAL
    remote_host: str = ""
    remote_port: int = 0
    bind_host: str = "0.0.0.0"
    tcp_port: int = 4200
    enabled: bool = True
    auto_baud: bool = True
    auto_query: bool = True
    baud_candidates: tuple[int, ...] = DEFAULT_BAUD_RATES

    def validate(self) -> None:
        if not self.id.strip():
            raise ValueError("设备 ID 不能为空")
        if not self.name.strip():
            raise ValueError("设备名称不能为空")
        if self.kind not in DEVICE_KINDS:
            raise ValueError(f"不支持的设备类型: {self.kind}")
        if self.kind == DEVICE_KIND_SERIAL:
            if not self.serial_port.strip():
                raise ValueError("串口不能为空")
            if not 1 <= int(self.baudrate) <= 20_000_000:
                raise ValueError("波特率必须在 1 到 20000000 之间")
            if not self.baud_candidates:
                raise ValueError("自动波特率候选列表不能为空")
            for baud in self.baud_candidates:
                if not 1 <= int(baud) <= 20_000_000:
                    raise ValueError(f"无效的候选波特率: {baud}")
        else:
            if not self.remote_host.strip():
                raise ValueError("上游网口地址不能为空")
            if not 1 <= int(self.remote_port) <= 65535:
                raise ValueError("上游网口端口必须在 1 到 65535 之间")
        if not self.bind_host.strip():
            raise ValueError("监听地址不能为空")
        if not 1 <= int(self.tcp_port) <= 65535:
            raise ValueError("TCP 端口必须在 1 到 65535 之间")

    @property
    def effective_candidates(self) -> tuple[int, ...]:
        """Return the configured baud first, followed by unique candidates."""
        if self.kind != DEVICE_KIND_SERIAL:
            return ()
        result: list[int] = []
        for baud in (self.baudrate, *self.baud_candidates):
            value = int(baud)
            if value > 0 and value not in result:
                result.append(value)
        return tuple(result)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "serial_port": self.serial_port,
            "baudrate": self.baudrate,
            "kind": self.kind,
            "remote_host": self.remote_host,
            "remote_port": self.remote_port,
            "bind_host": self.bind_host,
            "tcp_port": self.tcp_port,
            "enabled": self.enabled,
            "auto_baud": self.auto_baud,
            "auto_query": self.auto_query,
            "baud_candidates": list(self.baud_candidates),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DeviceProfile":
        try:
            candidates_raw = data.get("baud_candidates", DEFAULT_BAUD_RATES)
            kind = str(data.get("kind", DEVICE_KIND_SERIAL)).strip().lower()
            if isinstance(candidates_raw, str):
                candidates = tuple(
                    int(item.strip())
                    for item in candidates_raw.replace("，", ",").split(",")
                    if item.strip()
                )
            elif isinstance(candidates_raw, list):
                candidates = tuple(int(item) for item in candidates_raw)
            else:
                raise ValueError("baud_candidates 必须是数组")
            profile = cls(
                id=str(data.get("id", "")).strip(),
                name=str(data.get("name", "")).strip(),
                serial_port=str(data.get("serial_port", "")).strip(),
                baudrate=int(
                    data.get(
                        "baudrate",
                        0 if kind == DEVICE_KIND_TCP else 115200,
                    )
                ),
                kind=kind,
                remote_host=str(data.get("remote_host", "")).strip(),
                remote_port=int(data.get("remote_port", 0)),
                bind_host=str(data.get("bind_host", "0.0.0.0")).strip(),
                tcp_port=int(data.get("tcp_port", 4200)),
                enabled=_as_bool(data.get("enabled"), True),
                auto_baud=_as_bool(data.get("auto_baud"), True),
                auto_query=_as_bool(data.get("auto_query"), kind == DEVICE_KIND_SERIAL),
                baud_candidates=candidates,
            )
        except (TypeError, ValueError) as error:
            raise ValueError(f"设备配置字段格式错误: {error}") from error
        profile.validate()
        return profile
