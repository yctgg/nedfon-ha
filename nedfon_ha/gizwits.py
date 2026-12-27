"""机智云 GAgent 局域网协议（TCP 12416）最小实现（纯标准库）。

帧结构（与实测设备一致）：
    MAGIC(00 00 00 03) + varint(len) + body
    body = 0x00 + cmd(2B 大端) + payload

握手：
    0x0006 请求 passcode        -> 0x0007 应答，取最后 10 字节明文 passcode
    0x0008 登录(00 0A + pwd)    -> 0x0009 应答，最后一字节 0 表示成功
    0x0015 心跳（约 4 秒一次）
读取：
    0x0090 [0x02]               -> 0x0091 状态帧：payload[0]∈{0x03,0x04}，payload[1:23] 为 22 字节数据点块
写入：
    0x0093 sn(4B)+0x01+flags(2B)+data(22B) -> 0x0094 应答（回显 sn）

attr_flags 是「本次写作用的数据点位图」：
    bit0 (0x0001) = 开关数据点（只作用于 off1 的 bit0）
    bit4 (0x0010) = 档位数据点（作用于 off1 的 bit4/bit5）
不同型号/固件的位图可能不同，所以这些都做成可配置（见 model.Mapping）。
"""
from __future__ import annotations

import select
import socket
import time

MAGIC = b"\x00\x00\x00\x03"

CMD_GET_PASSCODE = 0x0006
CMD_PASSCODE_RESP = 0x0007
CMD_LOGIN = 0x0008
CMD_LOGIN_RESP = 0x0009
CMD_HEARTBEAT = 0x0015
CMD_READ = 0x0090
CMD_READ_RESP = 0x0091
CMD_WRITE = 0x0093
CMD_WRITE_RESP = 0x0094

DEFAULT_PORT = 12416
STATE_LEN = 22


class GAgentError(RuntimeError):
    """协议层错误（握手失败 / 无应答 / 连接断开）。"""


def make_frame(cmd, payload=b""):
    """拼一帧：MAGIC + varint(len(body)) + body。"""
    body = b"\x00" + cmd.to_bytes(2, "big") + payload
    ln = len(body)
    varint = bytes([ln]) if ln < 128 else bytes([(ln & 0x7F) | 0x80, ln >> 7])
    return MAGIC + varint + body


def split_frames(buf):
    """从字节流里切出完整帧，返回 (frames, 剩余字节)。"""
    out = []
    while True:
        i = buf.find(MAGIC)
        if i < 0:
            return out, b""
        if len(buf) < i + 5:
            return out, buf[i:]
        p, ln, sh = i + 4, 0, 0
        while True:
            if p >= len(buf):
                return out, buf[i:]
            b = buf[p]
            p += 1
            ln |= (b & 0x7F) << sh
            sh += 7
            if not (b & 0x80):
                break
        if len(buf) < p + ln:
            return out, buf[i:]
        out.append(buf[i:p + ln])
        buf = buf[p + ln:]


def parse_frame(frame):
    """解析一帧，返回 (cmd, payload)；非法返回 None。"""
    if len(frame) < 8 or frame[4] & 0x80:
        return None
    ln = frame[4]
    body = frame[5:]
    if ln != len(body) or body[0] != 0x00 or len(body) < 3:
        return None
    return int.from_bytes(body[1:3], "big"), body[3:]


def decode_status_payload(payload):
    """把 0x0091 的 payload 解成 22 字节状态块；不合法返回 None。"""
    if not payload or len(payload) < 1 + STATE_LEN or payload[0] not in (3, 4):
        return None
    return bytearray(payload[1:1 + STATE_LEN])


class GAgentClient:
    """一路 TCP 会话。设备同时只接受一个本地连接：用完记得 close()。"""

    def __init__(self, host, port=DEFAULT_PORT, timeout=3.0):
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self.sock = None
        self.buf = b""
        self.sn = 0
        self.passcode = None
        self.state = None

    # ---- 连接管理 ----------------------------------------------------
    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self.buf = b""

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    def _send(self, cmd, payload=b""):
        if self.sock is None:
            raise GAgentError("尚未连接")
        self.sock.sendall(make_frame(cmd, payload))

    def _recv(self, expect=None, timeout=None):
        """等一帧（可指定 cmd），超时返回 None。"""
        deadline = time.time() + (self.timeout if timeout is None else timeout)
        while time.time() < deadline:
            frames, self.buf = split_frames(self.buf)
            for f in frames:
                parsed = parse_frame(f)
                if parsed and (expect is None or parsed[0] == expect):
                    return parsed[1]
            left = deadline - time.time()
            if left <= 0:
                break
            try:
                r, _, _ = select.select([self.sock], [], [], min(left, 0.5))
            except (OSError, ValueError):
                raise GAgentError("socket 已失效")
            if r:
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise GAgentError("对端关闭连接")
                self.buf += chunk
        return None

    def connect(self):
        """TCP 连接 + 取 passcode + 登录。"""
        self.close()
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as e:
            raise GAgentError("连不上 %s:%s (%s)" % (self.host, self.port, e))
        self.sock.settimeout(self.timeout)
        self._send(CMD_GET_PASSCODE)
        r7 = self._recv(CMD_PASSCODE_RESP)
        if not r7 or len(r7) < 10:
            self.close()
            raise GAgentError("未取到 passcode（可能不是 GAgent 设备，或已被 App 独占连接）")
        pwd = r7[-10:]
        self.passcode = pwd.decode("ascii", "replace")
        self._send(CMD_LOGIN, b"\x00\x0a" + pwd)
        r9 = self._recv(CMD_LOGIN_RESP)
        if not r9 or r9[-1] != 0:
            self.close()
            raise GAgentError("登录被拒绝（passcode 校验失败）")

    # ---- 业务操作 ----------------------------------------------------
    def read_state(self):
        """读状态，返回 22 字节 bytearray；失败返回 None。"""
        self._send(CMD_READ, b"\x02")
        return decode_status_payload(self._recv(CMD_READ_RESP))

    def write(self, flag, data):
        """按 attr_flags(16 位) 写整个数据点块（data 应为 22 字节）；返回 ACK 载荷。"""
        self.sn = (self.sn + 1) & 0xFFFFFFFF
        payload = self.sn.to_bytes(4, "big") + b"\x01" + int(flag).to_bytes(2, "big") + bytes(data)
        self._send(CMD_WRITE, payload)
        return self._recv(CMD_WRITE_RESP)

    def heartbeat(self):
        self._send(CMD_HEARTBEAT)

    def poll(self, timeout=0.4):
        """被动收一帧状态推送（0x0091），没有变化返回 None。"""
        try:
            r, _, _ = select.select([self.sock], [], [], timeout)
        except (OSError, ValueError):
            raise GAgentError("socket 已失效")
        if not r:
            return None
        chunk = self.sock.recv(4096)
        if not chunk:
            raise GAgentError("对端关闭连接")
        frames, self.buf = split_frames(self.buf + chunk)
        st = None
        for f in frames:
            parsed = parse_frame(f)
            if parsed and parsed[0] == CMD_READ_RESP:
                st = decode_status_payload(parsed[1]) or st
        return st


def read_once(host, port=DEFAULT_PORT, timeout=3.0, retries=3):
    """一次性读取：连上→读状态→断开。适合向导 / 诊断。失败返回 None。"""
    last = None
    for _ in range(max(1, retries)):
        c = GAgentClient(host, port, timeout)
        try:
            c.connect()
            st = c.read_state()
            if st:
                return st
        except GAgentError as e:
            last = e
        finally:
            c.close()
        time.sleep(0.6)
    if last:
        raise last
    return None
