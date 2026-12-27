#!/usr/bin/env python3
"""绿岛风新风接入 Home Assistant —— 交互式安装向导 / 诊断工具。

子命令：
    install   交互向导：定位设备 → 核对档位位图 → 探测 attr_flags → 配 MQTT →
              生成 config.ini / nedfon_ha 包 / systemd 服务 / HA YAML，并可立即部署
    probe     一次性诊断：握手、取 passcode、读状态并解码
    scan      扫描本机所在 /24 网段里开放 12416 端口的 GAgent 设备（仅限自有设备）
    gen-yaml  按给定参数生成 Home Assistant 的 mqtt: YAML 片段

示例：
    python3 -m nedfon_ha.wizard install
    python3 -m nedfon_ha.wizard install --output-dir ./out --dry-run
    python3 -m nedfon_ha.wizard probe --host 192.168.1.50
    python3 -m nedfon_ha.wizard gen-yaml --prefix nedfon -o ha_mqtt.yaml
"""
from __future__ import annotations

import argparse
import configparser
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

from nedfon_ha import __version__, gizwits, ha_yaml, model

IS_WIN = os.name == "nt"
UNIT_PATH = "/etc/systemd/system/nedfon-bridge.service"
UNIT_NAME = "nedfon-bridge.service"

# ─────────────────────────── 终端交互小工具 ───────────────────────────


def _ask(text, default=""):
    s = input("%s%s: " % (text, (" [%s]" % default) if default != "" else "")).strip()
    return s if s != "" else default


def _ask_yes(text, default=True):
    tip = "Y/n" if default else "y/N"
    s = input("%s (%s): " % (text, tip)).strip().lower()
    if s == "":
        return default
    return s in ("y", "yes", "是", "1", "true")


def _hr():
    print("-" * 64)


def _step(n, total, title):
    _hr()
    print("【步骤 %d/%d】%s" % (n, total, title))
    _hr()


# ─────────────────────────── 网络工具 ───────────────────────────


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def scan_lan(port=gizwits.DEFAULT_PORT, timeout=0.3, workers=96):
    """扫描本机所在 /24 网段里开了 TCP 12416 的主机（仅用于你自己的局域网）。返回 ['192.168.1.23', ...]。"""
    import concurrent.futures as cf

    ip = local_ip()
    if not ip:
        return []
    prefix = ip.rsplit(".", 1)[0] + "."

    def probe(i):
        host = prefix + str(i)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            return host if s.connect_ex((host, port)) == 0 else None
        finally:
            s.close()

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        return [h for h in ex.map(probe, range(1, 255)) if h]


def probe_host(host, port=gizwits.DEFAULT_PORT, timeout=3.0):
    """握手 + 读状态；成功返回 22 字节状态块，失败抛 GAgentError。"""
    c = gizwits.GAgentClient(host, port, timeout)
    try:
        c.connect()
        st = c.read_state()
        if st is None:
            raise gizwits.GAgentError("握手成功但读状态无应答")
        return st
    finally:
        c.close()


# ─────────────────────────── 位图核对 / flag 探测 ───────────────────────────


def guide_mapping(host, port, default):
    """引导用户用手机 App 切 4 个档位，读 off1 字节反推位图。返回 (Mapping, samples) 或 None。"""
    print("说明：下面会用手机 App 依次切 4 个档位，向导每一步读一次设备的 off1 字节，")
    print("      自动反推「哪个 bit 是开关、哪个 bit 是高速/自动」。")
    print("      注意：App 本地控制与向导读取都要占设备连接，如果某步读不到，向导会自动重试。")
    steps = [("off", "关机"), ("low", "低速档"), ("high", "高速档"), ("auto", "自动档")]
    samples = {}
    for key, label in steps:
        input("\n→ 请把新风切到【%s】，完成后按回车继续..." % label)
        st = None
        for attempt in range(3):
            try:
                st = gizwits.read_once(host, port, timeout=3.0)
                if st:
                    break
            except gizwits.GAgentError as e:
                print("  读取失败(%d/3): %s" % (attempt + 1, e))
            time.sleep(1.0)
        if not st:
            print("  ✗ 读不到设备状态，放弃核对，沿用默认位图")
            return default, samples
        samples[key] = st[1]
        print("  ✓ 读到 off1=0x%02x  整块: %s" % (st[1], st.hex(" ")))
    try:
        m = model.derive_mapping(samples)
        print("  ✓ 反推成功：power_bit=%d high_bit=%d auto_bit=%d" % (m.power_bit, m.high_bit, m.auto_bit))
        print("    校验：关=0x%02x 低=0x%02x 高=0x%02x 自动=0x%02x" % tuple(
            (samples[k] & m.mask()) for k in ("off", "low", "high", "auto")))
        return m, samples
    except ValueError as e:
        print("  ✗ 自动反推失败: %s" % e)
        print("  可能是因为 App 里有别的开关（童锁/定时等）也改了 off1，请手工填下面几项。")
        return ask_manual_mapping(default), samples


