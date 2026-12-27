# nedfon-ha —— 绿岛风新风（机智云 GAgent LAN）接入 Home Assistant 通用工具包

把绿岛风 P 型全热新风交换机（QFA-D250P-F/Y 等，机智云 / GAgent 方案）通过**局域网直连**接入 Home Assistant：  
不经过厂商云、不依赖涂鸦/机智云 App，一个常驻桥接设备（如：NAS、Linux）把绿岛风新风机运行状态与控制映射成MQTT，再交给Home Assistant。  

带**交互式安装向导**：自动扫设备、核对档位位图、探测写入 flag、生成配置、装成systemd服务、可选MQTT Discovery自动建设备。

> 已在绿岛风 QFA-D250P-Y（ESP8266 TYWE3S 模组，TCP 12416）上实测通过：开关机、低/高/自动档切换、状态回读、PM2.5 上报。  
> 尚未在其他型号/固件上验证；位图与 `attr_flags` 都可以配置或由向导实测推导，换型号时按向导走一遍即可（见「适配其他型号」）。

> **非官方项目**：本项目为第三方开源工具，与绿岛风（Nedfon）、机智云（Gizwits）及 Home Assistant 官方均无关联，未获其背书。协议依据为厂商公开资料，详见文末「协议依据与合规声明」。
---
## 1. 能做什么

| 能力    | 说明                                             |
| ----- | ---------------------------------------------- |
| 开关新风  | HA 的 `switch`，开机/关机                            |
| 运行模式  | HA 的 `select`：`low` 低速 / `high` 高速 / `auto` 自动 |
| 运行状态  | 中文一句话：`高速运行 · 室内 PM2.5 8 · 室外 PM2.5 23`        |
| PM2.5 | 室内（第 20 字节）、室外（第 2 字节），`µg/m³`                 |
| 原始字节  | 其余数据点原样上报，默认关闭的诊断传感器（用到再开）                     |
| 设备分组  | 所有实体自动归到一台设备（名称/厂商/型号/区域向导里填）                  |
| 零云依赖  | 设备本地 TCP 12416，动态取 passcode 登录，4 秒心跳保活         |

---

## 2. 目录结构

```
nedfon-ha/
├─ nedfon_ha/
│  ├─ gizwits.py    机智云 GAgent 局域网协议最小实现（纯标准库）
│  ├─ model.py      状态解码 / off1 位图编码 / 位图自动推导
│  ├─ bridge.py     常驻桥接：GAgent LAN ↔ MQTT（HA 实体数据源 + MQTT Discovery）
│  ├─ ha_yaml.py    HA YAML 片段 & MQTT Discovery 载荷生成
│  └─ wizard.py     交互式向导（install / probe / scan / gen-yaml）
├─ examples/
│  ├─ config.ini.example
│  └─ ha_mqtt.yaml.example
├─ tests/           单元测试 + 假设备（fake_gagent.py）端到端测试
├─ install_deps.sh  自适应安装 paho-mqtt（apt/dnf/yum/apk/pip）
├─ LICENSE          MIT
├─ NOTICE           协议依据、商标与依赖声明
└─ README.md
```

依赖：Python ≥ 3.8；运行时仅需 `paho-mqtt`（协议层与向导的探测部分纯标准库）。

---

## 3. 思路：为什么能接、怎么接

### 3.1 设备侧：机智云 GAgent 局域网协议

绿岛风这类机器内部是机智云的 WiFi 模组（GAgent），它在局域网里开 TCP `12416`，设备上电后广播自己，  
App 与局域网工具都走这一套明文私有协议：

```
帧 = 00 00 00 03 + varint(长度) + 00 + cmd(2B) + payload(2B 大端 cmd)
```

| cmd                 | 作用         | 说明                                                   |
| ------------------- | ---------- | ---------------------------------------------------- |
| `0x0006` / `0x0007` | 取 passcode | 应答 payload 的最后 10 字节是本次会话的明文密码（动态，每次连接不同）            |
| `0x0008` / `0x0009` | 登录         | payload `00 0A + passcode`；应答末字节 0 = 成功              |
| `0x0015`            | 心跳         | 约每 4 秒一次                                             |
| `0x0090` / `0x0091` | 读状态        | 应答 `03/04 + 22 字节数据点块`（下称状态块）                        |
| `0x0093` / `0x0094` | 写数据点       | payload = `sn(4B) + 01 + attr_flags(2B) + 数据点块(22B)` |

