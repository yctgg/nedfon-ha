#!/usr/bin/env python3
"""绿岛风（机智云 GAgent LAN）→ MQTT 常驻桥接。

用法：
    python3 -m nedfon_ha.bridge -c /opt/nedfon-bridge/config.ini

设计要点：
- 一次连接动态取 passcode（0x0006/0x0007），没死密码；4 秒心跳；断线自动重连。
- 写入走「读改写」：只动 off1 的开关位与档位位，其它杂位原样保留。
- 开关与档位是两个不同的机智云数据点，写它们要用不同的 attr_flags（见 model.Mapping）。
- 可直接发布 HA MQTT Discovery（[ha] discovery = true），也可以配合 ha_mqtt.yaml 手写实体。
"""
from __future__ import annotations

import argparse
import configparser
import json
import logging
import os
import sys
import time

try:
    import paho.mqtt.client as mqtt
except ImportError:  # pragma: no cover
    mqtt = None

from nedfon_ha import gizwits
from nedfon_ha.gizwits import GAgentClient, GAgentError
from nedfon_ha.model import (
    MODE_AUTO, MODE_HIGH, MODE_LOW, PUBLISH_FIELDS,
    Mapping, build_off1, decode_state, mode_of_byte,
)
from nedfon_ha.ha_yaml import discovery_messages

LOG = logging.getLogger("nedfon")


def _int(v, default=0):
    try:
        return int(str(v).strip(), 0)
    except (TypeError, ValueError):
        return default


class BridgeConfig:
    """解析 config.ini → 内存对象。"""

    def __init__(self, path):
        cp = configparser.ConfigParser()
        if not cp.read(path, encoding="utf-8"):
            raise SystemExit("配置文件不存在或不可读: %s" % path)
        g = cp.get
        self.path = path
        self.host = g("device", "host", fallback="")
        self.port = _int(g("device", "port", fallback=str(gizwits.DEFAULT_PORT)), gizwits.DEFAULT_PORT)
        if not self.host:
            raise SystemExit("config.ini 缺少 [device] host")

        self.mqtt_host = g("mqtt", "host", fallback="127.0.0.1")
        self.mqtt_port = _int(g("mqtt", "port", fallback="1883"), 1883)
        self.mqtt_user = g("mqtt", "username", fallback="").strip()
        self.mqtt_pass = g("mqtt", "password", fallback="").strip()
        transport = g("mqtt", "transport", fallback="tcp").strip().lower()
        self.transport = "websockets" if transport in ("ws", "websocket", "websockets") else "tcp"
        self.ws_path = g("mqtt", "ws_path", fallback="/mqtt").strip()
        # 标准键名是 topic；兼容早期版本写出的 topic_prefix
        mq = cp["mqtt"] if cp.has_section("mqtt") else {}
        self.prefix = ""
        for key in ("topic", "topic_prefix"):
            if key in mq and str(mq.get(key, "")).strip():
                self.prefix = str(mq[key]).strip()
                break
        self.prefix = self.prefix.strip("/") or "nedfon"

        self.hb_sec = max(1, _int(g("bridge", "heartbeat_sec", fallback="4"), 4))
        self.poll_sec = max(5, _int(g("bridge", "poll_interval_sec", fallback="30"), 30))
        # 默认关闭 RAW 调试入口（可写任意字节/任意 flag，发布版不默认开放）
        self.raw_debug = g("bridge", "raw_debug", fallback="false").strip().lower() in ("1", "true", "yes", "on")

        self.mapping = Mapping.from_section(cp["mapping"] if cp.has_section("mapping") else None)

        def hv(opt, default=""):
            return g("ha", opt, fallback=default).strip() if cp.has_section("ha") else default

        self.ha = {
            "discovery": hv("discovery", "true").lower() in ("1", "true", "yes", "on"),
            "discovery_prefix": hv("discovery_prefix", "homeassistant") or "homeassistant",
            "node_id": hv("node_id", "nedfon_qfa") or "nedfon_qfa",
            "name": hv("name", "绿岛风新风") or "绿岛风新风",
            "manufacturer": hv("manufacturer", "绿岛风") or "绿岛风",
            "model": hv("model", "QFA-D250P-Y") or "QFA-D250P-Y",
            "area": hv("area", "阳台"),
        }


