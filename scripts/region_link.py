"""A simulated network link between two regions (V7, Part 26).

Both "regions" run on this one machine, so the network between them is a
small TCP relay that we control. The standby in West streams the primary's
write-ahead log through it:

    West (standby) --> RegionLink (latency, can be cut) --> East (primary)

* ``latency_ms`` delays every chunk of bytes in each direction, as distance
  does (illustrative: about 15 ms one way is two US regions a few hundred
  miles apart; coast to coast is about 30 ms).
* ``cut()`` is a network partition: open connections are dropped, bytes in
  flight are lost, new connections are refused until ``heal()``.

In process (tests and demos): ``RegionLink(listen, target, latency_ms).start()``.
As its own process (for scripts/two_regions.py):

    python3 -m scripts.region_link --listen 54343 --target 54341 --latency-ms 15
"""

from __future__ import annotations

import argparse
import collections
import signal
import socket
import threading
import time


class RegionLink:
    def __init__(self, listen_port: int, target_port: int, latency_ms: float = 0.0,
                 host: str = "127.0.0.1") -> None:
        self.listen_port, self.target_port, self.host = listen_port, target_port, host
        self.latency_s = latency_ms / 1000
        self._cut = False
        self._closed = threading.Event()
        self._sockets: set[socket.socket] = set()
        self._lock = threading.Lock()
        self._server: socket.socket | None = None

    def start(self) -> "RegionLink":
        server = socket.socket()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((self.host, self.listen_port))
        server.listen(16)
        self._server = server
        threading.Thread(target=self._accept_loop, daemon=True, name="region-link").start()
        return self

    def cut(self) -> None:
        """Partition: drop every connection and everything in flight."""
        with self._lock:
            self._cut = True
            for sock in list(self._sockets):
                _close(sock)
            self._sockets.clear()

    def heal(self) -> None:
        with self._lock:
            self._cut = False

    @property
    def is_cut(self) -> bool:
        return self._cut

    def close(self) -> None:
        self._closed.set()
        self.cut()
        if self._server is not None:
            _close(self._server)

    # ------------------------------------------------------------ relaying

    def _accept_loop(self) -> None:
        while not self._closed.is_set():
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            if self._cut:
                _close(client)  # the other region is unreachable
                continue
            try:
                upstream = socket.create_connection((self.host, self.target_port), timeout=2)
                upstream.settimeout(None)
            except OSError:
                _close(client)
                continue
            for sock in (client, upstream):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._lock:
                self._sockets |= {client, upstream}
            self._pump(client, upstream)
            self._pump(upstream, client)

    def _pump(self, source: socket.socket, sink: socket.socket) -> None:
        """Copy source -> sink, each chunk delivered latency_s after it was read."""
        queue: collections.deque[tuple[float, bytes]] = collections.deque()
        ready = threading.Condition()

        def read() -> None:
            while True:
                try:
                    data = source.recv(65536)
                except OSError:
                    data = b""
                with ready:
                    queue.append((time.monotonic() + self.latency_s, data))
                    ready.notify()
                if not data:
                    return

        def write() -> None:
            while True:
                with ready:
                    while not queue:
                        ready.wait()
                    due, data = queue[0]
                    queue.popleft()
                delay = due - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                if not data or self._cut:
                    _close(sink)
                    _close(source)
                    return
                try:
                    sink.sendall(data)
                except OSError:
                    _close(source)
                    return

        threading.Thread(target=read, daemon=True).start()
        threading.Thread(target=write, daemon=True).start()


def _close(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--listen", type=int, required=True)
    parser.add_argument("--target", type=int, required=True)
    parser.add_argument("--latency-ms", type=float, default=0.0)
    args = parser.parse_args()
    link = RegionLink(args.listen, args.target, args.latency_ms).start()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    stop.wait()
    link.close()


if __name__ == "__main__":
    main()