**关键认知：`attr_flags` 不是「大端属性号」，而是「本次写作用于哪些可写数据点的位图」**。  
设备固件按位只接受它认识的数据点：

- `0x0001`（bit0）= **开关**数据点：只处理状态块 `st[1]` 的 bit0（开机/关机）
- `0x0010`（bit4）= **档位**数据点：只处理 `st[1]` 的 bit4/bit5（低=00、高=10、自动=01）
- 用 `0x0001` 去写 `0x95`（高速）时，设备只取了 bit0，bit4 被当空气 —— 这就是「手机 App 能切档、自己写没反应」的根因。
- 写协议是**整块覆盖**，所以必须**读改写**：先读当前状态块 → 只改开关位/档位位 → 其余字节（包括 `st[1]` 里的杂位 bit7/bit2）原样保留。  
  整字节写死基线只会被设备回滚。

### 3.2 设备侧：状态块（22 字节）的已知含义

```
st[0]  常量 0x01
st[1]  off1：运行位图。bit0=开关；bit4=高速；bit5=自动；bit4/5 都为 0 即低速
               bit7/bit2 恒为 1、bit6 恒为 0（设备杂位，写回必须保留）
st[2]  室外 PM2.5 (µg/m³)
st[14] 设备时钟的「分钟」字节（每分钟 +1，59 归零；建议不做实体或默认禁用）
st[20] 室内 PM2.5 (µg/m³)
其余   未知 / 传感器占位（v03、v06、v18 等，见 tests 与源码注释）
```

实测的四个档位字节：关 `0x84`、低速 `0x85`、高速 `0x95`、自动 `0xa5`。

### 3.3 桥接侧：数据流

```
             TCP 12416（明文、单连接）                MQTT（1883 / 8083 WS）
┌────────────┐  0x0006/7 取 passcode   ┌──────────────┐   nedfon/state   ┌──────────────┐
│ 绿岛风新风  │◄──────────────────────►│  nedfon_ha   │────────────────►│  EMQX /      │
│ (GAgent)   │  0x0090 读  / 0x0093 写 │   bridge     │◄────────────────│  Mosquitto   │
└────────────┘  心跳 / 状态推送         └──────────────┘  nedfon/command  └──────┬───────┘
                                                                                  │
                                                          MQTT Discovery / YAML   ▼
                                                                           ┌──────────────┐
                                                                           │ Home Assistant│
                                                                           └──────────────┘
```

- `nedfon/state`（retain）：JSON，含 `power/mode/off1/raw/v02…v20/desc`
- `nedfon/power/state`、`nedfon/mode/state`（retain）：`ON/OFF`、`low/high/auto/off`
- `nedfon/raw/<字段>`（retain）：单个原始字节  
  |  |  |  |  
  | --- | --- | --- |
- `nedfon/command`：HA → 桥接，JSON：`{"power":"on"}`、`{"power":"off"}`、`{"mode":"low|high|auto"}`
- `nedfon/availability`：LWT，`online/offline`
- 可选 `homeassistant/<component>/<node_id>/<obj>/config`：MQTT Discovery，加了 MQTT 集成就自动出实体与设备分组

桥接内部：单线程主循环（MQTT 用 paho 后台线程）——优先处理命令队列，平时 0.4s 轮询设备推送、4 秒心跳、30 秒主动读一次状态兜底；  
断线自动重连，状态一变就发布。

---

## 4. 快速开始

### 4.1 前置条件

1. 一台常开 Linux（NAS / 小主机 / 树莓派 / Docker 宿主机都行；本机实测环境为 RockLinux 10 + Docker 跑 HA 与 EMQX），  
   与新风设备**同一局域网**，能访问设备的 TCP 12416。
2. Home Assistant 已安装 MQTT 集成（没有的话：设置 → 设备与服务 → 添加集成 → MQTT，填 broker 地址/端口）。
3. `paho-mqtt`：`sudo bash install_deps.sh`（自动挑 apt/dnf/apk/pip）。
4. **手机 App 先退到后台/关掉**：设备同时只接受一个本地连接；App 占着时向导/桥接会连不上。
5. 建议在路由器/光猫给设备的 MAC 固定一个静态 IP（向导第 2 步会提醒你记下来）。

