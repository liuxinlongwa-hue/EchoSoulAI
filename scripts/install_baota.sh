#!/usr/bin/env bash
# EchoSoul AI 宝塔面板 / Linux 一键安装脚本（适配 2C2G）
# 用法（推到 GitHub 后一行执行）：
#   curl -fsSL https://raw.githubusercontent.com/liuxinlongwa-hue/EchoSoulAI/main/scripts/install_baota.sh | bash
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/liuxinlongwa-hue/EchoSoulAI.git}"
INSTALL_DIR="${INSTALL_DIR:-/www/wwwroot/echosoul_ai}"
APP_PORT="${APP_PORT:-8090}"
DB_NAME="${DB_NAME:-echosoul_ai}"
DB_USER="${DB_USER:-echosoul_ai}"
DB_HOST="${DB_HOST:-127.0.0.1}"
DB_PORT="${DB_PORT:-3306}"

echo "=========================================="
echo "  EchoSoul AI · 一键部署向导（宝塔/Linux）"
echo "=========================================="

# 1. 安装系统依赖
echo "[1/6] 安装系统依赖（ffmpeg / libopus / python3 / git）..."
if command -v apt-get >/dev/null 2>&1; then
  apt-get update -y
  apt-get install -y git curl ca-certificates tar bzip2 python3 python3-venv python3-pip ffmpeg libopus0 libopus-dev
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y git curl ca-certificates tar bzip2 python3 python3-pip ffmpeg opus opus-devel || \
  dnf install -y git curl ca-certificates tar bzip2 python3 python3-pip opus opus-devel
elif command -v yum >/dev/null 2>&1; then
  yum install -y git curl ca-certificates tar bzip2 python3 python3-pip opus opus-devel
  command -v ffmpeg >/dev/null 2>&1 || echo "[提示] yum 未自动装上 ffmpeg，请在宝塔或 EPEL/RPMFusion 中安装。"
else
  echo "[错误] 未检测到 apt/dnf/yum，请手动安装 python3 / ffmpeg / libopus。"
  exit 1
fi

# 2. 拉取或更新代码
echo "[2/6] 拉取项目代码到 ${INSTALL_DIR}..."
if [ -d "${INSTALL_DIR}/.git" ]; then
  git -C "${INSTALL_DIR}" pull --ff-only
else
  mkdir -p "$(dirname "${INSTALL_DIR}")"
  git clone --depth=1 "${REPO_URL}" "${INSTALL_DIR}"
fi

SRV_DIR="${INSTALL_DIR}/cyber_fortune_server"
MODELS_DIR="${SRV_DIR}/models"
mkdir -p "${MODELS_DIR}"

# 3. 创建 Python 虚拟环境并安装依赖
echo "[3/6] 配置 Python 虚拟环境并安装依赖..."
if [ ! -d "${INSTALL_DIR}/.venv" ]; then
  python3 -m venv "${INSTALL_DIR}/.venv"
fi
"${INSTALL_DIR}/.venv/bin/pip" install --upgrade pip
"${INSTALL_DIR}/.venv/bin/pip" install -r "${SRV_DIR}/requirements.txt"

# 4. 自动下载轻量本地模型（Silero VAD + SenseVoiceSmall int8 + ERes2Net Large）
echo "[4/6] 检查并下载轻量本地模型（约 340MB，适合 2C2G）..."
if [ ! -f "${MODELS_DIR}/silero_vad.onnx" ]; then
  echo "  -> 下载 Silero VAD..."
  curl -fsSL -o "${MODELS_DIR}/silero_vad.onnx" \
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx"
fi

SENSE_DIR="${MODELS_DIR}/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
if [ ! -f "${SENSE_DIR}/model.int8.onnx" ] || [ ! -f "${SENSE_DIR}/tokens.txt" ]; then
  echo "  -> 下载 SenseVoiceSmall int8 (228MB)..."
  mkdir -p "${SENSE_DIR}"
  TMP_SENSE="/tmp/echosoul_sensevoice.tar.bz2"
  curl -fsSL -o "${TMP_SENSE}" \
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17.tar.bz2"
  tar -xjf "${TMP_SENSE}" -C "${MODELS_DIR}"
  rm -f "${TMP_SENSE}"
fi

if [ ! -f "${MODELS_DIR}/speaker_eres2net_large_zh.onnx" ]; then
  echo "  -> 下载 ERes2Net Large 声纹模型 (111MB)..."
  curl -fsSL -o "${MODELS_DIR}/speaker_eres2net_large_zh.onnx" \
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_eres2net_large_sv_zh-cn_3dspeaker_16k.onnx"
fi

