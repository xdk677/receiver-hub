"""Windowed entry point with visible configuration errors on Windows."""

import ctypes

if __name__ == "__main__":
    try:
        import hub

        hub.main()
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError) as exc:
        ctypes.windll.user32.MessageBoxW(
            None, f"启动失败，请检查配置和目录权限。\n{exc}", "ReceiverHub", 0x10
        )
        raise SystemExit(1)