### 4.2 三步接入

```bash
# ① 在工具包目录里跑向导（root 或 sudo 才能装 systemd 服务；不加也行，会打印后续命令）
python3 -m nedfon_ha.wizard install

# ② Home Assistant：设置 → 设备与服务 → MQTT 集成 → 应该出现新设备「绿岛风新风」
#    （首次加 MQTT 集成的，broker 填向导里填的地址/端口；WebSocket 时路径填 /mqtt）

# ③ 测试：开关一次，运行模式切 高速 → 低速 → 自动，看设备是否跟着变
```

就这些。向导会自动把包复制到安装目录、写 `config.ini`、装 `nedfon-bridge.service` 并启动，末尾打印状态与日志。

**不用 systemd / 不想一键装？**

```bash
python3 -m nedfon_ha.wizard install --dry-run --output-dir ./out   # 只生成文件
cd ./out && python3 -m nedfon_ha.bridge -c ./config.ini             # 手动前台跑
```

Windows 上（比如先在笔记本上试）：`--dry-run` 或直接 `python -m nedfon_ha...` 只生成文件并打印你要拷到 Linux 宿主机上的命令。

### 4.3 向导 8 步都问什么（变量总表）

| 步骤              | 内容                                                                            | 默认/提示                                                         |
| --------------- | ----------------------------------------------------------------------------- | ------------------------------------------------------------- |
| 1 环境检查          | Python 版本、paho-mqtt；自动停掉在跑的旧服务（防抢设备连接）                                        | —                                                             |
| 2 定位设备          | 直接填 IP，或回车**自动扫描当前网段 12416 端口**并逐个握手验证                                        | 自动挑出唯一 GAgent 设备                                              |
| 3 核对位图          | 按提示用手机 App 依次切 关/低/高/自动，每步回车，向导读 `off1` 字节自动反推 bit0/bit4/bit5                 | 推荐「是」；不想切 App 可跳过用默认，或手工填 bit                                 |
| 4 探测 attr_flags | 想换型号/固件时自动扫一遍「写开关/写档位」的 flag（0x0001/0x0010…），会短暂开关机                           | 默认否；已知同款可跳过                                                   |
| 5 MQTT          | 主机/端口/传输方式(tcp 或 websockets)/ws 路径/用户名/密码/topic 前缀                            | `127.0.0.1 1883 tcp nedfon`；端口 8083/8084/9001 自动推荐 websockets |
| 6 HA 实体         | node_id、设备名、厂商、型号、区域、是否 MQTT Discovery                                        | `nedfon_qfa / 绿岛风新风 / 绿岛风 / QFA-D250P-Y / 阳台 / 是`             |
| 7 确认            | 参数汇总表（密码打码）                                                                   | —                                                             |
| 8 生成/部署         | 复制 `nedfon_ha/`、写 `config.ini`、生成 `ha_mqtt.yaml` 备用；是 root 且有 systemd 就装服务并启动 | 输出 `systemctl is-active` 与最近日志                                |

可选参数（脚本化批量部署）：

```bash
python3 -m nedfon_ha.wizard install --host 192.168.1.50 --port 12416 \
        --mqtt-host 192.168.1.10 --output-dir /opt/nedfon-bridge --dry-run
python3 -m nedfon_ha.wizard install --yes --host 192.168.1.50 --mqtt-host 192.168.1.10   # 全部默认，不确认
```

### 4.4 手工写 YAML 的老路（不用 Discovery 时）

向导/桥接会生成 `ha_mqtt.yaml`（`discovery = false` 时只靠它）：

- 把内容**合并进** `configuration.yaml` 的 `mqtt:` 段：已有 `mqtt:` 就只取 `switch:`/`select:`/`sensor:` 三个列表并按现有缩进对齐（YAML 严格空格缩进）；
- 校验并重启 HA（HassOS / 容器内：`hass --script check_config -c /config`，退出码 0 即通过）；
- 之后同 4.2 的 ②③；MQTT 集成里的 broker 填向导填的地址端口。

