# -*- coding: utf-8 -*-
"""端到端自测：协议编解码 / 位图推导 / 假设备握手写入 / 桥接命令逻辑 / 配置与 YAML 生成。

运行：在 nedfon-ha 目录下  python3 -m unittest discover -s tests -v
"""
import configparser
import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nedfon_ha import gizwits, ha_yaml, model, wizard  # noqa: E402
from nedfon_ha.bridge import Bridge  # noqa: E402
from tests.fake_gagent import FakeGAgent  # noqa: E402


class TestModel(unittest.TestCase):
    def test_derive_mapping_from_observed_bytes(self):
        m = model.derive_mapping({"off": 0x84, "low": 0x85, "high": 0x95, "auto": 0xA5})
        self.assertEqual((m.power_bit, m.high_bit, m.auto_bit), (0, 4, 5))
        self.assertEqual((m.power_flag, m.mode_flag), (0x0001, 0x0010))

    def test_derive_mapping_rejects_bad(self):
        with self.assertRaises(ValueError):
            model.derive_mapping({"off": 0x84, "low": 0x85, "high": 0x85, "auto": 0xA5})
        with self.assertRaises(ValueError):
            model.derive_mapping({"off": 0x84, "low": 0x85})  # 缺项

    def test_derive_mapping_generic_layout(self):
        # 换一种位图：开关 bit2、高速 bit0、自动 bit1（仍应能推出来）
        m = model.derive_mapping({"off": 0x40, "low": 0x44, "high": 0x45, "auto": 0x46})
        self.assertEqual((m.power_bit, m.high_bit, m.auto_bit), (2, 0, 1))

    def test_build_off1_preserves_other_bits(self):
        m = model.Mapping()
        # 设备当前字节里的杂位(bit7/bit2)必须保留
        self.assertEqual(model.build_off1(0xA4, m, True, "low"), 0x85)
        self.assertEqual(model.build_off1(0xA5, m, True, "high"), 0x95)
        self.assertEqual(model.build_off1(0x85, m, True, "auto"), 0xA5)
        self.assertEqual(model.build_off1(0x95, m, False), 0x84)
        # 档位 None = 沿用当前档位
        self.assertEqual(model.build_off1(0xA5, m, True, None), 0xA5)
        self.assertEqual(model.build_off1(0xA4, m, True, None), 0xA5)

    def test_decode_state(self):
        st = bytearray(22)
        st[0], st[1], st[2], st[14], st[20] = 0x01, 0x85, 0x10, 0x2A, 0x07
        d = model.decode_state(st)
        self.assertEqual((d["power"], d["mode"], d["off1"]), ("ON", "low", "0x85"))
        self.assertEqual((d["v02"], d["v14"], d["v20"]), (0x10, 0x2A, 7))
        self.assertIn("低速运行", d["desc"])
        self.assertIn("室外 PM2.5 16", d["desc"])
        self.assertIn("室内 PM2.5 7", d["desc"])
        st[1] = 0x95
        self.assertEqual(model.decode_state(st)["mode"], "high")
        st[1] = 0xA5
        self.assertEqual(model.decode_state(st)["mode"], "auto")
        st[1] = 0x84
        d = model.decode_state(st)
        self.assertEqual((d["power"], d["mode"]), ("OFF", "off"))
        self.assertIn("已关机", d["desc"])


class TestProtocol(unittest.TestCase):
    def test_frame_roundtrip(self):
        f1 = gizwits.make_frame(0x0006)
        f2 = gizwits.make_frame(0x0091, b"\x03" + bytes(22))
        blob = f1 + f2
        frames, rest = gizwits.split_frames(blob)
        self.assertEqual(len(frames), 2)
        self.assertEqual(rest, b"")
        self.assertEqual(gizwits.parse_frame(frames[0]), (0x0006, b""))
        cmd, pl = gizwits.parse_frame(frames[1])
        self.assertEqual(cmd, 0x0091)
        self.assertEqual(len(pl), 23)
        # 半包 + 粘包
        frames, rest = gizwits.split_frames(f1 + f2[:5])
        self.assertEqual(len(frames), 1)
        frames2, rest2 = gizwits.split_frames(rest + f2[5:])
        self.assertEqual(len(frames2), 1)
        self.assertEqual(rest2, b"")

    def test_handshake_read_write(self):
        with FakeGAgent(off1=0x84) as dev:
            c = gizwits.GAgentClient(dev.host, dev.port, 2.0)
            c.connect()
            self.assertEqual(c.passcode, "TESTPASS01")
            st = c.read_state()
            self.assertEqual(st[1], 0x84)
            # 用 0x0001 只为 bit0：开机 -> 0x85
            d = bytearray(st)
            d[1] = model.build_off1(st[1], None, True, "low")
            c.write(0x0001, d)
            self.assertEqual(c.read_state()[1], 0x85)
            # 档位用 0x0001 写 -> 设备忽略
            d = bytearray(c.read_state()); d[1] = 0x95
            c.write(0x0001, d)
            self.assertEqual(c.read_state()[1], 0x85)
            # 用 0x0010 写档位 -> 生效
            d = bytearray(c.read_state()); d[1] = 0x95
            c.write(0x0010, d)
            self.assertEqual(c.read_state()[1], 0x95)
            c.close()
            self.assertIn((0x0010, 0x95), dev.writes)

    def test_probe_host_and_read_once(self):
        with FakeGAgent(off1=0xA5) as dev:
            st = wizard.probe_host(dev.host, dev.port, 2.0)
            self.assertEqual(st[1], 0xA5)
            st2 = gizwits.read_once(dev.host, dev.port, 2.0)
            self.assertEqual(st2[1], 0xA5)