# 5. 自动建库 + 生成 .env
echo "[5/6] 配置 MySQL 数据库与环境变量..."
ENV_FILE="${INSTALL_DIR}/.env"
if [ -f "${ENV_FILE}" ]; then
  echo "  -> 检测到已有 ${ENV_FILE}，保留原配置。"
else
  DB_PASS="${MYSQL_PASSWORD:-$(openssl rand -base64 18 | tr -dc 'A-Za-z0-9' | head -c 16)}"
  if command -v mysql >/dev/null 2>&1; then
    MYSQL_ROOT_PW="${MYSQL_ROOT_PASSWORD:-}"
    if [ -z "${MYSQL_ROOT_PW}" ] && [ -r /dev/tty ]; then
      read -r -s -p "请输入 MySQL root 密码（若本地免密直接回车）: " MYSQL_ROOT_PW < /dev/tty
      echo "" > /dev/tty
    fi
    MYSQL_ARGS=(-h"${DB_HOST}" -P"${DB_PORT}" -uroot)
    [ -n "${MYSQL_ROOT_PW}" ] && MYSQL_ARGS+=(-p"${MYSQL_ROOT_PW}")
    if mysql "${MYSQL_ARGS[@]}" -e "SELECT 1;" >/dev/null 2>&1; then
      mysql "${MYSQL_ARGS[@]}" <<SQL
CREATE DATABASE IF NOT EXISTS \`${DB_NAME}\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS '${DB_USER}'@'localhost' IDENTIFIED BY '${DB_PASS}';
CREATE USER IF NOT EXISTS '${DB_USER}'@'127.0.0.1' IDENTIFIED BY '${DB_PASS}';
GRANT ALL PRIVILEGES ON \`${DB_NAME}\`.* TO '${DB_USER}'@'localhost';
GRANT ALL PRIVILEGES ON \`${DB_NAME}\`.* TO '${DB_USER}'@'127.0.0.1';
FLUSH PRIVILEGES;
SQL
      echo "  -> 已自动创建数据库 ${DB_NAME} 与用户 ${DB_USER}。"
    else
      echo "  -> [提示] 未能用 root 自动连接 MySQL，请在宝塔「数据库」里手动建库 ${DB_NAME} 后修改 ${ENV_FILE}。"
    fi
  fi

  cat > "${ENV_FILE}" <<EOF
MYSQL_HOST=${DB_HOST}
MYSQL_PORT=${DB_PORT}
MYSQL_USER=${DB_USER}
MYSQL_PASSWORD=${DB_PASS}
MYSQL_DB=${DB_NAME}
ASR_THREADS=2
LOCAL_ASR_ENGINE=sensevoice
MIC_GAIN=1.35
VAD_THRESHOLD=0.28
VAD_MIN_SILENCE_SEC=0.26
AEC_NS_LEVEL=1
# 上线 HTTPS 后取消下面注释：
# COOKIE_SECURE=1
# 如不想用网页初始化向导设置管理员，也可取消注释指定：
# ADMIN_DEFAULT_PASSWORD=请改为强密码
EOF
  chmod 600 "${ENV_FILE}"
  echo "  -> 已生成 ${ENV_FILE}（权限 600）。"
fi

# 6. 注册 systemd 守护进程并启动
echo "[6/6] 注册并启动 systemd 服务 echosoul-ai..."
cat > /etc/systemd/system/echosoul-ai.service <<EOF
[Unit]
Description=EchoSoul AI Voice Companion Server
After=network.target mysql.service mysqld.service

[Service]
Type=simple
WorkingDirectory=${SRV_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=${INSTALL_DIR}/.venv/bin/python app.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable echosoul-ai
systemctl restart echosoul-ai

echo ""
echo "=========================================="
echo "  EchoSoul AI 部署完成！"
echo "=========================================="
echo "服务状态: systemctl status echosoul-ai"
echo "实时日志: journalctl -u echosoul-ai -f"
echo "本地端口: http://127.0.0.1:${APP_PORT}"
echo ""
echo "下一步（宝塔 Nginx 反向代理）："
echo "1. 网站 -> 添加站点 -> 反向代理目标填: http://127.0.0.1:${APP_PORT}"
echo "2. 在配置文件中添加 WebSocket 规则:"
echo "   location /ws {"
echo "       proxy_pass http://127.0.0.1:${APP_PORT};"
echo "       proxy_http_version 1.1;"
echo "       proxy_set_header Upgrade \$http_upgrade;"
echo "       proxy_set_header Connection \"upgrade\";"
echo "       proxy_set_header Host \$host;"
echo "       proxy_read_timeout 300s;"
echo "   }"
echo "3. 开启 SSL（HTTPS），浏览器打开你的域名即可看到「初始化管理员账号」向导！"