def ask_manual_mapping(default):
    print("手工填写（回车=默认）：")
    p = int(_ask("  off1 里「开关」所在 bit(0~7)", str(default.power_bit)) or default.power_bit)
    h = int(_ask("  off1 里「高速」所在 bit(0~7)", str(default.high_bit)) or default.high_bit)
    a = int(_ask("  off1 里「自动」所在 bit(0~7)", str(default.auto_bit)) or default.auto_bit)
    pf = int(_ask("  写开关的 attr_flags(十六进制，默认 0x0001)", "0x%04x" % default.power_flag) or "0x0001", 0)
    mf = int(_ask("  写档位的 attr_flags(十六进制，默认 0x0010)", "0x%04x" % default.mode_flag) or "0x0010", 0)
    return model.Mapping(p, h, a, pf, mf).normalize()


def probe_flags(host, port, mapping, samples=None):
    """实测探测 power_flag(写开关) 与 mode_flag(写档位) 的 attr_flags 值。

    原理：用候选 flag 写目标字节 → 读回；读回等于目标字节说明设备认这个数据点。
    会短暂改动设备开关/档位，结束时尽量恢复原状态。慢（每个候选约 1.5s）。
    返回 (mapping, ok_power, ok_mode)。
    """
    candidates = [1 << i for i in range(16)]

    def rd():
        return gizwits.read_once(host, port, timeout=3.0)

    def try_write(flag, target_off1):
        c = gizwits.GAgentClient(host, port, 3.0)
        try:
            c.connect()
            st = c.read_state()
            d = bytearray(st)
            d[1] = target_off1
            c.write(flag, d)
            time.sleep(0.7)
            st2 = c.read_state()
            return st2[1] if st2 else None
        except gizwits.GAgentError:
            return None
        finally:
            c.close()

    st = rd()
    if st is None:
        print("  读取失败，跳过探测")
        return mapping, False, False
    orig = st[1]
    on_target = (samples or {}).get("low") or model.build_off1(orig, mapping, True, model.MODE_LOW)
    off_target = (samples or {}).get("off") or model.build_off1(orig, mapping, False)
    high_target = (samples or {}).get("high") or model.build_off1(orig, mapping, True, model.MODE_HIGH)
    auto_target = (samples or {}).get("auto") or model.build_off1(orig, mapping, True, model.MODE_AUTO)

    pflag = None
    on_now = bool(orig & (1 << mapping.power_bit))
    target = off_target if on_now else on_target
    print("  · 探测「开关」flag：用候选 flag 把设备写成 0x%02x ..." % target)
    for f in candidates:
        got = try_write(f, target)
        if got == target:
            pflag = f
            print("    ✓ power_flag = 0x%04x" % f)
            break
    if pflag is None:
        print("    ✗ 未找到（沿用默认 0x%04x）" % mapping.power_flag)
        pflag = mapping.power_flag

    # 确保开机（否则档位探测无意义）
    cur = rd()
    if cur and not (cur[1] & (1 << mapping.power_bit)):
        try_write(pflag, on_target)
        cur = rd()
    base_on = cur[1] if cur else on_target

    mflag = None
    # 先切到一个「目标档位不等于当前」的目标
    tgt = auto_target if base_on != auto_target else high_target
    print("  · 探测「档位」flag：用候选 flag 把设备写成 0x%02x ..." % tgt)
    for f in candidates:
        if f == pflag:
            continue
        got = try_write(f, tgt)
        if got == tgt:
            mflag = f
            print("    ✓ mode_flag = 0x%04x" % f)
            break
    if mflag is None:
        print("    ✗ 未找到（沿用默认 0x%04x）" % mapping.mode_flag)
        mflag = mapping.mode_flag

    # 尽量恢复原状态
    try:
        newm = model.Mapping(mapping.power_bit, mapping.high_bit, mapping.auto_bit, pflag, mflag).normalize()
        orig_mode = model.mode_of_byte(orig, newm)
        if orig_mode is None:
            try_write(newm.power_flag, model.build_off1(orig, newm, False))
        else:
            if not (orig & (1 << newm.power_bit)):
                try_write(newm.power_flag, model.build_off1(orig, newm, True, orig_mode))
            try_write(newm.mode_flag, model.build_off1(orig, newm, True, orig_mode))
        print("  · 已尝试恢复原状态 0x%02x" % orig)
    except Exception:
        pass
    print("  最终：power_flag=0x%04x mode_flag=0x%04x" % (pflag, mflag))
    return model.Mapping(mapping.power_bit, mapping.high_bit, mapping.auto_bit, pflag, mflag).normalize(), pflag is not None, mflag is not None


