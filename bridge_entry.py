"""Desktop bridge entry point without the central dashboard."""

from serial_lan_bridge.app import main

if __name__ == "__main__":
    raise SystemExit(main())
