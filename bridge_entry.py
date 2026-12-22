"""Desktop bridge entry point without the central dashboard."""

from serial_lan_bridge.app import MainWindow, build_parser, main

if __name__ == "__main__":
    from bridge_sync import start_if_configured

    args, _ = build_parser().parse_known_args()
    sync = start_if_configured(args.config)
    MainWindow.station_sync = sync
    try:
        raise SystemExit(main())
    finally:
        if sync:
            sync.stop.set()
