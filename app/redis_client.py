"""A deliberately tiny Redis client: just enough RESP to run a few commands.

Why not the official ``redis`` package? The course repo adds no new packages
at this checkpoint, and the protocol is small enough to read in one sitting,
which is a good lesson in itself: a cache is a network service with its own
failure modes, not magic memory.

RESP (the Redis serialisation protocol) in one paragraph: a command is an
array of bulk strings, ``*<n>\\r\\n`` then ``$<len>\\r\\n<bytes>\\r\\n`` for
each argument. A reply starts with one byte that says its type:
``+`` simple string, ``-`` error, ``:`` integer, ``$`` bulk string
(``$-1`` is nil), ``*`` array.

Each thread gets its own socket (FastAPI runs sync endpoints in a thread
pool), so there is no locking and no connection pool to manage. A socket that
fails is thrown away and reopened on the next call. Timeouts are short on
purpose: a slow cache must never make the bank slow (see app/cache.py).
"""

from __future__ import annotations

import socket
import threading
from urllib.parse import urlparse


class RedisError(Exception):
    """Redis answered with an error, or could not be reached in time."""


class RedisClient:
    def __init__(self, url: str, timeout_s: float = 0.1) -> None:
        parsed = urlparse(url)  # redis://host:port/db
        if parsed.scheme != "redis":
            raise ValueError("expected a redis:// URL")
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or 6379
        self.db = int(parsed.path.lstrip("/") or 0)
        self.timeout_s = timeout_s
        self._local = threading.local()

    def execute(self, *args: str | int) -> object:
        """Send one command and return its decoded reply."""
        try:
            self._connection().sendall(_encode(args))
            return _read_reply(self._local.reader)
        except RedisError:
            self._drop()  # never reuse a socket in an unknown state
            raise
        except OSError as exc:  # refused, reset or timed out
            self._drop()
            raise RedisError(f"redis unavailable: {type(exc).__name__}") from exc

    # Convenience wrappers for the commands the bank uses.
    def ping(self) -> bool:
        return self.execute("PING") == "PONG"

    def get(self, key: str) -> str | None:
        return self.execute("GET", key)

    def set(self, key: str, value: str, ttl_s: int) -> None:
        self.execute("SET", key, value, "EX", ttl_s)

    def incr(self, key: str) -> int:
        return self.execute("INCR", key)

    def expire(self, key: str, ttl_s: int) -> None:
        self.execute("EXPIRE", key, ttl_s)

    def delete(self, *keys: str) -> int:
        return self.execute("DEL", *keys)

    def close(self) -> None:
        self._drop()

    def _connection(self) -> socket.socket:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = socket.create_connection((self.host, self.port), timeout=self.timeout_s)
            self._local.conn, self._local.reader = conn, conn.makefile("rb")
            if self.db:
                self.execute("SELECT", self.db)
        return conn

    def _drop(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                self._local.reader.close()
                conn.close()
            finally:
                self._local.conn = self._local.reader = None


class _ConnectionLost(RedisError):
    """The server closed the connection in the middle of a reply."""


def _encode(args: tuple[str | int, ...]) -> bytes:
    parts = [f"*{len(args)}\r\n".encode()]
    for arg in args:
        data = str(arg).encode()
        parts.append(b"$%d\r\n%s\r\n" % (len(data), data))
    return b"".join(parts)


def _read_line(reader) -> bytes:
    line = reader.readline()
    if not line.endswith(b"\r\n"):
        raise _ConnectionLost("connection closed")
    return line[:-2]


def _read_reply(reader) -> object:
    line = _read_line(reader)
    kind, rest = line[:1], line[1:]
    if kind == b"+":
        return rest.decode()
    if kind == b"-":
        raise RedisError(rest.decode())
    if kind == b":":
        return int(rest)
    if kind == b"$":
        length = int(rest)
        if length == -1:
            return None
        data = reader.read(length + 2)
        if len(data) != length + 2:
            raise _ConnectionLost("connection closed")
        return data[:-2].decode()
    if kind == b"*":
        count = int(rest)
        return None if count == -1 else [_read_reply(reader) for _ in range(count)]
    raise RedisError(f"unexpected reply type {kind!r}")
