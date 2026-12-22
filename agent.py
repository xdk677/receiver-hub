"""Remote read-only bridge occupancy collector."""

import hmac
import socket
import threading
import time

from deployment import CENTRAL, KEY_FILE, REMOTE
from occupancy import POLL_ADDRESS, encode, report, send_report, tcp_rows

last_poll = 0.0


def listen(key):
    global last_poll
    with socket.socket() as server:
        try:
            server.bind(POLL_ADDRESS)
            server.listen(4)
        except OSError as error:
            print("TCP fallback unavailable:", error)
            return
        while True:
            peer, addr = server.accept()
            with peer:
                if addr[0] != CENTRAL[0]:
                    continue
                try:
                    peer.settimeout(1)
                    if send_report(peer, key, report(list(tcp_rows()))):
                        last_poll = time.monotonic()
                except OSError:
                    continue


def main():
    if not REMOTE or not KEY_FILE.is_file() or KEY_FILE.stat().st_size != 32:
        input(
            "Copy the configured site.json and pairing.key from ReceiverHub first. Enter to exit."
        )
        return
    key = KEY_FILE.read_bytes()
    print(f"RackAgent | {REMOTE} -> {CENTRAL[0]} UDP 18748 | TCP fallback 18749")
    print("Keep this window open. Ctrl+C to exit.")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        try:
            udp.bind((REMOTE, 0))
            udp.connect(CENTRAL)
        except OSError:
            input(f"Run on {REMOTE}. Press Enter to exit.")
            return
        threading.Thread(target=listen, args=(key,), daemon=True).start()
        udp.settimeout(0.8)
        while True:
            started = time.monotonic()
            try:
                ports = report(list(tcp_rows()))
                packet = encode(ports, key)
                udp.send(packet)
                confirmed = hmac.compare_digest(
                    udp.recv(128), hmac.digest(key, b"ack" + packet, "sha256")
                )
            except OSError:
                confirmed = False
            status = (
                "UDP OK"
                if confirmed
                else ("TCP OK" if time.monotonic() - last_poll < 7 else "NO ACK")
            )
            print("\r" + time.strftime("%H:%M:%S") + "   " + status.ljust(12), end="", flush=True)
            time.sleep(max(0.1, 2 - time.monotonic() + started))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
