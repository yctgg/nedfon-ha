"""Approx. Gizwits GAgent LAN <-> MQTT bridge toolkit for Nedfon (绿岛风) fresh-air units.

模块划分：
- gizwits.py  机智云 GAgent 局域网协议（TCP 12416）最小实现，纯标准库
- model.py    状态解码 / 位图编码 / 位图自动推导
- bridge.py   常驻桥接：GAgent LAN <-> MQTT（Home Assistant 实体数据源）
- ha_yaml.py  Home Assistant YAML 片段 & MQTT Discovery 载荷生成
- wizard.py   交互式安装向导（扫描设备 / 核对按键位图 / 生成配置 / 部署 systemd）
"""
__version__ = "1.0.0"
