#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""零依赖 WebSocket 子集（RFC6455）。

只实现 OneBot 反向 WS 需要的部分：
  - 服务端握手（HTTP Upgrade → 101）
  - 文本帧收发（含 126/127 长度扩展、客户端掩码解除）
  - ping/pong、close、分片拼接
  - 附一个极简客户端（测试用假 OneBot 端使用）

不支持的：压缩扩展、二进制语义（按文本处理）、大并发优化。
"""

from __future__ import annotations

import base64
import hashlib
import os
import socket
import struct
import threading

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME = 16 * 1024 * 1024          # 单帧上限，防御异常对端
OP_TEXT, OP_BIN, OP_CLOSE, OP_PING, OP_PONG = 0x1, 0x2, 0x8, 0x9, 0xA


def _readn(sock, n) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("对端关闭")
        buf += chunk
    return buf


def _accept_key(key: str) -> str:
    return base64.b64encode(
        hashlib.sha1((key + GUID).encode()).digest()).decode()


def _send_frame(sock, opcode: int, payload: bytes, mask: bool):
    header = bytes([0x80 | opcode])
    n = len(payload)
    if mask:
        key = os.urandom(4)
        payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    if n < 126:
        header += bytes([n | (0x80 if mask else 0)])
    elif n < 65536:
        header += bytes([126 | (0x80 if mask else 0)]) + struct.pack(">H", n)
    else:
        header += bytes([127 | (0x80 if mask else 0)]) + struct.pack(">Q", n)
    if mask:
        header += key
    sock.sendall(header + payload)


def _recv_frame(sock):
    """返回 (opcode, payload, fin)。自动忽略控制帧以外的杂项。"""
    b1, b2 = _readn(sock, 2)
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    ln = b2 & 0x7F
    if ln == 126:
        ln = struct.unpack(">H", _readn(sock, 2))[0]
    elif ln == 127:
        ln = struct.unpack(">Q", _readn(sock, 8))[0]
    if ln > MAX_FRAME:
        raise ConnectionError("帧过大")
    if masked:
        key = _readn(sock, 4)
    payload = _readn(sock, ln) if ln else b""
    if masked:
        payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    return opcode, payload, fin


class WsConnection:
    """握手完成后的一条连接。线程模型：一个线程 recv，别的线程 send。"""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.closed = False
        self._send_lock = threading.Lock()

    def send_text(self, text: str):
        if self.closed:
            return
        with self._send_lock:
            _send_frame(self.sock, OP_TEXT, text.encode("utf-8"), mask=False)

    def recv_text(self, timeout=None):
        """阻塞收一条完整文本；关闭/超时返回 None。内部处理分片与 ping。"""
        if timeout is not None:
            self.sock.settimeout(timeout)
        try:
            buf, op0 = b"", None
            while True:
                opcode, payload, fin = _recv_frame(self.sock)
                if opcode == OP_PING:
                    _send_frame(self.sock, OP_PONG, payload, mask=False)
                    continue
                if opcode == OP_PONG:
                    continue
                if opcode == OP_CLOSE:
                    self.close()
                    return None
                op0 = op0 or opcode
                buf += payload
                if fin:
                    return buf.decode("utf-8", "replace")
        except (socket.timeout, TimeoutError):
            return None
        except (ConnectionError, OSError):
            self.closed = True
            return None
        finally:
            if timeout is not None:
                self.sock.settimeout(None)

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            _send_frame(self.sock, OP_CLOSE, b"", mask=False)
        except Exception:
            pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def server_handshake(sock: socket.socket) -> str:
    """读取 HTTP 升级请求并完成 101 握手，返回请求 path。"""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("握手前对端关闭")
        data += chunk
        if len(data) > 65536:
            raise ConnectionError("握手请求过长")
    head = data.decode("latin-1", "replace")
    path = head.split(" ", 2)[1] if " " in head else "/"
    key = ""
    for line in head.split("\r\n")[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            if k.strip().lower() == "sec-websocket-key":
                key = v.strip()
    if not key:
        raise ConnectionError("缺少 Sec-WebSocket-Key")
    resp = ("HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {_accept_key(key)}\r\n\r\n")
    sock.sendall(resp.encode())
    return path


def client_handshake(host, port, path="/", timeout=5.0) -> WsConnection:
    """极简客户端握手（测试里的假 OneBot 端用）。"""
    sock = socket.create_connection((host, port), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    req = (f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
           "Upgrade: websocket\r\nConnection: Upgrade\r\n"
           f"Sec-WebSocket-Key: {key}\r\n"
           "Sec-WebSocket-Version: 13\r\n\r\n")
    sock.sendall(req.encode())
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("握手无响应")
        data += chunk
    if b"101" not in data.split(b"\r\n", 1)[0]:
        raise ConnectionError("握手被拒绝")
    if _accept_key(key).encode() not in data:
        raise ConnectionError("Accept-Key 校验失败")
    sock.settimeout(None)
    return WsConnection(sock)


class WsServer:
    """反向 WS 接收端：OneBot 实现（NapCat/LLOneBot 等）连进来。"""

    def __init__(self, host="127.0.0.1", port=8080, on_conn=None):
        self.host, self.port, self.on_conn = host, port, on_conn
        self._srv = None
        self._thread = None
        self._stop = False
        self.conns = []                 # 当前连接（一般只有一条）

    def start(self):
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((self.host, self.port))
        self._srv.listen(4)
        self._srv.settimeout(0.5)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self):
        while not self._stop:
            try:
                sock, _ = self._srv.accept()
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                break
            try:
                path = server_handshake(sock)
            except Exception:
                try:
                    sock.close()
                except Exception:
                    pass
                continue
            conn = WsConnection(sock)
            self.conns.append(conn)
            if self.on_conn:
                threading.Thread(target=self.on_conn, args=(conn, path),
                                 daemon=True).start()

    def broadcast_text(self, text: str):
        for c in list(self.conns):
            try:
                c.send_text(text)
            except Exception:
                pass

    def stop(self):
        self._stop = True
        for c in self.conns:
            c.close()
        if self._srv:
            try:
                self._srv.close()
            except Exception:
                pass
