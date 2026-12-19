"""The tiny RESP client in app/redis_client.py, against a real redis-server."""

from __future__ import annotations

import time

import pytest

from app.redis_client import RedisClient, RedisError, _encode


def test_encodes_commands_as_resp_arrays():
    assert _encode(("SET", "k", 42)) == b"*3\r\n$3\r\nSET\r\n$1\r\nk\r\n$2\r\n42\r\n"


def test_basic_commands(redis_url):
    client = RedisClient(redis_url)
    assert client.ping() is True
    assert client.get("missing") is None
    client.set("greeting", "hello world", ttl_s=60)
    assert client.get("greeting") == "hello world"
    assert client.incr("counter") == 1 and client.incr("counter") == 2
    assert client.execute("MGET", "greeting", "missing") == ["hello world", None]
    assert client.delete("greeting", "counter") == 2
    client.close()


def test_values_expire(redis_url):
    client = RedisClient(redis_url)
    client.execute("SET", "short", "lived", "PX", 50)
    assert client.get("short") == "lived"
    time.sleep(0.15)
    assert client.get("short") is None


def test_server_errors_are_raised(redis_url):
    client = RedisClient(redis_url)
    client.set("text", "not a number", ttl_s=60)
    with pytest.raises(RedisError, match="not an integer"):
        client.incr("text")
    assert client.ping() is True  # the next call simply reconnects


def test_reconnects_after_the_server_drops_the_connection(redis_url):
    client, admin = RedisClient(redis_url), RedisClient(redis_url)
    client.ping()
    client_id = client.execute("CLIENT", "ID")
    admin.execute("CLIENT", "KILL", "ID", client_id)
    with pytest.raises(RedisError):
        client.ping()  # this socket is gone; the failure is reported, not hidden
    assert client.ping() is True  # and the next call opens a new one


def test_unreachable_server_fails_fast():
    client = RedisClient("redis://127.0.0.1:1/0", timeout_s=0.1)
    started = time.monotonic()
    with pytest.raises(RedisError):
        client.ping()
    assert time.monotonic() - started < 1.0
