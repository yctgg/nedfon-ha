"""Home Assistant 侧的两条接入途径：

1) MQTT Discovery（推荐，默认）：桥接自己往 `homeassistant/<component>/<node>/<obj>/config`
   发布 retained 配置，HA 添加 MQTT 集成后实体自动出现、自动按设备分组，无需改 YAML。
2) YAML 手写实体（传统方式）：`render_yaml(cfg)` 生成 `mqtt:` 片段，
   合并进 configuration.yaml 的 mqtt: 段即可（适合已有 YAML 设备管理的环境）。
"""
from __future__ import annotations

import json

DEFAULT_DEVICE = {
    "node_id": "nedfon_qfa",
    "name": "绿岛风新风",
    "manufacturer": "绿岛风",
    "model": "QFA-D250P-Y",
    "area": "阳台",
}


def _dev(cfg):
    d = dict(DEFAULT_DEVICE)
    d.update({k: v for k, v in (cfg.get("device") or {}).items() if v})
    return d


def _avail(prefix):
    return {
        "availability_topic": "%s/availability" % prefix,
        "payload_available": "online",
        "payload_not_available": "offline",
    }


def discovery_messages(cfg):
    """返回 [(topic, payload_dict), ...]。cfg 键：prefix / discovery_prefix / device。"""
    p = cfg.get("prefix", "nedfon")
    disc = cfg.get("discovery_prefix", "homeassistant").rstrip("/")
    dev = _dev(cfg)
    nid = dev["node_id"]
    device_blk = {
        "identifiers": [nid],
        "name": dev["name"],
        "manufacturer": dev["manufacturer"],
        "model": dev["model"],
    }
    if dev.get("area"):
        device_blk["suggested_area"] = dev["area"]

    def topic(kind, obj):
        return "%s/%s/%s/%s/config" % (disc, kind, nid, obj)

    def base(name, uid, icon=None):
        m = {
            "name": name,
            "unique_id": "%s_%s" % (nid, uid),
            "device": device_blk,
        }
        if icon:
            m["icon"] = icon
        return m

    out = []
    # 开关
    m = base("新风 开关", "power", "mdi:air-filter")
    m.update({
        "state_topic": "%s/power/state" % p,
        "command_topic": "%s/command" % p,
        "payload_on": json.dumps({"power": "on"}),
        "payload_off": json.dumps({"power": "off"}),
        "state_on": "ON",
        "state_off": "OFF",
        "availability": [{"topic": "%s/availability" % p,
                          "payload_available": "online",
                          "payload_not_available": "offline"}],
        "availability_mode": "all",
    })
    out.append((topic("switch", "power"), m))

    # 档位下拉
    m = base("新风 运行模式", "mode", "mdi:fan")
    m.update({
        "state_topic": "%s/mode/state" % p,
        "command_topic": "%s/command" % p,
        "options": ["low", "high", "auto"],
        "command_template": '{"mode":"{{ value }}"}',
        "availability": [{"topic": "%s/availability" % p,
                          "payload_available": "online",
                          "payload_not_available": "offline"}],
        "availability_mode": "all",
    })
    out.append((topic("select", "mode"), m))

    # 运行状态一句话
    m = base("新风 运行状态", "desc", "mdi:message-text")
    m.update({
        "state_topic": "%s/state" % p,
        "value_template": "{{ value_json.desc }}",
        "availability": [{"topic": "%s/availability" % p,
                          "payload_available": "online",
                          "payload_not_available": "offline"}],
        "availability_mode": "all",
    })
    out.append((topic("sensor", "desc"), m))

    def pm_sensor(obj, name, field, icon):
        m = base(name, obj, icon)
        m.update({
            "state_topic": "%s/state" % p,
            "value_template": "{{ value_json.%s }}" % field,
            "unit_of_measurement": "µg/m³",
            "device_class": "pm25",
            "state_class": "measurement",
            "availability": [{"topic": "%s/availability" % p,
                              "payload_available": "online",
                              "payload_not_available": "offline"}],
            "availability_mode": "all",
        })
        out.append((topic("sensor", obj), m))

    pm_sensor("indoor_pm25", "新风 室内 PM2.5", "v20", "mdi:blur")
    pm_sensor("outdoor_pm25", "新风 室外 PM2.5", "v02", "mdi:blur")

    # 诊断类（默认禁用，避免刷记录）
    diag = [
        ("clock_min", "新风 设备分钟（off14）", "raw/v14", "{{ value }}"),
        ("raw_v03", "新风 原始数值 off03", "raw/v03", "{{ value }}"),
        ("raw_v06", "新风 原始数值 off06", "raw/v06", "{{ value }}"),
        ("raw_v18", "新风 原始数值 off18", "raw/v18", "{{ value }}"),
        ("off1_state", "新风 状态原文", "state", "{{ value_json.off1 }}"),
    ]
    for obj, name, tail, tpl in diag:
        m = base(name, obj, "mdi:tune")
        m.update({
            "state_topic": "%s/%s" % (p, tail),
            "value_template": tpl,
            "entity_category": "diagnostic",
            "enabled_by_default": False,
            "availability": [{"topic": "%s/availability" % p,
                              "payload_available": "online",
                              "payload_not_available": "offline"}],
            "availability_mode": "all",
        })
        out.append((topic("sensor", obj), m))
    return out