# ─────────────────────────── MQTT 测试 ───────────────────────────


def test_mqtt(host, port, transport, ws_path, user, password):
    try:
        import paho.mqtt.client as mqtt
    except ImportError:
        return False, "本机没有装 paho-mqtt，无法测试（桥接服务也需要它）"
    ok = {"v": None}

    def on_connect(c, u, fl, rc, props=None):
        ok["v"] = rc
        try:
            c.disconnect()
        except Exception:
            pass

    try:
        kw = {"client_id": "nedfon-wizard-probe-%d" % int(time.time()), "transport": transport}
        if hasattr(mqtt, "CallbackAPIVersion"):
            kw["callback_api_version"] = mqtt.CallbackAPIVersion.VERSION2
        c = mqtt.Client(**kw)
        if transport == "websockets":
            c.ws_set_options(path=ws_path)
        if user:
            c.username_pw_set(user, password or None)
        c.on_connect = on_connect
        c.connect(host, port, 5)
        c.loop_start()
        t0 = time.time()
        while ok["v"] is None and time.time() - t0 < 5:
            time.sleep(0.1)
        c.loop_stop()
        if ok["v"] == 0:
            return True, "MQTT 连接成功（%s:%s %s）" % (host, port, transport)
        return False, "MQTT 被拒绝 rc=%s" % ok["v"]
    except Exception as e:
        return False, "MQTT 连接失败: %s" % e


# ─────────────────────────── 配置文件生成 ───────────────────────────


