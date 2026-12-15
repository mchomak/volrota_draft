import threading
from urllib.parse import parse_qs

import pytest

from scripts import vk_ssh_bridge as bridge


class Channel:
    def __init__(self, request):
        self.input = bytearray(request)
        self.output = bytearray()
        self.closed = False

    def settimeout(self, _): pass
    def recv(self, size):
        value = bytes(self.input[:size])
        del self.input[:size]
        return value
    def sendall(self, value): self.output.extend(value)
    def close(self): self.closed = True


class Transport:
    def __init__(self): self.handler = None; self.cancelled = None; self.channels = []
    def is_active(self): return True
    def request_port_forward(self, host, port, handler):
        assert (host, port) == ("127.0.0.1", 8899)
        self.handler = handler
    def cancel_port_forward(self, host, port): self.cancelled = (host, port)
    def open_channel(self, kind, destination, origin, timeout):
        assert (kind, destination, origin, timeout) == ("direct-tcpip", ("api.vk.com", 443), ("127.0.0.1", 0), 20)
        channel, peer = __import__("socket").socketpair()
        self.channels.append((channel, peer))
        return channel


class TLS:
    def __init__(self, sock): self.sock = sock
    def __enter__(self): return self
    def __exit__(self, *args): self.sock.close(); return False
    def sendall(self, data): self.sock.sendall(data)


class TLSContext:
    def __init__(self): self.server_name = None
    def wrap_socket(self, sock, server_hostname):
        self.server_name = server_hostname
        return TLS(sock)


class HTTPResponse:
    def __init__(self, sock): self.sock = sock
    def begin(self): self.status = 200
    def read(self, size): return b'{"response":{"items":[]}}'


def wait_done(channel):
    # Worker closes after writing its complete HTTP response.
    import time
    deadline = time.monotonic() + 2
    while not channel.closed and time.monotonic() < deadline:
        time.sleep(0.005)


def read_http_request(sock):
    sock.settimeout(2)
    received = bytearray()
    while b"\r\n\r\n" not in received:
        part = sock.recv(4096)
        if not part:
            break
        received.extend(part)
    if b"\r\n\r\n" not in received:
        return bytes(received)
    head, body = bytes(received).split(b"\r\n\r\n", 1)
    length = next(int(line.split(b":", 1)[1]) for line in head.split(b"\r\n")
                  if line.lower().startswith(b"content-length:"))
    while len(body) < length:
        part = sock.recv(min(4096, length - len(body)))
        if not part:
            break
        body += part
    return head + b"\r\n\r\n" + body


def invoke(request, monkeypatch, allow_details=False, allow_batch=False):
    t = Transport()
    context = TLSContext()
    monkeypatch.setattr(bridge.ssl, "create_default_context", lambda: context)
    monkeypatch.setattr(bridge.http.client, "HTTPResponse", HTTPResponse)
    handle = bridge.start(type("Client", (), {"get_transport": lambda self: t})(), "TOKEN-SECRET",
                          allow_details=allow_details, allow_batch=allow_batch)
    incoming = Channel(request)
    t.handler(incoming, ("127.0.0.1", 0), ("127.0.0.1", 8899))
    wait_done(incoming)
    return t, context, handle, incoming


def request(path="/wall.get", body=b"owner_id=-158520732&count=100&offset=0&filter=owner&v=5.199"):
    return (b"POST " + path.encode() + b" HTTP/1.1\r\nHost: localhost\r\nContent-Length: " +
            str(len(body)).encode() + b"\r\n\r\n" + body)


def test_wall_get_uses_tls_over_ssh_and_keeps_token_out_of_client_response(monkeypatch):
    t, context, handle, incoming = invoke(request(), monkeypatch)
    try:
        assert context.server_name == "api.vk.com"
        upstream, peer = t.channels[0]
        import select
        assert select.select([peer], [], [], 1)[0]
        wire_request = read_http_request(peer)
        assert wire_request.startswith(b"POST /method/wall.get HTTP/1.1")
        payload = parse_qs(wire_request.split(b"\r\n\r\n", 1)[1].decode())
        assert payload["access_token"] == ["TOKEN-SECRET"]
        assert payload["owner_id"] == ["-158520732"]
        assert payload["extended"] == ["0"]
        assert payload["v"] == ["5.199"]
        assert b"TOKEN-SECRET" not in incoming.output
        assert b'{"response":{"items":[]}}' in incoming.output
    finally:
        handle.stop()
        for upstream, peer in t.channels:
            upstream.close()
            peer.close()
    assert t.cancelled == ("127.0.0.1", 8899)