def yaml_snippet(cfg):
    """生成可直接合并进 configuration.yaml 的 mqtt: 片段（2/4 空格缩进）。"""
    p = cfg.get("prefix", "nedfon")
    dev = _dev(cfg)
    dev_yaml = (
        "      device:\n"
        "        identifiers:\n"
        "          - %s\n"
        "        name: %s\n"
        "        manufacturer: %s\n"
        "        model: %s\n"
        "        suggested_area: %s\n" % (
            dev["node_id"], dev["name"], dev["manufacturer"], dev["model"], dev.get("area") or "阳台")
    )
    av = (
        '      availability_topic: "%s/availability"\n'
        '      payload_available: "online"\n'
        '      payload_not_available: "offline"\n' % p
    )

    def item_block(name, uid, lines, icon=""):
        head = '    - name: "%s"\n      unique_id: %s\n' % (name, uid)
        if icon:
            head += "      icon: %s\n" % icon
        return head + "".join(lines) + av + dev_yaml

    out = []
    out.append("# ===== 绿岛风新风（由 nedfon-ha 向导生成，prefix=%s）=====" % p)
    out.append("# 用法：把下面内容合并到 configuration.yaml 的 mqtt: 段；")
    out.append("#       若 configuration.yaml 里已经有 mqtt:，只复制 switch/select/sensor 三块并")
    out.append("#       按现有缩进对齐（注意 YAML 严格用空格缩进）。")
    out.append("mqtt:")
    # switch
    out.append("  switch:")
    out.append(item_block("新风 开关", "nedfon_power", [
        '      state_topic: "%s/power/state"\n' % p,
        '      command_topic: "%s/command"\n' % p,
        "      payload_on: '{\"power\":\"on\"}'\n",
        "      payload_off: '{\"power\":\"off\"}'\n",
        '      state_on: "ON"\n',
        '      state_off: "OFF"\n',
    ], "mdi:air-filter").rstrip("\n"))
    # select
    out.append("  select:")
    out.append(item_block("新风 运行模式", "nedfon_mode", [
        '      state_topic: "%s/mode/state"\n' % p,
        '      command_topic: "%s/command"\n' % p,
        '      options: ["low", "high", "auto"]\n',
        "      command_template: '{\"mode\":\"{{ value }}\"}'\n",
    ], "mdi:fan").rstrip("\n"))
    # sensors
    out.append("  sensor:")
    out.append(item_block("新风 运行状态", "nedfon_desc", [
        '      state_topic: "%s/state"\n' % p,
        '      value_template: "{{ value_json.desc }}"\n',
    ], "mdi:message-text").rstrip("\n"))
    out.append(item_block("新风 室内 PM2.5", "nedfon_pm25_in", [
        '      state_topic: "%s/state"\n' % p,
        '      value_template: "{{ value_json.v20 }}"\n',
        '      unit_of_measurement: "µg/m³"\n',
        "      device_class: pm25\n",
        "      state_class: measurement\n",
    ], "mdi:blur").rstrip("\n"))
    out.append(item_block("新风 室外 PM2.5", "nedfon_pm25_out", [
        '      state_topic: "%s/state"\n' % p,
        '      value_template: "{{ value_json.v02 }}"\n',
        '      unit_of_measurement: "µg/m³"\n',
        "      device_class: pm25\n",
        "      state_class: measurement\n",
    ], "mdi:blur").rstrip("\n"))
    for name, uid, tail, tpl in [
        ("新风 状态原文", "nedfon_off1", "state", "{{ value_json.off1 }}"),
        ("新风 原始数值 off03", "nedfon_v03", "raw/v03", "{{ value }}"),
        ("新风 原始数值 off06", "nedfon_v06", "raw/v06", "{{ value }}"),
        ("新风 设备分钟（off14）", "nedfon_v14", "raw/v14", "{{ value }}"),
        ("新风 原始数值 off18", "nedfon_v18", "raw/v18", "{{ value }}"),
    ]:
        out.append(item_block(name, uid, [
            '      state_topic: "%s/%s"\n' % (p, tail),
            '      value_template: "%s"\n' % tpl,
        ]).rstrip("\n"))
    return "\n".join(out) + "\n"
