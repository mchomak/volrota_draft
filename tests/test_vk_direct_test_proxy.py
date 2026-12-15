import socket

import pytest

from scripts import vk_direct_test_proxy as proxy
from scripts import vk_ssh_bridge


def exchange(port, request):
    with socket.create_connection(("127.0.0.1", port), timeout=1) as sock:
        sock.settimeout(1)
        sock.sendall(request)
        result = bytearray()
        while True:
            try:
                part = sock.recv(4096)
            except (ConnectionResetError, socket.timeout):
                break
            if not part:
                break
            result.extend(part)
        return bytes(result)


def test_starts_only_on_loopback_and_stop_closes_listener():
    handle = proxy.start("synthetic-test-token", 0)
    port = handle.port
    try:
        assert handle._server.server_address[0] == "127.0.0.1"
        response = exchange(port, b"GET / HTTP/1.1\r\nHost: evil.example\r\n\r\n")
        assert b"400 Bad Request" in response
        assert b"synthetic-test-token" not in response
    finally:
        handle.stop()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=0.2)


def test_allows_only_local_host_header_and_read_methods(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("network backend must not be used by this test")
    monkeypatch.setattr(proxy._DirectTransport, "open_channel", forbidden)
    handle = proxy.start("synthetic-test-token", 0)
    try:
        response = exchange(handle.port,
                            f"POST /wall.delete HTTP/1.1\r\nHost: 127.0.0.1:{handle.port}\r\n"
                            "Content-Length: 0\r\n\r\n".encode("ascii"))
        assert b"404 Not Found" in response
        assert b"synthetic-test-token" not in response
    finally:
        handle.stop()


def test_backend_rejects_any_non_vk_destination(monkeypatch):
    called = []
    monkeypatch.setattr(proxy.socket, "create_connection", lambda *a, **k: called.append(a))
    with pytest.raises(ValueError):
        proxy._DirectTransport.open_channel("direct-tcpip", ("example.com", 443), ("127.0.0.1", 0))
    with pytest.raises(ValueError):
        proxy._DirectTransport.open_channel("direct-tcpip", ("api.vk.com", 80), ("127.0.0.1", 0))
    assert called == []


@pytest.mark.parametrize("token,port", [("", 8899), ("x", -1), ("x", 65536), ("x", True)])
def test_rejects_invalid_start_arguments(token, port):
    with pytest.raises(ValueError):
        proxy.start(token, port)
