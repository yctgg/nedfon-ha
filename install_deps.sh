#!/usr/bin/env bash
# 自适应安装 paho-mqtt（适配 Debian/Ubuntu/Rocky/Alpine）
# 用法：PYTHON_BIN=python3 MQTT_PKG=paho-mqtt bash install_deps.sh
set -u

PYTHON_BIN="${PYTHON_BIN:-python3}"
MQTT_PKG="${MQTT_PKG:-paho-mqtt}"

echo "== 探测 Python =="
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "未找到 $PYTHON_BIN，请设置 PYTHON_BIN=/path/to/python3" >&2
  exit 1
fi
"$PYTHON_BIN" --version

if "$PYTHON_BIN" -c "import paho.mqtt.client" >/dev/null 2>&1; then
  echo "paho-mqtt 已安装，无需操作"
  exit 0
fi

install_ok=0

# 优先走系统包管理器（Python）
if command -v apt-get >/dev/null 2>&1; then
  echo "== 使用 apt 安装 python3-paho-mqtt =="
  apt-get update && apt-get install -y python3-paho-mqtt && install_ok=1
elif command -v dnf >/dev/null 2>&1; then
  echo "== 使用 dnf 安装 python3-paho-mqtt =="
  dnf install -y python3-paho-mqtt && install_ok=1
elif command -v yum >/dev/null 2>&1; then
  echo "== 使用 yum 安装 python3-paho-mqtt =="
  yum install -y python3-paho-mqtt && install_ok=1
elif command -v apk >/dev/null 2>&1; then
  echo "== 使用 apk 安装 py3-paho-mqtt =="
  apk add --no-cache py3-paho-mqtt && install_ok=1
fi

# 系统包不可用或失败时，回退到 python -m pip
if [ "$install_ok" -ne 1 ]; then
  echo "== 回退到 $PYTHON_BIN -m pip =="
  if ! "$PYTHON_BIN" -m pip --version >/dev/null 2>&1; then
    echo "无 pip 模块，尝试 ensurepip"
    "$PYTHON_BIN" -m ensurepip --upgrade || true
  fi
  if "$PYTHON_BIN" -m pip install "$MQTT_PKG"; then
    install_ok=1
  elif "$PYTHON_BIN" -m pip install --break-system-packages "$MQTT_PKG"; then
    install_ok=1
  fi
fi

echo "== 验证 =="
if "$PYTHON_BIN" -c "import paho.mqtt.client as mqtt; print('OK: paho-mqtt 可导入')"; then
  exit 0
else
  echo "安装失败" >&2
  exit 1
fi
