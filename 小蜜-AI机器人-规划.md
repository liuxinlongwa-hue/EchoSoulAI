# 小蜜 AI 机器人 · 规划 v0.3

> 状态：需求已锁定，按引脚表直接接线。第一次通电只用电脑 USB；3.7V 电池先不接。

## 已锁定

- 角色名：小蜜
- 唤醒词：你好小密（按用户原文记录）
- 人设：温柔、嗲嗲的台湾小姑娘，称呼用户为「主人」
- 主控：ESP32-S3 N16R8（16MB Flash + 8MB PSRAM）
- 屏幕：4 针 I2C OLED（GND/VCC/SCL/SDA）
- 麦克风：I2S 数字麦（L/R、WS、SCK、SD、VDD、GND，按 INMP441 默认方案）
- 功放：I2S 功放（LRC、DIN、SD、VIN、BCLK、GAIN、GND，按 MAX98357A 默认方案）
- 电池：3.7V 可充电电池模块（先不使用）
- 路线：xiaozhi-esp32 v2.6.0 / ESP-IDF 6.1 / bread-compact-wifi
- 全双工：先半双工跑通，后续加上 AEC 回声消除和打断（已同意）
- 大模型：DeepSeek API
- 分工：我负责代码与方案，用户负责接线、测试

## 云端分工

DeepSeek API 只负责「聊天思考」。听懂用户说话和把回答变成声音，需要另外两步：

1. 语音识别 ASR：拟用本地 FunASR / SenseVoice。
2. 语音合成 TTS：拟用 EdgeTTS 的台湾女声（zh-TW-HsiaoChenNeural / zh-TW-HsiaoYuNeural 试听后定一个）。
3. 客服端框架：拟用 xinnan-tech/xiaozhi-esp32-server，先在本机跑，同一 Wi-Fi 下连接。

DeepSeek API Key 只放本地配置文件，不写进固件、不提交进代码、不贴到聊天里。

## 第一轮接线（断电操作）

以下按 xiaozhi v2.6.0 的 bread-compact-wifi 默认 GPIO，适用于标准 ESP32-S3 DevKitC-1 N16R8 开发板。找到板上印着对应 GPIO 数字的针脚，不看左右顺序。

### 麦克风（INMP441 引脚名）

| 麦克风 | 接到 ESP32-S3 |
|---|---|
| VDD | 3V3 |
| GND | GND |
| L/R | GND（选择左声道） |
| WS | GPIO4 |
| SCK | GPIO5 |
| SD | GPIO6 |

### OLED 屏幕

| 屏幕 | 接到 ESP32-S3 |
|---|---|
| VCC | 3V3 |
| GND | GND |
| SDA | GPIO41 |
| SCL | GPIO42 |

屏幕分辨率不影响接线。先按最常见的 0.96 寸 128×64 SSD1306 试；不亮再换 128×32 / SH1106 配置。

### 功放（MAX98357A 引脚名）

| 功放 | 接到 ESP32-S3 / 喇叭 |
|---|---|
| BCLK | GPIO15 |
| LRC | GPIO16 |
| DIN | GPIO7 |
| GND | GND |
| VIN | 电脑 USB 调试时接板上 5V |
| GAIN、SD | 先不接（按模块默认设置） |
| 喇叭两端 | 功放的 SPK+ / SPK− 输出端 |

注意：麦克风的 SD 是数据线，去 GPIO6；功放的 SD 是使能脚，两者不是一回事。

### 重点

- 所有 GND 共地。喇叭输出的 − 端不是 GND，不要接 GND。
- OLED 的 VCC、麦克风的 VDD 都接 3V3，不接 5V。
- 功放 VIN 接板上 5V，不要接 3V3；先用电脑 USB 供电。
- 3.7V 电池现在不接。不能把电池正极直接接 ESP32 的 5V 或 3V3 排针；需先确认电池模块的保护、充电和 5V 升压输出。
- 没有外接按钮也可以：板上 BOOT 键先用来说话。

## 下一步

1. 用户断电按上面的表接线，接好后回复「接好了」。
2. 我这边安装 ESP-IDF 6.1，编译 xiaozhi v2.6.0 的 bread-compact-wifi 固件。
3. 烧录，先验证屏幕、麦克风、喇叭，再配网跑通对话。
4. 接服务端：DeepSeek API + 本地 ASR + 台湾女声 TTS；人设写进 prompt。
5. 配 MultiNet 自定义唤醒词「你好小密」。
6. 做 OLED 表情：眨眼、爱心、哭哭、说话嘴型。
7. 最后再做 AEC 全双工、电池与外壳。

## 进度记录

- 2026-12-19：ESP-IDF 6.1.1 与 ESP32-S3 工具链安装完成。
- 2026-12-19：xiaozhi v2.6.0 的 `bread-compact-wifi-128x64` 中文基础固件编译成功（内置唤醒词 `nihaoxiaozhi`，用于先跑通；之后改「你好小密」）。
- 当前未检测到 ESP32 的 USB 串口，等接线并插上电脑后烧录。
