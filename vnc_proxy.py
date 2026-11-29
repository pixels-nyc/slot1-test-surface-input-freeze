#!/usr/bin/env python3
"""vnc_proxy.py — Offset-translating VNC forwarder for multi-output viewing.

Problem: wayvnc maps client pointer coordinates to GLOBAL compositor
coordinates. A viewer attached to a non-origin output (e.g. HDMI-A-2 at
(0,-1080)) can never move the pointer onto its own output: client coords
are uint16 starting at 0, so every click lands on the origin output.

Fix: sit between viewer and server, add the captured output's position
offset to every client->server PointerEvent. Server->client traffic is
forwarded opaquely. Exits when either side closes (self-cleaning).

Usage:
  vnc_proxy.py LISTEN_PORT UPSTREAM_HOST UPSTREAM_PORT DX DY
"""
import socket
import struct
import sys
import threading

# Client->server fixed body lengths by type byte, excluding the type byte.
# Type 2 (SetEncodings) and 6 (ClientCutText) are variable (parsed below).
_BODY_LEN = {0: 19, 3: 9, 4: 7, 5: 5}


def translate_pointer(body: bytes, dx: int, dy: int) -> bytes:
    """Offset a 6-byte PointerEvent body (mask + x + y) by (dx, dy)."""
    mask, x, y = struct.unpack(">BHH", body)
    return struct.pack(">BHH", mask, (x + dx) % 65536, (y + dy) % 65536)


def _recvn(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("peer closed")
        buf += chunk
    return buf


def _handshake(src, dst):
    """Blocking single-threaded RFB handshake relay. Server speaks first."""
    sver = _recvn(dst, 12)
    src.sendall(sver)
    ver = _recvn(src, 12)
    dst.sendall(ver)
    nsec = _recvn(dst, 1)
    src.sendall(nsec)
    if nsec == b"\x00":
        ln = struct.unpack(">I", _recvn(dst, 4))[0]
        src.sendall(struct.pack(">I", ln) + _recvn(dst, ln))
        raise OSError("server refused security")
    n = nsec[0]
    if n:
        types = _recvn(dst, n)
        src.sendall(types)
        sel = _recvn(src, 1)
        dst.sendall(sel)
    res = _recvn(dst, 4)
    src.sendall(res)
    init = _recvn(src, 1)
    dst.sendall(init)
    hdr = _recvn(dst, 24)
    src.sendall(hdr)
    (nlen,) = struct.unpack(">I", hdr[20:24])
    if nlen:
        src.sendall(_recvn(dst, nlen))


def _forward_forever(src, dst):
    try:
        while True:
            chunk = src.recv(65536)
            if not chunk:
                break
            dst.sendall(chunk)
    except OSError:
        pass


def _forward_client(src, dst, dx, dy):
    """Forward post-handshake client->server, translating PointerEvents.
    Fails closed: any unparseable message ends the session."""
    try:
        while True:
            t = _recvn(src, 1)
            mtype = t[0]
            if mtype in _BODY_LEN:
                body = _recvn(src, _BODY_LEN[mtype])
                if mtype == 5:
                    body = translate_pointer(body, dx, dy)
                dst.sendall(t + body)
            elif mtype == 2:  # SetEncodings: pad + count + 4B each
                head = _recvn(src, 3)
                (cnt,) = struct.unpack(">H", head[1:3])
                dst.sendall(t + head + _recvn(src, 4 * cnt))
            elif mtype == 6:  # ClientCutText: pad + len + text
                head = _recvn(src, 7)
                (ln,) = struct.unpack(">I", head[3:7])
                dst.sendall(t + head + _recvn(src, ln))
            else:
                break
    except OSError:
        pass


def serve_once(listen_port, host, port, dx, dy):
    """Serve a single viewer session, then return."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", listen_port))
    srv.listen(1)
    conn, _ = srv.accept()
    srv.close()
    try:
        up = socket.create_connection((host, port), timeout=10)
    except OSError:
        conn.close()
        return
    try:
        _handshake(conn, up)
    except OSError:
        conn.close()
        up.close()
        return
    t = threading.Thread(target=_forward_forever, args=(up, conn),
                         daemon=True)
    t.start()
    _forward_client(conn, up, dx, dy)
    try:
        conn.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        up.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    conn.close()
    up.close()


def main(argv):
    if len(argv) != 6:
        print("usage: vnc_proxy.py LISTEN_PORT UPSTREAM_HOST UPSTREAM_PORT DX DY")
        return 2
    serve_once(int(argv[1]), argv[2], int(argv[3]), int(argv[4]),
               int(argv[5]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