class Bridge:
    def __init__(self, cfg):
        if mqtt is None:
            raise SystemExit("缺少 paho-mqtt：请先安装（apt install python3-paho-mqtt / pip install paho-mqtt）")
        self.cfg = cfg
        self.mapping = cfg.mapping
        self.lan = GAgentClient(cfg.host, cfg.port)
        self.commands = []
        self._mqtt_started = False
        self.mqtt = self._make_mqtt()

    # ---------------- MQTT ----------------
    def _make_mqtt(self):
        kw = {"client_id": "nedfon-bridge-%s" % cfg_safe_id(self.cfg), "transport": self.cfg.transport}
        if hasattr(mqtt, "CallbackAPIVersion"):
            kw["callback_api_version"] = mqtt.CallbackAPIVersion.VERSION1
        c = mqtt.Client(**kw)
        if self.cfg.transport == "websockets":
            c.ws_set_options(path=self.cfg.ws_path)
        if self.cfg.mqtt_user:
            c.username_pw_set(self.cfg.mqtt_user, self.cfg.mqtt_pass or None)
        c.will_set(self.cfg.prefix + "/availability", "offline", retain=True)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        return c

    def _on_connect(self, client, userdata, flags, rc):
        if rc != 0:
            LOG.warning("MQTT 连接被拒绝 rc=%s", rc)
            return
        client.subscribe(self.cfg.prefix + "/command", qos=1)
        client.publish(self.cfg.prefix + "/availability", "online", retain=True)
        LOG.info("MQTT 已连接，已订阅 %s/command", self.cfg.prefix)
        self._publish_discovery(client)

    def _publish_discovery(self, client):
        if not self.cfg.ha.get("discovery"):
            return
        hc = dict(self.cfg.ha)
        hc["prefix"] = self.cfg.prefix
        for topic, payload in discovery_messages(hc):
            client.publish(topic, json.dumps(payload, ensure_ascii=False), qos=1, retain=True)
        LOG.info("已发布 HA MQTT Discovery（%s 前缀）", hc["discovery_prefix"])

    def _on_disconnect(self, client, userdata, rc):
        LOG.warning("MQTT 断开 rc=%s，paho 将自动重连并重新订阅", rc)

    def _on_message(self, client, userdata, msg):
        try:
            obj = json.loads(msg.payload.decode("utf-8"))
            if isinstance(obj, dict):
                LOG.info("收到命令: %s", obj)
                self.commands.append(obj)
        except Exception as e:
            LOG.warning("忽略非法命令 %r: %s", msg.payload, e)

    def ensure_mqtt(self):
        if self._mqtt_started:
            return
        self.mqtt.connect(self.cfg.mqtt_host, self.cfg.mqtt_port, keepalive=60)
        self.mqtt.loop_start()
        self._mqtt_started = True
        LOG.info("MQTT 连接中 %s:%s (%s)", self.cfg.mqtt_host, self.cfg.mqtt_port, self.cfg.transport)

    def publish_state(self, st):
        p = self.cfg.prefix
        attrs = decode_state(st, self.mapping)
        self.mqtt.publish(p + "/state", json.dumps(attrs, ensure_ascii=False), retain=True)
        self.mqtt.publish(p + "/power/state", attrs["power"], retain=True)
        self.mqtt.publish(p + "/mode/state", attrs["mode"], retain=True)
        for k, idx in PUBLISH_FIELDS.items():
            if idx < len(st):
                self.mqtt.publish(p + "/raw/" + k, str(st[idx]), retain=True)

    # ---------------- LAN 命令 ----------------
    def _write_and_log(self, flag, data):
        ack = self.lan.write(flag, data)
        LOG.info("写入 flags=0x%04x off1=0x%02x ACK=%s", flag, data[1],
                 ack.hex() if ack else "none")
        return ack

    def _raw_debug(self, cmd_obj):
        """调试入口：{"raw":"0x95","flags":"0x0010"} —— 用指定 attr_flags 写整块数据（仅改 off1）。"""
        fl = _int(cmd_obj.get("flags", "0x0001"), 0x0001)
        cur = self.lan.read_state()
        if cur:
            self.lan.state = cur
        if self.lan.state is None:
            raise RuntimeError("无当前状态，拒绝下发")
        d = bytearray(self.lan.state)
        d[1] = _int(cmd_obj["raw"], 0) & 0xFF
        self._write_and_log(fl, d)
        time.sleep(1.0)
        self.lan.state = self.lan.read_state()
        LOG.info("RAW 回读: %s", self.lan.state.hex(" ") if self.lan.state else "none")
        return self.lan.state

    def apply_command(self, cmd_obj):
        """服务入口：HA 发来的 {"power":"on|off"} / {"mode":"low|high|auto"}。

        写档位用 mode_flag、写开关用 power_flag；都是读改写，只动对应位。
        """
        if self.cfg.raw_debug and "raw" in cmd_obj:
            return self._raw_debug(cmd_obj)

        cur = self.lan.read_state()
        if cur:
            self.lan.state = cur
        if self.lan.state is None:
            raise RuntimeError("无当前状态，拒绝下发")
        base = self.lan.state[1]
        m = self.mapping

        power = None
        mode = None
        if "power" in cmd_obj:
            p = str(cmd_obj["power"]).lower()
            if p in ("on", "1", "true"):
                power = True
            elif p in ("off", "0", "false"):
                power = False
            else:
                raise ValueError("未知 power: " + p)
        if "mode" in cmd_obj:
            mm = str(cmd_obj["mode"]).lower()
            if mm not in (MODE_LOW, MODE_HIGH, MODE_AUTO):
                raise ValueError("未知 mode: " + mm)
            mode = mm

        mode_now = mode_of_byte(base, m) or MODE_LOW
        steps = []
        if power is not None:
            steps.append((m.power_flag, build_off1(base, m, power, mode_now)))
        if mode is not None:
            # 设备当前关机且命令没提电源：先开一档（沿用当前档位），再写目标档位
            if power is None and not (base & (1 << m.power_bit)):
                steps.append((m.power_flag, build_off1(base, m, True, mode_now)))
            steps.append((m.mode_flag, build_off1(base, m, True, mode)))
        if not steps:
            return self.lan.state

        for flag, target_byte in steps:
            d = bytearray(self.lan.state)
            d[1] = target_byte
            self._write_and_log(flag, d)
            time.sleep(0.25)
        time.sleep(0.8)
        self.lan.state = self.lan.read_state()
        LOG.info("写入后回读: %s", self.lan.state.hex(" ") if self.lan.state else "none")
        return self.lan.state

    # ---------------- 主循环 ----------------
    def run(self):
        while True:
            try:
                self.ensure_mqtt()
                break
            except Exception as e:
                LOG.warning("等待 MQTT: %s", e)
                time.sleep(5)

        last_hb = last_poll = 0
        while True:
            try:
                if not self.mqtt.is_connected():
                    self.ensure_mqtt()
                if self.lan.sock is None:
                    self.lan.connect()
                    self.lan.state = self.lan.read_state()
                    if self.lan.state:
                        self.publish_state(self.lan.state)
                        LOG.info("初始状态: %s", self.lan.state.hex(" "))
                    last_hb = last_poll = time.time()

                if self.commands:
                    cmd = self.commands.pop(0)
                    try:
                        st = self.apply_command(cmd)
                        if st:
                            self.publish_state(st)
                    except Exception as e:
                        LOG.exception("执行命令失败 %r: %s", cmd, e)
                        self.lan.close()
                    continue

                now = time.time()
                if now - last_hb >= self.cfg.hb_sec:
                    self.lan.heartbeat()
                    last_hb = now

                st = self.lan.poll(timeout=0.4)
                if st:
                    changed = (self.lan.state is None or st != self.lan.state)
                    self.lan.state = st
                    if changed:
                        self.publish_state(st)
                        LOG.info("状态变化: %s", st.hex(" "))

                now = time.time()
                if now - last_poll >= self.cfg.poll_sec:
                    st = self.lan.read_state()
                    if st:
                        self.lan.state = st
                        self.publish_state(st)
                    last_poll = now
            except Exception as e:
                LOG.warning("局域网连接异常，3 秒后重连: %s", e)
                self.lan.close()
                time.sleep(3)


def cfg_safe_id(cfg):
    """MQTT client_id 需唯一且短：用 node_id + host 末段拼出来。"""
    nid = (cfg.ha.get("node_id") or "nedfon").replace(" ", "_")
    tail = (cfg.host or "dev").replace(".", "_")
    return ("%s_%s" % (nid, tail))[:40]


def main(argv=None):
    ap = argparse.ArgumentParser(description="绿岛风新风（GAgent LAN）→ MQTT 桥接")
    ap.add_argument("-c", "--config", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.ini"),
                    help="config.ini 路径（默认 ../config.ini）")
    ap.add_argument("-q", "--quiet", action="store_true", help="只输出 WARNING 以上")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = BridgeConfig(os.path.abspath(args.config))
    Bridge(cfg).run()


if __name__ == "__main__":
    main()
