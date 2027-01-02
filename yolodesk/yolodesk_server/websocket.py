"""A terminal bridged to a WebSocket."""

from __future__ import annotations

import codecs
import fcntl
import json
import os
import pty
import select
import signal
import socket
import struct
import subprocess
import termios

_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_send_frame(sock: socket.socket, data: bytes, *, opcode: int = 0x1) -> None:
    length = len(data)
    header = bytearray([0x80 | opcode])
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    sock.sendall(bytes(header) + data)


def _recv_exact(sock: socket.socket, count: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _ws_recv_frame(sock: socket.socket) -> tuple[int, bytes] | None:
    head = _recv_exact(sock, 2)
    if head is None:
        return None
    opcode = head[0] & 0x0F
    masked = bool(head[1] & 0x80)
    length = head[1] & 0x7F
    if length == 126:
        ext = _recv_exact(sock, 2)
        if ext is None:
            return None
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = _recv_exact(sock, 8)
        if ext is None:
            return None
        length = struct.unpack("!Q", ext)[0]
    if length > 256 * 1024:
        return None
    mask_key = _recv_exact(sock, 4) if masked else None
    if masked and mask_key is None:
        return None
    payload = _recv_exact(sock, length) if length else b""
    if payload is None:
        return None
    if mask_key is not None:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def _bridge_websocket_pty(sock: socket.socket, cmd: list[str], *, cols: int = 100, rows: int = 30) -> None:
    master_fd, slave_fd = pty.openpty()
    try:
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except OSError:
        pass
    proc = subprocess.Popen(
        cmd,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env={**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor"},
        start_new_session=True,
        close_fds=True,
    )
    os.close(slave_fd)
    # A read may end in the middle of a character.
    decode = codecs.getincrementaldecoder("utf-8")(errors="replace").decode
    sock.settimeout(None)
    try:
        while True:
            readable, _, _ = select.select([sock, master_fd], [], [], 1.0)
            if master_fd in readable:
                try:
                    chunk = os.read(master_fd, 8192)
                except OSError:
                    break
                if not chunk:
                    break
                _ws_send_frame(sock, decode(chunk).encode("utf-8"), opcode=0x1)
            if sock in readable:
                frame = _ws_recv_frame(sock)
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    _ws_send_frame(sock, payload, opcode=0xA)
                    continue
                if opcode in (0x1, 0x2):
                    try:
                        msg = json.loads(payload.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if isinstance(msg, dict) and msg.get("type") == "input" and isinstance(msg.get("data"), str):
                        os.write(master_fd, msg["data"].encode("utf-8"))
                    elif isinstance(msg, dict) and msg.get("type") == "resize":
                        c = max(20, min(300, int(msg.get("cols") or 100)))
                        r = max(5, min(120, int(msg.get("rows") or 30)))
                        try:
                            fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", r, c, 0, 0))
                            # The PTY is not the controlling terminal, so the kernel does not send this.
                            proc.send_signal(signal.SIGWINCH)
                        except OSError:
                            pass
            if proc.poll() is not None:
                # Drain any trailing output before closing.
                while True:
                    r2, _, _ = select.select([master_fd], [], [], 0.05)
                    if not r2:
                        break
                    try:
                        chunk = os.read(master_fd, 8192)
                    except OSError:
                        break
                    if not chunk:
                        break
                    _ws_send_frame(sock, decode(chunk).encode("utf-8"), opcode=0x1)
                break
    except OSError:
        pass
    finally:
        try:
            _ws_send_frame(sock, b"", opcode=0x8)
        except OSError:
            pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
