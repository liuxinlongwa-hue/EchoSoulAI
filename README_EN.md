<div align="center">

![EchoSoul AI Banner](docs/assets/banner.jpg)

# EchoSoul AI

**An open-source, self-hosted ESP32-S3 AI voice companion platform featuring voiceprint recognition, multi-speaker room context, full-duplex WebRTC AEC3 anti-echo, dynamic Chinese wake words, and hot-pluggable MCP tools.**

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

## Overview

**EchoSoul AI** is a complete self-hosted voice-AI platform designed for **ESP32-S3** hardware over real-time bidirectional WebSocket + Opus audio. It goes beyond single-turn Q&A by knowing **who is speaking**, remembering **multi-person room conversations**, preventing **self-interrupting echo loops**, and plugging into live **Model Context Protocol (MCP)** tools — all tuned to run comfortably on a **2C2G CPU cloud server**.

## Key Features

- **Speaker Recognition & Relationship Graph (`ERes2Net Large`, 512-d)**:
  - Browser recording (`5s / 8s / 12s` with live countdown, progress bar, and mic level meter) or audio upload with automatic multi-sample averaging.
  - Temporary voice clustering (`temp_1 / temp_2`) for unknown guests, natural self-introduction auto-enrollment (`<<ENROLL_SPEAKER|name>>`), and strict anti-spoofing protection.
  - AI-inferred relationship tags (`colleague`, `classmate`, `online friend`, `partner`, etc.) with tiered privacy boundaries (`owner` / `family` / `friend`).
- **Multi-Speaker Room Context**: 8-minute short-term speaker-attributed conversation buffer so the assistant knows whether it is chatting 1-on-1 or in a group room.
- **Dynamic Chinese Wake Words (`ESP-SR MultiNet` + `pypinyin`)**: Type Chinese wake words in the web console; the backend converts them to tone-free pinyin, pushes them to ESP32 NVS, and automatically syncs the active persona name.
- **Bidirectional Streaming TTS (Zero `ffmpeg`)**: Powered by Volcengine **Seed-TTS 3.0 WebSocket** (`tts_ws.py`) outputting 24kHz PCM straight into in-memory Opus + 16kHz AEC3 reference with a decoupled zero-drift pacer — measured first-audio latency as low as **`432ms`**, plus explicit `thinking: {"type": "disabled"}` for `deepseek-flash` (4× faster TTFT).
- **4-State Live OLED Feedback**: `Listening` → `Hearing.` → `Thinking.` → `Speaking`.
- **MCP Tool Ecosystem**:
  - Built-in **AMap (Gaode) official MCP** (weather, POI search, driving/walking/cycling/transit routes, plus browser GPS location capture).
  - Built-in **12306 train tickets**, **Chinese statutory holidays**, **free online music**, **RSS news**, **gold/FX**, and **live web search**.
  - **Hot-pluggable generic MCP Hub**: Add any Streamable HTTP MCP URL + optional auth header directly from the dashboard (with SSRF protection).
- **Multi-User Security & 2C2G Readiness**:
  - MySQL 8.4 with a built-in thread-safe connection pool and strict `user_id` scoping across `messages`, `memories`, `reminders`, `personas`, `devices`, and `llm_configs`.
  - Admin-only secret endpoints, masked MCP `auth_header`, `device_token` issued by `/ota` (`ENFORCE_DEVICE_TOKEN=1` ready), per-user WebSocket push routing, XSS escaping (`esc()`), and login rate limiting.

## Quick Start

```bash
cd cyber_fortune_server
pip install -r requirements.txt
export ADMIN_DEFAULT_PASSWORD="change-me-strong-password"
python3 app.py
```

Open `http://127.0.0.1:8090`, configure your LLM API key (e.g., `deepseek-flash`), TTS key, and optional AMap MCP key.

## Tech Stack

- **Hardware**: ESP32-S3 N16R8, INMP441 I2S mic, MAX98357A amp, 1.3" SH1106 OLED, WS2812 RGB LED.
- **Firmware**: ESP-IDF, C++, `ESP-SR MultiNet`, LVGL 9 (16 live OLED styles).
- **Backend**: Python 3.10+, FastAPI, Uvicorn, `httpx`, WebSockets, MySQL 8.4 (pooled).
- **Speech AI**: `sherpa-onnx`, `Silero VAD`, `Paraformer-zh int8`, `ERes2Net Large zh-cn`, `opuslib`, `pywebrtc-audio`, `pypinyin`.
- **LLM & TTS**: DeepSeek (`deepseek-flash`), Qwen, OpenAI, Gemini, Volcengine Seed-TTS 3.0.

## License

Released under the [MIT License](LICENSE).