class TestBridgeCommands(unittest.TestCase):
    def _bridge(self, dev):
        b = object.__new__(Bridge)
        b.cfg = SimpleNamespace(raw_debug=False)
        b.mapping = model.Mapping()
        b.lan = gizwits.GAgentClient(dev.host, dev.port, 2.0)
        b.lan.connect()
        b.lan.state = None
        return b

    def test_full_sequence(self):
        with FakeGAgent(off1=0x84) as dev:
            b = self._bridge(dev)
            seq = [
                ({"power": "on"}, 0x85),
                ({"mode": "high"}, 0x95),
                ({"mode": "low"}, 0x85),
                ({"mode": "auto"}, 0xA5),
                ({"mode": "low"}, 0x85),
                ({"mode": "high"}, 0x95),
                ({"mode": "low"}, 0x85),
                ({"power": "off"}, 0x84),
            ]
            for cmd, expect in seq:
                st = b.apply_command(cmd)
                self.assertEqual(st[1], expect, "cmd=%s" % cmd)
                self.assertEqual(dev.state[1], expect)
            b.lan.close()

    def test_mode_command_on_off_device_turns_on(self):
        with FakeGAgent(off1=0x84) as dev:
            b = self._bridge(dev)
            self.assertEqual(b.apply_command({"mode": "auto"})[1], 0xA5)
            self.assertEqual(dev.state[1], 0xA5)
            b.lan.close()

    def test_power_off_then_on_restores_low(self):
        with FakeGAgent(off1=0x95) as dev:
            b = self._bridge(dev)
            self.assertEqual(b.apply_command({"power": "off"})[1], 0x84)
            self.assertEqual(b.apply_command({"power": "on"})[1], 0x85)
            b.lan.close()

    def test_raw_debug_entry(self):
        with FakeGAgent(off1=0x85) as dev:
            b = self._bridge(dev)
            b.cfg = SimpleNamespace(raw_debug=True)
            st = b.apply_command({"raw": "0x95", "flags": "0x0010"})
            self.assertEqual(st[1], 0x95)
            b.lan.close()


