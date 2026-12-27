"""状态解码 / 位图编码 / 位图自动推导。

绿岛风 P 型全热新风（QFA-D250P-F/Y 等）实测的 22 字节数据点块：
    st[0]  常量 0x01
    st[1]  **off1**：运行位图
              bit0 = 开关（1 运行 / 0 关机）
              bit4 = 高速档
              bit5 = 自动档
              bit4=0,bit5=0 且 bit0=1 -> 低速档
              bit7/bit2 恒为 1、bit6 恒为 0（设备杂位，写回时必须原样保留）
    st[2]  室外 PM2.5 (µg/m³)
    st[3]  待定（本机 57 左右）
    st[4]  待定
    st[6]  待定（本机 22 左右）
    st[8] 传感器读数占位
    st[9] 传感器读数占位
    st[11] 传感器读数占位
    st[14] 设备时钟的「分钟」字节（每分钟 +1，59 归零）
    st[18] 待定（75~81 漂移）
    st[20] 室内 PM2.5 (µg/m³)

不同固件的位序可能不同，所以下面全部走 Mapping（可在 config.ini 的 [mapping] 段覆盖）。
"""
from __future__ import annotations

from dataclasses import dataclass, asdict

PUBLISH_FIELDS = {
    "v02": 2, "v03": 3, "v04": 4, "v06": 6, "v08": 8, "v09": 9,
    "v11": 11, "v14": 14, "v18": 18, "v20": 20,
}

POWER_ON, POWER_OFF = "ON", "OFF"
MODE_LOW, MODE_HIGH, MODE_AUTO, MODE_OFF = "low", "high", "auto", "off"
MODE_CN = {"low": "低速", "high": "高速", "auto": "自动", "off": "关机"}


@dataclass
class Mapping:
    """off1 的位图与 attr_flags 写入标志。默认值 = 实测 QFA-D250P 系列。"""

    power_bit: int = 0      # off1 中「开关」所在 bit
    high_bit: int = 4       # off1 中「高速」所在 bit
    auto_bit: int = 5       # off1 中「自动」所在 bit
    power_flag: int = 0x0001  # 写开关时用的 attr_flags
    mode_flag: int = 0x0010   # 写档位时用的 attr_flags

    def mask(self):
        return (1 << self.power_bit) | (1 << self.high_bit) | (1 << self.auto_bit)

    def normalize(self):
        return Mapping(
            power_bit=self.power_bit & 7, high_bit=self.high_bit & 7,
            auto_bit=self.auto_bit & 7, power_flag=self.power_flag & 0xFFFF,
            mode_flag=self.mode_flag & 0xFFFF,
        )

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_section(cls, sec):
        """从 configparser 的 [mapping] 段读取（缺省用默认值）。"""
        def gi(opt, default):
            try:
                v = sec.get(opt) if sec is not None and sec.has_option(opt) else None
            except Exception:
                v = None
            if v is None or str(v).strip() == "":
                return default
            return int(str(v).strip(), 0)

        return cls(
            power_bit=gi("power_bit", 0),
            high_bit=gi("high_bit", 4),
            auto_bit=gi("auto_bit", 5),
            power_flag=gi("power_flag", 0x0001),
            mode_flag=gi("mode_flag", 0x0010),
        ).normalize()


def decode_state(st, mapping=None):
    """22 字节状态块 -> 字典（power / mode / off1 / raw / vXX …）。"""
    m = (mapping or Mapping()).normalize()
    if st is None or len(st) < 22:
        return None
    v = st[1]
    if not (v & (1 << m.power_bit)):
        power, mode = POWER_OFF, MODE_OFF
    elif v & (1 << m.auto_bit):
        power, mode = POWER_ON, MODE_AUTO
    elif v & (1 << m.high_bit):
        power, mode = POWER_ON, MODE_HIGH
    else:
        power, mode = POWER_ON, MODE_LOW
    out = {
        "power": power,
        "mode": mode,
        "off1": "0x%02x" % v,
        "raw": " ".join("%02x" % b for b in st),
    }
    for k, idx in PUBLISH_FIELDS.items():
        out[k] = st[idx] if idx < len(st) else None
    out["desc"] = describe(out)
    return out


def describe(attrs):
    """一句话中文状态（给 HA 的模板传感器 / Discovery sensor 用）。"""
    if attrs.get("power") != POWER_ON:
        base = "已关机"
    else:
        base = "%s运行" % MODE_CN.get(attrs.get("mode", ""), attrs.get("mode", ""))
    parts = [base]
    if attrs.get("v20") is not None:
        parts.append("室内 PM2.5 %s" % attrs["v20"])
    if attrs.get("v02") is not None:
        parts.append("室外 PM2.5 %s" % attrs["v02"])
    return " · ".join(parts)


def build_off1(base, mapping, power=True, mode=None):
    """读改写：在 base(当前 off1) 上只动开关位与档位位，其余杂位原样保留。

    power=False  -> 清掉开关位与档位位（与设备实测的关机字节一致）
    power=True   -> 置开关位；mode 为 None 表示沿用 base 里已有的档位
    """
    m = (mapping or Mapping()).normalize()
    mode_mask = m.mask() & ~(1 << m.power_bit)
    v = base & ~m.mask() & 0xFF
    if not power:
        return v
    v |= (1 << m.power_bit)
    if mode is None:
        return v | (base & mode_mask & 0xFF)
    if mode == MODE_HIGH:
        v |= (1 << m.high_bit)
    elif mode == MODE_AUTO:
        v |= (1 << m.auto_bit)
    return v


def mode_of_byte(v, mapping):
    """从 off1 字节读档位（关机返回 None）。"""
    m = (mapping or Mapping()).normalize()
    if not (v & (1 << m.power_bit)):
        return None
    if v & (1 << m.auto_bit):
        return MODE_AUTO
    if v & (1 << m.high_bit):
        return MODE_HIGH
    return MODE_LOW


def derive_mapping(samples):
    """由「App 实测四个档位字节」反推位图。

    samples: {"off": 0x84, "low": 0x85, "high": 0x95, "auto": 0xa5}
    返回 Mapping（flag 仍为默认值，需另行探测/沿用）；推不出时抛 ValueError。
    """
    need = ("off", "low", "high", "auto")
    if any(k not in samples or samples[k] is None for k in need):
        raise ValueError("缺少采样：需要关/低/高/自动四个字节")
    off, low, high, auto = (samples[k] & 0xFF for k in need)
    if len({off, low, high, auto}) < 4:
        raise ValueError("四个档位字节有重复，无法推导：%s" %
                         {k: "0x%02x" % samples[k] for k in need})
    on_bits = low & high & auto & ~off & 0xFF
    if on_bits == 0 or (on_bits & (on_bits - 1)) != 0:
        raise ValueError("开关位候选不唯一或不存在（off=0x%02x low=0x%02x high=0x%02x auto=0x%02x）"
                         % (off, low, high, auto))
    pbit = on_bits.bit_length() - 1
    for h in range(8):
        if h == pbit:
            continue
        for a in range(8):
            if a == pbit or a == h:
                continue
            mask = (1 << pbit) | (1 << h) | (1 << a)
            pb, hb, ab = 1 << pbit, 1 << h, 1 << a
            if (off & mask) != 0:
                continue
            if (low & mask) != pb:
                continue
            if (high & mask) != (pb | hb):
                continue
            if (auto & mask) != (pb | ab):
                continue
            return Mapping(power_bit=pbit, high_bit=h, auto_bit=a)
    raise ValueError("四个字节不符合「bit4/bit5 组合编码档位」模型，请手工填写 mapping")
