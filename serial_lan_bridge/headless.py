"""Headless runner for the serial-to-LAN bridge."""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path

from .config import ConfigStore, default_config_path
from .models import DEVICE_KIND_SERIAL
from .runtime_logging import RuntimeFileLogger, log_path_for_config
from .service import DeviceBridge
from .tcp_relay import TcpRelayBridge


def _log(level: str, message: str) -> None:
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{timestamp} [{level}] {message}", flush=True)


def run_headless(config_path: str | Path | None = None) -> int:
    store = ConfigStore(config_path or default_config_path())
    try:
        profiles = store.load()
    except ValueError as error:
        print(error, flush=True)
        return 2
    enabled = [profile for profile in profiles if profile.enabled]
    if not enabled:
        print(f"没有已启用的设备。配置文件: {store.path}", flush=True)
        return 1

    file_logger = RuntimeFileLogger(log_path_for_config(store.path))
    bridges: list[DeviceBridge | TcpRelayBridge] = []
    stop_event = threading.Event()
    for profile in enabled:

        def on_log(level: str, message: str, name=profile.name) -> None:
            formatted = f"[{name}] {message}"
            file_logger.write(level, formatted)
            _log(level, formatted)

        bridge_class = DeviceBridge if profile.kind == DEVICE_KIND_SERIAL else TcpRelayBridge
        bridges.append(
            bridge_class(
                profile,
                on_state=lambda snapshot: None,
                on_log=on_log,
            )
        )

    def request_stop(_signum=None, _frame=None) -> None:
        stop_event.set()

    import signal

    for signal_name in ("SIGINT", "SIGTERM"):
        handler = getattr(signal, signal_name, None)
        if handler is not None:
            try:
                signal.signal(handler, request_stop)
            except (OSError, ValueError):
                pass

    try:
        for bridge in bridges:
            bridge.start()
        startup_message = f"已启动 {len(bridges)} 个设备，配置: {store.path}"
        file_logger.write("INFO", startup_message)
        _log("INFO", startup_message)
        while not stop_event.wait(0.5):
            pass
    finally:
        for bridge in bridges:
            try:
                bridge.stop()
            except Exception as error:
                _log("WARNING", f"停止设备失败: {error}")
        file_logger.write("INFO", "串口网桥已停止")
        file_logger.close()
    return 0
