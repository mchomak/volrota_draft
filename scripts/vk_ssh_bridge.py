"""Temporary, read-only VK wall.get bridge over an existing Paramiko SSH session."""
import http.client
import json
import re
import select
import socket
import ssl
import threading
from urllib.parse import parse_qs, urlencode

REMOTE_HOST = "127.0.0.1"
REMOTE_PORT = 8899
VK_HOST = "api.vk.com"
MAX_REQUEST = 16 * 1024
MAX_RESPONSE = 2 * 1024 * 1024
ALLOWED_PARAMS = {"owner_id", "count", "offset", "filter", "extended", "v"}
REQUIRED_PARAMS = ALLOWED_PARAMS - {"extended"}
MAX_OFFSET = 1_000_000


def _reply(channel, status, body):
    phrase = {200: "OK", 400: "Bad Request", 404: "Not Found", 413: "Payload Too Large", 502: "Bad Gateway"}[status]
    data = body if isinstance(body, bytes) else body.encode("utf-8")
    channel.sendall((f"HTTP/1.1 {status} {phrase}\r\nContent-Type: application/json\r\n"
                     f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n").encode("ascii") + data)


def _relay_socket_to_channel(sock, channel):
    """Relay opaque TLS records between a real socket and Paramiko's channel."""
    try:
        while True:
            readable, _, _ = select.select((sock, channel), (), (), 1)
            for source in readable:
                data = source.recv(65536)
                if not data:
                    return
                (channel if source is sock else sock).sendall(data)
    except (OSError, EOFError, ValueError):
        pass
    finally:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
        try:
            channel.close()
        except Exception:
            pass


def _handle(channel, transport, token, tls_context, allow_details, allow_batch):
    try:
        channel.settimeout(20)
        received = bytearray()
        while b"\r\n\r\n" not in received:
            part = channel.recv(min(4096, MAX_REQUEST + 1 - len(received)))
            if not part:
                return
            received.extend(part)
            if len(received) > MAX_REQUEST:
                _reply(channel, 413, "{}")
                return
        head, body = bytes(received).split(b"\r\n\r\n", 1)
        lines = head.decode("iso-8859-1").split("\r\n")
        parts = lines[0].split(" ")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError:
            length = -1
        if parts[:1] != ["POST"] or len(parts) != 3:
            _reply(channel, 400, "{}")
            return
        path = parts[1]
        if path not in ("/wall.get", "/wall.getById", "/video.get") or (path != "/wall.get" and not allow_details):
            _reply(channel, 404, "{}")
            return
        if length < 0 or length > MAX_REQUEST:
            _reply(channel, 413, "{}")
            return
        while len(body) < length:
            part = channel.recv(min(4096, length - len(body)))
            if not part:
                return
            body += part
        if len(body) != length:
            _reply(channel, 400, "{}")
            return
        params = parse_qs(body.decode("ascii"), strict_parsing=True)
        if any(len(v) != 1 for v in params.values()):
            _reply(channel, 400, "{}")
            return

        values = {key: items[0] for key, items in params.items()}
        if values.get("v") != "5.199":
            _reply(channel, 400, "{}")
            return
        if path == "/wall.get":
            if (set(values) - ALLOWED_PARAMS or not REQUIRED_PARAMS.issubset(values) or
                    values["owner_id"] != "-158520732" or values["filter"] != "owner" or
                    values.get("extended", "0") != "0"):
                _reply(channel, 400, "{}")
                return
            try:
                count, offset = int(values["count"]), int(values["offset"])
            except ValueError:
                _reply(channel, 400, "{}")
                return
            if (not 1 <= count <= 100 or not 0 <= offset <= MAX_OFFSET or
                    not values["count"].isascii() or not values["count"].isdigit() or
                    not values["offset"].isascii() or not values["offset"].isdigit()):
                _reply(channel, 400, "{}")
                return
            values["extended"] = "0"
            api_params = [(k, value) for k, value in values.items() if k != "v"]
        elif path == "/wall.getById":
            posts = values.get("posts", "").split(",")
            identity_pattern = r"-158520732_[1-9][0-9]{0,10}"
            if (set(values) != {"posts", "copy_history_depth", "v"} or
                    not 1 <= len(posts) <= 100 or
                    any(not re.fullmatch(identity_pattern, post) for post in posts) or
                    (len(posts) > 1 and not allow_batch) or len(posts) != len(set(posts)) or
                    values["copy_history_depth"] != "0"):
                _reply(channel, 400, "{}")
                return
            api_params = [("posts", values["posts"]), ("copy_history_depth", "0")]
        else:
            if (set(values) != {"videos", "v"} or
                    not re.fullmatch(r"-?[1-9][0-9]{0,11}_[1-9][0-9]{0,10}(?:_[A-Za-z0-9]{1,64})?",
                                     values["videos"])):
                _reply(channel, 400, "{}")
                return
            api_params = [("videos", values["videos"])]
        api_params.extend((("v", values["v"]), ("access_token", token)))
        payload = urlencode(api_params).encode("ascii")
        upstream = transport.open_channel("direct-tcpip", (VK_HOST, 443), ("127.0.0.1", 0), timeout=20)
        tls_sock, relay_sock = socket.socketpair()
        relay = threading.Thread(target=_relay_socket_to_channel, args=(relay_sock, upstream), daemon=True)
        relay.start()
        try:
            with tls_context.wrap_socket(tls_sock, server_hostname=VK_HOST) as secure:
                request = (f"POST /method{path} HTTP/1.1\r\nHost: api.vk.com\r\n".encode("ascii") +
                           b"Content-Type: application/x-www-form-urlencoded\r\nConnection: close\r\n" +
                           f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload)
                secure.sendall(request)
                response = http.client.HTTPResponse(secure)
                response.begin()
                data = response.read(MAX_RESPONSE + 1)
                if response.status != 200 or len(data) > MAX_RESPONSE:
                    _reply(channel, 502, "{}")
                else:
                    _reply(channel, 200, data)
        finally:
            # The relay owns relay_sock. Closing it here can discard queued TLS
            # records before the relay has copied them to the SSH channel.
            try:
                tls_sock.close()
            except OSError:
                pass
            relay.join(timeout=2)
    except Exception:
        try:
            _reply(channel, 502, "{}")
        except Exception:
            pass
    finally:
        try:
            channel.close()
        except Exception:
            pass


class Bridge:
    def __init__(self, transport, port):
        self.transport, self.port = transport, port
        self._threads = []
        self._stopped = False

    def stop(self):
        if self._stopped:
            return
        self._stopped = True
        self.transport.cancel_port_forward(REMOTE_HOST, self.port)
        for thread in self._threads:
            thread.join(timeout=2)


def start(ssh_client, token, remote_port=8899, allow_details=False, allow_batch=False):
    """Register a loopback-only reverse forward; call returned handle.stop() on shutdown."""
    if not isinstance(token, str) or not token or len(token) > 4096:
        raise ValueError("invalid token")
    if remote_port != REMOTE_PORT:
        raise ValueError("remote port must be 8899")
    transport = ssh_client.get_transport()
    if transport is None or not transport.is_active():
        raise RuntimeError("SSH transport is unavailable")
    context = ssl.create_default_context()
    bridge = Bridge(transport, remote_port)

    def on_forward(channel, _origin_addr, _server_addr):
        thread = threading.Thread(target=_handle,
                                  args=(channel, transport, token, context, allow_details, allow_batch),
                                  daemon=True)
        bridge._threads.append(thread)
        thread.start()

    transport.request_port_forward(REMOTE_HOST, remote_port, handler=on_forward)
    return bridge
