"""测试用的假设备：按真实 GAgent LAN 帧格式应答（握手/passcode/登录/读状态/写属性）。

写属性语义与实测一致：
  attr_flags bit0 (0x0001) -> 只改 off1 的 bit0（关机时清掉 bit4/5）
  attr_flags bit4 (0x0010) -> 只改 off1 的 bit4/bit5
  其它 attr_flags -> 设备忽略
"""
import socket
import threading

from nedfon_ha.gizwits import (
    MAGIC, make_frame, split_frames, parse_frame,
    CMD_GET_PASSCODE, CMD_PASSCODE_RESP, CMD_LOGIN, CMD_LOGIN_RESP,
    CMD_HEARTBEAT, CMD_READ, CMD_READ_RESP, CMD_WRITE, CMD_WRITE_RESP,
)

INIT_STATE = bytes([
    0x01, 0x84, 0x16, 0x39, 0x0B, 0x00, 0x1D, 0x00, 0xC8, 0x15, 0x00, 0x18,
    0x00, 0x11, 0x14, 0x11, 0x11, 0x1A, 0x4A, 0x00, 0x1E, 0x00,
])


class FakeGAgent:
    def __init__(self, host="127.0.0.1", port=0, off1=0x84, passcode=b"TESTPASS01"):
        self.state = bytearray(INIT_STATE)
        self.state[1] = off1
        self.passcode = passcode
        self.writes = []          # [(flag, off1_target)]
        self.allow_flags = {0x0001, 0x0010}
        self._stop = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, port))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.host, self.port = self.sock.getsockname()[:2]
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    # -- 生命周期 --
    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- 服务端 --
    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._serve(conn)
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _send(self, conn, cmd, payload):
        conn.sendall(make_frame(cmd, payload))

    def _serve(self, conn):
        buf = b""
        conn.settimeout(10.0)
        while not self._stop.is_set():
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                return
            if not chunk:
                return
            buf += chunk
            frames, buf = split_frames(buf)
            for f in frames:
                p = parse_frame(f)
                if not p:
                    continue
                cmd, pl = p
                if cmd == CMD_GET_PASSCODE:
                    self._send(conn, CMD_PASSCODE_RESP, self.passcode)
                elif cmd == CMD_LOGIN:
                    ok = pl.endswith(self.passcode)
                    self._send(conn, CMD_LOGIN_RESP, b"\x00" if ok else b"\x01")
                    if not ok:
                        return
                elif cmd == CMD_HEARTBEAT:
                    pass
                elif cmd == CMD_READ:
                    self._send(conn, CMD_READ_RESP, b"\x03" + bytes(self.state))
                elif cmd == CMD_WRITE:
                    # payload: sn(4) + 0x01 + flags(2) + data(22)
                    sn = pl[:4]
                    flags = int.from_bytes(pl[5:7], "big")
                    data = pl[7:]
                    self.writes.append((flags, data[1] if len(data) > 1 else None))
                    if len(data) >= 22 and flags in self.allow_flags:
                        v = self.state[1]
                        t = data[1]
                        if flags == 0x0001:
                            v = (v & ~0x01) | (t & 0x01)
                            if not (v & 0x01):
                                v &= ~0x30
                        elif flags == 0x0010:
                            v = (v & ~0x30) | (t & 0x30)
                        self.state[1] = v
                    self._send(conn, CMD_WRITE_RESP, sn + b"\x00")