@pytest.mark.parametrize("path", ["/method/wall.get", "/video.get", "/wall.get?x=y"])
def test_rejects_non_exact_path_without_opening_upstream(path, monkeypatch):
    t, _, handle, incoming = invoke(request(path), monkeypatch)
    try:
        assert not t.channels
        assert b"404 Not Found" in incoming.output
    finally:
        handle.stop()


def test_rejects_unrecognized_parameter_without_opening_upstream(monkeypatch):
    t, _, handle, incoming = invoke(request(body=b"owner_id=1&access_token=attacker"), monkeypatch)
    try:
        assert not t.channels
        assert b"400 Bad Request" in incoming.output
    finally:
        handle.stop()


@pytest.mark.parametrize("body", [
    b"owner_id=1&count=10&offset=0&filter=owner&v=5.199",
    b"owner_id=-158520732&count=101&offset=0&filter=owner&v=5.199",
    b"owner_id=-158520732&count=10&offset=-1&filter=owner&v=5.199",
    b"owner_id=-158520732&count=10&offset=1000001&filter=owner&v=5.199",
    b"owner_id=-158520732&count=x&offset=0&filter=owner&v=5.199",
    b"owner_id=-158520732&count=10&offset=0&filter=all&v=5.199",
    b"owner_id=-158520732&count=10&offset=0&filter=owner&v=5.200",
    b"owner_id=-158520732&count=10&offset=0&filter=owner&extended=1&v=5.199",
])
def test_rejects_invalid_wall_get_scope_without_upstream(body, monkeypatch):
    t, _, handle, incoming = invoke(request(body=body), monkeypatch)
    try:
        assert not t.channels
        assert b"400 Bad Request" in incoming.output
    finally:
        handle.stop()


def test_accepts_explicit_extended_zero(monkeypatch):
    body = b"owner_id=-158520732&count=1&offset=25&filter=owner&extended=0&v=5.199"
    t, _, handle, incoming = invoke(request(body=body), monkeypatch)
    try:
        assert len(t.channels) == 1
        assert b"200 OK" in incoming.output
    finally:
        handle.stop()
        for upstream, peer in t.channels:
            upstream.close()
            peer.close()


@pytest.mark.parametrize("path,body,api_path,expected", [
    ("/wall.getById", b"posts=-158520732_123&copy_history_depth=0&v=5.199",
     b"/method/wall.getById", {"posts": "-158520732_123", "copy_history_depth": "0"}),
    ("/video.get", b"videos=-123456_789&v=5.199",
     b"/method/video.get", {"videos": "-123456_789"}),
    ("/video.get", b"videos=-123456_789_TestKey42&v=5.199",
     b"/method/video.get", {"videos": "-123456_789_TestKey42"}),
])
def test_details_forward_only_when_opted_in(path, body, api_path, expected, monkeypatch):
    t, _, handle, incoming = invoke(request(path, body), monkeypatch, allow_details=True)
    try:
        assert len(t.channels) == 1
        upstream, peer = t.channels[0]
        import select
        assert select.select([peer], [], [], 1)[0]
        wire = read_http_request(peer)
        assert api_path in wire.split(b"\r\n", 1)[0]
        params = parse_qs(wire.split(b"\r\n\r\n", 1)[1].decode())
        for key, value in expected.items():
            assert params[key] == [value]
        assert params["v"] == ["5.199"]
        assert params["access_token"] == ["TOKEN-SECRET"]
        assert b"TOKEN-SECRET" not in incoming.output
        if "TestKey42" in expected.get("videos", ""):
            assert b"TestKey42" not in incoming.output
    finally:
        handle.stop()
        for upstream, peer in t.channels:
            upstream.close()
            peer.close()