---

## 5. 配置文件 `config.ini`

```ini
[device]
host = 192.168.1.50      # 设备固定 IP（路由器里给 MAC 绑定）
port = 12416

[mqtt]
host = 127.0.0.1
port = 8083              # 1883=TCP；8083/9001=WebSocket
transport = websockets   # tcp 或 websockets
ws_path = /mqtt
username =
password =
topic = nedfon           # 改前缀后 HA 那边的 topic 也要跟着改/重新发现（兼容旧键 topic_prefix）

[bridge]
heartbeat_sec = 4
poll_interval_sec = 30
raw_debug = false        # 默认关闭；调试时可临时改 true 开放 {"raw":"0x95","flags":"0x0010"}

[mapping]
power_bit = 0            # off1 中开关位
high_bit = 4             # off1 中高速档位位
auto_bit = 5             # off1 中自动档位位
power_flag = 0x0001      # 写开关用的 attr_flags
mode_flag = 0x0010       # 写档位用的 attr_flags

[ha]
discovery = true         # true = 自动 MQTT Discovery；false = 只用 ha_mqtt.yaml 手写实体
discovery_prefix = homeassistant
node_id = nedfon_qfa
name = 绿岛风新风
manufacturer = 绿岛风
model = QFA-D250P-Y
area = 阳台
```

改完 `config.ini` 只需 `sudo systemctl restart nedfon-bridge`。

---

## 6. 常用命令

```bash
python3 -m nedfon_ha.wizard install            # 交互向导
python3 -m nedfon_ha.wizard probe --host 192.168.1.50   # 诊断握手/读状态/解码
python3 -m nedfon_ha.wizard scan               # 扫当前网段里的 GAgent 设备
python3 -m nedfon_ha.wizard gen-yaml --prefix nedfon -o ha_mqtt.yaml
python3 -m nedfon_ha.bridge -c /opt/nedfon-bridge/config.ini   # 前台跑桥接（调试）
systemctl status|restart|stop nedfon-bridge
journalctl -u nedfon-bridge -f
```

运行自测（不需要真设备）：

```bash
python3 -m unittest discover -s tests -v
```

`tests/fake_gagent.py` 是一台按真实帧格式应答的假设备（含 `attr_flags` 语义：0x0001 只改 bit0、0x0010 只改档位位），  
可用于开发与回归。

---

## 7. 排障 FAQ

| 现象                               | 原因与处理                                                                              |
| -------------------------------- | ---------------------------------------------------------------------------------- |
| 向导「读不到设备状态 / 握手失败」               | ① IP 不对 ② **手机 App 还占着设备本地连接**（关掉 App 或退出小程序）③ 不是同一网段                              |
| 桥接日志刷卡位 `off1=0x95` 但回读还是 `0x85` | 写档位用了开关的 flag。检查 `[mapping] mode_flag = 0x0010`；老版本要确认代码里 `mode` 步骤用的是 `FLAG_MODE` |
| 设备能被 App 控制，桥接报「未取到 passcode」    | 另一个本地连接占着（App / 小程序 / 另一个桥接进程）——设备只授一个连接                                           |
| HA 下拉选了「低速」没反应                   | 选的档位与当前显示相同，前端不触发 change；选一个不同的档位                                                  |
| HA 实体显示「不可用」                     | 桥接没连上 MQTT 或没连上设备。看 `journalctl -u nedfon-bridge`：`MQTT 已连接` 和 `初始状态` 两行           |
| WebSocket 连不上 EMQX               | `transport = websockets`、`port = 8083`、`ws_path = /mqtt`；HA 的 MQTT 集成里也要填相同端口与路径   |
| 过了几天连不上了                         | 设备 DHCP 换了 IP：给 MAC 固定 IP 后改 `config.ini` 的 `host` 重启                              |
| Discovery 没出实体                   | HA MQTT 集成是否连到同一 broker；`[ha] discovery=true`；重启桥接让它重新发布（retained）                 |
| off14 每分钟刷一次活动                   | 那是设备时钟的分钟字节，诊断实体默认已禁用；在 HA 里保持「已启用」关闭即可                                            |
| 日志 `写入后回读` 与目标差 1 个字节以外的东西       | 设备固件/型号不同：跑一次向导第 3/4 步重新核对位图与 flag，写进 `[mapping]`                                  |

