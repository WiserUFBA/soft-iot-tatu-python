"""Minimal MQTT broker for tests (QoS 0, MQTT 3.1 and 3.1.1, no persistence).

Records every PUBLISH in `log` as (time, topic, payload), keeps the last
retained payload of each topic in `retained`, publishes the Last Will of a
connection that ends without DISCONNECT and can drop the connection of a
client id (`drop`) or refuse new ones (`refuse`) to simulate a network failure.
Pass port 0 to pick a free port; the chosen one is in `port`.
"""
import socket
import threading
import time


def _read_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


def _read_packet(sock):
    first = _read_exact(sock, 1)[0]
    mult, length = 1, 0
    while True:
        b = _read_exact(sock, 1)[0]
        length += (b & 0x7F) * mult
        if not b & 0x80:
            break
        mult *= 128
    return first, _read_exact(sock, length) if length else b""


def _encode_len(n):
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        out.append(b | 0x80 if n else b)
        if not n:
            return bytes(out)


def _str(data, i):
    n = int.from_bytes(data[i:i + 2], "big")
    return data[i + 2:i + 2 + n].decode(), i + 2 + n


def _match(filt, topic):
    f, t = filt.split("/"), topic.split("/")
    for i, part in enumerate(f):
        if part == "#":
            return True
        if i >= len(t) or (part != "+" and part != t[i]):
            return False
    return len(f) == len(t)


class MiniBroker:
    def __init__(self, port):
        self.port = port
        self.log = []
        self.retained = {}
        self._lock = threading.Lock()
        self._refuse = False
        self._clients = {}  # sock -> {"id": str, "subs": [filters]}
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", port))
        self._srv.listen(16)
        self.port = self._srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                sock, _ = self._srv.accept()
            except OSError:
                return
            if self._refuse:
                sock.close()
                continue
            with self._lock:
                self._clients[sock] = {"id": "", "subs": [], "will": None}
            threading.Thread(target=self._serve, args=(sock,), daemon=True).start()

    def _send(self, sock, data):
        try:
            sock.sendall(data)
        except OSError:
            pass

    def _serve(self, sock):
        try:
            while True:
                first, body = _read_packet(sock)
                ptype = first >> 4
                if ptype == 1:  # CONNECT
                    _, i = _str(body, 0)
                    flags = body[i + 1]
                    i += 1 + 1 + 2  # level, flags, keepalive
                    cid, i = _str(body, i)
                    will = None
                    if flags & 0x04:
                        wtopic, i = _str(body, i)
                        n = int.from_bytes(body[i:i + 2], "big")
                        will = (wtopic, body[i + 2:i + 2 + n], bool(flags & 0x20))
                    with self._lock:
                        self._clients[sock]["id"] = cid
                        self._clients[sock]["will"] = will
                    self._send(sock, b"\x20\x02\x00\x00")
                elif ptype == 3:  # PUBLISH
                    qos = (first >> 1) & 3
                    topic, i = _str(body, 0)
                    if qos:
                        pid = body[i:i + 2]
                        i += 2
                        self._send(sock, b"\x40\x02" + pid)
                    payload = body[i:]
                    with self._lock:
                        self.log.append((time.monotonic(), topic, payload))
                        if first & 1:
                            self.retained[topic] = payload
                        targets = [s for s, c in self._clients.items()
                                   if any(_match(f, topic) for f in c["subs"])]
                    t = topic.encode()
                    pkt_body = len(t).to_bytes(2, "big") + t + payload
                    pkt = b"\x30" + _encode_len(len(pkt_body)) + pkt_body
                    for s in targets:
                        self._send(s, pkt)
                elif ptype == 8:  # SUBSCRIBE
                    pid = body[:2]
                    i, granted = 2, b""
                    while i < len(body):
                        filt, i = _str(body, i)
                        i += 1
                        granted += b"\x00"
                        with self._lock:
                            self._clients[sock]["subs"].append(filt)
                    self._send(sock, b"\x90" + _encode_len(2 + len(granted)) + pid + granted)
                elif ptype == 10:  # UNSUBSCRIBE
                    self._send(sock, b"\xb0\x02" + body[:2])
                elif ptype == 12:  # PINGREQ
                    self._send(sock, b"\xd0\x00")
                elif ptype == 14:  # DISCONNECT: no Last Will
                    with self._lock:
                        self._clients[sock]["will"] = None
                    break
        except (ConnectionError, OSError):
            pass
        finally:
            with self._lock:
                c = self._clients.pop(sock, None)
            if c and c["will"]:
                wtopic, wmsg, wretain = c["will"]
                self.publish(wtopic, wmsg, wretain)
            try:
                sock.close()
            except OSError:
                pass

    def drop(self, client_id):
        """Close the connection of a client id, like a network failure."""
        with self._lock:
            socks = [s for s, c in self._clients.items() if c["id"] == client_id]
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()
        return len(socks)

    def refuse(self, on):
        """Refuse new connections, without touching the ones that are open."""
        self._refuse = on

    def client_ids(self):
        with self._lock:
            return [c["id"] for c in self._clients.values()]

    def messages(self, topic):
        with self._lock:
            return [(t, p) for t, tp, p in self.log if tp == topic]

    def publish(self, topic, payload, retain=False):
        """Publish as if from another client (to send requests to the device)."""
        with self._lock:
            self.log.append((time.monotonic(), topic, payload))
            if retain:
                self.retained[topic] = payload
            targets = [s for s, c in self._clients.items()
                       if any(_match(f, topic) for f in c["subs"])]
        t = topic.encode()
        pkt_body = len(t).to_bytes(2, "big") + t + payload
        pkt = b"\x30" + _encode_len(len(pkt_body)) + pkt_body
        for s in targets:
            self._send(s, pkt)

    def close(self):
        self._srv.close()
        with self._lock:
            socks = list(self._clients)
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