@pytest.mark.parametrize("path,body", [
    ("/wall.getById", b"posts=-158520733_123&copy_history_depth=0&v=5.199"),
    ("/wall.getById", b"posts=-158520732_0&copy_history_depth=0&v=5.199"),
    ("/wall.getById", b"posts=-158520732_123&copy_history_depth=1&v=5.199"),
    ("/wall.getById", b"posts=-158520732_123, -158520732_124&copy_history_depth=0&v=5.199"),
    ("/wall.getById", b"posts=-158520732_123&copy_history_depth=0&extra=x&v=5.199"),
    ("/video.get", b"videos=abc&v=5.199"),
    ("/video.get", b"videos=-123_456_bad-key&v=5.199"),
    ("/video.get", b"videos=-123_456_" + b"A" * 65 + b"&v=5.199"),
    ("/video.get", b"videos=-123_456&v=5.199&extra=x"),
])
def test_details_reject_invalid_or_extra_input(path, body, monkeypatch):
    t, _, handle, incoming = invoke(request(path, body), monkeypatch, allow_details=True)
    try:
        assert not t.channels
        assert b"400 Bad Request" in incoming.output
    finally:
        handle.stop()


def test_details_disabled_by_default(monkeypatch):
    t, _, handle, incoming = invoke(request("/wall.getById", b"posts=-158520732_123&copy_history_depth=0&v=5.199"), monkeypatch)
    try:
        assert not t.channels
        assert b"404 Not Found" in incoming.output
    finally:
        handle.stop()


def test_wall_get_by_id_batch_requires_explicit_opt_in(monkeypatch):
    body = b"posts=-158520732_123,-158520732_124&copy_history_depth=0&v=5.199"
    t, _, handle, incoming = invoke(request("/wall.getById", body), monkeypatch, allow_details=True)
    try:
        assert not t.channels
        assert b"400 Bad Request" in incoming.output
    finally:
        handle.stop()


def test_wall_get_by_id_batch_forwards_unique_owned_ids_with_opt_in(monkeypatch):
    posts = ",".join(f"-158520732_{i}" for i in range(1, 101))
    body = f"posts={posts}&copy_history_depth=0&v=5.199".encode("ascii")
    t, _, handle, incoming = invoke(request("/wall.getById", body), monkeypatch,
                                    allow_details=True, allow_batch=True)
    try:
        assert len(t.channels) == 1
        _, peer = t.channels[0]
        wire = read_http_request(peer)
        payload = parse_qs(wire.split(b"\r\n\r\n", 1)[1].decode())
        assert payload["posts"] == [posts]
        assert payload["copy_history_depth"] == ["0"]
        assert payload["access_token"] == ["TOKEN-SECRET"]
        assert b"TOKEN-SECRET" not in incoming.output
    finally:
        handle.stop()
        for upstream, peer in t.channels:
            upstream.close()
            peer.close()


@pytest.mark.parametrize("posts", [
    "-158520732_1,-158520732_1",
    "-158520732_1,-158520733_2",
    ",".join(f"-158520732_{i}" for i in range(1, 102)),
])
def test_wall_get_by_id_batch_rejects_duplicate_wrong_owner_and_over_100(posts, monkeypatch):
    body = f"posts={posts}&copy_history_depth=0&v=5.199".encode("ascii")
    t, _, handle, incoming = invoke(request("/wall.getById", body), monkeypatch,
                                    allow_details=True, allow_batch=True)
    try:
        assert not t.channels
        assert b"400 Bad Request" in incoming.output
    finally:
        handle.stop()


def test_video_get_batch_remains_rejected_even_when_enabled(monkeypatch):
    body = b"videos=-123456_789,-123456_790&v=5.199"
    t, _, handle, incoming = invoke(request("/video.get", body), monkeypatch,
                                    allow_details=True, allow_batch=True)
    try:
        assert not t.channels
        assert b"400 Bad Request" in incoming.output
    finally:
        handle.stop()


def test_start_rejects_unapproved_remote_port():
    with pytest.raises(ValueError):
        bridge.start(object(), "token", remote_port=8898)


def test_paramiko_handler_contract_and_socketpair_relay():
    import socket
    local, relay_sock = socket.socketpair()
    channel, peer = socket.socketpair()
    thread = threading.Thread(target=bridge._relay_socket_to_channel, args=(relay_sock, channel))
    thread.start()
    try:
        local.sendall(b"tls-client-record")
        assert peer.recv(64) == b"tls-client-record"
        peer.sendall(b"tls-server-record")
        assert local.recv(64) == b"tls-server-record"
    finally:
        local.close()
        peer.close()
        channel.close()
        relay_sock.close()
        thread.join(timeout=1)
    assert bridge.start.__doc__