class TestHaYamlAndConfig(unittest.TestCase):
    def test_discovery_messages(self):
        msgs = ha_yaml.discovery_messages({"prefix": "nedfon", "device": {"node_id": "n1", "name": "测试新风"}})
        topics = {t: p for t, p in msgs}
        sw = topics["homeassistant/switch/n1/power/config"]
        self.assertEqual(sw["state_topic"], "nedfon/power/state")
        self.assertEqual(sw["command_topic"], "nedfon/command")
        self.assertEqual(json.loads(sw["payload_on"]), {"power": "on"})
        sel = topics["homeassistant/select/n1/mode/config"]
        self.assertEqual(sel["options"], ["low", "high", "auto"])
        self.assertIn("{{ value }}", sel["command_template"])
        self.assertEqual(sw["device"]["identifiers"], ["n1"])
        # 所有 payload 都能 JSON 序列化
        for payload in topics.values():
            json.dumps(payload, ensure_ascii=False)

    def test_yaml_snippet_structure(self):
        text = ha_yaml.yaml_snippet({"prefix": "abc", "device": {"node_id": "n1", "name": "X"}})
        self.assertIn("mqtt:", text)
        self.assertIn("  switch:", text)
        self.assertIn("  select:", text)
        self.assertIn("  sensor:", text)
        self.assertIn('command_topic: "abc/command"', text)
        self.assertIn("value_json.v20", text)
        self.assertIn("{{ value_json.desc }}", text)

    def test_config_render_roundtrip(self):
        p = {
            "host": "10.0.0.5", "port": 12416,
            "mqtt_host": "127.0.0.1", "mqtt_port": 1883, "transport": "tcp", "ws_path": "/mqtt",
            "mqtt_user": "u", "mqtt_pass": "p", "prefix": "nf",
            "power_bit": 0, "high_bit": 4, "auto_bit": 5, "power_flag": 0x0001, "mode_flag": 0x0010,
            "discovery": True, "discovery_prefix": "homeassistant",
            "node_id": "n1", "device_name": "测试", "manufacturer": "绿岛风", "model": "M", "area": "阳台",
        }
        text = wizard.render_config_ini(p)
        cp = configparser.ConfigParser()
        cp.read_string(text)
        self.assertEqual(cp["device"]["host"], "10.0.0.5")
        m = model.Mapping.from_section(cp["mapping"])
        self.assertEqual((m.power_bit, m.high_bit, m.auto_bit, m.power_flag, m.mode_flag), (0, 4, 5, 1, 16))
        self.assertEqual(cp["mqtt"]["topic"], "nf")
        self.assertEqual(cp["ha"]["discovery"], "true")

    def test_mapping_from_empty_section_defaults(self):
        m = model.Mapping.from_section(None)
        self.assertEqual(m.to_dict(), model.Mapping().to_dict())

    def test_bridge_config_parses_generated_ini(self):
        from nedfon_ha.bridge import BridgeConfig
        p = {
            "host": "127.0.0.1", "port": 12416,
            "mqtt_host": "127.0.0.1", "mqtt_port": 8083, "transport": "websockets", "ws_path": "/mqtt",
            "mqtt_user": "", "mqtt_pass": "", "prefix": "nedfon",
            "power_bit": 0, "high_bit": 4, "auto_bit": 5, "power_flag": 0x0001, "mode_flag": 0x0010,
            "discovery": True, "discovery_prefix": "homeassistant",
            "node_id": "nedfon_qfa", "device_name": "绿岛风新风", "manufacturer": "绿岛风",
            "model": "QFA-D250P-Y", "area": "阳台",
        }
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "config.ini"
            fp.write_text(wizard.render_config_ini(p), encoding="utf-8")
            cfg = BridgeConfig(str(fp))
            self.assertEqual(cfg.host, "127.0.0.1")
            self.assertEqual(cfg.transport, "websockets")
            self.assertEqual(cfg.prefix, "nedfon")
            self.assertEqual(cfg.mapping.mode_flag, 0x0010)
            self.assertTrue(cfg.ha["discovery"])
            self.assertEqual(cfg.ha["node_id"], "nedfon_qfa")
            self.assertFalse(cfg.raw_debug, "发布版默认应关闭 RAW 调试入口")

    def test_bridge_config_legacy_topic_key(self):
        from nedfon_ha.bridge import BridgeConfig
        text = "[device]\nhost = 1.2.3.4\n[mqtt]\ntopic_prefix = oldp\n"
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "config.ini"
            fp.write_text(text, encoding="utf-8")
            cfg = BridgeConfig(str(fp))
            self.assertEqual(cfg.prefix, "oldp", "应兼容早期版本的 topic_prefix 键")
            self.assertFalse(cfg.raw_debug)


class TestWizardCli(unittest.TestCase):
    def test_gen_yaml_cli(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "ha.yaml"
            rc = wizard.main(["gen-yaml", "--prefix", "p1", "--node-id", "n9", "-o", str(out)])
            self.assertEqual(rc, 0)
            txt = out.read_text(encoding="utf-8")
            self.assertIn('state_topic: "p1/state"', txt)
            self.assertIn("n9", txt)

    def test_probe_cli(self):
        with FakeGAgent(off1=0x95) as dev:
            rc = wizard.main(["probe", "--host", dev.host, "--port", str(dev.port)])
            self.assertEqual(rc, 0)

    def test_manual_mapping_parse(self):
        from unittest import mock
        with mock.patch("builtins.input", side_effect=["", "", "", "", ""]):
            m = wizard.ask_manual_mapping(model.Mapping())
        self.assertEqual((m.power_bit, m.high_bit, m.auto_bit), (0, 4, 5))
        with mock.patch("builtins.input", side_effect=["2", "0", "1", "0x0002", "0x0004"]):
            m = wizard.ask_manual_mapping(model.Mapping())
        self.assertEqual((m.power_bit, m.high_bit, m.auto_bit, m.power_flag, m.mode_flag), (2, 0, 1, 2, 4))


if __name__ == "__main__":
    unittest.main(verbosity=2)