def render_config_ini(p):
    """把向导收集到的参数渲染成 config.ini 文本。"""
    lines = []
    add = lines.append
    add("# 由 nedfon-ha 向导生成（v%s）  时间：%s" % (__version__, time.strftime("%Y-%m-%d %H:%M:%S")))
    add("# 手动修改本文件后：sudo systemctl restart nedfon-bridge")
    add("")
    add("[device]")
    add("# 设备局域网 IP（建议在路由器/光猫里把设备 MAC 固定为这个 IP）")
    add("host = %s" % p["host"])
    add("port = %d" % p["port"])
    add("")
    add("[mqtt]")
    add("host = %s" % p["mqtt_host"])
    add("port = %d" % p["mqtt_port"])
    add("# tcp（1883/8883 等）或 websockets（8083/8084/9001 等）")
    add("transport = %s" % p["transport"])
    add("ws_path = %s" % p["ws_path"])
    add("username = %s" % p["mqtt_user"])
    add("password = %s" % p["mqtt_pass"])
    add("topic = %s" % p["prefix"])
    add("")
    add("[bridge]")
    add("heartbeat_sec = 4")
    add("poll_interval_sec = 30")
    add("# 是否开放 RAW 调试入口（{\"raw\":\"0x95\",\"flags\":\"0x0010\"}）。默认 false；仅调试时临时开")
    add("raw_debug = false")
    add("")
    add("[mapping]")
    add("# off1 位图：bit0=开关、bit4=高速、bit5=自动（用向导手机 App 核对后自动填写）")
    add("power_bit = %d" % p["power_bit"])
    add("high_bit = %d" % p["high_bit"])
    add("auto_bit = %d" % p["auto_bit"])
    add("# 写开关 / 写档位时用的机智云 attr_flags（数据点位图）")
    add("power_flag = 0x%04x" % p["power_flag"])
    add("mode_flag = 0x%04x" % p["mode_flag"])
    add("")
    add("[ha]")
    add("# true = 自动发布 MQTT Discovery（HA 添加 MQTT 集成后自动出现实体，无需改 YAML）")
    add("discovery = %s" % ("true" if p["discovery"] else "false"))
    add("discovery_prefix = %s" % p["discovery_prefix"])
    add("node_id = %s" % p["node_id"])
    add("name = %s" % p["device_name"])
    add("manufacturer = %s" % p["manufacturer"])
    add("model = %s" % p["model"])
    add("area = %s" % p["area"])
    add("")
    return "\n".join(lines)


