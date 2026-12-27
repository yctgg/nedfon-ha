# -*- coding: utf-8 -*-
"""向导 install 全流程冒烟测试（--dry-run，所有提示回车=默认；）。"""
import configparser
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nedfon_ha import wizard  # noqa: E402
from tests.fake_gagent import FakeGAgent  # noqa: E402


class TestInstallFlow(unittest.TestCase):
    def test_install_dry_run_all_defaults(self):
        with FakeGAgent(off1=0x84) as dev, tempfile.TemporaryDirectory() as td:
            out_dir = str(Path(td) / "nedfon-bridge")
            argv = ["install", "--host", dev.host, "--port", str(dev.port),
                    "--mqtt-host", "127.0.0.1", "--output-dir", out_dir, "--dry-run"]
            with mock.patch("builtins.input", return_value=""):
                rc = wizard.main(argv)
            self.assertEqual(rc, 0)
            out = Path(out_dir)
            self.assertTrue((out / "config.ini").exists())
            self.assertTrue((out / "ha_mqtt.yaml").exists())
            self.assertTrue((out / "nedfon-bridge.service").exists())
            self.assertTrue((out / "nedfon_ha" / "bridge.py").exists())
            cp = configparser.ConfigParser()
            cp.read(out / "config.ini", encoding="utf-8")
            self.assertEqual(cp["device"]["host"], dev.host)
            self.assertEqual(int(cp["device"]["port"]), dev.port)
            self.assertEqual(cp["mqtt"]["topic"], "nedfon")
            # 默认位图 / flag 原样写入
            self.assertEqual(cp["mapping"]["mode_flag"], "0x0010")
            self.assertEqual(cp["mapping"]["power_flag"], "0x0001")
            self.assertEqual(cp["ha"]["node_id"], "nedfon_qfa")
            yaml_text = (out / "ha_mqtt.yaml").read_text(encoding="utf-8")
            self.assertIn("state_topic: \"nedfon/state\"", yaml_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
