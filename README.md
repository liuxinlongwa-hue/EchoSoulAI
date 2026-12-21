<div align="center">

![EchoSoul AI Banner](docs/assets/banner.jpg)

# EchoSoul AI（回响灵）

**开源、可自托管、支持声纹认人 + 多人房间上下文 + 全双工防回声 + MCP 热插拔的 ESP32-S3 桌面 AI 语音伴侣平台**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Hardware: ESP32-S3](https://img.shields.io/badge/Hardware-ESP32--S3%20N16R8-E7352C.svg)](https://www.espressif.com/)
[![Backend: FastAPI](https://img.shields.io/badge/Backend-FastAPI-009688.svg)](https://fastapi.tiangolo.com/)
[![Database: MySQL 8.4](https://img.shields.io/badge/Database-MySQL%208.4-4479A1.svg)](https://www.mysql.com/)
[![ASR: Paraformer-zh](https://img.shields.io/badge/ASR-Paraformer--zh%20int8-FF6F00.svg)](https://github.com/k2-fsa/sherpa-onnx)
[![Speaker ID: ERes2Net Large](https://img.shields.io/badge/Speaker%20ID-ERes2Net%20Large-6C5CE7.svg)](https://github.com/k2-fsa/sherpa-onnx)
[![Protocol: MCP](https://img.shields.io/badge/Tools-MCP%20Ready-10B981.svg)](https://modelcontextprotocol.io/)

[中文文档](README.md) | [English README](README_EN.md)

</div>

---

## ✨ 项目简介

**EchoSoul AI（回响灵）** 是一套面向 **ESP32-S3** 的完整开源 AI 语音机器人自托管平台（基于 WebSocket + Opus 双向实时音频协议）。  
相比单一的“语音问答盒子”，EchoSoul AI 专注打造**真正像人一样、能听懂谁在说话、知道谁和谁在一起、能自然打断不自言自语、还能动态挂载外部工具**的长期语音伙伴，并且对 **2C2G 低配云服务器** 做了轻量化与并发控制优化。

---

## 🚀 核心特色与亮点

### 1. 真正懂“谁在说话”：声纹认人 + 关系图谱
- **本地中文声纹识别 (`ERes2Net Large zh-cn`, 512 维)**：在后台上传音频或直接现场录音（`5s / 8s / 12s` 可选，带实时倒计时、进度条与麦克风音量指示）即可录入；同名多次录入自动平均融合。
- **临时聚类 + 聊熟主动问名入库**：未录入的新声音先在内存中聚类（`temp_1 / temp_2`），聊熟后 AI 会自然询问对方称呼并静默写入声纹库；内置**防冒充保护**（禁止自动覆盖已有声纹，绝不允许语音端提权为 `owner`）。
- **AI 自由分析人物关系**：不局限于死板的“朋友/家人”，AI 可结合聊天内容自动梳理并标注 `网友 / 发小 / 铁哥们 / 同事 / 同学 / 伴侣 / 客户 / 邻居` 等关系标签与一句话印象。
- **分级隐私边界**：`核心主人` 享有全部记忆、日记、待办与设备控制；`亲密家人 / 普通关系 / 陌生朋友` 严格隔离私密记忆与财务待办，不泄密。

### 2. 多人房间上下文 + 动态中文唤醒词
- **单独聊 / 多人聚会场景自动感知**：维护 8 分钟短期房间会话缓冲，明确标出每句话是谁说的，多人轮流插话不失忆、不串台。
- **中文唤醒词热配置**：固件内置乐鑫 `MultiNet` 自定义唤醒词引擎，后台直接输入中文（如 `小灵小灵,你好小灵,小灵你好`），后端通过 `pypinyin` 自动转换为无声调拼音并下发至设备 NVS；同时**自动提取机器人名字并全站同步所有角色模板**。
- **实时 AI 唤醒应声**：唤醒瞬间结合当前时段与可选风格引导，实时生成自然简短的应声，避免生硬固定词。

### 3. 全双工可打断 + 声纹门控防回声
- **极速本地语音流水线**：`opuslib` 内存直解 + `Silero VAD` 毫秒级起止检测 + **`Paraformer-zh int8`** 本地识别（免费离线、零云端超时，支持并发信号量保护）。
- **WebRTC AEC3 + 声纹门控打断（Voiceprint-Gated Barge-In）**：结合 Google WebRTC AEC3 回声消除、自适应延迟微调以及**播放窗口声纹门控**——喇叭残余漏音（`0.00~0.27`）被直接拦截，真人开口（`0.42~0.80`）或明确打断词即可瞬间打断。
- **端到端原生 24kHz 双向流式 TTS（零 `ffmpeg`）**：基于火山 **Seed-TTS 3.0 双向流式 WebSocket**（`tts_ws.py`），直接输出 24kHz PCM 并在内存中直转 Opus + 16kHz AEC3 参考音，解耦接收与零漂移节拍器，实测首音延迟低至 **`432ms`**；支持 `deepseek-flash` 显式关闭思考（提速 4 倍）。
- **4 状态实时 OLED 反馈**：`聆听`（待声）→ `在听.`（VAD 听到开口）→ `思考.`（等待 LLM）→ `说话中`（开始播报）。

### 4. MCP 工具生态与生活服务
- **高德地图 MCP（官方直连）**：填一个 Web 服务 Key 即可使用精准天气、周边美食/POI 搜索、驾车/步行/骑行/公交路线与耗时估算；支持浏览器 GPS 一键定位保存精确坐标（解决 ESP32 无 GPS 模块问题）。
- **内置免 Key 实时服务**：
  - **12306 高铁/动车余票与时刻查询**
  - **中国法定节假日/调休实时查询**
  - **免费在线点歌**（网易云公开检索，支持播放打断）
  - **RSS 资讯、实时金价汇率、老黄历、网页搜索**
- **通用 MCP 热插拔中心**：后台填入任意 Streamable HTTP MCP URL 与可选 Authorization 即可测试工具清单并热插拔挂载（内置 SSRF 内网地址防护）。

### 5. 多用户隔离 & 安全工程实践
- **MySQL 8.4 + 内置线程安全连接池**：`messages`、`memories`、`reminders`、`personas`、`devices`、`llm_configs` 全表强制 `user_id` 隔离，无跨用户借用 Key/人设回退。
- **管理员与普通用户权限分层**：系统设置、API Key、MCP 凭证严格限制 `require_admin` 并做脱敏返回。
- **设备级 `device_token` 鉴权**：`/ota` 下发 32 位随机 Token，`/ws` 支持 `ENFORCE_DEVICE_TOKEN=1` 强校验；WS 推送严格按 `user_id` 路由。
- **前端 `esc()` 防 XSS**、**登录限流**、**默认关闭公开注册**、**随机初始管理员口令支持**。

---

## 🏗️ 系统架构

```mermaid
flowchart LR
    ESP["ESP32-S3 终端\n(INMP441 + MAX98357A + SH1106 + WS2812)\nMultiNet 自定义唤醒词"] <-->|"WebSocket 24kHz Opus\n+ device_token"| API["FastAPI 后端\n(EchoSoul Server)"]
    WEB["Web 管理后台\n(多用户 / 角色工坊 / 声纹 / MCP)"] <-->|"REST API + Cookie Session"| API
    API --> ASR["本地极速语音引擎\nopuslib + WebRTC AEC3\n+ Silero VAD + Paraformer-zh int8"]
    API --> SPK["声纹与关系图谱\nERes2Net Large (512d)\n临时聚类 + 自主入库"]
    API --> DB[("MySQL 8.4\n(连接池 + user_id 隔离)")]
    API --> LLM["多模型中心\nDeepSeek / Qwen / OpenAI / Gemini"]
    API --> TTS["火山 Seed-TTS 3.0\n流式首句直出"]
    API --> MCP["MCP 工具中心\n高德地图 / 12306 / 节假日 / 热插拔 URL"]
```

---

## 🛠️ 技术栈

| 层级 | 技术选型 |
| --- | --- |
| **硬件终端** | ESP32-S3 N16R8（16MB Flash / 8MB PSRAM）、INMP441 麦克风、MAX98357A 功放、1.3" SH1106 OLED、WS2812 RGB |
| **固件端** | ESP-IDF、C++、Espressif `ESP-SR MultiNet`（动态 NVS 中文唤醒词）、LVGL 9（16 套动态表盘/表情） |
| **后端服务** | Python 3.10+、FastAPI、Uvicorn、httpx Keep-Alive 连接池、WebSockets |
| **语音与声纹** | `opuslib`、`pywebrtc-audio` (AEC3/NS/AGC)、`sherpa-onnx` (`Silero VAD` + `Paraformer-zh int8` + `ERes2Net Large zh-cn`)、`pypinyin` |
| **大模型与合成** | DeepSeek（默认 `deepseek-flash`）、通义千问 Qwen、OpenAI、Google Gemini、自定义 OpenAI 兼容端点、Volcengine Seed-TTS 3.0 |
| **数据与工具** | MySQL 8.4（内置轻量连接池）、AMap Official MCP、12306 公开接口、timor.tech 节假日接口、Streamable HTTP MCP |

---

## 🔌 参考硬件接线（ESP32-S3 N16R8）

| 模块 | 引脚连接 |
| --- | --- |
| **INMP441 麦克风** | `WS → GPIO4`、`SCK → GPIO5`、`SD → GPIO6`、`3.3V / GND` |
| **MAX98357A 功放** | `DIN → GPIO7`、`BCLK → GPIO15`、`LRC → GPIO16`、`5V VIN / GND` |
| **SH1106 1.3" OLED (I2C 0x3C)** | `SDA → GPIO41`、`SCL → GPIO42`、`3.3V / GND` |
| **WS2812 RGB 灯** | `DATA → GPIO48` |

> 更详细的硬件与接线说明见 [小蜜-硬件与接线说明.md](小蜜-硬件与接线说明.md)。

---

## ⚡ 快速开始（宝塔面板 / Linux 一键部署）

### 方式一：一行脚本全自动部署（推荐，适配 2C2G）

在宝塔面板（或任意 Linux 服务器）**终端**执行：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxinlongwa-hue/EchoSoulAI/main/scripts/install_baota.sh | bash
```

脚本会自动完成：
1. 安装系统依赖（`ffmpeg` / `libopus` / `python3-venv` / `git`）
2. 拉取代码到 `/www/wwwroot/echosoul_ai` 并创建独立 `.venv` 安装 `requirements.txt`
3. 自动下载 3 个轻量本地模型（`Silero VAD` + `SenseVoiceSmall int8` 228MB + `ERes2Net Large` 111MB）
4. 自动创建 MySQL `echosoul_ai` 数据库与随机强密码用户，生成 `.env`（权限 `600`）
5. 注册并启动 `systemd` 守护服务 `echosoul-ai`（监听 `127.0.0.1:8090`）

#### 宝塔 Nginx 反向代理（支持语音 WebSocket `/ws`）

1. 宝塔「网站」→ 添加站点（绑定域名）→「反向代理」目标 URL 填 `http://127.0.0.1:8090`
2. 打开反向代理配置文件，在 `server { ... }` 内加入：
   ```nginx
   location /ws {
       proxy_pass http://127.0.0.1:8090;
       proxy_http_version 1.1;
       proxy_set_header Upgrade $http_upgrade;
       proxy_set_header Connection "upgrade";
       proxy_set_header Host $host;
       proxy_set_header X-Real-IP $remote_addr;
       proxy_read_timeout 300s;
       proxy_send_timeout 300s;
   }
   ```
3. 「SSL」→ 一键申请 Let's Encrypt 证书并开启强制 HTTPS。
4. 浏览器打开 `https://你的域名`，首次访问会自动弹出 **「初始化管理员账号」** 向导（账号 + 密码 + 确认密码），创建后永久锁定为单管理员模式。
5. 进入 **「系统设置 → 硬件与安全」** 复制 **OTA 地址** 写入 ESP32，设备连网后屏幕会显示 **6 位数字配对码**，填入即可一键绑定或换绑唯一设备（1 账号 · 1 设备）。

---

### 方式二：手动安装启动

#### 1. 安装依赖

```bash
cd cyber_fortune_server
pip install -r requirements.txt
```

#### 2. 准备 MySQL 8.4 与本地模型

- 启动 MySQL 8.4（默认连接 `127.0.0.1:3306`，库名 `echosoul_ai`，可通过环境变量 `MYSQL_HOST / MYSQL_PORT / MYSQL_USER / MYSQL_PASSWORD / MYSQL_DB` 配置）。
- 首次启动不设置 `ADMIN_DEFAULT_PASSWORD` 时，打开网页会直接进入 **初始化管理员账号向导**（也可通过环境变量 `ADMIN_DEFAULT_PASSWORD` 静默创建）。
- 将以下 ONNX 模型放入 `cyber_fortune_server/models/`：
  - `silero_vad.onnx`
  - `sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/`（`model.int8.onnx` + `tokens.txt`）
  - `speaker_eres2net_large_zh.onnx`

#### 3. 启动服务

```bash
python3 app.py
```

访问 `http://127.0.0.1:8090` 完成管理员初始化，在 **「系统设置 → AI 与模型」** 填入 LLM API Key、TTS Key、高德 Key（可选）即可开始使用。

### 常用环境变量

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `MYSQL_HOST` / `MYSQL_PORT` / `MYSQL_USER` / `MYSQL_PASSWORD` | `127.0.0.1:3306` / `root` | MySQL 连接配置 |
| `ADMIN_DEFAULT_PASSWORD` | 随机生成 | 首次初始化管理员 `admin` 密码 |
| `ASR_THREADS` / `ASR_MAX_CONCURRENCY` | `2` / `2` | 2C2G 安全并发控制 |
| `MIC_GAIN` / `VAD_THRESHOLD` | `1.0` / `0.35` | 舒适桌面档位默认值（原声不放大、抗键盘/底噪） |
| `VAD_MIN_SILENCE_SEC` / `AEC_NS_LEVEL` | `0.26` / `1` | 停口切段时长与 WebRTC 降噪等级 |
| `SPEAKER_THREADS` | `1` | 声纹推理线程数 |
| `ENFORCE_DEVICE_TOKEN` | `0` | 设为 `1` 后 `/ws` 强制校验设备 Token |
| `ALLOW_PRIVATE_MCP_URLS` | `0` | 设为 `1` 允许测试内网 MCP URL（如本地 Home Assistant） |

---

## 🏷️ 开源标签 / GitHub Topics 建议

`esp32-s3` · `voice-assistant` · `ai-companion` · `speaker-recognition` · `eres2net` · `paraformer` · `sherpa-onnx` · `webrtc-aec` · `full-duplex` · `mcp` · `model-context-protocol` · `fastapi` · `mysql` · `deepseek` · `tts` · `chinese-ai` · `self-hosted` · `open-source`

---

## 🔒 安全提示

- `.gitignore` 已默认忽略 `config.json`、`legacy_backup/`、`logs/`、`models/*.onnx` 与 `models/speakers*.json`，请勿将任何真实 API Key 或个人声纹提交到公开仓库。
- 公网部署建议配合 HTTPS / WSS 反向代理，并开启 `ENFORCE_DEVICE_TOKEN=1` 与保持公开注册按需开启。

## 📄 License

本项目基于 [MIT License](LICENSE) 开源。