def render_unit(target_dir, python_bin):
    return (
        "[Unit]\n"
        "Description=Nedfon fresh air (Gizwits GAgent LAN) to MQTT bridge\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        "WorkingDirectory=%s\n"
        "ExecStart=%s -u -m nedfon_ha.bridge -c %s/config.ini\n"
        "Restart=always\n"
        "RestartSec=5\n"
        "Environment=PYTHONUNBUFFERED=1\n"
        "StandardOutput=journal\n"
        "StandardError=journal\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    ) % (target_dir, python_bin, target_dir)


# ─────────────────────────── 部署 ───────────────────────────


def _run(cmd, check=False):
    print("  $ " + " ".join(cmd))
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.stdout.strip():
            print("    " + r.stdout.strip().replace("\n", "\n    ")[:1200])
        if r.returncode != 0:
            err = (r.stderr or "").strip()
            if err:
                print("    ! " + err.replace("\n", "\n    ")[:800])
            if check:
                raise SystemExit("命令失败: " + " ".join(cmd))
        return r.returncode
    except FileNotFoundError:
        if check:
            raise SystemExit("找不到命令: " + cmd[0])
        return 127


def deploy(p, target_dir, dry_run=False):
    pkg_src = Path(__file__).resolve().parent
    target = Path(target_dir)
    if dry_run:
        print("\n[dry-run] 将写入目录: %s" % target)
    target.mkdir(parents=True, exist_ok=True)

    # 1) 复制包
    dst_pkg = target / "nedfon_ha"
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
    if dst_pkg.exists():
        shutil.rmtree(dst_pkg)
    shutil.copytree(pkg_src, dst_pkg, ignore=ignore)
    print("  ✓ 已复制模块 → %s" % dst_pkg)

    # 2) config.ini
    cfg_text = render_config_ini(p)
    cfg_path = target / "config.ini"
    cfg_path.write_text(cfg_text, encoding="utf-8")
    try:
        os.chmod(cfg_path, 0o600)
    except OSError:
        pass
    print("  ✓ 已写入 %s" % cfg_path)

    # 3) HA YAML（始终生成一份备用；discovery=true 时一般用不到）
    ycfg = {"prefix": p["prefix"], "device": {
        "node_id": p["node_id"], "name": p["device_name"], "manufacturer": p["manufacturer"],
        "model": p["model"], "area": p["area"]}}
    yaml_path = target / "ha_mqtt.yaml"
    yaml_path.write_text(ha_yaml.yaml_snippet(ycfg), encoding="utf-8")
    print("  ✓ 已生成 HA YAML 备用文件 %s" % yaml_path)

    unit_text = render_unit(str(target), sys.executable or "/usr/bin/python3")
    unit_local = target / "nedfon-bridge.service"
    unit_local.write_text(unit_text, encoding="utf-8")
    print("  ✓ 已生成 systemd 单元 %s" % unit_local)

    if dry_run:
        print("\n[dry-run] 未改动系统（不安装 systemd 服务、不启动进程）。")
        print("[dry-run] 生成结果在: %s" % target)
        return

    if IS_WIN:
        print("\n当前系统是 Windows：以上文件已生成到 %s。" % target)
        print("请把整个目录拷到 Linux 宿主机后执行：")
        print("  sudo cp nedfon-bridge.service %s && sudo systemctl daemon-reload && sudo systemctl enable --now %s" % (UNIT_PATH, UNIT_NAME))
        return

    root = getattr(os, "geteuid", lambda: -1)() == 0
    if not root:
        print("\n当前不是 root：已把文件写到 %s，但 systemd 需要 root 才能安装。" % target)
        print("请再执行：")
        print("  sudo cp %s %s" % (unit_local, UNIT_PATH))
        print("  sudo systemctl daemon-reload && sudo systemctl enable --now %s" % UNIT_NAME)
        return

    # 4) 安装 systemd 服务
    if not Path("/run/systemd/system").exists():
        print("\n未检测到 systemd（容器环境？），跳过服务安装。可手动运行：")
        print("  cd %s && python3 -m nedfon_ha.bridge -c %s/config.ini" % (target, target))
        return
    print("\n部署 systemd 服务：")
    shutil.copy2(unit_local, UNIT_PATH)
    print("  ✓ 已安装 %s" % UNIT_PATH)
    _run(["systemctl", "daemon-reload"], check=True)
    _run(["systemctl", "enable", UNIT_NAME])
    _run(["systemctl", "restart", UNIT_NAME])
    time.sleep(3)
    _run(["systemctl", "is-active", UNIT_NAME])
    print("\n最近日志（journalctl -u %s -n 15 --no-pager）：" % UNIT_NAME)
    _run(["journalctl", "-u", UNIT_NAME, "-n", "15", "--no-pager"])


# ─────────────────────────── 子命令：install ───────────────────────────


def cmd_install(args):
    total = 8
    print("=" * 64)
    print(" 绿岛风/机智云新风 → Home Assistant 接入向导  (nedfon-ha v%s)" % __version__)
    print("=" * 64)

    # 1 环境检查
    _step(1, total, "环境检查")
    print("Python: %s (%s)" % (sys.version.split()[0], sys.executable))
    try:
        import paho.mqtt.client  # noqa: F401
        print("paho-mqtt: 已安装 ✓")
    except ImportError:
        print("paho-mqtt: 未安装 ✗（桥接必须）。建议先执行：")
        print("  apt-get install -y python3-paho-mqtt   # 或 pip install paho-mqtt")
        if not args.dry_run and not _ask_yes("仍然继续向导（稍后你会补装）？", True):
            return 1

    # 如果已有旧服务，先停掉（设备只允许一个本地连接）
    if not args.dry_run and not IS_WIN and shutil.which("systemctl"):
        r = subprocess.run(["systemctl", "is-active", UNIT_NAME], capture_output=True, text=True)
        if r.stdout.strip() == "active":
            print("检测到已在运行的 %s，为避免抢设备连接，向导需要先停掉它。" % UNIT_NAME)
            if _ask_yes("现在停止服务？", True):
                _run(["systemctl", "stop", UNIT_NAME])

    # 2 定位设备
    _step(2, total, "定位新风设备（GAgent LAN，默认 TCP 12416）")
    host = args.host or ""
    if not host:
        print("当前主机网卡 IP: %s" % (local_ip() or "未知"))
        host = _ask("设备 IP（直接回车=自动扫描当前网段）", "")
        if not host:
            print("正在扫描当前网段开放 12416 端口的主机 ...")
            cands = scan_lan(port=args.port)
            if not cands:
                print("没扫到。请确认设备与这边同一网段，或手动输入 IP（设备 IP 可在路由器/光猫 DHCP 列表里按 MAC 查）。")
                host = _ask("设备 IP", "")
            else:
                print("发现 %d 个候选：" % len(cands))
                good = []
                for ip in cands:
                    try:
                        st = probe_host(ip, args.port, 2.0)
                        print("  %-15s GAgent 握手成功  off1=0x%02x" % (ip, st[1]))
                        good.append(ip)
                    except gizwits.GAgentError as e:
                        print("  %-15s 不是 GAgent 或连不上: %s" % (ip, e))
                if len(good) == 1:
                    host = good[0]
                    print("→ 选择 %s" % host)
                elif good:
                    host = _ask("请输入要接入的设备 IP（上面绿色的）", good[0])
                else:
                    host = _ask("请手动输入设备 IP", "")
    if not host:
        print("未指定设备 IP，退出。")
        return 1

    print("校验设备 %s:%d ..." % (host, args.port))
    st = None
    for attempt in range(3):
        try:
            st = probe_host(host, args.port, 3.0)
            break
        except gizwits.GAgentError as e:
            print("  尝试 %d/3 失败: %s" % (attempt + 1, e))
            time.sleep(1.0)
    if st is None:
        print("无法与设备握手。请检查：① IP 是否正确 ② 手机 App 是否正连着设备（关掉 App 再试） ③ 端口 12416")
        return 1
    print("握手成功：passcode 动态获取 ✓  off1=0x%02x  整块=%s" % (st[1], st.hex(" ")))
    print("  解码：%s" % json.dumps(model.decode_state(st), ensure_ascii=False))

    # 3 位图核对
    _step(3, total, "核对档位位图（开关 bit / 高速 bit / 自动 bit）")
    print("默认值：%s" % json.dumps(model.Mapping().to_dict()))
    mapping = model.Mapping()
    samples = {}
    if args.yes or _ask_yes("用手机 App 逐档核对位图（推荐，约 1 分钟）？", True):
        mapping2, samples = guide_mapping(host, args.port, mapping)
        mapping = mapping2
    if _ask_yes("手工修改位图 / flags 默认值？", False):
        mapping = ask_manual_mapping(mapping)

    # 4 探测 attr_flags
    _step(4, total, "确认写入用的 attr_flags（写开关 / 写档位）")
    print("当前：power_flag=0x%04x mode_flag=0x%04x" % (mapping.power_flag, mapping.mode_flag))
    if _ask_yes("自动探测 attr_flags？（会短暂开关机/切档，每个候选约 1.5 秒）", False):
        mapping, _, _ = probe_flags(host, args.port, mapping, samples)

    # 5 MQTT
    _step(5, total, "MQTT Broker（Home Assistant 用的那个）")
    mqtt_host = args.mqtt_host or _ask("MQTT 主机", "127.0.0.1")
    mqtt_port = int(_ask("MQTT 端口", "1883") or 1883)
    default_tr = "websockets" if mqtt_port in (8083, 8084, 9001) else "tcp"
    tr = _ask("传输方式 tcp/websockets", default_tr).lower()
    transport = "websockets" if tr.startswith("w") else "tcp"
    ws_path = _ask("WebSocket 路径", "/mqtt") if transport == "websockets" else "/mqtt"
    mqtt_user = _ask("MQTT 用户名（可空）", "")
    mqtt_pass = _ask("MQTT 密码（可空）", "")
    prefix = _ask("MQTT topic 前缀", "nedfon")
    if not args.dry_run:
        if _ask_yes("测试 MQTT 连接？", True):
            ok, msg = test_mqtt(mqtt_host, mqtt_port, transport, ws_path, mqtt_user, mqtt_pass)
            print(("  ✓ " if ok else "  ✗ ") + msg)
            if not ok and not _ask_yes("连接失败，仍然继续？", False):
                return 1

    # 6 HA 实体参数
    _step(6, total, "Home Assistant 设备与实体命名")
    node_id = _ask("设备 node_id（唯一标识，英文）", "nedfon_qfa")
    device_name = _ask("设备名", "绿岛风新风")
    manufacturer = _ask("厂商", "绿岛风")
    dev_model = _ask("型号", "QFA-D250P-Y")
    area = _ask("区域", "阳台")
    discovery = _ask_yes("自动发布 MQTT Discovery（推荐；否则用生成的 ha_mqtt.yaml 手写实体）？", True)

    # 7 汇总确认
    _step(7, total, "确认配置")
    p = {
        "host": host, "port": args.port,
        "mqtt_host": mqtt_host, "mqtt_port": mqtt_port, "transport": transport, "ws_path": ws_path,
        "mqtt_user": mqtt_user, "mqtt_pass": mqtt_pass, "prefix": prefix,
        "power_bit": mapping.power_bit, "high_bit": mapping.high_bit, "auto_bit": mapping.auto_bit,
        "power_flag": mapping.power_flag, "mode_flag": mapping.mode_flag,
        "discovery": discovery, "discovery_prefix": "homeassistant",
        "node_id": node_id, "device_name": device_name, "manufacturer": manufacturer,
        "model": dev_model, "area": area,
    }
    for k, v in p.items():
        show = "***" if k == "mqtt_pass" and v else v
        print("  %-14s = %s" % (k, show))
    if not args.yes and not _ask_yes("\n以上无误，开始生成/部署？", True):
        print("已取消。")
        return 1

    # 8 部署
    _step(8, total, "生成文件并部署")
    target = args.output_dir or _ask("安装目录", "/opt/nedfon-bridge")
    deploy(p, target, dry_run=args.dry_run)

    # 后续指引
    _hr()
    print("接下来在 Home Assistant 里：")
    if discovery:
        print("  1) 设置 → 设备与服务 → 添加集成 → MQTT（若还没有）：broker 填 %s，端口 %d%s"
              % (mqtt_host, mqtt_port,
                 ("，WebSocket 路径 " + ws_path) if transport == "websockets" else ""))
        print("  2) 若 MQTT 集成已存在，直接重启 HA 或等桥接连上后，MQTT 集成里会出现新设备「%s」。" % device_name)
        print("     实体：新风 开关 / 新风 运行模式 / 新风 运行状态 / 室内 PM2.5 / 室外 PM2.5（诊断类默认禁用）")
    else:
        print("  1) 把 %s/ha_mqtt.yaml 的内容合并进 configuration.yaml 的 mqtt: 段（注意缩进对齐）" % target)
        print("  2) 校验并重启 HA：hass --script check_config -c /config && docker restart homeassistant")
        print("  3) 设置 → 设备与服务 → MQTT：添加 broker %s:%d%s"
              % (mqtt_host, mqtt_port, ("（WebSocket 路径 %s）" % ws_path) if transport == "websockets" else ""))
    print("  3) 手机 App 与桥接只能二选一占设备连接：用完 App 记得退出，让桥接能连上。")
    print("  4) 建议在路由器/光猫给设备 MAC 固定 DHCP → %s，避免 IP 变化。" % host)
    print("\n常用命令：")
    print("  systemctl status nedfon-bridge        # 服务状态")
    print("  journalctl -u nedfon-bridge -f        # 实时日志")
    print("  systemctl restart nedfon-bridge       # 改完 config.ini 后重启")
    print("  python3 -m nedfon_ha.wizard probe --host %s   # 诊断" % host)
    return 0


# ─────────────────────────── 子命令：probe / scan / gen-yaml ───────────────────────────


def cmd_probe(args):
    print("目标：%s:%d" % (args.host, args.port))
    t0 = time.time()
    try:
        c = gizwits.GAgentClient(args.host, args.port, args.timeout)
        c.connect()
        print("握手/登录成功 ✓  passcode=%s  耗时 %.2fs" % (c.passcode, time.time() - t0))
        st = c.read_state()
        c.close()
    except gizwits.GAgentError as e:
        print("失败 ✗: %s" % e)
        return 1
    if not st:
        print("读状态失败 ✗")
        return 1
    m = model.Mapping(args.power_bit, args.high_bit, args.auto_bit, args.power_flag, args.mode_flag).normalize()
    d = model.decode_state(st, m)
    print("状态块(22B)：%s" % st.hex(" "))
    print("解码：")
    for k in ("power", "mode", "off1", "desc"):
        print("  %-6s = %s" % (k, d[k]))
    print("  raw    = %s" % d["raw"])
    print("  各字节：%s" % "  ".join("st[%d]=%d(0x%02x)" % (i, st[i], st[i]) for i in range(len(st))))
    return 0


def cmd_scan(args):
    print("提示：仅扫描本机所在 /24 网段，请确认网段内设备归你所有或已获授权。")
    print("本机 IP: %s，扫描 TCP %d ..." % (local_ip(), args.port))
    hosts = scan_lan(args.port)
    if not hosts:
        print("没有开放 %d 的主机。" % args.port)
        return 1
    for h in hosts:
        try:
            st = probe_host(h, args.port, 2.0)
            print("  %-15s GAgent ✓  off1=0x%02x" % (h, st[1]))
        except gizwits.GAgentError as e:
            print("  %-15s 端口开着但不是 GAgent（%s）" % (h, e))
    return 0


def cmd_gen_yaml(args):
    cfg = {"prefix": args.prefix, "device": {
        "node_id": args.node_id, "name": args.name, "manufacturer": args.manufacturer,
        "model": args.model, "area": args.area}}
    text = ha_yaml.yaml_snippet(cfg)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print("已写入 %s" % args.output)
    else:
        print(text)
    return 0


# ─────────────────────────── 入口 ───────────────────────────


def build_parser():
    ap = argparse.ArgumentParser(prog="nedfon-ha", description="绿岛风新风（机智云 GAgent LAN）→ Home Assistant 接入向导 v%s" % __version__)
    sub = ap.add_subparsers(dest="cmd")

    pi = sub.add_parser("install", help="交互式安装向导")
    pi.add_argument("--host", help="设备 IP（不给则自动扫描）")
    pi.add_argument("--port", type=int, default=gizwits.DEFAULT_PORT)
    pi.add_argument("--mqtt-host", help="MQTT 主机（不给则向导里问）")
    pi.add_argument("--output-dir", help="安装目录（默认 /opt/nedfon-bridge）")
    pi.add_argument("--dry-run", action="store_true", help="只生成文件，不装服务")
    pi.add_argument("--yes", action="store_true", help="全部用默认值/不再确认")
    pi.set_defaults(func=cmd_install)

    pp = sub.add_parser("probe", help="诊断：握手+读状态+解码")
    pp.add_argument("--host", required=True)
    pp.add_argument("--port", type=int, default=gizwits.DEFAULT_PORT)
    pp.add_argument("--timeout", type=float, default=3.0)
    for k, dv in [("power-bit", 0), ("high-bit", 4), ("auto-bit", 5)]:
        pp.add_argument("--" + k, type=int, default=dv)
    pp.add_argument("--power-flag", type=lambda x: int(x, 0), default=0x0001)
    pp.add_argument("--mode-flag", type=lambda x: int(x, 0), default=0x0010)
    pp.set_defaults(func=cmd_probe)

    ps = sub.add_parser("scan", help="扫描本机所在 /24 网段内的 GAgent 设备（仅限自有设备）")
    ps.add_argument("--port", type=int, default=gizwits.DEFAULT_PORT)
    ps.set_defaults(func=cmd_scan)

    pg = sub.add_parser("gen-yaml", help="生成 HA mqtt: YAML 片段")
    pg.add_argument("--prefix", default="nedfon")
    pg.add_argument("--node-id", default="nedfon_qfa")
    pg.add_argument("--name", default="绿岛风新风")
    pg.add_argument("--manufacturer", default="绿岛风")
    pg.add_argument("--model", default="QFA-D250P-Y")
    pg.add_argument("--area", default="阳台")
    pg.add_argument("-o", "--output", help="输出文件（不给则打印）")
    pg.set_defaults(func=cmd_gen_yaml)
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "func", None):
        ap.print_help()
        return 1
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
