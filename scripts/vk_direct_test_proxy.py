"""Short-lived loopback proxy; invoke from a network-isolated test container."""
import socket
import socketserver
import ssl
import threading

from scripts import vk_ssh_bridge


class _DirectTransport:
    """The only permitted backend is the VK HTTPS endpoint."""
    @staticmethod
    def open_channel(kind, destination, origin, timeout=20):
        if (kind != "direct-tcpip" or destination != (vk_ssh_bridge.VK_HOST, 443) or
                not isinstance(origin, tuple) or len(origin) != 2):
            raise ValueError("unsupported upstream")
        return socket.create_connection((vk_ssh_bridge.VK_HOST, 443), timeout=timeout)


class _PrefixedSocket:
    def __init__(self, sock, prefix):
        self.sock, self.prefix = sock, bytearray(prefix)

    def settimeout(self, value): self.sock.settimeout(value)
    def recv(self, size):
        if self.prefix:
            data = bytes(self.prefix[:size])
            del self.prefix[:size]
            return data
        return self.sock.recv(size)
    def sendall(self, value): self.sock.sendall(value)
    def close(self): self.sock.close()


def _send_error(sock, status, reason):
    body = b"{}"
    try:
        sock.sendall((f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\n"
                      f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode("ascii") + body)
    except OSError:
        pass


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False


class _RequestHandler(socketserver.BaseRequestHandler):
    def handle(self):
        client = self.request
        try:
            client.settimeout(20)
            received = bytearray()
            while b"\r\n\r\n" not in received:
                part = client.recv(min(4096, vk_ssh_bridge.MAX_REQUEST + 1 - len(received)))
                if not part:
                    return
                received.extend(part)
                if len(received) > vk_ssh_bridge.MAX_REQUEST:
                    _send_error(client, 413, "Payload Too Large")
                    return
            header, _ = bytes(received).split(b"\r\n\r\n", 1)
            lines = header.decode("iso-8859-1").split("\r\n")
            hosts = [line.split(":", 1)[1].strip().lower() for line in lines[1:]
                     if line.lower().startswith("host:")]
            port = self.server.server_address[1]
            allowed_hosts = {"127.0.0.1", "localhost", f"127.0.0.1:{port}", f"localhost:{port}"}
            if len(hosts) != 1 or hosts[0] not in allowed_hosts:
                _send_error(client, 400, "Bad Request")
                return
            if any(line.lower().startswith("transfer-encoding:") for line in lines[1:]):
                _send_error(client, 400, "Bad Request")
                return
            vk_ssh_bridge._handle(_PrefixedSocket(client, bytes(received)), _DirectTransport(),
                                  self.server.token, self.server.tls_context,
                                  allow_details=True, allow_batch=True)
        except Exception:
            _send_error(client, 400, "Bad Request")
        finally:
            try:
                client.close()
            except OSError:
                pass


class ProxyHandle:
    def __init__(self, server, thread):
        self._server, self._thread = server, thread
        self.port = server.server_address[1]
        self._stopped = False

    def stop(self):
        if self._stopped:
            return
        self._stopped = True
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)


def start(token, port):
    """Start a short-lived 127.0.0.1 listener inside an isolated container.

    The wrapper supplies the environment-derived token in memory and must call
    the returned handle's stop() in a finally block after the detail run.
    """
    if not isinstance(token, str) or not token or len(token) > 4096:
        raise ValueError("invalid token")
    if not isinstance(port, int) or isinstance(port, bool) or not 0 <= port <= 65535:
        raise ValueError("invalid port")
    server = _Server(("127.0.0.1", port), _RequestHandler)
    server.token = token
    server.tls_context = ssl.create_default_context()
    thread = threading.Thread(target=server.serve_forever, name="vk-direct-test-proxy", daemon=True)
    thread.start()
    return ProxyHandle(server, thread)