---

## 8. 适配其他型号 / 固件

这套方法并不只适用于 QFA-D250P 系列，凡是机智云 GAgent、TCP 12416、0x0090/0x0093 协议的设备都可以试：

1. `wizard scan` / `install` 走到「核对位图」：用 App 切四个档位，向导从 `off1` 自动反推 `power_bit/high_bit/auto_bit`；
2. 如果 App 切档位时 `off1` 变化不符合 2 位编码模型，向导会提示手工填；
3. 跑「自动探测 attr_flags」找出写开关、写档位对应的 flag（一个个候选写进去看回读）；
4. 其余数据点含义未知没关系——桥接原样上报 `raw/vNN`，按需在 `ha_yaml.py` 里加传感器即可。

---

## 9. 已知限制与未解之处

- 状态块里 `st[3]`（约 57）、`st[6]`（约 22）、`st[18]`（75~81 漂移）含义未确认；面板显示的湿度（69%）与温度（14℃ / -1℃）不在 22 字节块里，未定位。
- 写入是整块覆盖 + `attr_flags` 语义，不同固件的「可写位」可能不同（用向导第 4 步探测）。
- 设备只支持一个本地连接：手机 App 与桥接互斥；云端/定时任务不受影响。
- passcode 每次连接动态下发，无需存储；设备重启后依旧动态取。
- 本工具只读写局域网明文协议，**不经过厂商云，也不依赖 App 账号**；请勿把 `config.ini`（可能含 MQTT 密码）提交到公开仓库。

---

## 10. 卸载

```bash
sudo systemctl disable --now nedfon-bridge
sudo rm -f /etc/systemd/system/nedfon-bridge.service && sudo systemctl daemon-reload
sudo rm -rf /opt/nedfon-bridge
# HA：如果用了 MQTT Discovery，删除设备后其 retained 配置会在 broker 上残留；
# 可在 MQTT 集成里删除设备（或 MQTT Explorer 删 homeassistant/ 下相关 topic）。
```

---

## 11. 协议依据与合规声明

**协议依据**：本项目的局域网帧格式、passcode 登录、心跳与 `attr_flags` 语义，依据机智云**公开的官方文档**（[GAgent 详解](https://docs.gizwits.com/zh-cn/deviceDev/gagent_info.html)、[GAgent 教程](https://devdocs.gizwits.com/zh-cn/ProductDev/DevAccess/GAgentTutorial.html)）以及对自有设备的抓包验证得出。官方文档明确说明「局域网内 App 可不经云端直接与 GAgent 通信」，因此本项目实质是一个**第三方局域网客户端**：不改固件、不接入厂商云、不绕过加密。

**独立实现**：本仓库代码为独立编写，未复制任何厂商或第三方项目的源代码；[NOTICE](NOTICE) 中列出的官方开源仓库仅作协议背景参考，未复用其中代码。若你二次开发时参考了其他开源实现，请遵守其许可证（MIT / Apache 需保留声明，GPL 具有传染性）。

**使用边界（请务必遵守）**：

- 仅用于**你自己的设备**或已获所有者明确授权的设备；`wizard scan` 只扫描本机所在 `/24` 网段，请勿用于未经授权的网络探测。
- 请勿将 MQTT Broker 的 1883/8083 端口直接暴露到公网；建议设置用户名密码，或仅在局域网 / VPN（如 Tailscale）内使用。
- 写入数据点为设备既有控制面的一部分，但不同固件行为可能不同；因使用本工具导致的设备异常、数据丢失或其它损失，由使用者自行承担。
- 请勿在公开仓库提交真实的 `config.ini`、设备 IP、MAC、passcode 或 MQTT 凭据。

**免责声明**：本项目按「现状」提供，不附带任何明示或暗示的担保（详见 [LICENSE](LICENSE)）。如相关厂商对本项目有异议，欢迎通过 Issue 联系，我们会配合调整或下线相关功能。

**商标**：「绿岛风 / Nedfon」「机智云 / Gizwits」「Home Assistant」为其各自权利人的商标，本项目仅在说明兼容性时指称使用，不代表任何关联或认可。
