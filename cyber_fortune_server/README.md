# EchoSoul AI（回响灵）

开源 ESP32-S3 语音 AI 伴侣与紫微玄枢自建控制台。支持脱离官方云、MySQL 8.4 持久化、多模型 LLM（DeepSeek / Qwen / OpenAI / Gemini）、火山引擎 TTS 3.0 与实时 ASR、全双工可打断与回声过滤、长期记忆与朋友式主动定时提醒。

## 核心特性
- **自建 Web 控制台**：基于 FastAPI + MySQL 8.4，支持登录/注册（`scrypt` 哈希、限流、首账号后默认关闭公开注册）。
- **多模型 LLM 中心**：一键切换 DeepSeek / 通义千问 Qwen / OpenAI / Gemini / 自定义兼容接口，支持思考深度配置。
- **7 套人设工坊**：紫微算命师（基于 `iztro` 精确排盘）、日常聊天伙伴、虚拟伴侣、萌娃小朋友、参谋军师、情感树洞、心理陪伴。
- **火山语音 3.0 链路**：中文音色下拉、语速/音量/声调、方言自动增强、LLM 动态情绪与语气指令、`server_vad` 实时语音识别。
- **设备状态与主动提醒**：在线/几分钟前在线心跳、全双工/半双工切换、屏幕分辨率样式配置、待机状态下到点以朋友语气主动开口提醒。
- **自定义配网热点**：`EchoSoul_WIFI_<MAC后四位>`。

## 快速启动
```bash
# 1. 启动 MySQL 8.4 并创建库 echosoul_ai
# 2. 安装依赖
npm install
pip install fastapi uvicorn httpx websockets pymysql cryptography
# 3. 通过环境变量配置数据库连接（可选，默认本机 127.0.0.1 root 空密码）
export MYSQL_HOST=127.0.0.1 MYSQL_PORT=3306 MYSQL_USER=root MYSQL_PASSWORD="" MYSQL_DATABASE=echosoul_ai
# 4. 启动服务（默认 8090 端口）
python3 app.py
```

首次启动会自动建表并创建管理员账号（部署到公网后请立即在「账户与安全」修改默认密码并配置 HTTPS/WSS）。
